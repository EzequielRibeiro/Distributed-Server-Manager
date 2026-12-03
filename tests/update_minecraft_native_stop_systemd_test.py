"""Conventional Minecraft drain with rc.21 supervisor bytes and a real JVM."""
import hashlib
import os
import pwd
import socket
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
SUPERVISOR = ROOT / "agents/linux/runtime/console_supervisor.py"
RC21_SUPERVISOR = "05e61f6b2353fda7103c4530b7351f429436272df0c2382a7c5c91396baa6ce6"


class MinecraftNativeStopSystemdTest(unittest.TestCase):
    def setUp(self):
        if os.environ.get("DSM_TEST_NATIVE_STOP_SYSTEMD") != "1":
            self.skipTest("disposable systemd runner opt-in required")
        self.assertEqual(os.geteuid(), 0)
        self.assertTrue(Path("/run/systemd/system").is_dir())
        self.assertFalse(Path("/opt/dsm").exists())
        self.assertEqual(self.systemctl(
            "list-units", "--no-legend", "--plain", "--state=active",
            "capivara-instance-*.service",
        ).stdout.strip(), "")
        self.assertTrue(Path("/usr/bin/java").exists())

    @staticmethod
    def systemctl(*args, check=True):
        return subprocess.run(
            ["systemctl", *args], check=check, text=True, capture_output=True, timeout=15,
        )

    def test_installed_rc21_supervisor_drains_through_console(self):
        self.assertEqual(hashlib.sha256(SUPERVISOR.read_bytes()).hexdigest(), RC21_SUPERVISOR)
        for case in ("clean", "absolute-jvm", "wrong-executable", "exit143",
                     "wrong-instance", "missing-socket", "wrong-peer", "ignores-stop"):
            with self.subTest(case=case), tempfile.TemporaryDirectory(prefix="dsm-native-stop-") as tmp:
                self.exercise(tmp, case)

    def exercise(self, tmp, case):
        root = Path(tmp)
        root.chmod(0o755)
        supervisor = root / "console_supervisor.py"
        shutil.copyfile(SUPERVISOR, supervisor)
        launcher = Path("/usr/bin/java")
        if case == "absolute-jvm":
            launcher = launcher.resolve(strict=True)
            self.assertTrue(launcher.is_relative_to("/usr/lib/jvm"), launcher)
        if case == "wrong-executable":
            launcher = root / "java"
            launcher.symlink_to("/usr/bin/java")
        source = root / "TestServer.java"
        source.write_text("""
import java.io.BufferedReader;
import java.io.InputStreamReader;

class TestServer {
    public static void main(String[] args) throws Exception {
        System.out.println("TEST_JAVA_READY");
        if ("stop".equals(new BufferedReader(new InputStreamReader(System.in)).readLine())) {
            Thread.sleep(300);
            if ("ignores-stop".equals(args[0])) {
                Thread.sleep(30000);
            }
            System.out.println("TEST_JAVA_NATIVE_STOP");
            if ("exit143".equals(args[0])) {
                System.exit(143);
            }
        } else {
            System.exit(3);
        }
    }
}
""")
        instance = "native-stop-test-" + uuid4().hex[:12]
        unit = f"capivara-instance-{instance}.service"
        runtime = f"capivara-instance-console-{instance}"
        console = Path(f"/run/{runtime}/console.sock")
        identity = "wrong-instance" if case == "wrong-instance" else instance
        unit_file = Path("/run/systemd/system") / unit
        with unit_file.open("x") as handle:
            handle.write(f"""[Service]
Type=simple
User=nobody
RuntimeDirectory={runtime}
RuntimeDirectoryMode=0700
Environment=CAPIVARA_INSTANCE_ID={identity}
Environment=CAPIVARA_GAME_ID=minecraft
Environment=CAPIVARA_ENVIRONMENT_ID=minecraft.java.paper
ExecStart=/usr/bin/python3 {supervisor} --socket {console} -- {launcher} {source} {case}
Restart=no
KillSignal=SIGTERM
KillMode=control-group
TimeoutStopSec=4
""")
        foreign_socket = None
        try:
            self.systemctl("daemon-reload")
            self.systemctl("start", unit)
            for _ in range(60):
                journal = subprocess.run(
                    ["journalctl", "-u", unit, "--no-pager", "-o", "cat"],
                    check=True, text=True, capture_output=True, timeout=5,
                ).stdout
                if "TEST_JAVA_READY" in journal and console.is_socket():
                    break
                time.sleep(0.15)
            else:
                self.fail(f"fixture did not become ready: {journal}")

            group = self.systemctl("show", "--value", "-p", "ControlGroup", unit).stdout.strip()
            cgroup = Path("/sys/fs/cgroup") / group.lstrip("/")
            original_pids = (cgroup / "cgroup.procs").read_text().split()
            self.assertGreaterEqual(len(original_pids), 2)

            if case == "wrong-executable":
                # Keep the Java child running while its configured launcher
                # points to another inode with the same basename and bytes.
                replacement = root / "replacement"
                replacement.mkdir()
                shutil.copy2(Path("/usr/bin/java").resolve(), replacement / "java")
                launcher.unlink()
                launcher.symlink_to(replacement / "java")

            if case in {"missing-socket", "wrong-peer"}:
                console.unlink()
            if case == "wrong-peer":
                foreign_socket = socket.socket(socket.AF_UNIX)
                foreign_socket.bind(str(console))
                user = pwd.getpwnam("nobody")
                os.chown(console, user.pw_uid, user.pw_gid)
                foreign_socket.listen()
            run = subprocess.run(
                ["bash", "-c", 'source "$1"; trap - ERR; GAME_INSTANCE_TIMEOUT=4; stop_game_instance "$2"',
                 "fixture", str(ROOT / "update.sh"), unit],
                capture_output=True, text=True, timeout=12,
            )
            if case in {"clean", "absolute-jvm"}:
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertIn("Native Minecraft shutdown confirmed", run.stdout)
                state = self.systemctl("show", "-p", "ActiveState,MainPID,Result", unit).stdout
                self.assertIn("ActiveState=inactive", state)
                self.assertIn("MainPID=0", state)
                self.assertTrue(all(not Path(f"/proc/{pid}").exists() for pid in original_pids))
                if cgroup.exists():
                    self.assertIn("populated 0", (cgroup / "cgroup.events").read_text().splitlines())
            else:
                self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
                expected = {
                    "wrong-executable": "running Java executable",
                    "exit143": "unclean Minecraft shutdown",
                    "wrong-instance": "different instance",
                    "missing-socket": "No such file",
                    "wrong-peer": "console peer is not the running supervisor",
                    "ignores-stop": "deadline expired",
                }[case]
                self.assertIn(expected, run.stderr)
                if foreign_socket is not None:
                    foreign_socket.settimeout(1)
                    connection, _ = foreign_socket.accept()
                    with connection:
                        connection.settimeout(1)
                        self.assertEqual(connection.recv(64), b"")
                if case == "exit143":
                    state = self.systemctl("show", "-p", "ActiveState,Result,ExecMainStatus", unit).stdout
                    self.assertIn("ActiveState=failed", state)
                    self.assertIn("Result=exit-code", state)
                    self.assertIn("ExecMainStatus=143", state)
                else:
                    self.assertEqual(self.systemctl("is-active", unit).stdout.strip(), "active")
        finally:
            if foreign_socket is not None:
                foreign_socket.close()
            self.systemctl("stop", unit, check=False)
            unit_file.unlink()
            self.systemctl("daemon-reload")


if __name__ == "__main__":
    unittest.main()
