# ktranslate-tools

Operational tooling for [ktranslate](https://github.com/kentik/ktranslate/)
deployments. Lets SolarWinds/Zabbix-shaped admins manage SNMP polling
groups, credentials, and devices via a Grafana point-and-click workflow,
with a small reconciler sidecar applying changes on the ktranslate host —
**no inbound ports required**.

Designed to plug into the multi-credential-group layout from
[KtransToGrafana](https://github.com/Mesverrum/KtransToGrafana)'s
`multicontainer_example` branch, but the sidecar is reusable anywhere that
file layout is followed.

## Status

Pre-release. The pull-mode reconciler (this branch) replaces an earlier
push-mode design where the sidecar exposed REST endpoints for write —
that direction got rejected because it required inbound traffic to the
ktranslate host. The pull model trades a couple seconds of latency for
zero firewall surface area.

## Architecture

```
Admin (browser)
  │
  ▼
Grafana
  │  Business Forms Panel POSTs YAML via Grafana datasource proxy
  ▼
GitHub contents API   ←──  (commits the change directly to main)
  │
  │  PUT /repos/<owner>/<config-repo>/contents/groups/<name>.env
  ▼
ktranslate-config repo  ←──  source of truth for groups/*.env
  │
  │  git fetch + reset (every GIT_POLL_INTERVAL seconds)
  ▼
ktranslate-tools admin sidecar
  │  diff against /workspace/groups/*.env → copy changed files
  │  shell out to scripts/generate-groups.sh
  │  docker compose kill -s USR2 ktranslate_snmp_<group>
  ▼
ktranslate poller(s)
  │  re-read snmp.yaml (which @-includes state/devices-<group>.yaml)
  ▼
new config applied — no container restart
```

Key properties:

- **No inbound on the ktranslate host.** The sidecar only initiates connections (to git, to its own docker.sock for SIGUSR2). Grafana also only initiates (to GitHub). The ktranslate host accepts nothing from the outside for admin purposes.
- **Git is the source of truth.** `git log` is the audit, `git revert` is the undo, branches are how you stage changes for review.
- **One auth token per direction.** A GitHub PAT lives in a Grafana datasource (server-side, never exposed to the browser); a separate PAT lives in the sidecar's env (or the same one if it has both read and write). Both can be scoped to a single repo.
- **Polling latency is the only price.** Default 60s — change in Grafana, wait ≤60s, applied. Tunable via `GIT_POLL_INTERVAL`.

## Repository layout

```
ktranslate-tools/
├── admin-sidecar/          # the pull-mode reconciler container
│   ├── Dockerfile
│   ├── requirements.txt
│   └── app/
│       ├── main.py         # FastAPI app — /healthz, /status, runs the poll loop
│       ├── git_sync.py     # fetch → diff → copy → regenerate → signal
│       ├── operations.py   # shells out to KtransToGrafana scripts + SIGUSR2
│       └── env_parser.py   # read/write groups/*.env preserving comments
├── grafana/                # dashboards (in progress)
│   └── dashboards/
└── examples/
    └── compose.yaml        # overlay to drop the sidecar into a KtransToGrafana stack
```

## Quickstart (pull-mode)

Assumes you have:

- A KtransToGrafana checkout on the `multicontainer_example` branch with the
  stack running (`make up` happy).
- A **separate** git repo (e.g. `ktranslate-config`) that will hold the
  canonical `groups/*.env` — initially seed it by copying your local
  `groups/*.env` into the repo's root, then push.
- A GitHub PAT with read access to that repo (the `contents:read` scope is
  enough for the sidecar; the Grafana form path needs `contents:write`).

Run the sidecar from your KtransToGrafana checkout:

```bash
# Export the reconciler env (or put these in .env)
export GIT_REPO_URL=https://github.com/<owner>/ktranslate-config.git
export GIT_BRANCH=main
export GIT_TOKEN=ghp_xxxxxxxxxxxxxxxxxxxx
export GIT_POLL_INTERVAL=60

# Bring up the sidecar alongside the rest of the stack
docker compose \
  -f compose-base.yaml \
  -f compose-groups.generated.yaml \
  -f /home/mnetterfield/git/ktranslate-tools/examples/compose.yaml \
  up -d --build ktranslate-admin

# Watch it reconcile
docker compose ... logs -f ktranslate-admin
```

A successful first reconcile prints something like:

```
ktranslate-admin: reconciler starting: repo=https://github.com/... branch=main interval=60s
ktranslate-admin.git: cloning https://github.com/... into /git-cache
ktranslate-admin.git: copied cisco.env (new)
ktranslate-admin.git: sync: applying changes to ['cisco']
ktranslate-admin.ops: running /workspace/scripts/generate-groups.sh
ktranslate-admin.ops: sent SIGUSR2 to ktranslate_snmp_cisco
```

Subsequent polls with no remote changes are quiet — only diffs log.

Ops visibility (read-only):

```bash
# From the docker host or another container in the same network
curl http://ktranstografana-ktranslate-admin-1:8000/status | jq
```

## What's coming next

- **Grafana dashboards** (the missing half of this branch) — a Business
  Forms panel that POSTs to the GitHub contents API, prefilled from the
  current repo state. That's the "Solarwinds-shaped" admin UX.
- **Group deletion** — the sidecar copies new/changed files but doesn't
  yet remove groups when they vanish from git. Needs a `docker compose
  down ktranslate_snmp_<group>` step in addition to the file delete.
- **Pre-apply validation** — run `generate-groups.sh` against a temp dir
  first; only promote to the live workspace if it succeeds. Today a bad
  commit makes the sidecar log loudly and leave the local files in a
  half-applied state.

## Why pull mode

ktranslate is a great polling engine, but day-to-day operations (adding a
new credential group, rotating a community string, removing a decommissioned
device) currently require editing files on disk and running shell scripts.
That's fine for SREs but it's a non-starter for network operations teams
coming from SolarWinds, Zabbix, or PRTG, where everything is point-and-click.

The original design solved this with an inbound REST API plus Grafana
Business Forms. That design works, but exposing an admin port on the
ktranslate host is the kind of thing that fails a security review.

Pull mode inverts the flow: Grafana writes to git, git is polled by the
sidecar, the sidecar applies. The host listens for nothing admin-related.
You trade some seconds of latency for "no firewall ask, no token sitting
on a public endpoint."

For shops that already use NetBox as their network source of truth,
KtransToGrafana's `multicontainer_netbox` branch is probably a better
starting point — NetBox already provides a polished CRUD UI for devices.
This tooling is aimed at the shops that don't (yet) run NetBox.
