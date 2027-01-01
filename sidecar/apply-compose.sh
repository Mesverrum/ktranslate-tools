#!/usr/bin/env bash
# Generic Docker Compose apply hook for KtransToGrafana.
#
# Invoked by sidecar/reconciler.py when APPLY_BACKEND=compose and
# APPLY_COMMAND=/path/to/ktranslate-tools/sidecar/apply-compose.sh.
#
# Environment provided by the sidecar:
#   GROUPS_DIR       path where <site>.env files were rendered (e.g. /opt/KtransToGrafana/groups)
#   CHANGED_GROUPS   comma-separated sites whose rendered .env changed
#   RESCAN_GROUPS    comma-separated sites whose rescan_nonce bumped
#   REMOVED_GROUPS   comma-separated sites pruned from Fleet
#
# Optional environment:
#   KTG_DIR          path to the KtransToGrafana checkout (default: parent of GROUPS_DIR)
set -euo pipefail

if [[ -z "${KTG_DIR:-}" ]]; then
  if [[ -n "${GROUPS_DIR:-}" && "$(basename "${GROUPS_DIR}")" == "groups" ]]; then
    KTG_DIR="$(dirname "${GROUPS_DIR}")"
  else
    echo "ERROR: set KTG_DIR to your KtransToGrafana checkout" >&2
    exit 1
  fi
fi

if [[ ! -f "${KTG_DIR}/scripts/generate-groups.sh" ]]; then
  echo "ERROR: ${KTG_DIR}/scripts/generate-groups.sh not found" >&2
  exit 1
fi

cd "${KTG_DIR}"

# Clean up generated configs for sites removed from Fleet.
if [[ -n "${REMOVED_GROUPS:-}" ]]; then
  IFS=',' read -ra _removed <<< "${REMOVED_GROUPS}"
  for g in "${_removed[@]}"; do
    [[ -z "${g}" ]] && continue
    rm -f "config/discovery-${g}.yaml" "config/poller-${g}.yaml"
    echo "[apply-compose] removed generated configs for ${g}"
  done
fi

shopt -s nullglob
group_files=("groups"/*.env)
shopt -u nullglob
if [[ ${#group_files[@]} -eq 0 ]]; then
  echo "[apply-compose] no groups/*.env present; skipping generate/up"
  exit 0
fi

echo "[apply-compose] generating KtransToGrafana configs in ${KTG_DIR}"
bash scripts/generate-groups.sh

mkdir -p config state
chown -R 1000:1000 config state 2>/dev/null || true

echo "[apply-compose] bringing up collectors"
bash scripts/bring-up.sh

# Remove orphaned poller containers if any site was removed.
if [[ -n "${REMOVED_GROUPS:-}" ]]; then
  # shellcheck disable=SC1091
  source scripts/compose-files.sh
  export KTRANS_HOST="$(bash scripts/host-id.sh)"
  ktrans_compose_files "${KTG_DIR}"
  docker compose "${KTRANS_COMPOSE_FILES[@]}" up -d --remove-orphans
fi

# Build deduplicated list of groups that need SNMP discovery:
# changed groups, rescan-requested groups, or groups with empty device state.
declare -A to_discover=()
for csv in "${CHANGED_GROUPS:-}" "${RESCAN_GROUPS:-}"; do
  [[ -z "${csv}" ]] && continue
  IFS=',' read -ra _arr <<< "${csv}"
  for g in "${_arr[@]}"; do
    [[ -n "${g}" ]] && to_discover["${g}"]=1
  done
done

for f in "${group_files[@]}"; do
  g="$(awk -F= '/^GROUP=/{print $2; exit}' "${f}")"
  [[ -z "${g}" ]] && continue
  dev="state/devices-${g}.yaml"
  if [[ ! -f "${dev}" ]] || [[ "$(tr -d '[:space:]' < "${dev}")" == "{}" ]]; then
    to_discover["${g}"]=1
  fi
done

need_reload=0
discover_failed=0
for g in "${!to_discover[@]}"; do
  if [[ ! -f "groups/${g}.env" ]]; then
    continue
  fi
  echo "[apply-compose] running discovery for ${g}"
  rc=0
  SKIP_RELOAD=1 bash scripts/run-discovery.sh "${g}" || rc=$?
  case "${rc}" in
    0) need_reload=1 ;;
    2) echo "[apply-compose] ${g}: device list unchanged" ;;
    *)
      echo "[apply-compose] ERROR: discovery failed for ${g} (exit ${rc})" >&2
      discover_failed=1
      ;;
  esac
done

if [[ "${need_reload}" -eq 1 || -n "${CHANGED_GROUPS:-}" ]]; then
  echo "[apply-compose] reloading ktranslate pollers and catalog"
  bash scripts/reload-ktranslate-devices.sh
fi

exit "${discover_failed}"
