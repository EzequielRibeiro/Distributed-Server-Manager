"""Exercise the real updater failure handler without touching host services."""
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class UpdateFailureRecoveryTests(unittest.TestCase):
    def test_failed_rollback_reports_critical_error_and_backup(self):
        with tempfile.TemporaryDirectory(prefix="dsm-rollback-test-") as temp:
            backup = Path(temp) / "pre-update.tar.gz"
            backup.write_bytes(b"placeholder: rollback is mocked")
            script = """
source "$1"
trap - ERR
collect_failure_diagnostics() { :; }
cleanup_partial_backup() { :; }
rollback() { return 23; }
UPDATE_TRANSACTION_STARTED=1
UPDATE_FILES_STARTED=1
BACKUP_FILE="$2"
update_failed 999
"""
            result = subprocess.run(
                ["bash", "-c", script, "test", str(ROOT / "update.sh"), str(backup)],
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("CRITICAL: automatic rollback failed", result.stderr)
            self.assertIn(str(backup), result.stderr)
            self.assertTrue(backup.exists(), "Recovery backup must not be removed")

    def test_missing_backup_after_file_replacement_is_critical(self):
        script = """
source "$1"
trap - ERR
collect_failure_diagnostics() { :; }
cleanup_partial_backup() { :; }
UPDATE_TRANSACTION_STARTED=1
UPDATE_FILES_STARTED=1
BACKUP_FILE="/tmp/dsm928-definitely-missing-backup"
update_failed 999
"""
        result = subprocess.run(
            ["bash", "-c", script, "test", str(ROOT / "update.sh")],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("CRITICAL: files changed but no rollback backup is available", result.stderr)

    def test_pre_file_recovery_attempts_both_steps_and_exposes_partial_failure(self):
        for services_rc, games_rc in ((0, 0), (12, 0), (0, 14), (12, 14)):
            with self.subTest(services_rc=services_rc, games_rc=games_rc):
                script = r"""
source "$1"
trap - ERR
collect_failure_diagnostics() { :; }
cleanup_partial_backup() { :; }
RECOVERY_CALLS="$2"
SERVICE_RC="$3"
GAME_RC="$4"
restart_services() { printf 'services\n' >> "$RECOVERY_CALLS"; return "$SERVICE_RC"; }
restart_game_instances() { printf 'games\n' >> "$RECOVERY_CALLS"; return "$GAME_RC"; }
UPDATE_TRANSACTION_STARTED=1
UPDATE_FILES_STARTED=0
BACKUP_FILE=""
update_failed 999
"""
                with tempfile.TemporaryDirectory(prefix="dsm-rollback-early-") as temp:
                    record = Path(temp) / "recovery-calls"
                    result = subprocess.run(
                        ["bash", "-c", script, "test", str(ROOT / "update.sh"),
                         str(record), str(services_rc), str(games_rc)],
                        capture_output=True, text=True, timeout=10,
                    )
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(record.read_text(), "services\ngames\n")
                    if services_rc or games_rc:
                        self.assertIn("CRITICAL: pre-update service/game recovery incomplete", result.stderr)
                        self.assertIn(f"services={services_rc}, games={games_rc}", result.stderr)
                    else:
                        self.assertNotIn("CRITICAL: pre-update service/game recovery incomplete", result.stderr)

    def test_pre_transaction_failure_does_not_attempt_restart(self):
        script = """
source "$1"
trap - ERR
collect_failure_diagnostics() { :; }
cleanup_partial_backup() { :; }
restart_services() { echo SHOULD_NOT_START_SERVICES; return 2; }
restart_game_instances() { echo SHOULD_NOT_START_GAMES; return 3; }
UPDATE_TRANSACTION_STARTED=0
UPDATE_FILES_STARTED=0
BACKUP_FILE=""
update_failed 999
"""
        result = subprocess.run(
            ["bash", "-c", script, "test", str(ROOT / "update.sh")],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("SHOULD_NOT_START", result.stdout + result.stderr)

    def test_game_readiness_requires_a_running_main_process(self):
        script = """
source "$1"
trap - ERR
GAME_INSTANCE_TIMEOUT=0
# The fixture sets the reported properties through environment variables.
update_systemctl() { printf 'LoadState=loaded\\nActiveState=active\\nSubState=%s\\nMainPID=%s\\n' "$SUBSTATE" "$PID"; }
SUBSTATE="$2" PID="$3" wait_for_game_instance_active capivara-instance-test.service
"""
        for substate, pid, expected in (
            ("exited", "0", 124), ("running", "0", 124), ("running", "125", 0)
        ):
            with self.subTest(substate=substate, pid=pid):
                result = subprocess.run(
                    ["bash", "-c", script, "test", str(ROOT / "update.sh"), substate, pid],
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(result.returncode, expected, result.stderr)

    def test_drain_does_not_treat_inconclusive_queries_as_stopped(self):
        script = r"""
source "$1"
trap - ERR
GAME_INSTANCE_TIMEOUT=0
timeout() {
    [[ "$1" == --kill-after=2s && "$2" == 15s && "$3" == systemctl ]] || return 90
    shift 3
    case "$SCENARIO" in
        unreachable) return 1 ;;
        timeout) return 124 ;;
        stopped) printf 'LoadState=loaded\nActiveState=inactive\nSubState=dead\nMainPID=0\n' ;;
        failed) printf 'LoadState=loaded\nActiveState=failed\nSubState=failed\nMainPID=0\n' ;;
        missing) printf 'LoadState=not-found\nActiveState=inactive\nSubState=dead\nMainPID=0\n' ;;
    esac
}
SCENARIO="$2"
wait_for_game_instance_inactive capivara-instance-test.service
"""
        for scenario, status, message in (
            ("unreachable", 2, "Inconclusive systemd query"),
            ("timeout", 124, "systemctl timed out"),
            ("stopped", 0, ""),
            ("failed", 1, "Instance execution failed"),
            ("missing", 2, "Inconclusive systemd properties"),
        ):
            with self.subTest(scenario=scenario):
                result = subprocess.run(
                    ["bash", "-c", script, "test", str(ROOT / "update.sh"), scenario],
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertIn(message, result.stderr)

    def test_minecraft_drain_uses_unit_state_when_supervisor_exits_143(self):
        script = r"""
source "$1"
trap - ERR
GAME_INSTANCE_TIMEOUT=0
update_systemctl() {
    case "$1:${3:-}" in
        show:--property=Environment)
            echo CAPIVARA_GAME_ID=minecraft ;;
        stop:)
            [[ "$SCENARIO" != stop-error ]] || return 143 ;;
        show:--property=LoadState,ActiveState,SubState,MainPID)
            case "$SCENARIO" in
                stopped) printf 'LoadState=loaded\nActiveState=inactive\nSubState=dead\nMainPID=0\n' ;;
                failed) printf 'LoadState=loaded\nActiveState=failed\nSubState=failed\nMainPID=0\n' ;;
                still-running) printf 'LoadState=loaded\nActiveState=active\nSubState=running\nMainPID=321\n' ;;
                inconclusive) return 1 ;;
            esac
            printf 'ExecMainStatus=143\n' ;;
        *) return 90 ;;
    esac
}
SCENARIO="$2"
stop_game_instance capivara-instance-minecraft-test.service
"""
        for scenario, status in (
            ("stopped", 0), ("failed", 1), ("inconclusive", 2),
            ("still-running", 124), ("stop-error", 1),
        ):
            with self.subTest(scenario=scenario):
                result = subprocess.run(
                    ["bash", "-c", script, "test", str(ROOT / "update.sh"), scenario],
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)

    def test_postgresql_recovery_proof_precedes_maintenance(self):
        script = r"""
source "$1"
trap 'exit 77' ERR
for name in require_root validate_preserved_data initialize_logging load_configuration \
    validate_runtime_account validate_argument validate_package check_internet check_disk \
    read_versions enforce_version_policy confirm_update; do
    eval "$name() { :; }"
done
acquire_dsm928_update_admission() { :; }
require_dsm928_recovery_clear() { :; }
DSM_DATABASE_DRIVER=postgresql
DSM_DATABASE_USER=app
DSM_DATABASE_RECOVERY_USER=maintenance
NEW_SRC="$2"
run_update_database_recovery_command() {
    printf 'proof=%s\n' "$2"
    return 1
}
stop_services() { echo "unexpected-stop"; }
run_process_guard() { echo "unexpected-guard"; }
main --yes
"""
        result = subprocess.run(
            ["bash", "-c", script, "test", str(ROOT / "update.sh"), str(ROOT)],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 77, result.stdout + result.stderr)
        self.assertIn("proof=verify-recovery", result.stdout)
        self.assertNotIn("unexpected-", result.stdout)

    def test_real_restart_helpers_propagate_errors_inside_conditional_recovery(self):
        cases = {
            "service_reload": ["daemon-reload"],
            "service_start": ["daemon-reload", "start dsm-dashboard.service"],
            "game_reload": ["daemon-reload"],
            "game_start": ["daemon-reload", "start capivara-instance-test-dayz-001.service"],
            "game_wait": ["daemon-reload", "start capivara-instance-test-dayz-001.service", "wait"],
        }
        # Calling functions as an `if` condition disables Bash's implicit
        # errexit in nested function bodies. Check explicit error propagation.
        script = r"""
source "$1"
trap - ERR
CASE="$2"
CALLS="$3"
SYSTEMD_ENABLED=1
RESTORE_SERVICES=(dsm-dashboard.service)
ACTIVE_GAME_UNITS=(capivara-instance-test-dayz-001.service)
update_systemctl() {
  printf '%s\n' "$*" >> "$CALLS"
  if [[ "$1" == daemon-reload && "$CASE" == *reload ]]; then return 18; fi
  if [[ "$1" == start && "$CASE" == *start ]]; then return 19; fi
  return 0
}
wait_for_game_instance_active() {
  printf 'wait\n' >> "$CALLS"
  if [[ "$CASE" == game_wait ]]; then return 20; fi
  return 0
}
if [[ "$CASE" == service_* ]]; then
  if restart_services; then exit 90; fi
else
  if restart_game_instances; then exit 91; fi
fi
printf 'REJECTED\n'
"""
        for case, expected_calls in cases.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory(prefix="dsm928-restart-guards-") as temp:
                calls = Path(temp) / "calls"
                result = subprocess.run(
                    ["bash", "-c", script, "test", str(ROOT / "update.sh"), case, str(calls)],
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("REJECTED", result.stdout)
                self.assertEqual(calls.read_text().splitlines(), expected_calls)
                self.assertIn("[ERROR]", result.stderr)

    def test_recovery_attempts_every_originally_active_service_and_game(self):
        # A single failed unit must not prevent recovery of subsequent units.
        cases = {
            "service_first_failure": (
                ["daemon-reload", "start dsm-dashboard.service",
                 "start dsm-dashboard-worker.service"], 1),
            "game_first_failure": (
                ["daemon-reload", "start capivara-instance-test-dayz-001.service",
                 "start capivara-instance-test-minecraft-002.service",
                 "wait capivara-instance-test-minecraft-002.service"], 1),
            "game_first_readiness_failure": (
                ["daemon-reload", "start capivara-instance-test-dayz-001.service",
                 "wait capivara-instance-test-dayz-001.service",
                 "start capivara-instance-test-minecraft-002.service",
                 "wait capivara-instance-test-minecraft-002.service"], 1),
            "service_success": (
                ["daemon-reload", "start dsm-dashboard.service",
                 "start dsm-dashboard-worker.service"], 0),
            "game_success": (
                ["daemon-reload", "start capivara-instance-test-dayz-001.service",
                 "wait capivara-instance-test-dayz-001.service",
                 "start capivara-instance-test-minecraft-002.service",
                 "wait capivara-instance-test-minecraft-002.service"], 0),
        }
        script = r"""
source "$1"
trap - ERR
CASE="$2"
CALLS="$3"
SYSTEMD_ENABLED=1
RESTORE_SERVICES=(dsm-dashboard.service dsm-dashboard-worker.service)
ACTIVE_GAME_UNITS=(capivara-instance-test-dayz-001.service capivara-instance-test-minecraft-002.service)
update_systemctl() {
    printf '%s\n' "$*" >> "$CALLS"
    if [[ "$CASE" == service_first_failure && "$*" == "start dsm-dashboard.service" ]]; then return 30; fi
    if [[ "$CASE" == game_first_failure && "$*" == "start capivara-instance-test-dayz-001.service" ]]; then return 40; fi
    return 0
}
wait_for_game_instance_active() {
    printf 'wait %s\n' "$1" >> "$CALLS"
    if [[ "$CASE" == game_first_readiness_failure && "$1" == capivara-instance-test-dayz-001.service ]]; then return 50; fi
    return 0
}
RESULT=0
if [[ "$CASE" == service_* ]]; then
    restart_services || RESULT=$?
else
    restart_game_instances || RESULT=$?
fi
printf 'RECOVERY_RESULT=%s\n' "$RESULT"
"""
        for case, (expected_calls, expected_result) in cases.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory(prefix="dsm928-multi-recovery-") as temp:
                record = Path(temp) / "calls"
                completed = subprocess.run(
                    ["bash", "-c", script, "test", str(ROOT / "update.sh"), case, str(record)],
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertEqual(record.read_text().splitlines(), expected_calls)
                self.assertIn(f"RECOVERY_RESULT={expected_result}", completed.stdout)
                if expected_result:
                    self.assertIn("[ERROR]", completed.stderr)

    def test_successful_rollback_does_not_report_critical_error(self):
        with tempfile.TemporaryDirectory(prefix="dsm-rollback-test-") as temp:
            backup = Path(temp) / "pre-update.tar.gz"
            backup.write_bytes(b"placeholder")
            script = """
source "$1"
trap - ERR
collect_failure_diagnostics() { :; }
cleanup_partial_backup() { :; }
rollback() { return 0; }
UPDATE_TRANSACTION_STARTED=1
UPDATE_FILES_STARTED=1
BACKUP_FILE="$2"
update_failed 999
"""
            result = subprocess.run(
                ["bash", "-c", script, "test", str(ROOT / "update.sh"), str(backup)],
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 1)
            self.assertNotIn("CRITICAL: automatic rollback failed", result.stderr)


if __name__ == "__main__":
    unittest.main()
