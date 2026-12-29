#!/usr/bin/env python3
"""Small HTTP(S) wrapper for the Dashboard runtime.

Kept outside server.py so transport concerns do not grow the legacy route module.
"""
from __future__ import annotations

import os
import re
import ssl
import threading
from pathlib import Path
from types import MethodType

from customer_latency_probe import PROBE_PATH, configured_probes

NATIVE_TLS = Path("/etc/capivara/tls")


def _transport() -> tuple[str, str, int, str | None, str | None]:
    scheme = str(os.environ.get("DSM_WEB_SCHEME", "http") or "http").strip().lower()
    if scheme not in {"http", "https"}:
        raise RuntimeError(f"invalid DSM_WEB_SCHEME: {scheme}")
    # New installer variables are authoritative. Historical runtime overrides remain
    # supported for isolated deployments/tests and existing service environments.
    host = str(
        os.environ.get("DSM_WEB_HOST")
        or os.environ.get("DASHBOARD_HOST")
        or "0.0.0.0"
    ).strip()
    default_port = 8443 if scheme == "https" else 8080
    raw_port = os.environ.get("DSM_WEB_PORT") or os.environ.get("DASHBOARD_PORT") or str(default_port)
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise RuntimeError("DSM_WEB_PORT/DASHBOARD_PORT must be an integer") from exc
    if not 1 <= port <= 65535:
        raise RuntimeError("Dashboard port must be between 1 and 65535")
    cert = str(os.environ.get("DSM_TLS_CERT_FILE", "") or "").strip() or None
    key = str(os.environ.get("DSM_TLS_KEY_FILE", "") or "").strip() or None
    return scheme, host, port, cert, key


def _tls_handshake_timeout() -> float:
    try:
        return max(1.0, min(float(os.environ.get("DSM_TLS_HANDSHAKE_TIMEOUT", "10")), 60.0))
    except (TypeError, ValueError):
        return 10.0


def _install_threaded_tls(server, get_context) -> None:
    """Perform each TLS handshake inside the connection worker thread.

    Wrapping the listening socket causes SSLSocket.accept() to perform a client
    handshake before ThreadingHTTPServer can dispatch the accepted connection.
    A client that opens TCP and stalls the TLS handshake can therefore block the
    accept loop and starve every Agent/Dashboard request. Keep the listening
    socket raw and wrap only the accepted client socket in process_request_thread.
    """
    timeout = _tls_handshake_timeout()

    def process_request_thread(self, request, client_address):
        secure = None
        try:
            request.settimeout(timeout)
            secure = get_context().wrap_socket(
                request,
                server_side=True,
                do_handshake_on_connect=False,
            )
            secure.settimeout(timeout)
            secure.do_handshake()
            # Preserve the historical HTTP handler behavior after the bounded
            # handshake. Slow/long application requests remain isolated to this
            # worker because DashboardServer uses ThreadingHTTPServer.
            secure.settimeout(None)
            self.finish_request(secure, client_address)
        except (ssl.SSLError, TimeoutError, OSError):
            # Malformed, disconnected or deliberately stalled TLS peers are
            # connection-local failures and must never poison the accept loop.
            pass
        except Exception:
            self.handle_error(secure or request, client_address)
        finally:
            target = secure or request
            try:
                self.shutdown_request(target)
            except OSError:
                try:
                    target.close()
                except OSError:
                    pass

    server.process_request_thread = MethodType(process_request_thread, server)
    server._capivara_tls_handshake_timeout = timeout


def _load_context(cert, key):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.options |= getattr(ssl, "OP_NO_COMPRESSION", 0)
    context.load_cert_chain(str(cert), str(key), password=b"")
    return context


def _context_loader(cert_file, key_file):
    if not cert_file or not key_file:
        raise RuntimeError("HTTPS requires DSM_TLS_CERT_FILE and DSM_TLS_KEY_FILE")
    cert, key = Path(cert_file), Path(key_file)
    native = NATIVE_TLS / "server.crt", NATIVE_TLS / "server.key"
    explicit = (cert, key) == (NATIVE_TLS / "active/server.crt", NATIVE_TLS / "active/server.key")
    managed = explicit or ((cert, key) == native and os.environ.get("DSM_TLS_CERT_MODE") != "selfsigned")
    if not managed:
        context = _load_context(cert, key)
        return lambda: context

    def generation():
        try:
            target = os.readlink(NATIVE_TLS / "active")
        except FileNotFoundError:
            return None
        if not re.fullmatch(r"versions/[a-f0-9]{64}", target):
            raise RuntimeError("Invalid Controller TLS generation")
        return target

    def load(target):
        if target:
            directory = NATIVE_TLS / target
            return _load_context(directory / cert.name, directory / key.name)
        return _load_context(*native)

    lock = threading.Lock()
    current = generation()
    context = load(current)

    def get_context():
        nonlocal current, context
        with lock:
            target = generation()
            if target != current:
                try:
                    context = load(target)
                except OSError:
                    # Keep serving the established context. The deployment probe
                    # checks the exact leaf and will reject this activation.
                    return context
                current = target
            return context

    return get_context


def configure_tls(server, *, scheme: str, cert_file: str | None, key_file: str | None) -> None:
    if scheme == "https":
        _install_threaded_tls(server, _context_loader(cert_file, key_file))


def install_transport_security_headers(legacy, *, scheme: str) -> None:
    """Apply transport-aware headers without modifying the legacy route module."""
    handler = legacy.DashboardHandler
    marker = "_capivara_transport_headers_installed"
    if getattr(handler, marker, False):
        return
    previous_send_header = handler.send_header
    previous_end_headers = handler.end_headers

    def customer_probe_enabled(self):
        path = getattr(self, "path", "").split("?", 1)[0]
        return path in {"/customer.html", "/customer-instance.html"} and bool(configured_probes())

    def send_header(self, keyword, value):
        if (str(keyword).lower() == "content-security-policy"
                and value == "default-src 'self'" and customer_probe_enabled(self)):
            # Legacy send_file adds this generic policy before end_headers.
            # Browsers intersect policies, so its default-src would veto the
            # transport policy's external connect-src. Replace only that legacy
            # default on the two opt-in customer pages; keep other policies.
            return
        if scheme == "https" and str(keyword).lower() == "set-cookie":
            cookie = str(value)
            lower = cookie.lower()
            if "secure" not in lower:
                cookie += "; Secure"
            if "samesite=" not in lower:
                cookie += "; SameSite=Lax"
            value = cookie
        return previous_send_header(self, keyword, value)

    def end_headers(self):
        # Security headers belong to the final HTTP transport boundary rather
        # than authentication, static-file delivery, or individual routes.
        connect = "'self'"
        if customer_probe_enabled(self):
            # Keep tenant-specific hostnames out of shared response headers.
            connect += f" https://*:*{PROBE_PATH}"
        previous_send_header(
            self,
            "Content-Security-Policy",
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            f"connect-src {connect}; "
            "img-src 'self' data:; "
            "font-src 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'self'; "
            "form-action 'self'",
        )
        previous_send_header(self, "X-Content-Type-Options", "nosniff")
        previous_send_header(self, "X-Frame-Options", "DENY")
        previous_send_header(self, "Referrer-Policy", "no-referrer")
        previous_send_header(
            self,
            "Permissions-Policy",
            "camera=(), microphone=(), geolocation=(self)",
        )
        if scheme == "https":
            previous_send_header(
                self,
                "Strict-Transport-Security",
                "max-age=31536000; includeSubDomains",
            )
        return previous_end_headers(self)

    handler.send_header = send_header
    handler.end_headers = end_headers
    setattr(handler, marker, True)


def run_dashboard(legacy) -> None:
    scheme, host, port, cert, key = _transport()
    legacy.validate_environment()
    legacy.HOST = host
    legacy.PORT = port
    install_transport_security_headers(legacy, scheme=scheme)
    legacy.print_banner()
    try:
        get_context = _context_loader(cert, key) if scheme == "https" else None
    except (RuntimeError, OSError):
        print("Controller TLS initialization failed. Check the configured certificate, key and permissions.", flush=True)
        raise SystemExit(78) from None
    server = legacy.DashboardServer((host, port))
    if get_context:
        _install_threaded_tls(server, get_context)
    threading.Thread(target=legacy.notification_worker, daemon=True).start()
    public_host = str(os.environ.get("DSM_PUBLIC_HOST", "") or "").strip()
    display_host = public_host or host
    print(f"Acesse | Access: {scheme}://{display_host}:{port}\n")
    if scheme == "https":
        print("TLS: enabled (minimum TLS 1.2)\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nEncerrando DSM Dashboard... | Shutting down DSM Dashboard...")
    finally:
        server.server_close()


__all__ = ["configure_tls", "install_transport_security_headers", "run_dashboard"]
