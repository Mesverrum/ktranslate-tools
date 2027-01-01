"""Offline tests for fleet_ctl plan building. No network, no Fleet token.

Run from the repo root: python -m unittest discover -s tests -v
"""

import importlib.util
import json
import os
import pathlib
import tempfile
import types
import unittest

os.environ.setdefault("FLEET_BASE", "https://example.invalid")
os.environ.setdefault("FLEET_INSTANCE_ID", "0")
os.environ.setdefault("FM_TOKEN", "test-token")

ROOT = pathlib.Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("fleet_ctl", ROOT / "fleet_ctl.py")
fleet_ctl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fleet_ctl)


def _args(groups_dir, listeners):
    return types.SimpleNamespace(
        groups_dir=str(groups_dir), listeners=str(listeners),
        engine_ktranslate="", engine_alloy="")


class PlanBuilding(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.groups = self.root / "groups"
        self.groups.mkdir()
        (self.groups / "hq.env").write_text(
            "GROUP=hq\nTARGETS=192.0.2.0/24\nMETALISTEN_PORT=9997\nTRAP_PORT=1620\n"
            "SNMP_V2_COMMUNITY=do-not-leak-me\n",
            encoding="utf-8")
        (self.groups / "branch1.env").write_text(
            "GROUP=branch1\nTARGETS=198.51.100.0/24\nMETALISTEN_PORT=9999\nTRAP_PORT=1621\n",
            encoding="utf-8")
        self.listeners = self.root / "listeners.json"
        self.listeners.write_text(json.dumps({"listeners": [
            {"name": "ktranslate-syslog", "kind": "syslog", "port": 1514,
             "meta_port": 9998, "extra_args": [], "enabled": True},
        ]}), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_plan_any_site_names_and_no_secrets(self):
        pipelines, _ = fleet_ctl.build_plan(_args(self.groups, self.listeners))
        names = [p["name"] for p in pipelines]
        self.assertIn("ktrans_site_hq", names)
        self.assertIn("ktrans_site_branch1", names)
        self.assertIn("ktrans_listener_syslog", names)
        blob = "\n".join(p["contents"] for p in pipelines)
        self.assertIn("sidecar_state", blob)
        self.assertNotIn("do-not-leak-me", blob)
        self.assertNotIn("SNMP_V2_COMMUNITY", blob)
        self.assertEqual(fleet_ctl.self_check(pipelines), [])

    def test_plan_rejects_group_missing_targets(self):
        (self.groups / "broken.env").write_text("GROUP=broken\n", encoding="utf-8")
        with self.assertRaises(SystemExit):
            fleet_ctl.build_plan(_args(self.groups, self.listeners))

    def test_network_commands_require_fleet_config(self):
        saved = fleet_ctl.FLEET_BASE
        fleet_ctl.FLEET_BASE = ""
        try:
            with self.assertRaises(SystemExit):
                fleet_ctl.require_fleet_config()
        finally:
            fleet_ctl.FLEET_BASE = saved


if __name__ == "__main__":
    unittest.main(verbosity=2)
