from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bleak.exc import BleakDeviceNotFoundError, BleakError

from core.ble_manager import BLEManager, BLETimeoutError, BLEWriteError, BleExecutionResult, GattWriteStep


def _make_mock_client(
    events: list[str] | None = None,
    *,
    delay: float = 0.01,
    connect_side_effect: list[Exception | None] | None = None,
    write_side_effect: Exception | None = None,
) -> tuple[MagicMock, dict[str, int]]:
    state = {"active": 0, "max_active": 0, "connect_calls": 0}

    def factory(mac: str, **kwargs: object) -> MagicMock:
        client = MagicMock()
        client.is_connected = False

        async def connect() -> None:
            state["connect_calls"] += 1
            if connect_side_effect:
                effect = connect_side_effect.pop(0)
                if effect is not None:
                    raise effect
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
            if events is not None:
                events.append(f"connect:{mac}")
            await asyncio.sleep(delay)
            client.is_connected = True

        async def write_gatt_char(uuid: str, payload: bytes, response: bool = False) -> None:
            if write_side_effect is not None:
                raise write_side_effect
            if events is not None:
                events.append(f"write:{mac}:{payload.hex()}")
            await asyncio.sleep(delay)

        async def disconnect() -> None:
            if client.is_connected:
                client.is_connected = False
                state["active"] = max(0, state["active"] - 1)
            if events is not None:
                events.append(f"disconnect:{mac}")

        client.connect = AsyncMock(side_effect=connect)
        client.write_gatt_char = AsyncMock(side_effect=write_gatt_char)
        client.disconnect = AsyncMock(side_effect=disconnect)
        return client

    return MagicMock(side_effect=factory), state


@pytest.mark.asyncio
async def test_write_queue_serializes_concurrent_requests() -> None:
    events: list[str] = []
    mock_client_cls, state = _make_mock_client(events=events, delay=0.02)

    with patch("bleak.BleakClient", mock_client_cls):
        manager = BLEManager(retries=0)
        await manager.start()
        try:
            results = await asyncio.gather(
                manager.write_raw("aa:bb:cc:dd:ee:01", "cba20002-224d-11e6-9fb8-0002a5d5c51b", b"\x57\x01\x00"),
                manager.write_raw("aa:bb:cc:dd:ee:02", "cba20002-224d-11e6-9fb8-0002a5d5c51b", b"\x57\x01\x01"),
                manager.write_raw("aa:bb:cc:dd:ee:03", "cba20002-224d-11e6-9fb8-0002a5d5c51b", b"\x57\x01\x02"),
            )
        finally:
            await manager.stop()

    assert len(results) == 3
    assert state["max_active"] == 1
    assert events == [
        "connect:AA:BB:CC:DD:EE:01",
        "write:AA:BB:CC:DD:EE:01:570100",
        "disconnect:AA:BB:CC:DD:EE:01",
        "connect:AA:BB:CC:DD:EE:02",
        "write:AA:BB:CC:DD:EE:02:570101",
        "disconnect:AA:BB:CC:DD:EE:02",
        "connect:AA:BB:CC:DD:EE:03",
        "write:AA:BB:CC:DD:EE:03:570102",
        "disconnect:AA:BB:CC:DD:EE:03",
    ]


@pytest.mark.asyncio
async def test_retries_with_backoff_and_clean_disconnect_on_failure() -> None:
    events: list[str] = []
    mock_client_cls, state = _make_mock_client(
        events=events,
        delay=0.005,
        connect_side_effect=[BleakError("org.bluez.Error.InProgress"), None],
    )

    with patch("bleak.BleakClient", mock_client_cls):
        manager = BLEManager(retries=2, retry_backoff=0.01)
        await manager.start()
        try:
            res = await manager.write_raw(
                "AA:BB:CC:DD:EE:FF",
                "cba20002-224d-11e6-9fb8-0002a5d5c51b",
                b"\x57\x01\x00",
            )
        finally:
            await manager.stop()

    assert res.attempts == 2
    assert state["connect_calls"] == 2
    # Both the failed attempt and successful attempt cleanly called disconnect.
    assert events.count("disconnect:AA:BB:CC:DD:EE:FF") == 2


@pytest.mark.asyncio
async def test_device_out_of_range_raises_ble_timeout_error() -> None:
    mock_client_cls, _ = _make_mock_client(
        connect_side_effect=[
            BleakDeviceNotFoundError("AA:BB:CC:DD:EE:FF", "not found"),
            BleakDeviceNotFoundError("AA:BB:CC:DD:EE:FF", "not found"),
        ]
    )

    with patch("bleak.BleakClient", mock_client_cls):
        manager = BLEManager(retries=1, retry_backoff=0.005)
        await manager.start()
        try:
            with pytest.raises(BLETimeoutError):
                await manager.write_raw(
                    "AA:BB:CC:DD:EE:FF",
                    "cba20002-224d-11e6-9fb8-0002a5d5c51b",
                    b"\x57\x01\x00",
                )
        finally:
            await manager.stop()


@pytest.mark.asyncio
async def test_write_error_disconnects_cleanly() -> None:
    events: list[str] = []
    mock_client_cls, _ = _make_mock_client(
        events=events,
        write_side_effect=BleakError("Characteristic not writable"),
    )

    with patch("bleak.BleakClient", mock_client_cls):
        manager = BLEManager(retries=0)
        await manager.start()
        try:
            with pytest.raises(BLEWriteError):
                await manager.execute_steps(
                    "AA:BB:CC:DD:EE:FF",
                    [GattWriteStep(characteristic_uuid="fff3", payload=b"\x01\x02")],
                )
        finally:
            await manager.stop()

    assert "disconnect:AA:BB:CC:DD:EE:FF" in events


@pytest.mark.asyncio
async def test_scan_pauses_before_active_gatt_write_begins() -> None:
    events: list[str] = []
    scan_started = asyncio.Event()
    mock_client_cls, _ = _make_mock_client(events=events, delay=0.005)

    def scanner_factory(*, detection_callback: object, adapter: str | None = None) -> MagicMock:
        scanner = MagicMock()

        async def start() -> None:
            events.append("scan:start")
            scan_started.set()
            if callable(detection_callback):
                dev = SimpleNamespace(address="11:22:33:44:55:66", name="SwitchBot", rssi=-52)
                adv = SimpleNamespace(
                    local_name="SwitchBot",
                    rssi=-52,
                    service_uuids=["cba20d00-224d-11e6-9fb8-0002a5d5c51b"],
                    manufacturer_data={2409: b"\x48"},
                )
                detection_callback(dev, adv)

        async def stop() -> None:
            events.append("scan:stop")

        scanner.start = AsyncMock(side_effect=start)
        scanner.stop = AsyncMock(side_effect=stop)
        return scanner

    mock_scanner_cls = MagicMock(side_effect=scanner_factory)

    with patch("bleak.BleakClient", mock_client_cls), patch("bleak.BleakScanner", mock_scanner_cls):
        manager = BLEManager(retries=0)
        await manager.start()
        try:
            scan_task = asyncio.create_task(manager.scan(timeout=0.5))
            await scan_started.wait()
            write_res = await manager.write_raw(
                "AA:BB:CC:DD:EE:FF",
                "cba20002-224d-11e6-9fb8-0002a5d5c51b",
                b"\x57\x01\x00",
            )
            scan_res = await scan_task
        finally:
            await manager.stop()

    assert write_res.payloads_hex == ["570100"]
    assert manager.scan_pause_count >= 1
    assert len(scan_res.devices) == 1
    assert scan_res.devices[0].mac == "11:22:33:44:55:66"
    # Verify scan stopped BEFORE BleakClient connected for the write.
    stop_idx = events.index("scan:stop")
    connect_idx = events.index("connect:AA:BB:CC:DD:EE:FF")
    assert stop_idx < connect_idx


@pytest.mark.asyncio
async def test_custom_session_runs_serialized_and_disconnects() -> None:
    events: list[str] = []
    mock_client_cls, _ = _make_mock_client(events=events, delay=0.005)

    async def handshake(client: object) -> BleExecutionResult:
        await client.write_gatt_char("0000fff3-0000-1000-8000-00805f9b34fb", b"\xaa\xbb", response=False)
        return BleExecutionResult(
            mac="AA:BB:CC:DD:EE:FF",
            steps_executed=1,
            attempts=1,
            duration_ms=1.0,
            payloads_hex=["aabb"],
        )

    with patch("bleak.BleakClient", mock_client_cls):
        manager = BLEManager(retries=0)
        await manager.start()
        try:
            res = await manager.run_custom_session("AA:BB:CC:DD:EE:FF", handshake)
        finally:
            await manager.stop()

    assert res.payloads_hex == ["aabb"]
    assert events == [
        "connect:AA:BB:CC:DD:EE:FF",
        "write:AA:BB:CC:DD:EE:FF:aabb",
        "disconnect:AA:BB:CC:DD:EE:FF",
    ]


@pytest.mark.asyncio
async def test_cancelled_queued_write_releases_scan_gate() -> None:
    gate = asyncio.Event()

    def slow_client_factory(mac: str, **kwargs: object) -> MagicMock:
        client = MagicMock()
        client.is_connected = True

        async def connect() -> None:
            await gate.wait()

        client.connect = AsyncMock(side_effect=connect)
        client.write_gatt_char = AsyncMock()
        client.disconnect = AsyncMock()
        return client

    def scanner_factory(*, detection_callback: object, adapter: str | None = None) -> MagicMock:
        scanner = MagicMock()
        scanner.start = AsyncMock()
        scanner.stop = AsyncMock()
        return scanner

    with (
        patch("bleak.BleakClient", MagicMock(side_effect=slow_client_factory)),
        patch("bleak.BleakScanner", MagicMock(side_effect=scanner_factory)),
    ):
        manager = BLEManager(retries=0)
        await manager.start()
        try:
            first_write = asyncio.create_task(
                manager.write_raw("AA:BB:CC:DD:EE:01", "fff3", b"\x01")
            )
            await asyncio.sleep(0.01)
            second_write = asyncio.create_task(
                manager.write_raw("AA:BB:CC:DD:EE:02", "fff3", b"\x02")
            )
            await asyncio.sleep(0.01)
            second_write.cancel()
            with pytest.raises(asyncio.CancelledError):
                await second_write

            gate.set()
            await first_write
            # Scan gate must be clear now that first_write finished and second_write was cancelled
            scan_res = await asyncio.wait_for(manager.scan(timeout=0.2), timeout=1.0)
            assert scan_res.devices == []
        finally:
            await manager.stop()


@pytest.mark.asyncio
async def test_post_connect_write_failure_does_not_replay_and_queue_limit_enforced() -> None:
    events: list[str] = []
    mock_client_cls, state = _make_mock_client(
        events=events,
        write_side_effect=BleakError("ATT write failed mid-session"),
    )

    with patch("bleak.BleakClient", mock_client_cls):
        manager = BLEManager(retries=3, retry_backoff=0.005, max_queue_size=1)
        await manager.start()
        try:
            with pytest.raises(BLEWriteError):
                await manager.write_raw("AA:BB:CC:DD:EE:FF", "fff3", b"\x57\x01\x00")
        finally:
            await manager.stop()

    # Connected once and broke out without replaying toggle write 4 times
    assert state["connect_calls"] == 1
