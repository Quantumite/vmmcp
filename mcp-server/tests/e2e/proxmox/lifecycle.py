"""open_vm on a stopped VM must start it, and close_vm must shut it down (start_on_open, on_close).

usage: python lifecycle.py CONFIG VM

CONFIG must give VM start_on_open = true, on_close = "shutdown", its VMID as ref and a [vms.VM.proxmox]
table. This script asks the same API whether the VM runs. The VM is left running at the end. See
docs/proxmox.md.
"""

import asyncio
import os
import ssl
import sys
import time
import tomllib
from pathlib import Path

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

config, vm = sys.argv[1:3]
VMMCP = Path(sys.executable).with_name("vmmcp.exe" if os.name == "nt" else "vmmcp")
VM = tomllib.loads(Path(config).read_text())["vms"][vm]
PVE = VM["proxmox"]
TOKEN = Path(PVE["api_token_file"]).read_text().strip() if "api_token_file" in PVE else os.environ[PVE["api_token_env"]]
BASE = f"{PVE['api_url'].rstrip('/')}/api2/json/nodes/{PVE['node']}/qemu/{VM['ref']}"
API = httpx.Client(headers={"Authorization": f"PVEAPIToken={TOKEN}"}, verify=ssl.create_default_context(cafile=PVE.get("ca_file")))


def status() -> str:
    r = API.get(f"{BASE}/status/current")
    r.raise_for_status()
    return r.json()["data"]["status"]


def wait_off(limit: float) -> float:
    started = time.monotonic()
    while status() != "stopped":
        if time.monotonic() - started > limit:
            sys.exit(f"FAIL {vm}: VMID {VM['ref']} never stopped")
        time.sleep(3)
    return time.monotonic() - started


async def main():
    if status() != "stopped":
        API.post(f"{BASE}/status/shutdown").raise_for_status()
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
    print(f"PASS {vm}: VMID {VM['ref']} was off {wait_off(300):.0f}s after close_vm", flush=True)
    API.post(f"{BASE}/status/start").raise_for_status()


asyncio.run(main())
