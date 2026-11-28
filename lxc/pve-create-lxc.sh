#!/usr/bin/env bash
set -euo pipefail

# Provisions a lightweight Debian 12 LXC on Proxmox VE for DieEngs,
# configures host BlueZ + read-only D-Bus passthrough, and installs DieEngs.
#
# Run on the Proxmox VE host as root:
#   bash lxc/pve-create-lxc.sh
#
# Optional environment overrides:
#   CTID=120 HOSTNAME=dieengs UNPRIVILEGED=1 BRIDGE=vmbr0 MEMORY=512 DISK_GB=2 \
#   ROOTFS_STORAGE=local-lvm TEMPLATE_STORAGE=local DIEENGS_API_KEY=secret \
#   bash lxc/pve-create-lxc.sh

if [[ "$(id -u)" -ne 0 ]]; then
  echo "error: run pve-create-lxc.sh as root on the Proxmox VE host." >&2
  exit 1
fi

for cmd in pct pveam pvesm pvesh; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "error: '$cmd' not found. Run this script directly on a Proxmox VE host." >&2
    exit 1
  fi
done

CTID="${CTID:-$(pvesh get /cluster/nextid)}"
CT_HOSTNAME="${HOSTNAME_OVERRIDE:-${CT_HOSTNAME:-dieengs}}"
UNPRIVILEGED="${UNPRIVILEGED:-1}"
CORES="${CORES:-1}"
MEMORY="${MEMORY:-512}"
DISK_GB="${DISK_GB:-2}"
BRIDGE="${BRIDGE:-vmbr0}"
IP_CONFIG="${IP_CONFIG:-dhcp}"
TEMPLATE_STORAGE="${TEMPLATE_STORAGE:-local}"
REPO_URL="${REPO_URL:-}"
API_KEY="${DIEENGS_API_KEY:-}"

if [[ -z "${ROOTFS_STORAGE:-}" ]]; then
  ROOTFS_STORAGE="$(pvesm status --content rootdir 2>/dev/null | awk 'NR>1 && $3=="active" {print $1; exit}')"
fi
if [[ -z "${ROOTFS_STORAGE:-}" ]]; then
  echo "error: could not detect active container storage; set ROOTFS_STORAGE=<name>." >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

echo "==> Checking BlueZ on Proxmox host..."
if ! command -v bluetoothd >/dev/null 2>&1 && [[ ! -x /usr/libexec/bluetooth/bluetoothd ]]; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq
  apt-get install -y -qq bluez >/dev/null
fi
modprobe btusb 2>/dev/null || true
if command -v rfkill >/dev/null 2>&1; then
  rfkill unblock bluetooth || true
fi
systemctl enable --now bluetooth

if ! bluetoothctl list 2>/dev/null | grep -q "Controller"; then
  echo "warning: no Bluetooth controller reported by 'bluetoothctl list' yet. Plug in your USB Bluetooth adapter and verify with 'bluetoothctl list'." >&2
fi

if [[ "$UNPRIVILEGED" -eq 1 ]]; then
  HOST_LXC_UID="$(awk -F: '$1=="root" {print $2; exit}' /etc/subuid 2>/dev/null || true)"
  HOST_LXC_UID="${HOST_LXC_UID:-100000}"
  echo "==> Installing D-Bus policy for unprivileged LXC root (host UID $HOST_LXC_UID)..."
  cat >/etc/dbus-1/system.d/dieengs-lxc.conf <<EOF
<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-BUS Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <policy user="${HOST_LXC_UID}">
    <allow send_destination="org.bluez"/>
    <allow receive_sender="org.bluez"/>
    <allow send_interface="org.bluez.AdvertisementMonitor1"/>
    <allow send_interface="org.bluez.Agent1"/>
    <allow send_interface="org.bluez.GattCharacteristic1"/>
    <allow send_interface="org.bluez.GattDescriptor1"/>
    <allow send_interface="org.freedesktop.DBus.ObjectManager"/>
    <allow send_interface="org.freedesktop.DBus.Properties"/>
  </policy>
</busconfig>
EOF
  systemctl reload dbus || true
fi

echo "==> Locating Debian 12 LXC template on storage '$TEMPLATE_STORAGE'..."
pveam update >/dev/null
TEMPLATE_NAME="$(pveam available --section system | awk '/debian-12-standard/ {print $2}' | sort -V | tail -n1)"
if [[ -z "$TEMPLATE_NAME" ]]; then
  echo "error: could not find a debian-12-standard template via pveam." >&2
  exit 1
fi
if ! pveam list "$TEMPLATE_STORAGE" | awk '{print $1}' | grep -qF "${TEMPLATE_STORAGE}:vztmpl/${TEMPLATE_NAME}"; then
  echo "==> Downloading template ${TEMPLATE_NAME}..."
  pveam download "$TEMPLATE_STORAGE" "$TEMPLATE_NAME"
fi

echo "==> Creating LXC $CTID ($CT_HOSTNAME, unprivileged=$UNPRIVILEGED, storage=$ROOTFS_STORAGE)..."
pct create "$CTID" "${TEMPLATE_STORAGE}:vztmpl/${TEMPLATE_NAME}" \
  --hostname "$CT_HOSTNAME" \
  --cores "$CORES" \
  --memory "$MEMORY" \
  --swap 0 \
  --rootfs "${ROOTFS_STORAGE}:${DISK_GB}" \
  --net0 "name=eth0,bridge=${BRIDGE},ip=${IP_CONFIG}" \
  --unprivileged "$UNPRIVILEGED" \
  --features nesting=1 \
  --onboot 1

cat >>"/etc/pve/lxc/${CTID}.conf" <<'EOF'
lxc.mount.entry: /run/dbus run/host-dbus none bind,ro,create=dir 0 0
EOF

echo "==> Starting LXC $CTID..."
pct start "$CTID"

echo "==> Waiting for network inside LXC $CTID..."
for _ in {1..20}; do
  if pct exec "$CTID" -- getent hosts deb.debian.org >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

if [[ -f "$REPO_ROOT/pyproject.toml" ]]; then
  echo "==> Copying DieEngs source into LXC $CTID:/opt/dieengs..."
  pct exec "$CTID" -- mkdir -p /opt/dieengs
  tar -C "$REPO_ROOT" \
    --exclude='.git' \
    --exclude='.venv' \
    --exclude='venv' \
    --exclude='__pycache__' \
    --exclude='.pytest_cache' \
    --exclude='.desloppify' \
    -cf - . | pct exec "$CTID" -- tar -C /opt/dieengs -xf -
else
  if [[ -z "$REPO_URL" ]]; then
    echo "error: local repo not found at $REPO_ROOT and REPO_URL is unset." >&2
    exit 1
  fi
  pct exec "$CTID" -- apt-get update -qq
  pct exec "$CTID" -- apt-get install -y -qq ca-certificates curl git >/dev/null
  pct exec "$CTID" -- git clone --depth 1 "$REPO_URL" /opt/dieengs
fi

echo "==> Running installer inside LXC $CTID..."
if [[ -n "$API_KEY" ]]; then
  pct exec "$CTID" -- bash /opt/dieengs/lxc/install.sh --api-key "$API_KEY"
else
  pct exec "$CTID" -- bash /opt/dieengs/lxc/install.sh
fi

LXC_IP="$(pct exec "$CTID" -- hostname -I 2>/dev/null | awk '{print $1}' || true)"
echo ""
echo "DieEngs LXC $CTID is ready."
echo "  Config inside LXC: /etc/dieengs/devices.yaml"
echo "  Env inside LXC:    /etc/dieengs/dieengs.env"
if [[ -n "$LXC_IP" ]]; then
  echo "  Health check:      curl http://${LXC_IP}:8000/health"
  echo "  BLE scan:          curl \"http://${LXC_IP}:8000/scan?timeout=5\""
fi
