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


_BTHOME_SKIP_LEN: dict[int, int] = {
    0x00: 1,  # packet id
    0x05: 3,  # illuminance
    0x06: 2,  # mass kg
    0x07: 2,  # mass lb
    0x08: 2,  # dewpoint
    0x09: 1,  # count uint8
    0x0A: 3,  # energy
    0x0B: 3,  # power
    0x0C: 2,  # voltage
    0x0D: 2,  # pm2.5
    0x0E: 2,  # pm10
    0x0F: 1,  # generic boolean
    0x10: 1,  # binary power
    0x11: 1,  # binary opening
    0x12: 2,  # co2
    0x13: 2,  # tvoc
    0x14: 2,  # moisture uint16
    0x15: 1,  # binary battery
    0x16: 1,  # binary battery charging
    0x17: 1,  # binary carbon monoxide
    0x18: 1,  # binary cold
    0x19: 1,  # binary connectivity
    0x1A: 1,  # binary door
    0x1B: 1,  # binary garage door
    0x1C: 1,  # binary gas
    0x1D: 1,  # binary heat
    0x1E: 1,  # binary light
    0x1F: 1,  # binary lock
    0x20: 1,  # binary moisture
    0x21: 1,  # binary motion
    0x22: 1,  # binary moving
    0x23: 1,  # binary occupancy
    0x24: 1,  # binary plug
    0x25: 1,  # binary presence
    0x26: 1,  # binary problem
    0x27: 1,  # binary running
    0x28: 1,  # binary safety
    0x29: 1,  # binary smoke
    0x2A: 1,  # binary sound
    0x2B: 1,  # binary tamper
    0x2C: 1,  # binary vibration
    0x2D: 1,  # binary window
    0x2F: 1,  # moisture uint8
    0x3A: 1,  # button event
    0x3C: 2,  # dimmer event
    0x3D: 2,  # count uint16
    0x3E: 4,  # count uint32
    0x3F: 2,  # rotation
    0x40: 2,  # distance mm
    0x41: 2,  # distance m
    0x42: 3,  # duration
    0x43: 2,  # current
    0x44: 2,  # speed
    0x46: 1,  # uv index
    0x47: 2,  # volume 0.1L
    0x48: 2,  # volume mL
    0x49: 2,  # volume flow rate
    0x4A: 2,  # voltage 0.1V
    0x4B: 3,  # gas 0.001 m3
    0x4C: 4,  # gas uint32
    0x4D: 4,  # energy uint32
    0x4E: 4,  # volume uint32
    0x4F: 4,  # water uint32
    0x50: 4,  # timestamp
    0x51: 2,  # acceleration
    0x52: 2,  # gyroscope
    0x55: 4,  # volume storage
    0x56: 2,  # conductivity
    0x59: 1,  # count sint8
    0x5A: 2,  # count sint16
    0x5B: 4,  # count sint32
    0x5C: 4,  # power sint32
    0x5D: 2,  # current sint16
    0x5E: 2,  # direction uint16
    0x5F: 2,  # precipitation uint16
    0x60: 1,  # channel uint8
    0xF0: 2,  # device type id uint16
    0xF1: 4,  # firmware version uint32
    0xF2: 3,  # firmware version uint24
}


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
        if obj_id == 0x01 and idx + 1 <= len(raw):  # battery (%)
            if 0 <= raw[idx] <= 100:
                readings["battery_pct"] = raw[idx]
            idx += 1
        elif obj_id == 0x02 and idx + 2 <= len(raw):  # temperature (0.01 C, int16 LE)
            val = struct.unpack_from("<h", raw, idx)[0]
            readings["temperature_c"] = round(val * 0.01, 2)
            idx += 2
        elif obj_id == 0x03 and idx + 2 <= len(raw):  # humidity (0.01 %, uint16 LE)
            val = struct.unpack_from("<H", raw, idx)[0]
            hum = round(val * 0.01, 1)
            if 0 <= hum <= 100:
                readings["humidity_pct"] = hum
            idx += 2
        elif obj_id == 0x04 and idx + 3 <= len(raw):  # pressure (0.01 hPa, uint24 LE)
            val = raw[idx] | (raw[idx + 1] << 8) | (raw[idx + 2] << 16)
            readings["pressure_hpa"] = round(val * 0.01, 1)
            idx += 3
        elif obj_id == 0x2E and idx + 1 <= len(raw):  # humidity (1 %, uint8)
            if 0 <= raw[idx] <= 100:
                readings["humidity_pct"] = raw[idx]
            idx += 1
        elif obj_id == 0x45 and idx + 2 <= len(raw):  # temperature (0.1 C, int16 LE)
            val = struct.unpack_from("<h", raw, idx)[0]
            readings["temperature_c"] = round(val * 0.1, 1)
            idx += 2
        elif obj_id == 0x57 and idx + 1 <= len(raw):  # temperature (1 C, sint8)
            val = struct.unpack_from("<b", raw, idx)[0]
            readings["temperature_c"] = float(val)
            idx += 1
        elif obj_id == 0x58 and idx + 1 <= len(raw):  # temperature (0.35 C, sint8)
            val = struct.unpack_from("<b", raw, idx)[0]
            readings["temperature_c"] = round(val * 0.35, 2)
            idx += 1
        elif obj_id in {0x53, 0x54} and idx + 1 <= len(raw):  # length-prefixed text / raw
            var_len = raw[idx]
            idx += 1
            if idx + var_len <= len(raw):
                idx += var_len
            else:
                break
        elif obj_id in _BTHOME_SKIP_LEN and idx + _BTHOME_SKIP_LEN[obj_id] <= len(raw):
            idx += _BTHOME_SKIP_LEN[obj_id]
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
        temp_c = round(temp_raw / 10.0, 1)
        if not (-50.0 <= temp_c <= 100.0):
            return {}
        out: dict[str, Any] = {"temperature_c": temp_c}
        if 0 <= raw[8] <= 100:
            out["humidity_pct"] = raw[8]
        if 0 <= raw[9] <= 100:
            out["battery_pct"] = raw[9]
        return out
    if len(raw) == 15:
        temp_raw, hum_raw = struct.unpack_from("<hH", raw, 6)
        temp_c = round(temp_raw / 100.0, 2)
        if not (-50.0 <= temp_c <= 100.0):
            return {}
        out = {"temperature_c": temp_c}
        hum = round(hum_raw / 100.0, 1)
        if 0 <= hum <= 100:
            out["humidity_pct"] = hum
        if 0 <= raw[12] <= 100:
            out["battery_pct"] = raw[12]
        return out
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
