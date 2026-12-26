from pathlib import Path
import re
import subprocess
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]
DASHBOARD_PATH = REPO_ROOT / "src" / "runweld" / "ui" / "dashboard.html"

JS_STAGE_ORDER_TESTS = r"""import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const dashboard = readFileSync('src/runweld/ui/dashboard.html', 'utf8');

function sliceBetween(startMarker, endMarker) {
  const start = dashboard.indexOf(startMarker);
  assert.notEqual(start, -1, `missing start marker: ${startMarker}`);
  const end = dashboard.indexOf(endMarker, start);
  assert.notEqual(end, -1, `missing end marker: ${endMarker}`);
  return dashboard.slice(start, end);
}

const stageHelpersSrc = sliceBetween(
  '    const STAGES = [',
  '    const checkpointLabel = '
);
const formatElapsedSrc = sliceBetween(
  '    function formatElapsed(sec) {',
  '    const finishDuration = '
);
const statusLabelSrc = sliceBetween(
  '    const statusLabel = (value) => {',
  '    const phaseCheckLabel = '
);
const layoutCompactDagSrc = sliceBetween(
  '    const phaseCode = ',
  '    const EXECUTOR_ROLES = ['
);
const stageStateSrc = sliceBetween(
  '        function stageState(t, id) {',
  '        function onStageClick(id) {'
);

const loadExports = new Function(
  [
    stageHelpersSrc,
    formatElapsedSrc,
    statusLabelSrc,
    layoutCompactDagSrc,
    stageStateSrc,
    `return {
      STAGES,
      stagesForTask,
      stageState,
      stageStateLabel,
      activeDisplayStage,
      isValidStageForTask,
      layoutCompactDag,
    };`,
  ].join('\n'),
);

const {
  STAGES,
  stagesForTask,
  stageState,
  stageStateLabel,
  activeDisplayStage,
  isValidStageForTask,
  layoutCompactDag,
} = loadExports();

const BASE_STAGE_IDS = [
  'clarify',
  'prototype',
  'plan',
  'build',
  'review',
  'judge',
  'human-gate',
  'finish',
];

// 1. stagesForTask preserves the 8 base stages when no valid rounds exist
assert.deepEqual(STAGES.map(s => s.id), BASE_STAGE_IDS);
assert.deepEqual(stagesForTask(null).map(s => s.id), BASE_STAGE_IDS);
assert.deepEqual(stagesForTask({ rounds: [] }).map(s => s.id), BASE_STAGE_IDS);
assert.deepEqual(
  stagesForTask({ rounds: [null, {}, { n: 0 }, { n: -1 }, { n: '1' }] }).map(s => s.id),
  BASE_STAGE_IDS,
);

// 2. stagesForTask inserts sorted, deduplicated Round N steps immediately after build
const singleRoundStages = stagesForTask({
  rounds: [{ n: 1, kind: 'auto', status: 'in progress' }],
});
assert.deepEqual(singleRoundStages.map(s => s.id), [
  'clarify',
  'prototype',
  'plan',
  'build',
  'round-1',
  'review',
  'judge',
  'human-gate',
  'finish',
]);
assert.equal(singleRoundStages[4].label, 'Round 1');
assert.equal(singleRoundStages[4].isRound, true);
assert.equal(singleRoundStages[4].roundN, 1);
assert.equal(singleRoundStages[4].roundKind, 'auto');

const multiRoundStages = stagesForTask({
  rounds: [
    { n: 2, kind: 'feedback', status: 'open' },
    { n: 1, kind: 'auto', status: 'done' },
    { n: 2, kind: 'duplicate', status: 'done' },
  ],
});
assert.deepEqual(multiRoundStages.map(s => s.id), [
  'clarify',
  'prototype',
  'plan',
  'build',
  'round-1',
  'round-2',
  'review',
  'judge',
  'human-gate',
  'finish',
]);
assert.equal(multiRoundStages[5].roundKind, 'feedback');
assert.equal(isValidStageForTask({ rounds: [{ n: 1 }] }, 'round-1'), true);
assert.equal(isValidStageForTask({ rounds: [{ n: 1 }] }, 'round-2'), false);

// 3. stageState during active Round 1 (in build)
const activeRound1Task = {
  status: 'active',
  stage: 'build',
  needs_human: false,
  skipped_stages: ['prototype'],
  rounds: [{ n: 1, kind: 'auto', status: 'in progress' }],
  review: { cycles: [{ id: 1, round: null }] },
  judge: { verdicts: [{ cycle: 1, kind: 'rework' }] },
  history: [],
};
assert.equal(activeDisplayStage(activeRound1Task), 'round-1');
assert.equal(stageState(activeRound1Task, 'clarify'), 'done');
assert.equal(stageState(activeRound1Task, 'prototype'), 'skipped');
assert.equal(stageState(activeRound1Task, 'plan'), 'done');
assert.equal(stageState(activeRound1Task, 'build'), 'done');
assert.equal(stageState(activeRound1Task, 'round-1'), 'current');
assert.equal(stageState(activeRound1Task, 'review'), 'prior');
assert.equal(stageState(activeRound1Task, 'judge'), 'prior');
assert.equal(stageState(activeRound1Task, 'human-gate'), 'upcoming');
assert.equal(stageState(activeRound1Task, 'finish'), 'upcoming');
assert.equal(stageStateLabel.prior, 'Prior cycle');
assert.equal(stageStateLabel.done, 'Completed');

// Active Round 1 waiting on human input
const activeRound1HumanTask = { ...activeRound1Task, needs_human: true };
assert.equal(stageState(activeRound1HumanTask, 'round-1'), 'human');

// 4. stageState during active Round 2 after Human Gate was previously visited
const activeRound2Task = {
  status: 'active',
  stage: 'review',
  needs_human: false,
  rounds: [
    { n: 1, kind: 'auto', status: 'done' },
    { n: 2, kind: 'feedback', status: 'in progress' },
  ],
  review: {
    cycles: [
      { id: 1, round: null },
      { id: 2, round: 1 },
      { id: 3, round: 2 },
    ],
  },
  judge: {
    verdicts: [
      { cycle: 1, kind: 'rework' },
      { cycle: 2, kind: 'pass' },
    ],
  },
  human_gate: { page: 'review-guide.md' },
  history: [{ stage: 'human-gate', action: 'judge.land.verify' }],
};
assert.equal(activeDisplayStage(activeRound2Task), 'round-2');
assert.equal(stageState(activeRound2Task, 'build'), 'done');
assert.equal(stageState(activeRound2Task, 'round-1'), 'done');
assert.equal(stageState(activeRound2Task, 'round-2'), 'current');
assert.equal(stageState(activeRound2Task, 'review'), 'prior');
assert.equal(stageState(activeRound2Task, 'judge'), 'prior');
assert.equal(stageState(activeRound2Task, 'human-gate'), 'prior');
assert.equal(stageState(activeRound2Task, 'finish'), 'upcoming');

// 5. stageState once task reaches Human Gate -> Build, Round 1..2, Review, Judge are all Completed (done)
const humanGateTask = {
  ...activeRound2Task,
  stage: 'human-gate',
  needs_human: true,
  rounds: [
    { n: 1, kind: 'auto', status: 'done' },
    { n: 2, kind: 'feedback', status: 'done' },
  ],
};
assert.equal(activeDisplayStage(humanGateTask), 'human-gate');
for (const id of ['clarify', 'prototype', 'plan', 'build', 'round-1', 'round-2', 'review', 'judge']) {
  assert.equal(stageState(humanGateTask, id), 'done', `expected ${id} to be done at human-gate`);
}
assert.equal(stageState(humanGateTask, 'human-gate'), 'human');
assert.equal(stageState(humanGateTask, 'finish'), 'upcoming');

// 6. stageState once task reaches Finish (active and merged)
const finishActiveTask = {
  ...humanGateTask,
  stage: 'finish',
  needs_human: false,
  human_gate: { acceptance: { by: 'Oleg' } },
};
for (const id of ['clarify', 'prototype', 'plan', 'build', 'round-1', 'round-2', 'review', 'judge', 'human-gate']) {
  assert.equal(stageState(finishActiveTask, id), 'done', `expected ${id} to be done at active finish`);
}
assert.equal(stageState(finishActiveTask, 'finish'), 'current');

const mergedTask = { ...finishActiveTask, status: 'merged' };
for (const id of ['build', 'round-1', 'round-2', 'review', 'judge', 'human-gate', 'finish']) {
  assert.equal(stageState(mergedTask, id), 'done', `expected ${id} to be done when merged`);
}

// 7. layoutCompactDag invariants: Build phases followed by + R1, + R2 after leaf phases
const phases = [
  { n: 1, title: 'Backend', status: 'done', waits: [] },
  { n: 2, title: 'Frontend', status: 'done', waits: [1] },
];
const rounds = [
  { n: 1, kind: 'auto', status: 'done' },
  { n: 2, kind: 'feedback', status: 'in progress' },
];
const dag = layoutCompactDag(phases, rounds, [], [], null, activeRound2Task);
assert.deepEqual(
  dag.nodes.map(n => ({ key: n.key, kind: n.kind, code: n.code })),
  [
    { key: 'P1', kind: 'phase', code: 'P1' },
    { key: 'P2', kind: 'phase', code: 'P2' },
    { key: 'R1', kind: 'round', code: '+ R1' },
    { key: 'R2', kind: 'round', code: '+ R2' },
  ],
);
const byKey = new Map(dag.nodes.map(n => [n.key, n]));
assert.ok(byKey.get('P2').x > byKey.get('P1').x, 'P2 should follow P1');
assert.ok(byKey.get('R1').x > byKey.get('P2').x, 'R1 should follow leaf phase P2');
assert.ok(byKey.get('R2').x > byKey.get('R1').x, 'R2 should follow R1');
assert.deepEqual(
  dag.edges.map(e => e.key),
  ['P1-P2', 'P2-R1', 'R1-R2'],
);
assert.equal(byKey.get('R2').status, 'in progress');
"""


class UiStageOrderTests(unittest.TestCase):
    def test_dashboard_inline_scripts_valid_js_syntax(self):
        html = DASHBOARD_PATH.read_text(encoding="utf-8")
        scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", html, flags=re.DOTALL)
        inline_scripts = [body for body in scripts if body.strip()]
        self.assertTrue(inline_scripts, "expected inline <script> blocks in dashboard.html")
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            for idx, body in enumerate(inline_scripts):
                js_path = tmp / f"dashboard-script-{idx}.js"
                js_path.write_text(body, encoding="utf-8")
                proc = subprocess.run(
                    ["node", "--check", str(js_path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"JS syntax error in inline script #{idx}:\n{proc.stderr}",
                )

    def test_stage_order_state_and_dag_invariants(self):
        proc = subprocess.run(
            ["node", "--input-type=module"],
            input=JS_STAGE_ORDER_TESTS,
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Dashboard stage-order JS tests failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )


if __name__ == "__main__":
    unittest.main()
