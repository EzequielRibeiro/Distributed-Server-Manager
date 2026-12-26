#!/usr/bin/env python3
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATABASE = ROOT / "database"
if str(DATABASE) not in sys.path:
    sys.path.insert(0, str(DATABASE))

from baseline_upgrade_engine import UPGRADES, latest_upgrade_version


class BaselineV12V23RegistryTest(unittest.TestCase):
    def test_registry_is_contiguous_through_v24(self) -> None:
        self.assertEqual([upgrade.version for upgrade in UPGRADES], list(range(1, 25)))
        self.assertEqual(latest_upgrade_version(), 24)
        self.assertEqual(UPGRADES[-13].name, "universal_content_update")
        self.assertEqual(UPGRADES[-12].name, "maintenance_restart_framework")
        self.assertEqual(UPGRADES[-11].name, "yarax_admin_operations")
        self.assertEqual(UPGRADES[-10].name, "dayz_native_restart_commands")
        self.assertEqual(UPGRADES[-9].name, "generic_native_restart_commands")
        self.assertEqual(UPGRADES[-8].name, "database_intelligence")
        self.assertEqual(UPGRADES[-7].name, "operation_diagnostics")
        self.assertEqual(UPGRADES[-6].name, "alert_customer_identity")
        self.assertEqual(UPGRADES[-5].name, "legacy_minecraft_contract_products"
        )
        self.assertEqual(UPGRADES[-4].name, "dayz_management_operations")
        self.assertEqual(UPGRADES[-3].name, "instance_evidence_parameters")
        self.assertEqual(UPGRADES[-2].name, "notification_outbox")
        self.assertEqual(UPGRADES[-1].name, "backup_retention_modes")


if __name__ == "__main__":
    unittest.main()
