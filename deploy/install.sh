#!/usr/bin/env bash
# Install Source Discovery as a systemd service on a Linux VM (Ubuntu, Debian,
# Oracle Linux, RHEL and derivatives; ARM64 or x86-64). Idempotent: run it again
# to upgrade. See docs/deployment.md.
#
#   sudo ./deploy/install.sh [--python /usr/bin/python3.12] [--source PATH|URL]
#                            [--extras all|none] [--render] [--ocr] [--ocr-models "tur eng"]
#                            [--no-packages] [--no-timer]
set -euo pipefail

PYTHON=python3
SOURCE="git+https://github.com/The-Turkish-Commons/source-discovery"
EXTRAS=all
RENDER=0
OCR=0
OCR_MODELS="tur eng"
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
    --ocr) OCR=1; shift ;;
    --ocr-models) OCR=1; OCR_MODELS="$2"; shift 2 ;;
    --no-packages) INSTALL_PACKAGES=0; shift ;;
    --no-timer) ENABLE_TIMER=0; shift ;;
    -h|--help) usage 0 ;;
    *) echo "unknown option: $1" >&2; usage 2 ;;
  esac
done

[ "$(id -u)" -eq 0 ] || { echo "run as root (sudo)" >&2; exit 1; }

# Memory of this machine, in MB: limits and settings for small machines follow from it.
MEM_MB=$(awk '/^MemTotal:/ { print int($2 / 1024) }' /proc/meminfo 2>/dev/null || true)
MEM_MB=${MEM_MB:-0}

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

# Poppler and Tesseract with its language models, to read scanned PDFs (OCR).
if [ "$OCR" -eq 1 ] && [ "$INSTALL_PACKAGES" -eq 1 ]; then
  if command -v apt-get >/dev/null 2>&1; then
    packages="poppler-utils tesseract-ocr"
    for model in $OCR_MODELS; do packages="$packages tesseract-ocr-$(echo "$model" | tr '[:upper:]_' '[:lower:]-')"; done
    # shellcheck disable=SC2086
    apt-get install -y -qq --no-install-recommends $packages >/dev/null
  else
    # Tesseract comes from EPEL on Oracle Linux and the other EL systems.
    # shellcheck source=/dev/null
    . /etc/os-release
    release="${VERSION_ID:-}"
    case "${ID:-}" in
      ol) dnf install -y -q "oracle-epel-release-el${release%%.*}" >/dev/null || true ;;
      rocky|almalinux|centos) dnf install -y -q epel-release >/dev/null || true ;;
    esac
    packages="poppler-utils tesseract"
    for model in $OCR_MODELS; do packages="$packages tesseract-langpack-$model"; done
    # shellcheck disable=SC2086
    dnf install -y -q $packages >/dev/null ||
      echo "warning: could not install $packages; install Poppler and Tesseract yourself (see docs/deployment.md)" >&2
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
  if [ "$MEM_MB" -gt 0 ] && [ "$MEM_MB" -lt 2048 ]; then
    cat >> "$CONF_DIR/profile.yaml" <<'PROFILE'
# Less than 2 GB of memory: fewer things at once (see docs/deployment.md#sizing).
http:
  cache_mb: 16
verification:
  concurrency: 2
  extraction:
    concurrency: 1
    memory_mb: 512
  render:
    concurrency: 1
reporting:
  top: 1000  # the reports hold the best 1,000 sources, about 170 KB each while written
PROFILE
  fi
  chmod 0644 "$CONF_DIR/profile.yaml"
  echo "created $CONF_DIR/profile.yaml — add seeds and discoverers"
elif [ "$MEM_MB" -gt 0 ] && [ "$MEM_MB" -lt 2048 ]; then
  echo "note: this machine has $MEM_MB MB of memory; see docs/deployment.md#sizing for settings that fit" >&2
fi

# systemd units. Their memory limits (1.5 GB, at most 2 GB) are lowered to fit a machine
# with less than 3 GB, in a drop-in that `systemctl edit` overrides.
install -m 0644 "$HERE"/systemd/source-discovery.service "$HERE"/systemd/source-discovery.timer \
  "$HERE"/systemd/source-discovery-verify.service "$HERE"/systemd/source-discovery-verify.timer \
  /etc/systemd/system/
DROP_IN=/etc/systemd/system/source-discovery.service.d/memory.conf
if [ "$MEM_MB" -gt 0 ] && [ "$MEM_MB" -lt 3072 ]; then
  install -d -m 0755 "$(dirname "$DROP_IN")"
  cat > "$DROP_IN" <<LIMITS
# Written by install.sh for a machine with $MEM_MB MB of memory. To change it, use
# 'systemctl edit source-discovery.service': the override it writes wins over this file.
[Service]
MemoryHigh=$((MEM_MB * 60 / 100))M
MemoryMax=$((MEM_MB * 75 / 100))M
LIMITS
  chmod 0644 "$DROP_IN"
else
  rm -f "$DROP_IN"
fi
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
if [ "$OCR" -eq 1 ]; then
  if command -v tesseract >/dev/null 2>&1 && command -v pdftoppm >/dev/null 2>&1; then
    echo "OCR: $(tesseract --version 2>&1 | head -n 1); models: $(tesseract --list-langs 2>/dev/null | tail -n +2 | tr '\n' ' ')"
  else
    echo "warning: tesseract or pdftoppm is missing: scanned PDFs will be reported as needing OCR" >&2
  fi
fi
echo "installed. Start a run now with: systemctl start source-discovery.service"
echo "follow it with: journalctl -fu source-discovery.service"
