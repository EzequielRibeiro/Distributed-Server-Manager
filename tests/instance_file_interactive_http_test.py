"""Pilot transport authentication, wake hints and single-executor scheduler."""
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ast
import json
import os
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
for directory in (ROOT, ROOT / "dashboard", ROOT / "database",
                  ROOT / "agents" / "common", ROOT / "agents" / "linux" / "runtime"):
    sys.path.insert(0, str(directory))

from core.agent_identity import secret_digest
from instance_file_interactive_queue_test import Fixture, report
from instance_file_repository import InstanceFileRepository
from instance_file_wake import notify_file_queue
from instance_file_interactive_http import dispatch_file_exchange, dispatch_file_wake, EXCHANGE_PATH, WAKE_PATH
from instance_file_interactive_policy import remote_pilot_agent
from instance_file_interactive_scheduler import FileInteractiveScheduler
import tempfile


class PilotHTTPTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.fixture = Fixture(self.root / "fixture.db")
        with self.fixture.transaction() as db:
            db.executescript("""
                ALTER TABLE agents ADD COLUMN metadata_json TEXT;
                ALTER TABLE agents ADD COLUMN status TEXT DEFAULT 'active';
                CREATE TABLE agent_credentials (
                    id TEXT PRIMARY KEY, agent_id TEXT, controller_id TEXT, secret_hash TEXT,
                    fingerprint TEXT, status TEXT, last_used_at TEXT
                );
                CREATE TABLE agent_runtime_inventory (agent_id TEXT PRIMARY KEY, os_name TEXT);
                INSERT INTO agent_runtime_inventory VALUES ('agent-a','linux'), ('agent-b','windows');
            """)
            db.execute("UPDATE agents SET metadata_json=? WHERE id='agent-a'",
                       (json.dumps({"capivara_host_identity_v1": "fixture-host"}),))
            for agent in ("agent-a", "agent-b"):
                db.execute("INSERT INTO agent_credentials VALUES (?,?,?,?,?,?,?)",
                           (agent+"-credential", agent, "controller", secret_digest(agent+"-secret"),
                            agent+"-fingerprint", "active", None))
        self.env = patch.dict(os.environ, {"DSM_FILE_INTERACTIVE_REMOTE_AGENTS": "agent-a,agent-b",
                                          "DSM928_CONTROLLER_AGENT_HTTP_FLOCK": "0"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.guard = patch("instance_file_interactive_http.observe_hold", return_value={"active": False})
        self.guard.start()
        self.addCleanup(self.guard.stop)
        self.local_policy = patch("instance_file_interactive_http.remote_pilot_agent",
                                  side_effect=lambda agent: remote_pilot_agent(agent, root=self.root))
        self.local_policy.start()
        self.addCleanup(self.local_policy.stop)
        self.addCleanup(self.temp.cleanup)
        self.repo = InstanceFileRepository(self.fixture)

    def headers(self, agent="agent-a"):
        return {"X-Capivara-Agent-Credential": agent+"-credential",
                "X-Capivara-Agent-Secret": agent+"-secret",
                "X-Capivara-Agent-Fingerprint": agent+"-fingerprint"}

    def payload(self, **kwargs):
        return {"version": 1, "host_identity": "fixture-host", **kwargs}

    def exchange(self, payload=None, headers=None):
        return dispatch_file_exchange(self.payload() if payload is None else payload,
                                      headers=self.headers() if headers is None else headers,
                                      backend=self.fixture)

    def test_auth_identity_scope_and_disable(self):
        self.fixture.add("read", "list")
        self.fixture.add("foreign", "list", agent="agent-b")
        for header in ("X-Capivara-Agent-Secret", "X-Capivara-Agent-Fingerprint"):
            bad = self.headers()
            bad[header] = "bad"
            self.assertEqual(self.exchange(headers=bad)[0], 401)
        self.assertEqual(self.exchange(self.payload(host_identity="bad"))[0], 401)
        with patch.dict(os.environ, {"DSM_FILE_INTERACTIVE_REMOTE_AGENTS": ""}):
            self.assertEqual(self.exchange()[0], 404)
        self.assertEqual(self.repo.snapshot("read")["status"], "queued")
        code, value = self.exchange()
        self.assertEqual(code, 200)
        self.assertEqual(value["command"]["command_id"], "read")
        self.assertEqual(self.repo.snapshot("foreign")["status"], "queued")
        code, value = self.exchange({"version": 1}, self.headers("agent-b"))
        self.assertEqual(code, 200)
        self.assertEqual(value["command"]["command_id"], "foreign")

    def test_hold_precedes_auth_or_claim(self):
        self.fixture.add("read", "list")
        with patch("instance_file_interactive_http.observe_hold", return_value={"active": True}):
            self.assertEqual(self.exchange()[0], 423)
            self.assertEqual(dispatch_file_wake(self.payload(), headers=self.headers(), backend=self.fixture)[0], 423)
        self.assertEqual(self.repo.snapshot("read")["status"], "queued")
        with self.fixture.connect() as db:
            self.assertIsNone(db.execute("SELECT last_used_at FROM agent_credentials WHERE id='agent-a-credential'").fetchone()[0])

    def test_hybrid_remote_rejected(self):
        (self.root / "config").mkdir()
        (self.root / "config" / "agent.conf").write_text("DSM_NODE_ROLE=hybrid\nAGENT_ID=agent-a\n")
        self.fixture.add("read", "list")
        self.assertEqual(self.exchange()[0], 404)
        self.assertEqual(self.repo.snapshot("read")["status"], "queued")

    def test_wake_not_claim_and_notification(self):
        with patch("instance_file_interactive_http.WAKE_SECONDS", 2):
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(dispatch_file_wake, self.payload(), headers=self.headers(), backend=self.fixture)
                time.sleep(0.05)
                self.fixture.add("read", "list")
                notify_file_queue("agent-a")
                code, data = pending.result(timeout=3)
        self.assertEqual((code, data), (200, {"version": 1, "ready": True}))
        self.assertEqual(self.repo.snapshot("read")["status"], "queued")
        with self.fixture.connect() as db:
            self.assertIsNone(db.execute("SELECT last_used_at FROM agent_credentials WHERE id='agent-a-credential'").fetchone()[0])

    def test_actual_route_loopback_exchange_and_ack(self):
        self.fixture.add("read", "list")
        path = ROOT / "dashboard" / "server_part11.py"
        tree = ast.parse(path.read_text(), filename=str(path))
        route = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "integrated_post")
        namespace = {
            "urlparse": urlparse, "WAKE_PATH": WAKE_PATH, "EXCHANGE_PATH": EXCHANGE_PATH,
            "CONSOLE_PUSH_PATH": "/api/agent/console/push", "ENROLL_PATH": "/api/agent/enroll",
            "HEARTBEAT_PATH": "/api/agent/heartbeat", "NO_DRAIN_OBSERVE_PATH": "/api/agent/no-drain/observe",
            "UNINSTALL_RESULT_PATH": "/api/agent/uninstall/result",
            "legacy": SimpleNamespace(DATABASE_FILE="fixture", dashboard_repository=lambda _: SimpleNamespace(backend=self.fixture)),
            "dispatch_file_wake": dispatch_file_wake, "dispatch_file_exchange": dispatch_file_exchange,
            "_previous_post": lambda handler: handler.send_error(404),
        }
        exec(compile(ast.Module(body=[route], type_ignores=[]), str(path), "exec"), namespace)

        class Handler(BaseHTTPRequestHandler):
            do_POST = namespace["integrated_post"]
            def log_message(self, *args):
                pass
            def read_json_body(self):
                return json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            def send_json(self, status, value):
                data = json.dumps(value).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{server.server_port}"
                def post(path, payload, headers=None):
                    req = Request(base + path, data=json.dumps(payload).encode(),
                                  headers=headers or self.headers(), method="POST")
                    with urlopen(req, timeout=3) as response:
                        return json.load(response)
                self.assertTrue(post(WAKE_PATH, self.payload())["ready"])
                command = post(EXCHANGE_PATH, self.payload())["command"]
                self.assertEqual(command["command_id"], "read")
                ack = post(EXCHANGE_PATH, self.payload(report=report("read"), accept_command=False))["ack"]
                self.assertEqual(ack, {"command_id": "read", "status": "completed"})
                with self.assertRaises(HTTPError) as err:
                    post(EXCHANGE_PATH, self.payload(), {"X-Capivara-Agent-Credential": "wrong"})
                self.assertEqual(err.exception.code, 401)
            finally:
                server.shutdown()
                thread.join(timeout=3)


class SchedulerTest(unittest.TestCase):
    def test_wake_thread_never_executes_and_offer_is_required(self):
        calls = []
        main = threading.get_ident()
        config = {"interactive_file_exchange": True, "controller_url": "https://fixture.invalid",
                  "agent_id": "agent-a", "credential_id": "fixture", "credential_secret": "fixture",
                  "fingerprint": "fixture"}
        def post(cfg, operation, payload, **kwargs):
            calls.append((operation, threading.get_ident()))
            if operation == "wake":
                return {"version": 1, "ready": True}
            if "report" in payload:
                return {"version": 1, "command": None, "ack": {"command_id": "read", "status": "completed"}}
            return {"version": 1, "ack": None, "command": {"action": "list", "command_id": "read", "instance_id": "agent-a-instance"}}
        scheduler = FileInteractiveScheduler(post=post)
        scheduler.configure(config, None)
        self.assertIsNone(scheduler._thread)
        scheduler.configure(config, 1)
        try:
            scheduler.wait(1)
            self.assertTrue(scheduler._work.is_set())
            def handle(cfg, command):
                self.assertEqual(threading.get_ident(), main)
                return report("read")
            status = scheduler.process_ready(config=config, handle_command=handle, read_result=lambda: None,
                                             clear_result=lambda cid: self.assertEqual(cid, "read"))
            self.assertEqual(status, "completed")
            self.assertTrue(all(tid != main for op, tid in calls if op == "wake"))
            self.assertTrue(all(tid == main for op, tid in calls if op == "exchange"))
        finally:
            scheduler.configure(None, None)


if __name__ == "__main__":
    unittest.main()
