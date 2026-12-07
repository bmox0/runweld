"""Open a private temporary patch in the local Git editor (multi-project v9)."""

from __future__ import annotations

from os.path import expanduser
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Lock


class PatchEditor:
    def __init__(self) -> None:
        self._temp: TemporaryDirectory[str] | None = None
        self._lock = Lock()
        self._closed = False

    def open(self, project: Path, sha: str, patch: bytes) -> None:
        root = Path("/tmp").resolve()
        if sys.platform != "darwin" or root.is_relative_to(project):
            raise OSError
        config = subprocess.check_output(
            ["git", "var", "GIT_EDITOR"],
            cwd=project,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        editor = shlex.split(config)
        executable = editor[0] if editor else ""
        if "/" in executable:
            executable = str(project / expanduser(executable))
        executable = shutil.which(executable)
        if not executable:
            raise OSError
        executable = str(Path(executable).absolute())

        with self._lock:
            if self._closed:
                raise OSError
            if self._temp is None:
                self._temp = TemporaryDirectory(prefix="runweld-diff-", dir=root)
            with NamedTemporaryFile(prefix=sha + "-", suffix=".patch", dir=self._temp.name, delete=False) as file:
                file.write(patch)
            try:
                subprocess.run(
                    ["open", "-na", "Ghostty", "--args", "-e", executable, *editor[1:], file.name],
                    cwd=self._temp.name,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=True,
                    timeout=10,
                )
            except (OSError, subprocess.SubprocessError):
                Path(file.name).unlink(missing_ok=True)
                raise

    def close(self) -> None:
        # LaunchServices returns before the terminal editor has opened the file.
        with self._lock:
            self._closed = True
            if self._temp is not None:
                self._temp.cleanup()
