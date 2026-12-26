#!/usr/bin/env bash
set -Eeuo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UPDATE="${ROOT}/update.sh"

fail(){ echo "FAIL: $*" >&2; exit 1; }

HELP_OUTPUT=$(bash "${UPDATE}" --help)
grep -q '^Usage:' <<<"${HELP_OUTPUT}" || fail "help unavailable without root"
if bash "${UPDATE}" --invalid >/dev/null 2>&1; then fail "unknown option accepted"; fi
if bash "${UPDATE}" first second >/dev/null 2>&1; then fail "multiple package directories accepted"; fi
grep -q -- '--allow-same-version' <<<"${HELP_OUTPUT}" || fail "same-version override missing from help"
grep -q -- '--allow-downgrade' <<<"${HELP_OUTPUT}" || fail "downgrade override missing from help"

(
    source "${UPDATE}"
    [[ "$(semver_compare 1.1.0 1.0.0)" == "1" ]] || fail "upgrade comparison failed"
    [[ "$(semver_compare 1.0.0 1.0.0)" == "0" ]] || fail "equal comparison failed"
    [[ "$(semver_compare 1.0.0-rc.1 1.0.0)" == "-1" ]] || fail "prerelease comparison failed"
    [[ "$(semver_compare 1.0.0-rc.2 1.0.0-rc.10)" == "-1" ]] || fail "numeric prerelease comparison failed"
)

(
    source "${UPDATE}"
    OLD_VERSION="1.0.0"
    NEW_VERSION="1.1.0"
    enforce_version_policy
) >/dev/null || fail "valid upgrade was blocked"

if (
    source "${UPDATE}"
    OLD_VERSION="1.1.0"
    NEW_VERSION="1.1.0"
    enforce_version_policy
) >/dev/null 2>&1; then
    fail "same version was accepted without override"
fi

(
    source "${UPDATE}"
    OLD_VERSION="1.1.0"
    NEW_VERSION="1.1.0"
    ALLOW_SAME_VERSION=1
    enforce_version_policy
) >/dev/null || fail "same-version override was ignored"

if (
    source "${UPDATE}"
    OLD_VERSION="1.1.0"
    NEW_VERSION="1.0.0"
    enforce_version_policy
) >/dev/null 2>&1; then
    fail "downgrade was accepted without override"
fi

(
    source "${UPDATE}"
    OLD_VERSION="1.1.0"
    NEW_VERSION="1.0.0"
    ALLOW_DOWNGRADE=1
    enforce_version_policy
) >/dev/null || fail "downgrade override was ignored"

for item in config data logs backups instances custom game-data; do
    grep -q "^[[:space:]]*\"${item}\"" "${UPDATE}" || fail "durable directory not preserved: ${item}"
done
for retired in backup mods tools packages import export; do
    if grep -q "^[[:space:]]*\"${retired}\"" "${UPDATE}"; then
        fail "product/transient directory is preserved as durable data: ${retired}"
    fi
done
if grep -Fq 'find "${INSTALL_DIR}" -mindepth 1 -maxdepth 1 -print0' "${UPDATE}"; then
    fail "unmanaged top-level directories are still auto-preserved"
fi
grep -Fq 'REQUIRED_BYTES=$((INSTALL_BYTES * 2))' "${UPDATE}" || fail "disk check ignores installation size"
grep -Fq 'gzip -t "${BACKUP_PART}"' "${UPDATE}" || fail "backup integrity is not validated"
grep -Fq 'mv -- "${BACKUP_PART}" "${BACKUP_FILE}"' "${UPDATE}" || fail "backup is not activated atomically"
grep -Fq -- 'BACKUP_EXCLUDES+=(--exclude="${INSTALL_NAME}/${TREE}")' "${UPDATE}" || fail "downloadable game data is included in backup"
grep -Fq 'park_preserved_data || return 1' "${UPDATE}" || fail "rollback does not preserve game data"
grep -Fq 'wait_with_progress' "${UPDATE}" || fail "backup progress is not displayed"
grep -Fq 'cd "$(dirname "${INSTALL_DIR}")"' "${UPDATE}" || fail "update can keep a deleted installation as working directory"
grep -Fq 'validate_runtime_account' "${UPDATE}" || fail "DSM runtime account is not validated"
grep -Fq 'migrate_database' "${UPDATE}" || fail "database migrations are not part of the update"
grep -Fq 'create_database_backup' "${UPDATE}" || fail "network database backup is missing"
grep -Fq 'restore_database_backup' "${UPDATE}" || fail "network database rollback is missing"
grep -Fq -- '--confirm-restore' "${UPDATE}" || fail "database restore lacks destructive confirmation"
grep -Fq 'export DSM_DATABASE_DRIVER' "${UPDATE}" || fail "runtime database configuration is not exported"
if grep -Fq -- '--database "${DATABASE}" migrate' "${UPDATE}"; then
    fail "update migrations are forced to SQLite"
fi
grep -Fq 'id -u "${DSM_USER}"' "${UPDATE}" || fail "DSM user existence is not checked"
grep -Fq 'getent group "${DSM_GROUP}"' "${UPDATE}" || fail "DSM group existence is not checked"
grep -Fq 'capture_service_state' "${UPDATE}" || fail "active service state is not captured"
grep -Fq 'for SERVICE_NAME in "${RESTORE_SERVICES[@]}"' "${UPDATE}" || fail "service restore policy is not preserved"
grep -Fq 'validate_runtime_readiness' "${UPDATE}" || fail "post-update readiness gate is missing"
grep -Fq 'collect_failure_diagnostics' "${UPDATE}" || fail "failure diagnostics are missing"
grep -Fq 'DIAGNOSTIC_DIR="${BACKUP_DIR}/update-diagnostics-' "${UPDATE}" \
    || fail "failure diagnostics would be deleted by rollback"
if grep -Fq 'systemctl enable "${SERVICE_NAME}"' "${UPDATE}"; then
    fail "update manager enables every discovered service"
fi
[[ ! -e "${ROOT}/systemd/dsm-runtime-sync.service" ]] \
    || fail "retired runtime sync service is still tracked"
grep -Fq 'ExecStart=/bin/bash /opt/dsm/dashboard/workers/worker.sh' \
    "${ROOT}/systemd/dsm-dashboard-worker.service" \
    || fail "dashboard worker service points to a missing launcher"
if grep -Eq 'start_worker (dashboard_worker|metrics_worker|monitor_worker)\.sh' "${ROOT}/dashboard/workers/worker.sh"; then
    fail "retired dashboard state worker is still launched"
fi
if grep -Fq 'migrate_dashboard_worker_services' "${UPDATE}"; then
    fail "retired dashboard worker migration still exists"
fi

UPDATE_MANAGER="${ROOT}/update-manager/update-manager.sh"
grep -Fq 'installed_version="$(cat "$INSTALL_DIR/version" 2>/dev/null || true)"' \
    "${UPDATE_MANAGER}" \
    || fail "update manager does not verify installed version after target updater"
grep -Fq 'if [[ "$installed_version" != "$expected_version" ]]; then' \
    "${UPDATE_MANAGER}" \
    || fail "update manager can record success without the target version installed"
grep -Fq 'DSM_UPDATE_FAILED' "${UPDATE_MANAGER}" \
    || fail "post-update version mismatch does not emit failure"

TMP_DIR="$(mktemp -d)"
trap 'rm -rf -- "${TMP_DIR}"' EXIT

STATE_ROOT="${TMP_DIR}/dashboard-state-root"
DSM_ROOT="${STATE_ROOT}" bash "${ROOT}/dashboard/state/init_state.sh" >/dev/null
for state_name in doctor scheduler; do
    [[ -f "${STATE_ROOT}/dashboard/state/${state_name}_state.json" ]] \
        || fail "missing initialized dashboard state: ${state_name}"
done
for retired_state in alerts events dashboard server metrics monitor; do
    [[ ! -e "${STATE_ROOT}/dashboard/state/${retired_state}_state.json" ]] \
        || fail "retired ${retired_state} state was recreated as JSON"
done
if find "${STATE_ROOT}/dashboard/state" -maxdepth 1 -name '*.state.json' | grep -q .; then
    fail "dashboard states use the obsolete .state.json naming"
fi

mkdir -p "${TMP_DIR}/opt/dsm/instances/server01"
printf 'world' >"${TMP_DIR}/opt/dsm/instances/server01/world.dat"
tar -czf "${TMP_DIR}/backup.tar.gz" -C "${TMP_DIR}/opt" dsm
rm -rf -- "${TMP_DIR}/opt/dsm"
tar -xzf "${TMP_DIR}/backup.tar.gz" -C "${TMP_DIR}/opt"
[[ -f "${TMP_DIR}/opt/dsm/instances/server01/world.dat" ]] || fail "rollback archive layout invalid"

(
    source "${UPDATE}"
    INSTALL_DIR="${TMP_DIR}/source/opt/dsm"
    BACKUP_DIR="${TMP_DIR}/generated-backups"
    BACKUP_FILE=""
    BACKUP_PART=""
    BACKUP_PROCESS_PID=""
    mkdir -p "${INSTALL_DIR}/instances/server01"
    mkdir -p "${INSTALL_DIR}/game-data/dayz"
    printf 'world' >"${INSTALL_DIR}/instances/server01/world.dat"
    printf 'downloadable' >"${INSTALL_DIR}/game-data/dayz/server.bin"

    create_backup >/dev/null

    [[ -f "${BACKUP_FILE}" ]] || fail "validated backup was not created"
    [[ ! -e "${BACKUP_FILE}.part" ]] || fail "partial backup was not activated"
    gzip -t "${BACKUP_FILE}" || fail "generated backup is corrupt"
    if tar -tzf "${BACKUP_FILE}" | grep -q '^dsm/instances/'; then fail "instance data included in update backup"; fi
    if tar -tzf "${BACKUP_FILE}" | grep -q '^dsm/game-data/'; then
        fail "generated backup contains downloadable game data"
    fi
)

(
    source "${UPDATE}"
    BACKUP_DIR="${TMP_DIR}/retention-backups"
    UPDATE_BACKUP_RETENTION_DAYS=14
    DSM_DATABASE_DRIVER=postgresql
    # In this unit test, pg_restore emulates only custom-format header checks.
    pg_restore() { [[ "$1" == "--list" && "$(head -c 5 -- "$2")" == "PGDMP" ]]; }
    mkdir -p "${BACKUP_DIR}"
    current="$(date '+%Y%m%d-%H%M%S')"
    old="$(date -d '20 days ago' '+%Y%m%d-%H%M%S')"
    older="$(date -d '30 days ago' '+%Y%m%d-%H%M%S')"
    oldest="$(date -d '40 days ago' '+%Y%m%d-%H%M%S')"
    for stamp in "${current}" "${old}" "${older}" "${oldest}"; do
        tar -czf "${BACKUP_DIR}/dsm-before-update-${stamp}.tar.gz" -C "${TMP_DIR}" backup.tar.gz
        printf 'PGDMPmock snapshot' >"${BACKUP_DIR}/dsm-before-update-${stamp}.database.dump"
    done
    : >"${BACKUP_DIR}/manual-preserve.tar.gz"

    prune_update_backups >/dev/null

    [[ "$(find "${BACKUP_DIR}" -maxdepth 1 -type f -name 'dsm-before-update-*.tar.gz' | wc -l)" -eq 1 ]] \
        || fail "14-day policy did not keep the recent snapshot and prune expired ones"
    [[ -f "${BACKUP_DIR}/dsm-before-update-${current}.tar.gz" ]] || fail "recent archive was deleted"
    [[ -f "${BACKUP_DIR}/dsm-before-update-${current}.database.dump" ]] || fail "recent database dump was deleted"
    [[ -f "${BACKUP_DIR}/manual-preserve.tar.gz" ]] || fail "non-update backup was deleted"

    # When the newest backup is outside the window, it remains as fallback.
    rm -f -- "${BACKUP_DIR}/dsm-before-update-${current}.tar.gz" "${BACKUP_DIR}/dsm-before-update-${current}.database.dump"
    for stamp in "${old}" "${older}" "${oldest}"; do
        tar -czf "${BACKUP_DIR}/dsm-before-update-${stamp}.tar.gz" -C "${TMP_DIR}" backup.tar.gz
        printf 'PGDMPmock snapshot' >"${BACKUP_DIR}/dsm-before-update-${stamp}.database.dump"
    done
    prune_update_backups >/dev/null
    [[ -f "${BACKUP_DIR}/dsm-before-update-${old}.tar.gz" ]] || fail "last valid fallback deleted"
    [[ ! -f "${BACKUP_DIR}/dsm-before-update-${older}.tar.gz" ]] || fail "expired archive not pruned"
    [[ ! -f "${BACKUP_DIR}/dsm-before-update-${oldest}.database.dump" ]] || fail "expired database dump not pruned"

    # Gzip CRC can pass for a stream with no TAR entries; never select it.
    rm -f -- "${BACKUP_DIR}/dsm-before-update-${old}.tar.gz" "${BACKUP_DIR}/dsm-before-update-${old}.database.dump"
    printf 'not a tar file' | gzip -c >"${BACKUP_DIR}/dsm-before-update-${old}.tar.gz"
    printf 'PGDMPmock snapshot' >"${BACKUP_DIR}/dsm-before-update-${old}.database.dump"
    tar -czf "${BACKUP_DIR}/dsm-before-update-${older}.tar.gz" -C "${TMP_DIR}" backup.tar.gz
    printf 'PGDMPmock snapshot' >"${BACKUP_DIR}/dsm-before-update-${older}.database.dump"
    prune_update_backups >/dev/null
    [[ -f "${BACKUP_DIR}/dsm-before-update-${older}.tar.gz" ]] || fail "gzip-only fake replaced the last actual TAR"
    [[ -f "${BACKUP_DIR}/dsm-before-update-${old}.tar.gz" ]] || fail "unreadable compressed file not preserved for investigation"

    # A non-PostgreSQL dump is never accepted as fallback either.
    tar -czf "${BACKUP_DIR}/dsm-before-update-${old}.tar.gz" -C "${TMP_DIR}" backup.tar.gz
    printf 'invalid pgdump' >"${BACKUP_DIR}/dsm-before-update-${old}.database.dump"
    prune_update_backups >/dev/null
    [[ -f "${BACKUP_DIR}/dsm-before-update-${older}.tar.gz" ]] || fail "invalid pgdump replaced last valid snapshot"

)

(
    source "${UPDATE}"
    CONFIG_FILE="${TMP_DIR}/dsm.conf"
    DSM_USER="node1"
    DSM_GROUP="node1"
    DSM_HOME="${TMP_DIR}/home/node1"
    mkdir -p "${DSM_HOME}"
    id() {
        [[ "$1" == "-u" && "$2" == "node1" ]] || return 1
        printf '1000\n'
    }
    getent() {
        case "$1:$2" in
            group:node1) printf 'node1:x:1000:\n' ;;
            passwd:node1) printf 'node1:x:1000:1000::%s:/bin/bash\n' "${DSM_HOME}" ;;
            *) return 2 ;;
        esac
    }
    validate_runtime_account >/dev/null
)

if (
    source "${UPDATE}"
    CONFIG_FILE="${TMP_DIR}/dsm.conf"
    DSM_USER="missing-user"
    DSM_GROUP="missing-group"
    DSM_HOME="${TMP_DIR}/home/missing-user"
    id() { return 1; }
    validate_runtime_account >/dev/null 2>&1
); then
    fail "missing DSM user was accepted"
fi

(
    source "${UPDATE}"
    SYSTEMD_DIR="${TMP_DIR}/systemd"
    SYSTEMD_ENABLED=1
    SYSTEMCTL_LOG="${TMP_DIR}/systemctl.log"
    mkdir -p "${SYSTEMD_DIR}"
    : >"${SYSTEMD_DIR}/dsm-active.service"
    : >"${SYSTEMD_DIR}/dsm-activating.service"
    : >"${SYSTEMD_DIR}/dsm-failed.service"
    : >"${SYSTEMD_DIR}/dsm-disabled.service"
    for template in materialize files-access backup-restore firewall native-command; do
        : >"${SYSTEMD_DIR}/dsm-hybrid-agent-${template}@.service"
    done
    : >"${SYSTEMD_DIR}/dsm-compat.@.service"
    HELPER=dsm-hybrid-agent-files-access@instance-001.service
    FAIL_INVENTORY=0
    FAIL_HELPER_QUERY=0
    : >"${SYSTEMCTL_LOG}"
    update_systemctl() {
        local service="${2:-}"
        case "$1" in
            list-units)
                [[ "${FAIL_INVENTORY}" == 0 ]] || return 124
                printf '%s loaded active running fixture\n' dsm-active.service "${HELPER}"
                ;;
            show)
                if [[ "${service}" == *@.service ]]; then
                    printf 'unexpected-template-query\n' >>"${SYSTEMCTL_LOG}"
                    return 1
                fi
                if [[ "${service}" == "${HELPER}" && "${FAIL_HELPER_QUERY}" == 1 ]]; then
                    return 1
                fi
                case "$service:${3:-}" in
                    dsm-active.service:--property=ActiveState|"${HELPER}:--property=ActiveState") echo active ;;
                    dsm-activating.service:--property=ActiveState) echo activating ;;
                    dsm-failed.service:--property=ActiveState) echo failed ;;
                    dsm-disabled.service:--property=ActiveState) echo active ;;
                    *:--property=SubState) echo running ;;
                    *:--property=Type) echo simple ;;
                    *:--property=Restart) echo always ;;
                    *:--property=UnitFileState)
                        case "$service" in
                            dsm-disabled.service) echo disabled ;;
                            "${HELPER}") echo static ;;
                            *) echo enabled ;;
                        esac ;;
                    *:--property=LoadState,ActiveState,SubState,MainPID)
                        printf 'LoadState=loaded\nActiveState=inactive\nSubState=dead\nMainPID=0\n' ;;
                esac
                return 0
                ;;
            is-enabled)
                [[ "$service" == "dsm-disabled.service" ]] && { echo disabled; return 1; }
                echo enabled
                return 0
                ;;
        esac
        printf '%s\n' "$*" >>"${SYSTEMCTL_LOG}"
    }

    capture_service_state >/dev/null
    [[ "${#DISCOVERED_SERVICES[@]}" -eq 5 ]] || fail "concrete DSM inventory is incomplete or duplicated"
    [[ "${#STOP_SERVICES[@]}" -eq 4 ]] || fail "active/activating services were not captured for stop"
    [[ " ${STOP_SERVICES[*]} " == *" ${HELPER} "* ]] || fail "running Hybrid helper omitted from drain"
    [[ "${#RESTORE_SERVICES[@]}" -eq 3 ]] \
        || fail "enabled active/activating/failed restore count is incorrect"
    for expected in dsm-active.service dsm-activating.service dsm-failed.service; do
        [[ " ${RESTORE_SERVICES[*]} " == *" ${expected} "* ]] \
            || fail "restore policy omitted ${expected}"
    done

    stop_services >/dev/null
    restart_services >/dev/null
    grep -q '^stop dsm-active.service$' "${SYSTEMCTL_LOG}" || fail "active service was not stopped"
    grep -q '^stop dsm-activating.service$' "${SYSTEMCTL_LOG}" || fail "activating service was not stopped"
    grep -q '^start dsm-failed.service$' "${SYSTEMCTL_LOG}" || fail "failed enabled service was not retried"
    grep -q '^stop dsm-disabled.service$' "${SYSTEMCTL_LOG}" || fail "running disabled service was not stopped"
    grep -Fxq "stop ${HELPER}" "${SYSTEMCTL_LOG}" || fail "running Hybrid helper was not stopped"
    if grep -Fxq "start ${HELPER}" "${SYSTEMCTL_LOG}" || grep -q '^start dsm-disabled.service$' "${SYSTEMCTL_LOG}"; then
        fail "a static helper or disabled service was started automatically"
    fi
    if grep -q '^unexpected-template-query$' "${SYSTEMCTL_LOG}"; then
        fail "uninstantiated template was queried for runtime state"
    fi
    if FAIL_HELPER_QUERY=1 capture_service_state >/dev/null; then
        fail "a failed concrete helper query was accepted"
    fi
    if FAIL_INVENTORY=1 capture_service_state >/dev/null; then
        fail "a failed loaded-unit inventory was accepted"
    fi
)

(
    source "${UPDATE}"
    READINESS_TIMEOUT=0
    READINESS_INTERVAL=0
    update_systemctl() {
        printf 'LoadState=loaded\n'
        case "${2:-}" in
            dsm-ready.service)
                printf 'ActiveState=active\nSubState=running\nType=simple\nResult=success\nMainPID=123\n' ;;
            dsm-oneshot.service)
                printf 'ActiveState=inactive\nSubState=dead\nType=oneshot\nResult=success\nMainPID=0\n' ;;
            dsm-broken.service)
                printf 'ActiveState=failed\nSubState=failed\nType=simple\nResult=exit-code\nMainPID=0\n' ;;
        esac
    }
    wait_for_service_readiness dsm-ready.service >/dev/null \
        || fail "active service failed readiness"
    wait_for_service_readiness dsm-oneshot.service >/dev/null \
        || fail "successful oneshot failed readiness"
    if wait_for_service_readiness dsm-broken.service >/dev/null 2>&1; then
        fail "failed service passed readiness"
    fi
)

if (
    source "${UPDATE}"
    SYSTEMD_ENABLED=1
    RESTORE_SERVICES=(dsm-broken.service)
    update_systemctl() {
        [[ "$1" != "start" ]]
    }
    restart_services >/dev/null 2>&1
); then
    fail "service start failure did not fail the update transaction"
fi

(
    source "${UPDATE}"
    CONFIG_FILE="${TMP_DIR}/versioned-dsm.conf"
    NEW_VERSION="1.1.0"
    printf 'DSM_VERSION="1.0.0"\nINSTALLER_VERSION="1.0.0"\nLOCAL_SETTING="preserved"\n' \
        >"${CONFIG_FILE}"
    update_configuration_version
    grep -q '^DSM_VERSION="1.1.0"$' "${CONFIG_FILE}" || fail "DSM config version was not updated"
    grep -q '^INSTALLER_VERSION="1.1.0"$' "${CONFIG_FILE}" || fail "installer config version was not updated"
    grep -q "^DSM_DATA_DIR=\"${INSTALL_DIR}/data\"$" "${CONFIG_FILE}" || fail "data directory was not configured"
    grep -q "^DSM_DATABASE=\"${INSTALL_DIR}/data/capivara.db\"$" "${CONFIG_FILE}" || fail "database path was not configured"
    grep -q '^LOCAL_SETTING="preserved"$' "${CONFIG_FILE}" || fail "local configuration was overwritten"
)

UPDATE_MANAGER="${ROOT}/update-manager/update-manager.sh"

(
    DSM_ROOT="${ROOT}"
    DSM_BOOTSTRAP_LOADED=1
    unset -f log_info log_error is_semver semver_compare 2>/dev/null || true
    source "${UPDATE_MANAGER}"
    declare -F log_info >/dev/null || fail "update manager did not recover log_info"
    declare -F log_error >/dev/null || fail "update manager did not recover log_error"
    declare -F is_semver >/dev/null || fail "update manager did not recover is_semver"
    declare -F semver_compare >/dev/null || fail "update manager did not recover semver_compare"
)

(
    DSM_ROOT="${ROOT}"
    source "${UPDATE_MANAGER}"
    [[ "$(semver_compare 1.1.0 1.0.0)" == "1" ]] || fail "update manager upgrade comparison failed"
    [[ "$(semver_compare 1.0.0 1.0.0)" == "0" ]] || fail "update manager equal-version comparison failed"
    [[ "$(semver_compare 1.0.0 1.1.0)" == "-1" ]] || fail "update manager downgrade comparison failed"
    [[ "$(semver_compare 1.0.0-rc.1 1.0.0)" == "-1" ]] || fail "update manager prerelease comparison failed"
    [[ "$(semver_compare 1.0.0-rc.2 1.0.0-rc.10)" == "-1" ]] || fail "update manager numeric prerelease comparison failed"
)

(
    DSM_ROOT="${ROOT}"
    source "${ROOT}/update-manager/github-client.sh"
    UPDATE_CHANNEL=stable
    GITHUB_RELEASES_API="https://example.invalid/releases"
    log_error(){ :; }
    curl(){
        cat <<'JSON'
[
  {
    "tag_name":"agent-windows-v2.0.72",
    "draft":false,
    "prerelease":false,
    "assets":[{"name":"capivara-agent-windows-2.0.72.zip"}]
  },
  {
    "tag_name":"v2.0.72",
    "draft":false,
    "prerelease":false,
    "assets":[
      {"name":"capivara-dsm-2.0.72.tar.gz","browser_download_url":"https://example.invalid/dsm.tar.gz"},
      {"name":"capivara-dsm-2.0.72.tar.gz.sha256","browser_download_url":"https://example.invalid/dsm.tar.gz.sha256"}
    ]
  }
]
JSON
    }
    SELECTED="$(github_latest_release)"
    [[ "$(github_release_version "${SELECTED}")" == "v2.0.72" ]] \
        || fail "standalone Agent release was selected as canonical DSM release"
    [[ "$(github_release_download "${SELECTED}")" == "https://example.invalid/dsm.tar.gz" ]] \
        || fail "canonical DSM release asset was not selected"
)

(
    DSM_ROOT="${ROOT}"
    source "${UPDATE_MANAGER}"
    TEST_INSTALL_DIR="$(mktemp -d)"; INSTALL_DIR="${TEST_INSTALL_DIR}"
    trap 'rm -rf -- "${TEST_INSTALL_DIR}"' EXIT
    log_info(){ :; }; log_error(){ :; }; notify_dispatch(){ :; }
    github_latest_release(){ printf '%s\n' '{"tag_name":"v1.0.0"}'; }
    printf '%s\n' '1.0.0' >"${INSTALL_DIR}/version"
    dsm_update_check >/dev/null || fail "equal release should report DSM as up to date"
)

(
    DSM_ROOT="${ROOT}"
    source "${UPDATE_MANAGER}"
    TEST_INSTALL_DIR="$(mktemp -d)"; INSTALL_DIR="${TEST_INSTALL_DIR}"
    trap 'rm -rf -- "${TEST_INSTALL_DIR}"' EXIT
    log_info(){ :; }; log_error(){ :; }; notify_dispatch(){ :; }
    github_latest_release(){ printf '%s\n' '{"tag_name":"v1.1.0"}'; }
    printf '%s\n' '1.0.0' >"${INSTALL_DIR}/version"
    set +e; dsm_update_check >/dev/null; STATUS=$?; set -e
    [[ "${STATUS}" -eq 10 ]] || fail "newer release should return 10; returned ${STATUS}"
)

(
    DSM_ROOT="${ROOT}"
    source "${UPDATE_MANAGER}"
    TEST_INSTALL_DIR="$(mktemp -d)"; INSTALL_DIR="${TEST_INSTALL_DIR}"
    trap 'rm -rf -- "${TEST_INSTALL_DIR}"' EXIT
    log_info(){ :; }; log_error(){ :; }; notify_dispatch(){ :; }
    github_latest_release(){ printf '%s\n' '{"tag_name":"v1.0.0"}'; }
    printf '%s\n' '1.1.0' >"${INSTALL_DIR}/version"
    dsm_update_check >/dev/null || fail "installed version ahead of release should not be treated as an update"
)

(
    DSM_ROOT="${ROOT}"
    source "${UPDATE_MANAGER}"
    TEST_INSTALL_DIR="$(mktemp -d)"; INSTALL_DIR="${TEST_INSTALL_DIR}"
    trap 'rm -rf -- "${TEST_INSTALL_DIR}"' EXIT
    log_info(){ :; }; log_error(){ :; }; notify_dispatch(){ :; }
    github_latest_release(){ printf '%s\n' '{"tag_name":"v1.1.0"}'; }
    printf '%s\n' 'invalid-version' >"${INSTALL_DIR}/version"
    if dsm_update_check >/dev/null 2>&1; then fail "invalid installed version was accepted"; fi
)

(
    DSM_ROOT="${ROOT}"
    source "${UPDATE_MANAGER}"
    TEST_INSTALL_DIR="$(mktemp -d)"; INSTALL_DIR="${TEST_INSTALL_DIR}"
    trap 'rm -rf -- "${TEST_INSTALL_DIR}"' EXIT
    log_info(){ :; }; log_error(){ :; }; notify_dispatch(){ :; }
    github_latest_release(){ printf '%s\n' '{"tag_name":"not-semver"}'; }
    printf '%s\n' '1.0.0' >"${INSTALL_DIR}/version"
    if dsm_update_check >/dev/null 2>&1; then fail "invalid remote version was accepted"; fi
)

(
    DSM_ROOT="${ROOT}"
    source "${UPDATE_MANAGER}"
    TEST_INSTALL_DIR="$(mktemp -d)"; INSTALL_DIR="${TEST_INSTALL_DIR}"
    trap 'rm -rf -- "${TEST_INSTALL_DIR}"' EXIT
    log_info(){ :; }; log_error(){ :; }; notify_dispatch(){ :; }
    github_latest_release(){ printf '%s\n' '{"tag_name":null}'; }
    printf '%s\n' '1.0.0' >"${INSTALL_DIR}/version"
    if dsm_update_check >/dev/null 2>&1; then fail "release without tag_name was accepted"; fi
)

(
    DSM_ROOT="${ROOT}"
    source "${UPDATE_MANAGER}"
    PIPELINE_CALLED=0
    log_info(){ :; }; log_error(){ :; }
    dsm_update_check(){ return 0; }
    github_latest_release(){ PIPELINE_CALLED=1; return 1; }
    dsm_update_run >/dev/null || fail "update run should succeed when DSM is already up to date"
    [[ "${PIPELINE_CALLED}" -eq 0 ]] || fail "update run entered pipeline for an up-to-date installation"
)

(
    DSM_ROOT="${ROOT}"
    source "${UPDATE_MANAGER}"
    PIPELINE_CALLED=0
    log_info(){ :; }; log_error(){ :; }
    dsm_update_check(){ return 1; }
    github_latest_release(){ PIPELINE_CALLED=1; return 1; }
    if dsm_update_run >/dev/null 2>&1; then fail "update run accepted an update-check failure"; fi
    [[ "${PIPELINE_CALLED}" -eq 0 ]] || fail "update run entered pipeline after update-check failure"
)

(
    DSM_ROOT="${ROOT}"
    source "${UPDATE_MANAGER}"
    TEST_INSTALL_DIR="$(mktemp -d)"; PIPELINE_MARKER="${TEST_INSTALL_DIR}/pipeline-called"; INSTALL_DIR="${TEST_INSTALL_DIR}"
    trap 'rm -rf -- "${TEST_INSTALL_DIR}"' EXIT
    printf '%s\n' '1.0.0' >"${INSTALL_DIR}/version"
    log_info(){ :; }; log_error(){ :; }; notify_dispatch(){ :; }
    dsm_update_check(){ return 10; }
    github_latest_release(){ touch "${PIPELINE_MARKER}"; printf '%s\n' '{"tag_name":"v1.1.0"}'; }
    github_release_download(){ printf '%s\n' ''; }
    if dsm_update_run >/dev/null 2>&1; then fail "update run unexpectedly completed without a release package"; fi
    [[ -f "${PIPELINE_MARKER}" ]] || fail "update run did not enter pipeline when update-check returned 10"
)

(
    DSM_ROOT="${ROOT}"
    source "${ROOT}/update-manager/verify-release.sh"
    TEST_ROOT="$(mktemp -d)"; PACKAGE_VERSION="1.0.0"; PACKAGE_NAME="capivara-dsm-${PACKAGE_VERSION}"; PACKAGE_ROOT="${TEST_ROOT}/${PACKAGE_NAME}"; PACKAGE="${TEST_ROOT}/${PACKAGE_NAME}.tar.gz"
    trap 'rm -rf -- "${TEST_ROOT}"' EXIT
    mkdir -p "${PACKAGE_ROOT}/bin" "${PACKAGE_ROOT}/core"
    printf '%s\n' "${PACKAGE_VERSION}" >"${PACKAGE_ROOT}/version"
    printf '%s\n' '#!/usr/bin/env bash' >"${PACKAGE_ROOT}/bin/cap"
    printf '%s\n' '#!/usr/bin/env bash' >"${PACKAGE_ROOT}/core/bootstrap.sh"
    tar -czf "${PACKAGE}" -C "${TEST_ROOT}" "${PACKAGE_NAME}"
    VERIFY_CHECKSUM=1; log_error(){ :; }
    VALID_CHECKSUM="$(sha256sum "${PACKAGE}" | awk '{print $1}')"; INVALID_CHECKSUM="$(printf '0%.0s' {1..64})"
    verify_release "${PACKAGE}" "${VALID_CHECKSUM}" >/dev/null || fail "valid release checksum was rejected"
    if verify_release "${PACKAGE}" "${INVALID_CHECKSUM}" >/dev/null 2>&1; then fail "invalid release checksum was accepted"; fi
    if verify_release "${PACKAGE}" "" >/dev/null 2>&1; then fail "missing release checksum was accepted"; fi
)

PROCESS_GUARD="${ROOT}/update-manager/process-guard.sh"
[[ -f "${PROCESS_GUARD}" ]] || fail "update Process Guard module is missing"
grep -Fq 'GUARD="${NEW_SRC}/update-manager/process-guard.sh"' "${UPDATE}" || fail "update.sh does not load the Process Guard from the release source"
[[ "$(grep -Ec '^run_process_guard\(\)$' "${UPDATE}")" -eq 1 ]] || fail "run_process_guard function must exist exactly once"
[[ "$(grep -Ec "^[[:space:]]+run_process_guard[[:space:]]*$" "${UPDATE}")" -eq 2 ]] || fail "strict Process Guard must run after drain and after backup"
[[ "$(grep -Ec "^[[:space:]]+run_process_guard allow-managed[[:space:]]*$" "${UPDATE}")" -eq 1 ]] || fail "allow-managed Process Guard preflight must run exactly once"
grep -Fq 'process_guard_pre_update_allow_managed' "${UPDATE}" || fail "update.sh does not invoke the managed-instance preflight gate"
grep -Fq 'capture_game_instance_state' "${UPDATE}" || fail "update.sh does not capture active managed game instances"
grep -Fq 'stop_game_instances' "${UPDATE}" || fail "update.sh does not drain managed game instances"
grep -Fq 'restart_game_instances' "${UPDATE}" || fail "update.sh does not restore managed game instances"

(
    preflight_line="$(grep -nE "^[[:space:]]+run_process_guard allow-managed[[:space:]]*$" "${UPDATE}" | head -1 | cut -d: -f1)"
    capture_game_line="$(grep -nE "^[[:space:]]+capture_game_instance_state[[:space:]]*$" "${UPDATE}" | head -1 | cut -d: -f1)"
    capture_line="$(grep -nE "^[[:space:]]+capture_service_state[[:space:]]*$" "${UPDATE}" | head -1 | cut -d: -f1)"
    transaction_line="$(grep -nE "^[[:space:]]+UPDATE_TRANSACTION_STARTED=1[[:space:]]*$" "${UPDATE}" | head -1 | cut -d: -f1)"
    stop_game_line="$(grep -nE "^[[:space:]]+stop_game_instances[[:space:]]*$" "${UPDATE}" | head -1 | cut -d: -f1)"
    stop_line="$(grep -nE "^[[:space:]]+stop_services[[:space:]]*$" "${UPDATE}" | head -1 | cut -d: -f1)"
    strict_guard_line="$(grep -nE "^[[:space:]]+run_process_guard[[:space:]]*$" "${UPDATE}" | head -1 | cut -d: -f1)"
    [[ "${preflight_line}" =~ ^[0-9]+$ ]] || fail "managed preflight call line was not found"
    [[ "${capture_game_line}" =~ ^[0-9]+$ ]] || fail "capture_game_instance_state call line was not found"
    [[ "${capture_line}" =~ ^[0-9]+$ ]] || fail "capture_service_state call line was not found"
    [[ "${transaction_line}" =~ ^[0-9]+$ ]] || fail "update transaction marker line was not found"
    [[ "${stop_game_line}" =~ ^[0-9]+$ ]] || fail "stop_game_instances call line was not found"
    [[ "${stop_line}" =~ ^[0-9]+$ ]] || fail "stop_services call line was not found"
    [[ "${strict_guard_line}" =~ ^[0-9]+$ ]] || fail "strict Process Guard call line was not found"
    (( preflight_line < capture_game_line )) || fail "managed preflight runs after game-state capture"
    (( capture_game_line < capture_line )) || fail "game-state capture runs after DSM service-state capture"
    (( capture_line < transaction_line )) || fail "update transaction starts before service state capture"
    (( transaction_line < stop_line )) || fail "DSM services stop before update transaction starts"
    (( stop_line < stop_game_line )) || fail "managed game instances stop before reconciling DSM services"
    (( stop_game_line < strict_guard_line )) || fail "strict Process Guard runs before games are drained"
)
(
    while IFS= read -r line; do
        trimmed="$(printf '%s\n' "${line}" | sed 's/^[[:space:]]*//')"
        case "${trimmed}" in
            pkill|pkill\ *|killall|killall\ *) fail "Process Guard contains destructive process termination" ;;
            kill\ *) [[ "${trimmed}" =~ ^kill[[:space:]]+-0([[:space:]]|$) ]] || fail "Process Guard contains destructive kill command" ;;
        esac
    done <"${PROCESS_GUARD}"
)

(
    TEST_ROOT="$(mktemp -d)"; TEST_PID=""
    cleanup_process_guard_test(){
        if [[ -n "${TEST_PID}" ]] && kill -0 "${TEST_PID}" 2>/dev/null; then wait "${TEST_PID}" 2>/dev/null || true; fi
        rm -rf -- "${TEST_ROOT}"
    }
    trap cleanup_process_guard_test EXIT
    export DSM_ROOT="${TEST_ROOT}"; TEST_CGROUP_ROOT="${TEST_ROOT}/cgroup"; export PROCESS_GUARD_CGROUP_ROOT="${TEST_CGROUP_ROOT}"
    source "${PROCESS_GUARD}"
    INSTANCE_PATH="${DSM_ROOT}/instances/TestNode/dayz/test-instance"; PIDFILE="${INSTANCE_PATH}/runtime/process.pid"
    mkdir -p "${INSTANCE_PATH}/runtime"
    ACTIVE="$(process_guard_active_instances)"; [[ -z "${ACTIVE}" ]] || fail "Process Guard reports an active instance without a process"
    sleep 10 & TEST_PID=$!; printf '%s\n' "${TEST_PID}" >"${PIDFILE}"
    ACTIVE="$(process_guard_active_instances)"; [[ -n "${ACTIVE}" ]] || fail "Process Guard did not detect an active instance"
    grep -Fq "${TEST_PID}" <<<"${ACTIVE}" || fail "Process Guard active instance output lacks the PID"
    grep -Fq "test-instance" <<<"${ACTIVE}" || fail "Process Guard active instance output lacks the instance"
    if process_guard_assert_no_active_instances >/dev/null 2>&1; then fail "Process Guard allowed update with an active game instance"; fi
    if process_guard_assert_no_unmanaged_instances >/dev/null 2>&1; then fail "Process Guard allowed unmanaged PID-file runtime"; fi
    wait "${TEST_PID}"; TEST_PID=""
    ACTIVE="$(process_guard_active_instances)"; [[ -z "${ACTIVE}" ]] || fail "Process Guard treats a stale PID as active"
    process_guard_assert_no_active_instances >/dev/null || fail "Process Guard blocks update without active instances"

    ORPHAN_UNIT="capivara-instance-orphan-dayz.service"
    ORPHAN_CGROUP="${TEST_CGROUP_ROOT}/user.slice/user-test.slice/app.slice/${ORPHAN_UNIT}"
    mkdir -p "${ORPHAN_CGROUP}"
    sleep 10 & TEST_PID=$!; printf '%s\n' "${TEST_PID}" >"${ORPHAN_CGROUP}/cgroup.procs"
    ACTIVE="$(process_guard_active_instances)"; [[ -n "${ACTIVE}" ]] || fail "Process Guard did not detect an active transient unit"
    grep -Fq "${TEST_PID}" <<<"${ACTIVE}" || fail "Process Guard transient unit output lacks the PID"
    grep -Fq "${ORPHAN_UNIT}" <<<"${ACTIVE}" || fail "Process Guard transient unit output lacks the unit name"
    if process_guard_assert_no_active_instances >/dev/null 2>&1; then fail "strict Process Guard allowed an active managed unit"; fi
    process_guard_assert_no_unmanaged_instances >/dev/null || fail "managed systemd instance was incorrectly classified as unmanaged"
    MANAGED="$(process_guard_managed_active_instances)"
    grep -Fq "${ORPHAN_UNIT}" <<<"${MANAGED}" || fail "managed Process Guard output lacks the unit name"
    wait "${TEST_PID}"; TEST_PID=""
    ACTIVE="$(process_guard_active_instances)"; [[ -z "${ACTIVE}" ]] || fail "Process Guard treats an empty transient cgroup as active"
    process_guard_assert_no_active_instances >/dev/null || fail "Process Guard blocks update after transient unit becomes empty"
)
(
    source "${UPDATE}"
    GAME_INSTANCE_TIMEOUT=1
    declare -A TEST_GAME_STATE=(
        ["capivara-instance-dayz-a.service"]="active"
        ["capivara-instance-minecraft-b.service"]="active"
    )
    TEST_GAME_LOG="$(mktemp)"
    trap 'rm -f -- "${TEST_GAME_LOG}"' EXIT

    update_systemctl()
    {
        local action="${1:-}"
        case "${action}" in
            list-units)
                printf '%s loaded active running test\n' capivara-instance-dayz-a.service capivara-instance-minecraft-b.service
                ;;
            show)
                if [[ " $* " == *" --property=Environment "* ]]
                then
                    case "${2}" in
                        capivara-instance-dayz-a.service)
                            printf '%s\n' 'CAPIVARA_GAME_ID=dayz CAPIVARA_INSTANCE_ID=dayz-a'
                            ;;
                        *)
                            printf '%s\n' 'CAPIVARA_GAME_ID=minecraft CAPIVARA_INSTANCE_ID=minecraft-b CAPIVARA_ENVIRONMENT_ID=minecraft.bedrock.official'
                            ;;
                    esac
                elif [[ " $* " == *" --property=LoadState,ActiveState,SubState,MainPID "* ]]; then
                    if [[ "${TEST_GAME_STATE[${2}]:-inactive}" == active ]]; then
                        printf 'LoadState=loaded\nActiveState=active\nSubState=running\nMainPID=123\n'
                    else
                        printf 'LoadState=loaded\nActiveState=inactive\nSubState=dead\nMainPID=0\n'
                    fi
                else
                    printf 'LoadState=loaded\nActiveState=%s\n' "${TEST_GAME_STATE[${2}]:-inactive}"
                fi
                ;;
            is-active)
                local unit="${3:-${2:-}}"
                [[ "${TEST_GAME_STATE[${unit}]:-inactive}" == "active" ]]
                ;;
            kill)
                local unit="${4:-}"
                TEST_GAME_STATE["${unit}"]="inactive"
                printf 'kill-int %s\n' "${unit}" >>"${TEST_GAME_LOG}"
                ;;
            stop)
                TEST_GAME_STATE["${2}"]="inactive"
                printf 'stop %s\n' "${2}" >>"${TEST_GAME_LOG}"
                ;;
            start)
                TEST_GAME_STATE["${2}"]="active"
                printf 'start %s\n' "${2}" >>"${TEST_GAME_LOG}"
                ;;
            daemon-reload)
                printf 'daemon-reload\n' >>"${TEST_GAME_LOG}"
                ;;
            *)
                return 0
                ;;
        esac
    }

    capture_game_instance_state >/dev/null
    [[ "${#ACTIVE_GAME_UNITS[@]}" -eq 2 ]] || fail "managed drain did not capture active game units"
    stop_game_instances >/dev/null
    [[ "${TEST_GAME_STATE[capivara-instance-dayz-a.service]}" == "inactive" ]] || fail "DayZ unit was not drained"
    [[ "${TEST_GAME_STATE[capivara-instance-minecraft-b.service]}" == "inactive" ]] || fail "Minecraft unit was not drained"
    restart_game_instances >/dev/null
    [[ "${TEST_GAME_STATE[capivara-instance-dayz-a.service]}" == "active" ]] || fail "DayZ unit was not restored"
    [[ "${TEST_GAME_STATE[capivara-instance-minecraft-b.service]}" == "active" ]] || fail "Minecraft unit was not restored"
    [[ "$(grep -c "^kill-int capivara-instance-dayz-a.service$" "${TEST_GAME_LOG}")" -eq 1 ]] || fail "DayZ drain did not use SIGINT"
    [[ "$(grep -c "^stop capivara-instance-minecraft-b.service$" "${TEST_GAME_LOG}")" -eq 1 ]] || fail "non-DayZ drain did not use systemctl stop"
    [[ "$(grep -c "^stop capivara-instance-dayz-a.service$" "${TEST_GAME_LOG}")" -eq 0 ]] || fail "DayZ drain fell back to generic stop"
    [[ "$(grep -c "^start " "${TEST_GAME_LOG}")" -eq 2 ]] || fail "managed drain restored the wrong number of units"
)
(
    DSM_ROOT="${ROOT}"; source "${UPDATE_MANAGER}"; unset -f notify_dispatch 2>/dev/null || true; log_info(){ :; }
    dsm_update_notify "DSM Update" "Falha simulada"
) || fail "missing notification backend broke update manager"

(
    source "${UPDATE}"
    CASE_ROOT="$(mktemp -d)"; trap 'rm -rf -- "${CASE_ROOT}"' EXIT
    INSTALL_DIR="${CASE_ROOT}/installed"; STAGING_DIR="${CASE_ROOT}/staging"; NEW_SRC="${CASE_ROOT}/release"
    mkdir -p "${INSTALL_DIR}/config" "${INSTALL_DIR}/runtime/state" "${NEW_SRC}/config"
    touch "${INSTALL_DIR}/runtime/state/persisted"
    cat >"${INSTALL_DIR}/config/dsm.conf" <<'EOF_INSTALLED'
DSM_DATABASE_DRIVER="postgresql"
DSM_DATABASE=""
DSM_DATABASE_HOST="localhost"
DSM_DATABASE_PORT="5432"
DSM_DATABASE_NAME="capivara"
DSM_DATABASE_USER="capivara"
DSM_DATABASE_PASSWORD_FILE="/etc/capivara/secrets/database-password"
DSM_DATABASE_TLS="preferred"
EOF_INSTALLED
    cat >"${NEW_SRC}/config/dsm.conf" <<'EOF_RELEASE'
DSM_DATABASE_DRIVER="sqlite"
DSM_DATABASE="/opt/dsm/data/capivara.db"
DSM_DATABASE_HOST=""
DSM_DATABASE_PORT=""
DSM_DATABASE_NAME="capivara"
DSM_DATABASE_USER=""
DSM_DATABASE_PASSWORD_FILE=""
DSM_DATABASE_TLS="preferred"
EOF_RELEASE
    create_staging >/dev/null; preserve_data >/dev/null
    [[ -f "${STAGING_DIR}/runtime/state/persisted" ]] || fail "runtime state was not preserved"
    [[ ! -e "${STAGING_DIR}/config/config" ]] || fail "preservation nested config directories"
    grep -q '^DSM_DATABASE_DRIVER="postgresql"$' "${STAGING_DIR}/config/dsm.conf" || fail "installed PostgreSQL configuration was replaced by release defaults"
    grep -q '^DSM_DATABASE_HOST="localhost"$' "${STAGING_DIR}/config/dsm.conf" || fail "installed database host was not preserved"
    if grep -q '^DSM_DATABASE_DRIVER="sqlite"$' "${STAGING_DIR}/config/dsm.conf"; then fail "release SQLite configuration leaked into operational configuration"; fi
)

[[ -x "${ROOT}/bin/cap" ]] || fail "bin/cap is not executable"

echo "Update manager tests passed."
