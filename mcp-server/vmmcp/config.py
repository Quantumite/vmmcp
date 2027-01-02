"""Reads the TOML file that maps VM names to platforms, channels and secrets."""

from __future__ import annotations

import ipaddress
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from .errors import VmError

# unmanaged: a machine with no hypervisor that this server can ask, such as a device or a cloud VM.
PLATFORMS = ("hyperv", "vmware", "proxmox", "virtualbox", "kvm", "unmanaged")
CHANNELS = ("network", "pipe", "guest_tools")


@dataclass(frozen=True)
class Channel:
    type: str
    # network
    url: str = ""
    ca_file: str | None = None
    allow_plain_http: bool = False
    # pipe: \\.\pipe\NAME, a Unix socket path, or tcp:HOST:PORT
    endpoint: str = ""
    # guest_tools
    username: str = ""
    password: str = field(default="", repr=False)
    agent_path: str = ""
    guest_temp_dir: str = ""


@dataclass(frozen=True)
class SharedFolder:
    host_path: Path
    guest_path: str


@dataclass(frozen=True)
class Proxmox:
    api_url: str
    node: str
    api_token: str = field(repr=False)
    ca_file: str | None = None


@dataclass(frozen=True)
class Vm:
    name: str
    platform: str
    ref: str  # Hyper-V, VirtualBox or libvirt name, .vmx path, or Proxmox VMID. Not used when unmanaged
    guest_os: str
    token: str = field(repr=False)
    channel: Channel
    shared_folder: SharedFolder | None = None
    proxmox: Proxmox | None = None
    libvirt_uri: str = "qemu:///system"  # kvm only
    start_on_open: bool = False
    on_close: str = "leave"
    ready_timeout_s: float = 120

    @property
    def secrets(self) -> list[str]:
        found = [self.token, self.channel.password, self.proxmox.api_token if self.proxmox else ""]
        return [s for s in found if s]


@dataclass(frozen=True)
class Config:
    vms: dict[str, Vm]
    transfer_dir: Path | None = None
    # The platforms' tools. Unset: vmmcp.locate finds them. Set: a path to the program or its folder.
    vmrun: str | None = None
    vmrun_type: str | None = None  # unset: ws, fusion on a Mac, player with VMware Player alone
    vboxmanage: str | None = None
    virsh: str | None = None
    powershell: str | None = None
    default_timeout_s: float = 60
    max_timeout_s: float = 3600
    max_output_chars: int = 100_000
    max_inline_bytes: int = 256 * 1024
    max_file_bytes: int = 100 * 1024 * 1024


def _secret(table: dict, key: str, where: str, required: bool = True) -> str:
    """Take KEY, KEY_env or KEY_file from a table."""
    given = [k for k in (key, f"{key}_env", f"{key}_file") if k in table]
    if not given:
        if required:
            raise VmError(f"{where}: set one of {key}_env, {key}_file or {key}")
        return ""
    if len(given) > 1:
        raise VmError(f"{where}: set only one of {', '.join(given)}")
    source = table.pop(given[0])
    if given[0].endswith("_env"):
        value = os.environ.get(source, "")
    elif given[0].endswith("_file"):
        try:
            value = Path(source).expanduser().read_text().strip()
        except OSError as e:
            raise VmError(f"{where}: cannot read {given[0]}: {e.strerror}") from None
    else:
        value = source
    if not value:
        raise VmError(f"{where}: {given[0]} is empty or not set")
    return value


def _build(cls, table: dict, where: str, **extra):
    known = set(cls.__dataclass_fields__)
    unknown = set(table) - known
    if unknown:
        raise VmError(f"{where}: unknown setting {', '.join(sorted(unknown))}")
    try:
        return cls(**table, **extra)
    except TypeError as e:
        raise VmError(f"{where}: {str(e).split(') ')[-1]}") from None


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _channel(table: dict, where: str, platform: str, guest_os: str) -> Channel:
    table = dict(table)
    password = _secret(table, "password", where, required=False)
    channel = _build(Channel, table, where, password=password)
    if channel.type not in CHANNELS:
        raise VmError(f"{where}: type must be one of {', '.join(CHANNELS)}")
    if channel.type == "network":
        url = urlsplit(channel.url)
        if url.scheme not in ("http", "https") or not url.hostname:
            raise VmError(f"{where}: url must be http://HOST:PORT or https://HOST:PORT")
        if url.scheme == "http" and not _is_loopback(url.hostname) and not channel.allow_plain_http:
            raise VmError(
                f"{where}: plain http sends the token and all data unencrypted. "
                "Use https with ca_file, or set allow_plain_http = true on a network you trust"
            )
    elif channel.type == "pipe" and not channel.endpoint:
        raise VmError(f"{where}: endpoint is required for a pipe")
    elif channel.type == "guest_tools":
        if platform == "unmanaged":
            raise VmError(f"{where}: platform unmanaged has no guest tools; use the network or a pipe")
        if platform == "hyperv" and guest_os != "windows":
            raise VmError(f"{where}: Hyper-V guest tools (PowerShell Direct) only reach Windows guests; use a pipe or the network")
        if platform not in ("proxmox", "kvm") and not (channel.username and channel.password):
            raise VmError(f"{where}: guest tools on {platform} need username and password_env (a login inside the guest)")
    return channel


def _vm(name: str, table: dict) -> Vm:
    where = f"vms.{name}"
    table = dict(table)
    platform, guest_os = table.get("platform"), table.get("guest_os")
    if platform not in PLATFORMS:
        raise VmError(f"{where}: platform must be one of {', '.join(PLATFORMS)}")
    if guest_os not in ("windows", "linux"):
        raise VmError(f"{where}: guest_os must be windows or linux")
    if table.get("on_close", "leave") not in ("leave", "shutdown"):
        raise VmError(f"{where}: on_close must be leave or shutdown")
    if platform == "unmanaged" and (table.get("start_on_open") or table.get("on_close") == "shutdown"):
        raise VmError(f"{where}: start_on_open and on_close need a hypervisor to ask, and platform unmanaged has none")
    if "channel" not in table:
        raise VmError(f"{where}: a [{where}.channel] table is required")
    channel = _channel(table.pop("channel"), f"{where}.channel", platform, guest_os)
    shared = table.pop("shared_folder", None)
    if shared is not None:
        shared = _build(SharedFolder, dict(shared), f"{where}.shared_folder")
        shared = SharedFolder(Path(shared.host_path).expanduser(), shared.guest_path)
    prox = table.pop("proxmox", None)
    if prox is not None:
        prox = dict(prox)
        api_token = _secret(prox, "api_token", f"{where}.proxmox")
        prox = _build(Proxmox, prox, f"{where}.proxmox", api_token=api_token)
        if not prox.api_url.startswith("https://") and not _is_loopback(urlsplit(prox.api_url).hostname or ""):
            raise VmError(f"{where}.proxmox: api_url must be https")
    elif platform == "proxmox" and (channel.type == "guest_tools" or table.get("start_on_open")):
        raise VmError(f"{where}: a [{where}.proxmox] table is required for guest tools or start_on_open")
    table["ref"] = str(table.get("ref", name))
    token = _secret(table, "token", where)
    return _build(Vm, table, where, name=name, token=token, channel=channel, shared_folder=shared, proxmox=prox)


def load(path: str | Path) -> Config:
    try:
        data = tomllib.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    except OSError as e:
        raise VmError(f"cannot read config file {path}: {e.strerror}") from None
    except tomllib.TOMLDecodeError as e:
        raise VmError(f"config file {path} is not valid TOML: {e}") from None
    vms = {name: _vm(name, table) for name, table in data.pop("vms", {}).items()}
    if not vms:
        raise VmError(f"config file {path} has no [vms.NAME] tables")
    server = dict(data.pop("server", {}))
    if data:
        raise VmError(f"unknown section {', '.join(sorted(data))}")
    if "transfer_dir" in server:
        server["transfer_dir"] = Path(server["transfer_dir"]).expanduser()
    return _build(Config, server, "server", vms=vms)
