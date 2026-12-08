#!/usr/bin/env bash
set -euo pipefail

# Provisions a lightweight Debian 12 LXC on Proxmox VE for DieEngs,
# configures host BlueZ + read-only D-Bus passthrough, and installs DieEngs.
#
# Run on the Proxmox VE host as root:
#   bash lxc/pve-create-lxc.sh
#
# Optional environment overrides:
#   CTID=120 CT_HOSTNAME=dieengs UNPRIVILEGED=1 BRIDGE=vmbr0 MEMORY=512 DISK_GB=2 \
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

cleanup_hint() {
  echo "" >&2
  echo "error: provisioning failed for LXC ${CTID}." >&2
  echo "To clean up the partial container, run:" >&2
  echo "  pct stop ${CTID} && pct destroy ${CTID}" >&2
}
trap cleanup_hint ERR

cat >>"/etc/pve/lxc/${CTID}.conf" <<'EOF'
lxc.mount.entry: /run/dbus run/host-dbus none bind,ro,create=dir 0 0
EOF

echo "==> Starting LXC $CTID..."
pct start "$CTID"

echo "==> Waiting for network inside LXC $CTID..."
NET_READY=0
for _ in {1..20}; do
  if pct exec "$CTID" -- getent hosts deb.debian.org >/dev/null 2>&1; then
    NET_READY=1
    break
  fi
  sleep 1
done
if [[ "$NET_READY" -ne 1 ]]; then
  echo "error: LXC $CTID did not reach deb.debian.org within 20s; check bridge '$BRIDGE' and IP_CONFIG='$IP_CONFIG'." >&2
  exit 1
fi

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
if [[ "$UNPRIVILEGED" -eq 0 ]]; then
  echo "WARNING: UNPRIVILEGED=0 shares host UID 0 with host /run/dbus; UNPRIVILEGED=1 is strongly recommended." >&2
fi
if [[ -n "$API_KEY" ]]; then
  printf '%s' "$API_KEY" | pct exec "$CTID" -- sh -c 'mkdir -p /etc/dieengs && umask 077 && cat > /etc/dieengs/.bootstrap_token'
fi
pct exec "$CTID" -- bash /opt/dieengs/lxc/install.sh

if [[ "$UNPRIVILEGED" -eq 1 ]]; then
  SUBUID_BASE="$(awk -F: '$1=="root" {print $2; exit}' /etc/subuid 2>/dev/null || true)"
  SUBUID_BASE="${SUBUID_BASE:-100000}"
  SERVICE_USER="$(pct exec "$CTID" -- systemctl show -p User --value dieengs 2>/dev/null | tr -d '[:space:]' || true)"
  if [[ -n "$SERVICE_USER" ]]; then
    SERVICE_UID="$(pct exec "$CTID" -- id -u "$SERVICE_USER" 2>/dev/null | tr -d '[:space:]' || echo 0)"
  else
    SERVICE_UID="0"
  fi
  if [[ ! "$SERVICE_UID" =~ ^[0-9]+$ ]]; then
    SERVICE_UID="0"
  fi
  HOST_LXC_UID=$(( SUBUID_BASE + SERVICE_UID ))

  HOST_DBUS_USER="$(getent passwd "$HOST_LXC_UID" | cut -d: -f1 || true)"
  if [[ -z "$HOST_DBUS_USER" ]]; then
    HOST_DBUS_USER="dieengs-lxc-${CTID}"
    echo "==> Creating host nologin user '${HOST_DBUS_USER}' (UID ${HOST_LXC_UID}) for D-Bus EXTERNAL auth..."
    useradd --system --uid "$HOST_LXC_UID" --no-create-home --shell /usr/sbin/nologin "$HOST_DBUS_USER"
  fi

  echo "==> Installing D-Bus policy for host user '${HOST_DBUS_USER}' (UID ${HOST_LXC_UID})..."
  cat >"/etc/dbus-1/system.d/dieengs-lxc-${CTID}.conf" <<EOF
<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-BUS Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <policy user="${HOST_DBUS_USER}">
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
  pct exec "$CTID" -- systemctl restart dieengs.service || true
fi

trap - ERR

LXC_IP="$(pct exec "$CTID" -- ip -4 -o addr show dev eth0 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -n1 || true)"
LXC_PORT="$(pct exec "$CTID" -- awk -F= '/^DIEENGS_PORT=/ {sub(/^[^=]*=/, ""); print}' /etc/dieengs/dieengs.env 2>/dev/null | tail -n1 | tr -d "[:space:]\"'" || true)"
LXC_PORT="${LXC_PORT:-8000}"
EFFECTIVE_API_KEY="$API_KEY"
if [[ -z "$EFFECTIVE_API_KEY" ]]; then
  EFFECTIVE_API_KEY="$(pct exec "$CTID" -- awk -F= '/^DIEENGS_API_KEY=/ {sub(/^[^=]*=/, ""); print}' /etc/dieengs/dieengs.env 2>/dev/null | tail -n1 | tr -d '\r' || true)"
fi

echo ""
echo "========================================================================"
echo "DieEngs LXC $CTID is ready."
echo "========================================================================"
echo "  Config inside LXC: /etc/dieengs/data/devices.yaml"
echo "  Env inside LXC:    /etc/dieengs/dieengs.env"

if [[ -n "$LXC_IP" ]]; then
  BASE_URL="http://${LXC_IP}:${LXC_PORT}"
  echo "  Browser setup UI:  ${BASE_URL}"
  echo "  mDNS address:      http://${CT_HOSTNAME}.local:${LXC_PORT}"
  echo ""
  echo "Scan this QR code on your phone to open the DieEngs dashboard:"
  if [[ -n "$EFFECTIVE_API_KEY" ]]; then
    pct exec "$CTID" -- dieengs qr --url "${BASE_URL}" --include-token || true
  else
    pct exec "$CTID" -- dieengs qr --url "${BASE_URL}" || true
  fi
  echo ""
  echo "Onboarding commands (copy and paste):"
  echo ""
  echo "  1) Check adapter health:"
  echo "     curl -sS ${BASE_URL}/health"
  echo ""
  if [[ -n "$EFFECTIVE_API_KEY" ]]; then
    AUTH_HEADER="-H \"Authorization: Bearer ${EFFECTIVE_API_KEY}\""
    echo "  2) Scan and auto-fingerprint nearby BLE devices:"
    echo "     curl -sS ${AUTH_HEADER} \"${BASE_URL}/scan?timeout=5\""
    echo ""
    echo "  3) Save a discovered device (replace MAC and driver from scan output):"
    echo "     curl -sS -X POST ${BASE_URL}/devices \\"
    echo "       ${AUTH_HEADER} \\"
    echo "       -H \"Content-Type: application/json\" \\"
    echo "       -d '{\"name\":\"front_door_buzzer\",\"mac\":\"AA:BB:CC:DD:EE:FF\",\"driver\":\"switchbot_bot\"}'"
    echo ""
    echo "  4) Trigger your device:"
    echo "     curl -sS -X POST ${AUTH_HEADER} ${BASE_URL}/devices/front_door_buzzer/press"
  else
    echo "  2) Scan and auto-fingerprint nearby BLE devices:"
    echo "     curl -sS \"${BASE_URL}/scan?timeout=5\""
    echo ""
    echo "  3) Save a discovered device (replace MAC and driver from scan output):"
    echo "     curl -sS -X POST ${BASE_URL}/devices \\"
    echo "       -H \"Content-Type: application/json\" \\"
    echo "       -d '{\"name\":\"front_door_buzzer\",\"mac\":\"AA:BB:CC:DD:EE:FF\",\"driver\":\"switchbot_bot\"}'"
    echo ""
    echo "  4) Trigger your device:"
    echo "     curl -sS -X POST ${BASE_URL}/devices/front_door_buzzer/press"
  fi
fi
