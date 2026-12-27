#!/bin/sh
# Build the signed OPNsense `os-dieengs` pkg repository for GitHub Pages.
# Must run on FreeBSD (for example via vmactions/freebsd-vm in GitHub Actions).
#
# Environment variables:
#   DIEENGS_PKG_VERSION        Package version (default: read from pyproject.toml)
#   OUT_DIR                    Output directory (default: _site/opnsense)
#   OPNSENSE_REPO_PRIVATE_KEY  PEM RSA private key content (optional; signs repo if set)
set -eu

SCRIPT_DIR="$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)"
REPO_ROOT="$(CDPATH='' cd -- "${SCRIPT_DIR}/../.." && pwd)"
OUT_DIR="${OUT_DIR:-${REPO_ROOT}/_site/opnsense}"
PUB_KEY="${SCRIPT_DIR}/repo.pub"
FINGERPRINT_FILE="${SCRIPT_DIR}/fingerprint"
SIGN_SCRIPT="${SCRIPT_DIR}/sign-repo.sh"

PKG_VERSION="${DIEENGS_PKG_VERSION:-}"
if [ -z "${PKG_VERSION}" ]; then
    PKG_VERSION="$(awk -F'"' '/^version[[:space:]]*=/{print $2; exit}' "${REPO_ROOT}/pyproject.toml")"
fi
PKG_VERSION="${PKG_VERSION#v}"
if [ -z "${PKG_VERSION}" ]; then
    echo "Could not determine package version" >&2
    exit 1
fi

TMP_WORK="$(mktemp -d /tmp/os-dieengs-build.XXXXXX)"
cleanup() { rm -rf "${TMP_WORK}"; }
trap cleanup EXIT INT TERM

# 1. Stage all tracked package files under /usr/local
STAGE_ROOT="${TMP_WORK}/stage"
PREFIX_DIR="${STAGE_ROOT}/usr/local"
APP_STAGE="${PREFIX_DIR}/dieengs"
mkdir -p "${APP_STAGE}" \
         "${PREFIX_DIR}/etc/rc.d" \
         "${PREFIX_DIR}/etc/rc.syshook.d/start" \
         "${PREFIX_DIR}/etc/rc.syshook.d/stop" \
         "${PREFIX_DIR}/etc/devd" \
         "${PREFIX_DIR}/etc/newsyslog.conf.d" \
         "${PREFIX_DIR}/etc/inc/plugins.inc.d" \
         "${PREFIX_DIR}/opnsense/service/conf/actions.d" \
         "${PREFIX_DIR}/opnsense/mvc/app/models/OPNsense/DieEngs/Menu" \
         "${PREFIX_DIR}/opnsense/mvc/app/models/OPNsense/DieEngs/ACL" \
         "${PREFIX_DIR}/opnsense/mvc/app/controllers/OPNsense/DieEngs/Api" \
         "${PREFIX_DIR}/opnsense/mvc/app/controllers/OPNsense/DieEngs/forms" \
         "${PREFIX_DIR}/opnsense/mvc/app/views/OPNsense/DieEngs"

for item in LICENSE THIRD_PARTY_LICENSES.md app.py cli.py config.py pyproject.toml devices.yaml devices.example.yaml api core drivers mqtt ui opnsense; do
    if [ -e "${REPO_ROOT}/${item}" ]; then
        cp -R "${REPO_ROOT}/${item}" "${APP_STAGE}/${item}"
    fi
done
# Strip Python bytecode caches from staged tree
find "${APP_STAGE}" -type d -name '__pycache__' -exec rm -rf {} + 2>/dev/null || true
find "${APP_STAGE}" -type f -name '*.pyc' -delete 2>/dev/null || true
chmod 0755 "${APP_STAGE}/opnsense/install.sh" \
           "${APP_STAGE}/opnsense/rc.d/dieengs" \
           "${APP_STAGE}/opnsense/sync-config.py" \
           "${APP_STAGE}/opnsense/pkg/fetch-freebsd-deps.py" \
           "${APP_STAGE}/opnsense/pkg/post-install.sh" \
           "${APP_STAGE}/opnsense/pkg/pre-deinstall.sh" \
           "${APP_STAGE}/opnsense/pkg/post-deinstall.sh"

install -m 0755 "${REPO_ROOT}/opnsense/rc.d/dieengs" "${PREFIX_DIR}/etc/rc.d/dieengs"
cat > "${PREFIX_DIR}/etc/rc.syshook.d/start/90-dieengs" <<'EOF'
#!/bin/sh
/usr/local/etc/rc.d/dieengs start
EOF
chmod 0755 "${PREFIX_DIR}/etc/rc.syshook.d/start/90-dieengs"

cat > "${PREFIX_DIR}/etc/rc.syshook.d/stop/10-dieengs" <<'EOF'
#!/bin/sh
/usr/local/etc/rc.d/dieengs onestop
EOF
chmod 0755 "${PREFIX_DIR}/etc/rc.syshook.d/stop/10-dieengs"

install -m 0644 "${REPO_ROOT}/opnsense/devd/dieengs-usb.conf" \
    "${PREFIX_DIR}/etc/devd/dieengs-usb.conf"
install -m 0644 "${REPO_ROOT}/opnsense/newsyslog/dieengs.conf" \
    "${PREFIX_DIR}/etc/newsyslog.conf.d/dieengs.conf"
install -m 0644 "${REPO_ROOT}/opnsense/actions_dieengs.conf" \
    "${PREFIX_DIR}/opnsense/service/conf/actions.d/actions_dieengs.conf"
install -m 0644 "${REPO_ROOT}/opnsense/plugins.inc.d/dieengs.inc" \
    "${PREFIX_DIR}/etc/inc/plugins.inc.d/dieengs.inc"
install -m 0644 "${REPO_ROOT}/opnsense/mvc/app/models/OPNsense/DieEngs/DieEngs.xml" \
    "${PREFIX_DIR}/opnsense/mvc/app/models/OPNsense/DieEngs/DieEngs.xml"
install -m 0644 "${REPO_ROOT}/opnsense/mvc/app/models/OPNsense/DieEngs/DieEngs.php" \
    "${PREFIX_DIR}/opnsense/mvc/app/models/OPNsense/DieEngs/DieEngs.php"
install -m 0644 "${REPO_ROOT}/opnsense/mvc/app/models/OPNsense/DieEngs/Menu/Menu.xml" \
    "${PREFIX_DIR}/opnsense/mvc/app/models/OPNsense/DieEngs/Menu/Menu.xml"
install -m 0644 "${REPO_ROOT}/opnsense/mvc/app/models/OPNsense/DieEngs/ACL/ACL.xml" \
    "${PREFIX_DIR}/opnsense/mvc/app/models/OPNsense/DieEngs/ACL/ACL.xml"
install -m 0644 "${REPO_ROOT}/opnsense/mvc/app/controllers/OPNsense/DieEngs/IndexController.php" \
    "${PREFIX_DIR}/opnsense/mvc/app/controllers/OPNsense/DieEngs/IndexController.php"
install -m 0644 "${REPO_ROOT}/opnsense/mvc/app/controllers/OPNsense/DieEngs/Api/ServiceController.php" \
    "${PREFIX_DIR}/opnsense/mvc/app/controllers/OPNsense/DieEngs/Api/ServiceController.php"
install -m 0644 "${REPO_ROOT}/opnsense/mvc/app/controllers/OPNsense/DieEngs/Api/SettingsController.php" \
    "${PREFIX_DIR}/opnsense/mvc/app/controllers/OPNsense/DieEngs/Api/SettingsController.php"
install -m 0644 "${REPO_ROOT}/opnsense/mvc/app/controllers/OPNsense/DieEngs/forms/general.xml" \
    "${PREFIX_DIR}/opnsense/mvc/app/controllers/OPNsense/DieEngs/forms/general.xml"
install -m 0644 "${REPO_ROOT}/opnsense/mvc/app/views/OPNsense/DieEngs/index.volt" \
    "${PREFIX_DIR}/opnsense/mvc/app/views/OPNsense/DieEngs/index.volt"

# 2. Generate sorted pkg plist relative to /usr/local
PLIST_FILE="${TMP_WORK}/plist"
(cd "${PREFIX_DIR}" && find . -type f -o -type l | sed 's|^\./||' | LC_ALL=C sort) > "${PLIST_FILE}"

# 3. Prepare signing key if provided via environment (fail closed when REQUIRE_SIGNING=1)
SIGN_KEY_FILE=""
if [ -n "${OPNSENSE_REPO_PRIVATE_KEY:-}" ]; then
    SIGN_KEY_FILE="${TMP_WORK}/repo.key"
    umask 077
    printf '%s\n' "${OPNSENSE_REPO_PRIVATE_KEY}" > "${SIGN_KEY_FILE}"
    chmod 0600 "${SIGN_KEY_FILE}"
    umask 022
    chmod 0755 "${SIGN_SCRIPT}"
elif [ "${REQUIRE_SIGNING:-0}" = "1" ]; then
    echo "ERROR: OPNSENSE_REPO_PRIVATE_KEY is required when REQUIRE_SIGNING=1" >&2
    exit 1
fi

# 4. Build os-dieengs package + pkg repo catalog for each OPNsense ABI
rm -rf "${OUT_DIR}"
mkdir -p "${OUT_DIR}"

for target in \
    "FreeBSD:14:amd64|freebsd:14:x86:64" \
    "FreeBSD:14:aarch64|freebsd:14:aarch64:64" \
    "FreeBSD:15:amd64|freebsd:15:x86:64" \
    "FreeBSD:15:aarch64|freebsd:15:aarch64:64"
do
    ABI="${target%|*}"
    LEGACY_ARCH="${target#*|}"
    ABI_DIR="${OUT_DIR}/${ABI}"
    META_DIR="${TMP_WORK}/meta-${ABI}"
    mkdir -p "${ABI_DIR}" "${META_DIR}"

    cat > "${META_DIR}/+MANIFEST" <<EOF
name: "os-dieengs"
origin: "sysutils/os-dieengs"
version: "${PKG_VERSION}"
comment: "Two-way Bluetooth LE to HTTP and MQTT bridge (Bumble over libusb)"
maintainer: "cwm@cwmoriarty.com"
www: "https://github.com/cwmoriarty/dieengs"
abi: "${ABI}"
arch: "${LEGACY_ARCH}"
prefix: "/usr/local"
licenselogic: "single"
licenses: ["MIT"]
categories: ["sysutils"]
desc: <<EOD
DieEngs is a lightweight two-way Bluetooth LE to HTTP and MQTT bridge.
On OPNsense it runs natively over FreeBSD libusb using Google Bumble,
binds only to your LAN IP, and adds a Services > DieEngs BLE Bridge page.
EOD
scripts: {
  post-install: "/bin/sh /usr/local/dieengs/opnsense/pkg/post-install.sh"
  pre-deinstall: "/bin/sh /usr/local/dieengs/opnsense/pkg/pre-deinstall.sh"
  post-deinstall: "/bin/sh /usr/local/dieengs/opnsense/pkg/post-deinstall.sh"
}
EOF

    pkg create -m "${META_DIR}" -r "${STAGE_ROOT}" -p "${PLIST_FILE}" -o "${ABI_DIR}"

    if [ -n "${SIGN_KEY_FILE}" ]; then
        REPO_SIGN_KEY="${SIGN_KEY_FILE}" REPO_SIGN_PUB="${PUB_KEY}" \
            pkg repo "${ABI_DIR}" signing_command: "${SIGN_SCRIPT}"
    else
        pkg repo "${ABI_DIR}"
    fi
    echo "[build-repo] Built ${ABI}/os-dieengs-${PKG_VERSION}.pkg"
done

# 5. Copy repo setup scripts, public key, fingerprint, and static landing page
install -m 0644 "${SCRIPT_DIR}/add-repo.sh" "${OUT_DIR}/add-repo.sh"
install -m 0644 "${SCRIPT_DIR}/remove-repo.sh" "${OUT_DIR}/remove-repo.sh"
install -m 0644 "${PUB_KEY}" "${OUT_DIR}/repo.pub"
install -m 0644 "${FINGERPRINT_FILE}" "${OUT_DIR}/fingerprint"

cat > "${OUT_DIR}/index.html" <<EOF
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DieEngs OPNsense Package Repository</title>
<style>
  body { font-family: system-ui, -apple-system, sans-serif; max-width: 720px; margin: 3rem auto; padding: 0 1.25rem; line-height: 1.55; color: #1c1917; }
  pre { background: #f4f4f5; padding: 1rem; border-radius: 8px; overflow-x: auto; }
  code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
  a { color: #2d6a4f; }
</style>
</head>
<body>
  <h1>DieEngs OPNsense Repository</h1>
  <p>Signed FreeBSD/OPNsense <code>pkg</code> repository for <strong>os-dieengs</strong> (v${PKG_VERSION}).</p>
  <h2>1. Add the repository on OPNsense (SSH as root)</h2>
  <pre><code>fetch -o - https://raw.githubusercontent.com/cwmoriarty/dieengs/opnsense-repo/add-repo.sh | sh</code></pre>
  <h2>2. Install the plugin</h2>
  <p>Open <strong>System &gt; Firmware &gt; Plugins</strong> and click <strong>+</strong> next to <code>os-dieengs</code>, or run:</p>
  <pre><code>pkg install -y os-dieengs</code></pre>
  <h2>Artifacts</h2>
  <ul>
    <li><a href="add-repo.sh">add-repo.sh</a> · <a href="remove-repo.sh">remove-repo.sh</a></li>
    <li><a href="repo.pub">repo.pub</a> · <a href="fingerprint">fingerprint</a></li>
    <li>Source &amp; docs: <a href="https://github.com/cwmoriarty/dieengs">github.com/cwmoriarty/dieengs</a></li>
  </ul>
</body>
</html>
EOF

# 6. Cryptographically verify the generated FreeBSD:14:amd64 catalog with native `pkg`
if [ -n "${SIGN_KEY_FILE}" ]; then
    VERIFY_REPOS="${TMP_WORK}/verify-repos"
    VERIFY_FP="${TMP_WORK}/verify-fp"
    VERIFY_DB="${TMP_WORK}/verify-db"
    mkdir -p "${VERIFY_REPOS}" "${VERIFY_FP}/trusted" "${VERIFY_FP}/revoked" "${VERIFY_DB}"
    cp "${FINGERPRINT_FILE}" "${VERIFY_FP}/trusted/dieengs"
    cat > "${VERIFY_REPOS}/dieengs.conf" <<EOF
dieengs: {
  url: "file://${OUT_DIR}/FreeBSD:14:amd64",
  enabled: yes,
  signature_type: "FINGERPRINTS",
  fingerprints: "${VERIFY_FP}"
}
EOF
    pkg -o ABI="FreeBSD:14:amd64" -o REPOS_DIR="${VERIFY_REPOS}" -o PKG_DBDIR="${VERIFY_DB}" update -f -r dieengs
    pkg -o ABI="FreeBSD:14:amd64" -o REPOS_DIR="${VERIFY_REPOS}" -o PKG_DBDIR="${VERIFY_DB}" rquery '%n %v %c' os-dieengs
    echo "[build-repo] Verified signed repository catalog with native FreeBSD pkg!"
fi
