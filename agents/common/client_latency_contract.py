"""Wire contract for the dedicated browser-to-Agent HTTPS probe."""
import re
from urllib.parse import urlsplit

PROBE_PATH = "/.well-known/capivara-latency-v1"
PROBE_HEADER = "X-Capivara-Latency-Probe"
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_RESERVED = {"localhost", "local", "internal", "lan", "home", "corp", "test", "invalid", "example", "onion", "arpa", "alt"}


def public_https_origin(value, *, path=""):
    """Accept canonical HTTPS authorities with a DNS name and an exact path."""
    if not isinstance(value, str) or len(value) > 320 or not value.isascii():
        return None
    if any(ord(char) <= 32 or ord(char) == 127 for char in value):
        return None
    try:
        parsed = urlsplit(value)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        return None
    if not host or len(host) > 253 or port == 0:
        return None
    labels = host.split(".")
    if (len(labels) < 2 or labels[-1] in _RESERVED or not labels[-1][0:1].isalpha()
            or not all(_LABEL.fullmatch(label) for label in labels)):
        return None
    authority = host + (f":{port}" if port and port != 443 else "")
    origin = f"https://{authority}"
    return origin if value == origin + path else None
