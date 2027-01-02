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

# 1. Locate system Python >= 3.11, preferring the flavor that matches FreeBSD's
#    precompiled pydantic-core packages for this ABI (e.g. py312 on FreeBSD 15, py311 on FreeBSD 14).
#    If OPNsense ships a newer Python (e.g. 3.13) than FreeBSD's binary flavor (e.g. 3.12),
#    extract a verified private python3XX runtime under ${APP_DIR}/.runtime without touching pkg DB.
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

# 2. Create isolated venv (recreate if an older install used a different Python minor version)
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

if ! "${VENV_PY}" -m pip --version >/dev/null 2>&1; then
    if ! "${VENV_PY}" -m ensurepip --upgrade >/dev/null 2>&1; then
        GET_PIP="${TMP_WORK}/get-pip.py"
        download_file "https://bootstrap.pypa.io/get-pip.py" "${GET_PIP}"
        "${VENV_PY}" "${GET_PIP}" --no-warn-script-location
    fi
fi

# 3. Extract missing FreeBSD compiled binary packages into venv via verified fast catalog (~2s)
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

# 4. Pin binary packages in constraints.txt and install pure-Python deps + Bumble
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

log "Installing DieEngs pinned pure-Python runtime and Bumble BLE stack..."
LOCK_CORE="${APP_DIR}/opnsense/requirements-lock.txt"
LOCK_HK="${APP_DIR}/opnsense/requirements-homekit-lock.txt"
if [ -f "${LOCK_CORE}" ]; then
    "${VENV_PY}" -m pip install --quiet --disable-pip-version-check \
        --no-deps --only-binary=:all: -r "${LOCK_CORE}"
else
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
        "pyee>=13.0.0,<14.0" \
        "websockets>=14.0,<17.0" \
        "pyserial>=3.5,<4.0" \
        "pyserial-asyncio>=0.5,<1.0" \
        "libusb1>=3.0.0,<4.0" \
        "pyusb>=1.2.1,<2.0"
    "${VENV_PY}" -m pip install --quiet --disable-pip-version-check --only-binary=:all: --no-deps "bumble>=0.0.210,<1.0"
fi

if "${VENV_PY}" -c 'import orjson, cryptography' >/dev/null 2>&1; then
    if [ -f "${LOCK_HK}" ]; then
        "${VENV_PY}" -m pip install --quiet --disable-pip-version-check \
            --no-deps --no-build-isolation -r "${LOCK_HK}" >/dev/null 2>&1 || true
    else
        "${VENV_PY}" -m pip install --quiet --disable-pip-version-check -c "${CONSTRAINTS_FILE}" --no-deps --no-build-isolation \
            "bleak>=0.22.0,<4.0" \
            "bleak-retry-connector>=4.0.0,<6.0" \
            "aiocoap>=0.4.5,<1.0" \
            "aiohappyeyeballs>=2.3.0,<3.0" \
            "async-interrupt>=1.1.1,<2.0" \
            "chacha20poly1305>=0.0.3,<0.0.4" \
            "chacha20poly1305-reuseable>=0.12.1,<1.0" \
            "aiohomekit>=3.2.0,<5.0" >/dev/null 2>&1 || true
    fi
fi

"${VENV_PY}" -m pip install --quiet --disable-pip-version-check --no-deps --no-build-isolation "${APP_DIR}"

# Ensure the unprivileged dieengs user can read and execute the venv and optional private runtime
chown -R root:wheel "${VENV_DIR}"
chmod -R a+rX "${VENV_DIR}"
if [ -d "${RUNTIME_DIR}" ]; then
    chown -R root:wheel "${RUNTIME_DIR}"
    chmod -R a+rX "${RUNTIME_DIR}"
fi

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
    _xml_ip="$("${BOOTSTRAP_PY}" -c "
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
    API_TOKEN="${DIEENGS_API_KEY:-$("${BOOTSTRAP_PY}" -c 'import secrets; print(secrets.token_urlsafe(36))')}"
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

rm -f /usr/local/bin/dieengs
cat > /usr/local/bin/dieengs <<'EOF'
#!/bin/sh
if [ -d /usr/local/dieengs/.runtime/usr/local/lib ]; then
    export LD_LIBRARY_PATH="/usr/local/dieengs/.runtime/usr/local/lib${LD_LIBRARY_PATH:+:${LD_LIBRARY_PATH}}"
fi
exec /usr/local/dieengs/.venv/bin/dieengs "$@"
EOF
chmod 0755 /usr/local/bin/dieengs

rm -f /tmp/opnsense_menu_cache.xml /tmp/opnsense_acl_cache.json
service devd restart >/dev/null 2>&1 || true
# Do not restart configd inside a pkg hook: OPNsense's Web UI runs pkg under configd.
if [ -f /conf/config.xml ] && grep -q '<dieengs>' /conf/config.xml 2>/dev/null && [ -f "${APP_DIR}/opnsense/sync-config.py" ]; then
    "${BOOTSTRAP_PY}" "${APP_DIR}/opnsense/sync-config.py" >/dev/null 2>&1 || true
else
    /usr/local/etc/rc.d/dieengs restart >/dev/null 2>&1 || true
fi

log "Installed! Open http://${LAN_IP}:${PORT} or OPNsense Services > DieEngs BLE Bridge."
log "API token and settings are in ${ENV_FILE} (root:${SERVICE_GROUP} 0640)."
