#!/bin/sh
# Pre-deinstall hook for os-dieengs
if [ -x /usr/local/etc/rc.d/dieengs ]; then
    /usr/local/etc/rc.d/dieengs onestop >/dev/null 2>&1 || true
fi
exit 0
