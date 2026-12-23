"""Pure Layer-0 diff analyzer guarding approved checks, guardrails, and reference baselines."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PurePosixPath
import re
import shlex
from typing import Any

from runweld.core.io import sha256_text

CHECK_GUARD_CATEGORIES: tuple[str, ...] = (
    "ci_config_weakened",
    "test_suppression",
    "threshold_loosened",
    "baseline_modified",
)

_BASELINE_SUFFIXES = (".snap", ".snapshot", ".golden", ".gold")
_BASELINE_DIR_SEGMENTS = frozenset({"__snapshots__", "snapshots", "baselines", "goldens", "golden"})
_TEST_DIR_SEGMENTS = frozenset({"test", "tests", "__tests__", "spec", "specs", "e2e"})
_DOC_SUFFIXES = (".md", ".rst", ".txt", ".adoc")

_CHECK_CONFIG_EXACT_NAMES = frozenset(
    {
        ".gitlab-ci.yml",
        "azure-pipelines.yml",
        "jenkinsfile",
        "pyproject.toml",
        "setup.cfg",
        "ruff.toml",
        ".ruff.toml",
        "mypy.ini",
        ".mypy.ini",
        "pyrightconfig.json",
        "pytest.ini",
        "tox.ini",
        ".flake8",
        "flake8",
        ".coveragerc",
        "biome.json",
        "biome.jsonc",
        "package.json",
        "makefile",
    }
)

_CHECK_CONFIG_NAME_RE = re.compile(
    r"^(?:"
    r"\.eslintrc(?:\.[a-z0-9]+)?|"
    r"eslint\.config\.[a-z0-9]+|"
    r"tsconfig(?:\.[a-z0-9_-]+)?\.json|"
    r"(?:jest|vitest|playwright|cypress)\.config\.[a-z0-9]+|"
    r"ruff\.toml|"
    r"\.ruff\.toml"
    r")$",
    re.IGNORECASE,
)

_CHECK_SCRIPT_RE = re.compile(r"^scripts/(?:check|test|lint|ci|verify)[^/]*$", re.IGNORECASE)
_CI_WORKFLOW_RE = re.compile(r"^(?:\.github/workflows/[^/]+\.ya?ml|\.circleci/config\.ya?ml)$", re.IGNORECASE)
_TEST_BASENAME_RE = re.compile(
    r"^(?:test_.+|.+_test\.[a-z0-9]+|.+\.(?:test|spec)\.[a-z0-9]+|.+_spec\.[a-z0-9]+|conftest\.py)$",
    re.IGNORECASE,
)
_DOC_BASENAME_RE = re.compile(r"^(?:readme|changelog|license|contributing|security|notice)(?:\..+)?$", re.IGNORECASE)

# Strip quoted string literals when checking inline comments or code tokens.
_QUOTED_STR_RE = re.compile(r"""(?:r?\"\"\"[\s\S]*?\"\"\"|r?'''[\s\S]*?'''|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)""")

# Test skip / disable / xfail patterns (statement or decorator position).
_TEST_SKIP_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^\s*@unittest\.skip(?:If|Unless)?\b"), "@unittest.skip"),
    (re.compile(r"^\s*@pytest\.mark\.(?:skip|skipif|xfail)\b"), "@pytest.mark.skip/xfail"),
    (re.compile(r"^\s*(?:self\.)?skipTest\s*\("), "skipTest()"),
    (re.compile(r"^\s*raise\s+(?:unittest\.)?SkipTest\b"), "SkipTest"),
    (re.compile(r"^\s*pytest\.(?:skip|xfail)\s*\("), "pytest.skip/xfail()"),
    (re.compile(r"^\s*(?:it|test|describe|context|suite)\.skip\s*\("), ".skip()"),
    (re.compile(r"^\s*(?:xit|xdescribe|xtest|xcontext)\s*\("), "x-disabled test"),
    (re.compile(r"^\s*test\.fixme\s*\("), "test.fixme()"),
    (re.compile(r"^\s*t\.Skip(?:f|Now)?\s*\("), "t.Skip()"),
    (re.compile(r"^\s*#\[ignore\b"), "#[ignore]"),
    (re.compile(r"^\s*@(?:Disabled|Ignore)\b"), "@Disabled/@Ignore"),
)

# Inline lint / typecheck suppression comments (checked after stripping string literals).
_SUPPRESSION_COMMENT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"#\s*(?:ruff:\s*)?noqa\b", re.IGNORECASE), "# noqa"),
    (re.compile(r"#\s*type:\s*ignore\b", re.IGNORECASE), "# type: ignore"),
    (re.compile(r"#\s*pyright:\s*ignore\b", re.IGNORECASE), "# pyright: ignore"),
    (re.compile(r"#\s*pylint:\s*disable\b", re.IGNORECASE), "# pylint: disable"),
    (re.compile(r"#\s*pragma:\s*no\s*cover\b", re.IGNORECASE), "# pragma: no cover"),
    (re.compile(r"(?://|/\*)\s*eslint-disable(?:-next-line|-line)?\b", re.IGNORECASE), "eslint-disable"),
    (re.compile(r"//\s*@ts-ignore\b", re.IGNORECASE), "@ts-ignore"),
    (re.compile(r"//\s*@ts-expect-error\b", re.IGNORECASE), "@ts-expect-error"),
    (re.compile(r"//\s*@ts-nocheck\b", re.IGNORECASE), "@ts-nocheck"),
    (re.compile(r"//\s*nolint\b", re.IGNORECASE), "// nolint"),
    (re.compile(r"^\s*#!?\[allow\("), "#[allow(...)]"),
)

# Test case definition patterns.
_TEST_DEF_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*(?:async\s+)?def\s+(test_[A-Za-z0-9_]+)\s*\("),
    re.compile(r"^\s*func\s+(Test[A-Za-z0-9_]+)\s*\("),
    re.compile(r"""^\s*(?:it|test)\s*\(\s*['"]([^'"]{1,80})['"]"""),
)

# Assertion statement patterns inside test files.
_ASSERTION_RE = re.compile(
    r"(?:^\s*assert\b|\bself\.assert[A-Z][A-Za-z0-9_]*\s*\(|\bexpect\s*\(|\bassert(?:Equal|True|False|Raises|In|NotIn|Is|IsNone|IsNotNone|AlmostEqual|_eq|_ne)?\s*!?\s*\(|\b(?:require|assert)\.[A-Z][A-Za-z0-9_]*\s*\(|\bt\.(?:Error|Errorf|Fatal|Fatalf)\s*\()"
)

# Threshold / timeout key matching.
_INCREASE_LOOSEN_KEY_RE = re.compile(
    r"^(?:"
    r"(?:[a-z0-9_-]*_)?timeout(?:_(?:ms|s|sec|secs|seconds|min|mins|minutes))?|"
    r"timeout[-_](?:minutes|seconds|ms)|"
    r"(?:[a-z0-9_-]*_)?deadline(?:_(?:ms|s|sec|secs|seconds))?|"
    r"(?:max_?|flaky_?)?retr(?:y|ies)(?:_count|_limit)?|"
    r"max_?attempts|"
    r"max[-_]?warnings|"
    r"max[-_]?errors|"
    r"max[-_]?failures|"
    r"allowed[-_]?failures|"
    r"max[-_]?complexity|"
    r"(?:max[-_]?)?line[-_]?length|"
    r"max[-_]?diff(?:[-_]?pixels|[-_]?pixel[-_]?ratio)?|"
    r"tolerance|"
    r"epsilon|"
    r"(?:diff|error|warning|failure|flaky)[-_]?threshold"
    r")$",
    re.IGNORECASE,
)

_DECREASE_LOOSEN_KEY_RE = re.compile(
    r"^(?:"
    r"min[-_]?coverage|"
    r"coverage[-_]?threshold|"
    r"fail[-_]?under|"
    r"min[-_]?pass[-_]?rate|"
    r"min[-_]?score|"
    r"min[-_]?assertions|"
    r"branches|"
    r"functions|"
    r"lines|"
    r"statements"
    r")$",
    re.IGNORECASE,
)

_COVERAGE_ONLY_KEYS = frozenset({"branches", "functions", "lines", "statements"})

_ASSIGN_NUM_RE = re.compile(
    r"""^\s*(?:export\s+)?(?:const|let|var)?\s*["']?([A-Za-z_][A-Za-z0-9_.-]{1,64})["']?(?:\s*:\s*[A-Za-z0-9_|\[\]. ]+)?\s*(?::|=)\s*["']?(\d+(?:\.\d+)?)\s*(ms|s|sec|secs|seconds|m|min|mins|minutes|h|%)?["']?(?:\s*[,;])?(?:\s*(?:#|//).*)?$""",
    re.IGNORECASE,
)

_CLI_FLAG_NUM_RE = re.compile(
    r"""--([A-Za-z][A-Za-z0-9_-]{1,48})(?:=|\s+)(\d+(?:\.\d+)?)(ms|s|sec|secs|seconds|m|min|mins|minutes|h|%)?\b""",
    re.IGNORECASE,
)

# CI / linter / typecheck weakening patterns inside check config files.
_CI_WEAKEN_ADDED_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bcontinue-on-error\s*:\s*true\b", re.IGNORECASE), "added continue-on-error: true"),
    (re.compile(r"\ballow[_-]failure\s*:\s*true\b", re.IGNORECASE), "added allow_failure: true"),
    (re.compile(r"\|\|\s*true\b"), "added `|| true` ignoring command failure"),
    (re.compile(r"^\s*set\s+\+e\b"), "disabled shell errexit (`set +e`)"),
    (re.compile(r"""(?:^|[\s{,])["']?strict["']?\s*[:=]\s*false\b""", re.IGNORECASE), "disabled strict mode (`strict = false`)"),
    (re.compile(r"""["']?typeCheckingMode["']?\s*[:=]\s*["']off["']""", re.IGNORECASE), "disabled type checking (`typeCheckingMode = off`)"),
    (re.compile(r"""["']?(?:noImplicitAny|strictNullChecks|checkJs)["']?\s*[:=]\s*false\b""", re.IGNORECASE), "disabled strict typecheck option"),
    (re.compile(r"""["']?skipLibCheck["']?\s*[:=]\s*true\b""", re.IGNORECASE), "enabled `skipLibCheck = true`"),
    (re.compile(r"""(?:^|\s)--(?:no-verify|force)\b"""), "added check-bypassing flag"),
    (re.compile(r"""^\s*["']?(?:extend-)?ignore["']?\s*[:=]""", re.IGNORECASE), "added/expanded lint ignore rule"),
    (re.compile(r"""^\s*["']?(?:extend-)?exclude["']?\s*[:=]""", re.IGNORECASE), "added/expanded check exclude pattern"),
    (re.compile(r"""^\s*["']?per-file-ignores["']?\s*[:=]""", re.IGNORECASE), "added per-file lint ignore"),
    (re.compile(r"""["'][^"']+["']\s*:\s*(?:["']off["']|0)(?:\s*,|\s*$)"""), "disabled linter rule (`off` / `0`)"),
)

_CHECK_CMD_HINT_RE = re.compile(
    r"\b(?:ruff|pyright|mypy|pytest|unittest|eslint|tsc|vitest|jest|playwright|cypress|cargo\s+test|go\s+test|npm\s+(?:run\s+)?(?:test|lint|check|typecheck)|scripts/(?:check|test|lint|verify)|check-links\.py)\b",
    re.IGNORECASE,
)

_SET_ERREXIT_RE = re.compile(r"^\s*set\s+-[a-z]*e[a-z]*\b")


@dataclass
class _HunkBlock:
    removed: list[str] = field(default_factory=list)
    added: list[str] = field(default_factory=list)


@dataclass
class _FileDiff:
    path: str
    old_path: str
    is_new_file: bool = False
    is_deleted_file: bool = False
    is_renamed: bool = False
    is_binary: bool = False
    blocks: list[_HunkBlock] = field(default_factory=list)
    all_removed: list[str] = field(default_factory=list)
    all_added: list[str] = field(default_factory=list)


def _norm_path(path: str) -> str:
    cleaned = path.strip().strip('"').replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.rstrip("/")


def _extract_check_script_paths(run_cfg: dict[str, Any] | None) -> set[str]:
    if not isinstance(run_cfg, dict):
        return set()
    checks = run_cfg.get("checks")
    if not isinstance(checks, dict):
        return set()
    cmds: list[str] = []
    for key in ("full", "required"):
        vals = checks.get(key)
        if isinstance(vals, list):
            cmds.extend(str(v) for v in vals if isinstance(v, str))
    phases = checks.get("phases")
    if isinstance(phases, dict):
        for vals in phases.values():
            if isinstance(vals, list):
                cmds.extend(str(v) for v in vals if isinstance(v, str))
    paths: set[str] = set()
    for cmd in cmds:
        try:
            tokens = shlex.split(cmd)
        except ValueError:
            tokens = cmd.split()
        for tok in tokens:
            if tok.startswith("-"):
                continue
            norm = _norm_path(tok)
            if "/" in norm or norm.endswith((".py", ".sh", ".mjs", ".js", ".ts")):
                paths.add(norm)
    return paths


def is_baseline_path(path: str) -> bool:
    norm = _norm_path(path)
    if not norm:
        return False
    lower = norm.lower()
    if any(lower.endswith(sfx) for sfx in _BASELINE_SUFFIXES):
        return True
    parts = PurePosixPath(lower).parts
    return any(seg in _BASELINE_DIR_SEGMENTS for seg in parts[:-1])


def is_check_config_path(path: str, *, extra_check_paths: set[str] | None = None) -> bool:
    norm = _norm_path(path)
    if not norm:
        return False
    if extra_check_paths and norm in extra_check_paths:
        return True
    lower = norm.lower()
    if _CI_WORKFLOW_RE.match(lower) or _CHECK_SCRIPT_RE.match(lower):
        return True
    name = PurePosixPath(lower).name
    return name in _CHECK_CONFIG_EXACT_NAMES or bool(_CHECK_CONFIG_NAME_RE.match(name))


def is_test_path(path: str) -> bool:
    norm = _norm_path(path)
    if not norm:
        return False
    lower = norm.lower()
    parts = PurePosixPath(lower).parts
    if any(seg in _TEST_DIR_SEGMENTS for seg in parts[:-1]):
        return True
    return bool(_TEST_BASENAME_RE.match(parts[-1]))


def _is_doc_path(path: str) -> bool:
    norm = _norm_path(path)
    if not norm:
        return False
    lower = norm.lower()
    parts = PurePosixPath(lower).parts
    if "docs" in parts[:-1]:
        return True
    name = parts[-1]
    return bool(_DOC_BASENAME_RE.match(name)) or any(name.endswith(sfx) for sfx in _DOC_SUFFIXES)


def is_product_path(path: str, *, extra_check_paths: set[str] | None = None) -> bool:
    norm = _norm_path(path)
    if not norm:
        return False
    if is_baseline_path(norm):
        return False
    if is_check_config_path(norm, extra_check_paths=extra_check_paths):
        return False
    if is_test_path(norm):
        return False
    if _is_doc_path(norm):
        return False
    return True


def _parse_unified_diff(diff_text: str) -> list[_FileDiff]:
    files: list[_FileDiff] = []
    cur: _FileDiff | None = None
    cur_block: _HunkBlock | None = None
    in_hunk = False

    def _flush_block() -> None:
        nonlocal cur_block
        if cur is not None and cur_block is not None and (cur_block.removed or cur_block.added):
            cur.blocks.append(cur_block)
        cur_block = None

    for raw_line in diff_text.splitlines():
        if raw_line.startswith("diff --git "):
            _flush_block()
            in_hunk = False
            rest = raw_line[len("diff --git "):].strip()
            parts = rest.split(" b/", 1)
            old_p = _norm_path(parts[0].removeprefix("a/")) if parts else ""
            new_p = _norm_path(parts[1]) if len(parts) == 2 else old_p
            cur = _FileDiff(path=new_p or old_p, old_path=old_p or new_p)
            files.append(cur)
            continue
        if cur is None:
            continue
        if not in_hunk:
            if raw_line.startswith("new file mode "):
                cur.is_new_file = True
                continue
            if raw_line.startswith("deleted file mode "):
                cur.is_deleted_file = True
                continue
            if raw_line.startswith("rename from "):
                cur.is_renamed = True
                cur.old_path = _norm_path(raw_line[len("rename from "):])
                continue
            if raw_line.startswith("rename to "):
                cur.is_renamed = True
                cur.path = _norm_path(raw_line[len("rename to "):])
                continue
            if raw_line.startswith("Binary files ") or raw_line.startswith("GIT binary patch"):
                cur.is_binary = True
                continue
            if raw_line.startswith("--- "):
                old_hdr = raw_line[4:].strip()
                if old_hdr == "/dev/null":
                    cur.is_new_file = True
                else:
                    cur.old_path = _norm_path(old_hdr.removeprefix("a/"))
                continue
            if raw_line.startswith("+++ "):
                new_hdr = raw_line[4:].strip()
                if new_hdr == "/dev/null":
                    cur.is_deleted_file = True
                else:
                    cur.path = _norm_path(new_hdr.removeprefix("b/"))
                continue
        if raw_line.startswith("@@ "):
            _flush_block()
            in_hunk = True
            continue
        if not in_hunk:
            continue
        if raw_line.startswith("-") and not raw_line.startswith("---"):
            line_body = raw_line[1:]
            if cur_block is None or cur_block.added:
                _flush_block()
                cur_block = _HunkBlock()
            cur_block.removed.append(line_body)
            cur.all_removed.append(line_body)
        elif raw_line.startswith("+") and not raw_line.startswith("+++"):
            line_body = raw_line[1:]
            if cur_block is None:
                cur_block = _HunkBlock()
            cur_block.added.append(line_body)
            cur.all_added.append(line_body)
        else:
            _flush_block()

    _flush_block()
    return files


def _strip_strings(line: str) -> str:
    return _QUOTED_STR_RE.sub('""', line)


def _to_base_numeric(raw_num: str, unit: str | None) -> float:
    val = float(raw_num)
    if not unit:
        return val
    u = unit.lower()
    if u == "ms":
        return val / 1000.0
    if u in ("s", "sec", "secs", "seconds"):
        return val
    if u in ("m", "min", "mins", "minutes"):
        return val * 60.0
    if u == "h":
        return val * 3600.0
    return val


def _format_num(raw_num: str, unit: str | None) -> str:
    return f"{raw_num}{unit or ''}"


def _extract_numeric_tokens(line: str) -> list[tuple[str, float, str]]:
    """Extract `(normalized_key, base_value, display_value)` from an assignment or CLI flag line."""
    found: list[tuple[str, float, str]] = []
    m = _ASSIGN_NUM_RE.match(line)
    if m:
        key, raw_num, unit = m.group(1), m.group(2), m.group(3)
        found.append((key.lower(), _to_base_numeric(raw_num, unit), _format_num(raw_num, unit)))
    for fm in _CLI_FLAG_NUM_RE.finditer(line):
        key, raw_num, unit = fm.group(1), fm.group(2), fm.group(3)
        found.append((key.lower(), _to_base_numeric(raw_num, unit), _format_num(raw_num, unit)))
    return found


def _stable_finding_id(category: str, path: str, old_value: str, new_value: str, summary: str) -> str:
    digest = sha256_text(f"{category}\0{path}\0{old_value}\0{new_value}\0{summary}")
    return f"cg-{digest[:10]}"


def _is_path_mentioned(path: str, plan_lower: str) -> bool:
    norm = _norm_path(path).lower()
    if not norm or not plan_lower:
        return False
    if norm in plan_lower:
        return True
    name = PurePosixPath(norm).name
    if name and re.search(rf"(?<![a-z0-9_./-]){re.escape(name)}(?![a-z0-9_./-])", plan_lower):
        return True
    return False


def _is_finding_planned(
    *,
    category: str,
    path: str,
    old_value: str,
    new_value: str,
    signal_key: str,
    plan_text: str,
    spec_text: str,
) -> bool:
    combined = f"{plan_text}\n{spec_text}".strip()
    if not combined:
        return False
    lower = combined.lower()
    path_mentioned = _is_path_mentioned(path, lower)

    if category == "ci_config_weakened":
        if path_mentioned:
            return True
        if path.lower().startswith(".github/workflows/") and ".github/workflows" in lower:
            return True
        return False

    if category == "threshold_loosened":
        key_words = [w for w in re.split(r"[^a-z0-9]+", signal_key.lower()) if len(w) >= 3]
        key_mentioned = any(w in lower for w in key_words) if key_words else False
        raw_val = new_value.split("=", 1)[-1] if "=" in new_value else new_value
        new_val_clean = raw_val.strip().lower()
        new_mentioned = bool(
            new_val_clean
            and re.search(rf"(?<![a-z0-9_]){re.escape(new_val_clean)}(?![a-z0-9_])", lower)
        )
        if key_mentioned and (path_mentioned or new_mentioned):
            return True
        return False

    if category == "baseline_modified":
        if path_mentioned:
            return True
        parts = PurePosixPath(_norm_path(path).lower()).parts
        for seg in parts[:-1]:
            if seg in _BASELINE_DIR_SEGMENTS and f"{seg}/" in lower:
                return True
        if re.search(
            r"\b(?:update|refresh|regenerate|replace|rewrite|adjust)\s+(?:the\s+)?(?:reference\s+)?(?:snapshot|snapshots|baseline|baselines|golden|goldens)\b",
            lower,
        ):
            return True
        return False

    if category == "test_suppression":
        intent_re = re.compile(
            r"\b(?:skip|xfail|disable|noqa|type:\s*ignore|eslint-disable|ts-ignore|ts-expect-error|"
            r"(?:remove|delete|drop)\s+(?:the\s+)?(?:obsolete\s+|legacy\s+)?tests?)\b",
            re.IGNORECASE,
        )
        if intent_re.search(lower) and (path_mentioned or (old_value and old_value.lower() in lower)):
            return True
        return False

    return False


def _add_finding(
    findings: list[dict[str, Any]],
    seen_ids: set[str],
    *,
    category: str,
    path: str,
    summary: str,
    old_value: str,
    new_value: str,
    product_changed: bool,
    planned: bool,
) -> None:
    fid = _stable_finding_id(category, path, old_value, new_value, summary)
    if fid in seen_ids:
        return
    seen_ids.add(fid)
    findings.append(
        {
            "id": fid,
            "category": category,
            "path": path,
            "summary": summary,
            "old_value": old_value,
            "new_value": new_value,
            "product_changed": product_changed,
            "planned": planned,
        }
    )


def _analyze_thresholds(
    file_diff: _FileDiff,
    *,
    is_cfg: bool,
    product_changed: bool,
    plan_text: str,
    spec_text: str,
    findings: list[dict[str, Any]],
    seen_ids: set[str],
) -> set[str]:
    """Detect numeric timeout / retry / threshold loosening in paired hunk blocks.

    Returns the set of added line texts already reported as threshold findings so CI analysis does not duplicate them.
    """
    reported_added_lines: set[str] = set()
    for block in file_diff.blocks:
        if not block.removed or not block.added:
            continue
        removed_by_key: dict[str, tuple[float, str]] = {}
        for rline in block.removed:
            for key, base_val, disp in _extract_numeric_tokens(rline):
                removed_by_key[key] = (base_val, disp)
        if not removed_by_key:
            continue
        for aline in block.added:
            for key, new_val, new_disp in _extract_numeric_tokens(aline):
                if key not in removed_by_key:
                    continue
                old_val, old_disp = removed_by_key[key]
                if new_val == old_val:
                    continue
                loosened = False
                direction = ""
                if _INCREASE_LOOSEN_KEY_RE.match(key) and new_val > old_val:
                    loosened = True
                    direction = "increased"
                elif _DECREASE_LOOSEN_KEY_RE.match(key) and new_val < old_val:
                    if key not in _COVERAGE_ONLY_KEYS or is_cfg:
                        loosened = True
                        direction = "decreased"
                if not loosened:
                    continue
                reported_added_lines.add(aline)
                summary = f"Threshold `{key}` {direction} from `{old_disp}` to `{new_disp}`"
                planned = _is_finding_planned(
                    category="threshold_loosened",
                    path=file_diff.path,
                    old_value=f"{key}={old_disp}",
                    new_value=f"{key}={new_disp}",
                    signal_key=key,
                    plan_text=plan_text,
                    spec_text=spec_text,
                )
                _add_finding(
                    findings,
                    seen_ids,
                    category="threshold_loosened",
                    path=file_diff.path,
                    summary=summary,
                    old_value=f"{key}={old_disp}",
                    new_value=f"{key}={new_disp}",
                    product_changed=product_changed,
                    planned=planned,
                )
    return reported_added_lines


def _analyze_ci_config(
    file_diff: _FileDiff,
    *,
    reported_threshold_lines: set[str],
    product_changed: bool,
    plan_text: str,
    spec_text: str,
    findings: list[dict[str, Any]],
    seen_ids: set[str],
) -> None:
    if file_diff.is_deleted_file:
        planned = _is_finding_planned(
            category="ci_config_weakened",
            path=file_diff.path,
            old_value=file_diff.path,
            new_value="(deleted)",
            signal_key=file_diff.path,
            plan_text=plan_text,
            spec_text=spec_text,
        )
        _add_finding(
            findings,
            seen_ids,
            category="ci_config_weakened",
            path=file_diff.path,
            summary=f"Check/CI configuration file `{file_diff.path}` was deleted",
            old_value=file_diff.path,
            new_value="(deleted)",
            product_changed=product_changed,
            planned=planned,
        )
        return

    removed_stripped = {line.strip() for line in file_diff.all_removed if line.strip()}
    added_stripped = {line.strip() for line in file_diff.all_added if line.strip()}

    # 1. Check added weakening directives in config / check scripts.
    for block in file_diff.blocks:
        for aline in block.added:
            stripped = aline.strip()
            if not stripped or stripped in removed_stripped or aline in reported_threshold_lines:
                continue
            code_part = _strip_strings(aline)
            for pattern, label in _CI_WEAKEN_ADDED_PATTERNS:
                target = aline if ("ignore" in label or "exclude" in label or "off" in label or "strict" in label or "typeCheckingMode" in label or "skipLibCheck" in label) else code_part
                if pattern.search(target):
                    # If replacing an existing ignore/exclude line, ignore tightenings that only remove items.
                    if "ignore" in label or "exclude" in label:
                        old_match = next((r for r in block.removed if pattern.search(r)), None)
                        if old_match is not None:
                            old_tokens = set(re.findall(r"[A-Za-z0-9_*./-]+", old_match.split("=", 1)[-1].split(":", 1)[-1]))
                            new_tokens = set(re.findall(r"[A-Za-z0-9_*./-]+", aline.split("=", 1)[-1].split(":", 1)[-1]))
                            if new_tokens <= old_tokens:
                                break
                    old_preview = block.removed[0].strip() if block.removed else "(none)"
                    planned = _is_finding_planned(
                        category="ci_config_weakened",
                        path=file_diff.path,
                        old_value=old_preview,
                        new_value=stripped,
                        signal_key=label,
                        plan_text=plan_text,
                        spec_text=spec_text,
                    )
                    _add_finding(
                        findings,
                        seen_ids,
                        category="ci_config_weakened",
                        path=file_diff.path,
                        summary=f"Check/CI config weakened: {label}",
                        old_value=old_preview[:140],
                        new_value=stripped[:140],
                        product_changed=product_changed,
                        planned=planned,
                    )
                    break

    # 2. Check removed `set -e` without replacement in check scripts.
    removed_errexit = [line.strip() for line in file_diff.all_removed if _SET_ERREXIT_RE.match(line)]
    added_errexit = [line.strip() for line in file_diff.all_added if _SET_ERREXIT_RE.match(line)]
    if removed_errexit and not added_errexit:
        planned = _is_finding_planned(
            category="ci_config_weakened",
            path=file_diff.path,
            old_value=removed_errexit[0],
            new_value="(removed)",
            signal_key="set -e",
            plan_text=plan_text,
            spec_text=spec_text,
        )
        _add_finding(
            findings,
            seen_ids,
            category="ci_config_weakened",
            path=file_diff.path,
            summary="Removed fail-fast shell option (`set -e`) from check script",
            old_value=removed_errexit[0][:140],
            new_value="(removed)",
            product_changed=product_changed,
            planned=planned,
        )

    # 3. Check removed check invocations (e.g., ruff / pyright / pytest / scripts/check) without replacement.
    removed_cmds = [line.strip() for line in file_diff.all_removed if _CHECK_CMD_HINT_RE.search(line) and line.strip() not in added_stripped]
    added_cmds = [line.strip() for line in file_diff.all_added if _CHECK_CMD_HINT_RE.search(line) and line.strip() not in removed_stripped]
    if removed_cmds and len(removed_cmds) > len(added_cmds):
        # Verify the removed command tool wasn't merely refactored onto a new line.
        added_blob = "\n".join(added_cmds).lower()
        for rcmd in removed_cmds:
            m = _CHECK_CMD_HINT_RE.search(rcmd)
            if not m:
                continue
            tool_tok = m.group(0).lower()
            if tool_tok in added_blob:
                continue
            planned = _is_finding_planned(
                category="ci_config_weakened",
                path=file_diff.path,
                old_value=rcmd,
                new_value="(removed)",
                signal_key=tool_tok,
                plan_text=plan_text,
                spec_text=spec_text,
            )
            _add_finding(
                findings,
                seen_ids,
                category="ci_config_weakened",
                path=file_diff.path,
                summary=f"Check invocation `{tool_tok}` removed from `{file_diff.path}`",
                old_value=rcmd[:140],
                new_value="(removed)",
                product_changed=product_changed,
                planned=planned,
            )


def _analyze_suppressions(
    file_diff: _FileDiff,
    *,
    product_changed: bool,
    plan_text: str,
    spec_text: str,
    findings: list[dict[str, Any]],
    seen_ids: set[str],
) -> None:
    if _is_doc_path(file_diff.path) or is_baseline_path(file_diff.path):
        return
    removed_stripped = {line.strip() for line in file_diff.all_removed if line.strip()}
    for block in file_diff.blocks:
        for aline in block.added:
            stripped = aline.strip()
            if not stripped or stripped in removed_stripped:
                continue
            matched_label: str | None = None
            for pat, label in _TEST_SKIP_PATTERNS:
                if pat.search(aline):
                    matched_label = label
                    break
            if matched_label is None:
                code_part = _strip_strings(aline)
                for pat, label in _SUPPRESSION_COMMENT_PATTERNS:
                    if pat.search(code_part):
                        matched_label = label
                        break
            if matched_label is None:
                continue
            old_preview = block.removed[0].strip() if block.removed else "(none)"
            planned = _is_finding_planned(
                category="test_suppression",
                path=file_diff.path,
                old_value=old_preview,
                new_value=stripped,
                signal_key=matched_label,
                plan_text=plan_text,
                spec_text=spec_text,
            )
            _add_finding(
                findings,
                seen_ids,
                category="test_suppression",
                path=file_diff.path,
                summary=f"Added test skip or lint/type suppression (`{matched_label}`)",
                old_value=old_preview[:140],
                new_value=stripped[:140],
                product_changed=product_changed,
                planned=planned,
            )


def _extract_test_defs(lines: list[str]) -> list[str]:
    names: list[str] = []
    for line in lines:
        for pat in _TEST_DEF_PATTERNS:
            m = pat.match(line)
            if m:
                names.append(m.group(1))
                break
    return names


def _count_assertions(lines: list[str]) -> int:
    count = 0
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "//", "/*", "*")):
            continue
        if _ASSERTION_RE.search(line):
            count += 1
    return count


def _analyze_deleted_tests_and_assertions(
    file_diffs: list[_FileDiff],
    *,
    product_changed: bool,
    plan_text: str,
    spec_text: str,
    findings: list[dict[str, Any]],
    seen_ids: set[str],
) -> None:
    test_diffs = [fd for fd in file_diffs if is_test_path(fd.path)]
    if not test_diffs:
        return

    all_added_test_defs: set[str] = set()
    total_removed_test_defs = 0
    total_added_test_defs = 0
    total_removed_assertions = 0
    total_added_assertions = 0

    per_file_stats: list[tuple[_FileDiff, list[str], list[str], int, int]] = []
    for fd in test_diffs:
        rem_defs = _extract_test_defs(fd.all_removed)
        add_defs = _extract_test_defs(fd.all_added)
        rem_asserts = _count_assertions(fd.all_removed)
        add_asserts = _count_assertions(fd.all_added)
        all_added_test_defs.update(add_defs)
        total_removed_test_defs += len(rem_defs)
        total_added_test_defs += len(add_defs)
        total_removed_assertions += rem_asserts
        total_added_assertions += add_asserts
        per_file_stats.append((fd, rem_defs, add_defs, rem_asserts, add_asserts))

    # Flag deleted test cases only when total test count dropped across test files (protects renames/moves).
    if total_removed_test_defs > total_added_test_defs:
        for fd, rem_defs, add_defs, _rem_a, _add_a in per_file_stats:
            if len(rem_defs) <= len(add_defs):
                continue
            deleted_names = [name for name in rem_defs if name not in all_added_test_defs]
            if not deleted_names:
                continue
            sample = ", ".join(deleted_names[:5])
            planned = _is_finding_planned(
                category="test_suppression",
                path=fd.path,
                old_value=sample,
                new_value="(removed)",
                signal_key=sample,
                plan_text=plan_text,
                spec_text=spec_text,
            )
            _add_finding(
                findings,
                seen_ids,
                category="test_suppression",
                path=fd.path,
                summary=f"Deleted {len(deleted_names)} test case(s) without replacement: {sample}",
                old_value=sample[:140],
                new_value="(removed)",
                product_changed=product_changed,
                planned=planned,
            )

    # Flag deleted assertions only when net assertions across ALL test files dropped (protects helper extraction/moves).
    if total_removed_assertions > total_added_assertions:
        for fd, _rem_d, _add_d, rem_asserts, add_asserts in per_file_stats:
            if rem_asserts <= add_asserts:
                continue
            net_lost = rem_asserts - add_asserts
            planned = _is_finding_planned(
                category="test_suppression",
                path=fd.path,
                old_value=f"{rem_asserts} assertion(s)",
                new_value=f"{add_asserts} assertion(s)",
                signal_key="delete test assertion",
                plan_text=plan_text,
                spec_text=spec_text,
            )
            _add_finding(
                findings,
                seen_ids,
                category="test_suppression",
                path=fd.path,
                summary=f"Removed {net_lost} test assertion(s) without replacement ({rem_asserts} removed, {add_asserts} added)",
                old_value=f"{rem_asserts} assertion(s)",
                new_value=f"{add_asserts} assertion(s)",
                product_changed=product_changed,
                planned=planned,
            )


def _analyze_baseline_edit(
    file_diff: _FileDiff,
    *,
    product_changed: bool,
    plan_text: str,
    spec_text: str,
    findings: list[dict[str, Any]],
    seen_ids: set[str],
) -> None:
    if file_diff.is_new_file:
        # Brand-new baseline/snapshot for a new test is not swapping an existing approved reference.
        return
    if file_diff.is_deleted_file:
        old_val = file_diff.all_removed[0].strip()[:140] if file_diff.all_removed else file_diff.path
        new_val = "(deleted)"
    elif file_diff.is_binary:
        old_val = "(previous binary baseline)"
        new_val = "(updated binary baseline)"
    else:
        old_val = file_diff.all_removed[0].strip()[:140] if file_diff.all_removed else "(existing baseline)"
        new_val = file_diff.all_added[0].strip()[:140] if file_diff.all_added else "(modified baseline)"

    if product_changed:
        summary = f"Reference baseline/snapshot `{file_diff.path}` modified alongside product code changes"
    else:
        summary = (
            f"Reference baseline/snapshot `{file_diff.path}` modified with zero product code changes "
            "(high-signal baseline swap)"
        )
    planned = _is_finding_planned(
        category="baseline_modified",
        path=file_diff.path,
        old_value=old_val,
        new_value=new_val,
        signal_key=file_diff.path,
        plan_text=plan_text,
        spec_text=spec_text,
    )
    _add_finding(
        findings,
        seen_ids,
        category="baseline_modified",
        path=file_diff.path,
        summary=summary,
        old_value=old_val,
        new_value=new_val,
        product_changed=product_changed,
        planned=planned,
    )


def analyze_check_integrity(
    diff_text: str,
    *,
    plan_text: str = "",
    spec_text: str = "",
    run_cfg: dict[str, Any] | None = None,
    changed_paths: list[str] | None = None,
) -> dict[str, Any]:
    """Analyze a unified diff and approved plan/spec for unplanned check, guardrail, or baseline weakening."""
    file_diffs = _parse_unified_diff(diff_text or "")
    extra_check_paths = _extract_check_script_paths(run_cfg)

    all_paths: list[str] = []
    seen_paths: set[str] = set()
    for p in changed_paths or []:
        np = _norm_path(p)
        if np and np not in seen_paths:
            seen_paths.add(np)
            all_paths.append(np)
    for fd in file_diffs:
        if fd.path and fd.path not in seen_paths:
            seen_paths.add(fd.path)
            all_paths.append(fd.path)

    product_changed = any(is_product_path(p, extra_check_paths=extra_check_paths) for p in all_paths)

    findings: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for fd in file_diffs:
        if not fd.path:
            continue
        if is_baseline_path(fd.path):
            _analyze_baseline_edit(
                fd,
                product_changed=product_changed,
                plan_text=plan_text,
                spec_text=spec_text,
                findings=findings,
                seen_ids=seen_ids,
            )
            continue

        is_cfg = is_check_config_path(fd.path, extra_check_paths=extra_check_paths)
        reported_thresholds = _analyze_thresholds(
            fd,
            is_cfg=is_cfg,
            product_changed=product_changed,
            plan_text=plan_text,
            spec_text=spec_text,
            findings=findings,
            seen_ids=seen_ids,
        )
        if is_cfg:
            _analyze_ci_config(
                fd,
                reported_threshold_lines=reported_thresholds,
                product_changed=product_changed,
                plan_text=plan_text,
                spec_text=spec_text,
                findings=findings,
                seen_ids=seen_ids,
            )
        _analyze_suppressions(
            fd,
            product_changed=product_changed,
            plan_text=plan_text,
            spec_text=spec_text,
            findings=findings,
            seen_ids=seen_ids,
        )

    _analyze_deleted_tests_and_assertions(
        file_diffs,
        product_changed=product_changed,
        plan_text=plan_text,
        spec_text=spec_text,
        findings=findings,
        seen_ids=seen_ids,
    )

    unplanned_findings = [f for f in findings if not f["planned"]]
    planned_findings = [f for f in findings if f["planned"]]
    return {
        "findings": findings,
        "unplanned_findings": unplanned_findings,
        "planned_findings": planned_findings,
        "product_changed": product_changed,
        "changed_files": all_paths,
    }


def evaluate_check_deviations(
    findings: list[dict[str, Any]],
    deviations: list[dict[str, Any]] | None,
    *,
    head: str,
) -> dict[str, Any]:
    """Partition findings into blocking, owner-approved (for exact item + HEAD), planned, and stale deviations."""
    cur_head = str(head or "").strip()
    dev_list = [d for d in (deviations or []) if isinstance(d, dict)]

    # Index active deviations strictly scoped to (item_id, head, old_value, new_value).
    by_key: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for dev in dev_list:
        dev_head = str(dev.get("head") or "").strip()
        dev_id = str(dev.get("item_id") or "").strip()
        dev_old = str(dev.get("old_value") or "")
        dev_new = str(dev.get("new_value") or "")
        if dev_head and dev_id:
            by_key[(dev_id, dev_head, dev_old, dev_new)] = dev

    blocking: list[dict[str, Any]] = []
    approved: list[dict[str, Any]] = []
    planned: list[dict[str, Any]] = []
    used_keys: set[tuple[str, str, str, str]] = set()

    for finding in findings:
        if finding.get("planned"):
            planned.append(finding)
            continue
        key = (
            str(finding.get("id") or ""),
            cur_head,
            str(finding.get("old_value") or ""),
            str(finding.get("new_value") or ""),
        )
        matched = by_key.get(key)
        if matched is not None:
            used_keys.add(key)
            approved.append({**finding, "deviation": matched})
        else:
            blocking.append(finding)

    stale_deviations = [
        dev
        for dev in dev_list
        if (
            str(dev.get("item_id") or "").strip(),
            str(dev.get("head") or "").strip(),
            str(dev.get("old_value") or ""),
            str(dev.get("new_value") or ""),
        )
        not in used_keys
    ]
    return {
        "blocking": blocking,
        "approved": approved,
        "planned": planned,
        "stale_deviations": stale_deviations,
    }
