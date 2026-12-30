#!/usr/bin/env python3
from __future__ import annotations

import importlib.util
from contextlib import nullcontext
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
READER_PATH = ROOT / "agents/linux/privileged/console_journal_reader.py"
CLIENT_PATH = ROOT / "agents/linux/runtime/console_stream_client.py"


def load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class LinuxConsoleStreamTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.reader = load(READER_PATH, "console_journal_reader_tested")
        cls.client = load(CLIENT_PATH, "console_stream_client_tested")

    def test_reader_accepts_only_instance_units(self) -> None:
        event = self.reader._event({
            "_SYSTEMD_UNIT": "capivara-instance-demo-1.service",
            "__CURSOR": "s=cursor",
            "MESSAGE": "\x1b[32mready\x1b[0m",
            "PRIORITY": "6",
        })
        self.assertEqual("demo-1", event["instance_id"])
        self.assertEqual("s=cursor", event["cursor"])
        self.assertIn("\x1b[32m", event["line"])
        self.assertIsNone(self.reader._event({"_SYSTEMD_UNIT": "ssh.service", "MESSAGE": "nope"}))

    def test_client_builds_chunked_authenticated_stream(self) -> None:
        headers = self.client._headers({
            "credential_id": "cred",
            "credential_secret": "secret",
            "fingerprint": "sha256:test",
        })
        self.assertEqual("chunked", headers["Transfer-Encoding"])
        self.assertEqual("application/x-ndjson", headers["Content-Type"])
        self.assertEqual("cred", headers["X-Capivara-Agent-Credential"])
        self.assertEqual("secret", headers["X-Capivara-Agent-Secret"])

    def test_client_frame_is_ndjson_and_bounded(self) -> None:
        raw = self.client._frame_bytes({"kind": "console-batch", "events": [{"line": "ready"}]})
        self.assertTrue(raw.endswith(b"\n"))
        payload = json.loads(raw.decode("utf-8"))
        self.assertEqual("console-batch", payload["kind"])

    def test_service_keeps_generic_journal_access_out_of_agent_process(self) -> None:
        agent_service = (ROOT / "agents/linux/services/capivara-agent.service").read_text(encoding="utf-8")
        reader_service = (ROOT / "agents/linux/services/capivara-agent-console-reader.service").read_text(encoding="utf-8")
        self.assertNotIn("systemd-journal", agent_service)
        self.assertIn("User=root", reader_service)
        self.assertIn("RestrictAddressFamilies=AF_UNIX", reader_service)
        self.assertIn("console_journal_reader.py", reader_service)

    def test_controller_restart_refreshes_idle_history_once(self):
        client = self.client
        with patch.object(client, "tracked_agent_operation", side_effect=lambda: nullcontext(True)), patch.object(client, "_open_stream", return_value=Mock()), patch.object(client, "STREAM_SECONDS", 0), patch.object(client, "_finish_stream", side_effect=[{"console_epoch": "first"}, {"console_epoch": "second"}, {"console_epoch": "second"}, SystemExit]), patch.object(client, "_refresh_history") as refresh:
            with self.assertRaises(SystemExit):
                client._sender_loop({})
        refresh.assert_called_once_with()

    def test_history_microbatch_stays_within_controller_frame_limit(self):
        client = self.client
        events = [{"instance_id": "demo", "cursor": str(i), "line": "\x01" * 8192} for i in range(16)]
        with patch.object(client, "_QUEUE", client.deque(events)):
            first = client._take_batch(0)
            second = client._take_batch(0)
            self.assertLessEqual(len(client._frame_bytes({"kind": "console-batch", "events": first})), 256 * 1024)
            self.assertLessEqual(len(client._frame_bytes({"kind": "console-batch", "events": second})), 256 * 1024)
            self.assertEqual(events, first + second + list(client._QUEUE))

    def test_batch_is_requeued_if_write_fails(self):
        client = self.client
        event = {"instance_id": "demo", "cursor": "s=1", "line": "ready"}
        with patch.object(client, "tracked_agent_operation", side_effect=lambda: nullcontext(True)), patch.object(client, "_open_stream", return_value=Mock()), patch.object(client, "_take_batch", return_value=[event]), patch.object(client, "_send_chunk", side_effect=OSError("connection lost")), patch.object(client, "_requeue_front") as requeue, patch.object(client.time, "sleep", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                client._sender_loop({})
        requeue.assert_called_once_with([event])


if __name__ == "__main__":
    unittest.main()
