# Third-Party Licenses and Notices

DieEngs itself is licensed under the [MIT License](LICENSE).

The DieEngs container images (`ghcr.io/cwmoriarty/dieengs`) and Python runtime environments include third-party open-source packages licensed under their respective terms. None of the runtime dependencies are GPL or AGPL. Weak-copyleft (`LGPL-2.1`, `MPL-2.0`, `EPL-2.0`) dependencies are dynamically imported as unmodified Python packages and may be replaced by users in their own Python environment or container layer.

| Package | License | Upstream Source |
| :--- | :--- | :--- |
| `fastapi` | MIT | https://github.com/fastapi/fastapi |
| `starlette` | BSD-3-Clause | https://github.com/encode/starlette |
| `uvicorn` | BSD-3-Clause | https://github.com/encode/uvicorn |
| `pydantic` / `pydantic-core` | MIT | https://github.com/pydantic/pydantic |
| `PyYAML` | MIT | https://github.com/yaml/pyyaml |
| `bleak` | MIT | https://github.com/hbldh/bleak |
| `bleak-retry-connector` | MIT | https://github.com/Bluetooth-Devices/bleak-retry-connector |
| `bumble` | Apache-2.0 | https://github.com/google/bumble |
| `aiohomekit` | Apache-2.0 | https://github.com/Jc2k/aiohomekit |
| `aiomqtt` | BSD-3-Clause | https://github.com/empicano/aiomqtt |
| `paho-mqtt` | EPL-2.0 OR BSD-3-Clause | https://github.com/eclipse-paho/paho.mqtt.python |
| `segno` | BSD-3-Clause | https://github.com/heuer/segno |
| `zeroconf` | LGPL-2.1-or-later | https://github.com/python-zeroconf/python-zeroconf |
| `libusb1` | LGPL-2.1-or-later | https://github.com/vpelletier/python-libusb1 |
| `pyusb` | BSD-3-Clause | https://github.com/pyusb/pyusb |
| `chacha20poly1305` | LGPL | https://github.com/mmarko/chacha20poly1305 |
| `chacha20poly1305-reuseable` | Apache-2.0 OR BSD-3-Clause | https://github.com/bdraco/chacha20poly1305-reuseable |
| `cryptography` | Apache-2.0 OR BSD-3-Clause | https://github.com/pyca/cryptography |
| `orjson` | Apache-2.0 OR MIT (and MPL-2.0 components) | https://github.com/ijl/orjson |
| `certifi` | MPL-2.0 | https://github.com/certifi/python-certifi |
| `aiocoap` | MIT AND BSD-3-Clause | https://github.com/chrysn/aiocoap |
| `ifaddr` | MIT | https://github.com/pydron/ifaddr |
| `pyserial` / `pyserial-asyncio` | BSD-3-Clause | https://github.com/pyserial/pyserial |
| `websockets` | BSD-3-Clause | https://github.com/python-websockets/websockets |

## Trademarks

All product names, brands, and trademarks referenced in DieEngs driver profiles and documentation (including SwitchBot, Apple, HomeKit, Schlage, Level, Govee, IKEA, LINAK, SOMA, Xiaomi, Ruuvi, Shelly, OPNsense, Proxmox, and Home Assistant) belong to their respective owners. DieEngs is an independent, unofficial community project and is not affiliated with, endorsed by, or certified by any of these vendors.
