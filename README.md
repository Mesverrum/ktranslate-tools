# ktranslate-tools

A self-contained, GitOps-driven deployment of [ktranslate](https://github.com/kentik/ktranslate/)
for SolarWinds/Zabbix-shaped admins. Edit credentials and device lists in a
Grafana form, push to git, the rendered configs land in the repo via CI,
and a reconciler sidecar on the host pulls and applies them — **no inbound
ports to your ktranslate host, no kubectl, no editing files on the box.**

## How it fits together

```
Admin (browser)
  │
  ▼
Grafana Business Forms Panel
  │  POST to GitHub contents API
  │  (via Grafana datasource proxy — token stays server-side)
  ▼
groups/<name>.env in this repo
  │
  │  push triggers .github/workflows/render-configs.yaml
  ▼
GitHub Actions runs scripts/generate-groups.sh
  │  commits config/*.yaml + compose-groups.generated.yaml
  │  back to the same branch
  ▼
ktranslate-admin sidecar (running on your docker host)
  │  git fetch + git reset --hard origin/<branch>  (every 60s)
  │  diff config/poller-*.yaml against last-applied SHA
  │  docker compose kill -s USR2 ktranslate_snmp_<group>
  ▼
ktranslate pollers re-read snmp.yaml — no container restart
```

Key properties:

- **No inbound on the docker host.** The sidecar only initiates connections (to git, to its own docker.sock). Grafana also only initiates (to GitHub). Nothing on the ktranslate host accepts external admin traffic.
- **Git is the complete source of truth — for everything except secrets.** Both the inputs (`groups/<name>.env`) and the rendered outputs (`config/*.yaml`, `compose-groups.generated.yaml`) live in the repo. `git checkout <sha>` is a complete snapshot of the running *structural* state at that commit.
- **CI does the rendering, not the host.** The host's sidecar consumes what CI produces. The host doesn't need envsubst / yq / bash scripts installed for runtime operation.
- **Pull-mode round-trip latency is the only cost.** Default 60s between change and apply. Tunable via `GIT_POLL_INTERVAL`.

### Secrets boundary

Credentials never leave the host. The rendered configs that get committed
to git carry literal `${...}` envvar references — not real passphrases or
community strings — for every secret field. At container start, docker
compose populates each ktranslate poller's environment from the local
`.env`, and ktranslate's own config-substitution machinery resolves the
references inside its `snmp.yaml`.

| Lives in git (`groups/<name>.env`) | Lives only in `.env` on the host  |
|---|---|
| `GROUP`, `SNMP_VERSION`           | `<GROUP>_SNMP_V3_AUTH_PASS`        |
| `SNMP_V3_USER`                    | `<GROUP>_SNMP_V3_PRIV_PASS`        |
| `SNMP_V3_AUTH_PROTOCOL` (e.g. SHA)| `<GROUP>_SNMP_V2_COMMUNITY`        |
| `SNMP_V3_PRIV_PROTOCOL` (e.g. AES)| `<GROUP>_TRAP_COMMUNITY`           |
| `TARGETS` (CIDRs to scan)         | `GC_OTLP_KEY`, `GIT_TOKEN`, etc.   |
| `METALISTEN_PORT`, `TRAP_PORT`    |                                    |
| `DISCOVERY_THREADS`, `POLL_INTERVAL_SEC` |                             |

**Implication for the Grafana admin UX:** the form drives changes to
structural fields (poll interval, ports, scan targets, adding/removing
groups). It cannot rotate credentials — that's still a local edit on the
host's `.env`, followed by a container restart (or USR2) on the affected
poller. For shops that need browser-driven credential rotation too, the
fix is plugging in an external secret backend (Vault, AWS Secrets Manager,
Doppler) — explicitly out of scope for the MVP.

The generator catches the migration footgun: if you leave a secret field
(`SNMP_V3_AUTH_PASS`, `SNMP_V2_COMMUNITY`, `TRAP_COMMUNITY`) inside a
`groups/<name>.env` file by mistake, CI rejects the change rather than
silently committing the secret to git.

## Repository layout

```
ktranslate-tools/
├── compose-base.yaml                    # static services (flow, syslog, alloy, admin sidecar)
├── compose-groups.generated.yaml        # ★ rendered by CI from groups/*.env
├── groups/                              # canonical group definitions (input)
│   ├── cisco.env.sample                 # template — copy to cisco.env and edit
│   └── palo.env.sample
├── config/                              # ★ rendered by CI from groups/*.env
│   ├── discovery-<group>.yaml           #   (each group's discovery + poller configs)
│   └── poller-<group>.yaml
├── templates/                           # the substitution templates the generator uses
├── scripts/
│   ├── generate-groups.sh               # rendered by CI; can run locally for testing
│   ├── run-discovery.sh                 # populates state/devices-<group>.yaml
│   └── preflight.sh
├── state/                               # discovery runtime; gitignored
├── admin-sidecar/                       # the pull-mode reconciler
│   ├── Dockerfile
│   ├── requirements.txt
│   └── app/
│       ├── main.py                      # FastAPI app: /healthz, /status, runs the poll loop
│       ├── git_sync.py                  # fetch + reset + diff + signal
│       └── operations.py                # docker compose kill -s USR2 for affected pollers
├── .github/workflows/
│   └── render-configs.yaml              # CI: groups/** changes trigger a re-render + commit
├── .env.sample
├── config.alloy.sample
└── Makefile                             # make up / down / logs / discover / sync-status
```

★ = files written by CI, not by hand.

## Quickstart

This repo is meant to be **forked** to your own GitHub account for your
actual deployment. Because `groups/<name>.env` no longer carries secrets,
the fork can be public or private — your choice. Real credentials never
get committed.

```bash
# 1. Fork ktranslate-tools (GitHub UI). Clone the fork on your docker host.
git clone git@github.com:<you>/ktranslate-tools.git
cd ktranslate-tools

# 2. Set up the local-only files (these stay on the host, never committed).
cp .env.sample .env
cp config.alloy.sample config.alloy

# 3. Edit .env with:
#    - Grafana Cloud OTLP credentials (GC_OTLP_URL, GC_OTLP_ACCOUNT, GC_OTLP_KEY)
#    - Per-group SNMP secrets (CISCO_SNMP_V3_AUTH_PASS, CISCO_SNMP_V3_PRIV_PASS,
#      CISCO_TRAP_COMMUNITY, PALO_SNMP_V2_COMMUNITY, PALO_TRAP_COMMUNITY)
#    - GIT_TOKEN (a fine-grained PAT for this fork, contents:read scope)
vim .env

# 4. Set up the per-group structural files. These DO get committed — they
#    hold no secrets, just SNMP version / username / protocols / CIDRs /
#    ports / polling intervals.
cp groups/cisco.env.sample groups/cisco.env
cp groups/palo.env.sample  groups/palo.env
vim groups/cisco.env  groups/palo.env

# 5. Commit groups/. CI will render config/ and compose-groups.generated.yaml
#    automatically on push.
git add groups/cisco.env groups/palo.env
git commit -m "Initial group configs"
git push   # → triggers .github/workflows/render-configs.yaml

# 6. After CI finishes, pull its rendered outputs back down to the host.
git pull

# 7. Bring up the stack.
make up
make logs
```

On boot the sidecar will pull HEAD, see config/poller-*.yaml as "new" relative
to nothing, and signal each poller to reload. From there it polls every
`GIT_POLL_INTERVAL` seconds (default 60).

After this initial setup, all subsequent edits should land via push:

```bash
# Edit a value
vim groups/cisco.env

# Push
git add groups/cisco.env && git commit -m "Bump cisco poll interval" && git push

# Wait < 60s for the sidecar to pick it up
make sync-status
```

CI handles regenerating `config/` and `compose-groups.generated.yaml` between
your push and the sidecar's next poll. You should never need to edit those
files by hand.

## Adding a new credential group

```bash
cp groups/cisco.env.sample groups/fortinet.env
# Edit: set GROUP=fortinet, fill creds, assign unique ports
git add groups/fortinet.env && git commit -m "Add fortinet group" && git push

# CI renders config/discovery-fortinet.yaml + poller-fortinet.yaml +
# adds two services (ktranslate_snmp_fortinet + discover_fortinet) to
# compose-groups.generated.yaml.

# The sidecar will detect the new poller config but won't auto-start a
# new service for it — bring it up explicitly:
make up

# Run initial discovery
make discover GROUP=fortinet
```

The "sidecar won't auto-start new pollers" behavior is intentional for the
MVP — starting/stopping containers is a higher-stakes action than reloading
their config. A future iteration will lift this.

## What's NOT in this repo (yet)

- **Grafana dashboards** — the Business Forms panel that drives the
  GitOps cycle from a point-and-click UI is being built on a follow-up
  branch (`dashboards/initial`). Until then, edits are via direct git push.
- **Group deletion via the sidecar** — removing a `groups/<name>.env` will
  cause CI to drop the group from `compose-groups.generated.yaml`, but the
  sidecar won't tear down the existing container. Manual `docker compose
  down ktranslate_snmp_<name>` is needed.
- **Pre-apply validation** — currently CI fails if the generator can't
  render, but a malformed *output* (e.g. ktranslate would reject the YAML
  at parse time) won't be caught until the poller reloads. Wiring in a
  `ktranslate --validate` step on the action is on the roadmap.
- **PR-review mode** — currently CI direct-pushes the rendered outputs to
  the same branch. For teams that want a review gate before changes apply,
  a future option will open a PR instead. Tracked as a TODO.

## Origins

The file layout (compose-base.yaml, the generator, the templates, the
multi-group-per-credential-set pattern) originates from
[KtransToGrafana](https://github.com/Mesverrum/KtransToGrafana)'s
`multicontainer_example` branch — a learning example for the same shape
without the GitOps + Grafana-form layer on top. This repo is the
production-leaning evolution of that pattern.
