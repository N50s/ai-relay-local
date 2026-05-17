#!/usr/bin/env python3
"""
Periodic availability probe for CC Switch providers and ai-relay-local.

The script reads provider configuration from ~/.cc-switch/cc-switch.db, sends a
minimal API request, stores probe results in ~/.cc-switch/probe-results.db, and
can install itself as a macOS launchd job. When --via-relay is used for run/list,
it probes the local relay path instead of calling upstream providers directly.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import plistlib
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - only for older Python builds.
    tomllib = None


HOME = Path.home()
CC_SWITCH_DB = HOME / ".cc-switch" / "cc-switch.db"
RESULT_DB = HOME / ".cc-switch" / "probe-results.db"
DEFAULT_DASHBOARD = HOME / ".cc-switch" / "probe-dashboard.html"
DEFAULT_PROMPT = "ok"
DEFAULT_MAX_OUTPUT_TOKENS = 1
DEFAULT_TIMEOUT = 45
DEFAULT_RELAY_URL = "http://127.0.0.1:8787"
LAUNCHD_LABEL = "com.yfn.cc-switch-probe"
LAUNCHD_PLIST = HOME / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"


@dataclass
class Provider:
    app_type: str
    provider_id: str
    name: str
    settings: dict[str, Any]
    meta: dict[str, Any]
    is_current: bool


@dataclass
class ProbeTarget:
    provider: Provider
    url: str
    headers: dict[str, str]
    body: dict[str, Any]
    model: str
    api_kind: str


def connect_cc_switch() -> sqlite3.Connection:
    if not CC_SWITCH_DB.exists():
        raise SystemExit(f"CC Switch database not found: {CC_SWITCH_DB}")
    return sqlite3.connect(CC_SWITCH_DB)


def connect_results() -> sqlite3.Connection:
    RESULT_DB.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(RESULT_DB)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS probe_results (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            app_type TEXT NOT NULL,
            provider_id TEXT NOT NULL,
            provider_name TEXT NOT NULL,
            url TEXT NOT NULL,
            model TEXT NOT NULL,
            api_kind TEXT NOT NULL,
            success INTEGER NOT NULL,
            status TEXT NOT NULL,
            http_status INTEGER,
            latency_ms INTEGER,
            error TEXT,
            checked_at INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_probe_results_lookup
        ON probe_results(app_type, provider_id, checked_at DESC)
        """
    )
    return conn


def parse_json(value: str | None) -> dict[str, Any]:
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def project_root() -> Path:
    script_dir = Path(__file__).resolve().parent
    if script_dir.name == "tools":
        return script_dir.parent
    return script_dir


def load_dotenv(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if (
            (value.startswith('"') and value.endswith('"'))
            or (value.startswith("'") and value.endswith("'"))
        ):
            value = value[1:-1]
        values[key] = value
    return values


def resolve_relay_token(explicit_token: str | None) -> str:
    if explicit_token:
        return explicit_token
    if os.environ.get("RELAY_TOKEN"):
        return str(os.environ["RELAY_TOKEN"])
    return load_dotenv(project_root() / ".env").get("RELAY_TOKEN", "")


def load_providers(
    app: str,
    all_providers: bool,
    provider_id: str | None,
) -> list[Provider]:
    apps = ["claude", "codex", "gemini", "openclaw", "opencode", "hermes"] if app == "all" else [app]
    placeholders = ",".join("?" for _ in apps)
    conditions = [f"app_type IN ({placeholders})"]
    params: list[Any] = list(apps)

    if provider_id:
        conditions.append("id = ?")
        params.append(provider_id)
    elif not all_providers:
        conditions.append("is_current = 1")

    query = f"""
        SELECT app_type, id, name, settings_config, meta, is_current
        FROM providers
        WHERE {' AND '.join(conditions)}
        ORDER BY app_type, is_current DESC, sort_index, name
    """

    with connect_cc_switch() as conn:
        rows = conn.execute(query, params).fetchall()

    return [
        Provider(
            app_type=row[0],
            provider_id=row[1],
            name=row[2],
            settings=parse_json(row[3]),
            meta=parse_json(row[4]),
            is_current=bool(row[5]),
        )
        for row in rows
    ]


def ensure_url(base_url: str, suffix: str) -> str:
    base = base_url.rstrip("/")
    normalized_suffix = suffix.rstrip("/")
    if base.endswith(normalized_suffix):
        return base
    if base.endswith("/v1") and normalized_suffix.startswith("/v1/"):
        return f"{base}{normalized_suffix[3:]}"
    return f"{base}{suffix}"


def compact_toml_parse(text: str) -> dict[str, Any]:
    if not text.strip():
        return {}
    if tomllib is not None:
        try:
            return tomllib.loads(text)
        except Exception:
            pass

    # Small fallback parser for CC Switch's simple Codex config.toml shape.
    result: dict[str, Any] = {}
    current: dict[str, Any] = result
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            parts = line[1:-1].split(".")
            current = result
            for part in parts:
                current = current.setdefault(part, {})
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if value.lower() == "true":
            parsed: Any = True
        elif value.lower() == "false":
            parsed = False
        else:
            parsed = value
        current[key] = parsed
    return result


def bearer_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "cc-switch-probe/1.0",
    }


def claude_target(provider: Provider, prompt: str, max_output_tokens: int) -> ProbeTarget | None:
    env = provider.settings.get("env") or {}
    token = env.get("ANTHROPIC_AUTH_TOKEN") or env.get("ANTHROPIC_API_KEY")
    base_url = env.get("ANTHROPIC_BASE_URL")
    model = (
        provider.meta.get("testConfig", {}).get("testModel")
        or env.get("ANTHROPIC_DEFAULT_HAIKU_MODEL")
        or env.get("ANTHROPIC_DEFAULT_SONNET_MODEL")
        or env.get("ANTHROPIC_DEFAULT_OPUS_MODEL")
        or "claude-haiku-4-5-20251001"
    )
    if not token or not base_url:
        return None

    headers = bearer_headers(str(token))
    headers["anthropic-version"] = "2023-06-01"
    body = {
        "model": model,
        "max_tokens": max_output_tokens,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
    }
    return ProbeTarget(provider, ensure_url(str(base_url), "/v1/messages"), headers, body, str(model), "anthropic")


def codex_target(
    provider: Provider,
    prompt: str,
    max_output_tokens: int,
    include_reasoning: bool,
) -> ProbeTarget | None:
    auth = provider.settings.get("auth") or {}
    token = auth.get("OPENAI_API_KEY")
    config = compact_toml_parse(str(provider.settings.get("config") or ""))
    provider_key = str(config.get("model_provider") or "")
    model = str(config.get("model") or "gpt-5.4")

    model_providers = config.get("model_providers") or {}
    selected = model_providers.get(provider_key) if isinstance(model_providers, dict) else {}
    if not isinstance(selected, dict):
        selected = {}

    base_url = selected.get("base_url") or selected.get("baseURL") or selected.get("baseUrl")
    env_key = selected.get("env_key") or selected.get("envKey")
    if not token and env_key:
        token = os.environ.get(str(env_key))
    if not token or not base_url:
        return None

    wire_api = str(selected.get("wire_api") or selected.get("wireApi") or "responses").lower()
    headers = bearer_headers(str(token))
    if "chat" in wire_api:
        body = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_output_tokens,
            "stream": False,
        }
        return ProbeTarget(provider, ensure_url(str(base_url), "/v1/chat/completions"), headers, body, model, "openai-chat")

    body = {
        "model": model,
        "input": [{"role": "user", "content": [{"type": "input_text", "text": prompt}]}],
        "max_output_tokens": max_output_tokens,
        "stream": False,
    }
    effort = str(config.get("model_reasoning_effort") or "").strip()
    if include_reasoning and effort:
        body["reasoning"] = {"effort": effort}
    return ProbeTarget(provider, ensure_url(str(base_url), "/v1/responses"), headers, body, model, "openai-responses")


def relay_headers(relay_token: str) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "cc-switch-probe/1.0",
    }
    if relay_token:
        headers["Authorization"] = f"Bearer {relay_token}"
    return headers


def relay_claude_target(
    provider: Provider,
    prompt: str,
    max_output_tokens: int,
    relay_url: str,
    relay_token: str,
) -> ProbeTarget:
    env = provider.settings.get("env") or {}
    model = (
        provider.meta.get("testConfig", {}).get("testModel")
        or env.get("ANTHROPIC_DEFAULT_HAIKU_MODEL")
        or env.get("ANTHROPIC_DEFAULT_SONNET_MODEL")
        or env.get("ANTHROPIC_DEFAULT_OPUS_MODEL")
        or "claude-haiku-4-5-20251001"
    )
    headers = relay_headers(relay_token)
    headers["anthropic-version"] = "2023-06-01"
    body = {
        "model": model,
        "max_tokens": max_output_tokens,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
    }
    return ProbeTarget(
        provider,
        ensure_url(relay_url, "/claude/v1/messages"),
        headers,
        body,
        str(model),
        "relay-anthropic",
    )


def relay_codex_target(
    provider: Provider,
    prompt: str,
    max_output_tokens: int,
    include_reasoning: bool,
    relay_url: str,
    relay_token: str,
) -> ProbeTarget:
    config = compact_toml_parse(str(provider.settings.get("config") or ""))
    provider_key = str(config.get("model_provider") or "")
    model = str(config.get("model") or "gpt-5.4")
    model_providers = config.get("model_providers") or {}
    selected = model_providers.get(provider_key) if isinstance(model_providers, dict) else {}
    if not isinstance(selected, dict):
        selected = {}
    wire_api = str(selected.get("wire_api") or selected.get("wireApi") or "responses").lower()
    headers = relay_headers(relay_token)
    if "chat" in wire_api:
        body = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_output_tokens,
            "stream": False,
        }
        return ProbeTarget(
            provider,
            ensure_url(relay_url, "/codex/v1/chat/completions"),
            headers,
            body,
            model,
            "relay-openai-chat",
        )

    body = {
        "model": model,
        "input": [{"role": "user", "content": [{"type": "input_text", "text": prompt}]}],
        "max_output_tokens": max_output_tokens,
        "stream": False,
    }
    effort = str(config.get("model_reasoning_effort") or "").strip()
    if include_reasoning and effort:
        body["reasoning"] = {"effort": effort}
    return ProbeTarget(
        provider,
        ensure_url(relay_url, "/codex/v1/responses"),
        headers,
        body,
        model,
        "relay-openai-responses",
    )


def relay_target(
    provider: Provider,
    prompt: str,
    max_output_tokens: int,
    include_reasoning: bool,
    relay_url: str,
    relay_token: str,
) -> ProbeTarget | None:
    if not provider.is_current:
        return None
    if provider.app_type in {"claude", "claude-desktop"}:
        return relay_claude_target(provider, prompt, max_output_tokens, relay_url, relay_token)
    if provider.app_type == "codex":
        return relay_codex_target(
            provider,
            prompt,
            max_output_tokens,
            include_reasoning,
            relay_url,
            relay_token,
        )
    return None


def additive_app_target(provider: Provider, prompt: str, max_output_tokens: int) -> ProbeTarget | None:
    base_url = provider.settings.get("baseUrl") or provider.settings.get("base_url")
    token = provider.settings.get("apiKey") or provider.settings.get("api_key")
    api = str(provider.settings.get("api") or "openai-responses").lower()
    models = provider.settings.get("models")
    model = "gpt-5.4"
    if isinstance(models, list) and models:
        first = models[0]
        if isinstance(first, dict):
            model = str(first.get("id") or first.get("name") or model)
        else:
            model = str(first)
    if not base_url or not token:
        return None

    headers = bearer_headers(str(token))
    if "chat" in api:
        body = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_output_tokens,
            "stream": False,
        }
        return ProbeTarget(provider, ensure_url(str(base_url), "/v1/chat/completions"), headers, body, model, "openai-chat")

    body = {
        "model": model,
        "input": [{"role": "user", "content": [{"type": "input_text", "text": prompt}]}],
        "max_output_tokens": max_output_tokens,
        "stream": False,
    }
    return ProbeTarget(provider, ensure_url(str(base_url), "/v1/responses"), headers, body, model, "openai-responses")


def gemini_target(provider: Provider, prompt: str, max_output_tokens: int) -> ProbeTarget | None:
    env = provider.settings.get("env") or {}
    token = env.get("GEMINI_API_KEY") or env.get("GOOGLE_API_KEY")
    base_url = env.get("GEMINI_BASE_URL") or "https://generativelanguage.googleapis.com"
    model = provider.meta.get("testConfig", {}).get("testModel") or env.get("GEMINI_MODEL") or "gemini-3-flash-preview"
    if not token:
        return None
    url = ensure_url(str(base_url), f"/v1beta/models/{model}:generateContent")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "cc-switch-probe/1.0",
    }
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"maxOutputTokens": max_output_tokens},
    }
    url = f"{url}?key={token}"
    return ProbeTarget(provider, url, headers, body, str(model), "gemini")


def build_target(
    provider: Provider,
    prompt: str,
    max_output_tokens: int,
    include_reasoning: bool,
) -> ProbeTarget | None:
    max_output_tokens = max(1, max_output_tokens)
    if provider.app_type in {"claude", "claude-desktop"}:
        return claude_target(provider, prompt, max_output_tokens)
    if provider.app_type == "codex":
        return codex_target(provider, prompt, max_output_tokens, include_reasoning)
    if provider.app_type in {"openclaw", "opencode", "hermes"}:
        return additive_app_target(provider, prompt, max_output_tokens)
    if provider.app_type == "gemini":
        return gemini_target(provider, prompt, max_output_tokens)
    return None


def build_target_from_args(provider: Provider, args: argparse.Namespace) -> ProbeTarget | None:
    max_output_tokens = max(1, args.max_output_tokens)
    if getattr(args, "via_relay", None):
        return relay_target(
            provider,
            args.prompt,
            max_output_tokens,
            args.include_reasoning,
            str(args.via_relay),
            resolve_relay_token(args.relay_token),
        )
    return build_target(provider, args.prompt, max_output_tokens, args.include_reasoning)


def skip_reason(provider: Provider, via_relay: str | None) -> str:
    if via_relay:
        if not provider.is_current:
            return "relay mode can only probe current providers"
        if provider.app_type not in {"claude", "claude-desktop", "codex"}:
            return "relay mode supports codex and claude only"
    return "missing supported credentials/base URL"


def probe(target: ProbeTarget, timeout: int) -> dict[str, Any]:
    encoded = json.dumps(target.body).encode("utf-8")
    request = urllib.request.Request(target.url, data=encoded, headers=target.headers, method="POST")
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response.read(4096)
            latency_ms = int((time.monotonic() - started) * 1000)
            return {
                "success": 200 <= response.status < 300,
                "status": "operational" if 200 <= response.status < 300 else "failed",
                "http_status": response.status,
                "latency_ms": latency_ms,
                "error": None,
            }
    except urllib.error.HTTPError as exc:
        latency_ms = int((time.monotonic() - started) * 1000)
        body = exc.read(1024).decode("utf-8", errors="replace").strip()
        return {
            "success": False,
            "status": "failed",
            "http_status": exc.code,
            "latency_ms": latency_ms,
            "error": body or str(exc),
        }
    except Exception as exc:
        latency_ms = int((time.monotonic() - started) * 1000)
        return {
            "success": False,
            "status": "failed",
            "http_status": None,
            "latency_ms": latency_ms,
            "error": str(exc),
        }


def save_result(conn: sqlite3.Connection, target: ProbeTarget, result: dict[str, Any]) -> None:
    conn.execute(
        """
        INSERT INTO probe_results (
            app_type, provider_id, provider_name, url, model, api_kind,
            success, status, http_status, latency_ms, error, checked_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            target.provider.app_type,
            target.provider.provider_id,
            target.provider.name,
            target.url.split("?", 1)[0],
            target.model,
            target.api_kind,
            1 if result["success"] else 0,
            result["status"],
            result["http_status"],
            result["latency_ms"],
            result["error"],
            int(time.time()),
        ),
    )
    conn.commit()


def cmd_list(args: argparse.Namespace) -> int:
    providers = load_providers(args.app, args.all_providers, args.provider_id)
    if not providers:
        print("No matching providers found.")
        return 1
    for provider in providers:
        target = build_target_from_args(provider, args)
        state = "ready" if target else f"skip: {skip_reason(provider, args.via_relay)}"
        current = "current" if provider.is_current else "not-current"
        print(f"{provider.app_type}\t{provider.name}\t{provider.provider_id}\t{current}\t{state}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    providers = load_providers(args.app, args.all_providers, args.provider_id)
    if not providers:
        print("No matching providers found.")
        return 1

    result_conn = connect_results()
    exit_code = 0
    for provider in providers:
        target = build_target_from_args(provider, args)
        if target is None:
            print(f"SKIP {provider.app_type}/{provider.name}: {skip_reason(provider, args.via_relay)}")
            continue
        if args.dry_run:
            print(f"DRY  {provider.app_type}/{provider.name}: {target.api_kind} {target.url.split('?', 1)[0]} model={target.model}")
            continue

        result = probe(target, args.timeout)
        save_result(result_conn, target, result)
        marker = "OK" if result["success"] else "FAIL"
        http = result["http_status"] if result["http_status"] is not None else "-"
        print(
            f"{marker} {provider.app_type}/{provider.name}: "
            f"http={http} latency={result['latency_ms']}ms model={target.model}"
        )
        if not result["success"]:
            exit_code = 2
    return exit_code


def cmd_report(args: argparse.Namespace) -> int:
    if not RESULT_DB.exists():
        print(f"No probe result database yet: {RESULT_DB}")
        return 1

    since = int(time.time() - args.hours * 3600)
    query = """
        SELECT app_type, provider_name, provider_id,
               COUNT(*) AS total,
               SUM(success) AS ok,
               ROUND(100.0 * SUM(success) / COUNT(*), 2) AS availability_pct,
               ROUND(AVG(latency_ms), 0) AS avg_latency_ms,
               MAX(checked_at) AS last_checked
        FROM probe_results
        WHERE checked_at >= ?
        GROUP BY app_type, provider_id, provider_name
        ORDER BY app_type, provider_name
    """
    with sqlite3.connect(RESULT_DB) as conn:
        rows = conn.execute(query, (since,)).fetchall()

    if not rows:
        print(f"No probe results in the last {args.hours:g} hours.")
        return 0

    print(f"Availability report, last {args.hours:g} hours")
    print("app\tprovider\tchecks\tok\tavailability\tavg_latency\tlast_checked")
    for app_type, name, _provider_id, total, ok, pct, avg_latency, last_checked in rows:
        last = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(last_checked))
        print(f"{app_type}\t{name}\t{total}\t{ok or 0}\t{pct or 0:.2f}%\t{int(avg_latency or 0)}ms\t{last}")
    return 0


def local_time(ts: int | None) -> str:
    if not ts:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def compact_time(ts: int | None) -> str:
    if not ts:
        return "-"
    return time.strftime("%m-%d %H:%M", time.localtime(ts))


def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def truncate(value: str | None, limit: int = 180) -> str:
    if not value:
        return ""
    compact = " ".join(str(value).split())
    return compact if len(compact) <= limit else compact[: limit - 1] + "..."


def status_name(success: int) -> str:
    return "OK" if success else "FAIL"


def status_class(success: int) -> str:
    return "ok" if success else "fail"


def fetch_dashboard_data(hours: float, recent_limit: int) -> tuple[list[sqlite3.Row], list[sqlite3.Row], list[sqlite3.Row]]:
    since = int(time.time() - hours * 3600)
    conn = sqlite3.connect(RESULT_DB)
    conn.row_factory = sqlite3.Row
    with conn:
        summaries = conn.execute(
            """
            SELECT app_type, provider_id, provider_name,
                   COUNT(*) AS total,
                   SUM(success) AS ok,
                   ROUND(100.0 * SUM(success) / COUNT(*), 2) AS availability_pct,
                   ROUND(AVG(latency_ms), 0) AS avg_latency_ms,
                   MIN(latency_ms) AS min_latency_ms,
                   MAX(latency_ms) AS max_latency_ms,
                   MAX(checked_at) AS last_checked,
                   MAX(CASE WHEN success = 1 THEN checked_at END) AS last_success,
                   MAX(CASE WHEN success = 0 THEN checked_at END) AS last_failure
            FROM probe_results
            WHERE checked_at >= ?
            GROUP BY app_type, provider_id, provider_name
            ORDER BY availability_pct DESC, app_type, provider_name
            """,
            (since,),
        ).fetchall()
        recent = conn.execute(
            """
            SELECT app_type, provider_id, provider_name, success, status,
                   http_status, latency_ms, error, checked_at, model, api_kind
            FROM probe_results
            WHERE checked_at >= ?
            ORDER BY checked_at DESC
            LIMIT ?
            """,
            (since, recent_limit),
        ).fetchall()
        failures = conn.execute(
            """
            SELECT app_type, provider_name, http_status, latency_ms, error, checked_at, model
            FROM probe_results
            WHERE checked_at >= ? AND success = 0
            ORDER BY checked_at DESC
            LIMIT 20
            """,
            (since,),
        ).fetchall()
    return summaries, recent, failures


def render_provider_rows(summaries: list[sqlite3.Row]) -> str:
    if not summaries:
        return '<div class="empty">No probe results in this window.</div>'

    max_latency = max(int(row["avg_latency_ms"] or 0) for row in summaries) or 1
    chunks = []
    for row in summaries:
        pct = float(row["availability_pct"] or 0)
        avg_latency = int(row["avg_latency_ms"] or 0)
        latency_width = max(4, min(100, round(avg_latency / max_latency * 100)))
        health = "good" if pct >= 99 else "warn" if pct >= 95 else "bad"
        chunks.append(
            f"""
            <article class="provider-row {health}">
              <div class="provider-title">
                <span class="app-pill">{esc(row['app_type'])}</span>
                <strong>{esc(row['provider_name'])}</strong>
              </div>
              <div class="metric-line">
                <span>Availability</span>
                <b>{pct:.2f}%</b>
              </div>
              <div class="bar availability"><span style="width:{pct:.2f}%"></span></div>
              <div class="metric-line">
                <span>Avg latency</span>
                <b>{avg_latency}ms</b>
              </div>
              <div class="bar latency"><span style="width:{latency_width}%"></span></div>
              <div class="provider-meta">
                <span>{int(row['ok'] or 0)}/{int(row['total'] or 0)} checks OK</span>
                <span>last {esc(compact_time(row['last_checked']))}</span>
              </div>
            </article>
            """
        )
    return "\n".join(chunks)


def render_timeline(recent: list[sqlite3.Row]) -> str:
    if not recent:
        return '<div class="empty">No recent checks yet.</div>'

    by_provider: dict[tuple[str, str], list[sqlite3.Row]] = {}
    for row in reversed(recent):
        by_provider.setdefault((row["app_type"], row["provider_name"]), []).append(row)

    chunks = []
    for (app_type, provider_name), rows in by_provider.items():
        dots = []
        for row in rows[-72:]:
            title = (
                f"{local_time(row['checked_at'])} | {status_name(row['success'])} | "
                f"HTTP {row['http_status'] or '-'} | {row['latency_ms'] or 0}ms"
            )
            dots.append(
                f'<span class="dot {status_class(row["success"])}" title="{esc(title)}"></span>'
            )
        chunks.append(
            f"""
            <div class="timeline-row">
              <div class="timeline-label"><span>{esc(app_type)}</span><strong>{esc(provider_name)}</strong></div>
              <div class="timeline-dots">{''.join(dots)}</div>
            </div>
            """
        )
    return "\n".join(chunks)


def render_recent_table(recent: list[sqlite3.Row]) -> str:
    if not recent:
        return '<div class="empty">No checks to show.</div>'
    rows = []
    for row in recent[:40]:
        rows.append(
            f"""
            <tr>
              <td>{esc(local_time(row['checked_at']))}</td>
              <td><span class="app-pill">{esc(row['app_type'])}</span> {esc(row['provider_name'])}</td>
              <td><span class="status {status_class(row['success'])}">{status_name(row['success'])}</span></td>
              <td>{esc(row['http_status'] or '-')}</td>
              <td>{int(row['latency_ms'] or 0)}ms</td>
              <td>{esc(row['model'])}</td>
            </tr>
            """
        )
    return (
        "<table><thead><tr><th>Time</th><th>Provider</th><th>Status</th><th>HTTP</th>"
        "<th>Latency</th><th>Model</th></tr></thead><tbody>"
        + "\n".join(rows)
        + "</tbody></table>"
    )


def render_failures(failures: list[sqlite3.Row]) -> str:
    if not failures:
        return '<div class="empty success-empty">No failures in this window.</div>'
    chunks = []
    for row in failures:
        chunks.append(
            f"""
            <div class="failure-item">
              <div>
                <strong>{esc(row['app_type'])}/{esc(row['provider_name'])}</strong>
                <span>{esc(local_time(row['checked_at']))} · HTTP {esc(row['http_status'] or '-')} · {int(row['latency_ms'] or 0)}ms</span>
              </div>
              <p>{esc(truncate(row['error']))}</p>
            </div>
            """
        )
    return "\n".join(chunks)


def render_dashboard_html(hours: float, summaries: list[sqlite3.Row], recent: list[sqlite3.Row], failures: list[sqlite3.Row]) -> str:
    total_checks = sum(int(row["total"] or 0) for row in summaries)
    total_ok = sum(int(row["ok"] or 0) for row in summaries)
    overall_pct = (100.0 * total_ok / total_checks) if total_checks else 0.0
    avg_latency_values = [int(row["avg_latency_ms"] or 0) for row in summaries if row["avg_latency_ms"] is not None]
    avg_latency = round(sum(avg_latency_values) / len(avg_latency_values)) if avg_latency_values else 0
    generated_at = local_time(int(time.time()))
    last_checked = max((int(row["last_checked"] or 0) for row in summaries), default=0)
    accent_class = "good" if overall_pct >= 99 else "warn" if overall_pct >= 95 else "bad"

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>CC Switch Probe Dashboard</title>
  <style>
    :root {{
      color-scheme: light;
      --ink: #18202f;
      --muted: #667085;
      --line: #d9dee8;
      --panel: #ffffff;
      --page: #f4f7fb;
      --green: #18825b;
      --red: #c2413b;
      --amber: #b7791f;
      --blue: #2563eb;
      --teal: #0f766e;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font: 14px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      color: var(--ink);
      background: var(--page);
    }}
    header {{
      padding: 28px clamp(18px, 4vw, 44px) 18px;
      border-bottom: 1px solid var(--line);
      background: #fff;
    }}
    h1 {{ margin: 0; font-size: clamp(24px, 3vw, 36px); letter-spacing: 0; }}
    .subhead {{ margin-top: 6px; color: var(--muted); display: flex; flex-wrap: wrap; gap: 10px 18px; }}
    main {{ padding: 22px clamp(18px, 4vw, 44px) 42px; display: grid; gap: 18px; }}
    .summary {{
      display: grid;
      grid-template-columns: repeat(4, minmax(160px, 1fr));
      gap: 12px;
    }}
    .stat, section, .provider-row {{
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      box-shadow: 0 1px 2px rgba(16, 24, 40, .04);
    }}
    .stat {{ padding: 16px; min-height: 104px; }}
    .stat span {{ color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: .04em; }}
    .stat strong {{ display: block; margin-top: 8px; font-size: 28px; }}
    .stat.good strong {{ color: var(--green); }}
    .stat.warn strong {{ color: var(--amber); }}
    .stat.bad strong {{ color: var(--red); }}
    section {{ padding: 18px; }}
    h2 {{ margin: 0 0 14px; font-size: 17px; }}
    .provider-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 12px; }}
    .provider-row {{ padding: 14px; box-shadow: none; }}
    .provider-row.good {{ border-top: 3px solid var(--green); }}
    .provider-row.warn {{ border-top: 3px solid var(--amber); }}
    .provider-row.bad {{ border-top: 3px solid var(--red); }}
    .provider-title {{ display: flex; align-items: center; gap: 8px; margin-bottom: 12px; }}
    .app-pill {{ display: inline-flex; align-items: center; height: 22px; padding: 0 8px; border-radius: 999px; background: #e8eefb; color: #24478f; font-size: 12px; white-space: nowrap; }}
    .metric-line, .provider-meta {{ display: flex; justify-content: space-between; gap: 12px; color: var(--muted); }}
    .metric-line b {{ color: var(--ink); }}
    .provider-meta {{ margin-top: 10px; font-size: 12px; }}
    .bar {{ height: 8px; border-radius: 999px; overflow: hidden; background: #edf1f7; margin: 7px 0 10px; }}
    .bar span {{ display: block; height: 100%; border-radius: inherit; }}
    .bar.availability span {{ background: var(--green); }}
    .bar.latency span {{ background: var(--blue); }}
    .timeline-row {{ display: grid; grid-template-columns: minmax(150px, 220px) 1fr; gap: 14px; align-items: center; padding: 10px 0; border-top: 1px solid #edf0f5; }}
    .timeline-row:first-child {{ border-top: 0; }}
    .timeline-label span {{ color: var(--muted); margin-right: 6px; }}
    .timeline-dots {{ display: flex; flex-wrap: wrap; gap: 5px; min-height: 18px; align-items: center; }}
    .dot {{ width: 11px; height: 11px; border-radius: 50%; display: inline-block; }}
    .dot.ok, .status.ok {{ background: #dff7eb; color: #116846; }}
    .dot.fail, .status.fail {{ background: #ffe1df; color: #9f2d27; }}
    .dot.ok {{ background: var(--green); }}
    .dot.fail {{ background: var(--red); }}
    .status {{ display: inline-flex; align-items: center; min-width: 52px; height: 24px; justify-content: center; border-radius: 999px; font-weight: 700; font-size: 12px; }}
    table {{ width: 100%; border-collapse: collapse; }}
    th, td {{ padding: 10px 8px; border-top: 1px solid #edf0f5; text-align: left; vertical-align: top; }}
    th {{ color: var(--muted); font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: .04em; }}
    .failure-item {{ padding: 12px 0; border-top: 1px solid #edf0f5; }}
    .failure-item:first-child {{ border-top: 0; padding-top: 0; }}
    .failure-item div {{ display: flex; flex-wrap: wrap; justify-content: space-between; gap: 8px; }}
    .failure-item span {{ color: var(--muted); }}
    .failure-item p {{ margin: 8px 0 0; color: #70211d; word-break: break-word; }}
    .empty {{ padding: 18px; border: 1px dashed var(--line); border-radius: 8px; color: var(--muted); background: #fbfcfe; }}
    .success-empty {{ color: var(--green); border-color: #b7e4cf; background: #f3fbf6; }}
    @media (max-width: 820px) {{
      .summary {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
      .timeline-row {{ grid-template-columns: 1fr; gap: 8px; }}
      table {{ display: block; overflow-x: auto; white-space: nowrap; }}
    }}
    @media (max-width: 520px) {{
      .summary {{ grid-template-columns: 1fr; }}
      main {{ padding-inline: 14px; }}
      header {{ padding-inline: 14px; }}
    }}
  </style>
</head>
<body>
  <header>
    <h1>CC Switch Probe Dashboard</h1>
    <div class="subhead">
      <span>Window: last {hours:g} hours</span>
      <span>Generated: {esc(generated_at)}</span>
      <span>Last check: {esc(local_time(last_checked))}</span>
    </div>
  </header>
  <main>
    <div class="summary">
      <div class="stat {accent_class}"><span>Overall Availability</span><strong>{overall_pct:.2f}%</strong></div>
      <div class="stat"><span>Total Checks</span><strong>{total_checks}</strong></div>
      <div class="stat"><span>Successful Checks</span><strong>{total_ok}</strong></div>
      <div class="stat"><span>Average Latency</span><strong>{avg_latency}ms</strong></div>
    </div>

    <section>
      <h2>Provider Health</h2>
      <div class="provider-grid">{render_provider_rows(summaries)}</div>
    </section>

    <section>
      <h2>Recent Timeline</h2>
      {render_timeline(recent)}
    </section>

    <section>
      <h2>Recent Checks</h2>
      {render_recent_table(recent)}
    </section>

    <section>
      <h2>Failures</h2>
      {render_failures(failures)}
    </section>
  </main>
</body>
</html>
"""


def cmd_dashboard(args: argparse.Namespace) -> int:
    if not RESULT_DB.exists():
        print(f"No probe result database yet: {RESULT_DB}")
        return 1

    summaries, recent, failures = fetch_dashboard_data(args.hours, args.recent_limit)
    output = Path(args.output).expanduser()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render_dashboard_html(args.hours, summaries, recent, failures), encoding="utf-8")
    print(f"Dashboard written to: {output}")
    if args.open:
        subprocess.run(["open", str(output)], check=False)
    return 0


def cmd_health(args: argparse.Namespace) -> int:
    url = ensure_url(args.relay_url, "/health")
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "cc-switch-probe/1.0",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=args.timeout) as response:
            body = response.read(1024 * 1024).decode("utf-8", errors="replace").strip()
            print(body)
            return 0 if 200 <= response.status < 300 else 2
    except urllib.error.HTTPError as exc:
        body = exc.read(4096).decode("utf-8", errors="replace").strip()
        print(body or str(exc))
        return 2
    except Exception as exc:
        print(f"Relay health check failed: {exc}")
        return 2


def plist_program_arguments(args: argparse.Namespace) -> list[str]:
    script = str(Path(__file__).resolve())
    cmd = [
        sys.executable,
        script,
        "run",
        "--app",
        args.app,
        "--timeout",
        str(args.timeout),
        "--prompt",
        args.prompt,
    ]
    if args.all_providers:
        cmd.append("--all-providers")
    if args.provider_id:
        cmd.extend(["--provider-id", args.provider_id])
    cmd.extend(["--max-output-tokens", str(args.max_output_tokens)])
    if args.include_reasoning:
        cmd.append("--include-reasoning")
    if args.via_relay:
        cmd.extend(["--via-relay", args.via_relay])
    if args.relay_token:
        cmd.extend(["--relay-token", args.relay_token])
    return cmd


def cmd_install(args: argparse.Namespace) -> int:
    interval_seconds = max(60, int(args.interval_minutes * 60))
    LAUNCHD_PLIST.parent.mkdir(parents=True, exist_ok=True)
    log_path = HOME / ".cc-switch" / "probe-launchd.log"
    err_path = HOME / ".cc-switch" / "probe-launchd.err.log"
    plist = {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": plist_program_arguments(args),
        "StartInterval": interval_seconds,
        "RunAtLoad": True,
        "StandardOutPath": str(log_path),
        "StandardErrorPath": str(err_path),
        "WorkingDirectory": str(Path(__file__).resolve().parent),
        "EnvironmentVariables": {"PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")},
    }
    with LAUNCHD_PLIST.open("wb") as fh:
        plistlib.dump(plist, fh)

    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", str(LAUNCHD_PLIST)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    completed = subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(LAUNCHD_PLIST)], text=True, capture_output=True)
    if completed.returncode != 0:
        print(f"Wrote plist but failed to load launchd job: {completed.stderr.strip()}")
        print(f"Plist: {LAUNCHD_PLIST}")
        return completed.returncode
    subprocess.run(["launchctl", "enable", f"gui/{os.getuid()}/{LAUNCHD_LABEL}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(f"Installed launchd job: {LAUNCHD_LABEL}")
    print(f"Interval: {interval_seconds // 60} minutes")
    print(f"Plist: {LAUNCHD_PLIST}")
    return 0


def cmd_uninstall(_args: argparse.Namespace) -> int:
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", str(LAUNCHD_PLIST)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if LAUNCHD_PLIST.exists():
        LAUNCHD_PLIST.unlink()
    print(f"Uninstalled launchd job: {LAUNCHD_LABEL}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Periodic availability probe for CC Switch providers.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    def add_probe_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--app", default="all", choices=["all", "claude", "codex", "gemini", "openclaw", "opencode", "hermes"])
        p.add_argument("--all-providers", action="store_true", help="Probe all providers instead of only current providers.")
        p.add_argument("--provider-id", help="Probe a specific provider id.")
        p.add_argument("--prompt", default=DEFAULT_PROMPT)
        p.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
        p.add_argument(
            "--max-output-tokens",
            type=int,
            default=DEFAULT_MAX_OUTPUT_TOKENS,
            help="Maximum generated tokens for each probe. Defaults to 1 for cheap checks.",
        )
        p.add_argument(
            "--include-reasoning",
            action="store_true",
            help="Include Codex reasoning effort from CC Switch config. More realistic, but less cheap.",
        )
        p.add_argument(
            "--via-relay",
            metavar="URL",
            help=(
                "Probe current Codex/Claude through ai-relay-local instead of direct upstream. "
                "Example: --via-relay http://127.0.0.1:8787"
            ),
        )
        p.add_argument(
            "--relay-token",
            help="Relay token. Defaults to RELAY_TOKEN env or this project's .env.",
        )

    list_parser = subparsers.add_parser("list", help="List probeable providers.")
    add_probe_args(list_parser)
    list_parser.set_defaults(func=cmd_list)

    run_parser = subparsers.add_parser("run", help="Run probes once and store results.")
    add_probe_args(run_parser)
    run_parser.add_argument("--dry-run", action="store_true", help="Print target URLs without sending requests.")
    run_parser.set_defaults(func=cmd_run)

    report_parser = subparsers.add_parser("report", help="Print availability report from stored results.")
    report_parser.add_argument("--hours", type=float, default=24)
    report_parser.set_defaults(func=cmd_report)

    dashboard_parser = subparsers.add_parser("dashboard", help="Generate a local HTML dashboard.")
    dashboard_parser.add_argument("--hours", type=float, default=24)
    dashboard_parser.add_argument("--recent-limit", type=int, default=200)
    dashboard_parser.add_argument("--output", default=str(DEFAULT_DASHBOARD))
    dashboard_parser.add_argument("--open", action="store_true", help="Open the generated dashboard in the default browser.")
    dashboard_parser.set_defaults(func=cmd_dashboard)

    health_parser = subparsers.add_parser("health", help="Fetch ai-relay-local /health.")
    health_parser.add_argument("--relay-url", default=DEFAULT_RELAY_URL)
    health_parser.add_argument("--timeout", type=int, default=10)
    health_parser.set_defaults(func=cmd_health)

    install_parser = subparsers.add_parser("install", help="Install macOS launchd timer.")
    add_probe_args(install_parser)
    install_parser.add_argument("--interval-minutes", type=float, default=5)
    install_parser.set_defaults(func=cmd_install)

    uninstall_parser = subparsers.add_parser("uninstall", help="Uninstall macOS launchd timer.")
    uninstall_parser.set_defaults(func=cmd_uninstall)
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return int(args.func(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
