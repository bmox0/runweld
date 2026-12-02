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
from v8_helpers import BIN_RUNWELD, clean_env, git_run, make_repo, onboard_repo, run_cli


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


with tempfile.TemporaryDirectory() as td:
    repo = make_repo(Path(td))
    onboard_repo(repo)

    proc = subprocess.Popen(
        [str(BIN_RUNWELD), "ui", "--no-open"],
        cwd=str(repo),
        env=clean_env({"GIT_EDITOR": str(Path(td) / "missing-editor")}),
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

        # 1. HTML SPA + healthz + read-only 405 enforcement
        st, _h, html = http_get(f"{base_url}/")
        assert st == 200
        html_text = html.decode("utf-8")
        assert "oklch(15% 0 0)" in html_text
        assert 'lang="en"' in html_text, "ui#english-interface: the dashboard declares English"
        assert not re.search(r"[\u0400-\u04ff]", html_text), "ui#english-interface: shipped copy is English"
        assert "vue.global.prod.js" in html_text and "cdn.tailwindcss.com" in html_text

        st, _h, hz = http_get(f"{base_url}/healthz")
        assert st == 200 and json.loads(hz)["ok"] is True
        assert http_post(f"{base_url}/api/state") == 405
        # DNS rebinding guard: non-loopback Host header rejected with 403
        st403, _h, _b = http_get(f"{base_url}/api/state", {"Host": "evil.example.com"})
        assert st403 == 403

        # Out-of-range --port returns clean RunweldError (no traceback)
        bad_port = run_cli(["ui", "--port", "70000", "--no-open"], cwd=repo)
        assert bad_port.returncode == 1 and "bad-port" in bad_port.stderr

        # 2. Empty project state + RFC 9110 ETag 304 caching (quoted, weak W/, comma list, *)
        st, hdrs, body = http_get(f"{base_url}/api/state")
        assert st == 200
        etag1 = hdrs.get("ETag")
        assert etag1
        data1 = json.loads(body)
        assert data1["tasks"] == []
        for inm in (etag1, f"W/{etag1}", f'"other", {etag1}', "*"):
            st304, _h, _b = http_get(f"{base_url}/api/state", {"If-None-Match": inm})
            assert st304 == 304, f"expected 304 for If-None-Match={inm!r}, got {st304}"

        # 3. Create 2 parallel tasks: one waiting on human (`spec`), one cruising in `build`
        a = json.loads(
            run_cli(
                ["task", "start", "feat-spec", "--goal", "Waiting on spec approval", "--grill-route", "skip", "--prototype-route", "skip", "--json"],
                cwd=repo,
                check=True,
            ).stdout
        )
        tdir_a = Path(a["task_dir"])
        run_cli(["spec", "start", "feat-spec"], cwd=repo, check=True)
        (tdir_a / "spec.md").write_text("# Spec\n\n## Why\nИсходный текст.\n\n## Spec\nnone\n", encoding="utf-8")
        run_cli(["spec", "check", "feat-spec"], cwd=repo, check=True)

        b = json.loads(
            run_cli(
                ["task", "start", "feat-build", "--goal", "Cruising in build", "--grill-route", "skip", "--prototype-route", "skip", "--json"],
                cwd=repo,
                check=True,
            ).stdout
        )
        tdir_b = Path(b["task_dir"])
        run_cli(["spec", "start", "feat-build"], cwd=repo, check=True)
        (tdir_b / "spec.md").write_bytes((tdir_a / "spec.md").read_bytes())
        run_cli(["spec", "check", "feat-build"], cwd=repo, check=True)
        run_cli(["spec", "approve", "feat-build", "--by", "Oleg", "--words", "ok"], cwd=repo, check=True)
        run_cli(["plan", "start", "feat-build"], cwd=repo, check=True)
        (tdir_b / "plan.md").write_text("# Build\n\nGate: small\n\n## Phases\n\n### Phase 1: Work\nTerritory: src/app.py\nWaits: none\n\n## Done\n\n1. Done — you check\n", encoding="utf-8")
        run_cli(["plan", "compile", "feat-build"], cwd=repo, check=True)
        (tdir_b / "summary.md").write_text("One phase.\n", encoding="utf-8")
        rev = json.loads(run_cli(["plan", "review", "feat-build", "--json"], cwd=repo, check=True).stdout)["revision"]
        run_cli(["plan", "approve", "feat-build", "--revision", rev, "--by", "Oleg", "--words", "go"], cwd=repo, check=True)
        run_cli(["build", "phase", "start", "1", "feat-build"], cwd=repo, check=True)
        tree = Path(b["worktree"])
        (tree / "src" / "app.py").write_text("def greet():\n    return '原文'\n", encoding="utf-8")
        git_run(["commit", "-am", "原文: Record the greeting"], cwd=tree)
        sha = git_run(["rev-parse", "HEAD"], cwd=tree)
        patch = subprocess.check_output(["git", "show", "--no-color", sha], cwd=tree, env=clean_env()).decode()
        run_cli(["build", "phase", "report", "1", "feat-build", "--became", "Recorded greeting.",
                 "--commit", sha, "--check", "scripts/check", "passed"], cwd=repo, check=True)
        run_cli(["human-gate", "note", "add", "feat-build", "--text", "Keep this note — 原文",
                 "--cause", "feel-ui"], cwd=repo, check=True)

        run_cli(
            ["task", "start", "feat-closed", "--goal", "Completed early", "--json"],
            cwd=repo, check=True,
        )
        run_cli(["task", "complete", "feat-closed", "--by", "Oleg", "--reason", "Done"], cwd=repo, check=True)

        # Old ETag now yields fresh 200 with all tasks accurately classified
        st2, hdrs2, body2 = http_get(f"{base_url}/api/state", {"If-None-Match": etag1})
        assert st2 == 200
        etag2 = hdrs2.get("ETag")
        assert etag2 and etag2 != etag1
        data2 = json.loads(body2)
        by_id = {t["id"]: t for t in data2["tasks"]}
        assert set(by_id) == {"feat-spec", "feat-build", "feat-closed"}
        assert by_id["feat-spec"]["needs_human"] is True
        assert by_id["feat-spec"]["artifacts"]["run_toml"] is not None
        assert "Исходный текст." in by_id["feat-spec"]["artifacts"]["spec_md"]
        assert by_id["feat-build"]["needs_human"] is False
        assert by_id["feat-build"]["stage"] == "build"
        assert [phase["status"] for phase in by_id["feat-build"]["plan"]["phases"]] == ["in progress"]
        assert by_id["feat-closed"]["status"] == "completed"

        # Execute the code served to the dashboard with HTTP and browser edges stubbed.
        script = re.findall(r"<script>(.*?)</script>", html_text, flags=re.S)[-1]
        result = subprocess.run(
            ["node", "--input-type=module", "-e", r"""
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';

const { script, snapshot, baseUrl, patch } = JSON.parse(readFileSync(0, 'utf8'));
function dashboard(search = '', document = {}) {
  let ui, components, mounted, tick, heldStateRequest;
  const requests = [];
  const commitRequests = [];
  const location = new URL('http://127.0.0.1/' + search);
  const navigate = (_, __, url) => { location.href = url; };
  const window = { addEventListener() {} };
  runInNewContext(script, {
    URL, URLSearchParams, document, location, window, history: { pushState: navigate, replaceState: navigate },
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
        json: async () => ({ ...snapshot, tasks: [...snapshot.tasks] }) };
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
    ui, location, requests, commitRequests, tick: () => tick(),
    holdStateRequest() {
      let release;
      heldStateRequest = new Promise(resolve => { release = resolve; });
      return release;
    },
    document(props) { return components.DocumentView.setup(props); },
    openCommit(props) {
      assert.ok(components.CommitView, 'ui#commit-inspection: recorded commits open a patch view');
      const drawer = components.CommitView.setup(props);
      return Promise.resolve(mounted()).then(() => drawer);
    },
  };
}
const ids = (list) => Array.from(list.value, (task) => task.id);
const { ui, location, requests, tick } = dashboard();
await ui.pollState();
assert.equal(ui.task.value, null, 'ui#cockpit-layout: project opens on the overview');
assert.deepEqual(ids(ui.waitingTasks), ['feat-spec']);
assert.deepEqual(ids(ui.runningTasks), ['feat-build']);
assert.deepEqual(ids(ui.archiveTasks), ['feat-closed']);
assert.equal(ui.showArchive.value, false, 'Completed starts collapsed while work is active');
for (const status of ['merged', 'cancelled']) {
  snapshot.tasks.push({ id: status, status, stage: 'finish', needs_human: true });
}
await ui.pollState();
assert.deepEqual(ids(ui.archiveTasks), ['feat-closed', 'merged', 'cancelled']);

ui.selectTask('feat-build');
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

snapshot.tasks.find(task => task.id === 'feat-build').rounds_count = 1;
const directRun = dashboard('?task=feat-build');
const direct = directRun.ui;
await direct.pollState();
assert.equal(direct.task.value.id, 'feat-build');
assert.equal(direct.viewedStage.value, 'build');
assert.equal(direct.sidebarMini.value, true);
assert.deepEqual(Array.from(direct.taskStages.value.slice(-4), stage => stage.id),
  ['judge', 'rounds', 'human-gate', 'finish']);
const build = snapshot.tasks.find(task => task.id === 'feat-build');
assert.equal(build.notes[0].text, 'Keep this note — 原文');
assert.equal(build.history[build.stage_history['human-gate'][0]].action, 'human-gate.note.add');
build.history.unshift({ action: 'build.round.start' });
assert.equal(direct.stageState(direct.task.value, 'rounds'), 'current');
build.stage = 'review';
await direct.pollState(true);
assert.equal(direct.task.value.stage, 'review');
assert.equal(direct.viewedStage.value, 'build', 'polling a workflow advance preserves the view');

const commit = dashboard('?task=feat-build');
await commit.ui.pollState();
assert.deepEqual(commit.commitRequests, [], 'ui#commit-inspection: dashboard polling never requests an editor');
const sha = build.plan.phases[0].report.commits[0];
const dialog = { open: false, showModal() { this.open = true; }, close() { this.open = false; } };
commit.ui.taskDialog.value = dialog;
commit.ui.inspectCommit(sha);
assert.equal(commit.ui.selectedCommit.value, sha);
assert.ok(dialog.open);
commit.ui.closePanel();
assert.equal(commit.ui.panel.value, null, 'ui#commit-inspection: closing clears the visible panel immediately');
commit.ui.inspectCommit(sha);
assert.equal(commit.ui.panel.value, 'commit');
const drawer = await commit.openCommit({ taskId: build.id, sha });
assert.equal(drawer.patch.value, patch, 'ui#commit-inspection: the view shows the recorded Git patch verbatim');
assert.deepEqual(commit.commitRequests.map(([, method]) => method), ['GET']);
const download = await fetch(baseUrl + drawer.downloadUrl);
assert.match(download.headers.get('content-disposition'), /\.patch"/);
assert.equal(await download.text(), patch);
await drawer.openEditor();
assert.equal(commit.commitRequests.at(-1)[1], 'POST');
assert.match(drawer.editorMessage.value, /editor is unavailable.*Download the patch/i);
assert.equal(drawer.patch.value, patch, 'ui#commit-inspection: an unavailable editor leaves the patch readable');

const failures = [];
function regression(name, check) {
  try { check(); } catch (error) { failures.push(name + ': ' + error.message); }
}
const body = {};
const heading = {};
let focused = heading;
const railDocument = {
  body,
  get activeElement() { return focused === heading && !imageRail.showArtifactGroups.value ? body : focused; },
};
const imageRail = dashboard('?task=feat-build', railDocument).ui;
const images = Array.from({ length: 6 }, (_, i) => ({ id: 'image-' + i, type: 'image', name: i + '.png' }));
const taskIndex = snapshot.tasks.indexOf(build);
snapshot.tasks[taskIndex] = { ...build, evidence: { ...build.evidence, prototype: images } };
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
snapshot.tasks[taskIndex] = { ...build, evidence: { ...build.evidence, prototype: images.slice(0, 5) } };
await imageRail.pollState();
regression('Cycle 4 D1 [ui#stage-evidence] polling into a flat list transfers focus without changing selection', () => {
  assert.equal(imageRail.showArtifactGroups.value, false);
  assert.equal(imageRail.artifact.value.id, 'image-0');
  assert.equal(railDocument.activeElement, firstRow, 'focus must move to a remaining artifact row');
});
snapshot.tasks[taskIndex] = build;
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
regression('Round 3 [ui#stage-evidence] group mixed evidence without confusing patches and source', () => {
  const originalFiles = build.evidence.review;
  const files = [
    { id: 'shot1', type: 'image', name: 'shot.png', path: 'one/shot.png' },
    { id: 'source', type: 'source', name: 'module.patch', cycle: 1, finding: 'F1', line: 12 },
    { id: 'patch', type: 'text', name: 'changes.PaTcH' },
    { id: 'brief', type: 'markdown', name: 'brief.md' },
    { id: 'shot2', type: 'image', name: 'shot.png', path: 'two/shot.png' },
    { id: 'demo', type: 'html', name: 'demo.html' },
    { id: 'diff', type: 'text', name: 'fix.DIFF' },
    { id: 'hex-file', type: 'text', name: sha },
  ];
  build.evidence.review = files;
  const nextSha = sha.replace(/^./, first => first === 'a' ? 'b' : 'a');
  const cycles = build.review.cycles;
  cycles[0].fixes = [{ report: { commits: [sha, 'artifacts/review/fix.DIFF'] } }];
  cycles.push({ id: 2, fixes: [{ report: { commits: [sha.toUpperCase(), nextSha, sha] } }] });
  try {
    assert.equal(direct.showArtifactGroups?.value, true, 'mixed evidence uses disclosure groups');
    assert.deepEqual(Array.from(direct.artifactGroups.value, group =>
      [group.id, Array.from(group.files, file => file.sha || file.id)]), [
      ['previews', ['demo']],
      ['diffs', ['patch', 'diff', sha, nextSha]],
      ['documents', ['brief']],
      ['source', ['source', 'hex-file']],
      ['images', ['shot1', 'shot2']],
    ]);
    assert.equal(direct.stageArtifacts.value.length, 10, 'each file or unique recorded SHA contributes one row');
    assert.equal(direct.findingFile({ id: 'F1' }), undefined, 'same finding ID in another cycle is not a match');
    direct.reviewCycleId.value = 1;
    assert.equal(direct.findingFile({ id: 'F1' }).line, 12);
    direct.setArtifactGroupOpen('images', false);
    assert.equal(direct.artifactGroupOpen('images'), false);
    direct.selectArtifact(files[4], true);
    assert.equal(direct.artifactGroupOpen('images'), true, 'external selection reveals a hidden group');
    assert.equal(direct.artifact.value.path, 'two/shot.png', 'selection uses identity, not a duplicate name');
    direct.setArtifactGroupOpen('images', false);
    assert.equal(direct.artifact.value.id, 'shot2', 'collapse does not change the selection');
    direct.onStageClick('plan');
    assert.equal(direct.showArtifactGroups.value, false, 'a short homogeneous stage stays flat');
    assert.equal(direct.artifactGroupOpen('images'), true, 'collapse state is stage-local');
    direct.onStageClick('review');
    assert.equal(direct.artifactGroupOpen('images'), false);
    direct.onStageClick('build');
    assert.deepEqual(Array.from(direct.stageArtifacts.value.filter(file => file.sha), file => file.sha), [sha]);
    build.rounds = [{ n: 1, report: { commits: [nextSha] } }];
    direct.onStageClick('rounds');
    assert.deepEqual(Array.from(direct.stageArtifacts.value.filter(file => file.sha), file => file.sha), [nextSha]);
  } finally {
    build.rounds = [];
    direct.onStageClick('review');
    direct.selectArtifact(null);
    direct.reviewCycleId.value = null;
    delete cycles[0].fixes;
    cycles.pop();
    build.evidence.review = originalFiles;
  }
});
regression('D4 [ui#review-and-acceptance] coverage counts current latest results, not attempts', () => {
  assert.equal(direct.reviewCounts.value.passed, 0);
  assert.equal(direct.reviewCounts.value.total, 2);
  assert.equal(direct.reviewCounts.value.missing, 2);
  const checks = build.review.cycles[0].checks;
  checks.push({ cmd: 'scripts/check', head: sha, exit_code: 0 },
    { cmd: 'scripts/check', head: sha, exit_code: 1 }, { cmd: 'scripts/test', head: sha, outcome: 'skipped' });
  assert.equal(direct.reviewCounts.value.passed, 0);
  assert.equal(direct.reviewCounts.value.total, 2);
  assert.equal(direct.reviewCounts.value.missing, 0);
  assert.equal(direct.reviewChecks.value[0].exit_code, 1);
  assert.deepEqual(Array.from(direct.checkHistory.value, check => check.head), [sha, 'old']);
  checks.push({ cmd: 'scripts/check', head: sha, exit_code: 0 });
  assert.equal(direct.reviewCounts.value.passed, 1);
  assert.equal(direct.reviewCounts.value.total, 2);
});
regression('D10 [ui#review-and-acceptance] current checks follow live HEAD, historical checks keep their cycle head', () => {
  const commands = build.review.check_commands;
  const passes = commands.map(cmd => ({ cmd, head: sha, exit_code: 0 }));
  build.stage = 'review';
  build.review.current_head = sha;
  build.review.cycles = [
    { id: 1, head: sha, checks: passes },
    { id: 2, head: sha, checks: passes },
  ];
  assert.equal(direct.reviewCounts.value.passed, 2);
  build.review.current_head = 'new-head';
  assert.equal(direct.reviewCounts.value.passed, 0);
  assert.equal(direct.reviewCounts.value.missing, 2);
  assert.ok(direct.reviewChecks.value.every(check => check.head === 'new-head'));
  assert.equal(direct.checkHistory.value.length, 2);
  direct.reviewCycleId.value = 1;
  assert.equal(direct.reviewCounts.value.passed, 2);
  assert.equal(direct.checkHistory.value.length, 0);
  direct.reviewCycleId.value = 2;
  build.stage = 'judge';
  assert.equal(direct.reviewCounts.value.passed, 2, 'outside active Review use the saved revision');
});
regression('D6 [ui#stage-evidence] manual refresh changes the selected media URL', () => {
  for (const [type, url] of [['html', 'previewUrl'], ['image', 'imageUrl']]) {
    const props = { taskId: build.id, item: { id: 'prototype:demo', type }, refresh: 1 };
    const view = commit.document(props);
    const original = view[url].value;
    props.item = { ...props.item };
    assert.equal(view[url].value, original, 'an unchanged poll must not reload the media');
    props.refresh++;
    assert.notEqual(view[url].value, original, 'a manual refresh must reload the media');
    assert.equal(new URL(view[url].value, baseUrl).searchParams.get('id'), props.item.id);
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
        def _hash_tasks_dir(root: Path) -> str:
            h = hashlib.sha256()
            troot = root / ".runweld" / "tasks"
            for p in sorted(troot.rglob("*")):
                if p.is_file():
                    h.update(str(p.relative_to(troot)).encode())
                    h.update(p.read_bytes())
            return h.hexdigest()

        before_hash = _hash_tasks_dir(repo)
        st3, _h, _b = http_get(f"{base_url}/api/state", {"If-None-Match": etag2})
        assert st3 == 304
        assert _hash_tasks_dir(repo) == before_hash
        assert git_run(["status", "--porcelain"], cwd=repo) == ""

        run_cli(["build", "phase", "done", "1", "feat-build"], cwd=repo, check=True)
        run_cli(["review", "start", "feat-build"], cwd=repo, check=True)
        check_commands = ["scripts/check", "scripts/test"]

        def record_review_checks(head):
            for cmd in check_commands:
                run_cli(["review", "checks", "record", "feat-build", "--cmd", cmd, "--exit", "0", "--head", head],
                        cwd=repo, check=True)

        def review_snapshot(headers=None):
            status, response_headers, body = http_get(f"{base_url}/api/state", headers)
            assert status == 200, "an active Review change invalidates the snapshot"
            task = next(t for t in json.loads(body)["tasks"] if t["id"] == "feat-build")
            assert task["stage"] == "review"
            return task, response_headers

        record_review_checks(sha)
        for stage in ("spec", "plan"):
            draft = tdir_b / f"{stage}.md"
            original = draft.with_name(f"{stage}-draft.md")
            draft.rename(original)
            draft.symlink_to(original.name)
            route = json.loads(run_cli(["next", "feat-build", "--json"], cwd=repo, check=True).stdout)
            assert route["stage"] == "review" and route["review_head"] == sha
            assert not any("review checks record" in action.get("command", "") for action in route["actions"])
            review_task, review_headers = review_snapshot()
            assert review_task["artifacts"][f"{stage}_md"] is None
            assert review_task["next_actions"][0]["summary"].startswith("unavailable-document")
            item = f"{stage}:{stage}.md"
            assert any(f["id"] == item and not f["available"] for f in review_task["evidence"][stage])
            assert http_get(f"{base_url}/api/evidence?task=feat-build&id={item}")[0] == 404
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
        assert review["latest_cycle"]["checks"] == saved_checks, "D13: old receipts stay at their original HEAD"
        assert review_task["artifacts"]["plan_md"] is None
        original.replace(draft)
        review_task, _ = review_snapshot()
        assert [action["command"] for action in review_task["next_actions"]
                if action.get("command", "").startswith("runweld review checks record")] == [
            f'runweld review checks record feat-build --cmd "{cmd}" --exit 0 --head {new_head}'
            for cmd in check_commands
        ]
        draft.rename(original)
        draft.symlink_to(original.name)
        record_review_checks(new_head)
        review_task, _ = review_snapshot()
        review = review_task["review"]
        assert review["current_head"] == review["latest_cycle"]["head"] == new_head
        checks = review["latest_cycle"]["checks"]
        assert checks[:len(saved_checks)] == saved_checks
        assert [(c["cmd"], c["head"], c["exit_code"]) for c in checks[len(saved_checks):]] == [(cmd, new_head, 0) for cmd in check_commands]
        original.replace(draft)
        manifest = tdir_b / "run.toml"
        manifest_bytes = manifest.read_bytes()
        manifest.write_bytes(b"\xff")
        review_task, _ = review_snapshot()
        assert review_task["next_actions"][0]["summary"] == "The task's workflow records are incomplete."
        assert review_task["review"] == review, "D13: a routing error does not hide independent Review metadata"
        manifest.write_bytes(manifest_bytes)

        draft = tdir_a / "spec.md"
        draft.rename(tdir_a / "spec-draft.md")
        draft.symlink_to("spec-draft.md")
        _, _, linked_body = http_get(f"{base_url}/api/state")
        linked_task = next(t for t in json.loads(linked_body)["tasks"] if t["id"] == "feat-spec")
        assert linked_task["artifacts"]["spec_md"] is None, "D12: dashboard does not load a linked draft"
        assert any(f["id"] == "spec:spec.md" and not f["available"] for f in linked_task["evidence"]["spec"])
        assert linked_task["next_actions"][0]["summary"].startswith("unavailable-document")

        for stage, routes in (("grill", ["take", "skip"]), ("prototype", ["skip", "take"])):
            tid = f"ask-{stage}"
            run_cli(["task", "start", tid, "--goal", "Open question",
                     "--grill-route", routes[0], "--prototype-route", routes[1]], cwd=repo, check=True)
            run_cli([stage, "start", tid], cwd=repo, check=True)
            run_cli([stage, "save", tid, "--question", "Keep this exact question?"], cwd=repo, check=True)
        _, _, questions_body = http_get(f"{base_url}/api/state")
        for t in json.loads(questions_body)["tasks"]:
            if t["id"].startswith("ask-"):
                assert "Keep this exact question?" in t["human_prompt"]
                assert t["next_command"].startswith(f"runweld {t['stage']} save "), (
                    "D7 [ui#stage-workspace] show the save command alongside the human question", t["next_actions"])
    finally:
        proc.send_signal(signal.SIGINT)
        rc = proc.wait(timeout=5)
        assert rc == 0, f"expected clean exit 0 on SIGINT, got {rc}"

print("ok")
PY
