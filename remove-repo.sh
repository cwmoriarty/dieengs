#!/bin/sh
# Remove the DieEngs custom OPNsense pkg repository configuration.
set -eu

if [ "$(id -u)" -ne 0 ]; then
    echo "[dieengs-repo] ERROR: Run as root on OPNsense." >&2
    exit 1
fi

rm -f /usr/local/etc/pkg/repos/dieengs.conf
rm -rf /usr/local/etc/pkg/fingerprints/dieengs
echo "[dieengs-repo] Removed dieengs repository configuration."
