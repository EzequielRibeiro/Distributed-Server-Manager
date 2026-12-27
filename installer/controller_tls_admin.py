"""Root broker for fixed Controller TLS setup actions; never accepts paths or commands."""
from __future__ import annotations

import json
import hashlib
import importlib.util
import os
from pathlib import Path
import pwd
import grp
import re
import stat
import subprocess
import sys
import tempfile
import uuid
from contextlib import ExitStack
from datetime import datetime, timezone

BASE = Path("/var/lib/capivara-controller-tls-admin")
CONFIG = Path("/etc/capivara/controller-tls.json")
PROFILES = Path("/etc/capivara/controller-tls-profiles.json")
ENGINE = Path("/etc/capivara/controller-tls-lifecycle.py")
TIMER = "dsm-controller-tls.timer"
SERVICE = "dsm-controller-tls.service"
SYSTEMCTL = "/usr/bin/systemctl"
PROFILE = re.compile(r"[a-z][a-z0-9-]{0,31}")
EMAIL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+%=-]*@[A-Za-z0-9][A-Za-z0-9.-]*\.[A-Za-z]{2,}")
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C", "HOME": "/root"}


class Blocked(Exception):
    pass


def run(args, *, timeout=30):
    return subprocess.run(args, text=True, capture_output=True, timeout=timeout, env=ENV, check=False)


def system_property(unit, name, *, allow_empty=False):
    result = run([SYSTEMCTL, "show", unit, "--property", name, "--value"])
    if result.returncode or (not allow_empty and not result.stdout.strip()):
        raise Blocked("systemd_state_unavailable")
    return result.stdout.strip()


def trusted_json(path, *, optional=False):
    try:
        for parent in reversed(path.parents):
            s = parent.lstat()
            if not stat.S_ISDIR(s.st_mode) or s.st_uid != 0 or s.st_mode & 0o022:
                raise Blocked("untrusted_configuration_parent")
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            s = os.fstat(stream.fileno())
            if not stat.S_ISREG(s.st_mode) or s.st_uid != 0 or s.st_mode & 0o077 or s.st_nlink != 1 or s.st_size > 65536:
                raise Blocked("untrusted_configuration_file")
            data = json.load(stream)
        if not isinstance(data, dict):
            raise Blocked("invalid_configuration")
        return data
    except FileNotFoundError:
        if optional:
            return {}
        raise Blocked("configuration_required") from None


def atomic_json(path, data, *, gid=0, mode=0o600):
    fd, name = tempfile.mkstemp(prefix=".tls-admin-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            os.fchown(stream.fileno(), 0, gid)
            os.fchmod(stream.fileno(), mode)
            json.dump(data, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


def validate_request(value):
    if not isinstance(value, dict):
        raise Blocked("invalid_request")
    action = value.get("action")
    if action not in {"status", "configure", "test-alert", "enroll", "activate", "disable"}:
        raise Blocked("invalid_action")
    try:
        request_id = str(uuid.UUID(value["request_id"]))
        if value["request_id"] != request_id:
            raise ValueError()
    except (KeyError, ValueError, TypeError, AttributeError):
        raise Blocked("invalid_request_id") from None
    keys = {"action", "request_id"}
    if action == "configure":
        keys |= {"profile", "alert_to"}
        profile, email = value.get("profile"), value.get("alert_to")
        if not isinstance(profile, str) or not PROFILE.fullmatch(profile):
            raise Blocked("invalid_profile")
        if not isinstance(email, str) or len(email) > 254 or not EMAIL.fullmatch(email):
            raise Blocked("invalid_alert_recipient")
    elif action in {"enroll", "activate"}:
        keys.add("delivery_confirmed")
        if value.get("delivery_confirmed") is not True:
            raise Blocked("delivery_confirmation_required")
    if set(value) != keys:
        raise Blocked("unexpected_request_fields")
    return value


def profiles():
    data = trusted_json(PROFILES, optional=True)
    result = {}
    for ident, entry in data.items():
        if (not PROFILE.fullmatch(ident) or not isinstance(entry, dict)
                or set(entry) != {"label", "method", "config"} or entry["method"] not in {"dns-01", "http-01", "external"}
                or not isinstance(entry["label"], str) or not 0 < len(entry["label"]) <= 80):
            raise Blocked("invalid_root_profile")
        cfg = entry["config"]
        common = {"hostname", "address", "port", "service_user", "service_group"}
        source = {"source_cert", "source_key"} if entry["method"] == "external" else {"certbot_lineage"}
        if not isinstance(cfg, dict) or not common | source <= set(cfg) or set(cfg) - (common | source | {"ca_file"}):
            raise Blocked("invalid_root_profile")
        result[ident] = entry
    return result


def digest(config):
    return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()


def engine():
    info = ENGINE.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022 or info.st_nlink != 1:
        raise Blocked("untrusted_lifecycle_engine")
    spec = importlib.util.spec_from_file_location("controller_tls_lifecycle", ENGINE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def lifecycle(*args):
    result = run(["/usr/bin/python3", "-I", "-S", "-B", str(ENGINE), *args], timeout=540)
    if result.returncode:
        raise Blocked("lifecycle_failed_review_private_journal")


def timer_state():
    return system_property(TIMER, "ActiveState")


def require_idle():
    if timer_state() != "inactive" or system_property(SERVICE, "ActiveState") not in {"inactive", "failed"}:
        raise Blocked("disable_timer_and_wait_for_rotation")


def perform(request, profile_list, state, *, uid, group):
    action = request["action"]
    cfg = trusted_json(CONFIG, optional=True)
    if action == "status":
        return state
    if action == "configure":
        profile = profile_list.get(request["profile"])
        if profile is None:
            raise Blocked("root_profile_not_registered")
        candidate = dict(profile["config"], alert_to=request["alert_to"], admin_profile=request["profile"])
        if pwd.getpwnam(candidate["service_user"]).pw_uid != uid or grp.getgrnam(candidate["service_group"]).gr_gid != group:
            raise Blocked("profile_service_identity_mismatch")
        # Only the operator-provisioned root profile supplies source paths, the
        # renewal lineage and the Controller identity. No web input can choose them.
        motor = engine()
        motor.Lifecycle(candidate)
        with ExitStack() as locks:
            motor.retain_update_admission(locks)
            require_idle()
            if cfg:
                atomic_json(BASE/"private/previous-config.json", cfg)
            atomic_json(CONFIG, candidate)
        return {}
    if action == "disable":
        motor = engine()
        with ExitStack() as locks:
            motor.retain_update_admission(locks)
            if run([SYSTEMCTL, "disable", "--now", TIMER]).returncode:
                raise Blocked("timer_disable_failed")
        return state
    if not cfg:
        raise Blocked("configure_profile_first")
    current = digest(cfg)
    if action == "test-alert":
        require_idle()
        lifecycle("--verify-active")
        lifecycle("--test-alert")
        return {"alert_digest": current}
    if action == "enroll":
        require_idle()
        if state.get("alert_digest") != current:
            raise Blocked("test_alert_for_current_configuration_first")
        motor = engine()
        if os.path.lexists(motor.LEGACY_HOOK):
            # The old global hook must not race enrollment or be discarded.
            if (system_property("certbot.timer", "ActiveState") != "inactive"
                    or system_property("certbot.service", "ActiveState") not in {"inactive", "failed"}):
                raise Blocked("coordinate_legacy_certbot_schedule_before_enrollment")
            hook = motor.trusted(motor.LEGACY_HOOK)
            backup = BASE/"private/legacy-hook-backup.json"
            if not backup.exists():
                atomic_json(backup, {"content_hex": hook.read_bytes().hex()})
        lifecycle("--enroll")
        return {"alert_digest": current, "enrolled_digest": current}
    if action == "activate":
        if state.get("enrolled_digest") != current:
            raise Blocked("enrollment_required_for_current_configuration")
        motor = engine()
        with ExitStack() as locks:
            motor.retain_update_admission(locks)
            require_idle()
            motor.Lifecycle(cfg).require_enrollment()
            lifecycle("--verify-active")
            if run([SYSTEMCTL, "enable", "--now", TIMER]).returncode:
                raise Blocked("timer_activation_failed")
        return state
    raise Blocked("invalid_action")


def status(profile_list, state, receipt):
    cfg = trusted_json(CONFIG, optional=True)
    current = digest(cfg) if cfg else None
    cert = Path("/etc/capivara/tls/active/server.crt")
    if not cert.exists():
        cert = Path("/etc/capivara/tls/server.crt")
    result = run(["/usr/bin/openssl", "x509", "-in", str(cert), "-noout", "-enddate"])
    expiry = result.stdout.strip().removeprefix("notAfter=") if result.returncode == 0 else None
    return {
        "schema_version": 1, "updated_at": datetime.now(timezone.utc).isoformat(),
        "profiles": [{"id": key, "label": value["label"], "method": value["method"]} for key, value in sorted(profile_list.items())],
        "hostname": cfg.get("hostname"), "profile": cfg.get("admin_profile"),
        "alert_configured": bool(cfg.get("alert_to")), "expires_at": expiry,
        "timer": timer_state(), "alert_tested": bool(current and state.get("alert_digest") == current),
        "enrolled": bool(current and state.get("enrolled_digest") == current), "receipt": receipt,
    }


def main():
    if os.geteuid() != 0:
        return 1
    user = system_property("dsm-dashboard.service", "User")
    group_name = system_property("dsm-dashboard.service", "Group", allow_empty=True)
    account = pwd.getpwnam(user)
    uid, gid = account.pw_uid, grp.getgrnam(group_name).gr_gid if group_name else account.pw_gid
    if not uid or not gid:
        raise Blocked("unprivileged_dashboard_required")
    for path, mode, group in ((BASE, 0o755, 0), (BASE/"requests", 0o1730, gid), (BASE/"private", 0o700, 0)):
        s = path.lstat()
        if not stat.S_ISDIR(s.st_mode) or s.st_uid != 0 or s.st_gid != group or stat.S_IMODE(s.st_mode) != mode:
            raise Blocked("untrusted_queue")
    pending, processing = BASE/"requests/request.json", BASE/"private/processing.json"
    state_file = BASE/"private/state.json"
    if os.path.lexists(processing):
        raise Blocked("interrupted_request_requires_operator_review")
    if not os.path.lexists(pending):
        return 0
    os.rename(pending, processing)
    receipt = {"status": "failed", "code": "invalid_request"}
    state, profile_list = {}, {}
    try:
        fd = os.open(processing, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            s = os.fstat(stream.fileno())
            if not stat.S_ISREG(s.st_mode) or s.st_uid != uid or stat.S_IMODE(s.st_mode) != 0o600 or s.st_nlink != 1 or s.st_size > 4096:
                raise Blocked("invalid_request_file")
            request = validate_request(json.load(stream))
        receipt = {"request_id": request["request_id"], "action": request["action"], "status": "failed"}
        profile_list = profiles()
        state = trusted_json(state_file, optional=True)
        state = perform(request, profile_list, state, uid=uid, group=gid)
        atomic_json(state_file, state)
        receipt["status"] = "completed"
    except Blocked as exc:
        receipt["code"] = str(exc)
    except Exception:
        receipt["code"] = "administration_failed_review_private_journal"
    finally:
        # Never publish config contents, credential paths, private keys or child stdout.
        try:
            view = status(profile_list, state, receipt)
        except (Blocked, OSError, ValueError, KeyError, subprocess.SubprocessError):
            view = {"schema_version": 1, "profiles": [], "receipt": receipt, "state": "status_unavailable"}
        atomic_json(BASE/"status.json", view, gid=gid, mode=0o640)
        if processing.is_dir() and not processing.is_symlink():
            raise Blocked("unexpected_request_directory_preserved")
        processing.unlink()
    return 0


if __name__ == "__main__":
    sys.exit(main())
