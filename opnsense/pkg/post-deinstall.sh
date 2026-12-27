#!/bin/sh
# Post-deinstall hook for os-dieengs (preserves /usr/local/etc/dieengs/).
# During `pkg upgrade`, FreeBSD pkg sets PKG_UPGRADE=1; preserve .venv and rc.conf.d
# across upgrades so upgrades are fast and keep user service settings.
if [ "${PKG_UPGRADE:-0}" = "1" ]; then
    rm -f /tmp/opnsense_menu_cache.xml /tmp/opnsense_acl_cache.json
    exit 0
fi

rm -rf /usr/local/dieengs/.venv /usr/local/dieengs/.runtime
rm -f /usr/local/bin/dieengs /etc/rc.conf.d/dieengs \
      /tmp/opnsense_menu_cache.xml /tmp/opnsense_acl_cache.json
echo "[os-dieengs] Uninstalled. User config in /usr/local/etc/dieengs/ was preserved."
exit 0
