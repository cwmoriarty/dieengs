from __future__ import annotations

import asyncio
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bleak.exc import BleakError
from fastapi.testclient import TestClient

from app import create_app
from api.routes import FailedAuthLimiter
from config import Settings
from core.ble_manager import BLEManager, GattWriteStep
from core.bumble_backend import inspect_freebsd_usb_environment

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_client(tmp_path: Path, *, api_key: str | None = None, keepalive: float = 30.0) -> TestClient:
    devices_file = tmp_path / "devices.yaml"
    devices_file.write_text("devices: {}\n", encoding="utf-8")
    extra_dir = tmp_path / "custom_drivers"
    extra_dir.mkdir(exist_ok=True)
    settings = Settings(
        api_key=api_key,
        devices_file=devices_file,
        yaml_drivers_dir=REPO_ROOT / "drivers" / "yaml",
        plugins_dir=REPO_ROOT / "drivers" / "plugins",
        extra_drivers_dir=extra_dir,
        ble_keepalive_seconds=keepalive,
        ble_retries=0,
        ble_retry_backoff=0.0,
        mdns_enabled=False,
    )
    return TestClient(create_app(settings=settings))


@pytest.mark.asyncio
async def test_ble_keepalive_pool_warm_speedup_stale_recovery_and_idle_evict() -> None:
    state = {"connects": 0, "disconnects": 0, "writes": 0, "fail_next_write": False}

    def factory(mac: str, **kwargs: object) -> MagicMock:
        c = MagicMock()
        c.is_connected = False

        async def connect() -> None:
            state["connects"] += 1
            await asyncio.sleep(0.06)  # Simulate cold BLE connect + GATT discovery
            c.is_connected = True

        async def write_gatt_char(uuid: str, payload: bytes, response: bool = False) -> None:
            if state["fail_next_write"]:
                state["fail_next_write"] = False
                c.is_connected = False
                raise BleakError("Peripheral disconnected while idle")
            state["writes"] += 1
            await asyncio.sleep(0.0005)  # Warm ATT write-without-response

        async def disconnect() -> None:
            if c.is_connected:
                c.is_connected = False
            state["disconnects"] += 1

        c.connect = AsyncMock(side_effect=connect)
        c.write_gatt_char = AsyncMock(side_effect=write_gatt_char)
        c.disconnect = AsyncMock(side_effect=disconnect)
        return c

    with patch("bleak.BleakClient", MagicMock(side_effect=factory)):
        mgr = BLEManager(retries=0, keepalive_seconds=0.15, max_warm_connections=2)
        await mgr.start()
        try:
            r1 = await mgr.write_raw("AA:BB:CC:DD:EE:01", "fff3", b"\x01")
            r2 = await mgr.write_raw("AA:BB:CC:DD:EE:01", "fff3", b"\x02")
            assert r1.warm_hit is False
            assert r2.warm_hit is True
            assert state["connects"] == 1
            assert r2.duration_ms < r1.duration_ms / 5

            stats = mgr.stats()
            assert stats["active_warm_links"] == 1
            assert stats["warm_hits"] == 1
            assert stats["cold_connects"] == 1
            assert stats["speedup_ratio"] is not None and stats["speedup_ratio"] >= 5.0

            # Stale warm link self-heals transparently on next write
            state["fail_next_write"] = True
            r3 = await mgr.write_raw("AA:BB:CC:DD:EE:01", "fff3", b"\x03")
            assert r3.warm_hit is False
            assert state["connects"] == 2
            assert state["writes"] == 3

            # Idle reaper disconnects warm link automatically
            await asyncio.sleep(0.25)
            assert mgr.stats()["active_warm_links"] == 0
        finally:
            await mgr.stop()

    assert state["disconnects"] >= 2


@pytest.mark.asyncio
async def test_scene_coalesces_consecutive_steps_on_same_device(tmp_path: Path) -> None:
    from core.automation import SceneEntry, SceneStep
    from core.registry import DeviceEntry, DeviceRegistry
    from drivers.loader import load_driver_registry

    connects = 0
    writes: list[str] = []

    def factory(mac: str, **kwargs: object) -> MagicMock:
        c = MagicMock()
        c.is_connected = False

        async def connect() -> None:
            nonlocal connects
            connects += 1
            c.is_connected = True

        async def write_gatt_char(uuid: str, payload: bytes, response: bool = False) -> None:
            writes.append(payload.hex())

        async def disconnect() -> None:
            c.is_connected = False

        c.connect = AsyncMock(side_effect=connect)
        c.write_gatt_char = AsyncMock(side_effect=write_gatt_char)
        c.disconnect = AsyncMock(side_effect=disconnect)
        return c

    drv_reg = load_driver_registry(
        yaml_dir=REPO_ROOT / "drivers" / "yaml",
        plugins_dir=REPO_ROOT / "drivers" / "plugins",
    )
    dev_file = tmp_path / "devices.yaml"
    dev_file.write_text("devices: {}\n", encoding="utf-8")
    reg = DeviceRegistry.load(dev_file, drv_reg)
    reg.save_device("strip", DeviceEntry(mac="AA:BB:CC:DD:EE:11", driver="switchbot_strip_light"))
    reg.save_scene(
        "movie_mode",
        SceneEntry(
            label="Movie Mode",
            steps=[
                SceneStep(device="strip", command="on"),
                SceneStep(device="strip", command="brightness", params={"brightness": 35}),
                SceneStep(device="strip", command="color", params={"r": 255, "g": 80, "b": 0}),
            ],
        ),
    )

    with patch("bleak.BleakClient", MagicMock(side_effect=factory)):
        # Even with keepalive=0, all 3 consecutive commands coalesce into 1 BLE connection
        mgr = BLEManager(retries=0, keepalive_seconds=0.0)
        await mgr.start()
        try:
            res = await reg.run_scene(mgr, "movie_mode")
        finally:
            await mgr.stop()

    assert connects == 1
    assert len(writes) == 3
    assert all(step.get("batched") is True for step in res["steps"])


def test_http_etag_bootstrap_cached_scan_diagnostics_and_cookie_auth(tmp_path: Path) -> None:
    secret = "test-super-secret-token-123456"
    with _make_client(tmp_path, api_key=secret) as client:
        # 1. GET / returns ETag and supports 304 Not Modified
        r1 = client.get("/")
        assert r1.status_code == 200
        etag = r1.headers.get("etag")
        assert etag
        r2 = client.get("/", headers={"If-None-Match": etag})
        assert r2.status_code == 304

        # 2. Unauthenticated bootstrap fails 401
        assert client.get("/bootstrap").status_code == 401
        assert client.get("/auth/status").json() == {"auth_required": True, "authenticated": False}

        # 3. Invalid login rejected 401
        assert client.post("/auth/login", json={"token": "wrong", "remember": False}).status_code == 401

        # 4. Valid login sets HttpOnly SameSite=Strict cookie and unlocks /bootstrap & /diagnostics
        login = client.post("/auth/login", json={"token": secret, "remember": True})
        assert login.status_code == 200
        set_cookie = login.headers.get("set-cookie", "")
        assert "dieengs_session=" in set_cookie
        assert "httponly" in set_cookie.lower()
        assert "samesite=strict" in set_cookie.lower()
        assert "max-age=" in set_cookie.lower()

        assert client.get("/auth/status").json() == {"auth_required": True, "authenticated": True}
        boot = client.get("/bootstrap")
        assert boot.status_code == 200
        boot_json = boot.json()
        assert "health" in boot_json
        assert "drivers" in boot_json and len(boot_json["drivers"]) >= 15
        assert "devices" in boot_json

        diag = client.get("/diagnostics")
        assert diag.status_code == 200
        diag_text = json.dumps(diag.json())
        assert secret not in diag_text
        assert diag.json()["version"] == client.app.version

        # 5. Logout invalidates cookie
        assert client.post("/auth/logout").status_code == 200
        assert client.get("/bootstrap").status_code == 401


def test_per_ip_auth_and_webhook_rate_limiting(tmp_path: Path) -> None:
    with _make_client(tmp_path, api_key="real-key") as client:
        client.app.state.auth_limiter = FailedAuthLimiter(limit=3, window_s=60.0)
        for _ in range(3):
            assert client.get("/devices", headers={"Authorization": "Bearer wrong"}).status_code == 401
        blocked = client.get("/devices", headers={"Authorization": "Bearer wrong"})
        assert blocked.status_code == 429
        assert "retry-after" in blocked.headers

    with _make_client(tmp_path, api_key=None) as client:
        client.app.state.auth_limiter = FailedAuthLimiter(limit=2, window_s=60.0)
        assert client.post("/hooks/nonexistent1").status_code == 404
        assert client.post("/hooks/nonexistent2").status_code == 404
        assert client.post("/hooks/nonexistent3").status_code == 429


def test_auto_auth_persists_0600_api_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DIEENGS_API_KEY", raising=False)
    monkeypatch.setenv("DIEENGS_AUTO_AUTH", "1")
    monkeypatch.setenv("DIEENGS_DEVICES_FILE", str(tmp_path / "devices.yaml"))
    cfg1 = Settings.from_env()
    assert cfg1.api_key is not None and len(cfg1.api_key) >= 32
    key_file = tmp_path / ".api_key"
    assert key_file.is_file()
    assert (os.stat(key_file).st_mode & 0o777) == 0o600
    cfg2 = Settings.from_env()
    assert cfg2.api_key == cfg1.api_key


def test_freebsd_ng_ubt_detection() -> None:
    def fake_which(name: str) -> str | None:
        return f"/sbin/{name}" if name in {"kldstat", "usbconfig"} else None

    def fake_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        if "kldstat" in cmd[0]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="ugen0.2: <Realtek Bluetooth Radio>", stderr="")

    with patch("core.bumble_backend.shutil.which", side_effect=fake_which), patch(
        "core.bumble_backend.subprocess.run", side_effect=fake_run
    ):
        info = inspect_freebsd_usb_environment(adapter="usb:0")
    assert info["ng_ubt_loaded"] is True
    assert any("kldunload ng_ubt" in w for w in info["warnings"])


def test_opnsense_zero_ssh_token_rotate_and_legal_packaging(tmp_path: Path) -> None:
    sync_path = REPO_ROOT / "opnsense/sync-config.py"
    spec = importlib.util.spec_from_file_location("opnsense_sync_v015", sync_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    env_file = tmp_path / "dieengs.env"
    env_file.write_text("DIEENGS_HOST=10.0.0.1\nDIEENGS_API_KEY=initial-token\n", encoding="utf-8")
    assert mod.read_or_init_token(env_file) == "initial-token"
    new_tok = mod.rotate_token(env_file, apply_service=False)
    assert new_tok != "initial-token" and len(new_tok) >= 32
    env_text = env_file.read_text(encoding="utf-8")
    assert "DIEENGS_HOST=10.0.0.1" in env_text
    assert f"DIEENGS_API_KEY={new_tok}" in env_text
    diag = mod.collect_diagnostics(env_file)
    assert "adapter" in diag and "warnings" in diag

    # Legal, log rotation, and production packaging invariants
    assert (REPO_ROOT / "LICENSE").is_file()
    assert "MIT License" in (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
    assert (REPO_ROOT / "THIRD_PARTY_LICENSES.md").is_file()
    assert (REPO_ROOT / "SECURITY.md").is_file()
    newsyslog_conf = (REPO_ROOT / "opnsense/newsyslog/dieengs.conf").read_text(encoding="utf-8")
    assert "/var/log/dieengs.log" in newsyslog_conf
    assert "/var/run/dieengs.pid" in newsyslog_conf
    assert "newsyslog.conf.d/dieengs.conf" in (REPO_ROOT / "opnsense/pkg/build-repo.sh").read_text(encoding="utf-8")
    assert "newsyslog.conf.d/dieengs.conf" in (REPO_ROOT / "opnsense/install.sh").read_text(encoding="utf-8")
    assert "DIEENGS_AUTO_AUTH" in (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "ghcr.io/cwmoriarty/dieengs:latest" in (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "tag -l 'v*'" in (REPO_ROOT / "lxc/install.sh").read_text(encoding="utf-8")


def test_demo_mode_end_to_end_and_bthome_fingerprint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DIEENGS_DEVICES_FILE", str(tmp_path / "demo_devices.yaml"))
    settings = Settings(
        devices_file=tmp_path / "demo_devices.yaml",
        yaml_drivers_dir=REPO_ROOT / "drivers" / "yaml",
        plugins_dir=REPO_ROOT / "drivers" / "plugins",
        extra_drivers_dir=tmp_path / "custom_drivers",
        demo_mode=True,
        ble_keepalive_seconds=30.0,
        mdns_enabled=False,
    )
    with TestClient(create_app(settings=settings)) as client:
        boot = client.get("/bootstrap")
        assert boot.status_code == 200
        data = boot.json()
        assert data["health"]["demo_mode"] is True
        assert data["health"]["backend"] == "demo"
        assert "studio_bot" in data["devices"]
        assert "morning_bench" in data["scenes"]

        # Cold then warm command demonstrates keep-alive speedup in demo mode
        r1 = client.post("/devices/studio_bot/press")
        r2 = client.post("/devices/studio_bot/press")
        assert r1.status_code == 200 and r2.status_code == 200
        assert r1.json()["warm_hit"] is False
        assert r2.json()["warm_hit"] is True
        assert r2.json()["duration_ms"] < r1.json()["duration_ms"] / 10

        # Scan completes quickly and fingerprints BTHome v2 as passive sensor
        scan = client.get("/scan?timeout=5")
        assert scan.status_code == 200
        scan_data = scan.json()
        assert scan_data["count"] == 10
        bthome = next(d for d in scan_data["devices"] if d["name"] == "BTHome-Patio")
        assert bthome["fingerprint"]["support"] == "passive"
        assert bthome["readings"]["temperature_c"] == 16.4
        assert bthome["readings"]["humidity_pct"] == 62.0

