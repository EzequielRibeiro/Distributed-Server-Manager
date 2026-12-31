#!/usr/bin/env bash
# Real disposable GitHub-hosted systemd, synthetic process only. Never run on a DSM host.
set -euo pipefail
[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_ENVIRONMENT:-} == github-hosted && $(id -u) == 0 ]] || {
  echo "Refusing non-hosted-runner or non-root execution" >&2; exit 2;
}
[[ $(ps -p 1 -o comm=) == systemd ]] || { echo "Real systemd required" >&2; exit 2; }
REPO=$(realpath -- "${GITHUB_WORKSPACE:?}")
SRC=/var/lib/capivara-dayz-prestart-ci-source
STATE=/var/lib/capivara-dayz-prestart-ci
SNAP=/usr/lib/capivara-agent/dayz-prestart
TICKETS=/var/lib/capivara-dayz-prestart
SOCKET=capivara-dayz-prestart.socket
TEMPLATE=capivara-dayz-prestart@.service
U1=capivara-instance-ci-prestart-standalone.service
U2=capivara-instance-ci-prestart-hybrid.service
A1=capivara-ci-pre-a
A2=capivara-ci-pre-b
GAME=capivara-ci-pre-game
for path in "$SRC" "$STATE" "$SNAP" "$TICKETS" /opt/dsm /opt/capivara-agent /var/lib/capivara-agent /run/capivara-dayz-prestart.sock \
    "/etc/systemd/system/$SOCKET" "/etc/systemd/system/$TEMPLATE" "/etc/systemd/system/$U1" "/etc/systemd/system/$U2"; do
  [[ ! -e "$path" && ! -L "$path" ]] || { echo "Refusing populated host: $path" >&2; exit 2; }
done
# Hosted images may make /opt runner-writable. Never relax the production
# trust predicate or chmod a shared host directory to accommodate the fixture.
for path in / /var /var/lib /usr /usr/lib /etc /etc/systemd /etc/systemd/system; do
  [[ -d "$path" && ! -L "$path" && $(stat -c '%u' -- "$path") == 0 ]] || {
    echo "Untrusted fixture ancestor: $path" >&2; exit 2;
  }
  mode=$(stat -c '%a' -- "$path")
  (( (8#$mode & 022) == 0 )) || {
    echo "Writable fixture ancestor: $path (mode $mode)" >&2; exit 2;
  }
done
for user in "$A1" "$A2" "$GAME"; do
  ! getent passwd "$user" >/dev/null || { echo "Fixture account already exists" >&2; exit 2; }
  ! getent group "$user" >/dev/null || { echo "Fixture group already exists" >&2; exit 2; }
done
cleanup() {
  rc=$?
  trap - EXIT
  set +e
  if (( rc != 0 )); then
    systemctl --no-pager status "$SOCKET" "$U1" "$U2" || true
    journalctl --no-pager -u "$SOCKET" -u 'capivara-dayz-prestart@*.service' -u "$U1" -u "$U2" -n 100 || true
  fi
  systemctl stop "$U1" "$U2" "$SOCKET" || true
  systemctl stop 'capivara-dayz-prestart@*.service' || true
  rm -f -- "/etc/systemd/system/$U1" "/etc/systemd/system/$U2" "/etc/systemd/system/$SOCKET" "/etc/systemd/system/$TEMPLATE"
  systemctl daemon-reload || true
  rm -rf -- "$SRC" "$STATE" "$SNAP" "$TICKETS"
  for user in "$GAME" "$A2" "$A1"; do
    if getent passwd "$user" >/dev/null; then userdel "$user" || true; fi
  done
  exit "$rc"
}
trap cleanup EXIT
for user in "$A1" "$A2" "$GAME"; do
  useradd --system --user-group --no-create-home --shell /usr/sbin/nologin "$user"
done
install -d -o root -g root -m 0755 "$SRC" "$SRC/prestart" "$SRC/runtime" "$SRC/common" "$STATE"
for name in stage.py broker.py client.py validate.py "$SOCKET" "$TEMPLATE"; do
  install -o root -g root -m 0644 "$REPO/agents/linux/prestart/$name" "$SRC/prestart/$name"
done
for name in dayz_interval_prestart_publish.py dayz_interval_reconcile_fence.py dayz_interval_boot_observation.py; do
  install -o root -g root -m 0644 "$REPO/agents/linux/runtime/$name" "$SRC/runtime/$name"
done
for name in dayz_interval_prestart.py dayz_messages.py; do
  install -o root -g root -m 0644 "$REPO/agents/common/$name" "$SRC/common/$name"
done
# Construct only fixture records, XML, and an authorized fence with the real modules.
cat > "$SRC/fixture.py" <<'PY'
import json
import sys
from pathlib import Path
root=Path(__file__).parent
sys.path[:0]=[str(root/"common"),str(root/"runtime")]
from dayz_messages import native_restart_plan, materialize_shutdown_messages_xml, startup_configuration_sha256
from dayz_interval_reconcile_fence import hold
state=Path(sys.argv[1]); instance,agent=sys.argv[2:]
for name in ("instances","dayz-native-restart-history","game/mpmissions/fixture/db"):
    (state/name).mkdir(parents=True,exist_ok=True)
game=state/"game"
(game/"serverDZ.cfg").write_text('class Missions { class DayZ { template="fixture"; }; };')
record={"instance_id":instance,"agent_id":agent,"game_id":"dayz","adapter":"systemd",
        "working_directory":str(game),"arguments":["-config=serverDZ.cfg"]}
policy={"schedule_mode":"interval","interval_seconds":28800,"policy_revision":7}
plan=native_restart_plan(record,480)
materialize_shutdown_messages_xml(Path(plan.messages_path),plan.message)
history={"command_id":"prep","instance_id":instance,"status":"completed","result":{
    "kind":"CapivaraDayZNativeRestartPrepared","materialized":True,"mission":plan.mission,
    "deadline_minutes":480,"configuration_sha256":startup_configuration_sha256(record,480),
    "interval_policy":policy}}
(state/"agent.json").write_text(json.dumps({"agent_id":agent}))
(state/"instances"/(instance+".json")).write_text(json.dumps(record))
(state/"dayz-native-restart-history/prep.json").write_text(json.dumps(history))
hold(state,record,"prep",policy,authorized=True)
PY
chmod 0644 "$SRC/fixture.py"
for role in standalone hybrid; do
  if [[ "$role" == standalone ]]; then user=$A1; agent=ci-agent-a; else user=$A2; agent=ci-agent-b; fi
  install -d -o "$user" -g "$user" -m 0700 "$STATE/$role"
  runuser -u "$user" -- /usr/bin/python3 -I -B "$SRC/fixture.py" "$STATE/$role" "ci-prestart-$role" "$agent"
done
stage() { /usr/bin/python3 -I -B "$SRC/prestart/stage.py" "$@"; }
echo "=== Stage protected standalone/Hybrid fixtures ==="
namei -l "$SRC/prestart/stage.py"
stage --role standalone --state-dir "$STATE/standalone" --config-path "$STATE/standalone/agent.json" --control-user "$A1"
stage --role hybrid --state-dir "$STATE/hybrid" --config-path "$STATE/hybrid/agent.json" --control-user "$A2"
[[ ! -e "$SNAP/enabled" && ! -S /run/capivara-dayz-prestart.sock ]]
for role in standalone hybrid; do
  if [[ "$role" == standalone ]]; then agent=ci-agent-a; unit=$U1; else agent=ci-agent-b; unit=$U2; fi
  cat > "/etc/systemd/system/$unit" <<EOF
[Unit]
Description=Disposable CI DayZ pre-start fixture ($role)
Wants=$SOCKET
After=$SOCKET
X-Capivara-GeneratedBy=capivara-instance-runtime-v1
X-Capivara-Instance=ci-prestart-$role
X-Capivara-Agent=$agent
X-Capivara-Runtime=dayz.stable

[Service]
Type=simple
User=$GAME
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ExecStartPre=-/usr/bin/python3 -I -B $SNAP/client.py ci-prestart-$role
ExecStart=/usr/bin/sleep 300
TimeoutStartSec=45
Restart=no
EOF
  chmod 0644 "/etc/systemd/system/$unit"
done
# Actual kernel/systemd identity, observed while the synthetic process is running.
identity() { systemctl show "$1" -p MainPID -p InvocationID; }
ticket_hash() { sha256sum "$TICKETS/ci-prestart-$1.json" | cut -d' ' -f1; }
verify_ticket() {
  local role=$1 unit=$2 owner=$3
  systemctl is-active --quiet "$unit"
  local ticket="$TICKETS/ci-prestart-$role.json"
  [[ $(stat -c '%u:%a:%h' -- "$ticket") == 0:644:1 ]]
  # The non-root Agent must be able to consume the genuine proof.
  runuser -u "$owner" -- /usr/bin/python3 -I -B - "$SRC" "$STATE/$role" "$unit" "$role" <<'PY'
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import time
src,state,unit,role=sys.argv[1:]
sys.path[:0]=[src+"/runtime",src+"/common"]
from dayz_interval_boot_observation import read_ticket, boot_observation
def show(*props):
    raw=subprocess.check_output(["/usr/bin/systemctl","show",unit,*["-p"+p for p in props]],text=True)
    return dict(line.split("=",1) for line in raw.splitlines() if "=" in line)
values=show("InvocationID","MainPID","ExecMainPID","ExecMainStartTimestampMonotonic",
            "ExecMainExitTimestampMonotonic","ActiveState")
boot=Path("/proc/sys/kernel/random/boot_id").read_text().strip().replace("-","")
record=json.loads(Path(state,"instances","ci-prestart-"+role+".json").read_text())
ticket=read_ticket(record["instance_id"])
process={"adapter":"systemd","available":True,"active_state":values["ActiveState"],
         "main_pid":int(values["MainPID"]),"exec_main_pid":int(values["ExecMainPID"]),
         "boot_id":boot,"invocation_id":values["InvocationID"],
         "main_start_monotonic_us":int(values["ExecMainStartTimestampMonotonic"]),
         "main_exit_monotonic_us":int(values["ExecMainExitTimestampMonotonic"]),
         "observed_monotonic_us":time.monotonic_ns()//1000}
assert boot_observation(record,process,ticket=ticket,observed_at=datetime.now(timezone.utc)), (ticket,values)
assert ticket["interval_policy"]=={"schedule_mode":"interval","interval_seconds":28800,"policy_revision":7}
print("PASS: trusted ticket matches actual startup identity and unchanged XML ("+role+")")
PY
}
echo "=== Activate socket and attest standalone startup ==="
stage --action activate
[[ -f "$SNAP/enabled" ]]
systemctl is-active --quiet "$SOCKET"
systemctl start "$U1"
verify_ticket standalone "$U1" "$A1"
old=$(ticket_hash standalone)
before=$(identity "$U1")
# The same runtime UID, but not the real ControlPID: must fail.
if runuser -u "$GAME" -- /usr/bin/python3 -I -B "$SNAP/client.py" ci-prestart-standalone; then
  echo "Forged peer was accepted" >&2; exit 1
fi
[[ $(ticket_hash standalone) == "$old" ]]
echo "=== Deactivate and challenge stale game unit ==="
stage --action deactivate
[[ ! -e "$SNAP/enabled" ]]
if systemctl is-active --quiet "$SOCKET"; then echo "Socket remained active" >&2; exit 1; fi
[[ $(identity "$U1") == "$before" ]]
systemctl is-active --quiet "$U1"
# A stale game unit still pulls the socket in, but cannot publish a new ticket.
systemctl stop "$U1"
systemctl start "$U1"
systemctl is-active --quiet "$U1"
[[ $(identity "$U1") != "$before" && $(ticket_hash standalone) == "$old" ]]
echo "PASS: forged peer and stale unit rejected; deactivation preserves running process"
systemctl stop "$U1"
stage --action deactivate
stage --action activate
echo "=== Retire standalone and attest Hybrid startup ==="
stage --action retire --role standalone
[[ ! -e "$SNAP/standalone.json" && -f "$SNAP/hybrid.json" && -f "$SNAP/enabled" ]]
systemctl start "$U2"
verify_ticket hybrid "$U2" "$A2"
old_hybrid=$(ticket_hash hybrid)
before_hybrid=$(identity "$U2")
# Changed game files invalidate preparation and cannot overwrite the last ticket.
systemctl stop "$U2"
runuser -u "$A2" -- sed -i 's/<deadline>480<\/deadline>/<deadline>125<\/deadline>/' "$STATE/hybrid/game/mpmissions/fixture/db/messages.xml"
grep -Fq '<deadline>125</deadline>' "$STATE/hybrid/game/mpmissions/fixture/db/messages.xml"
systemctl start "$U2"
systemctl is-active --quiet "$U2"
[[ $(identity "$U2") != "$before_hybrid" && $(ticket_hash hybrid) == "$old_hybrid" ]]
before_hybrid=$(identity "$U2")
echo "=== Retire last scope without stopping game ==="
stage --action retire --role hybrid
[[ ! -e "$SNAP/hybrid.json" && ! -e "$SNAP/enabled" ]]
if systemctl is-active --quiet "$SOCKET"; then echo "Socket remained active" >&2; exit 1; fi
[[ $(identity "$U2") == "$before_hybrid" ]]
systemctl is-active --quiet "$U2"
[[ $(ticket_hash hybrid) == "$old_hybrid" && $(ticket_hash standalone) == "$old" ]]
echo "PASS: scoped retirement preserved Hybrid and running fixture; XML edit rejected; historical tickets retained"
