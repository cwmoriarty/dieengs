# DieEngs

DieEngs is a small two-way Bluetooth to Wi-Fi (HTTP and MQTT) bridge. It replaces single-vendor smart hubs on one local service.

It runs in Docker, a Proxmox VE LXC container, or directly on an OPNsense / FreeBSD host with a USB Bluetooth dongle.

Read-only gateways like `theengs/gateway` decode passive sensor broadcasts. Two-way tools like Home Assistant or ESP32 `OpenMQTTGateway` ask for a full smart-home stack or extra hardware. DieEngs runs in one Python 3.11+ service with 21 built-in drivers, 10 passive BLE sensor decoders, universal HomeKit BLE (locks, lights, plugs, blinds, thermostats, sensors), Bluetooth SIG GATT support, and a live GATT Studio.

| Platform | Install method | Jump to |
| :--- | :--- | :--- |
| **OPNsense / FreeBSD** | Signed `os-dieengs` `pkg` repo or 1-line `fetch` script | [OPNsense / FreeBSD](#quick-start-opnsense--freebsd) |
| **Proxmox VE** | Automated Debian 12 LXC script (`pve-create-lxc.sh`) | [Proxmox VE LXC](#quick-start-proxmox-ve-lxc) |
| **Linux / Docker** | Prebuilt `ghcr.io/cwmoriarty/dieengs:latest` (`amd64`/`arm64`) | [Docker](#quick-start-docker) |
| **Try without Bluetooth** | `docker run --rm -p 8000:8000 -e DIEENGS_DEMO_MODE=1 ghcr.io/cwmoriarty/dieengs:latest` | Open `http://localhost:8000` |

---

## How it works

- **Browser setup and GATT Studio (`GET /`):** Open `http://<SERVER_IP>:8000` to scan nearby devices, monitor passive sensors, pair HomeKit BLE accessories, inspect and read live GATT characteristics (`POST /explore/{mac}/read`), or build custom YAML profiles live.
- **Broad device coverage (21 drivers + 10 passive sensor protocols):**
  - **Passive sensors (`core/sensors.py` + `passive_ble_sensor`):** Govee (`H5075`/`H5074`/`H510x`/`H5179`), Shelly BLU / BTHome v2, SwitchBot Meter/Contact/Motion, Inkbird, ThermoPro, Qingping, Xiaomi MiBeacon (unencrypted), RuuviTag (`v3`/`v5`), ATC1441/PVVX, and Bluetooth SIG Battery — all published to MQTT with Home Assistant auto-discovery.
  - **Universal HomeKit BLE (`core/homekit_ble.py`):** Pair once with the 8-digit setup code to control Schlage Sense and Level locks, Eve plugs/lights/blinds/thermostats/sensors, Nanoleaf, and VOCOlinc accessories locally over HAP-BLE.
  - **Actuators and Bluetooth SIG GATT:** SwitchBot Bot/Curtain/Blind Tilt, SOMA, AM43, LINAK IDÅSEN and Jiecang standing desks, Govee/ELK-BLEDOM/MagicHome/Lotus Lantern/LEDnetWF LEDs, and standard Bluetooth SIG Find-Me (`0x1802`) and Automation IO (`0x1815`) devices.
- **Auto-fingerprinting (`core/fingerprints.py`):** Identifies over 65 BLE brands and models from advertised names, service UUIDs, manufacturer IDs, Apple HAP-BLE category IDs, and passive sensor payloads.
- **Serialized BlueZ queue (`core/ble_manager.py`):** One `asyncio.PriorityQueue` runs all BLE connects, writes, and scans in sequence. Writes get priority `0` and scans get priority `1`. When a write arrives during a scan, DieEngs stops the scan before it opens the GATT connection.
- **Unprivileged LXC auto-detection:** On Proxmox LXC, DieEngs detects `/run/host-dbus/system_bus_socket` and reads `/proc/self/uid_map` to set `BLEAK_DBUS_AUTH_UID` automatically.
- **Tier 1 — Raw GATT writes (`POST /raw`):** Send any MAC address, characteristic UUID, and hex payload over HTTP or MQTT without editing config files.
- **Tier 2 — YAML device profiles (`drivers/yaml/`):** Add support for unencrypted BLE hardware with one YAML file. Pydantic checks every file at startup against [drivers/schema.json](drivers/schema.json).
- **Tier 3 — Python plugins (`drivers/plugins/`):** Subclass `BaseDriverPlugin` when a protocol needs XOR checksums, dynamic framing, or multi-step handshakes. See [govee_led_stub.py](drivers/plugins/govee_led_stub.py) and [am43_blinds.py](drivers/plugins/am43_blinds.py).
- **Live device registry (`devices.yaml`):** Map friendly names like `front_door_buzzer` to a MAC address and a driver without restarting the service.
- **Auth and MQTT:** Set `DIEENGS_API_KEY` for Bearer auth on HTTP endpoints. Set `DIEENGS_MQTT_HOST` to enable MQTT control.

---

## Browser setup (no SSH or YAML editing)

1. Open `http://<SERVER_IP>:8000` in any browser on your phone or computer.
2. Click **Scan nearby**. DieEngs puts recognized actuators at the top and folds phones and laptops into a background list.
3. Click **Test** to pulse a ready device (like SwitchBot, SOMA, AM43, IDÅSEN, or Govee). Click **Set up** to save it.
4. For unknown hardware, click **Inspect and build profile** to list writable GATT characteristics, test hex bytes, and save YAML.
5. Click **Shortcuts and API** on any saved device card to copy ready-to-use Apple Shortcuts, `curl`, and MQTT snippets.
6. Click **Backup** in the header to export or restore devices, custom YAML profiles, Shortcut links, scenes, and schedules as one JSON file.

---

## Quick start (Proxmox VE LXC)

Clone the repo on your Proxmox VE host and run the LXC builder as `root`:

```bash
git clone https://github.com/cwmoriarty/dieengs.git
cd dieengs
DIEENGS_API_KEY="create-a-secret-token" bash lxc/pve-create-lxc.sh
```

What [lxc/pve-create-lxc.sh](lxc/pve-create-lxc.sh) sets up:

1. Enables `bluez` (`bluetoothd`) on the Proxmox host so the host kernel owns `hci0`.
2. Installs `/etc/dbus-1/system.d/dieengs-lxc-<CTID>.conf` so the unprivileged LXC can talk to `org.bluez`.
3. Creates a Debian 12 LXC (`1` core, `512` MB RAM, `2` GB disk) and mounts `/run/dbus` read-only at `/run/host-dbus` without touching the container's own `/run/dbus`.
4. Installs Python 3.12 via `uv`, sets up `/etc/dieengs/dieengs.env` (`root:dieengs 0640`) and `/etc/dieengs/data/devices.yaml`, and starts `dieengs.service` as user `dieengs`.

Open `http://<LXC_IP>:8000` to add devices in your browser, or check adapter health inside the LXC with:

```bash
dieengs doctor
dieengs scan --timeout 5
```

To update an existing LXC installation without overwriting `/etc/dieengs/`:

```bash
bash /opt/dieengs/lxc/install.sh --update
```

---

## Quick start (OPNsense / FreeBSD)

### 1. Plug in a USB Bluetooth dongle

Plug a USB Bluetooth adapter into your OPNsense or FreeBSD box and check that the kernel sees it:

```sh
usbconfig list
```

Do not load `ng_ubt`. DieEngs uses Google's pure-Python Bumble BLE stack directly over FreeBSD's built-in `libusb` (`usb:0`).

*(On plain FreeBSD without Python 3.11+, run `pkg install -y python311` first. OPNsense already includes Python.)*

### 2. Install via the signed OPNsense `pkg` repository (Recommended)

Add the DieEngs signed repository as `root` over SSH:

```sh
fetch -o - https://raw.githubusercontent.com/cwmoriarty/dieengs/opnsense-repo/add-repo.sh | sh
```

Then install **`os-dieengs`** from the OPNsense Web UI (**System > Firmware > Plugins**) or run:

```sh
pkg install -y os-dieengs
```

To remove the custom repository later, run `fetch -o - https://raw.githubusercontent.com/cwmoriarty/dieengs/opnsense-repo/remove-repo.sh | sh`.

### 2b. Or run the standalone 1-line installer

```sh
fetch -o - https://raw.githubusercontent.com/cwmoriarty/dieengs/main/opnsense/install.sh | sh
```

You can also pass optional overrides before `sh`:

```sh
fetch -o - https://raw.githubusercontent.com/cwmoriarty/dieengs/main/opnsense/install.sh | \
  DIEENGS_PORT=8000 DIEENGS_BLE_ADAPTER="usb:0" sh
```

What `os-dieengs` and [opnsense/install.sh](opnsense/install.sh) (which delegates to the signed `os-dieengs` repo by default) set up:

1. Extracts any missing FreeBSD binary packages (`pydantic_core`, `pyyaml`, `cryptography`, `orjson`, `zeroconf`) into an isolated venv at `/usr/local/dieengs/.venv` and installs pinned pure-Python wheels from [opnsense/requirements-lock.txt](opnsense/requirements-lock.txt) without changing OPNsense's `pkg` database.
2. Reads your OPNsense LAN IP from `/conf/config.xml` and binds only to LAN (never WAN). Runs as unprivileged user `dieengs` with USB access limited to Bluetooth HCI dongles.
3. Writes config to `/usr/local/etc/dieengs/dieengs.env` (`root:dieengs 0640`) and runtime data (`devices.yaml`, `homekit_pairings.json`, `custom_drivers/`) to `/usr/local/etc/dieengs/data/` (`dieengs:dieengs 0700`).
4. Installs `/usr/local/etc/rc.d/dieengs`, OPNsense boot hooks in `/usr/local/etc/rc.syshook.d/`, a `devd` USB hot-plug rule, `newsyslog` log rotation, `configctl dieengs status|restart`, and a **Services > DieEngs BLE Bridge** page in the OPNsense Web GUI.
5. Starts the service and prints your LAN dashboard URL.

### 3. Check and manage the service

```sh
dieengs doctor
dieengs scan --timeout 5
service dieengs status        # or: configctl dieengs status
```

- **Firewall access:** DieEngs binds only to your LAN IP. If your LAN rules block traffic to `This Firewall`, add a LAN pass rule for TCP `8000` to `LAN address`.
- **Multiple USB dongles and MQTT:** Edit port, USB adapter (`usb:VID:PID`), and MQTT settings under **Services > DieEngs BLE Bridge** in OPNsense, or edit `/usr/local/etc/dieengs/dieengs.env` and run `service dieengs restart`. Settings in the OPNsense page save to `config.xml`.
- **HomeKit BLE on OPNsense:** If FreeBSD's `orjson` package is available, the installer enables `aiohomekit` over the Bumble Bleak shim. HomeKit BLE locks, lights, plugs, blinds, and sensors then work on OPNsense too.

### 4. Update or uninstall

Both commands preserve your config in `/usr/local/etc/dieengs/`:

```sh
pkg upgrade -y -r dieengs os-dieengs   # or: sh /usr/local/dieengs/opnsense/install.sh --update
pkg delete -y os-dieengs               # or: sh /usr/local/dieengs/opnsense/install.sh --uninstall
```

---

## Quick start (Docker)

Pull the multi-arch container image from GitHub Container Registry (`linux/amd64` and `linux/arm64`), or build locally on any Linux host with `bluez`:

```bash
docker pull ghcr.io/cwmoriarty/dieengs:latest
```

Or build from source:

```bash
git clone https://github.com/cwmoriarty/dieengs.git
cd dieengs
mkdir -p data/custom_drivers
cp devices.example.yaml data/devices.yaml
docker build -t dieengs:latest .
```

Start the container with one command:

```bash
docker run -d --name dieengs --restart unless-stopped --network host --cap-add NET_ADMIN --cap-add NET_RAW -v /run/dbus:/run/dbus:ro -v "$(pwd)/data:/data" -e DIEENGS_DEVICES_FILE=/data/devices.yaml -e DIEENGS_EXTRA_DRIVERS_DIR=/data/custom_drivers -e DIEENGS_API_KEY="replace-with-a-secret-token" dieengs:latest
```

Or run it with Docker Compose:

```bash
docker compose up -d
```

For Proxmox VMs, pass your USB Bluetooth adapter into the VM (**Hardware > Add > USB Device**), install `bluez` and Docker inside the VM, check `bluetoothctl list`, and run `docker compose up -d`.

---

## API and MQTT usage

When you set `DIEENGS_API_KEY`, pass `Authorization: Bearer <token>` on every endpoint except `/`, `/health`, and `POST /hooks/{token}` (which uses its own per-shortcut token).

### 1. Scan and auto-fingerprint nearby devices (`GET /scan`)

```bash
curl -H "Authorization: Bearer $DIEENGS_API_KEY" "http://localhost:8000/scan?timeout=5"
```

### 2. Inspect writable GATT characteristics (`GET /explore/{mac}`)

```bash
curl -H "Authorization: Bearer $DIEENGS_API_KEY" "http://localhost:8000/explore/AA:BB:CC:DD:EE:FF"
```

### 3. Save a device live (`POST /devices`)

```bash
curl -X POST http://localhost:8000/devices \
  -H "Authorization: Bearer $DIEENGS_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"name": "front_door_buzzer", "mac": "AA:BB:CC:DD:EE:FF", "driver": "switchbot_bot"}'
```

### 4. Send a raw GATT payload (`POST /raw`)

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

### 5. Trigger a named device (`POST /devices/{name}/{command}`)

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

### 6. MQTT topics (`DIEENGS_MQTT_HOST`)

- **Raw write:** Publish `{"mac":"AA:BB:CC:DD:EE:FF","characteristic_uuid":"cba20002-224d-11e6-9fb8-0002a5d5c51b","payload_hex":"570100"}` to `dieengs/raw/set`. Read results on `dieengs/raw/result`.
- **Plain command:** Publish `press` to `dieengs/front_door_buzzer/set`. Read results on `dieengs/front_door_buzzer/result`.
- **JSON command:** Publish `{"command":"brightness","params":{"brightness":75}}` to `dieengs/desk_led_strip/set`.
- **Availability:** DieEngs publishes `online` and `offline` (LWT) on `dieengs/status`.

### 7. Pair a HomeKit BLE accessory (`POST /homekit/pair`)

DieEngs replaces vendor Wi-Fi bridges locally using Apple HAP-BLE. Unpair the accessory from any existing bridge or HomeKit hub first, then pair it once with its 8-digit HomeKit setup code (set `driver` to `homekit_ble_lock` for deadbolts or `homekit_ble_accessory` for lights, plugs, blinds, thermostats, and sensors):

```bash
curl -X POST http://localhost:8000/homekit/pair \
  -H "Authorization: Bearer $DIEENGS_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"mac": "AA:BB:CC:DD:EE:FF", "setup_code": "123-45-678", "name": "front_door", "driver": "homekit_ble_lock", "description": "Front door deadbolt"}'
```

DieEngs stores pairing keys in `homekit_pairings.json` with `0600` permissions. Control paired accessories over HTTP (`POST /devices/{name}/{command}`, `GET /devices/{name}/status`, `GET /homekit/pairings/{mac}/capabilities`), Apple Shortcuts, or Home Assistant MQTT Discovery (`lock`, `light`, `switch`, `cover`, or `climate`).

---

## Contribute a YAML device profile

You can build a profile in the Custom Device Studio at `http://<SERVER_IP>:8000` and click **Copy YAML**, or create one by hand. See [CONTRIBUTING.md](CONTRIBUTING.md) for `btsnoop_hci.log` and nRF Connect capture steps.

1. Copy [drivers/profile.template.yaml](drivers/profile.template.yaml) to `drivers/yaml/<brand>_<model>.yaml`.
2. Fill in `id`, `name`, `characteristic_uuid`, optional `match` rules, and `commands`.
3. Check the profile and run the test suite:

```bash
python cli.py validate-drivers
pytest -v
```

4. Open a pull request with your YAML file, or open a **Share a BLE Device Capture** issue if you do not use Git.

---

## Security, privacy, and legal

- **Authentication:** The OPNsense plugin, Proxmox LXC installer, and `docker-compose.yml` (`DIEENGS_AUTO_AUTH=1`) generate a random `DIEENGS_API_KEY` automatically. The Web UI signs in with an `HttpOnly; SameSite=Strict` HMAC session cookie (optional "Remember on this device"), and failed auth or webhook guesses are rate-limited per IP (`429`).
- **Keep DieEngs on your LAN:** DieEngs serves plain HTTP for local speed and Apple Shortcuts compatibility. Do not forward port `8000` to the internet. For remote access, use WireGuard, Tailscale, or a TLS reverse proxy (OPNsense Caddy, HAProxy, or Nginx).
- **Zero telemetry:** DieEngs runs locally and sends no telemetry, analytics, or cloud traffic at runtime.
- **Physical safety and smart locks:** DieEngs is unofficial community software provided "as is" under the [MIT License](LICENSE). Do not rely on it as the sole control for life-safety systems, unattended machinery, or high-security access control. Always keep a physical key or manual override for smart locks.
- **Vulnerability disclosure:** See [SECURITY.md](SECURITY.md) for private security reporting and OPNsense repository key rotation.
- **Licenses and trademarks:** See [LICENSE](LICENSE) and [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md). SwitchBot, Apple, HomeKit, Schlage, Level, Govee, IKEA, LINAK, SOMA, Xiaomi, Ruuvi, Shelly, OPNsense, Proxmox, and Home Assistant are trademarks of their respective owners; DieEngs is not affiliated with or certified by any of them.

---

## Performance tuning

- **BLE keep-alive pool (`DIEENGS_BLE_KEEPALIVE_SECONDS=30`):** DieEngs keeps up to `4` recently used BLE GATT connections warm (`DIEENGS_BLE_MAX_WARM_CONNECTIONS`). Follow-up commands, slider drags, and color picks skip scanning and GATT discovery, cutting latency from ~1–3 s cold to ~15–40 ms warm. Set `DIEENGS_BLE_KEEPALIVE_SECONDS=0` to disconnect after every write.
- **Same-device scene batching:** Consecutive scene steps on the same device execute over a single BLE session.
- **Fast Web UI:** `GET /` uses `ETag`/`304` and GZip compression, `GET /bootstrap` loads initial state in one request, `GET /scan?cached=true` returns cached peripherals immediately, and `GET /events` streams live latency and command updates over Server-Sent Events.

---

## Local development

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
pytest -v
```
