"""vsock with a real AF_VSOCK connection, on a host that has no /dev/vhost-vsock.

The outer guest plays the VM host: it loads vhost_vsock, starts an inner guest with QEMU, and runs this
server and an MCP client. It borrows this machine's /usr, read-only, for QEMU and Python.
"""

import os
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest
from conftest import AGENT_DIR, HERE, READY, ROOT, guest_sh, virsh, wait_for_tools
from test_guest import compiled

from vmmcp import config
from vmmcp.libvirt import Virsh

NAME = "vmmcp-e2e-nested"
pytestmark = pytest.mark.skipif(not READY, reason="set VMMCP_E2E and AGENT_DIR to run these")

INIT = """#!/bin/sh
export PATH=/bin
mount -t proc p /proc; mount -t sysfs s /sys; mount -t devtmpfs d /dev
for m in vsock vmw_vsock_virtio_transport_common vmw_vsock_virtio_transport; do insmod /$m.ko; done
exec vm-agent run
"""
SETUP = """set -e
modprobe vhost_vsock
mkdir -p /n /n/tmp /n/proc /n/dev /n/sys /n/usr /n/etc /n/nest
for d in bin sbin lib lib64; do ln -sfn usr/$d /n/$d; done
mount -t 9p -o ro,trans=virtio,version=9p2000.L,cache=loose hostusr /n/usr
mount -t 9p -o trans=virtio,version=9p2000.L,cache=loose nest /n/nest
mount -t proc p /n/proc; mount --rbind /dev /n/dev
"""


def make_inner(nest):
    """An initrd with busybox, the kernel's vsock modules and the agent."""
    r = nest / "root"
    for d in ("bin", "proc", "sys", "dev", "tmp", "etc/vm-agent"):
        (r / d).mkdir(parents=True)
    busybox = shutil.which("busybox")
    assert busybox, "busybox is needed on this machine"
    shutil.copy(busybox, r / "bin/busybox")
    for a in ("sh", "mount", "insmod", "echo"):
        (r / "bin" / a).symlink_to("busybox")
    shutil.copy(f"{AGENT_DIR}/dist/vm-agent-linux-amd64", r / "bin/vm-agent")
    (r / "bin/vm-agent").chmod(0o755)
    (r / "init").write_text(INIT)
    (r / "init").chmod(0o755)
    (r / "etc/vm-agent/token").write_text("nested-test-token-0123456789-0123456789")
    (r / "etc/vm-agent/token").chmod(0o600)
    (r / "etc/vm-agent/config.json").write_text('{"token_file":"token","vsock":@VSOCK@,"default_cwd":"/"}'.replace("@VSOCK@", "8765"))
    for m in ("vsock", "vmw_vsock_virtio_transport_common", "vmw_vsock_virtio_transport"):
        listing = subprocess.run(["debugfs", "-R", "ls -p /lib/modules", f"{ROOT}/disk.img"], capture_output=True, text=True).stdout
        version = next(x.split("/")[5] for x in listing.splitlines() if "-generic" in x)
        src = f"/usr/lib/modules/{version}/kernel/net/vmw_vsock/{m}.ko.zst"
        subprocess.run(["debugfs", "-R", f"dump {src} {nest}/m.zst", f"{ROOT}/disk.img"], check=True, capture_output=True)
        subprocess.run(["zstd", "-dqf", f"{nest}/m.zst", "-o", str(r / f"{m}.ko")], check=True)
    subprocess.run(f"cd {r} && find . | cpio -o -H newc 2>/dev/null | gzip -1 > {nest}/initrd.gz", shell=True, check=True)
    shutil.rmtree(r)


@pytest.fixture
def outer(tmp_path_factory):
    d = Path(ROOT)
    nest = d / "nest"
    shutil.rmtree(nest, ignore_errors=True)
    nest.mkdir()
    make_inner(nest)
    shutil.copy(d / "vmlinuz", nest / "vmlinuz")
    (nest / "vmlinuz").chmod(0o644)
    shutil.copytree(sysconfig.get_paths()["purelib"], nest / "site", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(HERE.parent.parent / "vmmcp", nest / "vmmcp")
    shutil.copy(HERE / "nested_job.py", nest)
    (nest / "program").write_bytes(compiled("amd64"))
    (nest / "token").write_text("nested-test-token-0123456789-0123456789")
    (nest / "vms.toml").write_text(
        '[server]\ntransfer_dir = "/tmp"\n[vms.inner]\nplatform = "kvm"\nguest_os = "linux"\ntoken_file = "/nest/token"\n'
        '[vms.inner.channel]\ntype = "pipe"\nendpoint = "vsock:42:8765"\n'
    )
    subprocess.run(["chmod", "-R", "a+rX", str(nest)], check=True)
    virsh("destroy", NAME, check=False)
    virsh("undefine", NAME, check=False)
    overlay = d / "overlay-nested.qcow2"
    overlay.unlink(missing_ok=True)
    subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-b", "disk.img", "-F", "raw", overlay.name], cwd=d, check=True)
    accel = "kvm" if os.access("/dev/kvm", os.W_OK) else "qemu"
    xml = (HERE / "domain-nested.xml").read_text().replace("@ACCEL@", accel).replace("@NAME@", NAME).replace("@DIR@", str(d))
    (d / "domain-nested.xml").write_text(xml)
    virsh("define", str(d / "domain-nested.xml"))
    virsh("start", NAME)
    yield Virsh(config.Config({}), config.Vm(NAME, "kvm", NAME, "linux", "none", config.Channel("guest_tools")))
    virsh("destroy", NAME, check=False)
    virsh("undefine", NAME, check=False)
    shutil.rmtree(nest, ignore_errors=True)


async def test_vsock_guest_inside_a_guest(outer):
    await wait_for_tools(outer)
    await guest_sh(outer, SETUP)
    python = f"/usr/{Path(sys.executable).resolve().relative_to('/usr')}"
    # Without KVM this is emulation inside emulation, and the inner guest needs about 4 minutes to boot.
    # (QEMU's faster microvm type does not boot this way: its guest finds no clock to calibrate.)
    qemu = (
        "qemu-system-x86_64 -accel tcg,tb-size=256 -m 256 -nodefaults -display none -no-reboot"
        " -kernel /nest/vmlinuz -initrd /nest/initrd.gz -append 'console=ttyS0 panic=-1 mitigations=off nokaslr"
        " no_timer_check tsc=reliable cryptomgr.notests' -serial file:/tmp/inner.log"
        " -device vhost-vsock-pci,guest-cid=42 -daemonize"
    )
    await guest_sh(outer, f"chroot /n {qemu}")
    try:
        log = await guest_sh(outer, f"chroot /n env PYTHONPATH=/nest:/nest/site timeout 1100 {python} /nest/nested_job.py /nest 90", timeout=1120)
    except AssertionError as e:
        raise AssertionError(f"{e}\n--- inner guest ---\n{(await guest_sh(outer, 'tail -c 2500 /n/tmp/inner.log'))}") from None
    print(log)
    assert "vsock job passed" in log
