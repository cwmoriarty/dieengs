#!/bin/sh
# One-line installer for DieEngs BLE Bridge on OPNsense (FreeBSD).
#
# Run directly on OPNsense via SSH (as root):
#   fetch -o - https://raw.githubusercontent.com/cwmoriarty/dieengs/main/opnsense/install.sh | sh
#
# Optional environment overrides:
#   DIEENGS_API_KEY="my-secret-token"  (auto-generated if omitted)
#   DIEENGS_HOST="192.168.1.1"         (auto-detected OPNsense LAN IP if omitted)
#   DIEENGS_PORT="8000"
#   DIEENGS_BLE_ADAPTER="usb:0"        (or usb:VID:PID)
#   DIEENGS_REPO_REF="main"
#
# Flags:
#   --update     Update code and venv without overwriting /usr/local/etc/dieengs/
#   --uninstall  Stop and remove DieEngs service and files (keeps /usr/local/etc/dieengs/)
set -eu

REPO_URL="${DIEENGS_REPO_URL:-https://github.com/cwmoriarty/dieengs}"
REPO_REF="${DIEENGS_REPO_REF:-main}"
APP_DIR="${DIEENGS_APP_DIR:-/usr/local/dieengs}"
CONFIG_DIR="${DIEENGS_CONFIG_DIR:-/usr/local/etc/dieengs}"
DATA_DIR="${CONFIG_DIR}/data"
SERVICE_USER="${DIEENGS_USER:-dieengs}"
SERVICE_GROUP="dieengs"
PORT="${DIEENGS_PORT:-8000}"
BLE_ADAPTER="${DIEENGS_BLE_ADAPTER:-usb:0}"
FREEBSD_PKG_FP="b0170035af3acc5f3f3ae1859dc717101b4e6c1d0a794ad554928ca0cbb2f438"
UPDATE_ONLY=0
UNINSTALL=0

for arg in "$@"; do
    case "$arg" in
        --update) UPDATE_ONLY=1 ;;
        --uninstall) UNINSTALL=1 ;;
        -h|--help)
            echo "Usage: sh install.sh [--update | --uninstall]"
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

if [ "$UNINSTALL" -eq 1 ]; then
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
cleanup() { rm -rf "${TMP_WORK}"; }
trap cleanup EXIT INT TERM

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

# 1. Locate system Python >= 3.11 for bootstrapping
BOOTSTRAP_PY=""
for candidate in /usr/local/bin/python3.13 /usr/local/bin/python3.12 /usr/local/bin/python3.11 /usr/local/bin/python3; do
    if [ -x "$candidate" ]; then
        if "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
            BOOTSTRAP_PY="$candidate"
            break
        fi
    fi
done
if [ -z "$BOOTSTRAP_PY" ]; then
    die "Python 3.11+ was not found in /usr/local/bin."
fi

# 2. Obtain DieEngs source tree (local checkout if present, otherwise GitHub tarball)
SRC_DIR=""
SCRIPT_DIR=""
if [ -f "$0" ]; then
    SCRIPT_DIR="$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)"
fi
if [ -n "$SCRIPT_DIR" ] && [ -f "${SCRIPT_DIR}/../pyproject.toml" ]; then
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

# 3. Copy source tree into /usr/local/dieengs (preserving .venv on --update)
mkdir -p "${APP_DIR}"
for item in app.py cli.py config.py pyproject.toml devices.yaml devices.example.yaml api core drivers mqtt ui opnsense; do
    if [ -e "${SRC_DIR}/${item}" ]; then
        rm -rf "${APP_DIR:?}/${item}"
        cp -R "${SRC_DIR}/${item}" "${APP_DIR}/${item}"
    fi
done

# 4. Select Python matching FreeBSD's precompiled binary flavor (extracting a private
#    python3XX runtime under ${APP_DIR}/.runtime if OPNsense ships a different Python)
FREEBSD_ABI="$(pkg config ABI 2>/dev/null || true)"
FETCH_HELPER="${APP_DIR}/opnsense/pkg/fetch-freebsd-deps.py"
CAT_CACHE="${TMP_WORK}/freebsd-catalog"
RUNTIME_DIR="${APP_DIR}/.runtime"
PYTHON_BIN=""
USE_PRIVATE_RUNTIME=0

if [ -n "${FREEBSD_ABI}" ] && [ -f "${FETCH_HELPER}" ]; then
    log "Detecting matching FreeBSD binary Python flavor for ${FREEBSD_ABI}..."
    FREEBSD_FLAVORS="$("${BOOTSTRAP_PY}" "${FETCH_HELPER}" --abi "${FREEBSD_ABI}" --cache-dir "${CAT_CACHE}" --trusted-fingerprint "${FREEBSD_PKG_FP}" --detect-flavors 2>/dev/null || true)"
    # shellcheck disable=SC2086
    for _flv in ${FREEBSD_FLAVORS}; do
        _mm="$(printf '%s' "${_flv}" | sed 's/^3/3./')"
        if [ -x "/usr/local/bin/python${_mm}" ]; then
            PYTHON_BIN="/usr/local/bin/python${_mm}"
            log "Selected system Python ${_mm} (matches FreeBSD ${FREEBSD_ABI} binary packages)."
            break
        fi
    done
    if [ -z "${PYTHON_BIN}" ] && [ -n "${FREEBSD_FLAVORS}" ]; then
        _primary_flv="$(printf '%s' "${FREEBSD_FLAVORS}" | awk '{print $1}')"
        _primary_mm="$(printf '%s' "${_primary_flv}" | sed 's/^3/3./')"
        _rt_py="${RUNTIME_DIR}/usr/local/bin/python${_primary_mm}"
        if [ ! -x "${_rt_py}" ]; then
            log "System Python does not match FreeBSD binary flavor py${_primary_flv}; installing isolated runtime..."
            "${BOOTSTRAP_PY}" "${FETCH_HELPER}" \
                --abi "${FREEBSD_ABI}" \
                --cache-dir "${CAT_CACHE}" \
                --trusted-fingerprint "${FREEBSD_PKG_FP}" \
                --install-runtime "python${_primary_flv}" \
                --runtime-dir "${RUNTIME_DIR}" || die "Could not install private python${_primary_flv} runtime."
        fi
        if [ -x "${_rt_py}" ]; then
            PYTHON_BIN="${_rt_py}"
            USE_PRIVATE_RUNTIME=1
            export LD_LIBRARY_PATH="${RUNTIME_DIR}/usr/local/lib${LD_LIBRARY_PATH:+:${LD_LIBRARY_PATH}}"
            log "Selected isolated Python ${_primary_mm} runtime (${RUNTIME_DIR})."
        fi
    fi
fi
if [ -z "${PYTHON_BIN}" ]; then
    PYTHON_BIN="${BOOTSTRAP_PY}"
fi
if [ "${USE_PRIVATE_RUNTIME}" -eq 0 ] && [ -d "${RUNTIME_DIR}" ]; then
    rm -rf "${RUNTIME_DIR}"
fi

PY_MM="$("$PYTHON_BIN" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
PY_DIGITS="$("$PYTHON_BIN" -c 'import sys; print(f"{sys.version_info.major}{sys.version_info.minor}")')"
log "Using Python ${PY_MM} (${PYTHON_BIN})"

# Create isolated venv (recreate if an older install used a different Python minor version)
VENV_DIR="${APP_DIR}/.venv"
if [ -x "${VENV_DIR}/bin/python" ]; then
    _existing_mm="$("${VENV_DIR}/bin/python" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null || true)"
    if [ "${_existing_mm}" != "${PY_MM}" ]; then
        log "Rebuilding venv from Python ${_existing_mm:-unknown} to Python ${PY_MM}..."
        rm -rf "${VENV_DIR}"
    fi
fi
if [ ! -x "${VENV_DIR}/bin/python" ]; then
    log "Creating isolated Python ${PY_MM} venv at ${VENV_DIR}..."
    if [ "${USE_PRIVATE_RUNTIME}" -eq 1 ]; then
        PYTHONHOME="${RUNTIME_DIR}/usr/local" "$PYTHON_BIN" -m venv "${VENV_DIR}"
    else
        "$PYTHON_BIN" -m venv --system-site-packages "${VENV_DIR}"
    fi
fi

VENV_PY="${VENV_DIR}/bin/python"
VENV_SITE="$("${VENV_PY}" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"

# Ensure pip exists inside the venv (never modifying system Python)
if ! "${VENV_PY}" -m pip --version >/dev/null 2>&1; then
    log "Bootstrapping pip inside ${VENV_DIR}..."
    if ! "${VENV_PY}" -m ensurepip --upgrade >/dev/null 2>&1; then
        GET_PIP="${TMP_WORK}/get-pip.py"
        download_file "https://bootstrap.pypa.io/get-pip.py" "${GET_PIP}"
        "${VENV_PY}" "${GET_PIP}" --no-warn-script-location
    fi
fi

# 5. Fetch FreeBSD ABI-matched binary wheels (pydantic_core / yaml / cryptography / cffi / orjson)
#    into the venv via fast cryptographically verified catalog (~2s) WITHOUT touching OPNsense's pkg DB.
REQ_ARGS=""
if ! "${VENV_PY}" -c 'import pydantic_core, pydantic' >/dev/null 2>&1; then
    REQ_ARGS="${REQ_ARGS} --require py${PY_DIGITS}-pydantic2 --require py${PY_DIGITS}-pydantic-core"
fi
if ! "${VENV_PY}" -c 'import yaml' >/dev/null 2>&1; then
    REQ_ARGS="${REQ_ARGS} --require py${PY_DIGITS}-pyyaml|py${PY_DIGITS}-yaml"
fi
if ! "${VENV_PY}" -c 'import cryptography' >/dev/null 2>&1; then
    REQ_ARGS="${REQ_ARGS} --require py${PY_DIGITS}-cryptography"
fi
if ! "${VENV_PY}" -c 'import cffi' >/dev/null 2>&1; then
    REQ_ARGS="${REQ_ARGS} --require py${PY_DIGITS}-cffi --optional py${PY_DIGITS}-pycparser"
fi
OPT_ARGS=""
if ! "${VENV_PY}" -c 'import orjson' >/dev/null 2>&1; then
    OPT_ARGS="${OPT_ARGS} --optional py${PY_DIGITS}-orjson"
fi
if ! "${VENV_PY}" -c 'import zeroconf' >/dev/null 2>&1; then
    OPT_ARGS="${OPT_ARGS} --optional py${PY_DIGITS}-zeroconf"
fi

if [ -n "${REQ_ARGS}" ] || [ -n "${OPT_ARGS}" ]; then
    [ -n "${FREEBSD_ABI}" ] || die "Could not determine FreeBSD ABI via 'pkg config ABI'."
    log "Extracting verified FreeBSD binary packages for Python ${PY_MM}..."
    # shellcheck disable=SC2086
    "${BOOTSTRAP_PY}" "${FETCH_HELPER}" \
        --abi "${FREEBSD_ABI}" \
        --cache-dir "${CAT_CACHE}" \
        --trusted-fingerprint "${FREEBSD_PKG_FP}" \
        --py-mm "${PY_MM}" \
        --target-site "${VENV_SITE}" \
        ${REQ_ARGS} ${OPT_ARGS} || die "Could not fetch compiled FreeBSD packages for Python ${PY_MM}."
fi

# 6. Pin FreeBSD binary packages in constraints.txt so pip never tries to compile Rust/C extensions
CONSTRAINTS_FILE="${TMP_WORK}/constraints.txt"
"${VENV_PY}" -c "
import importlib.metadata as m
lines = []
for pkg in ('pydantic', 'pydantic-core', 'PyYAML', 'cryptography', 'cffi', 'orjson', 'zeroconf'):
    try:
        lines.append(f'{pkg}=={m.version(pkg)}')
    except m.PackageNotFoundError:
        pass
open('${CONSTRAINTS_FILE}', 'w', encoding='utf-8').write('\n'.join(lines) + ('\n' if lines else ''))
"

# Install pure-Python dependencies + Bumble USB BLE stack into the venv
# (--no-deps on bumble skips C-compiled libusb-package; FreeBSD ships /usr/lib/libusb.so in base)
log "Installing DieEngs pure-Python runtime and Bumble BLE stack..."
"${VENV_PY}" -m pip install --quiet --disable-pip-version-check --only-binary=:all: -c "${CONSTRAINTS_FILE}" \
    "setuptools>=68.0,<82.0" \
    "typing-extensions>=4.12.0,<5.0" \
    "annotated-types>=0.6.0,<1.0" \
    "fastapi>=0.115.0,<1.0" \
    "uvicorn>=0.32.0,<1.0" \
    "aiomqtt>=2.3.0,<3.0" \
    "segno>=1.6.1,<2.0" \
    "ifaddr>=0.2.0,<1.0" \
    "click>=8.1.3,<9.0" \
    "platformdirs>=3.10.0,<5.0" \
    "prompt-toolkit>=3.0.16,<4.0" \
    "pyee>=13.0.0,<15.0" \
    "websockets>=14.0,<17.0" \
    "pyserial>=3.5,<4.0" \
    "pyserial-asyncio>=0.5,<1.0" \
    "libusb1>=3.0.0,<4.0" \
    "pyusb>=1.2.1,<2.0"

"${VENV_PY}" -m pip install --quiet --disable-pip-version-check --only-binary=:all: --no-deps "bumble>=0.0.210,<1.0"

# Optional: install aiohomekit + pure-Python bleak shim deps when orjson is available (Schlage Sense HAP-BLE)
if "${VENV_PY}" -c 'import orjson, cryptography' >/dev/null 2>&1; then
    log "Enabling native HomeKit BLE (Schlage Sense) via Bumble Bleak shim..."
    "${VENV_PY}" -m pip install --quiet --disable-pip-version-check -c "${CONSTRAINTS_FILE}" --no-deps --no-build-isolation \
        "bleak>=0.22.0,<4.0" \
        "bleak-retry-connector>=4.0.0,<6.0" \
        "aiocoap>=0.4.5,<1.0" \
        "aiohappyeyeballs>=2.3.0,<3.0" \
        "async-interrupt>=1.1.1,<2.0" \
        "chacha20poly1305>=0.0.3,<0.0.4" \
        "chacha20poly1305-reuseable>=0.12.1,<1.0" \
        "aiohomekit>=3.2.0,<5.0" >/dev/null 2>&1 || \
        log "Note: optional HomeKit BLE install skipped (standard BLE drivers remain active)."
fi

# Install DieEngs package entrypoints into the venv without pulling Linux-only bleak/aiohomekit
"${VENV_PY}" -m pip install --quiet --disable-pip-version-check --no-deps --no-build-isolation "${APP_DIR}"

log "Verifying Python imports (FastAPI, Pydantic, YAML, Bumble, libusb1)..."
"${VENV_PY}" -c "
import fastapi, uvicorn, pydantic, yaml, bumble, usb1
import app, cli
from core.bumble_backend import BumbleBLEBackend
print('Imports verified OK')
"

# 7. Create dedicated unprivileged service user and group (NOT operator)
if ! pw groupshow "${SERVICE_GROUP}" >/dev/null 2>&1; then
    pw groupadd "${SERVICE_GROUP}"
fi
if ! pw usershow "${SERVICE_USER}" >/dev/null 2>&1; then
    log "Creating unprivileged user '${SERVICE_USER}' (group ${SERVICE_GROUP})..."
    pw useradd "${SERVICE_USER}" -c "DieEngs BLE Bridge" -d /nonexistent -s /usr/sbin/nologin -g "${SERVICE_GROUP}"
else
    pw usermod "${SERVICE_USER}" -g "${SERVICE_GROUP}" >/dev/null 2>&1 || true
fi

# 8. Detect OPNsense LAN IPv4 so DieEngs binds to LAN only (never WAN)
detect_lan_ip() {
    if [ -n "${DIEENGS_HOST:-}" ]; then
        printf '%s\n' "${DIEENGS_HOST}"
        return
    fi
    _xml_ip="$("${VENV_PY}" -c "
import xml.etree.ElementTree as ET, ipaddress
try:
    root = ET.parse('/conf/config.xml').getroot()
    ip = (root.findtext('./interfaces/lan/ipaddr') or '').strip()
    if ip:
        ipaddress.IPv4Address(ip)
        print(ip)
except Exception:
    pass
" 2>/dev/null || true)"
    if [ -n "${_xml_ip}" ]; then
        printf '%s\n' "${_xml_ip}"
        return
    fi
    _if_ip="$(ifconfig 2>/dev/null | awk '/inet / {print $2}' | grep -E '^(10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[0-1])\.)' | head -n1 || true)"
    if [ -n "${_if_ip}" ]; then
        printf '%s\n' "${_if_ip}"
        return
    fi
    printf '127.0.0.1\n'
}

LAN_IP="$(detect_lan_ip)"

# 9. Provision persistent config in /usr/local/etc/dieengs (root-owned env, user-owned data dir)
mkdir -p "${CONFIG_DIR}" "${DATA_DIR}/custom_drivers"
chown root:"${SERVICE_GROUP}" "${CONFIG_DIR}"
chmod 0750 "${CONFIG_DIR}"
chown -R "${SERVICE_USER}:${SERVICE_GROUP}" "${DATA_DIR}"
chmod 0700 "${DATA_DIR}"

if [ ! -f "${DATA_DIR}/devices.yaml" ]; then
    if [ -f "${CONFIG_DIR}/devices.yaml" ]; then
        mv "${CONFIG_DIR}/devices.yaml" "${DATA_DIR}/devices.yaml"
    elif [ -f "${APP_DIR}/devices.yaml" ]; then
        cp "${APP_DIR}/devices.yaml" "${DATA_DIR}/devices.yaml"
    else
        printf 'devices: {}\n' > "${DATA_DIR}/devices.yaml"
    fi
    chown "${SERVICE_USER}:${SERVICE_GROUP}" "${DATA_DIR}/devices.yaml"
    chmod 0600 "${DATA_DIR}/devices.yaml"
fi

ENV_FILE="${CONFIG_DIR}/dieengs.env"
API_TOKEN=""
if [ ! -f "${ENV_FILE}" ] && [ "$UPDATE_ONLY" -eq 0 ]; then
    if [ -n "${DIEENGS_API_KEY:-}" ]; then
        API_TOKEN="${DIEENGS_API_KEY}"
    else
        API_TOKEN="$("${VENV_PY}" -c 'import secrets; print(secrets.token_urlsafe(36))')"
    fi
    umask 037
    cat > "${ENV_FILE}" <<EOF
# DieEngs BLE Bridge configuration (OPNsense / FreeBSD)
DIEENGS_HOST=${LAN_IP}
DIEENGS_PORT=${PORT}
DIEENGS_API_KEY=${API_TOKEN}
DIEENGS_BLE_BACKEND=bumble
DIEENGS_BLE_ADAPTER=${BLE_ADAPTER}
DIEENGS_DEVICES_FILE=${DATA_DIR}/devices.yaml
DIEENGS_EXTRA_DRIVERS_DIR=${DATA_DIR}/custom_drivers
DIEENGS_LOG_LEVEL=INFO
EOF
    umask 022
else
    API_TOKEN="$(awk -F= '/^DIEENGS_API_KEY=/{sub(/^[^=]*=/,""); print; exit}' "${ENV_FILE}" 2>/dev/null || true)"
    _env_host="$(awk -F= '/^DIEENGS_HOST=/{sub(/^[^=]*=/,""); print; exit}' "${ENV_FILE}" 2>/dev/null || true)"
    _env_port="$(awk -F= '/^DIEENGS_PORT=/{sub(/^[^=]*=/,""); print; exit}' "${ENV_FILE}" 2>/dev/null || true)"
    LAN_IP="${_env_host:-${LAN_IP}}"
    PORT="${_env_port:-${PORT}}"
fi
if [ -f "${ENV_FILE}" ]; then
    chown root:"${SERVICE_GROUP}" "${ENV_FILE}"
    chmod 0640 "${ENV_FILE}"
fi

chown -R root:wheel "${APP_DIR}"
chmod -R a+rX "${APP_DIR}"

# 10. Install FreeBSD rc.d daemon, OPNsense boot syshooks, devd USB rule, configd action, CLI link
install -m 0755 "${APP_DIR}/opnsense/rc.d/dieengs" /usr/local/etc/rc.d/dieengs
mkdir -p /etc/rc.conf.d /usr/local/etc/rc.syshook.d/start /usr/local/etc/rc.syshook.d/stop /usr/local/etc/devd /usr/local/etc/newsyslog.conf.d
cat > /etc/rc.conf.d/dieengs <<EOF
dieengs_enable="YES"
dieengs_user="${SERVICE_USER}"
dieengs_group="${SERVICE_GROUP}"
dieengs_app_dir="${APP_DIR}"
dieengs_env_file="${ENV_FILE}"
EOF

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
service devd restart >/dev/null 2>&1 || true

if [ -d /usr/local/opnsense/service/conf/actions.d ]; then
    install -m 0644 "${APP_DIR}/opnsense/actions_dieengs.conf" /usr/local/opnsense/service/conf/actions.d/actions_dieengs.conf
    if service configd status >/dev/null 2>&1; then
        service configd restart >/dev/null 2>&1 || true
    fi
fi

# Install OPNsense Web GUI integration (Services > DieEngs + Diagnostics > Services widget)
if [ -d /usr/local/opnsense/mvc/app ]; then
    log "Installing OPNsense Services > DieEngs Web GUI page..."
    mkdir -p /usr/local/etc/inc/plugins.inc.d \
             /usr/local/opnsense/mvc/app/models/OPNsense/DieEngs/Menu \
             /usr/local/opnsense/mvc/app/models/OPNsense/DieEngs/ACL \
             /usr/local/opnsense/mvc/app/controllers/OPNsense/DieEngs/Api \
             /usr/local/opnsense/mvc/app/controllers/OPNsense/DieEngs/forms \
             /usr/local/opnsense/mvc/app/views/OPNsense/DieEngs
    install -m 0644 "${APP_DIR}/opnsense/plugins.inc.d/dieengs.inc" \
        /usr/local/etc/inc/plugins.inc.d/dieengs.inc
    install -m 0644 "${APP_DIR}/opnsense/mvc/app/models/OPNsense/DieEngs/DieEngs.xml" \
        /usr/local/opnsense/mvc/app/models/OPNsense/DieEngs/DieEngs.xml
    install -m 0644 "${APP_DIR}/opnsense/mvc/app/models/OPNsense/DieEngs/DieEngs.php" \
        /usr/local/opnsense/mvc/app/models/OPNsense/DieEngs/DieEngs.php
    install -m 0644 "${APP_DIR}/opnsense/mvc/app/models/OPNsense/DieEngs/Menu/Menu.xml" \
        /usr/local/opnsense/mvc/app/models/OPNsense/DieEngs/Menu/Menu.xml
    install -m 0644 "${APP_DIR}/opnsense/mvc/app/models/OPNsense/DieEngs/ACL/ACL.xml" \
        /usr/local/opnsense/mvc/app/models/OPNsense/DieEngs/ACL/ACL.xml
    install -m 0644 "${APP_DIR}/opnsense/mvc/app/controllers/OPNsense/DieEngs/IndexController.php" \
        /usr/local/opnsense/mvc/app/controllers/OPNsense/DieEngs/IndexController.php
    install -m 0644 "${APP_DIR}/opnsense/mvc/app/controllers/OPNsense/DieEngs/Api/ServiceController.php" \
        /usr/local/opnsense/mvc/app/controllers/OPNsense/DieEngs/Api/ServiceController.php
    install -m 0644 "${APP_DIR}/opnsense/mvc/app/controllers/OPNsense/DieEngs/Api/SettingsController.php" \
        /usr/local/opnsense/mvc/app/controllers/OPNsense/DieEngs/Api/SettingsController.php
    install -m 0644 "${APP_DIR}/opnsense/mvc/app/controllers/OPNsense/DieEngs/forms/general.xml" \
        /usr/local/opnsense/mvc/app/controllers/OPNsense/DieEngs/forms/general.xml
    install -m 0644 "${APP_DIR}/opnsense/mvc/app/views/OPNsense/DieEngs/index.volt" \
        /usr/local/opnsense/mvc/app/views/OPNsense/DieEngs/index.volt
    rm -f /tmp/opnsense_menu_cache.xml /tmp/opnsense_acl_cache.json
fi

rm -f /usr/local/bin/dieengs
cat > /usr/local/bin/dieengs <<EOF
#!/bin/sh
if [ -d "${APP_DIR}/.runtime/usr/local/lib" ]; then
    export LD_LIBRARY_PATH="${APP_DIR}/.runtime/usr/local/lib\${LD_LIBRARY_PATH:+:\${LD_LIBRARY_PATH}}"
fi
exec "${VENV_DIR}/bin/dieengs" "\$@"
EOF
chmod 0755 /usr/local/bin/dieengs

# 11. Start service and verify /health
log "Starting DieEngs service..."
/usr/local/etc/rc.d/dieengs onerestart

HEALTH_URL="http://${LAN_IP}:${PORT}/health"
READY=0
for _i in 1 2 3 4 5 6 7 8 9 10; do
    if command -v fetch >/dev/null 2>&1; then
        if fetch -q -o /dev/null "${HEALTH_URL}" 2>/dev/null; then
            READY=1
            break
        fi
    elif command -v curl >/dev/null 2>&1; then
        if curl -fsS "${HEALTH_URL}" >/dev/null 2>&1; then
            READY=1
            break
        fi
    fi
    sleep 1
done

BASE_URL="http://${LAN_IP}:${PORT}"
echo ""
echo "=================================================================="
if [ "${READY}" -eq 1 ]; then
    echo "DieEngs is running on OPNsense at: ${BASE_URL}"
else
    echo "DieEngs service installed (check /var/log/dieengs.log if not yet listening)"
fi
echo "=================================================================="
echo "Config file : ${ENV_FILE} (root:${SERVICE_GROUP} 0640)"
echo "Devices YAML: ${DATA_DIR}/devices.yaml"
echo "BLE backend : bumble (${BLE_ADAPTER})"
echo "Service     : service dieengs status | restart  (or: configctl dieengs status)"
echo "Diagnostics : dieengs doctor"
echo ""
if [ -n "${API_TOKEN}" ]; then
    echo "Scan nearby BLE devices right now:"
    echo "  curl -H \"Authorization: Bearer ${API_TOKEN}\" \"${BASE_URL}/scan?timeout=5\""
    echo ""
    DIEENGS_ENV_FILE="${ENV_FILE}" /usr/local/bin/dieengs qr --url "${BASE_URL}" --include-token || true
else
    DIEENGS_ENV_FILE="${ENV_FILE}" /usr/local/bin/dieengs qr --url "${BASE_URL}" || true
fi
echo ""
echo "Notes for OPNsense:"
echo "  1. Plug in a USB Bluetooth dongle (no ng_ubt kernel driver needed; Bumble uses libusb)."
echo "     Check adapters with: usbconfig list"
echo "     To pick a specific dongle, set DIEENGS_BLE_ADAPTER=usb:VID:PID in ${ENV_FILE}."
echo "  2. DieEngs binds only to your LAN IP (${LAN_IP}), never WAN."
echo "     If your LAN firewall rules restrict access to 'This Firewall', add a LAN pass rule for TCP ${PORT}."
