import json
import subprocess
import sys
import unittest
from unittest.mock import patch

from runweld.factory.config import write_local_secrets
from runweld.state import db
from runweld.state.store import mutate_state
from recovery_helpers import RecoveryTestCase


class RecoveryTests(RecoveryTestCase):
    def test_planner_self_checks_survive_recovery(self):
        request = self.start_draft("plan")
        self.interrupt()
        plan = self.finish_draft("plan", request)
        self.cli("plan", "approve", "recover", "--revision", plan["revision"], "--by", "Tester", "--words", "Proceed")
        self.assertEqual(len(db.list_attempts(self.task.pk)), 1)
        saved = json.loads(self.cli("task", "status", "recover", "--wait", request, "--json").stdout)
        self.assertEqual(saved["worker_results"][0]["stage"], "plan")

    def test_changed_planner_inputs_save_rejected_result(self):
        request = self.start_draft("plan")
        with mutate_state(self.task) as state:
            state["discovery"]["clarify"]["result"] = "Different instructions"
        self.finish_draft("plan", request, rejected=True)

    def test_approved_draft_with_unfinalized_worker_does_not_block_build(self):
        plan = self.finish_draft("plan", self.start_draft("plan"))
        self.cli("plan", "approve", "recover", "--revision", plan["revision"], "--by", "Tester", "--words", "Proceed")
        with db.transaction() as conn:
            conn.execute("UPDATE task_attempts SET status='running', ended_at=NULL, applied_at=NULL, "
                         "result_head='', result_json='', summary='', owner_pid=NULL WHERE task_pk=?", (self.task.pk,))
        runner = self.root / "phase-blocker"
        runner.write_text(f"#!{sys.executable}\n" + r'''import json, sys
sys.stdin.read()
payload = {"status": "blocked", "reason": "question", "question": "Proceed with phase 1?"}
text = "```json\n" + json.dumps(payload) + "\n```"
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}}))
''')
        runner.chmod(0o755)
        res = json.loads(self.cli("run", "recover", "--json", "--runner-bin", f"codex={runner}").stdout)
        self.assertEqual(res["checkpoint"], "build-blocker", res)
        plan_att, phase_att = db.list_attempts(self.task.pk)
        self.assertEqual(plan_att["status"], "failed")
        self.assertIsNone(plan_att["applied_at"])
        self.assertEqual(json.loads(plan_att["result_json"])["reply"], "Completed plan")
        self.assertTrue(phase_att["applied_at"])

    def test_coordinator_delivery_is_bound_to_the_original_agent(self):
        from runweld.engine import herdr

        session = {"address": "t9", "token": "original"}
        for applied in (True, False):
            receipt = {"request_id": "a" * 32, "task_uid": self.task.full_id,
                       "outcome": "waiting_human" if applied else "failed",
                       "error": "" if applied else "inputs changed",
                       "worker_results": [{"attempt_id": 1, "summary": "Drafted spec", "applied": applied}]}
            with patch.object(herdr, "coordinator_session", side_effect=[None, {**session, "token": "new"}, session]), \
                    patch.object(herdr, "_run_bin", return_value=subprocess.CompletedProcess([], 0)) as send:
                self.assertFalse(herdr.notify_coordinator(session, receipt))
                self.assertFalse(herdr.notify_coordinator(session, receipt))
                send.assert_not_called()
                self.assertTrue(herdr.notify_coordinator(session, receipt))
                args = send.call_args.args[1]
                self.assertEqual(args[:2], ["send", "t9"])
                self.assertIn("Drafted spec", args[2])
                self.assertEqual("inputs changed" in args[2], not applied)

    def test_recovery_environment_stays_with_the_project_run_local_secrets(self):
        self.prepare_build()
        write_local_secrets(self.task.project, env={"PROJECT_B_SETTING": "approved-b"})
        self.cli("daemon", "start", env={"PROJECT_A_TOKEN": "private-boot-setting"})
        self.start_run()
        self.assertEqual(self.waits_for(lambda: self.calls(1), "phase 1 did not start"),
                         [{"a_visible": False, "b_visible": True}])
        old_pid = self.interrupt()
        self.waits_for(lambda: (lease := db.get_task_lease(self.task.pk)) and lease["owner_pid"] != old_pid,
                       "the replacement driver did not acquire the lease")
        self.release(1)
        self.waits_for(lambda: db.list_attempts(self.task.pk)[0]["applied_at"],
                       "the replacement driver did not apply phase 1")
        self.assertEqual(self.waits_for(lambda: self.calls(2), "phase 2 did not recover"),
                         [{"a_visible": False, "b_visible": True}])
        self.assertEqual(len(self.calls(1)), 1)

    def test_commented_grant_recovers_before_round_transaction(self):
        self.check_commented_grant_recovery("before-grant")

    def test_commented_grant_recovers_before_build_status(self):
        self.check_commented_grant_recovery("after-grant")

    def test_commented_grant_recovers_after_transaction_before_dispatch(self):
        self.check_commented_grant_recovery("before-dispatch")

    def test_commented_grant_recovers_with_saved_worker_result(self):
        self.check_commented_grant_recovery("after-save")


if __name__ == "__main__":
    unittest.main()
