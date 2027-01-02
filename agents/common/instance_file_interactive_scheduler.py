"""Wake-driven pilot: the background thread observes readiness only.

All claim, execution and acknowledgement stay on the existing Agent main
loop under the same admission as heartbeat. No concurrent file executor.
"""
from __future__ import annotations

import json
import time
from threading import Event, Lock, Thread
from urllib.parse import urlsplit
from urllib.request import (HTTPRedirectHandler, Request, build_opener)

from instance_file_interactive_client import exchange_once

MAX_BYTES = 16 * 1024 * 1024


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def post_file(config, operation, payload, *, host_identity=None):
    if operation not in {"wake", "exchange"}:
        raise ValueError("invalid file operation")
    base = str(config["controller_url"]).rstrip("/")
    parsed = urlsplit(base)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("interactive file transport requires HTTPS Controller URL")
    body = dict(payload)
    if host_identity is not None:
        body["host_identity"] = host_identity
    data = json.dumps(body, separators=(",", ":")).encode("utf-8")
    if len(data) > MAX_BYTES:
        raise ValueError("interactive file request too large")
    request = Request(base + "/api/agent/files/v1/" + operation, data=data, method="POST",
                      headers={"Content-Type": "application/json", "Accept": "application/json",
                               "X-Capivara-Agent-Credential": str(config["credential_id"]),
                               "X-Capivara-Agent-Secret": str(config["credential_secret"]),
                               "X-Capivara-Agent-Fingerprint": str(config["fingerprint"])})
    with build_opener(_NoRedirect()).open(request, timeout=12 if operation == "wake" else 3) as response:
        raw = response.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("interactive file response too large")
    return json.loads(raw)


class FileInteractiveScheduler:
    def __init__(self, *, post=post_file):
        self._post = post
        self._lock = Lock()
        self._config = None
        self._host = None
        self._work = Event()
        self._changed = Event()
        self._thread = None
        self._retry_after = 0.0

    def configure(self, config, offer, *, host_identity=None):
        enabled = (isinstance(config, dict) and config.get("interactive_file_exchange") is True
                   and type(offer) is int and offer == 1)
        with self._lock:
            candidate = dict(config) if enabled else None
            # Keep an in-flight wake valid when an unchanged heartbeat repeats.
            if self._config != candidate or self._host != (host_identity if enabled else None):
                self._config = candidate
                self._host = host_identity if enabled else None
                self._work.clear()
            if not enabled:
                self._work.clear()
            elif self._thread is None:
                self._thread = Thread(target=self._observe, name="interactive-file-wake", daemon=True)
                self._thread.start()
        self._changed.set()

    def _snapshot(self):
        with self._lock:
            return self._config, self._host

    def _observe(self):
        while True:
            config, host = self._snapshot()
            if config is None or self._work.is_set() or time.monotonic() < self._retry_after:
                self._changed.wait(0.5)
                self._changed.clear()
                continue
            try:
                result = self._post(config, "wake", {"version": 1}, host_identity=host)
                if (not isinstance(result, dict) or type(result.get("version")) is not int
                        or result["version"] != 1 or type(result.get("ready")) is not bool):
                    raise ValueError("invalid wake response")
                with self._lock:
                    if self._config is config and result["ready"]:
                        self._work.set()
            except Exception:
                # No credentials, response content or file names in logs.
                # Avoid a busy retry against a disabled/old Controller.
                self._changed.wait(2)
                self._changed.clear()

    def process_ready(self, *, config, handle_command, read_result, clear_result):
        """Main-loop only. The wake worker cannot execute a file operation."""
        current, host = self._snapshot()
        if current is None or not self._work.is_set():
            return None
        try:
            if (config.get("interactive_file_exchange") is not True
                    or any(config.get(key) != current.get(key) for key in
                           ("controller_url", "agent_id", "credential_id", "credential_secret", "fingerprint"))):
                self.configure(None, None)
                return None
            status = exchange_once(config=config,
                post=lambda body: self._post(current, "exchange", body, host_identity=host),
                handle_command=handle_command, read_result=read_result, clear_result=clear_result)
            if status == "noninteractive_result_pending":
                self._retry_after = time.monotonic() + 2
            return status
        except Exception:
            self._retry_after = time.monotonic() + 2
            raise
        finally:
            self._work.clear()
            self._changed.set()

    def wait(self, timeout):
        self._work.wait(timeout)
