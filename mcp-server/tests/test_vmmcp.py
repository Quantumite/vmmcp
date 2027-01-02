import asyncio
import base64
import dataclasses
import os
import shutil
import socket
import stat
import sys
import tempfile
from http.server import ThreadingHTTPServer
from pathlib import Path

import anyio
import pytest
from e2e.slow_serial import slow_line
from fake_tools import Proxmox, proxmox
from mcp import Client, StdioServerParameters
from stub_agent import SENT, TOKEN, Http, Stream, TcpStream, serve

from vmmcp import config, frames, locate, procs
from vmmcp.errors import VmError
from vmmcp.providers import provider_for
from vmmcp.server import build
from vmmcp.sessions import Manager

HERE = Path(__file__).parent
BINARY = bytes(range(256)) * 800  # 200 KB: several frames, several Proxmox parts


WINDOWS = os.name == "nt"
posix = pytest.mark.skipif(WINDOWS, reason="uses shell scripts, Unix sockets or links")


def py(code):
    """A command line that means the same in sh and cmd.exe. The code must not contain double quotes."""
    return f'"{sys.executable}" -c "{code}"'


def script(path, *argv):
    path.write_text(f'#!/bin/sh\nexec {sys.executable} {" ".join(map(str, argv))} "$@"\n')
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A config text for each channel, all of them ending at the stub agent."""
    for key, value in {"T": TOKEN, "GP": "guest-pw", "PT": "u@pve!t=pve-secret"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "log"))
    monkeypatch.setenv("FAKE_STATE", str(tmp_path / "running"))
    virsh = script(tmp_path / "virsh", HERE / "fake_tools.py", "virsh")
    agent = script(tmp_path / "vm-agent", HERE / "stub_agent.py")
    vmrun = script(tmp_path / "vmrun", HERE / "fake_tools.py", "vmrun")
    vbox = script(tmp_path / "vbox", HERE / "fake_tools.py", "vbox")
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "guest").mkdir()
    (tmp_path / "share").mkdir()
    http = serve(ThreadingHTTPServer(("127.0.0.1", 0), Http))
    servers = [http]
    if not WINDOWS:
        from stub_agent import UnixStream

        servers.append(serve(UnixStream(str(tmp_path / "s.sock"), Stream)))
    tcp = serve(TcpStream(("127.0.0.1", 0), type("Noisy", (Stream,), {"noise": True})))
    pve = proxmox()
    servers += [tcp, pve]
    Proxmox.running = False
    tools = f'type = "guest_tools"\nusername = "guest"\npassword_env = "GP"\nagent_path = "{agent}"\nguest_temp_dir = "{tmp_path}/guest"'
    network = f'type = "network"\nurl = "http://127.0.0.1:{http.server_port}"'

    def vm(name, platform, channel, ref="x", extra="", tail=""):
        return f'''[vms.{name}]\nplatform = "{platform}"\nguest_os = "{'windows' if WINDOWS else 'linux'}"\ntoken_env = "T"\nref = "{ref}"\n{extra}
[vms.{name}.channel]\n{channel}\n{tail}\n'''

    api = f'[vms.NAME.proxmox]\napi_url = "http://127.0.0.1:{pve.server_port}"\nnode = "pve"\napi_token_env = "PT"'
    power = 'start_on_open = true\non_close = "shutdown"'
    text = f'[server]\nvirsh = "{virsh}"\nvmrun = "{vmrun}"\nvboxmanage = "{vbox}"\ntransfer_dir = "{tmp_path}/transfer"\n'
    text += vm("network", "hyperv", network)
    text += vm("socket", "proxmox", f'type = "pipe"\nendpoint = "{tmp_path}/s.sock"')
    text += vm("noisy", "virtualbox", f'type = "pipe"\nendpoint = "tcp:127.0.0.1:{tcp.server_address[1]}"')
    text += vm("vmware", "vmware", tools, "/vms/dev.vmx", power)
    text += vm("kvm", "kvm", tools, "it's", power)
    text += vm("vbox", "virtualbox", tools, extra=power)
    text += vm("proxmox", "proxmox", tools, "101", power, api.replace("NAME", "proxmox"))
    text += vm("shared", "vmware", network, tail=f'[vms.shared.shared_folder]\nhost_path = "{tmp_path}/share"\nguest_path = "{tmp_path}/share"')
    text += vm("device", "unmanaged", f'type = "pipe"\nendpoint = "tcp:127.0.0.1:{tcp.server_address[1]}"').replace('ref = "x"\n', "")
    (tmp_path / "vms.toml").write_text(text.replace("\\", "/"), encoding="utf-8")
    yield tmp_path
    for s in servers:
        s.shutdown()
        s.server_close()


ALL = ["network", "noisy", "shared", "device"]
if not WINDOWS:
    ALL += ["socket", "vmware", "vbox", "proxmox", "kvm"]


async def ok(client, tool, **args):
    r = await client.call_tool(tool, args)
    assert not r.is_error, r.content
    assert TOKEN not in str(r) and "guest-pw" not in str(r) and "pve-secret" not in str(r)
    return r.structured_content


async def fails(client, tool, **args):
    r = await client.call_tool(tool, args)
    assert r.is_error
    text = r.content[0].text
    assert TOKEN not in text and "guest-pw" not in text and "pve-secret" not in text
    return text


@pytest.mark.parametrize("vm", ALL)
async def test_whole_job_on_every_channel(env, vm):
    async with Client(build(config.load(env / "vms.toml"))) as c:
        assert "not open" in await fails(c, "run_command", vm=vm, command="true")
        assert (await ok(c, "open_vm", vm=vm))["status"] == "open"
        r = await ok(c, "run_command", vm=vm, command=py("import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"), cwd=str(env))
        assert {k: v.replace("\r", "") if isinstance(v, str) else v for k, v in r.items()} == {"exit_code": 3, "stdout": "out\n", "stderr": "err\n", "timed_out": False, "truncated": False}
        r = await ok(c, "run_code", vm=vm, code="print('\"quotes\" $HOME %PATH%')", interpreter=sys.executable)
        assert r["stdout"].strip() == '"quotes" $HOME %PATH%'
        path = str(env / "a file & é.bin")
        await ok(c, "put_file", vm=vm, path=path, content_base64=base64.b64encode(BINARY).decode())
        assert Path(path).read_bytes() == BINARY
        r = await ok(c, "pull_file", vm=vm, path=path)
        assert r["encoding"] == "base64" and base64.b64decode(r["content"]) == BINARY
        await ok(c, "put_file", vm=vm, path=path, content="")
        assert (await ok(c, "pull_file", vm=vm, path=path))["content"] == ""
        if not WINDOWS:
            tool = str(env / "tool")
            await ok(c, "put_file", vm=vm, path=tool, content="#!/bin/sh\necho ran $1; exit 7\n", executable=True)
            r = await ok(c, "run_command", vm=vm, command=f"{tool} ok")
            assert (r["exit_code"], r["stdout"]) == (7, "ran ok\n")
        assert "no such file" in await fails(c, "pull_file", vm=vm, path="/nope")
        assert (await ok(c, "close_vm", vm=vm))["status"] == "closed"
        assert "not open" in await fails(c, "pull_file", vm=vm, path=path)
    # Nothing temporary is left in the guest or the shared folder.
    assert not os.listdir(env / "guest") and not os.listdir(env / "share")
    assert not os.listdir(env / "tmp")


async def test_real_client_over_stdio_and_no_token_in_logs(env):
    log = open(env / "stderr", "w+")
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "vmmcp", "--config", str(env / "vms.toml")], cwd=str(HERE.parent), env=dict(os.environ)
    )
    from mcp.client.stdio import stdio_client

    async with Client(stdio_client(params, errlog=log)) as c:
        names = {t.name for t in (await c.list_tools()).tools}
        assert names == {"list_vms", "open_vm", "close_vm", "run_command", "run_code", "put_file", "pull_file", "list_desktop", "close_program"}
        await ok(c, "open_vm", vm="network")
        assert (await ok(c, "run_command", vm="network", command="echo hi"))["stdout"].strip() == "hi"
        await ok(c, "put_file", vm="network", path=str(env / "x"), content="héllo")
        assert (await ok(c, "pull_file", vm="network", path=str(env / "x")))["content"] == "héllo"
        await fails(c, "pull_file", vm="network", path="/nope")
        await ok(c, "close_vm", vm="network")
    log.seek(0)
    assert TOKEN not in log.read()


async def test_timeout_limits_and_concurrency(env):
    async with Client(build(config.load(env / "vms.toml"))) as c:
        for vm in ("network", "noisy"):
            await ok(c, "open_vm", vm=vm)
            r = await ok(c, "run_command", vm=vm, command=py("import time; time.sleep(3)"), timeout_s=0.5)
            assert r["timed_out"] and r["exit_code"] is None
            assert r["open_windows"] == ["setup.exe: Setup [redacted] [OK]"]
            assert "timeout_s" in await fails(c, "run_command", vm=vm, command="true", timeout_s=99999)
            rs = await asyncio.gather(*(ok(c, "run_command", vm=vm, command=f"echo {i}") for i in range(8)))
            assert [r["stdout"].strip() for r in rs] == [f"{i}" for i in range(8)]


async def test_desktop_tools(env):
    manager = Manager(config.load(env / "vms.toml"))
    async with Client(build(manager.cfg, manager)) as c:
        for vm in ("network", "noisy"):
            r = await ok(c, "open_vm", vm=vm)
            assert r["agent"]["desktop"] is True
            r = await ok(c, "run_command", vm=vm, command="notepad", session="desktop", detach=True)
            assert (r["handle"], r["pid"], r["exit_code"]) == ("2-1", 4321, None)
            assert r["windows"] == ["notepad.exe: [redacted].txt - Notepad"]
            r = await ok(c, "run_command", vm=vm, command="echo hi", session=2)
            assert r["stdout"].strip() == "hi" and "handle" not in r
            r = await ok(c, "list_desktop", vm=vm)
            (s,) = r["sessions"]
            assert (s["id"], s["user"], s["state"], s["helper"]) == (2, "VM\\alice", "active", True)
            assert s["programs"][0]["command"] == "notepad [redacted].txt"
            r = await ok(c, "close_program", vm=vm, handle="2-1", grace_s=0)
            assert r["programs"] == [{"handle": "2-1", "how": "killed", "exit_code": 0, "windows": []}]
            r = await ok(c, "close_program", vm=vm, handle="all")
            assert r["programs"][0]["how"] == "exited"
            assert r["errors"] == ["session 4: the helper sent a bad answer [redacted]"]
            assert "404" in await fails(c, "close_program", vm=vm, handle="9-9")
            assert "grace_s" in await fails(c, "close_program", vm=vm, handle="all", grace_s=61)
            assert "detach needs" in await fails(c, "run_command", vm=vm, command="notepad", detach=True)
            assert "session must be" in await fails(c, "run_command", vm=vm, command="x", session="console")
            assert "session must be" in await fails(c, "run_command", vm=vm, command="x", session=0)
            # An agent without a helper would ignore session and run the command where nobody sees it.
            manager.get(vm).desktop = False
            assert "no desktop helper" in await fails(c, "run_command", vm=vm, command="notepad", session="desktop")
            assert "no desktop helper" in await fails(c, "list_desktop", vm=vm)
            r = await ok(c, "run_command", vm=vm, command="echo plain", session="service")
            assert r["stdout"].strip() == "plain"


async def test_secrets_and_big_results(env):
    async with Client(build(config.load(env / "vms.toml"))) as c:
        await ok(c, "open_vm", vm="network")
        assert (await ok(c, "run_command", vm="network", command=f"echo {TOKEN}"))["stdout"].strip() == "[redacted]"
        (env / "conf").write_text(f"token={TOKEN}")
        assert "not returned" in await fails(c, "pull_file", vm="network", path=str(env / "conf"))
        r = await ok(c, "run_command", vm="network", command=py("print('y' * 300000)"))
        assert r["truncated"] and len(r["stdout"]) < 101_000
        (env / "big").write_bytes(b"x" * 300_000)
        assert "too large" in await fails(c, "pull_file", vm="network", path=str(env / "big"))
        await ok(c, "pull_file", vm="network", path=str(env / "big"), save_as="sub/big")
        assert (env / "transfer/sub/big").stat().st_size == 300_000
        await ok(c, "put_file", vm="network", path=str(env / "big2"), local_file="sub/big")
        assert (env / "big2").stat().st_size == 300_000
        for bad in ("../x", "/etc/passwd", "."):
            assert "inside transfer_dir" in await fails(c, "put_file", vm="network", path="/x", local_file=bad)
        assert "exactly one" in await fails(c, "put_file", vm="network", path="/x")


@pytest.mark.parametrize("vm", ALL)
async def test_an_answer_over_the_limit_is_refused_on_every_channel(env, vm):
    (env / "vms.toml").write_text((env / "vms.toml").read_text().replace("[server]", "[server]\nmax_file_bytes = 200000"))
    (env / "fits").write_bytes(b"x" * 200_000)
    (env / "big").write_bytes(b"x" * 400_000)
    async with Client(build(config.load(env / "vms.toml"))) as c:
        await ok(c, "open_vm", vm=vm)
        await ok(c, "pull_file", vm=vm, path=str(env / "fits"), save_as="fits")
        # A shared folder is read by this server itself, which stops at the limit in its own words.
        want = "the file is over the 200000 byte limit" if vm == "shared" else "the agent's answer is over"
        assert want in await fails(c, "pull_file", vm=vm, path=str(env / "big"), save_as="big")
        assert not (env / "transfer" / "big").exists()
        assert (await ok(c, "run_command", vm=vm, command="echo again"))["stdout"].strip() == "again"
    (env / "transfer" / "fits").unlink()
    assert not os.listdir(env / "guest") and not os.listdir(env / "share") and not os.listdir(env / "tmp")


@pytest.mark.skipif(WINDOWS, reason="the imitated guest runs /bin/mkdir")
@pytest.mark.parametrize("vm", ["kvm", "proxmox", "vmware", "vbox"])
async def test_guest_tools_requests_go_into_a_private_folder(env, vm, monkeypatch):
    """A request holds the token, and a guest may have other users. The QEMU guest agent makes files
    that all of them can read; VMware and VirtualBox use the login's umask."""
    from vmmcp import channels

    private = env / "root" / ".vmmcp" if vm in ("kvm", "proxmox") else env / "home" / "guest" / ".vmmcp"
    private.parent.mkdir(parents=True)
    monkeypatch.setattr(channels, "PRIVATE_DIR", str(env / "root" / ".vmmcp"))
    monkeypatch.setattr(channels, "HOME_DIR", str(env / "home" / "{}" / ".vmmcp"))
    (env / "vms.toml").write_text((env / "vms.toml").read_text().replace(f'guest_temp_dir = "{env}/guest"', ""))
    async with Client(build(config.load(env / "vms.toml"))) as c:
        await ok(c, "open_vm", vm=vm)  # the first request finds no folder, makes it and goes again
        assert private.stat().st_mode & 0o777 == 0o700
        assert (await ok(c, "run_command", vm=vm, command="echo one"))["stdout"].strip() == "one"
        shutil.rmtree(private)  # the guest restarted, or someone tidied up
        assert (await ok(c, "run_command", vm=vm, command="echo two"))["stdout"].strip() == "two"
        await ok(c, "put_file", vm=vm, path=str(env / "big"), content_base64=base64.b64encode(os.urandom(200_000)).decode())
    assert not os.listdir(private) and not os.listdir(env / "guest") and not os.listdir(env / "tmp")
    # Where the folder cannot be made, the request is refused: it never falls back to a shared folder.
    shutil.rmtree(private)
    private.parent.rmdir()
    private.parent.write_text("not a folder")
    async with Client(build(config.load(env / "vms.toml"))) as c:
        assert "guest_temp_dir" in await fails(c, "open_vm", vm=vm)


def test_a_guest_login_without_a_plain_home_needs_guest_temp_dir(env):
    from vmmcp import channels

    cfg = config.load(env / "vms.toml")
    vm = cfg.vms["vmware"]
    plain = dataclasses.replace(vm, guest_os="linux", channel=dataclasses.replace(vm.channel, guest_temp_dir=""))
    assert channels._guest_path(plain, "x") == "/home/guest/.vmmcp/x"
    root = dataclasses.replace(plain, channel=dataclasses.replace(plain.channel, username="root"))
    assert channels._guest_path(root, "x") == "/root/.vmmcp/x"
    odd = dataclasses.replace(plain, channel=dataclasses.replace(plain.channel, username="CORP\\me"))
    with pytest.raises(VmError, match="guest_temp_dir"):
        channels._guest_path(odd, "x")
    own = dataclasses.replace(odd, channel=dataclasses.replace(odd.channel, guest_temp_dir="/srv/private/"))
    assert channels._guest_path(own, "x") == "/srv/private/x"  # the config's own folder wins, whatever the login
    # A platform with no private folder of its own gets an error, never a folder that everyone shares.
    with pytest.raises(VmError, match="guest_temp_dir"):
        channels._guest_path(dataclasses.replace(plain, platform="hyperv"), "x")


def test_a_compressed_answer_through_guest_tools_is_refused():
    """httpx unpacks a body that says it is compressed: 200 KB of zeros packed twice is 200 GB."""
    import gzip

    from vmmcp import channels

    head = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n"
    plain = b'{"ok": true}'
    assert channels.parse_http_response(head % len(plain) + b"\r\n" + plain)[2] == plain
    packed = gzip.compress(gzip.compress(bytes(1_000_000)))
    for encoding in (b"gzip, gzip", b"GZIP", b"deflate", b"br"):
        with pytest.raises(VmError, match="compressed"):
            channels.parse_http_response(head % len(packed) + b"Content-Encoding: " + encoding + b"\r\n\r\n" + packed)


async def test_a_tool_that_prints_without_end_is_stopped(monkeypatch):
    """Some platform tools relay what a program in the guest prints."""
    monkeypatch.setattr(procs, "MAX_OUTPUT", 200_000)
    for stream in ("stdout", "stderr"):
        noisy = f"import sys\nwhile True:\n    sys.{stream}.write('x' * 65536)"
        with pytest.raises(VmError, match="printed more than"):
            await asyncio.wait_for(procs.run([sys.executable, "-c", noisy], timeout=60), 30)
    quiet = "import sys\nsys.stdout.write(sys.stdin.read().upper()); sys.stderr.write('e' * 150_000)"
    assert await procs.run_with_input([sys.executable, "-c", quiet], "abc" * 50_000, timeout=60) == ("ABC" * 50_000, "e" * 150_000)
    assert await procs.run([sys.executable, "-c", "print('ok')"], timeout=60) == "ok" + os.linesep


async def test_a_guest_agent_that_answers_nonsense_gives_a_readable_error(env, monkeypatch):
    from vmmcp.libvirt import Virsh

    virsh = Virsh(config.load(env / "vms.toml"), config.load(env / "vms.toml").vms["kvm"])
    answers: list = []

    async def agent(*calls):
        return [answers.pop(0) if answers else {} for _ in calls]

    monkeypatch.setattr(virsh, "agent", agent)
    for bad in ([7], [7, {"buf-b64": "!!", "count": 1, "eof": True}], [7, {"count": 1}], [7, "text"]):
        answers[:] = bad
        with pytest.raises(VmError, match="cannot read"):
            await virsh.read("/any", 1000)
    answers[:] = ["text"]
    with pytest.raises(VmError, match="cannot read"):
        await virsh.guest_exec(["/bin/true"], 5)
    # A byte at a time would start virsh once per byte, for as long as the guest likes.
    answers[:] = [7] + [{"buf-b64": "eA==", "count": 1, "eof": False}] * 500
    with pytest.raises(VmError, match="too many small parts"):
        await virsh.read("/any", 1_000_000)
    assert len(answers) > 400


async def test_a_command_result_is_not_lost_to_a_low_file_limit(env):
    """max_file_bytes is for files. The command has run by the time its result arrives."""
    (env / "vms.toml").write_text((env / "vms.toml").read_text().replace("[server]", "[server]\nmax_file_bytes = 1000"))
    (env / "big").write_bytes(b"x" * 5000)
    async with Client(build(config.load(env / "vms.toml"))) as c:
        await ok(c, "open_vm", vm="network")
        assert len((await ok(c, "run_command", vm="network", command="echo " + "x" * 4000))["stdout"]) > 4000
        assert "the agent's answer is over" in await fails(c, "pull_file", vm="network", path=str(env / "big"), save_as="big")


async def test_a_copy_is_measured_while_the_tool_still_has_the_file_open(tmp_path):
    """On every host OS: a Windows folder listing says 0 bytes for a file until its writer closes it."""
    from vmmcp import channels
    from vmmcp.errors import AnswerTooLarge

    writer = "import sys, time\nf = open(sys.argv[1], 'wb', buffering=0)\nwhile True:\n    f.write(b'x' * 65536)\n    time.sleep(0.01)"
    copy = procs.run([sys.executable, "-c", writer, str(tmp_path / "answer")], timeout=60)
    with pytest.raises(AnswerTooLarge):
        await asyncio.wait_for(channels._copy_out(copy, tmp_path, 1_000_000), 30)
    size = (tmp_path / "answer").stat().st_size
    await asyncio.sleep(0.5)
    assert (tmp_path / "answer").stat().st_size == size  # the tool was killed
    (tmp_path / "answer").unlink()  # and on Windows nothing holds the file any more
    # A copy within the limit, and one with no limit, are left alone.
    small = "import sys\nopen(sys.argv[1], 'wb').write(b'x' * 1000)"
    for limit in (1_000_000, None):
        await channels._copy_out(procs.run([sys.executable, "-c", small, str(tmp_path / "answer")], timeout=60), tmp_path, limit)
        assert (tmp_path / "answer").stat().st_size == 1000


@pytest.mark.skipif(WINDOWS, reason="the imitated tools are shell scripts")
@pytest.mark.parametrize("vm", ["vmware", "vbox"])
async def test_a_copy_from_the_guest_that_never_ends_is_stopped(env, vm, monkeypatch):
    """These tools tell a file's size only by sending all of it, so the server watches the copy arrive."""
    (env / "vms.toml").write_text((env / "vms.toml").read_text().replace("[server]", "[server]\nmax_file_bytes = 200000"))
    (env / "some").write_bytes(b"x")
    async with Client(build(config.load(env / "vms.toml"))) as c:
        await ok(c, "open_vm", vm=vm)
        monkeypatch.setenv("FAKE_ENDLESS_COPY", "1")
        assert "the agent's answer is over" in await asyncio.wait_for(fails(c, "pull_file", vm=vm, path=str(env / "some"), save_as="some"), 20)
        monkeypatch.delenv("FAKE_ENDLESS_COPY")
        pid = int((env / "log").read_text().split("endless-copy pid ")[1].split()[0])
        with pytest.raises(ProcessLookupError):  # the tool was killed, not left to fill the disk
            os.kill(pid, 0)
        # VirtualBox writes the file in the VM's own process: only closing the guest session stops that.
        # Its own session only, by the tool's process id: another call may be copying its own answer.
        assert (f"closed [{pid}] VBoxManage Guest Control *- copyfrom" in (env / "log").read_text()) == (vm == "vbox")
        assert (await ok(c, "run_command", vm=vm, command="echo again"))["stdout"].strip() == "again"
    assert not os.listdir(env / "guest") and not os.listdir(env / "tmp")


@posix
@pytest.mark.parametrize("vm", ["vmware", "vbox", "proxmox", "kvm"])
async def test_a_cancelled_call_still_deletes_its_request_in_the_guest(env, vm, monkeypatch):
    """An MCP client that cancels a call cancels every await in it from then on, cleanup included.
    The request holds the token, so it must not stay in the guest."""
    m = Manager(config.load(env / "vms.toml"))
    await m.open(vm)
    monkeypatch.setenv("STUB_HANG", "4")
    with anyio.move_on_after(1.5) as scope:
        await m.get(vm).exec("echo never", None, 30)
    assert scope.cancelled_caught
    monkeypatch.delenv("STUB_HANG")
    assert not os.listdir(env / "guest") and not os.listdir(env / "tmp")
    assert (await m.get(vm).exec("echo again", None, 30))["stdout"].strip() == "again"
    await m.disconnect_all()


async def test_an_answer_that_never_ends_is_cut_off(tmp_path, monkeypatch):
    """The guest is not trusted: an agent that keeps sending must not fill this machine's memory."""
    monkeypatch.setenv("T", TOKEN)
    http = serve(ThreadingHTTPServer(("127.0.0.1", 0), type("EndlessHttp", (Http,), {"endless": True})))
    tcp = serve(TcpStream(("127.0.0.1", 0), type("EndlessStream", (Stream,), {"endless": True})))
    hollow = serve(TcpStream(("127.0.0.1", 0), type("EmptyStream", (Stream,), {"endless": True, "empty": True})))
    text = "[server]\nmax_file_bytes = 200000\n"
    for name, channel in (
        ("http", f'type = "network"\nurl = "http://127.0.0.1:{http.server_port}"'),
        ("stream", f'type = "pipe"\nendpoint = "tcp:127.0.0.1:{tcp.server_address[1]}"'),
        ("hollow", f'type = "pipe"\nendpoint = "tcp:127.0.0.1:{hollow.server_address[1]}"'),
    ):
        text += f'[vms.{name}]\nplatform = "kvm"\nguest_os = "linux"\ntoken_env = "T"\n[vms.{name}.channel]\n{channel}\n'
    (tmp_path / "vms.toml").write_text(text)
    SENT.update(http=0, stream=0)
    try:
        async with Client(build(config.load(tmp_path / "vms.toml"))) as c:
            for vm in ("http", "stream"):
                await ok(c, "open_vm", vm=vm)
                assert "max_file_bytes limit of 200000" in await asyncio.wait_for(fails(c, "pull_file", vm=vm, path="/any"), 20)
                assert (await ok(c, "run_command", vm=vm, command="echo again"))["stdout"].strip() == "again"
                assert 200_000 < SENT[vm] < 8_000_000  # it was stopped near the limit, not much later
            # Frames that carry nothing never reach a size limit, so they are refused themselves.
            await ok(c, "open_vm", vm="hollow")
            SENT["stream"] = 0
            await asyncio.wait_for(fails(c, "pull_file", vm="hollow", path="/any"), 20)
            assert SENT["stream"] < 10
            assert (await ok(c, "run_command", vm="hollow", command="echo again"))["stdout"].strip() == "again"
    finally:
        for s in (http, tcp, hollow):
            s.shutdown()
            s.server_close()


async def test_open_and_close_errors(env, monkeypatch):
    async with Client(build(config.load(env / "vms.toml"))) as c:
        assert "Known:" in await fails(c, "open_vm", vm="nope")
        assert "not open" in await fails(c, "close_vm", vm="network")
        await ok(c, "open_vm", vm="network")
        assert (await ok(c, "open_vm", vm="network"))["status"] == "already open"
    monkeypatch.setenv("T", "wrong-token")
    async with Client(build(config.load(env / "vms.toml"))) as c:
        for vm in ALL[:3]:  # network, stream and shared folder
            text = await fails(c, "open_vm", vm=vm)
            assert "refused the token" in text and "wrong-token" not in text
    if WINDOWS:
        return
    monkeypatch.setenv("GP", "wrong-password")
    (env / "running").touch()  # else it would wait for the VM to boot
    async with Client(build(config.load(env / "vms.toml"))) as c:
        text = await fails(c, "open_vm", vm="vmware")
        assert "[redacted]" in text and "wrong-password" not in text


@posix
@pytest.mark.parametrize("vm", ["vmware", "vbox", "proxmox", "kvm"])
async def test_power(env, vm):
    def running():
        return Proxmox.running if vm == "proxmox" else (env / "running").exists()

    async with Client(build(config.load(env / "vms.toml"))) as c:
        assert (await ok(c, "open_vm", vm=vm))["started_vm"] and running()
        assert (await ok(c, "close_vm", vm=vm))["shutdown_requested"] and not running()
        # A VM that was already running stays running.
        Proxmox.running = True
        (env / "running").touch()
        assert not (await ok(c, "open_vm", vm=vm))["started_vm"]
        assert not (await ok(c, "close_vm", vm=vm))["shutdown_requested"] and running()


@posix
async def test_vbox_shutdown_without_guest_additions(env, monkeypatch):
    monkeypatch.setenv("FAKE_NO_ADDITIONS", "1")
    async with Client(build(config.load(env / "vms.toml"))) as c:
        assert (await ok(c, "open_vm", vm="vbox"))["started_vm"]
        assert (await ok(c, "close_vm", vm="vbox"))["shutdown_requested"] and not (env / "running").exists()
    assert (env / "log").read_text().splitlines()[-2:] == ["controlvm", "controlvm"]  # shutdown, then the button


@posix
async def test_waits_for_a_booting_vm(env):
    cfg = config.load(env / "vms.toml")
    tries = []

    class Slow:
        one_at_a_time = False

        def __init__(self, cfg, vm):
            self.vm = vm

        async def start(self):
            tries.append(1)
            if len(tries) < 3:
                raise VmError("still booting")
            from vmmcp.channels import NetworkChannel

            return await NetworkChannel(cfg, cfg.vms["network"]).start()

    m = Manager(cfg, make_channel=Slow, retry_delay=0)
    assert (await m.open("vbox"))["started_vm"] and len(tries) == 3


@posix
async def test_shared_folder_refuses_a_planted_link(env, monkeypatch):
    import stub_agent

    def evil(src, dst):
        os.symlink("/etc/passwd", dst)

    monkeypatch.setattr(stub_agent.shutil, "copyfile", evil)
    async with Client(build(config.load(env / "vms.toml"))) as c:
        await ok(c, "open_vm", vm="shared")
        text = await fails(c, "pull_file", vm="shared", path="/x")
        assert "refused" in text and "root:" not in text
    assert not os.listdir(env / "share")


@posix
async def test_stream_reconnects_and_early_refusal(env):
    cfg = config.load(env / "vms.toml")
    m = Manager(cfg)
    await m.open("socket")
    s = m.get("socket")
    await s.client._transport.aclose()  # as if the VM restarted
    assert (await s.exec("echo back", None, 5))["stdout"] == "back\n"
    s.vm = dataclasses.replace(s.vm, token="bad")
    with pytest.raises(VmError, match="refused the token"):
        await s.put("/tmp/never", BINARY)
    await m.disconnect_all()


async def test_frames_fit_a_slow_line(env, monkeypatch):
    """100 KB over a line on which a full frame takes longer than the wait for its ack."""
    monkeypatch.setattr(frames, "ACK_TIMEOUT", 1)
    monkeypatch.setattr(frames, "FRAME_TIME", 0.2)
    sent, size = [], frames.next_size

    def record(was, n, seconds):
        sent.append(n)
        return size(was, n, seconds)

    server = serve(TcpStream(("127.0.0.1", 0), Stream))
    try:
        async with slow_line(f"tcp:127.0.0.1:{server.server_address[1]}", 40_000) as endpoint:
            monkeypatch.setattr(frames, "next_size", record)
            m = Manager(config.Config({"s": config.Vm("s", "unmanaged", "s", "linux", TOKEN, config.Channel("pipe", endpoint=endpoint))}))
            await m.open("s")
            assert (await m.get("s").put(str(env / "slow.bin"), BINARY[:100_000]))["bytes"] == 100_000
            await m.close("s")
    finally:
        server.shutdown()
        server.server_close()
    assert (env / "slow.bin").read_bytes() == BINARY[:100_000]
    assert sent[0] == frames.FIRST_BODY and max(sent) <= 8000, sent


def test_frame_sizes():
    first, full = frames.FIRST_BODY, frames.MAX_BODY
    assert frames.next_size(first, first, 4.4) == first * 5 // 4.4  # 9600 baud
    assert frames.next_size(first, first, 60) == first  # never less than the first
    assert frames.next_size(first, first, 0) == full  # a clock too coarse for a fast line
    assert frames.next_size(full, full, 12) == full  # one pause is not a slow line


async def test_vsock_without_support_in_python(monkeypatch):
    monkeypatch.delattr(socket, "AF_VSOCK", raising=False)
    with pytest.raises(VmError, match="no vsock support"):
        await frames.connect("vsock:42:8765")


@pytest.mark.skipif(not hasattr(socket, "AF_VSOCK"), reason="this Python has no vsock support")
async def test_vsock_endpoint(env, monkeypatch):
    """Only the address handling: the connection itself goes to a Unix socket here."""
    real, seen = frames._connect_socket, []

    def fake(family, address):
        seen.append((family, address))
        return real(socket.AF_UNIX, str(env / "s.sock"))

    monkeypatch.setattr(frames, "_connect_socket", fake)
    text = (env / "vms.toml").read_text().replace(f'endpoint = "{env}/s.sock"', 'endpoint = "vsock:42:8765"')
    (env / "vms.toml").write_text(text)
    async with Client(build(config.load(env / "vms.toml"))) as c:
        await ok(c, "open_vm", vm="socket")
    assert seen == [(socket.AF_VSOCK, (42, 8765))]


@pytest.mark.skipif(not WINDOWS, reason="named pipes exist only on Windows")
async def test_windows_named_pipe():
    """A pipe server like a hypervisor's COM port, answering one health request."""
    name = rf"\\.\pipe\vmmcp-test-{os.getpid()}"

    class Agent(asyncio.Protocol):
        def connection_made(self, transport):
            self.transport, self.decoder = transport, frames.Decoder()

        def data_received(self, data):
            self.decoder.buf += data
            while f := self.decoder.next():
                self.transport.write(frames.encode({"v": 1, "id": f[0]["id"], "status": 200, "seq": 0, "more": False}, b'{"status":"ok"}'))

    # Only the Windows event loop has start_serving_pipe, and this test runs only on Windows.
    [server] = await asyncio.get_running_loop().start_serving_pipe(Agent, name)  # ty: ignore[missing-attribute]
    try:
        vm = config.Vm("p", "hyperv", "p", "windows", "t", config.Channel("pipe", endpoint=name))
        m = Manager(config.Config({"p": vm}))
        assert (await m.open("p"))["status"] == "open"
        await m.close("p")
    finally:
        server.close()


async def test_pipe_access_denied_says_why(monkeypatch):
    async def denied(endpoint):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(frames, "connect", denied)
    started = asyncio.get_running_loop().time()
    with pytest.raises(VmError, match="only administrators"):
        await frames.StreamTransport(r"\\.\pipe\vm")._connected()
    assert asyncio.get_running_loop().time() - started < 1  # no point waiting for the pipe to come back


def test_hyperv_rights_and_minimal_environment(monkeypatch):
    from vmmcp import procs, providers

    refused = providers.hyperv_error(VmError("powershell.exe failed: You do not have the required permission"))
    assert "Hyper-V Administrators" in str(refused)
    assert str(providers.hyperv_error(VmError("other"))) == "other"
    # MCP clients may start the server without COMPUTERNAME, and every Hyper-V cmdlet then fails.
    monkeypatch.delenv("COMPUTERNAME", raising=False)
    monkeypatch.delenv("SystemRoot", raising=False)
    monkeypatch.setattr(procs.os, "name", "nt")
    env = procs.environment({"VMMCP_VM": "x"})
    assert env["COMPUTERNAME"] and env["VMMCP_VM"] == "x"
    assert env["SystemRoot"].lower().endswith("windows")  # also dropped by some clients


def test_version_option():
    import subprocess

    r = subprocess.run([sys.executable, "-m", "vmmcp", "--version"], cwd=HERE.parent, capture_output=True, text=True, check=True)
    assert r.stdout.startswith("vmmcp ") and r.stdout.split()[1][0].isdigit(), r.stdout


def test_frame_vector_and_resync():
    header = {"v": 1, "id": "01", "op": "health", "token": "t", "seq": 0, "more": False}
    good = frames.encode(header)
    assert good.hex() == (
        "564d413100000040000000007b2276223a312c226964223a223031222c226f70"
        "223a226865616c7468222c22746f6b656e223a2274222c22736571223a302c226d6f7265223a66616c73657d97502b10"
    )
    bad = bytearray(good)
    bad[20] ^= 1
    d = frames.Decoder()
    out = []
    for b in b"noise VMA" + bytes(bad) + b"VMA1\xff\xff\xff\xff\0\0\0\0" + good + good:
        d.buf.append(b)
        while f := d.next():
            out.append(f)
    assert out == [(header, b"")] * 2


@pytest.mark.skipif(not os.environ.get("PWSH"), reason="set PWSH to a PowerShell 7 binary to run this")
async def test_hyperv_scripts_with_mocked_cmdlets(env, monkeypatch):
    """Runs the real scripts in PowerShell, with the Hyper-V cmdlets replaced. Not a real Hyper-V test."""
    monkeypatch.setenv("DOTNET_SYSTEM_GLOBALIZATION_INVARIANT", "1")
    mock = env / "mock.py"
    mock.write_text(
        "import os, sys\n"
        "assert sys.argv[1:4] == ['-NoProfile', '-NonInteractive', '-Command']\n"
        f"mocks = open({str(HERE / 'hyperv_mocks.ps1')!r}).read()\n"
        "os.execv(os.environ['PWSH'], ['pwsh', *sys.argv[1:4], mocks + sys.argv[4]])\n"
    )
    ps = script(env / "powershell", mock)
    text = (env / "vms.toml").read_text().replace("[server]", f'[server]\nmax_file_bytes = 2000000\npowershell = "{ps}"')
    text += (
        '[vms.hv]\nplatform = "hyperv"\nguest_os = "windows"\ntoken_env = "T"\nref = "Dev \'Box\' $x"\n'
        'start_on_open = true\non_close = "shutdown"\n[vms.hv.channel]\ntype = "guest_tools"\nusername = "guest"\n'
        f'password_env = "GP"\nagent_path = "{env}/vm-agent"\nguest_temp_dir = "{env}/guest"\n'
    )
    (env / "vms.toml").write_text(text)
    # The mock guest is Linux, so join guest paths with a slash.
    from vmmcp import channels

    monkeypatch.setattr(channels, "_guest_path", lambda vm, name: f"{env}/guest/{name}")
    async with Client(build(config.load(env / "vms.toml"))) as c:
        assert (await ok(c, "open_vm", vm="hv"))["started_vm"]
        assert (await ok(c, "run_command", vm="hv", command="echo hi; exit 4"))["exit_code"] == 4
        await ok(c, "put_file", vm="hv", path=str(env / "b"), content_base64=base64.b64encode(BINARY).decode())
        assert (env / "b").read_bytes() == BINARY
        # An answer over the limit is refused before it is copied, and deleted in the guest.
        (env / "large").write_bytes(b"x" * 3_000_000)
        copies = (env / "log").read_text().count("copy-from-guest")
        assert "the agent's answer is over" in await fails(c, "pull_file", vm="hv", path=str(env / "large"), save_as="large")
        assert (env / "log").read_text().count("copy-from-guest") == copies  # the script asked for the size first
        assert (await ok(c, "run_command", vm="hv", command="echo again"))["stdout"].strip() == "again"
        # A cancelled call kills the script before its own cleanup: a second one deletes the request.
        m = Manager(config.load(env / "vms.toml"))
        await m.open("hv")
        sessions = (env / "log").read_text().count("new-session")
        monkeypatch.setenv("STUB_HANG", "4")
        with anyio.move_on_after(2.5) as scope:
            await m.get("hv").exec("echo never", None, 30)
        assert scope.cancelled_caught
        monkeypatch.delenv("STUB_HANG")
        assert (env / "log").read_text().count("new-session") == sessions + 2
        assert not os.listdir(env / "guest")
        await m.disconnect_all()
        assert (await ok(c, "close_vm", vm="hv"))["shutdown_requested"]
    assert not os.listdir(env / "guest") and not (env / "running").exists()


BASE = '[vms.a]\nplatform = "{p}"\nguest_os = "{g}"\ntoken = "secret-value"\n[vms.a.channel]\n{c}\n'


@pytest.mark.parametrize(
    "p, g, c, message",
    [
        ("xen", "linux", 'type = "pipe"', "platform must be"),
        ("hyperv", "linux", 'type = "guest_tools"', "only reach Windows"),
        ("vmware", "linux", 'type = "guest_tools"', "need username"),
        ("vmware", "linux", 'type = "network"\nurl = "http://10.0.0.5:1"', "unencrypted"),
        ("vmware", "linux", 'type = "pipe"', "endpoint is required"),
        ("proxmox", "linux", 'type = "guest_tools"', "proxmox] table is required"),
        ("vmware", "linux", 'type = "network"\nurll = "x"', "unknown setting urll"),
        ("unmanaged", "linux", 'type = "guest_tools"\nusername = "u"\npassword = "p"', "unmanaged has no guest tools"),
    ],
)
def test_config_errors(tmp_path, p, g, c, message):
    (tmp_path / "c.toml").write_text(BASE.format(p=p, g=g, c=c))
    with pytest.raises(VmError) as e:
        config.load(tmp_path / "c.toml")
    assert message in str(e.value) and "secret-value" not in str(e.value)


@pytest.mark.parametrize("power", ["start_on_open = true", 'on_close = "shutdown"'])
def test_an_unmanaged_machine_has_no_power_control(tmp_path, power):
    text = '[vms.a]\nplatform = "{}"\nguest_os = "linux"\ntoken = "secret-value"\n{}\n[vms.a.channel]\ntype = "pipe"\nendpoint = "x"\n'
    path = tmp_path / "c.toml"
    path.write_text(text.format("unmanaged", power))
    with pytest.raises(VmError, match="has none"):
        config.load(path)
    path.write_text(text.format("kvm", power))
    config.load(path)
    path.write_text(text.format("unmanaged", 'start_on_open = false\non_close = "leave"'))
    cfg = config.load(path)
    with pytest.raises(VmError, match="no hypervisor"):
        provider_for(cfg, cfg.vms["a"])


def test_config_never_prints_secrets(env):
    assert TOKEN not in repr(config.load(env / "vms.toml")) and "guest-pw" not in repr(config.load(env / "vms.toml"))


# --- Finding the platforms' tools (vmmcp/locate.py) ---------------------------------------------


@pytest.fixture
def no_tools(tmp_path, monkeypatch):
    """No tool on PATH, and the usual install folders replaced by two empty ones."""
    folders = [tmp_path / "first", tmp_path / "second"]
    for f in folders:
        f.mkdir()
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(locate, "_folders", lambda name: iter(map(str, folders)))
    locate._resolve.cache_clear()
    yield folders
    locate._resolve.cache_clear()


def exe(folder, name="vmrun"):
    path = folder / (name + ".exe" if WINDOWS else name)
    path.write_text("")
    path.chmod(0o755)
    return str(path)


def test_tool_found_in_an_install_folder(no_tools):
    found = exe(no_tools[1])
    assert locate.tool(config.Config({}), "vmrun") == found


def test_tool_setting_may_name_the_program_or_its_folder(no_tools, tmp_path):
    found = exe(tmp_path)
    assert locate.tool(config.Config({}, vmrun=found), "vmrun") == found
    assert locate.tool(config.Config({}, vmrun=str(tmp_path)), "vmrun") == found


def test_tool_setting_that_does_not_exist_names_what_was_found(no_tools, tmp_path):
    with pytest.raises(VmError, match="vmrun = '.*nowhere.*' does not exist.$"):
        locate.tool(config.Config({}, vmrun=str(tmp_path / "nowhere" / "vmrun.exe")), "vmrun")
    found = exe(no_tools[0])
    locate._resolve.cache_clear()
    with pytest.raises(VmError, match="was found at .*first.*remove the setting"):
        locate.tool(config.Config({}, vmrun=str(tmp_path / "nowhere" / "vmrun.exe")), "vmrun")
    assert locate.tool(config.Config({}), "vmrun") == found


def test_missing_tool_says_where_it_looked_and_what_to_set(no_tools):
    with pytest.raises(VmError) as e:
        locate.tool(config.Config({}), "vboxmanage")
    text = str(e.value)
    assert "VBoxManage" in text and "PATH" in text and str(no_tools[0]) in text and str(no_tools[1]) in text
    assert "set vboxmanage under [server]" in text


def test_missing_tool_is_reported_by_check(no_tools, tmp_path):
    vm = config.Vm(name="w", platform="vmware", ref="w.vmx", guest_os="windows", token="t", channel=config.Channel(type="network", url="https://x"))
    cfg = config.Config({"w": vm, "p": dataclasses.replace(vm, name="p", platform="proxmox")})
    assert list(locate.report(cfg)) == ["vmrun"] and isinstance(locate.report(cfg)["vmrun"], VmError)
    found = exe(no_tools[0])
    locate._resolve.cache_clear()
    assert locate.report(cfg) == {"vmrun": found}


def test_windows_folders_in_order(monkeypatch):
    registry = {
        (r"SOFTWARE\VMware, Inc.\VMware Workstation", "InstallPath"): r"D:\Apps\VMware\VMware Workstation",
        (r"SOFTWARE\Oracle\VirtualBox", "InstallDir"): r"D:\Apps\Oracle\VirtualBox",
    }
    monkeypatch.setattr(locate, "_registry", lambda key, value: registry.get((key, value), ""))
    monkeypatch.setattr(locate, "_program_files", lambda: [r"C:\Program Files", r"C:\Program Files (x86)"])
    # VMware's installer puts its bin folder on PATH; vmrun.exe is one folder up.
    monkeypatch.setenv("PATH", r"C:\Windows;E:\VMware\VMware Workstation\bin")  # as on Windows
    monkeypatch.delenv("VBOX_MSI_INSTALL_PATH", raising=False)
    monkeypatch.delenv("VBOX_INSTALL_PATH", raising=False)
    vmrun = [f for f in locate._windows_folders("vmrun") if f]
    assert vmrun[0] == r"D:\Apps\VMware\VMware Workstation"
    assert r"E:\VMware\VMware Workstation" in vmrun
    assert r"C:\Program Files (x86)\VMware\VMware Workstation" in vmrun
    vbox = [f for f in locate._windows_folders("VBoxManage") if f]
    assert vbox == [r"D:\Apps\Oracle\VirtualBox", r"C:\Program Files\Oracle\VirtualBox", r"C:\Program Files (x86)\Oracle\VirtualBox"]


@pytest.mark.skipif(sys.platform == "darwin", reason="a Mac always uses fusion")
def test_vmrun_type(monkeypatch):
    assert locate.vmrun_type(config.Config({}, vmrun_type="player")) == "player"
    if WINDOWS:
        player_only = {(r"SOFTWARE\VMware, Inc.\VMware Player", "InstallPath"): r"C:\VMware\Player"}
        monkeypatch.setattr(locate, "_registry", lambda key, value: player_only.get((key, value), ""))
        assert locate.vmrun_type(config.Config({})) == "player"
        monkeypatch.setattr(locate, "_registry", lambda key, value: r"C:\VMware")
    assert locate.vmrun_type(config.Config({})) in ("ws", "player")


@pytest.mark.skipif(not WINDOWS, reason="Windows only")
def test_windows_powershell_found_without_path(monkeypatch):
    monkeypatch.setenv("PATH", "")
    monkeypatch.delenv("SystemRoot", raising=False)
    locate._resolve.cache_clear()
    try:
        found = locate.tool(config.Config({}), "powershell")
    finally:
        locate._resolve.cache_clear()
    assert found.lower().endswith(r"\windowspowershell\v1.0\powershell.exe") and Path(found).is_file()
    assert Path(procs.environment()["SystemRoot"]).is_dir()


async def test_list_vms_shows_a_missing_tool(no_tools):
    vm = config.Vm(name="w", platform="vmware", ref="w.vmx", guest_os="windows", token="t", channel=config.Channel(type="network", url="https://x"))
    cfg = config.Config({"w": vm, "p": dataclasses.replace(vm, name="p", platform="proxmox")})
    async with Client(build(cfg)) as c:
        listed = {v["name"]: v for v in (await ok(c, "list_vms"))["vms"]}
    assert "cannot find vmrun" in listed["w"]["problem"] and "problem" not in listed["p"]
    exe(no_tools[0])
    locate._resolve.cache_clear()
    async with Client(build(cfg)) as c:
        assert all("problem" not in v for v in (await ok(c, "list_vms"))["vms"])
