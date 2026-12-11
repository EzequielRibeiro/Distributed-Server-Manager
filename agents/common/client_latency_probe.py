"""Opt-in Agent listener. No access to the Agent management API or state."""
from http.server import BaseHTTPRequestHandler, HTTPServer
from ipaddress import ip_address
import logging
import os
import socket
from socketserver import ThreadingMixIn
import ssl
from threading import BoundedSemaphore, Thread, Timer
from time import monotonic
from urllib.parse import urlsplit

if __package__:
    from .client_latency_contract import PROBE_HEADER, PROBE_PATH, public_https_origin
else:
    from client_latency_contract import PROBE_HEADER, PROBE_PATH, public_https_origin


class _Budget:
    """Bound request and TLS admission, including requests without an Origin."""
    def __init__(self, clock=monotonic):
        self.clock = clock
        self.total = (64, clock())
        self.clients = {}

    @staticmethod
    def _take(bucket, now, burst, rate):
        tokens, updated = bucket
        tokens = min(burst, tokens + (now - updated) * rate)
        return (tokens - 1, now) if tokens >= 1 else None

    def allow(self, address):
        now = self.clock()
        total = self._take(self.total, now, 64, 32)
        if total is None:
            return False
        if len(self.clients) >= 512:
            self.clients = {ip: bucket for ip, bucket in self.clients.items() if now - bucket[1] < 10}
        if address not in self.clients and len(self.clients) >= 512:
            return False
        client = self._take(self.clients.get(address, (16, now)), now, 16, 2)
        if client is None:
            return False
        self.total = total
        self.clients[address] = client
        return True


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def reply(self, status, origin=None):
        self.close_connection = True
        self.send_response_only(status)
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Vary", "Origin")
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Expose-Headers", PROBE_HEADER)
            self.send_header(PROBE_HEADER, "1")
        if status != 204:
            self.send_header("Content-Length", "0")
        self.end_headers()

    def send_error(self, code, *_args, **_kwargs):
        self.reply(code)

    def do_GET(self):
        if self.path != PROBE_PATH or self.requestline.split()[1] != PROBE_PATH:
            return self.reply(404)
        origins = self.headers.get_all("Origin") or []
        if (len(origins) != 1 or origins[0] not in self.server.origins
                or self.headers.get_all("Host") != [self.server.authority]
                or any(name in self.headers for name in ("Cookie", "Authorization", "Proxy-Authorization", "Transfer-Encoding"))
                or self.headers.get_all("Content-Length") not in (None, ["0"])):
            return self.reply(403)
        self.reply(204, origins[0])


class _Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    request_queue_size = 16
    allow_reuse_address = os.name != "nt"
    allow_reuse_port = False

    def __init__(self, address, context, url, origins):
        self.address_family = socket.AF_INET6 if ip_address(address[0]).version == 6 else socket.AF_INET
        self.context = context
        self.url = url
        self.authority = urlsplit(url).netloc
        self.origins = origins
        self.slots = BoundedSemaphore(16)
        self.budget = _Budget()
        super().__init__(address, _Handler)

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            return self.shutdown_request(request)
        if not self.budget.allow(address[0]):
            self.slots.release()
            return self.shutdown_request(request)
        try:
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            with self.context.wrap_socket(request, server_side=True, do_handshake_on_connect=False) as connection:
                def expire():
                    try:
                        connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

                deadline = Timer(3, expire)
                deadline.daemon = True
                deadline.start()
                try:
                    connection.settimeout(3)
                    connection.do_handshake()
                    self.finish_request(connection, address)
                finally:
                    deadline.cancel()
        except OSError:
            pass
        finally:
            self.shutdown_request(request)
            self.slots.release()


def create_probe(settings):
    if not isinstance(settings, dict):
        raise ValueError("invalid probe configuration")
    url = settings.get("public_url")
    origins = settings.get("panel_origins")
    if not public_https_origin(url, path=PROBE_PATH):
        raise ValueError("invalid probe URL")
    if (not isinstance(origins, list) or not 1 <= len(origins) <= 16
            or not all(public_https_origin(origin) for origin in origins)):
        raise ValueError("invalid panel origins")
    bind, port = settings.get("bind"), settings.get("port")
    if not isinstance(bind, str) or "%" in bind or type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("invalid probe bind")
    ip_address(bind)
    cert, key = settings.get("cert_file"), settings.get("key_file")
    if not isinstance(cert, str) or not cert or not isinstance(key, str) or not key:
        raise ValueError("probe TLS certificate and key required")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    # Never prompt for an encrypted key in an unattended Agent service.
    context.load_cert_chain(cert, key, password=lambda: b"")
    return _Server((bind, port), context, url, frozenset(origins))


def start_probe(settings):
    if settings is None:
        return None
    try:
        server = create_probe(settings)
    except (ValueError, OSError, OverflowError) as error:
        logging.warning("Client latency probe unavailable (%s); Agent continues", type(error).__name__)
        return None
    Thread(target=server.serve_forever, name="client-latency-probe", daemon=True).start()
    return server
