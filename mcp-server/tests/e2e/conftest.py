"""Boots a real guest under libvirt, installs the VM agent in it, and writes a config for every channel.

Needs root, libvirt with its "default" network, and:
  VMMCP_E2E   the folder that build_guest.sh filled
  AGENT_DIR   the agent's folder, with install.sh and dist/

Setting up takes most of a minute. Set KEEP_GUEST=1 to leave the guest running and use it again next
time; run without it after changing the agent.
"""

import os
import subprocess
import time
from pathlib import Path

import pytest

from vmmcp import config
from vmmcp.libvirt import Virsh

HERE = Path(__file__).parent
ROOT, AGENT_DIR = os.environ.get("VMMCP_E2E", ""), os.environ.get("AGENT_DIR", "")
NAME, IP = "vmmcp-e2e", "192.168.122.50"
READY = bool(ROOT and AGENT_DIR)


def virsh(*args, check=True):
    return subprocess.run(["virsh", "-q", "-c", "qemu:///system", *args], check=check, capture_output=True, text=True).stdout


async def wait_for_tools(v, seconds=120):
    deadline = time.monotonic() + seconds
    while True:
        try:
            await v.agent(("guest-ping", {}))
            return
        except Exception:
            if time.monotonic() > deadline:
                raise
        time.sleep(1)


async def guest_sh(v, command, timeout=120):
    """Run a shell command through the QEMU guest agent alone, without the VM agent."""
    code = await v.guest_exec(["/bin/sh", "-c", f"({command}) >/tmp/guest_sh.log 2>&1"], timeout)
    log = (await v.read("/tmp/guest_sh.log")).decode("utf-8", "replace")
    assert code == 0, log
    return log


@pytest.fixture(scope="session")
def guest():
    import asyncio

    d = Path(ROOT)
    keep = bool(os.environ.get("KEEP_GUEST"))
    vm = config.Vm(NAME, "kvm", NAME, "linux", "none", config.Channel("guest_tools"))
    v = Virsh(config.Config({}), vm)
    if keep and (d / "vms.toml").exists() and virsh("domstate", NAME, check=False).strip() == "running":
        yield d, v
        return
    (d / "vms.toml").unlink(missing_ok=True)
    virsh("destroy", NAME, check=False)
    virsh("undefine", NAME, check=False)
    (d / "share").mkdir(exist_ok=True)
    (d / "share").chmod(0o777)
    (d / "overlay.qcow2").unlink(missing_ok=True)
    subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-b", "disk.img", "-F", "raw", "overlay.qcow2"], cwd=d, check=True)
    accel = "kvm" if os.access("/dev/kvm", os.W_OK) else "qemu"
    xml = (HERE / "domain.xml").read_text().replace("@ACCEL@", accel).replace("@NAME@", NAME).replace("@DIR@", str(d))
    (d / "domain.xml").write_text(xml)
    virsh("define", str(d / "domain.xml"))
    virsh("start", NAME)

    async def install():
        await wait_for_tools(v)
        machine = (await guest_sh(v, "uname -m")).strip()
        arch = {"x86_64": "amd64", "aarch64": "arm64"}[machine]  # the guest's, not the host's
        await guest_sh(v, "mkdir -p /root/agent")
        for name in ("install.sh", f"dist/vm-agent-linux-{arch}"):
            await v.write(f"/root/agent/{Path(name).name}", (Path(AGENT_DIR) / name).read_bytes())
        print(await guest_sh(v, f"cd /root/agent && sh install.sh --listen {IP}:8765 --serial /dev/ttyS1,/dev/virtio-ports/vm-agent"))
        for name in ("token", "cert.pem"):
            (d / name).write_bytes(await v.read(f"/etc/vm-agent/{name}"))
        # Every test then depends on the installation surviving a power cut right after it.
        virsh("destroy", NAME)
        virsh("start", NAME)
        await wait_for_tools(v)

    asyncio.run(install())
    network = f'type = "network"\nurl = "https://{IP}:8765"\nca_file = "{d}/cert.pem"'
    channels = {
        "network": network,
        "serial": f'type = "pipe"\nendpoint = "{d}/ttyS1.sock"',
        "virtio": f'type = "pipe"\nendpoint = "{d}/virtio.sock"',
        "tools": 'type = "guest_tools"',
        "shared": network,
        "power": network,
    }
    text = ""
    for name, channel in channels.items():
        extra = 'start_on_open = true\non_close = "shutdown"\n' if name == "power" else ""
        text += f'[vms.{name}]\nplatform = "kvm"\nguest_os = "linux"\nref = "{NAME}"\ntoken_file = "{d}/token"\n{extra}'
        text += f"[vms.{name}.channel]\n{channel}\n"
    text += f'[vms.shared.shared_folder]\nhost_path = "{d}/share"\nguest_path = "/mnt/share"\n'
    (d / "vms.toml").write_text(text)
    yield d, v
    if not keep:
        virsh("destroy", NAME, check=False)
        virsh("undefine", NAME, check=False)


@pytest.fixture
def arm64_guest():
    d, name = Path(ROOT), "vmmcp-e2e-arm64"
    if not (d / "initrd-arm64.gz").exists():
        pytest.skip("run build_arm64.sh first")
    virsh("destroy", name, check=False)
    virsh("undefine", name, check=False)
    (d / "domain-arm64.xml").write_text((HERE / "domain-arm64.xml").read_text().replace("@NAME@", name).replace("@DIR@", str(d)))
    virsh("define", str(d / "domain-arm64.xml"))
    (d / "arm64.toml").write_text(
        f'[vms.arm]\nplatform = "kvm"\nguest_os = "linux"\nref = "{name}"\ntoken_file = "{d}/token-arm64"\nstart_on_open = true\n'
        f'[vms.arm.channel]\ntype = "pipe"\nendpoint = "{d}/arm64.sock"\n'
    )
    yield d
    virsh("destroy", name, check=False)
    virsh("undefine", name, check=False)
