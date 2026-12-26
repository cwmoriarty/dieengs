#!/usr/bin/env bash
set -euo pipefail

# Installs or updates DieEngs natively inside a Debian/Ubuntu LXC container.
# Usage:
#   bash /opt/dieengs/lxc/install.sh [--update] [--edge] [--ref <tag-or-branch>] [--repo <git-url>] [--api-key <token>]

APP_DIR="/opt/dieengs"
CONFIG_DIR="/etc/dieengs"
DEFAULT_REPO_URL="https://github.com/cwmoriarty/dieengs.git"
REPO_URL=""
API_KEY="${DIEENGS_API_KEY:-}"
UPDATE_ONLY=0
UPDATE_EDGE=0
TARGET_REF=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --update)
      UPDATE_ONLY=1
      shift
      ;;
    --edge)
      UPDATE_EDGE=1
      shift
      ;;
    --ref)
      TARGET_REF="$2"
      shift 2
      ;;
    --repo)
      REPO_URL="$2"
      shift 2
      ;;
    --api-key)
      API_KEY="$2"
      shift 2
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 1
      ;;
  esac
done

if [[ "$(id -u)" -ne 0 ]]; then
  echo "error: run install.sh as root inside the LXC container." >&2
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive

if [[ "$UPDATE_ONLY" -eq 0 ]]; then
  echo "==> Installing base packages..."
  apt-get update -qq
  PKGS=(ca-certificates curl git avahi-daemon)
  if [[ ! -S /run/host-dbus/system_bus_socket ]]; then
    PKGS+=(bluez dbus)
  fi
  apt-get install -y -qq "${PKGS[@]}" >/dev/null
  if systemctl list-unit-files avahi-daemon.service >/dev/null 2>&1; then
    systemctl enable --now avahi-daemon || true
  fi
  if systemctl list-unit-files bluetooth.service >/dev/null 2>&1 && [[ ! -S /run/host-dbus/system_bus_socket ]]; then
    systemctl enable --now bluetooth || true
  fi
fi

if [[ ! -x /usr/local/bin/uv ]] && ! command -v uv >/dev/null 2>&1; then
  echo "==> Installing uv (for standalone Python 3.12)..."
  curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin INSTALLER_NO_MODIFY_PATH=1 sh
fi
UV_BIN="$(command -v uv || echo /usr/local/bin/uv)"

if [[ "$UPDATE_ONLY" -eq 1 && -z "$REPO_URL" ]]; then
  REPO_URL="$DEFAULT_REPO_URL"
fi

if [[ -n "$REPO_URL" ]]; then
  if [[ -d "$APP_DIR/.git" ]]; then
    echo "==> Updating repository in $APP_DIR..."
    git -C "$APP_DIR" fetch --tags --depth 1 origin main
  else
    echo "==> Cloning $REPO_URL into $APP_DIR..."
    TMP_CLONE="$(mktemp -d)"
    git clone --depth 1 "$REPO_URL" "$TMP_CLONE"
    rm -rf "$APP_DIR"
    mv "$TMP_CLONE" "$APP_DIR"
    git -C "$APP_DIR" fetch --tags --depth 1 origin || true
  fi
  if [[ -n "$TARGET_REF" ]]; then
    git -C "$APP_DIR" fetch --depth 1 origin "$TARGET_REF" || true
    git -C "$APP_DIR" checkout --force FETCH_HEAD 2>/dev/null || git -C "$APP_DIR" checkout --force "$TARGET_REF"
  elif [[ "$UPDATE_EDGE" -eq 1 ]]; then
    git -C "$APP_DIR" checkout --force origin/main
  else
    LATEST_TAG="$(git -C "$APP_DIR" tag -l 'v*' --sort=-v:refname | head -n1 || true)"
    if [[ -n "$LATEST_TAG" ]]; then
      echo "==> Checking out latest release tag ${LATEST_TAG}..."
      git -C "$APP_DIR" checkout --force "$LATEST_TAG"
    else
      git -C "$APP_DIR" checkout --force origin/main
    fi
  fi
elif [[ ! -f "$APP_DIR/pyproject.toml" ]]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  if [[ -f "$SCRIPT_DIR/pyproject.toml" && "$SCRIPT_DIR" != "$APP_DIR" ]]; then
    mkdir -p "$APP_DIR"
    cp -a "$SCRIPT_DIR/." "$APP_DIR/"
  else
    echo "error: source not found at $APP_DIR (pass --repo <url> or copy repo to $APP_DIR first)." >&2
    exit 1
  fi
fi

echo "==> Creating Python 3.12 virtual environment..."
"$UV_BIN" venv --python 3.12 --clear "$APP_DIR/.venv"
"$UV_BIN" pip install --python "$APP_DIR/.venv/bin/python" "$APP_DIR"

if ! id -u dieengs >/dev/null 2>&1; then
  useradd --system --no-create-home --shell /usr/sbin/nologin dieengs
fi

DATA_DIR="$CONFIG_DIR/data"
mkdir -p "$DATA_DIR/drivers"
chown root:dieengs "$CONFIG_DIR"
chmod 750 "$CONFIG_DIR"
chown -R dieengs:dieengs "$DATA_DIR"
chmod 700 "$DATA_DIR"

if [[ ! -f "$DATA_DIR/devices.yaml" ]]; then
  (
    umask 077
    if [[ -f "$CONFIG_DIR/devices.yaml" ]]; then
      mv "$CONFIG_DIR/devices.yaml" "$DATA_DIR/devices.yaml"
    else
      cp "$APP_DIR/devices.yaml" "$DATA_DIR/devices.yaml"
    fi
  )
fi
chown dieengs:dieengs "$DATA_DIR/devices.yaml"
chmod 600 "$DATA_DIR/devices.yaml"

# Accept optional bootstrap token written to disk (avoids exposing API key in host ps aux)
if [[ -z "$API_KEY" && -f "$CONFIG_DIR/.bootstrap_token" ]]; then
  API_KEY="$(tr -d '\r\n' <"$CONFIG_DIR/.bootstrap_token")"
  rm -f "$CONFIG_DIR/.bootstrap_token"
fi

if [[ "$API_KEY" == *$'\n'* || "$API_KEY" == *$'\r'* ]]; then
  echo "error: DIEENGS_API_KEY must not contain newline characters." >&2
  exit 1
fi

if [[ ! -f "$CONFIG_DIR/dieengs.env" ]]; then
  if [[ -z "$API_KEY" ]]; then
    API_KEY="$("$APP_DIR/.venv/bin/python" -c 'import secrets; print(secrets.token_urlsafe(36))')"
  fi
  (
    umask 037
    cp "$APP_DIR/lxc/dieengs.env.example" "$CONFIG_DIR/dieengs.env"
    printf '\nDIEENGS_API_KEY=%s\n' "$API_KEY" >>"$CONFIG_DIR/dieengs.env"
  )
fi
chown root:dieengs "$CONFIG_DIR/dieengs.env"
chmod 640 "$CONFIG_DIR/dieengs.env"

# Safe wrapper: config.py loads /etc/dieengs/dieengs.env directly without shell evaluation.
cat >/usr/local/bin/dieengs <<'EOF'
#!/usr/bin/env sh
set -eu
export DIEENGS_ENV_FILE="${DIEENGS_ENV_FILE:-/etc/dieengs/dieengs.env}"
exec /opt/dieengs/.venv/bin/dieengs "$@"
EOF
chmod 755 /usr/local/bin/dieengs

echo "==> Validating BLE drivers..."
/usr/local/bin/dieengs validate-drivers

echo "==> Configuring systemd service..."
cp "$APP_DIR/lxc/dieengs.service" /etc/systemd/system/dieengs.service
systemctl daemon-reload
systemctl enable --now dieengs.service
systemctl restart dieengs.service

PORT="$(awk -F= '/^DIEENGS_PORT=/ {val=$2} END {print val}' "$CONFIG_DIR/dieengs.env" 2>/dev/null | tr -d "[:space:]\"'" || true)"
PORT="${PORT:-8000}"

echo "==> Waiting for DieEngs health endpoint on port $PORT..."
for _ in {1..15}; do
  if curl -fsS "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
    echo "==> DieEngs is running."
    /usr/local/bin/dieengs doctor || true
    exit 0
  fi
  sleep 1
done

echo "error: dieengs.service did not respond on port $PORT; check 'journalctl -u dieengs -n 50'." >&2
exit 1
