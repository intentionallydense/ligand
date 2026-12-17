import { escapeHtml } from "./markdown.js";

export const USAGE_KIND_ORDER = ["turn", "fold", "title", "project"];
export const USAGE_KIND_LABELS = {
  turn: "turn",
  fold: "fold",
  title: "title",
  project: "project",
};
export const USAGE_KIND_TITLES = {
  turn: "Conversation turns",
  fold: "Memory folds",
  title: "Auto-titles",
  project: "Project-state passes",
};

/**
 * Format a token count compactly (e.g. 1.24M, 81.2k, 512, 0).
 * Per docs/wire.md, counts not reported by a provider are `null` (NEVER `0`)
 * and must always display as "—".
 */
export function formatTokenCount(n) {
  if (n === null || n === undefined || typeof n === "boolean") return "—";
  const num = Number(n);
  if (!Number.isFinite(num)) return "—";
  const v = Math.trunc(num);
  if (v < 1000) return String(v);
  if (v < 999_950) {
    return `${(v / 1000).toFixed(1).replace(/\.0$/, "")}k`;
  }
  const m = v / 1_000_000;
  return `${m >= 10 ? m.toFixed(1) : m.toFixed(2)}M`;
}

export function formatExactTokens(n) {
  if (n === null || n === undefined || typeof n === "boolean") return "Not reported";
  const num = Number(n);
  if (!Number.isFinite(num)) return "Not reported";
  return Math.trunc(num).toLocaleString("en-US");
}

export function formatCachePct(cached, prompt) {
  if (cached === null || cached === undefined || typeof cached === "boolean") return null;
  if (prompt === null || prompt === undefined || typeof prompt === "boolean") return null;
  const c = Number(cached);
  const p = Number(prompt);
  if (!Number.isFinite(c) || !Number.isFinite(p) || p <= 0) return null;
  const pct = Math.min(100, Math.max(0, (c / p) * 100));
  return `${pct === 0 || pct === 100 ? Math.round(pct) : pct.toFixed(1)}%`;
}

export function renderTokenSpan(n, extraClass = "") {
  const isNull = n === null || n === undefined || typeof n === "boolean" || !Number.isFinite(Number(n));
  const cls = ["tok-num", isNull ? "tok-null" : "", extraClass].filter(Boolean).join(" ");
  const tip = isNull ? "Not reported by provider" : `${formatExactTokens(n)} tokens`;
  return `<span class="${cls}" title="${escapeHtml(tip)}">${escapeHtml(formatTokenCount(n))}</span>`;
}

export function buildUsageHash({ group = "day", since = "", until = "", session = "" } = {}) {
  const qs = new URLSearchParams();
  if (group && group !== "day") qs.set("group", group);
  if (since) qs.set("since", since);
  if (until) qs.set("until", until);
  if (session) qs.set("session", session);
  const suffix = qs.toString();
  return suffix ? `#/usage?${suffix}` : "#/usage";
}

function utcDateOffset(deltaDays = 0) {
  const d = new Date(Date.now() + deltaDays * 86_400_000);
  return d.toISOString().slice(0, 10);
}

function formatUtcStamp(iso) {
  if (!iso) return "—";
  try {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    const s = d.toISOString();
    return `${s.slice(0, 10)} ${s.slice(11, 16)}Z`;
  } catch (_) {
    return String(iso);
  }
}

function renderProportionBarHtml(g, maxTotal) {
  const total = g.total_tokens;
  if (total === null || total === undefined || total <= 0 || maxTotal <= 0) {
    return `<div class="usage-bar-track empty" title="No reported token counts"></div>`;
  }
  const barPct = Math.max(1.5, Math.min(100, (total / maxTotal) * 100));
  const prompt = Math.max(0, g.prompt_tokens || 0);
  const cached = g.cached_tokens != null ? Math.min(prompt, Math.max(0, g.cached_tokens)) : 0;
  const uncached = Math.max(0, prompt - cached);
  const completion = Math.max(0, g.completion_tokens || 0);
  const denom = cached + uncached + completion;

  const tipParts = [
    `Total: ${formatExactTokens(total)}`,
    `Prompt: ${formatExactTokens(g.prompt_tokens)}`,
    `Cached: ${formatExactTokens(g.cached_tokens)}`,
    `Completion: ${formatExactTokens(g.completion_tokens)}`,
  ];
  if (g.reasoning_tokens != null) {
    tipParts.push(`Reasoning: ${formatExactTokens(g.reasoning_tokens)}`);
  }
  const tip = tipParts.join(" · ");

  if (denom <= 0) {
    return `
      <div class="usage-bar-track" title="${escapeHtml(tip)}">
        <div class="usage-bar-seg seg-uncached" style="width:${barPct.toFixed(2)}%;"></div>
      </div>
    `;
  }

  const cachedW = (cached / denom) * barPct;
  const uncachedW = (uncached / denom) * barPct;
  const compW = (completion / denom) * barPct;

  return `
    <div class="usage-bar-track" title="${escapeHtml(tip)}">
      ${cachedW > 0 ? `<div class="usage-bar-seg seg-cached" style="width:${cachedW.toFixed(2)}%;"></div>` : ""}
      ${uncachedW > 0 ? `<div class="usage-bar-seg seg-uncached" style="width:${uncachedW.toFixed(2)}%;"></div>` : ""}
      ${compW > 0 ? `<div class="usage-bar-seg seg-completion" style="width:${compW.toFixed(2)}%;"></div>` : ""}
    </div>
  `;
}

function renderGroupKeyCell(g, group, sessionMap) {
  if (group === "day") {
    return `<code class="usage-key-code">${escapeHtml(g.key || "—")}</code>`;
  }
  if (group === "model") {
    const connHtml = g.connection
      ? `<span class="usage-conn-meta" title="Connection: ${escapeHtml(g.connection)}">${escapeHtml(g.connection)}</span>`
      : "";
    return `
      <div class="usage-key-cell">
        <code class="usage-key-code">${escapeHtml(g.key || "—")}</code>${connHtml}
      </div>
    `;
  }
  // group === "session"
  const ses = sessionMap.get(g.key);
  const handle = g.handle || ses?.handle || "";
  const title = g.title || ses?.title || g.key || "Session";
  return `
    <a href="#/harness" class="usage-session-link" data-open-session="${escapeHtml(g.key || "")}" title="Open session in Harness">
      ${handle ? `<code class="session-item-handle">${escapeHtml(handle)}</code>` : ""}
      <span class="usage-session-title">${escapeHtml(title)}</span>
    </a>
  `;
}

let usageRenderSeq = 0;

export async function renderUsageView(container, ctx, route = {}) {
  const { state, api, navigate, refreshSession } = ctx;
  const seq = ++usageRenderSeq;

  const group = ["day", "session", "model"].includes(route.group) ? route.group : "day";
  const since = route.since || "";
  const until = route.until || "";
  const session = route.session || "";

  const todayUtc = utcDateOffset(0);
  const last7dSince = utcDateOffset(-6);
  const tomorrowUtc = utcDateOffset(1);

  const isAllTime = !since && !until;
  const isLast7d = since === last7dSince && !until;
  const isToday = since === todayUtc && (!until || until === tomorrowUtc);

  const sessions = state.sessions || [];
  const sessionMap = new Map(sessions.map((s) => [s.id, s]));
  const activeSessionObj = session ? sessionMap.get(session) : null;

  const sessionOptionsHtml = [
    `<option value="">All sessions</option>`,
    ...sessions.map((s) => {
      const lbl = s.handle ? `${s.handle} · ${s.title || s.id}` : s.title || s.id;
      return `<option value="${escapeHtml(s.id)}" ${s.id === session ? "selected" : ""}>${escapeHtml(lbl)}</option>`;
    }),
    ...(session && !activeSessionObj
      ? [`<option value="${escapeHtml(session)}" selected>${escapeHtml(session)}</option>`]
      : []),
  ].join("");

  const renderShell = ({ loading = false, error = "", data = null }) => {
    const totals = data?.totals || {
      calls: 0,
      unreported: 0,
      prompt_tokens: null,
      completion_tokens: null,
      cached_tokens: null,
      reasoning_tokens: null,
      total_tokens: null,
    };
    const groups = Array.isArray(data?.groups) ? data.groups : [];
    const maxTotal = groups.reduce((acc, g) => Math.max(acc, g.total_tokens || 0), 0);

    const cachePct = formatCachePct(totals.cached_tokens, totals.prompt_tokens);
    const cacheRatio =
      totals.cached_tokens != null && totals.prompt_tokens > 0
        ? Math.min(100, Math.max(0, (Number(totals.cached_tokens) / Number(totals.prompt_tokens)) * 100))
        : null;
    const promptMiniBarHtml =
      cacheRatio !== null
        ? `<div class="usage-kpi-bar" aria-hidden="true"><div class="usage-kpi-bar-fill seg-cached" style="width:${cacheRatio.toFixed(1)}%;"></div></div>`
        : "";
    const promptSubHtml =
      totals.cached_tokens !== null && totals.cached_tokens !== undefined
        ? `Cached ${renderTokenSpan(totals.cached_tokens)}${cachePct ? ` <span class="usage-kpi-pct">· ${escapeHtml(cachePct)}</span>` : ""}`
        : `Cached <span class="tok-num tok-null">—</span>`;

    const reasoningRatio =
      totals.reasoning_tokens != null && totals.completion_tokens > 0
        ? Math.min(100, Math.max(0, (Number(totals.reasoning_tokens) / Number(totals.completion_tokens)) * 100))
        : null;
    const completionMiniBarHtml =
      reasoningRatio !== null
        ? `<div class="usage-kpi-bar" aria-hidden="true"><div class="usage-kpi-bar-fill seg-completion" style="width:${reasoningRatio.toFixed(1)}%;"></div></div>`
        : "";
    const completionSubHtml =
      totals.reasoning_tokens !== null && totals.reasoning_tokens !== undefined
        ? `Reasoning ${renderTokenSpan(totals.reasoning_tokens)}`
        : `Reasoning <span class="tok-num tok-null">—</span>`;

    const callsSubHtml =
      totals.unreported > 0
        ? `<span class="usage-unrep-text" title="${totals.unreported} call(s) reported no token counts">${totals.unreported} unreported*</span>`
        : totals.calls > 0
        ? `All reported`
        : `No calls in range`;

    const groupUnit = group === "day" ? "day" : group === "model" ? "model" : "session";
    const totalSubHtml =
      groups.length > 0
        ? `${groups.length} ${groupUnit}${groups.length === 1 ? "" : "s"}`
        : `Prompt + completion`;

    const keyColHeader = group === "day" ? "Day (UTC)" : group === "model" ? "Model" : "Session";

    const activeFilterPillHtml = session
      ? `
        <div class="usage-active-filter">
          <span class="chip accent">
            Session: ${
              activeSessionObj?.handle ? `<code>${escapeHtml(activeSessionObj.handle)}</code> · ` : ""
            }${escapeHtml(activeSessionObj?.title || session)}
            <button type="button" class="ghost-btn compact-btn usage-clear-pill-btn" id="usage-clear-session" aria-label="Clear session filter" title="Show all sessions">✕</button>
          </span>
        </div>
      `
      : "";

    let bodyContentHtml = "";
    if (loading) {
      bodyContentHtml = `<div class="usage-empty-card">Loading token usage…</div>`;
    } else if (error) {
      bodyContentHtml = `<div class="notice-row warn"><span>⚠ ${escapeHtml(error)}</span></div>`;
    } else if (!totals.calls || groups.length === 0) {
      const hasFilters = Boolean(since || until || session);
      bodyContentHtml = `
        <div class="usage-empty-card">
          <div class="usage-empty-title">No recorded model calls</div>
          <p class="usage-empty-desc">
            ${
              hasFilters
                ? "No calls match the active date range or session filter."
                : "Token usage will appear here automatically after your first model turn."
            }
          </p>
          ${hasFilters ? `<button type="button" class="secondary-btn compact-btn" id="usage-reset-filters">Clear filters</button>` : ""}
        </div>
      `;
    } else {
      const rowsHtml = groups
        .map((g) => {
          const rowCachePct = formatCachePct(g.cached_tokens, g.prompt_tokens);
          const unrepMarkHtml =
            g.unreported > 0
              ? `<span class="usage-unrep-mark" title="${g.unreported} call${g.unreported === 1 ? "" : "s"} reported no token counts" aria-label="${g.unreported} unreported">*</span>`
              : `<span class="usage-unrep-spacer" aria-hidden="true"></span>`;
          return `
            <tr>
              <td class="usage-col-key">${renderGroupKeyCell(g, group, sessionMap)}</td>
              <td class="usage-col-bar">${renderProportionBarHtml(g, maxTotal)}</td>
              <td class="usage-col-num usage-col-calls">
                <span class="tok-num">${g.calls.toLocaleString("en-US")}</span>${unrepMarkHtml}
              </td>
              <td class="usage-col-num">${renderTokenSpan(g.prompt_tokens)}</td>
              <td class="usage-col-num">
                ${renderTokenSpan(g.cached_tokens)}${rowCachePct ? `<span class="usage-pct-sub">${escapeHtml(rowCachePct)}</span>` : ""}
              </td>
              <td class="usage-col-num">${renderTokenSpan(g.completion_tokens)}</td>
              <td class="usage-col-num">${renderTokenSpan(g.reasoning_tokens)}</td>
              <td class="usage-col-num usage-col-total">${renderTokenSpan(g.total_tokens, "tok-strong")}</td>
              <td class="usage-col-last" title="${escapeHtml(g.last || "")}">${escapeHtml(formatUtcStamp(g.last))}</td>
            </tr>
          `;
        })
        .join("");

      const unrepHint = totals.unreported > 0 ? `<span class="usage-unrep-legend">* ${totals.unreported} unreported</span> · ` : "";

      bodyContentHtml = `
        <section class="usage-table-card">
          <div class="usage-table-head">
            <div class="usage-legend" aria-label="Token bar legend">
              <span class="usage-legend-item"><span class="usage-swatch seg-cached"></span>Cached prompt</span>
              <span class="usage-legend-item"><span class="usage-swatch seg-uncached"></span>Uncached prompt</span>
              <span class="usage-legend-item"><span class="usage-swatch seg-completion"></span>Completion</span>
            </div>
            <span class="usage-table-hint">${unrepHint}Hover for exact counts · <code>—</code> not reported</span>
          </div>
          <div class="usage-table-wrap">
            <table class="usage-table">
              <thead>
                <tr>
                  <th>${escapeHtml(keyColHeader)}</th>
                  <th class="usage-th-bar">Share</th>
                  <th class="usage-col-num">Calls</th>
                  <th class="usage-col-num">Prompt</th>
                  <th class="usage-col-num">Cached</th>
                  <th class="usage-col-num">Completion</th>
                  <th class="usage-col-num">Reasoning</th>
                  <th class="usage-col-num">Total</th>
                  <th class="usage-col-last">Last active (UTC)</th>
                </tr>
              </thead>
              <tbody>${rowsHtml}</tbody>
            </table>
          </div>
        </section>
      `;
    }

    const sinceDateVal = since ? since.slice(0, 10) : "";
    const untilDateVal = until ? until.slice(0, 10) : "";

    container.innerHTML = `
      <div class="usage-shell">
        <div class="usage-header">
          <div>
            <h1 class="usage-title">Token Usage</h1>
            <p class="usage-subtitle">Recorded provider usage across turns, memory folds, auto-titles, and project-state passes (UTC).</p>
          </div>
          <button type="button" class="secondary-btn compact-btn" id="usage-refresh-btn">↻ Refresh</button>
        </div>

        <section class="usage-filter-bar" aria-label="Usage filters">
          <div class="usage-filter-group">
            <div class="usage-segmented" role="group" aria-label="Group by">
              <button type="button" class="usage-seg-btn ${group === "day" ? "active" : ""}" data-usage-group="day">By Day</button>
              <button type="button" class="usage-seg-btn ${group === "model" ? "active" : ""}" data-usage-group="model">By Model</button>
              <button type="button" class="usage-seg-btn ${group === "session" ? "active" : ""}" data-usage-group="session">By Session</button>
            </div>

            <div class="usage-segmented" role="group" aria-label="Quick date ranges">
              <button type="button" class="usage-seg-btn ${isAllTime ? "active" : ""}" data-usage-range="all">All time</button>
              <button type="button" class="usage-seg-btn ${isLast7d ? "active" : ""}" data-usage-range="7d">7d</button>
              <button type="button" class="usage-seg-btn ${isToday ? "active" : ""}" data-usage-range="today">Today</button>
            </div>
          </div>

          <div class="usage-filter-inputs">
            <label class="usage-date-field" title="Inclusive UTC start (since <= started)">
              <span>Since</span>
              <input type="date" id="usage-since" class="form-input usage-date-input" value="${escapeHtml(sinceDateVal)}">
            </label>
            <label class="usage-date-field" title="Exclusive UTC end (started < until)">
              <span>Until</span>
              <input type="date" id="usage-until" class="form-input usage-date-input" value="${escapeHtml(untilDateVal)}">
            </label>
            <label class="usage-date-field usage-session-field">
              <span>Session</span>
              <select id="usage-session-select" class="form-select usage-session-select" aria-label="Filter by session">
                ${sessionOptionsHtml}
              </select>
            </label>
          </div>
        </section>

        ${activeFilterPillHtml}

        <section class="usage-kpi-grid" aria-label="Usage summary">
          <div class="usage-kpi-card">
            <div class="usage-kpi-label">Total Tokens</div>
            <div class="usage-kpi-value">${renderTokenSpan(totals.total_tokens)}</div>
            <div class="usage-kpi-sub">${totalSubHtml}</div>
          </div>
          <div class="usage-kpi-card">
            <div class="usage-kpi-label">Prompt Tokens</div>
            <div class="usage-kpi-value">${renderTokenSpan(totals.prompt_tokens)}</div>
            ${promptMiniBarHtml}
            <div class="usage-kpi-sub">${promptSubHtml}</div>
          </div>
          <div class="usage-kpi-card">
            <div class="usage-kpi-label">Completion Tokens</div>
            <div class="usage-kpi-value">${renderTokenSpan(totals.completion_tokens)}</div>
            ${completionMiniBarHtml}
            <div class="usage-kpi-sub">${completionSubHtml}</div>
          </div>
          <div class="usage-kpi-card">
            <div class="usage-kpi-label">Model Calls</div>
            <div class="usage-kpi-value"><span class="tok-num">${totals.calls.toLocaleString("en-US")}</span></div>
            <div class="usage-kpi-sub">${callsSubHtml}</div>
          </div>
        </section>

        ${bodyContentHtml}
      </div>
    `;

    // Wire interactions
    const go = (next) => {
      navigate(buildUsageHash({ group, since, until, session, ...next }));
    };

    container.querySelectorAll("[data-usage-group]").forEach((btn) => {
      btn.addEventListener("click", () => {
        go({ group: btn.getAttribute("data-usage-group") || "day" });
      });
    });

    container.querySelectorAll("[data-usage-range]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const range = btn.getAttribute("data-usage-range");
        if (range === "all") go({ since: "", until: "" });
        else if (range === "7d") go({ since: last7dSince, until: "" });
        else if (range === "today") go({ since: todayUtc, until: "" });
      });
    });

    container.querySelector("#usage-since")?.addEventListener("change", (e) => {
      go({ since: e.target.value || "" });
    });

    container.querySelector("#usage-until")?.addEventListener("change", (e) => {
      go({ until: e.target.value || "" });
    });

    container.querySelector("#usage-session-select")?.addEventListener("change", (e) => {
      go({ session: e.target.value || "" });
    });

    container.querySelector("#usage-clear-session")?.addEventListener("click", () => {
      go({ session: "" });
    });

    container.querySelector("#usage-reset-filters")?.addEventListener("click", () => {
      go({ since: "", until: "", session: "" });
    });

    container.querySelector("#usage-refresh-btn")?.addEventListener("click", () => {
      renderUsageView(container, ctx, { group, since, until, session });
    });

    container.querySelectorAll("[data-open-session]").forEach((link) => {
      link.addEventListener("click", async (e) => {
        e.preventDefault();
        const sid = link.getAttribute("data-open-session");
        if (sid) {
          state.activeSessionId = sid;
          state.streamPinnedToBottom = true;
          await refreshSession(sid).catch(() => {});
        }
        navigate("#/harness");
      });
    });
  };

  renderShell({ loading: true });

  try {
    const data = await api.getUsage({ group, since, until, session });
    if (seq !== usageRenderSeq) return;
    renderShell({ loading: false, data });
  } catch (err) {
    if (seq !== usageRenderSeq) return;
    renderShell({ loading: false, error: err?.message || "Failed to load token usage." });
  }
}
