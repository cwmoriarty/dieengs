from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)
_AVAHI_SOCKET = Path("/run/avahi-daemon/socket")

try:
    from zeroconf import ServiceInfo
    from zeroconf.asyncio import AsyncZeroconf
except ImportError:  # pragma: no cover
    AsyncZeroconf = None  # type: ignore[assignment,misc]
    ServiceInfo = None  # type: ignore[assignment,misc]


def detect_local_ip() -> str:
    """Return the preferred LAN IPv4 address without sending network traffic."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 80))
        return str(sock.getsockname()[0])
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


class MDNSAdvertiser:
    """Advertises DieEngs over mDNS/Bonjour (_http._tcp.local., dieengs.local)."""

    def __init__(
        self,
        *,
        port: int,
        hostname: str = "dieengs",
        bind_host: str | None = None,
    ) -> None:
        self.port = port
        self._bind_host = bind_host
        clean_host = hostname.strip().lower().rstrip(".") or "dieengs"
        if clean_host.endswith(".local"):
            clean_host = clean_host[: -len(".local")]
        self.hostname = clean_host
        self._registered_host = f"{clean_host}.local"
        self._azc: Any | None = None
        self._info: Any | None = None
        self._active = False

    @property
    def active(self) -> bool:
        return self._active

    @property
    def local_url(self) -> str:
        return f"http://{self._registered_host}:{self.port}"

    async def start(self) -> None:
        if AsyncZeroconf is None or ServiceInfo is None or self._active:
            return
        if _AVAHI_SOCKET.exists():
            # Avahi already advertises <hostname>.local on Linux LXC/hosts; skip duplicate mDNS.
            logger.info("Avahi daemon detected; delegating .local resolution to Avahi.")
            return
        ip_str = ""
        if self._bind_host:
            try:
                parsed_ip = ipaddress.ip_address(self._bind_host)
                if parsed_ip.version == 4 and not parsed_ip.is_unspecified and not parsed_ip.is_loopback:
                    ip_str = str(parsed_ip)
            except ValueError:
                ip_str = ""
        if not ip_str:
            ip_str = detect_local_ip()
        if ip_str == "127.0.0.1":
            logger.info("Skipping mDNS advertisement because no non-loopback LAN IPv4 was found.")
            return
        try:
            packed_ip = socket.inet_aton(ip_str)
            info = ServiceInfo(
                type_="_http._tcp.local.",
                name=f"DieEngs BLE Bridge ({self.hostname})._http._tcp.local.",
                addresses=[packed_ip],
                port=self.port,
                properties={"path": "/", "app": "dieengs"},
                server=f"{self.hostname}.local.",
            )
            azc = AsyncZeroconf()
            self._azc = azc
            await azc.async_register_service(info, allow_name_change=True)
            self._info = info
            self._registered_host = (info.server or f"{self.hostname}.local.").rstrip(".")
            self._active = True
            logger.info("Advertising mDNS service at %s (%s:%d)", self.local_url, ip_str, self.port)
        except Exception as exc:
            logger.warning("mDNS advertisement unavailable (%s); continuing without Bonjour.", exc)
            await self.stop()

    async def stop(self) -> None:
        azc, info = self._azc, self._info
        self._azc = None
        self._info = None
        self._active = False
        if azc is None:
            return
        try:
            if info is not None:
                goodbye = await azc.async_unregister_service(info)
                if goodbye is not None:
                    await asyncio.wait_for(goodbye, timeout=1.0)
        except Exception as exc:
            logger.debug("mDNS unregister cleanup error: %s", exc)
        finally:
            try:
                await azc.async_close()
            except Exception as exc:
                logger.debug("mDNS close cleanup error: %s", exc)
