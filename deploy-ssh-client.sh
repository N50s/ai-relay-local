#!/usr/bin/env bash
set -euo pipefail

# Mac-side one-command deployer for SSH clients.
#
# Examples:
#   ./deploy-ssh-client.sh gnode5
#   ./deploy-ssh-client.sh user@host --mode rootless
#   ./deploy-ssh-client.sh user@host --mac-host <mac-tailscale-ip>

usage() {
  cat <<'EOF'
Usage:
  deploy-ssh-client.sh SSH_HOST [options]

Options:
  --mac-host HOST       Mac relay host/IP visible to the SSH host.
  --mac-port PORT       Mac relay port. Default: 8787.
  --relay-token TOKEN   Relay token. Defaults to RELAY_TOKEN in .env.
  --mode MODE           auto, rootless, or system. Default: auto.
  --no-setup-clients    Only configure networking, not Codex/Claude.
  --help                Show this help.
EOF
}

if [[ $# -lt 1 ]]; then
  usage >&2
  exit 2
fi

SSH_HOST="$1"
shift

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MAC_PORT="8787"
MODE="auto"
SETUP_CLIENTS="1"
RELAY_TOKEN=""
MAC_HOST=""

if [[ -f "$SCRIPT_DIR/.env" ]]; then
  RELAY_TOKEN="$(awk -F= '/^RELAY_TOKEN=/{print $2; exit}' "$SCRIPT_DIR/.env")"
fi

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mac-host) MAC_HOST="${2:-}"; shift 2 ;;
    --mac-port) MAC_PORT="${2:-}"; shift 2 ;;
    --relay-token) RELAY_TOKEN="${2:-}"; shift 2 ;;
    --mode) MODE="${2:-}"; shift 2 ;;
    --no-setup-clients) SETUP_CLIENTS="0"; shift ;;
    --help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -z "$RELAY_TOKEN" && "$SETUP_CLIENTS" == "1" ]]; then
  echo "ERROR: relay token is empty. Set RELAY_TOKEN in .env or pass --relay-token." >&2
  exit 2
fi

detect_mac_host() {
  if command -v tailscale >/dev/null 2>&1; then
    local ip
    ip="$(tailscale ip -4 2>/dev/null | head -1 || true)"
    if [[ -n "$ip" ]]; then
      printf '%s\n' "$ip"
      return 0
    fi
  fi
  if command -v ipconfig >/dev/null 2>&1; then
    ipconfig getifaddr en0 2>/dev/null && return 0
  fi
  return 1
}

MAC_HOST="${MAC_HOST:-$(detect_mac_host || true)}"
if [[ -z "$MAC_HOST" ]]; then
  echo "ERROR: could not detect Mac host. Pass --mac-host." >&2
  exit 2
fi

echo "Deploying ai-relay client to: $SSH_HOST"
echo "Mac relay target: $MAC_HOST:$MAC_PORT"
echo "Mode: $MODE"

ssh "$SSH_HOST" 'mkdir -p "$HOME/.local/bin" "$HOME/.local/tailscale"'
scp \
  "$SCRIPT_DIR/setup-linux-client.sh" \
  "$SCRIPT_DIR/tools/install-ssh-client.sh" \
  "$SCRIPT_DIR/tools/start-rootless-relay-client.sh" \
  "$SCRIPT_DIR/tools/socks_tcp_forward.py" \
  "$SSH_HOST:~/.local/bin/"

ssh "$SSH_HOST" '
  set -e
  chmod +x "$HOME/.local/bin/setup-linux-client.sh" \
    "$HOME/.local/bin/install-ssh-client.sh" \
    "$HOME/.local/bin/start-rootless-relay-client.sh" \
    "$HOME/.local/bin/socks_tcp_forward.py"
  ln -sf "$HOME/.local/bin/start-rootless-relay-client.sh" "$HOME/.local/bin/start-ai-relay-client.sh"
  ln -sf "$HOME/.local/bin/socks_tcp_forward.py" "$HOME/.local/bin/ai-relay-forward.py"
'

REMOTE_ARGS=(
  "~/.local/bin/install-ssh-client.sh"
  --mac-host "$MAC_HOST"
  --mac-port "$MAC_PORT"
  --mode "$MODE"
)

if [[ "$SETUP_CLIENTS" == "1" ]]; then
  REMOTE_ARGS+=(--setup-clients --relay-token "$RELAY_TOKEN")
else
  REMOTE_ARGS+=(--no-setup-clients)
fi

ssh "$SSH_HOST" "$(printf '%q ' "${REMOTE_ARGS[@]}")"
