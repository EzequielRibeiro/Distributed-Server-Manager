#!/usr/bin/env python3
"""Phase 11-13 HTTP integration for remote Linux Agents."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse

import server_part10 as integration
from agent_console_push import CONSOLE_PUSH_PATH, serve_agent_console_stream
from instance_file_interactive_http import (WAKE_PATH, EXCHANGE_PATH,
    dispatch_file_wake, dispatch_file_exchange)
from agent_remote_http import (
    ENROLL_PATH,
    HEARTBEAT_PATH,
    NO_DRAIN_OBSERVE_PATH,
    UNINSTALL_RESULT_PATH,
    dispatch_enroll,
    dispatch_heartbeat,
    dispatch_fence_observation,
    dispatch_uninstall_result,
)

legacy = integration.legacy
_previous_post = legacy.DashboardHandler.do_POST
_previous_get = legacy.DashboardHandler.do_GET
ROOT_DIR = Path(__file__).resolve().parents[1]
AGENT_INSTALL_PATH = "/agent/install.sh"
AGENT_INSTALL_FILE = ROOT_DIR / "agents" / "linux" / "installer" / "bootstrap-release.sh"


def integrated_get(self):
    path = urlparse(self.path).path
    if path != AGENT_INSTALL_PATH:
        return _previous_get(self)
    try:
        body = AGENT_INSTALL_FILE.read_bytes()
    except OSError:
        self.send_error(404)
        return
    self.send_response(200)
    self.send_header("Content-Type", "text/x-shellscript; charset=utf-8")
    self.send_header("Content-Length", str(len(body)))
    self.send_header("Cache-Control", "no-store")
    self.end_headers()
    self.wfile.write(body)


def integrated_post(self):
    path = urlparse(self.path).path
    if path == CONSOLE_PUSH_PATH:
        backend = legacy.dashboard_repository(legacy.DATABASE_FILE).backend
        serve_agent_console_stream(self, headers=self.headers, backend=backend)
        return
    if path not in {
        ENROLL_PATH,
        HEARTBEAT_PATH,
        NO_DRAIN_OBSERVE_PATH,
        UNINSTALL_RESULT_PATH,
        WAKE_PATH, EXCHANGE_PATH,
    }:
        return _previous_post(self)

    if path in {WAKE_PATH, EXCHANGE_PATH}:
        try:
            limit = 4096 if path == WAKE_PATH else 16 * 1024 * 1024
            length = int(self.headers.get("Content-Length", "0"))
            if self.headers.get("Transfer-Encoding") or not 0 < length <= limit:
                raise ValueError("invalid file exchange body length")
        except (ValueError, TypeError):
            self.close_connection = True
            self.send_json(413, {"error": "invalid_interactive_file_body"})
            return
    try:
        payload = self.read_json_body()
    except ValueError:
        self.send_json(400, {"error": "invalid_request", "message": "Requisição inválida."})
        return

    backend = legacy.dashboard_repository(legacy.DATABASE_FILE).backend
    if path == ENROLL_PATH:
        status, body = dispatch_enroll(
            payload,
            backend=backend,
        )
    elif path == HEARTBEAT_PATH:
        status, body = dispatch_heartbeat(
            payload,
            headers=self.headers,
            backend=backend,
        )
    elif path in {WAKE_PATH, EXCHANGE_PATH}:
        dispatcher = dispatch_file_wake if path == WAKE_PATH else dispatch_file_exchange
        status, body = dispatcher(payload, headers=self.headers, backend=backend)
    elif path == NO_DRAIN_OBSERVE_PATH:
        status, body = dispatch_fence_observation(
            payload,
            headers=self.headers,
            backend=backend,
        )
    else:
        status, body = dispatch_uninstall_result(
            payload,
            headers=self.headers,
            backend=backend,
        )
    self.send_json(status, body)


legacy.DashboardHandler.do_GET = integrated_get
legacy.DashboardHandler.do_POST = integrated_post


def run():
    legacy.run()


if __name__ == "__main__":
    run()
