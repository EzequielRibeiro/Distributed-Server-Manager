#!/usr/bin/env python3
"""Contract regression for DayZ startup countdown; no live process or DB."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest
from xml.etree import ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agents" / "common"))
from dayz_messages import (
    DayZMessagesError, DayZShutdownMessage, deadline_minutes_for_command,
    render_shutdown_messages_xml,
)


class DayZIntervalDeadlineTest(unittest.TestCase):
    now = datetime(2026, 12, 30, 16, 0, tzinfo=timezone.utc)

    def command(self, payload=None, minutes=125):
        return {"due_at": (self.now + timedelta(minutes=minutes)).isoformat(),
                "payload": payload}

    def test_customer_480_is_unchanged_by_preparation_time(self):
        payload = {"schedule_mode": "interval", "interval_seconds": 28800}
        for minutes in (125, 479, 480):
            self.assertEqual(deadline_minutes_for_command(
                self.command(payload, minutes), now=self.now), 480)

    def test_customer_welcome_message_preserved(self):
        payload = {"schedule_mode": "interval", "interval_seconds": 28800}
        deadline = deadline_minutes_for_command(self.command(payload), now=self.now)
        xml = render_shutdown_messages_xml(DayZShutdownMessage(deadline),
            existing_xml="<messages><message><onconnect>1</onconnect><text>Welcome</text></message></messages>")
        root = ET.fromstring(xml)
        self.assertEqual(root.findall("message")[0].findtext("text"), "Welcome")
        self.assertEqual(root.findall("message")[1].findtext("deadline"), "480")

    def test_fixed_and_legacy_remain_dynamic(self):
        for payload in (None, {"schema_version": 1}, {"schedule_mode": "fixed"}):
            self.assertEqual(deadline_minutes_for_command(
                self.command(payload), now=self.now), 125)

    def test_invalid_interval_rejected(self):
        for invalid in (True, "28800", 3599, 28801, 604801, None):
            with self.subTest(invalid=invalid), self.assertRaises(DayZMessagesError):
                deadline_minutes_for_command(self.command({
                    "schedule_mode": "interval", "interval_seconds": invalid}), now=self.now)

    def test_interval_without_mode_rejected(self):
        with self.assertRaises(DayZMessagesError):
            deadline_minutes_for_command(self.command({"interval_seconds": 28800}), now=self.now)

    def test_expired_preparation_remains_rejected(self):
        with self.assertRaises(DayZMessagesError):
            deadline_minutes_for_command(self.command({
                "schedule_mode": "interval", "interval_seconds": 28800}, -1), now=self.now)


if __name__ == "__main__":
    unittest.main()
