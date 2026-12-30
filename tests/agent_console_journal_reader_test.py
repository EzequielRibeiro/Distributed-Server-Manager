#!/usr/bin/env python3
from __future__ import annotations

import importlib.util
import json
import socket
import subprocess
import sys
import threading
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock, patch
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "agents" / "linux" / "privileged" / "console_journal_reader.py"
SPEC = importlib.util.spec_from_file_location("console_journal_reader", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
READER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(READER)


class AgentConsoleJournalReaderTest(unittest.TestCase):
    def test_storage_measurement_is_bounded_to_owned_instance(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            root = parent / "dayz-002"
            root.mkdir(mode=0o710)
            outside = parent / "outside"
            outside.write_bytes(b"outside")
            (root / "alias").symlink_to(outside)
            (parent / "linked").symlink_to(root)
            real_fstat = os.fstat

            def fstat(fd):
                info = real_fstat(fd)
                if info.st_ino == parent.stat().st_ino:
                    return SimpleNamespace(st_uid=0, st_mode=info.st_mode)
                return info

            with patch.object(READER, "INSTANCE_ROOT", parent), patch.object(
                READER.os, "fstat", side_effect=fstat,
            ), patch.object(
                READER.pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=root.stat().st_uid),
            ), patch.object(
                READER.grp, "getgrnam", return_value=SimpleNamespace(gr_gid=root.stat().st_gid),
            ):
                self.assertEqual(READER._instance_storage_bytes("dayz-002"), 0)
                (root / "world").write_bytes(b"abc")
                self.assertEqual(READER._instance_storage_bytes("dayz-002"), 3)
                self.assertIsNone(READER._instance_storage_bytes("linked"))
                self.assertIsNone(READER._instance_storage_bytes(".."))
                root.chmod(0o755)
                self.assertIsNone(READER._instance_storage_bytes("dayz-002"))

    def test_application_output_uses_systemd_unit(self) -> None:
        event = READER._event(
            {
                "_SYSTEMD_UNIT": "capivara-instance-cli-000001-dayz-001.service",
                "MESSAGE": "DayZ ready",
                "__CURSOR": "cursor-app",
            }
        )
        self.assertIsNotNone(event)
        self.assertEqual("cli-000001-dayz-001", event["instance_id"])
        self.assertEqual("DayZ ready", event["line"])

    def test_systemd_manager_stop_message_uses_unit_field(self) -> None:
        event = READER._event(
            {
                "_SYSTEMD_UNIT": "init.scope",
                "UNIT": "capivara-instance-cli-000001-dayz-001.service",
                "MESSAGE": "Stopping Capivara instance cli-000001-dayz-001...",
                "__CURSOR": "cursor-stop",
            }
        )
        self.assertIsNotNone(event)
        self.assertEqual("cli-000001-dayz-001", event["instance_id"])

    def test_systemd_manager_start_message_uses_object_unit_field(self) -> None:
        event = READER._event(
            {
                "_SYSTEMD_UNIT": "init.scope",
                "OBJECT_SYSTEMD_UNIT": "capivara-instance-cli-000001-dayz-001.service",
                "MESSAGE": "Started Capivara instance cli-000001-dayz-001.",
                "__CURSOR": "cursor-start",
            }
        )
        self.assertIsNotNone(event)
        self.assertEqual("cli-000001-dayz-001", event["instance_id"])

    def test_non_instance_unit_remains_denied(self) -> None:
        event = READER._event(
            {
                "_SYSTEMD_UNIT": "init.scope",
                "UNIT": "ssh.service",
                "MESSAGE": "Started OpenSSH server.",
            }
        )
        self.assertIsNone(event)

    def test_history_is_bounded_per_unit_and_does_not_cross_units(self):
        units = b"capivara-instance-idle.service loaded active running Idle\ncapivara-instance-busy.service loaded active running Busy\nssh.service loaded active running SSH\n"
        def row(instance, cursor):
            return json.dumps({"_SYSTEMD_UNIT": f"capivara-instance-{instance}.service", "__CURSOR": cursor, "MESSAGE": cursor}).encode()
        replies = [SimpleNamespace(stdout=units), SimpleNamespace(stdout=row("idle", "old") + b"\n" + row("busy", "wrong-unit")), SimpleNamespace(stdout=b"\n".join(row("busy", str(i)) for i in range(210)))]
        connection = Mock()
        with patch.object(READER.subprocess, "run", side_effect=replies) as run, patch.object(READER.select, "select", return_value=([], [], [])):
            READER._snapshot(connection, "2026-12-29 20:00:00.000000 UTC")
        events = [json.loads(call.args[0]) for call in connection.sendall.call_args_list]
        self.assertEqual(201, len(events))
        self.assertEqual("old", events[0]["cursor"])
        self.assertTrue(all(event["historical"] for event in events))
        self.assertEqual("10", events[1]["cursor"])
        self.assertNotIn("wrong-unit", [event["cursor"] for event in events])
        self.assertEqual(3, run.call_count)
        self.assertIn("--lines=200", run.call_args_list[1].args[0])
        self.assertIn("--unit=capivara-instance-idle.service", run.call_args_list[1].args[0])

    def test_idle_follower_reaps_child_on_disconnect_and_resumes_by_cursor(self):
        parent, peer = socket.socketpair()
        created = threading.Event()
        children = []
        real_popen = subprocess.Popen
        def fake_popen(command, **kwargs):
            child = real_popen([sys.executable, "-c", "import time; time.sleep(60)"], **kwargs)
            children.append((child, command))
            created.set()
            return child
        with parent, peer, patch.object(READER.subprocess, "Popen", side_effect=fake_popen), patch.object(READER, "_snapshot") as snapshot:
            thread = threading.Thread(target=READER._follow, args=(parent, "s=deadbeef;i=1"), daemon=True)
            thread.start()
            try:
                self.assertTrue(created.wait(3))
                peer.close()
                thread.join(3)
                self.assertFalse(thread.is_alive())
                self.assertIsNotNone(children[0][0].poll())
                self.assertIn("--after-cursor=s=deadbeef;i=1", children[0][1])
                self.assertIn("--lines=all", children[0][1])
                snapshot.assert_not_called()
            finally:
                for child, _ in children:
                    if child.poll() is None:
                        child.kill()
                        child.wait()

    def test_untrusted_unit_field_cannot_relabel_application_output(self):
        event = READER._event({"_SYSTEMD_UNIT": "capivara-instance-owner.service", "UNIT": "capivara-instance-other.service", "MESSAGE": "line"})
        self.assertEqual("owner", event["instance_id"])
        self.assertIsNone(READER._event({"_SYSTEMD_UNIT": "ssh.service", "UNIT": "capivara-instance-other.service", "MESSAGE": "private"}))


if __name__ == "__main__":
    unittest.main()
