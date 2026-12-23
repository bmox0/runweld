"""Behavioral unit tests for pure Layer-0 check equivalence receipts and compact brief formatting."""

from __future__ import annotations

from pathlib import Path
import unittest

from runweld.core.check_receipts import (
    CHECK_REUSE_BRIEF_INSTRUCTION,
    check_receipt_eligible_for_reuse,
    compute_check_equivalence_key,
    compute_env_digest,
    find_reusable_check_receipt,
    format_brief_check_receipts,
    format_passed_check_receipt_line,
)


class TestCheckEquivalenceReceipts(unittest.TestCase):
    def test_equivalence_key_is_deterministic_and_sensitive_to_every_input(self) -> None:
        """build#check-reuse-receipts"""
        env_v20 = compute_env_digest(
            tool_versions={"node": "v20.11.0", "python3": "Python 3.12.2"},
            env={"PATH": "/opt/node20/bin:/usr/bin", "NODE_ENV": "test"},
            env_keys=["MY_FEATURE_FLAG"],
            extra_tool_paths={"node": "/opt/node20/bin/node"},
        )
        env_v20_same = compute_env_digest(
            tool_versions={"python3": "Python 3.12.2", "node": "v20.11.0"},
            env={"NODE_ENV": "test", "PATH": "/opt/node20/bin:/usr/bin"},
            env_keys=["MY_FEATURE_FLAG"],
            extra_tool_paths={"node": "/opt/node20/bin/node"},
        )
        self.assertEqual(env_v20, env_v20_same)

        base_kwargs = {
            "cmd": "scripts/test",
            "head": "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678",
            "clean": True,
            "tracked_fingerprint": (
                "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678",
                "e3b0c44298fc1c149afbf4c8996fb924",
                "e3b0c44298fc1c149afbf4c8996fb924",
            ),
            "env_digest": env_v20,
            "params": {"suite": "unit", "seed": 7},
            "fixture": "sqlite-empty",
        }
        k0 = compute_check_equivalence_key(**base_kwargs)
        self.assertEqual(
            k0,
            compute_check_equivalence_key(
                **{**base_kwargs, "params": {"seed": 7, "suite": "unit"}},
            ),
        )

        # Changing any dimension must produce a distinct equivalence key.
        env_v22 = compute_env_digest(
            tool_versions={"node": "v22.0.0", "python3": "Python 3.12.2"},
            env={"PATH": "/opt/node22/bin:/usr/bin", "NODE_ENV": "test"},
            env_keys=["MY_FEATURE_FLAG"],
            extra_tool_paths={"node": "/opt/node22/bin/node"},
        )
        self.assertNotEqual(env_v20, env_v22)
        self.assertNotEqual(k0, compute_check_equivalence_key(**{**base_kwargs, "cmd": "scripts/check"}))
        self.assertNotEqual(k0, compute_check_equivalence_key(**{**base_kwargs, "head": "9" * 40}))
        self.assertNotEqual(k0, compute_check_equivalence_key(**{**base_kwargs, "clean": False}))
        self.assertNotEqual(
            k0,
            compute_check_equivalence_key(
                **{
                    **base_kwargs,
                    "tracked_fingerprint": (base_kwargs["head"], "dirty-diff-hash", "e3b0c44298fc1c149afbf4c8996fb924"),
                },
            ),
        )
        self.assertNotEqual(k0, compute_check_equivalence_key(**{**base_kwargs, "env_digest": env_v22}))
        self.assertNotEqual(
            k0,
            compute_check_equivalence_key(**{**base_kwargs, "params": {"suite": "unit", "seed": 8}}),
        )
        self.assertNotEqual(k0, compute_check_equivalence_key(**{**base_kwargs, "fixture": "postgres-seed"}))

    def test_env_digest_never_absorbs_or_exposes_secret_values(self) -> None:
        """build#check-reuse-receipts"""
        secret_a = "sk-live-top-secret-alpha-99999"
        secret_b = "sk-live-top-secret-beta-88888"
        d1 = compute_env_digest(
            tool_versions={"node": "v20.11.0"},
            env={
                "PATH": "/usr/local/bin:/usr/bin",
                "API_TOKEN": secret_a,
                "DATABASE_URL": f"postgres://user:{secret_a}@db/app",
                "MY_SECRET_KEY": secret_a,
            },
            env_keys=["API_TOKEN", "DATABASE_URL", "MY_SECRET_KEY"],
            extra_tool_paths={"API_TOKEN": secret_a, "node": "/usr/local/bin/node"},
        )
        d2 = compute_env_digest(
            tool_versions={"node": "v20.11.0"},
            env={
                "PATH": "/usr/local/bin:/usr/bin",
                "API_TOKEN": secret_b,
                "DATABASE_URL": f"postgres://user:{secret_b}@db/app",
                "MY_SECRET_KEY": secret_b,
            },
            env_keys=["API_TOKEN", "DATABASE_URL", "MY_SECRET_KEY"],
            extra_tool_paths={"API_TOKEN": secret_b, "node": "/usr/local/bin/node"},
        )
        # Digest is strictly secret-free: changing secret values does not alter the digest and never leaks them.
        self.assertEqual(d1, d2)
        self.assertNotIn(secret_a, d1)
        self.assertNotIn(secret_b, d2)

    def test_reuse_eligibility_rejects_baseline_dirty_failed_interrupted_and_forced(self) -> None:
        """build#check-reuse-receipts"""
        base_sha = "1" * 40
        head_sha = "2" * 40
        env_digest = compute_env_digest(tool_versions={"python3": "Python 3.12.2"})
        eq_key = compute_check_equivalence_key(
            cmd="scripts/test",
            head=head_sha,
            clean=True,
            tracked_fingerprint=(head_sha, "h1", "h2"),
            env_digest=env_digest,
        )
        valid_receipt = {
            "cmd": "scripts/test",
            "exit_code": 0,
            "head": head_sha,
            "clean": True,
            "equivalence_key": eq_key,
            "env_digest": env_digest,
            "attempt_id": 12,
            "log": "/tmp/task/logs/attempt-12.log",
            "at": "2026-12-23T14:22:10Z",
            "reused": False,
        }

        ok, reason = check_receipt_eligible_for_reuse(
            valid_receipt, cmd="scripts/test", head=head_sha, clean=True, equivalence_key=eq_key, base_sha=base_sha,
        )
        self.assertTrue(ok)
        self.assertEqual(reason, "matched")

        # Baseline records NEVER satisfy review checks, even if head or cmd match.
        for baseline_rec in (
            {**valid_receipt, "baseline": True},
            {**valid_receipt, "source": "baseline"},
            {**valid_receipt, "stage": "plan"},
            {**valid_receipt, "head": base_sha},
        ):
            ok_b, _ = check_receipt_eligible_for_reuse(
                baseline_rec, cmd="scripts/test", head=head_sha, clean=True, equivalence_key=eq_key, base_sha=base_sha,
            )
            self.assertFalse(ok_b)

        # Failed, interrupted, dirty, cleared, or invalidated runs are NEVER reusable.
        for bad_rec in (
            {**valid_receipt, "exit_code": 1},
            {**valid_receipt, "exit_code": None},
            {**valid_receipt, "status": "stopped"},
            {**valid_receipt, "status": "interrupted"},
            {**valid_receipt, "status": "running"},
            {**valid_receipt, "clean": False},
            {**valid_receipt, "cleared_at": "2026-12-23T14:30:00Z"},
            {**valid_receipt, "invalidated": True},
        ):
            ok_bad, _ = check_receipt_eligible_for_reuse(
                bad_rec, cmd="scripts/test", head=head_sha, clean=True, equivalence_key=eq_key, base_sha=base_sha,
            )
            self.assertFalse(ok_bad)

        # Dirty current tree, explicit --force, or explicit rerun reason NEVER reuse.
        self.assertFalse(
            check_receipt_eligible_for_reuse(
                valid_receipt, cmd="scripts/test", head=head_sha, clean=False, equivalence_key=eq_key,
            )[0]
        )
        self.assertFalse(
            check_receipt_eligible_for_reuse(
                valid_receipt, cmd="scripts/test", head=head_sha, clean=True, equivalence_key=eq_key, force=True,
            )[0]
        )
        self.assertFalse(
            check_receipt_eligible_for_reuse(
                valid_receipt,
                cmd="scripts/test",
                head=head_sha,
                clean=True,
                equivalence_key=eq_key,
                rerun_reason="reproduce flake",
            )[0]
        )

        # find_reusable_check_receipt prefers the original executed receipt over a later reuse entry.
        reused_entry = {**valid_receipt, "reused": True, "attempt_id": None, "reused_from_attempt": 12}
        found = find_reusable_check_receipt(
            [valid_receipt, reused_entry],
            cmd="scripts/test",
            head=head_sha,
            clean=True,
            equivalence_key=eq_key,
            base_sha=base_sha,
        )
        self.assertIsNotNone(found)
        assert found is not None
        self.assertFalse(found["reused"])
        self.assertEqual(found["attempt_id"], 12)

    def test_brief_formatting_is_ultra_compact_single_line_per_passing_check(self) -> None:
        """build#check-reuse-receipts"""
        head = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
        task_dir = Path("/tmp/runweld-state/work/proj/tasks/t1")
        passing = {
            "cmd": "scripts/test",
            "exit_code": 0,
            "head": head,
            "clean": True,
            "at": "2026-12-23T14:22:45Z",
            "log": str(task_dir / "logs" / "check-12.log"),
            "equivalence_key": "deadbeef" * 4,
            "env_digest": "cafebabe" * 3,
        }
        reused_copy = {
            **passing,
            "reused": True,
            "at": "2026-12-23T14:29:00Z",
            "executed_at": "2026-12-23T14:22:45Z",
        }
        failing = {
            "cmd": "scripts/check",
            "exit_code": 1,
            "head": head,
            "clean": True,
            "at": "2026-12-23T14:23:00Z",
            "log": str(task_dir / "logs" / "check-13.log"),
        }
        dirty_pass = {
            "cmd": "scripts/lint",
            "exit_code": 0,
            "head": head,
            "clean": False,
            "at": "2026-12-23T14:24:00Z",
        }
        line = format_passed_check_receipt_line(passing, task_dir=task_dir)
        self.assertEqual(line, "- `scripts/test` — PASSED at `a1b2c3d4` (14:22, log: `logs/check-12.log`)")

        lines = format_brief_check_receipts([passing, reused_copy, failing, dirty_pass], head=head, task_dir=task_dir)
        rendered = "\n".join(lines)
        self.assertIn(CHECK_REUSE_BRIEF_INSTRUCTION, rendered)
        # Deduplicated to exactly one bullet line for scripts/test; failing and dirty checks excluded.
        bullet_lines = [ln for ln in lines if ln.startswith("- ")]
        self.assertEqual(bullet_lines, ["- `scripts/test` — PASSED at `a1b2c3d4` (14:22, log: `logs/check-12.log`)"])
        # Zero verbose JSON, zero equivalence_key/env_digest dumps.
        self.assertNotIn("deadbeef", rendered)
        self.assertNotIn("cafebabe", rendered)
        self.assertNotIn("scripts/check", rendered)
        self.assertNotIn("scripts/lint", rendered)


if __name__ == "__main__":
    unittest.main()
