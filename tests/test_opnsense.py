from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.ble_manager import BLEManager, GattWriteStep, inspect_ble_environment
from core.bumble_backend import (
    BumbleBLEBackend,
    is_bumble_transport,
    parse_bumble_advertisement,
)


class FakeAdData:
    def __init__(self, entries: dict[int, list[Any]]) -> None:
        self._entries = entries

    def get_all(self, ad_type: int) -> list[Any]:
        return list(self._entries.get(ad_type, []))


class FakeUUID:
    def __init__(self, text: str) -> None:
        self._text = text

    def to_hex_str(self, sep: str = "") -> str:
        return self._text


class FakeAddress:
    def __init__(self, mac: str, qualifier: str = "R") -> None:
        self._mac = mac.upper()
        self._qualifier = qualifier

    def to_string(self, with_type_qualifier: bool = True) -> str:
        return f"{self._mac}/{self._qualifier}" if with_type_qualifier else self._mac

    def __str__(self) -> str:
        return self.to_string(True)


class FakeTransport:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class FakeConnection:
    def __init__(self, peer_address: Any) -> None:
        self.peer_address = peer_address
        self.disconnected = False

    async def disconnect(self) -> None:
        self.disconnected = True


class FakePeer:
    def __init__(self, connection: FakeConnection, state: dict[str, Any]) -> None:
        self.connection = connection
        self._state = state
        self._notify_callbacks: dict[str, list[Any]] = {}
        self.services = [
            SimpleNamespace(
                uuid=FakeUUID("cba20d00-224d-11e6-9fb8-0002a5d5c51b"),
                description="SwitchBot",
                characteristics=[
                    SimpleNamespace(
                        uuid=FakeUUID("cba20002-224d-11e6-9fb8-0002a5d5c51b"),
                        description="Write",
                        properties=0x04 | 0x08,  # write-without-response | write
                    ),
                    SimpleNamespace(
                        uuid=FakeUUID("cba20003-224d-11e6-9fb8-0002a5d5c51b"),
                        description="Notify",
                        properties=0x10,  # notify
                    ),
                ],
            ),
            SimpleNamespace(
                uuid=FakeUUID("180f"),
                description="Battery",
                characteristics=[
                    SimpleNamespace(
                        uuid=FakeUUID("2a19"),
                        description="Battery Level",
                        properties=0x02,  # read
                    )
                ],
            ),
        ]

    async def discover_all(self) -> None:
        self._state["discovered"] += 1

    async def write_value(self, char: Any, value: bytes, with_response: bool = False) -> None:
        self._state["writes"].append((char.uuid.to_hex_str("-"), value, with_response))
        for cb in self._notify_callbacks.get("cba20003-224d-11e6-9fb8-0002a5d5c51b", []):
            cb(b"\x01\x02")

    async def read_value(self, char: Any) -> bytes:
        if char.uuid.to_hex_str("-") == "2a19":
            return bytes([84])
        return b""

    async def subscribe(self, char: Any, subscriber: Any) -> None:
        self._notify_callbacks.setdefault(char.uuid.to_hex_str("-"), []).append(subscriber)

    async def unsubscribe(self, char: Any, subscriber: Any) -> None:
        lst = self._notify_callbacks.get(char.uuid.to_hex_str("-"), [])
        if subscriber in lst:
            lst.remove(subscriber)


class FakeBumbleDevice:
    def __init__(self, state: dict[str, Any]) -> None:
        self._state = state
        self._listeners: list[Any] = []
        self.powered_off = False
        self.connections: list[FakeConnection] = []

    def on(self, event: str, cb: Any) -> None:
        if event == "advertisement":
            self._listeners.append(cb)

    def remove_listener(self, event: str, cb: Any) -> None:
        if event == "advertisement" and cb in self._listeners:
            self._listeners.remove(cb)

    async def start_scanning(self, **_kwargs: Any) -> None:
        self._state["scans"] += 1
        adv = SimpleNamespace(
            address=FakeAddress("AA:BB:CC:DD:EE:10", "R"),
            rssi=-55,
            data=FakeAdData(
                {
                    0x09: ["WoHand"],
                    0x07: [[FakeUUID("cba20d00-224d-11e6-9fb8-0002a5d5c51b")]],
                    0x16: [(FakeUUID("fd3d"), b"\x48\x00\x64")],
                    0xFF: [(2409, b"\x01\x02")],
                }
            ),
        )
        for cb in list(self._listeners):
            cb(adv)

    async def stop_scanning(self) -> None:
        pass

    async def connect(self, peer_address: Any, **_kwargs: Any) -> FakeConnection:
        self._state["connect_addrs"].append(peer_address)
        conn = FakeConnection(peer_address)
        self.connections.append(conn)
        return conn

    async def power_off(self) -> None:
        self.powered_off = True


def test_is_bumble_transport_and_parse_advertisement() -> None:
    assert is_bumble_transport("usb:0") is True
    assert is_bumble_transport("usb:0b05:190e") is True
    assert is_bumble_transport("pyusb:0") is True
    assert is_bumble_transport("hci0") is False
    assert is_bumble_transport(None) is False

    adv = SimpleNamespace(
        address=FakeAddress("11:22:33:44:55:66", "P"),
        rssi=-61,
        data=FakeAdData(
            {
                0x09: ["SwitchBot"],
                0x03: [[FakeUUID("fd3d")]],
                0x16: [(FakeUUID("fd3d"), b"\x48\x00\x50")],
                0xFF: [(76, b"\x06\x01")],
            }
        ),
    )
    dev_obj, adv_obj = parse_bumble_advertisement(adv)
    assert dev_obj.address == "11:22:33:44:55:66"
    assert adv_obj.local_name == "SwitchBot"
    assert adv_obj.rssi == -61
    assert "0000fd3d-0000-1000-8000-00805f9b34fb" in adv_obj.service_uuids
    assert adv_obj.service_data["0000fd3d-0000-1000-8000-00805f9b34fb"] == b"\x48\x00\x50"
    assert adv_obj.manufacturer_data[76] == b"\x06\x01"


@pytest.mark.asyncio
async def test_ble_manager_full_lifecycle_on_bumble_backend() -> None:
    state: dict[str, Any] = {"scans": 0, "discovered": 0, "writes": [], "connect_addrs": []}
    transport = FakeTransport()
    device = FakeBumbleDevice(state)

    async def _factory(spec: str) -> tuple[FakeTransport, FakeBumbleDevice]:
        assert spec == "usb:0"
        return transport, device

    backend = BumbleBLEBackend(
        transport_spec="usb:0",
        device_factory=_factory,
        peer_factory=lambda conn: FakePeer(conn, state),
    )
    ble = BLEManager(adapter="usb:0", backend="bumble", bumble_backend=backend)
    await ble.start()
    try:
        # 1. Scan discovers SwitchBot and caches its Random address type
        scan_res = await ble.scan(timeout=0.25)
        assert len(scan_res.devices) == 1
        assert scan_res.devices[0].mac == "AA:BB:CC:DD:EE:10"
        assert scan_res.devices[0].name == "WoHand"

        # 2. Execute GATT write using cached address
        write_res = await ble.execute_steps(
            "AA:BB:CC:DD:EE:10",
            [GattWriteStep("cba20002-224d-11e6-9fb8-0002a5d5c51b", b"\x57\x01\x00")],
        )
        assert write_res.steps_executed == 1
        assert state["writes"][-1] == ("cba20002-224d-11e6-9fb8-0002a5d5c51b", b"\x57\x01\x00", False)
        assert isinstance(state["connect_addrs"][-1], FakeAddress)

        # 3. Inspect GATT services and read battery
        gatt = await ble.inspect_gatt("AA:BB:CC:DD:EE:10")
        assert gatt["writable_count"] == 1
        assert gatt["notify_count"] == 1

        batt = await ble.read_battery("AA:BB:CC:DD:EE:10")
        assert batt["battery_pct"] == 84

        # 4. Listen for notifications triggered by a probe write
        notif = await ble.listen_notifications(
            "AA:BB:CC:DD:EE:10",
            "cba20003-224d-11e6-9fb8-0002a5d5c51b",
            duration=0.2,
            write_uuid="cba20002-224d-11e6-9fb8-0002a5d5c51b",
            write_payload=b"\x57\x01\x00",
        )
        assert notif["count"] == 1
        assert notif["packets"][0]["payload_hex"] == "0102"
    finally:
        await ble.stop()

    assert device.powered_off is True
    assert transport.closed is True
    assert all(conn.disconnected for conn in device.connections)


def test_freebsd_environment_inspection_and_opnsense_scripts() -> None:
    info = inspect_ble_environment(platform_name="freebsd14")
    assert info["platform"] == "freebsd"
    assert info["backend"] == "bumble"
    assert info["dbus_ready"] is True

    root = Path(__file__).resolve().parent.parent
    install_sh = root / "opnsense" / "install.sh"
    rc_script = root / "opnsense" / "rc.d" / "dieengs"
    actions_conf = root / "opnsense" / "actions_dieengs.conf"
    devd_conf = root / "opnsense" / "devd" / "dieengs-usb.conf"

    for script in (install_sh, rc_script):
        assert script.is_file()
        proc = subprocess.run(["sh", "-n", str(script)], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"POSIX sh -n failed on {script}: {proc.stderr}"

    assert "[restart]" in actions_conf.read_text(encoding="utf-8")
    assert "devfs rule apply" in devd_conf.read_text(encoding="utf-8")
