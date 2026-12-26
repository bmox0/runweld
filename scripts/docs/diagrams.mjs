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
.doc { fill: var(--paper) } .cli { fill: #ece8f3 } .agent { fill: #e6f1ec } .human { fill: #ffe7ac } .queue { fill: #e8eef9 }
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
  [700, 'Waiting on you', 'human'],
  [862, 'Running', 'agent'],
  [975, 'Queued', 'queue'],
  [1088, 'Completed', 'cli'],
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
      const color = { running: 'agent', waiting: 'human', queued: 'queue', completed: 'cli' }[state]
      const statusText =
        state === 'queued'
          ? 'Queued'
          : { 'human-gate': 'Human Gate', finish: 'Merged' }[stage] || stage[0].toUpperCase() + stage.slice(1)
      node(
        901,
        py + 48 * (k - 0.5),
        335,
        40,
        text(16, 26, task, 'task', 'start') +
          '<path class="rule" style="stroke:#514956;opacity:.35" d="M218 7v26"/>' +
          text(276, 26, statusText, 'body'),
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
  'Two Iron Gates: agree on what to build before execution, verify the result after. Between them the factory runs autonomously.',
  [
    [
      ['human', 'Describe the goal', 'Start a feature or bug in your terminal'],
      ['out', 'cli', 'runweld task start', 'Create branch, worktree and run.toml'],
    ],
    [
      ['agent', 'Hot Planner prepares', 'Clarify scope or reproduce a bug'],
      ['in', 'agent', 'Parallel Scouts', 'Inspect code, specs and tests'],
      [1, 'agent', 'Optional Prototyper', 'Build a throwaway preview artifact'],
    ],
    [
      ['agent', 'Draft spec, plan and summary', 'Write spec.md, plan.md and summary.md'],
      ['in', 'cli', 'External plan import', 'Planner verifies, adapts and summarizes'],
      ['out', 'cli', 'Validate &amp; baseline', 'Check plan, territories and baseline'],
    ],
    [
      ['human', 'Iron Gate #1 · Approve plan', 'Confirm shared intent with --revision'],
      ['in', 'doc', 'Task settings', 'Spec digest, plan, summary, run.toml'],
      ['out', 'cli', 'Freeze and snapshot', 'Save revision snapshot and open Build'],
    ],
    [
      ['cli', 'Engine schedules ready phases', 'Run independent work in parallel'],
      [1, 'agent', 'Implementer A', 'Code, test and commit'],
      [1, 'agent', 'Implementer B', 'Code, test and commit'],
    ],
    [
      ['cli', 'Validate phase reports', 'Check commits, territories and checks'],
      null,
      ['out', 'cli', 'Local herdr-core', 'Task terminal with nested workers'],
    ],
    [
      ['cli', 'Review the current revision', 'Run checks and independent review'],
      ['in', 'agent', 'Verifier', 'Run Done cases with step receipts'],
      ['ask', 'agent', 'Fix and recheck', 'Resolve failures and repeat review'],
    ],
    [
      ['agent', 'Fresh Judge', 'Map diff changes to plan and decide'],
      ['ask', 'human', 'Question or round limit', 'Decide in the terminal'],
      [-2, 'agent', 'Feedback round', 'Implement notes and reopen review'],
    ],
    [
      ['cli', 'Land and verify the result', 'Back up branch and verify final tree'],
      ['in', 'agent', 'Lander', 'Prepare commits and review guide'],
    ],
    [
      ['human', 'Iron Gate #2 · Human Gate', 'Verify we built what we agreed on'],
      [-4, 'human', 'Request changes', 'Record notes and start a round'],
      ['in', 'doc', 'Read-only dashboard', 'Inspect guide, diffs and captures'],
    ],
    [
      ['cli', 'runweld finish apply', 'Integrate accepted work and clean up'],
      ['out', 'cli', 'Local merge or PR/MR', 'ff-only, no-ff or merge-request'],
      ['out', 'agent', 'Reporter &amp; Retro', 'Final report; conditional finish retro'],
    ],
  ],
)

flow(
  'clarify-and-prototype',
  'Clarify and prototype',
  'Drive discovery natively or via runweld run --prep. Hot Planner, parallel Scouts and open questions persist across sessions.',
  [
    [
      ['human', 'Describe the goal', 'Start a feature or report a bug'],
      ['out', 'cli', 'runweld next --details', 'Recover saved context in any session'],
    ],
    [
      ['agent', 'Hot Planner investigates', 'Dispatch parallel Scouts before asking'],
      ['in', 'agent', 'Parallel Scouts', 'Inspect code, specs and run scripts'],
      ['in', 'doc', 'Project rules', 'Read AGENTS.md, docs/spec and ADRs'],
    ],
    [
      ['agent', 'Ask crisp questions', 'Persist open questions and Q&A in SQLite'],
      ['in', 'doc', 'Feature', 'Record proposal, context and options'],
      ['in', 'doc', 'Bug', 'Require repro command and red test'],
    ],
    [
      ['human', 'Reply or confirm scope', 'Use --message or approve in terminal'],
      ['in', 'cli', 'External plan import', 'Stage external plan for Planner'],
      [2, 'cli', 'Confirmed bug', 'Bypass Prototype directly to Plan'],
    ],
    [
      ['human', 'Optional prototype', 'Inspect preview in UI or skip'],
      ['in', 'agent', 'Prototyper', 'Write artifact inside task artifacts/'],
    ],
    [
      ['cli', 'Advance to unified Plan', 'Keep hot Planner or start via daemon'],
      ['in', 'cli', 'Local herdr-core', 'Nested worker terminals per task'],
      ['out', 'cli', 'With --detach', 'Report launch status to terminal'],
    ],
  ],
)

flow(
  'spec-and-plan',
  'Plan · Iron Gate #1',
  'One approval before Build confirms shared intent: optional spec.md, plan.md, free-form summary.md and run.toml.',
  [
    [
      ['agent', 'Planner drafts unified Plan', 'Write optional spec.md and plan.md'],
      ['in', 'doc', 'Discovery context', 'Settled Q&A, decisions and artifacts'],
      ['in', 'cli', 'plan import', 'Verify or adapt external Markdown'],
    ],
    [
      ['cli', 'Validate spec and compile', 'Reject placeholders, cycles and overlaps'],
      ['in', 'doc', 'Base rules', 'Check spec.md against docs/spec/'],
      ['in', 'doc', 'run.toml', 'Executors, checks, [[skills]], finish'],
    ],
    [
      ['agent', 'Write concise summary.md', 'Free-form human retelling (≤ 350 words)'],
      ['ask', 'human', 'Open plan questions', 'Holds back approval until answered'],
    ],
    [
      ['cli', 'runweld plan review --json', 'Bind spec, plan, summary and run.toml'],
      ['in', 'doc', 'Plan readiness', 'draft → valid → ready for approval'],
      ['in', 'cli', 'Baseline check', 'Verify clean base before approval'],
    ],
    [
      ['human', 'Iron Gate #1 · Approve once', 'Use runweld approve with --revision'],
      null,
      [-3, 'agent', 'Plan edits', 'Recompile and review new revision'],
    ],
    [
      ['cli', 'Freeze, snapshot and build', 'Approve spec and snapshot revision'],
      null,
      ['out', 'cli', 'Open Build', 'Clear Planner and schedule phases'],
    ],
  ],
)

flow(
  'build',
  'Build',
  'Parallel phases run in isolated phase worktrees. Host defaults cap concurrency at 2 agents and 1 check.',
  [
    [
      ['cli', 'P1 · Query format complete', 'Find ready phases within host limits'],
      ['in', 'doc', 'Approved plan', 'Territories, checks and dependencies'],
    ],
    [
      ['cli', 'Dispatch independent phases', 'Isolated phase worktrees and hc tabs'],
      [1, 'agent', 'P2 · Search index', 'Build index, run local phase checks'],
      [1, 'agent', 'P3 · Tag matching', 'Match tags, run local phase checks'],
    ],
    [['cli', 'Validate each report', 'Check commits, paths and local checks']],
    [
      ['cli', 'Close each phase', 'Merge phase commits; P4 becomes ready'],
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
  'Checks and fresh review come first. Verifier runs automated Done cases. Fresh Judge maps every diff change to the plan.',
  [
    [
      ['cli', 'Open a review cycle', 'Apply approved spec rules to docs/spec/'],
      ['in', 'doc', 'Approved plan', 'Checks, territories and Done cases'],
    ],
    [
      ['cli', 'Run full and required checks', 'Record outcomes on current HEAD'],
      ['in', 'agent', 'Fresh Reviewer', 'Review range (tracked files immutable)'],
    ],
    [
      ['cli', 'Identify eligible fixes', 'Check failures, defects and conventions'],
      null,
      [-1, 'agent', 'Fix and recheck', 'Commit fixes and repeat checks'],
    ],
    [
      ['agent', 'Verifier runs Done cases', 'Record step receipts for each case'],
      ['out', 'cli', 'Manual-only plan', 'Skip verifier cleanly to Judge'],
      ['out', 'doc', 'Human Gate cases', 'Save manual cases for Iron Gate #2'],
    ],
    [
      ['agent', 'Fresh Judge evaluates', 'Verify changes[] refs (tracked immutable)'],
      ['ask', 'agent', 'Evidence owed', 'Request reviewer or verifier evidence'],
      ['ask', 'human', 'Product question', 'Answer in the terminal'],
    ],
    [
      ['cli', 'Enforce verdict guards', 'Reject bogus refs or unplanned changes'],
      [-5, 'agent', 'Feedback round', 'Implement notes and reopen review'],
      ['ask', 'human', 'Auto-round limit', 'Grant a round or direct manual review'],
    ],
    [
      ['cli', 'Back up the judged tree', 'Prepare to land reviewable commits'],
      null,
      ['in', 'cli', 'Consecutive cap', 'Escalate a stopped verdict'],
    ],
  ],
)

flow(
  'human-gate-and-finish',
  'Human Gate and Finish',
  'Iron Gate #2: verify we built what we agreed on. Finish integrates the accepted commit and writes a portable final report.',
  [
    [['cli', 'Back up the judged tree', 'Preserve the original commits']],
    [['agent', 'Prepare reviewable commits', 'Write the review guide and explain any split']],
    [
      ['cli', 'runweld judge land record', 'Bind the resulting commit to the judged backup'],
      ['in', 'doc', 'Multiple commits', 'Explain why they remain separate'],
    ],
    [['cli', 'Verify the landed tree', 'Compare with the backup and publish the guide']],
    [
      ['human', 'Iron Gate #2 · Human Gate', 'Try the manual cases and inspect the diff'],
      ['in', 'doc', 'Read-only dashboard', 'Review the guide and evidence'],
      ['ask', 'agent', 'Feedback round', 'Apply notes, review and judge again'],
    ],
    [['human', 'Accept in the terminal', 'Use the page revision for the landed commit']],
    [
      ['cli', 'runweld finish apply', 'Check the approved finish mode'],
      ['out', 'cli', 'Local · ff-only or no-ff', 'Merge and clean up without pushing'],
      ['out', 'agent', 'Reporter &amp; Retro', 'Final report; conditional finish retro'],
    ],
    [
      ['human', 'External integration only', 'Push and open the pull or merge request'],
      ['in', 'doc', 'merge-request', 'Follow the printed instructions'],
      ['out', 'cli', 'runweld finish link', 'Record the external request URL'],
    ],
    [
      ['cli', 'runweld finish confirm', 'Record the external merge and clean up'],
      ['in', 'human', 'Merge externally', 'Confirm only after the merge'],
      ['out', 'agent', 'Reporter &amp; Retro', 'Final report; conditional finish retro'],
    ],
  ],
)

flow(
  'roles-and-handoffs',
  'Roles and handoffs',
  'Primary and Secondary tiers assign all 9 roles unless overridden. Active roles run commands while Engine verifies invariants.',
  [
    [
      ['agent', 'Planner (hot session)', 'Guide prep, adapt imports, draft Plan'],
      ['in', 'agent', 'Scout (fresh)', 'Parallel repo reconnaissance'],
      ['out', 'agent', 'Prototyper (fresh)', 'Throwaway preview in artifacts/'],
    ],
    [
      ['cli', 'Daemon and Engine', 'Coordinate runs, leases and invariants'],
      ['in', 'human', 'Iron Gates #1 and #2', 'Approve plan before, accept result after'],
      ['out', 'cli', 'Local herdr-core', 'Task terminal and nested workers'],
    ],
    [
      ['agent', 'Implementer (phase / fix)', 'Build ready phases, fixes and rounds'],
      null,
      ['out', 'cli', 'Engine guards', 'Verify commits, territories and checks'],
    ],
    [
      ['agent', 'Reviewer (fresh)', 'Review commits (tracked files immutable)'],
      ['in', 'doc', 'Review range', 'Inspect exact diff and project rules'],
      ['out', 'agent', 'Verifier (fresh)', 'Run Done cases with step receipts'],
    ],
    [
      ['agent', 'Judge (fresh)', 'Map changes[] refs (tracked immutable)'],
      null,
      ['ask', 'human', 'You', 'Answer questions or grant a round'],
    ],
    [
      ['agent', 'Lander (fresh)', 'Shape commits and write review guide'],
      null,
      ['out', 'cli', 'Engine', 'Verify landed tree == backup tree'],
    ],
    [
      ['human', 'Iron Gate #2 and Finish', 'Accept in terminal and integrate work'],
      ['in', 'doc', 'Read-only UI', 'Inspect guide, diffs and reports'],
      ['out', 'agent', 'Reporter &amp; Retro', 'Final report; conditional finish retro'],
    ],
  ],
)
