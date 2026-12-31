"""Runs inside the outer guest, against the inner guest over a real AF_VSOCK connection."""

import asyncio
import base64
import random
import sys
import time
from pathlib import Path

from mcp import Client

from vmmcp import config, frames
from vmmcp.server import build

NEST = Path(sys.argv[1])
frames.ACK_TIMEOUT = 300  # a hundred times slower than a real guest: slow is fine here, hanging is not


async def ok(c, tool, **args):
    r = await c.call_tool(tool, args)
    assert not r.is_error, r.content
    return r.structured_content


async def main():
    async with Client(build(config.load(NEST / "vms.toml"))) as c:
        for _ in range(int(sys.argv[2]) if len(sys.argv) > 2 else 40):  # emulation inside emulation boots slowly
            r = await c.call_tool("open_vm", {"vm": "inner"})
            if not r.is_error:
                break
            print(getattr(r.content[0], "text", r.content), flush=True)
            await asyncio.sleep(3)
        print("opened", r.structured_content, flush=True)
        r = await ok(c, "run_command", vm="inner", command="echo out; echo err >&2; exit 3", timeout_s=300)
        assert (r["exit_code"], r["stdout"], r["stderr"]) == (3, "out\n", "err\n"), r
        program = (NEST / "program").read_bytes()
        await ok(c, "put_file", vm="inner", path="/tmp/program", content_base64=base64.b64encode(program).decode(), executable=True)
        r = await ok(c, "run_command", vm="inner", command="/tmp/program one", timeout_s=300)
        print("program ran", r, flush=True)
        assert (r["exit_code"], r["stdout"]) == (7, "linux/amd64 [one] 1\n"), r
        big = random.Random(2).randbytes(2_000_000)
        Path("/tmp/big").write_bytes(big)
        t = time.monotonic()
        await ok(c, "put_file", vm="inner", path="/tmp/big", local_file="big")
        print(f"put 2 MB in {time.monotonic() - t:.1f}s", flush=True)
        t = time.monotonic()
        await ok(c, "pull_file", vm="inner", path="/tmp/big", save_as="big-back")
        assert Path("/tmp/big-back").read_bytes() == big
        print(f"pulled 2 MB in {time.monotonic() - t:.1f}s", flush=True)
        await ok(c, "close_vm", vm="inner")
        await ok(c, "open_vm", vm="inner")
        await ok(c, "close_vm", vm="inner")
        r = await c.call_tool("run_command", {"vm": "inner", "command": "true"})
        assert r.is_error
    print("vsock job passed", flush=True)


asyncio.run(main())
