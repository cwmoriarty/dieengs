# Contributing to DieEngs

DieEngs relies on community hardware captures for obscure and discontinued Bluetooth LE devices. You do not need to know Python to add a new device.

If you do not use Git, open a **Share a BLE Device Capture** issue on GitHub and paste the UUID and hex bytes you found. Another contributor can turn your capture into a YAML file.

## Add a YAML device profile

1. Copy [drivers/profile.template.yaml](drivers/profile.template.yaml) to `drivers/yaml/<brand>_<model>.yaml`.
2. Set `id` to match the file name without `.yaml`. Use lowercase letters, numbers, `_`, or `-`.
3. Set `characteristic_uuid` to the GATT characteristic UUID you found in nRF Connect or Wireshark.
4. Set `response` to `true` for ATT Write Request (`0x12`), or `false` for ATT Write Command (`0x52`).
5. Add each static command under `commands` as a hex string, or use `template_hex` with `params`.
6. Check the file before you open a pull request:

```bash
python cli.py validate-drivers
pytest -v
```

## Capture commands from hardware

### Option 1: Android `btsnoop_hci.log`

1. Open **Settings > About phone** on Android and tap **Build number** 7 times.
2. Open **System > Developer options** and turn on **Enable Bluetooth HCI snoop log**.
3. Turn Bluetooth off and back on.
4. Open the official vendor app and press the buttons you want to capture. Note the clock time for each press.
5. Run `adb bugreport bugreport.zip` (or use **Take bug report** in Developer options).
6. Extract `FS/data/misc/bluetooth/logs/btsnoop_hci.log` and open it in Wireshark.
7. Filter packets with `btatt.opcode == 0x12 || btatt.opcode == 0x52`.
8. Copy the characteristic UUID and hex value bytes into your YAML file.

### Option 2: nRF Connect

1. Install **nRF Connect for Mobile** on Android or iOS.
2. Scan for your device and tap **Connect**.
3. Open services until you find a characteristic marked `WRITE` or `WRITE NO RESPONSE`.
4. Send test hex payloads from the app until the device responds.
5. Test the same payload with `POST /raw` in DieEngs before you write the YAML file.

## Add a Python plugin (Tier 3)

Use a Python plugin only when static or templated hex bytes cannot describe the device protocol. Common examples are XOR checksums, rolling counters, or multi-step handshakes.

1. Subclass `BaseDriverPlugin` in `drivers/plugins/<brand>_<model>.py`.
2. Override `metadata()` and `build_steps()`.
3. For interactive challenge/response flows, override `execute()` and call `ble_manager.run_custom_session()`.
4. Add unit tests under `tests/`.
