"""End-to-end tests: MCP client, this server, libvirt and QEMU, a Linux guest, the real agent."""

import asyncio
import base64
import functools
import hashlib
import os
import random
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest
from conftest import HERE, NAME, READY, guest_sh, virsh, wait_for_tools
from mcp import Client

from vmmcp import config
from vmmcp.server import build

pytestmark = pytest.mark.skipif(not READY, reason="set VMMCP_E2E and AGENT_DIR to run these")
CHANNELS = ["network", "serial", "virtio", "tools", "shared"]
BINARY = random.Random(1).randbytes(300_000)


async def ok(client, tool, **args):
    r = await client.call_tool(tool, args)
    assert not r.is_error, r.content
    return r.structured_content


async def fails(client, tool, **args):
    r = await client.call_tool(tool, args)
    assert r.is_error, r
    return r.content[0].text


async def put_and_run_a_program(c, vm):
    """The main workflow: send a compiled program, run it, and get its output and exit code back."""
    arch = (await ok(c, "open_vm", vm=vm)).get("agent", {}).get("arch") or ("arm64" if vm == "arm" else "amd64")
    program = compiled(arch)
    path = f"/tmp/{vm}-program"
    await ok(c, "put_file", vm=vm, path=path, content_base64=base64.b64encode(program).decode(), executable=True)
    r = await ok(c, "run_command", vm=vm, command=f"{path} one 'two words'")
    assert r["exit_code"] == 7 and r["stderr"] == "to stderr\n", r
    assert r["stdout"] == f"linux/{arch} [one two words] 2\n"


@functools.cache
def compiled(arch):
    if not shutil.which("go"):
        pytest.skip("needs Go to build the test program")
    with tempfile.TemporaryDirectory() as d:
        env = {**os.environ, "GOOS": "linux", "GOARCH": arch, "CGO_ENABLED": "0", "GO111MODULE": "off"}
        subprocess.run(["go", "build", "-ldflags=-s -w", "-o", f"{d}/program", str(HERE / "program.go")], check=True, env=env)
        return Path(f"{d}/program").read_bytes()


def client(guest):
    return Client(build(config.load(guest[0] / "vms.toml")))


@pytest.mark.parametrize("vm", CHANNELS)
async def test_whole_job(guest, vm):
    async with client(guest) as c:
        opened = await ok(c, "open_vm", vm=vm)
        assert opened["agent"]["os"] == "linux", opened
        r = await ok(c, "run_command", vm=vm, command="hostname; echo err >&2; exit 3")
        assert r == {"exit_code": 3, "stdout": "vmmcp-guest\n", "stderr": "err\n", "timed_out": False, "truncated": False}
        r = await ok(c, "run_code", vm=vm, code="import os\nprint(os.uname().machine, '$HOME \"q\"')", interpreter="python3")
        assert r["stdout"].endswith("$HOME \"q\"\n")
        r = await ok(c, "run_command", vm=vm, command="echo early; sleep 61 & sleep 61", timeout_s=2)
        assert r["timed_out"] and r["exit_code"] is None and r["stdout"] == "early\n"
        r = await ok(c, "run_command", vm=vm, command="cat /proc/[0-9]*/comm | grep -cx sleep; true")
        assert r["stdout"].strip() == "0"  # the timeout killed the background child too
        path = f"/tmp/{vm} é.bin"
        await ok(c, "put_file", vm=vm, path=path, content_base64=base64.b64encode(BINARY).decode())
        assert "too large" in await fails(c, "pull_file", vm=vm, path=path)
        r = await ok(c, "run_command", vm=vm, command=f"sha256sum '{path}'")
        assert r["stdout"].split()[0] == hashlib.sha256(BINARY).hexdigest()
        await ok(c, "put_file", vm=vm, path=path, content_base64=base64.b64encode(BINARY[:200_000]).decode())
        assert base64.b64decode((await ok(c, "pull_file", vm=vm, path=path))["content"]) == BINARY[:200_000]
        await put_and_run_a_program(c, vm)
        assert "404" in await fails(c, "pull_file", vm=vm, path="/nope")
        if vm != "tools":  # the QEMU guest agent runs as root, so there the agent does too
            assert "403" in await fails(c, "put_file", vm=vm, path="/etc/nope", content="x")
        await ok(c, "close_vm", vm=vm)
    left = await guest_sh(guest[1], "ls /tmp | grep vmmcp- || true; ls -A /mnt/share")
    assert left == ""


async def test_channels_work_at_the_same_time(guest):
    async with client(guest) as c:
        for vm in CHANNELS:
            await ok(c, "open_vm", vm=vm)
        jobs = [ok(c, "run_command", vm=vm, command=f"sleep 0.3; echo {vm}{i}") for vm in CHANNELS for i in range(3)]
        assert [r["stdout"] for r in await asyncio.gather(*jobs)] == [f"{vm}{i}\n" for vm in CHANNELS for i in range(3)]


@pytest.mark.parametrize("vm", ["serial", "virtio"])
async def test_noise_and_a_half_sent_frame(guest, vm):
    """Another program wrote rubbish to the port, and died in the middle of a frame."""
    from vmmcp import frames

    _, w = await asyncio.open_unix_connection(str(guest[0] / ("ttyS1.sock" if vm == "serial" else "virtio.sock")))
    good = frames.encode({"v": 1, "id": "x", "op": "health", "token": "t", "seq": 0, "more": False}, b"z" * 5000)
    w.write(b"\x00\xffrubbish VMA1" + good[:3000])
    await w.drain()
    await asyncio.sleep(1)
    w.close()
    async with client(guest) as c:
        await ok(c, "open_vm", vm=vm)
        assert (await ok(c, "run_command", vm=vm, command="echo fine"))["stdout"] == "fine\n"


@pytest.mark.parametrize("vm", ["network", "serial"])
async def test_agent_crashes_during_a_command(guest, vm):
    """A network connection breaks at once. A serial port shows nothing, so there the call times out."""
    async with client(guest) as c:
        await ok(c, "open_vm", vm=vm)
        job = asyncio.create_task(fails(c, "run_command", vm=vm, command="sleep 3", timeout_s=3))
        await asyncio.sleep(1)
        await guest_sh(guest[1], "kill -9 $(systemctl show -p MainPID --value vm-agent)")
        assert "agent" in await job
        assert (await ok(c, "run_command", vm=vm, command="echo back"))["stdout"] == "back\n"


async def test_shared_folder_over_an_existing_file(guest):
    d, v = guest
    async with client(guest) as c:
        await ok(c, "open_vm", vm="shared")
        for text in ("first", "second, longer"):
            await ok(c, "put_file", vm="shared", path="/tmp/shared-target", content=text)
            assert (await ok(c, "pull_file", vm="shared", path="/tmp/shared-target"))["content"] == text
    assert await guest_sh(v, "ls -A /mnt/share") == "" and not os.listdir(d / "share")


async def test_power_and_reboot_with_a_command_running(guest):
    d, v = guest
    async with client(guest) as c:
        await ok(c, "open_vm", vm="power")
        assert not (await ok(c, "close_vm", vm="power"))["shutdown_requested"]  # it was already running
        await ok(c, "open_vm", vm="virtio")
        await ok(c, "open_vm", vm="network")
        job = asyncio.create_task(fails(c, "run_command", vm="virtio", command="sleep 60", timeout_s=20))
        await asyncio.sleep(1)
        await ok(c, "put_file", vm="network", path="/var/lib/vm-agent/kept", content="kept" * 5000)
        virsh("destroy", NAME)  # power cut
        started = time.monotonic()
        await job
        assert time.monotonic() - started < 10  # it notices, rather than waiting for the timeout
        assert "Is the VM running?" in await fails(c, "run_command", vm="virtio", command="true")
        assert (await ok(c, "open_vm", vm="power"))["started_vm"]
        # A put that was reported as done survived a power cut straight after it.
        assert (await ok(c, "pull_file", vm="power", path="/var/lib/vm-agent/kept"))["content"] == "kept" * 5000
        assert (await ok(c, "run_command", vm="virtio", command="echo same"))["stdout"] == "same\n"  # reconnected
        assert (await ok(c, "close_vm", vm="power"))["shutdown_requested"]
        for _ in range(60):
            if virsh("domstate", NAME).strip() == "shut off":
                break
            await asyncio.sleep(1)
        assert virsh("domstate", NAME).strip() == "shut off"
    virsh("start", NAME)
    await wait_for_tools(v)


async def test_token_stays_out_of_logs_and_process_lists(guest):
    d, v = guest
    token = (d / "token").read_text().strip()
    seen = []

    async def watch():
        while True:
            for p in os.listdir("/proc"):
                if p.isdigit():
                    try:
                        cmd = open(f"/proc/{p}/cmdline", "rb").read()
                    except OSError:
                        continue
                    if token.encode() in cmd or base64.b64encode(token.encode())[:20] in cmd:
                        seen.append(cmd[:80])
            await asyncio.sleep(0.002)

    w = asyncio.create_task(watch())
    async with client(guest) as c:
        await ok(c, "open_vm", vm="tools")
        await ok(c, "run_command", vm="tools", command="true")
    w.cancel()
    assert not seen
    assert token not in await guest_sh(v, "journalctl --no-pager")


async def test_arm64_guest(arm64_guest):
    """The guest's processor differs from the host's: started by open_vm, then used as any other."""
    d = arm64_guest
    async with Client(build(config.load(d / "arm64.toml"))) as c:
        opened = await ok(c, "open_vm", vm="arm")
        assert opened["started_vm"] and opened["agent"]["arch"] == "arm64", opened
        assert (await ok(c, "run_command", vm="arm", command="uname -m"))["stdout"] == "aarch64\n"
        assert (await ok(c, "run_code", vm="arm", code="echo $((6*7))", interpreter="sh"))["stdout"] == "42\n"
        await put_and_run_a_program(c, "arm")
        await ok(c, "close_vm", vm="arm")
