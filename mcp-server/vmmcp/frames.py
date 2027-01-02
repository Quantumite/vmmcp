"""The stream encoding of the agent protocol, for serial ports, named pipes and sockets.

See protocol/PROTOCOL.md. StreamTransport lets httpx send its requests as frames, so the rest of the
server does not know which channel is in use.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import socket
import struct
import time
import zlib

import httpx

from .errors import AnswerTooLarge, VmError

MAGIC = b"VMA1"
MAX_HEADER = 16 * 1024
MAX_BODY = 64 * 1024
FIRST_BODY = 4 * 1024  # PROTOCOL.md, stream rule 1: start small, because the line may be slow
FRAME_TIME: float = 5  # rule 1: how long a later frame should take
ACK_TIMEOUT: float = 30  # rule 7
STALL = 15  # rule 6: a virtual serial port can pause for seconds
RECONNECT = 3
WRITE = 16 * 1024  # some vsock drivers lose larger writes
# A request extension: the most bytes of answer that the caller accepts. Transports stop reading there.
MAX_ANSWER = "vmmcp_max_answer"

OPS = {
    ("GET", "/health"): "health",
    ("POST", "/exec"): "exec",
    ("PUT", "/files"): "put",
    ("GET", "/files"): "get",
    ("POST", "/files/copy"): "copy",
    ("GET", "/desktop"): "desktop",
    ("POST", "/desktop/close"): "close",
}


def encode(header: dict, body: bytes = b"") -> bytes:
    head = json.dumps(header, separators=(",", ":")).encode()
    if len(head) > MAX_HEADER or len(body) > MAX_BODY:
        raise VmError("the path is too long for this channel")
    inner = struct.pack(">II", len(head), len(body)) + head + body
    return MAGIC + inner + struct.pack(">I", zlib.crc32(inner))


def next_size(size: int, sent: int, seconds: float) -> int:
    """How much body the next frame may have, after one with `sent` bytes took `seconds` to be acked.

    It never shrinks: a virtual serial port that pauses for a moment is not a slow one."""
    return min(MAX_BODY, max(size, int(sent * FRAME_TIME / max(seconds, 0.001))))


class Decoder:
    """Finds good frames in a byte stream that may contain noise or damage."""

    def __init__(self) -> None:
        self.buf = bytearray()

    def skip(self) -> None:
        """Give up on the frame at the front and look for the next one."""
        del self.buf[: len(MAGIC)]

    def next(self) -> tuple[dict, bytes] | None:
        while True:
            at = self.buf.find(MAGIC)
            if at < 0:
                # Keep only a tail that could be the start of a magic.
                keep = next((n for n in (3, 2, 1) if self.buf.endswith(MAGIC[:n])), 0)
                del self.buf[: len(self.buf) - keep]
                return None
            del self.buf[:at]
            if len(self.buf) < 12:
                return None
            head_len, body_len = struct.unpack_from(">II", self.buf, 4)
            if head_len > MAX_HEADER or body_len > MAX_BODY:
                self.skip()
                continue
            end = 12 + head_len + body_len
            if len(self.buf) < end + 4:
                return None
            if zlib.crc32(self.buf[4:end]) != struct.unpack_from(">I", self.buf, end)[0]:
                self.skip()
                continue
            try:
                header = json.loads(self.buf[12 : 12 + head_len])
            except ValueError:
                header = None
            if not isinstance(header, dict):
                self.skip()
                continue
            body = bytes(self.buf[12 + head_len : end])
            del self.buf[: end + 4]
            return header, body


def _connect_socket(family: int, address) -> socket.socket:
    # asyncio only connects internet and Unix sockets itself.
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.settimeout(8)
        sock.connect(address)
        sock.setblocking(False)
    except BaseException:
        sock.close()
        raise
    return sock


async def connect(endpoint: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Open tcp:HOST:PORT, vsock:CID:PORT, a Windows named pipe, or a Unix socket.

    To add a kind of host-to-guest socket (Hyper-V sockets are next), connect it and hand it to asyncio.
    """
    if endpoint.startswith("vsock:"):
        if not hasattr(socket, "AF_VSOCK"):
            raise VmError("this Python has no vsock support. It takes Linux, and a Python built with it: some that uv downloads are not, the system's own usually is")
        cid, port = (int(x) for x in endpoint[6:].split(":"))
        return await asyncio.open_connection(sock=await asyncio.to_thread(_connect_socket, socket.AF_VSOCK, (cid, port)))
    if endpoint.startswith("tcp:"):
        host, _, port = endpoint[4:].rpartition(":")
        return await asyncio.open_connection(host.strip("[]"), int(port))
    if endpoint.startswith("\\\\"):
        # Only the default Windows event loop has this call. Hyper-V, VMware and VirtualBox create
        # the pipe, so this side is the pipe's client.
        loop = asyncio.get_running_loop()
        create_pipe_connection = getattr(loop, "create_pipe_connection", None)
        if create_pipe_connection is None:
            raise VmError("named pipes only work when this server runs on Windows")
        reader = asyncio.StreamReader()
        protocol = asyncio.StreamReaderProtocol(reader)
        transport, _ = await create_pipe_connection(lambda: protocol, endpoint)
        return reader, asyncio.StreamWriter(transport, protocol, reader, loop)
    if not hasattr(asyncio, "open_unix_connection"):
        raise VmError(r"on Windows the endpoint must be \\.\pipe\NAME or tcp:HOST:PORT")
    return await asyncio.open_unix_connection(endpoint)


class StreamTransport(httpx.AsyncBaseTransport):
    def __init__(self, endpoint: str):
        self.endpoint = endpoint
        self._io: tuple[asyncio.StreamReader, asyncio.StreamWriter] | None = None
        self._decoder = Decoder()

    async def _connected(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if self._io is None:
            self._decoder = Decoder()
            deadline = time.monotonic() + RECONNECT
            while True:
                try:
                    self._io = await asyncio.wait_for(connect(self.endpoint), 10)
                    break
                except PermissionError:
                    # Waiting will not help. Hyper-V makes a VM's COM-port pipe for administrators only.
                    raise VmError(
                        f"cannot open {self.endpoint}: access is denied. The hypervisor lets only administrators "
                        "open this pipe (Hyper-V does): start the MCP client as administrator"
                    ) from None
                except (OSError, ValueError, TimeoutError) as e:
                    # A pipe can be gone for a moment after the last connection closed.
                    if time.monotonic() >= deadline or isinstance(e, ValueError):
                        reason = getattr(e, "strerror", None) or type(e).__name__
                        raise VmError(f"cannot open {self.endpoint}: {reason}. Is the VM running?") from None
                await asyncio.sleep(0.2)
        return self._io

    async def aclose(self) -> None:
        if self._io:
            writer, self._io = self._io[1], None
            writer.close()

    async def _send(self, header: dict, body: bytes = b"") -> None:
        writer = (await self._connected())[1]
        try:
            frame = memoryview(encode(header, body))
            for i in range(0, len(frame), WRITE):
                writer.write(frame[i : i + WRITE])
                await writer.drain()
        except OSError:
            await self.aclose()
            raise httpx.WriteError("the channel closed") from None

    async def _receive(self, rid: str, timeout: float) -> tuple[dict, bytes]:
        """Next frame for this request. Skips noise, echoes of our own frames, and stale answers."""
        reader = (await self._connected())[0]
        deadline = time.monotonic() + timeout
        while True:
            while frame := self._decoder.next():
                header = frame[0]
                if header.get("id") == rid and "op" not in header and ("status" in header or "ack" in header):
                    return frame
            left = deadline - time.monotonic()
            if left <= 0:
                raise httpx.ReadTimeout("no answer")
            partial = bool(self._decoder.buf)
            try:
                data = await asyncio.wait_for(reader.read(65536), min(left, STALL) if partial else left)
            except TimeoutError:
                if partial:
                    self._decoder.skip()
                continue
            except OSError:
                data = b""
            if not data:
                await self.aclose()
                raise httpx.ReadError("the channel closed")
            self._decoder.buf += data

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        op = OPS[request.method, request.url.path]
        rid = secrets.token_hex(8)
        first = {"v": 1, "id": rid, "op": op, "token": request.headers["Authorization"].removeprefix("Bearer ")}
        if op in ("put", "get"):
            first["path"] = request.url.params["path"]
        if op == "put" and request.url.params.get("executable") == "true":
            first["executable"] = True
        wait = request.extensions.get("timeout", {}).get("read") or 60

        answer = None
        seq, at, size = 0, 0, FIRST_BODY
        while True:
            chunk = body[at : at + size]
            at += len(chunk)
            more = at < len(body)
            head = first if seq == 0 else {"v": 1, "id": rid}
            started = time.monotonic()
            await self._send({**head, "seq": seq, "more": more}, chunk)
            if not more:
                break
            header, data = await self._receive(rid, ACK_TIMEOUT)
            if "status" in header:  # refused early, for example a bad token
                answer = header, data
                break
            if header["ack"] != seq:
                raise httpx.ReadError("the transfer lost its place")
            size = next_size(size, len(chunk), time.monotonic() - started)
            seq += 1
        header, data = answer or await self._receive(rid, wait)
        status, body, seq = header.get("status"), bytearray(data), 0
        limit = request.extensions.get(MAX_ANSWER)
        while header.get("more"):
            if not data:  # only the last frame may be empty: empty ones could go on for ever
                await self.aclose()
                raise httpx.ReadError("the agent sent an empty frame in the middle of an answer")
            await self._send({"v": 1, "id": rid, "ack": seq})
            header, data = await self._receive(rid, ACK_TIMEOUT)
            seq += 1
            if header.get("seq") != seq:
                raise httpx.ReadError("the transfer lost its place")
            body += data
            if limit is not None and len(body) > limit:
                await self.aclose()  # the agent gives up when no ack comes, or at the next request
                raise AnswerTooLarge(limit)
        if not isinstance(status, int) or not 200 <= status <= 599:
            raise httpx.ReadError("the agent sent a bad status")
        return httpx.Response(status, content=bytes(body))
