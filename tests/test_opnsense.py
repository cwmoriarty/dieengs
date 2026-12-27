from __future__ import annotations

import hashlib
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import bleak
import pytest

from core.ble_manager import BLEManager, DiscoveredDevice, GattWriteStep, inspect_ble_environment
from core.bumble_backend import (
    BumbleBLEBackend,
    is_bumble_transport,
    parse_bumble_advertisement,
)
from core.bumble_bleak_shim import install_bumble_bleak_shim, uninstall_bumble_bleak_shim
from core.fingerprints import fingerprint_device
from core.registry import DeviceEntry
from drivers.loader import load_driver_registry
from mqtt.bridge import build_ha_discovery_messages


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

    # Validate OPNsense Services GUI MVC overlay XML and PHP/Volt files
    menu_xml = root / "opnsense/mvc/app/models/OPNsense/DieEngs/Menu/Menu.xml"
    acl_xml = root / "opnsense/mvc/app/models/OPNsense/DieEngs/ACL/ACL.xml"
    ET.fromstring(menu_xml.read_text(encoding="utf-8"))
    ET.fromstring(acl_xml.read_text(encoding="utf-8"))
    for path in (
        root / "opnsense/plugins.inc.d/dieengs.inc",
        root / "opnsense/mvc/app/controllers/OPNsense/DieEngs/IndexController.php",
        root / "opnsense/mvc/app/controllers/OPNsense/DieEngs/Api/ServiceController.php",
        root / "opnsense/mvc/app/views/OPNsense/DieEngs/index.volt",
    ):
        assert path.is_file()

    # Validate OPNsense custom pkg repo scripts and RSA public key fingerprint match
    pkg_dir = root / "opnsense/pkg"
    for script in sorted(pkg_dir.glob("*.sh")):
        proc = subprocess.run(["sh", "-n", str(script)], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"POSIX sh -n failed on {script}: {proc.stderr}"

    pub_sha256 = hashlib.sha256((pkg_dir / "repo.pub").read_bytes()).hexdigest()
    assert pub_sha256 in (pkg_dir / "fingerprint").read_text(encoding="utf-8")
    assert pub_sha256 in (pkg_dir / "add-repo.sh").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_bumble_bleak_shim_powers_bleak_scanner_and_client_for_hap() -> None:
    state: dict[str, Any] = {"scans": 0, "discovered": 0, "writes": [], "connect_addrs": []}
    transport = FakeTransport()
    device = FakeBumbleDevice(state)

    class HapFakePeer(FakePeer):
        def __init__(self, conn: FakeConnection) -> None:
            super().__init__(conn, state)
            self.services[0].characteristics[0].handle = 12
            self.services[0].characteristics[0].descriptors = [
                SimpleNamespace(
                    handle=13,
                    type=FakeUUID("dc46f0fe-81d2-4616-b5d9-6abdd796939a"),
                )
            ]

        async def request_mtu(self, mtu: int) -> int:
            return 185

        async def read_value(self, attr: Any) -> bytes:
            if getattr(attr, "handle", None) == 13:
                return b"\x0b\x00"  # HAP Characteristic Instance ID = 11
            return await super().read_value(attr)

    async def _factory(_spec: str) -> tuple[FakeTransport, FakeBumbleDevice]:
        return transport, device

    backend = BumbleBLEBackend(
        transport_spec="usb:0",
        device_factory=_factory,
        peer_factory=HapFakePeer,
    )
    assert install_bumble_bleak_shim(backend) is True
    try:
        seen: list[tuple[str, int]] = []
        scanner = bleak.BleakScanner(
            detection_callback=lambda dev, adv: seen.append((dev.address, adv.rssi))
        )
        await scanner.start()
        await scanner.stop()
        assert seen == [("AA:BB:CC:DD:EE:10", -55)]

        async with bleak.BleakClient("AA:BB:CC:DD:EE:10") as client:
            assert client.is_connected is True
            assert client.mtu_size == 185
            char = client.services.get_characteristic("cba20002-224d-11e6-9fb8-0002a5d5c51b")
            assert char is not None
            iid_desc = char.get_descriptor("dc46f0fe-81d2-4616-b5d9-6abdd796939a")
            assert iid_desc is not None
            raw_iid = await client.read_gatt_descriptor(iid_desc.handle)
            assert raw_iid == bytearray(b"\x0b\x00")
            await client.write_gatt_char(char, b"\x57\x01\x00", response=True)
            assert state["writes"][-1] == ("cba20002-224d-11e6-9fb8-0002a5d5c51b", b"\x57\x01\x00", True)
    finally:
        uninstall_bumble_bleak_shim()
        await backend.close()


def test_new_switchbot_yaml_drivers_and_ha_switch_discovery() -> None:
    registry = load_driver_registry(
        yaml_dir=Path("drivers/yaml"),
        plugins_dir=Path("drivers/plugins"),
    )

    # SwitchBot Blind Tilt
    tilt = registry.get("switchbot_blind_tilt")
    assert tilt.build_steps("open")[0].payload_hex == "570f450105ff32"
    assert tilt.build_steps("close")[0].payload_hex == "570f450105ff00"
    assert tilt.build_steps("position", {"position": 75})[0].payload_hex == "570f450105ff4b"

    # SwitchBot Plug Mini + HA MQTT switch entity
    plug = registry.get("switchbot_plug_mini")
    assert plug.build_steps("on")[0].payload_hex == "570f50010180"
    assert plug.build_steps("off")[0].payload_hex == "570f50010100"
    ha_msgs = build_ha_discovery_messages(
        "dieengs",
        "homeassistant",
        "desk_plug",
        DeviceEntry(mac="AA:BB:CC:DD:EE:33", driver="switchbot_plug_mini", description="Desk Plug"),
        plug.metadata(),
    )
    assert ha_msgs[0][0] == "homeassistant/switch/dieengs_desk_plug/config"
    assert ha_msgs[0][1]["payload_on"] == "on"
    assert ha_msgs[0][1]["payload_off"] == "off"

    # SwitchBot Color Bulb + fingerprinting
    bulb = registry.get("switchbot_color_bulb")
    assert bulb.build_steps("on")[0].payload_hex == "570f470101"
    assert bulb.build_steps("brightness", {"brightness": 50})[0].payload_hex == "570f47011432"
    assert bulb.build_steps("color", {"r": 255, "g": 0, "b": 128})[0].payload_hex == "570f47011264ff0080"

    bulb_dev = DiscoveredDevice(
        mac="AA:BB:CC:DD:EE:44",
        name="WoBulb",
        rssi=-60,
        service_uuids=[],
        manufacturer_ids=[2409],
        service_data={"0000fd3d-0000-1000-8000-00805f9b34fb": "750064"},
    )
    fp = fingerprint_device(bulb_dev, registry)
    assert fp["support"] == "ready"
    assert fp["suggested_driver"] == "switchbot_color_bulb"


def _load_fetch_deps_module() -> Any:
    import importlib.util

    mod_path = Path(__file__).resolve().parent.parent / "opnsense/pkg/fetch-freebsd-deps.py"
    spec = importlib.util.spec_from_file_location("fetch_freebsd_deps", mod_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_fetch_freebsd_deps_checksums_flavors_and_rsa_signature(tmp_path: Path) -> None:
    import json
    import shutil
    import tarfile

    mod = _load_fetch_deps_module()

    # 1. Checksum verification across FreeBSD pkg 1.x (hex SHA-256) and 2.x (1$, 2$, 3$, 4$)
    sample = tmp_path / "sample.pkg"
    sample.write_bytes(b"freebsd-pkg-test-payload")
    sha256_hex = hashlib.sha256(sample.read_bytes()).hexdigest()
    blake2b_z32 = mod._encode_pkg_zbase32(hashlib.blake2b(sample.read_bytes(), digest_size=64).digest())
    sha256_z32 = mod._encode_pkg_zbase32(hashlib.sha256(sample.read_bytes()).digest())
    blake2s_z32 = mod._encode_pkg_zbase32(hashlib.blake2s(sample.read_bytes(), digest_size=32).digest())

    for expected in (
        sha256_hex,
        f"1${sha256_hex}",
        f"2${blake2b_z32}",
        f"3${sha256_z32}",
        f"4${blake2s_z32}",
    ):
        actual, norm = mod.compute_pkg_checksum(sample, expected)
        assert actual == norm

    with pytest.raises(RuntimeError, match="Unsupported"):
        mod.compute_pkg_checksum(sample, "9$notvalid")
    with pytest.raises(RuntimeError, match="Unsupported"):
        mod.compute_pkg_checksum(sample, "short-bad-sum")

    # 2. Flavor detection picks highest Python flavor first
    yaml_file = tmp_path / "packagesite.yaml"
    yaml_file.write_text(
        "\n".join(
            [
                json.dumps({"name": "py311-pydantic-core", "version": "2.41.0"}),
                json.dumps({"name": "py312-pydantic-core", "version": "2.46.5"}),
                json.dumps({"name": "python313", "version": "3.13.18"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert mod.detect_available_flavors(yaml_file) == ["312", "311"]

    # 3. Cryptographic RSA signature verification of packagesite.pkg (accepts valid, rejects untrusted/tampered)
    openssl_bin = shutil.which("openssl")
    assert openssl_bin is not None
    priv_key = tmp_path / "test.key"
    pub_key = tmp_path / "packagesite.yaml.pub"
    subprocess.check_call([openssl_bin, "genrsa", "-out", str(priv_key), "2048"], stderr=subprocess.DEVNULL)
    subprocess.check_call(
        [openssl_bin, "rsa", "-in", str(priv_key), "-pubout", "-out", str(pub_key)],
        stderr=subprocess.DEVNULL,
    )
    trusted_fp = hashlib.sha256(pub_key.read_bytes()).hexdigest().lower()

    digest_hex_file = tmp_path / "yaml.sha256hex"
    digest_hex_file.write_bytes(hashlib.sha256(yaml_file.read_bytes()).hexdigest().encode("ascii"))
    sig_file = tmp_path / "packagesite.yaml.sig"
    subprocess.check_call(
        [openssl_bin, "dgst", "-sha256", "-sign", str(priv_key), "-out", str(sig_file), str(digest_hex_file)]
    )

    valid_pkg = tmp_path / "valid-packagesite.pkg"
    with tarfile.open(valid_pkg, "w") as tf:
        tf.add(yaml_file, arcname="packagesite.yaml")
        tf.add(pub_key, arcname="packagesite.yaml.pub")
        tf.add(sig_file, arcname="packagesite.yaml.sig")

    extracted = mod.verify_and_extract_catalog(valid_pkg, tmp_path / "ok", trusted_fps={trusted_fp})
    assert extracted.is_file()

    # Untrusted key fingerprint must fail closed
    with pytest.raises(RuntimeError, match="Untrusted FreeBSD repository key"):
        mod.verify_and_extract_catalog(valid_pkg, tmp_path / "untrusted", trusted_fps={"0" * 64})

    # Tampered packagesite.yaml must fail signature verification
    tampered_yaml = tmp_path / "tampered.yaml"
    tampered_yaml.write_text('{"name":"py312-evil","version":"1.0"}\n', encoding="utf-8")
    tampered_pkg = tmp_path / "tampered-packagesite.pkg"
    with tarfile.open(tampered_pkg, "w") as tf:
        tf.add(tampered_yaml, arcname="packagesite.yaml")
        tf.add(pub_key, arcname="packagesite.yaml.pub")
        tf.add(sig_file, arcname="packagesite.yaml.sig")
    with pytest.raises(RuntimeError, match="signature verification"):
        mod.verify_and_extract_catalog(tampered_pkg, tmp_path / "tampered", trusted_fps={trusted_fp})

    # Unsigned archive missing signature files must fail closed
    unsigned_pkg = tmp_path / "unsigned.pkg"
    with tarfile.open(unsigned_pkg, "w") as tf:
        tf.add(yaml_file, arcname="packagesite.yaml")
    with pytest.raises(RuntimeError, match="missing signature files"):
        mod.verify_and_extract_catalog(unsigned_pkg, tmp_path / "unsigned", trusted_fps={trusted_fp})


def test_freebsd_usb_env_detects_missing_and_present_dongle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys
    import core.bumble_backend as bb

    fake_libusb = tmp_path / "libusb.so"
    fake_libusb.write_bytes(b"")
    monkeypatch.setitem(sys.modules, "bumble", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "usb1", SimpleNamespace())
    monkeypatch.setattr(bb.shutil, "which", lambda _name: None)

    # No USB BT dongle visible -> adapter_present=False + actionable warning
    monkeypatch.setattr(bb, "_discover_usb_bt_adapters", lambda: ([], True))
    env_none = bb.inspect_freebsd_usb_environment(libusb_paths=(fake_libusb,))
    assert env_none["adapter_present"] is False
    assert env_none["controllers"] == []
    assert any("No USB Bluetooth adapter detected" in w for w in env_none["warnings"])

    # Real USB BT dongle visible -> adapter_present=True + VID:PID controller + zero warnings
    monkeypatch.setattr(bb, "_discover_usb_bt_adapters", lambda: (["usb:0b05:190e"], True))
    env_found = bb.inspect_freebsd_usb_environment(libusb_paths=(fake_libusb,))
    assert env_found["adapter_present"] is True
    assert env_found["controllers"] == ["usb:0b05:190e"]
    assert env_found["warnings"] == []


def test_head_requests_on_root_and_health(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient
    from app import create_app
    from config import Settings

    root = Path(__file__).resolve().parent.parent
    devices_file = tmp_path / "devices.yaml"
    devices_file.write_text("devices: {}\n", encoding="utf-8")
    extra_dir = tmp_path / "custom_drivers"
    extra_dir.mkdir()
    app = create_app(
        settings=Settings(
            devices_file=devices_file,
            yaml_drivers_dir=root / "drivers/yaml",
            plugins_dir=root / "drivers/plugins",
            extra_drivers_dir=extra_dir,
            mdns_enabled=False,
        )
    )
    with TestClient(app) as client:
        r_root = client.head("/")
        assert r_root.status_code == 200
        assert r_root.content == b""
        assert "etag" in r_root.headers

        r_health = client.head("/health")
        assert r_health.status_code == 200
        assert r_health.content == b""

