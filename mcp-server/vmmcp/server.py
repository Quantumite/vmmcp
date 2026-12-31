"""The MCP tools, and the command that runs the server over stdio."""

from __future__ import annotations

import argparse
import base64
import binascii
import contextlib
import functools
import hashlib
import importlib.metadata
import logging
import os
import sys
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .config import Config, load
from .errors import VmError
from .sessions import Manager

INSTRUCTIONS = """Work on virtual machines by name. Call open_vm first; every other tool refuses a VM that is
not open. Call close_vm when finished. A command that fails is a normal result: read exit_code and stderr."""


def _local(cfg: Config, name: str) -> Path:
    """Resolve a file name inside transfer_dir, the only host folder the LLM can use."""
    if cfg.transfer_dir is None:
        raise VmError("files on the server's machine are turned off. Set transfer_dir under [server] to allow one folder")
    root = cfg.transfer_dir.resolve()
    path = (root / name).resolve()
    if path == root or not path.is_relative_to(root):
        raise VmError("the local file must be inside transfer_dir")
    return path


def build(cfg: Config, manager: Manager | None = None) -> MCPServer:
    vms = manager or Manager(cfg)

    @contextlib.asynccontextmanager
    async def lifespan(_: MCPServer):
        try:
            yield {}
        finally:
            await vms.disconnect_all()

    # warn level: the SDK's INFO log repeats tool errors, which can quote guest output.
    server = MCPServer("vmmcp", instructions=INSTRUCTIONS, lifespan=lifespan, log_level="WARNING")

    def tool(fn):
        @functools.wraps(fn)
        async def wrapped(*args, **kwargs):
            try:
                return await fn(*args, **kwargs)
            except VmError as e:
                raise ToolError(str(e)) from None

        return server.tool()(wrapped)

    def timeout(value: float | None) -> float:
        value = cfg.default_timeout_s if value is None else value
        if not 0 < value <= cfg.max_timeout_s:
            raise VmError(f"timeout_s must be above 0 and at most {cfg.max_timeout_s:.0f}")
        return value

    @tool
    async def list_vms() -> dict[str, Any]:
        """List the VMs that can be opened, and which are open now."""
        return {
            "vms": [
                {"name": v.name, "platform": v.platform, "guest_os": v.guest_os, "channel": v.channel.type, "open": vms.is_open(v.name)}
                for v in cfg.vms.values()
            ]
        }

    @tool
    async def open_vm(vm: str) -> dict[str, Any]:
        """Open a connection to a VM by name and check that its agent answers."""
        return await vms.open(vm)

    @tool
    async def close_vm(vm: str) -> dict[str, Any]:
        """Close the connection to a VM."""
        return await vms.close(vm)

    @tool
    async def run_command(vm: str, command: str, cwd: str | None = None, timeout_s: float | None = None) -> dict[str, Any]:
        """Run a shell command on an open VM. Returns exit_code, stdout, stderr, timed_out and truncated.
        exit_code is null if the command was killed at the timeout. On a Windows guest a timeout may add
        open_windows: dialogs the command was waiting on, which nobody can see or answer there."""
        return await vms.get(vm).exec(command, cwd, timeout(timeout_s))

    @tool
    async def run_code(vm: str, code: str, interpreter: str, cwd: str | None = None, timeout_s: float | None = None) -> dict[str, Any]:
        """Run source code on an open VM with an interpreter such as python, bash or powershell.
        The agent keeps the code in a temporary file and deletes it afterwards. Same result as run_command."""
        return await vms.get(vm).exec(code, cwd, timeout(timeout_s), interpreter)

    @tool
    async def put_file(
        vm: str,
        path: str,
        content: str | None = None,
        content_base64: str | None = None,
        local_file: str | None = None,
        executable: bool = False,
    ) -> dict[str, Any]:
        """Write a file on an open VM, replacing it if it exists. path is absolute on the VM. Give exactly
        one of content (text), content_base64 (binary) or local_file (a name inside transfer_dir).
        Set executable for a program or script that you will then start with run_command. A program must be
        built for the VM's own system and processor, which open_vm reports as os and arch."""
        session = vms.get(vm)
        if sum(x is not None for x in (content, content_base64, local_file)) != 1:
            raise VmError("give exactly one of content, content_base64 or local_file")
        if content is not None:
            data = content.encode()
        elif content_base64 is not None:
            try:
                data = base64.b64decode(content_base64, validate=True)
            except (binascii.Error, ValueError):
                raise VmError("content_base64 is not valid base64") from None
        else:
            source = _local(cfg, local_file or "")
            try:
                if source.stat().st_size > cfg.max_file_bytes:
                    raise VmError(f"the file is over the {cfg.max_file_bytes} byte limit")
                data = source.read_bytes()
            except OSError as e:
                raise VmError(f"cannot read {local_file}: {e.strerror}") from None
        return await session.put(path, data, executable)

    @tool
    async def pull_file(vm: str, path: str, save_as: str | None = None) -> dict[str, Any]:
        """Read a file from an open VM. Returns text content, or base64 for binary. For large files give
        save_as, a name inside transfer_dir, to save it on the server's machine instead."""
        session = vms.get(vm)
        target = _local(cfg, save_as) if save_as is not None else None
        data = await session.get(path)
        result: dict[str, Any] = {"path": path, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        if target:
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            except OSError as e:
                raise VmError(f"cannot save {save_as}: {e.strerror}") from None
            return {**result, "saved_as": str(target)}
        if len(data) > cfg.max_inline_bytes:
            raise VmError(f"{path} is {len(data)} bytes, too large to return here. Use save_as, or read part of it with run_command")
        if any(s.encode() in data for s in session.vm.secrets):
            raise VmError(f"{path} contains this VM's token or password, so it is not returned")
        try:
            return {**result, "encoding": "text", "content": data.decode()}
        except UnicodeDecodeError:
            return {**result, "encoding": "base64", "content": base64.b64encode(data).decode()}

    return server


def _version() -> str:
    try:
        return importlib.metadata.version("vmmcp")
    except importlib.metadata.PackageNotFoundError:
        return "(not installed)"


def main() -> None:
    parser = argparse.ArgumentParser(prog="vmmcp", description="MCP server for virtual machines (stdio)")
    parser.add_argument("--config", default=os.environ.get("VMMCP_CONFIG", "vms.toml"), help="default: $VMMCP_CONFIG or ./vms.toml")
    parser.add_argument("--check", action="store_true", help="check the config file and exit")
    parser.add_argument("--version", action="version", version=f"%(prog)s {_version()}")
    args = parser.parse_args()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        cfg = load(args.config)
    except VmError as e:
        sys.exit(f"vmmcp: {e}")
    if args.check:
        print(f"OK: {', '.join(cfg.vms)}")
        return
    build(cfg).run()
