from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

_BASE_DIR = Path(__file__).resolve().parent


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return float(raw)


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return int(raw)


@dataclass(frozen=True)
class Settings:
    """Application settings loaded from DIEENGS_* environment variables."""

    host: str = "127.0.0.1"
    port: int = 8000
    api_key: str | None = None
    devices_file: Path = _BASE_DIR / "devices.yaml"
    yaml_drivers_dir: Path = _BASE_DIR / "drivers" / "yaml"
    plugins_dir: Path = _BASE_DIR / "drivers" / "plugins"
    extra_drivers_dir: Path | None = None
    ble_adapter: str | None = None
    ble_connect_timeout: float = 10.0
    ble_write_timeout: float = 5.0
    ble_scan_timeout: float = 5.0
    ble_retries: int = 2
    ble_retry_backoff: float = 0.5
    mqtt_enabled: bool = False
    mqtt_host: str | None = None
    mqtt_port: int = 1883
    mqtt_username: str | None = None
    mqtt_password: str | None = None
    mqtt_tls: bool = False
    mqtt_prefix: str = "dieengs"
    log_level: str = "INFO"

    @classmethod
    def from_env(cls) -> Settings:
        mqtt_host = os.getenv("DIEENGS_MQTT_HOST") or None
        mqtt_enabled_raw = os.getenv("DIEENGS_MQTT_ENABLED")
        if mqtt_enabled_raw is not None:
            mqtt_enabled = _env_bool("DIEENGS_MQTT_ENABLED", False)
        else:
            mqtt_enabled = bool(mqtt_host)

        extra_dir_raw = os.getenv("DIEENGS_EXTRA_DRIVERS_DIR")
        api_key = os.getenv("DIEENGS_API_KEY")
        adapter = os.getenv("DIEENGS_BLE_ADAPTER")

        return cls(
            host=os.getenv("DIEENGS_HOST", "127.0.0.1"),
            port=_env_int("DIEENGS_PORT", 8000),
            api_key=api_key.strip() if api_key and api_key.strip() else None,
            devices_file=Path(os.getenv("DIEENGS_DEVICES_FILE", str(_BASE_DIR / "devices.yaml"))),
            yaml_drivers_dir=Path(
                os.getenv("DIEENGS_YAML_DRIVERS_DIR", str(_BASE_DIR / "drivers" / "yaml"))
            ),
            plugins_dir=Path(
                os.getenv("DIEENGS_PLUGINS_DIR", str(_BASE_DIR / "drivers" / "plugins"))
            ),
            extra_drivers_dir=Path(extra_dir_raw) if extra_dir_raw else None,
            ble_adapter=adapter.strip() if adapter and adapter.strip() else None,
            ble_connect_timeout=_env_float("DIEENGS_BLE_CONNECT_TIMEOUT", 10.0),
            ble_write_timeout=_env_float("DIEENGS_BLE_WRITE_TIMEOUT", 5.0),
            ble_scan_timeout=_env_float("DIEENGS_BLE_SCAN_TIMEOUT", 5.0),
            ble_retries=_env_int("DIEENGS_BLE_RETRIES", 2),
            ble_retry_backoff=_env_float("DIEENGS_BLE_RETRY_BACKOFF", 0.5),
            mqtt_enabled=mqtt_enabled,
            mqtt_host=mqtt_host,
            mqtt_port=_env_int("DIEENGS_MQTT_PORT", 1883),
            mqtt_username=os.getenv("DIEENGS_MQTT_USERNAME") or None,
            mqtt_password=os.getenv("DIEENGS_MQTT_PASSWORD") or None,
            mqtt_tls=_env_bool("DIEENGS_MQTT_TLS", False),
            mqtt_prefix=os.getenv("DIEENGS_MQTT_PREFIX", "dieengs").strip("/") or "dieengs",
            log_level=os.getenv("DIEENGS_LOG_LEVEL", "INFO").upper(),
        )
