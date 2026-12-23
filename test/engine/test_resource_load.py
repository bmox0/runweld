"""Unittest wrapper for combined resource load integration test."""

from __future__ import annotations

from contextlib import ExitStack
import os
from pathlib import Path
import tempfile
import unittest

from resource_load import combined_load


class TestRunweldResourceLoad(unittest.TestCase):
    def test_combined_load_fifo_admission_and_bounded_observation(self) -> None:
        logs = os.environ.get("RUNWELD_RESOURCE_LOAD_LOGS")
        with tempfile.TemporaryDirectory(prefix="runweld-load-") as temp, ExitStack() as cleanup:
            combined_load(
                Path(temp),
                23_000 if logs else 120,
                Path(logs).resolve() if logs else None,
                cleanup,
            )


if __name__ == "__main__":
    unittest.main()
