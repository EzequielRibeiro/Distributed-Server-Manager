#!/usr/bin/env bash
set -Eeuo pipefail

[[ "$(uname -s)" == "Linux" ]] || { echo "Linux required" >&2; exit 77; }
[[ "${EUID}" -eq 0 ]] || { echo "root required" >&2; exit 77; }

SOURCE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEST_ROOT="$(mktemp -d /tmp/capivara-install-smoke.XXXXXX)"
INSTALL_SOURCE="${DSM_INSTALL_SMOKE_SOURCE:-local}"
RELEASE_TAG="${DSM_INSTALL_SMOKE_RELEASE_TAG:-}"

case "${INSTALL_SOURCE}" in
    local)
        INSTALL_ARGS=(--local)
        ;;
    remote)
        [[ -n "${RELEASE_TAG}" ]] \
            || { echo "DSM_INSTALL_SMOKE_RELEASE_TAG is required for remote smoke" >&2; exit 2; }
        INSTALL_ARGS=(--remote --version "${RELEASE_TAG}")
        ;;
    *)
        echo "invalid DSM_INSTALL_SMOKE_SOURCE: ${INSTALL_SOURCE}" >&2
        exit 2
        ;;
esac

cleanup()
{
    if [[ -n "${SYSTEMD_SMOKE_UNIT:-}" ]]
    then
        systemctl stop "${SYSTEMD_SMOKE_UNIT}" 2>/dev/null || true
        systemctl reset-failed "${SYSTEMD_SMOKE_UNIT}" 2>/dev/null || true
    fi
    [[ "${TEST_ROOT}" == /tmp/capivara-install-smoke.* ]] \
        && rm -rf -- "${TEST_ROOT}"
}
trap cleanup EXIT

export DSM_ROOT="${TEST_ROOT}/dsm"
export CAP_LINK="${TEST_ROOT}/bin/cap"
unset DSM_LINK || true
export SYSTEMD_DIR="${TEST_ROOT}/systemd"
export DSM_SERVICE_USER="root"
export DSM_SERVICE_GROUP="root"
export DSM_NODE_ROLE="${DSM_INSTALL_SMOKE_ROLE:-controller}"
export DSM_INSTALL_STEAMCMD="0"
export DSM_INSTALL_SYSTEMD="0"
export DSM_NON_INTERACTIVE="1"
export DSM_DATABASE_DRIVER="${DSM_DATABASE_DRIVER:-sqlite}"
if [[ "${DSM_DATABASE_DRIVER}" == "sqlite" ]]
then
    export DSM_DATABASE="${DSM_DATABASE:-${DSM_ROOT}/data/capivara.db}"
fi

if [[ "${DSM_NODE_ROLE}" == hybrid ]]
then
    export SYSTEMD_DIR="${TEST_ROOT}/etc/systemd/system"
    export DSM_INSTALL_SYSTEMD=1
    systemctl show-environment >/dev/null
    # Register real unit files and enablement links under the fresh test root.
    systemctl()
    {
        case "$1" in
            enable) command systemctl --root="${TEST_ROOT}" "$@" ;;
            daemon-reload) return 0 ;;
            *) command systemctl "$@" ;;
        esac
    }
    export TEST_ROOT
    export -f systemctl
fi

bash "${SOURCE_ROOT}/install.sh" "${INSTALL_ARGS[@]}"

if [[ "${DSM_NODE_ROLE}" == hybrid ]]
then
    for unit in dsm-dashboard.service dsm-dashboard-worker.service dsm-alert-engine.service
    do
        [[ -f "${SYSTEMD_DIR}/${unit}" ]]
        systemctl --root="${TEST_ROOT}" is-enabled --quiet "${unit}"
    done
    [[ ! -e "${SYSTEMD_DIR}/dsm-monitor.service" ]]
    [[ ! -e "${SYSTEMD_DIR}/dsm-scheduler.service" ]]
fi

[[ -x "${DSM_ROOT}/bin/cap" ]]
[[ ! -e "${DSM_ROOT}/bin/dsm" ]]
[[ -L "${CAP_LINK}" ]]
[[ ! -e "${TEST_ROOT}/bin/dsm" ]]
if [[ "${DSM_DATABASE_DRIVER}" == "sqlite" ]]
then
    [[ -f "${DSM_DATABASE}" ]]
fi
if [[ -n "${RELEASE_TAG}" ]]
then
    [[ "$(tr -d '\r\n' <"${DSM_ROOT}/version")" == "${RELEASE_TAG#v}" ]]
fi

if [[ "${DSM_DATABASE_DRIVER}" == "sqlite" ]]
then
    python3 "${DSM_ROOT}/database/manager.py" \
        --root "${DSM_ROOT}" --driver sqlite --database "${DSM_DATABASE}" check \
        | python3 -c 'import json,sys; assert json.load(sys.stdin)["valid"]'
fi

python3 "${DSM_ROOT}/database/registry.py" \
    --root "${DSM_ROOT}" bootstrap-status \
    | python3 -c '
import json,os,sys
payload=json.load(sys.stdin)
assert payload["controllers"] == 1, payload
assert payload["agents"] == int(os.environ["DSM_NODE_ROLE"] == "hybrid"), payload
'

grep -Fxq "DSM_NODE_ROLE=\"${DSM_NODE_ROLE}\"" "${DSM_ROOT}/config/agent.conf"
grep -q '^DSM_NODE_ID="' "${DSM_ROOT}/config/agent.conf"

password_file="${TEST_ROOT}/admin-password"
printf 'Smoke-Admin-Aa1-%s!\n' "$$" >"${password_file}"
chmod 600 "${password_file}"

python3 "${DSM_ROOT}/database/registry.py" \
    --root "${DSM_ROOT}" bootstrap \
    --admin smoke.admin --admin-password-file "${password_file}" >/dev/null

python3 "${DSM_ROOT}/database/operations.py" \
    --root "${DSM_ROOT}" readiness \
    | python3 -c 'import json,sys; assert json.load(sys.stdin)["ready"]'

(
    source "${DSM_ROOT}/install-core.sh"
    SYSTEMD_ACTIVE=1
    systemctl(){ :; }
    install_systemd_units >/dev/null
)
if command -v systemd-analyze >/dev/null 2>&1
then
    mapfile -d '' systemd_units < <(
        find "${SYSTEMD_DIR}" -maxdepth 1 -type f \
            \( -name '*.service' -o -name '*.timer' \) -print0
    )
    if (( ${#systemd_units[@]} > 0 ))
    then
        SYSTEMD_UNIT_PATH="${SYSTEMD_DIR}:/usr/lib/systemd/system:/lib/systemd/system" \
            systemd-analyze verify "${systemd_units[@]}"
    fi
fi

if [[ "${DSM_NODE_ROLE}" == hybrid ]]
then
    echo "Clean Hybrid installation and systemd validation passed."
    exit 0
fi

export DASHBOARD_HOST="127.0.0.1"
export DASHBOARD_PORT="18080"
systemctl show-environment >/dev/null 2>&1 \
    || { echo "active systemd is required for release smoke test" >&2; exit 1; }
SYSTEMD_SMOKE_UNIT="capivara-dashboard-smoke.service"
systemd-run \
    --unit="${SYSTEMD_SMOKE_UNIT}" \
    --property="WorkingDirectory=${DSM_ROOT}/dashboard" \
    --setenv="DSM_ROOT=${DSM_ROOT}" \
    --setenv="DSM_DATABASE_DRIVER=${DSM_DATABASE_DRIVER}" \
    --setenv="DSM_DATABASE=${DSM_DATABASE:-}" \
    --setenv="DSM_DATABASE_HOST=${DSM_DATABASE_HOST:-}" \
    --setenv="DSM_DATABASE_PORT=${DSM_DATABASE_PORT:-}" \
    --setenv="DSM_DATABASE_NAME=${DSM_DATABASE_NAME:-}" \
    --setenv="DSM_DATABASE_USER=${DSM_DATABASE_USER:-}" \
    --setenv="DSM_DATABASE_PASSWORD_FILE=${DSM_DATABASE_PASSWORD_FILE:-}" \
    --setenv="DSM_DATABASE_TLS=${DSM_DATABASE_TLS:-}" \
    --setenv="DASHBOARD_HOST=${DASHBOARD_HOST}" \
    --setenv="DASHBOARD_PORT=${DASHBOARD_PORT}" \
    /usr/bin/python3 "${DSM_ROOT}/dashboard/server_part17.py"
for _ in {1..30}
do
    if curl --fail --silent "http://127.0.0.1:18080/health" \
        | python3 -c 'import json,sys; payload=json.load(sys.stdin); assert payload["status"] in {"healthy","warning","critical"}; assert isinstance(payload.get("score"),int)'
    then
        break
    fi
    sleep 1
done
systemctl is-active --quiet "${SYSTEMD_SMOKE_UNIT}"
curl --fail --silent "http://127.0.0.1:18080/health" \
    | python3 -c 'import json,sys; payload=json.load(sys.stdin); assert payload["status"] in {"healthy","warning","critical"}; assert isinstance(payload.get("score"),int)'
systemctl stop "${SYSTEMD_SMOKE_UNIT}"
systemctl reset-failed "${SYSTEMD_SMOKE_UNIT}" 2>/dev/null || true
SYSTEMD_SMOKE_UNIT=""

bash "${DSM_ROOT}/install.sh" "${INSTALL_ARGS[@]}" --reinstall
python3 "${DSM_ROOT}/database/operations.py" \
    --root "${DSM_ROOT}" readiness \
    | python3 -c 'import json,sys; assert json.load(sys.stdin)["ready"]'

python3 "${DSM_ROOT}/database/registry.py" \
    --root "${DSM_ROOT}" bootstrap-status \
    | python3 -c '
import json,sys
payload=json.load(sys.stdin)
assert payload["controllers"] == 2, payload
assert payload["agents"] == 1, payload
'

echo "Linux ${INSTALL_SOURCE} installation smoke test passed."
