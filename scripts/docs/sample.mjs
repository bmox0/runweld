const projects = []
const labels = {
  waiting: 'Waiting on you',
  running: 'Running',
  queued: 'Queued',
  blocked: 'Blocked',
  idle: 'Idle',
  completed: 'Completed',
  cancelled: 'Cancelled',
}

const defaultProfile = 'balanced'
const defaultTiers = {
  primary: { provider: 'codex', model: 'gpt-5.4', effort: 'high' },
  secondary: { provider: 'codex', model: 'gpt-5.4-mini', effort: 'medium' },
}
const defaultAssignments = [
  { role: 'planner', scope: '', tier: 'primary', ...defaultTiers.primary, override: false },
  { role: 'scout', scope: '', tier: 'secondary', ...defaultTiers.secondary, override: false },
  { role: 'prototyper', scope: '', tier: 'secondary', ...defaultTiers.secondary, override: false },
  { role: 'implementer', scope: '', tier: 'secondary', ...defaultTiers.secondary, override: false },
  { role: 'reviewer', scope: 'full', tier: 'primary', ...defaultTiers.primary, override: false },
  { role: 'reviewer', scope: 'delta', tier: 'secondary', ...defaultTiers.secondary, override: false },
  { role: 'verifier', scope: '', tier: 'secondary', ...defaultTiers.secondary, override: false },
  { role: 'judge', scope: '', tier: 'primary', ...defaultTiers.primary, override: false },
  { role: 'lander', scope: '', tier: 'secondary', ...defaultTiers.secondary, override: false },
  { role: 'reporter', scope: '', tier: 'secondary', ...defaultTiers.secondary, override: false },
]

function project(factory, name, rows) {
  const slug = name.toLowerCase()
  const key = factory + '/' + slug
  const tasks = rows.map(([title, stage, state, goal, checkpoint], i) => {
    const id = title.toLowerCase().replaceAll(' ', '-')
    return {
      id,
      uid: key + ':' + id,
      project_key: key,
      project_slug: slug,
      factory,
      branch: 'runweld/' + id,
      workspace: 'worktree',
      worktree: '/workspace/trees/' + key + '/' + id,
      created_at: `2026-12-${String(14 - i).padStart(2, '0')}T02:00:00Z`,
      title,
      plan: { title, phases: [], questions: [], qa: [], imported: null, revisions: [] },
      stage,
      goal,
      state,
      state_label: labels[state],
      status: state === 'completed' ? 'merged' : state === 'cancelled' ? 'cancelled' : 'active',
      needs_human: state === 'waiting',
      checkpoint,
      human_prompt: checkpoint && goal,
      history: [],
      skipped_stages: [],
      notes: [],
    }
  })
  projects.push({
    name,
    factory,
    slug,
    key,
    branch: 'main',
    path: '/workspace/' + slug,
    checkout_exists: true,
    tasks,
    active_count: tasks.filter((t) => t.status === 'active').length,
    queued_count: tasks.filter((t) => t.state === 'queued').length,
    needs_human_count: tasks.filter((t) => t.needs_human).length,
  })
  return tasks
}

const [digest, csv, search, , , , , colPrefs] = project('work', 'Reports', [
  ['Weekly digest', 'plan', 'waiting', 'Review the schedule and delivery rules.', 'plan-approval'],
  ['CSV export', 'human-gate', 'waiting', 'Check the exported file before merging.', 'human-acceptance'],
  ['Report search', 'build', 'running', 'Find reports by title, owner or tag.'],
  ['Saved views', 'review', 'running', 'Restore filters when reopening a view.'],
  ['Audit log', 'build', 'queued', 'Record report exports and edits.'],
  ['Chart labels', 'judge', 'blocked', 'Describe trends for screen readers.'],
  ['Date ranges', 'review', 'idle', 'Compare two reporting periods.'],
  ['Column preferences', 'finish', 'completed', 'Remember column order per user.'],
  ['Print layout', 'plan', 'cancelled', 'Keep legends on the same page.'],
])
const [invites] = project('work', 'Accounts', [
  ['Team invitations', 'plan', 'waiting', 'Confirm the link expiration policy.', 'plan-questions'],
  ['Passkey sign-in', 'build', 'running', 'Sign in without a password.'],
])
project('personal', 'Planner', [
  ['Weekly view', 'plan', 'waiting', 'Check the week start setting.', 'plan-approval'],
  ['Task reminders', 'review', 'running', 'Schedule reminders by time zone.'],
])
project('personal', 'Journal', [
  ['Photo import', 'finish', 'completed', 'Import photos from a folder.'],
  ['Entry filters', 'build', 'queued', 'Group entries by topic.'],
])
project('open-source', 'CLI', [
  ['Shell completion', 'judge', 'running', 'Suggest matching commands.'],
  ['Config wizard', 'prototype', 'waiting', 'Choose the setup flow.', 'prototype-choice'],
])
project('open-source', 'Docs', [
  ['Quick start', 'finish', 'completed', 'Add an installation guide.'],
  ['API reference', 'review', 'running', 'Add code samples.'],
])

digest.plan.readiness = 'ready_for_approval'
digest.plan.ready_for_approval = true
digest.plan.review_revision = '8eb5e7935e1243fb'
invites.plan.readiness = 'valid'
invites.plan.ready_for_approval = false
invites.plan.questions = [
  {
    question: 'Should invite links expire after 24 hours or 7 days?',
    context: 'Short expiry limits exposure for forwarded emails; 7 days matches onboarding reminders.',
    options: ['24 hours', '7 days'],
  },
]
invites.plan.qa = [
  {
    question: 'Allow resending an invite to the same email?',
    answer: 'Yes — invalidate the previous token and issue a fresh link.',
  },
]
projects[0].tasks[4].state_reason = 'Waiting for host agent slot (2/2 in use)'
projects[0].tasks[5].state_reason = 'judge/judge-c1 failed: provider timed out'
projects[0].tasks[5].next_command = 'runweld run chart-labels'

const csvSha1 = '4a9f21c8e30b7d1a5c9e1234567890abcdef1234'
const csvSha2 = '9b7e34d1f20a8c6b4d1e234567890abcdef12345'
csv.profile = defaultProfile
csv.tiers = defaultTiers
csv.assignments = defaultAssignments
csv.totals = {
  runs_count: 7,
  agent_seconds: 1085,
  input_tokens: 162400,
  output_tokens: 18100,
  cached_tokens: 114200,
  total_tokens: 180500,
}
csv.plan.revisions = [
  {
    revision: '91c4e2a07b113f42',
    at: '2026-12-12T04:10:00Z',
    by: 'Alex',
    planner_executor: { provider: 'codex', model: 'gpt-5.4', effort: 'high' },
  },
]
csv.plan.phases = ['Export query', 'CSV writer', 'Download action', 'Export tests'].map((title, i) => ({
  title,
  n: i + 1,
  waits: [[], [1], [1], [2, 3]][i],
  status: 'done',
}))
csv.plan.done_cases = [
  { n: 1, text: 'Export filtered reports and verify ISO dates and quoting', manual: false },
  { n: 2, text: 'Export an empty filtered table and confirm header-only CSV', manual: false },
  { n: 3, text: 'Open reports.csv in a spreadsheet and inspect columns — you check', manual: true },
]
csv.checks = {
  full: ['pytest -q', 'ruff check .'],
  required: ['pytest -q'],
}
csv.review = {
  current_head: csvSha2,
  cycles_count: 1,
  check_commands: ['pytest -q', 'ruff check .'],
  cycles: [
    {
      id: 1,
      head: csvSha2,
      checks: [
        { cmd: 'pytest -q', head: csvSha2, outcome: 'passed', detail: '42 passed in 1.8s' },
        { cmd: 'ruff check .', head: csvSha2, outcome: 'passed', detail: 'All checks passed' },
      ],
      results: [
        {
          case: 1,
          head: csvSha2,
          outcome: 'passed',
          detail: 'Exported 14 filtered rows with ISO-8601 timestamps and RFC-4180 quoting.',
        },
        {
          case: 2,
          head: csvSha2,
          outcome: 'passed',
          detail: 'Empty filter exported 1 header line and 0 data rows.',
        },
        {
          case: 3,
          head: csvSha2,
          outcome: 'not_reached',
          detail: 'Manual spreadsheet check awaiting Human Gate acceptance.',
        },
      ],
    },
  ],
}
csv.human_gate = { page: { revision: 'f807c3d85e1243fb' } }
csv.finish_settings = { how: 'ff-only', target: 'main', delete_branch: true, delete_backups: true }
csv.landed_commits = [
  { sha: csvSha1, phase: 'P1–P2', subject: 'Add filtered CSV export query and writer' },
  { sha: csvSha2, phase: 'P3–P4', subject: 'Add Export CSV toolbar action and tests' },
]
csv.commit_stats = {
  [csvSha1]: { added: 118, removed: 4, subject: 'Add filtered CSV export query and writer' },
  [csvSha2]: { added: 74, removed: 6, subject: 'Add Export CSV toolbar action and tests' },
}
csv.judge = {
  verdicts_count: 1,
  latest_verdict: {
    kind: 'pass',
    cycle: 1,
    report: 'All checks passed. The exported rows match the active filters, including when no reports match.',
    changes: [
      { behavior: 'Exports filtered rows to CSV with ISO dates', plan_ref: 'Phase 2' },
      { behavior: 'Adds Export CSV action to the Reports toolbar', plan_ref: 'Phase 3' },
    ],
  },
  land: {
    verified: {
      actual_tree_id: '7d92b41e9a3c5f0812ab4409ef12cd34ab56ef78',
      backup_tree_id: '7d92b41e9a3c5f0812ab4409ef12cd34ab56ef78',
    },
  },
}

export const guide = `## Check the CSV export

Open **Reports**, set the owner to **Alex** and choose **Export CSV**.

1. Open \`reports.csv\` in a spreadsheet. Compare the titles and row count with the filtered list.
2. Check that “Budget, Q4” stays in a single cell and that accented names are intact.
3. Filter to an empty list and export again. The file should contain only the column headings.

### What changed

The export uses the same filters and sort order as the table. Dates use ISO format so the file can be imported across time zones.`

export const retroReport = `# Technical Report — Column preferences

- **Outcome:** Merged cleanly via \`ff-only\` into \`main\`.
- **Retrospective:** Judge set \`retro: no\` (zero review rounds, all automated Done cases passed on first cycle).`

search.profile = defaultProfile
search.tiers = defaultTiers
search.assignments = defaultAssignments
search.skills = [{ name: 'tdd', scope: 'build, review', description: 'Write failing behavior tests first' }]
search.totals = {
  runs_count: 6,
  agent_seconds: 1240,
  input_tokens: 184200,
  output_tokens: 19400,
  cached_tokens: 128600,
  total_tokens: 203600,
}
search.attempts = []
search.state_reason = 'Running build/phase-4, build/phase-5 (gpt-5.4-mini)'
search.live_workers = [
  {
    role: 'implementer',
    subkey: 'phase-4',
    stage: 'build',
    provider: 'codex',
    model: 'gpt-5.4-mini',
    effort: 'medium',
    msg: 'Wiring search endpoint and query parser',
  },
  {
    role: 'implementer',
    subkey: 'phase-5',
    stage: 'build',
    provider: 'codex',
    model: 'gpt-5.4-mini',
    effort: 'medium',
    msg: 'Adding tag filter chips to toolbar',
  },
]
search.plan.phases = [
  ['Query format', [], '14:00', '14:04'],
  ['Search index', [1], '14:04', '14:11'],
  ['Tag matching', [1], '14:04', '14:14'],
  ['Search API', [2, 3], '14:14'],
  ['Filter controls', [3], '14:14'],
  ['Search flow', [4, 5]],
].map(([title, waits, start, end], i) => {
  const n = i + 1
  const at = (time) => time && '2026-12-13T' + time + ':00Z'
  if (start) {
    search.attempts.push({
      subkey: 'phase-' + n,
      status: end ? 'done' : 'running',
      model: defaultTiers.secondary.model,
      started_at: at(start),
      ended_at: at(end),
    })
  }
  return { n, title, waits, status: end ? 'done' : start ? 'in progress' : 'waiting' }
})
const sha = 'c8a174b026f3b2e79de5ab167481e8c104f17fb3'
Object.assign(search.plan.phases[2], {
  territory: ['src/search/tags.py', 'tests/test_tags.py'],
  grants: ['src/search/query.py'],
  report: {
    became:
      'Search matches **all selected tags**. It ignores case and trims spaces, so `Finance` and `finance` give the same results.',
    checks: { 'pytest -q tests/test_tags.py': 'passed', 'ruff check src/search': 'passed' },
    commits: [sha],
  },
})
search.commit_stats = { [sha]: { added: 25, removed: 3, subject: 'Match all selected tags regardless of case' } }

const colSha1 = 'a1f4c8209e7d3b5a1c2e4f6a8b0c1d2e3f4a5b6c'
const colSha2 = 'b7e29d140c8a5f3e2d1c0b9a8f7e6d5c4b3a2918'
const colSha3 = 'e4d81a2c9f01b3e4d5a6c7b8e9f0123456789abc'
colPrefs.profile = defaultProfile
colPrefs.tiers = defaultTiers
colPrefs.assignments = defaultAssignments
colPrefs.skills = [{ name: 'ui-polish', scope: 'build', description: 'Keep drag handles accessible' }]
colPrefs.totals = {
  runs_count: 5,
  agent_seconds: 860,
  input_tokens: 142800,
  output_tokens: 16200,
  cached_tokens: 98400,
  total_tokens: 159000,
}
colPrefs.attempts = [
  { subkey: 'phase-1', status: 'done', model: 'gpt-5.4-mini', started_at: '2026-12-11T15:00:00Z', ended_at: '2026-12-11T15:05:00Z' },
  { subkey: 'phase-2', status: 'done', model: 'gpt-5.4-mini', started_at: '2026-12-11T15:05:00Z', ended_at: '2026-12-11T15:12:00Z' },
  { subkey: 'phase-3', status: 'done', model: 'gpt-5.4-mini', started_at: '2026-12-11T15:12:00Z', ended_at: '2026-12-11T15:17:00Z' },
]
colPrefs.plan.phases = [
  {
    n: 1,
    title: 'Preference store',
    waits: [],
    status: 'done',
    report: { became: 'Persists per-user column order keyed by report view.', commits: [colSha1] },
  },
  {
    n: 2,
    title: 'Reorderable headers',
    waits: [1],
    status: 'done',
    report: { became: 'Adds drag-and-drop and keyboard column reordering.', commits: [colSha2] },
  },
  {
    n: 3,
    title: 'Reset & tests',
    waits: [2],
    status: 'done',
    report: { became: 'Adds Reset to default action and end-to-end coverage.', commits: [colSha3] },
  },
]
colPrefs.commit_stats = {
  [colSha1]: { added: 68, removed: 4, subject: 'Store per-user report column order in preferences API' },
  [colSha2]: { added: 142, removed: 19, subject: 'Support drag-and-drop and keyboard column reordering' },
  [colSha3]: { added: 84, removed: 2, subject: 'Add Reset columns action and persistence tests' },
}
colPrefs.landed_commits = [
  { sha: colSha1, phase: 'P1', subject: colPrefs.commit_stats[colSha1].subject },
  { sha: colSha2, phase: 'P2', subject: colPrefs.commit_stats[colSha2].subject },
  { sha: colSha3, phase: 'P3', subject: colPrefs.commit_stats[colSha3].subject },
]
colPrefs.finish_settings = { how: 'ff-only', target: 'main', delete_branch: true, delete_backups: true }
colPrefs.finish = {
  merged_at: '2026-12-11T16:39:00Z',
  merged_commit: colSha3,
  cleanup_pending: [],
}
colPrefs.final_report = {
  status: 'ready',
  revision: 1,
  mode: 'agent',
  generated_at: '2026-12-11T16:42:00Z',
  error: null,
  requested_at: '2026-12-11T16:40:00Z',
  updated_at: '2026-12-11T16:42:00Z',
  available: true,
}

export function buildFinalReport(finalShotBase64, protoShotBase64) {
  const commits = [
    { sha: colSha1, subject: colPrefs.commit_stats[colSha1].subject, phase_id: 1, round_id: null },
    { sha: colSha2, subject: colPrefs.commit_stats[colSha2].subject, phase_id: 2, round_id: null },
    { sha: colSha3, subject: colPrefs.commit_stats[colSha3].subject, phase_id: 3, round_id: null },
  ]
  const phases = colPrefs.plan.phases.map((p) => ({
    id: p.n,
    title: p.title,
    status: p.status,
    summary: p.report.became,
    commits: p.report.commits,
  }))
  const commands = [
    { command: 'pytest -q', scope: 'required', status: 'passed', detail: '58 passed in 2.1s' },
    { command: 'ruff check .', scope: 'full', status: 'passed', detail: 'All checks passed' },
  ]
  const done_cases = [
    {
      id: 1,
      label: 'Reorder columns and reload Reports to verify persisted order',
      status: 'passed',
      detail: 'Moved Owner ahead of Status; reload restored custom order for the signed-in user.',
    },
    {
      id: 2,
      label: 'Click Reset columns and confirm default table order returns',
      status: 'passed',
      detail: 'Reset cleared stored preferences and restored default column order.',
    },
  ]
  const decisions = [
    {
      phase: 1,
      source: 'Implementer',
      question: 'How should unknown or newly added columns behave when loading saved preferences?',
      answer: 'Append unseen columns to the end in default order and drop removed column keys.',
      why: 'Prevents breaking saved layouts when future releases add report fields.',
    },
  ]
  const integration = {
    outcome: 'merged',
    at: '2026-12-11T16:39:00Z',
    stage: 'finish',
    mode: 'ff-only',
    target: 'main',
    branch: colPrefs.branch,
    merge_sha: colSha3,
    merge_sha_known: true,
    request_url: null,
    cleanup_status: 'completed',
    cleanup_pending: [],
    by: 'Alex',
  }
  const stats = {
    agent_seconds: 860,
    elapsed_seconds: 1320,
    tokens: { input: 142800, output: 16200, cached: 98400 },
    counts: { phases: 3, rounds: 0, attempts: 5 },
    models: ['gpt-5.4', 'gpt-5.4-mini'],
  }
  const screenshots = [
    {
      id: 'final-table-order',
      name: 'case-1-column-order.png',
      kind: 'final',
      caption: 'Owner moved ahead of Status and persisted on reload.',
      status: 'available',
      source_case: 1,
      unavailable_reason: null,
      mime_type: 'image/png',
      size_bytes: Buffer.from(finalShotBase64, 'base64').length,
      data_base64: finalShotBase64,
    },
    {
      id: 'proto-table-order',
      name: 'prototype-columns.png',
      kind: 'prototype',
      caption: 'Agreed drag-handle and Reset columns layout from Prototype.',
      status: 'available',
      source_case: null,
      unavailable_reason: null,
      mime_type: 'image/png',
      size_bytes: Buffer.from(protoShotBase64, 'base64').length,
      data_base64: protoShotBase64,
    },
  ]

  return {
    schema_version: 1,
    task_id: colPrefs.id,
    project: colPrefs.project_key,
    title: colPrefs.title,
    status: 'ready',
    revision: 1,
    generated_at: '2026-12-11T16:42:00Z',
    mode: 'agent',
    error: null,
    recorded_facts: {
      goal: colPrefs.goal,
      phases,
      commits,
      decisions,
      rounds: [],
      commands,
      done_cases,
      limitations: [],
      integration,
      stats,
    },
    sections: [
      {
        id: 'summary',
        title: 'Summary',
        text: 'Added per-user column ordering to the Reports table with drag-and-drop and keyboard controls, persisted across sessions, plus a one-click **Reset columns** action.',
      },
      {
        id: 'goal',
        title: 'Original Goal',
        original: colPrefs.goal,
        scope_note: 'Scoped to the main Reports table; export order continues to follow active table columns.',
      },
      {
        id: 'changes',
        title: 'Build Report',
        narrative: [
          '- Added a per-user `column_order` preference store that gracefully appends newly added columns.',
          '- Implemented pointer drag-and-drop and keyboard left/right reordering on table headers.',
          '- Added a Reset columns menu item and end-to-end persistence tests.',
        ].join('\n'),
        phases,
        commits,
      },
      {
        id: 'screenshots',
        title: 'Relevant Screenshots',
        note: 'Final capture verified against the agreed prototype layout.',
        items: screenshots,
      },
      {
        id: 'decisions_and_rounds',
        title: 'Key Decisions & Follow-up Rounds',
        narrative: 'Completed in a single review cycle with zero follow-up rounds.',
        decisions,
        rounds: [],
      },
      {
        id: 'checks',
        title: 'Checks & Done Cases',
        commands,
        done_cases,
      },
      {
        id: 'limitations',
        title: 'Remaining Limitations',
        summary: 'None. Column widths remain fixed as planned.',
        items: [],
      },
      {
        id: 'integration',
        title: 'Integration Outcome',
        ...integration,
      },
      {
        id: 'stats',
        title: 'Run Statistics',
        ...stats,
      },
    ],
  }
}

export const evidenceByTask = {
  'csv-export': {
    'human-gate': [{ id: 'human-gate:guide.md', name: 'guide.md', path: 'guide.md', type: 'markdown', available: true }],
  },
  'column-preferences': {
    finish: [{ id: 'finish:report.md', name: 'report.md', path: 'report.md', type: 'markdown', available: true }],
  },
}

export const inboxStatus = {
  connected: false,
  configured: false,
  endpoint: null,
  last_sync_at: null,
  last_error: null,
}

export const state = {
  factories_root: '/workspace/factories',
  stages: ['clarify', 'prototype', 'plan', 'build', 'review', 'judge', 'human-gate', 'finish'],
  factories: ['work', 'personal', 'open-source'].map((name) => ({ name, path: '/workspace/factories/' + name })),
  projects,
  running_tasks: projects.flatMap((p) => p.tasks.filter((t) => t.state === 'running').map((t) => t.uid)),
}

export const patch = `commit ${sha}
Author: Runweld Demo <demo@example.com>
Date:   Sun Dec 13 14:14:00 2026 +0000

    ${search.commit_stats[sha].subject}

diff --git a/src/search/tags.py b/src/search/tags.py
--- a/src/search/tags.py
+++ b/src/search/tags.py
@@ -1,9 +1,9 @@
 from .query import ReportQuery
 
 
 def normalize(tag: str) -> str:
-    return tag.strip()
+    return tag.strip().casefold()
 
 
 def matches_tags(
     tags: list[str],
@@ -11,8 +11,9 @@
 ) -> bool:
     if not query.tags:
         return True
 
-    return any(
-        normalize(tag) in tags
+    available = {normalize(tag) for tag in tags}
+    return all(
+        normalize(tag) in available
         for tag in query.tags
     )
diff --git a/tests/test_tags.py b/tests/test_tags.py
new file mode 100644
--- /dev/null
+++ b/tests/test_tags.py
@@ -0,0 +1,21 @@
+import pytest
+
+from search.query import ReportQuery
+from search.tags import matches_tags
+
+
+@pytest.mark.parametrize(
+    "selected, matches",
+    [
+        ([], True),
+        (["Q4"], True),
+        (["Finance", "Q4"], True),
+        (["finance", " q4 "], True),
+        (["Finance", "Q3"], False),
+        (["travel"], False),
+    ],
+)
+def test_matches_tags(selected, matches):
+    query = ReportQuery(tags=selected)
+    tags = ["Finance", "Q4"]
+    assert matches_tags(tags, query) is matches
`
