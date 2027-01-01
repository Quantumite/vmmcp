"""open_vm on a stopped VM must start it, and close_vm must shut it down (start_on_open, on_close).

usage: python lifecycle.py CONFIG VM

CONFIG must give VM start_on_open = true and on_close = "shutdown", its .vmx as ref, and may set
[server] vmrun. The VM is left running at the end, without a window. See docs/vmware.md.
"""

import asyncio
import os
import subprocess
import sys
import time
import tomllib
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

config, vm = sys.argv[1:3]
VMMCP = Path(sys.executable).with_name("vmmcp.exe" if os.name == "nt" else "vmmcp")
CFG = tomllib.loads(Path(config).read_text())
VMRUN = CFG.get("server", {}).get("vmrun", "vmrun")
REF = CFG["vms"][vm]["ref"]


def vmrun(*args: str) -> str:
    return subprocess.run([VMRUN, "-T", "ws", *args], capture_output=True, text=True, check=True).stdout


def running() -> bool:
    want = os.path.normcase(os.path.normpath(REF))
    return any(os.path.normcase(os.path.normpath(x.strip())) == want for x in vmrun("list").splitlines()[1:])


def wait_off(limit: float) -> float:
    started = time.monotonic()
    while running():
        if time.monotonic() - started > limit:
            sys.exit(f"FAIL {vm}: {REF} never stopped")
        time.sleep(3)
    return time.monotonic() - started


async def main():
    if running():
        vmrun("stop", REF, "soft")
        wait_off(300)
    async with (
        stdio_client(StdioServerParameters(command=str(VMMCP), args=["--config", config])) as (r, w),
        ClientSession(r, w) as s,
    ):
        await s.initialize()
        started = time.monotonic()
        res = await s.call_tool("open_vm", {"vm": vm})
        print(f"open_vm after {time.monotonic() - started:.0f}s: {res.structured_content or res.content}", flush=True)
        if res.is_error or not res.structured_content["started_vm"]:
            sys.exit(f"FAIL {vm}: open_vm did not start the VM")
        res = await s.call_tool("run_command", {"vm": vm, "command": "hostname"})
        print(f"run_command: {res.structured_content or res.content}", flush=True)
        res = await s.call_tool("close_vm", {"vm": vm})
        print(f"close_vm: {res.structured_content or res.content}", flush=True)
    print(f"PASS {vm}: {REF} was off {wait_off(300):.0f}s after close_vm", flush=True)
    vmrun("start", REF, "nogui")


asyncio.run(main())
