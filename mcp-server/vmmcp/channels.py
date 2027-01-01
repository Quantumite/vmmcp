"""How requests reach the agent. Every channel carries the same requests.

- network: straight to the agent's address.
- pipe: as frames over a serial port, named pipe or socket (see frames.py).
- guest_tools: each request is a file copied into the guest, handled by "vm-agent oneshot",
  and answered with a file copied back. Both files are deleted.
"""

from __future__ import annotations

import base64
import http.client
import io
import secrets as rnd
import ssl
import tempfile
from pathlib import Path
from typing import Protocol

import httpx

from . import locate, procs
from .config import Config, Vm
from .errors import VmError
from .frames import StreamTransport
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

    async def exchange(self, work: Path, req: str, resp: str, timeout: float) -> bytes:
        """Copy work/req in, run the agent on it, return the answer, delete both guest files."""


def _guest_path(vm: Vm, name: str) -> str:
    windows = vm.guest_os == "windows"
    folder = vm.channel.guest_temp_dir or (r"C:\Windows\Temp" if windows else "/tmp")  # noqa: S108 - a folder in the guest
    return folder.rstrip("\\/") + ("\\" if windows else "/") + name


def _oneshot(vm: Vm, req: str, resp: str, *extra: str) -> list[str]:
    default = r"C:\Program Files\vm-agent\vm-agent.exe" if vm.guest_os == "windows" else "/usr/local/bin/vm-agent"
    return [vm.channel.agent_path or default, "oneshot", "-in", _guest_path(vm, req), "-out", _guest_path(vm, resp), "-rm-in", *extra]


class HyperVTools:
    """PowerShell Direct. Windows guests only, and the server must run on the Hyper-V host."""

    base64 = False
    # A fixed script: every value arrives through the environment, so nothing needs quoting.
    SCRIPT = """
$ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue'
$pw = ConvertTo-SecureString $env:VMMCP_PASS -AsPlainText -Force
$cred = New-Object System.Management.Automation.PSCredential($env:VMMCP_USER, $pw)
$s = New-PSSession -VMName $env:VMMCP_VM -Credential $cred
try {
  try {
    Copy-Item -ToSession $s -LiteralPath $env:VMMCP_HREQ -Destination $env:VMMCP_GREQ
    $code = Invoke-Command -Session $s -ArgumentList $env:VMMCP_AGENT, $env:VMMCP_GREQ, $env:VMMCP_GRESP -ScriptBlock {
      param($agent, $req, $resp) & $agent oneshot -in $req -out $resp -rm-in 2>$null | Out-Null; $LASTEXITCODE }
    if ($code -ne 0) { throw "vm-agent oneshot exited with $code" }
    Copy-Item -FromSession $s -LiteralPath $env:VMMCP_GRESP -Destination $env:VMMCP_HRESP
  } finally {
    Invoke-Command -Session $s -ArgumentList $env:VMMCP_GREQ, $env:VMMCP_GRESP -ScriptBlock {
      Remove-Item -LiteralPath $args -Force -ErrorAction SilentlyContinue }
  }
} finally { Remove-PSSession $s }
"""

    def __init__(self, cfg: Config, vm: Vm):
        self.cfg, self.vm = cfg, vm

    async def exchange(self, work: Path, req: str, resp: str, timeout: float) -> bytes:
        ch = self.vm.channel
        env = {
            "VMMCP_VM": self.vm.ref, "VMMCP_USER": ch.username, "VMMCP_PASS": ch.password,
            "VMMCP_HREQ": str(work / req), "VMMCP_HRESP": str(work / resp),
            "VMMCP_GREQ": _guest_path(self.vm, req), "VMMCP_GRESP": _guest_path(self.vm, resp),
            "VMMCP_AGENT": _oneshot(self.vm, req, resp)[0],
        }  # fmt: skip
        argv = [locate.tool(self.cfg, "powershell"), "-NoProfile", "-NonInteractive", "-Command", self.SCRIPT]
        try:
            await procs.run(argv, timeout=timeout + 60, secrets=self.vm.secrets, env=env)
        except VmError as e:
            raise hyperv_error(e) from None
        return (work / resp).read_bytes()


class _CopyRunDelete:
    """Shared order of work for tools that copy, run and delete in separate steps."""

    base64 = False

    def __init__(self, cfg: Config, vm: Vm):
        self.cfg, self.vm = cfg, vm

    async def copy_in(self, work: Path, name: str) -> None: ...
    async def copy_out(self, work: Path, name: str) -> None: ...
    async def run(self, work: Path, argv: list[str], timeout: float) -> None: ...
    async def delete(self, work: Path, name: str) -> None: ...

    async def exchange(self, work: Path, req: str, resp: str, timeout: float) -> bytes:
        started = False
        try:
            await self.copy_in(work, req)
            await self.run(work, _oneshot(self.vm, req, resp), timeout)
            started = True  # the agent has deleted the request file itself
            await self.copy_out(work, resp)
            return (work / resp).read_bytes()
        finally:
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

    async def _vbox(self, work: Path, timeout: float, verb: str, *args: str) -> None:
        pw = work / "pw"
        if not pw.exists():
            pw.touch(0o600)
            pw.write_text(self.vm.channel.password)
        argv = [locate.tool(self.cfg, "vboxmanage"), "guestcontrol", self.vm.ref, verb]
        argv += ["--username", self.vm.channel.username, "--passwordfile", str(pw), *args]
        await procs.run(argv, timeout=timeout, secrets=self.vm.secrets)

    async def copy_in(self, work, name):
        await self._vbox(work, 300, "copyto", str(work / name), _guest_path(self.vm, name))

    async def copy_out(self, work, name):
        await self._vbox(work, 300, "copyfrom", _guest_path(self.vm, name), str(work / name))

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

    async def _shell(self, command: str) -> None:
        shell = ["cmd.exe", "/d", "/c"] if self.vm.guest_os == "windows" else ["/bin/sh", "-c"]
        if await self.api.guest_exec([*shell, command], 60):
            raise VmError("the guest could not join or delete temporary files")

    async def exchange(self, work: Path, req: str, resp: str, timeout: float) -> bytes:
        content = (work / req).read_text("ascii")
        parts = [content[i : i + self.PART] for i in range(0, len(content), self.PART)]
        windows = self.vm.guest_os == "windows"
        # Names are random hex and the folder comes from the config; neither comes from the LLM.
        g_req, g_resp = _guest_path(self.vm, req), _guest_path(self.vm, resp)
        try:
            if len(parts) == 1:
                await self._write(req, content)
            else:
                for i, part in enumerate(parts):
                    await self._write(f"{req}.p{i:05d}", part)
                await self._shell(f"copy /b {g_req}.p* {g_req}" if windows else f"cat {g_req}.p* > {g_req}")
            code = await self.api.guest_exec(_oneshot(self.vm, req, resp, "-b64"), timeout + 30)
            if code:
                raise VmError(f"vm-agent oneshot exited with {code} in the guest")
            answer = await self.api.call("GET", "agent/file-read", params={"file": g_resp})
            if answer.get("truncated"):
                raise VmError("the answer is over the 16 MiB that Proxmox guest tools can return; use the network channel")
            return answer["content"].encode()
        finally:
            try:
                await self._shell(f"del /q {g_req}* {g_resp}*" if windows else f"rm -f {g_req}* {g_resp}*")
            except VmError:
                pass


class KvmTools:
    """QEMU guest agent through libvirt. Binary safe, with no size limit of its own."""

    base64 = False

    def __init__(self, cfg: Config, vm: Vm):
        self.vm, self.virsh = vm, Virsh(cfg, vm)

    async def exchange(self, work: Path, req: str, resp: str, timeout: float) -> bytes:
        g_req, g_resp = _guest_path(self.vm, req), _guest_path(self.vm, resp)
        try:
            await self.virsh.write(g_req, (work / req).read_bytes())
            code = await self.virsh.guest_exec(_oneshot(self.vm, req, resp), timeout + 30)
            if code:
                raise VmError(f"vm-agent oneshot exited with {code} in the guest")
            return await self.virsh.read(g_resp)
        finally:
            windows = self.vm.guest_os == "windows"
            argv = ["cmd.exe", "/d", "/c", "del", "/q", g_req, g_resp] if windows else ["/bin/rm", "-f", g_req, g_resp]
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
        with tempfile.TemporaryDirectory(prefix="vmmcp-") as tmp:  # mode 0700
            work = Path(tmp)
            (work / f"{name}.req").write_bytes(base64.b64encode(raw) if self.tools.base64 else raw)
            timeout = request.extensions.get("timeout", {}).get("read") or 60
            answer = await self.tools.exchange(work, f"{name}.req", f"{name}.resp", timeout)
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
