#!/bin/sh
# One-line installer for DieEngs Bluetooth Hub on OPNsense (FreeBSD).
#
# Recommended (uses the signed os-dieengs FreeBSD pkg repository):
#   fetch -o - https://raw.githubusercontent.com/cwmoriarty/dieengs/main/opnsense/install.sh | sh
#
# Flags:
#   --update       Upgrade os-dieengs (or update source checkout with --from-source)
#   --uninstall    Remove DieEngs (preserves /usr/local/etc/dieengs/)
#   --from-source  Install directly from GitHub tarball or local checkout instead of pkg repo
set -eu

REPO_URL="${DIEENGS_REPO_URL:-https://github.com/cwmoriarty/dieengs}"
REPO_REF="${DIEENGS_REPO_REF:-main}"
PKG_REPO_ADD_URL="${DIEENGS_ADD_REPO_URL:-https://raw.githubusercontent.com/cwmoriarty/dieengs/opnsense-repo/add-repo.sh}"
APP_DIR="${DIEENGS_APP_DIR:-/usr/local/dieengs}"
CONFIG_DIR="${DIEENGS_CONFIG_DIR:-/usr/local/etc/dieengs}"
FREEBSD_PKG_FP="b0170035af3acc5f3f3ae1859dc717101b4e6c1d0a794ad554928ca0cbb2f438"
UPDATE_ONLY=0
UNINSTALL=0
FROM_SOURCE="${DIEENGS_FROM_SOURCE:-0}"

for arg in "$@"; do
    case "$arg" in
        --update) UPDATE_ONLY=1 ;;
        --uninstall) UNINSTALL=1 ;;
        --from-source) FROM_SOURCE=1 ;;
        -h|--help)
            echo "Usage: sh install.sh [--update | --uninstall | --from-source]"
            exit 0
            ;;
        *)
            echo "Unknown option: $arg" >&2
            exit 1
            ;;
    esac
done

log() { printf '[dieengs-opnsense] %s\n' "$*"; }
die() { printf '[dieengs-opnsense] ERROR: %s\n' "$*" >&2; exit 1; }

if [ "$(id -u)" -ne 0 ]; then
    die "Run this installer as root on OPNsense."
fi
if [ "$(uname -s)" != "FreeBSD" ]; then
    die "This installer targets OPNsense / FreeBSD (detected: $(uname -s)). Use lxc/install.sh on Linux."
fi

download_file() {
    _url="$1"
    _dest="$2"
    if command -v fetch >/dev/null 2>&1; then
        fetch -q -o "${_dest}" "${_url}"
    elif command -v curl >/dev/null 2>&1; then
        curl -fsSL -o "${_dest}" "${_url}"
    else
        die "Neither 'fetch' nor 'curl' was found."
    fi
}

TMP_WORK=""
cleanup() { [ -n "${TMP_WORK}" ] && rm -rf "${TMP_WORK}"; }
trap cleanup EXIT INT TERM

# Default path: delegate to the single signed FreeBSD pkg repository (`os-dieengs`)
if [ "${FROM_SOURCE}" -eq 0 ] && command -v pkg >/dev/null 2>&1; then
    if [ "${UNINSTALL}" -eq 1 ]; then
        if pkg info -e os-dieengs >/dev/null 2>&1; then
            log "Removing os-dieengs via pkg..."
            pkg delete -y os-dieengs
            if service configd status >/dev/null 2>&1; then
                service configd restart >/dev/null 2>&1 || true
            fi
            exit 0
        fi
    else
        TMP_WORK="$(mktemp -d /tmp/dieengs-repo.XXXXXX)"
        if [ ! -f /usr/local/etc/pkg/repos/dieengs.conf ]; then
            log "Configuring signed DieEngs OPNsense repository..."
            download_file "${PKG_REPO_ADD_URL}" "${TMP_WORK}/add-repo.sh"
            /bin/sh "${TMP_WORK}/add-repo.sh"
        fi
        pkg update -q -r dieengs
        if [ "${UPDATE_ONLY}" -eq 1 ] && pkg info -e os-dieengs >/dev/null 2>&1; then
            log "Upgrading os-dieengs via signed pkg repository..."
            pkg upgrade -y -r dieengs os-dieengs
        else
            log "Installing os-dieengs via signed pkg repository..."
            pkg install -y -r dieengs os-dieengs
        fi
        if service configd status >/dev/null 2>&1; then
            service configd restart >/dev/null 2>&1 || true
        fi
        exit 0
    fi
fi

# Fallback / --from-source path: install files and run the single shared post-install hook
if [ "${UNINSTALL}" -eq 1 ]; then
    log "Stopping and removing DieEngs service..."
    if [ -x /usr/local/etc/rc.d/dieengs ]; then
        /usr/local/etc/rc.d/dieengs onestop >/dev/null 2>&1 || true
    fi
    rm -f /usr/local/etc/rc.d/dieengs \
          /etc/rc.conf.d/dieengs \
          /usr/local/etc/rc.syshook.d/start/90-dieengs \
          /usr/local/etc/rc.syshook.d/stop/10-dieengs \
          /usr/local/etc/devd/dieengs-usb.conf \
          /usr/local/etc/newsyslog.conf.d/dieengs.conf \
          /usr/local/opnsense/service/conf/actions.d/actions_dieengs.conf \
          /usr/local/etc/inc/plugins.inc.d/dieengs.inc \
          /usr/local/bin/dieengs \
          /tmp/opnsense_menu_cache.xml \
          /tmp/opnsense_acl_cache.json
    rm -rf "${APP_DIR}" \
           /usr/local/opnsense/mvc/app/models/OPNsense/DieEngs \
           /usr/local/opnsense/mvc/app/controllers/OPNsense/DieEngs \
           /usr/local/opnsense/mvc/app/views/OPNsense/DieEngs
    if service configd status >/dev/null 2>&1; then
        service configd restart >/dev/null 2>&1 || true
    fi
    log "DieEngs removed. Your config in ${CONFIG_DIR} was preserved."
    exit 0
fi

TMP_WORK="$(mktemp -d /tmp/dieengs-install.XXXXXX)"

SRC_DIR=""
SCRIPT_DIR=""
if [ -f "$0" ]; then
    SCRIPT_DIR="$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)"
fi
if [ -n "${SCRIPT_DIR}" ] && [ -f "${SCRIPT_DIR}/../pyproject.toml" ]; then
    SRC_DIR="$(CDPATH='' cd -- "${SCRIPT_DIR}/.." && pwd)"
    log "Installing from local checkout: ${SRC_DIR}"
else
    TARBALL="${TMP_WORK}/dieengs.tar.gz"
    TAR_URL="${REPO_URL}/archive/refs/heads/${REPO_REF}.tar.gz"
    log "Downloading DieEngs (${REPO_REF}) from ${TAR_URL}..."
    download_file "${TAR_URL}" "${TARBALL}"
    mkdir -p "${TMP_WORK}/src"
    tar -xzf "${TARBALL}" -C "${TMP_WORK}/src" --strip-components=1
    SRC_DIR="${TMP_WORK}/src"
fi

mkdir -p "${APP_DIR}"
for item in LICENSE THIRD_PARTY_LICENSES.md app.py cli.py config.py pyproject.toml devices.yaml devices.example.yaml api core drivers mqtt ui opnsense; do
    if [ -e "${SRC_DIR}/${item}" ]; then
        rm -rf "${APP_DIR:?}/${item}"
        cp -R "${SRC_DIR}/${item}" "${APP_DIR}/${item}"
    fi
done

install -m 0755 "${APP_DIR}/opnsense/rc.d/dieengs" /usr/local/etc/rc.d/dieengs
mkdir -p /usr/local/etc/rc.syshook.d/start /usr/local/etc/rc.syshook.d/stop /usr/local/etc/devd /usr/local/etc/newsyslog.conf.d
cat > /usr/local/etc/rc.syshook.d/start/90-dieengs <<'EOF'
#!/bin/sh
/usr/local/etc/rc.d/dieengs start
EOF
chmod 0755 /usr/local/etc/rc.syshook.d/start/90-dieengs

cat > /usr/local/etc/rc.syshook.d/stop/10-dieengs <<'EOF'
#!/bin/sh
/usr/local/etc/rc.d/dieengs onestop
EOF
chmod 0755 /usr/local/etc/rc.syshook.d/stop/10-dieengs

install -m 0644 "${APP_DIR}/opnsense/devd/dieengs-usb.conf" /usr/local/etc/devd/dieengs-usb.conf
if [ -f "${APP_DIR}/opnsense/newsyslog/dieengs.conf" ]; then
    install -m 0644 "${APP_DIR}/opnsense/newsyslog/dieengs.conf" /usr/local/etc/newsyslog.conf.d/dieengs.conf
fi
if [ -d /usr/local/opnsense/service/conf/actions.d ]; then
    install -m 0644 "${APP_DIR}/opnsense/actions_dieengs.conf" /usr/local/opnsense/service/conf/actions.d/actions_dieengs.conf
fi
if [ -d /usr/local/opnsense/mvc/app ]; then
    mkdir -p /usr/local/etc/inc/plugins.inc.d \
             /usr/local/opnsense/mvc/app/models/OPNsense/DieEngs/Menu \
             /usr/local/opnsense/mvc/app/models/OPNsense/DieEngs/ACL \
             /usr/local/opnsense/mvc/app/controllers/OPNsense/DieEngs/Api \
             /usr/local/opnsense/mvc/app/controllers/OPNsense/DieEngs/forms \
             /usr/local/opnsense/mvc/app/views/OPNsense/DieEngs
    install -m 0644 "${APP_DIR}/opnsense/plugins.inc.d/dieengs.inc" /usr/local/etc/inc/plugins.inc.d/dieengs.inc
    install -m 0644 "${APP_DIR}/opnsense/mvc/app/models/OPNsense/DieEngs/DieEngs.xml" /usr/local/opnsense/mvc/app/models/OPNsense/DieEngs/DieEngs.xml
    install -m 0644 "${APP_DIR}/opnsense/mvc/app/models/OPNsense/DieEngs/DieEngs.php" /usr/local/opnsense/mvc/app/models/OPNsense/DieEngs/DieEngs.php
    install -m 0644 "${APP_DIR}/opnsense/mvc/app/models/OPNsense/DieEngs/Menu/Menu.xml" /usr/local/opnsense/mvc/app/models/OPNsense/DieEngs/Menu/Menu.xml
    install -m 0644 "${APP_DIR}/opnsense/mvc/app/models/OPNsense/DieEngs/ACL/ACL.xml" /usr/local/opnsense/mvc/app/models/OPNsense/DieEngs/ACL/ACL.xml
    install -m 0644 "${APP_DIR}/opnsense/mvc/app/controllers/OPNsense/DieEngs/IndexController.php" /usr/local/opnsense/mvc/app/controllers/OPNsense/DieEngs/IndexController.php
    install -m 0644 "${APP_DIR}/opnsense/mvc/app/controllers/OPNsense/DieEngs/Api/ServiceController.php" /usr/local/opnsense/mvc/app/controllers/OPNsense/DieEngs/Api/ServiceController.php
    install -m 0644 "${APP_DIR}/opnsense/mvc/app/controllers/OPNsense/DieEngs/Api/SettingsController.php" /usr/local/opnsense/mvc/app/controllers/OPNsense/DieEngs/Api/SettingsController.php
    install -m 0644 "${APP_DIR}/opnsense/mvc/app/controllers/OPNsense/DieEngs/forms/general.xml" /usr/local/opnsense/mvc/app/controllers/OPNsense/DieEngs/forms/general.xml
    install -m 0644 "${APP_DIR}/opnsense/mvc/app/views/OPNsense/DieEngs/index.volt" /usr/local/opnsense/mvc/app/views/OPNsense/DieEngs/index.volt
fi

# Delegate venv bootstrap, verified FreeBSD deps, and service start to the single shared post-install hook
DIEENGS_FREEBSD_PKG_FP="${FREEBSD_PKG_FP}" /bin/sh "${APP_DIR}/opnsense/pkg/post-install.sh"
if service configd status >/dev/null 2>&1; then
    service configd restart >/dev/null 2>&1 || true
fi
