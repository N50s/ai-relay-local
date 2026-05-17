#!/usr/bin/env bash
set -euo pipefail

# Configure a Linux client to use this LAN relay for Codex and Claude.
#
# Usage:
#   bash setup-linux-client.sh [relay_url] [relay_token]
#
# Environment overrides:
#   SETUP_CODEX=0          Skip Codex config
#   SETUP_CLAUDE=0         Skip Claude env config
#   INSTALL_SHELL_ENV=0    Do not append Claude env loader to ~/.bashrc or ~/.zshrc
#   CODEX_MODEL=gpt-5.5       Model value written to ~/.codex/config.toml
#   CODEX_PROVIDER=crs        Provider id/name written to ~/.codex/config.toml

DEFAULT_RELAY_URL="http://127.0.0.1:8787"
DEFAULT_RELAY_TOKEN=""

RELAY_URL="${1:-${RELAY_URL:-$DEFAULT_RELAY_URL}}"
RELAY_TOKEN="${2:-${RELAY_TOKEN:-$DEFAULT_RELAY_TOKEN}}"
SETUP_CODEX="${SETUP_CODEX:-1}"
SETUP_CLAUDE="${SETUP_CLAUDE:-1}"
INSTALL_SHELL_ENV="${INSTALL_SHELL_ENV:-1}"
CODEX_MODEL="${CODEX_MODEL:-gpt-5.5}"
CODEX_PROVIDER="${CODEX_PROVIDER:-crs}"

RELAY_URL="${RELAY_URL%/}"
CODEX_BASE_URL="$RELAY_URL/codex/v1"
CLAUDE_BASE_URL="$RELAY_URL/claude"

if [[ -z "$RELAY_TOKEN" ]]; then
  echo "ERROR: relay token is empty." >&2
  exit 1
fi

timestamp() {
  date +"%Y%m%d_%H%M%S"
}

backup_file() {
  local path="$1"
  if [[ -f "$path" ]]; then
    cp "$path" "$path.bak.$(timestamp)"
  fi
}

need_python() {
  if ! command -v python3 >/dev/null 2>&1; then
    echo "ERROR: python3 is required for Codex config editing." >&2
    exit 1
  fi
}

test_relay() {
  if command -v curl >/dev/null 2>&1; then
    echo "Checking relay health: $RELAY_URL/health"
    if ! curl -fsS --max-time 5 "$RELAY_URL/health" >/dev/null; then
      echo "WARNING: relay health check failed. Continuing config anyway." >&2
    fi
  else
    echo "curl not found; skipping relay health check."
  fi
}

configure_codex() {
  need_python

  local codex_dir="$HOME/.codex"
  local config_path="$codex_dir/config.toml"
  local auth_path="$codex_dir/auth.json"

  mkdir -p "$codex_dir"
  [[ -f "$config_path" ]] || touch "$config_path"
  [[ -f "$auth_path" ]] || printf '{}\n' > "$auth_path"

  backup_file "$config_path"
  backup_file "$auth_path"

  CODEX_CONFIG_PATH="$config_path" \
  CODEX_AUTH_PATH="$auth_path" \
  CODEX_BASE_URL="$CODEX_BASE_URL" \
  CODEX_MODEL="$CODEX_MODEL" \
  CODEX_PROVIDER="$CODEX_PROVIDER" \
  RELAY_TOKEN="$RELAY_TOKEN" \
  python3 <<'PY'
import json
import os
import re
from pathlib import Path

config_path = Path(os.environ["CODEX_CONFIG_PATH"])
auth_path = Path(os.environ["CODEX_AUTH_PATH"])
base_url = os.environ["CODEX_BASE_URL"]
model = os.environ["CODEX_MODEL"]
provider_name = os.environ["CODEX_PROVIDER"]
token = os.environ["RELAY_TOKEN"]

text = config_path.read_text() if config_path.exists() else ""
lines = text.splitlines()

top = []
sections = []
in_top = True
current = []
current_header = None

for line in lines:
    if re.match(r"^\s*\[", line):
        in_top = False
        if current:
            sections.append((current_header, current))
        current_header = line.strip()
        current = [line]
    elif in_top:
        top.append(line)
    else:
        current.append(line)

if current:
    sections.append((current_header, current))

managed_keys = {
    "model_provider",
    "model",
    "preferred_auth_method",
    "disable_response_storage",
}

def key_of(line: str):
    match = re.match(r"^\s*([A-Za-z0-9_]+)\s*=", line)
    return match.group(1) if match else None

top = [line for line in top if key_of(line) not in managed_keys]

sections = [
    (header, body)
    for header, body in sections
    if header not in {f"[model_providers.{provider_name}]", "[model_providers.local-relay]"}
]

managed_top = [
    f'model_provider = "{provider_name}"',
    f'model = "{model}"',
    'preferred_auth_method = "apikey"',
    "disable_response_storage = true",
]

provider_block = [
    f"[model_providers.{provider_name}]",
    f'name = "{provider_name}"',
    f'base_url = "{base_url}"',
    'wire_api = "responses"',
    "requires_openai_auth = true",
]

out = []
out.extend(managed_top)
if top:
    out.append("")
    out.extend(top)
out.append("")
out.extend(provider_block)
for _header, body in sections:
    out.append("")
    out.extend(body)

config_path.write_text("\n".join(out).rstrip() + "\n")

try:
    auth = json.loads(auth_path.read_text() or "{}")
    if not isinstance(auth, dict):
        auth = {}
except Exception:
    auth = {}

auth["OPENAI_API_KEY"] = token
auth_path.write_text(json.dumps(auth, indent=2) + "\n")
PY

  echo "Configured Codex:"
  echo "  $config_path"
  echo "  $auth_path"
}

configure_claude() {
  local relay_dir="$HOME/.ai-relay"
  local env_path="$relay_dir/claude.env"
  local claude_dir="$HOME/.claude"
  local settings_path="$claude_dir/settings.json"
  mkdir -p "$relay_dir"
  mkdir -p "$claude_dir"
  backup_file "$env_path"
  backup_file "$settings_path"

  cat > "$env_path" <<EOF
export ANTHROPIC_BASE_URL="$CLAUDE_BASE_URL"
export ANTHROPIC_API_KEY="$RELAY_TOKEN"
export ANTHROPIC_AUTH_TOKEN="$RELAY_TOKEN"
EOF

  chmod 600 "$env_path"

  CLAUDE_SETTINGS_PATH="$settings_path" \
  CLAUDE_BASE_URL="$CLAUDE_BASE_URL" \
  RELAY_TOKEN="$RELAY_TOKEN" \
  python3 <<'PY'
import json
import os
from pathlib import Path

settings_path = Path(os.environ["CLAUDE_SETTINGS_PATH"])
base_url = os.environ["CLAUDE_BASE_URL"]
token = os.environ["RELAY_TOKEN"]

try:
    settings = json.loads(settings_path.read_text() or "{}") if settings_path.exists() else {}
    if not isinstance(settings, dict):
        settings = {}
except Exception:
    settings = {}

env = settings.get("env")
if not isinstance(env, dict):
    env = {}

env.update({
    "ANTHROPIC_BASE_URL": base_url,
    "ANTHROPIC_API_KEY": token,
    "ANTHROPIC_AUTH_TOKEN": token,
    # Keep the Linux Claude client aligned with the current CC Switch Claude provider.
    # The relay itself does not map Claude model names.
    "ANTHROPIC_MODEL": "deepseek-v4-pro[1m]",
    "ANTHROPIC_DEFAULT_SONNET_MODEL": "deepseek-v4-pro[1m]",
    "ANTHROPIC_DEFAULT_OPUS_MODEL": "deepseek-v4-pro[1m]",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "deepseek-v4-flash",
    "CLAUDE_CODE_SUBAGENT_MODEL": "deepseek-v4-flash",
    "CLAUDE_CODE_EFFORT_LEVEL": "max",
})

for key in ["ANTHROPIC_REASONING_MODEL"]:
    env.pop(key, None)

settings["env"] = env
settings_path.write_text(json.dumps(settings, indent=2, ensure_ascii=False) + "\n")
PY

  if [[ "$INSTALL_SHELL_ENV" == "1" ]]; then
    local marker='[ -f "$HOME/.ai-relay/claude.env" ] && . "$HOME/.ai-relay/claude.env"'
    for rc in "$HOME/.bashrc" "$HOME/.zshrc"; do
      if [[ -f "$rc" ]] && ! grep -Fq "$marker" "$rc"; then
        {
          echo ""
          echo "# AI relay Claude environment"
          echo "$marker"
        } >> "$rc"
      fi
    done
  fi

  echo "Configured Claude env:"
  echo "  $env_path"
  echo "  $settings_path"
}

test_relay

if [[ "$SETUP_CODEX" == "1" ]]; then
  configure_codex
fi

if [[ "$SETUP_CLAUDE" == "1" ]]; then
  configure_claude
fi

cat <<EOF

Done.

Relay URL:
  $RELAY_URL

Codex base URL:
  $CODEX_BASE_URL

Claude base URL:
  $CLAUDE_BASE_URL

For Claude in the current shell, run:
  source "$HOME/.ai-relay/claude.env"

EOF
