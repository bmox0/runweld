"""Low-level symlink-safe file I/O, atomic writes, hashing, advisory locks, and TOML formatting."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
from typing import Any, Iterator

from runweld.errors import RunweldError


def _open_direct_file(name: str, flags: int) -> int:
    path = Path(name)
    if not path.is_absolute() or not path.name or ".." in path.parts:
        raise FileNotFoundError(name)
    directories = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(path.anchor, directories)
    try:
        # Each lookup stays anchored to the directory already opened without following links.
        for part in path.parts[1:-1]:
            child = os.open(part, directories, dir_fd=parent)
            os.close(parent)
            parent = child
        fd = os.open(path.name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise FileNotFoundError(name)
        except BaseException:
            os.close(fd)
            raise
        return fd
    finally:
        os.close(parent)


def read_direct_bytes(path: Path) -> bytes:
    with open(path, "rb", opener=_open_direct_file) as file:
        return file.read()


def read_direct_bytes_bounded(path: Path, *, max_bytes: int) -> bytes:
    """Read a regular file without following any symlinks, failing fast if size exceeds `max_bytes`."""
    if max_bytes < 0:
        raise ValueError("max_bytes must be >= 0")
    fd = _open_direct_file(str(path), os.O_RDONLY)
    try:
        st = os.fstat(fd)
        if st.st_size > max_bytes:
            raise RunweldError(
                "file-too-large",
                f"file exceeds maximum size of {max_bytes} bytes ({st.st_size} bytes)",
            )
    except BaseException:
        os.close(fd)
        raise
    chunks: list[bytes] = []
    total = 0
    with os.fdopen(fd, "rb") as handle:
        while True:
            chunk = handle.read(min(65536, max_bytes - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise RunweldError(
                    "file-too-large",
                    f"file exceeds maximum size of {max_bytes} bytes",
                )
            chunks.append(chunk)
    return b"".join(chunks)


def read_task_text(path: Path, *, direct: bool = False) -> str:
    with open(path, encoding="utf-8", opener=_open_direct_file if direct else None) as file:
        return file.read()


def atomic_write_bytes(path: Path, data: bytes, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def atomic_write_text(path: Path, text: str, mode: int = 0o644) -> None:
    atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    raw = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=False) + "\n"
    atomic_write_text(path, raw)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_json(obj: Any) -> str:
    return sha256_text(json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")))


@contextlib.contextmanager
def file_lock(lock_path: Path, *, blocking: bool = True) -> Iterator[None]:
    """Process-level advisory file lock (used for target-repo Git integration merges)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as handle:
        flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
        try:
            fcntl.flock(handle.fileno(), flags)
        except BlockingIOError:
            raise RunweldError(
                "locked",
                f"another Runweld command holds {lock_path}",
                "wait for the other command to finish and retry",
            ) from None
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False).replace("\x7f", r"\u007f")


def toml_val(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return toml_str(value)
    if isinstance(value, list):
        return "[" + ", ".join(toml_val(x) for x in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{toml_str(key)} = {toml_val(item)}" for key, item in value.items()) + " }"
    raise TypeError(f"unsupported TOML value: {value!r}")
