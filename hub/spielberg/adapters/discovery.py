"""mDNS advertisement of _spielberg._tcp on the node port (TXT v=<protocol major>)."""

from __future__ import annotations

import logging
import socket

import ifaddr
from zeroconf import IPVersion
from zeroconf.asyncio import AsyncServiceInfo, AsyncZeroconf

from ..core.registry import SUPPORTED_MAJOR

log = logging.getLogger("spielberg.discovery")

SERVICE_TYPE = "_spielberg._tcp.local."
# Container / VM bridges the phones can't reach.
_SKIP_IFACE_PREFIXES = ("docker", "br-", "veth", "virbr", "lxc", "lxd", "podman", "cni", "flannel", "tailscale")


def lan_ipv4_addresses() -> list[str]:
    addrs = []
    for adapter in ifaddr.get_adapters():
        if adapter.nice_name.startswith(_SKIP_IFACE_PREFIXES):
            continue
        for ip in adapter.ips:
            if ip.is_IPv4 and not ip.ip.startswith("127."):
                addrs.append(ip.ip)
    return addrs


class Advertiser:
    def __init__(self, port: int, instance: str | None = None) -> None:
        host = socket.gethostname().split(".")[0]
        self.port = port
        self.instance = instance or f"spielberg-hub on {host}"
        self.server = f"{host}.local."
        self._zc: AsyncZeroconf | None = None
        self._info: AsyncServiceInfo | None = None

    async def start(self) -> None:
        addresses = lan_ipv4_addresses()
        self._info = AsyncServiceInfo(
            SERVICE_TYPE,
            f"{self.instance}.{SERVICE_TYPE}",
            port=self.port,
            properties={"v": str(SUPPORTED_MAJOR)},
            server=self.server,
            parsed_addresses=addresses,
        )
        self._zc = AsyncZeroconf(ip_version=IPVersion.V4Only)
        await self._zc.async_register_service(self._info, allow_name_change=True)
        log.info(
            "mdns advertised",
            extra={"service": SERVICE_TYPE, "instance": self._info.name, "port": self.port, "addresses": addresses},
        )

    async def stop(self) -> None:
        if self._zc is None:
            return
        if self._info is not None:
            await self._zc.async_unregister_service(self._info)
        await self._zc.async_close()
        self._zc = None
        log.info("mdns withdrawn")
