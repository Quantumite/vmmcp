"""Finds the platforms' command line tools, so that the config file need not name them.

Order: the path in [server], if set; PATH; where the installer records itself (the registry on Windows);
the usual install folders. An MCP client may start the server with a short environment, without PATH
or ProgramFiles, so on Windows the folders come from the registry and the system, not the environment.
"""

from __future__ import annotations

import functools
import ntpath
import os
import shutil
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from .errors import VmError

WINDOWS = sys.platform == "win32"


@dataclass(frozen=True)
class Tool:
    name: str  # as it is run, without .exe
    what: str  # for messages
    install: str  # what to install if it is missing


TOOLS = {
    "vmrun": Tool("vmrun", "vmrun, VMware's command line tool", "Install VMware Workstation (or Fusion on a Mac)"),
    "vboxmanage": Tool("VBoxManage", "VBoxManage, VirtualBox's command line tool", "Install VirtualBox"),
    "virsh": Tool("virsh", "virsh, libvirt's command line tool", "Install libvirt's client (libvirt-clients)"),
    "powershell": Tool(
        "powershell" if WINDOWS else "pwsh",
        "Windows PowerShell" if WINDOWS else "PowerShell 7 (pwsh)",
        "Windows PowerShell is part of Windows: check its folder" if WINDOWS else "Install PowerShell 7",
    ),
}


PLATFORM_TOOLS = {"hyperv": "powershell", "vmware": "vmrun", "virtualbox": "vboxmanage", "kvm": "virsh"}


def report(cfg) -> dict[str, str | VmError]:
    """For each tool that cfg's VMs need: the program found, or why not."""
    found: dict[str, str | VmError] = {}
    for key in dict.fromkeys(PLATFORM_TOOLS[vm.platform] for vm in cfg.vms.values() if vm.platform in PLATFORM_TOOLS):
        try:
            found[key] = tool(cfg, key)
        except VmError as e:
            found[key] = e
    return found


def tool(cfg, key: str) -> str:
    """The program to run for TOOLS[key]: cfg's setting, or what is found. Raises VmError if neither works."""
    return _resolve(key, getattr(cfg, key))


def vmrun_type(cfg) -> str:
    """vmrun's -T: cfg's setting, or fusion on a Mac, player where only VMware Player is installed, else ws."""
    if cfg.vmrun_type:
        return cfg.vmrun_type
    if sys.platform == "darwin":
        return "fusion"
    if WINDOWS:
        if not _registry(r"SOFTWARE\VMware, Inc.\VMware Workstation", "InstallPath") and _registry(
            r"SOFTWARE\VMware, Inc.\VMware Player", "InstallPath"
        ):
            return "player"
        return "ws"
    return "player" if shutil.which("vmplayer") and not shutil.which("vmware") else "ws"


@functools.cache
def _resolve(key: str, configured: str | None) -> str:
    t = TOOLS[key]
    exe = t.name + ".exe" if WINDOWS else t.name
    if configured:
        given = Path(configured).expanduser()
        if given.is_dir() and (given / exe).is_file():
            return str(given / exe)  # the install folder
        if given.is_file():
            return str(given)
        if not given.parent.parts and (found := shutil.which(configured)):
            return found  # a bare name, on PATH
        try:
            hint = f" {t.what} was found at {_find(t, exe)}: remove the setting to use it, or correct it."
        except VmError:
            hint = ""
        raise VmError(f"[server] {key} = '{configured}' does not exist.{hint}")
    return _find(t, exe)


def _find(t: Tool, exe: str) -> str:
    if found := shutil.which(t.name):
        return found
    looked: list[str] = []
    for folder in _folders(t.name):
        if folder and folder not in looked:
            looked.append(folder)
            if (Path(folder) / exe).is_file():
                return str(Path(folder) / exe)
    key = next(k for k, v in TOOLS.items() if v is t)
    raise VmError(
        f"cannot find {t.what}. Looked on PATH and in {', '.join(looked) or 'no other folders'}. "
        f"{t.install}, or set {key} under [server] in the config file to its full path."
    )


def _folders(name: str) -> Iterator[str]:
    """Where TOOLS' programs are installed, most likely first."""
    if WINDOWS:
        yield from _windows_folders(name)
    elif sys.platform == "darwin":
        apps = ["/Applications", str(Path.home() / "Applications")]
        if name == "vmrun":
            for a in apps:
                yield f"{a}/VMware Fusion.app/Contents/Library"
                yield f"{a}/VMware Fusion Tech Preview.app/Contents/Library"
        if name == "VBoxManage":
            yield from (f"{a}/VirtualBox.app/Contents/MacOS" for a in apps)
        yield from ("/usr/local/bin", "/opt/homebrew/bin")
    else:
        yield from ("/usr/bin", "/usr/local/bin", "/bin", "/snap/bin")
        if name == "VBoxManage":
            yield from ("/usr/lib/virtualbox", "/opt/VirtualBox")
        if name == "pwsh":
            yield "/opt/microsoft/powershell/7"


def _windows_folders(name: str) -> Iterator[str]:
    files = _program_files()
    if name == "vmrun":
        for product in ("VMware Workstation", "VMware Player"):
            yield _registry(rf"SOFTWARE\VMware, Inc.\{product}", "InstallPath")
        yield _registry(r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\vmware.exe", "Path")
        yield _registry(r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\vmplayer.exe", "Path")
        # The installer puts its bin folder on PATH, but vmrun.exe is in the folder above.
        for entry in map(PureWindowsPath, os.environ.get("PATH", "").split(";")):
            if "vmware" in str(entry).lower() and entry.name.lower() == "bin":
                yield str(entry.parent)
        for base in files:
            yield from (rf"{base}\VMware\VMware Workstation", rf"{base}\VMware\VMware Player", rf"{base}\VMware\VMware VIX")
    elif name == "VBoxManage":
        yield os.environ.get("VBOX_MSI_INSTALL_PATH", "")
        yield os.environ.get("VBOX_INSTALL_PATH", "")
        yield _registry(r"SOFTWARE\Oracle\VirtualBox", "InstallDir")
        yield from (rf"{base}\Oracle\VirtualBox" for base in files)
    elif name == "powershell":
        yield ntpath.join(_system_folder(), "WindowsPowerShell", "v1.0")


def _program_files() -> list[str]:
    found = [_registry(r"SOFTWARE\Microsoft\Windows\CurrentVersion", v) for v in ("ProgramFilesDir", "ProgramFilesDir (x86)")]
    found += [os.environ.get(v, "") for v in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432")]
    drive = os.environ.get("SystemDrive", "C:")
    found += [rf"{drive}\Program Files", rf"{drive}\Program Files (x86)"]
    return list(dict.fromkeys(f.rstrip("\\") for f in found if f))


def _registry(key: str, value: str) -> str:
    """A string value under HKEY_LOCAL_MACHINE, from the 64-bit view or the 32-bit one. Empty if absent."""
    if not WINDOWS:
        return ""
    import winreg

    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key, 0, winreg.KEY_READ | view) as k:
                found, kind = winreg.QueryValueEx(k, value)
        except OSError:
            continue
        if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) and found:
            return os.path.expandvars(found).rstrip("\\")
    return ""


# Windows paths are built as strings with ntpath, not Path: a test may set os.name = "nt" on Linux.


def windows_folder() -> str:
    """C:\\Windows, without trusting the environment."""
    return ntpath.dirname(_system_folder())


def _system_folder() -> str:
    """C:\\Windows\\System32, from Windows itself."""
    if WINDOWS:
        import ctypes

        buffer = ctypes.create_unicode_buffer(260)
        if ctypes.windll.kernel32.GetSystemDirectoryW(buffer, len(buffer)):
            return buffer.value
    return ntpath.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
