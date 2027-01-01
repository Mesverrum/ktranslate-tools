#!/usr/bin/env bash
# Generic Docker Compose upgrade hook for KtransToGrafana (UPGRADE_COMMAND).
# Receives KTRANSLATE_IMAGE and ALLOY_IMAGE from sidecar/reconciler.py.
set -euo pipefail

if [[ -z "${KTG_DIR:-}" ]]; then
  if [[ -n "${GROUPS_DIR:-}" && "$(basename "${GROUPS_DIR}")" == "groups" ]]; then
    KTG_DIR="$(dirname "${GROUPS_DIR}")"
  else
    echo "ERROR: set KTG_DIR to your KtransToGrafana checkout" >&2
    exit 1
  fi
fi

cd "${KTG_DIR}"
ENV_FILE="${KTG_DIR}/.env"
if [[ ! -f "${ENV_FILE}" ]]; then
  echo "ERROR: ${ENV_FILE} not found" >&2
  exit 1
fi

update_key() {
  local key="$1" val="$2" tmp
  [[ -z "${val}" ]] && return 0
  tmp="$(mktemp)"
  grep -v "^${key}=" "${ENV_FILE}" > "${tmp}" || true
  printf '%s=%s\n' "${key}" "${val}" >> "${tmp}"
  mv "${tmp}" "${ENV_FILE}"
}

update_key "KTRANSLATE_IMAGE" "${KTRANSLATE_IMAGE:-}"
update_key "ALLOY_IMAGE" "${ALLOY_IMAGE:-}"

exec bash scripts/bring-up.sh
