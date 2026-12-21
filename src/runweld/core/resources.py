"""Live admission limits shared by all factories in a local state directory."""

from __future__ import annotations

from pathlib import Path
import stat
import tomllib

from runweld.core.io import atomic_write_text, file_lock, read_direct_bytes
from runweld.core.models import state_dir
from runweld.errors import RunweldError

_DEFAULTS = {"agents": 2, "checks": 1}


def resource_config_path() -> Path:
    return state_dir() / "local" / "resources.toml"


def _config_error(path: Path, message: str) -> RunweldError:
    return RunweldError(
        "resource-config",
        f"{path}: {message}",
        "use a regular TOML file with positive integer agents and checks under [slots], or remove it to use defaults",
    )


def _read_slot_limits(path: Path) -> dict[str, int]:
    try:
        try:
            config = tomllib.loads(read_direct_bytes(path).decode("utf-8"))
        except FileNotFoundError:
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                return _DEFAULTS.copy()
            if not stat.S_ISREG(mode):
                raise _config_error(path, "expected a regular file") from None
            return _DEFAULTS.copy()
    except OSError as exc:
        raise _config_error(path, exc.strerror or "could not read configuration") from None
    except (ValueError, RecursionError):
        raise _config_error(path, "invalid TOML") from None

    slots = config.get("slots", {})
    if config.keys() - {"slots"} or not isinstance(slots, dict) or slots.keys() - _DEFAULTS.keys():
        raise _config_error(path, "only agents and checks under [slots] are supported")
    for name, value in slots.items():
        if type(value) is not int or value < 1:
            raise _config_error(path, f"[slots].{name} must be a positive integer")
    return _DEFAULTS | slots


def slot_limits() -> dict[str, int]:
    """Read effective limits from disk, raising on an invalid configuration."""
    return _read_slot_limits(resource_config_path())


def set_slot_limits(*, agents: int | None = None, checks: int | None = None) -> dict[str, int]:
    updates = {name: value for name, value in {"agents": agents, "checks": checks}.items() if value is not None}
    if not updates:
        raise RunweldError("bad-resource-limit", "supply --agents or --checks", exit_code=2)
    for name, value in updates.items():
        if type(value) is not int or value < 1:
            raise RunweldError("bad-resource-limit", f"--{name} must be a positive integer", exit_code=2)

    path = resource_config_path()
    try:
        # Keep the lock on a stable inode while replacing the configuration.
        with file_lock(path.parents[1] / "resources.lock"):
            limits = _read_slot_limits(path) | updates
            atomic_write_text(path, f"[slots]\nagents = {limits['agents']}\nchecks = {limits['checks']}\n", mode=0o600)
    except OSError as exc:
        raise _config_error(path, exc.strerror or "could not write configuration") from None
    return limits
