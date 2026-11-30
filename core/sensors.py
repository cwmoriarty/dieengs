from __future__ import annotations

import struct
from typing import Any

from core.ble_manager import DiscoveredDevice, normalize_uuid

_SWITCHBOT_SD_UUID = normalize_uuid("fd3d")
_BTHOME_SD_UUID = normalize_uuid("fcd2")
_ATC_SD_UUID = normalize_uuid("181a")
_RUUVI_MFG_ID = 1177


def _decode_switchbot(sd_hex: str) -> dict[str, Any]:
    try:
        raw = bytes.fromhex(sd_hex)
    except ValueError:
        return {}
    if len(raw) < 3:
        return {}
    model = raw[0] & 0x7F
    readings: dict[str, Any] = {}
    battery = raw[2] & 0x7F
    if 0 <= battery <= 100:
        readings["battery_pct"] = battery

    # SwitchBot Meter / Meter Plus / Outdoor Meter (0x54='T', 0x69='i', 0x77='w')
    if model in {0x54, 0x69, 0x77} and len(raw) >= 6:
        temp_frac = (raw[3] & 0x0F) / 10.0
        temp_int = raw[4] & 0x7F
        is_positive = bool(raw[4] & 0x80)
        temp_c = round((temp_int + temp_frac) * (1 if is_positive else -1), 1)
        humidity = raw[5] & 0x7F
        readings["temperature_c"] = temp_c
        if 0 <= humidity <= 100:
            readings["humidity_pct"] = humidity
    return readings


def _decode_bthome_v2(sd_hex: str) -> dict[str, Any]:
    try:
        raw = bytes.fromhex(sd_hex)
    except ValueError:
        return {}
    if len(raw) < 2:
        return {}
    header = raw[0]
    # BTHome v2 unencrypted: bits 5-7 == 2 (0x40), bit 0 (encryption) == 0
    if (header & 0xE0) != 0x40 or (header & 0x01) != 0:
        return {}

    readings: dict[str, Any] = {}
    idx = 1
    while idx < len(raw):
        obj_id = raw[idx]
        idx += 1
        if obj_id == 0x00 and idx + 1 <= len(raw):  # packet id
            idx += 1
        elif obj_id == 0x01 and idx + 1 <= len(raw):  # battery (%)
            readings["battery_pct"] = raw[idx]
            idx += 1
        elif obj_id == 0x02 and idx + 2 <= len(raw):  # temperature (0.01 C, int16 LE)
            val = struct.unpack_from("<h", raw, idx)[0]
            readings["temperature_c"] = round(val * 0.01, 2)
            idx += 2
        elif obj_id == 0x03 and idx + 2 <= len(raw):  # humidity (0.01 %, uint16 LE)
            val = struct.unpack_from("<H", raw, idx)[0]
            readings["humidity_pct"] = round(val * 0.01, 1)
            idx += 2
        elif obj_id == 0x04 and idx + 3 <= len(raw):  # pressure (0.01 hPa, uint24 LE)
            val = raw[idx] | (raw[idx + 1] << 8) | (raw[idx + 2] << 16)
            readings["pressure_hpa"] = round(val * 0.01, 1)
            idx += 3
        elif obj_id == 0x2E and idx + 1 <= len(raw):  # humidity (1 %, uint8)
            readings["humidity_pct"] = raw[idx]
            idx += 1
        elif obj_id == 0x45 and idx + 2 <= len(raw):  # temperature (0.1 C, int16 LE)
            val = struct.unpack_from("<h", raw, idx)[0]
            readings["temperature_c"] = round(val * 0.1, 1)
            idx += 2
        else:
            break
    return readings


def _decode_ruuvi_v5(mfg_hex: str) -> dict[str, Any]:
    try:
        raw = bytes.fromhex(mfg_hex)
    except ValueError:
        return {}
    if len(raw) < 15 or raw[0] != 0x05:
        return {}
    temp_raw, hum_raw, press_raw = struct.unpack_from(">hHH", raw, 1)
    power_info = struct.unpack_from(">H", raw, 13)[0]
    readings: dict[str, Any] = {}
    if temp_raw != -32768:
        readings["temperature_c"] = round(temp_raw * 0.005, 2)
    if hum_raw != 65535:
        readings["humidity_pct"] = round(hum_raw * 0.0025, 1)
    if press_raw != 65535:
        readings["pressure_hpa"] = round((press_raw + 50000) / 100.0, 1)
    batt_mv = (power_info >> 5) + 1600
    if 1600 <= batt_mv <= 3646:
        readings["battery_mv"] = batt_mv
        readings["battery_pct"] = max(0, min(100, round((batt_mv - 2000) / 10.0)))
    return readings


def _decode_atc1441(sd_hex: str) -> dict[str, Any]:
    try:
        raw = bytes.fromhex(sd_hex)
    except ValueError:
        return {}
    if len(raw) == 13:
        temp_raw = struct.unpack_from(">h", raw, 6)[0]
        return {
            "temperature_c": round(temp_raw / 10.0, 1),
            "humidity_pct": raw[8],
            "battery_pct": raw[9],
        }
    if len(raw) == 15:
        temp_raw, hum_raw = struct.unpack_from("<hH", raw, 6)
        return {
            "temperature_c": round(temp_raw / 100.0, 2),
            "humidity_pct": round(hum_raw / 100.0, 1),
            "battery_pct": raw[12],
        }
    return {}


def decode_passive_readings(dev: DiscoveredDevice) -> dict[str, Any]:
    """Decode live temperature, humidity, pressure, and battery from BLE advertisements."""
    if _SWITCHBOT_SD_UUID in dev.service_data:
        readings = _decode_switchbot(dev.service_data[_SWITCHBOT_SD_UUID])
        if readings:
            return readings
    if _BTHOME_SD_UUID in dev.service_data:
        readings = _decode_bthome_v2(dev.service_data[_BTHOME_SD_UUID])
        if readings:
            return readings
    if _ATC_SD_UUID in dev.service_data:
        readings = _decode_atc1441(dev.service_data[_ATC_SD_UUID])
        if readings:
            return readings
    if _RUUVI_MFG_ID in dev.manufacturer_data:
        readings = _decode_ruuvi_v5(dev.manufacturer_data[_RUUVI_MFG_ID])
        if readings:
            return readings
    return {}
