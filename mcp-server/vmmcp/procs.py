"""Runs the platforms' command line tools without leaking secrets."""

from __future__ import annotations

import asyncio
import os
import platform
from collections.abc import Sequence

from . import locate
from .errors import VmError


def redact(text: str, secrets: Sequence[str]) -> str:
    for secret in secrets:
        text = text.replace(secret, "[redacted]")
    return text


async def run(argv: list[str], *, timeout: float, secrets: Sequence[str] = (), env: dict[str, str] | None = None) -> str:
    """Run a program to completion and return its stdout. Raises VmError on any failure."""
    return (await _run(argv, None, timeout, secrets, env))[0]


async def run_with_input(argv: list[str], text: str, *, timeout: float, secrets: Sequence[str] = ()) -> tuple[str, str]:
    """The same, feeding text on stdin. Returns stdout and redacted stderr."""
    out, err = await _run(argv, text.encode(), timeout, secrets, None)
    return out, redact(err, list(secrets))


def environment(extra: dict[str, str] | None = None) -> dict[str, str]:
    """This process's environment plus extra, with what the platforms' tools need and MCP clients may drop.

    An MCP client may start the server with only a short list of variables. Without COMPUTERNAME, every
    Hyper-V cmdlet fails with "Value cannot be null. Parameter name: name".
    """
    env = dict(os.environ)
    if os.name == "nt":
        if not env.get("COMPUTERNAME"):
            env["COMPUTERNAME"] = platform.node()
        if not env.get("SystemRoot"):  # without it, Windows programs fail in odd ways (sockets, crypto)
            env["SystemRoot"] = locate.windows_folder()
    return {**env, **(extra or {})}


async def _run(argv, stdin: bytes | None, timeout: float, secrets, env) -> tuple[str, str]:
    tool = os.path.basename(argv[0])
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL if stdin is None else asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=environment(env),
        )
    except OSError as e:
        raise VmError(f"cannot run {tool}: {e.strerror}. Is it installed on the machine running this server?") from None
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin), timeout)
    except TimeoutError:
        raise VmError(f"{tool} did not finish within {timeout:.0f}s") from None
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    stdout = out.decode("utf-8", "replace")
    if proc.returncode:
        # vmrun reports errors on stdout, the others on stderr.
        detail = redact((err.decode("utf-8", "replace").strip() or stdout.strip())[-600:], list(secrets))
        raise VmError(f"{tool} failed with exit code {proc.returncode}: {detail}")
    return stdout, err.decode("utf-8", "replace")
