"""How requests reach the agent. Every channel carries the same requests.

- network: straight to the agent's address.
- pipe: as frames over a serial port, named pipe or socket (see frames.py).
- guest_tools: each request is a file copied into the guest, handled by "vm-agent oneshot",
  and answered with a file copied back. Both files are deleted.
"""

from __future__ import annotations

import asyncio
import base64
import http.client
import io
import os
import re
import secrets as rnd
import ssl
import tempfile
from pathlib import Path
from typing import Protocol

import httpx

from . import locate, procs
from .config import Config, Vm
from .errors import AnswerTooLarge, VmError
from .frames import MAX_ANSWER, StreamTransport
from .libvirt import Virsh
from .providers import hyperv_error
from .proxmox import ProxmoxApi


class Channel(Protocol):
    """Gives an httpx client for one VM. Replace or add a channel by writing one of these."""

    one_at_a_time: bool

    async def start(self) -> httpx.AsyncClient: ...


class NetworkChannel:
    one_at_a_time = False

    def __init__(self, cfg: Config, vm: Vm):
        self.vm = vm

    async def start(self) -> httpx.AsyncClient:
        ch = self.vm.channel
        try:
            verify = ssl.create_default_context(cafile=ch.ca_file) if ch.url.startswith("https") else True
        except OSError as e:
            raise VmError(f"cannot load ca_file: {e.strerror}") from None
        # trust_env=False: never send the token through a proxy named in the environment.
        return httpx.AsyncClient(base_url=ch.url, verify=verify, trust_env=False)


class PipeChannel:
    one_at_a_time = True

    def __init__(self, cfg: Config, vm: Vm):
        self.vm = vm

    async def start(self) -> httpx.AsyncClient:
        # The first request connects, and a later one reconnects if the VM restarted meanwhile.
        return httpx.AsyncClient(base_url="http://vm-agent", transport=StreamTransport(self.vm.channel.endpoint), trust_env=False)


# ---- guest tools ----------------------------------------------------------------------------


class GuestTools(Protocol):
    base64: bool  # the tool mangles binary, so exchange base64

    async def exchange(self, work: Path, req: str, resp: str, timeout: float, limit: int | None) -> bytes:
        """Copy work/req in, run the agent on it, return the answer, delete both guest files.
        An answer file over limit bytes is refused: the guest decides how large it is."""


def _read_answer(path: Path, limit: int | None) -> bytes:
    """The answer file that a guest tool copied to this machine. Look at its size before reading it."""
    try:
        if limit is not None and path.stat().st_size > limit:
            raise AnswerTooLarge(limit)
        return path.read_bytes()
    except OSError:
        raise VmError("the guest tool did not bring back the agent's answer") from None


# A guest tools request is a file in the guest for a moment, and it holds the token. On a Linux guest
# it therefore goes into a folder that other users of the guest cannot enter: .vmmcp in the home
# folder of the account that the guest tools act as, which this server makes with mode 700.
# - The QEMU guest agent (KVM, Proxmox) runs as root, and gives every file it creates mode 0666
#   whatever the umask.
# - VMware Tools and Guest Additions act as the guest login, with its umask.
# A home folder's parent cannot be written by other users, so nobody can put their own folder there
# first, and _first_write can make the folder only when a write finds it missing.
# Not /run for root: it is a RAM disk of a tenth of the guest's memory (197 MiB in a 2 GiB Ubuntu
# 24.04 guest), and a request or an answer can be as large as the largest file.
PRIVATE_DIR = "/root/.vmmcp"
HOME_DIR = "/home/{}/.vmmcp"


def _private_dir(vm: Vm) -> str | None:
    """The folder that this server makes for requests, or None where the config names one or none is needed."""
    if vm.guest_os != "linux" or vm.channel.guest_temp_dir:
        return None
    if vm.platform in ("kvm", "proxmox"):
        return PRIVATE_DIR
    if vm.platform in ("vmware", "virtualbox"):
        user = vm.channel.username or ""
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]*", user):
            raise VmError(
                f"cannot tell the home folder of the guest login of {vm.name}. "
                "Set guest_temp_dir to a folder in the guest that only this login can read"
            )
        return PRIVATE_DIR if user == "root" else HOME_DIR.format(user)
    return None


def _guest_path(vm: Vm, name: str) -> str:
    windows = vm.guest_os == "windows"
    folder = vm.channel.guest_temp_dir or (r"C:\Windows\Temp" if windows else _private_dir(vm))
    if not folder:  # never a folder that every user of the guest shares
        raise VmError(f"{vm.name} has no folder for guest tools requests. Set guest_temp_dir to one that only the guest login can read")
    return folder.rstrip("\\/") + ("\\" if windows else "/") + name


async def _first_write(vm: Vm, write, run) -> None:
    """Write the first file of a request. If that fails and the folder is one this server makes, make
    it and write again: nothing has reached the agent yet, so trying twice is safe. run(argv) runs a
    program in the guest and raises VmError if it fails."""
    try:
        await write()
    except VmError as first:
        folder = _private_dir(vm)
        if folder is None:
            raise
        try:
            # No shell: some guest tools join the arguments into one line. The folder has no spaces.
            await run(["/bin/mkdir", "-p", "-m", "700", folder])
        except VmError:
            # Often the guest tools do not answer at all, and the folder is not the problem: say
            # what the write said, and only then what to do if the folder cannot exist.
            raise VmError(
                f"{first} (writing a request into {folder} in the guest, which could not be made either. "
                "If that folder cannot exist in this guest, set guest_temp_dir to one that only the guest login can read)"
            ) from None
        await write()


async def _copy_out(copy, work: Path, limit: int | None) -> None:
    """Run a copy from the guest into work, and stop it when work grows by more than limit bytes.
    The guest decides how large the file is, and these tools tell its size only by sending it all."""
    before = _folder_size(work)
    task = asyncio.ensure_future(copy)
    try:
        while not (await asyncio.wait([task], timeout=0.2))[0]:
            if limit is not None and _folder_size(work) - before > limit:
                raise AnswerTooLarge(limit)
        await task
    finally:
        if not task.done():
            task.cancel()  # procs.run kills the tool
            with procs.cleanup(120):  # a tool's own cleanup is in that task: VirtualBox closes a session
                await asyncio.wait([task])
            if task.done() and not task.cancelled():
                task.exception()  # fetch it, or asyncio reports it as lost


def _removed(path: Path) -> bool:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        return False
    return True


def _folder_size(folder: Path) -> int:
    total = 0
    for entry in os.scandir(folder):
        try:
            # Not entry.stat(): on Windows that is the folder's own record, which stays 0 while the file is open.
            total += os.lstat(entry.path).st_size
        except OSError:
            pass  # it was removed meanwhile
    return total


def _oneshot(vm: Vm, req: str, resp: str, *extra: str) -> list[str]:
    default = r"C:\Program Files\vm-agent\vm-agent.exe" if vm.guest_os == "windows" else "/usr/local/bin/vm-agent"
    return [vm.channel.agent_path or default, "oneshot", "-in", _guest_path(vm, req), "-out", _guest_path(vm, resp), "-rm-in", *extra]


class HyperVTools:
    """PowerShell Direct. Windows guests only, and the server must run on the Hyper-V host."""

    base64 = False
    # A fixed script: every value arrives through the environment, so nothing needs quoting.
    SESSION = """
$ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue'
$pw = ConvertTo-SecureString $env:VMMCP_PASS -AsPlainText -Force
$cred = New-Object System.Management.Automation.PSCredential($env:VMMCP_USER, $pw)
$s = New-PSSession -VMName $env:VMMCP_VM -Credential $cred
"""
    DELETE = """
    Invoke-Command -Session $s -ArgumentList $env:VMMCP_GREQ, $env:VMMCP_GRESP -ScriptBlock {
      Remove-Item -LiteralPath $args -Force -ErrorAction SilentlyContinue }
"""
    SCRIPT = (
        SESSION
        + """
try {
  try {
    Copy-Item -ToSession $s -LiteralPath $env:VMMCP_HREQ -Destination $env:VMMCP_GREQ
    $code = Invoke-Command -Session $s -ArgumentList $env:VMMCP_AGENT, $env:VMMCP_GREQ, $env:VMMCP_GRESP -ScriptBlock {
      param($agent, $req, $resp) & $agent oneshot -in $req -out $resp -rm-in 2>$null | Out-Null; $LASTEXITCODE }
    if ($code -ne 0) { throw "vm-agent oneshot exited with $code" }
    $size = Invoke-Command -Session $s -ArgumentList $env:VMMCP_GRESP -ScriptBlock { (Get-Item -LiteralPath $args[0]).Length }
    if ($env:VMMCP_LIMIT -and $size -gt [int64]$env:VMMCP_LIMIT) { throw 'VMMCP-ANSWER-TOO-LARGE' }
    Copy-Item -FromSession $s -LiteralPath $env:VMMCP_GRESP -Destination $env:VMMCP_HRESP
  } finally {"""
        + DELETE
        + """  }
} finally { Remove-PSSession $s }
"""
    )
    # For a script that was killed before its own cleanup: after a timeout, or a cancelled call.
    CLEANUP = SESSION + "try {" + DELETE + "} finally { Remove-PSSession $s }\n"

    def __init__(self, cfg: Config, vm: Vm):
        self.cfg, self.vm = cfg, vm

    async def exchange(self, work: Path, req: str, resp: str, timeout: float, limit: int | None) -> bytes:
        ch = self.vm.channel
        env = {
            "VMMCP_VM": self.vm.ref, "VMMCP_USER": ch.username, "VMMCP_PASS": ch.password,
            "VMMCP_HREQ": str(work / req), "VMMCP_HRESP": str(work / resp),
            "VMMCP_GREQ": _guest_path(self.vm, req), "VMMCP_GRESP": _guest_path(self.vm, resp),
            "VMMCP_AGENT": _oneshot(self.vm, req, resp)[0], "VMMCP_LIMIT": "" if limit is None else str(limit),
        }  # fmt: skip
        argv = [locate.tool(self.cfg, "powershell"), "-NoProfile", "-NonInteractive", "-Command"]
        finished = False  # the script ran to its end, and with it its own cleanup in the guest
        try:
            # The script asks the guest for the size first, so a large answer is refused and deleted
            # without being copied. _copy_out is for a guest that lies about it.
            await _copy_out(procs.run([*argv, self.SCRIPT], timeout=timeout + 60, secrets=self.vm.secrets, env=env), work, limit)
            finished = True
        except AnswerTooLarge:
            raise
        except VmError as e:
            finished = isinstance(e, procs.Exited)
            if limit is not None and "VMMCP-ANSWER-TOO-LARGE" in str(e):
                raise AnswerTooLarge(limit) from None
            raise hyperv_error(e) from None
        finally:
            if not finished:  # killed: for its size, after a timeout, or because the call was cancelled
                with procs.cleanup(90):
                    try:
                        await procs.run([*argv, self.CLEANUP], timeout=60, secrets=self.vm.secrets, env=env)
                    except VmError:
                        pass  # the first error matters more
        return _read_answer(work / resp, limit)


class _CopyRunDelete:
    """Shared order of work for tools that copy, run and delete in separate steps."""

    base64 = False

    def __init__(self, cfg: Config, vm: Vm):
        self.cfg, self.vm = cfg, vm

    async def copy_in(self, work: Path, name: str) -> None: ...
    async def copy_out(self, work: Path, name: str) -> None: ...
    async def run(self, work: Path, argv: list[str], timeout: float) -> None: ...
    async def delete(self, work: Path, name: str) -> None: ...

    async def exchange(self, work: Path, req: str, resp: str, timeout: float, limit: int | None) -> bytes:
        started = False
        try:
            await _first_write(self.vm, lambda: self.copy_in(work, req), lambda argv: self.run(work, argv, 30))
            await self.run(work, _oneshot(self.vm, req, resp), timeout)
            started = True  # the agent has deleted the request file itself
            await _copy_out(self.copy_out(work, resp), work, limit)
            return _read_answer(work / resp, limit)
        finally:
            with procs.cleanup(150):
                for name in [resp] if started else [req, resp]:
                    try:
                        await self.delete(work, name)
                    except VmError:
                        pass  # usually it never existed; the original error matters more


class VMwareTools(_CopyRunDelete):
    """vmrun with VMware Tools. vmrun only takes the guest password on its command line, so other
    users of the host can see it in the process list while a call runs."""

    async def _vmrun(self, timeout: float, *args: str) -> None:
        ch = self.vm.channel
        argv = [locate.tool(self.cfg, "vmrun"), "-T", locate.vmrun_type(self.cfg), "-gu", ch.username, "-gp", ch.password, *args]
        await procs.run(argv, timeout=timeout, secrets=self.vm.secrets)

    async def copy_in(self, work, name):
        await self._vmrun(300, "copyFileFromHostToGuest", self.vm.ref, str(work / name), _guest_path(self.vm, name))

    async def copy_out(self, work, name):
        await self._vmrun(300, "copyFileFromGuestToHost", self.vm.ref, _guest_path(self.vm, name), str(work / name))

    async def run(self, work, argv, timeout):
        await self._vmrun(timeout + 30, "runProgramInGuest", self.vm.ref, *argv)

    async def delete(self, work, name):
        await self._vmrun(60, "deleteFileInGuest", self.vm.ref, _guest_path(self.vm, name))


class VirtualBoxTools(_CopyRunDelete):
    """VBoxManage guestcontrol with Guest Additions.

    Copies name the destination file in full. VirtualBox 7.2 refuses `copyfrom --target-directory`
    into a folder that exists ("already exists and is a directory"). --exe is not used: the first
    argument after -- is the program. `run` exits with 32 plus the program's exit code, which for
    vm-agent oneshot is 0 whenever it wrote its answer. `rm --force` fails as "Invalid option -f",
    so a file that is already gone is an error, which delete's caller ignores.
    """

    async def _vbox(self, work: Path, timeout: float, verb: str, *args: str, started=None) -> None:
        pw = work / "pw"
        if not pw.exists():
            pw.touch(0o600)
            pw.write_text(self.vm.channel.password)
        argv = [locate.tool(self.cfg, "vboxmanage"), "guestcontrol", self.vm.ref, verb]
        argv += ["--username", self.vm.channel.username, "--passwordfile", str(pw), *args]
        await procs.run(argv, timeout=timeout, secrets=self.vm.secrets, started=started)

    async def copy_in(self, work, name):
        await self._vbox(work, 300, "copyto", str(work / name), _guest_path(self.vm, name))

    async def copy_out(self, work, name):
        pids: list[int] = []
        try:
            await self._vbox(work, 300, "copyfrom", _guest_path(self.vm, name), str(work / name), started=pids.append)
        except BaseException:  # stopped for its size, timed out, cancelled or failed
            with procs.cleanup(60):
                await self._end_copy(pids, work / name)
            raise

    async def _end_copy(self, pids: list[int], partial: Path) -> None:
        """The VM's own process writes the file, and goes on after VBoxManage is killed (measured with
        7.2: all 900 MiB arrived). Closing the guest session stops it. VBoxManage names its sessions
        "[PID] VBoxManage Guest Control [VM] - copyfrom"; no guest login is needed to close one. Only
        this copy's session: another call to the same VM may be copying its own answer."""
        for pid in pids:
            name = f"[{pid}] VBoxManage Guest Control *- copyfrom"
            argv = [locate.tool(self.cfg, "vboxmanage"), "guestcontrol", self.vm.ref, "closesession", "--session-name", name]
            try:
                await procs.run(argv, timeout=30)
            except VmError:
                pass  # no session is left: VBoxManage ended by itself
        for _ in range(50):  # Windows refuses to delete the file until the VM's process lets go of it
            if _removed(partial):
                return
            await asyncio.sleep(0.2)

    async def run(self, work, argv, timeout):
        await self._vbox(work, timeout + 30, "run", "--timeout", str(int((timeout + 15) * 1000)), "--", *argv)

    async def delete(self, work, name):
        await self._vbox(work, 60, "rm", _guest_path(self.vm, name))  # 7.2 rejects its own --force


class ProxmoxTools:
    """QEMU guest agent through the Proxmox API, so the server need not run on the Proxmox host.

    file-write takes about 60 KB per call, so larger requests are written in parts and joined.
    file-read returns at most 16 MiB, and older versions damage binary, hence base64.
    """

    base64 = True
    PART = 40_000

    def __init__(self, cfg: Config, vm: Vm):
        self.vm, self.api = vm, ProxmoxApi(vm)

    async def _write(self, name: str, content: str) -> None:
        await self.api.call("POST", "agent/file-write", data={"file": _guest_path(self.vm, name), "content": content})

    async def _run(self, argv: list[str]) -> None:
        if code := await self.api.guest_exec(argv, 30):
            raise VmError(f"{argv[0]} exited with {code}")

    async def _shell(self, command: str) -> None:
        shell = ["cmd.exe", "/d", "/c"] if self.vm.guest_os == "windows" else ["/bin/sh", "-c"]
        if await self.api.guest_exec([*shell, command], 60):
            raise VmError("the guest could not join or delete temporary files")

    async def exchange(self, work: Path, req: str, resp: str, timeout: float, limit: int | None) -> bytes:
        content = (work / req).read_text("ascii")
        parts = [content[i : i + self.PART] for i in range(0, len(content), self.PART)]
        windows = self.vm.guest_os == "windows"
        # Names are random hex and the folder comes from the config; neither comes from the LLM.
        g_req, g_resp = _guest_path(self.vm, req), _guest_path(self.vm, resp)
        try:
            if len(parts) == 1:
                await _first_write(self.vm, lambda: self._write(req, content), self._run)
            else:
                await _first_write(self.vm, lambda: self._write(f"{req}.p00000", parts[0]), self._run)
                for i, part in enumerate(parts[1:], 1):
                    await self._write(f"{req}.p{i:05d}", part)
                await self._shell(f"copy /b {g_req}.p* {g_req}" if windows else f"cat {g_req}.p* > {g_req}")
            code = await self.api.guest_exec(_oneshot(self.vm, req, resp, "-b64"), timeout + 30)
            if code:
                raise VmError(f"vm-agent oneshot exited with {code} in the guest")
            answer = await self.api.call("GET", "agent/file-read", params={"file": g_resp})
            got = answer.get("content") if isinstance(answer, dict) else None
            if not isinstance(got, str):
                raise VmError("the Proxmox API gave no content for the agent's answer")
            if answer.get("truncated"):
                raise VmError("the answer is over the 16 MiB that Proxmox guest tools can return; use the network channel")
            if limit is not None and len(got) > limit:
                raise AnswerTooLarge(limit)
            return got.encode()
        finally:
            with procs.cleanup(90):
                try:
                    await self._shell(f"del /q {g_req}* {g_resp}*" if windows else f"rm -f {g_req}* {g_resp}*")
                except VmError:
                    pass


class KvmTools:
    """QEMU guest agent through libvirt. Binary safe, with no size limit of its own."""

    base64 = False

    def __init__(self, cfg: Config, vm: Vm):
        self.vm, self.virsh = vm, Virsh(cfg, vm)

    async def _run(self, argv: list[str]) -> None:
        if code := await self.virsh.guest_exec(argv, 30):
            raise VmError(f"{argv[0]} exited with {code}")

    async def exchange(self, work: Path, req: str, resp: str, timeout: float, limit: int | None) -> bytes:
        g_req, g_resp = _guest_path(self.vm, req), _guest_path(self.vm, resp)
        try:
            data = (work / req).read_bytes()
            await _first_write(self.vm, lambda: self.virsh.write(g_req, data), self._run)
            code = await self.virsh.guest_exec(_oneshot(self.vm, req, resp), timeout + 30)
            if code:
                raise VmError(f"vm-agent oneshot exited with {code} in the guest")
            return await self.virsh.read(g_resp, limit)
        finally:
            windows = self.vm.guest_os == "windows"
            argv = ["cmd.exe", "/d", "/c", "del", "/q", g_req, g_resp] if windows else ["/bin/rm", "-f", g_req, g_resp]
            with procs.cleanup(60):
                try:
                    await self.virsh.guest_exec(argv, 30)
                except VmError:
                    pass


GUEST_TOOLS = {"hyperv": HyperVTools, "vmware": VMwareTools, "virtualbox": VirtualBoxTools, "proxmox": ProxmoxTools, "kvm": KvmTools}


class _Parsed(io.BytesIO):
    def makefile(self, *_a, **_k):
        return self


def parse_http_response(raw: bytes) -> tuple[int, list[tuple[str, str]], bytes]:
    try:
        r = http.client.HTTPResponse(_Parsed(raw))  # ty: ignore[invalid-argument-type] - it only calls makefile
        r.begin()
        body = r.read()
    except (http.client.HTTPException, ValueError, OSError):
        raise VmError("the agent's answer through guest tools was damaged or incomplete") from None
    # The agent never compresses. httpx would unpack a body that claims to be compressed, to any size.
    if r.getheader("content-encoding", "identity").strip().lower() != "identity":
        raise VmError("the agent compressed its answer, which the protocol does not allow")
    # The body is already de-chunked, so drop headers that describe its transfer.
    return r.status, [(k, v) for k, v in r.getheaders() if k.lower() not in ("transfer-encoding", "content-length")], body


class OneshotTransport(httpx.AsyncBaseTransport):
    """Lets httpx send a request through guest tools instead of a socket."""

    def __init__(self, tools: GuestTools):
        self.tools = tools

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        headers = [(k, v) for k, v in request.headers.raw if k.lower() not in (b"connection", b"transfer-encoding", b"content-length")]
        headers += [(b"Content-Length", str(len(body)).encode()), (b"Connection", b"close")]
        raw = request.method.encode() + b" " + request.url.raw_path + b" HTTP/1.1\r\n"
        raw += b"".join(k + b": " + v + b"\r\n" for k, v in headers) + b"\r\n" + body
        name = f"vmmcp-{rnd.token_hex(12)}"
        # Mode 0700. A file that a platform's process still holds open on Windows must not turn the
        # real error into a bare one: the rest is deleted, the password file first of all.
        with tempfile.TemporaryDirectory(prefix="vmmcp-", ignore_cleanup_errors=True) as tmp:
            work = Path(tmp)
            (work / f"{name}.req").write_bytes(base64.b64encode(raw) if self.tools.base64 else raw)
            timeout = request.extensions.get("timeout", {}).get("read") or 60
            # The answer file holds the HTTP headers too, and base64 makes it a third longer.
            limit = request.extensions.get(MAX_ANSWER)
            if limit is not None:
                limit = (limit * 4 // 3 + 4 if self.tools.base64 else limit) + 64 * 1024
            try:
                answer = await self.tools.exchange(work, f"{name}.req", f"{name}.resp", timeout, limit)
            except AnswerTooLarge:
                raise AnswerTooLarge(request.extensions[MAX_ANSWER]) from None  # name the limit that the config sets
        if self.tools.base64:
            try:
                answer = base64.b64decode(answer)
            except ValueError:
                raise VmError("the agent's answer through guest tools was damaged or incomplete") from None
        status, headers_out, content = parse_http_response(answer)
        return httpx.Response(status, headers=headers_out, content=content)


class GuestToolsChannel:
    one_at_a_time = False

    def __init__(self, cfg: Config, vm: Vm):
        self.tools = GUEST_TOOLS[vm.platform](cfg, vm)

    async def start(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url="http://vm-agent", transport=OneshotTransport(self.tools), trust_env=False)


CHANNELS = {"network": NetworkChannel, "pipe": PipeChannel, "guest_tools": GuestToolsChannel}


def channel_for(cfg: Config, vm: Vm) -> Channel:
    return CHANNELS[vm.channel.type](cfg, vm)
