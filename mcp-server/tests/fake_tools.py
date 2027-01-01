"""Fake vmrun, VBoxManage, virsh and Proxmox API. The "guest" is this machine. For tests only.

They check argument shapes against the platforms' documentation; they do not prove that the
real tools accept them.
"""

import base64
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

LOG = os.environ.get("FAKE_LOG")
STATE = Path(os.environ.get("FAKE_STATE", "/nonexistent"))


def log(line):
    if LOG:
        with open(LOG, "a") as f:
            f.write(line + "\n")


def endless(path):
    """A guest that sends a file without end. Only being killed stops this."""
    log(f"endless-copy pid {os.getpid()}")
    with open(path, "wb") as f:
        while True:
            f.write(b"x" * 65536)
            f.flush()
            time.sleep(0.01)


def vmrun(a):
    assert a[:2] == ["-T", "ws"], a
    a = a[2:]
    if a[0] == "-gu":
        assert a[1] == "guest" and a[2] == "-gp"
        if a[3] != "guest-pw":
            print(f"Error: Invalid user name or password for the guest OS ({a[3]})")
            return 255
        a = a[4:]
    verb, rest = a[0], a[1:]
    log(verb)
    if verb == "list":
        print("Total running VMs: 1\n/vms/dev.vmx" if STATE.exists() else "Total running VMs: 0")
    elif verb == "start":
        assert rest == ["/vms/dev.vmx", "nogui"]
        STATE.touch()
    elif verb == "stop":
        assert rest == ["/vms/dev.vmx", "soft"]
        STATE.unlink()
    elif verb in ("copyFileFromHostToGuest", "copyFileFromGuestToHost"):
        if verb == "copyFileFromGuestToHost" and os.environ.get("FAKE_ENDLESS_COPY"):
            endless(rest[2])
        shutil.copyfile(rest[1], rest[2])
    elif verb == "runProgramInGuest":
        return subprocess.run(rest[1:]).returncode
    elif verb == "deleteFileInGuest":
        os.unlink(rest[1])
    else:
        raise AssertionError(verb)
    return 0


def vbox(a):
    log(a[0] if a[0] != "guestcontrol" else a[2])
    if a[0] == "showvminfo":
        print('VMState="running"' if STATE.exists() else 'VMState="poweroff"')
    elif a[0] == "startvm":
        STATE.touch()
    elif a[0] == "controlvm":
        assert a[2] in ("shutdown", "acpipowerbutton"), a
        if a[2] == "shutdown" and os.environ.get("FAKE_NO_ADDITIONS"):
            print("VBoxManage: error: Could not open guest session: VERR_NOT_FOUND", file=sys.stderr)
            return 1
        STATE.unlink()
    else:
        verb, a = a[2], a[3:]
        if verb == "closesession":  # needs no guest login
            assert a[0] == "--session-name" and len(a) == 2
            log(f"closed {a[1]}")
            return
        assert a[0] == "--username" and a[2] == "--passwordfile"
        assert Path(a[3]).read_text() == "guest-pw" and not Path(a[3]).stat().st_mode & 0o077
        a = a[4:]
        if verb in ("copyto", "copyfrom"):  # SOURCE DESTINATION, both files, as VirtualBox 7.2 needs
            assert len(a) == 2 and not Path(a[1]).is_dir()
            if verb == "copyfrom" and os.environ.get("FAKE_ENDLESS_COPY"):
                endless(a[1])
            shutil.copy(a[0], a[1])
        elif verb == "run":
            return subprocess.run(a[a.index("--") + 1 :]).returncode
        elif verb == "rm":
            assert a[0] != "--force"  # VirtualBox 7.2 refuses it
            Path(a[0]).unlink(missing_ok=True)
        else:
            raise AssertionError(verb)
    return 0


def virsh(a):
    """Commands as arguments, or on stdin like the real one: it echoes them and always exits with 0."""
    assert a[:3] == ["-q", "-c", "qemu:///system"], a
    if a[3:]:
        assert a[4:] == ["--domain", "it's"], a
        if a[3] == "domstate":
            print("running" if STATE.exists() else "shut off")
        elif a[3] == "start":
            STATE.touch()
        elif a[3] == "shutdown":
            STATE.unlink()
        else:
            raise AssertionError(a)
        return 0
    handles = Path(os.environ["FAKE_STATE"] + ".handles")
    handles.mkdir(exist_ok=True)
    for line in sys.stdin:
        print("virsh # " + line.strip())
        words = shlex.split(line)
        assert words[:4] == ["qemu-agent-command", "--domain", "it's", "--timeout"] and words[5] == "--cmd", words
        call = json.loads(words[6])
        q, name = call["arguments"], call["execute"]
        if name == "guest-file-open":
            if not (Path(q["path"]) if q["mode"] == "rb" else Path(q["path"]).parent).exists():
                print("error: internal error: unable to execute QEMU agent command: No such file", file=sys.stderr)
                continue
            n = len(list(handles.iterdir()))
            (handles / str(n)).write_text(json.dumps([q["path"], 0]))
            if q["mode"] == "wb":
                Path(q["path"]).write_bytes(b"")
            r = n
        elif name == "guest-file-write":
            data = base64.b64decode(q["buf-b64"])
            assert len(data) <= 48_000
            with open(json.loads((handles / str(q["handle"])).read_text())[0], "ab") as f:
                f.write(data)
            r = {"count": len(data), "eof": False}
        elif name == "guest-file-read":
            path, at = json.loads((handles / str(q["handle"])).read_text())
            data = Path(path).read_bytes()[at : at + q["count"]]
            (handles / str(q["handle"])).write_text(json.dumps([path, at + len(data)]))
            r = {"count": len(data), "buf-b64": base64.b64encode(data).decode(), "eof": len(data) < q["count"]}
        elif name == "guest-file-close":
            r = {}
        elif name == "guest-exec":
            r = {"pid": 1000 + subprocess.run([q["path"], *q["arg"]]).returncode}
        elif name == "guest-exec-status":
            r = {"exited": True, "exitcode": q["pid"] - 1000}
        print(json.dumps({"return": r}, separators=(",", ":")))
    return 0


class Proxmox(BaseHTTPRequestHandler):
    running = False
    results: dict = {}

    def _do(self):
        url = urlsplit(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        form = parse_qs(self.rfile.read(length).decode(), keep_blank_values=True)
        query = parse_qs(url.query)
        prefix = "/api2/json/nodes/pve/qemu/101/"
        if self.headers["Authorization"] != "PVEAPIToken=u@pve!t=pve-secret" or not url.path.startswith(prefix):
            return self._reply(401, None)
        call, cls = url.path[len(prefix) :], type(self)
        if call == "status/current":
            return self._reply(200, {"status": "running" if cls.running else "stopped"})
        if call in ("status/start", "status/shutdown"):
            cls.running = call == "status/start"
            return self._reply(200, "UPID")
        if call == "agent/file-write":
            if len(form["content"][0]) > 60 * 1024:
                return self._reply(400, None)
            Path(form["file"][0]).write_text(form["content"][0])
            return self._reply(200, None)
        if call == "agent/file-read":
            return self._reply(200, {"content": Path(query["file"][0]).read_text()})
        if call == "agent/exec":
            pid = len(cls.results) + 1
            cls.results[pid] = subprocess.run(form["command"]).returncode
            return self._reply(200, {"pid": pid})
        if call == "agent/exec-status":
            return self._reply(200, {"exited": 1, "exitcode": cls.results[int(query["pid"][0])]})
        self._reply(404, None)

    def _safe(self):
        try:
            self._do()
        except FileNotFoundError:  # the real API answers 500 when the guest agent cannot open the file
            self._reply(500, None)

    do_GET = do_POST = _safe

    def _reply(self, status, data):
        body = json.dumps({"data": data}).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


def proxmox():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Proxmox)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


if __name__ == "__main__":
    sys.exit({"vmrun": vmrun, "vbox": vbox, "virsh": virsh}[sys.argv[1]](sys.argv[2:]))
