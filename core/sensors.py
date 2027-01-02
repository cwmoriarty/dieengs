from __future__ import annotations

import struct
from typing import Any

from core.ble_types import DiscoveredDevice, normalize_uuid

_SWITCHBOT_SD_UUID = normalize_uuid("fd3d")
_BTHOME_SD_UUID = normalize_uuid("fcd2")
_ATC_SD_UUID = normalize_uuid("181a")
_QINGPING_SD_UUID = normalize_uuid("fdcd")
_MIBEACON_SD_UUID = normalize_uuid("fe95")
_SIG_BATTERY_SD_UUID = normalize_uuid("180f")

_RUUVI_MFG_ID = 0x0499       # 1177
_GOVEE_5075_MFG_ID = 0xEC88  # 60552 (H5075, H5072, H5074, H5100, H5101, H5102)
_GOVEE_5179_MFG_ID = 0x8801  # 34817 (H5179)

_BTHOME_BUTTON_EVENTS = {
    0x01: "press",
    0x02: "double_press",
    0x03: "triple_press",
    0x04: "long_press",
    0x05: "long_double_press",
    0x06: "long_triple_press",
    0x80: "hold_press",
}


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
    # SwitchBot Contact Sensor (0x64='d')
    elif model == 0x64 and len(raw) >= 4:
        readings["motion"] = bool(raw[1] & 0x40)
        open_state = (raw[3] >> 1) & 0x03
        readings["door_open"] = open_state in {1, 2}
        readings["light_detected"] = bool(raw[3] & 0x01)
    # SwitchBot Motion Sensor (0x73='s')
    elif model == 0x73 and len(raw) >= 6:
        readings["motion"] = bool(raw[1] & 0x40)
        light_bits = raw[5] & 0x03
        if light_bits in {1, 2}:
            readings["light_detected"] = light_bits == 2
    return readings


_BTHOME_SKIP_LEN: dict[int, int] = {
    0x00: 1,  # packet id
    0x06: 2,  # mass kg
    0x07: 2,  # mass lb
    0x08: 2,  # dewpoint
    0x09: 1,  # count uint8
    0x0A: 3,  # energy
    0x0B: 3,  # power
    0x0D: 2,  # pm2.5
    0x0E: 2,  # pm10
    0x0F: 1,  # generic boolean
    0x10: 1,  # binary power
    0x11: 1,  # binary opening
    0x13: 2,  # tvoc
    0x14: 2,  # moisture uint16
    0x15: 1,  # binary battery
    0x16: 1,  # binary battery charging
    0x17: 1,  # binary carbon monoxide
    0x18: 1,  # binary cold
    0x19: 1,  # binary connectivity
    0x1B: 1,  # binary garage door
    0x1C: 1,  # binary gas
    0x1D: 1,  # binary heat
    0x1F: 1,  # binary lock
    0x20: 1,  # binary moisture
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
    0x3C: 2,  # dimmer event
    0x3D: 2,  # count uint16
    0x3E: 4,  # count uint32
    0x40: 2,  # distance mm
    0x41: 2,  # distance m
    0x42: 3,  # duration
    0x43: 2,  # current
    0x44: 2,  # speed
    0x46: 1,  # uv index
    0x47: 2,  # volume 0.1L
    0x48: 2,  # volume mL
    0x49: 2,  # volume flow rate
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


def _decode_bthome_v2(sd_hex: str, *, dev_name: str | None = None) -> dict[str, Any]:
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
        elif obj_id == 0x05 and idx + 3 <= len(raw):  # illuminance (0.01 lux, uint24 LE)
            val = raw[idx] | (raw[idx + 1] << 8) | (raw[idx + 2] << 16)
            readings["illuminance_lux"] = round(val * 0.01, 1)
            idx += 3
        elif obj_id == 0x0C and idx + 2 <= len(raw):  # voltage (0.001 V, uint16 LE)
            readings["voltage_v"] = round(struct.unpack_from("<H", raw, idx)[0] * 0.001, 3)
            idx += 2
        elif obj_id == 0x12 and idx + 2 <= len(raw):  # CO2 (ppm, uint16 LE)
            readings["co2_ppm"] = struct.unpack_from("<H", raw, idx)[0]
            idx += 2
        elif obj_id == 0x1A and idx + 1 <= len(raw):  # binary door
            readings["door_open"] = bool(raw[idx])
            idx += 1
        elif obj_id == 0x1E and idx + 1 <= len(raw):  # binary light
            readings["light_detected"] = bool(raw[idx])
            idx += 1
        elif obj_id == 0x21 and idx + 1 <= len(raw):  # binary motion
            readings["motion"] = bool(raw[idx])
            idx += 1
        elif obj_id == 0x2D and idx + 1 <= len(raw):  # binary window
            readings["window_open"] = bool(raw[idx])
            idx += 1
        elif obj_id == 0x2E and idx + 1 <= len(raw):  # humidity (1 %, uint8)
            if 0 <= raw[idx] <= 100:
                readings["humidity_pct"] = raw[idx]
            idx += 1
        elif obj_id == 0x2F and idx + 1 <= len(raw):  # moisture (1 %, uint8)
            if 0 <= raw[idx] <= 100:
                readings["moisture_pct"] = raw[idx]
            idx += 1
        elif obj_id == 0x3A and idx + 1 <= len(raw):  # button event (Shelly BLU Button)
            ev = _BTHOME_BUTTON_EVENTS.get(raw[idx])
            if ev:
                readings["button_event"] = ev
            idx += 1
        elif obj_id == 0x3F and idx + 2 <= len(raw):  # rotation (0.1 deg, int16 LE)
            readings["rotation_deg"] = round(struct.unpack_from("<h", raw, idx)[0] * 0.1, 1)
            idx += 2
        elif obj_id == 0x45 and idx + 2 <= len(raw):  # temperature (0.1 C, int16 LE)
            val = struct.unpack_from("<h", raw, idx)[0]
            readings["temperature_c"] = round(val * 0.1, 1)
            idx += 2
        elif obj_id == 0x4A and idx + 2 <= len(raw):  # voltage (0.1 V, uint16 LE)
            readings["voltage_v"] = round(struct.unpack_from("<H", raw, idx)[0] * 0.1, 1)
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


def _decode_govee_mfg(mfg_id: int, mfg_hex: str) -> tuple[dict[str, Any], str | None]:
    try:
        raw = bytes.fromhex(mfg_hex)
    except ValueError:
        return {}, None
    # Govee H5075 / H5072 / H5100 / H5101 / H5102 (mfg 0xEC88, 6 bytes)
    if mfg_id == _GOVEE_5075_MFG_ID and len(raw) == 6:
        encoded = int.from_bytes(raw[1:4], "big")
        negative = bool(encoded & 0x800000)
        encoded &= 0x7FFFFF
        temp_c = round((encoded // 1000) / 10.0 * (-1 if negative else 1), 1)
        hum = round((encoded % 1000) / 10.0, 1)
        batt = raw[4]
        if -40.0 <= temp_c <= 85.0 and 0.0 <= hum <= 100.0:
            out: dict[str, Any] = {
                "temperature_c": temp_c,
                "humidity_pct": hum,
            }
            if 0 <= batt <= 100:
                out["battery_pct"] = batt
            return out, "govee_h5075"
    # Govee H5074 (mfg 0xEC88, 7 bytes)
    if mfg_id == _GOVEE_5075_MFG_ID and len(raw) == 7:
        temp_raw, hum_raw = struct.unpack_from("<hH", raw, 1)
        temp_c = round(temp_raw / 100.0, 2)
        hum = round(hum_raw / 100.0, 1)
        batt = raw[5]
        if -40.0 <= temp_c <= 85.0 and 0.0 <= hum <= 100.0:
            out = {
                "temperature_c": temp_c,
                "humidity_pct": hum,
            }
            if 0 <= batt <= 100:
                out["battery_pct"] = batt
            return out, "govee_h5074"
    # Govee H5179 (mfg 0x8801, 9 bytes)
    if mfg_id == _GOVEE_5179_MFG_ID and len(raw) == 9:
        temp_raw, hum_raw = struct.unpack_from("<hH", raw, 4)
        temp_c = round(temp_raw / 100.0, 2)
        hum = round(hum_raw / 100.0, 1)
        batt = raw[8]
        if -40.0 <= temp_c <= 85.0 and 0.0 <= hum <= 100.0:
            out = {
                "temperature_c": temp_c,
                "humidity_pct": hum,
            }
            if 0 <= batt <= 100:
                out["battery_pct"] = batt
            return out, "govee_h5179"
    return {}, None


def _decode_inkbird(dev: DiscoveredDevice) -> dict[str, Any]:
    name_low = (dev.name or "").strip().lower()
    if name_low not in {"sps", "tps"} and not name_low.startswith("ibs-"):
        return {}
    for mfg_id, mfg_hex in dev.manufacturer_data.items():
        try:
            raw = bytes.fromhex(mfg_hex)
        except ValueError:
            continue
        if len(raw) != 7:
            continue
        full = struct.pack("<H", mfg_id) + raw
        temp_raw, hum_raw = struct.unpack_from("<hH", full, 0)
        temp_c = round(temp_raw / 100.0, 2)
        batt = full[7]
        if not (-40.0 <= temp_c <= 120.0) or not (0 <= batt <= 100):
            continue
        out: dict[str, Any] = {
            "temperature_c": temp_c,
            "battery_pct": batt,
        }
        hum = round(hum_raw / 100.0, 1)
        if 0.0 <= hum <= 100.0 and name_low != "tps":
            out["humidity_pct"] = hum
        return out
    return {}


def _decode_thermopro(dev: DiscoveredDevice) -> dict[str, Any]:
    name_up = (dev.name or "").strip().upper()
    if not name_up.startswith(("TP357", "TP358", "TP359")):
        return {}
    for mfg_id, mfg_hex in dev.manufacturer_data.items():
        try:
            raw = bytes.fromhex(mfg_hex)
        except ValueError:
            continue
        full = struct.pack("<H", mfg_id) + raw
        if len(full) < 5:
            continue
        temp_raw = struct.unpack_from("<h", full, 1)[0]
        temp_c = round(temp_raw / 10.0, 1)
        hum = full[3]
        if -40.0 <= temp_c <= 85.0 and 0 <= hum <= 100:
            return {
                "temperature_c": temp_c,
                "humidity_pct": hum,
            }
    return {}


def _decode_qingping(sd_hex: str) -> dict[str, Any]:
    try:
        raw = bytes.fromhex(sd_hex)
    except ValueError:
        return {}
    if len(raw) < 10:
        return {}
    readings: dict[str, Any] = {}
    idx = 8
    while idx + 2 <= len(raw):
        data_type = raw[idx]
        data_len = raw[idx + 1]
        idx += 2
        if idx + data_len > len(raw):
            break
        if data_type == 0x01 and data_len == 4:
            temp_raw, hum_raw = struct.unpack_from("<hH", raw, idx)
            readings["temperature_c"] = round(temp_raw / 10.0, 1)
            hum = round(hum_raw / 10.0, 1)
            if 0.0 <= hum <= 100.0:
                readings["humidity_pct"] = hum
        elif data_type == 0x02 and data_len == 1 and 0 <= raw[idx] <= 100:
            readings["battery_pct"] = raw[idx]
        elif data_type == 0x04 and data_len == 1:
            readings["door_open"] = bool(raw[idx])
        elif data_type == 0x07 and data_len == 2:
            readings["pressure_hpa"] = round(struct.unpack_from("<H", raw, idx)[0] / 10.0, 1)
        elif data_type == 0x08 and data_len == 1:
            readings["motion"] = bool(raw[idx])
        elif data_type == 0x09 and data_len == 4:
            readings["illuminance_lux"] = struct.unpack_from("<I", raw, idx)[0] & 0xFFFFFF
        idx += data_len
    return readings


def _decode_mibeacon(sd_hex: str) -> dict[str, Any]:
    try:
        raw = bytes.fromhex(sd_hex)
    except ValueError:
        return {}
    if len(raw) < 8:
        return {}
    fc = struct.unpack_from("<H", raw, 0)[0]
    encrypted = bool(fc & 0x0008)
    has_mac = bool(fc & 0x0010)
    has_cap = bool(fc & 0x0020)
    has_obj = bool(fc & 0x0040)
    if encrypted or not has_obj:
        return {}
    idx = 5
    if has_mac:
        idx += 6
    if has_cap:
        if idx >= len(raw):
            return {}
        cap_byte = raw[idx]
        idx += 1
        if cap_byte & 0x20:
            idx += 2
    readings: dict[str, Any] = {}
    while idx + 3 <= len(raw):
        obj_type = struct.unpack_from("<H", raw, idx)[0]
        obj_len = raw[idx + 2]
        idx += 3
        if idx + obj_len > len(raw):
            break
        if obj_type == 0x1004 and obj_len == 2:
            readings["temperature_c"] = round(struct.unpack_from("<h", raw, idx)[0] / 10.0, 1)
        elif obj_type == 0x1006 and obj_len == 2:
            hum = round(struct.unpack_from("<H", raw, idx)[0] / 10.0, 1)
            if 0.0 <= hum <= 100.0:
                readings["humidity_pct"] = hum
        elif obj_type == 0x1007 and obj_len == 3:
            readings["illuminance_lux"] = raw[idx] | (raw[idx + 1] << 8) | (raw[idx + 2] << 16)
        elif obj_type == 0x1008 and obj_len == 1 and 0 <= raw[idx] <= 100:
            readings["moisture_pct"] = raw[idx]
        elif obj_type == 0x1009 and obj_len == 2:
            readings["conductivity_us_cm"] = struct.unpack_from("<H", raw, idx)[0]
        elif obj_type == 0x100A and obj_len == 1 and 0 <= raw[idx] <= 100:
            readings["battery_pct"] = raw[idx]
        elif obj_type == 0x100D and obj_len == 4:
            t_raw, h_raw = struct.unpack_from("<hH", raw, idx)
            readings["temperature_c"] = round(t_raw / 10.0, 1)
            hum = round(h_raw / 10.0, 1)
            if 0.0 <= hum <= 100.0:
                readings["humidity_pct"] = hum
        idx += obj_len
    return readings


def _decode_ruuvi(mfg_hex: str) -> tuple[dict[str, Any], str | None]:
    try:
        raw = bytes.fromhex(mfg_hex)
    except ValueError:
        return {}, None
    if len(raw) >= 15 and raw[0] == 0x05:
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
        return readings, ("ruuvi_v5" if readings else None)
    if len(raw) >= 14 and raw[0] == 0x03:
        hum = round(raw[1] * 0.5, 1)
        sign = -1 if (raw[2] & 0x80) else 1
        temp_c = round(((raw[2] & 0x7F) + raw[3] / 100.0) * sign, 2)
        press_hpa = round((struct.unpack_from(">H", raw, 4)[0] + 50000) / 100.0, 1)
        batt_mv = struct.unpack_from(">H", raw, 12)[0]
        readings = {
            "temperature_c": temp_c,
            "pressure_hpa": press_hpa,
        }
        if 0.0 <= hum <= 100.0:
            readings["humidity_pct"] = hum
        if 1600 <= batt_mv <= 3646:
            readings["battery_mv"] = batt_mv
            readings["battery_pct"] = max(0, min(100, round((batt_mv - 2000) / 10.0)))
        return readings, "ruuvi_v3"
    return {}, None


def _decode_atc1441(sd_hex: str) -> tuple[dict[str, Any], str | None]:
    try:
        raw = bytes.fromhex(sd_hex)
    except ValueError:
        return {}, None
    if len(raw) == 13:
        temp_raw = struct.unpack_from(">h", raw, 6)[0]
        temp_c = round(temp_raw / 10.0, 1)
        if not (-50.0 <= temp_c <= 100.0):
            return {}, None
        out: dict[str, Any] = {"temperature_c": temp_c}
        if 0 <= raw[8] <= 100:
            out["humidity_pct"] = raw[8]
        if 0 <= raw[9] <= 100:
            out["battery_pct"] = raw[9]
        return out, "atc1441"
    if len(raw) == 15:
        temp_raw, hum_raw = struct.unpack_from("<hH", raw, 6)
        temp_c = round(temp_raw / 100.0, 2)
        if not (-50.0 <= temp_c <= 100.0):
            return {}, None
        out = {"temperature_c": temp_c}
        hum = round(hum_raw / 100.0, 1)
        if 0 <= hum <= 100:
            out["humidity_pct"] = hum
        if 0 <= raw[12] <= 100:
            out["battery_pct"] = raw[12]
        return out, "pvvx"
    return {}, None


def decode_passive_readings_with_protocol(dev: DiscoveredDevice) -> tuple[dict[str, Any], str | None]:
    """Decode live telemetry and return (readings_dict, protocol_name_or_none)."""
    if _SWITCHBOT_SD_UUID in dev.service_data:
        readings = _decode_switchbot(dev.service_data[_SWITCHBOT_SD_UUID])
        if readings:
            return readings, "switchbot"
    if _BTHOME_SD_UUID in dev.service_data:
        readings = _decode_bthome_v2(dev.service_data[_BTHOME_SD_UUID], dev_name=dev.name)
        if readings:
            upper_name = (dev.name or "").upper()
            proto = (
                "shelly_blu"
                if upper_name.startswith(("SBBT", "SBDW", "SBMO", "SBHT", "SBTR", "SHELLYBLU"))
                else "bthome_v2"
            )
            return readings, proto
    if _QINGPING_SD_UUID in dev.service_data:
        readings = _decode_qingping(dev.service_data[_QINGPING_SD_UUID])
        if readings:
            return readings, "qingping"
    if _MIBEACON_SD_UUID in dev.service_data:
        readings = _decode_mibeacon(dev.service_data[_MIBEACON_SD_UUID])
        if readings:
            return readings, "mibeacon"
    if _ATC_SD_UUID in dev.service_data:
        readings, proto = _decode_atc1441(dev.service_data[_ATC_SD_UUID])
        if readings:
            return readings, proto
    if _RUUVI_MFG_ID in dev.manufacturer_data:
        readings, proto = _decode_ruuvi(dev.manufacturer_data[_RUUVI_MFG_ID])
        if readings:
            return readings, proto
    for govee_id in (_GOVEE_5075_MFG_ID, _GOVEE_5179_MFG_ID):
        if govee_id in dev.manufacturer_data:
            readings, proto = _decode_govee_mfg(govee_id, dev.manufacturer_data[govee_id])
            if readings:
                return readings, proto
    readings = _decode_inkbird(dev)
    if readings:
        return readings, "inkbird"
    readings = _decode_thermopro(dev)
    if readings:
        return readings, "thermopro"
    if _SIG_BATTERY_SD_UUID in dev.service_data:
        try:
            raw = bytes.fromhex(dev.service_data[_SIG_BATTERY_SD_UUID])
            if len(raw) == 1 and 0 <= raw[0] <= 100:
                return {"battery_pct": raw[0]}, "bluetooth_sig"
        except ValueError:
            pass
    return {}, None


def decode_passive_readings(dev: DiscoveredDevice) -> dict[str, Any]:
    """Decode live telemetry from 10 passive BLE sensor protocols (zero GATT connection)."""
    readings, _ = decode_passive_readings_with_protocol(dev)
    return readings
