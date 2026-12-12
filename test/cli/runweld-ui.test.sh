#!/usr/bin/env bash
set -euo pipefail
python3 -B - <<'PY'
import hashlib
import json
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

sys.path.insert(0, str(Path("test/cli").resolve()))
from v9_helpers import BIN_RUNWELD, clean_env, git_run, init_factory, init_state_env, make_repo, onboard_repo, run_cli


def http_get(url: str, headers: dict[str, str] | None = None):
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers), err.read()


def http_post(url: str):
    req = urllib.request.Request(url, data=b"{}", method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as err:
        return err.code


def all_tasks_from_snapshot(data: dict) -> list[dict]:
    return [t for p in data["projects"] for t in p["tasks"]]


with tempfile.TemporaryDirectory() as td:
    tmp = Path(td)
    sdir = init_state_env(tmp)
    repo = make_repo(tmp, "project")
    onboard_repo(repo, factory_name="work", slug="project", state_dir=sdir)

    # Second project in a second factory to exercise true multi-factory / multi-project UI
    repo2 = make_repo(tmp, "other-app")
    onboard_repo(repo2, factory_name="personal", slug="other-app", state_dir=sdir)

    # 0. Verify background UI daemon lifecycle (`status` -> `start` -> `status` -> `open` -> `stop`)
    st0 = json.loads(run_cli(["ui", "status", "--json"], cwd=tmp, state_dir=sdir, check=True).stdout)
    assert st0["running"] is False and st0["factories"] == 2 and st0["projects"] == 2

    started_d = json.loads(run_cli(["ui", "start", "--port", "0", "--json"], cwd=tmp, state_dir=sdir, check=True).stdout)
    try:
        assert started_d["running"] is True and started_d["healthy"] is True
        st1 = json.loads(run_cli(["ui", "status", "--json"], cwd=tmp, state_dir=sdir, check=True).stdout)
        assert st1["running"] is True and st1["port"] == started_d["port"]
        opened = json.loads(run_cli(["ui", "--no-open", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
        assert opened["already_running"] is True and "project=work%2Fproject" in opened["target_url"]
        code_d, _h_d, body_d = http_get(started_d["url"] + "/healthz")
        assert code_d == 200 and json.loads(body_d)["ok"] is True
    finally:
        stopped_d = json.loads(run_cli(["ui", "stop", "--json"], cwd=tmp, state_dir=sdir, check=True).stdout)
        assert stopped_d["stopped"] is True
    st2_after = json.loads(run_cli(["ui", "status", "--json"], cwd=tmp, state_dir=sdir, check=True).stdout)
    assert st2_after["running"] is False

    # Foreground server (`ui serve --port 0`) for full API & Node VM dashboard verification
    proc = subprocess.Popen(
        [str(BIN_RUNWELD), "ui", "serve", "--port", "0"],
        cwd=str(tmp),
        env=clean_env({"GIT_EDITOR": str(tmp / "missing-editor")}, state_dir=sdir),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline().strip()
        m = re.search(r"(http://127\.0\.0\.1:\d+)", line)
        assert m, f"expected loopback URL on stdout, got: {line!r}"
        base_url = m.group(1)

        # 1. Dashboard at `/` + CSRF meta + English/style assertions + healthz + 405 enforcement
        st, _h, html = http_get(f"{base_url}/")
        assert st == 200
        html_text = html.decode("utf-8")
        assert "runweld-csrf" in html_text
        assert "oklch(15% 0 0)" in html_text
        assert 'lang="en"' in html_text, "ui#english-interface: the dashboard declares English"
        assert not re.search(r"[\u0400-\u04ff]", html_text), "ui#english-interface: shipped copy is English"
        assert "vue.global.prod.js" in html_text and "cdn.tailwindcss.com" in html_text
        drawer_style = re.search(r"\.task-dialog\s*\{([^}]*)\}", html_text)
        assert drawer_style, "ui#stage-workspace: the dashboard defines a task drawer"
        drawer = {key.strip(): value.strip() for key, value in
                  (rule.split(":", 1) for rule in drawer_style[1].split(";") if rule.strip())}
        assert (drawer.get("position"), drawer.get("top"), drawer.get("right"), drawer.get("height")) == (
            "fixed", "0", "0", "100%",
        ), "ui#stage-workspace: the task drawer docks on the right at full height"

        st, _h, hz = http_get(f"{base_url}/healthz")
        assert st == 200 and json.loads(hz)["ok"] is True
        assert http_post(f"{base_url}/api/state") == 405
        st403, _h, _b = http_get(f"{base_url}/api/state", {"Host": "evil.example.com"})
        assert st403 == 403

        bad_port = run_cli(["ui", "serve", "--port", "70000"], cwd=tmp, state_dir=sdir)
        assert bad_port.returncode == 1 and "bad-port" in bad_port.stderr

        # 2. Empty multi-project state + RFC 9110 ETag 304 caching
        st, hdrs, body = http_get(f"{base_url}/api/state")
        assert st == 200
        etag1 = hdrs.get("ETag")
        assert etag1
        data1 = json.loads(body)
        assert len(data1["factories"]) == 2
        assert {p["key"] for p in data1["projects"]} == {"work/project", "personal/other-app"}
        assert all_tasks_from_snapshot(data1) == []
        assert data1["needs_human"] == []
        for inm in (etag1, f"W/{etag1}", f'"other", {etag1}', "*"):
            st304, _h, _b = http_get(f"{base_url}/api/state", {"If-None-Match": inm})
            assert st304 == 304, f"expected 304 for If-None-Match={inm!r}, got {st304}"

        # 3. Create tasks across BOTH projects (including one waiting on human in personal/other-app)
        a = json.loads(
            run_cli(
                ["task", "start", "feat-spec", "--goal", "Waiting on spec approval", "--json"],
                cwd=repo,
                state_dir=sdir,
                check=True,
            ).stdout
        )
        tdir_a = Path(a["task_dir"])
        run_cli(["grill", "skip", "feat-spec", "--by", "Oleg", "--words", "clear"], cwd=repo, state_dir=sdir, check=True)
        run_cli(["prototype", "skip", "feat-spec", "--by", "Oleg", "--words", "none"], cwd=repo, state_dir=sdir, check=True)
        run_cli(["spec", "start", "feat-spec"], cwd=repo, state_dir=sdir, check=True)
        (tdir_a / "spec.md").write_text("# Spec\n\n## Why\nИсходный текст.\n\n## Spec\nnone\n", encoding="utf-8")
        run_cli(["spec", "check", "feat-spec"], cwd=repo, state_dir=sdir, check=True)

        b = json.loads(
            run_cli(
                ["task", "start", "feat-build", "--goal", "Cruising in build", "--json"],
                cwd=repo,
                state_dir=sdir,
                check=True,
            ).stdout
        )
        tdir_b = Path(b["task_dir"])
        run_cli(["grill", "skip", "feat-build", "--by", "Oleg", "--words", "clear"], cwd=repo, state_dir=sdir, check=True)
        run_cli(["prototype", "skip", "feat-build", "--by", "Oleg", "--words", "none"], cwd=repo, state_dir=sdir, check=True)
        run_cli(["spec", "start", "feat-build"], cwd=repo, state_dir=sdir, check=True)
        (tdir_b / "spec.md").write_bytes((tdir_a / "spec.md").read_bytes())
        run_cli(["spec", "check", "feat-build"], cwd=repo, state_dir=sdir, check=True)
        run_cli(["spec", "approve", "feat-build", "--by", "Oleg", "--words", "ok"], cwd=repo, state_dir=sdir, check=True)
        run_cli(["plan", "start", "feat-build"], cwd=repo, state_dir=sdir, check=True)
        (tdir_b / "plan.md").write_text("# Build\n\nGate: small\n\n## Phases\n\n### Phase 1: Work\nTerritory: src/app.py\nWaits: none\n\n## Done\n\n1. Done — you check\n", encoding="utf-8")
        run_cli(["plan", "compile", "feat-build"], cwd=repo, state_dir=sdir, check=True)
        (tdir_b / "summary.md").write_text("One phase.\n", encoding="utf-8")
        rev = json.loads(run_cli(["plan", "review", "feat-build", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)["revision"]
        run_cli(["plan", "approve", "feat-build", "--revision", rev, "--by", "Oleg", "--words", "go"], cwd=repo, state_dir=sdir, check=True)
        run_cli(["build", "phase", "start", "1", "feat-build"], cwd=repo, state_dir=sdir, check=True)
        tree = Path(b["worktree"])
        (tree / "src" / "app.py").write_text("def greet():\n    return '原文'\n", encoding="utf-8")
        git_run(["commit", "-am", "原文: Record the greeting"], cwd=tree)
        sha = git_run(["rev-parse", "HEAD"], cwd=tree)
        patch = subprocess.check_output(["git", "show", "--no-color", sha], cwd=tree, env=clean_env()).decode()
        run_cli(["build", "phase", "report", "1", "feat-build", "--became", "Recorded greeting.",
                 "--commit", sha, "--check", "scripts/check", "passed"], cwd=repo, state_dir=sdir, check=True)
        run_cli(["human-gate", "note", "add", "feat-build", "--text", "Keep this note — 原文",
                 "--cause", "feel-ui"], cwd=repo, state_dir=sdir, check=True)

        run_cli(
            ["task", "start", "feat-closed", "--goal", "Completed early", "--json"],
            cwd=repo, state_dir=sdir, check=True,
        )
        run_cli(["task", "complete", "feat-closed", "--by", "Oleg", "--reason", "Done"], cwd=repo, state_dir=sdir, check=True)

        # Also start a task in the second project (`personal/other-app`)
        run_cli(["task", "start", "other-task", "--goal", "Second project task", "--json"], cwd=repo2, state_dir=sdir, check=True)

        # Old ETag now yields fresh 200 with all multi-project tasks accurately classified
        st2, hdrs2, body2 = http_get(f"{base_url}/api/state", {"If-None-Match": etag1})
        assert st2 == 200
        etag2 = hdrs2.get("ETag")
        assert etag2 and etag2 != etag1
        data2 = json.loads(body2)
        work_proj = next(p for p in data2["projects"] if p["key"] == "work/project")
        by_id = {t["id"]: t for t in work_proj["tasks"]}
        assert set(by_id) == {"feat-spec", "feat-build", "feat-closed"}
        assert by_id["feat-spec"]["needs_human"] is True
        assert by_id["feat-spec"]["artifacts"]["run_toml"] is not None
        assert "Исходный текст." in by_id["feat-spec"]["artifacts"]["spec_md"]
        assert by_id["feat-build"]["needs_human"] is False
        assert by_id["feat-build"]["stage"] == "build"
        assert [phase["status"] for phase in by_id["feat-build"]["plan"]["phases"]] == ["in progress"]
        assert by_id["feat-closed"]["status"] == "completed"
        assert any(item["project_key"] == "work/project" and item["task_id"] == "feat-spec" for item in data2["needs_human"])
        other_proj = next(p for p in data2["projects"] if p["key"] == "personal/other-app")
        assert [t["id"] for t in other_proj["tasks"]] == ["other-task"]

        # Execute the code served to the dashboard with HTTP and browser edges stubbed.
        script = re.findall(r"<script>(.*?)</script>", html_text, flags=re.S)[-1]
        result = subprocess.run(
            ["node", "--input-type=module", "-e", r"""
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';

const { script, snapshot, baseUrl, patch } = JSON.parse(readFileSync(0, 'utf8'));
const workProj = snapshot.projects.find(p => p.key === 'work/project');

function dashboard(search = '', document = {}) {
  let ui, components, mounted, tick, heldStateRequest;
  const requests = [];
  const commitRequests = [];
  const location = new URL('http://127.0.0.1/' + search);
  const navigate = (_, __, url) => { location.href = url; };
  const window = { addEventListener() {} };
  const splitRows = runInNewContext(script + '\n;typeof splitCommitRows === "function" ? splitCommitRows : null;', {
    URL, URLSearchParams, TextDecoder, document, location, window, history: { pushState: navigate, replaceState: navigate },
    setInterval: (fn) => { tick = fn; },
    fetch: async (path, options) => {
      if (path !== '/api/state') {
        commitRequests.push([path, options?.method || 'GET']);
        return fetch(baseUrl + path, { ...options, headers: { Origin: baseUrl } });
      }
      requests.push(options.headers);
      const held = heldStateRequest;
      heldStateRequest = null;
      if (held) await held;
      return { status: 200, ok: true, headers: new Headers({ETag: '"fixture"'}),
        json: async () => ({
          ...snapshot,
          projects: snapshot.projects.map(p => ({ ...p, tasks: [...p.tasks] })),
          needs_human: [...snapshot.needs_human],
        }) };
    },
    Vue: {
      createApp: (app) => ({ mount() { ui = app.setup(); components = app.components; } }),
      ref: (value) => ({ value }),
      computed: (get) => ({ get value() { return get(); } }),
      nextTick: (callback) => Promise.resolve().then(callback),
      watch() {},
      onMounted: (fn) => { mounted = fn; },
      onUnmounted() {},
    },
  });
  mounted();
  return {
    ui, location, requests, commitRequests, splitRows, tick: () => tick(),
    holdStateRequest() {
      let release;
      heldStateRequest = new Promise(resolve => { release = resolve; });
      return release;
    },
    document(props) { return components.DocumentView.setup(props); },
    diffCode(text) { return components.DocumentView.components.DiffCode.setup({ text }).lines.value; },
    openCommit(props) {
      assert.ok(components.CommitView, 'ui#commit-inspection: recorded commits open a patch view');
      const drawer = components.CommitView.setup(props);
      return Promise.resolve(mounted()).then(() => drawer);
    },
  };
}
const ids = (list) => Array.from(list.value, (task) => task.id);
const { ui, location, requests, tick } = dashboard('?project=work%2Fproject');
await ui.pollState();
assert.equal(ui.task.value, null, 'ui#cockpit-layout: project opens on the overview');
assert.equal(ui.selectedProjectKey.value, 'work/project');
assert.deepEqual(ids(ui.waitingTasks), ['feat-spec']);
assert.deepEqual(ids(ui.runningTasks), ['feat-build']);
assert.deepEqual(ids(ui.archiveTasks), ['feat-closed']);
assert.equal(ui.showArchive.value, false, 'Completed starts collapsed while work is active');
for (const status of ['merged', 'cancelled']) {
  workProj.tasks.push({ id: status, uid: `work/project:${status}`, project_key: 'work/project', status, stage: 'finish', needs_human: true });
}
await ui.pollState();
assert.deepEqual(ids(ui.archiveTasks), ['feat-closed', 'merged', 'cancelled']);

// Multi-project overview switch
ui.selectProject('');
assert.equal(ui.selectedProjectKey.value, '');
assert.ok(ui.allTasks.value.some(t => t.project_key === 'personal/other-app'));
ui.selectProject('work/project');

ui.selectTask('work/project', 'feat-build');
assert.equal(location.searchParams.get('project'), 'work/project');
assert.equal(location.searchParams.get('task'), 'feat-build');
assert.equal(ui.sidebarMini.value, true);
assert.equal(ui.viewedStage.value, 'build');
assert.equal(ui.taskStages.value.some(stage => stage.id === 'rounds'), false);
ui.onStageClick('spec');
assert.equal(ui.viewedStage.value, 'spec');
assert.equal(ui.task.value.stage, 'build', 'ui#stage-workspace: browsing does not advance the task');
assert.equal(ui.stageState(ui.task.value, 'prototype'), 'skipped');
assert.equal(ui.stageState(ui.task.value, 'finish'), 'upcoming');
ui.toggleRefresh();
const requestCount = requests.length;
await tick();
assert.equal(requests.length, requestCount, 'Pause stops automatic fetches');
await ui.pollState(true);
assert.equal(requests.length, requestCount + 1, 'Manual refresh works while paused');
assert.equal(ui.viewedStage.value, 'spec', 'Refresh preserves a selected stage');
ui.toggleRefresh();
await tick();
assert.equal(requests.at(-1)['If-None-Match'], '"fixture"');
ui.selectTask('');
assert.equal(ui.task.value, null);
assert.equal(location.searchParams.has('task'), false);

workProj.tasks.find(task => task.id === 'feat-build').rounds_count = 1;
const directRun = dashboard('?project=work%2Fproject&task=feat-build');
const direct = directRun.ui;
await direct.pollState();
assert.equal(direct.task.value.id, 'feat-build');
assert.equal(direct.viewedStage.value, 'build');
assert.equal(direct.sidebarMini.value, true);
assert.deepEqual(Array.from(direct.taskStages.value.slice(-4), stage => stage.id),
  ['judge', 'rounds', 'human-gate', 'finish']);
const build = workProj.tasks.find(task => task.id === 'feat-build');
assert.equal(build.notes[0].text, 'Keep this note — 原文');
assert.equal(build.history[build.stage_history['human-gate'][0]].action, 'human-gate.note.add');
build.history.unshift({ action: 'build.round.start' });
assert.equal(direct.stageState(direct.task.value, 'rounds'), 'current');
build.stage = 'review';
await direct.pollState(true);
assert.equal(direct.task.value.stage, 'review');
assert.equal(direct.viewedStage.value, 'build', 'polling a workflow advance preserves the view');

const commit = dashboard('?project=work%2Fproject&task=feat-build');
await commit.ui.pollState();
assert.deepEqual(commit.commitRequests, [], 'ui#commit-inspection: dashboard polling never requests an editor');
const sha = build.plan.phases[0].report.commits[0];
const dialog = { open: false, showModal() { this.open = true; }, close() { this.open = false; } };
commit.ui.taskDialog.value = dialog;
await commit.ui.inspectCommit(sha);
assert.equal(commit.ui.selectedCommit.value, sha);
assert.ok(dialog.open);
commit.ui.closePanel();
assert.equal(commit.ui.panel.value, null, 'ui#commit-inspection: closing clears the visible panel immediately');
await commit.ui.inspectCommit(sha);
assert.equal(commit.ui.panel.value, 'commit');
const drawer = await commit.openCommit({ projectKey: 'work/project', taskId: build.id, sha });
assert.equal(drawer.patch.value, patch, 'ui#commit-inspection: the view shows the recorded Git patch verbatim');
assert.equal(drawer.review.value.sha, sha);
assert.equal(drawer.review.value.subject, '原文: Record the greeting');
assert.equal(drawer.selectedFile.value.path, 'src/app.py');
assert.equal(drawer.mode.value, 'split');
assert.deepEqual(commit.commitRequests.map(([, method]) => method), ['GET']);
assert.ok(commit.commitRequests[0][0].includes('project=work%2Fproject'));
const download = await fetch(baseUrl + drawer.downloadUrl);
assert.match(download.headers.get('content-disposition'), /\.patch"/);
assert.equal(await download.text(), patch);
await drawer.openEditor();
assert.equal(commit.commitRequests.at(-1)[1], 'POST');
assert.match(drawer.editorMessage.value, /editor is unavailable.*Download the patch/i);
assert.equal(drawer.patch.value, patch, 'ui#commit-inspection: an unavailable editor leaves the patch readable');

drawer.patch.value = String.raw`commit ${sha}
Author: Test <test@example.dev>
Date:   Mon Dec 7 01:02:03 2026 +0000

    Longer subject
    continues on another line

    Not part of the subject.

diff --git a/src/path with b/ bits.txt b/src/path with b/ bits.txt
--- a/src/path with b/ bits.txt
+++ b/src/path with b/ bits.txt
@@ -2,2 +2,3 @@
 keep
--- removed text
+++ added text
+extra
@@ -10 +11 @@
-last old
+last new
diff --git "a/old \303\251.txt" b/new name.txt
similarity index 100%
rename from "old \303\251.txt"
rename to new name.txt
diff --git a/new.txt b/new.txt
new file mode 100644
--- /dev/null
+++ b/new.txt
@@ -0,0 +1 @@
+new
diff --git a/deleted.txt b/deleted.txt
deleted file mode 100644
--- a/deleted.txt
+++ /dev/null
@@ -1 +0,0 @@
-gone
diff --git a/asset.bin b/asset.bin
GIT binary patch
literal 5
bytestream
diff --git scripts/task scripts/task
old mode 100644
new mode 100755
`;
const parsed = drawer.review.value;
assert.equal(parsed.unsupported, false);
assert.equal(parsed.subject, 'Longer subject continues on another line');
assert.deepEqual(Array.from(parsed.files, file => [file.path, file.status, file.added, file.removed]), [
  ['src/path with b/ bits.txt', 'Modified', 3, 2], ['new name.txt', 'Renamed', 0, 0],
  ['new.txt', 'Added', 1, 0], ['deleted.txt', 'Deleted', 0, 1], ['asset.bin', 'Binary', 0, 0],
  ['scripts/task', 'Mode changed', 0, 0],
]);
assert.equal(parsed.files[1].from, 'old é.txt');
assert.equal(parsed.files[4].rows.length, 0, 'binary payload belongs in Source');
assert.deepEqual(Array.from(parsed.files[0].rows, row => [row.old, row.next, row.text]), [
  [undefined, undefined, '@@ -2,2 +2,3 @@'], [2, 2, 'keep'], [3, undefined, '-- removed text'],
  [undefined, 3, '++ added text'], [undefined, 4, 'extra'], [undefined, undefined, '@@ -10 +11 @@'],
  [10, undefined, 'last old'], [undefined, 11, 'last new'],
]);
const pane = {
  scrollTop: 0, clientHeight: 100, scrollHeight: 320, getBoundingClientRect: () => ({ top: 100 }),
  querySelector: selector => selector === 'thead' ? { offsetHeight: 20 } : hunkRows[Number(selector.match(/\d/)[0])],
  querySelectorAll: () => hunkRows,
};
const hunkRows = [120, 230].map((top, hunk) => ({ dataset: { hunk }, getBoundingClientRect: () => ({ top: top - pane.scrollTop }) }));
drawer.scroller.value = pane;
drawer.jumpHunk(1);
assert.equal(pane.scrollTop, 110);
pane.scrollTop = 0;
drawer.followHunk();
assert.equal(drawer.selectedHunk.value, 0);
pane.scrollTop = 112;
drawer.followHunk();
assert.equal(drawer.selectedHunk.value, 1);
await drawer.selectMode('unified');
assert.equal(pane.scrollTop, 110, 'switching view returns to the current hunk');
await drawer.selectFile(2);
assert.equal(drawer.selectedFile.value.path, 'new.txt');
assert.equal(drawer.splitRows.value[1].right.next, 1);
await drawer.selectMode('source');
assert.equal(drawer.patch.value.includes('bytestream'), true, 'Source includes the entire original patch');
drawer.patch.value = `commit ${sha}\n\ndiff --cc unsupported.txt\n`;
assert.equal(drawer.review.value.unsupported, true);
const missing = await commit.openCommit({ projectKey: 'work/project', taskId: build.id, sha: '0000000' });
assert.match(missing.error.value, /recorded commit is unavailable/i);

const failures = [];
function regression(name, check) {
  try { check(); } catch (error) { failures.push(name + ': ' + error.message); }
}
await commit.ui.togglePanel('run');
assert.equal(commit.ui.manifestStatus.value, 'frozen', 'ui#stage-workspace: approved plans freeze the manifest');
const bounds = { getBoundingClientRect: () => ({ left: 500 }) };
commit.ui.closeOnBackdrop({ clientX: 500, currentTarget: bounds });
assert.ok(dialog.open, 'ui#stage-workspace: clicking the inside edge keeps the drawer open');
commit.ui.closeOnBackdrop({ clientX: 499, currentTarget: bounds });
assert.ok(!dialog.open, 'ui#stage-workspace: clicking outside dismisses the drawer');
assert.equal(commit.ui.panel.value, null);
ui.selectTask('work/project', 'feat-spec');
assert.equal(ui.manifestStatus.value, 'editable', 'ui#stage-workspace: an unapproved manifest stays editable');
regression('ui#stage-workspace: the run manifest highlights TOML without changing the source', () => {
  const manifestView = commit.document({ item: commit.ui.manifest.value });
  assert.equal(manifestView.isToml?.value, true);
  const text = '[checks] # <note>\r\nphase = ["check #1 & <script>", true, 8]';
  manifestView.content.value = text;
  const tokens = Array.from(manifestView.tomlTokens?.value || []);
  assert.equal(tokens.map(token => token.text).join(''), text);
  assert.deepEqual(tokens.filter(token => token.kind).map(token => [token.kind, token.text]), [
    ['section', '[checks]'], ['comment', '# <note>'], ['key', 'phase'],
    ['string', '"check #1 & <script>"'], ['literal', 'true'], ['literal', '8'],
  ]);
});
regression('ui#stage-evidence: rendered Markdown keeps inline code inside emphasis and link labels', () => {
  const markdownView = commit.document({ item: { type: 'markdown' } });
  const source = '**`Gate: normal`** and *`a*b`* with [`bin/runweld ] <tag>`](https://example.test)';
  markdownView.content.value = source;
  assert.equal(markdownView.rendered.value, '<p><strong><code>Gate: normal</code></strong> and <em><code>a*b</code></em> with '
    + '<a target="_blank" rel="noopener noreferrer" href="https://example.test"><code>bin/runweld ] &lt;tag&gt;</code></a></p>');
  assert.equal(markdownView.content.value, source, 'rendering leaves the text used for Copy and Source intact');
  markdownView.content.value = '[Outer [inner `cmd`](https://inner.test)](https://outer.test)';
  assert.equal((markdownView.rendered.value.match(/<a /g) || []).length, 1, 'link brackets cannot make nested anchors');
  markdownView.content.value = '[`<cmd>`](javascript:alert)';
  assert.equal(markdownView.rendered.value, '<p>[`&lt;cmd&gt;`](javascript:alert)</p>');
});
regression('ui#stage-evidence: a Markdown diff snippet distinguishes removed and added lines', () => {
  const markdownView = commit.document({ item: { type: 'markdown' } });
  markdownView.content.value = '```diff\n-old\n+<new>\n```';
  assert.equal(markdownView.rendered.value, '<pre><code><span class="diff-delete">-old\n</span><span class="diff-add">+&lt;new&gt;</span></code></pre>');
});
regression('ui#stage-evidence: patch coloring keeps commit messages, hunk content and raw text distinct', () => {
  for (const name of ['review.DIFF', 'change.PATCH']) {
    assert.equal(commit.document({ item: { name, type: 'text' } }).isDiff.value, true);
    assert.equal(commit.document({ item: { name, type: 'source' } }).isDiff.value, false);
  }
  const lines = [
    ['commit deadbeef', undefined], ['+subject', undefined], ['-body', undefined], ['', undefined],
    ['diff --git a/first b/first', 'diff-file'], ['index 123..456 100644', 'diff-meta'],
    ['--- a/first', 'diff-file'], ['+++ b/first', 'diff-file'], ['@@ -1,2 +1,2 @@', 'diff-hunk'],
    ['--- removed', 'diff-delete'], ['+++ <added> ', 'diff-add'], ['  context', undefined],
    ['@@ -10 +10 @@ section', 'diff-hunk'], ['-old\rcontent', 'diff-delete'], ['+new', 'diff-add'],
    ['\\ No newline at end of file', 'diff-meta'],
    ['--- /dev/null', 'diff-file'], ['+++ b/second', 'diff-file'], ['@@ -0,0 +1 @@', 'diff-hunk'],
    ['+second', 'diff-add'], ['-- ', undefined],
  ];
  const patchText = lines.map(([line]) => line).join('\r\n');
  const colored = Array.from(commit.diffCode(patchText));
  assert.equal(colored.map(line => line.text).join(''), patchText);
  assert.deepEqual(colored.map(line => line.kind), lines.map(([, kind]) => kind));
});
regression('ui#commit-inspection: side-by-side patches align changes only within a continuous run', () => {
  const rows = [
    { text: '@@ first', kind: 'diff-hunk' },
    { text: 'removed A', old: 4, kind: 'diff-delete', hunk: 1 },
    { text: 'removed B', old: 5, kind: 'diff-delete', hunk: 1 },
    { text: 'added C', next: 4, kind: 'diff-add', hunk: 1 },
    { text: 'context', old: 6, next: 5, hunk: 1 },
    { text: 'added D', next: 6, kind: 'diff-add', hunk: 1 },
    { text: 'removed E', old: 20, kind: 'diff-delete', hunk: 2 },
    { text: '\\ No newline at end of file', kind: 'diff-meta', hunk: 2 },
    { text: 'added F', next: 21, kind: 'diff-add', hunk: 2 },
  ];
  const aligned = Array.from(commit.splitRows?.(rows) || [], ({ left, right, row }) =>
    [left?.text ?? null, right?.text ?? null, row?.text ?? null]);
  assert.deepEqual(aligned, [
    [null, null, '@@ first'], ['removed A', 'added C', null], ['removed B', null, null], ['context', 'context', null],
    [null, 'added D', null], ['removed E', null, null], [null, null, '\\ No newline at end of file'], [null, 'added F', null],
  ]);
});
const body = {};
const heading = {};
let focused = heading;
const railDocument = {
  body,
  get activeElement() { return focused === heading && !imageRail.showArtifactGroups.value ? body : focused; },
};
const imageRail = dashboard('?project=work%2Fproject&task=feat-build', railDocument).ui;
const images = Array.from({ length: 6 }, (_, i) => ({ id: 'image-' + i, type: 'image', name: i + '.png' }));
const taskIndex = workProj.tasks.indexOf(build);
workProj.tasks[taskIndex] = { ...build, evidence: { ...build.evidence, prototype: images } };
await imageRail.pollState();
imageRail.onStageClick('prototype');
imageRail.setArtifactGroupOpen('images', false);
const firstRow = { focus() { focused = firstRow; } };
imageRail.stageArtifactList.value = {
  querySelector(selector) {
    if (selector === '.artifact-group-toggle:focus') return railDocument.activeElement === heading ? heading : null;
    if (selector === '[id^="stage-artifacts-"] .artifact-choice' && !imageRail.showArtifactGroups.value) return firstRow;
    return null;
  },
};
assert.equal(railDocument.activeElement, heading, 'the grouped list starts with focus on its disclosure');
workProj.tasks[taskIndex] = { ...build, evidence: { ...build.evidence, prototype: images.slice(0, 5) } };
await imageRail.pollState();
regression('Cycle 4 D1 [ui#stage-evidence] polling into a flat list transfers focus without changing selection', () => {
  assert.equal(imageRail.showArtifactGroups.value, false);
  assert.equal(imageRail.artifact.value.id, 'image-0');
  assert.equal(railDocument.activeElement, firstRow, 'focus must move to a remaining artifact row');
});
workProj.tasks[taskIndex] = build;
build.stage = 'build';
build.history.shift();
regression('D11 [ui#stage-workspace] an early note does not complete Human Gate', () => {
  direct.onStageClick('human-gate');
  assert.equal(direct.stageHistory.value[0].stage, 'build', 'early note is retained in gate history');
  assert.equal(direct.stageState(build, 'human-gate'), 'upcoming');
});
build.review = { check_commands: ['scripts/check', 'scripts/test'], cycles: [{ id: 1, head: sha, checks: [
  { cmd: 'scripts/check', head: 'old', exit_code: 0 },
] }] };
build.judge.verdicts.push({ kind: 'round', report: 'Keep this verdict visible' });
build.history.unshift({ action: 'judge.land.verify', stage: 'human-gate' });
build.stage_history['human-gate'] = [0];
regression('D1 [ui#stage-workspace] visited stages stay browsable in Build', () => {
  for (const stage of ['review', 'judge', 'human-gate']) assert.equal(direct.stageState(build, stage), 'done', stage);
  assert.equal(direct.stageState(build, 'finish'), 'upcoming');
});
direct.onStageClick('review');
regression('D2 [ui#review-and-acceptance] a suffix match is not a capture identity', () => {
  build.evidence.review.push({ id: 'review:artifacts/case-1.png', path: 'artifacts/case-1.png', available: true });
  assert.equal(direct.captureFile({ capture: '/another/task/artifacts/case-1.png' }), undefined);
  assert.equal(direct.captureFile({ capture: 'case-1.png', capture_id: 'review:artifacts/case-1.png' }).available, true);
});
regression('D6 [ui#stage-evidence] manual refresh changes the selected media URL', () => {
  for (const [type, url] of [['html', 'previewUrl'], ['image', 'imageUrl']]) {
    const props = { projectKey: 'work/project', taskId: build.id, item: { id: 'prototype:demo', type }, refresh: 1 };
    const view = commit.document(props);
    const original = view[url].value;
    props.item = { ...props.item };
    assert.equal(view[url].value, original, 'an unchanged poll must not reload the media');
    props.refresh++;
    assert.notEqual(view[url].value, original, 'a manual refresh must reload the media');
    const parsed = new URL(view[url].value, baseUrl);
    assert.equal(parsed.searchParams.get('id'), props.item.id);
    assert.equal(parsed.searchParams.get('project'), 'work/project');
  }
});
regression('D8 [ui#english-interface] phase check reason keeps recorded punctuation and spacing', () => {
  const reason = '  cli-test --dry-run: out-file.txt';
  assert.equal(direct.phaseCheckLabel('failed:' + reason), 'Failed:' + reason);
});
const releaseStateRequest = directRun.holdStateRequest();
const refreshBefore = direct.evidenceRefresh.value;
const manualRefresh = direct.pollState(true);
await direct.pollState();
releaseStateRequest();
await manualRefresh;
regression('D6 [ui#stage-evidence] a newer poll does not cancel a manual media refresh', () => {
  assert.equal(direct.evidenceRefresh.value, refreshBefore + 1);
});
assert.deepEqual(failures, []);
"""],
            input=json.dumps({"script": script, "snapshot": data2, "baseUrl": base_url, "patch": patch}),
            text=True,
            capture_output=True,
        )
        assert result.returncode == 0, result.stderr

        # Repeating with new ETag returns 304 and zero repo/task mutations
        def _hash_tasks_dir(troot: Path) -> str:
            h = hashlib.sha256()
            for p in sorted(troot.rglob("*")):
                if p.is_file():
                    h.update(str(p.relative_to(troot)).encode())
                    h.update(p.read_bytes())
            return h.hexdigest()

        tasks_root = sdir / "tasks"
        before_hash = _hash_tasks_dir(tasks_root)
        st3, _h, _b = http_get(f"{base_url}/api/state", {"If-None-Match": etag2})
        assert st3 == 304
        assert _hash_tasks_dir(tasks_root) == before_hash
        assert git_run(["status", "--porcelain"], cwd=repo) == ""

        run_cli(["build", "phase", "done", "1", "feat-build"], cwd=repo, state_dir=sdir, check=True)
        run_cli(["review", "start", "feat-build"], cwd=repo, state_dir=sdir, check=True)
        check_commands = ["scripts/check", "scripts/test"]

        def record_review_checks(head):
            for cmd in check_commands:
                run_cli(["review", "checks", "record", "feat-build", "--cmd", cmd, "--exit", "0", "--head", head],
                        cwd=repo, state_dir=sdir, check=True)

        def review_snapshot(headers=None):
            status, response_headers, body = http_get(f"{base_url}/api/state", headers)
            assert status == 200, "an active Review change invalidates the snapshot"
            task = next(t for t in all_tasks_from_snapshot(json.loads(body)) if t["id"] == "feat-build")
            assert task["stage"] == "review"
            return task, response_headers

        record_review_checks(sha)
        for stage in ("spec", "plan"):
            draft = tdir_b / f"{stage}.md"
            original = draft.with_name(f"{stage}-draft.md")
            draft.rename(original)
            draft.symlink_to(original.name)
            route = json.loads(run_cli(["next", "feat-build", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
            assert route["stage"] == "review" and route["review_head"] == sha
            assert not any("review checks record" in action.get("command", "") for action in route["actions"])
            review_task, review_headers = review_snapshot()
            assert review_task["artifacts"][f"{stage}_md"] is None
            assert review_task["next_actions"][0]["summary"].startswith("unavailable-document")
            item = f"{stage}:{stage}.md"
            assert any(f["id"] == item and not f["available"] for f in review_task["evidence"][stage])
            assert http_get(f"{base_url}/api/evidence?project=work%2Fproject&task=feat-build&id={item}")[0] == 404
            review = review_task["review"]
            assert review["current_head"] == sha, f"D13: active Review must resolve HEAD with linked {stage}.md"
            assert review["check_commands"] == check_commands
            saved_checks = review["latest_cycle"]["checks"]
            assert [(c["cmd"], c["head"], c["exit_code"]) for c in saved_checks] == [(cmd, sha, 0) for cmd in check_commands]
            if stage == "spec":
                original.replace(draft)

        git_run(["commit", "--allow-empty", "-m", "Advance task HEAD"], cwd=tree)
        new_head = git_run(["rev-parse", "HEAD"], cwd=tree)
        review_task, _ = review_snapshot({"If-None-Match": review_headers["ETag"]})
        review = review_task["review"]
        assert review["current_head"] == new_head
        assert review["latest_cycle"]["head"] == sha
        assert review["latest_cycle"]["checks"] == saved_checks
        assert review_task["artifacts"]["plan_md"] is None
        original.replace(draft)
        review_task, _ = review_snapshot()
        assert [action["command"] for action in review_task["next_actions"]
                if action.get("command", "").startswith("runweld review checks record")] == [
            f'runweld review checks record feat-build --cmd "{cmd}" --exit 0 --head {new_head}'
            for cmd in check_commands
        ]
        manifest = tdir_b / "run.toml"
        manifest_bytes = manifest.read_bytes()
        manifest.write_bytes(b"\xff")
        review_task, _ = review_snapshot()
        assert review_task["next_actions"][0]["summary"] == "The task's workflow records are incomplete."
        manifest.write_bytes(manifest_bytes)

        for stage in ("grill", "prototype"):
            tid = f"ask-{stage}"
            run_cli(["task", "start", tid, "--goal", "Open question"], cwd=repo, state_dir=sdir, check=True)
            if stage == "prototype":
                run_cli(["grill", "skip", tid, "--by", "Oleg", "--words", "skip grill"], cwd=repo, state_dir=sdir, check=True)
            run_cli([stage, "start", tid], cwd=repo, state_dir=sdir, check=True)
            run_cli([stage, "save", tid, "--question", "Keep this exact question?"], cwd=repo, state_dir=sdir, check=True)
        _, _, questions_body = http_get(f"{base_url}/api/state")
        for t in all_tasks_from_snapshot(json.loads(questions_body)):
            if t["id"].startswith("ask-"):
                assert "Keep this exact question?" in t["human_prompt"]
                assert t["next_command"].startswith(f"runweld {t['stage']} save ")
    finally:
        proc.send_signal(signal.SIGINT)
        rc = proc.wait(timeout=5)
        assert rc == 0, f"expected clean exit 0 on SIGINT, got {rc}"

print("ok")
PY
