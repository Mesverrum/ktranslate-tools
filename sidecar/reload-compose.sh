#!/usr/bin/env bash
# Generic Docker Compose reload hook for KtransToGrafana (RELOAD_COMMAND).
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
exec bash scripts/reload-ktranslate-devices.sh
