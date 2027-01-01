"""Open VM connections and the operations on them."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import secrets as rnd
import stat
import time
from pathlib import Path

import httpx

from .channels import Channel, channel_for
from .config import Config, SharedFolder, Vm
from .errors import AnswerTooLarge, VmError
from .frames import MAX_ANSWER
from .procs import redact
from .providers import VmProvider, provider_for

RECONNECT = 5
# The least that an answer which is not a file may be: a command's result is two streams of the agent's
# max_output_bytes (1 MiB each unless its config says otherwise), up to six times as long in JSON.
RESULT_BYTES = 16 * 1024 * 1024


class Session:
    """One open connection."""

    def __init__(self, cfg: Config, vm: Vm, channel: Channel, client: httpx.AsyncClient):
        self.cfg, self.vm, self.channel, self.client = cfg, vm, channel, client
        self.started_vm = False
        self.desktop = False  # the agent's health says it has a desktop helper
        self._turn = asyncio.Lock() if channel.one_at_a_time else contextlib.nullcontext()

    async def _call(self, method: str, path: str, *, timeout: float, **kw) -> httpx.Response:
        deadline = time.monotonic() + RECONNECT
        try:
            async with self._turn:
                while True:
                    try:
                        r = await self._read(method, path, timeout, kw)
                        break
                    except httpx.ConnectError as e:
                        # Nothing was sent, so trying again cannot run a command twice. The agent may be restarting.
                        if time.monotonic() >= deadline or "certificate" in str(e).lower():
                            raise VmError(f"cannot connect to the agent on {self.vm.name}: {e}") from None
                    await asyncio.sleep(0.3)
        except httpx.TimeoutException:
            raise NoAnswer(f"the agent on {self.vm.name} did not answer in time") from None
        except httpx.HTTPError as e:
            raise VmError(f"lost contact with the agent on {self.vm.name} ({type(e).__name__})") from None
        except RuntimeError:
            raise VmError(f"{self.vm.name} was closed while the call was running") from None
        if r.status_code == 401:
            raise AuthError(f"the agent on {self.vm.name} refused the token in the config file")
        if r.status_code >= 400:
            try:
                detail = str(r.json()["error"])[:500]
            except (ValueError, KeyError, TypeError):
                detail = "no details"
            raise VmError(f"the agent on {self.vm.name} answered {r.status_code}: {redact(detail, self.vm.secrets)}")
        return r

    async def _read(self, method: str, path: str, timeout: float, kw: dict) -> httpx.Response:
        """One request and its whole answer, which has a largest size: the agent is in the guest, and
        must not decide how much of this machine's memory an answer takes. A file may be as large as
        the config allows. Every other answer is small, but a command's result is not tiny, and it
        must not be lost to a low file limit after the command has run."""
        limit = self.cfg.max_file_bytes
        if (method, path) != ("GET", "/files"):
            limit = max(limit, RESULT_BYTES)
        # identity: the agent never compresses, and a compressed answer could unpack to any size.
        headers = {"Authorization": f"Bearer {self.vm.token}", "Accept-Encoding": "identity"}
        request = self.client.stream(
            method, path, headers=headers, timeout=httpx.Timeout(timeout, connect=10), extensions={MAX_ANSWER: limit}, **kw
        )
        async with request as r:
            declared = r.headers.get("Content-Length", "")
            if r.headers.get("Content-Encoding", "identity") != "identity":
                raise VmError(f"the agent on {self.vm.name} compressed its answer, which the protocol does not allow")
            if declared.isdigit() and int(declared) > limit:
                raise AnswerTooLarge(limit)
            body = bytearray()  # not a list of parts: an agent could send them a byte at a time
            async for chunk in r.aiter_bytes():
                body += chunk
                if len(body) > limit:
                    raise AnswerTooLarge(limit)
        keep = {k: r.headers[k] for k in ("X-Content-SHA256",) if k in r.headers}
        return httpx.Response(r.status_code, headers=keep, content=bytes(body))

    @staticmethod
    def _json(r: httpx.Response) -> dict:
        try:
            data = r.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise VmError("the agent's answer was not the expected JSON")
        return data

    async def health(self, timeout: float = 15) -> dict:
        return self._json(await self._call("GET", "/health", timeout=timeout))

    def _need_desktop(self) -> None:
        # An agent without a helper ignores the session field, and would run the command unseen.
        if not self.desktop:
            raise VmError(
                f"the agent on {self.vm.name} has no desktop helper. It needs a Windows guest and the agent "
                "installed with install.ps1 -Desktop; reopen the VM after installing it"
            )

    async def exec(
        self,
        command: str,
        cwd: str | None,
        timeout_s: float,
        interpreter: str | None = None,
        session: str | int | None = None,
        detach: bool = False,
    ) -> dict:
        body: dict = {"command": command, "timeout_s": timeout_s}
        if cwd:
            body["cwd"] = cwd
        if interpreter:
            body["interpreter"] = interpreter
        if session not in (None, "service"):
            if not (session == "desktop" or (isinstance(session, int) and not isinstance(session, bool) and session > 0)):
                raise VmError('session must be "service", "desktop" or a session id that list_desktop shows')
            self._need_desktop()
            body["session"] = session
        if detach:
            if "session" not in body:
                raise VmError('detach needs session "desktop" or a session id')
            body["detach"] = True
        data = self._json(await self._call("POST", "/exec", json=body, timeout=timeout_s + 15))
        out, cut_out = self._clip(str(data.get("stdout", "")))
        err, cut_err = self._clip(str(data.get("stderr", "")))
        result = {
            "exit_code": data.get("exit_code"),
            "stdout": out,
            "stderr": err,
            "timed_out": bool(data.get("timed_out")),
            "truncated": bool(data.get("truncated")) or cut_out or cut_err,
        }
        windows = data.get("open_windows")
        if isinstance(windows, list) and windows:
            result["open_windows"] = self._windows(windows)
        if isinstance(data.get("handle"), str):  # a detached program that still runs
            result["handle"] = data["handle"][:100]
            result["pid"] = data.get("pid") if isinstance(data.get("pid"), int) else None
            result["windows"] = self._windows(data.get("windows"))
        return result

    def _windows(self, windows) -> list[str]:
        # Written by programs in the guest: text only, a few lines, nothing secret.
        if not isinstance(windows, list):
            return []
        return [self._clip(str(w))[0][:1000] for w in windows[:10]]

    async def desktop_list(self) -> dict:
        self._need_desktop()
        data = self._json(await self._call("GET", "/desktop", timeout=30))
        sessions = []
        for s in data.get("sessions") or []:
            if not isinstance(s, dict):
                continue
            programs = [
                {
                    "handle": str(p.get("handle", ""))[:100],
                    "pid": p.get("pid"),
                    "command": self._clip(str(p.get("command", "")))[0][:300],
                    "windows": self._windows(p.get("windows")),
                }
                for p in s.get("programs") or []
                if isinstance(p, dict)
            ]
            sessions.append(
                {"id": s.get("id"), "user": str(s.get("user", "")), "state": str(s.get("state", "")), "helper": bool(s.get("helper")), "programs": programs}
            )
        return {"sessions": json.loads(redact(json.dumps(sessions), self.vm.secrets))}

    async def desktop_close(self, handle: str | None, grace_s: float) -> dict:
        self._need_desktop()
        if not 0 <= grace_s <= 60:
            raise VmError("grace_s must be from 0 to 60")
        data = self._json(await self._call("POST", "/desktop/close", json={"handle": handle, "grace_s": grace_s}, timeout=grace_s + 30))
        programs = [
            {
                "handle": str(p.get("handle", ""))[:100],
                "how": str(p.get("how", "")),
                "exit_code": p.get("exit_code") if isinstance(p.get("exit_code"), int) else None,
                "windows": self._windows(p.get("windows")),
            }
            for p in data.get("programs") or []
            if isinstance(p, dict)
        ]
        result: dict = {"programs": programs}
        errors = data.get("errors")
        if isinstance(errors, list) and errors:  # sessions whose helper could not close everything
            result["errors"] = [self._clip(str(e))[0][:500] for e in errors[:10]]
        return result

    def _clip(self, text: str) -> tuple[str, bool]:
        text, limit = redact(text, self.vm.secrets), self.cfg.max_output_chars
        if len(text) <= limit:
            return text, False
        half = limit // 2
        return f"{text[:half]}\n[... {len(text) - 2 * half} characters left out ...]\n{text[-half:]}", True

    async def put(self, path: str, data: bytes, executable: bool = False) -> dict:
        if len(data) > self.cfg.max_file_bytes:
            raise VmError(f"the file is over the {self.cfg.max_file_bytes} byte limit")
        digest = hashlib.sha256(data).hexdigest()
        if self.vm.shared_folder:
            result = await self._put_shared(self.vm.shared_folder, path, data, executable)
        else:
            params = {"path": path, **({"executable": "true"} if executable else {})}
            result = self._json(await self._call("PUT", "/files", params=params, content=data, timeout=600))
        if result.get("sha256") != digest:
            raise VmError(f"{path} was damaged on the way to {self.vm.name}: checksums differ")
        return {"path": path, "bytes": len(data), "sha256": digest}

    async def get(self, path: str) -> bytes:
        if self.vm.shared_folder:
            data, digest = await self._get_shared(self.vm.shared_folder, path)
        else:
            r = await self._call("GET", "/files", params={"path": path}, timeout=600)
            data, digest = r.content, r.headers.get("X-Content-SHA256")
        if len(data) > self.cfg.max_file_bytes:
            raise VmError(f"the file is over the {self.cfg.max_file_bytes} byte limit")
        if digest and digest.lower() != hashlib.sha256(data).hexdigest():
            raise VmError(f"{path} was damaged on the way from {self.vm.name}: checksums differ")
        return data

    # Shared folder: the file passes through a temporary name in the folder, and the agent copies
    # it to or from the real path. The guest can write to this folder too, so it is not trusted.

    def _staging(self, folder: SharedFolder) -> tuple[Path, str]:
        name = f".vmmcp-{rnd.token_hex(12)}"
        sep = "\\" if self.vm.guest_os == "windows" else "/"
        return folder.host_path / name, folder.guest_path.rstrip("\\/") + sep + name

    async def _put_shared(self, folder: SharedFolder, path: str, data: bytes, executable: bool) -> dict:
        host, guest = self._staging(folder)
        try:
            await asyncio.to_thread(_write_new, host, data)
            body = {"src": guest, "dst": path, **({"executable": True} if executable else {})}
            return self._json(await self._call("POST", "/files/copy", json=body, timeout=600))
        finally:
            _remove(host)

    async def _get_shared(self, folder: SharedFolder, path: str) -> tuple[bytes, str | None]:
        host, guest = self._staging(folder)
        try:
            r = self._json(await self._call("POST", "/files/copy", json={"src": path, "dst": guest}, timeout=600))
            return await asyncio.to_thread(_read_plain, host, self.cfg.max_file_bytes), r.get("sha256")
        finally:
            _remove(host)

    async def disconnect(self) -> None:
        await self.client.aclose()


class AuthError(VmError):
    pass


class NoAnswer(VmError):
    pass


_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)


def _write_new(path: Path, data: bytes) -> None:
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o666)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
    except OSError as e:
        raise VmError(f"cannot write to the shared folder: {e.strerror}") from None


def _read_plain(path: Path, limit: int) -> bytes:
    """Read a regular file only. A guest could plant a link here to make the host read its own files."""
    try:
        if path.is_symlink():
            raise VmError("refused: the guest put a link in the shared folder")
        fd = os.open(path, os.O_RDONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise VmError("refused: not a regular file in the shared folder")
            return f.read(limit + 1)
    except OSError as e:
        raise VmError(f"cannot read from the shared folder: {e.strerror}") from None


def _remove(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink()


class Manager:
    """Tracks which VMs are open. Everything else refuses to touch a VM that is not."""

    def __init__(self, cfg: Config, make_provider=provider_for, make_channel=channel_for, retry_delay: float = 2):
        self.cfg, self._make_provider, self._make_channel, self._delay = cfg, make_provider, make_channel, retry_delay
        self._open: dict[str, Session] = {}
        self._locks = {name: asyncio.Lock() for name in cfg.vms}

    def _vm(self, name: str) -> Vm:
        try:
            return self.cfg.vms[name]
        except KeyError:
            raise VmError(f"no VM named {name!r} in the config. Known: {', '.join(self.cfg.vms)}") from None

    def is_open(self, name: str) -> bool:
        return name in self._open

    def get(self, name: str) -> Session:
        self._vm(name)
        if name not in self._open:
            raise VmError(f"{name} is not open. Call open_vm first")
        return self._open[name]

    async def open(self, name: str) -> dict:
        vm = self._vm(name)
        async with self._locks[name]:
            if name in self._open:
                return {"vm": name, "status": "already open", "started_vm": False}
            started = False
            if vm.start_on_open:
                provider: VmProvider = self._make_provider(self.cfg, vm)
                if not await provider.is_running():
                    await provider.start()
                    started = True
            channel = self._make_channel(self.cfg, vm)
            deadline = time.monotonic() + (vm.ready_timeout_s if started else 0)
            while True:
                session = None
                try:
                    session = Session(self.cfg, vm, channel, await channel.start())
                    health = await self._first_health(session)
                    break
                except BaseException as e:
                    if session:
                        await session.disconnect()
                    # A VM that was just started needs time to boot. A wrong token will not fix itself.
                    if not isinstance(e, VmError) or isinstance(e, AuthError) or time.monotonic() >= deadline:
                        if started and isinstance(e, VmError):
                            raise VmError(f"{e}. The VM was started and is still running") from None
                        raise
                await asyncio.sleep(self._delay)
            session.started_vm = started
            session.desktop = health.get("desktop") is True
            self._open[name] = session
            info: dict = {k: health[k] for k in ("os", "arch", "hypervisor", "version", "hostname") if isinstance(health.get(k), str) and health[k]}
            info = json.loads(redact(json.dumps(info), vm.secrets))
            if session.desktop:
                info["desktop"] = True
            return {"vm": name, "status": "open", "started_vm": started, "agent": info}

    @staticmethod
    async def _first_health(session: Session) -> dict:
        # A serial port says nothing when no agent is listening, for example while it restarts, so
        # ask again. Only health may be repeated like this: a command must not run twice.
        for _ in range(3 if session.channel.one_at_a_time else 0):
            with contextlib.suppress(NoAnswer):
                return await session.health(5)
        return await session.health()

    async def close(self, name: str) -> dict:
        vm = self._vm(name)
        async with self._locks[name]:
            session = self.get(name)
            del self._open[name]
            await session.disconnect()
            shut = vm.on_close == "shutdown" and session.started_vm
            if shut:
                await self._make_provider(self.cfg, vm).shutdown()
            return {"vm": name, "status": "closed", "shutdown_requested": shut}

    async def disconnect_all(self) -> None:
        """The MCP client went away: drop connections, but leave the VMs as they are."""
        while self._open:
            _, session = self._open.popitem()
            await session.disconnect()
