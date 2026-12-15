#!/usr/bin/env python3
"""
Протокол автоматических тестов NET-AUTO (unittest).
Запуск: py -m unittest discover -s tests -v
"""

import os
import sys
import unittest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import engine
from gns3_client import detect_vendor, nodes_to_inventory


class TestNetAuto(unittest.TestCase):
    def test_load_and_validate_project_configs(self):
        tpl = engine.load_yaml_file(os.path.join(BASE_DIR, "template.yaml"))
        inv = engine.load_yaml_file(os.path.join(BASE_DIR, "inventory.yaml"))
        self.assertEqual(engine.validate_template(tpl), [])
        self.assertEqual(engine.validate_inventory(inv, BASE_DIR), [])
        self.assertGreaterEqual(len(inv["devices"]), 8)

    def test_validate_template_catches_errors(self):
        bad_tpl = {
            "vlans": [{"id": 5000, "name": "BAD VLAN"}, {"id": 5000, "name": "DUP"}],
            "snmp": {"community_ro": "", "trap_server": "999.999.1.1"},
        }
        errs = engine.validate_template(bad_tpl)
        self.assertGreaterEqual(len(errs), 4)

    def test_render_all_six_vendors(self):
        tpl = engine.load_yaml_file(os.path.join(BASE_DIR, "template.yaml"))
        for vendor in ("eltex", "zelax", "str", "signaltek", "aksten", "cisco"):
            cmds = engine.render_commands(vendor, tpl, BASE_DIR)
            joined = "\n".join(cmds)
            self.assertIn("10", joined)
            self.assertIn("USERS_ACCESS", joined)
            self.assertIn(tpl["snmp"]["community_ro"], joined)
            self.assertIn(tpl["snmp"]["trap_server"], joined)

    def test_gns3_node_conversion_and_vendor_detection(self):
        self.assertEqual(detect_vendor("SW-ELTEX-MES2324"), "eltex")
        self.assertEqual(detect_vendor("Zelax-MM204"), "zelax")
        self.assertEqual(detect_vendor("STR-L2-24G"), "str")
        self.assertEqual(detect_vendor("Signaltek-SG"), "signaltek")
        self.assertEqual(detect_vendor("Aksten-SW24"), "aksten")
        self.assertEqual(detect_vendor("Catalyst-2960"), "cisco")

        nodes = [
            {
                "node_id": "n1",
                "name": "SW-ELTEX-01",
                "node_type": "qemu",
                "status": "started",
                "console_host": "127.0.0.1",
                "console": 5001,
                "console_type": "telnet",
                "properties": {"platform": "mes2324"},
            },
            {
                "node_id": "n2",
                "name": "PC1",
                "node_type": "vpcs",
                "status": "started",
                "console_host": "127.0.0.1",
                "console": 5002,
                "console_type": "telnet",
            },
        ]
        devs = nodes_to_inventory(nodes)
        self.assertEqual(len(devs), 1)
        self.assertEqual(devs[0]["vendor"], "eltex")
        self.assertEqual(devs[0]["port"], 5001)
        self.assertFalse(devs[0]["simulate_offline"])

    def test_full_lab_run_and_fault_tolerance(self):
        report = engine.execute_run(BASE_DIR, mode="lab", dry_run=False, show_cli=False, workers=4)
        s = report["summary"]
        self.assertEqual(s["total_devices"], 9)
        self.assertEqual(s["success"], 8)
        self.assertEqual(s["errors"], 1)
        self.assertTrue(s["under_2_min_target_met"])
        self.assertTrue(os.path.exists(os.path.join(BASE_DIR, "report.json")))
        self.assertTrue(os.path.exists(os.path.join(BASE_DIR, "report.html")))

    def test_pilot_and_dry_run_modes(self):
        report = engine.execute_run(BASE_DIR, mode="lab", dry_run=True, pilot=True)
        self.assertEqual(report["summary"]["total_devices"], 1)
        self.assertEqual(report["results"][0]["status"], "DRY_RUN_OK")

    def test_preflight_check_lab_mode(self):
        inv = engine.load_yaml_file(os.path.join(BASE_DIR, "inventory.yaml"))
        res = engine.preflight_check(inv["devices"], mode="lab")
        self.assertEqual(len(res["devices"]), 9)
        self.assertEqual(res["devices"]["SW-CORE-ELTEX-01"]["status"], "ONLINE")
        self.assertEqual(res["devices"]["SW-LAB-AKSTEN-04"]["status"], "OFFLINE")


if __name__ == "__main__":
    unittest.main()
