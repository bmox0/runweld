import hashlib
import json
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import time
import urllib.error
import unittest
import urllib.request

from cli_helpers import (
    BIN_RUNWELD, clean_env, complete_clarify, git_run, init_state_env, make_repo,
    onboard_repo, run_cli, satisfy_baseline, stop_test_runtime, write_run_contract,
)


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


class UiDashboardTests(unittest.TestCase):
    def test_ui_dashboard_and_api(self):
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

                # 1. Dashboard at `/` + read-only English/style assertions + healthz + 405/404 enforcement
                st, _h, html = http_get(f"{base_url}/")
                assert st == 200
                html_text = html.decode("utf-8")
                assert "runweld-csrf" not in html_text
                assert "/api/events" not in html_text
                assert "EventSource" not in html_text
                assert "oklch(15% 0 0)" in html_text
                assert 'lang="en"' in html_text, "ui#english-interface: the dashboard declares English"
                assert not re.search(r"[\u0400-\u04ff]", html_text), "ui#english-interface: shipped copy is English"
                assert "/vendor/vue.global.prod.js" in html_text
                assert "cdn.tailwindcss.com" not in html_text and "unpkg.com" not in html_text
                assert not re.search(r'<script[^>]+src=["\']https?://', html_text, re.IGNORECASE)
                st_vue, hdrs_vue, vue_js = http_get(f"{base_url}/vendor/vue.global.prod.js")
                assert st_vue == 200 and "javascript" in (hdrs_vue.get("Content-Type") or "").lower()
                assert "immutable" in (hdrs_vue.get("Cache-Control") or "") and b"createApp" in vue_js
                drawer_style = re.search(r"\.task-dialog\s*\{([^}]*)\}", html_text)
                assert drawer_style, "ui#stage-workspace: the dashboard defines a task drawer"
                drawer = {key.strip(): value.strip() for key, value in
                          (rule.split(":", 1) for rule in drawer_style[1].split(";") if rule.strip())}
                assert (drawer.get("position"), drawer.get("top"), drawer.get("right"), drawer.get("height")) == (
                    "fixed", "0", "0", "100%",
                ), "ui#stage-workspace: the task drawer docks on the right at full height"
                # Redesigned 3-column desktop Task workspace & Prototype 4 invariants
                assert ".stages-rail" in html_text and ".stage-vline" in html_text and ".stage-mark.done" in html_text
                assert ".telemetry-rail" in html_text and ".report-shell" in html_text
                assert ".shot-gallery" in html_text and "minmax(220px, 1fr)" in html_text
                assert "reportLightboxPrev()" in html_text and "reportLightboxNext()" in html_text
                assert "openStageBrief(" not in html_text.split("<script>", 1)[0], "no Brief buttons in stage workspace"
                lightbox_tpl = html_text.split("fr-lightbox-backdrop", 1)[1].split("<!-- Floating Phase Graph Popover", 1)[0]
                assert "inline blob" not in lightbox_tpl and "sha256:" not in lightbox_tpl and "mime_type" not in lightbox_tpl, (
                    "lightbox must omit MIME, size, filename, and sha256 clutter"
                )
                # Markdown rendering across Task workspace prose slots (inline & block) + mobile-safe wrapping
                assert ".md-inline" in html_text and "overflow-wrap: anywhere" in html_text
                tpl_head = html_text.split('<div id="app"', 1)[1].rsplit("<script>", 1)[0]
                plan_tpl = tpl_head.split("<!-- STAGE 3: Plan", 1)[1].split("<!-- STAGE 4: Build", 1)[0]
                build_tpl = tpl_head.split("<!-- STAGE 4: Build", 1)[1].split("<!-- STAGE 5: Review", 1)[0]
                review_tpl = tpl_head.split("<!-- STAGE 5: Review", 1)[1].split("<!-- STAGE 6: Judge", 1)[0]
                judge_tpl = tpl_head.split("<!-- STAGE 6: Judge", 1)[1].split("<!-- STAGE 7: Human Gate", 1)[0]
                round_tpl = tpl_head.split("<!-- STAGE 6b: Dynamic Round N -->", 1)[1].split("<!-- STAGE 7: Human Gate", 1)[0]
                hgate_tpl = tpl_head.split("<!-- STAGE 7: Human Gate", 1)[1].split("<!-- STAGE 8: Finish", 1)[0]
                assert ".dag-box.is-round-focus" in html_text and ".dag-dimmed" in html_text and ".dag-round-current" in html_text
                assert "is-round-focus" in round_tpl and "dag-dimmed" in round_tpl and "dag-round-current" in round_tpl
                assert "round-substeps" in round_tpl and "viewedRoundAttempts" in round_tpl
                assert "Open Round {{ r.n }} →" in judge_tpl
                assert 'renderInlineMarkdown(dc.text)' in plan_tpl and "{{ dc.text }}" not in plan_tpl
                assert 'renderInlineMarkdown(p.description || p.report?.became' in plan_tpl
                assert 'renderMarkdown(p.description)' in build_tpl and 'renderInlineMarkdown(d.question)' in build_tpl
                assert 'renderMarkdown(d.answer)' in build_tpl and 'renderInlineMarkdown(dc.text)' in build_tpl
                assert 'renderInlineMarkdown(dc.label)' in review_tpl and 'renderInlineMarkdown(dc.detail)' in review_tpl
                assert 'renderInlineMarkdown(sh.caption, false)' in review_tpl
                assert "{{ dc.label }}" not in review_tpl and "{{ dc.detail }}" not in review_tpl
                assert 'renderInlineMarkdown(c.behavior)' in judge_tpl and 'renderInlineMarkdown(c.why.trim())' in judge_tpl
                assert 'renderInlineMarkdown(r.report?.became' in judge_tpl
                assert 'renderMarkdown(task.goal ||' in hgate_tpl and 'renderInlineMarkdown(c.behavior)' in hgate_tpl
                assert 'renderInlineMarkdown(dc.label)' in hgate_tpl and 'renderInlineMarkdown(dc.detail)' in hgate_tpl
                assert 'renderInlineMarkdown(lim.title)' in hgate_tpl and 'renderInlineMarkdown(lim.detail)' in hgate_tpl
                assert "{{ dc.label }}" not in hgate_tpl and "{{ c.behavior }}" not in hgate_tpl
                assert "{{ ch.cmd }}" in review_tpl and "{{ ch.cmd }}" in hgate_tpl, "commands must stay literal plain code"

                st, _h, hz = http_get(f"{base_url}/healthz")
                assert st == 200 and json.loads(hz)["ok"] is True
                assert http_post(f"{base_url}/api/state") == 405
                assert http_get(f"{base_url}/api/events")[0] == 404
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
                assert data1.get("read_only") is True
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
                complete_clarify("feat-spec", result="Inspect the plan approval in the dashboard.", cwd=repo, state_dir=sdir)
                run_cli(["prototype", "skip", "feat-spec", "--by", "Oleg", "--words", "none"], cwd=repo, state_dir=sdir, check=True)
                run_cli(["spec", "start", "feat-spec"], cwd=repo, state_dir=sdir, check=True)
                (tdir_a / "spec.md").write_text("# Spec\n\n## Why\nИсходный текст.\n\n## Spec\nnone\n", encoding="utf-8")
                run_cli(["spec", "check", "feat-spec"], cwd=repo, state_dir=sdir, check=True)
                run_cli(["plan", "start", "feat-spec"], cwd=repo, state_dir=sdir, check=True)
                (tdir_a / "plan.md").write_text("# Spec Plan\n\n## Phases\n\n### Phase 1: Work\nTerritory: src/app.py\nWaits: none\n\n## Done\n\n1. Done — you check\n", encoding="utf-8")
                local_check = "ruff check src/app.py"
                write_run_contract(tdir_a, phase_checks={"1": [local_check]})
                run_cli(["plan", "compile", "feat-spec"], cwd=repo, state_dir=sdir, check=True)
                (tdir_a / "summary.md").write_text("Plan awaiting approval.\n", encoding="utf-8")
                satisfy_baseline("feat-spec", cwd=repo, state_dir=sdir)

                b = json.loads(
                    run_cli(
                        ["task", "start", "feat-build", "--goal", "Cruising in build", "--json"],
                        cwd=repo,
                        state_dir=sdir,
                        check=True,
                    ).stdout
                )
                tdir_b = Path(b["task_dir"])
                complete_clarify("feat-build", result="Record a greeting change and inspect its phase.", cwd=repo, state_dir=sdir)
                run_cli(["prototype", "skip", "feat-build", "--by", "Oleg", "--words", "none"], cwd=repo, state_dir=sdir, check=True)
                run_cli(["spec", "start", "feat-build"], cwd=repo, state_dir=sdir, check=True)
                (tdir_b / "spec.md").write_bytes((tdir_a / "spec.md").read_bytes())
                run_cli(["spec", "check", "feat-build"], cwd=repo, state_dir=sdir, check=True)
                run_cli(["plan", "start", "feat-build"], cwd=repo, state_dir=sdir, check=True)
                (tdir_b / "plan.md").write_text("# Build\n\n## Phases\n\n### Phase 1: Work\nTerritory: src/app.py\nWaits: none\n\n## Done\n\n1. Done — you check\n", encoding="utf-8")
                write_run_contract(tdir_b, phase_checks={"1": [local_check]})
                run_cli(["plan", "compile", "feat-build"], cwd=repo, state_dir=sdir, check=True)
                (tdir_b / "summary.md").write_text("One phase.\n", encoding="utf-8")
                satisfy_baseline("feat-build", cwd=repo, state_dir=sdir)
                rev = json.loads(run_cli(["plan", "review", "feat-build", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)["revision"]
                run_cli(["plan", "approve", "feat-build", "--revision", rev, "--by", "Oleg", "--words", "go"], cwd=repo, state_dir=sdir, check=True)
                run_cli(["build", "phase", "start", "1", "feat-build"], cwd=repo, state_dir=sdir, check=True)
                tree = Path(b["worktree"])
                (tree / "src" / "app.py").write_text("def greet():\n    return '原文'\n", encoding="utf-8")
                git_run(["commit", "-am", "原文: Record the greeting"], cwd=tree)
                sha = git_run(["rev-parse", "HEAD"], cwd=tree)
                patch = subprocess.check_output(["git", "show", "--no-color", sha], cwd=tree, env=clean_env()).decode()
                run_cli(["build", "phase", "report", "1", "feat-build", "--became", "Recorded greeting.",
                         "--commit", sha, "--check", local_check, "passed"], cwd=repo, state_dir=sdir, check=True)
                run_cli(["human-gate", "note", "add", "feat-build", "--text", "Keep this note — 原文",
                         "--cause", "feel-ui"], cwd=repo, state_dir=sdir, check=True)

                run_cli(
                    ["task", "start", "feat-closed", "--goal", "Cancelled during discovery", "--json"],
                    cwd=repo, state_dir=sdir, check=True,
                )
                run_cli(
                    ["task", "cancel", "feat-closed", "--by", "Oleg", "--reason", "Scope changed"],
                    cwd=repo, state_dir=sdir, env={"RUNWELD_HC_BIN": "/nonexistent-hc"}, check=True,
                )
                run_cli(["daemon", "stop"], cwd=repo, state_dir=sdir, check=False)

                # Also start a task in the second project (`personal/other-app`)
                run_cli(["task", "start", "other-task", "--goal", "Second project task", "--json"], cwd=repo2, state_dir=sdir, check=True)

                # Old ETag now yields fresh 200 with all multi-project tasks accurately classified
                st2, hdrs2, body2 = http_get(f"{base_url}/api/state", {"If-None-Match": etag1})
                assert st2 == 200
                etag2 = hdrs2.get("ETag")
                assert etag2 and etag2 != etag1
                data2 = json.loads(body2)
                assert data2.get("read_only") is True
                work_proj = next(p for p in data2["projects"] if p["key"] == "work/project")
                by_id = {t["id"]: t for t in work_proj["tasks"]}
                assert set(by_id) == {"feat-spec", "feat-build", "feat-closed"}
                assert by_id["feat-spec"]["needs_human"] is True
                assert by_id["feat-spec"]["state"] == "waiting"
                assert by_id["feat-spec"]["artifacts"]["run_toml"] is not None
                assert "Исходный текст." in by_id["feat-spec"]["artifacts"]["spec_md"]
                assert by_id["feat-build"]["needs_human"] is False
                assert by_id["feat-build"]["state"] == "idle"
                assert by_id["feat-build"]["stage"] == "build"
                assert [phase["status"] for phase in by_id["feat-build"]["plan"]["phases"]] == ["in progress"]
                assert by_id["feat-closed"]["status"] == "cancelled"
                assert by_id["feat-closed"]["state"] == "cancelled"
                assert by_id["feat-closed"]["stage"] == "clarify"
                assert by_id["feat-closed"]["attempts"] == []
                assert any(item["project_key"] == "work/project" and item["task_id"] == "feat-spec" for item in data2["needs_human"])
                other_proj = next(p for p in data2["projects"] if p["key"] == "personal/other-app")
                assert [t["id"] for t in other_proj["tasks"]] == ["other-task"]

                # Execute the code served to the dashboard with HTTP and browser edges stubbed.
                script = re.findall(r"<script>(.*?)</script>", html_text, flags=re.S)[-1]
                catalog_status, _, catalog_body = http_get(f"{base_url}/api/task/evidence?project=work%2Fproject&task=feat-build")
                assert catalog_status == 200
                by_id["feat-build"]["evidence"] = json.loads(catalog_body)["evidence"]
                result = subprocess.run(
                    ["node", "--input-type=module", "-e", r"""
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';

const { script, snapshot, baseUrl, patch } = JSON.parse(readFileSync(0, 'utf8'));
const workProj = snapshot.projects.find(p => p.key === 'work/project');

function dashboard(search = '', document = {}, fixture = {}) {
  let ui, components, mounted, heldStateRequest;
  let nextTimerId = 1;
  let setIntervalCalls = 0;
  const timers = new Map();
  const requests = [];
  const catalogRequests = [];
  const commitRequests = [];
  const mutatingRequests = [];
  const copied = [];
  const browserNotifications = [];
  const storage = new Map();
  const localStorage = {
    getItem: (k) => (storage.has(String(k)) ? storage.get(String(k)) : null),
    setItem: (k, v) => { storage.set(String(k), String(v)); },
    removeItem: (k) => { storage.delete(String(k)); },
  };
  if (!('addEventListener' in document)) document.addEventListener = () => {};
  if (!('removeEventListener' in document)) document.removeEventListener = () => {};
  if (!('querySelector' in document)) document.querySelector = () => null;
  if (!('documentElement' in document)) document.documentElement = { dataset: {} };
  const location = new URL('http://127.0.0.1/' + search);
  const navigate = (_, __, url) => { location.href = url; };
  class FakeNotification {
    static permission = 'default';
    static async requestPermission() {
      FakeNotification.permission = 'granted';
      return 'granted';
    }
    constructor(title, opts) { browserNotifications.push({ title, opts }); }
  }
  const window = { addEventListener() {}, removeEventListener() {}, Notification: FakeNotification };
  const navigator = { clipboard: { writeText: async (text) => { copied.push(String(text)); } } };
  const setTimeoutStub = (fn, delay = 0) => {
    const id = nextTimerId++;
    timers.set(id, { fn, delay });
    return id;
  };
  const clearTimeoutStub = (id) => { timers.delete(id); };
  const setIntervalStub = (fn, delay = 0) => {
    setIntervalCalls++;
    return setTimeoutStub(fn, delay);
  };
  const clearIntervalStub = (id) => { clearTimeoutStub(id); };
  const flush = async () => {
    for (let i = 0; i < 10; i++) await Promise.resolve();
  };
  const tick = async () => {
    const pending = Array.from(timers.entries());
    timers.clear();
    for (const [, entry] of pending) {
      await Promise.resolve(entry.fn());
    }
    await flush();
  };
  const provided = new Map();
  const helpers = runInNewContext(
    script + '\n;({ splitRows: typeof splitCommitRows === "function" ? splitCommitRows : null, resolveTaskMarkdownTarget: typeof resolveTaskMarkdownTarget === "function" ? resolveTaskMarkdownTarget : null });',
    {
    URL, URLSearchParams, TextDecoder, Headers, AbortController, console,
    document, location, window, navigator, localStorage, Notification: FakeNotification,
    history: { pushState: navigate, replaceState: navigate },
    setTimeout: setTimeoutStub,
    clearTimeout: clearTimeoutStub,
    setInterval: setIntervalStub,
    clearInterval: clearIntervalStub,
    fetch: async (path, options) => {
      const method = String(options?.method || 'GET').toUpperCase();
      if (method !== 'GET' && method !== 'HEAD') {
        mutatingRequests.push([path, method]);
      }
      if (path !== '/api/state') {
        if (String(path).startsWith('/api/task/evidence?')) {
          catalogRequests.push(String(path));
          return { status: 200, ok: true, headers: new Headers(), json: async () => ({ evidence: fixture.evidence || {} }) };
        }
        if (String(path).startsWith('/api/commit')) {
          commitRequests.push([path, method]);
        }
        return fetch(baseUrl + path, { ...options, headers: { ...(options?.headers || {}), Origin: baseUrl } });
      }
      requests.push(options?.headers || {});
      const held = heldStateRequest;
      heldStateRequest = null;
      if (held) await held;
      const headers = new Headers({ETag: '"fixture"', 'X-Runweld-Snapshot-At': '2026-12-21T08:00:00Z'});
      if (fixture.stale) headers.set('X-Runweld-Snapshot-Stale', 'true');
      return { status: fixture.stale ? 304 : 200, ok: !fixture.stale, headers,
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
      provide: (key, val) => { provided.set(key, val); },
      inject: (key, fallback = undefined) => (provided.has(key) ? provided.get(key) : fallback),
    },
  });
  const splitRows = helpers.splitRows;
  const resolveTaskMarkdownTarget = helpers.resolveTaskMarkdownTarget;
  mounted();
  return {
    ui, location, requests, catalogRequests, commitRequests, mutatingRequests, copied, browserNotifications, splitRows, resolveTaskMarkdownTarget,
    flush, tick,
    setIntervalCalls: () => setIntervalCalls,
    hasPendingTimer: () => timers.size > 0,
    nextPollDelay: () => Array.from(timers.values()).at(-1)?.delay,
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
const run0 = dashboard('?project=work%2Fproject');
const { ui, location, requests, tick } = run0;
await run0.flush();
await ui.pollState();
assert.equal(run0.setIntervalCalls(), 0, 'polling must use setTimeout + clearTimeout, not setInterval');
assert.deepEqual(run0.mutatingRequests, [], 'read-only dashboard must never issue mutating requests');
assert.equal(ui.task.value, null, 'ui#cockpit-layout: project opens on the overview');
assert.deepEqual(run0.catalogRequests, [], 'ui#bounded-observation project overview never loads task catalogs');
assert.equal(ui.selectedProjectKey.value, 'work/project');
assert.deepEqual(ids(ui.waitingTasks), ['feat-spec']);
assert.deepEqual(ids(ui.runningTasks), [], 'no live process means runningTasks is empty');
assert.deepEqual(ids(ui.blockedTasks), []);
assert.deepEqual(ids(ui.idleTasks), ['feat-build']);
assert.deepEqual(ids(ui.completedTasks), []);
assert.deepEqual(ids(ui.cancelledTasks), ['feat-closed']);
assert.deepEqual(ids(ui.archiveTasks), ['feat-closed']);
assert.equal(ui.showArchive.value, false, 'Completed starts collapsed while work is active');

const extraStatusTasks = [
  { id: 'live-worker', uid: 'work/project:live-worker', project_key: 'work/project', status: 'active', state: 'running', is_running: true, is_blocked: false, stage: 'build', needs_human: false },
  { id: 'stuck-task', uid: 'work/project:stuck-task', project_key: 'work/project', status: 'active', state: 'blocked', is_running: false, is_blocked: true, stage: 'build', needs_human: false },
  { id: 'merged', uid: 'work/project:merged', project_key: 'work/project', status: 'merged', state: 'completed', stage: 'finish', needs_human: true },
  { id: 'cancelled', uid: 'work/project:cancelled', project_key: 'work/project', status: 'cancelled', state: 'cancelled', stage: 'finish', needs_human: true },
];
workProj.tasks.push(...extraStatusTasks);
await ui.pollState();
assert.deepEqual(ids(ui.waitingTasks), ['feat-spec']);
assert.deepEqual(ids(ui.runningTasks), ['live-worker']);
assert.deepEqual(ids(ui.blockedTasks), ['stuck-task']);
assert.deepEqual(ids(ui.idleTasks), ['feat-build']);
assert.deepEqual(new Set(ids(ui.activeTasks)), new Set(['feat-spec', 'live-worker', 'stuck-task', 'feat-build']));
assert.deepEqual(ids(ui.completedTasks), ['merged']);
assert.deepEqual(ids(ui.cancelledTasks), ['feat-closed', 'cancelled']);
assert.deepEqual(ids(ui.archiveTasks), ['feat-closed', 'merged', 'cancelled']);
assert.equal(ui.taskState(extraStatusTasks[0]), 'running');
assert.equal(ui.taskState(extraStatusTasks[1]), 'blocked');
assert.equal(ui.taskState(extraStatusTasks[2]), 'completed');
assert.equal(ui.taskState(extraStatusTasks[3]), 'cancelled');
workProj.tasks.splice(workProj.tasks.length - extraStatusTasks.length, extraStatusTasks.length);
await ui.pollState();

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
ui.onStageClick('plan');
assert.equal(ui.viewedStage.value, 'plan');
assert.equal(ui.task.value.stage, 'build', 'ui#stage-workspace: browsing does not advance the task');
assert.equal(ui.planExecutionSettings.value.find(s => s.label === 'Workspace')?.value, 'worktree');
assert.equal(ui.planExecutionSettings.value.find(s => s.label === 'Integration')?.value, 'ff-only → main');
assert.equal(ui.stageState(ui.task.value, 'prototype'), 'skipped');
assert.equal(ui.stageState(ui.task.value, 'finish'), 'upcoming');
ui.toggleRefresh();
const requestCount = requests.length;
await tick();
assert.equal(requests.length, requestCount, 'Pause stops automatic fetches');
await ui.pollState(true);
assert.equal(requests.length, requestCount + 1, 'Manual refresh works while paused');
assert.equal(ui.viewedStage.value, 'plan', 'Refresh preserves a selected stage');
ui.toggleRefresh();
await tick();
assert.equal(requests.at(-1)['If-None-Match'], '"fixture"');
ui.selectTask('');
assert.equal(ui.task.value, null);
assert.equal(location.searchParams.has('task'), false);

const visibilityListeners = new Map();
const visibilityDocument = {
  hidden: false,
  addEventListener(name, fn) { visibilityListeners.set(name, fn); },
};
const catalogOptions = { evidence: { plan: [{ id: 'plan:plan.md', name: 'plan.md' }] } };
const visibilityRun = dashboard('?project=work%2Fproject&task=feat-spec', visibilityDocument, catalogOptions);
await visibilityRun.ui.pollState(true);
assert.equal(visibilityRun.nextPollDelay(), 5000, 'ui#bounded-observation polls visible tabs every five seconds');
assert.equal(new URL(visibilityRun.catalogRequests[0], baseUrl).searchParams.get('task'), 'feat-spec');
assert.equal(visibilityRun.ui.task.value.evidence.plan[0].id, 'plan:plan.md');
visibilityDocument.hidden = true;
visibilityListeners.get('visibilitychange')();
const hiddenRequests = visibilityRun.requests.length;
await visibilityRun.tick();
assert.equal(visibilityRun.requests.length, hiddenRequests, 'ui#bounded-observation hidden tabs stop polling');
visibilityDocument.hidden = false;
catalogOptions.stale = true;
visibilityListeners.get('visibilitychange')();
await visibilityRun.flush();
assert.equal(visibilityRun.requests.length, hiddenRequests + 1, 'ui#bounded-observation returning to a tab refreshes immediately');
assert.equal(visibilityRun.ui.task.value.id, 'feat-spec');
assert.equal(visibilityRun.ui.snapshotAt.value, '2026-12-21T08:00:00Z');
assert.match(visibilityRun.ui.snapshotWarning.value, /refresh failed/i);

const queueFixture = workProj.tasks.find(task => task.id === 'feat-build');
const previousQueueState = queueFixture.state;
queueFixture.state = 'queued';
const queueView = dashboard('?project=work%2Fproject').ui;
await queueView.pollState();
queueView.statusFilter.value = 'queued';
assert.deepEqual(Array.from(queueView.visibleActiveSections.value, section => section.key), ['queued']);
assert.equal(queueView.queuedProjectsCount.value, 1, 'ui#cockpit-layout-and-navigation: Queued filter counts projects');
assert.ok(queueView.activeTasks.value.some(t => t.id === queueFixture.id));
assert.ok(queueView.archiveTasks.value.every(t => t.id !== queueFixture.id));
queueFixture.state = previousQueueState;

workProj.tasks.find(task => task.id === 'feat-build').rounds_count = 1;
const directRun = dashboard('?project=work%2Fproject&task=feat-build');
const direct = directRun.ui;
await directRun.flush();
await direct.pollState();
assert.equal(direct.task.value.id, 'feat-build');
assert.equal(direct.viewedStage.value, 'build');
assert.equal(direct.sidebarMini.value, true);
assert.deepEqual(Array.from(direct.taskStages.value, stage => stage.id),
  ['clarify', 'prototype', 'plan', 'build', 'review', 'judge', 'human-gate', 'finish'],
  'ui#stage-workspace-and-evidence: 8-stage vertical stepper omits separate rounds tab even when rounds exist');
const build = workProj.tasks.find(task => task.id === 'feat-build');
assert.equal(build.notes[0].text, 'Keep this note — 原文');
assert.equal(build.history[build.stage_history['human-gate'][0]].action, 'human-gate.note.add');
assert.equal(direct.normalizeStageId('rounds'), 'judge');
build.stage = 'review';
await direct.pollState(true);
assert.equal(direct.task.value.stage, 'review');
assert.equal(direct.viewedStage.value, 'build', 'polling a workflow advance preserves the view');

const commit = dashboard('?project=work%2Fproject&task=feat-build');
await commit.flush();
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
let imageRail;
const railDocument = {
  body,
  get activeElement() { return focused === heading && !imageRail?.showArtifactGroups?.value ? body : focused; },
};
const imageRailRun = dashboard('?project=work%2Fproject&task=feat-build', railDocument);
imageRail = imageRailRun.ui;
await imageRailRun.flush();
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
  for (const stage of ['review', 'judge', 'human-gate']) assert.equal(direct.stageState(build, stage), 'prior', stage);
  assert.equal(direct.stageState(build, 'finish'), 'upcoming');
  const prevAcceptance = build.human_gate?.acceptance;
  build.human_gate = { ...(build.human_gate || {}), acceptance: { by: 'Oleg' } };
  try {
    assert.equal(direct.stageState(build, 'human-gate'), 'done');
  } finally {
    if (prevAcceptance === undefined) delete build.human_gate.acceptance;
    else build.human_gate.acceptance = prevAcceptance;
  }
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

// Stage 2 Regression 1: Single-flight slow polling applies 10 of 10 sequential delayed updates
const slowRun = dashboard('?project=work%2Fproject');
await slowRun.flush();
assert.equal(slowRun.setIntervalCalls(), 0);
const origBuildGoal = build.goal;
let slowApplied = 0;
try {
  for (let step = 1; step <= 10; step++) {
    const release = slowRun.holdStateRequest();
    const expectedGoal = `Slow delayed update #${step}`;
    build.goal = expectedGoal;
    const beforeReqCount = slowRun.requests.length;
    const inflight = slowRun.ui.pollState(false);
    // Overlapping automatic poll while previous poll is still held MUST be skipped (single-flight)
    await slowRun.ui.pollState(false);
    assert.equal(slowRun.requests.length, beforeReqCount + 1, `step ${step}: overlapping automatic poll must be skipped`);
    release();
    await inflight;
    await slowRun.flush();
    const updatedTask = slowRun.ui.allTasks.value.find(t => t.id === 'feat-build');
    assert.equal(updatedTask?.goal, expectedGoal, `step ${step}: delayed poll update must apply`);
    slowApplied++;
  }
} finally {
  build.goal = origBuildGoal;
}
regression('Stage 2 [ui#polling] single-flight slow polling applies all 10 of 10 delayed updates', () => {
  assert.equal(slowApplied, 10);
});

// Stage 2 Regression 2: State-diff notifications for waiting & blocked transitions + dismissNotification
const notifWaitBase = {
  ...build,
  id: 'notif-wait',
  uid: 'work/project:notif-wait',
  stage: 'plan',
  status: 'active',
  state: 'idle',
  is_running: false,
  is_blocked: false,
  needs_human: false,
};
const notifBlockBase = {
  ...build,
  id: 'notif-block',
  uid: 'work/project:notif-block',
  stage: 'build',
  status: 'active',
  state: 'running',
  is_running: true,
  is_blocked: false,
  needs_human: false,
};
const idxWait = workProj.tasks.push(notifWaitBase) - 1;
const idxBlock = workProj.tasks.push(notifBlockBase) - 1;
try {
  const notifRun = dashboard('?project=work%2Fproject');
  await notifRun.flush();
  assert.equal(typeof notifRun.ui.toggleNotifications, 'function');
  assert.ok('value' in notifRun.ui.notificationsEnabled);
  assert.equal(notifRun.ui.notifications.value.length, 0, 'initial baseline poll must not emit spurious notifications');

  workProj.tasks[idxWait] = {
    ...notifWaitBase,
    state: 'waiting',
    needs_human: true,
    checkpoint: 'plan-approval',
    state_reason: 'Plan ready for approval',
  };
  workProj.tasks[idxBlock] = {
    ...notifBlockBase,
    state: 'blocked',
    is_running: false,
    is_blocked: true,
    state_reason: 'Mandatory check failed',
  };
  await notifRun.ui.pollState();
  await notifRun.flush();

  const notifs = Array.from(notifRun.ui.notifications.value);
  regression('Stage 2 [ui#notifications] state-diff records waiting and blocked transitions and dismissNotification clears them', () => {
    assert.ok(notifs.length >= 2, `expected at least 2 notifications, got ${JSON.stringify(notifs)}`);
    assert.ok(notifs.some(n => JSON.stringify(n).includes('notif-wait')), `missing waiting notification in ${JSON.stringify(notifs)}`);
    assert.ok(notifs.some(n => JSON.stringify(n).includes('notif-block')), `missing blocked notification in ${JSON.stringify(notifs)}`);
    while (notifRun.ui.notifications.value.length > 0) {
      const before = notifRun.ui.notifications.value.length;
      const head = notifRun.ui.notifications.value[0];
      notifRun.ui.dismissNotification(head?.id ?? 0);
      assert.equal(notifRun.ui.notifications.value.length, before - 1, 'dismissNotification must remove notification');
    }
    assert.equal(notifRun.ui.notifications.value.length, 0);
  });

  await notifRun.ui.copyCommand('runweld approve notif-wait --revision rev123');
  assert.ok(notifRun.copied.includes('runweld approve notif-wait --revision rev123'), 'copyCommand writes CLI command to clipboard');
} finally {
  workProj.tasks.splice(idxWait, 2);
}

// Stage 2 Regression 3: Revision-bound taskApprovalCommand for plan & human-gate
regression('Stage 2 [ui#read-only] taskApprovalCommand binds plan and human-gate revisions', () => {
  const planCmd = ui.taskApprovalCommand({
    id: 'demo-plan',
    project_key: 'work/project',
    factory: 'work',
    project_slug: 'project',
    stage: 'plan',
    status: 'active',
    state: 'waiting',
    needs_human: true,
    plan: { review_revision: 'rev123' },
    human_gate: {},
  });
  assert.match(planCmd, /^runweld approve\b/);
  assert.ok(planCmd.includes('demo-plan'), `expected task id in ${planCmd}`);
  assert.ok(planCmd.includes('--revision rev123'), `expected --revision rev123 in ${planCmd}`);

  const hgCmd = ui.taskApprovalCommand({
    id: 'demo-hg',
    project_key: 'work/project',
    factory: 'work',
    project_slug: 'project',
    stage: 'human-gate',
    status: 'active',
    state: 'waiting',
    needs_human: true,
    plan: {},
    human_gate: { page: { revision: 'pg456' } },
  });
  assert.match(hgCmd, /^runweld approve\b/);
  assert.ok(hgCmd.includes('demo-hg'), `expected task id in ${hgCmd}`);
  assert.ok(hgCmd.includes('--revision pg456'), `expected --revision pg456 in ${hgCmd}`);
});

// Dogfooding Batch Item #3 + #10: resolveTaskMarkdownTarget & DocumentView relative/absolute task links + images
regression('Item #3/#10 [ui#stage-evidence] resolveTaskMarkdownTarget and DocumentView resolve relative and task_dir paths safely', () => {
  assert.equal(typeof commit.resolveTaskMarkdownTarget, 'function', 'resolveTaskMarkdownTarget must be exposed');
  const mdTask = {
    id: build.id,
    project_key: 'work/project',
    task_dir: build.task_dir,
    worktree: build.worktree,
    evidence: {
      prototype: [
        { id: 'prototype:artifacts/prototypes/demo.html', path: 'artifacts/prototypes/demo.html', name: 'demo.html', type: 'html', available: true },
      ],
      review: [
        { id: 'review:artifacts/case-1.png', path: 'artifacts/case-1.png', name: 'case-1.png', type: 'image', available: true },
      ],
    },
  };
  const planRes = commit.resolveTaskMarkdownTarget('plan.md', mdTask);
  assert.equal(planRes?.kind, 'nav');
  assert.equal(planRes?.nav, 'plan:full');
  const specRes = commit.resolveTaskMarkdownTarget('spec.md', mdTask);
  assert.equal(specRes?.kind, 'nav');
  assert.equal(specRes?.nav, 'plan:spec');
  const htmlRes = commit.resolveTaskMarkdownTarget('artifacts/prototypes/demo.html', mdTask);
  assert.equal(htmlRes?.kind, 'evidence-html');
  assert.match(htmlRes?.href || '', /^\/api\/evidence\?.*view=preview/);
  const relImgRes = commit.resolveTaskMarkdownTarget('artifacts/case-1.png', mdTask);
  assert.equal(relImgRes?.kind, 'evidence-image');
  assert.match(relImgRes?.src || '', /^\/api\/evidence\?.*view=image/);
  const absImgRes = commit.resolveTaskMarkdownTarget(mdTask.task_dir + '/artifacts/case-1.png', mdTask);
  assert.equal(absImgRes?.kind, 'evidence-image');
  assert.equal(absImgRes?.id, 'review:artifacts/case-1.png');
  assert.equal(commit.resolveTaskMarkdownTarget('javascript:alert(1)', mdTask), null);
  assert.equal(commit.resolveTaskMarkdownTarget('../escape.txt', mdTask), null);
  assert.equal(commit.resolveTaskMarkdownTarget('/etc/passwd', mdTask), null);

  const docView = commit.document({ projectKey: 'work/project', taskId: build.id, task: mdTask, item: { type: 'markdown' } });
  docView.content.value = [
    'See [Plan](plan.md), [Spec](spec.md), and [Demo](artifacts/prototypes/demo.html).',
    '![Shot Rel](artifacts/case-1.png)',
    `![Shot Abs](${mdTask.task_dir}/artifacts/case-1.png)`,
    '[Bad](javascript:alert(1)) and [Escape](../escape.txt)',
  ].join('\n\n');
  const html = docView.rendered.value;
  assert.ok(html.includes('data-rw-nav="plan:full"'), html);
  assert.ok(html.includes('data-rw-nav="plan:spec"'), html);
  assert.ok(html.includes('view=preview'), html);
  assert.ok(html.includes('<img src="/api/evidence?') && html.includes('alt="Shot Rel"'), html);
  assert.ok(html.includes('alt="Shot Abs"'), html);
  assert.ok(!/href="javascript:/i.test(html), html);
  assert.ok(!/href="[^"]*\.\.\/escape/i.test(html), html);
});

// Dogfooding Batch Item #12: finish.landed_commit fixture resolves via landedCommit on Finish stage
const landedFixture = {
  ...build,
  id: 'feat-landed-vm',
  uid: 'work/project:feat-landed-vm',
  stage: 'finish',
  status: 'merged',
  state: 'completed',
  finish: {
    how: 'ff-only',
    target: 'main',
    merged_commit: sha,
    merged_at: '2026-12-13T19:00:00Z',
    landed_commit: {
      sha,
      short_sha: sha.slice(0, 8),
      subject: 'feat: squashed landing commit',
      body: 'Includes full squashed summary.',
      message: 'feat: squashed landing commit\n\nIncludes full squashed summary.',
      added: 12,
      removed: 3,
      files: 2,
      merged: true,
    },
  },
};
const idxLanded = workProj.tasks.push(landedFixture) - 1;
try {
  await ui.pollState();
  ui.selectTask('work/project', 'feat-landed-vm');
  regression('Item #12 [ui#finish] finish.landed_commit exposes squashed landed commit metadata in dashboard VM', () => {
    const lc = ui.landedCommit?.value;
    assert.ok(lc, 'landedCommit computed must be populated when finish.landed_commit exists');
    assert.equal(lc.sha, sha);
    assert.equal(lc.subject, 'feat: squashed landing commit');
    assert.equal(lc.body, 'Includes full squashed summary.');
    assert.equal(lc.added, 12);
    assert.equal(lc.removed, 3);
    assert.equal(lc.files, 2);
    assert.equal(lc.merged, true);
  });
} finally {
  ui.selectTask('');
  workProj.tasks.splice(idxLanded, 1);
  await ui.pollState();
}

// Pipeline UI alignment regressions: plan readiness/questions/QA, staged external plan import,
// scout reports + handoff + revision snapshots, logic prototypes, Run Files spec tab, and role hints.
const pipelineFixture = {
  ...workProj.tasks[0],
  id: 'feat-pipeline-ui',
  uid: 'work/project:feat-pipeline-ui',
  stage: 'plan',
  status: 'active',
  state: 'waiting',
  checkpoint: 'plan-questions',
  needs_human: true,
  next_command: 'runweld run feat-pipeline-ui --message "<your reply>"',
  discovery: {
    clarify: { status: 'done', qa: [], questions: [] },
    prototype: {
      status: 'active',
      qa: [{ question: 'Use state machine?', answer: 'Yes' }],
      questions: [{ question: 'Prefer CLI or Markdown flow?', context: 'Logic prototype comparison', options: ['CLI', 'Markdown'] }],
    },
    bug: {},
  },
  spec: { status: 'checked', none: false },
  plan: {
    title: 'Pipeline UI Fixture',
    status: 'active',
    readiness: 'draft',
    ready_for_approval: false,
    review_revision: null,
    questions: [
      { question: 'Should invite links expire after 24h?', context: 'Security vs UX', options: ['24h', '7d'] },
    ],
    qa: [{ question: 'Resend allowed?', answer: 'Yes, invalidate old token.' }],
    imported: {
      source_name: 'external-plan.md',
      format_compliant: false,
      at: '2026-12-17T08:00:00Z',
      processed: false,
      has_spec: true,
      has_summary: false,
    },
    revisions: [
      {
        revision: 'rev1234567890abc',
        at: '2026-12-17T08:05:00Z',
        by: 'Oleg',
        planner_executor: { provider: 'codex', model: 'gpt-5.4', effort: 'high' },
      },
      {
        revision: 'rev9999999999new',
        at: '2026-12-17T09:15:00Z',
        by: 'Oleg',
        planner_executor: { provider: 'codex', model: 'gpt-5.4', effort: 'high' },
      },
    ],
    phases: [],
    done_cases: [],
    approved: null,
  },
  evidence: {
    plan: [
      { id: 'plan:spec.md', stage: 'plan', name: 'spec.md', path: 'spec.md', type: 'markdown', available: true },
      { id: 'plan:run.toml', stage: 'plan', name: 'run.toml', path: 'run.toml', type: 'text', available: true },
      { id: 'plan:imported/plan.md', stage: 'plan', name: 'plan.md', path: 'imported/plan.md', type: 'markdown', available: true },
      { id: 'plan:handoff.md', stage: 'plan', name: 'handoff.md', path: 'handoff.md', type: 'markdown', available: true },
      { id: 'plan:briefs/scout-auth.md', stage: 'plan', name: 'scout-auth.md', path: 'briefs/scout-auth.md', type: 'markdown', available: true },
      { id: 'plan:revisions/rev1234567890abc/plan.md', stage: 'plan', name: 'plan.md', path: 'revisions/rev1234567890abc/plan.md', type: 'markdown', available: true },
    ],
    prototype: [
      { id: 'prototype:artifacts/state-machine.md', stage: 'prototype', name: 'state-machine.md', path: 'artifacts/state-machine.md', type: 'markdown', primary: true, available: true },
    ],
  },
};
const idxPipeline = workProj.tasks.push(pipelineFixture) - 1;
try {
  await ui.pollState();
  ui.selectTask('work/project', 'feat-pipeline-ui');
  regression('[ui#revision-bound-approvals] Plan view exposes readiness, open questions, QA, staged import, scouts, handoff, revisions, logic prototype, and Run Files spec tab', () => {
    assert.equal(ui.checkpointLabel(pipelineFixture), 'Plan questions');
    assert.equal(ui.checkpointLabel({ stage: 'plan', checkpoint: 'plan-import' }), 'Review imported plan');
    assert.match(ui.waitingStripText.value, /1 open plan question/i);
    assert.equal(ui.planReadinessInfo.value.label, 'Awaiting Planner');
    assert.equal(ui.planOpenQuestions.value.length, 1);
    assert.equal(ui.planQaItems.value.length, 1);
    assert.equal(ui.planDiscussionItems.value.length, 2);
    assert.equal(ui.planImportedFile.value?.id, 'plan:imported/plan.md');
    assert.equal(ui.activePlanFile.value?.id, 'plan:imported/plan.md');
    assert.equal(ui.scoutReportFiles.value.length, 1);
    assert.equal(ui.handoffFile.value?.id, 'plan:handoff.md');
    assert.equal(ui.planRevisions.value.length, 2);
    assert.equal(ui.planRevisions.value[0].revision, 'rev9999999999new', 'D5: newest revision must be first (Latest)');
    assert.equal(ui.planRevisions.value[1].revision, 'rev1234567890abc', 'D5: oldest revision must be last (Superseded)');
    assert.equal(ui.planRevisionFile('rev1234567890abc')?.id, 'plan:revisions/rev1234567890abc/plan.md');
    assert.ok(!/^runweld approve\b/.test(ui.taskApprovalCommand(pipelineFixture)));

    // Run Files modal exposes spec.md
    ui.openRunFilesModal('spec');
    assert.equal(ui.activeRunModalFile.value?.id, 'plan:spec.md');
    ui.closeModal();

    // Logic (non-HTML) prototype is surfaced in prototypeFiles & activePrototypeFile
    assert.equal(ui.prototypeFiles.value.length, 1);
    assert.equal(ui.activePrototypeFile.value?.id, 'prototype:artifacts/state-machine.md');
    assert.equal(ui.prototypeItems.value.length, 2);

    // Role hints reflect current execution freedom (no stale Read-only Scout claim)
    const scoutRole = ui.executorRoles.find(r => r.key === 'scout');
    const protoRole = ui.executorRoles.find(r => r.key === 'prototyper');
    assert.ok(scoutRole && !/read-only/i.test(scoutRole.hint), scoutRole?.hint);
    assert.ok(protoRole && /logic/i.test(protoRole.hint), protoRole?.hint);
  });
} finally {
  ui.selectTask('');
  workProj.tasks.splice(idxPipeline, 1);
  await ui.pollState();
}

// Phase 3 UI Redesign: 8-stage stepper, 9-role stage-aware Executors, live workers,
// Review/Judge/Human Gate views, and scalable Screenshot Gallery + Prev/Next Lightbox
const redesignFixture = {
  ...workProj.tasks[0],
  id: 'feat-redesign-vm',
  uid: 'work/project:feat-redesign-vm',
  stage: 'human-gate',
  status: 'active',
  state: 'waiting',
  is_running: false,
  needs_human: true,
  goal: 'Redesign 8-stage workspace with scalable gallery',
  roles: {
    scout: { provider: 'agy', model: 'gemini-4-neon', effort: 'medium' },
    planner: { provider: 'agy', model: 'gemini-4-neon', effort: 'high' },
    prototyper: { provider: 'agy', model: 'gemini-4-neon', effort: 'medium' },
    implementer: { provider: 'agy', model: 'gemini-4-neon', effort: 'medium' },
    reviewer: { provider: 'agy', model: 'gemini-4-neon', effort: 'high' },
    verifier: { provider: 'agy', model: 'gemini-4-neon', effort: 'medium' },
    judge: { provider: 'agy', model: 'gemini-4-neon', effort: 'high' },
    lander: { provider: 'agy', model: 'gemini-4-neon', effort: 'medium' },
    reporter: { provider: 'agy', model: 'gemini-4-neon', effort: 'medium' },
  },
  checks: {
    phase: ['scripts/check'],
    full: ['scripts/check', 'scripts/test'],
    required: ['scripts/check', 'scripts/test'],
  },
  live_workers: [
    { attempt_id: 11, stage: 'build', subkey: 'phase-1', role: 'implementer', model: 'gemini-4-neon', effort: 'medium', terminal: 'rw-p1', msg: 'Implementing phase 1' },
    { attempt_id: 12, stage: 'review', subkey: 'verify-c1', role: 'verifier', model: 'gemini-4-neon', effort: 'medium', terminal: 'rw-verify', msg: 'Capturing browser evidence' },
    { attempt_id: 13, stage: 'judge', subkey: 'judge-c1', role: 'judge', model: 'gemini-4-neon', effort: 'high', terminal: 'rw-judge', msg: 'Auditing changes[]' },
    { attempt_id: 14, stage: 'review', subkey: 'fix-c1-1', role: 'implementer', model: 'gemini-4-neon', effort: 'medium', terminal: 'rw-fix', msg: 'Fixing defect D1' },
  ],
  plan: {
    ...workProj.tasks[0].plan,
    done_cases: [
      { n: 1, text: 'Indexed search works', manual: false },
      { n: 2, text: 'Keyboard UX works', manual: false },
      { n: 3, text: 'VoiceOver check — you check', manual: true },
    ],
  },
  review: {
    cycles_count: 1,
    check_commands: ['scripts/check', 'scripts/test'],
    cycles: [
      {
        id: 1,
        head: sha,
        checks: [
          { cmd: 'scripts/check', head: sha, exit_code: 0 },
          { cmd: 'scripts/test', head: sha, exit_code: 0 },
        ],
        findings: [
          { id: 'F1', kind: 'defect', status: 'fixed', where: 'src/app.py', text: 'Fixed stale debounce' },
          { id: 'F2', kind: 'observation', status: 'noted', where: 'src/db.py', text: 'Transaction is idempotent' },
        ],
        fixes: [
          { n: 1, status: 'done', items: [{ id: 'F1', summary: 'Cancel timer' }], report: { commits: [sha], became: 'Cancelled timer' } },
        ],
        results: Array.from({ length: 8 }, (_, i) => ({
          case: i < 3 ? 1 : 2,
          outcome: 'passed',
          detail: 'Shot ' + (i + 1) + ' verified',
          capture_id: 'review:artifacts/shot-' + (i + 1) + '.png',
        })),
      },
    ],
  },
  judge: {
    verdicts_count: 1,
    latest_verdict: {
      kind: 'pass',
      cycle: 1,
      report: 'All checks green and changes mapped.',
      changes: [
        { behavior: 'Structured search tokens', plan_ref: 'P1 · Done #1' },
        { behavior: 'Keyboard shortcut focus', plan_ref: 'P2 · Done #2' },
      ],
    },
    verdicts: [
      {
        kind: 'pass',
        cycle: 1,
        report: 'All checks green and changes mapped.',
        changes: [
          { behavior: 'Structured search tokens', plan_ref: 'P1 · Done #1' },
          { behavior: 'Keyboard shortcut focus', plan_ref: 'P2 · Done #2' },
        ],
      },
    ],
    land: { verified: { actual_tree_id: 'abcdef1234567890' } },
  },
  rounds_count: 1,
  rounds: [{ n: 1, status: 'done', kind: 'judge', report: { commits: [sha], became: 'Closed debounce flash' } }],
  landed_commits: [{ sha, short_sha: sha.slice(0, 8), subject: 'feat: landed clean stack' }],
  human_gate: { page: { revision: 'hg1234567890' } },
  notes: [{ n: 1, author: 'judge', cause: 'bug', status: 'resolved', round: 1, text: 'Resolved debounce issue' }],
  evidence: {
    review: Array.from({ length: 8 }, (_, i) => ({
      id: 'review:artifacts/shot-' + (i + 1) + '.png',
      name: 'shot-' + (i + 1) + '.png',
      type: 'image',
      available: true,
    })),
    'human-gate': [{ id: 'human-gate:guide.md', name: 'guide.md', path: 'guide.md', type: 'markdown', available: true }],
  },
};
const idxRedesign = workProj.tasks.push(redesignFixture) - 1;
try {
  await ui.pollState();
  ui.selectTask('work/project', 'feat-redesign-vm');
  regression('Phase 3 [ui#stage-workspace-and-evidence] dynamic Round N stepper, 9-role stage-aware Executors, live workers, and scalable gallery + Prev/Next lightbox', () => {
    const stageIds = Array.from(ui.taskStages.value, s => s.id);
    assert.deepEqual(stageIds,
      ['clarify', 'prototype', 'plan', 'build', 'review', 'judge', 'round-1', 'human-gate', 'finish']);
    assert.equal(stageIds.includes('rounds'), false, 'no generic rounds tab');

    // Human Gate omits Executors & shows Sign-off/Merge + Limitations + Observations
    assert.equal(ui.viewedStage.value, 'human-gate');
    assert.equal(ui.showRightRail.value, true);
    assert.equal(ui.showExecutorsInRightRail.value, false);
    assert.equal(ui.humanGateRev.value, 'hg123456');
    assert.equal(ui.humanGateObservations.value.length, 1);
    assert.equal(ui.humanGateLimitations.value.length, 1);

    // Executors active role highlighting per stage (9 named roles, no default row)
    const activeRolesFor = (stage) => {
      ui.onStageClick(stage);
      assert.equal(ui.stageExecutorRows.value.length, 9);
      assert.equal(ui.stageExecutorRows.value.some(r => r.role === 'default'), false);
      return Array.from(ui.stageExecutorRows.value.filter(r => r.active), r => r.role);
    };
    assert.deepEqual(activeRolesFor('review'), ['implementer', 'reviewer', 'verifier']);
    assert.equal(ui.showExecutorsInRightRail.value, true);
    assert.deepEqual(activeRolesFor('judge'), ['judge', 'lander']);
    assert.equal(ui.showExecutorsInRightRail.value, true);
    ui.onStageClick('clarify');
    assert.equal(ui.showExecutorsInRightRail.value, false);

    // Live workers per stage (D3: review-stage implementer fix worker must not leak into Build)
    assert.equal(ui.buildLiveWorkers.value.length, 1);
    assert.equal(ui.unmatchedBuildWorkers.value.length, 0);
    assert.equal(ui.buildProgressSummary.value.runningWorkers, 1);
    assert.equal(ui.reviewLiveWorkers.value.length, 2);
    assert.equal(ui.judgeLiveWorkers.value.length, 1);

    // D2: Build live worker attach command must include --observe
    assert.equal(ui.herdrObserveCommand('rw-p1'), 'hc attach --observe rw-p1');

    // D4: specHasChanges treats draft spec.md ending with "## Spec\nnone" as no spec changes
    const prevSpec = redesignFixture.spec;
    const prevSpecMd = redesignFixture.artifacts?.spec_md;
    redesignFixture.spec = {};
    redesignFixture.artifacts = { ...(redesignFixture.artifacts || {}), spec_md: '# Task Spec\n\n## Spec\nnone' };
    assert.equal(ui.specHasChanges.value, false, 'D4: trailing ## Spec\\nnone must not require literal Z');
    redesignFixture.artifacts = { ...redesignFixture.artifacts, spec_md: '# Task Spec\n\n## Spec\nAdd API endpoint' };
    assert.equal(ui.specHasChanges.value, true);
    redesignFixture.spec = prevSpec;
    redesignFixture.artifacts = { ...redesignFixture.artifacts, spec_md: prevSpecMd };

    // Fix 2: runStats.agentTime and formatElapsed must format rounded human-readable strings (never raw JSON objects)
    const prevTotals = redesignFixture.totals;
    redesignFixture.totals = { ...(prevTotals || {}), agent_seconds: 43027.300000000000291, runs_count: 5 };
    assert.equal(typeof ui.runStats.value.agentTime, 'string', 'runStats.agentTime must be a string, not a {full,short} object');
    assert.equal(ui.runStats.value.agentTime, '11h 57m');
    redesignFixture.totals = { ...(prevTotals || {}), agent_seconds: 300, runs_count: 2 };
    assert.equal(ui.runStats.value.agentTime, '5m 0s');
    assert.equal(ui.formatElapsed(45.4).full, '45s');
    assert.equal(ui.formatElapsed(43027.300000000000291).full, '717m 07s');
    redesignFixture.totals = prevTotals;

    // Review stage: Findings + fix commits + Checks & Done Cases + 8-shot Gallery fold & filter + Prev/Next Lightbox
    ui.onStageClick('review');
    assert.equal(ui.findingFixCommits(redesignFixture.review.cycles[0].findings[0]).length, 1);
    assert.equal(ui.stageChecksSummary.value.passed, 2);
    assert.equal(ui.stageDoneCasesSummary.value.total, 3);
    assert.equal(ui.reviewScreenshots.value.length, 8);
    assert.deepEqual(Array.from(ui.reviewShotCases.value), ['1', '2']);
    assert.equal(ui.visibleReviewShots.value.length, 6, 'gallery folds at 6 tiles by default');
    assert.equal(ui.hiddenReviewShotsCount.value, 2);
    ui.shotsExpanded.value = true;
    assert.equal(ui.visibleReviewShots.value.length, 8);
    ui.setShotFilter('1');
    assert.equal(ui.shotsExpanded.value, false);
    assert.equal(ui.filteredReviewShots.value.length, 3);
    // D6: switching stage resets shotFilter, and absent case IDs clamp to all shots instead of empty gallery
    ui.setShotFilter('2');
    assert.equal(ui.filteredReviewShots.value.length, 5);
    ui.onStageClick('finish');
    assert.equal(ui.shotFilter.value, 'all', 'D6: switching stages resets shotFilter');
    ui.onStageClick('review');
    ui.setShotFilter('999');
    assert.equal(ui.filteredReviewShots.value.length, 8, 'D6: absent case ID clamps to all shots');
    ui.setShotFilter('all');

    // Lightbox Prev/Next + Zoom
    ui.openReportLightbox(ui.filteredReviewShots.value[0], ui.filteredReviewShots.value);
    assert.equal(ui.reportLightboxIndex.value, 0);
    assert.equal(ui.lightboxCaseLabel.value, 'Case #1');
    ui.reportLightboxNext();
    assert.equal(ui.reportLightboxIndex.value, 1);
    ui.reportLightboxPrev();
    assert.equal(ui.reportLightboxIndex.value, 0);
    ui.reportLightboxPrev();
    assert.equal(ui.reportLightboxIndex.value, 7, 'Prev wraps around to last screenshot');
    ui.reportLightboxZoomIn();
    assert.ok(ui.reportLightboxZoom.value > 1);
    ui.closeReportLightbox();
    assert.equal(ui.reportLightbox.value, null);

    // Judge stage: Observable changes & landed commits
    ui.onStageClick('judge');
    assert.equal(ui.judgeChanges.value.length, 2);
    assert.equal(ui.judgeChangesStats.value.mapped, 2);
    assert.equal(ui.stageLandedCommits.value.length, 1);
    assert.equal(ui.stageLandedCommits.value[0].sha, sha);

    // Markdown rendering helpers (inline & block) + XSS sanitization on Done Cases, Judge changes, and Review/Human Gate prose
    assert.equal(typeof ui.renderInlineMarkdown, 'function', 'renderInlineMarkdown must be exposed');
    const inlineRich = ui.renderInlineMarkdown('Verify `scripts/check` with **bold**, *italic*, and [Docs](https://example.test)');
    assert.equal(
      inlineRich,
      'Verify <code>scripts/check</code> with <strong>bold</strong>, <em>italic</em>, and <a target="_blank" rel="noopener noreferrer" href="https://example.test">Docs</a>',
    );
    assert.ok(!inlineRich.includes('<p>'), 'renderInlineMarkdown must not wrap output in block <p>');
    assert.equal(
      ui.renderInlineMarkdown('Line 1 `a`\nLine 2 *b*'),
      'Line 1 <code>a</code><br>Line 2 <em>b</em>',
    );
    assert.equal(
      ui.renderInlineMarkdown('Line 1 `a`\nLine 2 *b*', false, { singleLine: true }),
      'Line 1 <code>a</code> Line 2 <em>b</em>',
    );
    const noLinkInBtn = ui.renderInlineMarkdown('See [Plan](plan.md) & `code`', false);
    assert.ok(!noLinkInBtn.includes('<a ') && noLinkInBtn.includes('<code>code</code>'), noLinkInBtn);
    const noImgInline = ui.renderInlineMarkdown('Shot ![alt](artifacts/shot-1.png) ok');
    assert.ok(!/<img\b|<figure\b/i.test(noImgInline), 'renderInlineMarkdown must never emit block figures or images');

    const xssPayload = 'Check `<img src=x onerror=alert(1)>` <script>alert(1)</script> <img src=x onerror=alert(1)> <svg onload=alert(1)> [click](javascript:alert(1)) [data](data:text/html,<script>x</script>)';
    const safeInline = ui.renderInlineMarkdown(xssPayload);
    const safeBlock = ui.renderMarkdown(xssPayload);
    for (const rendered of [safeInline, safeBlock]) {
      assert.ok(!/<script\b|<img\b|<svg\b/i.test(rendered), 'raw HTML tags must be escaped: ' + rendered);
      assert.ok(!/href\s*=\s*["']\s*(?:javascript|data|vbscript):/i.test(rendered), 'unsafe URL schemes must be blocked: ' + rendered);
      assert.ok(rendered.includes('&lt;script&gt;alert(1)&lt;/script&gt;'), rendered);
      assert.ok(rendered.includes('&lt;img src=x onerror=alert(1)&gt;'), rendered);
      assert.ok(rendered.includes('&lt;svg onload=alert(1)&gt;'), rendered);
    }
  });
} finally {
  ui.selectTask('');
  workProj.tasks.splice(idxRedesign, 1);
  await ui.pollState();
}

// Dynamic inline Round N stepper, round-scoped isolation, DAG navigation, and ?stage=round-N URL/poll safety
const roundFixture = {
  ...build,
  id: 'feat-round-vm',
  uid: 'work/project:feat-round-vm',
  status: 'active',
  stage: 'build',
  is_running: true,
  needs_human: false,
  history: [],
  stage_history: {},
  human_gate: {},
  rounds_count: 1,
  plan: {
    title: 'Dynamic Round N VM Task',
    approved: true,
    phases: [
      { n: 1, title: 'Foundation', status: 'done', depends_on: [], report: { became: 'Built base', commits: [sha] } },
      { n: 2, title: 'Integration', status: 'done', depends_on: [1], report: { became: 'Wired UI', commits: [sha] } },
    ],
    done_cases: [
      { n: 1, text: 'Initial build passes' },
      { n: 2, text: 'Follow-up rework passes' },
    ],
  },
  checks: { phase: ['scripts/check'], full: ['scripts/test'], required: ['scripts/check', 'scripts/test'] },
  notes: [
    { n: 1, author: 'judge', cause: 'logic', status: 'resolved', round: 1, text: 'Fix edge case in `parser.py`' },
    { n: 2, author: 'Oleg', cause: 'feel-ui', status: 'open', round: 2, text: 'Tighten mobile padding' },
  ],
  rounds: [
    { n: 1, kind: 'judge', status: 'in progress', notes: [1], report: null },
  ],
  review: {
    check_commands: ['scripts/check', 'scripts/test'],
    cycles_count: 1,
    cycles: [
      {
        id: 1,
        round: null,
        head: sha,
        findings: [{ id: 'F1', kind: 'defect', status: 'fixed', where: 'parser.py:12', text: 'Null deref' }],
        fixes: [{ n: 1, items: [{ id: 'F1' }], report: { became: 'Fixed F1', commits: [sha] } }],
        checks: [
          { cmd: 'scripts/check', head: sha, exit_code: 0, outcome: 'passed' },
          { cmd: 'scripts/test', head: sha, exit_code: 0, outcome: 'passed' },
        ],
        results: [
          { case: 1, outcome: 'passed', detail: 'Cycle 1 capture', capture_id: 'review:c1-case-1.png' },
        ],
      },
    ],
  },
  judge: {
    verdicts_count: 1,
    verdicts: [
      {
        cycle: 1,
        kind: 'rework',
        report: 'Needs parser fix before landing.',
        changes: [{ behavior: 'Base parser added', plan_ref: 'P1' }],
      },
    ],
    latest_verdict: {
      cycle: 1,
      kind: 'rework',
      report: 'Needs parser fix before landing.',
      changes: [{ behavior: 'Base parser added', plan_ref: 'P1' }],
    },
    pending_question: null,
    land: {},
  },
  attempts: [
    { id: 101, stage: 'build', subkey: 'phase-1', role: 'implementer', provider: 'codex', model: 'gpt-5.4', status: 'done', duration_seconds: 18 },
    { id: 102, stage: 'review', subkey: 'review-c1', role: 'reviewer', provider: 'codex', model: 'gpt-5.4', status: 'done', duration_seconds: 22 },
    { id: 103, stage: 'judge', subkey: 'judge-c1', role: 'judge', provider: 'codex', model: 'gpt-5.4', status: 'done', duration_seconds: 15 },
    { id: 201, stage: 'build', subkey: 'round-1', role: 'implementer', provider: 'codex', model: 'gpt-5.4', status: 'running', started_at: '2026-12-18T10:00:00Z' },
  ],
  live_workers: [
    { attempt_id: 201, stage: 'build', subkey: 'round-1', role: 'implementer', provider: 'codex', model: 'gpt-5.4', effort: 'high', started_at: '2026-12-18T10:00:00Z', terminal: 'rw-r1-impl', msg: 'Implementing Round 1' },
  ],
  roles: redesignFixture.roles,
  run_source: 'approved',
  run_drifted: true,
  assignments: [
    ...redesignFixture.assignments.filter(row => !['implementer', 'reviewer'].includes(row.role)),
    { role: 'implementer', tier: 'secondary', model: 'gpt-6.2-sol', provider: 'codex' },
    { role: 'reviewer', scope: 'full', tier: 'primary', model: 'gpt-6.2-sol', effort: 'high', provider: 'codex', override: true },
    { role: 'reviewer', scope: 'delta', tier: 'secondary', model: 'gpt-6.2-sol', provider: 'codex', override: true },
  ],
  totals: { agent_seconds: 125, runs_count: 4, input_tokens: 12000, output_tokens: 3400, cached_tokens: 4000 },
  evidence: {
    ...build.evidence,
    review: [
      { id: 'review:c1-case-1.png', name: 'c1-case-1.png', path: 'artifacts/c1-case-1.png', type: 'image', available: true },
      { id: 'review:c2-case-2.png', name: 'c2-case-2.png', path: 'artifacts/c2-case-2.png', type: 'image', available: true },
    ],
    rounds: [
      { id: 'rounds:briefs/round-1.md', name: 'round-1.md', path: 'briefs/round-1.md', type: 'markdown', available: true },
    ],
  },
};
const idxRoundVm = workProj.tasks.push(roundFixture) - 1;
try {
  await ui.pollState();
  ui.selectTask('work/project', 'feat-round-vm');
  regression('Item #12 [ui#stage-workspace-and-evidence] [run#tier-preview] dynamic Round N stepper, active states, isolation, and Executors', () => {
    // 0 rounds vs 1 round vs 2 rounds
    assert.deepEqual(Array.from(ui.stagesForTask({ ...roundFixture, rounds: [] }), s => s.id),
      ['clarify', 'prototype', 'plan', 'build', 'review', 'judge', 'human-gate', 'finish']);
    assert.deepEqual(Array.from(ui.taskStages.value, s => s.id),
      ['clarify', 'prototype', 'plan', 'build', 'review', 'judge', 'round-1', 'human-gate', 'finish']);
    assert.equal(ui.normalizeStageId('rounds'), 'judge');
    assert.equal(ui.normalizeStageId('round-1'), 'round-1');

    // Active Round 1 in build: defaults to round-1, Build/Review/Judge marked done, Round 1 current
    assert.equal(ui.activeRoundNumber(roundFixture), 1);
    assert.equal(ui.activeDisplayStage(roundFixture), 'round-1');
    assert.equal(ui.viewedStage.value, 'round-1');
    assert.equal(ui.stageState(roundFixture, 'build'), 'done');
    assert.equal(ui.stageState(roundFixture, 'review'), 'done');
    assert.equal(ui.stageState(roundFixture, 'judge'), 'done');
    assert.equal(ui.stageState(roundFixture, 'round-1'), 'current');
    assert.equal(ui.stageState(roundFixture, 'human-gate'), 'upcoming');
    assert.equal(ui.roundStepChip(roundFixture, ui.taskStages.value.find(s => s.id === 'round-1')), 'build');

    // Worker isolation: round-1 live worker is on Round 1, NOT Build
    assert.equal(ui.buildLiveWorkers.value.length, 0);
    assert.equal(ui.viewedRoundLiveWorkers.value.length, 1);
    assert.equal(ui.viewedRoundLiveWorkers.value[0].subkey, 'round-1');
    assert.equal(ui.viewedRoundIsRunning.value, true);
    assert.equal(ui.viewedRoundTriggerVerdict.value?.kind, 'rework');
    assert.equal(ui.viewedRoundNotes.value.length, 1);

    // Right-rail Executors on Round 1 highlight exact 4 roles (implementer, reviewer, verifier, judge) out of 9 named roles
    assert.equal(ui.showExecutorsInRightRail.value, true);
    assert.equal(ui.stageExecutorRows.value.length, 9);
    assert.equal(ui.stageExecutorRows.value.some(r => r.role === 'default'), false);
    assert.deepEqual(
      Array.from(ui.stageExecutorRows.value.filter(r => r.active), r => r.role),
      ['implementer', 'reviewer', 'verifier', 'judge'],
    );
    const reviewer = ui.stageExecutorRows.value.find(r => r.role === 'reviewer');
    assert.deepEqual(Array.from(reviewer.assignments, a => a.text), [
      'Reviewer Full [Primary] — gpt-6.2-sol (high) · override',
      'Reviewer Delta [Secondary] — gpt-6.2-sol · override',
    ]);
    assert.equal(reviewer.assignments[0].provider, 'codex');
    assert.equal(ui.executorSourceLabel.value, 'Approved snapshot');
    assert.equal(ui.task.value.run_drifted, true);
    assert.equal(ui.viewedRoundLiveWorkers.value[0].model, 'gpt-5.4');
    assert.equal(ui.runStats.value.thirdLabel, 'Round Scope');
    assert.equal(typeof ui.runStats.value.agentTime, 'string');

    // Advance Round 1 into Review (Cycle 2, round: 1)
    roundFixture.rounds[0].status = 'done';
    roundFixture.rounds[0].report = { became: 'Fixed parser edge case.', commits: [sha] };
    roundFixture.stage = 'review';
    roundFixture.review.cycles_count = 2;
    roundFixture.review.cycles.push({
      id: 2,
      round: 1,
      head: sha,
      findings: [{ id: 'F2', kind: 'defect', status: 'fixed', where: 'parser.py:42', text: 'Missing guard' }],
      fixes: [{ n: 1, items: [{ id: 'F2' }], report: { became: 'Guarded F2', commits: [sha] } }],
      checks: [
        { cmd: 'scripts/check', head: sha, exit_code: 0, outcome: 'passed' },
        { cmd: 'scripts/test', head: sha, exit_code: 0, outcome: 'passed' },
      ],
      results: [
        { case: 1, outcome: 'passed', detail: 'Re-verified case 1' },
        { case: 2, outcome: 'passed', detail: 'Cycle 2 rework shot', capture_id: 'review:c2-case-2.png' },
      ],
    });
    roundFixture.attempts[3].status = 'done';
    roundFixture.attempts[3].duration_seconds = 35;
    roundFixture.attempts.push(
      { id: 202, stage: 'review', subkey: 'review-c2', role: 'reviewer', provider: 'codex', model: 'gpt-5.4', status: 'running', started_at: '2026-12-18T10:02:00Z' },
      { id: 203, stage: 'review', subkey: 'fix-c2-1', role: 'implementer', provider: 'codex', model: 'gpt-5.4', status: 'done', duration_seconds: 12 },
      { id: 204, stage: 'review', subkey: 'verify-c2', role: 'verifier', provider: 'codex', model: 'gpt-5.4', status: 'done', duration_seconds: 19 },
    );
    roundFixture.live_workers = [
      { attempt_id: 202, stage: 'review', subkey: 'review-c2', role: 'reviewer', provider: 'codex', model: 'gpt-5.4', effort: 'high', started_at: '2026-12-18T10:02:00Z', terminal: 'rw-r1-rev', msg: 'Reviewing Cycle 2' },
    ];
    assert.equal(ui.activeDisplayStage(roundFixture), 'round-1');
    assert.equal(ui.roundStepChip(roundFixture, ui.taskStages.value.find(s => s.id === 'round-1')), 'review');
    assert.equal(ui.reviewIsRunning.value, false, 'Cycle 2 review belongs to Round 1, not initial Review');
    assert.equal(ui.reviewLiveWorkers.value.length, 0);
    assert.equal(ui.viewedRoundLiveWorkers.value.length, 1);
    assert.equal(ui.viewedRoundCycle.value?.id, 2);
    assert.equal(ui.runStats.value.thirdValue, 'R1 · C2');

    // Screenshot isolation: Review (Cycle 1) shows c1-case-1.png only; Round 1 (Cycle 2) shows c2-case-2.png only
    ui.onStageClick('review');
    assert.equal(ui.reviewCycle.value?.id, 1, 'initial Review defaults to Cycle 1 when rounds exist');
    assert.deepEqual(Array.from(ui.reviewScreenshots.value, s => s.id), ['review:c1-case-1.png']);
    ui.onStageClick('round-1');
    assert.deepEqual(Array.from(ui.viewedRoundScreenshots.value, s => s.id), ['review:c2-case-2.png']);

    // Advance Round 1 into Judge (Cycle 2 verdict + pending question, then pass + Lander)
    roundFixture.stage = 'judge';
    roundFixture.needs_human = true;
    roundFixture.judge.pending_question = { text: 'Confirm fallback behavior?', answer: '' };
    roundFixture.attempts[4].status = 'done';
    roundFixture.attempts[4].duration_seconds = 14;
    roundFixture.attempts.push(
      { id: 205, stage: 'judge', subkey: 'judge-c2', role: 'judge', provider: 'codex', model: 'gpt-5.4', status: 'done', duration_seconds: 21 },
      { id: 206, stage: 'judge', subkey: 'land-c2', role: 'lander', provider: 'codex', model: 'gpt-5.4', status: 'done', duration_seconds: 9 },
    );
    roundFixture.live_workers = [];
    assert.equal(ui.activeDisplayStage(roundFixture), 'round-1');
    assert.equal(ui.stageState(roundFixture, 'round-1'), 'human');
    assert.equal(ui.judgeIsRunning.value, false);
    assert.equal(ui.viewedRoundPendingQuestion.value?.text, 'Confirm fallback behavior?');

    roundFixture.needs_human = false;
    roundFixture.judge.pending_question = null;
    const c2Verdict = {
      cycle: 2,
      kind: 'pass',
      report: 'All checks and rework verified.',
      changes: [
        { behavior: 'Base parser added', plan_ref: 'P1' },
        { behavior: 'Parser edge case fixed', plan_ref: 'P2' },
      ],
    };
    roundFixture.judge.verdicts.push(c2Verdict);
    roundFixture.judge.latest_verdict = c2Verdict;
    roundFixture.judge.land = { verified: { head: sha, actual_tree_id: 'tree987654321' } };
    assert.equal(ui.initialJudgeVerdict.value?.cycle, 1, 'Stage 6 Judge stays scoped to initial Cycle 1 verdict');
    assert.equal(ui.viewedRoundLatestVerdict.value?.cycle, 2, 'Round 1 shows Cycle 2 verdict');
    assert.equal(ui.latestVerdict.value?.cycle, 2, 'Human Gate global latestVerdict stays Cycle 2');
    assert.equal(ui.viewedRoundLandInfo.value?.status, 'done');
    assert.deepEqual(
      Array.from(ui.viewedRoundSubsteps.value, s => s.id),
      ['implementer', 'checks', 'reviewer', 'fix', 'verifier', 'judge', 'lander'],
    );
    assert.equal(ui.viewedRoundAttempts.value.length, 6);
    assert.equal(ui.attemptDurationLabel(ui.viewedRoundAttempts.value[0]), '35s');

    // Multi-round: add Round 2 active in build -> Round 1 done, Round 2 current
    roundFixture.rounds.push({ n: 2, kind: 'human', status: 'in progress', notes: [2], report: null });
    roundFixture.rounds_count = 2;
    roundFixture.stage = 'build';
    assert.deepEqual(Array.from(ui.taskStages.value, s => s.id),
      ['clarify', 'prototype', 'plan', 'build', 'review', 'judge', 'round-1', 'round-2', 'human-gate', 'finish']);
    assert.equal(ui.activeDisplayStage(roundFixture), 'round-2');
    assert.equal(ui.stageState(roundFixture, 'round-1'), 'done');
    assert.equal(ui.stageState(roundFixture, 'round-2'), 'current');

    // DAG click from round-1 to Phase 1 switches to build & selects Phase 1; clicking Round 2 node jumps to round-2
    ui.onStageClick('round-1');
    const r2Node = ui.compactDag.value.nodes.find(n => n.kind === 'round' && n.n === 2);
    assert.ok(r2Node && r2Node.status === 'in progress', 'active round node gets in-progress DAG status');
    ui.onDagNodeClick(r2Node);
    assert.equal(ui.viewedStage.value, 'round-2');
    const p1Node = ui.compactDag.value.nodes.find(n => n.kind === 'phase' && n.n === 1);
    ui.onDagNodeClick(p1Node);
    assert.equal(ui.viewedStage.value, 'build');
    assert.equal(ui.selectedPhase.value, 1);

    // Finish Round 2 -> Human Gate: all rounds done
    roundFixture.rounds[1].status = 'done';
    roundFixture.stage = 'human-gate';
    roundFixture.needs_human = true;
    assert.equal(ui.activeDisplayStage(roundFixture), 'human-gate');
    assert.equal(ui.stageState(roundFixture, 'round-1'), 'done');
    assert.equal(ui.stageState(roundFixture, 'round-2'), 'done');
    assert.equal(ui.stageState(roundFixture, 'human-gate'), 'human');
  });

  // URL ?stage=round-1 deep-link + poll preservation
  const deepRun = dashboard('?project=work%2Fproject&task=feat-round-vm&stage=round-1');
  await deepRun.flush();
  await deepRun.ui.pollState();
  const deepInitialStage = deepRun.ui.viewedStage.value;
  const deepInitialRound = deepRun.ui.selectedRound.value;
  roundFixture.stage = 'finish';
  roundFixture.status = 'completed';
  await deepRun.ui.pollState(true);
  regression('Item #12 [ui#stage-workspace-and-evidence] ?stage=round-1 deep-link and poll preservation', () => {
    assert.equal(deepInitialStage, 'round-1');
    assert.equal(deepInitialRound, 1);
    assert.equal(deepRun.ui.viewedStage.value, 'round-1', 'polling must never clobber a valid selected round-N');
    deepRun.ui.onStageClick('round-2');
    assert.equal(deepRun.location.searchParams.get('stage'), 'round-2');
    deepRun.ui.selectTask('');
    assert.equal(deepRun.location.searchParams.has('stage'), false);
    assert.deepEqual(deepRun.mutatingRequests, []);
  });
} finally {
  ui.selectTask('');
  workProj.tasks.splice(idxRoundVm, 1);
  await ui.pollState();
}

// General Settings loads GET /api/inbox/status lazily (not on initial mount) with zero mutating requests
assert.equal(run0.ui.inboxStatus.value, null, 'initial mount must not fetch /api/inbox/status');
await run0.ui.openToolsDrawer();
assert.equal(run0.ui.activePage.value, 'general-settings');
assert.ok(run0.ui.inboxStatus.value && run0.ui.inboxStatus.value.host, 'General Settings must load /api/inbox/status');
assert.equal(run0.ui.inboxConnected.value, false);
assert.deepEqual(run0.mutatingRequests, [], 'opening General Settings must issue zero mutating requests');

assert.deepEqual(directRun.mutatingRequests, []);
assert.deepEqual(commit.mutatingRequests, []);
assert.deepEqual(slowRun.mutatingRequests, []);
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
                    time.sleep(2.05)
                    status, response_headers, body = http_get(f"{base_url}/api/state", headers)
                    assert status == 200, "an active Review change invalidates the snapshot"
                    task = next(t for t in all_tasks_from_snapshot(json.loads(body)) if t["id"] == "feat-build")
                    assert task["stage"] == "review"
                    return task, response_headers

                record_review_checks(sha)
                for doc_name in ("spec", "plan"):
                    draft = tdir_b / f"{doc_name}.md"
                    original = draft.with_name(f"{doc_name}-draft.md")
                    draft.rename(original)
                    draft.symlink_to(original.name)
                    route = json.loads(run_cli(["next", "feat-build", "--json"], cwd=repo, state_dir=sdir, check=True).stdout)
                    assert route["stage"] == "review" and route["review_head"] == sha
                    assert not any("review checks record" in action.get("command", "") for action in route["actions"])
                    review_task, review_headers = review_snapshot()
                    assert review_task["artifacts"][f"{doc_name}_md"] is None
                    assert review_task["next_actions"][0]["summary"].startswith("unavailable-document")
                    item = f"plan:{doc_name}.md"
                    status, _, body = http_get(f"{base_url}/api/task/evidence?project=work%2Fproject&task=feat-build")
                    assert status == 200
                    assert any(f["id"] == item and not f["available"] for f in json.loads(body)["evidence"]["plan"])
                    assert http_get(f"{base_url}/api/evidence?project=work%2Fproject&task=feat-build&id={item}")[0] == 404
                    review = review_task["review"]
                    assert review["current_head"] == sha, f"D13: active Review must resolve HEAD with linked {doc_name}.md"
                    assert review["check_commands"] == check_commands
                    saved_checks = review["latest_cycle"]["checks"]
                    assert [(c["cmd"], c["head"], c["exit_code"]) for c in saved_checks] == [(cmd, sha, 0) for cmd in check_commands]
                    if doc_name == "spec":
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
                assert review_task["run_source"] == "approved" and review_task["run_drifted"] is True
                assert review_task["executor_selection"]["state"] == "selected"
                assert review_task["next_actions"][0]["command"] == "runweld run feat-build --detach"
                manifest.write_bytes(manifest_bytes)

                for stage in ("clarify", "prototype"):
                    tid = f"ask-{stage}"
                    run_cli(["task", "start", tid, "--goal", "Open question"], cwd=repo, state_dir=sdir, check=True)
                    if stage == "prototype":
                        complete_clarify(tid, result="Prototype the dashboard question flow.", cwd=repo, state_dir=sdir)
                    run_cli([stage, "start", tid], cwd=repo, state_dir=sdir, check=True)
                    run_cli([stage, "save", tid, "--question", "Keep this exact question?"], cwd=repo, state_dir=sdir, check=True)
                _, _, questions_body = http_get(f"{base_url}/api/state")
                for t in all_tasks_from_snapshot(json.loads(questions_body)):
                    if t["id"].startswith("ask-"):
                        assert "Keep this exact question?" in t["human_prompt"]
                        assert t["next_command"].startswith(f"runweld {t['stage']} save ")
                        if t["id"] == "ask-clarify":
                            assert t["stage"] == "clarify" and t["checkpoint"] == "clarify-questions", t
                _, _, dash_body = http_get(f"{base_url}/")
                dash_text = dash_body.decode("utf-8")
                assert "{ id: 'clarify', label: 'Clarify' }" in dash_text
                assert "grill" not in dash_text.lower()
                assert "herdrAttachCommand(liveWorkerForPhase(" not in dash_text, "D2: Build phase worker must use --observe"
                assert "herdrAttachCommand(w.terminal)" not in dash_text, "D2: Unmatched build worker must use --observe"
                assert "herdrObserveCommand(liveWorkerForPhase(" in dash_text
                assert "herdrObserveCommand(w.terminal)" in dash_text
                assert "formatElapsed(s.duration_seconds) :" not in dash_text, "Fix 2: scout duration must render string (.full/.short), not raw object"
                assert "formatElapsed(agentSec) :" not in dash_text, "Fix 2: runStats.agentTime must render string, not raw object"
                # D7 & D8: Mobile <= 760px topbar breadcrumb flex-none protection and compact status pills
                media_760_idx = dash_text.find("@media (max-width: 760px)")
                assert media_760_idx != -1, "missing @media (max-width: 760px) block"
                media_760_block = dash_text[media_760_idx:dash_text.find("@media (max-width: 720px)", media_760_idx)]
                assert ".crumbs > .crumb-btn" in media_760_block and "flex: none" in media_760_block, "D7: fixed breadcrumb controls must keep flex: none"
                assert ".crumb-slash" in media_760_block and ".crumb-drop-btn" in media_760_block, "D7: slash and dropdown button must stay fixed on mobile"
                assert ".status-pill-label" in media_760_block and "display: none" in media_760_block, "D8: verbose status pill labels must hide on <= 760px"
                assert '<span class="status-pill-label">Waiting · </span>' in dash_text, "D8: Waiting pill label must be wrapped for mobile compaction"
                assert '<span class="status-pill-label">Blocked · </span>' in dash_text, "D8: Blocked pill label must be wrapped for mobile compaction"
                assert '<span class="status-pill-label">Running · </span>' in dash_text, "D8: Running pill label must be wrapped for mobile compaction"
                assert '<span class="status-pill-label">Disconnected</span>' in dash_text, "D8: Disconnected pill label must be wrapped for mobile compaction"
                assert 'class="status-pill-short"' in dash_text, "D8: Disconnected pill must provide compact mobile label"
                assert 'aria-label="Runweld Inbox"' in dash_text and "Connect Inbox" in dash_text and "runweld-inbox host code" in dash_text
                assert "Test connection" in dash_text and "Sync now" in dash_text and "Disconnect" in dash_text
            finally:
                proc.send_signal(signal.SIGINT)
                rc = proc.wait(timeout=5)
                stop_test_runtime(repo, sdir)
                assert rc == 0, f"expected clean exit 0 on SIGINT, got {rc}"



if __name__ == "__main__":
    unittest.main()
