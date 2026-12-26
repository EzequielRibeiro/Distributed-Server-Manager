#!/usr/bin/env bash
# =============================================================
# DSM Update Manager
#
# Atualização segura do Capivara Distributed Server Manager
# Safe update of Capivara Distributed Server Manager
#
# Recursos: | Features:
# - valida pacote DSM | validates DSM package
# - backup automático | automatic backup
# - staging temporário | temporary staging
# - rollback automático | automatic rollback
# - preserva dados do usuário | preserves user data
# - atualiza systemd | updates systemd
# - valida instalação final | validates final installation
#
# Uso: | Usage:
#
# sudo ./update.sh /caminho/DSM-nova-versao
# sudo ./update.sh /path/DSM-new-version
#
# Opções: | Options:
#
# --yes                 atualização automática | automatic update
# --allow-same-version  permite reinstalar a mesma versão | allows reinstalling the same version
# --allow-downgrade     permite instalar uma versão anterior | allows installing an older version
#
# =============================================================
# A versão é lida do arquivo version na raiz do pacote.

set -Eeuo pipefail

#############################################
# Versão do Update Manager
# Update Manager Version
#############################################
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -s "${SCRIPT_DIR}/version" ]]
then
    VERSION=$(tr -d '\r\n' <"${SCRIPT_DIR}/version")
else
    VERSION="unknown"
fi

#############################################
# Diretórios principais
# Main directories
#############################################
INSTALL_DIR="/opt/dsm"
CONFIG_FILE="${INSTALL_DIR}/config/dsm.conf"
BACKUP_DIR="/opt/dsm-backup"
UPDATE_BACKUP_RETENTION_DAYS="${DSM_UPDATE_BACKUP_RETENTION_DAYS:-14}"
STAGING_DIR="/opt/dsm-update-stage"
SYSTEMD_DIR="/etc/systemd/system"
CAP_LINK="/usr/local/bin/cap"

#############################################
# Usuário DSM | DSM User
#
# Será carregado do dsm.conf
# Will be loaded from dsm.conf
#############################################
DSM_USER=""
DSM_GROUP=""
DSM_HOME=""

#############################################
# Configuração DSM | DSM Configuration
#############################################
DSM_VERSION=""
INSTALLER_VERSION=""
DSM_DATA_DIR=""
DSM_DATABASE=""
DSM_DATABASE_DRIVER="sqlite"
DSM_DATABASE_HOST=""
DSM_DATABASE_PORT=""
DSM_DATABASE_NAME="capivara"
DSM_DATABASE_USER=""
DSM_DATABASE_PASSWORD_FILE=""
DSM_DATABASE_TLS="preferred"
INSTALL_LOG=""
INSTALL_DATE=""
SYSTEMD_ENABLED=1
DASHBOARD_ENABLED=1

#############################################
# Controle de execução | Execution control
#############################################
AUTO_YES=0
ALLOW_SAME_VERSION=0
ALLOW_DOWNGRADE=0
NO_BACKUP=0
NO_DRAIN_REPORT=0
NO_DRAIN_EXECUTE=0
# Test-only entrypoint; NOT a production flag or authorization.
NO_DRAIN_DISPOSABLE_MAIN=0
NEW_SRC=""
BACKUP_FILE=""
BACKUP_PART=""
BACKUP_PROCESS_PID=""
DATABASE_BACKUP_FILE=""
UPDATE_TRANSACTION_STARTED=0
UPDATE_FILES_STARTED=0
HYBRID_PRIVATE_ROTATE=0
HYBRID_BACKUP_WAS_ENABLED=0
# These trees are renamed on the same filesystem, never archived or copied.
PRESERVED_TREES=(
    "instances"
    "game-data"
    "runtime/hybrid-agent-state"
    "runtime/hybrid-instance-storage"
    # In-flight artifact uploads must survive the atomic release swap.
    "runtime/artifact-transfers"
)
COPIED_DURABLE_TREES=(
    "config"
    "data"
    "logs"
    "backups"
    "custom"
    ".local"
    ".steam"
    "runtime/state"
)
ACTIVE_SERVICES=()
STOP_SERVICES=()
RESTORE_SERVICES=()
DISCOVERED_SERVICES=()
SERVICE_ACTIVE_STATES=()
SERVICE_SUB_STATES=()
SERVICE_UNIT_STATES=()
SERVICE_TYPES=()
SERVICE_RESTART_POLICIES=()
ACTIVE_GAME_UNITS=()
GAME_INSTANCE_TIMEOUT="${DSM_UPDATE_GAME_INSTANCE_TIMEOUT:-60}"
READINESS_TIMEOUT="${DSM_UPDATE_READINESS_TIMEOUT:-60}"
READINESS_INTERVAL="${DSM_UPDATE_READINESS_INTERVAL:-2}"
OLD_VERSION=""
NEW_VERSION=""

print_usage() {
    cat <<'EOF_USAGE'
Usage: sudo ./update.sh [options] /path/DSM-new-version

Options:
  --yes                 Run without the interactive confirmation.
  --allow-same-version  Allow reinstalling the currently installed version.
  --allow-downgrade     Allow installing an older version.
  --no-backup           Skip the pre-update backup. Automatic rollback will not be available.

PostgreSQL recovery across multiple object owners:
  DSM_DATABASE_RECOVERY_USER           Separate maintenance superuser for backup, scratch proof and rollback.
  DSM_DATABASE_RECOVERY_PASSWORD_FILE  Password file for that login, when required.
  --no-drain            Read-only safety preflight; update remains blocked (exit 2).
  --no-drain-execute    Explicit audited transaction path; blocked until operational admission is proven.
  --no-drain-report     Read-only no-drain blockers; NEVER runs an update (exit 2).
  -h, --help            Show this help message.
EOF_USAGE
}

parse_arguments() {
    while [[ $# -gt 0 ]]
    do
        case "$1" in
            --yes)
                AUTO_YES=1
                ;;
            --allow-same-version)
                ALLOW_SAME_VERSION=1
                ;;
            --allow-downgrade)
                ALLOW_DOWNGRADE=1
                ;;
            --no-drain)
                echo "No-drain update is not yet homologated; refusing to update." >&2
                NO_DRAIN_REPORT=1
                ;;
            --no-drain-execute)
                # An explicit execution request is separate from the legacy
                # diagnostic contract; it never falls through to draining.
                NO_DRAIN_EXECUTE=1
                ;;
            --no-backup)
                NO_BACKUP=1
                ;;
            --no-drain-report)
                NO_DRAIN_REPORT=1
                ;;
            # Internal fixture-only main() exercise; deliberately undocumented.
            --dsm928-disposable-no-drain-main)
                NO_DRAIN_DISPOSABLE_MAIN=1
                ;;
            -h|--help)
                print_usage
                exit 0
                ;;
            --)
                shift
                break
                ;;
            -*)
                echo "Unknown option: $1" >&2
                print_usage >&2
                exit 2
                ;;
            *)
                if [[ -n "${NEW_SRC}" ]]
                then
                    echo "Only one DSM package directory may be specified." >&2
                    print_usage >&2
                    exit 2
                fi
                NEW_SRC="$1"
                ;;
        esac
        shift
    done

    if [[ $# -gt 0 ]]
    then
        if [[ -n "${NEW_SRC}" || $# -gt 1 ]]
        then
            echo "Only one DSM package directory may be specified." >&2
            print_usage >&2
            exit 2
        fi
        NEW_SRC="$1"
    fi
}

#############################################
# Logs
#############################################
LOG_DIR="${INSTALL_DIR}/logs"
INSTALL_LOG="${LOG_DIR}/update.log"

initialize_logging() {
    mkdir -p "${LOG_DIR}"
    exec > >(tee -a "${INSTALL_LOG}")
    exec 2>&1
}


# =============================================================
# Carregar configuração DSM existente
# Load existing DSM configuration
# =============================================================
load_configuration() {
    if [[ ! -f "${CONFIG_FILE}" ]]
    then
        echo
        echo "Configuração DSM não encontrada."
        echo "DSM configuration not found."
        exit 1
    fi
    echo
    echo "Carregando configuração DSM..."
    echo "Loading DSM configuration..."
    source "${CONFIG_FILE}"


    export DSM_DATABASE_DRIVER DSM_DATABASE DSM_DATABASE_HOST DSM_DATABASE_PORT
    export DSM_DATABASE_NAME DSM_DATABASE_USER DSM_DATABASE_PASSWORD_FILE
    export DSM_DATABASE_TLS
    if [[ -z "${DSM_USER:-}" ]]
    then
        echo "Usuário DSM não definido."
        echo "DSM user not defined."
        exit 1
    fi
    if [[ -z "${DSM_GROUP:-}" ]]
    then
        DSM_GROUP="${DSM_USER}"
    fi
    echo
    echo "Usuário | User DSM:"
    echo "${DSM_USER}"
    echo "Grupo | Group DSM:"
    echo "${DSM_GROUP}"
}

# =============================================================
# Validar conta de execução | Validate runtime account
# =============================================================
validate_runtime_account() {
    local ACCOUNT_HOME

    echo
    echo "Validando conta de execução DSM..."
    echo "Validating DSM runtime account..."

    if ! id -u "${DSM_USER}" >/dev/null 2>&1
    then
        echo
        echo "ERRO: usuário DSM inexistente: ${DSM_USER}"
        echo "ERROR: DSM user does not exist: ${DSM_USER}"
        echo "Corrija DSM_USER em ${CONFIG_FILE} antes de atualizar."
        echo "Correct DSM_USER in ${CONFIG_FILE} before updating."
        exit 1
    fi

    if ! getent group "${DSM_GROUP}" >/dev/null 2>&1
    then
        echo
        echo "ERRO: grupo DSM inexistente: ${DSM_GROUP}"
        echo "ERROR: DSM group does not exist: ${DSM_GROUP}"
        echo "Corrija DSM_GROUP em ${CONFIG_FILE} antes de atualizar."
        echo "Correct DSM_GROUP in ${CONFIG_FILE} before updating."
        exit 1
    fi

    if [[ -z "${DSM_HOME:-}" ]]
    then
        echo
        echo "ERRO: DSM_HOME não definido."
        echo "ERROR: DSM_HOME is not defined."
        echo "Corrija DSM_HOME em ${CONFIG_FILE} antes de atualizar."
        echo "Correct DSM_HOME in ${CONFIG_FILE} before updating."
        exit 1
    fi

    if [[ ! -d "${DSM_HOME}" ]]
    then
        echo
        echo "ERRO: diretório DSM_HOME inexistente: ${DSM_HOME}"
        echo "ERROR: DSM_HOME directory does not exist: ${DSM_HOME}"
        echo "Corrija DSM_HOME em ${CONFIG_FILE} antes de atualizar."
        echo "Correct DSM_HOME in ${CONFIG_FILE} before updating."
        exit 1
    fi

    ACCOUNT_HOME=$(getent passwd "${DSM_USER}" | cut -d: -f6) || ACCOUNT_HOME=""
    if [[ -n "${ACCOUNT_HOME}" ]] && [[ "${ACCOUNT_HOME}" != "${DSM_HOME}" ]]
    then
        echo
        echo "AVISO: DSM_HOME difere do home cadastrado para ${DSM_USER}."
        echo "WARNING: DSM_HOME differs from the registered home for ${DSM_USER}."
        echo "DSM_HOME: ${DSM_HOME}"
        echo "Home da conta | Account home: ${ACCOUNT_HOME}"
    fi

    echo "Conta DSM válida | DSM account is valid."
}

# =============================================================
# Validar pacote de atualização
# Validate update package
# =============================================================
validate_package() {
    echo
    echo "Validando pacote DSM..."
    echo "Validating DSM package..."
    REQUIRED_FILES=(
        "version"
        "bin/cap"
        "core/bootstrap.sh"
    )
    for FILE in "${REQUIRED_FILES[@]}"
    do
        if [[ ! -e "${NEW_SRC}/${FILE}" ]]
        then
            echo
            echo "Arquivo obrigatório ausente:"
            echo "Required file missing:"
            echo "${FILE}"
            exit 1
        fi
    done
    echo
    echo "Pacote válido."
    echo "Valid package."
}

# =============================================================
# Ler versões | Read versions
# =============================================================
read_versions() {
    echo
    if [[ -f "${INSTALL_DIR}/version" ]]
    then
        OLD_VERSION=$(cat "${INSTALL_DIR}/version")
    else
        OLD_VERSION="unknown"
    fi
    NEW_VERSION=$(cat "${NEW_SRC}/version")
    echo "Versão atual | Current version:"
    echo "${OLD_VERSION}"
    echo
    echo "Nova versão | New version:"
    echo "${NEW_VERSION}"
}

# =============================================================
# Política de versão semântica | Semantic version policy
# =============================================================
SEMVER_LIB="${SCRIPT_DIR}/core/semver.sh"

if [[ ! -f "${SEMVER_LIB}" ]]
then
    echo "ERRO: biblioteca SemVer não encontrada: ${SEMVER_LIB}" >&2
    echo "ERROR: SemVer library not found: ${SEMVER_LIB}" >&2
    exit 1
fi

# shellcheck source=core/semver.sh
source "${SEMVER_LIB}"

enforce_version_policy() {
    local COMPARISON

    if ! is_semver "${NEW_VERSION}"
    then
        echo "ERRO: versão do novo pacote não segue SemVer: ${NEW_VERSION}" >&2
        echo "ERROR: new package version is not valid SemVer: ${NEW_VERSION}" >&2
        exit 1
    fi
    if [[ "${OLD_VERSION}" == "unknown" ]]
    then
        echo "AVISO: versão instalada desconhecida; comparação ignorada."
        echo "WARNING: installed version is unknown; comparison skipped."
        return
    fi
    if ! is_semver "${OLD_VERSION}"
    then
        echo "ERRO: versão instalada não segue SemVer: ${OLD_VERSION}" >&2
        echo "ERROR: installed version is not valid SemVer: ${OLD_VERSION}" >&2
        exit 1
    fi

    COMPARISON=$(semver_compare "${NEW_VERSION}" "${OLD_VERSION}")
    if [[ "${COMPARISON}" -eq 0 && "${ALLOW_SAME_VERSION}" -ne 1 ]]
    then
        echo "Atualização bloqueada: a versão ${NEW_VERSION} já está instalada." >&2
        echo "Update blocked: version ${NEW_VERSION} is already installed." >&2
        echo "Use --allow-same-version somente para uma reinstalação intencional." >&2
        exit 1
    fi
    if [[ "${COMPARISON}" -lt 0 && "${ALLOW_DOWNGRADE}" -ne 1 ]]
    then
        echo "Downgrade bloqueado: ${OLD_VERSION} -> ${NEW_VERSION}." >&2
        echo "Downgrade blocked: ${OLD_VERSION} -> ${NEW_VERSION}." >&2
        echo "Use --allow-downgrade somente quando a reversão for intencional." >&2
        exit 1
    fi
}

# =============================================================
# Confirma atualização | Confirm update
# =============================================================
confirm_update() {
    if [[ "${AUTO_YES}" -eq 1 ]]
    then
        return
    fi
    echo
    read -rp "Continuar atualização? (s/N) | Continue update? (y/N): " ANSWER
    if [[ "${ANSWER}" != "s" && "${ANSWER}" != "S" && "${ANSWER}" != "y" && "${ANSWER}" != "Y" ]]
    then
        echo
        echo "Atualização cancelada."
        echo "Update cancelled."
        exit 0
    fi
}

# =============================================================
# Criar backup | Create backup
# =============================================================
format_bytes() {
    local BYTES="$1"
    if command -v numfmt >/dev/null 2>&1
    then
        numfmt --to=iec-i --suffix=B "${BYTES}"
    else
        printf '%s bytes' "${BYTES}"
    fi
}

wait_with_progress() {
    local PROCESS_PID="$1"
    local MESSAGE="$2"
    local PROGRESS_FILE="${3:-}"
    local STARTED_AT
    local NOW
    local ELAPSED
    local WRITTEN
    local SPINNER='|/-\'
    local INDEX=0
    local FRAME

    STARTED_AT=$(date +%s)
    while kill -0 "${PROCESS_PID}" 2>/dev/null
    do
        NOW=$(date +%s)
        ELAPSED=$((NOW - STARTED_AT))
        WRITTEN=""
        if [[ -n "${PROGRESS_FILE}" ]] && [[ -f "${PROGRESS_FILE}" ]]
        then
            WRITTEN=$(stat -c '%s' "${PROGRESS_FILE}" 2>/dev/null || printf '0')
            WRITTEN=" - $(format_bytes "${WRITTEN}") gravados | written"
        fi
        FRAME="${SPINNER:$((INDEX % ${#SPINNER})):1}"
        INDEX=$((INDEX + 1))
        printf '\r[%s] %s - %02d:%02d:%02d%s' \
            "${FRAME}" \
            "${MESSAGE}" \
            "$((ELAPSED / 3600))" \
            "$(((ELAPSED % 3600) / 60))" \
            "$((ELAPSED % 60))" \
            "${WRITTEN}"
        sleep 1
    done

    if ! wait "${PROCESS_PID}"
    then
        printf '\n'
        return 1
    fi
    printf '\r[OK] %s%40s\n' "${MESSAGE}" ''
}

cleanup_partial_backup() {
    if [[ -n "${BACKUP_PROCESS_PID}" ]] && kill -0 "${BACKUP_PROCESS_PID}" 2>/dev/null
    then
        kill "${BACKUP_PROCESS_PID}" 2>/dev/null || true
        wait "${BACKUP_PROCESS_PID}" 2>/dev/null || true
    fi
    BACKUP_PROCESS_PID=""

    if [[ -n "${BACKUP_PART}" ]] && [[ -e "${BACKUP_PART}" ]]
    then
        rm -f -- "${BACKUP_PART}" || true
    fi
}

create_backup() {
    local INSTALL_PARENT
    local INSTALL_NAME
    local INSTALL_BYTES

    echo
    echo "Criando backup da instalação atual..."
    echo "Creating backup of current installation..."
    mkdir -p "${BACKUP_DIR}"
    BACKUP_FILE="${BACKUP_DIR}/dsm-before-update-$(date +%Y%m%d-%H%M%S).tar.gz"
    BACKUP_PART="${BACKUP_FILE}.part"
    INSTALL_PARENT=$(dirname "${INSTALL_DIR}")
    INSTALL_NAME=$(basename "${INSTALL_DIR}")
    local -a BACKUP_EXCLUDES=()
    local TREE
    for TREE in "${PRESERVED_TREES[@]}"; do
        BACKUP_EXCLUDES+=(--exclude="${INSTALL_NAME}/${TREE}")
    done
    INSTALL_BYTES=$(installation_backup_size | awk '{print $1}')

    rm -f -- "${BACKUP_PART}"
    echo "Tamanho de origem | Source size: $(format_bytes "${INSTALL_BYTES}")"

    if command -v pv >/dev/null 2>&1
    then
        echo "Progresso detalhado habilitado por pv | Detailed progress enabled by pv."
        tar --acls --xattrs --selinux -cf - "${BACKUP_EXCLUDES[@]}" -C "${INSTALL_PARENT}" "${INSTALL_NAME}" \
            | pv --force --size "${INSTALL_BYTES}" --progress --timer --eta --rate --bytes \
            | gzip -c >"${BACKUP_PART}"
    else
        echo "pv não encontrado; exibindo progresso por tempo e bytes gravados."
        echo "pv not found; showing elapsed time and bytes written."
        tar --acls --xattrs --selinux -czf "${BACKUP_PART}" "${BACKUP_EXCLUDES[@]}" -C "${INSTALL_PARENT}" "${INSTALL_NAME}" &
        BACKUP_PROCESS_PID=$!
        wait_with_progress "${BACKUP_PROCESS_PID}" "Compactando backup | Compressing backup" "${BACKUP_PART}"
        BACKUP_PROCESS_PID=""
    fi

    echo "Validando integridade do backup... | Validating backup integrity..."
    gzip -t "${BACKUP_PART}" &
    BACKUP_PROCESS_PID=$!
    wait_with_progress "${BACKUP_PROCESS_PID}" "Validando backup | Validating backup"
    BACKUP_PROCESS_PID=""

    # Backups may contain authenticated SteamCMD session state and secrets.
    chmod 0600 -- "${BACKUP_PART}"
    mv -- "${BACKUP_PART}" "${BACKUP_FILE}"
    BACKUP_PART=""
    echo
    if [[ "${NO_BACKUP}" -eq 1 ]]
    then
        echo "Backup criado | Backup created:"
        echo "nenhum (--no-backup) | none (--no-backup)"
    else
        echo "Backup criado | Backup created:"
        echo "${BACKUP_FILE}"
    fi
}

# Keep every recent update snapshot, irrespective of the number created in a
# day. Also keep the newest verified snapshot even if it is older than the
# retention window. Never delete backups of uncertain validity.
# Fail closed: a gzip stream can be valid without containing a TAR snapshot.
backup_snapshot_is_readable() {
    local archive="$1" companion="$2"
    local listing=""
    [[ -s "${archive}" && -f "${archive}" && ! -L "${archive}" ]] || return 1
    gzip -t -- "${archive}" 2>/dev/null || return 1
    listing="$(tar -tzf "${archive}" 2>/dev/null)" || return 1
    [[ -n "${listing}" ]] || return 1
    if [[ "${DSM_DATABASE_DRIVER:-sqlite}" != "sqlite" ]]; then
        [[ -n "${companion}" && -s "${companion}" && -f "${companion}" && ! -L "${companion}" ]] || return 1
        if [[ "${DSM_DATABASE_DRIVER}" == "postgresql" ]]; then
            command -v pg_restore >/dev/null 2>&1 || return 1
            pg_restore --list "${companion}" >/dev/null 2>&1 || return 1
        fi
    fi
    return 0
}

prune_update_backups() {
    local days="${UPDATE_BACKUP_RETENTION_DAYS:-14}"
    local archive stem stamp epoch cutoff now selected="" companion=""
    local -a archives=()
    local -a expired=()

    if [[ ! "${days}" =~ ^[0-9]+$ ]] || (( ${#days} > 4 )) || (( 10#${days} < 1 )); then
        echo "Dias de retenção inválidos; nenhuma limpeza efetuada: ${days}" >&2
        return 0
    fi
    [[ -n "${BACKUP_DIR:-}" && "${BACKUP_DIR}" != "/" && -d "${BACKUP_DIR}" && ! -L "${BACKUP_DIR}" ]] || return 0
    now="$(date +%s)" || return 0
    cutoff=$((now - 10#${days} * 86400))

    mapfile -t archives < <(
        find "${BACKUP_DIR}" -maxdepth 1 -type f ! -type l \
            -name 'dsm-before-update-*.tar.gz' -printf '%f\n' | sort -r
    )
    for archive in "${archives[@]}"; do
        # Do not infer timestamps from file mtime; copying a backup changes it.
        stamp="${archive#dsm-before-update-}"
        stamp="${stamp%.tar.gz}"
        if [[ ! "${stamp}" =~ ^[0-9]{8}-[0-9]{6}$ ]]; then
            echo "Backup com data inválida preservado: ${archive}" >&2
            continue
        fi
        epoch="$(date -d "${stamp:0:4}-${stamp:4:2}-${stamp:6:2} ${stamp:9:2}:${stamp:11:2}:${stamp:13:2}" +%s 2>/dev/null)" || continue
        # Future timestamps and snapshots within N*24 hours are preserved.
        (( epoch < cutoff )) || continue
        expired+=("${archive}")
    done
    (( ${#expired[@]} > 0 )) || return 0

    # The latest valid expired snapshot is the fallback if no recent valid
    # backup survives. Validate gzip CRC and the database companion for
    # database-backed installations before allowing *any* deletion.
    for archive in "${archives[@]}"; do
        stem="${archive%.tar.gz}"
        companion=""
        if [[ -f "${BACKUP_DIR}/${stem}.database.dump" && ! -L "${BACKUP_DIR}/${stem}.database.dump" ]]; then
            companion="${BACKUP_DIR}/${stem}.database.dump"
        elif [[ -f "${BACKUP_DIR}/${stem}.database.sql" && ! -L "${BACKUP_DIR}/${stem}.database.sql" ]]; then
            companion="${BACKUP_DIR}/${stem}.database.sql"
        fi
        if [[ "${DSM_DATABASE_DRIVER:-sqlite}" != "sqlite" && ( -z "${companion}" || ! -s "${companion}" ) ]]; then
            continue
        fi
        if backup_snapshot_is_readable "${BACKUP_DIR}/${archive}" "${companion}"; then
            selected="${archive}"
            break
        fi
    done
    if [[ -z "${selected}" ]]; then
        echo "Nenhum backup íntegro encontrado; limpeza cancelada para evitar perda de rollback." >&2
        return 0
    fi

    echo "Retenção DSM: ${days} dias, preservando último backup íntegro (${selected})."
    for archive in "${expired[@]}"; do
        [[ "${archive}" == "${selected}" ]] && continue
        stem="${archive%.tar.gz}"
        # Conservative cleanup: never delete a damaged, incomplete or linked
        # backup or an unpaired dump. Those require manual investigation.
        [[ -f "${BACKUP_DIR}/${archive}" && ! -L "${BACKUP_DIR}/${archive}" ]] || continue
        companion=""
        if [[ -f "${BACKUP_DIR}/${stem}.database.dump" && ! -L "${BACKUP_DIR}/${stem}.database.dump" ]]; then
            companion="${BACKUP_DIR}/${stem}.database.dump"
        elif [[ -f "${BACKUP_DIR}/${stem}.database.sql" && ! -L "${BACKUP_DIR}/${stem}.database.sql" ]]; then
            companion="${BACKUP_DIR}/${stem}.database.sql"
        fi
        if [[ "${DSM_DATABASE_DRIVER:-sqlite}" != "sqlite" && ( -z "${companion}" || ! -s "${companion}" ) ]]; then
            continue
        fi
        backup_snapshot_is_readable "${BACKUP_DIR}/${archive}" "${companion}" || continue
        rm -f -- "${BACKUP_DIR}/${archive}" || continue
        [[ -z "${companion}" ]] || rm -f -- "${companion}"
    done
}


# Use the separate maintenance identity only for PostgreSQL snapshots and recovery.
run_update_database_recovery_command() (
    local MANAGER="$1" ACTION="$2"
    shift 2
    local -a OPTIONS=()
    if [[ "${DSM_DATABASE_DRIVER}" == "postgresql" ]]; then
        if [[ -z "${DSM_DATABASE_RECOVERY_USER:-}" \
            || "${DSM_DATABASE_RECOVERY_USER}" == "${DSM_DATABASE_USER:-}" ]]; then
            echo "PostgreSQL recovery requires a separate maintenance login." >&2
            return 1
        fi
        if [[ "${ACTION}" == "verify-recovery" ]]; then
            OPTIONS+=(--application-user "${DSM_DATABASE_USER:-}")
        elif [[ "${ACTION}" == "restore" ]]; then
            OPTIONS+=(--preserve-ownership)
        fi
        export DSM_DATABASE_USER="${DSM_DATABASE_RECOVERY_USER}"
        export DSM_DATABASE_PASSWORD_FILE="${DSM_DATABASE_RECOVERY_PASSWORD_FILE:-}"
        unset PGPASSWORD PGOPTIONS
    fi
    if [[ "${ACTION}" == "restore" ]]; then
        OPTIONS+=(--confirm-restore)
    fi
    umask 077
    # The manager can come from the authenticated release payload.
    python3 -B "${MANAGER}" --root "${INSTALL_DIR}" "${ACTION}" "${OPTIONS[@]}" "$@"
)

verify_database_recovery_admission() {
    [[ "${DSM_DATABASE_DRIVER}" == "postgresql" ]] || return 0
    if [[ "${NO_BACKUP}" -eq 1 ]]; then
        echo "PostgreSQL updates require a verified recovery backup." >&2
        return 1
    fi
    run_update_database_recovery_command "${NEW_SRC}/database/manager.py" verify-recovery
}

create_database_backup() {
    [[ "${DSM_DATABASE_DRIVER:-sqlite}" != "sqlite" ]] || return 0
    local MANAGER="${NEW_SRC}/database/manager.py"
    local SUFFIX="sql"
    [[ "${DSM_DATABASE_DRIVER}" != "postgresql" ]] || SUFFIX="dump"
    DATABASE_BACKUP_FILE="${BACKUP_FILE%.tar.gz}.database.${SUFFIX}"
    [[ -f "${MANAGER}" ]] \
        || { echo "Gerenciador multi-database ausente: ${MANAGER}" >&2; return 1; }
    echo "Criando backup consistente do banco ${DSM_DATABASE_DRIVER}..."
    run_update_database_recovery_command "${MANAGER}" backup "${DATABASE_BACKUP_FILE}" || return 1
    chmod 0600 -- "${DATABASE_BACKUP_FILE}" || return 1
    if [[ "${DSM_DATABASE_DRIVER}" == "postgresql" ]]; then
        run_update_database_recovery_command "${MANAGER}" verify-recovery "${DATABASE_BACKUP_FILE}" || return 1
    fi
}

restore_database_backup() {
    [[ -n "${DATABASE_BACKUP_FILE}" ]] || return 0
    [[ -f "${DATABASE_BACKUP_FILE}" ]] || {
        echo "Backup do banco ausente: ${DATABASE_BACKUP_FILE}" >&2
        return 1
    }
    local MANAGER="${NEW_SRC}/database/manager.py"
    [[ -f "${MANAGER}" ]] \
        || { echo "Gerenciador para restauração ausente: ${MANAGER}" >&2; return 1; }
    echo "Restaurando banco ${DSM_DATABASE_DRIVER} antes do rollback de arquivos..."
    run_update_database_recovery_command "${MANAGER}" restore "${DATABASE_BACKUP_FILE}"
}

# =============================================================
# Process Guard
# =============================================================

run_process_guard()
{
    local MODE="${1:-strict}"
    local GUARD

    GUARD="${NEW_SRC}/update-manager/process-guard.sh"

    if [[ ! -f "${GUARD}" ]]
    then
        echo
        echo "ERRO: Process Guard não encontrado."
        echo "ERROR: Process Guard not found."
        echo "${GUARD}"
        return 1
    fi

    # shellcheck source=/dev/null
    source "${GUARD}"

    if ! declare -F process_guard_pre_update >/dev/null
    then
        echo
        echo "ERRO: Process Guard inválido."
        echo "ERROR: Invalid Process Guard."
        echo "Função ausente: process_guard_pre_update"
        return 1
    fi

    echo
    echo "Verificando processos antes da atualização..."
    echo "Checking processes before update..."

    case "${MODE}" in
        allow-managed)
            if ! declare -F process_guard_pre_update_allow_managed >/dev/null
            then
                echo "Process Guard alvo não suporta drenagem automática de instâncias." >&2
                echo "Target Process Guard does not support automatic instance draining." >&2
                return 1
            fi
            process_guard_pre_update_allow_managed
            ;;
        strict)
            process_guard_pre_update
            ;;
        *)
            echo "Modo inválido do Process Guard: ${MODE}" >&2
            return 1
            ;;
    esac
}


# #928: Read-only process identity primitives for a future no-drain transaction.
# These functions do not authorize no-drain or change any systemd state.
# A transaction must capture identities before mutation and compare them after
# each transition and rollback. Never infer preservation from ActiveState alone.
declare -A NO_DRAIN_PID_SNAPSHOT=()
declare -A NO_DRAIN_START_SNAPSHOT=()

capture_no_drain_process_identities() {
    local UNIT PID START ACTIVE
    NO_DRAIN_PID_SNAPSHOT=()
    NO_DRAIN_START_SNAPSHOT=()
    for UNIT in "${ACTIVE_GAME_UNITS[@]}"; do
        [[ "${UNIT}" == capivara-instance-*.service ]] || return 1
        [[ ! -v 'NO_DRAIN_PID_SNAPSHOT[$UNIT]' ]] || return 1
        ACTIVE="$(systemctl show "${UNIT}" --property=ActiveState --value)" || return 1
        PID="$(systemctl show "${UNIT}" --property=MainPID --value)" || return 1
        START="$(systemctl show "${UNIT}" --property=ExecMainStartTimestampMonotonic --value)" || return 1
        [[ "${ACTIVE}" == active && "${PID}" =~ ^[0-9]+$ && "${START}" =~ ^[0-9]+$ ]] || return 1
        (( 10#${PID} > 1 && 10#${START} > 0 )) || return 1
        NO_DRAIN_PID_SNAPSHOT["${UNIT}"]="${PID}"
        NO_DRAIN_START_SNAPSHOT["${UNIT}"]="${START}"
    done
}

verify_no_drain_process_identities() {
    local UNIT PID START ACTIVE
    [[ "${#ACTIVE_GAME_UNITS[@]}" -eq "${#NO_DRAIN_PID_SNAPSHOT[@]}" ]] || return 1
    for UNIT in "${ACTIVE_GAME_UNITS[@]}"; do
        [[ "${UNIT}" == capivara-instance-*.service ]] || return 1
        [[ -n "${NO_DRAIN_PID_SNAPSHOT[${UNIT}]:-}" && -n "${NO_DRAIN_START_SNAPSHOT[${UNIT}]:-}" ]] || return 1
        ACTIVE="$(systemctl show "${UNIT}" --property=ActiveState --value)" || return 1
        PID="$(systemctl show "${UNIT}" --property=MainPID --value)" || return 1
        START="$(systemctl show "${UNIT}" --property=ExecMainStartTimestampMonotonic --value)" || return 1
        [[ "${ACTIVE}" == active && "${PID}" == "${NO_DRAIN_PID_SNAPSHOT[${UNIT}]}" && "${START}" == "${NO_DRAIN_START_SNAPSHOT[${UNIT}]}" ]] || return 1
    done
}

# #928: Fail-closed rollback verification for a future no-drain transaction.
# The caller must first capture identities and must supply an isolated,
# reviewed rollback callback. This helper does not authorize production use.
verify_no_drain_rollback() {
    local ROLLBACK_CALLBACK="${1:-}"
    [[ "${ROLLBACK_CALLBACK}" == rollback_no_drain_disposable_fixture ]] || {
        echo "No-drain rollback callback is not authorized." >&2
        return 2
    }
    # A callback name alone is insufficient authorization. The transaction
    # remains disabled unless a disposable fixture explicitly enables it.
    [[ "${NO_DRAIN_DISPOSABLE_ROLLBACK_ENABLED:-0}" == 1 ]] || {
        echo "No-drain rollback requires a disposable transaction fixture." >&2
        return 2
    }
    declare -F "${ROLLBACK_CALLBACK}" >/dev/null || {
        echo "No-drain rollback callback is missing." >&2
        return 2
    }
    # Never trust an environment flag alone: require an owner-controlled,
    # explicitly marked disposable workspace under /tmp.
    local FIXTURE_ROOT="${NO_DRAIN_DISPOSABLE_WORKSPACE:-}"
    [[ -n "${FIXTURE_ROOT}" && -d "${FIXTURE_ROOT}" && ! -L "${FIXTURE_ROOT}" ]] || return 2
    local FIXTURE_REAL
    FIXTURE_REAL="$(realpath -e -- "${FIXTURE_ROOT}")" || return 2
    [[ "${FIXTURE_REAL}" == /tmp/* && "${FIXTURE_REAL}" != /tmp ]] || return 2
    [[ -f "${FIXTURE_REAL}/fixture-owner" && ! -L "${FIXTURE_REAL}/fixture-owner" ]] || return 2
    [[ "$(cat -- "${FIXTURE_REAL}/fixture-owner")" == DSM928_DISPOSABLE_FIXTURE_V1 ]] || return 2
    verify_no_drain_process_identities || {
        echo "No-drain rollback refused: process identity already changed." >&2
        return 2
    }
    "${ROLLBACK_CALLBACK}" || {
        echo "No-drain rollback failed; manual recovery required." >&2
        return 1
    }
    verify_no_drain_process_identities || {
        echo "No-drain rollback changed a game process; manual recovery required." >&2
        return 1
    }
}

# #928: Disposable-only orchestration entry point for the identity and
# rollback guards. No production updater path calls this helper.
run_no_drain_disposable_transaction() {
    local APPLY_CALLBACK="${1:-}" ROLLBACK_CALLBACK="${2:-}"
    [[ "${APPLY_CALLBACK}" == apply_no_drain_disposable_fixture ]] || return 2
    [[ "${ROLLBACK_CALLBACK}" == rollback_no_drain_disposable_fixture ]] || return 2
    [[ "${NO_DRAIN_DISPOSABLE_ROLLBACK_ENABLED:-0}" == 1 ]] || return 2
    declare -F "${APPLY_CALLBACK}" >/dev/null || return 2
    declare -F "${ROLLBACK_CALLBACK}" >/dev/null || return 2
    # Reuse the rollback guard to validate the fixture before any mutation.
    # A no-op preflight callback must not modify the fixture.
    capture_no_drain_process_identities || return 2
    verify_no_drain_process_identities || return 2
    local FIXTURE_ROOT="${NO_DRAIN_DISPOSABLE_WORKSPACE:-}" FIXTURE_REAL
    [[ -n "${FIXTURE_ROOT}" && -d "${FIXTURE_ROOT}" && ! -L "${FIXTURE_ROOT}" ]] || return 2
    FIXTURE_REAL="$(realpath -e -- "${FIXTURE_ROOT}")" || return 2
    [[ "${FIXTURE_REAL}" == /tmp/* && "${FIXTURE_REAL}" != /tmp ]] || return 2
    [[ -f "${FIXTURE_REAL}/fixture-owner" && ! -L "${FIXTURE_REAL}/fixture-owner" ]] || return 2
    [[ "$(cat -- "${FIXTURE_REAL}/fixture-owner")" == DSM928_DISPOSABLE_FIXTURE_V1 ]] || return 2
    # Never run a mutable shell-only transaction without a durable journal.
    # The Python isolated composer owns journaling and crash recovery; this
    # wrapper is intentionally unavailable until it is wired to that owner.
    [[ "${NO_DRAIN_DURABLE_TRANSACTION_OWNER:-}" == "python-isolated-compose" ]] || {
        echo "No-drain shell transaction refused: durable journal owner missing." >&2
        return 2
    }
    [[ -d "${FIXTURE_REAL}/dsm928-composite-journal"
       && ! -L "${FIXTURE_REAL}/dsm928-composite-journal"
       && -f "${FIXTURE_REAL}/dsm928-composite-journal/game-uptime-transaction.json" ]] || {
        echo "No-drain shell transaction refused: durable transaction journal missing." >&2
        return 2
    }
    # #928 stage 7: a synthetic contract is not an operational compatibility
    # proof. Require an explicit, non-mutating compatibility callback and
    # refuse to apply if it is missing or returns a nonzero status.
    declare -F verify_no_drain_disposable_compatibility >/dev/null || {
        echo "No-drain transaction refused: compatibility verifier missing." >&2
        return 2
    }
    verify_no_drain_disposable_compatibility || {
        echo "No-drain transaction refused: incompatible controller/agent/supervisor." >&2
        return 2
    }
    verify_no_drain_process_identities || return 2
    if "${APPLY_CALLBACK}" && verify_no_drain_process_identities; then
        return 0
    fi
    verify_no_drain_rollback "${ROLLBACK_CALLBACK}" || return 1
    return 1
}

# =============================================================
# Drenagem automática de instâncias gerenciadas
# Automatic managed game-instance drain
# =============================================================
update_systemctl() {
    local LIMIT=15 STATUS
    case "$1" in
        start|stop|disable) LIMIT=60 ;;
        daemon-reload) LIMIT=30 ;;
    esac
    timeout --kill-after=2s "${LIMIT}s" systemctl "$@" && return 0
    STATUS=$?
    case "${STATUS}:$1" in
        124:*|137:*) echo "[ERROR] systemctl timed out: $*" >&2 ;;
        *:show|*:list-units) echo "[ERROR] Inconclusive systemd query (exit ${STATUS}): $*" >&2 ;;
        *) echo "[ERROR] systemctl failed (exit ${STATUS}): $*" >&2 ;;
    esac
    return "${STATUS}"
}

capture_game_instance_state()
{
    local UNIT
    local ACTIVE_STATE INVENTORY PROPERTIES

    ACTIVE_GAME_UNITS=()
    INVENTORY="$(update_systemctl list-units --type=service --all --no-legend --plain \
        'capivara-instance-*.service')" || return 1

    while read -r UNIT _
    do
        [[ -n "${UNIT}" ]] || continue
        case "${UNIT}" in
            capivara-instance-*.service)
                ;;
            *)
                continue
                ;;
        esac

        PROPERTIES="$(update_systemctl show "${UNIT}" --property=LoadState,ActiveState)" || return 1
        if ! grep -qx 'LoadState=loaded' <<<"${PROPERTIES}"; then
            echo "[ERROR] Inconclusive instance inventory: ${UNIT}: ${PROPERTIES}" >&2
            return 1
        fi
        ACTIVE_STATE="$(sed -n 's/^ActiveState=//p' <<<"${PROPERTIES}")"
        case "${ACTIVE_STATE}" in
            active|activating|reloading) ACTIVE_GAME_UNITS+=("${UNIT}") ;;
            inactive|failed) ;;
            *) echo "[ERROR] Inconclusive instance state: ${UNIT} (${ACTIVE_STATE})" >&2; return 1 ;;
        esac
    done <<<"${INVENTORY}"

    echo
    echo "Instâncias gerenciadas ativas | Managed active instances: ${#ACTIVE_GAME_UNITS[@]}"
    for UNIT in "${ACTIVE_GAME_UNITS[@]}"
    do
        echo "  ${UNIT}"
    done
}


wait_for_game_instance_state() {
    local UNIT="${1:?unit required}" TARGET="$2"
    local DEADLINE=$((SECONDS + GAME_INSTANCE_TIMEOUT))
    local PROPERTIES STATUS

    while true; do
        if PROPERTIES="$(update_systemctl show "${UNIT}" --property=LoadState,ActiveState,SubState,MainPID)"; then
            :
        else
            STATUS=$?
            (( STATUS == 124 || STATUS == 137 )) && return 124
            return 2
        fi
        if ! grep -qx 'LoadState=loaded' <<<"${PROPERTIES}" \
            || ! grep -Eq '^ActiveState=(active|inactive|activating|deactivating|reloading|failed)$' <<<"${PROPERTIES}" \
            || ! grep -Eq '^MainPID=[0-9]+$' <<<"${PROPERTIES}"
        then
            echo "[ERROR] Inconclusive systemd properties for ${UNIT}: ${PROPERTIES}" >&2
            return 2
        fi
        if grep -qx 'ActiveState=failed' <<<"${PROPERTIES}"; then
            echo "[ERROR] Instance execution failed: ${UNIT}" >&2
            return 1
        fi
        if [[ "${TARGET}" == inactive ]]; then
            if grep -qx 'ActiveState=inactive' <<<"${PROPERTIES}" \
                && grep -qx 'MainPID=0' <<<"${PROPERTIES}"; then
                return 0
            fi
        elif grep -qx 'ActiveState=active' <<<"${PROPERTIES}" \
            && grep -qx 'SubState=running' <<<"${PROPERTIES}" \
            && grep -Eq '^MainPID=[1-9][0-9]*$' <<<"${PROPERTIES}"; then
            return 0
        fi
        if (( SECONDS >= DEADLINE )); then
            echo "[ERROR] Timeout waiting for ${UNIT} to become ${TARGET}: ${PROPERTIES}" >&2
            return 124
        fi
        sleep 1
    done
}

wait_for_game_instance_inactive() {
    wait_for_game_instance_state "$1" inactive
}

wait_for_game_instance_active() {
    wait_for_game_instance_state "$1" active
}

stop_game_instance()
{
    local UNIT="${1:?unit required}"
    local GAME_ID ENVIRONMENT

    ENVIRONMENT="$(update_systemctl show "${UNIT}" --property=Environment --value)" || return 1
    GAME_ID="$(tr ' ' '\n' <<<"${ENVIRONMENT}" |
        awk -F= '$1 == "CAPIVARA_GAME_ID" { print tolower($2); exit }')" || return 1
    if [[ -z "${GAME_ID}" ]]; then
        echo "[ERROR] Cannot determine game shutdown method for ${UNIT}." >&2
        return 1
    fi

    if [[ "${GAME_ID}" == "minecraft" ]]; then
        case " ${ENVIRONMENT} " in
            *" CAPIVARA_ENVIRONMENT_ID=minecraft.java."*)
                timeout --kill-after=2s "$((GAME_INSTANCE_TIMEOUT + 2))s" \
                    python3 -B "${SCRIPT_DIR}/update-manager/minecraft-native-stop.py" "${UNIT}" "${GAME_INSTANCE_TIMEOUT}"
                return $?
                ;;
            *" CAPIVARA_ENVIRONMENT_ID=minecraft.bedrock."*) ;;
            *) echo "[ERROR] Cannot confirm Minecraft runtime for ${UNIT}." >&2; return 1 ;;
        esac
    fi

    if [[ "${GAME_ID}" == "dayz" ]]
    then
        echo "Encerramento gracioso DayZ | Graceful DayZ shutdown: ${UNIT}"
        # Bohemia documents Ctrl+C/SIGINT as the Linux daemon stop path for
        # DayZ.  Do not fall back to SIGTERM here: if the server does not
        # complete its native save/exit within the budget, fail the update
        # before mutating DSM files.
        update_systemctl kill --kill-whom=main --signal=SIGINT "${UNIT}" || return 1
    else
        update_systemctl stop "${UNIT}" || return 1
    fi

    wait_for_game_instance_inactive "${UNIT}"
}


stop_game_instances()
{
    local UNIT

    [[ "${#ACTIVE_GAME_UNITS[@]}" -gt 0 ]] || return 0

    echo
    echo "Drenando instâncias de jogo gerenciadas..."
    echo "Draining managed game instances..."

    for UNIT in "${ACTIVE_GAME_UNITS[@]}"
    do
        echo "Parando instância | Stopping instance: ${UNIT}"
        stop_game_instance "${UNIT}" || return 1
        echo "[OK] ${UNIT} parado | stopped."
    done
}


restart_game_instances()
{
    local UNIT
    local RECOVERY_FAILED=0

    [[ "${#ACTIVE_GAME_UNITS[@]}" -gt 0 ]] || return 0

    echo
    echo "Restaurando instâncias que estavam ativas..."
    echo "Restoring game instances..."

    update_systemctl daemon-reload || {
        echo "[ERROR] Game recovery daemon-reload failed." >&2
        return 1
    }

    for UNIT in "${ACTIVE_GAME_UNITS[@]}"
    do
        echo "Iniciando instância | Starting instance: ${UNIT}"
        if ! update_systemctl start "${UNIT}"; then
            echo "[ERROR] Game recovery could not start ${UNIT}." >&2
            RECOVERY_FAILED=1
            continue
        fi
        if ! wait_for_game_instance_active "${UNIT}"; then
            echo "[ERROR] Game recovery readiness failed for ${UNIT}." >&2
            RECOVERY_FAILED=1
            continue
        fi
        echo "[OK] ${UNIT} restaurado | restored."
    done
    if [[ "${RECOVERY_FAILED}" -ne 0 ]]; then
        echo "[ERROR] One or more previously active games could not be recovered." >&2
        return 1
    fi
}

# =============================================================
# Parar serviços DSM | Stop DSM services
# =============================================================
capture_service_state() {
    local SERVICE_FILE
    local SERVICE_NAME LOADED_UNITS
    local -a CANDIDATES=()
    local -A SEEN=()
    local ACTIVE_STATE
    local SUB_STATE
    local UNIT_STATE
    local SERVICE_TYPE
    local RESTART_POLICY

    ACTIVE_SERVICES=()
    STOP_SERVICES=()
    RESTORE_SERVICES=()
    DISCOVERED_SERVICES=()
    SERVICE_ACTIVE_STATES=()
    SERVICE_SUB_STATES=()
    SERVICE_UNIT_STATES=()
    SERVICE_TYPES=()
    SERVICE_RESTART_POLICIES=()
    for SERVICE_FILE in "${SYSTEMD_DIR}"/dsm-*.service
    do
        [[ -e "${SERVICE_FILE}" ]] || continue
        CANDIDATES+=("${SERVICE_FILE##*/}")
    done

    # Running helper instances can exist only in systemd's loaded inventory.
    LOADED_UNITS="$(update_systemctl list-units --type=service --all --full --plain --no-legend \
        --state=active,activating,deactivating,reloading,failed 'dsm-*.service')" || return 1
    while read -r SERVICE_NAME _; do
        [[ "${SERVICE_NAME}" == dsm-*.service ]] || continue
        CANDIDATES+=("${SERVICE_NAME}")
    done <<<"${LOADED_UNITS}"

    for SERVICE_NAME in "${CANDIDATES[@]}"; do
        # An uninstantiated template has no runtime state to query.
        [[ "${SERVICE_NAME}" != *@.service ]] || continue
        [[ -z "${SEEN[${SERVICE_NAME}]:-}" ]] || continue
        SEEN["${SERVICE_NAME}"]=1
        ACTIVE_STATE=$(update_systemctl show "${SERVICE_NAME}" --property=ActiveState --value) || return 1
        SUB_STATE=$(update_systemctl show "${SERVICE_NAME}" --property=SubState --value) || return 1
        SERVICE_TYPE=$(update_systemctl show "${SERVICE_NAME}" --property=Type --value) || return 1
        RESTART_POLICY=$(update_systemctl show "${SERVICE_NAME}" --property=Restart --value) || return 1
        UNIT_STATE=$(update_systemctl show "${SERVICE_NAME}" --property=UnitFileState --value) || return 1
        case "${ACTIVE_STATE}" in
            active|activating|reloading|inactive|failed) ;;
            *) echo "[ERROR] Inconclusive service state: ${SERVICE_NAME} (${ACTIVE_STATE})" >&2; return 1 ;;
        esac
        if [[ -z "${SUB_STATE}" || -z "${SERVICE_TYPE}" || -z "${RESTART_POLICY}" || -z "${UNIT_STATE}" ]]; then
            echo "[ERROR] Incomplete service properties: ${SERVICE_NAME}" >&2
            return 1
        fi

        DISCOVERED_SERVICES+=("${SERVICE_NAME}")
        SERVICE_ACTIVE_STATES+=("${ACTIVE_STATE}")
        SERVICE_SUB_STATES+=("${SUB_STATE}")
        SERVICE_UNIT_STATES+=("${UNIT_STATE}")
        SERVICE_TYPES+=("${SERVICE_TYPE}")
        SERVICE_RESTART_POLICIES+=("${RESTART_POLICY}")

        case "${ACTIVE_STATE}" in
            active|activating|reloading)
                # Never stop an in-flight private backup to make room for an update.
                if [[ "${SERVICE_NAME}" == dsm-hybrid-agent-backup-create@*.service ]]; then
                    echo "[ERROR] Hybrid backup active; wait for completion." >&2
                    return 1
                fi
                ACTIVE_SERVICES+=("${SERVICE_NAME}")
                STOP_SERVICES+=("${SERVICE_NAME}")
                ;;
        esac

        # Disabled services are never started by an update, even when they
        # happened to be running manually. Failed enabled units are retried.
        case "${UNIT_STATE}:${ACTIVE_STATE}" in
            enabled:active|enabled:activating|enabled:reloading|enabled:failed|enabled-runtime:active|enabled-runtime:activating|enabled-runtime:reloading|enabled-runtime:failed)
                RESTORE_SERVICES+=("${SERVICE_NAME}")
                ;;
        esac

        printf '  %s active=%s sub=%s enabled=%s type=%s restart=%s\n' \
            "${SERVICE_NAME}" "${ACTIVE_STATE}" "${SUB_STATE}" "${UNIT_STATE}" \
            "${SERVICE_TYPE}" "${RESTART_POLICY}"
    done

    echo
    echo "Serviços registrados | Services recorded: ${#DISCOVERED_SERVICES[@]}"
    echo "Serviços a restaurar | Services to restore: ${#RESTORE_SERVICES[@]}"
}

stop_services() {
    local SERVICE_NAME

    echo
    echo "Parando serviços DSM..."
    echo "Stopping DSM services..."
    for SERVICE_NAME in "${STOP_SERVICES[@]}"
    do
        echo "Parando | Stopping ${SERVICE_NAME}"
        update_systemctl stop "${SERVICE_NAME}" || return 1
        wait_for_game_instance_state "${SERVICE_NAME}" inactive || return 1
    done
    echo
    echo "Serviços parados."
    echo "Services stopped."
}

# =============================================================
# Criar ambiente staging | Create staging environment
# =============================================================
create_staging() {
    echo
    echo "Criando ambiente temporário..."
    echo "Creating temporary environment..."
    rm -rf "${STAGING_DIR}"
    mkdir -p "${STAGING_DIR}"
    rsync -a "${NEW_SRC}/" "${STAGING_DIR}/"
    echo
    echo "Staging criado | Staging created."
}

# =============================================================
# Preservar somente dados duráveis | Preserve durable data only
# =============================================================
preserve_data() {
    echo
    echo "Preservando dados duráveis existentes..."
    echo "Preserving existing durable data..."

    # Explicit allowlist. Product code, caches, temporary workspaces and
    # retired top-level directories must always come from the new package.
    local ITEM
    for ITEM in "${COPIED_DURABLE_TREES[@]}"; do
        local SOURCE="${INSTALL_DIR}/${ITEM}" TARGET="${STAGING_DIR}/${ITEM}"
        [[ -e "${SOURCE}" || -L "${SOURCE}" ]] || continue
        mkdir -p -- "$(dirname "${TARGET}")"
        echo "Preservando | Preserving: ${ITEM}"
        rsync -aAX -- "${SOURCE}" "$(dirname "${TARGET}")/"
    done

    # Copy the parent directory metadata without retaining its release files.
    rsync -aAX --exclude='*' "${INSTALL_DIR}/" "${STAGING_DIR}/"
    if [[ -d "${INSTALL_DIR}/runtime" ]]; then
        mkdir -p "${STAGING_DIR}/runtime"
        rsync -aAX --exclude='*' "${INSTALL_DIR}/runtime/" "${STAGING_DIR}/runtime/"
    fi

    echo
    echo "Dados duráveis preservados."
    echo "Durable data preserved."
}

# =============================================================
# Validar staging | Validate staging
# =============================================================
validate_staging() {
    echo
    echo "Validando nova instalação..."
    echo "Validating new installation..."
    REQUIRED=(
        "bin/cap"
        "core/bootstrap.sh"
    )
    for FILE in "${REQUIRED[@]}"
    do
        if [[ ! -f "${STAGING_DIR}/${FILE}" ]]
        then
            echo
            echo "Falha no staging | Staging failure."
            echo "Arquivo ausente | Missing file:"
            echo "${FILE}"
            exit 1
        fi
    done
    echo
    echo "Staging validado | Staging validated."
}

# =============================================================
# Aplicar atualização | Apply update
# =============================================================
# Protected data remains outside both disposable installation and staging.
# A stale holding directory is never deleted: fail closed after SIGKILL/power loss.
installation_backup_size() {
    local TREE
    local -a EXCLUDES=()
    for TREE in "${PRESERVED_TREES[@]}"; do
        EXCLUDES+=(--exclude="${INSTALL_DIR}/${TREE}")
    done
    du -sb "${EXCLUDES[@]}" "${INSTALL_DIR}"
}

validate_preserved_data() {
    local HOLD="${INSTALL_DIR}.update-preserved" TREE PATHNAME
    command -v mountpoint >/dev/null || { echo "Required command missing: mountpoint" >&2; return 1; }
    if [[ -L "${INSTALL_DIR}/runtime" ]]; then
        echo "Linked runtime root requires separate storage migration before update." >&2
        return 1
    fi
    if [[ -e "${HOLD}" || -L "${HOLD}" || -e "${INSTALL_DIR}.update-restore" ]]; then
        echo "Unfinished update data exists: ${HOLD}. Recover it before retrying; do not delete it." >&2
        return 1
    fi
    for TREE in "${PRESERVED_TREES[@]}"; do
        PATHNAME="${INSTALL_DIR}/${TREE}"
        [[ -e "${PATHNAME}" || -L "${PATHNAME}" ]] || continue
        if mountpoint -q "${PATHNAME}" || [[ "$(stat -c %d "${PATHNAME}")" != "$(stat -c %d "$(dirname "${INSTALL_DIR}")")" ]]; then
            echo "Cannot rename protected data across filesystems or mountpoints: ${PATHNAME}" >&2
            return 1
        fi
    done
}

park_preserved_data() {
    local HOLD="${INSTALL_DIR}.update-preserved" TREE SOURCE TARGET
    [[ ! -L "${HOLD}" ]] || return 1
    mkdir -p "${HOLD}" || return 1
    for TREE in "${PRESERVED_TREES[@]}"; do
        SOURCE="${INSTALL_DIR}/${TREE}"; TARGET="${HOLD}/${TREE}"
        [[ -e "${SOURCE}" || -L "${SOURCE}" ]] || continue
        if [[ -e "${TARGET}" || -L "${TARGET}" ]]; then
            echo "Conflicting protected data: ${SOURCE} and ${TARGET}; nothing removed." >&2
            return 1
        fi
        mkdir -p "$(dirname "${TARGET}")" || return 1
        mv -T -- "${SOURCE}" "${TARGET}" || return 1
    done
}

attach_preserved_data() {
    local HOLD="${INSTALL_DIR}.update-preserved" TREE SOURCE TARGET
    local ROOT_MTIME RUNTIME_MTIME=""
    ROOT_MTIME="$(stat -c %y -- "${INSTALL_DIR}")" || return 1
    if [[ -d "${INSTALL_DIR}/runtime" ]]; then
        RUNTIME_MTIME="$(stat -c %y -- "${INSTALL_DIR}/runtime")" || return 1
    fi
    for TREE in "${PRESERVED_TREES[@]}"; do
        SOURCE="${HOLD}/${TREE}"; TARGET="${INSTALL_DIR}/${TREE}"
        [[ -e "${SOURCE}" || -L "${SOURCE}" ]] || continue
        # Only an empty package placeholder is safe to replace.
        if [[ -e "${TARGET}" || -L "${TARGET}" ]]; then
            [[ -d "${TARGET}" && ! -L "${TARGET}" ]] || return 1
            rmdir -- "${TARGET}" || return 1
        fi
        mkdir -p "$(dirname "${TARGET}")" || return 1
        mv -T -- "${SOURCE}" "${TARGET}" || return 1
    done
    touch -m -d "${ROOT_MTIME}" -- "${INSTALL_DIR}" || return 1
    if [[ -n "${RUNTIME_MTIME}" ]]; then
        touch -m -d "${RUNTIME_MTIME}" -- "${INSTALL_DIR}/runtime" || return 1
    fi
    if [[ -d "${HOLD}" ]]; then
        rmdir "${HOLD}/runtime" 2>/dev/null || true
        rmdir "${HOLD}" || return 1
    fi
}

apply_update() {
    echo
    echo "Aplicando nova versão DSM..."
    echo "Applying new DSM version..."
    if [[ ! -d "${STAGING_DIR}" ]]
    then
        echo "Staging inexistente | Staging does not exist."
        exit 1
    fi
    local TREE
    for TREE in "${PRESERVED_TREES[@]}"; do
        if [[ -e "${STAGING_DIR}/${TREE}" || -L "${STAGING_DIR}/${TREE}" ]]; then
            [[ -d "${STAGING_DIR}/${TREE}" && ! -L "${STAGING_DIR}/${TREE}" ]] || return 1
            rmdir "${STAGING_DIR}/${TREE}" || return 1
        fi
    done
    # Check once more before starting the file transaction. Revoke future
    # helper starts before replacing product files, with rollback available.
    if [[ "${HYBRID_PRIVATE_ROTATE}" -eq 1 ]]; then
        hybrid_backup_idle || return 1
    fi
    UPDATE_FILES_STARTED=1
    if [[ "${HYBRID_PRIVATE_ROTATE}" -eq 1 ]]; then
        revoke_hybrid_backup_starts || return 1
    fi
    park_preserved_data || return 1
    rm -rf "${INSTALL_DIR}" || return 1
    mv "${STAGING_DIR}" "${INSTALL_DIR}" || return 1
    attach_preserved_data || return 1
    echo
    echo "Arquivos atualizados."
    echo "Files updated."
}

update_version_file() {
    echo "${NEW_VERSION}" > "${INSTALL_DIR}/version"
}

update_configuration_version() {
    local KEY
    for KEY in DSM_VERSION INSTALLER_VERSION
    do
        if grep -q "^${KEY}=" "${CONFIG_FILE}"
        then
            sed -i "s|^${KEY}=.*|${KEY}=\"${NEW_VERSION}\"|" "${CONFIG_FILE}"
        else
            printf '%s="%s"\n' "${KEY}" "${NEW_VERSION}" >>"${CONFIG_FILE}"
        fi
    done

    if ! grep -q '^DSM_DATA_DIR=' "${CONFIG_FILE}"
    then
        printf 'DSM_DATA_DIR="%s/data"\n' "${INSTALL_DIR}" >>"${CONFIG_FILE}"
    fi
    if ! grep -q '^DSM_DATABASE=' "${CONFIG_FILE}"
    then
        printf 'DSM_DATABASE="%s/data/capivara.db"\n' "${INSTALL_DIR}" >>"${CONFIG_FILE}"
    fi
    if ! grep -q '^DSM_DATABASE_DRIVER=' "${CONFIG_FILE}"
    then
        printf 'DSM_DATABASE_DRIVER="sqlite"\n' >>"${CONFIG_FILE}"
    fi
}

migrate_database() {
    local MANAGER="${INSTALL_DIR}/database/manager.py"

    echo
    echo "Aplicando migrações do banco de dados..."
    echo "Applying database migrations..."
    if [[ ! -f "${MANAGER}" ]]
    then
        echo "Gerenciador de banco ausente | Database manager missing: ${MANAGER}"
        exit 1
    fi
    python3 -B "${MANAGER}" --root "${INSTALL_DIR}" migrate
}

# =============================================================
# Corrigir permissões | Fix permissions
# =============================================================
product_paths() {
    local TREE
    local -a PRUNE=()
    for TREE in "${PRESERVED_TREES[@]}" "${COPIED_DURABLE_TREES[@]}"; do
        [[ ${#PRUNE[@]} -eq 0 ]] || PRUNE+=(-o)
        PRUNE+=(-path "${INSTALL_DIR}/${TREE}")
    done
    find "${INSTALL_DIR}" \( "${PRUNE[@]}" \) -prune -o \
        ! -path "${INSTALL_DIR}" ! -path "${INSTALL_DIR}/runtime" "$@"
}

fix_permissions() {
    echo
    echo "Corrigindo permissões..."
    echo "Fixing permissions..."
    product_paths -type f -name "*.sh" -exec chmod +x {} \;
    chmod +x "${INSTALL_DIR}/bin/cap"
    product_paths -exec chown -h "${DSM_USER}:${DSM_GROUP}" {} +
    echo
    echo "Permissões ajustadas."
    echo "Permissions adjusted."
}

# =============================================================
# Instalar comando global Capivara | Install global Capivara command
# =============================================================
install_command() {
    echo
    echo "Atualizando comando global Capivara..."
    echo "Updating global Capivara command."

    ln -sf "${INSTALL_DIR}/bin/cap" "${CAP_LINK}"
    chmod +x "${CAP_LINK}"

    # `cap` is the only public CLI. Remove any obsolete public dsm alias.
    rm -f -- /usr/local/bin/dsm

    echo "Comando Capivara atualizado | Capivara command updated."
}

# =============================================================
# Atualizar e reconciliar serviços Systemd | Update Systemd services
# =============================================================
update_systemd() {
    echo
    echo "Atualizando serviços Systemd..."
    echo "Updating Systemd services..."
    if [[ "${SYSTEMD_ENABLED}" -eq 0 ]]
    then
        echo "Systemd desativado | disabled."
        return
    fi

    local UNIT_TEMPLATE
    local UNIT_NAME
    local -a RETIRED_UNITS=(
        dsm-notification-engine.timer
        dsm-notification-center.timer
        dsm-backup-worker.service
        dsm-events-worker.service
        dsm-metrics-worker.service
        dsm-mods-worker.service
        dsm-server-worker.service
        dsm-event-queue-worker.service
        dsm-notification-center.service
        dsm-notification-engine.service
        dsm-discord-worker.service
        dsm-discord.service
        dsm-runtime-sync.service
    )

    for UNIT_NAME in "${RETIRED_UNITS[@]}"
    do
        [[ -e "${SYSTEMD_DIR}/${UNIT_NAME}" || -L "${SYSTEMD_DIR}/${UNIT_NAME}" ]] || continue
        update_systemctl disable --now "${UNIT_NAME}" >/dev/null || return 1
        rm -f -- "${SYSTEMD_DIR}/${UNIT_NAME}"
    done

    if [[ -d "${INSTALL_DIR}/systemd" ]]
    then
        for UNIT_TEMPLATE in \
            "${INSTALL_DIR}/systemd/"*.service \
            "${INSTALL_DIR}/systemd/"*.timer \
            "${INSTALL_DIR}/systemd/"*.socket
        do
            [[ -e "${UNIT_TEMPLATE}" ]] || continue
            cp -f "${UNIT_TEMPLATE}" "${SYSTEMD_DIR}/"
        done

        for UNIT_TEMPLATE in \
            "${SYSTEMD_DIR}/"dsm-*.service \
            "${SYSTEMD_DIR}/"dsm-*.timer \
            "${SYSTEMD_DIR}/"dsm928*.service \
            "${SYSTEMD_DIR}/"dsm*.socket
        do
            [[ -e "${UNIT_TEMPLATE}" ]] || continue
            sed -i \
                -e "s|{{DSM_USER}}|${DSM_USER}|g" \
                -e "s|{{DSM_GROUP}}|${DSM_GROUP}|g" \
                "${UNIT_TEMPLATE}"
        done
    fi
    update_systemctl daemon-reload || return 1
    echo
    echo "Systemd reconciliado com a nova release."
    echo "Systemd reconciled with the new release."
}

# =============================================================
# Reconciliar substrato privilegiado Hybrid durante upgrade
# Reconcile privileged Hybrid substrate during upgrade
# =============================================================
has_hybrid_runtime() {
    # The installation role is available before the first successful heartbeat.
    # Also accept the historical marker on older installations.
    local config="${INSTALL_DIR}/config/agent.conf"
    [[ -f "${INSTALL_DIR}/runtime/hybrid-agent-state/agent.json" ]] ||
        grep -Eq "^[[:space:]]*DSM_NODE_ROLE=(hybrid|\"hybrid\"|'hybrid')[[:space:]]*$" "${config}" 2>/dev/null
}


# An existing admitted helper is a capability that must survive conventional
# updates. New/legacy installs without an admission remain explicit opt-in.
hybrid_backup_integration_count() {
    local path count=0
    for path in "${SYSTEMD_DIR}/dsm-hybrid-agent-backup-create@.service" \
                "${SYSTEMD_DIR}/dsm-dashboard-worker.service.d/41-hybrid-backup-create.conf" \
                /etc/polkit-1/rules.d/49-capivara-hybrid-private-backup.rules; do
        if [[ -e "${path}" || -L "${path}" ]]; then
            [[ -f "${path}" && ! -L "${path}" && "$(stat -c '%u:%a' -- "${path}")" == "0:644" ]] || return 1
            count=$((count + 1))
        fi
    done
    printf '%s\n' "${count}"
}

hybrid_backup_idle() {
    local helpers jobs
    helpers="$(update_systemctl list-units --all --full --plain --no-legend \
        --state=activating,active,deactivating,reloading,refreshing,maintenance \
        'dsm-hybrid-agent-backup-create@*.service')" || return 1
    jobs="$(update_systemctl list-jobs --no-legend 'dsm-hybrid-agent-backup-create@*.service')" || return 1
    [[ -z "${helpers}" && -z "${jobs}" ]]
}

hybrid_private_update_preflight() {
    [[ "${SYSTEMD_ENABLED}" -eq 1 ]] && has_hybrid_runtime || return 0
    local snapshot=/usr/local/libexec/capivara-dsm-hybrid-private count
    count="$(hybrid_backup_integration_count)" || return 1
    if [[ -e "${snapshot}.previous" || -L "${snapshot}.previous" ]]; then
        echo "[ERROR] Unfinished Hybrid helper rotation; recover before updating." >&2
        return 1
    fi
    if [[ ! -e "${snapshot}" && ! -L "${snapshot}" && "${count}" -eq 0 ]]; then
        return 0
    fi
    if [[ "${count}" -ne 0 && "${count}" -ne 3 ]]; then
        echo "[ERROR] Incomplete Hybrid backup integration; reconcile before updating." >&2
        return 1
    fi
    [[ "${NO_BACKUP}" -eq 0 ]] || {
        echo "[ERROR] Hybrid helper rotation requires rollback backup." >&2
        return 1
    }
    # The operator's target must be the independently signed, root-custodied
    # reviewed tree. Do not execute a provisioner from the mutable installation.
    [[ "${NEW_SRC}" == /var/lib/capivara-dsm-928/reviewed-release/payload &&
       "${SCRIPT_DIR}" == "${NEW_SRC}" ]] || {
        echo "[ERROR] Hybrid helper rotation requires the authenticated reviewed payload and its updater." >&2
        return 1
    }
    /usr/bin/python3 -I -B -c 'import stat,sys;from pathlib import Path
p=Path(sys.argv[1])
for x in (*reversed(p.parents),p):
    s=x.lstat()
    if s.st_uid!=0 or s.st_mode&0o022 or not (stat.S_ISREG(s.st_mode) and s.st_nlink==1 if x==p else stat.S_ISDIR(s.st_mode)): raise SystemExit(1)
' "${SCRIPT_DIR}/installer/hybrid_private_snapshot.py" || return 1
    /usr/bin/python3 -I -B "${SCRIPT_DIR}/installer/hybrid_private_snapshot.py" preflight-update "${NEW_SRC}" || return 1
    if [[ "${count}" -eq 3 ]]; then
        /usr/bin/python3 -I -B "${SCRIPT_DIR}/installer/hybrid_private_snapshot.py" check "${INSTALL_DIR}" || return 1
        HYBRID_BACKUP_WAS_ENABLED=1
    fi
    hybrid_backup_idle || {
        echo "[ERROR] Hybrid backup helper active or queued; retry after it drains." >&2
        return 1
    }
    HYBRID_PRIVATE_ROTATE=1
}

revoke_hybrid_backup_starts() {
    rm -f /etc/polkit-1/rules.d/49-capivara-hybrid-private-backup.rules \
          "${SYSTEMD_DIR}/dsm-dashboard-worker.service.d/41-hybrid-backup-create.conf" \
          "${SYSTEMD_DIR}/dsm-hybrid-agent-backup-create@.service" || return 1
    update_systemctl daemon-reload || return 1
    hybrid_backup_idle
}

activate_hybrid_private_update() {
    [[ "${HYBRID_PRIVATE_ROTATE}" -eq 1 ]] || return 0
    hybrid_backup_idle || return 1
    /usr/bin/python3 -I -B "${SCRIPT_DIR}/installer/hybrid_private_snapshot.py" activate-update "${NEW_SRC}" "${INSTALL_DIR}"
}

validate_hybrid_backup_integration() {
    local count state
    count="$(hybrid_backup_integration_count)" || return 1
    [[ "${count}" -eq 3 ]] || {
        echo "[ERROR] Authenticated Hybrid backup integration unavailable." >&2
        return 1
    }
    /usr/bin/python3 -I -B "${SCRIPT_DIR}/installer/hybrid_private_snapshot.py" check "${INSTALL_DIR}" || return 1
    state="$(update_systemctl show dsm-hybrid-agent-backup-create@update-validation.service -p LoadState --value)" || return 1
    [[ "${state}" == loaded ]] || return 1
    update_systemctl show dsm-dashboard-worker.service -p Environment --value |
        grep -Fq 'CAPIVARA_BACKUP_CREATE_UNIT_TEMPLATE=dsm-hybrid-agent-backup-create@{command_id}.service'
}

reconcile_hybrid_runtime_substrate() {
    local INSTALLER="${INSTALL_DIR}/installer/install_hybrid_runtime_substrate.sh"

    if [[ "${SYSTEMD_ENABLED}" -ne 1 ]]
    then
        echo "Substrato Hybrid ignorado: systemd desativado."
        return 0
    fi

    if ! has_hybrid_runtime
    then
        echo "Substrato Hybrid não aplicável a esta instalação."
        return 0
    fi

    if [[ ! -f "${INSTALLER}" ]]
    then
        echo "[ERROR] Instalador do substrato Hybrid ausente: ${INSTALLER}" >&2
        return 1
    fi

    DSM_ROOT="${INSTALL_DIR}" timeout --kill-after=2s 90s bash "${INSTALLER}" || return 1
    if [[ "${HYBRID_PRIVATE_ROTATE}" -eq 1 ]]; then
        validate_hybrid_backup_integration || return 1
    fi
}

# =============================================================
# Reiniciar serviços DSM | Restart DSM services
# =============================================================
restart_services() {
    local SERVICE_NAME
    local RECOVERY_FAILED=0

    echo
    echo "Gerenciando serviços DSM..."
    echo "Managing DSM services..."
    if [[ "${SYSTEMD_ENABLED}" -eq 0 ]]
    then
        echo
        echo "Systemd desabilitado na configuração DSM."
        echo "Systemd disabled in DSM configuration."
        echo "Serviços não serão iniciados."
        echo "Services will not be started."
        return 0
    fi
    if [[ "${#RESTORE_SERVICES[@]}" -eq 0 ]]
    then
        echo
        echo "Nenhum serviço estava ativo antes da atualização."
        echo "No services were active before the update."
        return 0
    fi

    update_systemctl daemon-reload || {
        echo "[ERROR] Controller service recovery daemon-reload failed." >&2
        return 1
    }
    for SERVICE_NAME in "${RESTORE_SERVICES[@]}"
    do
        echo
        echo "Iniciando serviço | Starting service: ${SERVICE_NAME}"
        if ! update_systemctl start "${SERVICE_NAME}"; then
            echo "[ERROR] Falha ao iniciar | Failed to start ${SERVICE_NAME}." >&2
            RECOVERY_FAILED=1
            continue
        fi
        echo "[OK] ${SERVICE_NAME} iniciado | started."
    done
    if [[ "${RECOVERY_FAILED}" -ne 0 ]]; then
        echo "[ERROR] One or more previously active DSM services could not be recovered." >&2
        return 1
    fi
    echo
    echo "Processo de inicialização concluído."
    echo "Startup process completed."
}

service_ready() {
    local SERVICE_NAME="$1" PROPERTIES STATUS
    if PROPERTIES="$(update_systemctl show "${SERVICE_NAME}" --property=LoadState,ActiveState,SubState,Type,Result,MainPID)"; then
        :
    else
        STATUS=$?
        (( STATUS == 124 || STATUS == 137 )) && return 124
        return 2
    fi
    if ! grep -qx 'LoadState=loaded' <<<"${PROPERTIES}" \
        || ! grep -Eq '^ActiveState=(active|inactive|activating|deactivating|reloading|failed)$' <<<"${PROPERTIES}" \
        || ! grep -Eq '^MainPID=[0-9]+$' <<<"${PROPERTIES}"
    then
        echo "[ERROR] Inconclusive systemd properties for ${SERVICE_NAME}: ${PROPERTIES}" >&2
        return 2
    fi
    if grep -qx 'ActiveState=failed' <<<"${PROPERTIES}"; then
        echo "[ERROR] Service execution failed: ${SERVICE_NAME}: ${PROPERTIES}" >&2
        return 3
    fi
    if grep -qx 'Type=oneshot' <<<"${PROPERTIES}" \
        && grep -Eq '^ActiveState=(active|inactive)$' <<<"${PROPERTIES}" \
        && grep -qx 'Result=success' <<<"${PROPERTIES}"; then
        return 0
    fi
    grep -qx 'ActiveState=active' <<<"${PROPERTIES}" \
        && grep -qx 'SubState=running' <<<"${PROPERTIES}" \
        && grep -Eq '^MainPID=[1-9][0-9]*$' <<<"${PROPERTIES}"
}

wait_for_service_readiness() {
    local SERVICE_NAME="$1"
    local DEADLINE=$((SECONDS + READINESS_TIMEOUT))
    local STATUS

    while true; do
        if service_ready "${SERVICE_NAME}"; then
            echo "[OK] Serviço pronto | Service ready: ${SERVICE_NAME}"
            return 0
        else
            STATUS=$?
        fi
        [[ "${STATUS}" -eq 1 ]] || return "${STATUS}"
        if (( SECONDS >= DEADLINE )); then
            echo "[ERROR] Timeout aguardando serviço | waiting for service: ${SERVICE_NAME}" >&2
            return 124
        fi
        sleep "${READINESS_INTERVAL}"
    done
}

wait_for_dashboard_readiness() {
    local DASHBOARD_URL="$1"
    local DASHBOARD_SCHEME="${2:-http}"
    local DEADLINE=$((SECONDS + READINESS_TIMEOUT))
    local LAST_ERROR=""
    local RESPONSE=""
    local CONNECT_ADDRESS="${DSM_WEB_HOST:-127.0.0.1}"
    local -a CURL_ARGS=(--disable --fail --silent --show-error --noproxy '*' --max-time 5)

    # Preserve the URL hostname for SNI and certificate verification while
    # connecting directly to the Controller's local bind address.
    if [[ "${DASHBOARD_SCHEME}" == "https" ]]
    then
        case "${CONNECT_ADDRESS}" in
            0.0.0.0|localhost) CONNECT_ADDRESS=127.0.0.1 ;;
            ::) CONNECT_ADDRESS='[::1]' ;;
            *:*) CONNECT_ADDRESS="[${CONNECT_ADDRESS}]" ;;
        esac
        CURL_ARGS+=(--connect-to "::${CONNECT_ADDRESS}:")
        if [[ -n "${DSM_TLS_CA_FILE:-}" ]]
        then
            CURL_ARGS+=(--cacert "${DSM_TLS_CA_FILE}")
        fi
    fi

    while true
    do
        if RESPONSE="$(curl "${CURL_ARGS[@]}" "${DASHBOARD_URL}" 2>&1)"
        then
            if python3 -c 'import json,sys; payload=json.load(sys.stdin); raise SystemExit(0 if str(payload.get("status") or "").lower() == "healthy" else 1)' <<<"${RESPONSE}" 2>/dev/null
            then
                return 0
            fi
            LAST_ERROR="Dashboard health is not healthy: ${RESPONSE}"
        else
            LAST_ERROR="${RESPONSE}"
        fi

        if (( SECONDS >= DEADLINE ))
        then
            echo "[ERROR] Timeout aguardando Dashboard | waiting for Dashboard: ${DASHBOARD_URL}" >&2
            if [[ -n "${LAST_ERROR}" ]]
            then
                echo "[ERROR] Último erro | Last error: ${LAST_ERROR}" >&2
            fi
            return 1
        fi

        sleep "${READINESS_INTERVAL}"
    done
}

validate_runtime_readiness() {
    local SERVICE_NAME
    local DASHBOARD_RESTORED=0
    local DASHBOARD_SCHEME_VALUE="${DSM_WEB_SCHEME:-http}"
    local DASHBOARD_PORT_VALUE="${DSM_WEB_PORT:-}"
    local DASHBOARD_URL

    echo
    echo "Validando readiness pós-atualização..."
    echo "Validating post-update readiness..."
    for SERVICE_NAME in "${RESTORE_SERVICES[@]}"
    do
        wait_for_service_readiness "${SERVICE_NAME}"
        [[ "${SERVICE_NAME}" == "dsm-dashboard.service" ]] && DASHBOARD_RESTORED=1
    done

    [[ -x "${INSTALL_DIR}/bin/cap" ]] || {
        echo "[ERROR] CLI cap não está executável | cap CLI is not executable." >&2
        return 1
    }
    "${INSTALL_DIR}/bin/cap" --help >/dev/null
    echo "[OK] CLI cap"

    python3 -B "${INSTALL_DIR}/database/manager.py" --root "${INSTALL_DIR}" check >/dev/null
    echo "[OK] Database (${DSM_DATABASE_DRIVER})"

    if [[ "${DASHBOARD_RESTORED}" -eq 1 ]]
    then
        DASHBOARD_SCHEME_VALUE="${DASHBOARD_SCHEME_VALUE,,}"
        case "${DASHBOARD_SCHEME_VALUE}" in
            http|https)
                ;;
            *)
                echo "[ERROR] Transporte do Dashboard inválido | Invalid Dashboard transport: ${DASHBOARD_SCHEME_VALUE}" >&2
                return 1
                ;;
        esac


        if [[ -z "${DASHBOARD_PORT_VALUE}" ]]
        then
            if [[ "${DASHBOARD_SCHEME_VALUE}" == "https" ]]
            then
                DASHBOARD_PORT_VALUE="8443"
            else
                DASHBOARD_PORT_VALUE="8080"
            fi
        fi

        if [[ ! "${DASHBOARD_PORT_VALUE}" =~ ^[0-9]+$ ]] \
            || (( DASHBOARD_PORT_VALUE < 1 || DASHBOARD_PORT_VALUE > 65535 ))
        then
            echo "[ERROR] Porta do Dashboard inválida | Invalid Dashboard port: ${DASHBOARD_PORT_VALUE}" >&2
            return 1
        fi

        local DASHBOARD_HEALTH_HOST=127.0.0.1
        if [[ "${DASHBOARD_SCHEME_VALUE}" == "https" ]]
        then
            DASHBOARD_HEALTH_HOST="${DSM_PUBLIC_HOST:-127.0.0.1}"
            if [[ "${DASHBOARD_HEALTH_HOST}" == *:* ]]
            then
                DASHBOARD_HEALTH_HOST="[${DASHBOARD_HEALTH_HOST}]"
            fi
        fi
        DASHBOARD_URL="${DASHBOARD_SCHEME_VALUE}://${DASHBOARD_HEALTH_HOST}:${DASHBOARD_PORT_VALUE}/health"
        wait_for_dashboard_readiness "${DASHBOARD_URL}" "${DASHBOARD_SCHEME_VALUE}" || return 1
        echo "[OK] Dashboard ${DASHBOARD_SCHEME_VALUE^^} /health"
    fi
}

# =============================================================
# Validar instalação final | Validate final installation
# =============================================================
validate_final_installation() {
    echo
    echo "Validando instalação final..."
    echo "Validating final installation..."
    REQUIRED_FILES=(
        "${INSTALL_DIR}/bin/cap"
        "${INSTALL_DIR}/core/bootstrap.sh"
        "${INSTALL_DIR}/config/dsm.conf"
    )
    for FILE in "${REQUIRED_FILES[@]}"
    do
        if [[ ! -f "${FILE}" ]]
        then
            echo
            echo "Arquivo ausente após atualização:"
            echo "File missing after update:"
            echo "${FILE}"
            exit 1
        fi
    done
    echo
    echo "Arquivos principais OK."
    echo "Main files OK."
}

# =============================================================
# Check Internet
# =============================================================
check_internet() {
    if curl -fsSL https://github.com >/dev/null
    then
        echo "Internet OK."
    else
        echo "Aviso | Warning: Sem acesso ao GitHub | No access to GitHub."
        echo "Continuando usando pacote local | Continuing using local package."
    fi
}

# =============================================================
# Verificar serviços | Check services
# =============================================================
check_services() {
    local SERVICE_NAME
    [[ "${SYSTEMD_ENABLED}" -eq 1 ]] || return 0

    echo
    echo "Verificando serviços DSM..."
    echo "Checking DSM services..."
    for SERVICE_NAME in "${RESTORE_SERVICES[@]}"
    do
        wait_for_service_readiness "${SERVICE_NAME}" || return 1
    done
}

# =============================================================
# Limpeza temporária | Temporary cleanup
# =============================================================
cleanup_update() {
    echo
    echo "Removendo arquivos temporários..."
    echo "Removing temporary files..."
    rm -rf "${STAGING_DIR}"
    echo
    echo "Limpeza concluída | Cleanup completed."
}

# =============================================================
# Verificar execução como root | Check root execution
# =============================================================
require_root() {
    if [[ "${EUID}" -ne 0 ]]
    then
        echo
        echo "======================================"
        echo " ERRO: Permissão insuficiente"
        echo " ERROR: Insufficient permission"
        echo "======================================"
        echo
        echo "Este script precisa ser executado como root."
        echo "This script must be run as root."
        echo
        echo "Execute:"
        echo "sudo ./update.sh <pacote-dsm>"
        echo
        exit 1
    fi
    echo
    echo "Permissão root confirmada."
    echo "Root permission confirmed."
}

# =============================================================
# Verificar espaço disponível em disco | Check available disk space
# =============================================================
check_disk() {
    echo
    echo "Verificando espaço em disco..."
    echo "Checking disk space..."
    # Espaço livre em MB na partição raiz | Free space in MB on root partition
    INSTALL_BYTES=$(installation_backup_size | awk '{print $1}')
    # Mínimo necessário: 2 GB livres | Minimum required: 2 GB free
    FREE_BYTES=$(df --output=avail -B1 "${INSTALL_DIR}" | tail -1 | tr -d ' ')
    REQUIRED_BYTES=$((INSTALL_BYTES * 2))
    if (( FREE_BYTES < REQUIRED_BYTES ))
    then
        echo
        echo "======================================"
        echo " ERRO: Espaço insuficiente"
        echo " ERROR: Insufficient space"
        echo "======================================"
        echo
        echo "Espaço disponível | Available bytes: ${FREE_BYTES}"
        echo "Necessário mínimo | Required bytes: ${REQUIRED_BYTES}"
        echo
        echo "Libere espaço antes de continuar."
        echo "Free up space before continuing."
        exit 1
    fi
    echo
    echo "Espaço disponível | Available bytes: ${FREE_BYTES}"
    echo "Necessário estimado | Estimated required bytes: ${REQUIRED_BYTES}"
    echo "Espaço em disco OK | Disk space OK."
}

# =============================================================
# Validar argumentos de entrada | Validate input arguments
# =============================================================
validate_argument() {
    echo
    echo "Validando argumentos..."
    echo "Validating arguments..."
    if [[ -z "${NEW_SRC}" ]]
    then
        echo
        echo "======================================"
        echo " ERRO: Pacote DSM não informado"
        echo " ERROR: DSM package not specified"
        echo "======================================"
        echo
        echo "Uso correto | Correct usage:"
        echo "sudo ./update.sh /caminho/DSM-nova-versao"
        echo
        exit 1
    fi
    if [[ ! -d "${NEW_SRC}" ]]
    then
        echo
        echo "======================================"
        echo " ERRO: Pacote DSM inexistente"
        echo " ERROR: DSM package does not exist"
        echo "======================================"
        echo
        echo "Diretório informado | Directory specified:"
        echo "${NEW_SRC}"
        echo
        exit 1
    fi
    # Normaliza caminho absoluto | Normalize absolute path
    NEW_SRC="$(realpath "${NEW_SRC}")"
    echo
    echo "Pacote DSM encontrado | DSM package found:"
    echo "${NEW_SRC}"
    echo
    echo "Argumentos válidos | Valid arguments."
}

# =============================================================
# Relatório final | Final report
# =============================================================
update_summary() {
    echo
    echo "======================================"
    echo " Atualização DSM concluída"
    echo " DSM Update completed"
    echo "======================================"
    echo
    echo "Versão anterior | Previous version:"
    echo "${OLD_VERSION}"
    echo
    echo "Nova versão | New version:"
    echo "${NEW_VERSION}"
    echo
    if [[ "${NO_BACKUP}" -eq 1 ]]
    then
        echo "Backup utilizado | Backup used:"
        echo "nenhum (--no-backup) | none (--no-backup)"
    else
        echo "Backup utilizado | Backup used:"
        echo "${BACKUP_FILE}"
    fi
    echo
    echo "Log:"
    echo "${LOG_DIR}/update.log"
    echo
    echo "DSM atualizado com sucesso."
    echo "DSM updated successfully."
}

# =============================================================
# Fluxo principal de atualização | Main update flow
# =============================================================
# #928: Exercise main() -> authenticated/impact/witness transaction only
# on GitHub-hosted disposable fixtures. This branch is never a live update.
# --no-drain-report stays read-only; --no-drain uses a separate audited owner.
run_dsm928_disposable_main() {
    local FIXTURE_ROOT DRIVER
    [[ "${CAPIVARA_DSM928_DISPOSABLE_MAIN:-0}" == 1 ]] || return 2
    [[ "${GITHUB_ACTIONS:-false}" == true
       && "${RUNNER_ENVIRONMENT:-}" == github-hosted ]] || return 2
    # Never test on a machine with a DSM deployment, even if the environment
    # variables were forged. Real clients/games must not be discoverable here.
    [[ ! -e /opt/dsm && ! -L /opt/dsm ]] || return 2
    [[ "${NO_DRAIN_REPORT}" -eq 0 && "${NO_DRAIN_EXECUTE}" -eq 0 && "${NO_BACKUP}" -eq 0 ]] || return 2
    [[ "${INSTALL_DIR}" == /tmp/*/installed ]] || return 2
    FIXTURE_ROOT="${INSTALL_DIR%/installed}"
    [[ "${FIXTURE_ROOT}" != /tmp && "${INSTALL_DIR}" == "${FIXTURE_ROOT}/installed"
       && "${NEW_SRC}" == "${FIXTURE_ROOT}/new-payload" ]] || return 2
    [[ -d "${FIXTURE_ROOT}" && ! -L "${FIXTURE_ROOT}"
       && -d "${INSTALL_DIR}" && ! -L "${INSTALL_DIR}"
       && -d "${NEW_SRC}" && ! -L "${NEW_SRC}" ]] || return 2
    [[ "$(realpath -e -- "${FIXTURE_ROOT}")" == "${FIXTURE_ROOT}"
       && "$(realpath -e -- "${INSTALL_DIR}")" == "${INSTALL_DIR}"
       && "$(realpath -e -- "${NEW_SRC}")" == "${NEW_SRC}" ]] || return 2
    [[ -f "${FIXTURE_ROOT}/fixture-owner" && ! -L "${FIXTURE_ROOT}/fixture-owner"
       && "$(cat -- "${FIXTURE_ROOT}/fixture-owner")" == DSM928_DISPOSABLE_FIXTURE_V1 ]] || return 2
    DRIVER="${SCRIPT_DIR}/tests/fixtures/update_928_no_drain_main.py"
    [[ -f "${DRIVER}" && ! -L "${DRIVER}" ]] || return 2
    case "${DSM928_DISPOSABLE_MODE:-success}" in
        success|fail_after_apply) ;;
        *) return 2 ;;
    esac
    # Never invoke ordinary update.sh backup/service/rollback handlers: they
    # are designed for planned maintenance and may stop game processes.
    PYTHONDONTWRITEBYTECODE=1 python3 "${DRIVER}" "${FIXTURE_ROOT}" "${DSM928_DISPOSABLE_MODE:-success}"
}

# #928: hold the same root-owned inode as the retained Agent/local scopes.
# The descriptor stays open through normal main(), ERR/TERM recovery and
# process exit; never unlink or truncate this lock.
retain_dsm928_update_inode() {
    local LOCK_PATH="$1" EXPECTED_UID="$2" EXPECTED_GID="$3" EXPECTED ACTUAL
    local OWNER_PID="${BASHPID}"
    [[ -f "${LOCK_PATH}" && ! -L "${LOCK_PATH}" ]] || return 2
    EXPECTED="$(stat -c '%d:%i:%u:%g:%a:%h:%s' -- "${LOCK_PATH}")" || return 2
    [[ "${EXPECTED}" == *":${EXPECTED_UID}:${EXPECTED_GID}:600:1:0" ]] || return 2
    exec {DSM928_UPDATE_FD}<"${LOCK_PATH}" || return 2
    ACTUAL="$(stat -Lc '%d:%i:%u:%g:%a:%h:%s' "/proc/${OWNER_PID}/fd/${DSM928_UPDATE_FD}")" || return 2
    [[ "${ACTUAL}" == "${EXPECTED}" ]] || return 2
    /usr/bin/flock -n -x "${DSM928_UPDATE_FD}" || return 2
    [[ ! -L "${LOCK_PATH}" && "$(stat -c '%d:%i:%u:%g:%a:%h:%s' -- "${LOCK_PATH}")" == "${EXPECTED}" ]] || return 2
}

acquire_dsm928_update_admission() {
    local PROVISION="${SCRIPT_DIR}/agents/linux/runtime/game_uptime_privileged_flock.py"
    [[ -f "${PROVISION}" && ! -L "${PROVISION}" ]] || return 2
    /usr/bin/python3 -I -S -B "${PROVISION}" --provision-updater-admission || return 2
    retain_dsm928_update_inode /var/lib/capivara-dsm-928/updater-admission.lock 0 0
}

# A pending #928 recovery has precedence over the ordinary draining updater.
# Use the same installed-path fail-closed observer as Agent/Worker loops.
# This is a read-only interlock, not a distributed transaction lock or an
# authorization to create/clear a maintenance marker.
observe_dsm928_recovery_clear() {
    local PROBE="${SCRIPT_DIR}/agents/linux/runtime/game_uptime_maintenance_hold.py"
    [[ -f "${PROBE}" && ! -L "${PROBE}" ]] || return 2
    /usr/bin/python3 -I -S -B "${PROBE}"
}

require_dsm928_recovery_clear() {
    if ! observe_dsm928_recovery_clear; then
        echo "DSM #928: manutenção ou recuperação pendente/não verificável; atualização bloqueada." >&2
        echo "DSM #928: maintenance or recovery pending/unverifiable; update blocked." >&2
        # Explicit exit before UPDATE_TRANSACTION_STARTED: never invoke
        # the normal error trap's service/game recovery machinery.
        exit 2
    fi
}

main() {
    echo
    echo "Iniciando atualização DSM..."
    echo "Starting DSM update..."
    parse_arguments "$@"
    # Hidden disposable-only branch is isolated before all production
    # initialization, root/service operations and normal updater traps.
    if [[ "${NO_DRAIN_DISPOSABLE_MAIN}" -eq 1 ]]; then
        if run_dsm928_disposable_main; then
            return 0
        fi
        # Do not enter the production update_failed/rollback machinery when
        # a deliberately isolated fixture is rejected.
        exit 2
    fi
    # The installed owner is provisioned independently from the replaceable
    # /opt/dsm tree. It cannot inherit the draining updater's traps.
    if [[ "${NO_DRAIN_EXECUTE}" -eq 1 ]]; then
        trap - ERR EXIT INT TERM
        if [[ "${NO_DRAIN_REPORT}" -ne 0 || "${NO_BACKUP}" -ne 0
              || "${ALLOW_SAME_VERSION}" -ne 0 || "${ALLOW_DOWNGRADE}" -ne 0
              || "${AUTO_YES}" -ne 0 || "${EUID}" -ne 0
              || "${NEW_SRC}" != /var/lib/capivara-dsm-928/reviewed-release/payload ]]; then
            echo "No-drain execution requires root, a reviewed payload and no conflicting options." >&2
            exit 2
        fi
        local OWNER="/usr/local/libexec/capivara-dsm-928-updater/update-manager/game-uptime-installed-transaction.py"
        local DIR
        for DIR in / /usr /usr/local /usr/local/libexec /usr/local/libexec/capivara-dsm-928-updater /usr/local/libexec/capivara-dsm-928-updater/update-manager; do
            if [[ ! -d "${DIR}" || -L "${DIR}" || "$(stat -c %u -- "${DIR}")" != 0 ]] ||
               (( (8#$(stat -c %a -- "${DIR}") & 022) != 0 )); then
                echo "No-drain update blocked: audited transaction owner unavailable." >&2
                exit 2
            fi
        done
        if [[ ! -f "${OWNER}" || -L "${OWNER}" || "$(stat -c %u:%h -- "${OWNER}")" != 0:1 ]] ||
           (( (8#$(stat -c %a -- "${OWNER}") & 022) != 0 )); then
            echo "No-drain update blocked: audited transaction owner unavailable." >&2
            exit 2
        fi
        exec /usr/bin/python3 -I -S -B "${OWNER}" "${NEW_SRC}"
    fi
    # This diagnostic must execute BEFORE root, logging, backup, daemon or
    # filesystem changes. Always exit 2: a report is never update approval.
    if [[ "${NO_DRAIN_REPORT}" -eq 1 ]]; then
        local DIAGNOSTIC="${SCRIPT_DIR}/update-manager/game-uptime-preflight.py"
        if [[ -z "${NEW_SRC}" || ! -d "${NEW_SRC}" || -L "${NEW_SRC}"
              || ! -f "${DIAGNOSTIC}" || -L "${DIAGNOSTIC}" ]]; then
            echo "No-drain report requires a safe target directory and trusted installed diagnostic." >&2
            exit 2
        fi
        if ! PYTHONDONTWRITEBYTECODE=1 python3 "${DIAGNOSTIC}" "${INSTALL_DIR}" "${NEW_SRC}"; then
            echo "No-drain diagnostic could not establish a safe inventory." >&2
            exit 2
        fi
        echo "Diagnostic only: --no-drain remains blocked; update was not started." >&2
        exit 2
    fi
    # #928: Explicit integration boundary for the future no-drain transaction.
    # The preflight above is read-only and MUST NOT fall through to this
    # destructive/draining updater. A live transaction must implement durable
    # rollback and PID/start-time verification before this boundary changes.
    # Keep normal updates on the existing draining path.
    if [[ "${NO_DRAIN_REPORT}" -ne 0 || "${NO_DRAIN_EXECUTE}" -ne 0 ]]; then
        echo "Invalid no-drain transaction state; refusing update." >&2
        exit 2
    fi
    # Ambiente | Environment
    require_root
    if ! acquire_dsm928_update_admission; then
        echo "DSM #928: update admission busy or untrusted; update blocked." >&2
        exit 2
    fi
    require_dsm928_recovery_clear
    # O pacote instalado pode ser substituído durante esta execução. Nunca
    # mantenha o shell ou jobs de progresso dentro de /opt/dsm.
    cd "$(dirname "${INSTALL_DIR}")" || {
        echo "Não foi possível acessar o diretório pai da instalação: ${INSTALL_DIR}" >&2
        return 1
    }
    validate_preserved_data
    initialize_logging
    # Validar instalação | Validate installation
    load_configuration
    validate_runtime_account
    validate_argument
    validate_package
    check_internet
    check_disk
    # Versões | Versions
    read_versions
    enforce_version_policy
    confirm_update
    # Fail before stopping games or writing the installation if the signed
    # helper transition cannot be admitted.
    if ! hybrid_private_update_preflight; then
        echo "[ERROR] Hybrid private backup preflight failed; update blocked." >&2
        exit 2
    fi
    verify_database_recovery_admission
    # Validate the target database and reject only unmanaged runtimes before
    # opening the maintenance window. Managed instance units are drained below.
    run_process_guard allow-managed
    capture_game_instance_state
    # Stop writers before creating a consistent filesystem/database snapshot pair.
    capture_service_state
    # Recheck immediately before stopping any writer/game. This does not
    # replace the future common exclusive transaction admission lock.
    require_dsm928_recovery_clear
    if has_hybrid_runtime; then
        /usr/bin/python3 -I -B "${SCRIPT_DIR}/agents/linux/runtime/permission_lock_cutover.py" check hybrid-linux
    fi
    UPDATE_TRANSACTION_STARTED=1
    # Quiesce the Controller/Workers first. Otherwise a live reconciler can
    # restart a managed game in the gap after its graceful stop (observed on
    # horizon-server during the 2.0.132-rc.3 homologation attempt).
    stop_services
    stop_game_instances
    # With Controller/Workers stopped, no new managed instance can race the update.
    # Any remaining process is unmanaged or failed to drain and must block mutation.
    run_process_guard
    # Segurança | Security
    if [[ "${NO_BACKUP}" -eq 1 ]]
    then
        echo
        echo "AVISO: backup pré-atualização desativado por --no-backup."
        echo "WARNING: pre-update backup disabled by --no-backup."
        echo "Rollback automático não estará disponível se a atualização falhar."
        echo "Automatic rollback will not be available if the update fails."
    else
        create_backup
        create_database_backup
    fi
    # Recheck after backup in case an instance started in the meantime.
    run_process_guard
    # Preparação | Preparation
    create_staging
    preserve_data
    validate_staging
    # Atualização | Update
    apply_update
    update_version_file
    update_configuration_version
    migrate_database
    fix_permissions
    install_command
    update_systemd
    activate_hybrid_private_update
    reconcile_hybrid_runtime_substrate
    # Inicialização | Startup
    restart_services
    restart_game_instances
    # Validação | Validation
    validate_final_installation
    validate_runtime_readiness
    check_services
    if [[ "${HYBRID_PRIVATE_ROTATE}" -eq 1 ]]; then
        validate_hybrid_backup_integration
    fi
    # Finalização | Finalization
    prune_update_backups || echo "Aviso: não foi possível aplicar a retenção de backups." >&2
    cleanup_update
    # All product/health checks passed. Retire the prior helper only now;
    # if final receipt archival fails, retain recovery evidence and require
    # operator review rather than rolling a healthy release back with an
    # already-retired snapshot.
    if [[ "${HYBRID_PRIVATE_ROTATE}" -eq 1 ]]; then
        trap - ERR INT TERM
        if ! /usr/bin/python3 -I -B "${SCRIPT_DIR}/installer/hybrid_private_snapshot.py" finish-update "${INSTALL_DIR}"; then
            echo "[ERROR] Hybrid helper rotation finalization incomplete; manual review required." >&2
            exit 1
        fi
    fi
    update_summary
}

# =============================================================
# Tratamento de falha da atualização | Update failure handling
# =============================================================
update_failed() {
    local ERROR_LINE="$1"
    trap - ERR
    echo
    echo "======================================"
    echo " FALHA DURANTE A ATUALIZAÇÃO"
    echo " FAILURE DURING UPDATE"
    echo "======================================"
    echo
    echo "Linha do erro | Error line: ${ERROR_LINE}"
    collect_failure_diagnostics "${ERROR_LINE}"
    echo
    cleanup_partial_backup
    # Só executa rollback se existir backup | Only run rollback if backup exists
    if [[ "${UPDATE_FILES_STARTED}" -eq 1 && -n "${BACKUP_FILE}" && -f "${BACKUP_FILE}" ]]
    then
        if ! rollback; then
            echo "ERRO CRÍTICO: rollback automático falhou; intervenção manual necessária." >&2
            echo "CRITICAL: automatic rollback failed; manual recovery required." >&2
            echo "Backup preservado | Backup retained: ${BACKUP_FILE}" >&2
        fi
    else
        echo
        if [[ "${UPDATE_FILES_STARTED}" -eq 1 ]]; then
            echo "ERRO CRÍTICO: arquivos alterados sem backup disponível para rollback." >&2
            echo "CRITICAL: files changed but no rollback backup is available." >&2
        fi
        if [[ "${UPDATE_TRANSACTION_STARTED}" -eq 1 && "${UPDATE_FILES_STARTED}" -eq 0 ]]; then
            # Services/games may have been stopped before the first file write.
            # Attempt both recoveries even if one fails, but never hide a
            # partial restart failure behind the original update error.
            local SERVICE_RECOVERY_STATUS=0
            local GAME_RECOVERY_STATUS=0
            restart_services || SERVICE_RECOVERY_STATUS=$?
            restart_game_instances || GAME_RECOVERY_STATUS=$?
            if [[ "${SERVICE_RECOVERY_STATUS}" -eq 0 ]]; then
                check_services || SERVICE_RECOVERY_STATUS=$?
            fi
            if [[ "${SERVICE_RECOVERY_STATUS}" -ne 0 || "${GAME_RECOVERY_STATUS}" -ne 0 ]]; then
                echo "ERRO CRÍTICO: recuperação de serviços/jogos incompleta; revisão manual necessária." >&2
                echo "CRITICAL: pre-update service/game recovery incomplete; manual review required." >&2
                echo "Recovery exit codes: services=${SERVICE_RECOVERY_STATUS}, games=${GAME_RECOVERY_STATUS}" >&2
            fi
        fi
        echo "Rollback não executado."
        echo "Rollback not executed."
        echo "No file replacement started, or backup unavailable."
        echo "No replacement started or backup unavailable; retained game data is never deleted."
    fi
    echo
    echo "Processo interrompido."
    echo "Process interrupted."
    exit 1
}

collect_failure_diagnostics() {
    local ERROR_LINE="$1"
    # Keep diagnostics outside INSTALL_DIR because rollback replaces that
    # directory from the pre-update archive.
    local DIAGNOSTIC_DIR="${BACKUP_DIR}/update-diagnostics-$(date '+%Y%m%d-%H%M%S')-$$"
    local SERVICE_NAME

    mkdir -p "${DIAGNOSTIC_DIR}" 2>/dev/null || return 0
    {
        printf 'error_line=%s\n' "${ERROR_LINE}"
        printf 'old_version=%s\nnew_version=%s\n' "${OLD_VERSION}" "${NEW_VERSION}"
        printf 'restore_services=%s\n' "${RESTORE_SERVICES[*]}"
    } >"${DIAGNOSTIC_DIR}/transaction.txt" 2>/dev/null || true
    for SERVICE_NAME in "${DISCOVERED_SERVICES[@]}" "${ACTIVE_GAME_UNITS[@]}"
    do
        update_systemctl status --no-pager --full "${SERVICE_NAME}" \
            >"${DIAGNOSTIC_DIR}/${SERVICE_NAME}.status.txt" 2>&1 || true
        timeout --kill-after=2s 15s journalctl -u "${SERVICE_NAME}" --no-pager -n 100 \
            >"${DIAGNOSTIC_DIR}/${SERVICE_NAME}.journal.txt" 2>&1 || true
    done
    echo "Diagnóstico preservado | Diagnostics saved: ${DIAGNOSTIC_DIR}"
}

update_interrupted() {
    trap - INT TERM
    echo
    echo "Atualização interrompida | Update interrupted."
    if [[ "${UPDATE_TRANSACTION_STARTED}" -eq 1 ]]
    then
        update_failed "signal"
    fi
    exit 130
}

# =============================================================
# Rollback seguro | Safe rollback
# =============================================================
rollback() {
    local RESTORE_DIR="${INSTALL_DIR}.update-restore"

    echo
    echo "======================================"
    echo " Executando rollback"
    echo " Executing rollback"
    echo "======================================"
    echo
    if [[ ! -f "${BACKUP_FILE}" ]]
    then
        echo "Backup não encontrado | not found."
        return 1
    fi
    if [[ "${SYSTEMD_ENABLED}" -eq 1 ]]; then
        update_systemctl list-units --type=service --all --no-legend >/dev/null || return 1
    fi
    # Validate/extract before removing anything; existing recovery state is sacred.
    [[ ! -e "${RESTORE_DIR}" && ! -L "${RESTORE_DIR}" ]] || return 1
    mkdir "${RESTORE_DIR}" || return 1
    tar --acls --xattrs --xattrs-include='*' --selinux --numeric-owner -xzpf "${BACKUP_FILE}" -C "${RESTORE_DIR}" || return 1
    [[ -d "${RESTORE_DIR}/$(basename "${INSTALL_DIR}")" ]] || return 1
    local SERVICE_NAME
    for SERVICE_NAME in "${RESTORE_SERVICES[@]}"; do
        if [[ " ${STOP_SERVICES[*]} " != *" ${SERVICE_NAME} "* ]]; then
            STOP_SERVICES+=("${SERVICE_NAME}")
        fi
    done
    stop_services || return 1
    # Revoke future starts before restoring files, then prove no helper
    # remains active or queued. Never interrupt an in-flight archive.
    if [[ "${SYSTEMD_ENABLED}" -eq 1 ]] &&
       [[ -e "${SYSTEMD_DIR}/dsm-hybrid-agent-backup-create@.service" ||
          -e /etc/polkit-1/rules.d/49-capivara-hybrid-private-backup.rules ||
          -d /usr/local/libexec/capivara-dsm-hybrid-private ]]; then
        rm -f /etc/polkit-1/rules.d/49-capivara-hybrid-private-backup.rules \
              "${SYSTEMD_DIR}/dsm-dashboard-worker.service.d/41-hybrid-backup-create.conf" \
              "${SYSTEMD_DIR}/dsm-hybrid-agent-backup-create@.service" || return 1
        update_systemctl daemon-reload || return 1
        local hybrid_helpers hybrid_jobs
        hybrid_helpers="$(update_systemctl list-units --all --full --plain --no-legend \
            --state=activating,active,deactivating,reloading,refreshing,maintenance \
            'dsm-hybrid-agent-backup-create@*.service')" || return 1
        hybrid_jobs="$(update_systemctl list-jobs --no-legend 'dsm-hybrid-agent-backup-create@*.service')" || return 1
        [[ -z "${hybrid_helpers}" && -z "${hybrid_jobs}" ]] || return 1
    fi
    restore_database_backup || return 1
    park_preserved_data || return 1
    rm -rf "${INSTALL_DIR}" || return 1
    mv -T "${RESTORE_DIR}/$(basename "${INSTALL_DIR}")" "${INSTALL_DIR}" || return 1
    attach_preserved_data || return 1
    rmdir "${RESTORE_DIR}" || return 1
    echo
    echo "Backup restaurado | restored."
    # Restore the unit files shipped by the previous installation before
    # reloading systemd; otherwise rollback can run old code with new units.
    if [[ -d "${INSTALL_DIR}/systemd" ]]
    then
        local UNIT_TEMPLATE
        for UNIT_TEMPLATE in \
            "${INSTALL_DIR}/systemd/"*.service \
            "${INSTALL_DIR}/systemd/"*.timer \
            "${INSTALL_DIR}/systemd/"*.socket
        do
            [[ -e "${UNIT_TEMPLATE}" ]] || continue
            cp -f "${UNIT_TEMPLATE}" "${SYSTEMD_DIR}/"
        done

        # Rollback restores source templates, so render the runtime account
        # before systemd sees the restored units.
        for UNIT_TEMPLATE in \
            "${SYSTEMD_DIR}/"dsm-*.service \
            "${SYSTEMD_DIR}/"dsm-*.timer \
            "${SYSTEMD_DIR}/"dsm928*.service \
            "${SYSTEMD_DIR}/"dsm*.socket
        do
            [[ -e "${UNIT_TEMPLATE}" ]] || continue
            sed -i \
                -e "s|{{DSM_USER}}|${DSM_USER}|g" \
                -e "s|{{DSM_GROUP}}|${DSM_GROUP}|g" \
                "${UNIT_TEMPLATE}"
        done

        if grep -RqsE '\{\{DSM_(USER|GROUP)\}\}' \
            "${SYSTEMD_DIR}/"dsm-*.service \
            "${SYSTEMD_DIR}/"dsm-*.timer \
            "${SYSTEMD_DIR}/"dsm928*.service \
            "${SYSTEMD_DIR}/"dsm*.socket 2>/dev/null
        then
            echo "[ERROR] Rollback deixou placeholders DSM em unidades systemd." >&2
            echo "[ERROR] Rollback left DSM placeholders in systemd units." >&2
            return 1
        fi
    fi
    # Restore the prior root-controlled helper before rendering old units.
    if [[ "${HYBRID_PRIVATE_ROTATE}" -eq 1 ]]; then
        /usr/bin/python3 -I -B "${SCRIPT_DIR}/installer/hybrid_private_snapshot.py" rollback-update || return 1
    fi
    # Reconcile privileged Hybrid substrate from the restored package.
    if [[ "${SYSTEMD_ENABLED}" -eq 1 ]]
    then
        local RESTORED_HYBRID_INSTALLER="${INSTALL_DIR}/installer/install_hybrid_runtime_substrate.sh"

        if has_hybrid_runtime
        then
            [[ -f "${RESTORED_HYBRID_INSTALLER}" ]] || {
                echo "Restored Hybrid installation is missing its substrate installer." >&2
                return 1
            }
            DSM_ROOT="${INSTALL_DIR}" timeout --kill-after=2s 90s bash "${RESTORED_HYBRID_INSTALLER}" || return 1
        fi
    fi
    if [[ "${HYBRID_BACKUP_WAS_ENABLED}" -eq 1 ]]; then
        validate_hybrid_backup_integration || return 1
    fi
    # Atualizar Systemd | Update Systemd
    echo
    echo "Recarregando Systemd..."
    echo "Reloading Systemd..."
    local ROLLBACK_RELOAD_RC=0
    local ROLLBACK_SERVICES_RC=0
    local ROLLBACK_GAMES_RC=0
    update_systemctl daemon-reload || ROLLBACK_RELOAD_RC=$?
    # A failed daemon-reload on a live systemd host must not be followed by
    # service starts against potentially stale unit definitions.
    if [[ "${SYSTEMD_ENABLED}" -eq 1 && "${ROLLBACK_RELOAD_RC}" -ne 0 ]]; then
        echo "CRITICAL: rollback systemd reload failed; manual recovery required." >&2
        echo "Backup retained: ${BACKUP_FILE}" >&2
        return 1
    fi
    # Attempt both recoveries, but never report successful rollback while
    # either the Controller services or originally active games failed.
    restart_services || ROLLBACK_SERVICES_RC=$?
    restart_game_instances || ROLLBACK_GAMES_RC=$?
    if [[ "${ROLLBACK_SERVICES_RC}" -ne 0 || "${ROLLBACK_GAMES_RC}" -ne 0 ]]; then
        echo "CRITICAL: rollback restored files but service/game recovery incomplete; manual review required." >&2
        echo "Rollback recovery exit codes: services=${ROLLBACK_SERVICES_RC}, games=${ROLLBACK_GAMES_RC}" >&2
        echo "Backup retained: ${BACKUP_FILE}" >&2
        return 1
    fi
    check_services || return 1
    # Remover staging incompleto | Remove incomplete staging
    rm -rf "${STAGING_DIR}"
    echo
    echo "Rollback concluído | completed."
}

trap 'update_failed $LINENO' ERR

# =============================================================
# Limpeza | Cleanup
# =============================================================
cleanup() {
    echo
    echo "Realizando limpeza..."
    echo "Performing cleanup..."
    rm -rf "${STAGING_DIR}"
    if [[ -n "${BACKUP_PART}" ]]
    then
        cleanup_partial_backup
    fi
}

# =============================================================
# Finalização | Finalization
# =============================================================
finish_update() {
    echo
    echo "======================================"
    echo " Atualização concluída com sucesso"
    echo " Update completed successfully"
    echo "======================================"
    echo
    echo "Versão anterior | Previous version:"
    echo "${OLD_VERSION}"
    echo
    echo "Nova versão | New version:"
    echo "${NEW_VERSION}"
    echo
    if [[ "${NO_BACKUP}" -eq 1 ]]
    then
        echo "Backup criado | Backup created:"
        echo "nenhum (--no-backup) | none (--no-backup)"
    else
        echo "Backup criado | Backup created:"
        echo "${BACKUP_FILE}"
    fi
    echo
    echo "Log:"
    echo "${LOG_DIR}/update.log"
}

# =============================================================
# Start
# =============================================================
if [[ "${BASH_SOURCE[0]}" == "$0" ]]
then
    trap cleanup_partial_backup EXIT
    trap update_interrupted INT TERM
    main "$@"
fi