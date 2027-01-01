# ktranslate-tools

Manage [ktranslate](https://github.com/kentik/ktranslate/) deployments through
Grafana Fleet Management. Desired state lives in Fleet pipelines on your own
Grafana Cloud stack. A small sidecar on the ktranslate host reads it every
30 seconds, renders the group files your deployment generates from, and runs
your apply command. There are no inbound ports on the ktranslate host, and
SNMP credentials never leave that host.

This replaces the older GitOps design where git was the control plane and CI
rendered configs back into the repo. That line is archived in the
`gitops-main-93c9450` and `gitops-pull-mode-ccf84fd` tags.

## How it fits together

```
Grafana Pages app or fleet_ctl.py
  |  writes comment-only River blocks
  v
Fleet pipelines on your stack (ktrans_site_*, ktrans_listener_*, ktrans_engine_*)
  |  GetConfig every 30s
  v
ktrans-sidecar (sidecar/reconciler.py, on the ktranslate host)
  |  renders <site>.env group files + listeners.json
  |  runs APPLY / RELOAD / UPGRADE hooks
  v
KtransToGrafana (Docker Compose or Kubernetes) -> Alloy -> Grafana Cloud
```

The sidecar never talks to ktranslate directly. It renders files and runs
commands you configure, so the same control plane works for a Docker Compose
deployment ([KtransToGrafana](https://github.com/Mesverrum/KtransToGrafana))
or a Kubernetes one.

## Stack credentials and environment variables

Everything a new user needs from a fresh Grafana Cloud stack:

| Variable | Where to find it in Grafana Cloud | Used by / File | Required scopes |
|---|---|---|---|
| `GC_OTLP_URL` | **Connections -> OpenTelemetry** (`https://otlp-gateway-prod-<region>.grafana.net/otlp`) | `KtransToGrafana/.env` | — |
| `GC_OTLP_ACCOUNT` | **Connections -> OpenTelemetry** (numeric stack instance ID, same as `FLEET_INSTANCE_ID`) | `KtransToGrafana/.env` | — |
| `GC_OTLP_KEY` | **grafana.com -> Access Policies** (create token for your stack) | `KtransToGrafana/.env` | `metrics:write`, `logs:write`, `traces:write` |
| `FLEET_BASE` | **Connections -> Collector -> Fleet Management -> API** (`https://fleet-management-prod-<id>.grafana.net`) | `fleet_ctl.py`, `/etc/ktrans-sidecar/sidecar.env`, `pages/` | — |
| `FLEET_INSTANCE_ID` | Same numeric stack instance ID as `GC_OTLP_ACCOUNT` | `fleet_ctl.py`, `/etc/ktrans-sidecar/sidecar.env`, `pages/` | — |
| `FM_TOKEN` | **grafana.com -> Access Policies** (collector token; can share policy with `GC_OTLP_KEY`) | `/etc/ktrans-sidecar/fm.env` (0600) | `fleet-management:read` |
| `FLEET_TOKEN` | **grafana.com -> Access Policies** (admin token for CLI and Pages `fleet-api` datasource) | `fleet_ctl.py`, `fleet-api` Infinity datasource | `fleet-management:read`, `fleet-management:write` |
| `GRAFANA_URL` | Your Grafana stack URL (`https://<your-stack>.grafana.net`) | `KtransToGrafana/.env` (for `push-dashboards.py`) | — |
| `GRAFANA_TOKEN` | **Grafana -> Administration -> Service accounts** (`glsa_...`, Editor or Admin role) | `KtransToGrafana/.env` (for `push-dashboards.py`) | Dashboards & Folders write |

SNMP credentials (`SNMP_V2_COMMUNITY` or `SNMP_V3_*`) **never** go into Fleet.
They live only on the ktranslate host in `/var/lib/ktrans-sidecar/local-secrets/<site>.env`
(mode 0600), or behind an `aws_secret_name` reference.

## Guided setup (recommended)

On your Linux collector host, clone `ktranslate-tools` and run the guided
wizard. It checks prerequisites, clones `KtransToGrafana`, tests your Grafana
Cloud tokens, seeds host secrets (`0600`), pushes your first site to Fleet,
starts `ktrans-sidecar.service`, creates the `fleet-api` datasource, and pushes
all 11 dashboards:

```bash
git clone https://github.com/Mesverrum/ktranslate-tools.git /opt/ktranslate-tools
cd /opt/ktranslate-tools

# Interactive terminal wizard:
sudo python3 setup.py

# Or local browser "Next -> Next -> Finish" UI (http://127.0.0.1:8080):
sudo python3 setup.py --web
# Pass --host 0.0.0.0 if opening from another machine on your LAN.
```

## Manual quickstart (Docker Compose + KtransToGrafana)

Assumes a Linux host with Docker, Docker Compose v2, `yq`, `envsubst` (`gettext-base`),
`python3`, and `PyYAML` (`python3-yaml`), and network reachability to your SNMP gear.

### 1. Clone both repos on the collector host

```bash
git clone https://github.com/Mesverrum/KtransToGrafana.git /opt/KtransToGrafana
git clone https://github.com/Mesverrum/ktranslate-tools.git /opt/ktranslate-tools
```

### 2. Configure `KtransToGrafana/.env`

```bash
cd /opt/KtransToGrafana
cp .env.sample .env
# Edit .env and set:
#   GC_OTLP_URL=https://otlp-gateway-prod-<region>.grafana.net/otlp
#   GC_OTLP_ACCOUNT=<your-stack-instance-id>
#   GC_OTLP_KEY=<your-otlp-token>
#   GRAFANA_URL=https://<your-stack>.grafana.net
#   GRAFANA_TOKEN=<your-service-account-token>
```

Do not leave a hand-written `groups/onboarding.env` in `/opt/KtransToGrafana/groups/`
if Fleet will manage your sites, or you will poll the same devices twice.

### 3. Push your initial site pipeline(s) to Fleet

Create a structural group file (or start from `examples/groups/hq.env`) with your
real CIDRs and ports, then plan and import:

```bash
cd /opt/ktranslate-tools
export FLEET_BASE=https://fleet-management-prod-<id>.grafana.net
export FLEET_INSTANCE_ID=<your-stack-instance-id>
export FLEET_TOKEN=<your-fleet-write-token>

python3 fleet_ctl.py plan --groups-dir examples/groups --listeners examples/listeners.json
python3 fleet_ctl.py import --groups-dir /path/to/your/groups --listeners examples/listeners.json --apply
```

### 4. Seed host secrets and install the sidecar

```bash
sudo install -d -m 0700 /etc/ktrans-sidecar /var/lib/ktrans-sidecar/local-secrets

# Fleet collector token (never committed)
printf 'FM_TOKEN=%s\n' '<your-fleet-read-token>' | sudo tee /etc/ktrans-sidecar/fm.env >/dev/null
sudo chmod 0600 /etc/ktrans-sidecar/fm.env

# SNMP credentials per site (one file per site id declared in Fleet)
cat <<'EOF' | sudo tee /var/lib/ktrans-sidecar/local-secrets/hq.env >/dev/null
SNMP_VERSION=v2c
SNMP_V2_COMMUNITY=public
EOF
sudo chmod 0600 /var/lib/ktrans-sidecar/local-secrets/hq.env

# Install and start ktrans-sidecar.service wired to KtransToGrafana
sudo FLEET_BASE="$FLEET_BASE" \
  FLEET_INSTANCE_ID="$FLEET_INSTANCE_ID" \
  APPLY_BACKEND=compose \
  KTG_DIR=/opt/KtransToGrafana \
  GROUPS_DIR=/opt/KtransToGrafana/groups \
  APPLY_COMMAND=/opt/ktranslate-tools/sidecar/apply-compose.sh \
  RELOAD_COMMAND=/opt/ktranslate-tools/sidecar/reload-compose.sh \
  UPGRADE_COMMAND=/opt/ktranslate-tools/sidecar/upgrade-compose.sh \
  bash /opt/ktranslate-tools/sidecar/install-host.sh
```

Within 30 seconds the sidecar registers in Fleet, renders `/opt/KtransToGrafana/groups/hq.env`,
runs `apply-compose.sh` (which generates configs, starts Alloy + ktranslate, runs SNMP
discovery, and reloads the poller), and reports `sidecar_status=ok` back to Fleet.

### 5. Push the dashboards

```bash
cd /opt/KtransToGrafana
python3 scripts/push-dashboards.py
```

Open Grafana -> **Dashboards -> ktranslate** and verify **03. Network Device Summary**
and **04. Network Device Details** light up with your discovered devices.

### 6. Publish the Fleet Control page (optional admin UI)

1. In Grafana -> **Connections -> Data sources**, add an **Infinity** (`yesoreyeram-infinity-datasource`)
   datasource with UID `fleet-api`:
   - Auth: Basic Auth (`username` = `<your-stack-instance-id>`, `password` = `<your-fleet-write-token>`)
   - Allowed hosts: `https://fleet-management-prod-<id>.grafana.net`
   - Custom header: `Connect-Protocol-Version: 1`
2. Configure and push the Grafana Pages app:

```bash
gcx --context <your-stack> pages drafts create
python3 /opt/ktranslate-tools/pages/configure.py \
  --fleet-base "$FLEET_BASE" \
  --instance-id "$FLEET_INSTANCE_ID" \
  --out-dir <draft-dir>
gcx --context <your-stack> pages drafts push --dir <draft-dir>
```

## Day-2 operations (no host access needed)

```bash
python3 fleet_ctl.py rescan hq --apply                 # rerun SNMP discovery for one site
python3 fleet_ctl.py engine --ktranslate kentik/ktranslate:v2 --apply
```

## Pipeline contract

All state travels as YAML inside comment-only River blocks. Fleet delivers
the matching blocks to collectors registered with `role="ktrans-sidecar"`.

| Pipeline | Block | Holds |
|---|---|---|
| `ktrans_site_<id>` | `sidecar_state` | CIDRs, ignores, poll interval, discovery threads, metalisten/trap ports, `aws_secret_name`, `rescan_nonce`, `revision` |
| `ktrans_listener_<name>` | `sidecar_listener` | One non-SNMP listener: `netflow`, `sflow`, or `syslog`, with listen and meta ports |
| `ktrans_engine_default` | `sidecar_engine` | Ktranslate and Alloy images, maintenance freeze, `reload_nonce` |
| `ktrans_engine_canary` | `sidecar_engine` | Same, for collectors with `upgrade_ring="canary"` |

## Components

| Path | What |
|---|---|
| `fleet_ctl.py` | CLI: `plan`, `import`, `list`, `export-sites`, `rescan`, `engine`. Dry run by default, `--apply` writes. |
| `sidecar/reconciler.py` | Host sidecar. Registers in Fleet, renders group files and `listeners.json`, enforces image allowlist, port registry, and maintenance freeze. |
| `sidecar/apply-compose.sh` | Generic `KtransToGrafana` Docker Compose apply hook (generate, bring-up, discover, reload). |
| `sidecar/reload-compose.sh` | Generic `KtransToGrafana` reload hook (`RELOAD_COMMAND`). |
| `sidecar/upgrade-compose.sh` | Generic `KtransToGrafana` image upgrade hook (`UPGRADE_COMMAND`). |
| `sidecar/install-host.sh` | Writes `/etc/ktrans-sidecar/sidecar.env` and installs `ktrans-sidecar.service`. |
| `sidecar/docker-compose.yaml` | Container form of the sidecar (for `render` mode). |
| `pages/` | Grafana Pages source for the Fleet Control UI + `pages/configure.py`. |
| `examples/` | Structural example group files and listeners with no secrets. |
| `tests/` | Offline unit tests for the reconciler and `fleet_ctl.py`. |

## Safety properties

- **Fail closed on ports.** Site and listener ports go through one registry,
  including reserved host ports (`RESERVED_TCP_PORTS` / `RESERVED_UDP_PORTS`
  override defaults). Any conflict blocks every write and apply until fixed.
- **Invalid sites keep their last file.** Files are pruned only for sites
  removed from Fleet, and only files the sidecar itself rendered.
- **Image allowlist.** Engine images must match `ALLOWED_IMAGE_PREFIXES`
  (`kentik/ktranslate:`, `quay.io/kentik/ktranslate:`,
  `ghcr.io/mesverrum/ktranslate:`, `grafana/alloy:` by default).
- **Secrets stay on the host.** Credential values are never sent to Fleet,
  logged, or reported.
- **Cold start does not storm.** After a restart the sidecar compares against
  live files instead of re-applying everything.

## Tests

```bash
python -m unittest discover -s tests -v
```
