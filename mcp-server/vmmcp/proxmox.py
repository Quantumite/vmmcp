"""The few Proxmox VE API calls this server needs. Works from any machine that reaches the API."""

from __future__ import annotations

import asyncio
import ssl
import time

import httpx

from .config import Vm
from .errors import VmError


class ProxmoxApi:
    def __init__(self, vm: Vm):
        p = vm.proxmox
        assert p is not None  # noqa: S101 - config.py requires [vms.NAME.proxmox] for guest tools and start_on_open, the only users
        self._base = f"{p.api_url.rstrip('/')}/api2/json/nodes/{p.node}/qemu/{vm.ref}"
        self._headers = {"Authorization": f"PVEAPIToken={p.api_token}"}
        self._verify = ssl.create_default_context(cafile=p.ca_file)

    async def call(self, method: str, path: str, *, params=None, data=None):
        try:
            async with httpx.AsyncClient(headers=self._headers, verify=self._verify, timeout=60, trust_env=False) as c:
                r = await c.request(method, f"{self._base}/{path}", params=params, data=data)
        except httpx.HTTPError as e:
            raise VmError(f"cannot reach the Proxmox API: {type(e).__name__}") from None
        if r.status_code >= 400:
            raise VmError(f"Proxmox API {path} failed: {r.status_code} {r.reason_phrase}")
        return r.json().get("data")

    async def guest_exec(self, argv: list[str], timeout: float) -> int:
        pid = (await self.call("POST", "agent/exec", data={"command": argv}))["pid"]
        deadline, delay = time.monotonic() + timeout, 0.1
        while time.monotonic() < deadline:
            status = await self.call("GET", "agent/exec-status", params={"pid": pid})
            if status.get("exited"):
                return status.get("exitcode", -1)
            await asyncio.sleep(delay)
            delay = min(delay * 1.5, 2)
        raise VmError(f"the guest program did not finish within {timeout:.0f}s")
