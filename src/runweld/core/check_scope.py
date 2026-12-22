"""Inspect statically traceable check commands without executing repository code."""

from __future__ import annotations

import json
from pathlib import Path
import re
import shlex
from typing import Any


PACKAGE_MANAGERS = {"npm", "pnpm", "yarn", "bun"}
CHECK_TOOLS = {"eslint", "biome", "ruff", "pytest", "mypy", "pyright", "tsc", "vitest", "jest", "go", "cargo",
               "shellcheck", "prettier", "madge", "depcruise", "dependency-cruiser", "vue-tsc"}
_DYNAMIC = re.compile(r"[$`*?~{}]")
_SHELLS = {"sh", "bash", "zsh", "dash"}
_NO_OP = {"true", ":", "echo", "printf"}
_LIMIT = 256 * 1024


def repo_path(root: Path, cwd: Path, value: str) -> Path | None:
    if not value or Path(value).is_absolute() or _DYNAMIC.search(value):
        return None
    try:
        path = (cwd / value).resolve()
        if path.is_relative_to(root):
            return path
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def read_repo_text(root: Path, path: Path) -> str:
    resolved = repo_path(root, root, path.relative_to(root).as_posix())
    try:
        if resolved and resolved.is_file() and resolved.stat().st_size <= _LIMIT:
            with resolved.open(encoding="utf-8") as file:
                return file.read(_LIMIT)
    except (OSError, UnicodeError):
        pass
    return ""


def package_metadata(root: Path, path: Path) -> dict[str, Any]:
    try:
        pkg = json.loads(read_repo_text(root, path))
    except (ValueError, RecursionError):
        return {}
    return pkg if isinstance(pkg, dict) else {}


def package_scripts(pkg: dict[str, Any]) -> dict[str, str]:
    scripts = pkg.get("scripts")
    return {key: value for key, value in scripts.items() if isinstance(value, str)} if isinstance(scripts, dict) else {}


def _pnpm_package(root: Path, name: str) -> Path | None:
    if not re.fullmatch(r"(?:@[\w.-]+/)?[\w.-]+", name):
        return None
    workspace = read_repo_text(root, root / "pnpm-workspace.yaml")
    packages = re.search(r"^packages:[ \t]*\n((?:[ \t]+[^\n]*(?:\n|$))*)", workspace, re.M)
    if not packages:
        return None
    matches = set()
    # shortcut: literal paths and direct-child globs only, use a YAML resolver for more patterns
    for line in packages[1].splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        entry = re.fullmatch(r"""\s+-\s+(['"]?)([\w./-]+(?:/\*)?)\1\s*(?:#.*)?""", line)
        if not entry:
            return None
        pattern = entry[2]
        directory = repo_path(root, root, pattern.removesuffix("/*"))
        if directory is None or not directory.is_dir():
            continue
        for manifest in directory.glob("*/package.json") if pattern.endswith("/*") else [directory / "package.json"]:
            if package_metadata(root, manifest).get("name") == name:
                matches.add(manifest.parent.resolve())
    return next(iter(matches)) if len(matches) == 1 else None


def audit_command(root: Path, command: str) -> dict[str, Any]:
    root = root.resolve()
    result = _audit(root, root, command, ())
    result.pop("_packages", None)
    return result


def _result(scope: str, source: tuple[str, ...], explanation: str, targets: list[str] | None = None,
            *, no_op: bool = False) -> dict[str, Any]:
    return {"scope": scope, "targets": targets or [], "source": " → ".join(source) or "command",
            "explanation": explanation, **({"no_op": True} if no_op else {})}


def _combine(results: list[dict[str, Any]], source: tuple[str, ...]) -> dict[str, Any]:
    checks = [item for item in results if not item.get("no_op")]
    if not checks:
        return _result("unknown", source, "No check is performed", no_op=True)
    if len(checks) == 1:
        return checks[0]
    targets = sorted({target for item in checks for target in item["targets"]})
    sources = tuple(dict.fromkeys(step for item in checks for step in item["source"].split(" → ")))
    packages = sorted({path for item in checks for path in item.get("_packages", [])})
    if len(packages) > 1:
        return {
            **_result("global", sources, "Check runs across multiple workspace packages", sorted(set(targets + packages))),
            "_packages": packages,
        }
    for scope in ("global", "unknown"):
        found = next((item for item in checks if item["scope"] == scope), None)
        if found:
            return {**_result(scope, sources, found["explanation"], targets), "_packages": packages}
    return _result("local", sources, "Every command has explicit repository targets", targets)


def _audit(root: Path, cwd: Path, text: str, source: tuple[str, ...], *, errexit: bool = False) -> dict[str, Any]:
    unknown = _result("unknown", source, "Command or shell scope cannot be determined statically")
    if len(source) > 24 or _DYNAMIC.search(text):
        return unknown
    try:
        lex = shlex.shlex(text, posix=True, punctuation_chars=";&|<>()\n")
        lex.whitespace = " \t\r"
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return unknown
    if tokens and tokens[-1].strip("\n") in {"&&", "||", "|"}:
        return unknown
    commands: list[list[str]] = [[]]
    sequential = False
    for token in tokens:
        joiner = token.strip("\n")
        if joiner in ("&&", ";", "") and commands[-1]:
            sequential |= joiner != "&&"
            commands.append([])
        elif token == "\n":
            continue
        elif token and all(char in ";&|<>()\n" for char in token):
            if joiner == "||" and tokens[-1] in {"true", ":"}:
                return _result("unknown", source, "Final shell fallback forces success", no_op=True)
            return unknown
        else:
            commands[-1].append(token)

    results = []
    for words in commands:
        if not words:
            continue
        if words[0] == "cd" and len(words) == 2:
            path = repo_path(root, cwd, words[1])
            if path is None or not path.is_dir():
                return unknown
            cwd = path
        else:
            results.append(_audit_words(root, cwd, words, source))
            if words[0] in {"exec", "exit"}:
                break
    result = _combine(results, source)
    if sequential and len([words for words in commands if words]) > 1 and results:
        if results[-1].get("no_op") and not errexit:
            return _result("unknown", source, "Final shell command masks earlier failures", no_op=True)
        if result["scope"] == "local" and not errexit:
            return _result("unknown", source, "Shell command sequence may mask an earlier failure")
    return result


def _audit_words(root: Path, cwd: Path, words: list[str], source: tuple[str, ...]) -> dict[str, Any]:
    program, *args = words
    unknown = _result("unknown", source, "Command or check scope cannot be determined statically")
    if program in _NO_OP or (program == "exit" and args == ["0"]):
        return _result("unknown", source, "No check is performed", no_op=True)

    if program == "exec" and args:
        return _audit_words(root, cwd, args, source)
    if (program in {"uv", "poetry"} and args[:1] == ["run"]) or (
        program in PACKAGE_MANAGERS and args[:1] == ["exec"]
    ):
        args = args[1:]
        if args[:1] == ["--"]:
            args = args[1:]
        return _audit_words(root, cwd, args, source) if args else unknown
    if program in {"npx", "bunx"} and args:
        if args[:1] == ["--no-install"]:
            args = args[1:]
        return _audit_words(root, cwd, args, source) if args else unknown
    if re.fullmatch(r"python(?:3(?:\.\d+)?)?", program) and args[:1] == ["-m"] and len(args) > 1:
        return _audit_words(root, cwd, args[1:], source)

    if program in PACKAGE_MANAGERS and args:
        if program == "pnpm" and args[0] == "--filter" and len(args) >= 3:
            path = _pnpm_package(root, args[1])
            if path is None:
                return unknown
            cwd, args = path, args[2:]
        elif args[0] in {"--prefix", "--dir", "-C", "--cwd"} and len(args) >= 3:
            path = repo_path(root, cwd, args[1])
            if path is None or not path.is_dir():
                return unknown
            cwd, args = path, args[2:]
        if args[:1] == ["run"]:
            args = args[1:]
        elif program == "npm" and args[0] != "test":
            return unknown
        if not args:
            return unknown
        name, *extra = args
        if extra[:1] == ["--"]:
            extra = extra[1:]
        manifest = cwd / "package.json"
        scripts = package_scripts(package_metadata(root, manifest))
        if name not in scripts:
            return unknown
        label = f"{manifest.relative_to(root)} scripts.{name}"
        if label in source:
            return _result("unknown", (*source, label), "Package script cycle")
        checks = []
        for hook, argv in ((f"pre{name}", []), (name, extra), (f"post{name}", [])):
            if hook in scripts:
                line = scripts[hook]
                if argv:
                    line += " " + shlex.join(argv)
                checks.append(_audit(root, cwd, line, (*source, label)))
        return _combine(checks, (*source, label))

    direct = args[0] if program in _SHELLS and args else program
    if program in {"node", "python", "python3"} and args:
        path = repo_path(root, cwd, args[0])
        if path and path.is_file():
            label = path.relative_to(root).as_posix()
            return _result("unknown", (*source, label), "Script scope cannot be determined statically")
    if "/" in direct or (program in _SHELLS and args and not direct.startswith("-")):
        path = repo_path(root, cwd, direct)
        label = path.relative_to(root).as_posix() if path else ""
        if not path or not path.is_file():
            return unknown
        if label in source:
            return _result("unknown", (*source, label), "Script cycle")
        extra = args[1:] if program in _SHELLS else args
        default_suite = not extra and label in {"scripts/check", "scripts/test"}
        body = read_repo_text(root, path)
        lines = body.splitlines()
        if program not in _SHELLS and not (
            lines and lines[0].startswith("#!") and set(lines[0][2:].replace("/", " ").split()) & _SHELLS
        ):
            if default_suite:
                return _result("global", (*source, label), "Unfiltered root check or test runner")
            return _result("unknown", (*source, label), "Script is not a static shell wrapper")
        checks = [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]
        # Shell error options and literal argument forwarding preserve static targets.
        options = re.match(r"set -([eu]+)(?:o pipefail)?$", checks[0]) if checks else None
        if options:
            checks.pop(0)
        text = "\n".join(checks).replace(' "$@"', " " + shlex.join(extra))
        result = _audit(root, cwd, text, (*source, label), errexit=bool(options and "e" in options[1]))
        if default_suite and result["scope"] == "unknown" and not result.get("no_op"):
            return {**result, "scope": "global", "explanation": "Unfiltered root check or test runner"}
        return result

    if program in {"test", "["}:
        if program == "[" and args[-1:] == ["]"]:
            args = args[:-1]
        if len(args) == 2 and args[0] in {"-f", "-d", "-e", "-s", "-x"}:
            return _targets(root, cwd, args[1:], source, literal=True)
        return unknown
    if program not in CHECK_TOOLS:
        return unknown
    if program in {"cargo", "madge", "depcruise", "dependency-cruiser"}:
        return _result("global", source, "Tool checks a workspace or dependency graph")
    if program in {"tsc", "vue-tsc"}:
        if any(flag in args for flag in ("-b", "--build")):
            return _result("global", source, "TypeScript build can include referenced projects")
        for flag in ("-p", "--project"):
            if flag in args:
                value = args[args.index(flag) + 1:]
                config = repo_path(root, cwd, value[0]) if value else None
                if config in {root, root / "tsconfig.json"}:
                    return _result("global", source, "TypeScript reads root project configuration")
                if config and config.is_dir():
                    config = repo_path(root, config, "tsconfig.json")
                if config and config.is_file():
                    for directory in config.parents:
                        if directory == root:
                            break
                        if package_metadata(root, directory / "package.json"):
                            return {
                                **_result("unknown", (*source, config.relative_to(root).as_posix()),
                                          "TypeScript project configuration controls scope"),
                                "_packages": [directory.relative_to(root).as_posix()],
                            }
                return _result("unknown", source, "TypeScript project configuration controls scope")

    if program in {"ruff", "biome", "go"}:
        allowed = {"ruff": {"check", "format"}, "biome": {"check", "lint", "format"}, "go": {"test", "vet"}}
        if not args or args[0] not in allowed[program]:
            return unknown
        args = args[1:]
    if program in {"vitest", "jest"} and args[:1] == ["run"]:
        args = args[1:]
    args = [part for part in args if part not in {
        "--", "--noEmit", "--check", "--max-warnings=0", "--run", "--runInBand", "-q", "-x", "-v",
    }]
    if any(part.startswith("-") for part in args):
        return unknown
    if not args and program in {"tsc", "vue-tsc"} and cwd != root:
        return _result("unknown", source, "TypeScript project configuration controls scope")
    return _targets(root, cwd, args, source)


def _targets(root: Path, cwd: Path, args: list[str], source: tuple[str, ...], *, literal: bool = False) -> dict[str, Any]:
    if not args or "..." in args:
        return _result("global", source, "Check covers the current project or default suite")
    targets = []
    unresolved = False
    for arg in args:
        path = repo_path(root, cwd, arg.split("::", 1)[0].removesuffix("/..."))
        if path == root:
            return _result("global", source, "Check targets the repository root")
        if path is None or (not path.exists() and not (literal or "/" in arg)):
            unresolved = True
        else:
            targets.append(path.relative_to(root).as_posix())
    if unresolved:
        return _result("unknown", source, "Some check arguments do not resolve to repository paths", sorted(set(targets)))
    return _result("local", source, "Check targets explicit repository paths", sorted(set(targets)))
