import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.config import settings
from core.database import init_db
from controllers import core_controller
from models import core_model
from services.seed_defaults import seed_default_services
from services.supervisor_service import ServiceSupervisor


class TestStartupPolicy(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = settings.DB_PATH
        settings.DB_PATH = Path(self._tmp.name) / "test_core_vps.db"
        init_db()
        seed_default_services()
        self.sup = ServiceSupervisor()

    def tearDown(self) -> None:
        settings.DB_PATH = self._orig_db
        self._tmp.cleanup()

    def test_hardcoded_default_enabled_policy_and_aliases(self) -> None:
        self.assertTrue(core_model.get_default_enabled("trading_engine"))
        self.assertTrue(core_model.get_default_enabled("mt5-vps"))
        self.assertFalse(core_model.get_default_enabled("ponnostack_agent"))
        self.assertFalse(core_model.get_default_enabled("ponnostack-agent"))
        self.assertFalse(core_model.get_default_enabled("ponnostack_store_agent"))
        self.assertFalse(core_model.get_default_enabled("ponnostack-store-agent"))

        self.assertEqual(core_model.resolve_service_id("mt5-vps"), "trading_engine")
        self.assertEqual(core_model.resolve_service_id("ponnostack-agent"), "ponnostack_agent")
        self.assertEqual(core_model.resolve_service_id("ponnostack-store-agent"), "ponnostack_store_agent")

        # Alias lookup in DB
        svc = core_model.get_service("ponnostack-agent")
        self.assertIsNotNone(svc)
        self.assertEqual(svc["service_id"], "ponnostack_agent")
        self.assertFalse(svc["default_enabled"])

    def test_fresh_boot_only_starts_default_on_agents(self) -> None:
        # Simulate that a Default-OFF agent was previously enabled in DB before reboot
        core_model.update_service_runtime("ponnostack_agent", enabled=True, status="STOPPED")
        core_model.update_service_runtime("ponnostack_store_agent", enabled=True, status="STOPPED")
        core_model.update_service_runtime("trading_engine", enabled=False, status="STOPPED")

        started: list[str] = []

        def fake_start(sid: str, enable_if_disabled: bool = False):
            started.append(sid)
            core_model.update_service_runtime(sid, status="RUNNING", pid=12345, enabled=True)
            return True, f"Started {sid}"

        with patch.object(self.sup, "_find_matching_process", return_value=None), \
             patch.object(self.sup, "_probe_health_and_version", return_value=(False, "1.0.0")), \
             patch.object(self.sup, "start_service", side_effect=fake_start):
            summary = self.sup.apply_default_startup_policy()
            self.assertEqual(summary["default_on"], ["trading_engine"])
            self.assertCountEqual(summary["default_off"], ["ponnostack_agent", "ponnostack_store_agent"])

            # Watchdog tick should ONLY auto-start trading_engine
            self.sup.ensure_ordered_services()
            self.assertEqual(started, ["trading_engine"])

            snap = self.sup.get_all_services_snapshot()
            by_id = {s["service_id"]: s for s in snap["services"]}
            self.assertTrue(by_id["trading_engine"]["default_enabled"])
            self.assertTrue(by_id["trading_engine"]["enabled"])

            for off_id in ("ponnostack_agent", "ponnostack_store_agent"):
                self.assertFalse(by_id[off_id]["default_enabled"])
                self.assertFalse(by_id[off_id]["enabled"])
                self.assertEqual(by_id[off_id]["runtime_status"], "STOPPED")

    def test_manual_start_and_stop_do_not_persist_across_boot(self) -> None:
        # Start ponnostack-agent manually via controller (using hyphenated alias)
        with patch.object(core_controller.supervisor_service, "_find_matching_process", return_value=None), \
             patch.object(core_controller.supervisor_service, "_probe_health_and_version", return_value=(False, "1.2.2")), \
             patch.object(
                 core_controller.supervisor_service,
                 "start_service",
                 side_effect=lambda sid, enable_if_disabled=False: (
                     core_model.update_service_runtime(sid, status="RUNNING", pid=4242, enabled=True),
                     (True, f"Started {sid}"),
                 )[1],
             ):
            res = core_controller.service_action("ponnostack-agent", "start")
            self.assertTrue(res["success"])
            self.assertEqual(res["data"]["service_id"], "ponnostack_agent")
            self.assertFalse(res["data"]["default_enabled"])
            self.assertTrue(res["data"]["enabled"])

        # Stop ponnostack-agent manually -> disabled & STOPPED, trading_engine untouched
        core_model.update_service_runtime("trading_engine", status="RUNNING", pid=9008, enabled=True)
        with patch.object(core_controller.supervisor_service, "_find_matching_process", return_value=None), \
             patch.object(core_controller.supervisor_service, "_probe_health_and_version", return_value=(False, "1.2.2")):
            res_stop = core_controller.service_action("ponnostack-agent", "stop")
            self.assertTrue(res_stop["success"])
            self.assertEqual(res_stop["data"]["runtime_status"], "STOPPED")
            self.assertFalse(res_stop["data"]["enabled"])
            self.assertFalse(res_stop["data"]["default_enabled"])

        te = core_model.get_service("trading_engine")
        self.assertTrue(te["enabled"])
        self.assertEqual(te["status"], "RUNNING")
        self.assertEqual(te["pid"], 9008)

        # Simulate manual start followed by Core-VPS restart: apply_default_startup_policy resets it back to OFF
        core_model.update_service_runtime("ponnostack_agent", enabled=True, status="RUNNING", pid=5555)
        with patch.object(self.sup, "_find_matching_process", return_value=None), \
             patch.object(self.sup, "_probe_health_and_version", return_value=(False, "1.2.2")):
            summary = self.sup.apply_default_startup_policy()
            self.assertIn("ponnostack_agent", summary["stopped_on_boot"])
            pa = core_model.get_service("ponnostack_agent")
            self.assertFalse(pa["enabled"])
            self.assertEqual(pa["status"], "STOPPED")
            # trading_engine still enabled & RUNNING (never disturbed)
            te_after = core_model.get_service("trading_engine")
            self.assertTrue(te_after["enabled"])
            self.assertEqual(te_after["status"], "RUNNING")
            self.assertEqual(te_after["pid"], 9008)


if __name__ == "__main__":
    unittest.main()
