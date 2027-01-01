"""Offline unit tests for setup.py (terminal + web wizard helpers)."""
import importlib.util
import json
import pathlib
import socketserver
import threading
import unittest
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("ktrans_setup", ROOT / "setup.py")
S = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(S)


class SetupHelpers(unittest.TestCase):
    def test_validate_inputs_ok_and_errors(self):
        good = {
            "grafana_url": "https://example.grafana.net",
            "instance_id": "1012307",
            "otlp_url": "https://otlp-gateway-prod-us-west-0.grafana.net/otlp",
            "fleet_base": "https://fleet-management-prod-014.grafana.net",
            "access_policy_token": "glc_test",
            "site_name": "hq",
            "cidrs": "192.0.2.0/24, 198.51.100.10/32",
            "snmp_version": "v2c",
            "snmp_community": "public",
        }
        self.assertEqual(S.validate_inputs(good), [])

        bad = dict(good, instance_id="not-a-number", site_name="BAD_NAME", cidrs="999.999.1.1/24")
        errs = S.validate_inputs(bad)
        self.assertTrue(any("numeric" in e for e in errs))
        self.assertTrue(any("Site name" in e for e in errs))
        self.assertTrue(any("Invalid CIDR" in e for e in errs))

    def test_render_ktg_env_and_secrets(self):
        sample = "GC_OTLP_URL=https://foo/otlp\nGC_OTLP_ACCOUNT=0\nGC_OTLP_KEY=glc_foo\n# GRAFANA_URL=old\n"
        out = S.render_ktg_env(sample, {
            "otlp_url": "https://otlp.example/otlp/",
            "instance_id": "12345",
            "access_policy_token": "glc_real",
            "grafana_url": "https://stack.grafana.net/",
            "grafana_token": "glsa_real",
            "host_name": "edge-1",
        })
        self.assertIn("GC_OTLP_URL=https://otlp.example/otlp", out)
        self.assertIn("GC_OTLP_ACCOUNT=12345", out)
        self.assertIn("GC_OTLP_KEY=glc_real", out)
        self.assertIn("GRAFANA_URL=https://stack.grafana.net", out)
        self.assertIn("GRAFANA_TOKEN=glsa_real", out)
        self.assertIn("KTRANS_HOST=edge-1", out)

        sec = S.render_site_secrets({"snmp_version": "v2c", "snmp_community": "mycomm"})
        self.assertEqual(sec, "SNMP_VERSION=v2c\nSNMP_V2_COMMUNITY=mycomm\n")

    def test_build_fleet_api_datasource(self):
        ds = S.build_fleet_api_datasource("https://fleet-management-prod-014.grafana.net/", "1012307", "glc_tok")
        self.assertEqual(ds["uid"], "fleet-api")
        self.assertEqual(ds["basicAuthUser"], "1012307")
        self.assertIn("fleet-management-prod-014.grafana.net", ds["jsonData"]["allowedHosts"])
        self.assertEqual(ds["secureJsonData"]["basicAuthPassword"], "glc_tok")

    def test_web_ui_serves_html_and_preflight(self):
        ref = []
        httpd = socketserver.TCPServer(("127.0.0.1", 0), S.make_handler(ref))
        ref.append(httpd)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r:
                self.assertEqual(r.status, 200)
                self.assertIn(b"ktranslate + Grafana Fleet Setup", r.read())
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/preflight", timeout=5) as r:
                self.assertEqual(r.status, 200)
                data = json.loads(r.read().decode("utf-8"))
                self.assertIn("checks", data)
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
