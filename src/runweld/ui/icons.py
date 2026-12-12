"""Safe multi-ecosystem auto-discovery of project favicons and app icons from local repositories."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re

MAX_ICON_BYTES = 2 * 1024 * 1024
MAX_CONFIG_BYTES = 128 * 1024
MAX_WALK_DIRS = 600

ICON_CONTENT_TYPES: dict[str, str] = {
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".webp": "image/webp",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}

BROWSER_EXTS: tuple[str, ...] = (".svg", ".png", ".webp", ".ico", ".jpg", ".jpeg")

HTML_ENTRY_CANDIDATES: tuple[str, ...] = (
    "index.html",
    "public/index.html",
    "src/index.html",
    "src/renderer/index.html",
    "renderer/index.html",
    "app/index.html",
    "web/index.html",
    "client/index.html",
    "frontend/index.html",
)

MANIFEST_CANDIDATES: tuple[str, ...] = (
    "public/manifest.json",
    "public/site.webmanifest",
    "static/manifest.json",
    "manifest.json",
    "src/renderer/public/manifest.json",
)

DIRECT_CANDIDATES: tuple[str, ...] = (
    # Electron / Desktop app icons
    "build/icon.svg",
    "build/icon.png",
    "build/icon.webp",
    "build/icons/512x512.png",
    "build/icons/256x256.png",
    "build/icons/128x128.png",
    "buildResources/icon.svg",
    "buildResources/icon.png",
    "resources/icon.svg",
    "resources/icon.png",
    "resources/icon.webp",
    "resources/icons/icon.png",
    "electron/icon.svg",
    "electron/icon.png",
    "icons/icon.svg",
    "icons/icon.png",
    # Tauri
    "src-tauri/icons/128x128@2x.png",
    "src-tauri/icons/128x128.png",
    "src-tauri/icons/icon.png",
    # Web / Frontend (root + Electron renderer)
    "public/favicon.svg",
    "public/favicon.png",
    "public/apple-touch-icon.png",
    "public/icon.svg",
    "public/icon.png",
    "public/logo.svg",
    "public/logo.png",
    "public/favicon.ico",
    "src/renderer/public/favicon.svg",
    "src/renderer/public/favicon.png",
    "src/renderer/public/icon.svg",
    "src/renderer/public/icon.png",
    "src/renderer/public/favicon.ico",
    "renderer/public/favicon.svg",
    "renderer/public/favicon.png",
    "renderer/public/favicon.ico",
    "static/favicon.svg",
    "static/favicon.png",
    "static/favicon.ico",
    "app/icon.svg",
    "app/icon.png",
    "app/favicon.ico",
    "src/app/icon.svg",
    "src/app/icon.png",
    "src/app/favicon.ico",
    "src/assets/icon.svg",
    "src/assets/icon.png",
    "src/assets/logo.svg",
    "src/assets/logo.png",
    "src/assets/favicon.svg",
    "assets/icon.svg",
    "assets/icon.png",
    "assets/app-icon.svg",
    "assets/app-icon.png",
    "assets/images/icon.png",
    "assets/images/favicon.png",
    "assets/favicon.svg",
    "assets/logo.svg",
    "assets/logo.png",
    "favicon.svg",
    "favicon.png",
    "favicon.ico",
    "icon.svg",
    "icon.png",
    "logo.svg",
    "logo.png",
    ".ai-workflow/runweld-rivet-swift.svg",
)

# Note: intentionally do NOT skip `build` or `resources` — Electron apps store app icons there!
SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "node_modules",
        "dist",
        "out",
        "release",
        "coverage",
        ".build",
        "DerivedData",
        ".venv",
        "venv",
        "__pycache__",
        "Pods",
        "target",
        ".next",
        ".nuxt",
        ".svelte-kit",
        ".turbo",
        ".cache",
        ".runweld",
        ".gradle",
        "vendor",
    }
)

LINK_TAG_RE = re.compile(r"<link\b[^>]*>", re.IGNORECASE)
ATTR_RE = re.compile(r'([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s"\'=<>`]+))')
YAML_ICON_RE = re.compile(r'^\s*icon\s*:\s*["\']?([^"\'#\n]+)["\']?', re.MULTILINE)

PREFERRED_STEMS: frozenset[str] = frozenset(
    {
        "icon",
        "app-icon",
        "app_icon",
        "appicon",
        "favicon",
        "apple-touch-icon",
        "ic_launcher",
        "ic_launcher_round",
        "logo",
        "brand",
        "mark",
    }
)

PENALTY_TOKENS: tuple[str, ...] = (
    "test",
    "fixture",
    "mock",
    "spec",
    "docs",
    "storybook",
    "screenshot",
    "banner",
    "og-",
    "social",
    "tray",
    "menubar",
    "template",
    "splash",
    "adaptive",
    "foreground",
    "background",
    "monochrome",
)


@dataclass(frozen=True)
class ProjectIcon:
    rel_path: str
    content_type: str
    data: bytes
    digest: str


def _normalize_rel(raw: str) -> tuple[str, ...] | None:
    """Normalize a relative POSIX path inside checkout; reject escapes and absolute paths."""
    cleaned = raw.strip().split("?", 1)[0].split("#", 1)[0]
    if not cleaned or cleaned.startswith(("http://", "https://", "data:", "//")):
        return None
    cleaned = cleaned.lstrip("./")
    if not cleaned:
        return None
    parts = PurePosixPath(cleaned).parts
    if not parts or any(part in ("", ".", "..", "/") for part in parts):
        return None
    return parts


def _safe_read_regular(root: Path, rel_parts: tuple[str, ...], *, max_bytes: int = MAX_ICON_BYTES) -> bytes | None:
    """Read a regular file under `root` without following symlinks or exceeding `max_bytes`."""
    if not rel_parts or any(part in ("", ".", "..") for part in rel_parts):
        return None
    cur = root
    for part in rel_parts[:-1]:
        cur = cur / part
        if cur.is_symlink() or not cur.is_dir():
            return None
    target = cur / rel_parts[-1]
    if target.is_symlink() or not target.is_file():
        return None
    try:
        st = target.lstat()
        if st.st_size <= 0 or st.st_size > max_bytes:
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(target, flags)
        try:
            chunks: list[bytes] = []
            remaining = max_bytes + 1
            while remaining > 0:
                chunk = os.read(fd, min(65536, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            data = b"".join(chunks)
            if not data or len(data) > max_bytes:
                return None
            return data
        finally:
            os.close(fd)
    except OSError:
        return None


def _try_icon(root: Path, rel_path: str) -> ProjectIcon | None:
    parts = _normalize_rel(rel_path)
    if not parts:
        return None
    ext = Path(parts[-1]).suffix.lower()
    ctype = ICON_CONTENT_TYPES.get(ext)
    if not ctype:
        return None
    data = _safe_read_regular(root, parts)
    if data is None:
        return None
    norm_rel = "/".join(parts)
    digest = hashlib.sha256(data).hexdigest()[:12]
    return ProjectIcon(rel_path=norm_rel, content_type=ctype, data=data, digest=digest)


def _try_icon_with_siblings(root: Path, raw_ref: str, *, base_dir: str = "") -> ProjectIcon | None:
    """Resolve an icon reference (even if `.icns`/`.ico`/extensionless) to a browser-renderable icon."""
    ref = raw_ref.strip().split("?", 1)[0].split("#", 1)[0]
    if not ref or ref.startswith(("http://", "https://", "data:", "//")):
        return None

    candidate_paths: list[str] = []
    if ref.startswith("/"):
        stripped = ref.lstrip("/")
        if base_dir:
            candidate_paths.append(f"{base_dir}/public/{stripped}")
            candidate_paths.append(f"{base_dir}/{stripped}")
        candidate_paths.append(f"public/{stripped}")
        candidate_paths.append(f"static/{stripped}")
        candidate_paths.append(stripped)
    else:
        rel = f"{base_dir}/{ref}" if base_dir else ref
        candidate_paths.append(rel)
        if base_dir:
            candidate_paths.append(f"{base_dir}/public/{ref}")
        candidate_paths.append(f"public/{ref}")

    for cand in candidate_paths:
        parts = _normalize_rel(cand)
        if not parts:
            continue
        p_str = "/".join(parts)
        ext = Path(parts[-1]).suffix.lower()
        # Direct hit if browser-renderable
        if ext in ICON_CONTENT_TYPES:
            found = _try_icon(root, p_str)
            if found is not None:
                return found
        # If Electron/desktop config points to `.icns` or extensionless path, try browser-friendly siblings
        if ext in ("", ".icns", ".ico"):
            stem_path = p_str[: -len(ext)] if ext else p_str
            for alt_ext in (".svg", ".png", ".webp", ".ico"):
                found = _try_icon(root, stem_path + alt_ext)
                if found is not None:
                    return found
    return None


def _discover_from_configs(root: Path) -> ProjectIcon | None:
    """Inspect HTML entrypoints, Electron/Expo/Tauri configs, and web manifests for declared icons."""
    # 1. HTML entrypoints (<link rel="icon" href="...">)
    for html_rel in HTML_ENTRY_CANDIDATES:
        parts = _normalize_rel(html_rel)
        if not parts:
            continue
        raw = _safe_read_regular(root, parts, max_bytes=MAX_CONFIG_BYTES)
        if not raw:
            continue
        text = raw.decode("utf-8", errors="ignore")
        base_dir = "/".join(parts[:-1])
        hrefs: list[tuple[int, str]] = []
        for tag_m in LINK_TAG_RE.finditer(text):
            attrs = {m.group(1).lower(): (m.group(2) or m.group(3) or m.group(4) or "") for m in ATTR_RE.finditer(tag_m.group(0))}
            rel = attrs.get("rel", "").lower()
            href = attrs.get("href", "").strip()
            if not href or "icon" not in rel:
                continue
            prio = 0 if href.lower().endswith(".svg") else (1 if "apple-touch-icon" in rel else 2)
            hrefs.append((prio, href))
        hrefs.sort(key=lambda item: item[0])
        for _prio, href in hrefs:
            found = _try_icon_with_siblings(root, href, base_dir=base_dir)
            if found is not None:
                return found

    # 2. package.json (electron-builder / electron-forge)
    pkg_raw = _safe_read_regular(root, ("package.json",), max_bytes=MAX_CONFIG_BYTES)
    if pkg_raw:
        try:
            pkg = json.loads(pkg_raw.decode("utf-8", errors="ignore"))
        except ValueError:
            pkg = {}
        if isinstance(pkg, dict):
            build_cfg = pkg.get("build") if isinstance(pkg.get("build"), dict) else {}
            forge_cfg = ((pkg.get("config") or {}).get("forge") or {}) if isinstance(pkg.get("config"), dict) else {}
            packager_cfg = forge_cfg.get("packagerConfig") if isinstance(forge_cfg, dict) else {}
            build_dirs = build_cfg.get("directories") if isinstance(build_cfg.get("directories"), dict) else {}
            build_res = str(build_dirs.get("buildResources") or "build").strip()

            refs: list[str] = []
            for section in (build_cfg, build_cfg.get("mac"), build_cfg.get("linux"), build_cfg.get("win"), packager_cfg):
                if isinstance(section, dict) and isinstance(section.get("icon"), str):
                    refs.append(section["icon"])
            for ref in refs:
                found = _try_icon_with_siblings(root, ref) or _try_icon_with_siblings(root, ref, base_dir=build_res)
                if found is not None:
                    return found
            if build_res and build_res != "build":
                for ext in (".svg", ".png", ".webp", ".ico"):
                    found = _try_icon(root, f"{build_res}/icon{ext}")
                    if found is not None:
                        return found

    # 3. electron-builder.json / .yml / .yaml
    for eb_name in ("electron-builder.json", "electron-builder.yml", "electron-builder.yaml"):
        eb_raw = _safe_read_regular(root, (eb_name,), max_bytes=MAX_CONFIG_BYTES)
        if not eb_raw:
            continue
        text = eb_raw.decode("utf-8", errors="ignore")
        if eb_name.endswith(".json"):
            try:
                eb = json.loads(text)
            except ValueError:
                eb = {}
            if isinstance(eb, dict):
                for section in (eb, eb.get("mac"), eb.get("linux"), eb.get("win")):
                    if isinstance(section, dict) and isinstance(section.get("icon"), str):
                        found = _try_icon_with_siblings(root, section["icon"])
                        if found is not None:
                            return found
        else:
            for m in YAML_ICON_RE.finditer(text):
                found = _try_icon_with_siblings(root, m.group(1))
                if found is not None:
                    return found

    # 4. Expo / React Native (app.json)
    app_json_raw = _safe_read_regular(root, ("app.json",), max_bytes=MAX_CONFIG_BYTES)
    if app_json_raw:
        try:
            app_cfg = json.loads(app_json_raw.decode("utf-8", errors="ignore"))
        except ValueError:
            app_cfg = {}
        if isinstance(app_cfg, dict):
            expo = app_cfg.get("expo") if isinstance(app_cfg.get("expo"), dict) else {}
            for ref in (expo.get("icon"), app_cfg.get("icon")):
                if isinstance(ref, str):
                    found = _try_icon_with_siblings(root, ref)
                    if found is not None:
                        return found

    # 5. Tauri (src-tauri/tauri.conf.json)
    tauri_raw = _safe_read_regular(root, ("src-tauri", "tauri.conf.json"), max_bytes=MAX_CONFIG_BYTES)
    if tauri_raw:
        try:
            tcfg = json.loads(tauri_raw.decode("utf-8", errors="ignore"))
        except ValueError:
            tcfg = {}
        if isinstance(tcfg, dict):
            bundle = tcfg.get("bundle") or (tcfg.get("tauri") or {}).get("bundle") or {}
            icons = bundle.get("icon") if isinstance(bundle, dict) else []
            if isinstance(icons, list):
                for ref in icons:
                    if isinstance(ref, str):
                        found = _try_icon_with_siblings(root, ref, base_dir="src-tauri")
                        if found is not None:
                            return found

    # 6. Web manifests
    for man_rel in MANIFEST_CANDIDATES:
        parts = _normalize_rel(man_rel)
        if not parts:
            continue
        raw = _safe_read_regular(root, parts, max_bytes=MAX_CONFIG_BYTES)
        if not raw:
            continue
        try:
            manifest = json.loads(raw.decode("utf-8", errors="ignore"))
        except ValueError:
            continue
        icons = manifest.get("icons") if isinstance(manifest, dict) else None
        if not isinstance(icons, list):
            continue
        base_dir = "/".join(parts[:-1])
        for entry in icons:
            if isinstance(entry, dict) and isinstance(entry.get("src"), str):
                found = _try_icon_with_siblings(root, entry["src"], base_dir=base_dir)
                if found is not None:
                    return found

    return None


def _score_walk_candidate(rel_parts: tuple[str, ...], size: int, repo_slug: str) -> int | None:
    """Return a positive priority score for a discovered image file, or None if not an app icon."""
    name = rel_parts[-1]
    ext = Path(name).suffix.lower()
    if ext not in ICON_CONTENT_TYPES:
        return None
    stem = Path(name).stem.lower()
    lower_path = "/".join(p.lower() for p in rel_parts)
    parent = rel_parts[-2].lower() if len(rel_parts) >= 2 else ""

    is_ios_appicon = "appicon.appiconset" in lower_path
    is_android_launcher = "ic_launcher" in stem and ("mipmap" in lower_path or "drawable" in lower_path)
    is_sized_icon_in_icons_dir = parent in ("icons", "icon", "build", "resources") and bool(
        re.fullmatch(r"(?:icon[_-]?)?(?:128|192|256|512|1024)(?:x\d+)?(?:@2x)?", stem)
    )
    matches_stem = (
        stem in PREFERRED_STEMS
        or stem == repo_slug
        or any(stem.startswith(p) for p in ("favicon", "app-icon", "app_icon", "appicon", "apple-touch-icon"))
    )

    if not (is_ios_appicon or is_android_launcher or is_sized_icon_in_icons_dir or matches_stem):
        return None

    score = 100
    if is_ios_appicon:
        score += 75
    elif is_android_launcher:
        score += 65
        if "xxxhdpi" in lower_path:
            score += 15
        elif "xxhdpi" in lower_path:
            score += 10
    elif stem in ("icon", "app-icon", "app_icon", "appicon", "favicon", "apple-touch-icon"):
        score += 70
    elif stem.startswith("favicon") or stem.startswith("apple-touch-icon"):
        score += 60
    elif is_sized_icon_in_icons_dir:
        score += 55
    elif stem == repo_slug:
        score += 45
    elif stem in ("logo", "brand", "mark"):
        score += 35

    # Format preference: crisp vector/PNG over .ico/.jpg
    if ext == ".svg":
        score += 24
    elif ext == ".png":
        score += 20
    elif ext == ".webp":
        score += 16
    elif ext == ".ico":
        score += 8

    # Canonical asset folder bonus
    if any(seg in ("public", "build", "resources", "assets", "static", "icons", "buildresources") for seg in lower_path.split("/")[:-1]):
        score += 18

    # Prefer reasonable icon sizes (avoid tiny 1px placeholders or huge banners)
    if 512 <= size <= 512 * 1024:
        score += 12
    elif size > 512 * 1024:
        score += 4

    # Prefer shallower paths
    score -= len(rel_parts) * 4

    # Penalize non-app-icon contexts (tests, screenshots, tray icons, docs)
    for tok in PENALTY_TOKENS:
        if tok in lower_path:
            score -= 50

    return score if score > 20 else None


def _walk_discover_icon(root: Path, *, max_depth: int = 7) -> ProjectIcon | None:
    """Bounded, symlink-safe filesystem scan across iOS, Android, Electron, and monorepo sub-apps."""
    repo_slug = root.name.lower()
    best: tuple[int, tuple[str, ...]] | None = None
    visited_dirs = 0

    def _walk(directory: Path, rel_prefix: tuple[str, ...], depth: int) -> None:
        nonlocal best, visited_dirs
        if depth > max_depth or visited_dirs >= MAX_WALK_DIRS:
            return
        visited_dirs += 1
        try:
            entries = sorted(directory.iterdir(), key=lambda p: p.name)
        except OSError:
            return
        subdirs: list[tuple[Path, tuple[str, ...]]] = []
        for entry in entries:
            if entry.is_symlink():
                continue
            name = entry.name
            if entry.is_dir():
                if name in SKIP_DIRS or (name.startswith(".") and name not in (".ai-workflow",)):
                    continue
                subdirs.append((entry, (*rel_prefix, name)))
            elif entry.is_file():
                ext = entry.suffix.lower()
                if ext not in ICON_CONTENT_TYPES:
                    continue
                try:
                    size = entry.lstat().st_size
                except OSError:
                    continue
                if size <= 0 or size > MAX_ICON_BYTES:
                    continue
                rel_parts = (*rel_prefix, name)
                score = _score_walk_candidate(rel_parts, size, repo_slug)
                if score is not None and (best is None or score > best[0]):
                    best = (score, rel_parts)
        for sub, sub_prefix in subdirs:
            _walk(sub, sub_prefix, depth + 1)

    _walk(root, (), 0)
    if best is None:
        return None
    rel_parts = best[1]
    data = _safe_read_regular(root, rel_parts)
    if data is None:
        return None
    ext = Path(rel_parts[-1]).suffix.lower()
    ctype = ICON_CONTENT_TYPES[ext]
    digest = hashlib.sha256(data).hexdigest()[:12]
    return ProjectIcon(rel_path="/".join(rel_parts), content_type=ctype, data=data, digest=digest)


def discover_project_icon(checkout: Path) -> ProjectIcon | None:
    """Discover and read a project's favicon or app icon safely from `checkout`."""
    if not checkout or not checkout.is_dir():
        return None

    # Tier 1: explicit declarations in index.html, package.json, electron-builder, app.json, tauri.conf.json, manifest
    from_cfg = _discover_from_configs(checkout)
    if from_cfg is not None:
        return from_cfg

    # Tier 2: fast direct standard paths across Electron, Tauri, Web, and desktop apps
    for rel in DIRECT_CANDIDATES:
        found = _try_icon(checkout, rel)
        if found is not None:
            return found

    # Tier 3: bounded scored scan (iOS AppIcon, Android mipmap, monorepo apps, custom icon folders)
    return _walk_discover_icon(checkout)
