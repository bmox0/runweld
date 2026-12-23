import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from runweld.ui.api import api_get_tools
from runweld.ui.icons import discover_project_icon
from runweld.ui.snapshot import build_global_snapshot
from cli_helpers import make_repo, run_cli


class UiIconsHealthTests(unittest.TestCase):
    def test_icons_discovery_and_health(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sdir = tmp / "state"
            with patch.dict(os.environ, {
                "RUNWELD_STATE_DIR": str(sdir),
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CONFIG_SYSTEM": "/dev/null",
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            }):
                # 1. Web favicon auto-discovery
                web_repo = make_repo(tmp, "web-app")
                (web_repo / "public").mkdir(parents=True, exist_ok=True)
                (web_repo / "public" / "favicon.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"></svg>', encoding="utf-8")
                ic_web = discover_project_icon(web_repo)
                assert ic_web is not None
                assert ic_web.rel_path == "public/favicon.svg"
                assert ic_web.content_type == "image/svg+xml"

                # 2. iOS AppIcon.appiconset auto-discovery
                ios_repo = make_repo(tmp, "ios-app")
                appicon = ios_repo / "Sources" / "Assets.xcassets" / "AppIcon.appiconset"
                appicon.mkdir(parents=True, exist_ok=True)
                (appicon / "Icon-120.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 128)
                ic_ios = discover_project_icon(ios_repo)
                assert ic_ios is not None
                assert ic_ios.rel_path.endswith("AppIcon.appiconset/Icon-120.png")
                assert ic_ios.content_type == "image/png"

                # 3. Electron build/icon.png (including > 300KB hi-res PNG!)
                elec_repo = make_repo(tmp, "electron-app")
                (elec_repo / "build").mkdir(parents=True, exist_ok=True)
                (elec_repo / "build" / "icon.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"e" * (350 * 1024))
                ic_elec = discover_project_icon(elec_repo)
                assert ic_elec is not None and ic_elec.rel_path == "build/icon.png" and ic_elec.content_type == "image/png"

                # 3b. Electron package.json build.icon pointing to .icns resolves sibling .png
                elec_cfg_repo = make_repo(tmp, "electron-icns")
                (elec_cfg_repo / "resources").mkdir(parents=True, exist_ok=True)
                (elec_cfg_repo / "resources" / "daily.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"d" * 200)
                (elec_cfg_repo / "package.json").write_text('{"build":{"icon":"resources/daily.icns"}}', encoding="utf-8")
                ic_cfg = discover_project_icon(elec_cfg_repo)
                assert ic_cfg is not None and ic_cfg.rel_path == "resources/daily.png"

                # 3c. Electron-Vite src/renderer/index.html <link rel="icon" href="/brand.svg">
                vite_elec_repo = make_repo(tmp, "electron-vite")
                (vite_elec_repo / "src" / "renderer" / "public").mkdir(parents=True, exist_ok=True)
                (vite_elec_repo / "src" / "renderer" / "index.html").write_text(
                    '<html><head><link rel="icon" href="/brand.svg"></head></html>', encoding="utf-8"
                )
                (vite_elec_repo / "src" / "renderer" / "public" / "brand.svg").write_text("<svg/>", encoding="utf-8")
                ic_ve = discover_project_icon(vite_elec_repo)
                assert ic_ve is not None and ic_ve.rel_path == "src/renderer/public/brand.svg"

                # 3d. Expo app.json + Android mipmap + Monorepo sub-app
                expo_repo = make_repo(tmp, "expo-app")
                (expo_repo / "assets").mkdir(parents=True, exist_ok=True)
                (expo_repo / "assets" / "custom-mark.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 200)
                (expo_repo / "app.json").write_text('{"expo":{"icon":"./assets/custom-mark.png"}}', encoding="utf-8")
                ic_expo = discover_project_icon(expo_repo)
                assert ic_expo is not None and ic_expo.rel_path == "assets/custom-mark.png"

                android_repo = make_repo(tmp, "android-app")
                mip = android_repo / "android" / "app" / "src" / "main" / "res" / "mipmap-xxxhdpi"
                mip.mkdir(parents=True, exist_ok=True)
                (mip / "ic_launcher.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"a" * 600)
                ic_and = discover_project_icon(android_repo)
                assert ic_and is not None and ic_and.rel_path.endswith("mipmap-xxxhdpi/ic_launcher.png")

                mono_repo = make_repo(tmp, "mono-app")
                (mono_repo / "apps" / "desktop" / "public").mkdir(parents=True, exist_ok=True)
                (mono_repo / "apps" / "desktop" / "public" / "favicon.svg").write_text("<svg/>", encoding="utf-8")
                ic_mono = discover_project_icon(mono_repo)
                assert ic_mono is not None and ic_mono.rel_path == "apps/desktop/public/favicon.svg"

                # 4. Symlink escape rejection
                sym_repo = make_repo(tmp, "sym-app")
                secret = tmp / "secret.svg"
                secret.write_text("<svg>secret</svg>", encoding="utf-8")
                (sym_repo / "public").mkdir(parents=True, exist_ok=True)
                (sym_repo / "public" / "favicon.svg").symlink_to(secret)
                assert discover_project_icon(sym_repo) is None

                # 4. Iconless backend returns None (monogram fallback)
                be_repo = make_repo(tmp, "backend-api")
                assert discover_project_icon(be_repo) is None

                # 5. Snapshot includes icon_source, icon_url, and factory cleanup
                factory_dir = tmp / "factory"
                run_cli(["factory", "init", "personal", str(factory_dir)], cwd=tmp, state_dir=sdir, check=True)
                run_cli(
                    ["profile", "add", "fixture", "--factory", "personal",
                     "--primary", "gpt-5.4", "--primary-provider", "codex",
                     "--secondary", "gpt-5.4-mini", "--secondary-provider", "codex"],
                    cwd=tmp, state_dir=sdir, check=True,
                )
                for r in (web_repo, ios_repo, be_repo):
                    run_cli(["project", "onboard", "--factory", "personal", "--profile", "fixture"], cwd=r, state_dir=sdir, check=True)

                snap, etag = build_global_snapshot()
                assert etag and len(snap["factories"]) == 1
                assert "cleanup" in snap["factories"][0]
                by_slug = {p["slug"]: p for p in snap["projects"]}
                assert by_slug["web-app"]["icon_source"] == "public/favicon.svg"
                assert by_slug["web-app"]["icon_url"].startswith("/api/project/icon?project=personal%2Fweb-app&v=")
                assert by_slug["ios-app"]["icon_source"].endswith("AppIcon.appiconset/Icon-120.png")
                assert by_slug["backend-api"]["icon_source"] is None
                assert by_slug["backend-api"]["icon_url"] is None

                # 6. api_get_tools returns strictly read-only tools, runners, herdr, and health payload
                tools = api_get_tools()
                assert isinstance(tools["tools"], list) and tools["tools"]
                assert [r["name"] for r in tools["runners"]] == ["agy", "claude", "codex", "opencode"]
                assert isinstance(tools["herdr"], dict)
                assert "health" in tools
                assert tools["health"]["api"]["connected"] is True
                assert tools["health"]["api"]["read_only"] is True
                assert tools["health"]["git"]["available"] is True
                assert "herdr" in tools["health"]
                assert tools["health"]["checked_at"]


if __name__ == "__main__":
    unittest.main()
