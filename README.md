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
  │  writes comment-only River blocks
  ▼
Fleet pipelines on your stack (ktrans_site_*, ktrans_listener_*, ktrans_engine_*)
  │  GetConfig every 30s
  ▼
ktrans-sidecar (sidecar/reconciler.py, on the ktranslate host)
  │  renders <site>.env group files + listeners.json
  │  runs your APPLY / RELOAD / UPGRADE commands
  ▼
Your ktranslate deployment (for example KtransToGrafana)
```

The sidecar never talks to ktranslate directly. It renders files and runs
commands you configure, so the same control plane works for a Docker Compose
deployment or a Kubernetes one.

## Pipeline contract

All state travels as YAML inside comment-only River blocks. Fleet delivers
the matching blocks to collectors registered with `role="ktrans-sidecar"`.

| Pipeline | Block | Holds |
|---|---|---|
| `ktrans_site_<id>` | `sidecar_state` | CIDRs, ignores, poll interval, discovery threads, metalisten/trap ports, `aws_secret_name`, `rescan_nonce`, `revision` |
| `ktrans_listener_<name>` | `sidecar_listener` | One non-SNMP listener: `netflow`, `sflow`, or `syslog`, with listen and meta ports |
| `ktrans_engine_default` | `sidecar_engine` | Ktranslate and Alloy images, maintenance freeze, `reload_nonce` |
| `ktrans_engine_canary` | `sidecar_engine` | Same, for collectors with `upgrade_ring="canary"` |

Credentials never go to Fleet. SNMP communities and v3 secrets stay in
`local-secrets/<site>.env` on the collector host (mode 0600), or behind the
`aws_secret_name` reference your deployment resolves.

## Components

| Path | What |
|---|---|
| `fleet_ctl.py` | CLI: `plan`, `import`, `list`, `export-sites`, `rescan`, `engine`. Dry run by default, `--apply` writes. Every plan is round-tripped through the reconciler's own validators before it is sent. |
| `sidecar/reconciler.py` | The host sidecar. Registers as a Fleet collector, renders group files and `listeners.json`, enforces the image allowlist, port registry, and maintenance freeze, and reports status back as collector attributes. |
| `sidecar/install-host.sh` | Writes `/etc/ktrans-sidecar/sidecar.env`, installs the systemd unit. Needs root plus `FLEET_BASE` and `FLEET_INSTANCE_ID`. |
| `sidecar/docker-compose.yaml` | Container form of the sidecar. Needs `.env.fm` next to it holding `FM_TOKEN=...`. |
| `pages/` | Grafana Pages source for the Fleet Control page (sites, listeners, engines, telemetry). Generated project files (`packages/`, `.gcx-page.json`) are not committed, see `pages/README.md`. |
| `examples/` | Structural example group files and listeners with no secrets, plus a pointer to the verified lab k3s apply example. |
| `tests/` | Offline unit tests for the reconciler and `fleet_ctl.py`. |

## Safety properties

- **Fail closed on ports.** Site and listener ports go through one registry,
  including reserved host ports (`RESERVED_TCP_PORTS` / `RESERVED_UDP_PORTS`
  override the defaults). Any conflict blocks every write and apply until
  Fleet is fixed.
- **Invalid sites keep their last file.** Files are pruned only for sites
  removed from Fleet, and only files the sidecar itself rendered.
- **Image allowlist.** Engine images must match `ALLOWED_IMAGE_PREFIXES`
  (upstream `kentik/ktranslate:`, `quay.io/kentik/ktranslate:`,
  `grafana/alloy:` by default; add your own registry to the list).
- **Secrets stay on the host.** The form and the CLI only ever move
  structural keys. Credential values are never logged or reported.
- **Cold start does not storm.** After a restart the sidecar compares
  against the live files instead of re-applying everything.

## Quickstart

You need: your own Grafana Cloud stack with Fleet Management, a Fleet
collector token (the `fleet-management:write` scope is only needed by
`fleet_ctl.py --apply` and the Pages app), and a ktranslate deployment
checkout the apply command can run against.

```bash
# 1. Point the CLI at your control plane. The token is never printed.
export FLEET_BASE=https://fleet-management-<your-region>.grafana.net
export FLEET_INSTANCE_ID=<your-stack-instance-id>
export FLEET_TOKEN=...        # or FLEET_TOKEN_FILE + FLEET_TOKEN_KEY

# 2. Plan (dry run, works offline) then import your structural state.
python fleet_ctl.py plan --groups-dir examples/groups --listeners examples/listeners.json
python fleet_ctl.py import --groups-dir /path/to/your/groups --apply

# 3. On the ktranslate host: seed credentials and the Fleet token.
#    /var/lib/ktrans-sidecar/local-secrets/<site>.env   (SNMP secrets only, 0600)
#    /etc/ktrans-sidecar/fm.env                        (FM_TOKEN=..., 0600)

# 4. Install the sidecar. Start in render mode: it writes files, applies nothing.
FLEET_BASE=$FLEET_BASE FLEET_INSTANCE_ID=$FLEET_INSTANCE_ID \
  APPLY_BACKEND=render bash sidecar/install-host.sh

# 5. When the rendered files look right, set your apply backend and restart.
#    compose: APPLY_COMMAND=/path/to/your/apply-compose.sh
#    k3s:     APPLY_BACKEND=k3s K3S_APPLY_SCRIPT=/path/to/your/apply-k3s.sh
systemctl restart ktrans-sidecar.service
```

Or run the sidecar in Docker with `docker compose -f sidecar/docker-compose.yaml up -d`
after creating `sidecar/.env.fm` with `FM_TOKEN=...`.

Changing state later needs no host access:

```bash
python fleet_ctl.py rescan hq --apply                 # rerun discovery for one site
python fleet_ctl.py engine --ktranslate kentik/ktranslate:v2 --apply
```

## Apply backends

| Backend | Behaviour |
|---|---|
| `render` (default) | Render group files and `listeners.json`, never apply. Use this first. |
| `compose` | Run `APPLY_COMMAND` when rendered state changes. Bundling and testing a generic compose apply script is planned; bring your own for now. |
| `k3s` | Run `K3S_APPLY_SCRIPT` (`bash <script>`) with `CHANGED_GROUPS`, `RESCAN_GROUPS`, `REMOVED_GROUPS`, and `LISTENER_CHANGED` in the environment. The verified example lives in the `network-o11y-demo` lab repo, see `examples/lab-k3s/README.md`. |

`RELOAD_COMMAND` and `UPGRADE_COMMAND` are optional hooks for the engine
`reload_nonce` and image changes. Point `GROUPS_DIR` and `LISTENERS_JSON`
at your deployment checkout when your apply command reads them there.

## Fleet Control page

`pages/` holds the source for a Grafana Pages app that reads and writes the
same pipelines through an Infinity `fleet-api` datasource. It is bound to
one stack: set your Fleet host and instance id in `pages/src/fleetModel.ts`
and `pages/pages.bindings.json` before publishing. Setup steps are in
`pages/README.md`.

## Tests

```bash
python -m unittest discover -s tests -v
```

No network or cluster needed. One reconciler test loads a real deployment
generator (`load_listeners`) when you point `KTRANS_GENERATE_K8S` at its
`generate-k8s-telemetry.py`; it skips when the variable is unset.

## Status

This branch is the Fleet Management rewrite. Production state, the verified
k3s apply path, and the unpublished Pages draft still live in the
`network-o11y-demo` lab repo until the lab is switched over to this code.
The lab copy stays authoritative until then, so treat this branch as the
generic version under construction, not a drop-in replacement yet.
