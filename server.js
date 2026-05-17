import http from "node:http";
import { Readable } from "node:stream";
import { readFileSync, existsSync } from "node:fs";
import { execFileSync } from "node:child_process";
import { homedir } from "node:os";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const __dirname = dirname(fileURLToPath(import.meta.url));
loadDotEnv(join(__dirname, ".env"));

const config = {
  host: env("HOST", "127.0.0.1"),
  port: Number(env("PORT", "8787")),
  relayToken: env("RELAY_TOKEN", ""),
  openaiBaseUrl: stripTrailingSlash(env("OPENAI_BASE_URL", "https://api.openai.com")),
  openaiApiKey: env("OPENAI_API_KEY", ""),
  anthropicBaseUrl: stripTrailingSlash(
    env("ANTHROPIC_BASE_URL", "https://api.anthropic.com"),
  ),
  anthropicApiKey: env("ANTHROPIC_API_KEY", ""),
  anthropicVersion: env("ANTHROPIC_VERSION", "2023-06-01"),
  useCcSwitchProviders: envBool("USE_CC_SWITCH_PROVIDERS", true),
  ccSwitchDb: env("CC_SWITCH_DB", join(homedir(), ".cc-switch", "cc-switch.db")),
  probeResultDb: env("PROBE_RESULT_DB", join(homedir(), ".cc-switch", "probe-results.db")),
};

const server = http.createServer(async (req, res) => {
  try {
    await route(req, res);
  } catch (error) {
    console.error("[relay] request failed:", error);
    sendJson(res, 500, {
      error: "relay_internal_error",
      message: error instanceof Error ? error.message : String(error),
    });
  }
});

server.listen(config.port, config.host, () => {
  console.log(`AI relay listening on http://${config.host}:${config.port}`);
  console.log(`Health check: curl http://${config.host}:${config.port}/health`);
});

async function route(req, res) {
  const url = new URL(req.url ?? "/", `http://${req.headers.host ?? "localhost"}`);

  if (req.method === "GET" && url.pathname === "/health") {
    return sendJson(res, 200, {
      ok: true,
      service: "ai-relay-local",
      configSource: config.useCcSwitchProviders ? "cc-switch" : "env",
      upstreams: {
        codex: providerStatus("codex"),
        claude: providerStatus("claude"),
      },
    });
  }

  if (req.method === "GET" && url.pathname === "/probe") {
    if (!authorizeDashboard(req, url)) {
      return sendJson(res, 401, {
        error: "unauthorized",
        message: "Open with /probe?token=<RELAY_TOKEN> or send Authorization: Bearer <RELAY_TOKEN>",
      });
    }
    return sendHtml(res, 200, renderProbeDashboard(readProbeDashboardData(url)));
  }

  if (req.method === "GET" && url.pathname === "/probe.json") {
    if (!authorizeDashboard(req, url)) {
      return sendJson(res, 401, {
        error: "unauthorized",
        message: "Missing or invalid relay token",
      });
    }
    return sendJson(res, 200, readProbeDashboardData(url));
  }

  if (req.method === "GET" && url.pathname === "/summary") {
    if (!authorizeDashboard(req, url)) {
      return sendJson(res, 401, {
        error: "unauthorized",
        message: "Open with /summary?token=<RELAY_TOKEN> or send Authorization: Bearer <RELAY_TOKEN>",
      });
    }
    return sendHtml(res, 200, renderSummaryPage(readProbeDashboardData(url)));
  }

  if (req.method === "GET" && url.pathname === "/settings") {
    if (!authorizeDashboard(req, url)) {
      return sendJson(res, 401, {
        error: "unauthorized",
        message: "Open with /settings?token=<RELAY_TOKEN> or send Authorization: Bearer <RELAY_TOKEN>",
      });
    }
    return sendHtml(res, 200, renderSettingsPage(url));
  }

  if (req.method === "POST" && url.pathname.startsWith("/settings/probe/")) {
    if (!authorizeDashboard(req, url)) {
      return sendJson(res, 401, {
        error: "unauthorized",
        message: "Missing or invalid relay token",
      });
    }
    const action = url.pathname.endsWith("/start")
      ? "start"
      : url.pathname.endsWith("/stop")
        ? "stop"
        : "";
    if (!action) return sendJson(res, 404, { error: "not_found" });
    const result = setProbeSchedule(action === "start");
    if (acceptsHtml(req)) {
      const tokenQuery = config.relayToken ? `?token=${encodeURIComponent(config.relayToken)}` : "";
      res.statusCode = 303;
      res.setHeader("location", `/settings${tokenQuery}`);
      return res.end();
    }
    return sendJson(res, result.ok ? 200 : 500, result);
  }

  if (!authorize(req)) {
    return sendJson(res, 401, {
      error: "unauthorized",
      message: "Missing or invalid relay token",
    });
  }

  if (req.method !== "POST") {
    return sendJson(res, 405, { error: "method_not_allowed" });
  }

  if (isCodexPath(url.pathname)) {
    return proxyOpenAI(req, res, normalizeCodexPath(url));
  }

  if (isClaudePath(url.pathname)) {
    return proxyAnthropic(req, res, normalizeClaudePath(url));
  }

  return sendJson(res, 404, {
    error: "not_found",
    message: "Supported: /health, /probe, /summary, /settings, /codex/v1/chat/completions, /codex/v1/responses, /claude/v1/messages",
  });
}

async function proxyOpenAI(req, res, upstreamPath) {
  const provider = getCodexProvider();
  if (!provider.apiKey) {
    return sendJson(res, 503, {
      error: "missing_openai_api_key",
      message: config.useCcSwitchProviders
        ? "Current CC Switch Codex provider has no OPENAI_API_KEY"
        : "Set OPENAI_API_KEY in .env",
    });
  }

  const target = joinCodexBaseAndPath(provider, upstreamPath);
  const headers = buildForwardHeaders(req.headers);
  headers.set("authorization", `Bearer ${provider.apiKey}`);
  headers.set("content-type", firstHeader(req.headers["content-type"]) ?? "application/json");

  return proxyFetch(req, res, target, headers, provider.name);
}

async function proxyAnthropic(req, res, upstreamPath) {
  const provider = getClaudeProvider();
  if (!provider.apiKey) {
    return sendJson(res, 503, {
      error: "missing_anthropic_api_key",
      message: config.useCcSwitchProviders
        ? "Current CC Switch Claude provider has no ANTHROPIC_AUTH_TOKEN or ANTHROPIC_API_KEY"
        : "Set ANTHROPIC_API_KEY in .env",
    });
  }

  const target = joinBaseAndPath(provider.baseUrl, upstreamPath);
  const headers = buildForwardHeaders(req.headers);
  headers.set("x-api-key", provider.apiKey);
  headers.set(
    "anthropic-version",
    firstHeader(req.headers["anthropic-version"]) ?? config.anthropicVersion,
  );
  headers.set("content-type", firstHeader(req.headers["content-type"]) ?? "application/json");

  return proxyFetch(req, res, target, headers, provider.name);
}

async function proxyFetch(req, res, target, headers, providerName) {
  console.log(`[relay] ${req.method} ${req.url} -> ${providerName} ${target}`);

  const upstream = await fetch(target, {
    method: req.method,
    headers,
    body: req,
    duplex: "half",
  });

  res.statusCode = upstream.status;
  upstream.headers.forEach((value, key) => {
    if (!isHopByHopHeader(key)) {
      res.setHeader(key, value);
    }
  });

  if (!upstream.body) {
    return res.end();
  }

  Readable.fromWeb(upstream.body).pipe(res);
}

function buildForwardHeaders(input) {
  const headers = new Headers();
  for (const [rawKey, rawValue] of Object.entries(input)) {
    const key = rawKey.toLowerCase();
    if (isHopByHopHeader(key) || key === "host" || key === "content-length") {
      continue;
    }
    if (
      key === "authorization" ||
      key === "x-api-key" ||
      key === "x-goog-api-key" ||
      key === "x-relay-token"
    ) {
      continue;
    }
    if (Array.isArray(rawValue)) {
      for (const value of rawValue) headers.append(rawKey, value);
    } else if (rawValue !== undefined) {
      headers.set(rawKey, rawValue);
    }
  }
  return headers;
}

function isCodexPath(pathname) {
  return [
    "/codex/v1/chat/completions",
    "/codex/v1/responses",
    "/v1/chat/completions",
    "/v1/responses",
  ].includes(pathname);
}

function normalizeCodexPath(url) {
  const path = url.pathname.startsWith("/codex")
    ? url.pathname.slice("/codex".length)
    : url.pathname;
  return `${path}${url.search}`;
}

function isClaudePath(pathname) {
  return ["/claude/v1/messages", "/v1/messages"].includes(pathname);
}

function normalizeClaudePath(url) {
  const path = url.pathname.startsWith("/claude")
    ? url.pathname.slice("/claude".length)
    : url.pathname;
  return `${path}${url.search}`;
}

function authorize(req) {
  if (!config.relayToken) return true;
  const auth = firstHeader(req.headers.authorization) ?? "";
  const bearer = auth.startsWith("Bearer ") ? auth.slice("Bearer ".length) : "";
  const relayToken = firstHeader(req.headers["x-relay-token"]) ?? "";
  const apiKey = firstHeader(req.headers["x-api-key"]) ?? "";
  return (
    bearer === config.relayToken ||
    relayToken === config.relayToken ||
    apiKey === config.relayToken
  );
}

function authorizeDashboard(req, url) {
  if (authorize(req)) return true;
  return config.relayToken && url.searchParams.get("token") === config.relayToken;
}

function acceptsHtml(req) {
  return String(firstHeader(req.headers.accept) || "").includes("text/html");
}

function firstHeader(value) {
  if (Array.isArray(value)) return value[0];
  return value;
}

function providerStatus(appType) {
  try {
    const provider = appType === "codex" ? getCodexProvider() : getClaudeProvider();
    return {
      ok: Boolean(provider.apiKey && provider.baseUrl),
      name: provider.name,
      baseUrl: provider.baseUrl,
      ...(provider.wireApi ? { wireApi: provider.wireApi } : {}),
    };
  } catch (error) {
    return {
      ok: false,
      error: error instanceof Error ? error.message : String(error),
    };
  }
}

function readProbeDashboardData(url) {
  const hours = clampNumber(Number(url.searchParams.get("hours") || 24), 1, 720);
  const since = Math.floor(Date.now() / 1000 - hours * 3600);
  const dbExists = existsSync(config.probeResultDb);
  const base = {
    ok: dbExists,
    service: "ai-relay-local",
    generatedAt: Math.floor(Date.now() / 1000),
    hours,
    resultDb: config.probeResultDb,
    upstreams: {
      codex: providerStatus("codex"),
      claude: providerStatus("claude"),
    },
    summaries: [],
    recent: [],
    failures: [],
  };

  if (!dbExists) {
    return {
      ...base,
      error: `Probe result database not found: ${config.probeResultDb}`,
    };
  }

  try {
    const summaries = readSqliteJson(
      config.probeResultDb,
      `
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
      WHERE checked_at >= ${since}
      GROUP BY app_type, provider_id, provider_name
      ORDER BY app_type, provider_name
      `,
    );
    const recent = readSqliteJson(
      config.probeResultDb,
      `
      SELECT app_type, provider_id, provider_name, success, status,
             http_status, latency_ms, error, checked_at, model, api_kind
      FROM probe_results
      WHERE checked_at >= ${since}
      ORDER BY checked_at DESC
      LIMIT 160
      `,
    );
    const failures = readSqliteJson(
      config.probeResultDb,
      `
      SELECT app_type, provider_name, http_status, latency_ms, error, checked_at, model, api_kind
      FROM probe_results
      WHERE checked_at >= ${since} AND success = 0
      ORDER BY checked_at DESC
      LIMIT 30
      `,
    );
    return { ...base, summaries, recent, failures };
  } catch (error) {
    return {
      ...base,
      ok: false,
      error: error instanceof Error ? error.message : String(error),
    };
  }
}

function readSqliteJson(dbPath, sql) {
  const output = execFileSync("sqlite3", ["-json", dbPath, sql], {
    encoding: "utf8",
    maxBuffer: 1024 * 1024 * 8,
  });
  return JSON.parse(output || "[]");
}

function probeScheduleStatus() {
  const label = "com.yfn.cc-switch-probe";
  const plist = join(homedir(), "Library", "LaunchAgents", `${label}.plist`);
  const exists = existsSync(plist);
  let loaded = false;
  let raw = "";
  try {
    raw = execFileSync("launchctl", ["print", `gui/${process.getuid()}/${label}`], {
      encoding: "utf8",
      stdio: ["ignore", "pipe", "pipe"],
      maxBuffer: 1024 * 1024,
    });
    loaded = true;
  } catch {
    loaded = false;
  }
  return {
    label,
    plist,
    exists,
    loaded,
    runningText: loaded ? "enabled" : "disabled",
    startIntervalSeconds: exists ? readProbeInterval(plist) : null,
    raw,
  };
}

function readProbeInterval(plist) {
  try {
    const output = execFileSync("plutil", ["-extract", "StartInterval", "raw", "-o", "-", plist], {
      encoding: "utf8",
      stdio: ["ignore", "pipe", "ignore"],
    }).trim();
    const value = Number(output);
    return Number.isFinite(value) ? value : null;
  } catch {
    return null;
  }
}

function setProbeSchedule(enabled) {
  const status = probeScheduleStatus();
  if (!status.exists) {
    return {
      ok: false,
      action: enabled ? "start" : "stop",
      message: `Probe plist not found: ${status.plist}`,
    };
  }
  try {
    if (enabled) {
      execFileSync("launchctl", ["bootstrap", `gui/${process.getuid()}`, status.plist], {
        stdio: ["ignore", "pipe", "pipe"],
      });
      execFileSync("launchctl", ["enable", `gui/${process.getuid()}/${status.label}`], {
        stdio: ["ignore", "pipe", "pipe"],
      });
      execFileSync("launchctl", ["kickstart", "-k", `gui/${process.getuid()}/${status.label}`], {
        stdio: ["ignore", "pipe", "pipe"],
      });
    } else {
      execFileSync("launchctl", ["bootout", `gui/${process.getuid()}`, status.plist], {
        stdio: ["ignore", "pipe", "pipe"],
      });
    }
    return {
      ok: true,
      action: enabled ? "start" : "stop",
      status: probeScheduleStatus(),
    };
  } catch (error) {
    const stderr = error && typeof error === "object" && "stderr" in error
      ? String(error.stderr || "")
      : "";
    const alreadyLoaded = enabled && /already|in progress|exists/i.test(stderr);
    const notLoaded = !enabled && /No such process|not found|Could not find/i.test(stderr);
    if (alreadyLoaded || notLoaded) {
      return {
        ok: true,
        action: enabled ? "start" : "stop",
        status: probeScheduleStatus(),
      };
    }
    return {
      ok: false,
      action: enabled ? "start" : "stop",
      message: stderr || (error instanceof Error ? error.message : String(error)),
    };
  }
}

function renderProbeDashboard(data) {
  const totalChecks = sum(data.summaries, "total");
  const okChecks = sum(data.summaries, "ok");
  const availability = totalChecks ? (okChecks / totalChecks) * 100 : 0;
  const avgLatency = average(data.summaries.map((row) => Number(row.avg_latency_ms || 0)));
  const lastChecked = Math.max(...data.summaries.map((row) => Number(row.last_checked || 0)), 0);
  const token = config.relayToken ? "&token=" + encodeURIComponent(config.relayToken) : "";
  const hourLinks = [2, 24, 168].map((hours) => {
    const active = Number(data.hours) === hours ? " active" : "";
    const label = hours === 168 ? "7d" : `${hours}h`;
    return `<a class="seg${active}" href="/probe?hours=${hours}${token}">${label}</a>`;
  }).join("");

  return `<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="refresh" content="60">
  <title>AI Relay Probe</title>
  <style>
    :root {
      color-scheme: light;
      --text: #172033;
      --muted: #657084;
      --line: #d9e0ea;
      --page: #f6f8fb;
      --panel: #ffffff;
      --green: #16734f;
      --red: #bf3f3a;
      --amber: #a96816;
      --blue: #2563eb;
      --teal: #0f766e;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font: 14px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      color: var(--text);
      background: var(--page);
    }
    header {
      padding: 22px clamp(16px, 4vw, 42px) 16px;
      background: var(--panel);
      border-bottom: 1px solid var(--line);
      display: flex;
      justify-content: space-between;
      gap: 16px;
      align-items: flex-end;
      flex-wrap: wrap;
    }
    h1 { margin: 0; font-size: 28px; letter-spacing: 0; }
    h2 { margin: 0 0 12px; font-size: 16px; letter-spacing: 0; }
    .meta { color: var(--muted); margin-top: 4px; display: flex; flex-wrap: wrap; gap: 8px 16px; }
    .segments { display: inline-flex; border: 1px solid var(--line); border-radius: 8px; overflow: hidden; background: #fff; }
    .seg { min-width: 54px; text-align: center; padding: 7px 10px; color: var(--muted); text-decoration: none; border-left: 1px solid var(--line); }
    .seg:first-child { border-left: 0; }
    .seg.active { color: #fff; background: var(--blue); }
    main { padding: 18px clamp(16px, 4vw, 42px) 38px; display: grid; gap: 16px; }
    .stats { display: grid; grid-template-columns: repeat(4, minmax(150px, 1fr)); gap: 12px; }
    .stat, section, .provider {
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      box-shadow: 0 1px 2px rgba(16, 24, 40, .04);
    }
    .stat { padding: 15px; min-height: 94px; }
    .stat span { color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: .04em; }
    .stat strong { display: block; margin-top: 8px; font-size: 26px; }
    .good { color: var(--green); }
    .bad { color: var(--red); }
    section { padding: 16px; }
    .providers { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 12px; }
    .provider { padding: 14px; box-shadow: none; border-top: 3px solid var(--green); }
    .provider.warn { border-top-color: var(--amber); }
    .provider.bad { border-top-color: var(--red); }
    .provider-title { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 12px; }
    .provider-name { display: flex; align-items: center; gap: 8px; min-width: 0; }
    .provider-name strong { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .pill { display: inline-flex; align-items: center; min-height: 22px; padding: 0 8px; border-radius: 999px; background: #e8eefb; color: #24478f; font-size: 12px; white-space: nowrap; }
    .status { font-weight: 700; font-size: 12px; }
    .metric { display: flex; justify-content: space-between; color: var(--muted); gap: 12px; }
    .metric b { color: var(--text); }
    .bar { height: 8px; border-radius: 999px; overflow: hidden; background: #edf1f7; margin: 7px 0 10px; }
    .bar span { display: block; height: 100%; border-radius: inherit; background: var(--green); }
    .bar.latency span { background: var(--teal); }
    .timeline { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 12px; min-height: 18px; }
    .dot { width: 11px; height: 11px; border-radius: 50%; background: var(--green); }
    .dot.fail { background: var(--red); }
    .grid-two { display: grid; grid-template-columns: minmax(0, 1.2fr) minmax(300px, .8fr); gap: 16px; }
    table { width: 100%; border-collapse: collapse; }
    th, td { padding: 9px 8px; border-top: 1px solid #edf0f5; text-align: left; vertical-align: top; }
    th { color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: .04em; }
    .error-box { padding: 14px; border: 1px dashed #efb4b0; border-radius: 8px; background: #fff7f6; color: #8f2924; }
    .empty { padding: 16px; border: 1px dashed var(--line); border-radius: 8px; color: var(--muted); background: #fbfcfe; }
    .failure { padding: 11px 0; border-top: 1px solid #edf0f5; }
    .failure:first-child { border-top: 0; padding-top: 0; }
    .failure p { margin: 6px 0 0; color: #7a211d; word-break: break-word; }
    @media (max-width: 900px) {
      .stats { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .grid-two { grid-template-columns: 1fr; }
    }
    @media (max-width: 560px) {
      h1 { font-size: 23px; }
      .stats { grid-template-columns: 1fr; }
      table { display: block; overflow-x: auto; white-space: nowrap; }
    }
  </style>
</head>
<body>
  <header>
    <div>
      <h1>AI Relay Probe</h1>
      <div class="meta">
        <span>${escapeHtml(data.hours)}h window</span>
        <span>generated ${escapeHtml(formatTime(data.generatedAt))}</span>
        <span>last check ${escapeHtml(formatTime(lastChecked))}</span>
      </div>
    </div>
    <nav class="segments" aria-label="Time window">${hourLinks}</nav>
  </header>
  <main>
    ${data.error ? `<div class="error-box">${escapeHtml(data.error)}</div>` : ""}
    <div class="stats">
      <div class="stat"><span>Availability</span><strong class="${availability >= 99 ? "good" : "bad"}">${availability.toFixed(2)}%</strong></div>
      <div class="stat"><span>Total Checks</span><strong>${totalChecks}</strong></div>
      <div class="stat"><span>Successful</span><strong>${okChecks}</strong></div>
      <div class="stat"><span>Avg Latency</span><strong>${Math.round(avgLatency)}ms</strong></div>
    </div>
    <section>
      <h2>Providers</h2>
      <div class="providers">${renderProviderCards(data.summaries, data.recent)}</div>
    </section>
    <div class="grid-two">
      <section>
        <h2>Recent Checks</h2>
        ${renderRecentTable(data.recent)}
      </section>
      <section>
        <h2>Failures</h2>
        ${renderFailures(data.failures)}
      </section>
    </div>
  </main>
</body>
</html>`;
}

function renderProviderCards(summaries, recent) {
  if (!summaries.length) return '<div class="empty">No probe results in this window.</div>';
  const maxLatency = Math.max(...summaries.map((row) => Number(row.avg_latency_ms || 0)), 1);
  const recentByProvider = new Map();
  for (const row of [...recent].reverse()) {
    const key = `${row.app_type}:${row.provider_id}`;
    if (!recentByProvider.has(key)) recentByProvider.set(key, []);
    recentByProvider.get(key).push(row);
  }
  return summaries.map((row) => {
    const pct = Number(row.availability_pct || 0);
    const avgLatency = Number(row.avg_latency_ms || 0);
    const health = pct >= 99 ? "" : pct >= 95 ? " warn" : " bad";
    const latencyWidth = Math.max(4, Math.min(100, Math.round((avgLatency / maxLatency) * 100)));
    const dots = (recentByProvider.get(`${row.app_type}:${row.provider_id}`) || []).slice(-72).map((item) => {
      const title = `${formatTime(item.checked_at)} | HTTP ${item.http_status || "-"} | ${item.latency_ms || 0}ms`;
      return `<span class="dot${Number(item.success) ? "" : " fail"}" title="${escapeHtml(title)}"></span>`;
    }).join("");
    return `
      <article class="provider${health}">
        <div class="provider-title">
          <div class="provider-name"><span class="pill">${escapeHtml(row.app_type)}</span><strong>${escapeHtml(row.provider_name)}</strong></div>
          <span class="status ${pct >= 99 ? "good" : "bad"}">${pct.toFixed(2)}%</span>
        </div>
        <div class="metric"><span>Availability</span><b>${Number(row.ok || 0)}/${Number(row.total || 0)}</b></div>
        <div class="bar"><span style="width:${Math.max(0, Math.min(100, pct))}%"></span></div>
        <div class="metric"><span>Avg latency</span><b>${Math.round(avgLatency)}ms</b></div>
        <div class="bar latency"><span style="width:${latencyWidth}%"></span></div>
        <div class="metric"><span>Last</span><b>${escapeHtml(formatTime(row.last_checked))}</b></div>
        <div class="timeline">${dots}</div>
      </article>
    `;
  }).join("");
}

function renderRecentTable(rows) {
  if (!rows.length) return '<div class="empty">No recent checks.</div>';
  const body = rows.slice(0, 50).map((row) => `
    <tr>
      <td>${escapeHtml(formatTime(row.checked_at))}</td>
      <td><span class="pill">${escapeHtml(row.app_type)}</span> ${escapeHtml(row.provider_name)}</td>
      <td class="${Number(row.success) ? "good" : "bad"}">${Number(row.success) ? "OK" : "FAIL"}</td>
      <td>${escapeHtml(row.http_status || "-")}</td>
      <td>${escapeHtml(row.latency_ms || 0)}ms</td>
      <td>${escapeHtml(row.model || "-")}</td>
    </tr>
  `).join("");
  return `<table><thead><tr><th>Time</th><th>Provider</th><th>Status</th><th>HTTP</th><th>Latency</th><th>Model</th></tr></thead><tbody>${body}</tbody></table>`;
}

function renderFailures(rows) {
  if (!rows.length) return '<div class="empty">No failures in this window.</div>';
  return rows.map((row) => `
    <div class="failure">
      <strong>${escapeHtml(row.app_type)}/${escapeHtml(row.provider_name)}</strong>
      <div class="meta">
        <span>${escapeHtml(formatTime(row.checked_at))}</span>
        <span>HTTP ${escapeHtml(row.http_status || "-")}</span>
        <span>${escapeHtml(row.latency_ms || 0)}ms</span>
      </div>
      <p>${escapeHtml(truncate(row.error || "", 220))}</p>
    </div>
  `).join("");
}

function navLinks(active) {
  const token = config.relayToken ? `?token=${encodeURIComponent(config.relayToken)}` : "";
  const links = [
    ["summary", "Summary", `/summary${token}`],
    ["probe", "Probe", `/probe${token}`],
    ["settings", "Settings", `/settings${token}`],
  ];
  return `<nav class="topnav">${links.map(([key, label, href]) => (
    `<a class="${key === active ? "active" : ""}" href="${href}">${label}</a>`
  )).join("")}</nav>`;
}

function renderToolPage(title, active, body) {
  return `<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>${escapeHtml(title)}</title>
  <style>
    :root {
      color-scheme: light;
      --text: #172033;
      --muted: #657084;
      --line: #d9e0ea;
      --page: #f6f8fb;
      --panel: #ffffff;
      --green: #16734f;
      --red: #bf3f3a;
      --amber: #a96816;
      --blue: #2563eb;
      --teal: #0f766e;
    }
    * { box-sizing: border-box; }
    body { margin: 0; font: 14px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; color: var(--text); background: var(--page); }
    header { padding: 20px clamp(16px, 4vw, 42px) 14px; background: #fff; border-bottom: 1px solid var(--line); display: flex; align-items: flex-end; justify-content: space-between; gap: 16px; flex-wrap: wrap; }
    h1 { margin: 0; font-size: 27px; letter-spacing: 0; }
    h2 { margin: 0 0 12px; font-size: 16px; }
    main { padding: 18px clamp(16px, 4vw, 42px) 38px; display: grid; gap: 16px; }
    section, .card { background: var(--panel); border: 1px solid var(--line); border-radius: 8px; box-shadow: 0 1px 2px rgba(16, 24, 40, .04); }
    section { padding: 16px; }
    .topnav { display: inline-flex; border: 1px solid var(--line); border-radius: 8px; overflow: hidden; background: #fff; }
    .topnav a { padding: 7px 12px; color: var(--muted); text-decoration: none; border-left: 1px solid var(--line); min-width: 80px; text-align: center; }
    .topnav a:first-child { border-left: 0; }
    .topnav a.active { color: #fff; background: var(--blue); }
    .muted { color: var(--muted); }
    .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 12px; }
    .card { padding: 14px; min-height: 96px; }
    .card span { color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: .04em; }
    .card strong { display: block; margin-top: 8px; font-size: 24px; }
    .good { color: var(--green); }
    .bad { color: var(--red); }
    .warn { color: var(--amber); }
    .row { display: flex; justify-content: space-between; gap: 12px; padding: 10px 0; border-top: 1px solid #edf0f5; }
    .row:first-child { border-top: 0; }
    .pill { display: inline-flex; align-items: center; min-height: 22px; padding: 0 8px; border-radius: 999px; background: #e8eefb; color: #24478f; font-size: 12px; white-space: nowrap; }
    .actions { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }
    button, .button { border: 1px solid var(--line); border-radius: 8px; background: #fff; color: var(--text); padding: 8px 12px; font: inherit; text-decoration: none; cursor: pointer; }
    button.primary, .button.primary { color: #fff; background: var(--blue); border-color: var(--blue); }
    button.danger { color: #fff; background: var(--red); border-color: var(--red); }
    code { background: #eef2f7; border: 1px solid var(--line); border-radius: 6px; padding: 2px 5px; }
    pre { margin: 0; overflow: auto; white-space: pre-wrap; background: #f8fafc; border: 1px solid var(--line); border-radius: 8px; padding: 12px; }
    @media (max-width: 560px) { h1 { font-size: 23px; } .topnav { width: 100%; } .topnav a { flex: 1; min-width: 0; } }
  </style>
</head>
<body>
  <header>
    <div>
      <h1>${escapeHtml(title)}</h1>
      <div class="muted">AI Relay Local</div>
    </div>
    ${navLinks(active)}
  </header>
  <main>${body}</main>
</body>
</html>`;
}

function renderSummaryPage(data) {
  const totalChecks = sum(data.summaries, "total");
  const okChecks = sum(data.summaries, "ok");
  const availability = totalChecks ? (okChecks / totalChecks) * 100 : 0;
  const failures = data.failures.length;
  const lastChecked = Math.max(...data.summaries.map((row) => Number(row.last_checked || 0)), 0);
  const providers = data.summaries.map((row) => {
    const pct = Number(row.availability_pct || 0);
    const cls = pct >= 99 ? "good" : pct >= 95 ? "warn" : "bad";
    return `
      <div class="row">
        <div><span class="pill">${escapeHtml(row.app_type)}</span> <strong>${escapeHtml(row.provider_name)}</strong></div>
        <div class="${cls}">${pct.toFixed(2)}% · ${Math.round(Number(row.avg_latency_ms || 0))}ms</div>
      </div>`;
  }).join("") || '<div class="muted">No probe results yet.</div>';

  const upstreamRows = Object.entries(data.upstreams).map(([name, upstream]) => `
    <div class="row">
      <div><span class="pill">${escapeHtml(name)}</span> ${escapeHtml(upstream.name || "-")}</div>
      <div class="${upstream.ok ? "good" : "bad"}">${upstream.ok ? "OK" : "Issue"}</div>
    </div>
  `).join("");

  return renderToolPage("Summary", "summary", `
    ${data.error ? `<section><strong class="bad">${escapeHtml(data.error)}</strong></section>` : ""}
    <div class="grid">
      <div class="card"><span>Availability</span><strong class="${availability >= 99 ? "good" : "bad"}">${availability.toFixed(2)}%</strong></div>
      <div class="card"><span>Total Checks</span><strong>${totalChecks}</strong></div>
      <div class="card"><span>Failures</span><strong class="${failures ? "bad" : "good"}">${failures}</strong></div>
      <div class="card"><span>Last Check</span><strong>${escapeHtml(formatTime(lastChecked))}</strong></div>
    </div>
    <section>
      <h2>Current Upstreams</h2>
      ${upstreamRows}
    </section>
    <section>
      <h2>Probe Summary</h2>
      ${providers}
    </section>
  `);
}

function renderSettingsPage(url) {
  const status = probeScheduleStatus();
  const token = config.relayToken ? `?token=${encodeURIComponent(config.relayToken)}` : "";
  const probeAction = status.loaded ? "stop" : "start";
  const probeButton = status.loaded
    ? '<button class="danger" type="submit">Stop Probe</button>'
    : '<button class="primary" type="submit">Start Probe</button>';
  const summaryData = readProbeDashboardData(new URL(`/probe?hours=24`, "http://localhost"));
  const relayUrl = `${url.protocol}//${url.host}`;
  return renderToolPage("Settings", "settings", `
    <section>
      <h2>Probe Schedule</h2>
      <div class="row"><span>Status</span><strong class="${status.loaded ? "good" : "bad"}">${status.loaded ? "Enabled" : "Disabled"}</strong></div>
      <div class="row"><span>Interval</span><strong>${status.startIntervalSeconds ? `${Math.round(status.startIntervalSeconds / 60)} min` : "-"}</strong></div>
      <div class="row"><span>LaunchAgent</span><code>${escapeHtml(status.plist)}</code></div>
      <form class="actions" method="post" action="/settings/probe/${probeAction}${token}">
        ${probeButton}
        <a class="button" href="/probe${token}">Open Probe</a>
        <a class="button" href="/summary${token}">Open Summary</a>
      </form>
    </section>
    <section>
      <h2>Relay</h2>
      <div class="row"><span>Local URL</span><code>${escapeHtml(relayUrl)}</code></div>
      <div class="row"><span>Config Source</span><strong>${escapeHtml(summaryData.configSource || (config.useCcSwitchProviders ? "cc-switch" : "env"))}</strong></div>
      <div class="row"><span>Probe DB</span><code>${escapeHtml(config.probeResultDb)}</code></div>
    </section>
    <section>
      <h2>Current Providers</h2>
      ${Object.entries(summaryData.upstreams).map(([name, upstream]) => `
        <div class="row">
          <span><span class="pill">${escapeHtml(name)}</span> ${escapeHtml(upstream.name || "-")}</span>
          <code>${escapeHtml(upstream.baseUrl || upstream.error || "-")}</code>
        </div>
      `).join("")}
    </section>
  `);
}

function getCodexProvider() {
  if (!config.useCcSwitchProviders) {
    return {
      name: "env:OPENAI",
      baseUrl: config.openaiBaseUrl,
      apiKey: config.openaiApiKey,
      wireApi: "responses",
    };
  }

  const provider = readCcSwitchCurrentProvider("codex");
  const settings = parseJsonObject(provider.settings_config, "settings_config");
  const baseUrl = extractTomlString(settings.config ?? "", "base_url");
  const wireApi = extractTomlString(settings.config ?? "", "wire_api") || "responses";
  const apiKey = settings.auth?.OPENAI_API_KEY ?? "";

  return {
    name: provider.name,
    baseUrl: stripTrailingSlash(baseUrl || config.openaiBaseUrl),
    apiKey,
    wireApi,
  };
}

function getClaudeProvider() {
  if (!config.useCcSwitchProviders) {
    return {
      name: "env:ANTHROPIC",
      baseUrl: config.anthropicBaseUrl,
      apiKey: config.anthropicApiKey,
    };
  }

  const provider = readCcSwitchCurrentProvider("claude");
  const settings = parseJsonObject(provider.settings_config, "settings_config");
  const envConfig = settings.env ?? {};
  const baseUrl = envConfig.ANTHROPIC_BASE_URL || config.anthropicBaseUrl;
  const apiKey =
    envConfig.ANTHROPIC_AUTH_TOKEN ||
    envConfig.ANTHROPIC_API_KEY ||
    envConfig.OPENROUTER_API_KEY ||
    envConfig.OPENAI_API_KEY ||
    "";

  return {
    name: provider.name,
    baseUrl: stripTrailingSlash(baseUrl),
    apiKey,
  };
}

function readCcSwitchCurrentProvider(appType) {
  if (!["claude", "codex"].includes(appType)) {
    throw new Error(`Unsupported app type: ${appType}`);
  }
  if (!existsSync(config.ccSwitchDb)) {
    throw new Error(`CC Switch DB not found: ${config.ccSwitchDb}`);
  }

  const sql = [
    "SELECT id, app_type, name, settings_config, meta, category",
    "FROM providers",
    `WHERE app_type = '${appType}' AND is_current = 1`,
    "LIMIT 1",
  ].join(" ");

  const output = execFileSync("sqlite3", ["-json", config.ccSwitchDb, sql], {
    encoding: "utf8",
    maxBuffer: 1024 * 1024 * 8,
  });
  const rows = JSON.parse(output || "[]");
  if (!rows.length) {
    throw new Error(`No current CC Switch provider for ${appType}`);
  }
  return rows[0];
}

function parseJsonObject(value, label) {
  if (!value) return {};
  try {
    const parsed = JSON.parse(value);
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch (error) {
    throw new Error(`Invalid ${label}: ${error.message}`);
  }
}

function extractTomlString(toml, key) {
  if (typeof toml !== "string") return "";
  const pattern = new RegExp(
    `^\\s*${escapeRegExp(key)}\\s*=\\s*"((?:\\\\.|[^"\\\\])*)"`,
    "m",
  );
  const match = toml.match(pattern);
  return match ? unescapeTomlBasicString(match[1]) : "";
}

function unescapeTomlBasicString(value) {
  return value.replace(/\\(["\\btnfr])/g, (_match, ch) => {
    const map = {
      '"': '"',
      "\\": "\\",
      b: "\b",
      t: "\t",
      n: "\n",
      f: "\f",
      r: "\r",
    };
    return map[ch] ?? ch;
  });
}

function joinBaseAndPath(baseUrl, path) {
  const base = stripTrailingSlash(baseUrl);
  if (base.endsWith("/v1") && path.startsWith("/v1/")) {
    return `${base}${path.slice("/v1".length)}`;
  }
  return `${base}${path}`;
}

function joinCodexBaseAndPath(provider, path) {
  const base = stripTrailingSlash(provider.baseUrl);
  const endpoint = codexEndpointPath(path);
  if (!endpoint) return joinBaseAndPath(base, path);

  // CC Switch Codex base_url is the API root for the selected provider. Some
  // providers use roots like /openai rather than /v1, so appending the endpoint
  // itself matches Codex/CC Switch behavior better than always appending /v1.
  if (base.endsWith("/chat/completions") || base.endsWith("/responses")) {
    return base;
  }
  return `${base}${endpoint}`;
}

function codexEndpointPath(path) {
  const pathname = String(path).split("?", 1)[0];
  const query = String(path).slice(pathname.length);
  if (pathname.endsWith("/chat/completions")) return `/chat/completions${query}`;
  if (pathname.endsWith("/responses")) return `/responses${query}`;
  return "";
}

function escapeRegExp(value) {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function sendJson(res, status, data) {
  res.statusCode = status;
  res.setHeader("content-type", "application/json; charset=utf-8");
  res.end(`${JSON.stringify(data, null, 2)}\n`);
}

function sendHtml(res, status, html) {
  res.statusCode = status;
  res.setHeader("content-type", "text/html; charset=utf-8");
  res.end(html);
}

function sum(rows, key) {
  return rows.reduce((total, row) => total + Number(row[key] || 0), 0);
}

function average(values) {
  const filtered = values.filter((value) => Number.isFinite(value));
  if (!filtered.length) return 0;
  return filtered.reduce((total, value) => total + value, 0) / filtered.length;
}

function formatTime(value) {
  const ts = Number(value || 0);
  if (!ts) return "-";
  return new Date(ts * 1000).toLocaleString("zh-CN", {
    hour12: false,
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

function truncate(value, limit) {
  const compact = String(value || "").replace(/\s+/g, " ").trim();
  return compact.length <= limit ? compact : `${compact.slice(0, limit - 1)}...`;
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function clampNumber(value, min, max) {
  if (!Number.isFinite(value)) return min;
  return Math.min(max, Math.max(min, value));
}

function isHopByHopHeader(key) {
  return [
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
  ].includes(key.toLowerCase());
}

function loadDotEnv(path) {
  if (!existsSync(path)) return;
  const content = readFileSync(path, "utf8");
  for (const line of content.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith("#")) continue;
    const match = trimmed.match(/^([A-Za-z_][A-Za-z0-9_]*)=(.*)$/);
    if (!match) continue;
    const [, key, rawValue] = match;
    if (process.env[key] !== undefined) continue;
    process.env[key] = unquote(rawValue.trim());
  }
}

function unquote(value) {
  if (
    (value.startsWith('"') && value.endsWith('"')) ||
    (value.startsWith("'") && value.endsWith("'"))
  ) {
    return value.slice(1, -1);
  }
  return value;
}

function stripTrailingSlash(value) {
  return value.replace(/\/+$/, "");
}

function env(key, fallback) {
  const value = process.env[key];
  return value === undefined || value === "" ? fallback : value;
}

function envBool(key, fallback) {
  const value = process.env[key];
  if (value === undefined || value === "") return fallback;
  return ["1", "true", "yes", "on"].includes(value.toLowerCase());
}
