# Lab k3s example (not generic)

The verified Fleet apply path today is the `network-o11y-demo` colocated lab:
its `apply-k3s.sh`, `reload-k3s.sh`, and `upgrade-k3s.sh` under
`local/fleet-control/sidecar/` drive that repo's k3s generator and discovery
scripts. They stay in that repo because they call lab scripts, not a generic
ktranslate deployment.

The contract they implement is the generic one in this repo: the reconciler
renders `$GROUPS_DIR/<site>.env` and `$LISTENERS_JSON`, then runs
`K3S_APPLY_SCRIPT` with `CHANGED_GROUPS`, `RESCAN_GROUPS`, `REMOVED_GROUPS`,
and `LISTENER_CHANGED` in the environment. A generic compose apply script is
planned; until it lands and is tested, `APPLY_BACKEND=compose` takes your own
`APPLY_COMMAND`.
