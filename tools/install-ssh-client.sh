#!/usr/bin/env bash
set -euo pipefail

# Remote-side installer for ai-relay-local SSH clients.
# It supports two modes:
#   - sudo/system: install normal Tailscale, then use the Mac tailnet URL.
#   - rootless: install Tailscale tarball under ~/.local, then expose localhost
#     through a small SOCKS-backed TCP forwarder.

usage() {
  cat <<'EOF'
Usage:
  install-ssh-client.sh --mac-host HOST [options]

Options:
  --mac-host HOST       Mac relay host/IP reachable from this client.
  --mac-port PORT       Mac relay port. Default: 8787.
  --relay-token TOKEN   Token written into Codex/Claude client config.
  --mode MODE           auto, rootless, or system. Default: auto.
  --client-url URL      URL written into Codex/Claude config. Default depends on mode.
  --tailscale-version V Tailscale tarball version for rootless mode. Default: 1.96.4.
  --hostname NAME       Tailscale hostname. Default: $(hostname)-userspace.
  --setup-clients       Also configure Codex/Claude after networking is ready.
  --no-setup-clients    Only configure networking.
  --help                Show this help.
EOF
}

MAC_HOST=""
MAC_PORT="8787"
RELAY_TOKEN=""
MODE="auto"
CLIENT_URL=""
TAILSCALE_VERSION="1.96.4"
TAILSCALE_ARCH="amd64"
TS_DIR="${HOME}/.local/tailscale"
BIN_DIR="${HOME}/.local/bin"
SETUP_CLIENTS="1"
TS_HOSTNAME="$(hostname)-userspace"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mac-host) MAC_HOST="${2:-}"; shift 2 ;;
    --mac-port) MAC_PORT="${2:-}"; shift 2 ;;
    --relay-token) RELAY_TOKEN="${2:-}"; shift 2 ;;
    --mode) MODE="${2:-}"; shift 2 ;;
    --client-url) CLIENT_URL="${2:-}"; shift 2 ;;
    --tailscale-version) TAILSCALE_VERSION="${2:-}"; shift 2 ;;
    --hostname) TS_HOSTNAME="${2:-}"; shift 2 ;;
    --setup-clients) SETUP_CLIENTS="1"; shift ;;
    --no-setup-clients) SETUP_CLIENTS="0"; shift ;;
    --help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -z "$MAC_HOST" ]]; then
  echo "ERROR: --mac-host is required." >&2
  exit 2
fi

if [[ "$SETUP_CLIENTS" == "1" && -z "$RELAY_TOKEN" ]]; then
  echo "ERROR: --relay-token is required when --setup-clients is enabled." >&2
  exit 2
fi

if [[ "$MODE" == "auto" ]]; then
  if sudo -n true >/dev/null 2>&1; then
    MODE="system"
  else
    MODE="rootless"
  fi
fi

case "$(uname -m)" in
  x86_64|amd64) TAILSCALE_ARCH="amd64" ;;
  aarch64|arm64) TAILSCALE_ARCH="arm64" ;;
  *) echo "ERROR: unsupported architecture: $(uname -m)" >&2; exit 1 ;;
esac

need_cmd() {
  if ! command -v "$1" >/dev/null 2>&1; then
    echo "ERROR: missing command: $1" >&2
    exit 1
  fi
}

test_url() {
  local url="$1"
  curl -fsS --max-time 8 "$url/health" >/dev/null
}

install_rootless_tailscale() {
  need_cmd curl
  need_cmd tar
  mkdir -p "$TS_DIR" "$BIN_DIR"
  if [[ ! -x "$TS_DIR/tailscale" || ! -x "$TS_DIR/tailscaled" ]]; then
    local tgz="tailscale_${TAILSCALE_VERSION}_${TAILSCALE_ARCH}.tgz"
    local url="https://pkgs.tailscale.com/stable/${tgz}"
    echo "Downloading rootless Tailscale: $url"
    curl -fsSL "$url" -o "$TS_DIR/tailscale.tgz"
    tar -xzf "$TS_DIR/tailscale.tgz" -C "$TS_DIR" --strip-components=1
    rm -f "$TS_DIR/tailscale.tgz"
  fi
}

ensure_rootless_logged_in() {
  local status
  status="$("$TS_DIR/tailscale" --socket="$TS_DIR/tailscaled.sock" status 2>&1 || true)"
  if grep -Eq "Logged out|Log in at|not authenticated|NeedsLogin" <<<"$status"; then
    echo "Tailscale login required for this SSH host."
    "$TS_DIR/tailscale" --socket="$TS_DIR/tailscaled.sock" up --hostname="$TS_HOSTNAME"
  else
    echo "Tailscale already authenticated."
  fi
}

start_rootless() {
  install_rootless_tailscale
  if [[ ! -x "$BIN_DIR/ai-relay-forward.py" ]]; then
    echo "ERROR: missing $BIN_DIR/ai-relay-forward.py. Copy tools before running installer." >&2
    exit 1
  fi
  if [[ ! -x "$BIN_DIR/start-ai-relay-client.sh" ]]; then
    echo "ERROR: missing $BIN_DIR/start-ai-relay-client.sh. Copy tools before running installer." >&2
    exit 1
  fi

  if ! pgrep -u "$USER" -f "$TS_DIR/tailscaled" >/dev/null 2>&1; then
    echo "Starting rootless tailscaled..."
    nohup "$TS_DIR/tailscaled" \
      --tun=userspace-networking \
      --socket="$TS_DIR/tailscaled.sock" \
      --state="$TS_DIR/tailscaled.state" \
      --socks5-server=127.0.0.1:1055 \
      --outbound-http-proxy-listen=127.0.0.1:1056 \
      >"$TS_DIR/tailscaled.log" 2>&1 < /dev/null &
    sleep 2
  fi

  ensure_rootless_logged_in

  "$BIN_DIR/start-ai-relay-client.sh" "$MAC_HOST" "$MAC_PORT" >"$TS_DIR/ai-relay-client-start.log"
  cat "$TS_DIR/ai-relay-client-start.log"
  CLIENT_URL="${CLIENT_URL:-http://127.0.0.1:8787}"
}

install_system_tailscale() {
  if ! command -v tailscale >/dev/null 2>&1; then
    if command -v apt-get >/dev/null 2>&1; then
      curl -fsSL https://tailscale.com/install.sh | sh
    else
      echo "ERROR: system mode currently only auto-installs Tailscale on apt-based Linux." >&2
      exit 1
    fi
  fi
  if ! tailscale status >/dev/null 2>&1 || tailscale status 2>&1 | grep -Eq "Logged out|Log in at"; then
    sudo tailscale up
  fi
  CLIENT_URL="${CLIENT_URL:-http://${MAC_HOST}:${MAC_PORT}}"
  echo "Testing system Tailscale relay URL: $CLIENT_URL"
  test_url "$CLIENT_URL"
}

setup_clients() {
  if [[ ! -x "$BIN_DIR/setup-linux-client.sh" ]]; then
    echo "ERROR: missing $BIN_DIR/setup-linux-client.sh. Copy tools before running installer." >&2
    exit 1
  fi
  "$BIN_DIR/setup-linux-client.sh" "$CLIENT_URL" "$RELAY_TOKEN"
}

echo "Mode: $MODE"
case "$MODE" in
  rootless) start_rootless ;;
  system) install_system_tailscale ;;
  *) echo "ERROR: unsupported mode: $MODE" >&2; exit 2 ;;
esac

if [[ "$SETUP_CLIENTS" == "1" ]]; then
  setup_clients
fi

cat <<EOF

SSH client deploy complete.

Mode:
  $MODE

Client relay URL:
  $CLIENT_URL

Health check:
  curl $CLIENT_URL/health

Recovery command:
  ~/.local/bin/start-ai-relay-client.sh

EOF
