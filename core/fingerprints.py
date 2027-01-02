from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from core.ble_manager import DiscoveredDevice, normalize_uuid
from drivers.base import DriverMatchSpec
from drivers.loader import DriverRegistry


@dataclass(frozen=True)
class EcosystemSignature:
    """Known BLE smart-home or consumer service signature."""

    brand: str
    product: str
    category: str  # actuator | lighting | climate | appliance | power | lock | sensor | personal
    support: str   # ready | customizable | encrypted | passive | personal
    note: str = ""
    driver_id: str | None = None
    name_prefixes: tuple[str, ...] = ()
    name_contains: tuple[str, ...] = ()
    service_uuids: tuple[str, ...] = ()
    manufacturer_ids: tuple[int, ...] = ()
    service_data_prefixes: dict[str, tuple[str, ...]] = field(default_factory=dict)


def _u(short_or_full: str) -> str:
    return normalize_uuid(short_or_full)


# Curated catalog of 54 popular BLE smart-home services, hub-replaceable actuators,
# lighting controllers, appliances, sensors, locks, and background personal devices.
TOP_BLE_SIGNATURES: tuple[EcosystemSignature, ...] = (
    # --- SwitchBot family (Company ID 2409 / Service Data fd3d) ---
    EcosystemSignature(
        brand="SwitchBot",
        product="SwitchBot Bot",
        category="actuator",
        support="ready",
        driver_id="switchbot_bot",
        note="Ready for one-tap Press, On, and Off control.",
        name_prefixes=("WoHand", "SwitchBot-Bot"),
        service_data_prefixes={_u("fd3d"): ("48", "c8")},
    ),
    EcosystemSignature(
        brand="SwitchBot",
        product="SwitchBot Curtain",
        category="actuator",
        support="ready",
        driver_id="switchbot_curtain",
        note="Ready for Open, Close, Pause, and Position control.",
        name_prefixes=("WoCurtain",),
        service_data_prefixes={_u("fd3d"): ("63", "e3", "7b", "fb")},
    ),
    EcosystemSignature(
        brand="SwitchBot",
        product="SwitchBot Blind Tilt",
        category="actuator",
        support="ready",
        driver_id="switchbot_blind_tilt",
        note="Ready for Open, Close, Close Up, Stop, and Tilt Position (0-100).",
        name_prefixes=("WoBlindTilt",),
        service_data_prefixes={_u("fd3d"): ("78", "f8")},
    ),
    EcosystemSignature(
        brand="SwitchBot",
        product="SwitchBot Roller Shade",
        category="actuator",
        support="customizable",
        note="Motorized shade on SwitchBot GATT service; inspect writable characteristics.",
        name_prefixes=("WoRollerShade",),
    ),
    EcosystemSignature(
        brand="SwitchBot",
        product="SwitchBot Plug Mini",
        category="actuator",
        support="ready",
        driver_id="switchbot_plug_mini",
        note="Ready for instant On and Off control over BLE.",
        name_prefixes=("WoPlug",),
        service_data_prefixes={_u("fd3d"): ("67", "6a", "70", "e7", "ea", "f0")},
    ),
    EcosystemSignature(
        brand="SwitchBot",
        product="SwitchBot Color Bulb",
        category="lighting",
        support="ready",
        driver_id="switchbot_color_bulb",
        note="Ready for On, Off, Brightness, and RGB Color over BLE.",
        name_prefixes=("WoBulb",),
        service_data_prefixes={_u("fd3d"): ("75", "f5")},
    ),
    EcosystemSignature(
        brand="SwitchBot",
        product="SwitchBot LED Strip Light",
        category="lighting",
        support="ready",
        driver_id="switchbot_strip_light",
        note="Ready for On, Off, Brightness, and RGB Color over BLE.",
        name_prefixes=("WoStrip",),
        service_data_prefixes={_u("fd3d"): ("72", "f2")},
    ),
    EcosystemSignature(
        brand="SwitchBot",
        product="SwitchBot Ceiling Light",
        category="lighting",
        support="ready",
        driver_id="switchbot_ceiling_light",
        note="Ready for On, Off, Brightness, and Color Temperature over BLE.",
        name_prefixes=("WoCeiling",),
        service_data_prefixes={_u("fd3d"): ("71", "f1", "6e", "ee")},
    ),
    EcosystemSignature(
        brand="SwitchBot",
        product="SwitchBot Humidifier",
        category="climate",
        support="ready",
        driver_id="switchbot_humidifier",
        note="Ready for On, Off, Auto, and Mist Level control over BLE.",
        name_prefixes=("WoHumi",),
        service_data_prefixes={_u("fd3d"): ("65", "e5")},
    ),
    EcosystemSignature(
        brand="SwitchBot",
        product="SwitchBot Meter / Thermometer",
        category="sensor",
        support="passive",
        note="Broadcast temperature and humidity sensor (read-only advertisements).",
        name_prefixes=("WoSensorTH", "WoIOSensor"),
        service_data_prefixes={_u("fd3d"): ("54", "69", "77", "d4", "e9", "f7")},
    ),
    EcosystemSignature(
        brand="SwitchBot",
        product="SwitchBot Lock",
        category="lock",
        support="encrypted",
        note="Uses AES-128 challenge-response encryption; requires a Tier 3 key handshake plugin.",
        name_prefixes=("WoLock", "WoKeypad"),
        service_data_prefixes={_u("fd3d"): ("6f", "ef")},
    ),
    EcosystemSignature(
        brand="SwitchBot",
        product="SwitchBot Accessory",
        category="actuator",
        support="customizable",
        note="SwitchBot BLE device detected; inspect GATT services to match or create a profile.",
        manufacturer_ids=(2409,),
        service_uuids=("cba20d00-224d-11e6-9fb8-0002a5d5c51b",),
    ),
    # --- Window shades, blinds, desks, and beds ---
    EcosystemSignature(
        brand="SOMA",
        product="SOMA Smart Shades / Tilt",
        category="actuator",
        support="ready",
        driver_id="soma_shades",
        note="Replaces SOMA Connect for Open, Close, Stop, and Position.",
        name_prefixes=("SOMA", "RISE"),
        service_uuids=("00001861-b87f-490c-92cb-11ba5ea5167c",),
    ),
    EcosystemSignature(
        brand="Zemismart / A-OK",
        product="AM43 Blind Drive",
        category="actuator",
        support="ready",
        driver_id="am43_blinds",
        note="Ready for Open, Close, Stop, and Position with automatic XOR checksum.",
        name_prefixes=("AM43", "Blind Engine", "BF-30"),
        service_uuids=(_u("fe50"), _u("fe51")),
    ),
    EcosystemSignature(
        brand="Brunt",
        product="Brunt Blind Engine",
        category="actuator",
        support="customizable",
        note="Motorized blind controller; inspect GATT services to map open and close.",
        name_prefixes=("Brunt",),
    ),
    EcosystemSignature(
        brand="LINAK / IKEA",
        product="IDÅSEN / LINAK Standing Desk",
        category="actuator",
        support="ready",
        driver_id="linak_idasen_desk",
        note="Ready for Up, Down, and Stop desk height control.",
        name_prefixes=("Desk ", "Idasen", "IDÅSEN"),
        service_uuids=("99fa0001-338a-1024-8a49-009c0215f78a",),
    ),
    EcosystemSignature(
        brand="Jiecang / Logicdata",
        product="Standing Desk BLE Dongle",
        category="actuator",
        support="customizable",
        note="Motorized standing desk adapter (Uplift / Jarvis); inspect writable characteristics.",
        name_prefixes=("BLE-Logicdata", "Jiecang", "Desky"),
        service_uuids=(_u("fe60"), _u("ff12")),
    ),
    EcosystemSignature(
        brand="Richmat / Okimat",
        product="Adjustable Bed Base",
        category="actuator",
        support="customizable",
        note="Motorized bed frame with unencrypted preset GATT commands; inspect to capture presets.",
        name_prefixes=("Richmat", "QRRM", "Okimat", "Ergomotion", "Reverie"),
    ),
    # --- LED strips, bulbs, and lighting bridges ---
    EcosystemSignature(
        brand="Generic LED",
        product="ELK-BLEDOM / LotusLamp Strip",
        category="lighting",
        support="ready",
        driver_id="elk_bledom_led",
        note="Ready for On, Off, Brightness, and RGB Color control.",
        name_prefixes=("ELK-BLEDOM", "ELK-BLE", "ELK_", "MELK-", "LEDBLE-", "LotusLamp"),
    ),
    EcosystemSignature(
        brand="Generic LED",
        product="Triones / HappyLighting RGBW",
        category="lighting",
        support="ready",
        driver_id="triones_led",
        note="Ready for On, Off, RGB Color, and Warm White control.",
        name_prefixes=("Triones", "QHM-", "HappyLighting", "LEDBlue-"),
        service_uuids=(_u("ffd5"),),
    ),
    EcosystemSignature(
        brand="Govee",
        product="Govee BLE RGB Light",
        category="lighting",
        support="ready",
        driver_id="govee_led_stub",
        note="Ready for On, Off, Brightness, and RGB Color with 20-byte XOR framing.",
        name_prefixes=("Govee_H6", "ihoment_H6", "GBK_H6", "Minger_"),
        service_uuids=("00010203-0405-0607-0809-0a0b0c0d1910",),
    ),
    EcosystemSignature(
        brand="Zengge / Magic Home",
        product="LEDnet / SurpLife BLE Controller",
        category="lighting",
        support="customizable",
        note="Uses characteristic ff01; open GATT Studio to test toggle and color frames.",
        name_prefixes=("LEDnet", "MagicHue", "SurpLife"),
    ),
    EcosystemSignature(
        brand="Yeelight",
        product="Yeelight BLE Lamp / Strip",
        category="lighting",
        support="customizable",
        note="Yeelight BLE lighting accessory; inspect GATT characteristics or local auth token.",
        name_prefixes=("XMCTD_", "Yeelight"),
        service_uuids=(_u("fe87"),),
    ),
    EcosystemSignature(
        brand="Philips Hue",
        product="Hue Bluetooth Bulb / Strip",
        category="lighting",
        support="customizable",
        note="Hue Bluetooth GATT light (932c32bd-...); pair once in BlueZ then write power/brightness bytes.",
        name_prefixes=("Hue ",),
        service_uuids=(_u("fe0f"),),
        manufacturer_ids=(221,),
    ),
    EcosystemSignature(
        brand="WiZ",
        product="WiZ Connected Light",
        category="lighting",
        support="customizable",
        note="WiZ light BLE provisioning and local control beacon.",
        name_prefixes=("WiZ_",),
        manufacturer_ids=(2660,),
    ),
    EcosystemSignature(
        brand="Nanoleaf",
        product="Nanoleaf BLE Light",
        category="lighting",
        support="encrypted",
        note="Uses HomeKit / Matter over Thread or BLE encrypted pairing.",
        name_prefixes=("Nanoleaf", "NL42", "NL55", "NL67"),
        manufacturer_ids=(1338,),
    ),
    EcosystemSignature(
        brand="LIFX",
        product="LIFX Smart Light",
        category="lighting",
        support="customizable",
        note="LIFX BLE setup beacon (primarily controlled over LAN UDP).",
        name_prefixes=("LIFX",),
    ),
    EcosystemSignature(
        brand="Twinkly",
        product="Twinkly LED String",
        category="lighting",
        support="customizable",
        note="Twinkly BLE provisioning radio; main control runs over Wi-Fi HTTP.",
        name_prefixes=("Twinkly_",),
    ),
    EcosystemSignature(
        brand="Chihiros / Fluval",
        product="Aquarium BLE Light",
        category="lighting",
        support="customizable",
        note="Unencrypted aquarium LED dimmer; inspect GATT services to capture channel bytes.",
        name_prefixes=("Chihiros", "DYMAX", "Fluval"),
    ),
    # --- Relays, Fingerbots, Irrigation, Power, and Kitchen ---
    EcosystemSignature(
        brand="Tuya / Adaprox",
        product="Tuya BLE / Fingerbot",
        category="actuator",
        support="encrypted",
        note="Tuya BLE protocol (fd50); requires local device key in a Tier 3 plugin.",
        name_prefixes=("TY-", "TY_", "Fingerbot"),
        service_uuids=(_u("fd50"),),
    ),
    EcosystemSignature(
        brand="Shelly",
        product="Shelly BLU / Plus Device",
        category="actuator",
        support="customizable",
        note="Shelly BLE device (BTHome sensors or RPC GATT provisioning).",
        name_prefixes=("Shelly", "SBBT-", "SBDW-", "SBMO-"),
        manufacturer_ids=(2985,),
    ),
    EcosystemSignature(
        brand="Sonoff / eWeLink",
        product="Sonoff BLE Device",
        category="actuator",
        support="customizable",
        note="Sonoff BLE switch or BTHome button.",
        name_prefixes=("eWeLink", "MINIR4", "SNZB"),
    ),
    EcosystemSignature(
        brand="TP-Link Tapo",
        product="Tapo / Kasa Smart Device",
        category="actuator",
        support="customizable",
        note="Tapo BLE onboarding or local smart plug radio.",
        name_prefixes=("Tapo_", "Kasa_"),
    ),
    EcosystemSignature(
        brand="Meross",
        product="Meross Smart Device",
        category="actuator",
        support="customizable",
        note="Meross BLE setup radio.",
        name_prefixes=("Meross",),
    ),
    EcosystemSignature(
        brand="Orbit / Melnor",
        product="B-hyve / Melnor BLE Water Timer",
        category="appliance",
        support="customizable",
        note="Outdoor hose valve timer; inspect writable GATT characteristics to trigger watering.",
        name_prefixes=("bhyve", "Melnor", "Orbit"),
    ),
    EcosystemSignature(
        brand="Gardena",
        product="Gardena Bluetooth Irrigation",
        category="appliance",
        support="customizable",
        note="Husqvarna / Gardena Bluetooth valve or soil controller.",
        name_prefixes=("GARDENA",),
        manufacturer_ids=(1062,),
    ),
    EcosystemSignature(
        brand="Diivoo / RainPoint",
        product="BLE Hose Water Valve",
        category="appliance",
        support="customizable",
        note="Bluetooth garden valve timer; inspect GATT services to capture open/close.",
        name_prefixes=("Diivoo", "RainPoint"),
    ),
    EcosystemSignature(
        brand="Anova",
        product="Anova Precision Cooker BLE",
        category="appliance",
        support="customizable",
        note="Uses UART-style ASCII GATT commands on ffe1 (for example 'start', 'stop', 'set temp').",
        name_prefixes=("Anova",),
        service_uuids=(_u("ffe0"),),
    ),
    EcosystemSignature(
        brand="Inkbird",
        product="Inkbird Thermometer / Controller",
        category="appliance",
        support="customizable",
        note="Inkbird BLE probe or thermostat on service fff0.",
        name_prefixes=("ibbq", "Inkbird", "sps", "ITH-"),
    ),
    EcosystemSignature(
        brand="Meater",
        product="MEATER Wireless Probe",
        category="sensor",
        support="passive",
        note="Read-only wireless cooking temperature probe.",
        name_prefixes=("MEATER",),
    ),
    EcosystemSignature(
        brand="ThermoPro",
        product="ThermoPro BLE Hygrometer / Probe",
        category="sensor",
        support="passive",
        note="Broadcast thermometer/hygrometer sensor.",
        name_prefixes=("TP35", "TP39", "ThermoPro"),
    ),
    EcosystemSignature(
        brand="Weber",
        product="Weber iGrill Thermometer",
        category="sensor",
        support="passive",
        note="Bluetooth grill probe thermometer.",
        name_prefixes=("iGrill",),
    ),
    EcosystemSignature(
        brand="EcoFlow",
        product="EcoFlow Power Station",
        category="power",
        support="encrypted",
        note="EcoFlow BLE protobuf stream; AC/DC toggles use authenticated session packets.",
        name_prefixes=("EF-", "EcoFlow"),
    ),
    EcosystemSignature(
        brand="Victron Energy",
        product="Victron SmartSolar / BMV",
        category="power",
        support="passive",
        note="Victron BLE instant-readout telemetry.",
        name_prefixes=("SmartSolar", "BMV-", "VE."),
        manufacturer_ids=(737,),
    ),
    EcosystemSignature(
        brand="Renogy",
        product="Renogy BT-1 / BT-2 Solar Module",
        category="power",
        support="customizable",
        note="Uses Modbus-over-BLE GATT writes on ffd1/fff1.",
        name_prefixes=("BT-TH-", "Renogy"),
    ),
    EcosystemSignature(
        brand="Eight Sleep",
        product="Eight Sleep Pod",
        category="climate",
        support="encrypted",
        note="Uses authenticated cloud/BLE onboarding.",
        name_prefixes=("Eight",),
    ),
    # --- Passive Smart Home Sensors ---
    EcosystemSignature(
        brand="BTHome",
        product="BTHome v2 Broadcast Sensor",
        category="sensor",
        support="passive",
        note="Broadcast environmental/battery telemetry (BTHome v2 fcd2; read-only).",
        name_prefixes=("BTHome", "SBHT-"),
        service_uuids=(_u("fcd2"),),
    ),
    EcosystemSignature(
        brand="Xiaomi Mijia",
        product="Xiaomi / ATC BLE Sensor",
        category="sensor",
        support="passive",
        note="Passive MiBeacon / ATC1441 environmental sensor broadcast (fe95 / 181a).",
        name_prefixes=("LYWSD", "MJ_HT", "ATC_", "PVVX"),
        service_uuids=(_u("fe95"), _u("181a")),
        manufacturer_ids=(911,),
    ),
    EcosystemSignature(
        brand="Qingping",
        product="Qingping Air / Temp Sensor",
        category="sensor",
        support="passive",
        note="Passive BLE environmental sensor.",
        name_prefixes=("Qingping",),
        manufacturer_ids=(1325,),
    ),
    EcosystemSignature(
        brand="Aqara",
        product="Aqara BLE Accessory",
        category="sensor",
        support="encrypted",
        note="Aqara encrypted BLE / HomeKit accessory.",
        name_prefixes=("Aqara",),
        manufacturer_ids=(2996,),
    ),
    EcosystemSignature(
        brand="Ruuvi",
        product="RuuviTag Environmental Sensor",
        category="sensor",
        support="passive",
        note="Broadcasts temperature, humidity, pressure, and motion (read-only).",
        name_prefixes=("Ruuvi",),
        manufacturer_ids=(1177,),
    ),
    EcosystemSignature(
        brand="Mopeka",
        product="Mopeka Tank Level Sensor",
        category="sensor",
        support="passive",
        note="Ultrasonic propane/water tank broadcast sensor.",
        name_prefixes=("Mopeka",),
    ),
    # --- Encrypted Smart Locks ---
    EcosystemSignature(
        brand="August / Yale",
        product="Yale / August Smart Lock",
        category="lock",
        support="encrypted",
        note="Encrypted lock protocol (fe24); requires offline key in a Tier 3 handshake plugin.",
        name_prefixes=("August", "Yale"),
        service_uuids=(_u("fe24"),),
        manufacturer_ids=(465,),
    ),
    EcosystemSignature(
        brand="Nuki",
        product="Nuki Smart Lock",
        category="lock",
        support="encrypted",
        note="Uses NaCl Curve25519 challenge-response encryption.",
        name_prefixes=("Nuki_",),
        service_uuids=("a92ee100-5501-11e4-916c-0800200c9a66",),
    ),
    EcosystemSignature(
        brand="Level",
        product="Level Smart Lock",
        category="lock",
        support="ready",
        driver_id="homekit_ble_lock",
        note="Pair with your 8-digit HomeKit code for local HAP-BLE lock and unlock.",
        name_prefixes=("Level",),
        manufacturer_ids=(2269,),
    ),
    EcosystemSignature(
        brand="Schlage",
        product="Schlage Sense Smart Lock",
        category="lock",
        support="ready",
        driver_id="homekit_ble_lock",
        note="Pair with your 8-digit HomeKit code for local lock and unlock (replaces BR400 bridge).",
        name_prefixes=("SENSE", "Schlage", "BE479"),
        name_contains=("Schlage", "BE479"),
        manufacturer_ids=(843,),
    ),
    # --- Personal phones, computers, trackers, and audio clutter (collapsed by default) ---
    EcosystemSignature(
        brand="Personal Device",
        product="Phone, Computer, or Audio Beacon",
        category="personal",
        support="personal",
        note="Background phone, laptop, TV, or tracker advertisement.",
        manufacturer_ids=(76, 6, 117, 224, 301, 158),
        service_uuids=(_u("fe2c"), _u("feed"), _u("fd6f"), _u("fef3")),
    ),
)

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")
_SLUG_OVERRIDES = {"govee_led_stub": "govee_light", "elk_bledom_led": "led_strip"}


def signal_quality(rssi: int | None) -> str:
    """Classify BLE RSSI into plain signal strength tiers."""
    if rssi is None:
        return "unknown"
    if rssi >= -65:
        return "strong"
    if rssi >= -80:
        return "fair"
    return "weak"


def _slugify(base: str, existing_names: set[str]) -> str:
    seed = _SLUG_OVERRIDES.get(base, base)
    slug = _SLUG_CLEAN_RE.sub("_", seed.strip().lower()).strip("_") or "ble_device"
    if not slug[0].isalnum():
        slug = f"dev_{slug}"
    if slug == "raw":
        slug = "ble_raw_device"
    if slug not in existing_names:
        return slug
    idx = 2
    while f"{slug}_{idx}" in existing_names:
        idx += 1
    return f"{slug}_{idx}"


def _clean_product_title(brand: str, product: str) -> str:
    """Avoid stuttering brand names when brand and product share a prefix."""
    b_clean = brand.strip()
    p_clean = product.strip()
    if b_clean and p_clean.lower().startswith(b_clean.lower() + " "):
        trimmed = p_clean[len(b_clean) :].strip(" -·/")
        if trimmed:
            return f"{b_clean} {trimmed}"
    return p_clean


def _score_match_spec(
    dev: DiscoveredDevice,
    spec: DriverMatchSpec,
    *,
    dev_name: str | None = None,
    dev_uuids: set[str] | None = None,
    dev_mfgs: set[int] | None = None,
) -> int:
    """Return match specificity score (0 = no match, higher = stronger match)."""
    score = 0
    clean_name = (dev.name or "").strip().lower() if dev_name is None else dev_name
    uuids = {u.lower() for u in dev.service_uuids} if dev_uuids is None else dev_uuids
    mfgs = set(dev.manufacturer_ids) if dev_mfgs is None else dev_mfgs

    if spec.service_data_prefixes and dev.service_data:
        for svc_uuid, prefixes in spec.service_data_prefixes.items():
            sd_hex = dev.service_data.get(svc_uuid, "")
            if sd_hex and any(sd_hex.startswith(p) for p in prefixes):
                score += 100

    if clean_name:
        if spec.name_prefixes and any(clean_name.startswith(p.lower()) for p in spec.name_prefixes):
            score += 80
        if spec.name_contains and any(sub.lower() in clean_name for sub in spec.name_contains):
            score += 60

    if spec.service_uuids and uuids and any(u in uuids for u in spec.service_uuids):
        score += 70

    if spec.manufacturer_ids and mfgs and any(m in mfgs for m in spec.manufacturer_ids):
        score += 30

    return score


_COMPILED_CATALOG: tuple[tuple[EcosystemSignature, DriverMatchSpec], ...] = tuple(
    (
        sig,
        DriverMatchSpec(
            name_prefixes=list(sig.name_prefixes),
            name_contains=list(sig.name_contains),
            service_uuids=list(sig.service_uuids),
            manufacturer_ids=list(sig.manufacturer_ids),
            service_data_prefixes={k: list(v) for k, v in sig.service_data_prefixes.items()},
        ),
    )
    for sig in TOP_BLE_SIGNATURES
)


def _best_driver_match(
    dev: DiscoveredDevice,
    driver_registry: DriverRegistry,
    *,
    dev_name: str,
    dev_uuids: set[str],
    dev_mfgs: set[int],
) -> tuple[Any, int]:
    best_meta = None
    best_score = 0
    for meta in driver_registry.list_metadata():
        score = _score_match_spec(
            dev,
            meta.match,
            dev_name=dev_name,
            dev_uuids=dev_uuids,
            dev_mfgs=dev_mfgs,
        )
        if score > best_score:
            best_score = score
            best_meta = meta
    return best_meta, best_score


def _best_catalog_match(
    dev: DiscoveredDevice,
    *,
    dev_name: str,
    dev_uuids: set[str],
    dev_mfgs: set[int],
) -> tuple[EcosystemSignature | None, int]:
    best_sig: EcosystemSignature | None = None
    best_score = 0
    for sig, spec in _COMPILED_CATALOG:
        score = _score_match_spec(
            dev,
            spec,
            dev_name=dev_name,
            dev_uuids=dev_uuids,
            dev_mfgs=dev_mfgs,
        )
        if score > best_score:
            best_score = score
            best_sig = sig
    return best_sig, best_score


_HAP_BLE_CATEGORIES: dict[int, tuple[str, str]] = {
    3: ("Fan", "climate"),
    4: ("Garage Door Opener", "actuator"),
    5: ("Lightbulb", "lighting"),
    6: ("Smart Lock", "lock"),
    7: ("Smart Outlet", "power"),
    8: ("Switch", "actuator"),
    9: ("Thermostat", "climate"),
    10: ("Sensor", "sensor"),
    14: ("Window Covering", "actuator"),
    19: ("Air Purifier", "climate"),
    20: ("Heater", "climate"),
    21: ("Air Conditioner", "climate"),
    22: ("Humidifier", "climate"),
}

_SENSOR_PROTOCOL_LABELS: dict[str, tuple[str, str]] = {
    "govee_h5075": ("Govee", "Govee BLE Hygrometer (H5075/H510x)"),
    "govee_h5074": ("Govee", "Govee BLE Hygrometer (H5074)"),
    "govee_h5179": ("Govee", "Govee BLE Hygrometer (H5179)"),
    "shelly_blu": ("Shelly BLU", "Shelly BLU BTHome Sensor"),
    "bthome_v2": ("BTHome", "BTHome v2 BLE Sensor"),
    "inkbird": ("Inkbird", "Inkbird BLE Thermometer/Hygrometer"),
    "thermopro": ("ThermoPro", "ThermoPro BLE Hygrometer"),
    "qingping": ("Qingping", "Qingping / ClearGrass BLE Sensor"),
    "mibeacon": ("Xiaomi", "Xiaomi MiBeacon BLE Sensor"),
    "ruuvi_v5": ("Ruuvi", "RuuviTag Environmental Sensor"),
    "ruuvi_v3": ("Ruuvi", "RuuviTag Environmental Sensor"),
    "atc1441": ("Xiaomi / ATC", "ATC1441 BLE Thermometer"),
    "pvvx": ("Xiaomi / PVVX", "PVVX BLE Thermometer"),
    "switchbot": ("SwitchBot", "SwitchBot BLE Sensor"),
    "bluetooth_sig": ("Bluetooth SIG", "Standard BLE Sensor"),
}


def fingerprint_device(
    dev: DiscoveredDevice,
    driver_registry: DriverRegistry,
    existing_devices: dict[str, str] | None = None,
    *,
    used_names: set[str] | None = None,
    readings: dict[str, Any] | None = None,
    sensor_protocol: str | None = None,
) -> dict[str, Any]:
    """Identify a discovered BLE peripheral against loaded drivers, HAP-BLE, passive sensors, and catalog."""
    mac_to_name = existing_devices or {}
    taken_names = used_names if used_names is not None else set(mac_to_name.values())
    if used_names is not None:
        taken_names.update(mac_to_name.values())
    already_registered = mac_to_name.get(dev.mac.upper())
    sig_quality = signal_quality(dev.rssi)

    def _assign_name(seed: str) -> str:
        if already_registered:
            return already_registered
        chosen = _slugify(seed, taken_names)
        taken_names.add(chosen)
        return chosen

    dev_name = (dev.name or "").strip().lower()
    dev_uuids = {u.lower() for u in dev.service_uuids}
    dev_mfgs = set(dev.manufacturer_ids)
    best_driver_meta, best_driver_score = _best_driver_match(
        dev,
        driver_registry,
        dev_name=dev_name,
        dev_uuids=dev_uuids,
        dev_mfgs=dev_mfgs,
    )
    best_sig, best_sig_score = _best_catalog_match(
        dev,
        dev_name=dev_name,
        dev_uuids=dev_uuids,
        dev_mfgs=dev_mfgs,
    )

    # Detect Apple HAP-BLE advertisements (manufacturer ID 0x004C, subtype 0x06)
    # covering locks, lights, plugs, switches, blinds, thermostats, and sensors.
    apple_mfg_hex = dev.manufacturer_data.get(76, "").lower()
    if (
        apple_mfg_hex.startswith("06")
        and best_driver_meta is None
        and (best_sig is None or best_sig.support == "personal")
    ):
        acid: int | None = None
        if len(apple_mfg_hex) >= 22:
            try:
                acid = int.from_bytes(bytes.fromhex(apple_mfg_hex[18:22]), "little")
            except ValueError:
                acid = None
        if acid == 6 and driver_registry.has("homekit_ble_lock"):
            return {
                "brand": "HomeKit BLE",
                "product": dev.name or "HomeKit BLE Smart Lock",
                "category": "lock",
                "support": "ready",
                "signal": sig_quality,
                "suggested_driver": "homekit_ble_lock",
                "suggested_name": _assign_name(dev.name or "homekit_lock"),
                "already_registered": already_registered,
                "is_background": False,
                "note": "HomeKit BLE lock detected. Pair with your 8-digit HomeKit setup code.",
            }
        if acid and acid > 0 and driver_registry.has("homekit_ble_accessory"):
            label, category = _HAP_BLE_CATEGORIES.get(acid, ("Accessory", "actuator"))
            return {
                "brand": "HomeKit BLE",
                "product": dev.name or f"HomeKit BLE {label}",
                "category": category,
                "support": "ready",
                "signal": sig_quality,
                "suggested_driver": "homekit_ble_accessory",
                "suggested_name": _assign_name(dev.name or f"homekit_{label}"),
                "already_registered": already_registered,
                "is_background": False,
                "note": f"HomeKit BLE {label.lower()} detected. Pair with your 8-digit HomeKit setup code.",
            }

    if best_driver_meta is not None and best_driver_score >= best_sig_score:
        curated_note = (
            best_sig.note
            if (best_sig is not None and best_sig.driver_id == best_driver_meta.id and best_sig.note)
            else ""
        )
        cmds = ", ".join(best_driver_meta.commands.keys())
        return {
            "brand": best_driver_meta.vendor,
            "product": _clean_product_title(best_driver_meta.vendor, best_driver_meta.name),
            "category": best_sig.category if best_sig else "actuator",
            "support": "ready",
            "signal": sig_quality,
            "suggested_driver": best_driver_meta.id,
            "suggested_name": _assign_name(best_driver_meta.id),
            "already_registered": already_registered,
            "is_background": False,
            "note": curated_note or f"Ready for instant setup ({cmds}).",
        }

    if best_sig is not None:
        loaded_driver = (
            best_sig.driver_id
            if (best_sig.driver_id and driver_registry.has(best_sig.driver_id))
            else None
        )
        support = "ready" if loaded_driver else best_sig.support
        slug_seed = loaded_driver or f"{best_sig.brand}_{best_sig.product}"
        is_passive = support == "passive" or (bool(readings) and support not in {"ready", "personal"})
        res: dict[str, Any] = {
            "brand": best_sig.brand,
            "product": _clean_product_title(best_sig.brand, best_sig.product),
            "category": best_sig.category,
            "support": "passive" if is_passive else support,
            "signal": sig_quality,
            "suggested_driver": loaded_driver,
            "suggested_name": _assign_name(slug_seed),
            "already_registered": already_registered,
            "is_background": support == "personal" and not is_passive,
            "note": best_sig.note,
        }
        if is_passive and driver_registry.has("passive_ble_sensor"):
            res["monitorable"] = True
            res["suggested_monitor_driver"] = "passive_ble_sensor"
        return res

    if readings:
        proto = str(sensor_protocol or "bthome_v2")
        brand, prod = _SENSOR_PROTOCOL_LABELS.get(proto, ("BLE Sensor", "Passive BLE Sensor"))
        res = {
            "brand": brand,
            "product": dev.name or prod,
            "category": "sensor",
            "support": "passive",
            "sensor_protocol": proto,
            "signal": sig_quality,
            "suggested_driver": None,
            "suggested_name": _assign_name(dev.name or f"{proto}_sensor"),
            "already_registered": already_registered,
            "is_background": False,
            "note": f"Live passive sensor telemetry ({proto}); pin to dashboard with zero pairing.",
        }
        if driver_registry.has("passive_ble_sensor"):
            res["monitorable"] = True
            res["suggested_monitor_driver"] = "passive_ble_sensor"
        return res

    has_identity = bool(dev.name or dev.service_uuids or dev.service_data)
    seed = dev.name or f"ble_{dev.mac[-5:].replace(':', '')}"
    return {
        "brand": "Unknown" if has_identity else "Unnamed Beacon",
        "product": dev.name or "Unidentified BLE Device",
        "category": "unknown",
        "support": "customizable" if has_identity else "unknown",
        "signal": sig_quality,
        "suggested_driver": None,
        "suggested_name": _assign_name(seed),
        "already_registered": already_registered,
        "is_background": not has_identity,
        "note": (
            "Unrecognized BLE peripheral. Inspect GATT characteristics in Studio to build a profile."
            if has_identity
            else "Unnamed background BLE advertisement."
        ),
    }


def sort_scanned_devices(enriched: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort Ready devices first, then Customizable smart devices, then others by RSSI."""
    rank_map = {
        "ready": 0,
        "customizable": 1,
        "encrypted": 2,
        "passive": 3,
        "unknown": 4,
        "personal": 5,
    }
    return sorted(
        enriched,
        key=lambda item: (
            1 if item["fingerprint"]["is_background"] else 0,
            rank_map.get(item["fingerprint"]["support"], 4),
            -(item["rssi"] if item["rssi"] is not None else -999),
        ),
    )
