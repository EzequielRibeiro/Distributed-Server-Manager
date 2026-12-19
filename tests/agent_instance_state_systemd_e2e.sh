#!/usr/bin/env bash
# Isolated, disposable real-systemd proof of Agent traversal repair.
set -Eeuo pipefail

[[ "${EUID}" -eq 0 ]] || { echo "Must run as root in isolated CI"; exit 1; }
[[ -d /run/systemd/system ]] || { echo "Real systemd unavailable"; exit 1; }
command -v runuser >/dev/null
command -v systemctl >/dev/null

UNIT="dsm-ci-permissions-1094.service"
GROUP="capivara-agent"
AGENT="capivara-agent"
GAME="dsm-ci-game-1094"
OUTSIDER="dsm-ci-other-1094"
INSTANCE="dsm-ci-permissions-1094"
ROOT="/var/lib/capivara-instances/${INSTANCE}"
WORKSHOP="${ROOT}/content/workshop"
UNIT_FILE="/run/systemd/system/${UNIT}"
INITIAL_PID=""
PROBE_DIR=""

cleanup() {
  systemctl stop "${UNIT}" >/dev/null 2>&1 || true
  rm -f -- "${UNIT_FILE}"
  systemctl daemon-reload >/dev/null 2>&1 || true
  systemctl reset-failed "${UNIT}" >/dev/null 2>&1 || true
  if [[ "${ROOT}" == "/var/lib/capivara-instances/dsm-ci-permissions-1094" ]]; then
    rm -rf -- "${ROOT}"
  fi
  if [[ -n "${PROBE_DIR}" ]]; then rm -rf -- "${PROBE_DIR}"; fi
  userdel "${OUTSIDER}" >/dev/null 2>&1 || true
  userdel "${GAME}" >/dev/null 2>&1 || true
  userdel "${AGENT}" >/dev/null 2>&1 || true
  groupdel "${GROUP}" >/dev/null 2>&1 || true
}
# GitHub-hosted runners are disposable. Refuse to reuse or delete any identity
# which existed before this test.
for account in "${AGENT}" "${GAME}" "${OUTSIDER}"; do
  if getent passwd "${account}" >/dev/null; then
    echo "Pre-existing test account ${account}; refusing to modify"; exit 1
  fi
done
if getent group "${GROUP}" >/dev/null || [[ -e "${UNIT_FILE}" || -e "${ROOT}" ]]; then
  echo "Pre-existing test group, unit, or directory; refusing to modify"; exit 1
fi
trap cleanup EXIT

groupadd --system "${GROUP}"
useradd --system --no-create-home --gid "${GROUP}" "${AGENT}"
useradd --system --no-create-home --gid "${GROUP}" "${GAME}"
useradd --system --no-create-home "${OUTSIDER}"

install -d -o root -g root -m 0755 /var/lib/capivara-instances
cat >"${UNIT_FILE}" <<EOF
[Unit]
Description=Disposable Capivara instance permissions test
[Service]
Type=simple
User=${GAME}
StateDirectory=capivara-instances/${INSTANCE}
StateDirectoryMode=0700
ExecStart=/usr/bin/sleep 300
Restart=no
EOF
systemctl daemon-reload
systemctl start "${UNIT}"
systemctl is-active --quiet "${UNIT}"
INITIAL_PID="$(systemctl show --value -p MainPID "${UNIT}")"
[[ "${INITIAL_PID}" =~ ^[1-9][0-9]*$ ]]
[[ "$(stat -c %U:%G "${ROOT}")" == "${GAME}:${GROUP}" ]]
[[ "$(stat -c %a "${ROOT}")" == "700" ]]

install -d -o "${AGENT}" -g "${GROUP}" -m 0770 "${ROOT}/content"
install -d -o "${AGENT}" -g "${GROUP}" -m 0770 "${WORKSHOP}"

if runuser -u "${AGENT}" -- test -w "${WORKSHOP}"; then
  echo "Agent unexpectedly had access through 0700 root"; exit 1
fi

# This is the actual code shipped by the PR, not an inline chmod substitute.
PYTHONPATH="${GITHUB_WORKSPACE:-$PWD}/agents/linux/runtime" python3 - <<'PY'
from materializers.instance_state_access import reconcile_instance_root_traversal
spec = {
    "instance_id": "dsm-ci-permissions-1094",
    "user": "dsm-ci-game-1094",
}
assert reconcile_instance_root_traversal(spec) == "needs_group_traverse"
assert reconcile_instance_root_traversal(spec, apply=True) == "repaired"
assert reconcile_instance_root_traversal(spec, apply=True) == "already_accessible"
PY

[[ "$(stat -c %a "${ROOT}")" == "710" ]]
runuser -u "${AGENT}" -- test -w "${WORKSHOP}"
if runuser -u "${AGENT}" -- test -r "${ROOT}"; then
  echo "Agent unexpectedly gained root directory listing"; exit 1
fi
if runuser -u "${OUTSIDER}" -- test -x "${ROOT}"; then
  echo "Unrelated user unexpectedly gained root traversal"; exit 1
fi

# Invoke the shipped guard as the Agent inside a read-only systemd mount
# namespace. Both trees have the same DAC permissions; only one is writable.
PROBE_DIR="$(mktemp -d /run/dsm-permissions-ci.XXXXXXXX)"
chmod 0755 "${PROBE_DIR}"
install -m 0644 "${GITHUB_WORKSPACE:-$PWD}/agents/linux/runtime/permission_policy.py" "${PROBE_DIR}/"
install -d -o "${AGENT}" -g "${GROUP}" -m 0770 "${ROOT}/content/staging" "${ROOT}/content/read-only"
systemd-run --quiet --wait --pipe --collect \
  -p "User=${AGENT}" -p "Group=${GROUP}" \
  -p ProtectSystem=strict -p ProtectHome=true -p PrivateTmp=true -p NoNewPrivileges=true \
  -p "ReadWritePaths=${ROOT}/content" -p "ReadOnlyPaths=${ROOT}/content/read-only" \
  /usr/bin/python3 -I -B -c '
import os
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from permission_policy import require_directory_access, require_replacement_access
root = Path(sys.argv[2])
require_replacement_access(root / "workshop", root / "staging")
path = root / "read-only"
assert path.stat().st_uid == os.geteuid()
try:
    require_directory_access(path, os.W_OK | os.X_OK)
except PermissionError:
    pass
else:
    raise AssertionError("systemd read-only mount incorrectly admitted write access")
try:
    require_directory_access(root.parent, os.R_OK)
except PermissionError:
    pass
else:
    raise AssertionError("Agent incorrectly gained private root listing")
' "${PROBE_DIR}" "${ROOT}/content"

install -o "${AGENT}" -g "${GROUP}" -m 0640 /dev/null "${WORKSHOP}/fixture.pbo"
systemd-run --quiet --wait --pipe --collect \
  -p "User=${GAME}" -p "Group=${GROUP}" \
  -p ProtectSystem=strict -p ProtectHome=true -p PrivateTmp=true -p NoNewPrivileges=true \
  -p "ReadWritePaths=${ROOT}" \
  /usr/bin/test -r "${WORKSHOP}/fixture.pbo"

# Simulate post-upgrade unit refresh WITHOUT stop/start of the running game.
sed -i 's/StateDirectoryMode=0700/StateDirectoryMode=0710/' "${UNIT_FILE}"
systemctl daemon-reload
[[ "${INITIAL_PID}" == "$(systemctl show --value -p MainPID "${UNIT}")" ]]
systemctl is-active --quiet "${UNIT}"
[[ "$(stat -c %a "${ROOT}")" == "710" ]]
echo "PASS: real systemd, Agent access, other-user isolation, preserved game PID"
