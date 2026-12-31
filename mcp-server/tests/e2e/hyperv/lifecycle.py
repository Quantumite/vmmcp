"""open_vm on a stopped VM must start it, and close_vm must shut it down (start_on_open, on_close).

usage: python lifecycle.py CONFIG VM HYPERV-NAME

CONFIG must give VM start_on_open = true and on_close = "shutdown". Needs Hyper-V rights, and the VM is
left running at the end. See docs/hyperv.md.
"""

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

config, vm, ref = sys.argv[1:4]
VMMCP = Path(sys.executable).with_name("vmmcp.exe" if os.name == "nt" else "vmmcp")


def ps(command: str) -> str:
    """Runs a Hyper-V cmdlet with the VM name in the environment, never in the script text."""
    env = {**os.environ, "VMMCP_TEST_VM": ref}
    return subprocess.run(["powershell", "-NoProfile", "-Command", command], env=env, capture_output=True, text=True, check=True).stdout.strip()


def wait_for(state: str, limit: float) -> float:
    started = time.monotonic()
    while ps("(Get-VM -Name $env:VMMCP_TEST_VM).State") != state:
        if time.monotonic() - started > limit:
            sys.exit(f"FAIL {vm}: {ref} never reached {state}")
        time.sleep(3)
    return time.monotonic() - started


async def main():
    ps("Stop-VM -Name $env:VMMCP_TEST_VM")  # a clean shutdown through the integration services
    wait_for("Off", 300)
    async with stdio_client(StdioServerParameters(command=str(VMMCP), args=["--config", config])) as (r, w), ClientSession(r, w) as s:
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
    print(f"PASS {vm}: {ref} was Off {wait_for('Off', 300):.0f}s after close_vm", flush=True)
    ps("Start-VM -Name $env:VMMCP_TEST_VM")


asyncio.run(main())
