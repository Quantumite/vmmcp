"""Drives an installed vmmcp server over stdio, as an MCP client does, and checks every tool on each VM.

usage: python smoke.py CONFIG VM [VM ...]

Run it with the Python of the environment vmmcp is installed in. A VM whose name contains "windows" gets
Windows commands. CONFIG must set [server] transfer_dir. See docs/README.md.
"""

import asyncio
import base64
import hashlib
import os
import sys
import time
import tomllib
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

VMMCP = Path(sys.executable).with_name("vmmcp.exe" if os.name == "nt" else "vmmcp")
results: list[tuple[str, str, bool]] = []


def text(r) -> str:
    return " ".join(getattr(c, "text", str(c)) for c in r.content)[:1200]


async def step(s, vm, label, tool, args, check=lambda d: True):
    started = time.monotonic()
    try:
        r = await s.call_tool(tool, args)
        data = r.structured_content or {}
        ok = not r.is_error and check(data)
        detail = text(r) if r.is_error else {k: (v if len(str(v)) < 120 else f"<{len(str(v))} chars>") for k, v in data.items()}
    except Exception as e:  # noqa: BLE001 - a smoke test reports every failure and goes on
        ok, data, detail = False, {}, f"{type(e).__name__}: {e}"
    results.append((vm, label, ok))
    print(f"[{'PASS' if ok else 'FAIL'}] {vm}: {label} ({time.monotonic() - started:.1f}s {detail})", flush=True)
    return data if ok else None


async def check_vm(s, vm, transfer: Path):
    windows = "windows" in vm
    if await step(s, vm, "open_vm", "open_vm", {"vm": vm}) is None:
        return
    cmd = "echo out & echo err 1>&2 & exit /b 3" if windows else "echo out; echo err >&2; exit 3"
    await step(s, vm, "run_command exit code and streams", "run_command", {"vm": vm, "command": cmd},
               lambda d: d.get("exit_code") == 3 and d["stdout"].strip() == "out" and d["stderr"].strip() == "err")
    if windows:
        await step(s, vm, "run_code powershell", "run_code", {"vm": vm, "interpreter": "powershell", "code": "[Environment]::OSVersion.VersionString"},
                   lambda d: d.get("exit_code") == 0 and "Windows" in d["stdout"])
    else:
        await step(s, vm, "run_code sh", "run_code", {"vm": vm, "interpreter": "sh", "code": "uname -sm"},
                   lambda d: d.get("exit_code") == 0 and "Linux" in d["stdout"])
    blob = os.urandom(1 << 20)
    # One file per config entry: entries may reach the guest as different accounts.
    path = rf"C:\Windows\Temp\vmmcp-smoke-{vm}.bin" if windows else f"/tmp/vmmcp-smoke-{vm}.bin"
    await step(s, vm, "put_file 1 MiB", "put_file", {"vm": vm, "path": path, "content_base64": base64.b64encode(blob).decode()})
    hash_cmd = f'certutil -hashfile "{path}" SHA256' if windows else f"sha256sum {path}"
    await step(s, vm, "guest hash matches", "run_command", {"vm": vm, "command": hash_cmd},
               lambda d: hashlib.sha256(blob).hexdigest() in d["stdout"].replace(" ", "").lower())
    name = f"vmmcp-smoke-{vm}.bin"
    await step(s, vm, "pull_file 1 MiB", "pull_file", {"vm": vm, "path": path, "save_as": name},
               lambda d: (transfer / name).read_bytes() == blob)
    (transfer / name).unlink(missing_ok=True)
    sleep = "ping -n 30 127.0.0.1 >nul" if windows else "sleep 30"
    await step(s, vm, "timeout is enforced", "run_command", {"vm": vm, "command": sleep, "timeout_s": 3}, lambda d: d.get("timed_out") is True)
    await step(s, vm, "close_vm", "close_vm", {"vm": vm})


async def main():
    config, vms = sys.argv[1], sys.argv[2:]
    transfer = Path(tomllib.loads(Path(config).read_text(encoding="utf-8"))["server"]["transfer_dir"])
    params = StdioServerParameters(command=str(VMMCP), args=["--config", config])
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        await step(s, "-", "list_vms", "list_vms", {})
        for vm in vms:
            await check_vm(s, vm, transfer)
    failed = sum(not ok for *_, ok in results)
    print(f"\n{len(results) - failed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


asyncio.run(main())
