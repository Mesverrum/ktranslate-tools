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
- **Git is the complete source of truth.** Both the inputs (`groups/<name>.env`) and the rendered outputs (`config/*.yaml`, `compose-groups.generated.yaml`) live in the repo. `git checkout <sha>` is a complete snapshot of the running state at that commit.
- **CI does the rendering, not the host.** The host's sidecar consumes what CI produces. The host doesn't need envsubst / yq / bash scripts installed for runtime operation.
- **Pull-mode round-trip latency is the only cost.** Default 60s between change and apply. Tunable via `GIT_POLL_INTERVAL`.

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

This whole repo is meant to be **forked into your own (private) git repo** for your
actual deployment. The fork holds your real credentials in `groups/*.env`; this
public template stays as a starting point.

```bash
# 1. Fork ktranslate-tools to a private repo (GitHub UI). Clone the fork.
git clone git@github.com:<you>/ktranslate-tools.git
cd ktranslate-tools

# 2. Set up the runtime files
cp .env.sample .env
cp config.alloy.sample config.alloy
cp groups/cisco.env.sample groups/cisco.env
cp groups/palo.env.sample  groups/palo.env

# 3. Edit .env with your Grafana Cloud OTLP creds
# 4. Edit groups/*.env with your SNMP creds + scan targets

# 5. Generate the rendered outputs locally for the first time
./scripts/generate-groups.sh
git add groups/ config/ compose-groups.generated.yaml
git commit -m "Initial group configs"
git push

# 6. Create a fine-grained PAT scoped to this repo with contents:read.
#    Export it on the host:
export GIT_TOKEN=ghp_xxxxxxxxxxxxxxxxxxxx
export GIT_BRANCH=main

# 7. Bring up the stack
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
