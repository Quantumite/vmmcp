"""KVM/QEMU through libvirt's virsh. With a qemu+ssh:// URI the server need not run on the VM host."""

from __future__ import annotations

import asyncio
import base64
import json
import time

from . import locate, procs
from .config import Config, Vm
from .errors import AnswerTooLarge, VmError


def _unreadable() -> VmError:
    return VmError("the QEMU guest agent sent an answer that this server cannot read")


class Virsh:
    def __init__(self, cfg: Config, vm: Vm):
        self.cfg, self.vm = cfg, vm

    async def run(self, command: str, *args: str) -> str:
        argv = [locate.tool(self.cfg, "virsh"), "-q", "-c", self.vm.libvirt_uri, command, "--domain", self.vm.ref, *args]
        return await procs.run(argv, timeout=120)

    async def agent(self, *calls: tuple[str, dict]) -> list:
        """Call the QEMU guest agent. The calls go in on stdin, not as arguments, because they carry
        the VM agent's token and the host's process list is public."""
        quoted = self.vm.ref.replace("'", "'\\''")
        lines = []
        for name, args in calls:
            call = json.dumps({"execute": name, "arguments": args}).replace("'", "\\u0027")
            lines.append(f"qemu-agent-command --domain '{quoted}' --timeout 30 --cmd '{call}'\n")
        out, err = await procs.run_with_input(
            [locate.tool(self.cfg, "virsh"), "-q", "-c", self.vm.libvirt_uri], "".join(lines), timeout=60 + 5 * len(calls), secrets=self.vm.secrets
        )
        # virsh echoes its input, but only an answer starts a line like this. It reports errors on
        # stderr and still exits with 0.
        try:
            answers = [json.loads(line)["return"] for line in out.splitlines() if line.startswith('{"return":')]
        except (ValueError, KeyError, TypeError):
            raise _unreadable() from None
        if len(answers) != len(calls):
            raise VmError(f"QEMU guest agent: {err.strip().removeprefix('error: ')[:400] or 'no answer'}")
        return answers

    async def guest_exec(self, argv: list[str], timeout: float) -> int:
        try:
            pid = (await self.agent(("guest-exec", {"path": argv[0], "arg": argv[1:]})))[0]["pid"]
        except (KeyError, TypeError):
            raise _unreadable() from None
        deadline, delay = time.monotonic() + timeout, 0.05
        while time.monotonic() < deadline:
            status = (await self.agent(("guest-exec-status", {"pid": pid})))[0]
            if not isinstance(status, dict):
                raise _unreadable()
            if status.get("exited"):
                return status.get("exitcode", -1)
            await asyncio.sleep(delay)
            delay = min(delay * 1.5, 2)
        raise VmError(f"the guest program did not finish within {timeout:.0f}s")

    # Much larger writes make the guest agent stop answering for a while (seen with QEMU 8.2).
    WRITE, BATCH, READ, SHORT_READS = 48_000, 16, 1_000_000, 64

    async def write(self, path: str, data: bytes) -> None:
        handle = (await self.agent(("guest-file-open", {"path": path, "mode": "wb"})))[0]
        try:
            chunks = [data[i : i + self.WRITE] for i in range(0, len(data), self.WRITE)]
            for i in range(0, len(chunks), self.BATCH):
                batch = chunks[i : i + self.BATCH]
                calls = [("guest-file-write", {"handle": handle, "buf-b64": base64.b64encode(c).decode()}) for c in batch]
                answers = await self.agent(*calls)
                if [a.get("count") if isinstance(a, dict) else None for a in answers] != [len(c) for c in batch]:
                    raise VmError("the guest's disk may be full: a temporary file was cut short")
        finally:
            with procs.cleanup(30):
                await self.agent(("guest-file-close", {"handle": handle}))

    async def read(self, path: str, limit: int | None = None) -> bytes:
        """The file's bytes. Over limit bytes it raises: the guest decides how long the file is."""
        handle = (await self.agent(("guest-file-open", {"path": path, "mode": "rb"})))[0]
        try:
            data, reads = bytearray(), 0
            while True:
                r = (await self.agent(("guest-file-read", {"handle": handle, "count": self.READ})))[0]
                try:
                    data += base64.b64decode(r["buf-b64"], validate=True)
                    done = r["eof"] or not r["count"]
                except (KeyError, TypeError, ValueError):
                    raise _unreadable() from None
                if limit is not None and len(data) > limit:
                    raise AnswerTooLarge(limit)
                if done:
                    return bytes(data)
                # Each read starts virsh once. A guest agent that hands out a byte at a time must not
                # keep this going: the file's own parts come READ bytes at a time.
                reads += 1
                if reads > len(data) // self.READ + self.SHORT_READS:
                    raise VmError("the QEMU guest agent returned the answer in too many small parts")
        finally:
            with procs.cleanup(30):
                await self.agent(("guest-file-close", {"handle": handle}))
