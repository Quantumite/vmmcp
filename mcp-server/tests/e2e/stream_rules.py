"""Checks two rules of protocol/PROTOCOL.md on a real agent, with frames sent by hand and no server.

usage: python stream_rules.py ENDPOINT TOKEN_FILE [--windows]

ENDPOINT is what a pipe channel's `endpoint` holds: a Unix socket path, a Windows named pipe,
tcp:HOST:PORT or vsock:CID:PORT. Run it with the Python of the environment vmmcp is installed in, on
the machine that can open the endpoint (for Proxmox serial sockets, the node, as root). Nothing else
may be using the endpoint. --windows sends a Windows command.

- Rule 3: while a command runs, a frame with a bad token gets 401 and the command still finishes.
- Vsock only: with 32 connections open that sent nothing, the host still gets in at once, and the
  one that waited longest is closed for it. The others are closed after 10 seconds. With 32 open
  that sent the token, one more is refused, and none of the 32 is closed.

Both need an agent newer than 0.2.0.
"""

import json
import secrets
import socket
import sys
import time
from pathlib import Path

from vmmcp import frames

endpoint, token_file, *flags = sys.argv[1:]
token = Path(token_file).read_text(encoding="utf-8").strip()
failed = 0


def report(label: str, ok: bool, detail: object) -> None:
    global failed
    failed += not ok
    print(f"[{'PASS' if ok else 'FAIL'}] {label} ({detail})", flush=True)


class Channel:
    """One connection, read and written without asyncio."""

    def __init__(self):
        self.sock: socket.socket | None = None
        if endpoint.startswith("\\\\"):
            pipe = open(endpoint, "r+b", buffering=0)  # noqa: SIM115 - closed in close()
            self._write, self._read, self.close = pipe.write, pipe.read, pipe.close
        else:
            if endpoint.startswith("vsock:"):
                _, cid, port = endpoint.split(":")
                sock = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
                address = (int(cid), int(port))
            elif endpoint.startswith("tcp:"):
                _, host, port = endpoint.rsplit(":", 2)
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                address = (host, int(port))
            else:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                address = endpoint
            sock.settimeout(10)
            sock.connect(address)
            self.sock = sock
            self._write, self._read, self.close = sock.sendall, sock.recv, sock.close
        self.decoder = frames.Decoder()

    def send(self, header: dict, body: bytes = b"") -> None:
        self._write(frames.encode(header, body))

    def answer(self, ids: set[str], wait: float) -> tuple[dict, bytes]:
        """The next response frame for one of ids. A serial port may echo what was sent: skip that."""
        if self.sock:
            self.sock.settimeout(wait)
        while True:
            while not (frame := self.decoder.next()):
                data = self._read(65536)
                if not data:
                    raise EOFError("the agent closed the connection")
                self.decoder.buf += data
            if frame[0].get("id") in ids and "op" not in frame[0] and "status" in frame[0]:
                return frame

    def closed_within(self, wait: float) -> bool:
        assert self.sock, "only sockets can tell"
        self.sock.settimeout(wait)
        try:
            return self.sock.recv(1) == b""
        except TimeoutError:
            return False
        except OSError:
            return True

    def health(self, with_token: str) -> int:
        rid = secrets.token_hex(8)
        self.send({"v": 1, "id": rid, "op": "health", "token": with_token, "seq": 0, "more": False})
        return self.answer({rid}, 20)[0]["status"]


def bad_token_changes_nothing() -> None:
    c = Channel()
    running, intruder = secrets.token_hex(8), secrets.token_hex(8)
    command = "ping -n 5 127.0.0.1 >nul & echo finished" if "--windows" in flags else "sleep 4; echo finished"
    c.send({"v": 1, "id": running, "op": "exec", "token": token, "seq": 0, "more": False}, json.dumps({"command": command, "timeout_s": 30}).encode())
    time.sleep(1)
    c.send({"v": 1, "id": intruder, "op": "health", "token": "not-the-token", "seq": 0, "more": False})
    statuses: dict[str, int] = {}
    result: dict = {}
    error = ""
    try:
        for _ in range(2):
            header, body = c.answer({running, intruder}, 60)
            statuses[header["id"]] = header["status"]
            if header["id"] == running:
                result = json.loads(body)
    except (EOFError, OSError, ValueError) as e:
        error = f", {type(e).__name__}: {e}"
    c.close()
    ok = statuses.get(intruder) == 401 and statuses.get(running) == 200 and result.get("exit_code") == 0 and "finished" in result.get("stdout", "")
    detail = f"bad-token frame: {statuses.get(intruder, 'no answer')}, command: {statuses.get(running, 'no answer')}, exit code {result.get('exit_code')}{error}"
    report("a frame with a bad token gets 401 and the running command finishes", ok, detail)


def silent_vsock_connections() -> None:
    start = time.monotonic()
    silent = [Channel() for _ in range(32)]
    opened = time.monotonic() - start
    host = Channel()
    status = host.health(token)
    gave_way = silent[0].closed_within(2)
    detail = f"status {status} after {time.monotonic() - start - opened:.2f}s, with 32 silent ones open; the oldest was closed: {gave_way}"
    report("the host gets in past 32 silent connections, and the oldest gives way", status == 200 and gave_way, detail)
    time.sleep(max(0.0, 11 - (time.monotonic() - start)))
    gone = sum(c.closed_within(1) for c in silent[1:])
    report("the other silent connections are closed after 10 seconds", gone == 31, f"{gone} of 31")
    wrong = Channel()
    status = wrong.health("not-the-token")
    report("a bad token does not keep a connection", status == 401 and wrong.closed_within(11), f"status {status}")
    good = Channel()
    first = good.health(token)
    time.sleep(12)
    second = good.health(token)
    report("the host's own connection stays open", first == second == 200, f"status {first}, and {second} after 12s")
    # host and good have sent the token. 30 more make 32, and then none of them gives way.
    own = [host, good]
    while len(own) < 32:
        own.append(Channel())
        own[-1].health(token)
    extra = Channel()
    refused = extra.closed_within(2)
    alive = sum(c.health(token) == 200 for c in own)
    report("with 32 that sent the token, one more is refused and none is closed", refused and alive == 32, f"refused: {refused}; {alive} of 32 still answer")
    for c in [*silent, extra, wrong, *own]:
        c.close()


bad_token_changes_nothing()
if endpoint.startswith("vsock:"):
    silent_vsock_connections()
print(f"\n{'all passed' if not failed else f'{failed} failed'}")
sys.exit(1 if failed else 0)
