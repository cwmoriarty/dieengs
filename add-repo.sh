#!/bin/sh
# Add the signed DieEngs custom OPNsense pkg repository (os-dieengs).
#
# Run as root on OPNsense:
#   fetch -o - https://raw.githubusercontent.com/cwmoriarty/dieengs/opnsense-repo/add-repo.sh | sh
set -eu

REPO_BASE_URL="${DIEENGS_OPNSENSE_REPO_URL:-https://raw.githubusercontent.com/cwmoriarty/dieengs/opnsense-repo}"
REPO_FINGERPRINT="63716a711bc5f8e17cdc2961d9e060407640a3dfbf6cd74866580db8f23ce8cf"

if [ "$(id -u)" -ne 0 ]; then
    echo "[dieengs-repo] ERROR: Run as root on OPNsense." >&2
    exit 1
fi

if [ "$(uname -s)" != "FreeBSD" ]; then
    echo "[dieengs-repo] ERROR: This script targets OPNsense / FreeBSD." >&2
    exit 1
fi

mkdir -p /usr/local/etc/pkg/fingerprints/dieengs/trusted \
         /usr/local/etc/pkg/fingerprints/dieengs/revoked \
         /usr/local/etc/pkg/repos

cat > /usr/local/etc/pkg/fingerprints/dieengs/trusted/dieengs <<EOF
function: "sha256"
fingerprint: "${REPO_FINGERPRINT}"
EOF

cat > /usr/local/etc/pkg/repos/dieengs.conf <<EOF
dieengs: {
  url: "${REPO_BASE_URL}/\${ABI}",
  priority: 10,
  enabled: yes,
  signature_type: "FINGERPRINTS",
  fingerprints: "/usr/local/etc/pkg/fingerprints/dieengs"
}
EOF

echo "[dieengs-repo] Refreshing dieengs package catalog..."
pkg update -f -r dieengs

echo ""
echo "[dieengs-repo] Repository added and verified!"
echo "Install os-dieengs either:"
echo "  1. In OPNsense Web UI: System > Firmware > Plugins > click '+' on os-dieengs"
echo "  2. Or via CLI:         pkg install -y os-dieengs"
