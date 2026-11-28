from __future__ import annotations

import json
import os
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

import cli
from core.ble_manager import configure_lxc_dbus_env, inspect_ble_environment, resolve_host_uid

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_resolve_host_uid_privileged_unprivileged_and_custom_idmap() -> None:
    # Host or privileged container
    assert resolve_host_uid(0, "         0          0 4294967295\n") == 0

    # Standard Proxmox unprivileged LXC
    assert resolve_host_uid(0, "         0     100000      65536\n") == 100000
    assert resolve_host_uid(500, "         0     100000      65536\n") == 100500

    # Custom lxc.idmap passthrough for UID 1000
    custom_map = "         0     100000       1000\n      1000       1000          1\n"
    assert resolve_host_uid(0, custom_map) == 100000
    assert resolve_host_uid(1000, custom_map) == 1000


def test_configure_and_inspect_unprivileged_lxc_dbus(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DBUS_SYSTEM_BUS_ADDRESS", raising=False)
    monkeypatch.delenv("BLEAK_DBUS_AUTH_UID", raising=False)

    host_sock = tmp_path / "host-dbus" / "system_bus_socket"
    host_sock.parent.mkdir()
    host_sock.write_text("", encoding="utf-8")

    uid_map = tmp_path / "uid_map"
    uid_map.write_text("         0     100000      65536\n", encoding="utf-8")

    sys_bt = tmp_path / "bluetooth"
    (sys_bt / "hci0").mkdir(parents=True)

    applied = configure_lxc_dbus_env(
        platform_name="linux",
        euid=0,
        uid_map_path=uid_map,
        host_socket=host_sock,
    )
    assert applied == {
        "DBUS_SYSTEM_BUS_ADDRESS": f"unix:path={host_sock}",
        "BLEAK_DBUS_AUTH_UID": "100000",
    }

    info = inspect_ble_environment(
        platform_name="linux",
        euid=0,
        uid_map_path=uid_map,
        host_socket=host_sock,
        default_socket=tmp_path / "missing",
        sys_bluetooth=sys_bt,
    )
    assert info["dbus_ready"] is True
    assert info["unprivileged_lxc"] is True
    assert info["host_uid"] == 100000
    assert info["bleak_dbus_auth_uid"] == "100000"
    assert info["controllers"] == ["hci0"]

    # Explicit user overrides must not be clobbered
    monkeypatch.setenv("BLEAK_DBUS_AUTH_UID", "200000")
    configure_lxc_dbus_env(
        platform_name="linux",
        euid=0,
        uid_map_path=uid_map,
        host_socket=host_sock,
    )
    assert info["dbus_socket"] == str(host_sock)
    assert os.environ["BLEAK_DBUS_AUTH_UID"] == "200000"


def test_cli_doctor_reports_status(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("DIEENGS_YAML_DRIVERS_DIR", str(REPO_ROOT / "drivers" / "yaml"))
    monkeypatch.setenv("DIEENGS_PLUGINS_DIR", str(REPO_ROOT / "drivers" / "plugins"))
    monkeypatch.setenv("DIEENGS_DEVICES_FILE", str(REPO_ROOT / "devices.yaml"))

    rc = cli.main(["doctor"])
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "ok"
    assert report["drivers_loaded"] >= 5


def test_lxc_scripts_and_dbus_policy_syntax() -> None:
    for script_name in ("pve-create-lxc.sh", "install.sh"):
        script_path = REPO_ROOT / "lxc" / script_name
        assert script_path.is_file()
        res = subprocess.run(
            ["bash", "-n", str(script_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr

    policy_path = REPO_ROOT / "lxc" / "host-dbus-dieengs.conf"
    tree = ET.parse(policy_path)
    root = tree.getroot()
    assert root.tag == "busconfig"
    policies = root.findall("policy")
    assert len(policies) == 1
    assert policies[0].attrib.get("user") == "100000"
