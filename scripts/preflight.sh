#!/usr/bin/env bash
# Catch the common setup mistakes before the stack starts:
#   - .env / config.alloy haven't been copied from .sample
#   - .env still contains the placeholder Grafana Cloud values
#   - the generator hasn't been run (no compose-groups.generated.yaml, no rendered config/)
#   - docker / envsubst / yq aren't installed or reachable
# State files (state/devices-<group>.yaml) are only warned about — `make up`
# auto-seeds empty stubs for missing ones via the bootstrap target.

set -uo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "${REPO_ROOT}"

PASS=0
FAIL=0
WARN=0

_ok()   { printf "[ OK ]  %s\n" "$1"; PASS=$((PASS+1)); }
_fail() { printf "[FAIL]  %s\n" "$1"; FAIL=$((FAIL+1)); }
_warn() { printf "[WARN]  %s\n" "$1"; WARN=$((WARN+1)); }

# --- Tooling ---
if docker info >/dev/null 2>&1; then
  _ok "docker daemon is reachable"
else
  _fail "docker daemon is not reachable (is docker running, and is your user in the docker group?)"
fi
if command -v envsubst >/dev/null 2>&1; then
  _ok "envsubst is installed"
else
  _fail "envsubst is missing — install with: sudo apt install gettext-base"
fi
if command -v yq >/dev/null 2>&1; then
  _ok "yq is installed"
else
  _fail "yq is missing — install with: sudo apt install yq"
fi

# --- Base runtime files copied from .sample ---
for f in .env config.alloy; do
  if [[ -f "${f}" ]]; then
    _ok "${f} exists"
  else
    _fail "${f} is missing — run: cp ${f}.sample ${f}"
  fi
done

# --- .env doesn't still have the shipped placeholders ---
if [[ -f .env ]]; then
  if grep -qE '^GC_OTLP_URL=https://foo' .env; then
    _fail ".env GC_OTLP_URL is still the placeholder (https://foo/otlp)"
  else
    _ok ".env GC_OTLP_URL has been customized"
  fi
  if grep -qE '^GC_OTLP_ACCOUNT=0+$' .env; then
    _fail ".env GC_OTLP_ACCOUNT is still the placeholder (all zeros)"
  else
    _ok ".env GC_OTLP_ACCOUNT has been customized"
  fi
  if grep -qE '^GC_OTLP_KEY=glc_foo$' .env; then
    _fail ".env GC_OTLP_KEY is still the placeholder (glc_foo)"
  else
    _ok ".env GC_OTLP_KEY has been customized"
  fi

  # Per-group secret check: for each group, verify the .env contains the
  # credential envvars the rendered config will reference at startup.
  # Missing values fail at `docker compose up` time with a less obvious
  # error, so catching them here saves a debugging round.
  shopt -s nullglob
  for env_file in groups/*.env; do
    group=$(awk -F= '/^GROUP=/{print $2; exit}' "${env_file}")
    snmpv=$(awk -F= '/^SNMP_VERSION=/{print $2; exit}' "${env_file}")
    [[ -z "${group}" || -z "${snmpv}" ]] && continue
    upper=$(echo "${group}" | tr '[:lower:]' '[:upper:]')

    # Every group needs <UPPER>_TRAP_COMMUNITY.
    if ! grep -qE "^${upper}_TRAP_COMMUNITY=.+" .env; then
      _fail ".env is missing ${upper}_TRAP_COMMUNITY (needed by group ${group})"
    fi
    case "${snmpv}" in
      v3)
        for f in SNMP_V3_AUTH_PASS SNMP_V3_PRIV_PASS; do
          if ! grep -qE "^${upper}_${f}=.+" .env; then
            _fail ".env is missing ${upper}_${f} (needed by v3 group ${group})"
          fi
        done ;;
      v2c)
        if ! grep -qE "^${upper}_SNMP_V2_COMMUNITY=.+" .env; then
          _fail ".env is missing ${upper}_SNMP_V2_COMMUNITY (needed by v2c group ${group})"
        fi ;;
    esac
  done
  shopt -u nullglob
fi

# --- At least one group defined ---
shopt -s nullglob
GROUP_FILES=(groups/*.env)
shopt -u nullglob
if [[ ${#GROUP_FILES[@]} -eq 0 ]]; then
  _fail "no group files in groups/*.env — copy groups/<name>.env.sample to groups/<name>.env"
else
  _ok "found ${#GROUP_FILES[@]} group file(s) in groups/"
fi

# --- Generator outputs exist ---
if [[ -f compose-groups.generated.yaml ]]; then
  _ok "compose-groups.generated.yaml exists"
else
  _fail "compose-groups.generated.yaml is missing — run: make generate"
fi

# --- Per-group rendered configs ---
for env_file in "${GROUP_FILES[@]}"; do
  group=$(awk -F= '/^GROUP=/{print $2; exit}' "${env_file}")
  [[ -z "${group}" ]] && continue

  if [[ -f "config/discovery-${group}.yaml" ]]; then
    _ok "config/discovery-${group}.yaml exists"
  else
    _fail "config/discovery-${group}.yaml is missing — run: make generate"
  fi
  if [[ -f "config/poller-${group}.yaml" ]]; then
    _ok "config/poller-${group}.yaml exists"
  else
    _fail "config/poller-${group}.yaml is missing — run: make generate"
  fi
  if [[ ! -f "state/devices-${group}.yaml" ]]; then
    _warn "state/devices-${group}.yaml is missing — bootstrap will seed an empty stub; run discovery to populate"
  fi
done

# --- Ownership sanity on dirs that containers write to ---
for dir in config state; do
  if [[ -d "${dir}" ]]; then
    owner_uid=$(stat -c %u "${dir}" 2>/dev/null || stat -f %u "${dir}" 2>/dev/null || echo "?")
    if [[ "${owner_uid}" != "1000" ]] && [[ "${owner_uid}" != "?" ]]; then
      _warn "${dir}/ is owned by uid ${owner_uid}; containers run as 1000 (sudo chown -R 1000:1000 config/ state/)"
    fi
  fi
done

echo
printf "%d passed, %d failed, %d warnings\n" "${PASS}" "${FAIL}" "${WARN}"
[[ "${FAIL}" -eq 0 ]]
