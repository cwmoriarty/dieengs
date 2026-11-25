# DieEngs

**DieEngs** is a lightweight, community-extensible, **two-way Bluetooth LE (BLE) to HTTP/MQTT bridge** packaged as a minimal Python 3.12 Docker container (no Home Assistant or dedicated ESP32 hardware required).

While existing universal BLE containers (like `theengs/gateway`) focus on passive sensor reads, DieEngs gives you safe, serialized **GATT write control** for popular devices (starting with SwitchBot Bot) and obscure/hubless BLE hardware documented by the community.

---

## Features

- **Async BlueZ Command Queue (`core/ble_manager.py`):** Serializes all BLE connections, GATT writes, and scans through one `asyncio.PriorityQueue` so concurrent requests never collide on Linux BlueZ (`org.bluez.Error.InProgress`). Active scans automatically pause before any GATT write begins.
- **3-Tier Driver System (`drivers/`):**
  - **Tier 1 — Raw GATT Passthrough:** Test any device immediately via `POST /raw` or MQTT `dieengs/raw/set` with `{mac, characteristic_uuid, payload_hex}`.
  - **Tier 2 — Declarative YAML Profiles (`drivers/yaml/`):** Non-programmers can contribute new devices via validated `.yaml` profiles supporting static hex payloads and safe templated parameters (`press`, `on`, `off`, `brightness`, `position`, `color`).
  - **Tier 3 — Python Plugin Hooks (`drivers/plugins/`):** Subclass `BaseDriverPlugin` for dynamic byte packing, XOR checksums (see `govee_led_stub.py`), or multi-step challenge/response handshakes.
- **Friendly Device Registry (`devices.yaml`):** Map `front_door_buzzer` -> MAC + driver so you can call `POST /devices/front_door_buzzer/press` or publish `"press"` to `dieengs/front_door_buzzer/set`.
- **Optional Security & MQTT:** Enable HTTP Bearer auth via `DIEENGS_API_KEY` and optional MQTT bridge via `DIEENGS_MQTT_HOST`.

---

## Quick Start (One-Line Docker Run)

Build locally on your Linux / Proxmox host (or pull your published image):

```bash
docker build -t dieengs:latest .
```

Run with one command:

```bash
docker run -d --name dieengs --restart unless-stopped --network host --cap-add NET_ADMIN --cap-add NET_RAW -v /run/dbus:/run/dbus:ro -v "$(pwd)/devices.yaml:/app/devices.yaml:ro" -e DIEENGS_API_KEY="replace-with-a-secret-token" dieengs:latest
```

Or use `docker compose`:

```bash
cp devices.example.yaml devices.yaml
# Edit devices.yaml with your BLE MAC addresses
docker compose up -d
```

---

## API & MQTT Reference

If `DIEENGS_API_KEY` is set, include `-H "Authorization: Bearer <token>"` on all endpoints except `/health`.

### 1. Discover Nearby Devices (`/scan`)
```bash
curl -H "Authorization: Bearer $DIEENGS_API_KEY" "http://localhost:8000/scan?timeout=5"
```

### 2. Tier 1 — Raw GATT Write (`POST /raw`)
```bash
curl -X POST http://localhost:8000/raw \
  -H "Authorization: Bearer $DIEENGS_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "mac": "AA:BB:CC:DD:EE:FF",
    "characteristic_uuid": "cba20002-224d-11e6-9fb8-0002a5d5c51b",
    "payload_hex": "570100",
    "response": false
  }'
```

### 3. Tier 2 / 3 — Trigger Registered Device (`POST /devices/{name}/{command}`)
```bash
# Static command (e.g. SwitchBot Bot)
curl -X POST http://localhost:8000/devices/front_door_buzzer/press \
  -H "Authorization: Bearer $DIEENGS_API_KEY"

# Parameterized command (e.g. ELK-BLEDOM LED brightness)
curl -X POST http://localhost:8000/devices/desk_led_strip/brightness \
  -H "Authorization: Bearer $DIEENGS_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"brightness": 75}'
```

### 4. MQTT Topics (when `DIEENGS_MQTT_HOST` is set)
- **Raw write:** publish JSON `{"mac":"AA:BB:CC:DD:EE:FF","characteristic_uuid":"cba20002-224d-11e6-9fb8-0002a5d5c51b","payload_hex":"570100"}` to `dieengs/raw/set` -> result on `dieengs/raw/result`.
- **Device command (plain):** publish `"press"` to `dieengs/front_door_buzzer/set` -> result on `dieengs/front_door_buzzer/result`.
- **Device command (templated):** publish `{"command":"brightness","params":{"brightness":75}}` to `dieengs/desk_led_strip/set`.
- **Availability (LWT):** `dieengs/status` (`online` / `offline`).

---

## Proxmox VE USB Bluetooth Passthrough

On Linux, `bleak` talks over D-Bus (`/run/dbus/system_bus_socket`) to the host's `bluez` (`bluetoothd`) daemon, which owns the USB Bluetooth dongle (`hci0`).

### Option A: Docker inside a Proxmox VM (Recommended)
1. Plug your USB Bluetooth adapter into the Proxmox host.
2. In the Proxmox Web UI: select your Linux VM -> **Hardware -> Add -> USB Device -> Use USB Vendor/Device ID** (or Port) and pass through the Bluetooth dongle.
3. Inside the VM, ensure BlueZ and Docker are active:
   ```bash
   sudo apt update && sudo apt install -y bluez docker.io docker-compose-v2
   sudo systemctl enable --now bluetooth
   bluetoothctl list   # Verify your Controller (hci0) appears
   ```
4. Run DieEngs with `network_mode: host`, `cap_add: [NET_ADMIN, NET_RAW]`, and `/run/dbus:/run/dbus:ro`.

### Option B: Native inside a Proxmox LXC (No Docker)
1. Identify the USB bus/device on the PVE host (`lsusb`, e.g., Bus `001` Device `004`).
2. Pass the USB device into a **privileged** Debian 12 LXC (or map USB permissions in `/etc/pve/lxc/<CTID>.conf`):
   ```ini
   dev0: /dev/bus/usb/001/004,mode=0666
   ```
3. Inside the LXC, install `bluez`, Python 3.12, and run `uvicorn app:app --host 0.0.0.0 --port 8000` under `systemd`.

### Option C: Docker inside a Proxmox LXC
1. Enable **Nesting** (`features: nesting=1,keyctl=1`) on the LXC.
2. Pass the USB Bluetooth dongle into the LXC as above and install/start `bluez` (`bluetoothd`) **inside the LXC** (`bluetoothctl list` must work inside the LXC).
3. Run the DieEngs Docker container inside that LXC mounting the LXC's `/run/dbus:/run/dbus:ro`.

---

## How to Contribute a New YAML Device Profile

You don't need to write Python to add support for a BLE device with static or parameterized GATT commands!

### Step 1: Capture the BLE GATT Write Commands

#### Method A — Android `btsnoop_hci.log` (Best for capturing an official vendor app)
1. On an Android phone, enable **Developer Options** (*Settings -> About phone -> tap Build number 7 times*).
2. Enable **Enable Bluetooth HCI snoop log** inside Developer Options.
3. Toggle Bluetooth off and back on, open the device's official mobile app, and trigger each action you want to capture (e.g., *On*, *Off*, *Brightness 50%*) noting exact timestamps.
4. Capture a bug report (`adb bugreport bugreport.zip` or via Developer Options -> *Take bug report*).
5. Extract `FS/data/misc/bluetooth/logs/btsnoop_hci.log` (or `btsnoop_hci.cfa`) from the archive and open it in **Wireshark**.
6. Filter in Wireshark with:
   ```text
   btatt.opcode == 0x12 || btatt.opcode == 0x52
   ```
   (`0x12` = Write Request, `0x52` = Write Command).
7. Inspect the packet's **Handle / Characteristic UUID** and **Value** bytes (hex).

#### Method B — nRF Connect (Fast live testing)
1. Install **nRF Connect for Mobile** (Android/iOS).
2. Scan and **Connect** to your BLE device.
3. Browse its GATT Services/Characteristics for entries with property **`WRITE`** or **`WRITE NO RESPONSE`**.
4. Test sending candidate hex payloads directly from nRF Connect and confirm the hardware responds.
5. You can also test immediately against DieEngs using **Tier 1 (`POST /raw`)** without restarting anything.

### Step 2: Create `drivers/yaml/<brand>_<model>.yaml`

File name stem must match `id` (lowercase alphanumeric with `_` or `-`):

```yaml
id: my_brand_switch
name: My Brand BLE Switch
vendor: MyBrand
model: SW-100
description: Unencrypted BLE switch captured via nRF Connect.
characteristic_uuid: "0000fff3-0000-1000-8000-00805f9b34fb"
response: false   # true for ATT Write Request (0x12), false for Write Command (0x52)
commands:
  on: "aa0101"
  off: "aa0100"
  brightness:
    description: Set brightness 0-100% mapped to 0-255 byte
    template_hex: "aa02{level:02x}"
    params:
      level:
        type: int
        min: 0
        max: 100
        scale_to: [0, 255]
```

Supported parameter types: `int`, `float`, `bool`, `enum`, `hex`.

### Step 3: Validate & Test

```bash
python cli.py validate-drivers
pytest -v
```

Submit a PR with your new `drivers/yaml/<brand>_<model>.yaml` file!

---

## Development

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
pytest -v
```
