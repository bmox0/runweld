import { state } from './sample.mjs'

export const diagrams = {}
const header = (
  title,
  height,
) => `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1280 ${height}" style="display:block;background:#fffefa">
<style>
:root { color-scheme: light; --paper: #fffefa; --ink: #342d3b; --line: #514956 }
svg { font-family: "Chalkboard SE", "Comic Sans MS", system-ui, sans-serif; fill: var(--ink) }
.brand { font: italic bold 46px Georgia, serif; letter-spacing: -2.5px }
.title { font-size: 32px; font-weight: 600 }
.name { font-size: 22px; font-weight: 600 }
.body, .edge, .legend, .intro { font-family: "Helvetica Neue", Arial, sans-serif }
.body, .intro { font-size: 17px }
.legend, .edge { font-size: 16px }
.edge { fill: #564b5d }
.box { stroke: var(--line); stroke-width: 1.7; stroke-linejoin: round }
.doc { fill: var(--paper) } .cli { fill: #ece8f3 } .agent { fill: #e6f1ec } .human { fill: #ffe7ac }
.wire { fill: none; stroke: var(--line); stroke-width: 1.7; stroke-linejoin: round; stroke-linecap: round }
.rule { stroke: #c9c3c8; fill: none }

.column {font-size:23px;font-weight:600}
.task {font-size:19px;font-weight:600}
.code {font-family:Menlo,monospace;font-size:16px}
</style><defs><marker id="factory-arrow" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" orient="auto"><path d="M2 1.5 L8.5 5 L2 8.5" fill="none" stroke="#514956" stroke-width="1.5" stroke-linecap="round"/></marker></defs>
<g transform="translate(47 21) scale(.43)" fill="#443753"><path d="M8 14C35 24 62 39 82 61c8 8 12 15 15 20 8-7 17-7 24 2l13 3-14 5c-7 0-11 2-17 9-11 13-26 15-43 10l-36 16 22-23-36 8 41-25C38 66 21 39 8 14Zm103 69a2.1 2.1 0 1 0 0 4.2 2.1 2.1 0 0 0 0-4.2Z" fill-rule="evenodd"/><path d="M60 22c19 14 34 31 39 53l-2 1c-5-9-12-18-20-26-4-10-10-19-17-28Z"/><path d="m123 91 5-2 4 11 5-2 2 5-15 6-2-5 5-2Z"/></g>
<text x="118" y="64" class="brand" text-anchor="start">Runweld</text>
<path d="M336 28 l-1 40" class="rule"/>
<text class="title" x="356" y="63">${title}</text>
<path class="rule" d="M44 85 Q642 83 1236 85"/>`
let svg = header('How factories work', 884)
const text = (x, y, s, cls = 'name', anchor = 'middle') =>
  `<text x="${x}" y="${y}" class="${cls}" text-anchor="${anchor}">${s}</text>`
const panel = (w, h, fill = 'doc') =>
  `<path class="box ${fill}" d="M10 1 Q${Math.round(w * 0.52)} -1 ${w - 10} 1 Q${w} 0 ${w - 1} 10 L${w - 0.5} ${h - 10} Q${w} ${h} ${w - 10} ${h - 1} Q${Math.round(w * 0.46)} ${h + 1} 10 ${h - 1} Q0 ${h} 1 ${h - 10} L.5 10 Q0 2 10 1 Z"/>`
const node = (x, mid, w, h, body, fill = 'doc') => {
  svg += `<g transform="translate(${x} ${mid - h / 2})">${panel(w, h, fill)}${body}</g>\n`
}
function branch(x, y, to, centers) {
  const m = (x + to) / 2
  for (const end of centers) {
    const d = Math.sign(end - y) * 10
    const line =
      d === 0
        ? `M${x} ${y} H${to - 3}`
        : `M${x} ${y} H${m - 10} Q${m} ${y} ${m} ${y + d} V${end - d} Q${m} ${end} ${m + 10} ${end} H${to - 3}`
    svg += `<path class="wire" d="${line}" marker-end="url(#factory-arrow)"/>\n`
  }
}
for (const [x, s, f] of [
  [821, 'Waiting on you', 'human'],
  [994, 'Running', 'agent'],
  [1120, 'Completed', 'cli'],
])
  svg += `<rect x="${x}" y="42" width="15" height="15" rx="3" class="box ${f}"/>` + text(x + 24, 55, s, 'legend', 'start')
for (const [x, s, caption] of [
  [181, 'State directory', 'One execution daemon'],
  [490, 'Factories', 'Shared agent settings'],
  [747, 'Projects', 'Linked Git checkouts'],
  [1068, 'Tasks', 'Current stage or outcome'],
])
  svg += text(x, 126, s, 'column') + text(x, 151, caption, 'edge')
const mid = 487
const folder = (y) => `<path class="wire" d="M25 ${y + 8}v-16h8l3 3h11v13z M26 ${y - 2}h20"/>`
const row = (y, name, label) => folder(y) + text(59, y + 6, name, 'code', 'start') + text(253, y + 6, label, 'edge', 'end')
node(
  44,
  mid - 11,
  274,
  222,
  text(137, 34, '~/.local/state/runweld/', 'code') +
    '<path class="rule" d="M16 53 H258"/>' +
    '<path class="wire" d="M25 73 c0-6 21-6 21 0 v12 c0 6-21 6-21 0 z M25 73 c0 6 21 6 21 0 M25 79 c0 6 21 6 21 0"/>' +
    text(59, 85, 'runweld.db', 'code', 'start') +
    text(253, 85, 'State', 'edge', 'end') +
    '<rect x="10" y="103" width="254" height="37" rx="6" fill="#efede8"/>' +
    row(121, 'factories/', 'Settings') +
    row(162, 'tasks/', 'Task files') +
    row(199, 'trees/', 'Worktrees'),
)
branch(318, mid, 398, [mid - 216, mid, mid + 216])
state.factories.forEach(({ name }, i) => {
  const projects = state.projects.filter((p) => p.factory === name)
  const agents = ['Codex · OpenCode', 'Codex', 'Antigravity'][i]
  const y = mid + 216 * (i - 1)
  node(398, y, 184, 78, text(92, 34, name) + text(92, 59, agents, 'edge'))
  branch(582, y, 661, [y - 51, y + 51])
  projects.forEach(({ name: project, tasks }, j) => {
    const py = y + 102 * (j - 0.5)
    node(661, py, 172, 54, text(86, 35, project))
    branch(833, py, 901, [py - 24, py + 24])
    const examples = project === 'Reports' ? tasks.slice(1, 3) : tasks
    examples.forEach(({ plan, stage, state }, k) => {
      const task = plan.title
      const color = { running: 'agent', waiting: 'human', completed: 'cli' }[state]
      stage = { 'human-gate': 'Human Gate', finish: 'Merged' }[stage] || stage[0].toUpperCase() + stage.slice(1)
      node(
        901,
        py + 48 * (k - 0.5),
        335,
        40,
        text(16, 26, task, 'task', 'start') +
          '<path class="rule" style="stroke:#514956;opacity:.35" d="M218 7v26"/>' +
          text(276, 26, stage, 'body'),
        color,
      )
    })
  })
})
svg +=
  '<path class="rule" d="M44 819 Q540 817 1236 819"/>' +
  text(44, 858, 'CSV export task files', 'task', 'start') +
  text(274, 858, '~/.local/state/runweld/tasks/work/reports/2026-12-12-csv-export/', 'code', 'start') +
  '</svg>'
diagrams['diagrams/factory-overview'] = svg

// Each row advances down the center. Side branches can supply input, return later or end.
function flow(file, title, description, rows) {
  const y = (i) => 201 + i * 119
  svg = header(title, y(rows.length - 1) + 77)
  for (const [x, label, color] of [
    [885, 'You', 'human'],
    [974, 'Agent', 'agent'],
    [1087, 'Engine / CLI', 'cli'],
  ])
    svg +=
      `<rect x="${x}" y="42" width="15" height="15" rx="3" class="box ${color}"/>` + text(x + 24, 55, label, 'legend', 'start')
  svg += text(44, 126, description, 'body', 'start')
  function box(cx, cy, w, [color, label, detail]) {
    node(cx - w / 2, cy, w, 76, text(w / 2, 32, label) + text(w / 2, 58, detail, 'body'), color)
  }
  function arrow(path, dashed = false) {
    svg += `<path class="wire" d="${path}" stroke-dasharray="${dashed ? '6 5' : 'none'}" marker-end="url(#factory-arrow)"/>`
  }
  rows.forEach(([main, left, right], i) => {
    const cy = y(i)
    box(640, cy, 460, main)
    if (i) arrow(`M640 ${cy - 81} V${cy - 41}`)
    for (const [side, item] of [
      [-1, left],
      [1, right],
    ]) {
      if (!item) continue
      const [mode, ...content] = item
      const cx = 640 + 434 * side
      box(cx, cy, 338, content)
      const edge = 640 + 230 * side
      const near = cx - 169 * side
      if (mode === 'in') arrow(`M${near} ${cy} H${edge + 3 * side}`)
      else arrow(`M${edge} ${cy} H${near - 3 * side}`, mode !== 'out')
      if (typeof mode === 'number') {
        const end = y(i + mode)
        const bend = end - Math.sign(mode) * 59
        if (mode < -1) {
          arrow(`M${cx + side * 169} ${cy} H${640 + side * 623} V${bend} H${640 + side * 137} V${end + 41}`, true)
          continue
        }
        arrow(`M${cx} ${cy + Math.sign(mode) * 38} V${bend} H${640 + side * 137} V${end - Math.sign(mode) * 41}`, true)
      }
    }
  })
  diagrams[file === 'workflow-board' ? 'diagrams/' + file : 'diagrams/stages/' + file] = svg + '</svg>'
}

flow(
  'workflow-board',
  'How it works',
  'Follow the center from a goal to a merge. The daemon coordinates agent work. You approve each checkpoint in the terminal.',
  [
    [
      ['human', 'Describe the task', 'Start in your native AI terminal'],
      ['out', 'cli', 'runweld task start', 'Create a branch and worktree'],
    ],
    [
      ['agent', 'Clarify the goal', 'Save questions, answers and decisions'],
      ['in', 'doc', 'Project rules', 'Read the code and docs/spec/'],
      [1, 'agent', 'Optional prototype', 'Try a variant or skip it'],
    ],
    [
      ['cli', 'Submit work to the daemon', 'Start the planner with the saved decisions'],
      ['in', 'human', 'Bug report', 'Confirm the command and failing test'],
      ['out', 'cli', 'Local herdr-core', 'One terminal per agent attempt'],
    ],
    [
      ['agent', 'Planner drafts the spec', 'Describe what changes and why'],
      null,
      ['out', 'cli', 'Validate the draft', 'Check against the base rules'],
    ],
    [['human', 'Approve the spec', 'Or confirm that no rules change']],
    [
      ['agent', 'Planner writes the plan', 'Define phases, checks and Done cases'],
      ['in', 'doc', 'Task settings', 'Review the effective run.toml'],
    ],
    [
      ['human', 'Approve the plan', 'Confirm the reviewed revision'],
      null,
      ['out', 'cli', 'Freeze run settings', 'Open Build on approval'],
    ],
    [
      ['cli', 'Engine schedules ready phases', 'Run independent work in parallel'],
      [1, 'agent', 'Implementer A', 'Code, test and commit'],
      [1, 'agent', 'Implementer B', 'Code, test and commit'],
    ],
    [['cli', 'Validate phase reports', 'Check results, commits and ownership']],
    [
      ['cli', 'Review the current revision', 'Run checks and independent review'],
      null,
      ['ask', 'agent', 'Fix and recheck', 'Resolve failures and repeat review'],
    ],
    [
      ['cli', 'Choose how to verify Done cases', 'Save manual cases for Human Gate'],
      ['out', 'human', 'Small gate', 'Try all cases at Human Gate'],
      ['out', 'agent', 'Normal gate', 'Run automated E2E cases'],
    ],
    [
      ['agent', 'Fresh Judge', 'Assess evidence and issue a verdict'],
      ['ask', 'human', 'Question or round limit', 'Decide in the terminal'],
      [-2, 'agent', 'Feedback round', 'Implement the requested changes'],
    ],
    [
      ['cli', 'Land and verify the result', 'Back up the branch and verify the final tree'],
      ['in', 'agent', 'Lander', 'Prepare commits and a review guide'],
    ],
    [
      ['human', 'Human Gate', 'Inspect the guide and accept in the terminal'],
      [-4, 'human', 'Request changes', 'Record notes and start a round'],
      ['in', 'doc', 'Read-only dashboard', 'Inspect diffs and screenshots'],
    ],
    [
      ['cli', 'runweld finish apply', 'Use the approved integration mode'],
      ['out', 'cli', 'Local merge', 'ff-only or no-ff, without a push'],
      ['out', 'human', 'Pull or merge request', 'Open externally, link and confirm'],
    ],
  ],
)

flow(
  'clarify-and-prototype',
  'Clarify and prototype',
  'Your native agent records discovery in Runweld. A fresh session can resume from the saved answers and artifacts.',
  [
    [
      ['human', 'Describe the goal', 'Start a feature or report a bug'],
      ['out', 'cli', 'runweld next --details', 'Recover the current context'],
    ],
    [
      ['agent', 'Inspect the worktree', 'Trace behavior before asking questions'],
      ['in', 'doc', 'Project rules', 'Read docs/spec/ and ADRs'],
      ['out', 'doc', 'Relevant evidence', 'Find existing code and tests'],
    ],
    [
      ['agent', 'Clarify the request', 'Save questions, answers and decisions'],
      ['in', 'doc', 'Feature', 'Record the proposal and options'],
      ['in', 'doc', 'Bug', 'Save the command and test patch'],
    ],
    [
      ['human', 'Confirm the scope or reproduction', 'Agree on what success looks like'],
      ['in', 'doc', 'Clear feature', 'Skip Clarify with explicit consent'],
      [2, 'cli', 'Confirmed bug', 'Bypass Prototype'],
    ],
    [
      ['human', 'Feature prototype', 'Approve a variant or skip this stage'],
      ['in', 'agent', 'Optional prototype', 'Save the artifact and feedback'],
    ],
    [
      ['cli', 'Submit the task to the daemon', 'Use the saved answers and artifacts'],
      ['out', 'cli', 'Foreground', 'Wait for the next outcome'],
      ['out', 'cli', 'With --detach', 'Report launch status to the terminal'],
    ],
    [
      ['agent', 'Planner drafts the spec', 'Pause for your approval'],
      ['in', 'cli', 'Local herdr-core', 'Start hc on demand for a new run'],
    ],
  ],
)

flow(
  'spec-and-plan',
  'Spec and plan',
  'You approve the product rules before the planner drafts the implementation plan. Each approval opens a separate stage.',
  [
    [
      ['agent', 'Draft the specification', 'Write the proposed changes in spec.md'],
      ['in', 'doc', 'Discovery handoff', 'Goals, choices and constraints'],
      ['in', 'doc', 'Base rules', 'Read docs/spec/ at the base commit'],
    ],
    [['cli', 'runweld spec check', 'Validate changes against existing rules']],
    [
      ['human', 'Approve the spec', 'Confirm the behavior in your terminal'],
      ['in', 'human', 'No rule changes', 'Confirm and record the reason'],
    ],
    [
      ['agent', 'Write plan.md and summary.md', 'Assign dependencies, files and Done cases'],
      null,
      ['in', 'doc', 'Task settings', 'Factory and project defaults'],
    ],
    [
      ['cli', 'Compile the plan', 'Validate phases, file ownership and dependencies'],
      ['in', 'doc', 'run.toml', 'Executors, checks and finish mode'],
    ],
    [
      ['cli', 'runweld plan review --json', 'Show the summary, settings and revision'],
      ['in', 'doc', 'Revision inputs', 'Spec digest, plan, summary, settings'],
    ],
    [
      ['human', 'Approve the reviewed revision', 'Use runweld approve with --revision'],
      null,
      [-2, 'agent', 'Plan edits', 'Recompile and review again'],
    ],
    [['cli', 'Open Build', 'Freeze run settings and dispatch ready phases']],
  ],
)

flow(
  'build',
  'Build',
  'Phases share the task worktree. Each phase has its own session and assigned files. Up to three phases run at once by default.',
  [
    [
      ['cli', 'P1 · Query format complete', 'Find ready phases and available worker slots'],
      ['in', 'doc', 'Approved plan', 'Territories, checks and dependencies'],
    ],
    [
      ['cli', 'Dispatch independent phases', 'Give each worker a brief and its own hc terminal'],
      [1, 'agent', 'P2 · Search index', 'Build the index and run checks'],
      [1, 'agent', 'P3 · Tag matching', 'Match tags and run checks'],
    ],
    [['cli', 'Validate each report', 'Verify commits, assigned paths and check results']],
    [
      ['cli', 'Close each phase', 'P4 becomes ready when both P2 and P3 close'],
      null,
      [-1, 'agent', 'Rejected report', 'Fix the issue and resubmit'],
    ],
    [
      ['agent', 'P4 · Search API', 'Combine the index and tag matcher'],
      ['in', 'doc', 'Phase inputs', 'Use the interfaces from P2 and P3'],
    ],
    [['cli', 'Check the remaining work', 'Repeat until all phases have closed']],
    [['cli', 'runweld review start', 'Apply approved rules and open a review cycle']],
  ],
)

flow(
  'review-and-judge',
  'Review and Judge',
  'Checks and independent review run together. A fix triggers a recheck in the same cycle. A feedback round opens a new cycle.',
  [
    [
      ['cli', 'Open a review cycle', 'Apply the spec and select the gate for this diff'],
      ['in', 'doc', 'Approved plan', 'Checks and Done cases'],
    ],
    [
      ['cli', 'Run full and required checks', 'Record outcomes against the revision'],
      ['in', 'agent', 'Independent review', 'Review the assigned commit range'],
    ],
    [
      ['cli', 'Identify eligible fixes', 'Check failures, defects and rule violations'],
      null,
      [-1, 'agent', 'Fix and recheck', 'Commit fixes and rerun checks'],
    ],
    [
      ['cli', 'Choose how to verify Done cases', 'Save manual cases for Human Gate'],
      ['out', 'human', 'Small gate', 'Try all cases at Human Gate'],
      ['out', 'agent', 'Normal gate', 'Verify automated cases on this revision'],
    ],
    [
      ['agent', 'Fresh, read-only Judge', 'Reassess after new evidence or a human answer'],
      ['ask', 'agent', 'Evidence owed', 'Get reviewer or verifier evidence'],
      ['ask', 'human', 'Product question', 'Answer in the terminal'],
    ],
    [
      ['cli', 'Evaluate the verdict', 'Pass continues to landing'],
      [-5, 'agent', 'Feedback round', 'Implement notes and reopen review'],
      ['ask', 'human', 'Auto-round limit', 'Grant a round or direct manual review'],
    ],
    [
      ['cli', 'Back up the judged tree', 'Prepare to shape clean commits'],
      null,
      ['in', 'cli', 'Consecutive round limit', 'Escalate a stopped verdict'],
    ],
  ],
)

flow(
  'human-gate-and-finish',
  'Human Gate and finish',
  'Check the landed revision before accepting. Finish verifies the accepted commit and guide before integration.',
  [
    [['cli', 'Back up the judged tree', 'Preserve the original commits']],
    [['agent', 'Prepare reviewable commits', 'Write the review guide and explain any split']],
    [
      ['cli', 'runweld judge land record', 'Bind the resulting commit to the judged backup'],
      ['in', 'doc', 'Multiple commits', 'Explain why they remain separate'],
    ],
    [['cli', 'Verify the landed tree', 'Compare with the backup and publish the guide']],
    [
      ['human', 'Review at Human Gate', 'Try the manual cases and inspect the diff'],
      ['in', 'doc', 'Read-only dashboard', 'Review the guide and evidence'],
      ['ask', 'agent', 'Feedback round', 'Apply notes, review and judge again'],
    ],
    [['human', 'Accept in the terminal', 'Use the page revision for the landed commit']],
    [
      ['cli', 'runweld finish apply', 'Check the approved finish mode'],
      ['out', 'cli', 'Local · ff-only or no-ff', 'Merge and clean up without pushing'],
    ],
    [
      ['human', 'External integration only', 'Push and open the pull or merge request'],
      ['in', 'doc', 'merge-request', 'Follow the printed instructions'],
      ['out', 'cli', 'runweld finish link', 'Record the external request URL'],
    ],
    [
      ['cli', 'runweld finish confirm', 'Record the external merge and clean up'],
      ['in', 'human', 'Merge externally', 'Confirm only after the merge'],
    ],
  ],
)

flow(
  'roles-and-handoffs',
  'Roles and handoffs',
  'These are the default assignments. Override individual roles in factory.toml, project.toml or the task’s run.toml.',
  [
    [
      ['agent', 'Native AI agent', 'Lead Clarify and optional Prototype'],
      ['in', 'human', 'You', 'Set the goal and settle open choices'],
      ['out', 'cli', 'Runweld CLI', 'Save decisions and artifacts'],
    ],
    [
      ['cli', 'Execution daemon', 'Coordinate runs and recover eligible work'],
      ['in', 'doc', 'Run request', 'Foreground or detached'],
      ['out', 'doc', 'Read-only dashboard', 'Show progress and artifacts'],
    ],
    [
      ['cli', 'Engine', 'Schedule work and validate saved results'],
      ['out', 'cli', 'Local herdr-core', 'One terminal per agent attempt'],
      ['out', 'doc', 'Task history', 'Keep attempts, logs and decisions'],
    ],
    [
      ['agent', 'Planner · primary', 'Draft the spec, then the plan and summary'],
      ['out', 'human', 'You', 'Approve each checkpoint separately'],
    ],
    [
      ['agent', 'Implementers · secondary', 'Build ready phases, fixes and rounds'],
      null,
      ['out', 'cli', 'Engine', 'Validate reports and run checks'],
    ],
    [
      ['agent', 'Independent reviewer', 'Primary for the first review in cycle 1'],
      ['in', 'doc', 'Review range', 'Compare the relevant commits'],
      ['out', 'agent', 'Secondary reviewer', 'Handle rechecks and later cycles'],
    ],
    [['agent', 'Verifier · secondary', 'Check automated Done cases when required']],
    [
      ['agent', 'Judge · primary', 'Issue each verdict in a fresh context'],
      null,
      ['ask', 'human', 'You', 'Answer questions or grant a round'],
    ],
    [
      ['agent', 'Lander · secondary', 'Prepare commits and a guide for review'],
      ['out', 'cli', 'Engine', 'Verify the landed tree'],
    ],
    [['human', 'You', 'Accept the work or request a round'], null, ['out', 'cli', 'Finish', 'Integrate the accepted revision']],
  ],
)
