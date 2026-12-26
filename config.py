from __future__ import annotations

import math
import os
import secrets
import sys
from dataclasses import dataclass
from pathlib import Path

_BASE_DIR = Path(__file__).resolve().parent
_DEFAULT_LXC_ENV_FILE = Path("/etc/dieengs/dieengs.env")
_DEFAULT_FREEBSD_ENV_FILE = Path("/usr/local/etc/dieengs/dieengs.env")


def load_dotenv_file(env_path: Path | None = None) -> None:
    """Load simple KEY=VALUE lines into os.environ without shell evaluation."""
    default_env = _DEFAULT_FREEBSD_ENV_FILE if sys.platform.startswith("freebsd") else _DEFAULT_LXC_ENV_FILE
    target = env_path or Path(os.getenv("DIEENGS_ENV_FILE", str(default_env)))
    if not target.is_file():
        return
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {'"', "'"}:
            val = val[1:-1]
        if key and key not in os.environ:
            os.environ[key] = val


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float, *, min_val: float | None = None, max_val: float | None = None) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = float(raw)
    except ValueError as exc:
        raise ValueError(f"Environment variable {name}={raw!r} must be a number.") from exc
    if not math.isfinite(val):
        raise ValueError(f"Environment variable {name}={raw!r} must be finite.")
    if min_val is not None and val < min_val:
        raise ValueError(f"Environment variable {name}={val} must be >= {min_val}.")
    if max_val is not None and val > max_val:
        raise ValueError(f"Environment variable {name}={val} must be <= {max_val}.")
    return val


def _env_int(name: str, default: int, *, min_val: int | None = None, max_val: int | None = None) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw)
    except ValueError as exc:
        raise ValueError(f"Environment variable {name}={raw!r} must be an integer.") from exc
    if min_val is not None and val < min_val:
        raise ValueError(f"Environment variable {name}={val} must be >= {min_val}.")
    if max_val is not None and val > max_val:
        raise ValueError(f"Environment variable {name}={val} must be <= {max_val}.")
    return val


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
    ble_backend: str = "auto"
    ble_adapter: str | None = None
    ble_connect_timeout: float = 10.0
    ble_write_timeout: float = 5.0
    ble_scan_timeout: float = 5.0
    ble_retries: int = 2
    ble_retry_backoff: float = 0.5
    ble_keepalive_seconds: float = 30.0
    ble_max_warm_connections: int = 4
    demo_mode: bool = False
    auto_generated_api_key_path: Path | None = None
    mqtt_enabled: bool = False
    mqtt_host: str | None = None
    mqtt_port: int = 1883
    mqtt_username: str | None = None
    mqtt_password: str | None = None
    mqtt_tls: bool = False
    mqtt_prefix: str = "dieengs"
    ha_discovery_prefix: str = "homeassistant"
    mdns_enabled: bool = True
    mdns_hostname: str = "dieengs"
    log_level: str = "INFO"

    @property
    def resolved_extra_drivers_dir(self) -> Path:
        """Directory used to load and save user-created YAML/plugin drivers."""
        return self.extra_drivers_dir or (self.devices_file.parent / "custom_drivers")

    @property
    def resolved_homekit_pairings_file(self) -> Path:
        """File used to persist HAP-BLE pairing keys (0600 permissions)."""
        return self.devices_file.parent / "homekit_pairings.json"

    @classmethod
    def from_env(cls) -> Settings:
        load_dotenv_file()
        mqtt_host = os.getenv("DIEENGS_MQTT_HOST") or None
        mqtt_enabled_raw = os.getenv("DIEENGS_MQTT_ENABLED")
        if mqtt_enabled_raw is not None:
            mqtt_enabled = _env_bool("DIEENGS_MQTT_ENABLED", False)
        else:
            mqtt_enabled = bool(mqtt_host)

        extra_dir_raw = os.getenv("DIEENGS_EXTRA_DRIVERS_DIR")
        devices_file = Path(os.getenv("DIEENGS_DEVICES_FILE", str(_BASE_DIR / "devices.yaml")))
        api_key_raw = os.getenv("DIEENGS_API_KEY")
        api_key = api_key_raw.strip() if api_key_raw and api_key_raw.strip() else None
        auto_key_path: Path | None = None
        if (
            api_key is None
            and _env_bool("DIEENGS_AUTO_AUTH", False)
            and not _env_bool("DIEENGS_DISABLE_AUTH", False)
        ):
            key_file = devices_file.parent / ".api_key"
            try:
                key_file.parent.mkdir(parents=True, exist_ok=True)
                if key_file.is_file():
                    existing_key = key_file.read_text(encoding="utf-8").strip()
                    if existing_key:
                        api_key = existing_key
                        auto_key_path = key_file
                if api_key is None:
                    api_key = secrets.token_urlsafe(36)
                    fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        handle.write(f"{api_key}\n")
                    try:
                        os.chmod(key_file, 0o600)
                    except OSError:
                        pass
                    auto_key_path = key_file
            except OSError:
                # Fallback to ephemeral runtime key if data volume is read-only
                api_key = secrets.token_urlsafe(36)

        adapter = os.getenv("DIEENGS_BLE_ADAPTER")
        ble_backend = (os.getenv("DIEENGS_BLE_BACKEND") or "auto").strip().lower() or "auto"
        if ble_backend not in {"auto", "bleak", "bumble"}:
            raise ValueError(f"DIEENGS_BLE_BACKEND={ble_backend!r} must be 'auto', 'bleak', or 'bumble'.")

        return cls(
            host=os.getenv("DIEENGS_HOST", "127.0.0.1"),
            port=_env_int("DIEENGS_PORT", 8000, min_val=1, max_val=65535),
            api_key=api_key,
            devices_file=devices_file,
            yaml_drivers_dir=Path(
                os.getenv("DIEENGS_YAML_DRIVERS_DIR", str(_BASE_DIR / "drivers" / "yaml"))
            ),
            plugins_dir=Path(
                os.getenv("DIEENGS_PLUGINS_DIR", str(_BASE_DIR / "drivers" / "plugins"))
            ),
            extra_drivers_dir=Path(extra_dir_raw) if extra_dir_raw and extra_dir_raw.strip() else None,
            ble_backend=ble_backend,
            ble_adapter=adapter.strip() if adapter and adapter.strip() else None,
            ble_connect_timeout=_env_float("DIEENGS_BLE_CONNECT_TIMEOUT", 10.0, min_val=0.5, max_val=30.0),
            ble_write_timeout=_env_float("DIEENGS_BLE_WRITE_TIMEOUT", 5.0, min_val=0.5, max_val=30.0),
            ble_scan_timeout=_env_float("DIEENGS_BLE_SCAN_TIMEOUT", 5.0, min_val=0.2, max_val=30.0),
            ble_retries=_env_int("DIEENGS_BLE_RETRIES", 2, min_val=0, max_val=5),
            ble_retry_backoff=_env_float("DIEENGS_BLE_RETRY_BACKOFF", 0.5, min_val=0.0, max_val=10.0),
            ble_keepalive_seconds=_env_float(
                "DIEENGS_BLE_KEEPALIVE_SECONDS", 30.0, min_val=0.0, max_val=300.0
            ),
            ble_max_warm_connections=_env_int(
                "DIEENGS_BLE_MAX_WARM_CONNECTIONS", 4, min_val=1, max_val=16
            ),
            demo_mode=_env_bool("DIEENGS_DEMO_MODE", False),
            auto_generated_api_key_path=auto_key_path,
            mqtt_enabled=mqtt_enabled,
            mqtt_host=mqtt_host,
            mqtt_port=_env_int("DIEENGS_MQTT_PORT", 1883, min_val=1, max_val=65535),
            mqtt_username=os.getenv("DIEENGS_MQTT_USERNAME") or None,
            mqtt_password=os.getenv("DIEENGS_MQTT_PASSWORD") or None,
            mqtt_tls=_env_bool("DIEENGS_MQTT_TLS", False),
            mqtt_prefix=os.getenv("DIEENGS_MQTT_PREFIX", "dieengs").strip("/") or "dieengs",
            ha_discovery_prefix=(
                os.getenv("DIEENGS_HA_DISCOVERY_PREFIX", "homeassistant").strip("/") or "homeassistant"
            ),
            mdns_enabled=_env_bool("DIEENGS_MDNS_ENABLED", True),
            mdns_hostname=os.getenv("DIEENGS_MDNS_HOSTNAME", "dieengs").strip() or "dieengs",
            log_level=os.getenv("DIEENGS_LOG_LEVEL", "INFO").upper(),
        )
