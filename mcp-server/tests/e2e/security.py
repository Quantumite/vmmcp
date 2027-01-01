"""Checks the limits that protect the host and the token, through an installed vmmcp server on real guests.

usage: python security.py CONFIG VM [VM ...]

Run it with the Python of the environment vmmcp is installed in, like smoke.py, on test guests only: it
makes a 3 MiB file in each guest and deletes it (256 MiB, twice for a moment, through vmrun and VBoxManage). A VM whose name contains "windows" gets Windows
commands. It starts the server with a copy of CONFIG, written beside it and deleted at the end, in which
max_file_bytes is 1 MiB. See docs/README.md, "The test clients".

For each VM entry:
- An answer over max_file_bytes is refused on that entry's channel while it arrives, and the entry
  works afterwards. This client cannot see how much arrived before the refusal.
- guest_tools, Linux guest, no guest_temp_dir: the folder that requests go into is the guest login's
  alone, and nothing of earlier requests is left in it.
- network: a caller without the token gets 401 and is cut off, even if it never sends the body it
  announced. This one needs an agent newer than 0.2.0.
"""

import asyncio
import os
import re
import socket
import ssl
import sys
import time
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

VMMCP = Path(sys.executable).with_name("vmmcp.exe" if os.name == "nt" else "vmmcp")
LIMIT = 1 << 20
results: list[tuple[str, str, bool]] = []


def report(vm: str, label: str, ok: bool, detail: object, started: float) -> bool:
    results.append((vm, label, ok))
    print(f"[{'PASS' if ok else 'FAIL'}] {vm}: {label} ({time.monotonic() - started:.1f}s {str(detail)[:300]})", flush=True)
    return ok


async def call(s, tool: str, args: dict) -> tuple[bool, dict, str]:
    """Whether the tool succeeded, its result, and its text (the error message when it failed)."""
    r = await s.call_tool(tool, args)
    return not r.is_error, r.structured_content or {}, " ".join(getattr(c, "text", str(c)) for c in r.content)


def limited_copy(config: Path) -> Path:
    """The config with a 1 MiB limit, in a file that only this user can read: it may hold tokens."""
    text = config.read_text(encoding="utf-8")
    if re.search(r"(?m)^max_file_bytes\s*=", text):
        text = re.sub(r"(?m)^max_file_bytes\s*=.*$", f"max_file_bytes = {LIMIT}", text)
    elif "[server]" in text:
        text = text.replace("[server]", f"[server]\nmax_file_bytes = {LIMIT}", 1)
    else:
        sys.exit("CONFIG needs a [server] table")
    copy = config.with_name(f".{config.stem}-security-{os.getpid()}.toml")
    with os.fdopen(os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        f.write(text)
    return copy


async def answer_limit(s, vm: str, windows: bool, size: int) -> None:
    # One file per config entry: entries may reach the guest as different accounts. On Windows not
    # fsutil and del: the agent's service account may not list C:\Windows\Temp, and del then says 0.
    path = rf"C:\Windows\Temp\vmmcp-security-{vm}" if windows else f"/tmp/vmmcp-security-{vm}"
    if windows:
        make = f"powershell -NoProfile -Command \"$f = [IO.File]::Create('{path}'); $f.SetLength({size}); $f.Close()\""
        remove = f"powershell -NoProfile -Command \"[IO.File]::Delete('{path}'); exit [int][IO.File]::Exists('{path}')\""
    else:
        make, remove = f"truncate -s {size} {path}", f"rm -f {path}"
    started = time.monotonic()
    ok, data, text = await call(s, "run_command", {"vm": vm, "command": make})
    if not (ok and data.get("exit_code") == 0):
        report(vm, f"make a {size >> 20} MiB file in the guest", False, text, started)
        return
    started = time.monotonic()
    ok, _, text = await call(s, "pull_file", {"vm": vm, "path": path, "save_as": f"vmmcp-security-{vm}.bin"})
    # These words come from the check made while the answer arrives, not from the older one made after it.
    report(vm, f"a {size >> 20} MiB answer is refused at the 1 MiB limit", not ok and "the agent's answer is over" in text, text, started)
    started = time.monotonic()
    ok, data, text = await call(s, "run_command", {"vm": vm, "command": remove})
    report(vm, "the channel works afterwards, and the file is deleted", ok and data.get("exit_code") == 0, text, started)


PRIVATE = r"""
d=%s; me=$(id -un)
[ "$(stat -c %%a:%%U "$d")" = "700:$me" ] || { echo "wrong mode or owner: $(stat -c %%a:%%U "$d" 2>&1)"; exit 1; }
n=$(ls "$d" | wc -l)
[ "$n" = 0 ] || { echo "$n files of earlier requests are left in $d"; exit 1; }
if [ "$(id -u)" = 0 ] && command -v runuser >/dev/null && runuser -u nobody -- ls "$d" >/dev/null 2>&1; then
  echo "user nobody can list it"; exit 1
fi
echo "private: $d is 700 $me, on $(df --output=fstype "$d" | tail -1)"
"""


async def private_folder(s, vm: str, entry: dict) -> None:
    user = "root" if entry["platform"] in ("kvm", "proxmox") else entry["channel"]["username"]
    folder = "/root/.vmmcp" if user == "root" else f"/home/{user}/.vmmcp"
    started = time.monotonic()
    ok, data, text = await call(s, "run_command", {"vm": vm, "command": PRIVATE % folder})
    report(vm, "requests go into a folder nobody else can enter", ok and data.get("exit_code") == 0, data.get("stdout", text).strip(), started)


def no_token(vm: str, channel: dict) -> None:
    started = time.monotonic()
    url = urlsplit(channel["url"])
    try:
        sock = socket.create_connection((url.hostname, url.port), timeout=10)
        if url.scheme == "https":
            context = ssl.create_default_context(cafile=channel.get("ca_file"))
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.check_hostname = False  # the agent's certificate names "vm-agent"; the chain is still checked
            sock = context.wrap_socket(sock, server_hostname="vm-agent")
        sock.sendall(b"PUT /files?path=/tmp/x HTTP/1.1\r\nHost: vm\r\nAuthorization: Bearer not-the-token\r\nContent-Length: 1000\r\n\r\n")
        sock.settimeout(8)
        data, closed = b"", False
        try:
            while chunk := sock.recv(4096):
                data += chunk
            closed = True
        except (ConnectionResetError, ssl.SSLEOFError):
            closed = True
        except (TimeoutError, OSError):
            pass
        status = data.split(b"\r\n")[0].decode("ascii", "replace")
        report(vm, "no token: 401, and the connection is closed", closed and " 401 " in status, f"{status!r}, closed={closed}", started)
    except OSError as e:
        report(vm, "no token: 401, and the connection is closed", False, f"{type(e).__name__}: {e}", started)


async def check_vm(s, vm: str, entry: dict) -> None:
    started = time.monotonic()
    ok, data, text = await call(s, "open_vm", {"vm": vm})
    if not report(vm, "open_vm", ok, f"agent {data.get('agent', {}).get('version')}" if ok else text, started):
        return
    channel = entry["channel"]
    if channel["type"] == "guest_tools" and entry["guest_os"] == "linux" and not channel.get("guest_temp_dir"):
        await private_folder(s, vm, entry)
    # vmrun and VBoxManage copy the answer to the host before anyone can tell its size, so the server
    # has to stop them on the way: a file large enough that the copy takes a while shows that it does.
    watched = channel["type"] == "guest_tools" and entry["platform"] in ("vmware", "virtualbox")
    await answer_limit(s, vm, "windows" in vm, (256 if watched else 3) * LIMIT)
    if channel["type"] == "network":
        no_token(vm, channel)
    await call(s, "close_vm", {"vm": vm})


async def main() -> None:
    config, vms = Path(sys.argv[1]), sys.argv[2:]
    entries = tomllib.loads(config.read_text(encoding="utf-8"))["vms"]
    copy = limited_copy(config)
    try:
        async with stdio_client(StdioServerParameters(command=str(VMMCP), args=["--config", str(copy)])) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            for vm in vms:
                await check_vm(s, vm, entries[vm])
    finally:
        copy.unlink(missing_ok=True)
    failed = sum(not ok for *_, ok in results)
    print(f"\n{len(results) - failed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


asyncio.run(main())
