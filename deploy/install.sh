#!/usr/bin/env bash
# Install Source Discovery as a systemd service on a Linux VM (Ubuntu, Debian,
# Oracle Linux, RHEL and derivatives; ARM64 or x86-64). Idempotent: run it again
# to upgrade. See docs/deployment.md.
#
#   sudo ./deploy/install.sh [--python /usr/bin/python3.12] [--source PATH|URL]
#                            [--extras all|none] [--render] [--no-packages] [--no-timer]
set -euo pipefail

PYTHON=python3
SOURCE="git+https://github.com/The-Turkish-Commons/source-discovery"
EXTRAS=all
RENDER=0
INSTALL_PACKAGES=1
ENABLE_TIMER=1
APP_DIR=/opt/source-discovery
DATA_DIR=/var/lib/source-discovery
CONF_DIR=/etc/source-discovery
SERVICE_USER=sdisc
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

usage() { sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --python) PYTHON="$2"; shift 2 ;;
    --source) SOURCE="$2"; shift 2 ;;
    --extras) EXTRAS="$2"; shift 2 ;;
    --render) RENDER=1; shift ;;
    --no-packages) INSTALL_PACKAGES=0; shift ;;
    --no-timer) ENABLE_TIMER=0; shift ;;
    -h|--help) usage 0 ;;
    *) echo "unknown option: $1" >&2; usage 2 ;;
  esac
done

[ "$(id -u)" -eq 0 ] || { echo "run as root (sudo)" >&2; exit 1; }

if [ "$INSTALL_PACKAGES" -eq 1 ]; then
  if command -v apt-get >/dev/null 2>&1; then
    apt-get update -qq
    apt-get install -y -qq python3 python3-venv python3-pip git ca-certificates >/dev/null
  elif command -v dnf >/dev/null 2>&1; then
    dnf install -y -q python3 python3-pip git ca-certificates >/dev/null
  else
    echo "no apt-get or dnf found; install Python >= 3.10 and git, then use --no-packages" >&2
    exit 1
  fi
fi

if ! "$PYTHON" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
  echo "$PYTHON is missing or older than 3.10." >&2
  echo "Install a newer Python (e.g. 'dnf install python3.12' on Oracle Linux 9) and pass --python." >&2
  exit 1
fi

# Unprivileged system user that owns the workspace.
if ! id "$SERVICE_USER" >/dev/null 2>&1; then
  useradd --system --home-dir "$DATA_DIR" --shell /usr/sbin/nologin "$SERVICE_USER"
fi
install -d -m 0750 -o "$SERVICE_USER" -g "$SERVICE_USER" "$DATA_DIR" "$DATA_DIR/workspace"
install -d -m 0755 "$APP_DIR" "$CONF_DIR"

# Application in its own virtual environment.
if [ ! -x "$APP_DIR/venv/bin/python" ]; then
  "$PYTHON" -m venv "$APP_DIR/venv"
fi
"$APP_DIR/venv/bin/python" -m pip install -q --upgrade pip
if [ "$RENDER" -eq 1 ]; then
  if [ "$EXTRAS" = "none" ]; then EXTRAS=render; else EXTRAS="$EXTRAS,render"; fi
fi
if [ "$EXTRAS" = "none" ]; then
  SPEC="$SOURCE"
elif [ -d "$SOURCE" ]; then
  SPEC="${SOURCE}[${EXTRAS}]"
else
  SPEC="source-discovery[$EXTRAS] @ $SOURCE"
fi
"$APP_DIR/venv/bin/python" -m pip install -q --upgrade "$SPEC"
# Headless Chromium for JavaScript pages, where the service user can read it.
if [ "$RENDER" -eq 1 ]; then
  if command -v apt-get >/dev/null 2>&1 && [ "$INSTALL_PACKAGES" -eq 1 ]; then
    PLAYWRIGHT_BROWSERS_PATH="$APP_DIR/browsers" "$APP_DIR/venv/bin/python" -m playwright install --with-deps chromium
  else
    PLAYWRIGHT_BROWSERS_PATH="$APP_DIR/browsers" "$APP_DIR/venv/bin/python" -m playwright install chromium
    echo "note: install Chromium's system libraries yourself (see docs/deployment.md)" >&2
  fi
  chmod -R a+rX "$APP_DIR/browsers"
fi
ln -sf "$APP_DIR/venv/bin/source-discovery" /usr/local/bin/source-discovery
ln -sf "$APP_DIR/venv/bin/sdisc" /usr/local/bin/sdisc

# Configuration (never overwritten).
if [ ! -f "$CONF_DIR/env" ]; then
  install -m 0640 -g "$SERVICE_USER" "$HERE/env.example" "$CONF_DIR/env"
  echo "created $CONF_DIR/env — set SD_CONTACT and review the settings"
fi
if [ "$RENDER" -eq 1 ] && ! grep -q '^PLAYWRIGHT_BROWSERS_PATH=' "$CONF_DIR/env"; then
  echo "PLAYWRIGHT_BROWSERS_PATH=$APP_DIR/browsers" >> "$CONF_DIR/env"
fi
if [ ! -f "$CONF_DIR/profile.yaml" ]; then
  cat > "$CONF_DIR/profile.yaml" <<'PROFILE'
# Source Discovery profile used by the systemd service. See docs/configuration.md.
extends: default
profile:
  name: server
  description: Edit me.
discovery:
  discoverers:
    - id: seeds
      params:
        urls: []
PROFILE
  chmod 0644 "$CONF_DIR/profile.yaml"
  echo "created $CONF_DIR/profile.yaml — add seeds and discoverers"
fi

# systemd units.
install -m 0644 "$HERE"/systemd/source-discovery.service "$HERE"/systemd/source-discovery.timer \
  "$HERE"/systemd/source-discovery-verify.service "$HERE"/systemd/source-discovery-verify.timer \
  /etc/systemd/system/
systemctl daemon-reload
if [ "$ENABLE_TIMER" -eq 1 ]; then
  systemctl enable --now source-discovery.timer source-discovery-verify.timer
fi

# Check the configuration as the service user, with the service's environment.
# shellcheck source=/dev/null
if ! (cd "$DATA_DIR" && set -a && . "$CONF_DIR/env" && set +a &&
      runuser -u "$SERVICE_USER" -- "$APP_DIR/venv/bin/source-discovery" config validate); then
  echo "warning: the profile does not validate yet; fix it before the first run" >&2
fi
"$APP_DIR/venv/bin/source-discovery" version
echo "installed. Start a run now with: systemctl start source-discovery.service"
echo "follow it with: journalctl -fu source-discovery.service"
