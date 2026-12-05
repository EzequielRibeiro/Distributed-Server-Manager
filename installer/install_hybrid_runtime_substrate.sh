#!/usr/bin/env bash
set -Eeuo pipefail

DSM_ROOT="${DSM_ROOT:-/opt/dsm}"
CONFIG="${DSM_ROOT}/config/dsm.conf"
[[ ${EUID} -eq 0 ]] || { echo "[ERRO] execute como root" >&2; exit 1; }
[[ -f "${CONFIG}" ]] || { echo "[ERRO] config ausente: ${CONFIG}" >&2; exit 1; }

DSM_USER="$(sed -n 's/^DSM_USER="\([^"]*\)"$/\1/p' "${CONFIG}" | tail -n1)"
DSM_GROUP="$(sed -n 's/^DSM_GROUP="\([^"]*\)"$/\1/p' "${CONFIG}" | tail -n1)"
DSM_USER="${DSM_USER:-capivara}"
DSM_GROUP="${DSM_GROUP:-capivara}"

# Keep the privileged-control identity distinct from both the dashboard worker
# and the game-runtime identity. The materializer owns .dsm control state as
# capivara-agent, while capivara-instance owns mutable instance data.
getent group capivara-agent >/dev/null 2>&1 || groupadd --system capivara-agent
id capivara-agent >/dev/null 2>&1 || useradd --system --gid capivara-agent --home /nonexistent --shell /usr/sbin/nologin capivara-agent
id capivara-instance >/dev/null 2>&1 || useradd --system --gid capivara-agent --home /nonexistent --shell /usr/sbin/nologin capivara-instance
usermod -a -G capivara-agent capivara-instance >/dev/null 2>&1 || true
usermod -a -G capivara-agent "${DSM_USER}" >/dev/null 2>&1 || true

# The instance runtime account must be able to traverse the Hybrid Agent state
# root to reach shared game-data, but it must not be able to list that root.
# Keep sensitive control/backup directories private to the DSM service account.
install -d -m 0710 -o "${DSM_USER}" -g capivara-agent \
  "${DSM_ROOT}/runtime/hybrid-agent-state"

install -d -m 0700 -o "${DSM_USER}" -g "${DSM_GROUP}" \
  "${DSM_ROOT}/runtime/hybrid-agent-state/instance-provisioning" \
  "${DSM_ROOT}/runtime/hybrid-agent-state/instance-provisioning/history" \
  "${DSM_ROOT}/runtime/hybrid-agent-state/instance-workspaces" \
  "${DSM_ROOT}/runtime/hybrid-agent-state/privileged-materialization" \
  "${DSM_ROOT}/runtime/hybrid-agent-state/privileged-firewall" \
  "${DSM_ROOT}/runtime/hybrid-agent-state/privileged-backup-restore" \
  "${DSM_ROOT}/runtime/hybrid-agent-state/privileged-backup-create" \
  "${DSM_ROOT}/runtime/hybrid-agent-state/privileged-native-command" \
  "${DSM_ROOT}/runtime/hybrid-agent-state/backups" \
  "${DSM_ROOT}/runtime/hybrid-agent-state/backup-results"

install -d -m 0711 -o root -g root "${DSM_ROOT}/runtime/hybrid-instance-storage"

materializer_template="${DSM_ROOT}/systemd/dsm-hybrid-agent-materialize@.service.in"
files_access_template="${DSM_ROOT}/systemd/dsm-hybrid-agent-files-access@.service.in"
backup_restore_template="${DSM_ROOT}/systemd/dsm-hybrid-agent-backup-restore@.service.in"
backup_create_template="${DSM_ROOT}/systemd/dsm-hybrid-agent-backup-create@.service.in"
firewall_template="${DSM_ROOT}/systemd/dsm-hybrid-agent-firewall@.service.in"
native_command_template="${DSM_ROOT}/systemd/dsm-hybrid-agent-native-command@.service.in"
[[ -f "${materializer_template}" ]] || { echo "[ERRO] template ausente: ${materializer_template}" >&2; exit 1; }
[[ -f "${files_access_template}" ]] || { echo "[ERRO] template ausente: ${files_access_template}" >&2; exit 1; }
[[ -f "${backup_restore_template}" ]] || { echo "[ERRO] template ausente: ${backup_restore_template}" >&2; exit 1; }
[[ -f "${backup_create_template}" ]] || { echo "[ERRO] template ausente: ${backup_create_template}" >&2; exit 1; }
[[ -f "${firewall_template}" ]] || { echo "[ERRO] template ausente: ${firewall_template}" >&2; exit 1; }
[[ -f "${native_command_template}" ]] || { echo "[ERRO] template ausente: ${native_command_template}" >&2; exit 1; }

sed \
  -e "s|@DSM_ROOT@|${DSM_ROOT}|g" \
  -e "s|@DSM_USER@|${DSM_USER}|g" \
  "${materializer_template}" > /etc/systemd/system/dsm-hybrid-agent-materialize@.service
chmod 0644 /etc/systemd/system/dsm-hybrid-agent-materialize@.service

sed \
  -e "s|@DSM_ROOT@|${DSM_ROOT}|g" \
  "${files_access_template}" > /etc/systemd/system/dsm-hybrid-agent-files-access@.service
chmod 0644 /etc/systemd/system/dsm-hybrid-agent-files-access@.service

sed \
  -e "s|@DSM_ROOT@|${DSM_ROOT}|g" \
  -e "s|@DSM_USER@|${DSM_USER}|g" \
  "${backup_restore_template}" > /etc/systemd/system/dsm-hybrid-agent-backup-restore@.service
chmod 0644 /etc/systemd/system/dsm-hybrid-agent-backup-restore@.service

# The new helper must never execute from the mutable product tree.
# Admission is provided separately from an independently authenticated release.
hybrid_private_enabled=0
hybrid_private_snapshot=/usr/local/libexec/capivara-dsm-hybrid-private
if /usr/bin/python3 -I -B -c 'import os,stat,sys;from pathlib import Path
p=Path(sys.argv[1])
for x in (*reversed(p.parents),p):
    s=x.lstat()
    if s.st_uid!=0 or s.st_mode&0o022 or not (stat.S_ISREG(s.st_mode) and s.st_nlink==1 if x==p else stat.S_ISDIR(s.st_mode)): raise SystemExit(1)
' "${hybrid_private_snapshot}/admission.py" 2>/dev/null &&
   /usr/bin/python3 -I -B "${hybrid_private_snapshot}/admission.py" check "${DSM_ROOT}"; then
  # Protect the root-owned pool from rename by the service which previously
  # owned runtime/. Preserve its write access to its own top-level entries.
  # The admission window is conventional/quiesced; never recursively chown.
  /usr/bin/python3 -I -B - "${DSM_ROOT}" "${DSM_USER}" "${DSM_GROUP}" <<'PY_CUSTODY'
import os, stat, sys, pwd, grp
from pathlib import Path

root = Path(sys.argv[1])
if root.anchor != "/" or ".." in root.parts:
    raise PermissionError("noncanonical Hybrid installation root")
uid = pwd.getpwnam(sys.argv[2]).pw_uid
gid = grp.getgrnam(sys.argv[3]).gr_gid
if not uid or not gid:
    raise PermissionError("unsafe Hybrid service identity")
flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
fd = os.open("/", flags)
try:
    for name in ("", *root.parts[1:]):
        if name:
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if info.st_uid != 0 or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX):
            raise PermissionError("unsafe Hybrid installation ancestor")
    runtime = os.open("runtime", flags, dir_fd=fd)
    try:
        info = os.fstat(runtime)
        if info.st_uid not in (0, uid) or info.st_mode & 0o002:
            raise PermissionError("unsafe Hybrid runtime custody")
        pool = os.stat("hybrid-instance-storage", dir_fd=runtime, follow_symlinks=False)
        if not stat.S_ISDIR(pool.st_mode) or pool.st_uid != 0 or pool.st_mode & 0o022:
            raise PermissionError("unsafe Hybrid private pool")
        os.fchown(runtime, 0, gid)
        os.fchmod(runtime, 0o1775)
        current = os.stat("hybrid-instance-storage", dir_fd=runtime, follow_symlinks=False)
        if not os.path.samestat(pool, current) or current.st_uid != 0 or current.st_mode & 0o022:
            raise PermissionError("Hybrid private pool changed during custody transition")
        os.fsync(runtime)
    finally:
        os.close(runtime)
finally:
    os.close(fd)
PY_CUSTODY
  hybrid_private_enabled=1
  sed -e "s|@DSM_ROOT@|${DSM_ROOT}|g" -e "s|@DSM_USER@|${DSM_USER}|g"   "${hybrid_private_snapshot}/systemd/dsm-hybrid-agent-backup-create@.service.in" > /etc/systemd/system/dsm-hybrid-agent-backup-create@.service
  chmod 0644 /etc/systemd/system/dsm-hybrid-agent-backup-create@.service
else
  rm -f /etc/systemd/system/dsm-hybrid-agent-backup-create@.service
fi

sed \
  -e "s|@DSM_ROOT@|${DSM_ROOT}|g" \
  "${firewall_template}" > /etc/systemd/system/dsm-hybrid-agent-firewall@.service
chmod 0644 /etc/systemd/system/dsm-hybrid-agent-firewall@.service

sed \
  -e "s|@DSM_ROOT@|${DSM_ROOT}|g" \
  -e "s|@DSM_USER@|${DSM_USER}|g" \
  "${native_command_template}" > /etc/systemd/system/dsm-hybrid-agent-native-command@.service
chmod 0644 /etc/systemd/system/dsm-hybrid-agent-native-command@.service

install -d -m 0755 /etc/systemd/system/dsm-dashboard-worker.service.d
cat > /etc/systemd/system/dsm-dashboard-worker.service.d/40-hybrid-backup-restore.conf <<EOF
[Service]
Environment=CAPIVARA_BACKUP_RESTORE_UNIT_TEMPLATE=dsm-hybrid-agent-backup-restore@{command_id}.service
EOF
chmod 0644 /etc/systemd/system/dsm-dashboard-worker.service.d/40-hybrid-backup-restore.conf

if [[ ${hybrid_private_enabled} -eq 1 ]]; then
cat > /etc/systemd/system/dsm-dashboard-worker.service.d/41-hybrid-backup-create.conf <<EOF
[Service]
Environment=CAPIVARA_BACKUP_CREATE_UNIT_TEMPLATE=dsm-hybrid-agent-backup-create@{command_id}.service
EOF
chmod 0644 /etc/systemd/system/dsm-dashboard-worker.service.d/41-hybrid-backup-create.conf
else
  rm -f /etc/systemd/system/dsm-dashboard-worker.service.d/41-hybrid-backup-create.conf
fi

cat > /etc/systemd/system/dsm-dashboard-worker.service.d/45-hybrid-native-command.conf <<EOF
[Service]
Environment=CAPIVARA_NATIVE_COMMAND_UNIT_TEMPLATE=dsm-hybrid-agent-native-command@{command_id}.service
EOF
chmod 0644 /etc/systemd/system/dsm-dashboard-worker.service.d/45-hybrid-native-command.conf

if command -v pkaction >/dev/null 2>&1 || [[ -d /etc/polkit-1/rules.d ]]; then
  install -d -m 0755 /etc/polkit-1/rules.d
  cat > /etc/polkit-1/rules.d/49-capivara-hybrid-materializer.rules <<EOF
polkit.addRule(function(action, subject) {
    if (action.id == "org.freedesktop.systemd1.manage-units" &&
        subject.user == "${DSM_USER}") {
        var unit = action.lookup("unit");
        var verb = action.lookup("verb");
        var instanceUnit = /^capivara-instance-[A-Za-z0-9._-]{1,191}\\.service$/;
        var firewallUnit = /^dsm-hybrid-agent-firewall@[A-Za-z0-9._-]{1,191}\\.service$/;

        if (unit && firewallUnit.test(unit) && verb == "start") {
            return polkit.Result.YES;
        }

        if (unit && (
            unit.indexOf("dsm-hybrid-agent-materialize@") === 0 ||
            unit.indexOf("dsm-hybrid-agent-files-access@") === 0 ||
            unit.indexOf("dsm-hybrid-agent-backup-restore@") === 0 ||
            unit.indexOf("dsm-hybrid-agent-native-command@") === 0 ||
            instanceUnit.test(unit)
        )) {
            return polkit.Result.YES;
        }
    }
});
EOF
  chmod 0644 /etc/polkit-1/rules.d/49-capivara-hybrid-materializer.rules
  if [[ ${hybrid_private_enabled} -eq 1 ]]; then
    cat > /etc/polkit-1/rules.d/49-capivara-hybrid-private-backup.rules <<EOF
polkit.addRule(function(action, subject) {
    if (action.id == "org.freedesktop.systemd1.manage-units" &&
        subject.user == "${DSM_USER}") {
        var unit = action.lookup("unit");
        var verb = action.lookup("verb");
        var backupCreateUnit = /^dsm-hybrid-agent-backup-create@[A-Za-z0-9][A-Za-z0-9._-]{0,190}\\.service$/;
        if (unit && backupCreateUnit.test(unit) && verb == "start") {
            return polkit.Result.YES;
        }

    }
});
EOF
    chmod 0644 /etc/polkit-1/rules.d/49-capivara-hybrid-private-backup.rules
  else
    rm -f /etc/polkit-1/rules.d/49-capivara-hybrid-private-backup.rules
  fi
fi

systemctl daemon-reload
echo "[OK] Hybrid privileged runtime substrate instalado."
