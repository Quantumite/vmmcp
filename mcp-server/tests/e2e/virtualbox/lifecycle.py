"""open_vm on a stopped VM must start it, and close_vm must shut it down (start_on_open, on_close).

usage: python lifecycle.py CONFIG VM VIRTUALBOX-NAME

CONFIG must give VM start_on_open = true and on_close = "shutdown", and may set [server] vboxmanage.
A Windows guest needs Guest Additions for the shutdown: it ignores the ACPI power button at the
logon screen.
The VM is left running at the end, headless. See docs/virtualbox.md.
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

config, vm, ref = sys.argv[1:4]
VMMCP = Path(sys.executable).with_name("vmmcp.exe" if os.name == "nt" else "vmmcp")
VBOX = tomllib.loads(Path(config).read_text()).get("server", {}).get("vboxmanage", "VBoxManage")


def vbox(*args: str) -> str:
    return subprocess.run([VBOX, *args], capture_output=True, text=True, check=True).stdout


def state() -> str:
    line = next(x for x in vbox("showvminfo", ref, "--machinereadable").splitlines() if x.startswith("VMState="))
    return line.split("=", 1)[1].strip('"')


def wait_for(wanted: str, limit: float) -> float:
    started = time.monotonic()
    while state() != wanted:
        if time.monotonic() - started > limit:
            sys.exit(f"FAIL {vm}: {ref} never reached {wanted}")
        time.sleep(3)
    return time.monotonic() - started


async def main():
    if state() != "poweroff":
        try:
            vbox("controlvm", ref, "shutdown")  # through Guest Additions, as on_close does
        except subprocess.CalledProcessError:
            vbox("controlvm", ref, "acpipowerbutton")
        wait_for("poweroff", 300)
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
    print(f"PASS {vm}: {ref} was off {wait_for('poweroff', 300):.0f}s after close_vm", flush=True)
    vbox("startvm", ref, "--type", "headless")


asyncio.run(main())
