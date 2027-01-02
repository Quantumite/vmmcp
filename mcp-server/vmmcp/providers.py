"""Starts and stops VMs. Replace or add a platform by writing one VmProvider.

By default open and close only connect and disconnect unless the config says otherwise.
With start_on_open the VM is started if it is off, and with on_close = "shutdown" it is
shut down cleanly, but only if this server started it.
"""

from __future__ import annotations

import os
from typing import Protocol

from . import locate, procs
from .config import Config, Vm
from .errors import VmError
from .libvirt import Virsh
from .proxmox import ProxmoxApi

TIMEOUT = 120


class VmProvider(Protocol):
    async def is_running(self) -> bool: ...
    async def start(self) -> None: ...
    async def shutdown(self) -> None: ...


HYPERV_RIGHTS = (
    "This account cannot manage Hyper-V. Add it to the Hyper-V Administrators group and sign in to Windows "
    "again, or start the MCP client as administrator"
)


def hyperv_error(e: VmError) -> VmError:
    """Says how to fix it when Hyper-V refused for lack of rights."""
    return VmError(f"{e} {HYPERV_RIGHTS}") if "required permission" in str(e) else e


class HyperV:
    """Hyper-V PowerShell module. The VM name travels in the environment, never in script text."""

    def __init__(self, cfg: Config, vm: Vm):
        self.cfg, self.vm = cfg, vm

    async def _ps(self, script: str) -> str:
        try:
            return await procs.run(
                [locate.tool(self.cfg, "powershell"), "-NoProfile", "-NonInteractive", "-Command", "$ErrorActionPreference='Stop'; " + script],
                timeout=TIMEOUT,
                env={"VMMCP_VM": self.vm.ref},
            )
        except VmError as e:
            raise hyperv_error(e) from None

    async def is_running(self) -> bool:
        return (await self._ps("(Get-VM -Name $env:VMMCP_VM).State.ToString()")).strip() == "Running"

    async def start(self) -> None:
        await self._ps("Start-VM -Name $env:VMMCP_VM")

    async def shutdown(self) -> None:
        await self._ps("Stop-VM -Name $env:VMMCP_VM -Force")


class VMware:
    """vmrun, for Workstation and Fusion. Not ESXi or vCenter, which need another provider."""

    def __init__(self, cfg: Config, vm: Vm):
        self.cfg, self.vm = cfg, vm

    async def _vmrun(self, *args: str) -> str:
        return await procs.run([locate.tool(self.cfg, "vmrun"), "-T", locate.vmrun_type(self.cfg), *args], timeout=TIMEOUT)

    async def is_running(self) -> bool:
        want = os.path.normcase(os.path.normpath(self.vm.ref))  # noqa: ASYNC240 - string work, no I/O
        lines = (await self._vmrun("list")).splitlines()
        return any(os.path.normcase(os.path.normpath(line.strip())) == want for line in lines if line.strip())  # noqa: ASYNC240

    async def start(self) -> None:
        await self._vmrun("start", self.vm.ref, "nogui")

    async def shutdown(self) -> None:
        await self._vmrun("stop", self.vm.ref, "soft")


class VirtualBox:
    def __init__(self, cfg: Config, vm: Vm):
        self.cfg, self.vm = cfg, vm

    async def _vbox(self, *args: str) -> str:
        return await procs.run([locate.tool(self.cfg, "vboxmanage"), *args], timeout=TIMEOUT)

    async def is_running(self) -> bool:
        return 'VMState="running"' in await self._vbox("showvminfo", self.vm.ref, "--machinereadable")

    async def start(self) -> None:
        await self._vbox("startvm", self.vm.ref, "--type", "headless")

    async def shutdown(self) -> None:
        # Through Guest Additions first: Windows Server ignores the ACPI power button while nobody is
        # signed in. Without Additions, `controlvm shutdown` fails at once and the button is pressed.
        try:
            await self._vbox("controlvm", self.vm.ref, "shutdown")
        except VmError:
            await self._vbox("controlvm", self.vm.ref, "acpipowerbutton")


class ProxmoxVE:
    def __init__(self, cfg: Config, vm: Vm):
        self.api = ProxmoxApi(vm)

    async def is_running(self) -> bool:
        return (await self.api.call("GET", "status/current")).get("status") == "running"

    async def start(self) -> None:
        await self.api.call("POST", "status/start")

    async def shutdown(self) -> None:
        await self.api.call("POST", "status/shutdown")


class Kvm:
    """KVM and QEMU guests that libvirt manages. Guests started by hand are not covered."""

    def __init__(self, cfg: Config, vm: Vm):
        self.virsh = Virsh(cfg, vm)

    async def is_running(self) -> bool:
        return (await self.virsh.run("domstate")).strip() == "running"

    async def start(self) -> None:
        await self.virsh.run("start")

    async def shutdown(self) -> None:
        await self.virsh.run("shutdown")


PROVIDERS = {"hyperv": HyperV, "vmware": VMware, "virtualbox": VirtualBox, "proxmox": ProxmoxVE, "kvm": Kvm}


def provider_for(cfg: Config, vm: Vm) -> VmProvider:
    if vm.platform not in PROVIDERS:
        raise VmError(f"{vm.name} has no hypervisor that this server can ask (platform {vm.platform})")
    return PROVIDERS[vm.platform](cfg, vm)
