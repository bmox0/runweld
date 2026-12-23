from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from runweld.core.resources import slot_limits
from cli_helpers import run_cli


class ResourcesTest(unittest.TestCase):
    def test_resources(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            state = root / "state"
            config = state / "local" / "resources.toml"

            def cli(*args, check=True):
                return run_cli(["resources", *args], cwd=root, state_dir=state, check=check)

            def limits(*args):
                return json.loads(cli(*args, "--json").stdout)

            # Defaults are visible without initializing state [run#host-slots].
            result = cli("show", "--json", check=False)
            assert result.returncode == 0, f"resources show should report default limits: {result.stderr}"
            assert json.loads(result.stdout) == {"agents": 2, "checks": 1}
            assert not state.exists()

            # An existing reader sees both CLI writes and manual changes [run#host-slots].
            with patch.dict(os.environ, {"RUNWELD_STATE_DIR": str(state)}):
                assert slot_limits() == {"agents": 2, "checks": 1}
                assert limits("set", "--agents", "4") == {"agents": 4, "checks": 1}
                assert slot_limits() == {"agents": 4, "checks": 1}
                config.write_text("[slots]\nchecks = 3\n", encoding="utf-8")
                assert slot_limits() == {"agents": 2, "checks": 3}
                assert limits("show") == {"agents": 2, "checks": 3}
                assert limits("set", "--agents", "5", "--checks", "2") == {"agents": 5, "checks": 2}

                # Concurrent writes update separate limits without dropping either [run#host-slots].
                with ThreadPoolExecutor(max_workers=2) as pool:
                    agents = pool.submit(limits, "set", "--agents", "6")
                    checks = pool.submit(limits, "set", "--checks", "4")
                    assert agents.result()["agents"] == 6
                    assert checks.result()["checks"] == 4
                assert limits("show") == {"agents": 6, "checks": 4}

                good = config.read_bytes()
                for args in ((), ("--agents", "0"), ("--checks", "-1"), ("--agents", "2.5")):
                    failed = cli("set", *args, check=False)
                    assert failed.returncode == 2 and "Traceback" not in failed.stderr, failed
                    assert config.read_bytes() == good

                # Refuse malformed or invalid manual input and preserve it for repair [run#host-slots].
                for bad in (b"[slots\n", b"\xff", b"slots = 2\n", b"[other]\nagents = 2\n",
                            b"[slots]\nagent = 2\n", b"[slots]\nagents = true\n",
                            b"[slots]\nchecks = 0\n", b"[slots]\nchecks = 1.0\n"):
                    config.write_bytes(bad)
                    for args in (("show",), ("set", "--agents", "4")):
                        failed = cli(*args, check=False)
                        assert failed.returncode == 1 and "resource-config" in failed.stderr, failed
                        assert str(config) in failed.stderr and "Recovery:" in failed.stderr, failed
                        assert config.read_bytes() == bad

                target = root / "unrelated.toml"
                target.write_bytes(good)
                config.unlink()
                config.symlink_to(target)
                assert cli("set", "--agents", "8", check=False).returncode == 1
                assert config.is_symlink() and target.read_bytes() == good
                config.unlink()
                os.mkfifo(config)
                assert cli("set", "--agents", "8", check=False).returncode == 1
                assert config.exists()
                config.unlink()
                assert slot_limits() == {"agents": 2, "checks": 1}

                # Both installed help routes discover the same commands [distribution#command-help].
                for path in ([], ["show"], ["set"]):
                    normal = cli(*path, "--help").stdout
                    alternate = run_cli(["help", "resources", *path], cwd=root, state_dir=state, check=True).stdout
                    assert normal and normal == alternate
                assert "--agents" in cli("set", "--help").stdout
                assert "--checks" in cli("set", "--help").stdout


if __name__ == "__main__":
    unittest.main()
