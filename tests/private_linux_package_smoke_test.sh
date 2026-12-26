#!/usr/bin/env bash
set -euo pipefail

# Both installers register their real units and users on this disposable runner.
[[ "${GITHUB_ACTIONS:-}" == true && "${RUNNER_ENVIRONMENT:-}" == github-hosted && "${EUID}" == 0 ]]
for path in /opt/dsm /opt/capivara-agent /etc/capivara-agent /var/lib/capivara-agent /var/lib/capivara-instances /usr/local/bin/cap /usr/local/bin/cap-agent; do
    [[ ! -e "$path" && ! -L "$path" ]] || { echo "Existing installation path: $path" >&2; exit 1; }
done

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
work="$(mktemp -d)"
units=(dsm-dashboard.service dsm-dashboard-worker.service dsm-alert-engine.service capivara-agent.service capivara-agent-console-reader.service)
cleanup() {
    local result=$?
    if (( result )); then
        journalctl --no-pager -n 35 "${units[@]/#/-u}" || true
    fi
    systemctl stop "${units[@]}" capivara-agent-update.path capivara-agent-uninstall.path 2>/dev/null || true
    rm -rf -- "$work"
}
trap cleanup EXIT

version="$(tr -d '\r\n' <"$repo/version")"
controller="capivara-dsm-$version"
agent="capivara-agent-linux-$version"
(
    umask 077
    bash "$repo/release/build_release.sh" HEAD "$work"
    python3 "$repo/release/legacy_updater_bridge.py" "$work/$controller.tar.gz"
    bash "$repo/release/build_agent_package.sh" HEAD "$work"
)
cd "$work"
sha256sum -c ./*.sha256
python3 - "$controller.tar.gz" "$agent.tar.gz" <<'PY'
import sys
import tarfile

for path in sys.argv[1:]:
    with tarfile.open(path) as archive:
        entries = archive.getmembers()
        assert entries, path
        for entry in entries:
            assert (entry.uid, entry.gid) == (0, 0), entry.name
            if entry.isdir():
                assert entry.mode == 0o755, (entry.name, oct(entry.mode))
            elif entry.isfile():
                assert entry.mode in (0o644, 0o755), (entry.name, oct(entry.mode))
PY
tar --same-permissions -xzf "$controller.tar.gz"
tar --same-permissions -xzf "$agent.tar.gz"

env -u SUDO_USER -u SUDO_UID -u SUDO_GID \
    DSM_NODE_ROLE=hybrid DSM_SERVICE_USER=capivara DSM_SERVICE_GROUP=capivara \
    DSM_DATABASE_DRIVER=sqlite DSM_NON_INTERACTIVE=1 DSM_INSTALL_STEAMCMD=0 \
    DSM_WEB_SCHEME=http DSM_WEB_HOST=127.0.0.1 DSM_WEB_PORT=18080 \
    bash "$controller/install.sh" --local
systemctl start "${units[@]:0:3}"
curl --silent --show-error --fail --retry 12 --retry-all-errors --retry-delay 1 \
    --max-time 3 http://127.0.0.1:18080/health >/dev/null

with_identity() {
    local unit="$1" account="$2" pid
    systemctl is-active --quiet "$unit"
    pid="$(systemctl show -p MainPID --value "$unit")"
    [[ "$pid" -gt 1 ]]
    [[ "$(awk '/^Uid:/ {print $3}' "/proc/$pid/status")" == "$(id -u "$account")" ]]
    [[ "$(awk '/^Gid:/ {print $3}' "/proc/$pid/status")" == "$(id -g "$account")" ]]
}
for unit in "${units[@]:0:3}"; do
    with_identity "$unit" capivara
done

# Require the installed Worker heartbeat to publish the snapshot before there
# are any provisioning requests. Then use the production reader as capivara.
hybrid_state=/opt/dsm/runtime/hybrid-agent-state
for _ in $(seq 1 60); do
    if [[ -s "$hybrid_state/agent.json" ]] &&
        grep -Fq 'hybrid heartbeat ok agent=' "$hybrid_state/agent-runtime.log" 2>/dev/null; then
        break
    fi
    sleep 2
done
grep -Fq 'hybrid heartbeat ok agent=' "$hybrid_state/agent-runtime.log"
[[ "$(stat -c %a:%U:%G /opt/dsm/config)" == 755:root:root ]]
[[ "$(stat -c %a:%U:%G /opt/dsm/config/agent.conf)" == 640:capivara:capivara ]]
[[ "$(stat -c %a:%U:%G "$hybrid_state/agent.json")" == 600:capivara:capivara ]]
runuser -u capivara -- test ! -w /opt/dsm/config
runuser -u capivara -- env DSM_ROOT=/opt/dsm PYTHONPATH=/opt/dsm/dashboard/workers python3 - <<'PY_READ'
import os
import pwd

from hybrid_agent_worker import ROOT, _database_environment, _hybrid_agent_config, _read_shell_values
from runtime_backend import backend_from_environment

assert os.geteuid() == pwd.getpwnam("capivara").pw_uid
agent_id = _read_shell_values(ROOT / "config/agent.conf")["AGENT_ID"]
config = _hybrid_agent_config(ROOT, agent_id)
assert config["instance_storage_root"] == str(ROOT / "runtime/hybrid-instance-storage")
backend = backend_from_environment(_database_environment(ROOT))
with backend.connect() as connection:
    row = connection.execute(
        "SELECT health_status, last_seen FROM agent_runtime_inventory WHERE agent_id=?",
        (agent_id,),
    ).fetchone()
assert row and row["health_status"] == "online" and row["last_seen"]
PY_READ

# Use the existing local pairing repository and keep the token out of CI logs.
token="$(PYTHONPATH=/opt/dsm/database DSM_ROOT=/opt/dsm python3 - <<'PY'
from agent_pairing_repository import AgentPairingRepository
from runtime_backend import backend_from_environment

backend = backend_from_environment()
with backend.connect() as connection:
    controller = connection.execute("SELECT id FROM controllers WHERE status = 'active'").fetchone()[0]
print(AgentPairingRepository(backend).issue_token(controller_id=controller).token)
PY
)"
CAPIVARA_PAIRING_TOKEN="$token" CAPIVARA_AGENT_CLI_PATH=/usr/local/bin/cap-agent \
    bash "$agent/install-agent.sh" --controller-url http://127.0.0.1:18080
unset token

for _ in $(seq 1 30); do
    if python3 -c 'import json; from pathlib import Path; d=json.loads(Path("/etc/capivara-agent/agent.json").read_bytes()); assert d.get("credential_id") and not d.get("pairing_token")' 2>/dev/null; then
        break
    fi
    sleep 1
done
python3 -c 'import json; from pathlib import Path; d=json.loads(Path("/etc/capivara-agent/agent.json").read_bytes()); assert d.get("credential_id") and not d.get("pairing_token")'
with_identity capivara-agent.service capivara-agent

[[ "$(stat -c %a:%U:%G /opt/dsm/config/dsm.conf)" == 640:capivara:capivara ]]
[[ "$(stat -c %a:%U:%G /opt/dsm/runtime/hybrid-agent-state/backups)" == 700:capivara:capivara ]]
[[ "$(stat -c %a:%U:%G /opt/dsm/runtime/hybrid-instance-storage)" == 711:root:root ]]
[[ "$(stat -c %a:%U:%G /etc/capivara-agent/agent.json)" == 600:capivara-agent:capivara-agent ]]
[[ "$(stat -c %a:%U:%G /var/lib/capivara-agent/backups)" == 700:capivara-agent:capivara-agent ]]
[[ "$(stat -c %a:%U:%G /var/lib/capivara-instances)" == 711:root:root ]]
runuser -u capivara -- test -r /opt/dsm/config/dsm.conf
runuser -u capivara-agent -- test -r /etc/capivara-agent/agent.json
runuser -u capivara -- test ! -r /etc/capivara-agent/agent.json
runuser -u capivara-agent -- test ! -r /opt/dsm/config/dsm.conf
runuser -u capivara-agent -- test ! -r /opt/dsm/runtime/hybrid-agent-state/agent.json
runuser -u capivara-instance -- test ! -r /opt/dsm/runtime/hybrid-agent-state/agent.json
runuser -u capivara-instance -- test ! -r /opt/dsm/runtime/hybrid-agent-state/backups
runuser -u capivara-instance -- test ! -r /var/lib/capivara-agent/backups
echo "Final packages installed; Controller services and enrolled Agent running as their service identities."
