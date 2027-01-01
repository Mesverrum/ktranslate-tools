#!/usr/bin/env bash
# Install ktrans-sidecar (the Fleet Management reconciler) as a systemd unit.
#
# Required environment:
#   FLEET_BASE          e.g. https://fleet-management-<your-region>.grafana.net
#   FLEET_INSTANCE_ID   your Grafana Cloud stack instance id
#
# Optional environment: REPO_ROOT (default: parent of this script's directory),
#   COLLECTOR_ID, COLLECTOR_NAME, COLLECTOR_ATTRIBUTES, POLL_SECONDS,
#   APPLY_BACKEND (default: render), APPLY_COMMAND, K3S_APPLY_SCRIPT,
#   RELOAD_COMMAND, UPGRADE_COMMAND, GROUPS_DIR, LISTENERS_JSON,
#   LIVE_GROUPS_DIR, LIVE_LISTENERS_JSON, STATE_DIR, LOCAL_SECRETS_DIR,
#   ACTIVE_KTRANSLATE_IMAGE, ACTIVE_ALLOY_IMAGE, ALLOWED_IMAGE_PREFIXES,
#   RESERVED_TCP_PORTS, RESERVED_UDP_PORTS
#
# Flags:
#   --seed-only   Write config and unit without starting the service
#
# The Fleet token is never written by this script. Put FM_TOKEN=... in
# /etc/ktrans-sidecar/fm.env (mode 0600) before starting the unit.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="${REPO_ROOT:-$(dirname "$SCRIPT_DIR")}"
SEED_ONLY=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --seed-only) SEED_ONLY=1; shift ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

log() { echo "$(date -Is) [install-sidecar] $*"; }

if [[ "$(id -u)" -ne 0 ]]; then
  echo "ERROR: must run as root" >&2
  exit 1
fi
if [[ -z "${FLEET_BASE:-}" || -z "${FLEET_INSTANCE_ID:-}" ]]; then
  echo "ERROR: set FLEET_BASE and FLEET_INSTANCE_ID (see sidecar.env.example)" >&2
  exit 1
fi
if ! python3 -c 'import yaml' >/dev/null 2>&1; then
  echo "ERROR: python3 with PyYAML is required (pip install pyyaml, or your distro package)" >&2
  exit 1
fi
if [[ ! -f "${SCRIPT_DIR}/reconciler.py" ]]; then
  echo "ERROR: reconciler.py not found next to this script (${SCRIPT_DIR})" >&2
  exit 1
fi

STATE_DIR="${STATE_DIR:-/var/lib/ktrans-sidecar/state}"
LOCAL_SECRETS_DIR="${LOCAL_SECRETS_DIR:-/var/lib/ktrans-sidecar/local-secrets}"
install -d -m 0700 /etc/ktrans-sidecar "${STATE_DIR}" "${LOCAL_SECRETS_DIR}"

tmp_env="$(mktemp /etc/ktrans-sidecar/.sidecar.XXXXXX)"
trap 'rm -f "$tmp_env"' EXIT
{
  echo "FLEET_BASE=${FLEET_BASE}"
  echo "FLEET_INSTANCE_ID=${FLEET_INSTANCE_ID}"
  echo "COLLECTOR_ID=${COLLECTOR_ID:-ktrans-sidecar}"
  echo "COLLECTOR_NAME=${COLLECTOR_NAME:-ktranslate-host-1}"
  DEFAULT_ATTRS='{"role":"ktrans-sidecar"}'
  ATTRS_VAL="${COLLECTOR_ATTRIBUTES:-$DEFAULT_ATTRS}"
  echo "COLLECTOR_ATTRIBUTES='${ATTRS_VAL}'"
  echo "POLL_SECONDS=${POLL_SECONDS:-30}"
  echo "APPLY_BACKEND=${APPLY_BACKEND:-render}"
  if [[ -n "${GROUPS_DIR:-}" && -z "${LIVE_GROUPS_DIR:-}" ]]; then
    LIVE_GROUPS_DIR="${GROUPS_DIR}"
  fi
  for key in APPLY_COMMAND K3S_APPLY_SCRIPT RELOAD_COMMAND UPGRADE_COMMAND \
             KTG_DIR GROUPS_DIR LISTENERS_JSON LIVE_GROUPS_DIR LIVE_LISTENERS_JSON \
             ACTIVE_KTRANSLATE_IMAGE ACTIVE_ALLOY_IMAGE ALLOWED_IMAGE_PREFIXES \
             RESERVED_TCP_PORTS RESERVED_UDP_PORTS; do
    if [[ -n "${!key:-}" ]]; then
      echo "${key}=${!key}"
    fi
  done
  echo "STATE_DIR=${STATE_DIR}"
  echo "LOCAL_SECRETS_DIR=${LOCAL_SECRETS_DIR}"
} > "$tmp_env"
chmod 0600 "$tmp_env"
mv -f "$tmp_env" /etc/ktrans-sidecar/sidecar.env
log "wrote /etc/ktrans-sidecar/sidecar.env"

install -m 0644 "${SCRIPT_DIR}/ktrans-sidecar.service" /etc/systemd/system/ktrans-sidecar.service.tmp
sed -i "s#__SIDECAR_DIR__#${SCRIPT_DIR}#g" /etc/systemd/system/ktrans-sidecar.service.tmp
mv -f /etc/systemd/system/ktrans-sidecar.service.tmp /etc/systemd/system/ktrans-sidecar.service
systemctl daemon-reload
systemctl enable ktrans-sidecar.service >/dev/null
log "installed ktrans-sidecar.service (sidecar dir: ${SCRIPT_DIR})"

if [[ "${SEED_ONLY}" == "1" ]]; then
  log "seed-only complete"
  exit 0
fi
if [[ -f /etc/ktrans-sidecar/fm.env ]]; then
  systemctl restart ktrans-sidecar.service
  log "ktrans-sidecar.service active=$(systemctl is-active ktrans-sidecar.service)"
else
  log "WARN: /etc/ktrans-sidecar/fm.env missing. Add FM_TOKEN=... (mode 0600), seed SNMP secrets in ${LOCAL_SECRETS_DIR}/<site>.env, then: systemctl start ktrans-sidecar.service"
fi
