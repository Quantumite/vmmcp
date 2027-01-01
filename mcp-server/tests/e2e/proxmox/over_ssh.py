"""The server on the Proxmox node, started over SSH the way an MCP client on another machine starts it.

usage: python over_ssh.py USER@NODE REMOTE-CONFIG VM [ssh option ...]

Runs `ssh -T USER@NODE vmmcp --config REMOTE-CONFIG` and checks list_vms, open_vm, run_command, run_code
and close_vm on VM through that stdio. Files are not compared: they stay on the node. The ssh options
(for example -i KEY) come after the VM. See docs/proxmox.md.
"""

import asyncio
import os
import shutil
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

target, remote_config, vm, *options = sys.argv[1:]
failed = 0


def ssh() -> str:
    """Windows' own OpenSSH by its full path: MCP clients may start servers without PATH."""
    found = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "OpenSSH", "ssh.exe") if os.name == "nt" else shutil.which("ssh")
    if not found:
        sys.exit("ssh not found")
    return found


async def step(s, label, tool, args, check):
    global failed
    r = await s.call_tool(tool, args)
    data = r.structured_content or {}
    ok = not r.is_error and check(data)
    failed += not ok
    print(f"[{'PASS' if ok else 'FAIL'}] {label}: {data or r.content}", flush=True)


async def main():
    remote = ["vmmcp", "--config", remote_config]
    params = StdioServerParameters(command=ssh(), args=[*options, "-o", "BatchMode=yes", "-T", target, *remote])
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        await step(s, "list_vms", "list_vms", {}, lambda d: any(v["name"] == vm for v in d["vms"]))
        await step(s, "open_vm", "open_vm", {"vm": vm}, lambda d: d["status"] in ("open", "already open"))
        await step(s, "run_command", "run_command", {"vm": vm, "command": "hostname"}, lambda d: d["exit_code"] == 0)
        await step(s, "run_code", "run_code", {"vm": vm, "interpreter": "sh", "code": "echo $((6 * 7))"}, lambda d: d["stdout"].strip() == "42")
        await step(s, "close_vm", "close_vm", {"vm": vm}, lambda d: d["status"] == "closed")
    print(f"{5 - failed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


asyncio.run(main())
