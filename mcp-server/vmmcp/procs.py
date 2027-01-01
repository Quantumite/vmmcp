"""Runs the platforms' command line tools without leaking secrets."""

from __future__ import annotations

import asyncio
import os
import platform
from collections.abc import Callable, Sequence

import anyio

from . import locate
from .errors import VmError


class Exited(VmError):
    """The program ran to its end and reported a failure. It was not killed, so its own cleanup ran."""


def cleanup(seconds: float) -> anyio.CancelScope:
    """For cleanup that awaits: `with cleanup(30): await ...`.

    When an MCP client cancels a call, every await in it is cancelled from then on, also the ones in
    a `finally`. So a request that holds the token would stay in the guest, and a copy would go on.
    Inside this block the cancel waits, for seconds at most; it arrives again at the next await after it.
    """
    return anyio.move_on_after(seconds, shield=True)


def redact(text: str, secrets: Sequence[str]) -> str:
    for secret in secrets:
        text = text.replace(secret, "[redacted]")
    return text


async def run(
    argv: list[str], *, timeout: float, secrets: Sequence[str] = (), env: dict[str, str] | None = None, started: Callable[[int], object] | None = None
) -> str:
    """Run a program to completion and return its stdout. Raises VmError on any failure.
    started is called with the process id once the program runs."""
    return (await _run(argv, None, timeout, secrets, env, started))[0]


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


# Far more than any tool prints. Some relay what a program in the guest prints, and the guest is not
# trusted: without a limit it could fill this machine's memory.
MAX_OUTPUT = 64 * 1024 * 1024


async def _communicate(proc: asyncio.subprocess.Process, stdin: bytes | None, tool: str) -> tuple[bytes, bytes]:
    """Like proc.communicate, but stops a program that prints more than MAX_OUTPUT."""
    over = False

    async def feed() -> None:
        if stdin is None or proc.stdin is None:
            return
        try:
            proc.stdin.write(stdin)
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass  # it ended without reading everything; its exit code says why
        finally:
            proc.stdin.close()

    async def read(stream: asyncio.StreamReader | None) -> bytes:
        nonlocal over
        data = bytearray()
        while stream is not None and (chunk := await stream.read(65536)):
            if over:
                continue  # only emptying the pipe: one that nobody reads is never seen to close
            data += chunk
            if len(data) > MAX_OUTPUT:
                over = True
                _kill(proc)
        return bytes(data)

    _, out, err = await asyncio.gather(feed(), read(proc.stdout), read(proc.stderr))
    await proc.wait()
    if over:
        raise VmError(f"{tool} printed more than {MAX_OUTPUT >> 20} MiB and was stopped")
    return out, err


def _kill(proc: asyncio.subprocess.Process) -> None:
    try:
        proc.kill()
    except ProcessLookupError:
        pass  # it has just ended by itself


async def _end(proc: asyncio.subprocess.Process) -> None:
    """Kill a program that was cut short, and wait until it is gone."""

    async def empty(stream: asyncio.StreamReader | None) -> None:
        while stream is not None and await stream.read(65536):
            pass

    _kill(proc)
    try:
        # Its pipes are read to their end: while one is full and unread, asyncio does not see the
        # program end. Not for ever: a child of the program may hold a pipe open.
        await asyncio.wait_for(asyncio.gather(empty(proc.stdout), empty(proc.stderr), proc.wait()), 10)
    except TimeoutError:
        pass


async def _run(argv, stdin: bytes | None, timeout: float, secrets, env, started=None) -> tuple[str, str]:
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
    if started:
        started(proc.pid)
    try:
        out, err = await asyncio.wait_for(_communicate(proc, stdin, tool), timeout)
    except TimeoutError:
        raise VmError(f"{tool} did not finish within {timeout:.0f}s") from None
    finally:
        if proc.returncode is None:
            with cleanup(15):
                await _end(proc)
    stdout = out.decode("utf-8", "replace")
    if proc.returncode:
        # vmrun reports errors on stdout, the others on stderr.
        detail = redact((err.decode("utf-8", "replace").strip() or stdout.strip())[-600:], list(secrets))
        raise Exited(f"{tool} failed with exit code {proc.returncode}: {detail}")
    return stdout, err.decode("utf-8", "replace")
