"""The same job against the real VM agent. Set VM_AGENT to its Linux binary to run this."""

import base64
import json
import os
import subprocess
import time
from pathlib import Path

import pytest
from fake_tools import proxmox
from mcp import Client
from test_vmmcp import BINARY, HERE, fails, ok, script

from vmmcp import config
from vmmcp.server import build

AGENT = os.environ.get("VM_AGENT", "")
pytestmark = pytest.mark.skipif(not AGENT, reason="set VM_AGENT to the agent binary to run this")


@pytest.fixture
def real(tmp_path, monkeypatch):
    for d in ("guest", "share", "work"):
        (tmp_path / d).mkdir()
    port = 20000 + os.getpid() % 20000
    a = tmp_path / "a"
    subprocess.run([AGENT, "init", "-dir", a, "-listen", f"127.0.0.1:{port}", "-serial", f"unix:{tmp_path}/a.sock"], check=True, capture_output=True)
    log = open(tmp_path / "agent.log", "w+")
    proc = subprocess.Popen([AGENT, "run", "-config", a / "config.json"], stdout=log, stderr=log)
    monkeypatch.setenv("GP", "guest-pw")
    monkeypatch.setenv("PT", "u@pve!t=pve-secret")
    monkeypatch.setenv("FAKE_STATE", str(tmp_path / "running"))
    one = tmp_path / "one"
    one.write_text(f'#!/bin/sh\nshift\nexec {AGENT} oneshot -config {a}/config.json "$@"\n')
    one.chmod(0o755)
    vmrun = script(tmp_path / "vmrun", HERE / "fake_tools.py", "vmrun")
    vbox = script(tmp_path / "vbox", HERE / "fake_tools.py", "vbox")
    pve = proxmox()
    tools = f'type = "guest_tools"\nusername = "guest"\npassword_env = "GP"\nagent_path = "{one}"\nguest_temp_dir = "{tmp_path}/guest"'
    https = f'type = "network"\nurl = "https://127.0.0.1:{port}"\nca_file = "{a}/cert.pem"'
    share = f'[vms.shared.shared_folder]\nhost_path = "{tmp_path}/share"\nguest_path = "{tmp_path}/share"'
    api = f'[vms.proxmox.proxmox]\napi_url = "http://127.0.0.1:{pve.server_port}"\nnode = "pve"\napi_token_env = "PT"'
    text = f'[server]\nvmrun = "{vmrun}"\nvboxmanage = "{vbox}"\n'
    for name, platform, ref, channel, tail in (
        ("https", "hyperv", "x", https, ""),
        ("serial", "hyperv", "x", f'type = "pipe"\nendpoint = "{tmp_path}/a.sock"', ""),
        ("vmware", "vmware", "x", tools, ""),
        ("vbox", "virtualbox", "x", tools, ""),
        ("proxmox", "proxmox", "101", tools, api),
        ("shared", "vmware", "x", https, share),
    ):
        text += f'[vms.{name}]\nplatform = "{platform}"\nguest_os = "linux"\nref = "{ref}"\ntoken_file = "{a}/token"\n[vms.{name}.channel]\n{channel}\n{tail}\n'
    (tmp_path / "vms.toml").write_text(text)
    for _ in range(100):
        if (tmp_path / "a.sock").exists():
            break
        time.sleep(0.05)
    yield tmp_path
    proc.terminate()
    proc.wait(10)
    pve.shutdown()
    log.seek(0)
    assert (a / "token").read_text().strip() not in log.read()


@pytest.mark.parametrize("vm", ["https", "serial", "vmware", "vbox", "proxmox", "shared"])
async def test_whole_job(real, vm):
    async with Client(build(config.load(real / "vms.toml"))) as c:
        r = await ok(c, "open_vm", vm=vm)
        assert r["status"] == "open"
        print("agent says", json.dumps(r))
        r = await ok(c, "run_command", vm=vm, command="echo out; echo err >&2; exit 3", cwd=str(real / "work"))
        assert r == {"exit_code": 3, "stdout": "out\n", "stderr": "err\n", "timed_out": False, "truncated": False}
        r = await ok(c, "run_code", vm=vm, code="print('\"quotes\" $HOME %PATH%')", interpreter="python3")
        assert r["stdout"] == "\"quotes\" $HOME %PATH%\n"
        t = time.monotonic()
        r = await ok(c, "run_command", vm=vm, command="echo early; sleep 30 & sleep 30", timeout_s=1)
        assert r["timed_out"] and r["exit_code"] is None and r["stdout"] == "early\n" and time.monotonic() - t < 8
        path = str(real / "work" / "a file & é.bin")
        await ok(c, "put_file", vm=vm, path=path, content_base64=base64.b64encode(BINARY).decode())
        assert Path(path).read_bytes() == BINARY
        r = await ok(c, "pull_file", vm=vm, path=path)
        assert base64.b64decode(r["content"]) == BINARY
        await ok(c, "put_file", vm=vm, path=path, content="")
        assert (await ok(c, "pull_file", vm=vm, path=path))["content"] == ""
        assert "404" in await fails(c, "pull_file", vm=vm, path="/nope")
        assert "404" in await fails(c, "put_file", vm=vm, path="/no/such/dir/x", content="x")
        assert "400" in await fails(c, "pull_file", vm=vm, path="relative")
        await ok(c, "close_vm", vm=vm)
        await ok(c, "open_vm", vm=vm)  # reconnects at once
        await ok(c, "close_vm", vm=vm)
    for d in ("guest", "share", "work"):
        assert [f for f in os.listdir(real / d) if f != "a file & é.bin"] == []


async def test_wrong_token(real):
    (real / "a" / "bad").write_text("wrong-token-wrong-token-wrong-token")
    text = (real / "vms.toml").read_text().replace("/a/token", "/a/bad")
    (real / "vms.toml").write_text(text)
    async with Client(build(config.load(real / "vms.toml"))) as c:
        for vm in ("https", "serial", "vmware"):
            assert "refused the token" in await fails(c, "open_vm", vm=vm)
