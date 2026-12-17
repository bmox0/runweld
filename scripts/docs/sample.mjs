const projects = []
const labels = {
  waiting: 'Waiting on you',
  running: 'Running',
  blocked: 'Blocked',
  idle: 'Idle',
  completed: 'Completed',
  cancelled: 'Cancelled',
}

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
      created_at: `2026-12-${String(13 - i).padStart(2, '0')}T02:00:00Z`,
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
    needs_human_count: tasks.filter((t) => t.needs_human).length,
  })
  return tasks
}

const [digest, csv, search] = project('work', 'Reports', [
  ['Weekly digest', 'plan', 'waiting', 'Review the schedule and delivery rules.', 'plan-approval'],
  ['CSV export', 'human-gate', 'waiting', 'Check the exported file before merging.', 'human-acceptance'],
  ['Report search', 'build', 'running', 'Find reports by title, owner or tag.'],
  ['Saved views', 'review', 'running', 'Restore filters when reopening a view.'],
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
  ['Entry filters', 'build', 'running', 'Group entries by topic.'],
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
csv.plan.revisions = [
  {
    revision: '91c4e2a07b113f42',
    at: '2026-12-12T04:10:00Z',
    by: 'Alex',
    planner_executor: { provider: 'codex', model: 'gpt-5.4', effort: 'high' },
  },
]
projects[0].tasks[4].state_reason = 'judge/judge-c1 failed: provider timed out'
projects[0].tasks[4].next_command = 'runweld run chart-labels'
csv.plan.phases = ['Export query', 'CSV writer', 'Download action', 'Export tests'].map((title, i) => ({
  title,
  n: i + 1,
  waits: [[], [1], [1], [2, 3]][i],
  status: 'done',
}))
csv.human_gate = { page: { revision: 'f807c3d85e1243fb' } }
csv.judge = {
  latest_verdict: {
    kind: 'pass',
    report: 'All checks passed. The exported rows match the active filters, including when no reports match.',
    changes: [
      { behavior: 'Exports filtered rows to CSV with ISO dates', plan_ref: 'Phase 2' },
      { behavior: 'Adds Export CSV action to the Reports toolbar', plan_ref: 'Phase 3' },
    ],
  },
}
csv.evidence = {
  'human-gate': [{ id: 'human-gate:guide.md', name: 'guide.md', path: 'guide.md', type: 'markdown', available: true }],
}
export const guide = `## Check the CSV export

Open **Reports**, set the owner to **Alex** and choose **Export CSV**.

1. Open \`reports.csv\` in a spreadsheet. Compare the titles and row count with the filtered list.
2. Check that “Budget, Q4” stays in a single cell and that accented names are intact.
3. Filter to an empty list and export again. The file should contain only the column headings.

### What changed

The export uses the same filters and sort order as the table. Dates use ISO format so the file can be imported across time zones.`

search.executors_raw = {
  default: { provider: 'codex', model: 'gpt-5.4-mini', effort: 'medium' },
  planner: { provider: 'codex', model: 'gpt-5.4', effort: 'high' },
  judge: { provider: 'codex', model: 'gpt-5.4', effort: 'high' },
}
search.attempts = []
search.state_reason = 'Running build/phase-5 (gpt-5.4-mini)'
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
      model: search.executors_raw.default.model,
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
\x20
\x20
 def normalize(tag: str) -> str:
-    return tag.strip()
+    return tag.strip().casefold()
\x20
\x20
 def matches_tags(
     tags: list[str],
@@ -11,8 +11,9 @@
 ) -> bool:
     if not query.tags:
         return True
\x20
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
