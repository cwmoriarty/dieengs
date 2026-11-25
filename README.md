# DieEngs

DieEngs is a small two-way Bluetooth LE (BLE) to HTTP and MQTT bridge. It runs in Docker on a Linux or Proxmox host with a USB Bluetooth dongle.

Read-only gateways like `theengs/gateway` decode passive sensor broadcasts. Two-way tools like Home Assistant or ESP32 `OpenMQTTGateway` ask for a full smart-home stack or extra hardware. DieEngs runs in one Python 3.12 container. You can send GATT writes to SwitchBot bots, LED strips, and old BLE hardware whose Wi-Fi hub died.

---

## How it works

- **Serialized BlueZ queue (`core/ble_manager.py`):** One `asyncio.PriorityQueue` runs all BLE connects, writes, and scans in sequence. Writes get priority `0` and scans get priority `1`. When a write arrives during a scan, DieEngs stops the scan before it opens the GATT connection.
- **Tier 1 — Raw GATT writes (`POST /raw`):** Send any MAC address, characteristic UUID, and hex payload over HTTP or MQTT without editing config files.
- **Tier 2 — YAML device profiles (`drivers/yaml/`):** Add support for unencrypted BLE hardware with one YAML file. Pydantic checks every file at startup against [drivers/schema.json](drivers/schema.json).
- **Tier 3 — Python plugins (`drivers/plugins/`):** Subclass `BaseDriverPlugin` when a protocol needs XOR checksums, dynamic framing, or multi-step handshakes. See [govee_led_stub.py](drivers/plugins/govee_led_stub.py).
- **Device registry (`devices.yaml`):** Map friendly names like `front_door_buzzer` to a MAC address and a driver.
- **Auth and MQTT:** Set `DIEENGS_API_KEY` for Bearer auth on HTTP endpoints. Set `DIEENGS_MQTT_HOST` to enable MQTT control.

---

## Quick start

Clone the repo and build the container on your Linux host:

```bash
git clone https://github.com/cwmoriarty/dieengs.git
cd dieengs
cp devices.example.yaml devices.yaml
docker build -t dieengs:latest .
```

Start the container with one command:

```bash
docker run -d --name dieengs --restart unless-stopped --network host --cap-add NET_ADMIN --cap-add NET_RAW -v /run/dbus:/run/dbus:ro -v "$(pwd)/devices.yaml:/app/devices.yaml:ro" -e DIEENGS_API_KEY="replace-with-a-secret-token" dieengs:latest
```

Or run it with Docker Compose after you edit `devices.yaml`:

```bash
docker compose up -d
```

---

## API and MQTT usage

When you set `DIEENGS_API_KEY`, pass `Authorization: Bearer <token>` on every endpoint except `/health`.

### 1. Scan for nearby devices (`GET /scan`)

```bash
curl -H "Authorization: Bearer $DIEENGS_API_KEY" "http://localhost:8000/scan?timeout=5"
```

### 2. Send a raw GATT payload (`POST /raw`)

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

### 3. Trigger a named device (`POST /devices/{name}/{command}`)

```bash
# Static SwitchBot press
curl -X POST http://localhost:8000/devices/front_door_buzzer/press \
  -H "Authorization: Bearer $DIEENGS_API_KEY"

# Parameterized LED brightness
curl -X POST http://localhost:8000/devices/desk_led_strip/brightness \
  -H "Authorization: Bearer $DIEENGS_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"brightness": 75}'
```

### 4. MQTT topics (`DIEENGS_MQTT_HOST`)

- **Raw write:** Publish `{"mac":"AA:BB:CC:DD:EE:FF","characteristic_uuid":"cba20002-224d-11e6-9fb8-0002a5d5c51b","payload_hex":"570100"}` to `dieengs/raw/set`. Read results on `dieengs/raw/result`.
- **Plain command:** Publish `press` to `dieengs/front_door_buzzer/set`. Read results on `dieengs/front_door_buzzer/result`.
- **JSON command:** Publish `{"command":"brightness","params":{"brightness":75}}` to `dieengs/desk_led_strip/set`.
- **Availability:** DieEngs publishes `online` and `offline` (LWT) on `dieengs/status`.

---

## Proxmox VE Bluetooth passthrough

On Linux, `bleak` talks to the host `bluetoothd` daemon over `/run/dbus/system_bus_socket`. Pick one of three layouts on Proxmox VE.

### Option A: Docker inside a Proxmox VM (recommended)

1. Plug your USB Bluetooth dongle into the Proxmox host.
2. In the Proxmox Web UI, open your Linux VM and add **Hardware > USB Device**.
3. Inside the VM, install BlueZ and Docker:
   ```bash
   sudo apt update && sudo apt install -y bluez docker.io docker-compose-v2
   sudo systemctl enable --now bluetooth
   bluetoothctl list
   ```
4. Check that `hci0` appears in `bluetoothctl list`, then run `docker compose up -d`.

### Option B: Native Python inside a Proxmox LXC

1. Run `lsusb` on the Proxmox host to find your adapter bus and device numbers (for example `001` and `004`).
2. Create a privileged Debian 12 LXC and pass the USB node in `/etc/pve/lxc/<CTID>.conf`:
   ```ini
   dev0: /dev/bus/usb/001/004,mode=0666
   ```
3. Inside the LXC, install `bluez` and Python 3.12. Install DieEngs with `uv` or `pip`, then run `uvicorn app:app --host 0.0.0.0 --port 8000` under `systemd`.

### Option C: Docker inside a Proxmox LXC

1. Enable `features: nesting=1,keyctl=1` in the LXC config.
2. Pass the USB Bluetooth device into the LXC and run `bluetoothd` inside that LXC (`bluetoothctl list` must show `hci0`).
3. Start the DieEngs Docker container inside the LXC with `/run/dbus:/run/dbus:ro`.

---

## Contribute a YAML device profile

You can add support for your own BLE device without writing Python. See [CONTRIBUTING.md](CONTRIBUTING.md) for full `btsnoop_hci.log` and nRF Connect capture steps.

1. Copy [drivers/profile.template.yaml](drivers/profile.template.yaml) to `drivers/yaml/<brand>_<model>.yaml`.
2. Fill in `id`, `name`, `characteristic_uuid`, and `commands`.
3. Check the profile and run the test suite:

```bash
python cli.py validate-drivers
pytest -v
```

4. Open a pull request with your YAML file.

---

## Local development

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
pytest -v
```
