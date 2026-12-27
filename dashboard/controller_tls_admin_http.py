"""Authenticated Controller TLS administration via a fixed privileged request queue."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import uuid
from urllib.parse import urlparse

PATH = "/api/admin/security/controller-tls"
BASE = Path("/var/lib/capivara-controller-tls-admin")
MAX_REQUEST = 4096
PROFILE = re.compile(r"[a-z][a-z0-9-]{0,31}")
EMAIL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+%=-]*@[A-Za-z0-9][A-Za-z0-9.-]*\.[A-Za-z]{2,}")
ACTIONS = {"status", "configure", "test-alert", "enroll", "activate", "disable"}


def allowed(user):
    return isinstance(user, dict) and str(user.get("role", "")).lower() in {"admin", "controller"}


def validate_request(value):
    if not isinstance(value, dict) or value.get("action") not in ACTIONS:
        raise ValueError("invalid_action")
    action = value["action"]
    keys = {"action"}
    if action == "configure":
        keys |= {"profile", "alert_to"}
        profile, email = value.get("profile"), value.get("alert_to")
        if not isinstance(profile, str) or not PROFILE.fullmatch(profile):
            raise ValueError("invalid_profile")
        if not isinstance(email, str) or len(email) > 254 or not EMAIL.fullmatch(email):
            raise ValueError("invalid_alert_recipient")
    elif action in {"enroll", "activate"}:
        keys.add("delivery_confirmed")
        if value.get("delivery_confirmed") is not True:
            raise ValueError("delivery_confirmation_required")
    if set(value) != keys:
        raise ValueError("unexpected_request_fields")
    return dict(value)


def read_status(base=BASE):
    path = base / "status.json"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022 or info.st_size > 65536:
                raise OSError("untrusted status")
            data = json.load(stream)
        if not isinstance(data, dict) or data.get("schema_version") != 1:
            raise ValueError("invalid status")
        return {"available": True, **data}
    except (OSError, ValueError, TypeError):
        return {"available": False, "profiles": [], "state": "awaiting_status"}


def submit(value, base=BASE):
    request = validate_request(value)
    directory = base / "requests"
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o1730:
        raise OSError("TLS administration queue unavailable")
    lock = os.open(directory / ".submit.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock, "rb") as guard:
        s = os.fstat(guard.fileno())
        if not stat.S_ISREG(s.st_mode) or s.st_uid != os.geteuid() or s.st_nlink != 1 or stat.S_IMODE(s.st_mode) != 0o600:
            raise OSError("invalid request lock")
        fcntl.flock(guard, fcntl.LOCK_EX)
        target = directory / "request.json"
        if os.path.lexists(target):
            raise FileExistsError("another TLS request is pending")
        request["request_id"] = str(uuid.uuid4())
        fd, name = tempfile.mkstemp(prefix=".request-", dir=directory)
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(request, stream, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.rename(name, target)
        finally:
            Path(name).unlink(missing_ok=True)
    return {"request_id": request["request_id"], "status": "queued"}


def install_controller_tls_admin_http(legacy, authenticate):
    previous_get, previous_post = legacy.DashboardHandler.do_GET, legacy.DashboardHandler.do_POST

    def do_get(self):
        if urlparse(self.path).path != PATH:
            return previous_get(self)
        user = authenticate(self.headers)
        if user is None:
            return self.unauthorized()
        if not allowed(user):
            return self.forbidden()
        self.send_json(200, read_status())

    def do_post(self):
        if urlparse(self.path).path != PATH:
            return previous_post(self)
        user = authenticate(self.headers)
        if user is None:
            return self.unauthorized()
        if not allowed(user):
            return self.forbidden()
        origin = self.headers.get("Origin")
        if (self.headers.get("X-Capivara-Auth-Area") != "controller"
                or (origin and (urlparse(origin).scheme not in {"http", "https"}
                                or urlparse(origin).netloc != self.headers.get("Host")))
                or self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json"):
            return self.forbidden()
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_REQUEST:
                raise ValueError("invalid_request_size")
            payload = submit(self.read_json_body())
            self.send_json(202, payload)
        except FileExistsError:
            self.send_json(409, {"error": "request_pending"})
        except ValueError:
            self.send_json(400, {"error": "invalid_tls_request"})
        except OSError:
            self.send_json(503, {"error": "tls_admin_unavailable"})

    legacy.DashboardHandler.do_GET, legacy.DashboardHandler.do_POST = do_get, do_post
