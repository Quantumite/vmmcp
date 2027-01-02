"""Measures an agent behind a serial line of a given speed, which this script imitates.

usage: python slow_serial.py ENDPOINT TOKEN_FILE [BAUD ...]

ENDPOINT is what a pipe channel's `endpoint` holds, for an agent on Linux. The bytes pass through a
relay that lets them by at BAUD / 10 a second in each direction (8 data bits, a start and a stop bit).
Without BAUD: 9600 19200 38400 115200, which takes about 7 minutes. No bytes get lost, as they can on a
real line. Run it with the Python of the environment vmmcp is installed in.
"""

import asyncio
import contextlib
import os
import secrets
import sys
import time
from collections.abc import AsyncGenerator
from pathlib import Path

from vmmcp import config, frames
from vmmcp.sessions import Manager


@contextlib.asynccontextmanager
async def slow_line(endpoint: str, rate: int) -> AsyncGenerator[str]:
    """An endpoint that leads to `endpoint` and passes `rate` bytes a second each way."""

    async def pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        free = time.monotonic()  # when the line has passed on everything so far
        while data := await reader.read(max(1, rate // 50)):
            free = max(free, time.monotonic()) + len(data) / rate
            await asyncio.sleep(free - time.monotonic())
            writer.write(data)
            await writer.drain()

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        far_reader, far_writer = await frames.connect(endpoint)
        pumps = [asyncio.create_task(pump(reader, far_writer)), asyncio.create_task(pump(far_reader, writer))]
        try:
            await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for p in pumps:
                p.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)
            writer.close()
            far_writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    try:
        yield f"tcp:127.0.0.1:{server.sockets[0].getsockname()[1]}"
    finally:
        server.close()


async def measure(endpoint: str, token: str, baud: int) -> bool:
    data, path, good = os.urandom(100_000), f"/tmp/vmmcp-slow-{secrets.token_hex(4)}", True
    async with slow_line(endpoint, baud // 10) as slow:
        vm = config.Vm("slow", "unmanaged", "slow", "linux", token, config.Channel("pipe", endpoint=slow))
        manager = Manager(config.Config({"slow": vm}))
        await manager.open("slow")
        s = manager.get("slow")

        async def step(label, call, check) -> None:
            nonlocal good
            started = time.monotonic()
            try:
                result = await call
                passed, why = bool(check(result)), ""
            except Exception as e:  # noqa: BLE001 - report every failure and go on
                passed, why = False, f" {e}"
            good &= passed
            print(f"[{'PASS' if passed else 'FAIL'}] {baud} baud: {label} ({time.monotonic() - started:.1f} s{why})", flush=True)

        text = "x" * 30_000
        await step("command", s.exec("echo hi", None, 5), lambda r: r["stdout"] == "hi\n")
        await step("command with 30 KB of output", s.exec("head -c 30000 /dev/zero | tr '\\0' x", None, 5), lambda r: r["stdout"] == text)
        await step("command of 30 KB", s.exec(f"printf %s {text} | wc -c", None, 5), lambda r: r["stdout"].strip() == "30000")
        await step("command stopped after 3 s", s.exec("sleep 60", None, 3), lambda r: r["timed_out"])
        await step("20 KB put", s.put(path, data[:20_000]), lambda r: r["bytes"] == 20_000)
        await step("20 KB pull", s.get(path), lambda r: r == data[:20_000])
        await step("100 KB put", s.put(path, data), lambda r: r["bytes"] == len(data))
        await step("100 KB pull", s.get(path), lambda r: r == data)
        await step("clean up", s.exec(f"rm -f {path}", None, 5), lambda r: r["exit_code"] == 0)
        await manager.close("slow")
    return good


async def main() -> int:
    endpoint, token_file, *speeds = sys.argv[1:]
    token = Path(token_file).read_text(encoding="utf-8").strip()
    good = [await measure(endpoint, token, int(b)) for b in speeds or (9600, 19200, 38400, 115200)]
    return 0 if all(good) else 1


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    sys.exit(asyncio.run(main()))
