#!/usr/bin/env python3
from __future__ import annotations

import importlib.util
import os
import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load_workshop(relative_path: str, module_name: str, executable: Path):
    registered = {}
    provider_stub = types.ModuleType("content_provider")

    def register_provider(name, resolver, **kwargs):
        registered[name] = resolver

    provider_stub.register_provider = register_provider
    game_data_stub = types.ModuleType("game_data_executor")
    game_data_stub._steamcmd = lambda: str(executable)
    spec = importlib.util.spec_from_file_location(module_name, ROOT / relative_path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    with patch.dict(sys.modules, {
        "content_provider": provider_stub,
        "game_data_executor": game_data_stub,
    }):
        spec.loader.exec_module(module)
    return module, registered


class SteamWorkshopCapabilityTest(unittest.TestCase):
    def _exercise(self, relative_path: str, module_name: str):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            executable = root / ("steamcmd.exe" if "windows" in relative_path else "steamcmd.sh")
            executable.write_text("stub", encoding="utf-8")
            module, registered = load_workshop(relative_path, module_name, executable)
            self.assertIn("steam-workshop", registered)
            self.assertIn("steam", registered)
            self.assertIs(registered["steam-workshop"], registered["steam"])

            game_data = root / "game-data"
            cache = executable.parent / "steamapps" / "workshop" / "content" / "221100" / "123456"
            cache.mkdir(parents=True)
            (cache / "payload.bin").write_bytes(b"workshop")

            completed = types.SimpleNamespace(returncode=0, stdout="Success")
            with patch.object(module.subprocess, "run", return_value=completed) as run:
                resolved = module.resolve_steam_workshop(
                    {"package_id": "221100:123456"}, root / "stage", game_data
                )
            self.assertEqual(resolved, cache.resolve())
            argv = run.call_args.args[0]
            self.assertEqual(argv[0], str(executable))
            self.assertIn("+workshop_download_item", argv)
            self.assertEqual(argv[argv.index("+workshop_download_item") + 1:argv.index("+workshop_download_item") + 3], ["221100", "123456"])
            self.assertNotIn("shell", run.call_args.kwargs)
            self.assertEqual(run.call_args.kwargs.get("stdin"), module.subprocess.DEVNULL)

            with self.assertRaises(ValueError):
                module.resolve_steam_workshop(
                    {"package_id": "221100;rm:123"}, root / "stage", game_data
                )

    def test_linux_workshop_capability(self):
        self._exercise(
            "agents/linux/runtime/content_provider_steam_workshop.py",
            "linux_content_provider_steam_workshop_test",
        )

    def test_windows_workshop_capability(self):
        self._exercise(
            "agents/windows/runtime/content_provider_steam_workshop.py",
            "windows_content_provider_steam_workshop_test",
        )

    def _assert_zero_exit_download_failure_is_rejected(self, relative_path: str, module_name: str):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            executable = root / ("steamcmd.exe" if "windows" in relative_path else "steamcmd.sh")
            executable.write_text("stub", encoding="utf-8")
            module, _registered = load_workshop(relative_path, module_name, executable)
            completed = types.SimpleNamespace(
                returncode=0,
                stdout=(
                    "Downloading item 1828439124 ...\n"
                    "ERROR! Download item 1828439124 failed (Failure)."
                ),
            )
            with patch.object(module.subprocess, "run", return_value=completed):
                with self.assertRaisesRegex(RuntimeError, "Steam Workshop download failed: Failure"):
                    module.resolve_steam_workshop(
                        {"package_id": "221100:1828439124"},
                        root / "stage",
                        root / "game-data",
                    )

    def test_linux_zero_exit_workshop_failure_is_rejected(self):
        self._assert_zero_exit_download_failure_is_rejected(
            "agents/linux/runtime/content_provider_steam_workshop.py",
            "linux_content_provider_steam_workshop_failure_test",
        )

    def test_windows_zero_exit_workshop_failure_is_rejected(self):
        self._assert_zero_exit_download_failure_is_rejected(
            "agents/windows/runtime/content_provider_steam_workshop.py",
            "windows_content_provider_steam_workshop_failure_test",
        )

    def test_linux_workshop_reuses_explicit_persistent_steam_home(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            executable = root / "steamcmd.sh"
            executable.write_text("stub", encoding="utf-8")
            module, _ = load_workshop(
                "agents/linux/runtime/content_provider_steam_workshop.py",
                "linux_content_provider_persistent_session_test",
                executable,
            )
            cache = executable.parent / "steamapps" / "workshop" / "content" / "221100" / "123456"
            cache.mkdir(parents=True)
            session_home = root / "persistent-home"
            session_home.mkdir()
            completed = types.SimpleNamespace(returncode=0, stdout="Success")
            with patch.dict(module.os.environ, {"CAPIVARA_STEAM_HOME": str(session_home), "DSM_STEAM_USER": "account"}, clear=False):
                with patch.object(module.subprocess, "run", return_value=completed) as run:
                    module.resolve_steam_workshop(
                        {"package_id": "221100:123456", "auth": "account"},
                        root / "stage",
                        root / "game-data",
                    )
            env = run.call_args.kwargs["env"]
            self.assertEqual(env["HOME"], str(session_home.resolve()))
            self.assertEqual(env["CAPIVARA_STEAM_HOME"], str(session_home.resolve()))
            argv = run.call_args.args[0]
            self.assertEqual(argv[argv.index("+login") + 1], "account")

    def test_capability_contract_is_command_free_and_game_neutral(self):
        for relative in (
            "agents/linux/runtime/content_provider_steam_workshop.py",
            "agents/windows/runtime/content_provider_steam_workshop.py",
        ):
            text = (ROOT / relative).read_text(encoding="utf-8").lower()
            self.assertNotIn("shell=true", text)
            self.assertNotIn("os.system", text)
            self.assertNotIn("eval(", text)
            for game in ("dayz", "project-zomboid", "minecraft", "ark", "rust", "valheim"):
                self.assertNotIn(game, text)



class LinuxWorkshopManifestDiscoveryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.state = self.root / "state"
        self.state.mkdir()
        spec = importlib.util.spec_from_file_location("workshop_update_linux", ROOT / "agents/linux/runtime/content_update_provider.py")
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.enterContext(patch.object(self.module.Path, "home", return_value=self.home))
        self.enterContext(patch.dict(os.environ, {"CAPIVARA_STEAM_HOME": ""}))

    def manifest(self, root, revision="1796814708"):
        path = root / "steamapps/workshop/appworkshop_221100.acf"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('"1828439124"\n{\n"timeupdated" "' + revision + '"\n}\n')
        path.chmod(0o600)
        return path

    def installed(self):
        return self.module.installed_workshop_revision(self.state, "221100:1828439124")

    def test_actual_linux_steam_home_preserves_metadata(self):
        file = self.manifest(self.home / "Steam")
        file.parent.chmod(0o710)
        def snapshot(path):
            s = path.stat()
            return (s.st_mode, s.st_uid, s.st_gid, s.st_ino, s.st_mtime_ns, s.st_ctime_ns, sorted((k, os.getxattr(path, k)) for k in os.listxattr(path)))
        before = [snapshot(p) for p in (file, file.parent)]
        self.assertEqual(self.installed(), "1796814708")
        self.assertEqual(before, [snapshot(p) for p in (file, file.parent)])

    def test_legacy_and_configured_home(self):
        legacy = self.manifest(self.state / "tools/steamcmd")
        self.assertEqual(self.installed(), "1796814708")
        legacy.unlink()
        other = self.root / "persistent"
        self.manifest(other / "Steam/steamcmd")
        with patch.dict(os.environ, {"CAPIVARA_STEAM_HOME": str(other)}):
            self.assertEqual(self.installed(), "1796814708")

    def test_absent_conflicting_and_duplicate_manifests(self):
        self.assertIsNone(self.installed())
        self.manifest(self.home / "Steam")
        self.manifest(self.state / "tools/steamcmd")
        self.assertEqual(self.installed(), "1796814708")
        self.manifest(self.state / "tools/steamcmd", "1796814709")
        self.assertIsNone(self.installed())

    def test_reject_file_and_directory_symlink(self):
        outside = self.manifest(self.root / "outside")
        target = self.home / "Steam/steamapps/workshop/appworkshop_221100.acf"
        target.parent.mkdir(parents=True)
        target.symlink_to(outside)
        self.assertIsNone(self.installed())
        target.unlink()
        target.parent.rmdir()
        target.parent.parent.rmdir()
        target.parent.parent.parent.rmdir()
        (self.home / "Steam").symlink_to(self.root / "outside", target_is_directory=True)
        self.assertIsNone(self.installed())

    def test_unreadable_manifest_remains_unknown(self):
        file = self.manifest(self.home / "Steam")
        file.chmod(0)
        try:
            if os.geteuid() == 0:
                self.skipTest("run as non-root to verify real permission denial")
            self.assertIsNone(self.installed())
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0)
        finally:
            file.chmod(0o600)

    def test_applied_revision_must_agree_with_cache(self):
        self.manifest(self.home / "Steam")
        state = {"provider": "steam-workshop", "content_type": "workshop", "package_id": "221100:1828439124", "installed_version": "1796814708"}
        with patch.object(self.module, "upstream_workshop_revision", return_value="1796814709"):
            result = self.module.detect_content_update(state, self.state)
            self.assertEqual(result["state"], "update_available")
            state["installed_version"] = "1796814707"
            result = self.module.detect_content_update(state, self.state)
            self.assertEqual(result["state"], "unknown")
            self.assertIsNone(result["installed_revision"])


if __name__ == "__main__":
    unittest.main()
