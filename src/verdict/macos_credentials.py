"""Verdict's per-user login Keychain credentials, accessed in the Aqua session."""

import json
import os
import re
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

SECURITY = "/usr/bin/security"
LAUNCHCTL = "/bin/launchctl"
SERVICE = "com.verdict.proxy-headers"
ACCOUNT = "access"
HEADER_NAMES = {"CF-Access-Client-Id", "CF-Access-Client-Secret"}
MAX_BYTES = 4096
ERROR = "verdict: login Keychain credential operation failed"
FAILURES = (OSError, ValueError, RuntimeError, subprocess.SubprocessError)


def parse_headers(raw):
    def unique(pairs):
        headers = dict(pairs)
        if len(headers) != len(pairs):
            raise ValueError
        return headers

    if len(raw) > MAX_BYTES:
        raise ValueError
    headers = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    if (
        not isinstance(headers, dict)
        or headers.keys() != HEADER_NAMES
        or any(
            not isinstance(value, str) or not re.fullmatch(r"[!-~]+", value)
            for value in headers.values()
        )
    ):
        raise ValueError
    return headers


def keychain(action, data, *, account=ACCOUNT):
    def security(*args, input_bytes=None, output=subprocess.PIPE):
        return subprocess.run(
            [SECURITY, *args],
            input=input_bytes,
            stdout=output,
            stderr=subprocess.DEVNULL,
            timeout=1.2,
            check=True,
        ).stdout

    login = json.loads(security("login-keychain"))
    # The interactive parser gets quoted words and a hex-only password, never shell source.
    if (
        not isinstance(login, str)
        or not login.startswith("/")
        or re.search(r'["\\\x00-\x1f]', login)
        or not re.fullmatch(r"[A-Za-z0-9.-]+", account)
    ):
        raise ValueError
    if action == "enroll":
        parse_headers(data)
        line = f'add-generic-password -a {account} -s {SERVICE} -T {SECURITY} -X {data.hex()} "{login}"\n'
        security("-i", input_bytes=line.encode(), output=subprocess.DEVNULL)
    stored = security("find-generic-password", "-a", account, "-s", SERVICE, "-w", login).strip()
    parsed = parse_headers(stored)
    if action == "enroll":
        # security -i can exit successfully even if its command failed.
        if parsed != parse_headers(data):
            raise ValueError
        return b""
    return stored


def receive(peer, limit):
    with peer.makefile("rb") as data:
        return data.read(limit + 1)


def serve(address, action, account):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(3)
        peer.connect(address)
        try:
            data = receive(peer, MAX_BYTES)
            if len(data) > MAX_BYTES or action not in ("enroll", "read"):
                raise ValueError
            reply = b"0" + keychain(action, data, account=account)
        except FAILURES:
            reply = b"1"
        peer.sendall(reply)


def bridge(action, data, *, account=ACCOUNT):
    label = f"{SERVICE}.{uuid4().hex}"
    deadline = time.monotonic() + 3.5
    with (
        TemporaryDirectory(dir="/tmp", prefix="verd-") as directory,
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener,
    ):
        address = str(Path(directory) / "ipc")
        listener.bind(address)
        listener.listen(1)
        try:
            subprocess.run(
                [
                    LAUNCHCTL,
                    "submit",
                    "-l",
                    label,
                    "-o",
                    "/dev/null",
                    "-e",
                    "/dev/null",
                    "--",
                    sys.executable,
                    "-m",
                    __name__,
                    address,
                    action,
                    account,
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=1,
                check=True,
            )
            listener.settimeout(max(0.01, deadline - time.monotonic()))
            peer, _ = listener.accept()
            with peer:
                peer.settimeout(max(0.01, deadline - time.monotonic()))
                peer.sendall(data)
                peer.shutdown(socket.SHUT_WR)
                reply = receive(peer, MAX_BYTES + 1)
        finally:
            subprocess.run(
                [LAUNCHCTL, "remove", label],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=0.5,
                check=False,
            )
    if reply[:1] != b"0" or len(reply) > MAX_BYTES + 1:
        raise ValueError
    return reply[1:]


def run(action):
    try:
        stream = sys.stdin if action == "enroll" else sys.stdout
        if sys.platform != "darwin" or not stat.S_ISFIFO(os.fstat(stream.fileno()).st_mode):
            raise ValueError
        if action == "enroll":
            incoming = sys.stdin.buffer.read(MAX_BYTES + 1)
            data = json.dumps(parse_headers(incoming), separators=(",", ":")).encode()
            bridge(action, data)
        else:
            data = bridge(action, b"")
            print(json.dumps(parse_headers(data), separators=(",", ":")))
        return 0
    except FAILURES:
        print(ERROR, file=sys.stderr)
        return 1


if __name__ == "__main__":
    try:
        serve(*sys.argv[1:])
    except (*FAILURES, TypeError):
        sys.exit(1)
