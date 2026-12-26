#!/usr/bin/env python3
"""Sync OPNsense /conf/config.xml DieEngs settings to /usr/local/etc/dieengs/dieengs.env.

Runs under OPNsense configd (`configctl dieengs reconfigure`) as root.
Preserves DIEENGS_API_KEY from existing dieengs.env so the secret stays off config.xml.
"""
from __future__ import annotations

import argparse
import grp
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

_HOST_RE = re.compile(r"^[0-9A-Fa-f:.]{1,64}$|^[A-Za-z0-9.-]{1,253}$")
_ADAPTER_RE = re.compile(r"^(usb|pyusb):([0-9]{1,3}|[0-9A-Fa-f]{4}:[0-9A-Fa-f]{4})$")
_MQTT_HOST_RE = re.compile(r"^[A-Za-z0-9._:-]{1,253}$")
_MQTT_PREFIX_RE = re.compile(r"^[A-Za-z0-9_/-]{1,64}$")
_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR"}


def _sanitize_single_line(val: str) -> str:
    return val.replace("\r", "").replace("\n", "").strip()


def _read_existing_env(env_path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not env_path.is_file():
        return out
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {'"', "'"}:
            val = val[1:-1]
        if key:
            out[key] = val
    return out


def _detect_lan_ip(root: ET.Element | None) -> str:
    if root is not None:
        lan_ip = root.findtext("./interfaces/lan/ipaddr") or ""
        lan_ip = _sanitize_single_line(lan_ip)
        if lan_ip and lan_ip.lower() not in {"dhcp", "dhcp6", "none", "slaac"} and _HOST_RE.match(lan_ip):
            return lan_ip
    return "127.0.0.1"


def _xml_text(node: ET.Element | None, tag: str, default: str = "") -> str:
    if node is None:
        return default
    raw = node.findtext(tag)
    if raw is None:
        return default
    return _sanitize_single_line(raw)


def _atomic_write(path: Path, content: str, *, mode: int, group_name: str | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.chmod(tmp_path, mode)
            handle.write(content)
        if group_name and os.geteuid() == 0:
            try:
                gid = grp.getgrnam(group_name).gr_gid
                os.chown(tmp_path, 0, gid)
            except (KeyError, OSError):
                pass
        os.replace(tmp_path, path)
        os.chmod(path, mode)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def sync_config(
    *,
    config_xml: Path,
    env_file: Path,
    rc_conf: Path,
    data_dir: Path,
    app_dir: Path,
    service_user: str = "dieengs",
    service_group: str = "dieengs",
    apply_service: bool = True,
) -> dict[str, str | bool]:
    existing = _read_existing_env(env_file)

    root: ET.Element | None = None
    if config_xml.is_file():
        root = ET.parse(config_xml).getroot()

    general = root.find("./OPNsense/dieengs/general") if root is not None else None

    enabled_raw = _xml_text(general, "enabled", "1")
    enabled = enabled_raw not in {"0", "false", "no", "off"}

    host_raw = _xml_text(general, "host", "")
    if host_raw and _HOST_RE.match(host_raw):
        host = host_raw
    elif not host_raw:
        if general is not None:
            host = _detect_lan_ip(root)
        else:
            host = existing.get("DIEENGS_HOST") or _detect_lan_ip(root)
            if not _HOST_RE.match(host):
                host = _detect_lan_ip(root)
    else:
        raise ValueError(f"Invalid host '{host_raw}'")

    port_raw = _xml_text(general, "port", existing.get("DIEENGS_PORT", "8000"))
    if not port_raw.isdigit() or not (1 <= int(port_raw) <= 65535):
        raise ValueError(f"Invalid port '{port_raw}'")
    port = str(int(port_raw))

    adapter = _xml_text(general, "ble_adapter", existing.get("DIEENGS_BLE_ADAPTER", "usb:0")) or "usb:0"
    if not _ADAPTER_RE.match(adapter):
        raise ValueError(f"Invalid ble_adapter '{adapter}'")

    log_level = _xml_text(general, "log_level", existing.get("DIEENGS_LOG_LEVEL", "INFO")).upper() or "INFO"
    if log_level not in _LOG_LEVELS:
        log_level = "INFO"

    mqtt_enabled = _xml_text(general, "mqtt_enabled", "0") in {"1", "true", "yes", "on"}
    mqtt_host = _xml_text(general, "mqtt_host", "")
    if mqtt_host and not _MQTT_HOST_RE.match(mqtt_host):
        raise ValueError(f"Invalid mqtt_host '{mqtt_host}'")
    mqtt_port_raw = _xml_text(general, "mqtt_port", "1883") or "1883"
    if not mqtt_port_raw.isdigit() or not (1 <= int(mqtt_port_raw) <= 65535):
        raise ValueError(f"Invalid mqtt_port '{mqtt_port_raw}'")
    mqtt_port = str(int(mqtt_port_raw))
    mqtt_username = _xml_text(general, "mqtt_username", "")
    mqtt_password = _xml_text(general, "mqtt_password", "")
    mqtt_tls = _xml_text(general, "mqtt_tls", "0") in {"1", "true", "yes", "on"}
    mqtt_prefix = _xml_text(general, "mqtt_prefix", "dieengs") or "dieengs"
    if not _MQTT_PREFIX_RE.match(mqtt_prefix):
        raise ValueError(f"Invalid mqtt_prefix '{mqtt_prefix}'")

    api_key = _sanitize_single_line(existing.get("DIEENGS_API_KEY", "")) or secrets.token_urlsafe(36)
    devices_file = _sanitize_single_line(existing.get("DIEENGS_DEVICES_FILE", "")) or str(
        data_dir / "devices.yaml"
    )
    extra_drivers = _sanitize_single_line(existing.get("DIEENGS_EXTRA_DRIVERS_DIR", "")) or str(
        data_dir / "custom_drivers"
    )

    env_lines = [
        "# DieEngs BLE Bridge configuration (managed by OPNsense Services > DieEngs)",
        f"DIEENGS_HOST={host}",
        f"DIEENGS_PORT={port}",
        f"DIEENGS_API_KEY={api_key}",
        "DIEENGS_BLE_BACKEND=bumble",
        f"DIEENGS_BLE_ADAPTER={adapter}",
        f"DIEENGS_DEVICES_FILE={devices_file}",
        f"DIEENGS_EXTRA_DRIVERS_DIR={extra_drivers}",
        f"DIEENGS_LOG_LEVEL={log_level}",
        f"DIEENGS_MQTT_ENABLED={'true' if (mqtt_enabled and mqtt_host) else 'false'}",
    ]
    if mqtt_enabled and mqtt_host:
        env_lines.extend(
            [
                f"DIEENGS_MQTT_HOST={mqtt_host}",
                f"DIEENGS_MQTT_PORT={mqtt_port}",
                f"DIEENGS_MQTT_TLS={'true' if mqtt_tls else 'false'}",
                f"DIEENGS_MQTT_PREFIX={mqtt_prefix}",
            ]
        )
        if mqtt_username:
            env_lines.append(f"DIEENGS_MQTT_USERNAME={mqtt_username}")
        if mqtt_password:
            env_lines.append(f"DIEENGS_MQTT_PASSWORD={mqtt_password}")

    _atomic_write(env_file, "\n".join(env_lines) + "\n", mode=0o640, group_name=service_group)

    rc_content = (
        f'dieengs_enable="{"YES" if enabled else "NO"}"\n'
        f'dieengs_user="{service_user}"\n'
        f'dieengs_group="{service_group}"\n'
        f'dieengs_app_dir="{app_dir}"\n'
        f'dieengs_env_file="{env_file}"\n'
    )
    _atomic_write(rc_conf, rc_content, mode=0o644)

    if apply_service and Path("/usr/local/etc/rc.d/dieengs").is_file():
        action = "onerestart" if enabled else "onestop"
        subprocess.run(
            ["/usr/local/etc/rc.d/dieengs", action],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    return {
        "enabled": enabled,
        "host": host,
        "port": port,
        "ble_adapter": adapter,
        "mqtt_enabled": bool(mqtt_enabled and mqtt_host),
    }


def read_or_init_token(env_file: Path, *, service_group: str = "dieengs") -> str:
    """Return DIEENGS_API_KEY from env_file, creating one atomically if absent."""
    existing = _read_existing_env(env_file)
    token = _sanitize_single_line(existing.get("DIEENGS_API_KEY", ""))
    if token:
        return token
    return rotate_token(env_file, service_group=service_group, apply_service=False)


def rotate_token(
    env_file: Path,
    *,
    service_group: str = "dieengs",
    apply_service: bool = True,
) -> str:
    """Generate a new random DIEENGS_API_KEY, update env_file atomically, and restart if running."""
    new_token = secrets.token_urlsafe(36)
    lines: list[str] = []
    replaced = False
    if env_file.is_file():
        for raw_line in env_file.read_text(encoding="utf-8").splitlines():
            if raw_line.strip().startswith("DIEENGS_API_KEY="):
                lines.append(f"DIEENGS_API_KEY={new_token}")
                replaced = True
            else:
                lines.append(raw_line)
    if not replaced:
        lines.append(f"DIEENGS_API_KEY={new_token}")
    _atomic_write(env_file, "\n".join(lines) + "\n", mode=0o640, group_name=service_group)
    if apply_service and Path("/usr/local/etc/rc.d/dieengs").is_file():
        status_proc = subprocess.run(
            ["/usr/local/etc/rc.d/dieengs", "onestatus"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if status_proc.returncode == 0:
            subprocess.run(
                ["/usr/local/etc/rc.d/dieengs", "onerestart"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    return new_token


def collect_diagnostics(env_file: Path) -> dict[str, object]:
    """Check FreeBSD USB Bluetooth adapters and ng_ubt conflict status for OPNsense UI."""
    existing = _read_existing_env(env_file)
    adapter = existing.get("DIEENGS_BLE_ADAPTER", "usb:0")
    usb_bt: list[str] = []
    usbconfig_bin = shutil.which("usbconfig")
    if usbconfig_bin:
        try:
            proc = subprocess.run(
                [usbconfig_bin, "list"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            for line in proc.stdout.splitlines():
                if any(k in line.lower() for k in ("bluetooth", "csr", "bcm", "realtek", "rtl", "bt")):
                    usb_bt.append(line.strip())
        except (OSError, subprocess.SubprocessError):
            pass

    ng_ubt_loaded = False
    kldstat_bin = shutil.which("kldstat")
    if kldstat_bin:
        try:
            kld = subprocess.run(
                [kldstat_bin, "-q", "-m", "ng_ubt"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            ng_ubt_loaded = kld.returncode == 0
        except (OSError, subprocess.SubprocessError):
            pass

    warnings: list[str] = []
    if ng_ubt_loaded:
        warnings.append(
            "Kernel module ng_ubt is loaded and may block libusb access. Run 'kldunload ng_ubt'."
        )
    if not usb_bt and usbconfig_bin:
        warnings.append("No USB Bluetooth adapter detected by usbconfig list.")
    return {
        "adapter": adapter,
        "ng_ubt_loaded": ng_ubt_loaded,
        "usb_bt_devices": usb_bt,
        "warnings": warnings,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync OPNsense DieEngs settings to dieengs.env")
    parser.add_argument("--config-xml", type=Path, default=Path("/conf/config.xml"))
    parser.add_argument("--env-file", type=Path, default=Path("/usr/local/etc/dieengs/dieengs.env"))
    parser.add_argument("--rc-conf", type=Path, default=Path("/etc/rc.conf.d/dieengs"))
    parser.add_argument("--data-dir", type=Path, default=Path("/usr/local/etc/dieengs/data"))
    parser.add_argument("--app-dir", type=Path, default=Path("/usr/local/dieengs"))
    parser.add_argument("--no-service", action="store_true")
    parser.add_argument("--print-token", action="store_true")
    parser.add_argument("--rotate-token", action="store_true")
    parser.add_argument("--diagnostics", action="store_true")
    args = parser.parse_args(argv)

    if args.print_token:
        print(read_or_init_token(args.env_file))
        return 0
    if args.rotate_token:
        print(rotate_token(args.env_file, apply_service=not args.no_service))
        return 0
    if args.diagnostics:
        print(json.dumps(collect_diagnostics(args.env_file)))
        return 0

    sync_config(
        config_xml=args.config_xml,
        env_file=args.env_file,
        rc_conf=args.rc_conf,
        data_dir=args.data_dir,
        app_dir=args.app_dir,
        apply_service=not args.no_service,
    )
    print("OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
