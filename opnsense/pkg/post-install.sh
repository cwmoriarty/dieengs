#!/bin/sh
# Post-install hook for the OPNsense `os-dieengs` package.
# Bootstraps the isolated Python venv under /usr/local/dieengs/.venv without
# mutating OPNsense's system pkg database, configures LAN-only defaults, and starts the service.
set -eu

APP_DIR="/usr/local/dieengs"
CONFIG_DIR="/usr/local/etc/dieengs"
DATA_DIR="${CONFIG_DIR}/data"
SERVICE_USER="dieengs"
SERVICE_GROUP="dieengs"
PORT="${DIEENGS_PORT:-8000}"
BLE_ADAPTER="${DIEENGS_BLE_ADAPTER:-usb:0}"
FREEBSD_PKG_FP="b0170035af3acc5f3f3ae1859dc717101b4e6c1d0a794ad554928ca0cbb2f438"

log() { printf '[os-dieengs] %s\n' "$*"; }
die() { printf '[os-dieengs] ERROR: %s\n' "$*" >&2; exit 1; }

TMP_WORK="$(mktemp -d /tmp/os-dieengs-post.XXXXXX)"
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

# 1. Locate system Python >= 3.11
PYTHON_BIN=""
for candidate in /usr/local/bin/python3.13 /usr/local/bin/python3.12 /usr/local/bin/python3.11 /usr/local/bin/python3; do
    if [ -x "$candidate" ]; then
        if "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
            PYTHON_BIN="$candidate"
            break
        fi
    fi
done
if [ -z "$PYTHON_BIN" ]; then
    die "Python 3.11+ was not found in /usr/local/bin."
fi

PY_MM="$("$PYTHON_BIN" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
PY_DIGITS="$("$PYTHON_BIN" -c 'import sys; print(f"{sys.version_info.major}{sys.version_info.minor}")')"

# 2. Create isolated venv inheriting OPNsense system packages (cryptography, yaml, cffi)
VENV_DIR="${APP_DIR}/.venv"
if [ ! -x "${VENV_DIR}/bin/python" ]; then
    log "Creating isolated Python ${PY_MM} venv at ${VENV_DIR}..."
    "$PYTHON_BIN" -m venv --system-site-packages "${VENV_DIR}"
fi
VENV_PY="${VENV_DIR}/bin/python"
VENV_SITE="$("${VENV_PY}" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"

if ! "${VENV_PY}" -m pip --version >/dev/null 2>&1; then
    if ! "${VENV_PY}" -m ensurepip --upgrade >/dev/null 2>&1; then
        GET_PIP="${TMP_WORK}/get-pip.py"
        download_file "https://bootstrap.pypa.io/get-pip.py" "${GET_PIP}"
        "${VENV_PY}" "${GET_PIP}" --no-warn-script-location
    fi
fi

# 3. Extract missing FreeBSD compiled binary packages into venv (read-only pkg fetch)
fetch_freebsd_into_venv() {
    _branch="$1"
    shift
    _pkgs="$*"
    _repos="${TMP_WORK}/pkg-repos-${_branch}"
    _cache="${TMP_WORK}/pkg-cache-${_branch}"
    _db="${TMP_WORK}/pkg-db-${_branch}"
    mkdir -p "${_repos}" "${_cache}" "${_db}"
    _fp_dir="/usr/share/keys/pkg"
    if [ ! -d "${_fp_dir}/trusted" ]; then
        _fp_dir="${TMP_WORK}/freebsd-keys"
        mkdir -p "${_fp_dir}/trusted" "${_fp_dir}/revoked"
        cat > "${_fp_dir}/trusted/pkg.freebsd.org.2013102301" <<EOF
function: "sha256"
fingerprint: "${FREEBSD_PKG_FP}"
EOF
    fi
    cat > "${_repos}/FreeBSD.conf" <<EOF
FreeBSD: {
  url: "pkg+https://pkg.freebsd.org/\${ABI}/${_branch}",
  mirror_type: "srv",
  signature_type: "fingerprints",
  fingerprints: "${_fp_dir}",
  enabled: yes
}
EOF
    pkg -o REPOS_DIR="${_repos}" -o PKG_DBDIR="${_db}" update -q -r FreeBSD
    # shellcheck disable=SC2086
    pkg -o REPOS_DIR="${_repos}" -o PKG_DBDIR="${_db}" fetch -y -r FreeBSD -o "${_cache}" ${_pkgs}
    _found=0
    for _pkgfile in "${_cache}"/All/*.pkg "${_cache}"/All/*.txz; do
        if [ -f "${_pkgfile}" ]; then
            _found=1
            _ext="${TMP_WORK}/extract"
            rm -rf "${_ext}"
            mkdir -p "${_ext}"
            tar -xf "${_pkgfile}" -C "${_ext}"
            if [ -d "${_ext}/usr/local/lib/python${PY_MM}/site-packages" ]; then
                cp -R "${_ext}/usr/local/lib/python${PY_MM}/site-packages/." "${VENV_SITE}/"
            fi
        fi
    done
    [ "${_found}" -eq 1 ]
}

MISSING_COMPILED=""
if ! "${VENV_PY}" -c 'import pydantic_core, pydantic' >/dev/null 2>&1; then
    MISSING_COMPILED="${MISSING_COMPILED} py${PY_DIGITS}-pydantic2 py${PY_DIGITS}-pydantic-core"
fi
if ! "${VENV_PY}" -c 'import yaml' >/dev/null 2>&1; then
    MISSING_COMPILED="${MISSING_COMPILED} py${PY_DIGITS}-yaml"
fi
if ! "${VENV_PY}" -c 'import cryptography' >/dev/null 2>&1; then
    MISSING_COMPILED="${MISSING_COMPILED} py${PY_DIGITS}-cryptography"
fi

if [ -n "${MISSING_COMPILED}" ]; then
    log "Fetching FreeBSD binary packages into venv:${MISSING_COMPILED}"
    # shellcheck disable=SC2086
    if ! fetch_freebsd_into_venv quarterly ${MISSING_COMPILED}; then
        # shellcheck disable=SC2086
        fetch_freebsd_into_venv latest ${MISSING_COMPILED} || die "Could not fetch:${MISSING_COMPILED}"
    fi
fi

if ! "${VENV_PY}" -c 'import orjson' >/dev/null 2>&1; then
    fetch_freebsd_into_venv quarterly "py${PY_DIGITS}-orjson" >/dev/null 2>&1 || true
fi

# 4. Pin binary packages in constraints.txt and install pure-Python deps + Bumble
CONSTRAINTS_FILE="${TMP_WORK}/constraints.txt"
"${VENV_PY}" -c "
import importlib.metadata as m
lines = []
for pkg in ('pydantic', 'pydantic-core', 'PyYAML', 'cryptography', 'cffi', 'orjson'):
    try:
        lines.append(f'{pkg}=={m.version(pkg)}')
    except m.PackageNotFoundError:
        pass
open('${CONSTRAINTS_FILE}', 'w', encoding='utf-8').write('\n'.join(lines) + ('\n' if lines else ''))
"

log "Installing DieEngs pure-Python runtime and Bumble BLE stack..."
"${VENV_PY}" -m pip install --quiet --disable-pip-version-check -c "${CONSTRAINTS_FILE}" \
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

"${VENV_PY}" -m pip install --quiet --disable-pip-version-check --no-deps "bumble>=0.0.210,<1.0"
"${VENV_PY}" -m pip install --quiet --disable-pip-version-check --no-deps "zeroconf>=0.136.0,<1.0" >/dev/null 2>&1 || true

if "${VENV_PY}" -c 'import orjson, cryptography' >/dev/null 2>&1; then
    "${VENV_PY}" -m pip install --quiet --disable-pip-version-check -c "${CONSTRAINTS_FILE}" --no-deps \
        "bleak>=0.22.0,<4.0" \
        "bleak-retry-connector>=4.0.0,<6.0" \
        "aiocoap>=0.4.5,<1.0" \
        "aiohappyeyeballs>=2.3.0,<3.0" \
        "async-interrupt>=1.1.1,<2.0" \
        "chacha20poly1305>=0.0.3,<0.0.4" \
        "chacha20poly1305-reuseable>=0.12.1,<1.0" \
        "aiohomekit>=3.2.0,<5.0" >/dev/null 2>&1 || true
fi

"${VENV_PY}" -m pip install --quiet --disable-pip-version-check --no-deps --no-build-isolation "${APP_DIR}"

# 5. Service user/group (dedicated dieengs group, NOT operator), root-owned env, user-owned data dir
if ! pw groupshow "${SERVICE_GROUP}" >/dev/null 2>&1; then
    pw groupadd "${SERVICE_GROUP}"
fi
if ! pw usershow "${SERVICE_USER}" >/dev/null 2>&1; then
    pw useradd "${SERVICE_USER}" -c "DieEngs BLE Bridge" -d /nonexistent -s /usr/sbin/nologin -g "${SERVICE_GROUP}"
else
    pw usermod "${SERVICE_USER}" -g "${SERVICE_GROUP}" >/dev/null 2>&1 || true
fi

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
mkdir -p "${CONFIG_DIR}" "${DATA_DIR}/custom_drivers" /etc/rc.conf.d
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
if [ ! -f "${ENV_FILE}" ]; then
    API_TOKEN="${DIEENGS_API_KEY:-$("${VENV_PY}" -c 'import secrets; print(secrets.token_urlsafe(36))')}"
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
    _env_host="$(awk -F= '/^DIEENGS_HOST=/{sub(/^[^=]*=/,""); print; exit}' "${ENV_FILE}" 2>/dev/null || true)"
    _env_port="$(awk -F= '/^DIEENGS_PORT=/{sub(/^[^=]*=/,""); print; exit}' "${ENV_FILE}" 2>/dev/null || true)"
    LAN_IP="${_env_host:-${LAN_IP}}"
    PORT="${_env_port:-${PORT}}"
fi
chown root:"${SERVICE_GROUP}" "${ENV_FILE}"
chmod 0640 "${ENV_FILE}"

if [ ! -f /etc/rc.conf.d/dieengs ]; then
    cat > /etc/rc.conf.d/dieengs <<EOF
dieengs_enable="YES"
dieengs_user="${SERVICE_USER}"
dieengs_group="${SERVICE_GROUP}"
dieengs_app_dir="${APP_DIR}"
dieengs_env_file="${ENV_FILE}"
EOF
fi

ln -sf "${VENV_DIR}/bin/dieengs" /usr/local/bin/dieengs
rm -f /tmp/opnsense_menu_cache.xml /tmp/opnsense_acl_cache.json
service devd restart >/dev/null 2>&1 || true
# Do not restart configd inside a pkg hook: OPNsense's Web UI runs pkg under configd.
if [ -f /conf/config.xml ] && grep -q '<dieengs>' /conf/config.xml 2>/dev/null && [ -f "${APP_DIR}/opnsense/sync-config.py" ]; then
    "${VENV_PY}" "${APP_DIR}/opnsense/sync-config.py" >/dev/null 2>&1 || true
else
    /usr/local/etc/rc.d/dieengs restart >/dev/null 2>&1 || true
fi

log "Installed! Open http://${LAN_IP}:${PORT} or OPNsense Services > DieEngs BLE Bridge."
log "API token and settings are in ${ENV_FILE} (root:${SERVICE_GROUP} 0640)."
