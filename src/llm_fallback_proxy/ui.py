"""Offline dashboard, served as a single static HTML document."""

DASHBOARD_HEADERS = (
    ("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'none'"),
    ("Cache-Control", "no-store"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
)

DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Status · llm-fallback-proxy</title>
<style>
:root {
  color-scheme: light dark;
  --canvas: #f4f5f1; --paper: #fff; --ink: #182524; --muted: #536562;
  --line: #dce4de; --soft: #f1f5f2; --accent: #086251;
  --good: #086251; --good-bg: #e1f4ec; --warn: #7c4a16; --warn-bg: #fff1d8;
  --bad: #a03531; --bad-bg: #fcebe8; --mono: ui-monospace, Consolas, monospace;
}
@media (prefers-color-scheme: dark) {
  :root {
    --canvas: #131a19; --paper: #1c2624; --ink: #e9f1ed; --muted: #a9bcb6;
    --line: #364642; --soft: #25312e; --accent: #87e0c6;
    --good: #95e3c9; --good-bg: #183f36; --warn: #f1c58e; --warn-bg: #44321e;
    --bad: #ffb8af; --bad-bg: #4c2a28;
  }
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--canvas); color: var(--ink); font: 15px/1.5 'Trebuchet MS', sans-serif; }
main { max-width: 1180px; margin: auto; padding: 28px clamp(14px,2vw,24px) 40px; }
header, .status-controls, .section-heading { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; }
header { justify-content: space-between; border-top: 3px solid var(--accent); padding: 22px 0 20px; }
h1 { margin: 0; font: 600 clamp(1.2rem, 3.2vw, 1.85rem)/1.2 var(--mono); letter-spacing: -.05em; }
h2 { font-size: 1.12rem; margin: 0; }
.status-controls, .meta { color: var(--muted); font-size: .83rem; }
.status-controls label { display: inline-flex; align-items: center; gap: 6px; cursor: pointer; }
input { accent-color: var(--accent); }
.metrics { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); margin: 0; border: 1px solid var(--line); }
.metrics div { background: var(--paper); padding: 14px 18px; border-right: 1px solid var(--line); }
.metrics div:last-child { border-right: 0; }
dt { color: var(--muted); font-size: .82rem; } dd { margin: 2px 0 0; font: 600 1.75rem var(--mono); }
.notice { color: var(--warn); background: var(--warn-bg); padding: 8px 12px; }
section { margin-top: 26px; }
.section-heading { justify-content: space-between; margin-bottom: 9px; }
.meta, .mono { font-family: var(--mono); }
.panel { border: 1px solid var(--line); background: var(--paper); border-radius: 6px; min-width: 0; overflow-wrap: anywhere; }
.table-scroll { overflow-x: auto; }
.route { display: grid; grid-template-columns: 145px minmax(0, 1fr); gap: 10px; padding: 11px 14px; align-items: center; }
.route + .route { border-top: 1px solid var(--line); }
.chain { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.node { display: inline-flex; align-items: center; flex-wrap: wrap; gap: 8px; background: var(--soft); padding: 4px 8px; border-radius: 4px; }
.arrow { color: var(--muted); }
.pill { display: inline-flex; align-items: center; padding: 1px 8px; border-radius: 999px; font: 600 .72rem/1.65 var(--mono); background: var(--soft); color: var(--muted); }
.pill.good { background: var(--good-bg); color: var(--good); }
.pill.warn { background: var(--warn-bg); color: var(--warn); }
.pill.bad { background: var(--bad-bg); color: var(--bad); }
.status-controls .pill::before { content: ''; width: 6px; height: 6px; margin-right: 6px; background: currentColor; border-radius: 50%; }
table { border-collapse: collapse; width: 100%; text-align: left; font-size: .84rem; }
th { font: 600 .74rem var(--mono); letter-spacing: .025em; background: var(--soft); color: var(--muted); }
th, td { padding: 7px 9px; vertical-align: top; }
td { border-top: 1px solid var(--line); overflow-wrap: anywhere; }
td > code { font-family: var(--mono); }
.number { text-align: right; white-space: nowrap; font-variant-numeric: tabular-nums; }
.attempts { width: 36%; overflow-wrap: anywhere; }
.detail { display: block; color: var(--muted); font-size: .75rem; }
.empty { color: var(--muted); padding: 14px; }
@media (max-width: 680px) {
  main { padding: 20px 14px 36px; }
  .metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .metrics div:nth-child(2) { border-right: 0; }
  .metrics div:nth-child(-n+2) { border-bottom: 1px solid var(--line); }
  .route { grid-template-columns: minmax(0, 1fr); }
  table { min-width: 620px; }
}
</style>
</head>
<body>
<main>
  <header>
    <h1>llm-fallback-proxy</h1>
    <div class="status-controls">
      <span class="pill" id="service" role="status">Connecting</span>
      <label><input type="checkbox" id="auto" checked> Auto-refresh (5s)</label>
    </div>
  </header>
  <dl class="metrics">
    <div><dt>Active tiers</dt><dd id="active">—</dd></div>
    <div><dt>Ready upstreams</dt><dd id="healthy">—</dd></div>
    <div><dt>Recent requests</dt><dd id="total">—</dd></div>
    <div><dt>Recent failovers</dt><dd id="failovers">—</dd></div>
  </dl>
  <p id="notice" class="notice" role="status" hidden></p>
  <noscript><p class="notice">Enable JavaScript to load the dashboard.</p></noscript>
  <section aria-labelledby="routes-heading">
    <div class="section-heading"><h2 id="routes-heading">Routing Tiers</h2><span class="meta">Configured order</span></div>
    <div class="panel" id="routes"><div class="empty">Loading routing tiers…</div></div>
  </section>
  <section aria-labelledby="upstreams-heading">
    <div class="section-heading"><h2 id="upstreams-heading">Upstreams</h2><span class="meta">Live routing readiness</span></div>
    <div class="panel table-scroll"><table aria-labelledby="upstreams-heading">
      <thead><tr><th>Name</th><th>Target model</th><th>Status</th><th>Failures / cooldown</th><th>Flags</th></tr></thead>
      <tbody id="upstreams"><tr><td colspan="5" class="empty">Loading upstreams…</td></tr></tbody>
    </table></div>
  </section>
  <section aria-labelledby="recent-heading">
    <div class="section-heading"><h2 id="recent-heading">Recent Requests</h2><span class="meta">Last 50 · newest first</span></div>
    <div class="panel table-scroll"><table aria-labelledby="recent-heading">
      <thead><tr><th>Time</th><th>Tier</th><th>Mode</th><th>Winner</th><th>Fallback</th><th class="number">Latency</th><th>Attempts</th></tr></thead>
      <tbody id="recent"><tr><td colspan="7" class="empty">Loading request history…</td></tr></tbody>
    </table></div>
  </section>
</main>
<script>
'use strict';
const byId = id => document.getElementById(id);
function element(tag, text, className) {
  const item = document.createElement(tag);
  if (text !== undefined) item.textContent = text;
  if (className) item.className = className;
  return item;
}
function pill(label, tone = '') {
  return element('span', label, 'pill ' + tone);
}
function readiness(u) {
  if (!u.enabled) return ['disabled', ''];
  if (u.expired) return ['expired', 'bad'];
  if (u.paused) return ['paused', 'warn'];
  if (!u.has_key) return ['missing key', 'warn'];
  if (u.cooling) return ['cooling', 'warn'];
  return ['ready', 'good'];
}
function row(fields) {
  const result = element('tr');
  for (const field of fields) {
    const cell = element('td');
    if (typeof field === 'string') cell.textContent = field;
    else cell.append(field);
    result.append(cell);
  }
  return result;
}
function renderHealth(health) {
  const upstreams = Object.entries(health.upstreams);
  byId('active').textContent = Object.values(health.tiers).filter(chain => chain.length).length;
  byId('healthy').textContent = upstreams.filter(([, u]) => readiness(u)[0] === 'ready').length;
  const routes = document.createDocumentFragment();
  for (const [tier, chain] of Object.entries(health.configured_tiers)) {
    const route = element('div', undefined, 'route');
    const nodes = element('div', undefined, 'chain');
    chain.forEach((name, index) => {
      if (index) nodes.append(element('span', '→', 'arrow'));
      const node = element('span', undefined, 'node');
      node.append(element('code', name), pill(...readiness(health.upstreams[name])));
      nodes.append(node);
    });
    route.append(element('strong', tier, 'mono'), nodes);
    routes.append(route);
  }
  byId('routes').replaceChildren(routes);
  const rows = document.createDocumentFragment();
  for (const [name, u] of upstreams) {
    const stats = element('span', String(u.failures), 'mono');
    if (u.cooling) stats.append(element('span', u.cooldown_remaining_s + ' s left', 'detail'));
    const flags = element('span');
    flags.append(pill(u.text_only ? 'text-only' : 'all modalities'));
    rows.append(row([element('code', name), element('code', u.model), pill(...readiness(u)), stats, flags]));
  }
  byId('upstreams').replaceChildren(rows);
}
function renderRecent(records) {
  byId('total').textContent = records.length;
  byId('failovers').textContent = records.filter(record => record.fallback_used).length;
  const rows = document.createDocumentFragment();
  for (const record of [...records].reverse()) {
    const time = element('time', new Date(record.ts).toLocaleTimeString(), 'mono');
    time.dateTime = record.ts;
    time.title = record.ts;
    const attempts = element('span');
    for (const attempt of record.attempts) {
      const ms = attempt.ms === undefined ? '' : ' · ' + attempt.ms + ' ms';
      attempts.append(element('span', attempt.upstream + ' · ' + attempt.status + ms, 'detail mono'));
    }
    const recent = row([
      time, element('code', record.requested), record.stream ? 'Stream' : 'Sync',
      record.winner ? pill(record.winner, 'good') : pill('Exhausted', 'bad'),
      record.fallback_used ? pill('Used', 'warn') : '—', record.total_ms + ' ms', attempts,
    ]);
    recent.cells[5].className = 'number mono';
    recent.cells[6].className = 'attempts';
    if (record.attempts_truncated) {
      attempts.append(element('span', '+' + record.attempts_truncated + ' more', 'detail'));
    }
    rows.append(recent);
  }
  if (!records.length) {
    const empty = row(['No requests recorded yet.']);
    empty.cells[0].colSpan = 7;
    empty.cells[0].className = 'empty';
    rows.append(empty);
  }
  byId('recent').replaceChildren(rows);
}
async function get(path) {
  const response = await fetch(path, {cache: 'no-store'});
  if (!response.ok) throw new Error('Dashboard data unavailable');
  return response.json();
}
function setService(status, tone, message = '') {
  const badge = byId('service');
  badge.className = 'pill ' + tone;
  badge.textContent = status;
  const notice = byId('notice');
  notice.textContent = message;
  notice.hidden = !message;
}
let loading = false;
async function refresh() {
  if (loading) return;
  loading = true;
  try {
    const [health, recent] = await Promise.all([get('/health'), get('/api/recent')]);
    renderHealth(health);
    renderRecent(recent.requests);
    if (health.config_reload_error) {
      setService('Degraded', 'warn', health.config_reload_error);
    } else {
      setService('Online', 'good');
    }
  } catch {
    setService('Unavailable', 'bad', 'Could not refresh dashboard data.');
  } finally {
    loading = false;
  }
}
byId('auto').addEventListener('change', () => { if (byId('auto').checked) refresh(); });
refresh();
setInterval(() => { if (byId('auto').checked) refresh(); }, 5000);
</script>
</body>
</html>
""".encode("utf-8")
