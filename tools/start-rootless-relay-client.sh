#!/usr/bin/env bash
set -euo pipefail

# Start a rootless Tailscale userspace daemon plus a localhost relay forward.
# Intended for Linux hosts where the user has no sudo permission.

TAILSCALE_DIR="${TAILSCALE_DIR:-$HOME/.local/tailscale}"
FORWARD_SCRIPT="${FORWARD_SCRIPT:-$HOME/.local/bin/ai-relay-forward.py}"
TARGET_HOST="${1:-${TARGET_HOST:-}}"
TARGET_PORT="${2:-${TARGET_PORT:-8787}}"
LISTEN_HOST="${LISTEN_HOST:-127.0.0.1}"
LISTEN_PORT="${LISTEN_PORT:-8787}"
SOCKS_HOST="${SOCKS_HOST:-127.0.0.1}"
SOCKS_PORT="${SOCKS_PORT:-1055}"
HTTP_PROXY_PORT="${HTTP_PROXY_PORT:-1056}"

mkdir -p "$TAILSCALE_DIR"

if [[ -z "$TARGET_HOST" ]]; then
  echo "Usage: start-ai-relay-client.sh <mac-tailscale-ip-or-host> [port]" >&2
  echo "Or set TARGET_HOST in the environment." >&2
  exit 2
fi

if [[ ! -x "$TAILSCALE_DIR/tailscale" || ! -x "$TAILSCALE_DIR/tailscaled" ]]; then
  echo "Missing Tailscale binaries in $TAILSCALE_DIR" >&2
  echo "Install them first, or copy this project's setup notes." >&2
  exit 1
fi

if [[ ! -x "$FORWARD_SCRIPT" ]]; then
  echo "Missing forward script: $FORWARD_SCRIPT" >&2
  exit 1
fi

if ! pgrep -u "$USER" -f "$TAILSCALE_DIR/tailscaled" >/dev/null 2>&1; then
  nohup "$TAILSCALE_DIR/tailscaled" \
    --tun=userspace-networking \
    --socket="$TAILSCALE_DIR/tailscaled.sock" \
    --state="$TAILSCALE_DIR/tailscaled.state" \
    --socks5-server="$SOCKS_HOST:$SOCKS_PORT" \
    --outbound-http-proxy-listen="$SOCKS_HOST:$HTTP_PROXY_PORT" \
    >"$TAILSCALE_DIR/tailscaled.log" 2>&1 < /dev/null &
  sleep 2
fi

TAILSCALE_STATUS="$("$TAILSCALE_DIR/tailscale" --socket="$TAILSCALE_DIR/tailscaled.sock" status 2>&1 || true)"
if grep -Eq "Logged out|Log in at|not authenticated|NeedsLogin" <<<"$TAILSCALE_STATUS"; then
  "$TAILSCALE_DIR/tailscale" --socket="$TAILSCALE_DIR/tailscaled.sock" up --hostname="$(hostname)-userspace"
fi

if ! pgrep -u "$USER" -f "$FORWARD_SCRIPT .*--listen-port $LISTEN_PORT" >/dev/null 2>&1; then
  nohup python3 "$FORWARD_SCRIPT" \
    --listen-host "$LISTEN_HOST" \
    --listen-port "$LISTEN_PORT" \
    --socks-host "$SOCKS_HOST" \
    --socks-port "$SOCKS_PORT" \
    --target-host "$TARGET_HOST" \
    --target-port "$TARGET_PORT" \
    >"$TAILSCALE_DIR/ai-relay-forward.log" 2>&1 < /dev/null &
  sleep 1
fi

echo "Tailscale status:"
"$TAILSCALE_DIR/tailscale" --socket="$TAILSCALE_DIR/tailscaled.sock" status
echo
echo "Relay health:"
curl -fsS "http://$LISTEN_HOST:$LISTEN_PORT/health"
