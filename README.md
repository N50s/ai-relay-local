# AI Relay Local

Minimal local relay for testing a CC Switch-style central routing idea.

## Start

```bash
npm start
```

Health check:

```bash
curl http://127.0.0.1:8787/health
npm run probe:health
```

Probe dashboard:

```text
http://127.0.0.1:8787/probe?token=<RELAY_TOKEN>
```

Use `?hours=2`, `?hours=24`, or `?hours=168` to change the time window.

By default the relay reads the current Claude and Codex providers from:

```text
~/.cc-switch/cc-switch.db
```

Switching providers in CC Switch takes effect on the next relay request.
No API keys are printed by `/health`; it only shows provider names and base URLs.

To disable CC Switch integration and use static `.env` values instead:

```bash
cp .env.example .env
```

then set:

```text
USE_CC_SWITCH_PROVIDERS=false
```

## Endpoints

- `GET /health`
- `POST /codex/v1/chat/completions` -> current Codex provider `base_url` + `/chat/completions`
- `POST /codex/v1/responses` -> current Codex provider `base_url` + `/responses`
- `POST /claude/v1/messages` -> `${ANTHROPIC_BASE_URL}/v1/messages`

The unprefixed paths `/v1/chat/completions`, `/v1/responses`, and `/v1/messages`
also work for quick local client tests.

## Deploy An SSH Client

For a new SSH host, run this from the Mac:

```bash
./deploy-ssh-client.sh user@linux-host
```

For SSH aliases such as `gnode5`:

```bash
./deploy-ssh-client.sh gnode5
```

The deployer detects the Mac Tailscale IP, copies the client scripts, chooses a
deployment mode, configures Codex/Claude, and verifies `/health`.

Modes:

- `system`: if the SSH host has passwordless sudo, install normal Tailscale and
  point clients at the Mac relay URL.
- `rootless`: if the SSH host has no sudo, install Tailscale under `~/.local`,
  run userspace networking, expose `127.0.0.1:8787`, then point clients there.
- `auto`: default. Pick `system` when passwordless sudo is available, otherwise
  use `rootless`.

Force rootless mode:

```bash
./deploy-ssh-client.sh gnode5 --mode rootless
```

If the rootless Tailscale login is not already authenticated, the deployer prints
a Tailscale login link. Open it with the same Tailscale account used on this Mac,
then rerun the deploy command.

After deployment, test on the SSH host:

```bash
curl http://127.0.0.1:8787/health
```

If the SSH host reboots or the rootless processes stop, recover with:

```bash
~/.local/bin/start-ai-relay-client.sh
```

## Configure A Linux Client Manually On The LAN

From this Mac, copy the one-shot script to a Linux host on the same LAN:

```bash
scp setup-linux-client.sh user@linux-host:/tmp/setup-linux-client.sh
ssh user@linux-host 'bash /tmp/setup-linux-client.sh'
```

For localhost/rootless deployments, the default relay URL is:

```text
http://127.0.0.1:8787
```

It configures:

- Codex: `~/.codex/config.toml` and `~/.codex/auth.json`
- Claude: `~/.ai-relay/claude.env`, sourced by shell rc files when present

To override the relay address or token:

```bash
bash /tmp/setup-linux-client.sh http://<relay-host>:8787 your-relay-token
```

## Provider Probe

This project includes the earlier CC Switch probe tool at:

```text
tools/cc_switch_probe.py
```

It reads providers from `~/.cc-switch/cc-switch.db` and stores results in
`~/.cc-switch/probe-results.db`.

List and dry-run the direct upstream checks:

```bash
npm run probe:list
npm run probe:dry-run
```

Run one real low-cost probe against the current upstream providers:

```bash
npm run probe:run
```

Probe the full local relay path instead:

```bash
npm run probe:relay:dry-run
npm run probe:relay
```

`--via-relay` only probes the current Codex and Claude providers because the
relay itself routes to the current CC Switch provider on each request. The relay
token is read from `RELAY_TOKEN` or this project's `.env`.

Reports and dashboard:

```bash
npm run probe:report
npm run probe:dashboard
```

The relay server also exposes a live dashboard from the same result database:

```text
http://127.0.0.1:8787/probe?token=<RELAY_TOKEN>
```

The JSON backing data is available at `/probe.json` with the same token and
`hours` query parameters.

## Auth

If `RELAY_TOKEN` is set, all non-health requests must include:

```text
Authorization: Bearer <RELAY_TOKEN>
```

or:

```text
x-relay-token: <RELAY_TOKEN>
```

## Notes

This MVP intentionally only forwards same-format requests:

- Codex/OpenAI-compatible to OpenAI-compatible upstreams.
- Claude/Anthropic-compatible to Anthropic-compatible upstreams.

Claude <-> OpenAI format conversion, provider switching API, usage logging, and
failover can be added after this basic local path is proven stable.
