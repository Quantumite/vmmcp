"""A stand-in for the VM agent: same protocol, no real VM. For tests only.

The operations are one function; HTTP, stream frames and the one-shot command wrap it.
"""

import base64
import hashlib
import json
import os
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).parent.parent))
from vmmcp import frames  # noqa: E402

TOKEN = "stub-token-7f3a"
SENT = {"http": 0, "stream": 0}  # bytes of answer that an endless agent got out before the host hung up


def _j(status, data):
    return status, json.dumps(data).encode(), {}


def operate(op, token, path, body, executable=False):
    if token != TOKEN:
        return _j(401, {"error": "bad token"})
    try:
        if op == "health":
            return _j(200, {"status": "ok", "os": "linux", "version": "stub", "desktop": True})
        if op == "desktop":  # an imitation helper with one program open, in session 2
            program = {"handle": "2-1", "pid": 4321, "command": f"notepad {TOKEN}.txt", "windows": [f"notepad.exe: {TOKEN}.txt - Notepad"]}
            return _j(200, {"sessions": [{"id": 2, "user": "VM\\alice", "state": "active", "helper": True, "programs": [program]}]})
        if op == "close":
            q = json.loads(body)
            if q["handle"] not in (None, "2-1"):
                return _j(404, {"error": f"no such program: {q['handle']}"})
            answer = {"programs": [{"handle": "2-1", "how": "killed" if q["grace_s"] == 0 else "exited", "exit_code": 0, "windows": []}]}
            if q["handle"] is None:
                answer["errors"] = [f"session 4: the helper sent a bad answer {TOKEN}"]
            return _j(200, answer)
        if op == "exec":
            q = json.loads(body)
            if q.get("detach"):
                assert q.get("session") is not None
                return _j(200, {"exit_code": None, "stdout": "", "stderr": "", "timed_out": False, "truncated": False,
                                "handle": "2-1", "pid": 4321, "windows": [f"notepad.exe: {TOKEN}.txt - Notepad"]})  # fmt: skip
            argv, tmp = q["command"], None  # a string: the default shell, sh or cmd.exe
            if q.get("interpreter"):
                fd, tmp = tempfile.mkstemp()
                os.write(fd, q["command"].encode())
                os.close(fd)
                argv = [q["interpreter"], tmp]
            try:
                r = subprocess.run(argv, cwd=q.get("cwd"), capture_output=True, timeout=q["timeout_s"], shell=isinstance(argv, str))
                code, out, err, late = r.returncode, r.stdout, r.stderr, False
            except subprocess.TimeoutExpired as e:
                code, out, err, late = None, e.stdout or b"", e.stderr or b"", True
            finally:
                if tmp:
                    os.unlink(tmp)
            answer = {"exit_code": code, "stdout": out.decode("utf-8", "replace"),
                      "stderr": err.decode("utf-8", "replace"), "timed_out": late, "truncated": False}  # fmt: skip
            if late:  # what a Windows agent adds when a dialog was open
                answer["open_windows"] = [f"setup.exe: Setup {TOKEN} [OK]"]
            return _j(200, answer)
        if op == "put":
            Path(path).write_bytes(body)
            if executable:
                os.chmod(path, 0o755)
            return _j(200, {"bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()})
        if op == "get":
            data = Path(path).read_bytes()
            return 200, data, {"X-Content-SHA256": hashlib.sha256(data).hexdigest()}
        if op == "copy":
            q = json.loads(body)
            shutil.copyfile(q["src"], q["dst"])
            if q.get("executable"):
                os.chmod(q["dst"], 0o755)
            data = Path(q["dst"]).read_bytes()
            return _j(200, {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})
    except FileNotFoundError:
        return _j(404, {"error": "no such file"})
    return _j(400, {"error": "bad request"})


class Http(BaseHTTPRequestHandler):
    """Set endless to answer every get with a body that never ends, as a hostile guest could."""

    protocol_version = "HTTP/1.1"
    endless = False

    def _do(self):
        url = urlsplit(self.path)
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        op = frames.OPS.get((self.command, url.path))
        token = self.headers.get("Authorization", "").removeprefix("Bearer ")
        if self.endless and op == "get":
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                while True:
                    self.wfile.write(b"10000\r\n" + b"x" * 65536 + b"\r\n")
                    SENT["http"] += 65536
            except OSError:
                self.close_connection = True
                return
        status, data, extra = operate(op, token, parse_qs(url.query).get("path", [""])[0], body, "executable=true" in url.query)
        self.send_response(status)
        for k, v in {**extra, "Content-Length": str(len(data))}.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PUT = _do

    def log_message(self, format, *args):
        pass


class Stream(socketserver.BaseRequestHandler):
    """Serves frames. Set noise to send rubbish and an echo of the request first, like a bad serial line.
    Set endless to answer every get with frames that never end, as a hostile guest could; with empty
    as well, those frames carry nothing, so no size limit is ever reached."""

    noise = False
    endless = False
    empty = False

    def _next(self):
        while not (frame := self.dec.next()):
            data = self.request.recv(65536)
            if not data:
                raise EOFError
            self.dec.buf += data
        return frame

    def handle(self):
        self.dec = frames.Decoder()
        try:
            while True:
                self._one(*self._next())
        except (EOFError, OSError):
            pass

    def _one(self, first, body):
        rid, send = first["id"], self.request.sendall
        if self.noise:
            send(b"login: VMA" + frames.encode(first, body[:10]) + b"VMA1\x00\x00\x00\x05\x00\x00\x00\x00junkjunkjunk")
            send(frames.encode({"v": 1, "id": "stale", "status": 500, "seq": 0, "more": False}))
        header, parts = first, [body]
        while header["more"]:
            if first["token"] != TOKEN:
                break
            send(frames.encode({"v": 1, "id": rid, "ack": header["seq"]}))
            header, body = self._next()
            parts.append(body)
        if self.endless and first["op"] == "get":
            for seq in range(1 << 30):
                piece = b"" if self.empty else b"x" * frames.MAX_BODY
                send(frames.encode({"v": 1, "id": rid, "status": 200, "seq": seq, "more": True}, piece))
                SENT["stream"] += len(piece) or 1
                while self._next()[0].get("ack") != seq:  # EOFError once the host has hung up
                    pass
        status, data, _ = operate(first["op"], first["token"], first.get("path"), b"".join(parts), first.get("executable", False))
        chunks = [data[i : i + frames.MAX_BODY] for i in range(0, len(data), frames.MAX_BODY)] or [b""]
        for seq, chunk in enumerate(chunks):
            more = seq < len(chunks) - 1
            send(frames.encode({"v": 1, "id": rid, "status": status, "seq": seq, "more": more}, chunk))
            if more:
                assert self._next()[0]["ack"] == seq


if hasattr(socketserver, "UnixStreamServer"):

    class UnixStream(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True


class TcpStream(socketserver.ThreadingTCPServer):
    daemon_threads = True


def serve(server):
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def oneshot(args):
    if hang := os.environ.get("STUB_HANG"):  # an agent that does not get as far as reading its request
        time.sleep(float(hang))
        return
    req, resp = Path(args[args.index("-in") + 1]), Path(args[args.index("-out") + 1])
    raw = req.read_bytes()
    if "-rm-in" in args:
        req.unlink()
    if "-b64" in args:
        raw = base64.b64decode(raw)
    head, _, body = raw.partition(b"\r\n\r\n")
    line, *lines = head.decode().split("\r\n")
    method, target, _ = line.split(" ")
    headers = {k.lower(): v for k, v in (x.split(": ", 1) for x in lines)}
    assert int(headers["content-length"]) == len(body)
    url = urlsplit(target)
    path = parse_qs(url.query).get("path", [""])[0]
    status, data, extra = operate(frames.OPS[method, url.path], headers["authorization"].removeprefix("Bearer "), path, body, "executable=true" in url.query)
    out = f"HTTP/1.1 {status} X\r\n" + "".join(f"{k}: {v}\r\n" for k, v in extra.items()) + f"Content-Length: {len(data)}\r\n\r\n"
    out = out.encode() + data
    resp.write_bytes(base64.b64encode(out) if "-b64" in args else out)


if __name__ == "__main__":
    if sys.argv[1] == "oneshot":
        oneshot(sys.argv[2:])
    else:  # a port number: serve HTTP by hand
        ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Http).serve_forever()
