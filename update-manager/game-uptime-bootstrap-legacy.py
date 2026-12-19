"""Installed rc.9/rc.12 bootstrap admission and discovery."""

from contextlib import ExitStack, contextmanager
import fcntl
import grp
import stat
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import subprocess
import time

STATE = Path("/var/lib/capivara-dsm-928")
RUNTIME = Path("/run/capivara-dsm")
LIBEXEC = Path("/usr/local/libexec")
CONTROLLER = Path("/opt/dsm")
AGENT = Path("/opt/capivara-agent")
UNITS = Path("/etc/systemd/system")
LEGACY = {
    "controller": ("2.0.133-rc.12", "0e943acf5e988244f7891a4ba3ab569c35ed1b21"),
    "agent": ("2.0.133-rc.9", "ae347f69bc359458b6ad06e4ebd0e29d071e6b54"),
}
AGENT_MANIFEST_SHA256 = "3d0e40a83f35559cd2ebbffb87ef8ec5b0634a537d797a395bdbd5b609cb4aaa"
AGENT_SELECTORS = {
    b"CAPIVARA_BACKUP_CREATE_UNIT_TEMPLATE": b"capivara-agent-backup-create@{command_id}.service",
    b"CAPIVARA_BACKUP_RESTORE_UNIT_TEMPLATE": b"capivara-agent-backup-restore@{command_id}.service",
}
AGENT_SERVICES = (
    "capivara-agent.service", "capivara-agent-console-reader.service",
    "capivara-agent-runtime-identity.service", "capivara-agent-update.path",
    "capivara-agent-update.service", "capivara-agent-uninstall.path",
    "capivara-agent-uninstall.service", "capivara-agent-backup-create@.service",
    "capivara-agent-backup-restore@.service", "capivara-agent-firewall@.service",
    "capivara-agent-materialize@.service",
)
AGENT_BYTECODE_UNITS = tuple(
    name for name in AGENT_SERVICES
    if name.endswith(".service") and name != "capivara-agent.service"
)
BYTECODE_DROPIN = "99-dsm928-no-bytecode.conf"


def bytecode_dropin(fragment):
    """Reproduce the signed command lists with one added interpreter flag."""
    commands = {}
    for raw in fragment.splitlines():
        key, _, command = raw.partition(b"=")
        if key not in (b"ExecStartPre", b"ExecStart"):
            continue
        if not re.fullmatch(rb"\+?/usr/bin/python3 [^\\\r\n]+", command):
            raise BootstrapBlocked("unverified_legacy_python_command")
        commands.setdefault(key, []).append(
            command.replace(b"/usr/bin/python3 ", b"/usr/bin/python3 -B ", 1))
    if len(commands.get(b"ExecStart", [])) != 1:
        raise BootstrapBlocked("unverified_legacy_python_entrypoint")
    lines = [b"[Service]", b"Environment=PYTHONDONTWRITEBYTECODE=1"]
    for key, values in commands.items():
        lines.append(key + b"=")
        lines.extend(key + b"=" + value for value in values)
    return b"\n".join(lines) + b"\n"


CONTROLLER_SERVICES = (
    "dsm-dashboard.service", "dsm-dashboard-worker.service", "dsm-alert-engine.service",
    "dsm-controller-log-reader.service", "dsm-controller-service-topology.service",
)
# These units are static definitions which may exist but must be inactive.
INACTIVE_CONTROLLER_SERVICES = {
    "dsm-watchdog.service", "dsm928-wire-replay.socket", "dsm928-wire-replay@.service",
}
POLICY = Path("/etc/polkit-1/rules.d/00-capivara-dsm-bootstrap.rules")
POLICY_SOURCE = Path(__file__).with_name("game-uptime-bootstrap-polkit.rules")
FINALIZER = Path("/run/capivara-agent-uninstall-finalize.sh")


class BootstrapBlocked(RuntimeError):
    pass


class InstalledFence:
    def __init__(self, role, modules, reference, proof):
        self.role = role
        (self.scope, self.identity, self.coordinator, self.privileged,
         self.finalization, self.ssh) = modules
        self.reference = reference / "payload"
        self.proof = proof

    def _unit(self, unit, expected):
        if unit.endswith(".path"):
            probe = self.scope._systemd_read(
                "show", unit, "--no-pager",
                "--property=LoadState,FragmentPath,DropInPaths,NeedDaemonReload")
            if set(probe.splitlines()) != {
                "LoadState=loaded", "FragmentPath=" + str(UNITS / unit),
                "DropInPaths=", "NeedDaemonReload=no",
            } or self.scope._mutator_bytes(UNITS / unit, owner=0)[0] != expected:
                raise BootstrapBlocked("unverified_legacy_path:" + unit)
        elif unit == "capivara-agent.service":
            return self._agent_unit(unit, expected)
        elif unit in ("dsm-dashboard.service", "dsm-dashboard-worker.service"):
            return self._controller_unit(unit, expected)
        else:
            self.scope._effective_mutator_unit(
                unit.replace("@.", "@dsm928-probe."), UNITS / unit, expected,
                systemctl=self.scope._systemd_read)

    def _bytecode_unit(self, name, expected):
        unit = name.replace("@.", "@dsm928-probe.")
        fragment = UNITS / name
        folder = UNITS / (name + ".d")
        dropin = folder / BYTECODE_DROPIN
        show = lambda: self.scope._systemd_read(
            "show", unit, "--no-pager",
            "--property=LoadState,FragmentPath,DropInPaths,NeedDaemonReload,KillMode")
        raw = show()
        if raw.splitlines().count("DropInPaths=") == 1 and not os.path.lexists(dropin):
            self.scope._effective_mutator_unit(unit, fragment, expected,
                                               systemctl=self.scope._systemd_read)
            return None
        info = folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise BootstrapBlocked("untrusted_rc9_bytecode_dropin_directory")
        required = {"LoadState=loaded", "FragmentPath=" + str(fragment),
                    "DropInPaths=" + str(dropin), "NeedDaemonReload=no",
                    "KillMode=control-group"}
        if (len(raw.splitlines()) != len(required) or set(raw.splitlines()) != required
                or self.scope._mutator_bytes(fragment, owner=0)[0] != expected
                or self.scope._mutator_bytes(dropin, owner=0)[0] != bytecode_dropin(expected)
                or show() != raw):
            raise BootstrapBlocked("unverified_rc9_bytecode_unit:" + name)
        return self.scope._evidence_identity(dropin)

    def _agent_unit(self, unit, expected):
        # Only the two reviewed operational drop-ins are permitted. Pin
        # exact bytes/inodes, not a general systemd environment parser.
        folder = UNITS / (unit + ".d")
        evidence = self.scope._systemd_read(
            "show", unit, "--no-pager",
            "--property=LoadState,FragmentPath,DropInPaths,NeedDaemonReload,KillMode")
        line = next((s for s in evidence.splitlines() if s.startswith("DropInPaths=")), "")
        fields = line.removeprefix("DropInPaths=").split()
        found = {Path(path) for path in fields}
        steam = folder / "30-steam-account.conf"
        restore = folder / "96-capivara-backup-restore.conf"
        contract = {"LoadState=loaded", "FragmentPath=" + str(UNITS / unit),
                    "NeedDaemonReload=no", "KillMode=control-group", line}
        if (not line or len(evidence.splitlines()) != len(contract)
                or set(evidence.splitlines()) != contract
                or len(fields) != len(found) or not found <= {steam, restore}
                or self.scope._mutator_bytes(UNITS / unit, owner=0)[0] != expected):
            raise BootstrapBlocked("unverified_rc9_agent_unit_or_dropins")
        pins = {}
        if found:
            info = folder.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                raise BootstrapBlocked("untrusted_rc9_agent_dropin_directory")
        for path in sorted(found):
            before = path.lstat()
            content, changed = self.scope._mutator_bytes(path, owner=0)
            identity = lambda item: (item.st_dev, item.st_ino, item.st_mode,
                                     item.st_uid, item.st_size, item.st_ctime_ns)
            valid = (re.fullmatch(rb'\[Service\]\nEnvironment="DSM_STEAM_USER=[A-Za-z0-9_]{3,32}"\n', content)
                     if path == steam else content ==
                     b"[Service]\nEnvironment=CAPIVARA_BACKUP_RESTORE_UNIT_TEMPLATE=capivara-agent-backup-restore@{command_id}.service\n")
            if not valid or identity(path.lstat()) != identity(before):
                raise BootstrapBlocked("unverified_rc9_agent_dropin:" + path.name)
            pins[str(path)] = [before.st_dev, before.st_ino, before.st_mode,
                               before.st_uid, changed, hashlib.sha256(content).hexdigest()]
        if self.scope._systemd_read(
                "show", unit, "--no-pager",
                "--property=LoadState,FragmentPath,DropInPaths,NeedDaemonReload,KillMode") != evidence:
            raise BootstrapBlocked("rc9_agent_dropin_inventory_changed")
        return pins

    def _controller_unit(self, unit, expected):
        # Exact reviewed profiles, not a general-purpose systemd parser.
        required = {}
        optional = {}
        if unit == "dsm-dashboard-worker.service":
            required = {
                "40-hybrid-backup-restore.conf":
                    "Environment=CAPIVARA_BACKUP_RESTORE_UNIT_TEMPLATE=dsm-hybrid-agent-backup-restore@{command_id}.service",
                "45-hybrid-native-command.conf":
                    "Environment=CAPIVARA_NATIVE_COMMAND_UNIT_TEMPLATE=dsm-hybrid-agent-native-command@{command_id}.service",
            }
            optional = {
                "20-hybrid-materializer.conf":
                    'Environment="CAPIVARA_MATERIALIZER_UNIT_TEMPLATE=dsm-hybrid-agent-materialize@{instance_id}.service"',
                "30-backup-retention.conf": "Environment=DSM_TRACKED_BACKUP_RETENTION_ENABLED=1",
                "30-capivara-agent-group.conf": "SupplementaryGroups=capivara-agent",
                "50-journal-access.conf": "SupplementaryGroups=capivara-agent systemd-journal",
                "70-workshop-update-detection.conf": "Environment=DSM_WORKSHOP_UPDATE_DETECTION_ENABLED=1",
            }
        folder = UNITS / (unit + ".d")
        evidence = self.scope._systemd_read(
            "show", unit, "--no-pager",
            "--property=LoadState,FragmentPath,DropInPaths,NeedDaemonReload,KillMode")
        dropins = next((line for line in evidence.splitlines()
                        if line.startswith("DropInPaths=")), "")
        fields = dropins.removeprefix("DropInPaths=").split()
        found = {Path(path) for path in fields}
        required_paths = {folder / name for name in required}
        profiles = {folder / name: value for name, value in {**required, **optional}.items()}
        if folder / "60-minecraft005-migration.conf" in found:
            raise BootstrapBlocked("legacy_serverpack_migration_requires_review:" + unit)
        contract = {"LoadState=loaded", "FragmentPath=" + str(UNITS / unit),
                    "NeedDaemonReload=no", "KillMode=control-group", dropins}
        if (not dropins or len(evidence.splitlines()) != len(contract)
                or set(evidence.splitlines()) != contract
                or len(fields) != len(found) or not required_paths <= found
                or not found <= profiles.keys()
                or self.scope._mutator_bytes(UNITS / unit, owner=0)[0] != expected):
            raise BootstrapBlocked("unverified_rc12_controller_unit_or_dropins:" + unit)
        if found:
            info = folder.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                raise BootstrapBlocked("untrusted_rc12_dropin_directory:" + unit)
        pins = {}
        for path in sorted(found):
            before = path.lstat()
            content, changed = self.scope._mutator_bytes(path, owner=0)
            identity = lambda item: (item.st_dev, item.st_ino, item.st_mode,
                                     item.st_uid, item.st_size, item.st_ctime_ns)
            if (content != ("[Service]\n" + profiles[path] + "\n").encode()
                    or identity(path.lstat()) != identity(before)):
                raise BootstrapBlocked("unverified_rc12_dropin:" + path.name)
            entry = profiles[path]
            if entry.startswith("SupplementaryGroups="):
                for name in entry.split("=", 1)[1].split():
                    if grp.getgrnam(name).gr_gid == 0:
                        raise BootstrapBlocked("privileged_rc12_dropin_group:" + name)
            pins[str(path)] = [before.st_dev, before.st_ino, before.st_mode,
                               before.st_uid, changed, hashlib.sha256(content).hexdigest()]
        if self.scope._systemd_read(
                "show", unit, "--no-pager",
                "--property=LoadState,FragmentPath,DropInPaths,NeedDaemonReload,KillMode") != evidence:
            raise BootstrapBlocked("rc12_dropin_inventory_changed:" + unit)
        return pins

    def _check_live_migration_disabled(self, inventory):
        # Removing a drop-in and reloading systemd does not change the
        # environment of an already-running Controller or Worker.
        for _, pid, _ in inventory[2]:
            entries = (Path("/proc") / str(pid) / "environ").read_bytes().split(b"\0")
            for entry in entries:
                key, _, value = entry.partition(b"=")
                if ((key == b"CAPIVARA_SERVERPACK_MIGRATION_MODE"
                     and value.strip().lower() not in (b"", b"off", b"disabled"))
                        or (key == b"CAPIVARA_ENABLE_SERVERPACK_MIGRATION_HOMOLOGATION"
                            and value.strip().upper() == b"YES")):
                    raise BootstrapBlocked("legacy_live_serverpack_migration_requires_review")

    def _installed_units(self, known):
        patterns = ("dsm-*", "dsm928-*", "capivara-*")
        files = self.scope._systemd_read("list-unit-files", "--no-legend", "--no-pager", *patterns)
        active = self.scope._systemd_read(
            "list-units", "--no-legend", "--no-pager", "--plain",
            "--state=active,activating,reloading,deactivating", *patterns)
        for listing, allowed in ((files, set(known) | INACTIVE_CONTROLLER_SERVICES),
                                 (active, set(known))):
            for line in listing.splitlines():
                fields = line.split()
                if len(fields) < 2:
                    raise BootstrapBlocked("unverified_legacy_unit_inventory")
                unit = re.sub(r"@[^@]+\.service$", "@.service", fields[0])
                if (unit not in allowed
                        and not re.fullmatch(r"capivara-instance-[A-Za-z0-9_.-]+\.service", unit)):
                    raise BootstrapBlocked("uncovered_legacy_unit:" + fields[0])

    def _source_files(self, installed, mapping, starts):
        latest = 0
        for relative, expected in mapping.items():
            actual, changed = self.scope._mutator_bytes(installed / relative)
            if hashlib.sha256(actual).hexdigest() != expected:
                raise BootstrapBlocked("legacy_mutator_source_changed:" + relative)
            latest = max(latest, changed)
        boot = [line.split()[1] for line in Path("/proc/stat").read_text().splitlines()
                if line.startswith("btime ")]
        if len(boot) != 1 or not boot[0].isdecimal():
            raise BootstrapBlocked("legacy_boot_time_unverified")
        for start in starts:
            if int(boot[0]) * 10**9 + start * 10**9 // os.sysconf("SC_CLK_TCK") <= latest:
                raise BootstrapBlocked("legacy_process_predates_verified_source")

    def _agent(self):
        before = self.coordinator._installed_agent_daemon_snapshot()
        manifest = self.scope._mutator_bytes(AGENT / "manifest.json", owner=0)[0]
        if hashlib.sha256(manifest).hexdigest() != AGENT_MANIFEST_SHA256:
            raise BootstrapBlocked("unsupported_standalone_rc9_package_manifest")
        package = json.loads(manifest)["files"]
        mapping = {name.removeprefix("agent/"): meta["sha256"] for name, meta in package.items()
                   if name.startswith("agent/") and name.endswith(".py")}
        installed = set()
        for directory in ("runtime", "privileged", "updater", "common"):
            for path in (AGENT / directory).rglob("*"):
                if path.is_symlink() or path.suffix in (".pyc", ".pyo"):
                    raise BootstrapBlocked("unverified_standalone_python_import:" + path.name)
                if path.suffix == ".py":
                    installed.add(path.relative_to(AGENT).as_posix())
        if installed != set(mapping):
            raise BootstrapBlocked("standalone_mutator_source_inventory_mismatch")
        self._source_files(AGENT, mapping, [before["start_ticks"]])
        self._installed_units(AGENT_SERVICES)
        bytecode_evidence = {}
        for name in AGENT_SERVICES:
            expected = (self.reference / "agents/linux/services" / name).read_bytes()
            if hashlib.sha256(expected).hexdigest() != package["services/" + name]["sha256"]:
                raise BootstrapBlocked("standalone_unit_contract_differs_from_rc9:" + name)
            if name in AGENT_BYTECODE_UNITS:
                pins = self._bytecode_unit(name, expected)
                if pins is not None:
                    bytecode_evidence[name] = pins
            else:
                pins = self._unit(name, expected)
            if name == "capivara-agent.service":
                agent_unit_evidence = pins
        env = (Path("/proc") / str(before["pid"]) / "environ").read_bytes()
        seen = set()
        for item in env.split(b"\0"):
            key, _, value = item.partition(b"=")
            if key.startswith(b"CAPIVARA_") and key.endswith(b"_UNIT_TEMPLATE"):
                if key in seen or AGENT_SELECTORS.get(key) != value:
                    raise BootstrapBlocked("uncovered_standalone_helper_selector")
                seen.add(key)
        if self.coordinator._installed_agent_daemon_snapshot() != before:
            raise BootstrapBlocked("standalone_daemon_identity_changed")
        # Keep the signed source/daemon witness intact and bind the exact
        # reviewed local configuration to every prepare/apply checkpoint.
        if bytecode_evidence and set(bytecode_evidence) != set(AGENT_BYTECODE_UNITS):
            raise BootstrapBlocked("rc9_bytecode_unit_inventory_incomplete")
        return {**before, "agent_unit_evidence": agent_unit_evidence,
                **({"bytecode_units": bytecode_evidence} if bytecode_evidence else {})}

    def _controller(self):
        account = self.identity._systemd_status("dsm-dashboard.service")["User"]
        worker = self.identity._systemd_status("dsm-dashboard-worker.service")["User"]
        if not account or account != worker:
            raise BootstrapBlocked("controller_worker_account_mismatch")
        user = pwd.getpwnam(account)
        self.scope._check_controller_topology_settled()
        self.scope._check_hybrid_mutators(
            CONTROLLER, self.reference, UNITS, systemctl=self.scope._systemd_read,
            identity=self.identity)
        helpers = tuple("dsm-hybrid-agent-" + kind + "@.service"
                        for kind in self.scope._HYBRID_HELPERS)
        self._installed_units((*CONTROLLER_SERVICES, *helpers))
        evidence = {}
        for name in CONTROLLER_SERVICES:
            raw = (self.reference / "systemd" / name).read_bytes()
            # The installer renders the same user/group used by the live unit.
            group = self.scope._systemd_read("show", name, "--property=Group", "--value").strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]*", group):
                raise BootstrapBlocked("unverified_controller_service_group")
            evidence[name] = self._unit(name, raw.replace(b"{{DSM_USER}}", os.fsencode(account))
                       .replace(b"{{DSM_GROUP}}", os.fsencode(group)))
        self.controller_unit_evidence = evidence
        return user.pw_uid

    def _controller_inventory(self, uid):
        # Obtain the Hybrid id without accepting any omitted Agent. The
        # installed reader subsequently verifies the whole active registry.
        config = CONTROLLER / "runtime/hybrid-agent-state/agent.json"
        hybrid = json.loads(self.scope._mutator_bytes(config)[0]).get("agent_id")
        if not isinstance(hybrid, str) or not hybrid:
            raise BootstrapBlocked("legacy_hybrid_identity_unverified")
        inventory = self.scope._read_installed_controller_agents(None, hybrid, expected_uid=uid)
        self._check_live_migration_disabled(inventory)
        before = self.identity._controller_identity()
        paths = ("update.sh", "dashboard/server_part22.py", "monitor/alert_engine.py",
                 "dashboard/game_uptime_controller_agent_http_flock.py",
                 "dashboard/game_uptime_controller_mutation_gate.py",
                 "agents/linux/runtime/game_uptime_maintenance_hold.py",
                 *(f"dashboard/workers/{name}.py" for name in self.scope.WORKERS
                   if name != "scheduler_worker"),
                 "dashboard/workers/scheduler_worker.sh",
                 "dashboard/workers/maintenance_hold_gate.py")
        self._source_files(CONTROLLER, {
            path: hashlib.sha256((self.reference / path).read_bytes()).hexdigest()
            for path in paths},
                           [row[2] for row in inventory[2]])
        if self.identity._controller_identity() != before:
            raise BootstrapBlocked("controller_daemon_identity_changed")
        return inventory

    def verify_policy_file(self):
        for directory in (POLICY.parent, Path("/usr/share/polkit-1/rules.d")):
            if any(path.name <= POLICY.name and path != POLICY
                   for path in directory.glob("*.rules")):
                raise BootstrapBlocked("unreviewed_preceding_systemd_admission_rule")
        if (self.scope._mutator_bytes(POLICY, owner=0)[0]
                != self.scope._mutator_bytes(POLICY_SOURCE, owner=0)[0]):
            raise BootstrapBlocked("independent_systemd_admission_policy_unverified")

    def _check_policy_loaded(self, daemons, uid):
        self.verify_policy_file()
        if self.role == "agent":
            pid, start, uid = daemons["pid"], daemons["start_ticks"], daemons["uid"]
        else:
            _, pid, start = next(row for row in daemons[2] if row[0] == "controller")
        checks = (
            ("dsm928-bootstrap-policy-probe.service", "dsm928-bootstrap-probe", 0),
            ("capivara-instance-dsm928-bootstrap-probe.service", "stop", 1),
        )
        for unit, verb, expected in checks:
            check = subprocess.run(
                ("/usr/bin/pkcheck", "--action-id", "org.freedesktop.systemd1.manage-units",
                 "--process", f"{pid},{start},{uid}", "--detail", "unit", unit,
                 "--detail", "verb", verb),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env={"PATH": "/usr/bin:/bin", "LANG": "C"}, timeout=5, check=False)
            if check.returncode != expected:
                raise BootstrapBlocked("independent_systemd_admission_policy_not_enforced")

    def _scheduler_gate_covered(self, folder, argv, groups, daemons, *, uid, lock_fd):
        """Only the signed scheduler gate, while its actual cycle lock is retained.

        Do not admit the --once mutator or any arbitrary Worker descendant.
        The caller holds the exclusive scheduler lock across all checkpoints.
        The helper may exist waiting for that lock but cannot enter its cycle.
        """
        worker_group = b"/system.slice/dsm-dashboard-worker.service"
        gate = str(CONTROLLER / "dashboard/workers/maintenance_hold_gate.py").encode()
        if (self.role != "controller" or lock_fd is None or not uid
                or groups != {worker_group}
                or argv not in ([b"python3", b"-B", gate, b"--scheduler-tick"],
                                [b"/usr/bin/python3", b"-B", gate, b"--scheduler-tick"])):
            return False
        lock = self.scope.WORKER_LOCK_DIR / "scheduler_worker.lock"
        info, opened = lock.lstat(), os.fstat(lock_fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid
                or info.st_nlink != 1 or info.st_size != 0
                or stat.S_IMODE(info.st_mode) != 0o600
                or (info.st_dev, info.st_ino) != (opened.st_dev, opened.st_ino)):
            return False
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        parents = [(pid, ticks) for name, pid, ticks in daemons[2]
                   if name == "scheduler_worker"]
        if len(parents) != 1:
            return False
        parent_pid, parent_ticks = parents[0]

        def proc_identity(path):
            raw = (path / "stat").read_text()
            end = raw.rfind(")")
            if end < 0 or not raw.startswith(path.name + " ("):
                raise ValueError("invalid scheduler process stat")
            fields = raw[end + 2:].split()
            if len(fields) < 20 or fields[0] in ("Z", "X", "x"):
                raise ValueError("inactive scheduler process")
            status = dict(line.split(":", 1) for line in
                          (path / "status").read_text().splitlines() if ":" in line)
            cgroup = (path / "cgroup").read_bytes().splitlines()
            cmd = (path / "cmdline").read_bytes()
            return (int(fields[19]), int(fields[1]),
                    tuple(int(x) for x in status["Uid"].split()),
                    {line.split(b":", 2)[-1] for line in cgroup}, cmd)

        try:
            parent = folder.parent / str(parent_pid)
            child_first = proc_identity(folder)
            parent_first = proc_identity(parent)
            scheduler = str(CONTROLLER / "dashboard/workers/scheduler_worker.sh").encode()
            parent_args = parent_first[4].split(b"\0")[:-1]
            if (child_first[0] <= 0 or child_first[1] != parent_pid
                    or child_first[2] != (uid,) * 4
                    or child_first[3] != {worker_group}
                    or child_first[4] != b"\0".join(argv) + b"\0"
                    or parent_first[0] != parent_ticks
                    or parent_first[2] != (uid,) * 4
                    or parent_first[3] != {worker_group}
                    # The signed worker.sh launcher uses bash <script> daemon.
                    # Match that complete command, never the offline --once path.
                    or parent_args not in ([b"/bin/bash", scheduler, b"daemon"],
                                           [b"bash", scheduler, b"daemon"],
                                           [b"/usr/bin/bash", scheduler, b"daemon"])
                    or not os.path.samefile(folder / "exe", "/usr/bin/python3")):
                return False
            # Verify the gate itself, not just the scheduler that invokes it.
            installed = CONTROLLER / "dashboard/workers/maintenance_hold_gate.py"
            expected = self.reference / "dashboard/workers/maintenance_hold_gate.py"
            if self.scope._mutator_bytes(installed)[0] != self.scope._mutator_bytes(expected, owner=0)[0]:
                return False
            return (proc_identity(parent) == parent_first
                    and proc_identity(folder) == child_first)
        except (OSError, ValueError, KeyError):
            return False

    def _check_detached(self, daemons, *, uid=None, scheduler_fd=None):
        pids = ({daemons["pid"]} if self.role == "agent"
                else {pid for _, pid, _ in daemons[2]})
        read_only = (b"/system.slice/capivara-agent-console-reader.service",
                     b"/system.slice/dsm-controller-log-reader.service")
        executable = re.compile(
            rb"(?:^|/)(?:update\.sh|uninstall_agent\.py|capivara-agent-uninstall-finalize\.sh|"
            rb"controller-service-topology\.sh|minecraft_serverpack_finalization_worker\.py)$")
        for folder in Path("/proc").iterdir():
            if not folder.name.isdecimal() or int(folder.name) in pids:
                continue
            try:
                argv = (folder / "cmdline").read_bytes().split(b"\0")[:-1]
                if not argv:
                    continue
                cgroups = (folder / "cgroup").read_bytes().splitlines()
                groups = {line.split(b":", 2)[-1] for line in cgroups}
            except (FileNotFoundError, ProcessLookupError):
                continue
            if any(executable.search(arg) for arg in argv):
                raise BootstrapBlocked("legacy_detached_mutator_active:" + folder.name)
            if any(arg.startswith((b"/opt/dsm/", b"/opt/capivara-agent/"))
                   and arg.endswith((b".py", b".sh")) for arg in argv):
                if groups.isdisjoint(read_only) and not any(
                        re.fullmatch(rb"/system.slice/capivara-instance-[A-Za-z0-9_.-]+\.service",
                                     group) for group in groups):
                    if self._scheduler_gate_covered(
                            folder, argv, groups, daemons, uid=uid, lock_fd=scheduler_fd):
                        continue
                    # A short-lived helper can exit during identity inspection.
                    if not folder.exists():
                        continue
                    raise BootstrapBlocked("legacy_uncovered_process:" + folder.name)

    def _open_standalone_witnesses(self, stack, inventory):
        agents = [agent for agent, role in inventory[0] if role == "agent"]
        if not agents:
            return lambda: {}
        openers = stack.enter_context(self.ssh._pinned_ssh_openers(agents, bootstrap=True))
        channels = {agent: stack.enter_context(openers[agent]()) for agent in agents}

        def checkpoint():
            result = {}
            for agent, (reader, writer) in channels.items():
                deadline = time.monotonic() + 20
                challenge = os.urandom(16).hex()
                self.coordinator._session_write(writer, {"challenge": challenge}, deadline)
                response = self.coordinator._session_read(reader, deadline)
                if (set(response) != {"challenge", "agent_id", "transaction_id",
                                      "proof", "witness_sha256", "expires_at"}
                        or response["challenge"] != challenge or response["agent_id"] != agent
                        or response["proof"] != self.proof
                        or type(response["expires_at"]) is not int
                        or not re.fullmatch(r"[0-9a-f]{32}", str(response["transaction_id"]))
                        or not re.fullmatch(r"[0-9a-f]{64}", str(response["witness_sha256"]))):
                    raise BootstrapBlocked("unverified_standalone_bootstrap_witness:" + agent)
                del response["challenge"]
                result[agent] = response
            return result

        return checkpoint

    def check_ready(self):
        """Observe work while its completion paths are still available."""
        self.coordinator._check_installed_systemd_work()
        if self.role == "controller":
            self._controller_inventory(self._controller())
        elif not self._agent().get("bytecode_units"):
            raise BootstrapBlocked("rc9_bytecode_policy_required_before_prepare")

    @contextmanager
    def update_mutex(self):
        path = self.privileged.UPDATE_ADMISSION_LOCK
        pin = self.scope._evidence_identity(path)
        with self.privileged.exclusive_update_admission(provision=False):
            def checkpoint():
                if self.scope._evidence_identity(path) != pin:
                    raise BootstrapBlocked("updater_admission_inode_changed")
                return pin
            checkpoint()
            yield checkpoint
            checkpoint()

    @contextmanager
    def drained(self, wait):
        """Close admission first via the hold, then acquire the actual legacy locks."""
        uid = self._controller() if self.role == "controller" else None
        locks = [] if uid is None else [
            (self.scope.CONTROLLER_ADMISSION_LOCK, uid), (self.scope.CONTROLLER_LOCK, uid),
            *((self.scope.WORKER_LOCK_DIR / (name + ".lock"), uid)
              for name in self.scope.WORKERS),
        ]
        helper = self.privileged.LOCK_PATH
        child = self.finalization.LOCK_PATH
        paths = [path for path, _ in locks] + [helper, child]
        pins = tuple(self.scope._evidence_identity(path) for path in paths)
        deadline = time.monotonic() + wait
        while True:
            with ExitStack() as stack:
                try:
                    scheduler_fd = None
                    for path, owner in locks:
                        fd = self.scope._open_existing_lock(path, owner_uid=owner)
                        stack.callback(os.close, fd)
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        if path == self.scope.WORKER_LOCK_DIR / "scheduler_worker.lock":
                            scheduler_fd = fd
                    stack.enter_context(self.finalization.exclusive_finalization_lock(
                        path=child, wait_seconds=max(0, deadline - time.monotonic()) if uid is None else 0))
                    stack.enter_context(self.privileged.exclusive_privileged_helper_lock(path=helper))
                except (BlockingIOError, self.privileged.PrivilegedHelperFenceUnavailable,
                        self.finalization.FinalizationFenceUnavailable) as exc:
                    if time.monotonic() >= deadline:
                        raise BootstrapBlocked("legacy_mutator_active_or_lock_unverified") from exc
                else:
                    remote_inventory = None
                    remote_checkpoint = None

                    def checkpoint():
                        nonlocal remote_checkpoint, remote_inventory
                        if tuple(self.scope._evidence_identity(path) for path in paths) != pins:
                            raise BootstrapBlocked("legacy_lock_identity_changed")
                        self.coordinator._check_installed_systemd_work()
                        if os.path.lexists(FINALIZER):
                            raise BootstrapBlocked("legacy_uninstall_finalizer_script_present")
                        if uid is None:
                            daemons = self._agent()
                        else:
                            if self._controller() != uid:
                                raise BootstrapBlocked("controller_service_account_changed")
                            daemons = self._controller_inventory(uid)
                            if remote_checkpoint is None:
                                remote_checkpoint = self._open_standalone_witnesses(stack, daemons)
                                remote_inventory = daemons[0]
                            if remote_inventory != daemons[0]:
                                raise BootstrapBlocked("legacy_standalone_participant_inventory_changed")
                        self._check_policy_loaded(daemons, uid)
                        self._check_detached(daemons, uid=uid, scheduler_fd=scheduler_fd)
                        return {"daemons": daemons, "mutator_locks": pins,
                                "remote": remote_checkpoint() if remote_checkpoint else {},
                                "controller_units": self.controller_unit_evidence if uid is not None else {},
                                "games": self.coordinator._installed_game_snapshot()}

                    yield checkpoint
                    return
            time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
