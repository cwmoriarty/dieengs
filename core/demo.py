from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from core.automation import SceneEntry, SceneStep, ScheduleEntry
from core.registry import DeviceEntry, DeviceRegistry

_BATTERY_CHAR_UUID = "00002a19-0000-1000-8000-00805f9b34fb"

_DEMO_BATTERY: dict[str, int] = {
    "AA:BB:CC:01:02:01": 92,
    "AA:BB:CC:01:02:02": 84,
    "AA:BB:CC:01:02:03": 100,
    "AA:BB:CC:01:02:04": 100,
    "AA:BB:CC:01:02:05": 100,
    "AA:BB:CC:01:02:08": 78,
}

_DEMO_DISCOVERED: tuple[tuple[SimpleNamespace, SimpleNamespace], ...] = (
    (
        SimpleNamespace(address="AA:BB:CC:01:02:01", name="WoHand", rssi=-52),
        SimpleNamespace(
            local_name="WoHand",
            rssi=-52,
            service_uuids=["cba20d00-224d-11e6-9fb8-0002a5d5c51b"],
            manufacturer_data={2409: b"\x48\x00\x5c"},
            service_data={"0000fd3d-0000-1000-8000-00805f9b34fb": bytes.fromhex("48005c")},
        ),
    ),
    (
        SimpleNamespace(address="AA:BB:CC:01:02:02", name="WoCurtain", rssi=-59),
        SimpleNamespace(
            local_name="WoCurtain",
            rssi=-59,
            service_uuids=["cba20d00-224d-11e6-9fb8-0002a5d5c51b"],
            manufacturer_data={2409: b"\x63\x00\x54"},
            service_data={"0000fd3d-0000-1000-8000-00805f9b34fb": bytes.fromhex("630054")},
        ),
    ),
    (
        SimpleNamespace(address="AA:BB:CC:01:02:03", name="WoBulb", rssi=-56),
        SimpleNamespace(
            local_name="WoBulb",
            rssi=-56,
            service_uuids=["cba20d00-224d-11e6-9fb8-0002a5d5c51b"],
            manufacturer_data={2409: b"\x75\x00\x64"},
            service_data={"0000fd3d-0000-1000-8000-00805f9b34fb": bytes.fromhex("750064")},
        ),
    ),
    (
        SimpleNamespace(address="AA:BB:CC:01:02:04", name="ihoment_H6159", rssi=-64),
        SimpleNamespace(
            local_name="ihoment_H6159",
            rssi=-64,
            service_uuids=["00010203-0405-0607-0809-0a0b0c0d1910"],
            manufacturer_data={},
            service_data={},
        ),
    ),
    (
        SimpleNamespace(address="AA:BB:CC:01:02:05", name="Desk 4821", rssi=-58),
        SimpleNamespace(
            local_name="Desk 4821",
            rssi=-58,
            service_uuids=["99fa0001-338a-1024-8a49-009c0215f78a"],
            manufacturer_data={},
            service_data={},
        ),
    ),
    (
        SimpleNamespace(address="AA:BB:CC:01:02:06", name="WoSensorTH", rssi=-55),
        SimpleNamespace(
            local_name="WoSensorTH",
            rssi=-55,
            service_uuids=["0000fd3d-0000-1000-8000-00805f9b34fb"],
            manufacturer_data={2409: b"\x54"},
            # SwitchBot Meter: 94% batt (0x5e), 21.8°C (0x08 decimal, 0x95 sign+int=21), 47% RH (0x2f)
            service_data={"0000fd3d-0000-1000-8000-00805f9b34fb": bytes.fromhex("54005e08952f")},
        ),
    ),
    (
        SimpleNamespace(address="AA:BB:CC:01:02:07", name="BTHome-Patio", rssi=-74),
        SimpleNamespace(
            local_name="BTHome-Patio",
            rssi=-74,
            service_uuids=["0000fcd2-0000-1000-8000-00805f9b34fb"],
            manufacturer_data={},
            # BTHome v2: 0x40 hdr, 0x01 batt=88%, 0x02 temp=16.40°C (0x0668 LE), 0x03 hum=62.00% (0x1838 LE)
            service_data={"0000fcd2-0000-1000-8000-00805f9b34fb": bytes.fromhex("400158026806033818")},
        ),
    ),
    (
        SimpleNamespace(address="AA:BB:CC:01:02:08", name="BenchRelay-01", rssi=-68),
        SimpleNamespace(
            local_name="BenchRelay-01",
            rssi=-68,
            service_uuids=["0000fff0-0000-1000-8000-00805f9b34fb"],
            manufacturer_data={},
            service_data={},
        ),
    ),
    (
        SimpleNamespace(address="AA:BB:CC:01:02:09", name="GVH5075_4F2A", rssi=-61),
        SimpleNamespace(
            local_name="GVH5075_4F2A",
            rssi=-61,
            service_uuids=[],
            # Govee H5075: 22.6°C, 49.5% RH -> 226495 = 0x0374BF, batt 96% (0x60)
            manufacturer_data={0xEC88: bytes.fromhex("000374bf6000")},
            service_data={},
        ),
    ),
    (
        SimpleNamespace(address="AA:BB:CC:01:02:0A", name="Eve Energy 88B1", rssi=-57),
        SimpleNamespace(
            local_name="Eve Energy 88B1",
            rssi=-57,
            service_uuids=[],
            # Apple HAP-BLE Outlet (acid=7 -> 0700 LE)
            manufacturer_data={76: bytes.fromhex("062d00a1b2c3d4e5f6070001000202a1b2c3d4")},
            service_data={},
        ),
    ),
)


class DemoBleakClient:
    """Simulated BLE GATT client with realistic cold-connect vs warm-write timing."""

    def __init__(self, mac: str, **_kwargs: Any) -> None:
        self.address = mac.upper()
        self.is_connected = False
        self._notify_task: asyncio.Task[None] | None = None
        self.services = [
            SimpleNamespace(
                uuid="cba20d00-224d-11e6-9fb8-0002a5d5c51b",
                description="Vendor Control Service",
                characteristics=[
                    SimpleNamespace(
                        uuid="cba20002-224d-11e6-9fb8-0002a5d5c51b",
                        description="TX Write Characteristic",
                        properties=["write", "write-without-response"],
                    ),
                    SimpleNamespace(
                        uuid="cba20003-224d-11e6-9fb8-0002a5d5c51b",
                        description="RX Notify Characteristic",
                        properties=["notify"],
                    ),
                ],
            ),
            SimpleNamespace(
                uuid="0000fff0-0000-1000-8000-00805f9b34fb",
                description="Generic Relay Service",
                characteristics=[
                    SimpleNamespace(
                        uuid="0000fff3-0000-1000-8000-00805f9b34fb",
                        description="Relay Command Write",
                        properties=["write-without-response", "write"],
                    ),
                ],
            ),
            SimpleNamespace(
                uuid="0000180f-0000-1000-8000-00805f9b34fb",
                description="Battery Service",
                characteristics=[
                    SimpleNamespace(
                        uuid=_BATTERY_CHAR_UUID,
                        description="Battery Level",
                        properties=["read"],
                    ),
                ],
            ),
        ]

    async def connect(self) -> None:
        await asyncio.sleep(0.18)
        self.is_connected = True

    async def write_gatt_char(self, _uuid: str, _payload: bytes, response: bool = False) -> None:
        await asyncio.sleep(0.002 if response else 0.0015)

    async def read_gatt_char(self, char_uuid: str) -> bytearray:
        await asyncio.sleep(0.002)
        if char_uuid.lower() == _BATTERY_CHAR_UUID:
            return bytearray([_DEMO_BATTERY.get(self.address, 91)])
        return bytearray(b"\x01\x00")

    async def start_notify(self, _uuid: str, callback: Any) -> None:
        async def _emit() -> None:
            for sample in (b"\x01\x64\x00", b"\x01\x5a\x01"):
                await asyncio.sleep(0.2)
                callback(None, bytearray(sample))

        self._notify_task = asyncio.create_task(_emit())

    async def stop_notify(self, _uuid: str) -> None:
        if self._notify_task is not None:
            self._notify_task.cancel()
            await asyncio.gather(self._notify_task, return_exceptions=True)
            self._notify_task = None

    async def disconnect(self) -> None:
        await self.stop_notify("")
        self.is_connected = False


class DemoBleakScanner:
    """Simulated BLE scanner emitting realistic hardware peripherals and passive sensors."""

    def __init__(self, *, detection_callback: Any, **_kwargs: Any) -> None:
        self._cb = detection_callback
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        async def _feed() -> None:
            for dev, adv in _DEMO_DISCOVERED:
                await asyncio.sleep(0.03)
                if callable(self._cb):
                    self._cb(dev, adv)

        self._task = asyncio.create_task(_feed())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None


class DemoBLEBackend:
    """Hardware-free simulated BLE backend for instant demos and UI verification."""

    def client_factory(self, mac: str, **kwargs: Any) -> DemoBleakClient:
        return DemoBleakClient(mac, **kwargs)

    def scanner_factory(self, *, detection_callback: Any, **kwargs: Any) -> DemoBleakScanner:
        return DemoBleakScanner(detection_callback=detection_callback, **kwargs)


def seed_demo_registry(registry: DeviceRegistry) -> None:
    """Populate realistic devices, a scene, and a schedule when running in Demo Mode."""
    if len(registry) > 0:
        return
    registry.save_device(
        "studio_bot",
        DeviceEntry(
            mac="AA:BB:CC:01:02:01",
            driver="switchbot_bot",
            description="Studio amp switch",
        ),
    )
    registry.save_device(
        "window_curtain",
        DeviceEntry(
            mac="AA:BB:CC:01:02:02",
            driver="switchbot_curtain",
            description="North window curtain",
        ),
    )
    registry.save_device(
        "bench_bulb",
        DeviceEntry(
            mac="AA:BB:CC:01:02:03",
            driver="switchbot_color_bulb",
            description="Worklamp color bulb",
        ),
    )
    registry.save_device(
        "standing_desk",
        DeviceEntry(
            mac="AA:BB:CC:01:02:05",
            driver="linak_idasen_desk",
            description="Standing desk",
        ),
    )
    registry.save_scene(
        "morning_bench",
        SceneEntry(
            label="Morning bench",
            steps=[
                SceneStep(device="bench_bulb", command="on"),
                SceneStep(device="bench_bulb", command="brightness", params={"brightness": 80}),
                SceneStep(device="window_curtain", command="open"),
            ],
        ),
    )
    registry.save_schedule(
        "weekday_morning",
        ScheduleEntry(
            label="Weekday open",
            time="07:30",
            days=["mon", "tue", "wed", "thu", "fri"],
            target_type="scene",
            target="morning_bench",
            enabled=True,
        ),
    )
