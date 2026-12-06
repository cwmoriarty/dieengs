#!/bin/sh
# Post-deinstall hook for os-dieengs (preserves /usr/local/etc/dieengs/)
rm -rf /usr/local/dieengs/.venv
rm -f /usr/local/bin/dieengs /etc/rc.conf.d/dieengs \
      /tmp/opnsense_menu_cache.xml /tmp/opnsense_acl_cache.json
if service configd status >/dev/null 2>&1; then
    service configd restart >/dev/null 2>&1 || true
fi
echo "[os-dieengs] Uninstalled. User config in /usr/local/etc/dieengs/ was preserved."
exit 0
