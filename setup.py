#!/usr/bin/env python3
"""Guided setup wizard for ktranslate-tools + KtransToGrafana.

Supports both an interactive terminal wizard and a local browser "Next -> Next -> Finish" UI:

  sudo python3 setup.py          # interactive terminal wizard
  sudo python3 setup.py --web    # local web UI on http://127.0.0.1:8080 (or --host 0.0.0.0)

Zero third-party dependencies beyond Python 3 stdlib (+ PyYAML already used by fleet_ctl/sidecar).
"""
from __future__ import annotations

import argparse
import base64
import getpass
import http.server
import ipaddress
import json
import os
import pathlib
import re
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
DEFAULT_KTG_DIR = "/opt/KtransToGrafana"
DEFAULT_KTG_REPO = "https://github.com/Mesverrum/KtransToGrafana.git"
DEFAULT_KTG_BRANCH = "main"
SITE_RE = re.compile(r"^[a-z]([a-z0-9-]{0,30}[a-z0-9])?$")


# ---------------------------------------------------------------------------
# Core helpers (shared by terminal and web UI)
# ---------------------------------------------------------------------------

def check_preflight(ktg_dir: str = DEFAULT_KTG_DIR) -> dict:
    """Check host prerequisites without modifying anything."""
    checks = []
    for cmd, hint in [
        ("docker", "Install Docker Engine (e.g. apt install docker.io)"),
        ("git", "Install git (e.g. apt install git)"),
        ("envsubst", "Install gettext-base (e.g. apt install gettext-base)"),
        ("yq", "Install mikefarah yq (https://github.com/mikefarah/yq)"),
    ]:
        path = shutil.which(cmd)
        checks.append({"name": cmd, "ok": bool(path), "detail": path or hint})

    # docker compose v2
    dc_ok = False
    dc_detail = "Install docker-compose-v2"
    if shutil.which("docker"):
        r = subprocess.run(["docker", "compose", "version"], capture_output=True, text=True)
        if r.returncode == 0:
            dc_ok = True
            dc_detail = (r.stdout or r.stderr).strip().splitlines()[0]
    checks.append({"name": "docker compose", "ok": dc_ok, "detail": dc_detail})

    # PyYAML
    try:
        import yaml  # noqa: F401
        pyyaml_ok, pyyaml_detail = True, "installed"
    except ImportError:
        pyyaml_ok, pyyaml_detail = False, "Install python3-yaml or pip install pyyaml"
    checks.append({"name": "python3-yaml", "ok": pyyaml_ok, "detail": pyyaml_detail})

    # Optional gcx (for auto-publishing Grafana Pages)
    gcx_path = shutil.which("gcx")
    checks.append({
        "name": "gcx (optional, for Pages)",
        "ok": True,
        "optional": True,
        "present": bool(gcx_path),
        "detail": gcx_path or "not installed (dashboards still push; Pages publish is skipped)",
    })

    is_root = (os.geteuid() == 0) if hasattr(os, "geteuid") else True
    checks.append({
        "name": "root privileges",
        "ok": is_root,
        "detail": "running as root" if is_root else "run with sudo to install systemd unit and /etc/ktrans-sidecar",
    })

    ktg_exists = pathlib.Path(ktg_dir).is_dir()
    checks.append({
        "name": f"KtransToGrafana ({ktg_dir})",
        "ok": True,
        "detail": "already cloned" if ktg_exists else f"will be cloned automatically from {DEFAULT_KTG_REPO}",
    })

    all_required_ok = all(c["ok"] for c in checks if not c.get("optional"))
    return {"ok": all_required_ok, "checks": checks}


def validate_inputs(cfg: dict) -> list[str]:
    """Validate wizard form fields before running network or disk actions."""
    errors = []
    for key, label in [
        ("grafana_url", "Grafana URL"),
        ("instance_id", "Stack Instance ID"),
        ("otlp_url", "OTLP Gateway URL"),
        ("fleet_base", "Fleet Management URL"),
        ("access_policy_token", "Access Policy Token"),
        ("site_name", "First Site Name"),
        ("cidrs", "Target CIDR(s)"),
    ]:
        if not str(cfg.get(key, "")).strip():
            errors.append(f"{label} is required")

    if cfg.get("instance_id") and not str(cfg["instance_id"]).strip().isdigit():
        errors.append("Stack Instance ID must be numeric")

    site = str(cfg.get("site_name", "")).strip()
    if site and not SITE_RE.match(site):
        errors.append("Site name must be lowercase letters, digits, and hyphens (DNS label)")

    cidrs = [c.strip() for c in str(cfg.get("cidrs", "")).split(",") if c.strip()]
    for c in cidrs:
        try:
            ipaddress.ip_network(c, strict=False)
        except ValueError:
            errors.append(f"Invalid CIDR or IP: {c}")

    snmp_ver = str(cfg.get("snmp_version", "v2c")).strip()
    if snmp_ver == "v2c" and not str(cfg.get("snmp_community", "")).strip():
        errors.append("SNMPv2c community is required")
    elif snmp_ver == "v3":
        for k in ("snmp_v3_user", "snmp_v3_auth_proto", "snmp_v3_auth_pass", "snmp_v3_priv_proto", "snmp_v3_priv_pass"):
            if not str(cfg.get(k, "")).strip():
                errors.append(f"{k} is required for SNMPv3")
    return errors


def _http_post(url: str, headers: dict, payload: bytes = b"{}", timeout: int = 20) -> tuple[int, str]:
    req = urllib.request.Request(url, data=payload, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, (r.read() or b"").decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, (e.read() or b"").decode("utf-8", "replace")[:300]
    except Exception as e:
        return 0, str(e)


def _http_get(url: str, headers: dict, timeout: int = 20) -> tuple[int, str]:
    req = urllib.request.Request(url, method="GET", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, (r.read() or b"").decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, (e.read() or b"").decode("utf-8", "replace")[:300]
    except Exception as e:
        return 0, str(e)


def test_connections(cfg: dict) -> dict:
    """Verify OTLP, Fleet Management, and optional Grafana SA token live."""
    results = []
    iid = str(cfg.get("instance_id", "")).strip()
    tok = str(cfg.get("access_policy_token", "")).strip()
    basic = "Basic " + base64.b64encode(f"{iid}:{tok}".encode()).decode()

    otlp = str(cfg.get("otlp_url", "")).rstrip("/")
    st, msg = _http_post(f"{otlp}/v1/metrics", {"Content-Type": "application/json", "Authorization": basic})
    results.append({"name": "OTLP metrics", "ok": 200 <= st < 300, "detail": f"HTTP {st}" if st else msg})

    fleet = str(cfg.get("fleet_base", "")).rstrip("/")
    st, msg = _http_post(
        f"{fleet}/pipeline.v1.PipelineService/ListPipelines",
        {"Content-Type": "application/json", "Connect-Protocol-Version": "1", "Authorization": basic},
    )
    results.append({"name": "Fleet Management API", "ok": st == 200, "detail": f"HTTP {st}" if st else msg})

    g_url = str(cfg.get("grafana_url", "")).rstrip("/")
    g_tok = str(cfg.get("grafana_token", "")).strip()
    if g_tok:
        st, msg = _http_get(f"{g_url}/api/org", {"Authorization": f"Bearer {g_tok}", "Accept": "application/json"})
        results.append({"name": "Grafana Service Account", "ok": st == 200, "detail": f"HTTP {st}" if st else msg})
    else:
        results.append({
            "name": "Grafana Service Account",
            "ok": True,
            "detail": "skipped (no token provided; dashboards & fleet-api datasource will be skipped)",
        })

    return {"ok": all(r["ok"] for r in results), "results": results}


def build_fleet_api_datasource(fleet_base: str, instance_id: str, token: str) -> dict:
    """Build the Grafana Infinity datasource payload for uid=fleet-api."""
    fleet_base = fleet_base.rstrip("/")
    host_only = re.sub(r"^https?://", "", fleet_base)
    return {
        "uid": "fleet-api",
        "name": "Fleet Management API (Infinity)",
        "type": "yesoreyeram-infinity-datasource",
        "access": "proxy",
        "url": fleet_base,
        "basicAuth": True,
        "basicAuthUser": str(instance_id),
        "jsonData": {
            "allowDangerousHTTPMethods": True,
            "allowedHosts": [host_only, fleet_base],
            "customHeaders": [{"name": "Connect-Protocol-Version", "value": "1"}],
        },
        "secureJsonData": {
            "basicAuthPassword": token,
        },
    }


def ensure_fleet_api_datasource(grafana_url: str, grafana_token: str, fleet_base: str, instance_id: str, policy_token: str) -> tuple[bool, str]:
    base = grafana_url.rstrip("/")
    headers = {
        "Authorization": f"Bearer {grafana_token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    payload = build_fleet_api_datasource(fleet_base, instance_id, policy_token)
    st, _ = _http_get(f"{base}/api/datasources/uid/fleet-api", headers)
    if st == 200:
        req = urllib.request.Request(
            f"{base}/api/datasources/uid/fleet-api",
            data=json.dumps(payload).encode(),
            method="PUT",
            headers=headers,
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return True, f"updated existing fleet-api datasource (HTTP {r.status})"
        except urllib.error.HTTPError as e:
            return False, f"PUT fleet-api failed HTTP {e.code}"
    st, msg = _http_post(f"{base}/api/datasources", headers, json.dumps(payload).encode())
    if 200 <= st < 300:
        return True, f"created fleet-api datasource (HTTP {st})"
    return False, f"POST fleet-api failed HTTP {st}: {msg[:160]}"


def render_ktg_env(sample_text: str, cfg: dict) -> str:
    """Populate KtransToGrafana/.env from .env.sample and wizard config."""
    replacements = {
        "GC_OTLP_URL": str(cfg["otlp_url"]).rstrip("/"),
        "GC_OTLP_ACCOUNT": str(cfg["instance_id"]).strip(),
        "GC_OTLP_KEY": str(cfg["access_policy_token"]).strip(),
        "KTRANS_HOST": str(cfg.get("host_name", "")).strip(),
    }
    if cfg.get("grafana_url"):
        replacements["GRAFANA_URL"] = str(cfg["grafana_url"]).rstrip("/")
    if cfg.get("grafana_token"):
        replacements["GRAFANA_TOKEN"] = str(cfg["grafana_token"]).strip()

    out_lines = []
    seen = set()
    for line in sample_text.splitlines():
        m = re.match(r"^#?\s*([A-Z0-9_]+)=", line)
        if m and m.group(1) in replacements:
            key = m.group(1)
            out_lines.append(f"{key}={replacements[key]}")
            seen.add(key)
        else:
            out_lines.append(line)
    for k, v in replacements.items():
        if k not in seen:
            out_lines.append(f"{k}={v}")
    return "\n".join(out_lines) + "\n"


def render_site_secrets(cfg: dict) -> str:
    ver = str(cfg.get("snmp_version", "v2c")).strip()
    lines = [f"SNMP_VERSION={ver}"]
    if ver == "v2c":
        lines.append(f"SNMP_V2_COMMUNITY={str(cfg['snmp_community']).strip()}")
    else:
        lines.append(f"SNMP_V3_USER={str(cfg['snmp_v3_user']).strip()}")
        lines.append(f"SNMP_V3_AUTH_PROTOCOL={str(cfg['snmp_v3_auth_proto']).strip()}")
        lines.append(f"SNMP_V3_AUTH_PASS={str(cfg['snmp_v3_auth_pass']).strip()}")
        lines.append(f"SNMP_V3_PRIV_PROTOCOL={str(cfg['snmp_v3_priv_proto']).strip()}")
        lines.append(f"SNMP_V3_PRIV_PASS={str(cfg['snmp_v3_priv_pass']).strip()}")
    return "\n".join(lines) + "\n"


def run_install(cfg: dict, log_cb=None) -> dict:
    """Execute the full end-to-end setup. Returns {ok, steps, links}."""
    steps = []

    def step(name: str, ok: bool, detail: str):
        entry = {"name": name, "ok": ok, "detail": detail}
        steps.append(entry)
        if log_cb:
            log_cb(entry)
        return ok

    errs = validate_inputs(cfg)
    if errs:
        step("Validate inputs", False, "; ".join(errs))
        return {"ok": False, "steps": steps, "links": {}}

    ktg_dir = pathlib.Path(cfg.get("ktg_dir") or DEFAULT_KTG_DIR)
    ktg_branch = str(cfg.get("ktg_branch") or DEFAULT_KTG_BRANCH).strip()

    # 1. Clone KtransToGrafana if missing
    if not ktg_dir.is_dir():
        r = subprocess.run(
            ["git", "clone", "-b", ktg_branch, DEFAULT_KTG_REPO, str(ktg_dir)],
            capture_output=True, text=True,
        )
        if not step("Clone KtransToGrafana", r.returncode == 0, (r.stdout + r.stderr).strip()[:300]):
            return {"ok": False, "steps": steps, "links": {}}
    else:
        step("Clone KtransToGrafana", True, f"already present at {ktg_dir}")

    # 2. Write KtransToGrafana/.env
    sample = ktg_dir / ".env.sample"
    sample_text = sample.read_text(encoding="utf-8") if sample.is_file() else ""
    env_path = ktg_dir / ".env"
    env_path.write_text(render_ktg_env(sample_text, cfg), encoding="utf-8")
    try:
        os.chmod(env_path, 0o600)
    except OSError:
        pass
    step("Write KtransToGrafana/.env", True, f"wrote {env_path}")

    # 3. Seed host secrets (/etc/ktrans-sidecar/fm.env + local-secrets/<site>.env)
    site = str(cfg["site_name"]).strip()
    try:
        etc_dir = pathlib.Path("/etc/ktrans-sidecar")
        sec_dir = pathlib.Path("/var/lib/ktrans-sidecar/local-secrets")
        etc_dir.mkdir(parents=True, exist_ok=True)
        sec_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(etc_dir, 0o700)
        os.chmod(sec_dir, 0o700)

        fm_env = etc_dir / "fm.env"
        fm_env.write_text(f"FM_TOKEN={str(cfg['access_policy_token']).strip()}\n", encoding="utf-8")
        os.chmod(fm_env, 0o600)

        site_sec = sec_dir / f"{site}.env"
        site_sec.write_text(render_site_secrets(cfg), encoding="utf-8")
        os.chmod(site_sec, 0o600)
        step("Seed host secrets", True, f"wrote {fm_env} and {site_sec} (mode 0600)")
    except OSError as e:
        step("Seed host secrets", False, str(e))
        return {"ok": False, "steps": steps, "links": {}}

    # 4. Push initial site + listeners to Fleet via fleet_ctl.py
    with tempfile.TemporaryDirectory() as td:
        gdir = pathlib.Path(td) / "groups"
        gdir.mkdir()
        (gdir / f"{site}.env").write_text(
            f"GROUP={site}\nDISCOVERY_SOURCE=cidr\nTARGETS={str(cfg['cidrs']).strip()}\n"
            f"METALISTEN_PORT=9997\nTRAP_PORT=1620\nDISCOVERY_THREADS=4\nPOLL_INTERVAL_SEC=60\n",
            encoding="utf-8",
        )
        fenv = dict(os.environ)
        fenv["FLEET_BASE"] = str(cfg["fleet_base"]).rstrip("/")
        fenv["FLEET_INSTANCE_ID"] = str(cfg["instance_id"]).strip()
        fenv["FLEET_TOKEN"] = str(cfg["access_policy_token"]).strip()
        r = subprocess.run(
            [sys.executable, str(HERE / "fleet_ctl.py"), "import", "--groups-dir", str(gdir), "--apply"],
            env=fenv, capture_output=True, text=True,
        )
        if not step("Push Fleet pipelines", r.returncode == 0, (r.stdout + r.stderr).strip()[:400]):
            return {"ok": False, "steps": steps, "links": {}}

    # 5. Install and start ktrans-sidecar.service
    ienv = dict(os.environ)
    ienv.update({
        "FLEET_BASE": str(cfg["fleet_base"]).rstrip("/"),
        "FLEET_INSTANCE_ID": str(cfg["instance_id"]).strip(),
        "COLLECTOR_ID": str(cfg.get("host_name") or "ktrans-sidecar").strip(),
        "COLLECTOR_NAME": str(cfg.get("host_name") or "ktranslate-host-1").strip(),
        "APPLY_BACKEND": "compose",
        "KTG_DIR": str(ktg_dir),
        "GROUPS_DIR": str(ktg_dir / "groups"),
        "APPLY_COMMAND": str(HERE / "sidecar" / "apply-compose.sh"),
        "RELOAD_COMMAND": str(HERE / "sidecar" / "reload-compose.sh"),
        "UPGRADE_COMMAND": str(HERE / "sidecar" / "upgrade-compose.sh"),
    })
    r = subprocess.run(["bash", str(HERE / "sidecar" / "install-host.sh")], env=ienv, capture_output=True, text=True)
    if not step("Install & start ktrans-sidecar", r.returncode == 0, (r.stdout + r.stderr).strip()[:400]):
        return {"ok": False, "steps": steps, "links": {}}

    # 6. Grafana setup (optional if grafana_token supplied)
    g_url = str(cfg.get("grafana_url", "")).rstrip("/")
    g_tok = str(cfg.get("grafana_token", "")).strip()
    links = {
        "dashboards": f"{g_url}/dashboards/f/ktranslate",
        "fleet": f"{g_url}/a/grafana-collector-app/collectors",
    }
    if g_tok:
        ok, detail = ensure_fleet_api_datasource(
            g_url, g_tok, str(cfg["fleet_base"]), str(cfg["instance_id"]), str(cfg["access_policy_token"])
        )
        step("Configure fleet-api datasource", ok, detail)

        push_script = ktg_dir / "scripts" / "push-dashboards.py"
        if push_script.is_file():
            penv = dict(os.environ)
            penv["GRAFANA_URL"] = g_url
            penv["GRAFANA_TOKEN"] = g_tok
            penv["GRAFANA_DASHBOARD_NAMESPACE"] = f"stacks-{str(cfg['instance_id']).strip()}"
            penv["GRAFANA_DASHBOARD_FOLDER"] = "ktranslate"
            r = subprocess.run([sys.executable, str(push_script)], env=penv, capture_output=True, text=True)
            step("Push dashboards (00-10)", r.returncode == 0, (r.stdout + r.stderr).strip()[:500])
        else:
            step("Push dashboards (00-10)", False, f"{push_script} not found")
    else:
        step("Grafana dashboards & datasource", True, "skipped (no Grafana Service Account token provided)")

    overall = all(s["ok"] for s in steps)
    return {"ok": overall, "steps": steps, "links": links}


# ---------------------------------------------------------------------------
# Interactive terminal wizard
# ---------------------------------------------------------------------------

def _ask(prompt: str, default: str = "", secret: bool = False) -> str:
    suffix = f" [{default}]" if default else ""
    while True:
        val = getpass.getpass(f"{prompt}{suffix}: ") if secret else input(f"{prompt}{suffix}: ")
        val = val.strip() or default
        if val or default == "":
            return val


def run_terminal_wizard() -> int:
    print("\n=== ktranslate-tools + KtransToGrafana Setup Wizard ===\n")
    print("[Step 1/4] Host preflight")
    pre = check_preflight()
    for c in pre["checks"]:
        mark = "OK  " if c["ok"] else "MISS"
        print(f"  [{mark}] {c['name']}: {c['detail']}")
    if not pre["ok"]:
        print("\nInstall the missing prerequisites above and re-run setup.py.")
        return 1

    print("\n[Step 2/4] Grafana Cloud stack")
    print("  Tip: One Access Policy token with metrics:write, logs:write, traces:write,")
    print("       fleet-management:read, and fleet-management:write covers everything.")
    cfg = {
        "grafana_url": _ask("  Grafana URL (e.g. https://yourstack.grafana.net)"),
        "instance_id": _ask("  Stack Instance ID (numeric, from Connections -> OpenTelemetry)"),
        "otlp_url": _ask("  OTLP Gateway URL (e.g. https://otlp-gateway-prod-us-east-0.grafana.net/otlp)"),
        "fleet_base": _ask("  Fleet Management URL (e.g. https://fleet-management-prod-014.grafana.net)"),
        "access_policy_token": _ask("  Access Policy Token (glc_...)", secret=True),
        "grafana_token": _ask("  Grafana Service Account Token (glsa_..., Enter to skip dashboards)", default="", secret=True),
        "host_name": _ask("  Collector host name", default=os.uname().nodename if hasattr(os, "uname") else "ktranslate-host-1"),
    }

    print("\n  Testing connections...")
    conn = test_connections(cfg)
    for r in conn["results"]:
        print(f"  [{'OK  ' if r['ok'] else 'FAIL'}] {r['name']}: {r['detail']}")
    if not conn["ok"]:
        if _ask("  Connection check failed. Continue anyway? (y/N)", default="n").lower() != "y":
            return 1

    print("\n[Step 3/4] First network site")
    cfg["site_name"] = _ask("  Site name (lowercase, e.g. hq)", default="hq")
    cfg["cidrs"] = _ask("  Target subnet CIDR(s) or IP(s), comma-separated (e.g. 192.0.2.0/24)")
    cfg["snmp_version"] = _ask("  SNMP version (v2c or v3)", default="v2c")
    if cfg["snmp_version"] == "v2c":
        cfg["snmp_community"] = _ask("  SNMPv2c community", default="public", secret=True)
    else:
        cfg["snmp_v3_user"] = _ask("  SNMPv3 username")
        cfg["snmp_v3_auth_proto"] = _ask("  SNMPv3 auth protocol (SHA/SHA256/MD5)", default="SHA")
        cfg["snmp_v3_auth_pass"] = _ask("  SNMPv3 auth passphrase", secret=True)
        cfg["snmp_v3_priv_proto"] = _ask("  SNMPv3 priv protocol (AES/AES128/DES)", default="AES")
        cfg["snmp_v3_priv_pass"] = _ask("  SNMPv3 priv passphrase", secret=True)

    print("\n[Step 4/4] Installing...")
    res = run_install(cfg, log_cb=lambda s: print(f"  [{'OK  ' if s['ok'] else 'FAIL'}] {s['name']}: {s['detail']}"))
    if res["ok"]:
        print("\nSetup complete!")
        print(f"  Dashboards: {res['links']['dashboards']}")
        print(f"  Fleet UI:   {res['links']['fleet']}")
        print("  Sidecar logs: journalctl -u ktrans-sidecar.service -f")
        return 0
    print("\nSetup encountered an error. Check the failed step above.")
    return 1


# ---------------------------------------------------------------------------
# Local Web UI ("Next -> Next -> Finish")
# ---------------------------------------------------------------------------

WEB_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ktranslate Setup Wizard</title>
<style>
  :root { --bg:#0f172a; --card:#1e293b; --fg:#f8fafc; --muted:#94a3b8; --accent:#f97316; --ok:#22c55e; --bad:#ef4444; --border:#334155; }
  * { box-sizing:border-box; font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif; }
  body { margin:0; background:var(--bg); color:var(--fg); display:flex; justify-content:center; padding:32px 16px; }
  .wrap { width:100%; max-width:680px; }
  h1 { margin:0 0 6px; font-size:24px; }
  .sub { color:var(--muted); margin:0 0 24px; font-size:14px; }
  .steps { display:flex; gap:8px; margin-bottom:20px; }
  .pill { flex:1; text-align:center; padding:8px; border-radius:8px; background:var(--card); border:1px solid var(--border); color:var(--muted); font-size:13px; }
  .pill.active { border-color:var(--accent); color:var(--fg); font-weight:600; }
  .card { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:24px; }
  .pane { display:none; }
  .pane.active { display:block; }
  label { display:block; font-size:13px; color:var(--muted); margin:12px 0 4px; }
  input, select { width:100%; padding:10px 12px; border-radius:8px; border:1px solid var(--border); background:#0b1220; color:var(--fg); font-size:14px; }
  .row { display:flex; gap:12px; }
  .row > div { flex:1; }
  .nav { display:flex; justify-content:space-between; margin-top:24px; gap:10px; }
  button { padding:10px 18px; border-radius:8px; border:1px solid var(--border); background:#334155; color:var(--fg); font-size:14px; cursor:pointer; font-weight:600; }
  button.primary { background:var(--accent); border-color:var(--accent); color:#0f172a; }
  button:disabled { opacity:.5; cursor:not-allowed; }
  .chk { display:flex; justify-content:space-between; padding:8px 0; border-bottom:1px solid var(--border); font-size:14px; }
  .ok { color:var(--ok); font-weight:600; }
  .bad { color:var(--bad); font-weight:600; }
  .box { background:#0b1220; border:1px solid var(--border); border-radius:8px; padding:12px; margin-top:12px; font-size:13px; white-space:pre-wrap; }
  a { color:var(--accent); }
</style>
</head>
<body>
<div class="wrap">
  <h1>ktranslate + Grafana Fleet Setup</h1>
  <p class="sub">Guided installer for KtransToGrafana and ktranslate-tools. Secrets stay on this host.</p>
  <div class="steps">
    <div class="pill active" id="p0">1. Preflight</div>
    <div class="pill" id="p1">2. Grafana Cloud</div>
    <div class="pill" id="p2">3. First Site</div>
    <div class="pill" id="p3">4. Install</div>
  </div>
  <div class="card">
    <div class="pane active" id="s0">
      <h2 style="margin-top:0">Host Prerequisites</h2>
      <div id="preflight">Checking host...</div>
      <div class="nav">
        <button onclick="loadPreflight()">Re-check</button>
        <button class="primary" id="next0" onclick="go(1)">Next &rarr;</button>
      </div>
    </div>

    <div class="pane" id="s1">
      <h2 style="margin-top:0">Grafana Cloud Stack</h2>
      <label>Grafana Stack URL</label>
      <input id="grafana_url" placeholder="https://yourstack.grafana.net">
      <div class="row">
        <div>
          <label>Stack Instance ID (numeric)</label>
          <input id="instance_id" placeholder="1012307">
        </div>
        <div>
          <label>Collector Host Name</label>
          <input id="host_name" placeholder="ktranslate-host-1">
        </div>
      </div>
      <label>OTLP Gateway URL (Connections &rarr; OpenTelemetry)</label>
      <input id="otlp_url" placeholder="https://otlp-gateway-prod-us-east-0.grafana.net/otlp">
      <label>Fleet Management URL (Connections &rarr; Collector &rarr; Fleet Management)</label>
      <input id="fleet_base" placeholder="https://fleet-management-prod-014.grafana.net">
      <label>Access Policy Token (metrics/logs/traces:write + fleet-management:read/write)</label>
      <input id="access_policy_token" type="password" placeholder="glc_...">
      <label>Grafana Service Account Token (optional, auto-pushes dashboards &amp; fleet-api datasource)</label>
      <input id="grafana_token" type="password" placeholder="glsa_...">
      <div id="conn_res"></div>
      <div class="nav">
        <button onclick="go(0)">&larr; Back</button>
        <div>
          <button onclick="testConn()">Test Connection</button>
          <button class="primary" onclick="go(2)">Next &rarr;</button>
        </div>
      </div>
    </div>

    <div class="pane" id="s2">
      <h2 style="margin-top:0">First Network Site</h2>
      <div class="row">
        <div>
          <label>Site Name (lowercase DNS label)</label>
          <input id="site_name" value="hq">
        </div>
        <div>
          <label>SNMP Version</label>
          <select id="snmp_version" onchange="toggleSnmp()">
            <option value="v2c">SNMPv2c</option>
            <option value="v3">SNMPv3</option>
          </select>
        </div>
      </div>
      <label>Target Subnet CIDR(s) or IP(s), comma-separated</label>
      <input id="cidrs" placeholder="192.0.2.0/24">
      <div id="v2_fields">
        <label>SNMPv2c Community (stays on this host)</label>
        <input id="snmp_community" type="password" value="public">
      </div>
      <div id="v3_fields" style="display:none">
        <label>SNMPv3 Username</label><input id="snmp_v3_user">
        <div class="row">
          <div><label>Auth Protocol</label><input id="snmp_v3_auth_proto" value="SHA"></div>
          <div><label>Auth Passphrase</label><input id="snmp_v3_auth_pass" type="password"></div>
        </div>
        <div class="row">
          <div><label>Priv Protocol</label><input id="snmp_v3_priv_proto" value="AES"></div>
          <div><label>Priv Passphrase</label><input id="snmp_v3_priv_pass" type="password"></div>
        </div>
      </div>
      <div class="nav">
        <button onclick="go(1)">&larr; Back</button>
        <button class="primary" onclick="startInstall()">Install &amp; Start &rarr;</button>
      </div>
    </div>

    <div class="pane" id="s3">
      <h2 style="margin-top:0">Installing</h2>
      <div id="install_res">Running setup... this may take a minute.</div>
      <div class="nav">
        <button onclick="go(2)">&larr; Back</button>
        <button onclick="shutdown()">Shutdown Setup Server</button>
      </div>
    </div>
  </div>
</div>
<script>
function go(n){
  for(let i=0;i<4;i++){
    document.getElementById('s'+i).classList.toggle('active', i===n);
    document.getElementById('p'+i).classList.toggle('active', i===n);
  }
}
function toggleSnmp(){
  const v = document.getElementById('snmp_version').value;
  document.getElementById('v2_fields').style.display = v==='v2c' ? 'block' : 'none';
  document.getElementById('v3_fields').style.display = v==='v3' ? 'block' : 'none';
}
function collect(){
  const ids = ['grafana_url','instance_id','host_name','otlp_url','fleet_base','access_policy_token',
    'grafana_token','site_name','cidrs','snmp_version','snmp_community',
    'snmp_v3_user','snmp_v3_auth_proto','snmp_v3_auth_pass','snmp_v3_priv_proto','snmp_v3_priv_pass'];
  const o = {};
  ids.forEach(id => o[id] = document.getElementById(id).value.trim());
  return o;
}
async function loadPreflight(){
  const r = await fetch('/api/preflight'); const d = await r.json();
  document.getElementById('preflight').innerHTML = d.checks.map(c =>
    `<div class="chk"><span>${c.name}<br><small style="color:var(--muted)">${c.detail}</small></span>` +
    `<span class="${c.ok?'ok':'bad'}">${c.ok?'OK':'MISSING'}</span></div>`
  ).join('');
}
async function testConn(){
  document.getElementById('conn_res').innerHTML = '<div class="box">Testing...</div>';
  const r = await fetch('/api/test', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(collect())});
  const d = await r.json();
  document.getElementById('conn_res').innerHTML = '<div class="box">' + d.results.map(x =>
    `${x.ok?'[OK]':'[FAIL]'} ${x.name}: ${x.detail}`).join('\\n') + '</div>';
}
async function startInstall(){
  go(3);
  document.getElementById('install_res').innerHTML = '<div class="box">Installing KtransToGrafana, seeding secrets, pushing Fleet pipelines, and starting ktrans-sidecar...</div>';
  const r = await fetch('/api/install', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(collect())});
  const d = await r.json();
  let html = d.steps.map(s =>
    `<div class="chk"><span>${s.name}<br><small style="color:var(--muted)">${s.detail}</small></span>` +
    `<span class="${s.ok?'ok':'bad'}">${s.ok?'OK':'FAIL'}</span></div>`
  ).join('');
  if(d.ok && d.links){
    html += `<div class="box"><b>Setup complete!</b>\\n` +
      `Dashboards: <a href="${d.links.dashboards}" target="_blank">${d.links.dashboards}</a>\\n` +
      `Fleet UI: <a href="${d.links.fleet}" target="_blank">${d.links.fleet}</a></div>`;
  }
  document.getElementById('install_res').innerHTML = html;
}
async function shutdown(){
  await fetch('/api/shutdown', {method:'POST'});
  document.getElementById('install_res').innerHTML += '<div class="box">Setup server stopped. You can close this tab.</div>';
}
loadPreflight();
</script>
</body>
</html>
"""


def make_handler(server_ref: list):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, code: int, body: bytes, ctype: str = "application/json"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            return json.loads(raw.decode("utf-8") or "{}")

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                self._send(200, WEB_HTML.encode("utf-8"), "text/html; charset=utf-8")
            elif self.path == "/api/preflight":
                self._send(200, json.dumps(check_preflight()).encode("utf-8"))
            else:
                self._send(404, b'{"error":"not found"}')

        def do_POST(self):
            if self.path == "/api/test":
                res = test_connections(self._read_json())
                self._send(200, json.dumps(res).encode("utf-8"))
            elif self.path == "/api/install":
                res = run_install(self._read_json())
                self._send(200, json.dumps(res).encode("utf-8"))
            elif self.path == "/api/shutdown":
                self._send(200, b'{"ok":true}')
                if server_ref:
                    threading.Thread(target=server_ref[0].shutdown, daemon=True).start()
            else:
                self._send(404, b'{"error":"not found"}')

    return Handler


def run_web_wizard(host: str, port: int) -> int:
    server_ref: list = []
    httpd = socketserver.TCPServer((host, port), make_handler(server_ref))
    httpd.allow_reuse_address = True
    server_ref.append(httpd)
    print(f"ktranslate Setup Wizard UI listening on http://{host}:{port}")
    print("Open that URL in your browser. Press Ctrl+C (or click Shutdown Setup Server) when finished.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--web", action="store_true", help="Launch the local browser Next->Next->Finish UI")
    ap.add_argument("--host", default="127.0.0.1", help="Bind host for --web (default: 127.0.0.1)")
    ap.add_argument("--port", type=int, default=8080, help="Bind port for --web (default: 8080)")
    args = ap.parse_args(argv)
    if args.web:
        return run_web_wizard(args.host, args.port)
    return run_terminal_wizard()


if __name__ == "__main__":
    raise SystemExit(main())
