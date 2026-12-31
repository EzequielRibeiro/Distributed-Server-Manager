"""Unprivileged ExecStartPre client; sends only the instance ID."""
import json
import re
import socket
import sys

SOCKET = "/run/capivara-dayz-prestart.sock"


def main():
    if len(sys.argv)!=2 or not re.fullmatch(r"[A-Za-z0-9._-]{1,191}",sys.argv[1]):
        return 1
    try:
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as connection:
            connection.settimeout(25)
            connection.connect(SOCKET)
            connection.sendall(json.dumps({"instance_id":sys.argv[1]}).encode("ascii")+b"\n")
            connection.shutdown(socket.SHUT_WR)
            return 0 if connection.recv(16)==b"ok\n" else 1
    except OSError:
        return 1


if __name__=="__main__":
    raise SystemExit(main())
