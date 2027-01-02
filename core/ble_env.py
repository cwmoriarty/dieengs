from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from core.bumble_backend import inspect_freebsd_usb_environment

_HOST_DBUS_SOCKET = Path("/run/host-dbus/system_bus_socket")
_DEFAULT_DBUS_SOCKET = Path("/run/dbus/system_bus_socket")
_PROC_UID_MAP = Path("/proc/self/uid_map")
_SYS_BLUETOOTH = Path("/sys/class/bluetooth")


def resolve_host_uid(euid: int, uid_map_text: str) -> int:
    """Map an in-container UID to its outside host UID using /proc/self/uid_map."""
    for raw_line in uid_map_text.splitlines():
        parts = raw_line.split()
        if len(parts) != 3 or not all(part.isdigit() for part in parts):
            continue
        ns_start, host_start, length = int(parts[0]), int(parts[1]), int(parts[2])
        if ns_start <= euid < ns_start + length:
            return host_start + (euid - ns_start)
    return euid


def _extract_dbus_socket_path(
    bus_address: str | None,
    *,
    host_socket: Path,
    default_socket: Path,
) -> Path:
    if bus_address:
        for part in bus_address.split(";"):
            if part.startswith("unix:"):
                for kv in part[5:].split(","):
                    if kv.startswith("path="):
                        return Path(kv[5:])
    if host_socket.exists():
        return host_socket
    return default_socket


def configure_lxc_dbus_env(
    *,
    platform_name: str | None = None,
    euid: int | None = None,
    uid_map_path: Path = _PROC_UID_MAP,
    host_socket: Path = _HOST_DBUS_SOCKET,
) -> dict[str, str]:
    """Auto-configure DBUS_SYSTEM_BUS_ADDRESS and BLEAK_DBUS_AUTH_UID inside Linux LXCs."""
    applied: dict[str, str] = {}
    if (platform_name or sys.platform) != "linux":
        return applied

    if "DBUS_SYSTEM_BUS_ADDRESS" not in os.environ and host_socket.exists():
        addr = f"unix:path={host_socket}"
        os.environ["DBUS_SYSTEM_BUS_ADDRESS"] = addr
        applied["DBUS_SYSTEM_BUS_ADDRESS"] = addr

    if "BLEAK_DBUS_AUTH_UID" not in os.environ and uid_map_path.is_file():
        current_euid = os.geteuid() if euid is None else euid
        try:
            host_uid = resolve_host_uid(current_euid, uid_map_path.read_text(encoding="utf-8"))
        except OSError:
            host_uid = current_euid
        if host_uid != current_euid:
            os.environ["BLEAK_DBUS_AUTH_UID"] = str(host_uid)
            applied["BLEAK_DBUS_AUTH_UID"] = str(host_uid)

    return applied


def inspect_ble_environment(
    *,
    platform_name: str | None = None,
    euid: int | None = None,
    uid_map_path: Path = _PROC_UID_MAP,
    host_socket: Path = _HOST_DBUS_SOCKET,
    default_socket: Path = _DEFAULT_DBUS_SOCKET,
    sys_bluetooth: Path = _SYS_BLUETOOTH,
    configure_env: bool = True,
) -> dict[str, Any]:
    """Inspect D-Bus socket, user-namespace UID mapping, and visible BLE controllers."""
    plat = platform_name or sys.platform
    if plat.startswith("freebsd"):
        return inspect_freebsd_usb_environment(adapter=os.getenv("DIEENGS_BLE_ADAPTER"))
    if plat != "linux":
        return {
            "platform": plat,
            "backend": "bleak",
            "dbus_ready": True,
            "adapter_present": True,
            "dbus_socket": None,
            "unprivileged_lxc": False,
            "host_uid": None,
            "bleak_dbus_auth_uid": os.getenv("BLEAK_DBUS_AUTH_UID"),
            "controllers": [],
        }

    if configure_env:
        configure_lxc_dbus_env(
            platform_name=plat,
            euid=euid,
            uid_map_path=uid_map_path,
            host_socket=host_socket,
        )
    socket_path = _extract_dbus_socket_path(
        os.getenv("DBUS_SYSTEM_BUS_ADDRESS"),
        host_socket=host_socket,
        default_socket=default_socket,
    )
    current_euid = os.geteuid() if euid is None else euid
    host_uid = current_euid
    if uid_map_path.is_file():
        try:
            host_uid = resolve_host_uid(current_euid, uid_map_path.read_text(encoding="utf-8"))
        except OSError:
            host_uid = current_euid

    controllers: list[str] = []
    if sys_bluetooth.is_dir():
        controllers = sorted(p.name for p in sys_bluetooth.iterdir() if p.name.startswith("hci"))
    uses_host_dbus = socket_path == host_socket
    adapter_present = socket_path.exists() and (uses_host_dbus or not sys_bluetooth.is_dir() or bool(controllers))

    return {
        "platform": plat,
        "dbus_ready": socket_path.exists(),
        "adapter_present": adapter_present,
        "dbus_socket": str(socket_path),
        "unprivileged_lxc": host_uid != current_euid,
        "host_uid": host_uid,
        "bleak_dbus_auth_uid": os.getenv("BLEAK_DBUS_AUTH_UID"),
        "controllers": controllers,
    }
