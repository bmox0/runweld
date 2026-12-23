import json
import subprocess
import unittest

from runweld.state import db
from runweld.state.store import load_state, mutate_state
from cli_helpers import BIN_RUNWELD, clean_env, git_run
from recovery_helpers import RecoveryTestCase


class RecoveryGrantTests(RecoveryTestCase):
    def test_commented_grant_blocks_changed_head_before_build_status(self):
        self.check_commented_grant_blocks_changed_inputs("head")

    def test_commented_grant_blocks_tracked_edits_before_build_status(self):
        self.check_commented_grant_blocks_changed_inputs("tracked")

    def test_commented_grant_blocks_changed_head_after_paused_dispatch(self):
        self.check_commented_grant_blocks_changed_inputs("head", after_reservation=True)

    def test_commented_grant_blocks_tracked_edits_after_paused_dispatch(self):
        self.check_commented_grant_blocks_changed_inputs("tracked", after_reservation=True)

    def test_queued_comment_rejects_a_replacement_decision(self):
        self.prepare_commented_grant("queued")
        initial = load_state(self.task)
        tree = self.task.worktree
        task_dir = self.task.task_dir
        ready, release = (task_dir / name for name in ("queued-paused", "release-queued"))
        self.addCleanup(release.touch)
        for change in ("head", "cycle", "verdict"):
            with self.subTest(change=change):
                (task_dir / "queued").touch()
                proc = subprocess.Popen([str(BIN_RUNWELD), "run", "recover", "--grant-round", "--owner-comment",
                                         "Owner guidance", "--json"], cwd=self.repo, text=True,
                                        env=clean_env(state_dir=self.state), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                try:
                    self.waits_for(ready.exists, "the daemon did not accept the grant")
                    if change == "head":
                        git_run(["commit", "--allow-empty", "-m", "Advance HEAD"], cwd=tree)
                    else:
                        with mutate_state(self.task) as st:
                            verdicts = st["judge"]["verdicts"]
                            if change == "cycle":
                                st["review"]["cycles"].append({**st["review"]["cycles"][-1], "id": 2})
                                verdicts[-1]["cycle"] = 2
                                st["build_blocker"]["subkey"] = "judge-c2"
                            else:
                                verdicts.append({**verdicts[-1], "report": "Replacement verdict"})
                                st["build_blocker"]["verdict_index"] = len(verdicts) - 1
                    changed = load_state(self.task)
                    release.touch()
                    stdout, stderr = proc.communicate(timeout=30)
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertIn("round-limit" if change != "head" else "different judged revision",
                                  json.loads(stdout)["error"], stderr)
                    self.assertEqual(load_state(self.task), changed)
                    self.assertEqual(db.list_attempts(self.task.pk), [])
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.communicate()
                    if change == "head":
                        git_run(["reset", "--hard", initial["judge"]["verdicts"][-1]["head"]], cwd=tree)
                    with mutate_state(self.task) as st:
                        st.update(initial)
                    ready.unlink(missing_ok=True)
                    release.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
