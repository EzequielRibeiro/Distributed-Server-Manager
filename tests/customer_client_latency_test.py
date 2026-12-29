"""Security and compatibility checks for the opt-in Agent probe."""
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
for directory in (ROOT, ROOT / "dashboard", ROOT / "database"):
    sys.path.insert(0, str(directory))

from agents.common.client_latency_contract import PROBE_HEADER, PROBE_PATH, public_https_origin
from agents.common.client_latency_probe import _Budget, create_probe, start_probe

AGENT = "agent-a"
HOST = "probe-a.example.net"
URL = "https://" + HOST + PROBE_PATH
PANEL = "https://panel.example.net"
ENVIRONMENT = "CAPIVARA_CLIENT_LATENCY_PROBES"


class ProbeContractTest(unittest.TestCase):
    def test_only_canonical_public_https_probe_urls(self):
        self.assertEqual(public_https_origin(URL, path=PROBE_PATH), "https://" + HOST)
        invalid = [
            URL.replace("https", "http"), URL.replace(HOST, "localhost"),
            URL.replace(HOST, "192.168.1.1"), URL.replace(HOST, "[::1]"),
            URL.replace(HOST, "127.0.0.0x1"), URL.replace(HOST, "admin.internal"),
            URL.replace(HOST, "user:pass@" + HOST), URL.replace(HOST, HOST + ":0"),
            URL.replace(HOST, HOST + ":99999"), URL.replace(HOST, HOST + ";"),
            URL.replace(PROBE_PATH, "/api/agent"), URL + "?internal=1", URL + "#secret",
            URL + "\r\nInjected: true", " " + URL, None,
        ]
        for value in invalid:
            with self.subTest(value=value):
                self.assertIsNone(public_https_origin(value, path=PROBE_PATH))
        self.assertIsNone(start_probe(None))
        with self.assertRaises(ValueError):
            create_probe({"public_url": URL, "panel_origins": ["*"]})
        with self.assertRaises(ValueError):
            create_probe({"public_url": URL, "panel_origins": [PANEL], "bind": "127.0.0.1", "port": 8443})

    def test_bounded_per_ip_and_global_token_buckets(self):
        now = [0]
        budget = _Budget(clock=lambda: now[0])
        for _ in range(16):
            self.assertTrue(budget.allow("192.0.2.1"))
        self.assertFalse(budget.allow("192.0.2.1"))
        for octet in range(2, 50):
            self.assertTrue(budget.allow(f"192.0.2.{octet}"))
        self.assertFalse(budget.allow("192.0.2.100"))
        now[0] += 0.5
        self.assertTrue(budget.allow("192.0.2.1"))

    def test_configuration_heartbeat_and_legacy_discovery(self):
        from backend import DatabaseConfig
        from backend_factory import create_backend
        from customer_latency_probe import METADATA_KEY, approved_probe, discover_probe, record_probe

        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {ENVIRONMENT: json.dumps({AGENT: URL})}):
            database = Path(temp) / "probe.db"
            backend = create_backend(DatabaseConfig(driver="sqlite", database=str(database)))
            with sqlite3.connect(database) as conn:
                conn.execute("CREATE TABLE agents (id TEXT, status TEXT, metadata_json TEXT)")
                conn.execute("INSERT INTO agents VALUES (?, 'active', '{}')", (AGENT,))
            self.assertIsNone(discover_probe(backend, AGENT))

            metadata = {"instance_telemetry": [{"latency_ms": 4}]}
            record_probe(AGENT, metadata, URL.replace("probe-a", "probe-b"))
            self.assertNotIn(METADATA_KEY, metadata)
            record_probe(AGENT, metadata, URL)
            self.assertIsNone(approved_probe(AGENT, metadata, now=time.time() + 121))
            self.assertIsNone(approved_probe("another-agent", metadata))
            with sqlite3.connect(database) as conn:
                conn.execute("UPDATE agents SET metadata_json=?", (json.dumps(metadata),))
            self.assertEqual(discover_probe(backend, AGENT), URL)
            with sqlite3.connect(database) as conn:
                conn.execute("UPDATE agents SET status='revoked'")
            self.assertIsNone(discover_probe(backend, AGENT))
            record_probe(AGENT, metadata, None)
            self.assertEqual(metadata, {"instance_telemetry": [{"latency_ms": 4}]})

    def test_workspace_checks_instance_access_before_destination(self):
        from customer_instance_workspace_service import CustomerInstanceWorkspaceService

        service = object.__new__(CustomerInstanceWorkspaceService)
        service.repo = Mock()
        service.repo.effective_permissions_for.return_value = set()
        with self.assertRaises(PermissionError):
            service.overview({"role": "customer", "username": "other-tenant"}, "i-a")
        service.repo.instance_context.assert_not_called()

    @unittest.skipIf(os.name == "nt", "Hybrid worker uses Linux flock")
    def test_hybrid_only_advertises_its_bound_local_listener(self):
        from customer_latency_probe import METADATA_KEY
        from dashboard.workers import hybrid_agent_worker as worker

        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {ENVIRONMENT: json.dumps({AGENT: URL})}):
            root = Path(temp)
            config = root / "config" / "agent.conf"
            config.parent.mkdir()
            config.write_text(f"DSM_NODE_ROLE=hybrid\nAGENT_ID={AGENT}\n")
            state = root / "runtime" / "hybrid-agent-state" / "agent.json"
            state.parent.mkdir(parents=True)
            settings = {"public_url": URL}
            state.write_text(json.dumps({"agent_id": AGENT, "client_latency_probe": settings}))
            server = Mock(url=URL)
            with patch.object(worker, "start_probe", return_value=server) as start:
                self.assertEqual(worker._start_hybrid_latency_probe(root), (AGENT, server))
                start.assert_called_once_with(settings)
                state.write_text(json.dumps({"agent_id": "another-agent", "client_latency_probe": settings}))
                self.assertIsNone(worker._start_hybrid_latency_probe(root))
                start.assert_called_once()
            with patch.object(worker, "_latency_probe", (AGENT, server)), \
                 patch("agent_heartbeat_api._store_agent_metadata") as store:
                worker._publish_hybrid_agent_logs(object(), root, AGENT)
                self.assertEqual(store.call_args.args[1][METADATA_KEY], URL)
                worker._publish_hybrid_agent_logs(object(), root, "another-agent")
                store.assert_called_once()

    def test_csp_scope_and_no_tenant_hostnames_in_headers(self):
        from tls_runtime import install_transport_security_headers

        class Handler:
            def __init__(self, path):
                self.path = path
                # HTTP sends duplicate headers separately, not as a dict.
                self.headers = []

            def send_header(self, name, value):
                self.headers.append((name.lower(), value))

            def end_headers(self):
                pass

        legacy = type("Legacy", (), {"DashboardHandler": Handler})
        install_transport_security_headers(legacy, scheme="https")
        for configured in (True, False):
            with patch.dict(os.environ, {ENVIRONMENT: json.dumps({AGENT: URL} if configured else {})}):
                for path, customer_page in (("/customer.html", True), ("/customer-instance.html?instance=i", True),
                                            ("/controller-instance.html", False), ("/api/customer/session", False)):
                    with self.subTest(path=path, configured=configured):
                        enabled = configured and customer_page
                        handler = Handler(path)
                        # Legacy DashboardHandler.send_file/send_json emits this
                        # before the transport wrapper adds its complete policy.
                        handler.send_header("Content-Security-Policy", "default-src 'self'")
                        handler.end_headers()
                        policies = [value for header, value in handler.headers if header == "content-security-policy"]
                        self.assertEqual(len(policies), 1 if enabled else 2)
                        self.assertEqual(PROBE_PATH in policies[-1], enabled)
                        self.assertNotIn(HOST, "\n".join(policies))
                        self.assertIn("script-src 'self'", policies[-1])
                        self.assertIn("frame-ancestors 'none'", policies[-1])
                        if enabled:
                            self.assertIn(f"connect-src 'self' https://*:*{PROBE_PATH};", policies[0])
                        else:
                            self.assertIn("default-src 'self'", policies)

        # Do not swallow independent, explicit route-specific restrictions.
        with patch.dict(os.environ, {ENVIRONMENT: json.dumps({AGENT: URL})}):
            handler = Handler("/customer-instance.html")
            handler.send_header("Content-Security-Policy", "connect-src 'none'")
            handler.end_headers()
            self.assertIn(("content-security-policy", "connect-src 'none'"), handler.headers)


@unittest.skipUnless(shutil.which("openssl"), "openssl required for isolated TLS fixture")
class ProbeHttpsIntegrationTest(unittest.TestCase):
    def test_tls_and_minimal_http_surface(self):
        with tempfile.TemporaryDirectory() as temp:
            cert, key = str(Path(temp) / "cert.pem"), str(Path(temp) / "key.pem")
            subprocess.run([
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                "-subj", "/CN=" + HOST, "-addext", "subjectAltName=DNS:" + HOST,
                "-keyout", key, "-out", cert,
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            with socket.socket() as reserve:
                reserve.bind(("127.0.0.1", 0))
                port = reserve.getsockname()[1]
            authority = f"{HOST}:{port}"
            server = start_probe({
                "bind": "127.0.0.1", "port": port, "public_url": f"https://{authority}{PROBE_PATH}",
                "panel_origins": [PANEL], "cert_file": cert, "key_file": key,
            })
            self.assertIsNotNone(server)
            try:
                client = ssl.create_default_context(cafile=cert)

                def request(path=PROBE_PATH, method="GET", context=client, **headers):
                    conn = http.client.HTTPSConnection(HOST, port, context=context, timeout=4)
                    conn._create_connection = lambda _address, *args: socket.create_connection(("127.0.0.1", port), *args)
                    try:
                        conn.request(method, path, headers={"Host": authority, **headers})
                        version = conn.sock.version()
                        result = conn.getresponse()
                        return result.status, dict(result.getheaders()), result.read(), version
                    finally:
                        conn.close()

                status, headers, body, protocol = request(Origin=PANEL)
                self.assertEqual((status, body), (204, b""))
                self.assertIn(protocol, ("TLSv1.2", "TLSv1.3"))
                self.assertEqual(headers["Access-Control-Allow-Origin"], PANEL)
                self.assertEqual(headers["Access-Control-Expose-Headers"], PROBE_HEADER)
                self.assertEqual(headers[PROBE_HEADER], "1")
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertNotIn("Server", headers)
                self.assertNotIn("Set-Cookie", headers)
                self.assertNotIn("Location", headers)
                for options, expected in [
                    ({}, 403), ({"Origin": PANEL + ".evil.net"}, 403),
                    ({"Origin": PANEL, "Authorization": "secret"}, 403),
                    ({"Origin": PANEL, "Host": "unrelated.example.net"}, 403),
                    ({"Origin": PANEL, "Cookie": "secret"}, 403),
                    ({"Origin": PANEL, "path": "/api/agent/heartbeat"}, 404),
                    ({"Origin": PANEL, "path": PROBE_PATH + "?host=private"}, 404),
                    ({"Origin": PANEL, "method": "POST"}, 501),
                ]:
                    status, headers, body, _ = request(**options)
                    self.assertEqual((status, body), (expected, b""))
                    self.assertNotIn("Access-Control-Allow-Origin", headers)
                with self.assertRaises(ssl.SSLCertVerificationError):
                    request(context=ssl.create_default_context(), Origin=PANEL)
                with socket.create_connection(("127.0.0.1", port), timeout=4) as raw:
                    raw.sendall(b"GET / HTTP/1.1\r\n\r\n")
                    try:
                        data = raw.recv(512)
                    except (ConnectionAbortedError, ConnectionResetError):
                        data = b""
                    self.assertNotIn(b"HTTP/", data)
            finally:
                server.shutdown()
                server.server_close()
