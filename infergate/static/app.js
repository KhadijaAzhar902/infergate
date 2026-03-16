// InferGate console. DOM is built with h() only (no HTML strings, no inline styles), so prompt
// content and provider errors can only ever be rendered as text under the strict CSP.
const SVG_NS = "http://www.w3.org/2000/svg";
const SVG_TAGS = ["svg", "rect", "path", "text", "g", "title", "line", "circle"];
const COLORS = { ok: "#3ddc97", err: "#ff5d73", base: "#7c9cff", violet: "#b18cff", warn: "#f6c945" };
const $ = (s) => document.querySelector(s);
const state = { view: "overview", window: 15, key: sessionStorage.getItem("ig_admin") || "", pgKey: sessionStorage.getItem("ig_pg") || "", timer: null, dirty: false, filters: { model: "", status: "", provider: "" } };

function h(tag, props = {}, ...kids) {
  const el = SVG_TAGS.includes(tag) ? document.createElementNS(SVG_NS, tag) : document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null || v === false) continue;
    if (k === "class") el.setAttribute("class", v);
    else if (k === "text") el.textContent = v;
    else if (k === "style") Object.assign(el.style, v);
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false) el.append(kid.nodeType ? kid : String(kid));
  return el;
}
const fmt = (n, d = 2) => (n == null ? "—" : Number(n).toLocaleString(undefined, { maximumFractionDigits: d }));
const usd = (n) => (n == null ? "—" : n === 0 ? "$0" : n < 0.01 ? `$${n.toFixed(5)}` : `$${n.toFixed(3)}`);
const ms = (n) => (n == null ? "—" : n >= 1000 ? `${(n / 1000).toFixed(2)} s` : `${Math.round(n)} ms`);
const pill = (text, cls) => h("span", { class: `pill ${cls}`, text });
const card = (title, ...kids) => h("div", { class: "card" }, title && h("h3", { text: title }), ...kids);
const empty = (t, b) => h("div", { class: "empty" }, h("h2", { text: t }), h("p", { text: b }));

async function api(path, opts = {}) {
  const res = await fetch(path, { ...opts, headers: { "X-Admin-Key": state.key, ...(opts.headers || {}) } });
  if (!res.ok) {
    let msg = res.statusText;
    try { const b = await res.json(); msg = b.error?.message || b.detail || msg; } catch { /* status text */ }
    const err = new Error(msg); err.status = res.status; throw err;
  }
  return res.status === 204 ? null : res.json();
}

let toastTimer;
function toast(msg, err = false) {
  const t = $("#toast"); t.textContent = msg; t.className = err ? "toast err" : "toast"; t.hidden = false;
  clearTimeout(toastTimer); toastTimer = setTimeout(() => (t.hidden = true), 5000);
}

/* ---------- charts ---------- */
function trafficChart(series) {
  const W = 900, H = 170, pad = 34, n = series.length, bw = (W - pad) / n;
  const top = Math.max(...series.map((s) => s.requests), 1);
  const g = h("g");
  series.forEach((s, i) => {
    const hh = (s.requests / top) * (H - 10), eh = (s.errors / top) * (H - 10);
    const x = pad + i * bw + 1.5, w = Math.max(bw - 3, 1);
    const tip = `${new Date(s.t).toLocaleTimeString()} — ${s.requests} requests, ${s.errors} errors, ${usd(s.cost)}`;
    g.append(h("rect", { x, y: H - hh, width: w, height: hh, fill: COLORS.base, rx: 2, opacity: 0.9 }, h("title", { text: tip })));
    if (s.errors) g.append(h("rect", { x, y: H - eh, width: w, height: eh, fill: COLORS.err, rx: 2 }, h("title", { text: tip })));
  });
  const axis = [0, 0.5, 1].map((f) => h("text", { x: 0, y: H - f * (H - 10) + 3, text: String(Math.round(top * f)) }));
  const first = series[0] && new Date(series[0].t), last = series.at(-1) && new Date(series.at(-1).t);
  return h("svg", { class: "chart", viewBox: `0 0 ${W} ${H + 20}`, role: "img", "aria-label": "Requests over time", "data-testid": "traffic-chart" }, axis, g,
    first && h("text", { x: pad, y: H + 15, text: first.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) }),
    last && h("text", { x: W - 60, y: H + 15, text: last.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) }));
}

function hbars(items, fmtv = (v) => String(v), max) {
  const top = max ?? Math.max(...items.map((i) => i.value), 1);
  return h("div", {}, items.map((it) => h("div", { class: "hbar" }, h("span", { class: "t", title: it.label, text: it.label }),
    h("div", { class: "track" }, h("div", { class: "fill", style: { width: `${Math.max((it.value / top) * 100, it.value > 0 ? 1.5 : 0)}%`, background: it.color || COLORS.base } })),
    h("span", { class: "v", text: fmtv(it.value) }))));
}

function table(headers, rows, testid) {
  return h("div", { class: "scroll" }, h("table", { "data-testid": testid }, h("thead", {}, h("tr", {}, headers.map((x) => h("th", { text: x })))),
    h("tbody", {}, rows.map((r) => h("tr", {}, r.map((c) => h("td", {}, c)))))));
}

const kpi = (label, value, cls = "") => h("div", { class: `card kpi ${cls}` }, h("div", { class: "v", text: value }), h("div", { class: "l", text: label }));

/* ---------- views ---------- */
const views = {
  async overview() {
    const d = await api(`/admin/overview?window=${state.window}`);
    const t = d.stats.totals;
    const sel = h("select", { "aria-label": "Time window", "data-testid": "window", onchange: (e) => { state.window = +e.target.value; render(); } },
      [[15, "Last 15 min"], [60, "Last hour"], [360, "Last 6 hours"], [1440, "Last 24 hours"]].map(([v, l]) => h("option", { value: v, text: l, selected: v === state.window })));
    setActions(sel, h("button", { class: "btn primary", "data-testid": "simulate", onclick: simulate, text: "Send 20 test requests" }));
    if (!t.requests) return h("div", { class: "grid" }, empty("No traffic yet", "Send requests to /v1/chat/completions, or use “Send 20 test requests” above."), providersStrip(d.providers));
    return h("div", { class: "grid" },
      h("div", { class: "grid g4" },
        kpi("Requests", fmt(t.requests, 0)),
        kpi("Error rate", `${(t.error_rate * 100).toFixed(1)}%`, t.error_rate > 0.05 ? "bad" : "good"),
        kpi("Latency p95", ms(t.latency_p95_ms)),
        kpi("Spend", usd(t.cost_usd))),
      h("div", { class: "grid g4" },
        kpi("Latency p50", ms(t.latency_p50_ms)), kpi("Cache hit rate", `${(t.cache_hit_rate * 100).toFixed(0)}%`),
        kpi("Failovers", fmt(t.failovers, 0)), kpi("Tokens", fmt(t.prompt_tokens + t.completion_tokens, 0))),
      card("Traffic", h("div", { class: "legend" }, h("span", {}, h("i", { style: { background: COLORS.base } }), "requests"), h("span", {}, h("i", { style: { background: COLORS.err } }), "errors")), trafficChart(d.stats.series)),
      h("div", { class: "grid g2" },
        card("Latency p95 by model", hbars(d.stats.by_model.map((m) => ({ label: m.model, value: m.latency_p95_ms })), ms)),
        card("Requests by provider", hbars(d.stats.by_provider.map((p) => ({ label: p.provider, value: p.requests, color: p.errors ? COLORS.warn : COLORS.violet })), (v) => fmt(v, 0)))),
      card("Models", table(["Model", "Requests", "Errors", "Tokens", "Spend", "p95"], d.stats.by_model.map((m) => [m.model, fmt(m.requests, 0), m.errors ? pill(String(m.errors), "err") : "0", fmt(m.tokens, 0), usd(m.cost), ms(m.latency_p95_ms)]), "models-table")),
      providersStrip(d.providers));
  },

  async providers() {
    const d = await api(`/admin/overview?window=${state.window}`);
    setActions();
    return h("div", { class: "grid g2", "data-testid": "provider-cards" }, d.providers.map(providerCard));
  },

  async routes() {
    const models = await api("/admin/models");
    setActions();
    return h("div", { class: "grid g2" }, models.map((m) => card(null,
      h("div", { class: "row" }, h("b", { class: "mono", text: m.alias }), pill(m.strategy.replace("_", " "), "violet")),
      m.description && h("p", { class: "muted small", text: m.description }),
      table(["#", "Provider", "Upstream model", "Weight", "In $/M", "Out $/M", "Circuit"], m.targets.map((t, i) => [String(i + 1), t.provider, h("span", { class: "mono", text: t.model }), String(t.weight), usd(t.input_per_mtok), usd(t.output_per_mtok), pill(t.circuit.replace("_", "-"), t.circuit)]), `route-${m.alias}`))));
  },

  async requests() {
    const f = state.filters;
    const qs = new URLSearchParams({ limit: "100", ...(f.model && { model: f.model }), ...(f.status && { status: f.status }), ...(f.provider && { provider: f.provider }) });
    const rows = await api(`/admin/logs?${qs}`);
    setActions(h("button", { class: "btn", onclick: () => render(), text: "Refresh" }));
    const mk = (key, label, opts) => h("select", { "aria-label": label, "data-testid": `filter-${key}`, onchange: (e) => { f[key] = e.target.value; render(); } },
      h("option", { value: "", text: label }), opts.map((o) => h("option", { value: o, text: o, selected: f[key] === o })));
    const overview = await api("/admin/overview?window=1440");
    return card(null, h("div", { class: "filters" },
      mk("model", "All models", overview.stats.by_model.map((m) => m.model)),
      mk("provider", "All providers", overview.providers.map((p) => p.name)),
      mk("status", "All statuses", ["ok", "error"]), h("span", { class: "muted", "data-testid": "log-count", text: `${rows.length} shown` })),
    rows.length ? table(["Time", "Model → provider", "Status", "Latency", "Tokens", "Cost", "Notes"], rows.map((r) => [
      new Date(r.ts).toLocaleTimeString(),
      h("span", { class: "mono", text: `${r.model} → ${r.provider || "—"}` }),
      pill(String(r.status), r.status < 400 ? "ok" : "err"),
      ms(r.latency_ms), fmt(r.prompt_tokens + r.completion_tokens, 0), usd(r.cost_usd),
      h("div", { class: "tags" }, [r.cached && pill("cache", "info"), r.stream && pill("stream", "neutral"), r.attempts > 1 && pill(`${r.attempts} attempts`, "warn"),
        ...(r.flags || []).map((x) => pill(x.replace("_", " "), "violet")), r.error && h("span", { class: "muted small", title: r.error, text: r.error.slice(0, 70) })])]), "requests-table") : empty("No requests match", "Adjust the filters or send some traffic."));
  },

  async playground() {
    const models = await api("/admin/models");
    setActions();
    const out = h("div", { class: "out", "data-testid": "pg-output", text: "The response will appear here." });
    const meta = h("div", { class: "tags", "data-testid": "pg-meta" });
    const model = h("select", { "aria-label": "Model", "data-testid": "pg-model" }, models.map((m) => h("option", { value: m.alias, text: m.alias })));
    const prompt = h("textarea", { rows: 5, "data-testid": "pg-prompt", "aria-label": "Prompt", placeholder: "Ask something…" });
    prompt.value = "Summarise why a gateway in front of multiple LLM providers improves reliability.";
    const stream = h("input", { type: "checkbox", id: "pg-stream", "data-testid": "pg-stream" });
    const temp = h("select", { "aria-label": "Temperature", "data-testid": "pg-temp" }, [["", "default"], ["0", "0 (cacheable)"], ["0.7", "0.7"]].map(([v, l]) => h("option", { value: v, text: l })));
    const send = h("button", { class: "btn primary", "data-testid": "pg-send", text: "Send", onclick: async () => {
      send.disabled = true; out.textContent = ""; meta.replaceChildren();
      try { await chat({ model: model.value, prompt: prompt.value, stream: stream.checked, temperature: temp.value, out, meta }); }
      catch (e) { out.textContent = `Error: ${e.message}`; meta.replaceChildren(pill("failed", "err")); }
      finally { send.disabled = false; }
    } });
    return h("div", { class: "chat" }, card("Playground", prompt, h("div", { class: "row", style: { margin: "10px 0" } }, send, meta), out),
      card("Options", h("div", { class: "grid" }, h("label", {}, "Model", model), h("label", {}, "Temperature", temp),
        h("label", { class: "row" }, stream, "Stream tokens"), h("p", { class: "muted small", text: "Requests go through the real gateway pipeline: guardrails, cache, routing, failover and logging. A dedicated “playground” API key is created on first use." }))));
  },

  async keys() {
    const list = await api("/admin/keys");
    const models = (await api("/admin/models")).map((m) => m.alias);
    setActions();
    const reveal = h("div", { "data-testid": "new-key" });
    const name = h("input", { placeholder: "e.g. data-team", "data-testid": "key-name", "aria-label": "Key name" });
    const rpm = h("input", { type: "number", value: 60, min: 1, "data-testid": "key-rpm", "aria-label": "Requests per minute" });
    const budget = h("input", { type: "number", step: "0.01", min: 0, placeholder: "no limit", "data-testid": "key-budget", "aria-label": "Monthly budget (USD)" });
    const allowed = h("select", { multiple: true, "data-testid": "key-models", "aria-label": "Allowed models" }, models.map((m) => h("option", { value: m, text: m })));
    const create = h("button", { class: "btn primary", "data-testid": "key-create", text: "Create key", onclick: async () => {
      try {
        const body = { name: name.value, rpm: +rpm.value, monthly_budget_usd: budget.value === "" ? null : +budget.value, allowed_models: [...allowed.selectedOptions].map((o) => o.value) };
        const r = await api("/admin/keys", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
        reveal.replaceChildren(h("div", { class: "callout good" }, h("b", { text: "Copy this key now — it will not be shown again." }), h("div", { class: "secret", "data-testid": "secret", text: r.key })));
        toast(`Created key “${r.name}”`); name.value = "";
        refreshKeyTable();
      } catch (e) { toast(e.message, true); }
    } });
    const tableHost = h("div");
    const renderTable = (rows) => tableHost.replaceChildren(rows.length ? table(["Name", "Prefix", "Limits", "Spent (month)", "Status", ""], rows.map((k) => [
      k.name, h("span", { class: "mono", text: `${k.prefix}…` }),
      h("span", { class: "muted small", text: `${k.rpm} rpm · ${k.monthly_budget_usd == null ? "no budget" : usd(k.monthly_budget_usd)}${k.allowed_models.length ? " · " + k.allowed_models.join(",") : ""}` }),
      usd(k.spent_this_month_usd), pill(k.revoked ? "revoked" : "active", k.revoked ? "neutral" : "ok"),
      k.revoked ? "" : h("button", { class: "btn danger sm", "data-testid": `revoke-${k.id}`, text: "Revoke", onclick: async () => { if (confirm(`Revoke key “${k.name}”?`)) { await api(`/admin/keys/${k.id}`, { method: "DELETE" }); refreshKeyTable(); } } })]), "keys-table") : empty("No keys yet", "Create one above."));
    const refreshKeyTable = async () => renderTable(await api("/admin/keys"));
    renderTable(list);
    return h("div", { class: "grid" }, card("Create a client API key", h("div", { class: "form-grid" }, h("label", {}, "Name", name), h("label", {}, "Requests / minute", rpm), h("label", {}, "Monthly budget (USD)", budget), h("label", {}, "Allowed models (none = all)", allowed)), h("div", { class: "row", style: { marginTop: "12px" } }, create), reveal), card("API keys", tableHost));
  },
};

function providersStrip(providers) { return card("Provider health", h("div", { class: "grid g3" }, providers.map(providerCard))); }

function providerCard(p) {
  const chaos = p.chaos;
  const body = [h("div", { class: "head" }, h("b", { text: p.name }), pill(p.circuit.replace("_", "-"), p.circuit), pill(p.type, "neutral")),
    h("div", { class: "bar", title: `success rate ${(p.success_rate * 100).toFixed(0)}%` }, h("i", { style: { width: `${p.success_rate * 100}%`, background: p.success_rate > 0.9 ? COLORS.ok : p.success_rate > 0.6 ? COLORS.warn : COLORS.err } })),
    h("div", { class: "muted small", text: `${fmt(p.requests, 0)} requests · ${fmt(p.errors, 0)} errors · EWMA ${ms(p.ewma_latency_ms)}` }),
    p.last_error && h("div", { class: "small", style: { color: "#ff8a9a" }, text: p.last_error.slice(0, 120) })];
  if (chaos) {
    const fr = h("input", { type: "range", min: 0, max: 100, value: Math.round(chaos.failure_rate * 100), "aria-label": `Failure rate for ${p.name}`, "data-testid": `chaos-rate-${p.name}` });
    const lat = h("input", { type: "number", min: 0, max: 60000, value: chaos.latency_ms, "aria-label": `Latency for ${p.name}`, "data-testid": `chaos-latency-${p.name}` });
    const label = h("span", { class: "muted small", text: `failure ${fr.value}%` });
    fr.addEventListener("input", () => { label.textContent = `failure ${fr.value}%`; state.dirty = true; });
    lat.addEventListener("input", () => { state.dirty = true; });
    body.push(h("div", { class: "grid", style: { gap: "6px" } }, h("div", { class: "muted small", text: "Chaos controls (mock provider)" }), h("div", { class: "row" }, fr, label), h("div", { class: "row" }, lat, h("span", { class: "muted small", text: "ms latency" }),
      h("button", { class: "btn sm", "data-testid": `chaos-apply-${p.name}`, text: "Apply", onclick: async () => { await api(`/admin/providers/${p.name}/chaos`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ failure_rate: fr.value / 100, latency_ms: +lat.value }) }); toast(`${p.name}: ${fr.value}% failures, ${lat.value} ms`); render(); } }))));
  }
  return h("div", { class: "card pcard", "data-testid": `provider-${p.name}` }, body);
}

/* ---------- playground + simulation ---------- */
async function playgroundKey() {
  if (state.pgKey) return state.pgKey;
  const r = await api("/admin/keys", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name: "playground", rpm: 600 }) });
  state.pgKey = r.key; sessionStorage.setItem("ig_pg", r.key); return r.key;
}

async function chat({ model, prompt, stream, temperature, out, meta }) {
  const key = await playgroundKey();
  const body = { model, messages: [{ role: "user", content: prompt }], stream, ...(temperature !== "" && { temperature: +temperature }) };
  const t0 = performance.now();
  const res = await fetch("/v1/chat/completions", { method: "POST", headers: { "Content-Type": "application/json", Authorization: `Bearer ${key}` }, body: JSON.stringify(body) });
  if (!res.ok) { const b = await res.json().catch(() => ({})); throw new Error(b.error?.message || res.statusText); }
  const tags = [res.headers.get("x-infergate-provider") && pill(`provider ${res.headers.get("x-infergate-provider")}`, "violet"),
    pill(`attempts ${res.headers.get("x-infergate-attempts") || 0}`, Number(res.headers.get("x-infergate-attempts")) > 1 ? "warn" : "neutral"), pill(`cache ${res.headers.get("x-infergate-cache")}`, res.headers.get("x-infergate-cache") === "hit" ? "info" : "neutral")];
  if (!stream) {
    const j = await res.json();
    out.textContent = j.choices[0].message.content;
    meta.replaceChildren(...tags.filter(Boolean), pill(ms(performance.now() - t0), "neutral"), pill(`${j.usage.total_tokens} tokens`, "neutral"));
    return;
  }
  const reader = res.body.getReader(), dec = new TextDecoder(); let buf = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });
    const parts = buf.split("\n\n"); buf = parts.pop();
    for (const p of parts) {
      const data = p.replace(/^data: /, "");
      if (data === "[DONE]") continue;
      const j = JSON.parse(data);
      if (j.error) throw new Error(j.error.message);
      out.textContent += j.choices?.[0]?.delta?.content || "";
    }
  }
  meta.replaceChildren(...tags.filter(Boolean), pill(ms(performance.now() - t0), "neutral"), pill("streamed", "neutral"));
}

async function simulate() {
  const models = (await api("/admin/models")).map((m) => m.alias);
  const prompts = ["Explain rate limiting in one paragraph.", "Write a haiku about failover.", "What is a circuit breaker?", "List three uses of embeddings.", "Contact me at jane@example.com about the invoice."];
  const btn = $("[data-testid=simulate]"); if (btn) btn.disabled = true;
  let ok = 0, fail = 0;
  for (let i = 0; i < 20; i++) {
    const out = h("div"), meta = h("div");
    try { await chat({ model: models[i % models.length], prompt: prompts[i % prompts.length], stream: i % 5 === 0, temperature: i % 4 === 0 ? "0" : "", out, meta }); ok++; } catch { fail++; }
  }
  toast(`Sent 20 requests: ${ok} ok, ${fail} failed`, fail > 0 && ok === 0); render();
}

/* ---------- shell ---------- */
const NAV = [["overview", "Overview"], ["providers", "Providers"], ["routes", "Routes"], ["requests", "Requests"], ["playground", "Playground"], ["keys", "API keys"]];
function setActions(...els) { $("#top-actions").replaceChildren(...els.filter(Boolean)); }

function renderNav() {
  $("#nav").replaceChildren(...NAV.map(([id, label]) => h("button", { class: state.view === id ? "active" : "", "data-testid": `nav-${id}`, onclick: () => go(id), text: label })));
}

function go(view) {
  state.view = view; location.hash = `#/${view}`; $("#side").classList.remove("open");
  $("#view").replaceChildren(h("div", { class: "empty", "data-testid": "loading", text: "Loading…" }));
  render();
}

function tick() { if (state.dirty) state.timer = setTimeout(tick, 10000); else render(); }  // never wipe unsaved edits

let renderSeq = 0;
async function render() {
  clearTimeout(state.timer);
  state.dirty = false;
  const seq = ++renderSeq;
  renderNav();
  $("#title").textContent = NAV.find(([id]) => id === state.view)?.[1] || "Overview";
  const host = $("#view");
  if (!state.key) { setActions(); host.replaceChildren(empty("Enter your admin key", "Paste the admin key (INFERGATE_ADMIN_KEY, or the one printed at startup) in the sidebar and press Connect.")); return; }
  try {
    const view = await views[state.view]();
    if (seq !== renderSeq) return;  // a newer navigation superseded this render
    host.replaceChildren(view);
    $("#conn-state").textContent = "Connected";
    if (state.view === "overview" || state.view === "providers") state.timer = setTimeout(tick, 10000);
  } catch (e) {
    if (seq !== renderSeq) return;
    if (e.status === 401) { $("#conn-state").textContent = "Invalid admin key"; host.replaceChildren(empty("Admin key rejected", "Check the key and press Connect again.")); }
    else host.replaceChildren(h("div", { class: "callout bad", text: e.message }));
  }
}

$("#connect").onclick = () => { state.key = $("#admin-key").value.trim(); sessionStorage.setItem("ig_admin", state.key); state.pgKey = ""; sessionStorage.removeItem("ig_pg"); render(); };
$("#admin-key").addEventListener("keydown", (e) => { if (e.key === "Enter") $("#connect").click(); });
$("#menu").onclick = () => $("#side").classList.toggle("open");
$("#admin-key").value = state.key;
const m = location.hash.match(/^#\/(\w+)/); if (m && views[m[1]]) state.view = m[1];
render();
