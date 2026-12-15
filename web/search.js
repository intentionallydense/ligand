// Ligand-Wide Search Palette (Cmd/Ctrl+K & Sidebar Search)
// Matches docs/wire.md (Search 12-15) and server titles[] (#291) + legacy type:"title" (364ed75).

import { escapeHtml } from "./markdown.js";
import { insertItemBySeq, sortItemsBySeq } from "./api.js";

const SEARCH_DEBOUNCE_MS = 180;
const SEARCH_LIMIT = 30;
const SEARCH_Q_MAX = 1000;

function cssEsc(s) {
  const str = String(s ?? "");
  return typeof CSS !== "undefined" && typeof CSS.escape === "function"
    ? CSS.escape(str)
    : str.replace(/["\\]/g, "\\$&");
}

function formatSearchTime(iso) {
  if (!iso) return "";
  try {
    const d = new Date(iso);
    if (!Number.isFinite(d.getTime())) return String(iso);
    return d.toISOString().replace("T", " ").slice(0, 16) + "Z";
  } catch (_) {
    return String(iso);
  }
}

function truncateLabel(str, max = 28) {
  const s = String(str ?? "").trim();
  if (s.length <= max) return s;
  return `${s.slice(0, Math.max(1, max - 1))}…`;
}

/**
 * Render a plain-text search snippet with UTF-16 [start, end) highlight spans.
 * Safely clamps, sorts, and merges overlapping/adjacent spans, escaping every
 * plain and highlighted slice so raw HTML can never be injected.
 */
export function renderSearchSnippetHtml(snippet, spans) {
  const text = String(snippet ?? "");
  if (!text) return "";
  const len = text.length;
  const normalized = [];
  if (Array.isArray(spans)) {
    for (const pair of spans) {
      if (!Array.isArray(pair) || pair.length < 2) continue;
      const rawStart = Number(pair[0]);
      const rawEnd = Number(pair[1]);
      if (!Number.isFinite(rawStart) || !Number.isFinite(rawEnd)) continue;
      const s = Math.max(0, Math.min(len, Math.trunc(rawStart)));
      const e = Math.max(0, Math.min(len, Math.trunc(rawEnd)));
      if (e <= s) continue;
      normalized.push([s, e]);
    }
  }
  if (!normalized.length) {
    return escapeHtml(text);
  }
  normalized.sort((a, b) => (a[0] !== b[0] ? a[0] - b[0] : a[1] - b[1]));
  const merged = [];
  for (const [s, e] of normalized) {
    if (merged.length && s <= merged[merged.length - 1][1]) {
      merged[merged.length - 1][1] = Math.max(merged[merged.length - 1][1], e);
    } else {
      merged.push([s, e]);
    }
  }
  let out = "";
  let cursor = 0;
  for (const [s, e] of merged) {
    if (s > cursor) {
      out += escapeHtml(text.slice(cursor, s));
    }
    out += `<mark class="search-hit-mark">${escapeHtml(text.slice(s, e))}</mark>`;
    cursor = e;
  }
  if (cursor < len) {
    out += escapeHtml(text.slice(cursor));
  }
  return out;
}

/**
 * Build the exact hash route for a wiki search hit (matching parseHashRoute in app.js).
 */
export function buildWikiHitHash(hit) {
  const slug = encodeURIComponent(String(hit?.slug || ""));
  if (hit?.namespace === "talk") {
    return `#/wiki/${slug}/talk`;
  }
  return `#/wiki/${slug}`;
}

/**
 * Normalize a /api/search response so both upcoming server `titles[]` (#291)
 * and legacy `results[]` items with `type === "title"` (364ed75) render cleanly
 * in the top `Sessions` group without duplicates.
 */
export function normalizeSearchResponse(data, sessions = []) {
  const sesById = new Map((sessions || []).filter((s) => s?.id).map((s) => [s.id, s]));
  const titles = [];
  const seenTitleSessions = new Set();

  const pushTitle = (entry) => {
    if (!entry || !entry.session) return;
    if (seenTitleSessions.has(entry.session)) return;
    seenTitleSessions.add(entry.session);
    const live = sesById.get(entry.session);
    titles.push({
      session: entry.session,
      handle: entry.handle ?? live?.handle ?? null,
      title: entry.title ?? live?.title ?? entry.session,
      state: entry.state ?? live?.state ?? "idle",
      archived: entry.archived !== undefined ? entry.archived : (live?.archived ?? null),
      at: entry.at ?? live?.updated ?? live?.created ?? "",
      snippet: entry.snippet ?? "",
      spans: Array.isArray(entry.spans) ? entry.spans : [],
    });
  };

  if (Array.isArray(data?.titles)) {
    for (const t of data.titles) pushTitle(t);
  }

  const hits = [];
  if (Array.isArray(data?.results)) {
    for (const r of data.results) {
      if (!r) continue;
      if (r.type === "title") {
        pushTitle(r);
      } else {
        hits.push(r);
      }
    }
  }

  const wiki = Array.isArray(data?.wiki) ? data.wiki : [];
  return {
    titles,
    wiki,
    results: hits,
    partial: Boolean(data?.partial),
    wikiError: Boolean(data?.wiki_error),
    next: data?.next ?? null,
  };
}

/**
 * Group non-title conversation/tool hits by session, preserving newest-first group order.
 */
export function groupSearchResultsBySession(results, sessions = []) {
  const sesById = new Map((sessions || []).filter((s) => s?.id).map((s) => [s.id, s]));
  const groups = [];
  const bySession = new Map();

  for (const hit of results || []) {
    if (!hit || !hit.session || hit.type === "title") continue;
    let grp = bySession.get(hit.session);
    if (!grp) {
      const live = sesById.get(hit.session);
      grp = {
        sessionId: hit.session,
        title: hit.title || live?.title || hit.session,
        handle: hit.handle || live?.handle || null,
        state: hit.state || live?.state || "idle",
        archived: hit.archived !== undefined ? hit.archived : (live?.archived ?? null),
        hits: [],
        moreInSession: 0,
      };
      bySession.set(hit.session, grp);
      groups.push(grp);
    }
    grp.hits.push(hit);
    const more = Number(hit.more_in_session || 0);
    if (more > grp.moreInSession) grp.moreInSession = more;
  }
  return groups;
}

function isRenderableStreamItem(it) {
  if (!it || !it.id) return false;
  if (it.type === "steps") return false;
  if (it.type === "tool_result" && it.call_id) return false;
  return true;
}

/**
 * Resolve a search hit `{ item_id, seq, type }` against loaded session items into
 * the concrete DOM target item in `#turn-stream`.
 * Crucially, `tool_result` hits pair onto their preceding `tool_call` card since
 * `harness.js` renders `tool_result` output inside the `tool_call` `<details>`.
 */
export function resolveSearchHitTarget(items, hit = {}) {
  const list = Array.isArray(items) ? items : [];
  const itemId = hit?.item_id || null;
  const seq = typeof hit?.seq === "number" && Number.isFinite(hit.seq) ? hit.seq : null;
  const hitType = hit?.type || null;

  let exact = null;
  if (itemId) {
    exact = list.find((it) => it && it.id === itemId) || null;
  }
  if (!exact && seq !== null) {
    exact = list.find((it) => it && it.seq === seq) || null;
  }

  const findPairedToolCall = (callId, beforeSeq) => {
    if (!callId) return null;
    let bestBefore = null;
    let fallbackAny = null;
    for (const it of list) {
      if (!it || it.type !== "tool_call" || it.call_id !== callId) continue;
      fallbackAny = it;
      if (
        beforeSeq !== null &&
        typeof it.seq === "number" &&
        it.seq <= beforeSeq &&
        (!bestBefore || it.seq > bestBefore.seq)
      ) {
        bestBefore = it;
      }
    }
    return bestBefore || fallbackAny;
  };

  if (exact) {
    if (exact.type === "tool_result" && exact.call_id) {
      const paired = findPairedToolCall(exact.call_id, typeof exact.seq === "number" ? exact.seq : seq);
      if (paired) {
        return {
          targetItemId: paired.id,
          targetSeq: typeof paired.seq === "number" ? paired.seq : seq,
          callId: paired.call_id || exact.call_id,
          expandDetails: true,
          needsFetch: false,
          resolvedFrom: "tool_result",
        };
      }
      // tool_result is loaded, but its paired tool_call is older than the loaded window
      return {
        targetItemId: null,
        targetSeq: typeof exact.seq === "number" ? exact.seq : seq,
        callId: exact.call_id,
        expandDetails: true,
        needsFetch: true,
        resolvedFrom: "tool_result_missing_call",
      };
    }

    if (isRenderableStreamItem(exact)) {
      return {
        targetItemId: exact.id,
        targetSeq: typeof exact.seq === "number" ? exact.seq : seq,
        callId: exact.call_id || null,
        expandDetails: exact.type === "tool_call" || exact.type === "thinking" || exact.type === "recall",
        needsFetch: false,
        resolvedFrom: exact.type,
      };
    }
  }

  // Exact item is missing (likely older than loaded 200-item tail window) or non-renderable;
  // compute nearest renderable fallback around `seq` in case fetch doesn't return it.
  let nearest = null;
  if (seq !== null) {
    if (hitType === "tool_result") {
      let bestCall = null;
      for (const it of list) {
        if (it?.type === "tool_call" && typeof it.seq === "number" && it.seq <= seq) {
          if (!bestCall || it.seq > bestCall.seq) bestCall = it;
        }
      }
      if (bestCall && seq - bestCall.seq <= 10) {
        nearest = bestCall;
      }
    }
    if (!nearest) {
      let bestDist = Number.POSITIVE_INFINITY;
      for (const it of list) {
        if (!isRenderableStreamItem(it) || typeof it.seq !== "number") continue;
        const d = Math.abs(it.seq - seq);
        if (d < bestDist) {
          bestDist = d;
          nearest = it;
        }
      }
    }
  }

  return {
    targetItemId: nearest?.id || null,
    targetSeq: typeof nearest?.seq === "number" ? nearest.seq : seq,
    callId: nearest?.call_id || null,
    expandDetails: Boolean(
      hitType === "tool_call" ||
        hitType === "tool_result" ||
        nearest?.type === "tool_call" ||
        nearest?.type === "thinking" ||
        nearest?.type === "recall"
    ),
    needsFetch: true,
    resolvedFrom: nearest ? "nearest" : "none",
  };
}

function formatHitBadge(hit) {
  if (hit.type === "tool_call") {
    return { cls: "search-badge-tool", text: `tool: ${hit.tool || "tool"}` };
  }
  if (hit.type === "tool_result") {
    return { cls: "search-badge-output", text: `output: ${hit.tool || "tool"}` };
  }
  if (hit.role === "user") {
    return { cls: "search-badge-user", text: "user" };
  }
  if (hit.role === "assistant") {
    return { cls: "search-badge-assistant", text: "assistant" };
  }
  return { cls: "", text: hit.role || hit.type || "item" };
}

function renderStateChipHtml(st) {
  if (!st || st === "idle") return "";
  const cls = st === "running" ? "accent" : st === "awaiting_approval" ? "warn" : "";
  const label = st === "awaiting_approval" ? "approval" : st;
  return `<span class="chip ${cls}">${escapeHtml(label)}</span>`;
}

/**
 * Pure renderer for the search modal results region (empty state, recent sessions,
 * 3 grouped search sections, notices, per-session expansion, and pagination).
 */
export function renderSearchResultsBodyHtml({
  q = "",
  role = "",
  scopeSessionId = "",
  scopeSessionTitle = "",
  loading = false,
  loadingMore = false,
  error = "",
  data = null,
  sessions = [],
  activeIndex = 0,
} = {}) {
  const navItems = [];
  const trimmedQ = String(q || "").trim();
  const notices = [];

  if (data?.partial) {
    notices.push(
      `<div class="search-notice search-notice-partial" role="status">⟳ Still indexing older history — some older matches may appear shortly.</div>`
    );
  }
  if (data?.wiki_error) {
    notices.push(
      `<div class="search-notice search-notice-warn" role="status">⚠ Wiki pages couldn't be searched right now.</div>`
    );
  }
  if (error) {
    notices.push(`<div class="search-notice search-notice-error" role="alert">⚠ ${escapeHtml(error)}</div>`);
  }

  // Empty query -> Recent Sessions switcher (unarchived first, then archived) + Quick Wiki jump
  if (!trimmedQ) {
    const byRecency = (a, b) =>
      String(b?.updated || b?.created || "").localeCompare(String(a?.updated || a?.created || ""));
    const activeSessions = (sessions || []).filter((s) => s && !s.archived).slice().sort(byRecency);
    const archivedSessions = (sessions || []).filter((s) => s && Boolean(s.archived)).slice().sort(byRecency);
    const ordered = [...activeSessions, ...archivedSessions].slice(0, 14);

    const sessionRowsHtml = ordered
      .map((s) => {
        const idx = navItems.length;
        navItems.push({ kind: "session", session: s.id });
        const isActive = idx === activeIndex;
        return `
          <button type="button" class="search-result-row search-session-row${isActive ? " is-active" : ""}" data-search-nav-idx="${idx}" data-search-action="session" data-session-id="${escapeHtml(s.id)}">
            <div class="search-row-top">
              <span class="search-row-title">${escapeHtml(s.title || s.id)}</span>
              <span class="search-row-chips">
                ${s.handle ? `<code class="search-handle-code">${escapeHtml(s.handle)}</code>` : ""}
                ${renderStateChipHtml(s.state)}
                ${s.archived ? `<span class="chip muted-chip">archived</span>` : ""}
              </span>
            </div>
            ${
              s.updated || s.created
                ? `<div class="search-row-meta">${escapeHtml(formatSearchTime(s.updated || s.created))}</div>`
                : ""
            }
          </button>
        `;
      })
      .join("");

    const wikiIdx = navItems.length;
    navItems.push({ kind: "route", hash: "#/wiki:index" });
    const wikiActive = wikiIdx === activeIndex;

    const html = `
      ${notices.join("")}
      <div class="search-section">
        <div class="search-section-head">
          <span>Recent Sessions</span>
          ${ordered.length ? `<span class="chip">${ordered.length}</span>` : ""}
        </div>
        ${
          sessionRowsHtml
            ? `<div class="search-section-list">${sessionRowsHtml}</div>`
            : `<div class="search-empty-hint">No sessions yet. Type above to search across Ligand.</div>`
        }
      </div>
      <div class="search-section">
        <div class="search-section-head"><span>Quick Jump</span></div>
        <div class="search-section-list">
          <button type="button" class="search-result-row${wikiActive ? " is-active" : ""}" data-search-nav-idx="${wikiIdx}" data-search-action="route" data-route-hash="#/wiki:index">
            <div class="search-row-top">
              <span class="search-row-title">Browse all Wiki pages</span>
              <span class="search-row-chips"><span class="chip">wiki</span></span>
            </div>
          </button>
        </div>
      </div>
    `;
    return { html, navItems };
  }

  if (loading && !data) {
    return {
      html: `${notices.join("")}<div class="search-empty-hint">Searching…</div>`,
      navItems,
    };
  }

  const norm = normalizeSearchResponse(data || {}, sessions);
  const groups = groupSearchResultsBySession(norm.results, sessions);
  const sectionsHtml = [];

  // Section 1: Sessions (titles[] + deduplicated legacy type:"title")
  if (norm.titles.length) {
    const rows = norm.titles
      .map((t) => {
        const idx = navItems.length;
        navItems.push({ kind: "session", session: t.session });
        const isActive = idx === activeIndex;
        const snippetHtml = t.snippet ? renderSearchSnippetHtml(t.snippet, t.spans) : "";
        return `
          <button type="button" class="search-result-row search-session-row${isActive ? " is-active" : ""}" data-search-nav-idx="${idx}" data-search-action="session" data-session-id="${escapeHtml(t.session)}">
            <div class="search-row-top">
              <span class="search-row-title">${escapeHtml(t.title || t.session)}</span>
              <span class="search-row-chips">
                ${t.handle ? `<code class="search-handle-code">${escapeHtml(t.handle)}</code>` : ""}
                ${renderStateChipHtml(t.state)}
                ${t.archived ? `<span class="chip muted-chip">archived</span>` : ""}
              </span>
            </div>
            ${snippetHtml ? `<div class="search-snippet">${snippetHtml}</div>` : ""}
          </button>
        `;
      })
      .join("");
    sectionsHtml.push(`
      <section class="search-section" data-search-section="sessions">
        <div class="search-section-head">
          <span>Sessions</span>
          <span class="chip">${norm.titles.length}</span>
        </div>
        <div class="search-section-list">${rows}</div>
      </section>
    `);
  }

  // Section 2: Wiki (main + talk)
  if (norm.wiki.length) {
    const rows = norm.wiki
      .map((w) => {
        const hash = buildWikiHitHash(w);
        const idx = navItems.length;
        navItems.push({ kind: "wiki", hash, namespace: w.namespace, slug: w.slug });
        const isActive = idx === activeIndex;
        const isTalk = w.namespace === "talk";
        const rawTitle = String(w.title || w.slug || "");
        const displayTitle = isTalk ? rawTitle.replace(/^Talk:\s*/i, "") || rawTitle : rawTitle;
        const snippetHtml = renderSearchSnippetHtml(w.snippet || "", w.spans);
        return `
          <button type="button" class="search-result-row search-wiki-row${isActive ? " is-active" : ""}" data-search-nav-idx="${idx}" data-search-action="wiki" data-wiki-hash="${escapeHtml(hash)}">
            <div class="search-row-top">
              <span class="search-row-title">
                ${isTalk ? `<span class="chip accent search-talk-badge">Talk:</span> ` : ""}${escapeHtml(displayTitle)}
              </span>
              <span class="search-row-chips">
                <code class="search-handle-code">${escapeHtml(w.slug || "")}</code>
                ${w.updated_at ? `<span class="search-row-time">${escapeHtml(formatSearchTime(w.updated_at))}</span>` : ""}
              </span>
            </div>
            ${snippetHtml ? `<div class="search-snippet">${snippetHtml}</div>` : ""}
          </button>
        `;
      })
      .join("");
    sectionsHtml.push(`
      <section class="search-section" data-search-section="wiki">
        <div class="search-section-head">
          <span>Wiki</span>
          <span class="chip">${norm.wiki.length}</span>
        </div>
        <div class="search-section-list">${rows}</div>
      </section>
    `);
  }

  // Section 3: Conversation & Tool Matches (grouped by session)
  if (groups.length) {
    const groupsHtml = groups
      .map((grp) => {
        const hitRowsHtml = grp.hits
          .map((hit) => {
            const idx = navItems.length;
            navItems.push({
              kind: "hit",
              session: hit.session,
              item_id: hit.item_id ?? null,
              seq: hit.seq ?? null,
              type: hit.type || null,
            });
            const isActive = idx === activeIndex;
            const badge = formatHitBadge(hit);
            const snippetHtml = renderSearchSnippetHtml(hit.snippet || "", hit.spans);
            return `
              <button type="button" class="search-result-row search-hit-row${isActive ? " is-active" : ""}" data-search-nav-idx="${idx}" data-search-action="hit" data-session-id="${escapeHtml(hit.session)}" data-item-id="${escapeHtml(hit.item_id || "")}" data-seq="${hit.seq != null ? escapeHtml(String(hit.seq)) : ""}" data-hit-type="${escapeHtml(hit.type || "")}">
                <div class="search-hit-meta">
                  <span class="chip search-role-badge ${badge.cls}">${escapeHtml(badge.text)}</span>
                  ${hit.seq != null ? `<span class="search-seq-tag">#${escapeHtml(String(hit.seq))}</span>` : ""}
                  <span class="search-row-time">${escapeHtml(formatSearchTime(hit.at))}</span>
                </div>
                <div class="search-snippet">${snippetHtml}</div>
              </button>
            `;
          })
          .join("");

        const showMoreBtn =
          !scopeSessionId && grp.moreInSession > 0
            ? `<button type="button" class="ghost-btn compact-btn search-more-session-btn" data-search-scope-session="${escapeHtml(grp.sessionId)}" data-search-scope-title="${escapeHtml(grp.title || grp.sessionId)}">Show ${grp.moreInSession} more in this session →</button>`
            : "";

        return `
          <div class="search-session-group" data-search-group-session="${escapeHtml(grp.sessionId)}">
            <div class="search-group-head">
              <span class="search-group-title">${escapeHtml(grp.title || grp.sessionId)}</span>
              <span class="search-row-chips">
                ${grp.handle ? `<code class="search-handle-code">${escapeHtml(grp.handle)}</code>` : ""}
                ${renderStateChipHtml(grp.state)}
                ${grp.archived ? `<span class="chip muted-chip">archived</span>` : ""}
              </span>
            </div>
            <div class="search-group-hits">${hitRowsHtml}</div>
            ${showMoreBtn}
          </div>
        `;
      })
      .join("");

    const loadMoreHtml = norm.next
      ? `
        <div class="search-load-more-wrap">
          <button type="button" class="secondary-btn compact-btn search-load-more-btn" id="btn-search-load-more" ${loadingMore ? "disabled" : ""}>
            ${loadingMore ? "Loading older matches…" : "Load older matches"}
          </button>
        </div>
      `
      : "";

    sectionsHtml.push(`
      <section class="search-section" data-search-section="hits">
        <div class="search-section-head">
          <span>Conversation &amp; Tool Matches</span>
          <span class="chip">${norm.results.length}</span>
        </div>
        <div class="search-groups-list">${groupsHtml}</div>
        ${loadMoreHtml}
      </section>
    `);
  }

  if (!sectionsHtml.length && !error) {
    const activeFilters = [];
    if (role) activeFilters.push(`role: ${role}`);
    if (scopeSessionId) activeFilters.push(`session: ${scopeSessionTitle || scopeSessionId}`);
    const filterNote = activeFilters.length
      ? ` with filter (${activeFilters.join(", ")})`
      : "";
    sectionsHtml.push(
      `<div class="search-empty-hint">No matches found for “${escapeHtml(trimmedQ)}”${escapeHtml(filterNote)}.</div>`
    );
  }

  return {
    html: `${notices.join("")}${sectionsHtml.join("")}`,
    navItems,
  };
}

/**
 * Open a search match at that exact item inside `#turn-stream`.
 * Fetches historical items via GET /api/sessions/:id/items?after=&upto= if the
 * hit (or its paired tool_call) falls before the loaded 200-item tail window,
 * unpins sticky-bottom auto-scroll, expands collapsed <details>, scrolls smoothly,
 * and triggers `.search-hit-target-flash`.
 */
export async function jumpToSearchHit(ctx, hit, { container = null } = {}) {
  if (!ctx || !hit || !hit.session) return { jumped: false };
  const { state, api } = ctx;
  const sessionId = hit.session;
  const hasSpecificTarget = Boolean(hit.item_id) || (typeof hit.seq === "number" && Number.isFinite(hit.seq));

  ctx.closeModal?.();
  if (state) {
    state.mobileSidebarOpen = false;
  }

  // Plain session open (from Sessions / Recent Sessions)
  if (!hasSpecificTarget) {
    if (typeof ctx.selectSession === "function") {
      await ctx.selectSession(sessionId, { pinToBottom: true });
    } else {
      if (state) {
        state.activeSessionId = sessionId;
        state.streamPinnedToBottom = true;
      }
      ctx.navigate?.("#/harness");
      await ctx.refreshSession?.(sessionId);
    }
    return { session: sessionId, jumped: false, fetchedOlder: false };
  }

  // Specific item jump: unpin sticky-bottom BEFORE rendering so auto-scroll doesn't yank back down
  if (state) {
    state.streamPinnedToBottom = false;
  }

  const curHash = typeof window !== "undefined" ? window.location.hash : "#/harness";
  const alreadyOnHarness = !curHash || curHash === "#" || curHash.startsWith("#/harness");
  const alreadyLoaded = Boolean(
    alreadyOnHarness && state?.activeSessionId === sessionId && state?.itemsBySession?.has?.(sessionId)
  );

  if (!alreadyLoaded) {
    if (typeof ctx.selectSession === "function") {
      await ctx.selectSession(sessionId, { pinToBottom: false });
    } else {
      if (state) {
        state.activeSessionId = sessionId;
        state.streamPinnedToBottom = false;
      }
      ctx.navigate?.("#/harness");
      await ctx.refreshSession?.(sessionId);
    }
  }

  let items = state?.itemsBySession?.get?.(sessionId) || [];
  let target = resolveSearchHitTarget(items, hit);
  let fetchedOlder = false;

  if (target.needsFetch && typeof hit.seq === "number" && Number.isFinite(hit.seq) && typeof api?.getItems === "function") {
    const afterSeq = Math.max(0, hit.seq - 15);
    const uptoSeq = hit.seq + 25;
    try {
      const res = await api.getItems(sessionId, afterSeq, uptoSeq);
      const fetched = Array.isArray(res) ? res : Array.isArray(res?.items) ? res.items : [];
      if (fetched.length) {
        const merged = Array.isArray(items) ? [...items] : [];
        for (const it of fetched) {
          insertItemBySeq(merged, it, { floorSeq: 0 });
        }
        items = sortItemsBySeq(merged);
        state.itemsBySession.set(sessionId, items);
        let minSeq = Number.POSITIVE_INFINITY;
        for (const it of items) {
          if (typeof it?.seq === "number" && Number.isFinite(it.seq) && it.seq < minSeq) {
            minSeq = it.seq;
          }
        }
        if (state.windowFloorBySession) {
          if (!Number.isFinite(minSeq) || minSeq <= 1) {
            state.windowFloorBySession.delete(sessionId);
          } else {
            const oldFloor = state.windowFloorBySession.get(sessionId);
            state.windowFloorBySession.set(sessionId, oldFloor ? Math.min(oldFloor, minSeq) : minSeq);
          }
        }
        fetchedOlder = true;
        if (state) state.streamPinnedToBottom = false;
        ctx.renderHarness?.();
        target = resolveSearchHitTarget(items, hit);
      }
    } catch (_) {
      // Fall back to best already-loaded target
    }
  }

  const root =
    container ||
    (typeof document !== "undefined" ? document.getElementById("main-view") || document : null);
  const streamEl = root?.querySelector?.("#turn-stream") || null;

  if (state) state.streamPinnedToBottom = false;
  if (streamEl) {
    streamEl._smoothScrolling = false;
    streamEl._programmaticScroll = true;
  }
  root?.querySelector?.("#jump-bottom-btn")?.classList?.remove("hidden");

  let targetEl = null;
  const searchRoot = streamEl || root;
  if (searchRoot && typeof searchRoot.querySelector === "function") {
    if (target.targetItemId) {
      targetEl = searchRoot.querySelector(`[data-item-id="${cssEsc(target.targetItemId)}"]`);
    }
    if (!targetEl && target.callId) {
      targetEl = searchRoot.querySelector(`[data-call-id="${cssEsc(target.callId)}"]`);
    }
    if (!targetEl && target.targetSeq !== null && target.targetSeq !== undefined) {
      targetEl =
        searchRoot.querySelector(`[data-item-seq="${cssEsc(String(target.targetSeq))}"]`) ||
        searchRoot.querySelector(`[data-seq="${cssEsc(String(target.targetSeq))}"]`);
    }
  }

  if (targetEl) {
    // Expand collapsed <details> on the target or any ancestor so tool outputs / recalls are visible
    const openDetailEl = (det) => {
      if (!det || String(det.tagName || "").toUpperCase() !== "DETAILS") return;
      det.open = true;
      const key = det.getAttribute?.("data-detail-key");
      if (key && state) {
        if (!state.openDetails) state.openDetails = new Set();
        state.openDetails.add(key);
      }
    };
    if (target.expandDetails || String(targetEl.tagName || "").toUpperCase() === "DETAILS") {
      openDetailEl(targetEl);
    }
    let anc = targetEl.parentElement || null;
    while (anc && anc !== streamEl) {
      openDetailEl(anc);
      anc = anc.parentElement || null;
    }

    if (typeof targetEl.scrollIntoView === "function") {
      targetEl.scrollIntoView({ behavior: "smooth", block: "center" });
    }

    if (targetEl.classList) {
      targetEl.classList.remove("search-hit-target-flash");
      // Force reflow when re-flashing the same item in a browser
      if (typeof targetEl.offsetWidth === "number") void targetEl.offsetWidth;
      targetEl.classList.add("search-hit-target-flash");
      if (targetEl._searchFlashTimer) clearTimeout(targetEl._searchFlashTimer);
      targetEl._searchFlashTimer = setTimeout(() => {
        targetEl.classList?.remove("search-hit-target-flash");
        targetEl._searchFlashTimer = null;
      }, 2200);
    }
  }

  if (streamEl) {
    const clearProg = () => {
      streamEl._programmaticScroll = false;
    };
    if (typeof requestAnimationFrame === "function") requestAnimationFrame(clearProg);
    else setTimeout(clearProg, 0);
  }

  return {
    session: sessionId,
    jumped: Boolean(targetEl),
    fetchedOlder,
    target,
    element: targetEl,
  };
}

export function isSearchModalOpen() {
  if (typeof document === "undefined") return false;
  const backdrop = document.getElementById("modal-backdrop");
  if (!backdrop || backdrop.classList.contains("hidden")) return false;
  return Boolean(backdrop.querySelector(".search-palette-root"));
}

/**
 * Open the Ligand-Wide Search modal palette (`Cmd/Ctrl+K`, topbar Search, sidebar Search all…).
 */
export function openSearchModal(ctx, { initialQuery = "", initialRole = "", initialSessionId = "" } = {}) {
  if (!ctx || typeof ctx.openModal !== "function") return null;
  const { state, api } = ctx;

  const activeSession =
    (state?.sessions || []).find((s) => s.id === state?.activeSessionId) || null;

  let q = String(initialQuery || "");
  let role = String(initialRole || "");
  let scopeSessionId = String(initialSessionId || "");
  let scopeSessionTitle = scopeSessionId
    ? (state?.sessions || []).find((s) => s.id === scopeSessionId)?.title || scopeSessionId
    : "";
  let data = null;
  let loading = false;
  let loadingMore = false;
  let error = "";
  let activeIndex = 0;
  let navItems = [];
  let debounceTimer = null;
  let abortCtrl = null;
  let reqSeq = 0;
  let closed = false;

  const cancelPending = () => {
    if (debounceTimer) {
      clearTimeout(debounceTimer);
      debounceTimer = null;
    }
    if (abortCtrl) {
      try {
        abortCtrl.abort();
      } catch (_) {}
      abortCtrl = null;
    }
  };

  const cleanup = () => {
    closed = true;
    cancelPending();
  };

  const renderScopeBarHtml = () => {
    const activeTitle = activeSession?.title || activeSession?.handle || activeSession?.id || "";
    const showActiveToggle = Boolean(activeSession);
    const customScoped = Boolean(scopeSessionId && (!activeSession || scopeSessionId !== activeSession.id));

    return `
      <div class="search-scope-pills" role="group" aria-label="Search scope">
        <button type="button" class="search-pill${!scopeSessionId ? " active" : ""}" data-search-scope="">All sessions</button>
        ${
          showActiveToggle
            ? `<button type="button" class="search-pill${scopeSessionId === activeSession.id ? " active" : ""}" data-search-scope="${escapeHtml(activeSession.id)}" title="${escapeHtml(activeTitle)}">This session (${escapeHtml(truncateLabel(activeTitle, 24))})</button>`
            : ""
        }
        ${
          customScoped
            ? `<button type="button" class="search-pill active search-pill-removable" data-search-scope="" title="Clear session filter (${escapeHtml(scopeSessionTitle)})">In: ${escapeHtml(truncateLabel(scopeSessionTitle, 24))} ✕</button>`
            : ""
        }
      </div>
    `;
  };

  const shellHtml = `
    <div class="search-palette-root" id="search-palette-root">
      <div class="search-input-row">
        <span class="search-input-icon" aria-hidden="true"><svg class="search-svg-icon" width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="7" cy="7" r="4.6"/><path d="M10.5 10.5L14 14"/></svg></span>
        <input
          type="search"
          id="search-palette-input"
          class="search-palette-input"
          maxlength="${SEARCH_Q_MAX}"
          autocomplete="off"
          spellcheck="false"
          value="${escapeHtml(q)}"
          placeholder="Search sessions, messages, tools, and wiki…"
          aria-label="Search Ligand"
        >
        <span id="search-loading-ind" class="search-loading-ind hidden" aria-live="polite">Searching…</span>
        <button type="button" class="ghost-btn compact-btn search-clear-btn${q ? "" : " hidden"}" id="btn-search-clear" title="Clear query" aria-label="Clear search">✕</button>
      </div>
      <div class="search-filters-row">
        <div class="search-role-pills" role="tablist" aria-label="Filter by role">
          <button type="button" role="tab" aria-selected="${role === "" ? "true" : "false"}" class="search-pill${role === "" ? " active" : ""}" data-search-role="">All</button>
          <button type="button" role="tab" aria-selected="${role === "user" ? "true" : "false"}" class="search-pill${role === "user" ? " active" : ""}" data-search-role="user">User</button>
          <button type="button" role="tab" aria-selected="${role === "assistant" ? "true" : "false"}" class="search-pill${role === "assistant" ? " active" : ""}" data-search-role="assistant">Assistant</button>
          <button type="button" role="tab" aria-selected="${role === "tool" ? "true" : "false"}" class="search-pill${role === "tool" ? " active" : ""}" data-search-role="tool">Tools</button>
        </div>
        <div id="search-scope-slot">${renderScopeBarHtml()}</div>
      </div>
      <div class="search-results-scroll" id="search-results-scroll" role="listbox" aria-label="Search results"></div>
      <div class="search-palette-foot">
        <span><kbd class="kbd-hint">↑</kbd><kbd class="kbd-hint">↓</kbd> navigate</span>
        <span><kbd class="kbd-hint">↵</kbd> open</span>
        <span><kbd class="kbd-hint">Esc</kbd> close</span>
        <span class="search-foot-tip">Use <code>"quotes"</code> for exact phrases</span>
      </div>
    </div>
  `;

  ctx.openModal("Search Ligand", shellHtml);
  ctx.onModalClose?.(cleanup);

  if (typeof document === "undefined") {
    return { cleanup };
  }

  const rootEl = document.getElementById("search-palette-root");
  const inputEl = document.getElementById("search-palette-input");
  const clearBtn = document.getElementById("btn-search-clear");
  const loadingInd = document.getElementById("search-loading-ind");
  const scopeSlot = document.getElementById("search-scope-slot");
  const resultsEl = document.getElementById("search-results-scroll");
  if (!rootEl || !resultsEl) return { cleanup };

  const syncActiveHighlight = ({ scroll = false } = {}) => {
    const rows = resultsEl.querySelectorAll(".search-result-row[data-search-nav-idx]");
    rows.forEach((row) => {
      const idx = Number(row.getAttribute("data-search-nav-idx"));
      const on = idx === activeIndex;
      row.classList.toggle("is-active", on);
      row.setAttribute("aria-selected", on ? "true" : "false");
      if (on && scroll && typeof row.scrollIntoView === "function") {
        row.scrollIntoView({ block: "nearest" });
      }
    });
  };

  const activateNavItem = async (item) => {
    if (!item) return;
    if (item.kind === "route" && item.hash) {
      cleanup();
      ctx.closeModal?.();
      ctx.navigate?.(item.hash);
      return;
    }
    if (item.kind === "wiki" && item.hash) {
      cleanup();
      ctx.closeModal?.();
      ctx.navigate?.(item.hash);
      return;
    }
    if (item.kind === "session" && item.session) {
      cleanup();
      await jumpToSearchHit(ctx, { session: item.session });
      return;
    }
    if (item.kind === "hit" && item.session) {
      cleanup();
      await jumpToSearchHit(ctx, item);
    }
  };

  const updateFilterUi = () => {
    rootEl.querySelectorAll("[data-search-role]").forEach((btn) => {
      const val = btn.getAttribute("data-search-role") || "";
      const on = val === role;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-selected", on ? "true" : "false");
    });
    if (scopeSlot) {
      scopeSlot.innerHTML = renderScopeBarHtml();
      wireScopeButtons();
    }
    clearBtn?.classList.toggle("hidden", !q);
    loadingInd?.classList.toggle("hidden", !loading);
  };

  const renderResults = () => {
    const rendered = renderSearchResultsBodyHtml({
      q,
      role,
      scopeSessionId,
      scopeSessionTitle,
      loading,
      loadingMore,
      error,
      data,
      sessions: state?.sessions || [],
      activeIndex,
    });
    navItems = rendered.navItems;
    if (activeIndex >= navItems.length) {
      activeIndex = navItems.length ? 0 : -1;
    } else if (activeIndex < 0 && navItems.length > 0) {
      activeIndex = 0;
    }
    resultsEl.innerHTML = rendered.html;
    syncActiveHighlight({ scroll: false });
    loadingInd?.classList.toggle("hidden", !loading);

    // Wire row clicks & hover selection
    resultsEl.querySelectorAll(".search-result-row[data-search-nav-idx]").forEach((row) => {
      const idx = Number(row.getAttribute("data-search-nav-idx"));
      row.addEventListener("mouseenter", () => {
        if (idx !== activeIndex) {
          activeIndex = idx;
          syncActiveHighlight({ scroll: false });
        }
      });
      row.addEventListener("click", () => {
        activateNavItem(navItems[idx]);
      });
    });

    // Wire "Show N more in this session ->" buttons
    resultsEl.querySelectorAll("[data-search-scope-session]").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        const sid = btn.getAttribute("data-search-scope-session") || "";
        const stitle = btn.getAttribute("data-search-scope-title") || sid;
        if (!sid) return;
        scopeSessionId = sid;
        scopeSessionTitle = stitle;
        activeIndex = 0;
        updateFilterUi();
        runSearch({ immediate: true });
        inputEl?.focus();
      });
    });

    // Wire "Load older matches" pagination button
    resultsEl.querySelector("#btn-search-load-more")?.addEventListener("click", () => {
      loadOlderPage();
    });
  };

  const runSearch = async ({ immediate = false } = {}) => {
    const trimmed = q.trim();
    cancelPending();

    if (!trimmed) {
      loading = false;
      loadingMore = false;
      error = "";
      data = null;
      activeIndex = 0;
      renderResults();
      return;
    }

    const execute = async () => {
      if (closed) return;
      const myReq = ++reqSeq;
      const ac = typeof AbortController !== "undefined" ? new AbortController() : null;
      abortCtrl = ac;
      loading = true;
      loadingMore = false;
      error = "";
      loadingInd?.classList.remove("hidden");
      if (!data) renderResults();

      try {
        const res = await api.search(
          {
            q: trimmed,
            role,
            session: scopeSessionId,
            limit: SEARCH_LIMIT,
          },
          ac ? { signal: ac.signal } : {}
        );
        if (closed || myReq !== reqSeq) return;
        data = res || { results: [], next: null, partial: false };
        loading = false;
        activeIndex = 0;
        renderResults();
      } catch (err) {
        if (closed || myReq !== reqSeq || err?.name === "AbortError") return;
        loading = false;
        error = err?.message || "Search failed";
        renderResults();
      } finally {
        if (abortCtrl === ac) abortCtrl = null;
      }
    };

    if (immediate) {
      execute();
    } else {
      debounceTimer = setTimeout(() => {
        debounceTimer = null;
        execute();
      }, SEARCH_DEBOUNCE_MS);
    }
  };

  const loadOlderPage = async () => {
    const trimmed = q.trim();
    const cursor = data?.next;
    if (!trimmed || !cursor || loadingMore || closed) return;

    const myReq = ++reqSeq;
    const ac = typeof AbortController !== "undefined" ? new AbortController() : null;
    if (abortCtrl) {
      try {
        abortCtrl.abort();
      } catch (_) {}
    }
    abortCtrl = ac;
    loadingMore = true;
    error = "";
    renderResults();

    try {
      const page = await api.search(
        {
          q: trimmed,
          role,
          session: scopeSessionId,
          before: cursor,
          limit: SEARCH_LIMIT,
        },
        ac ? { signal: ac.signal } : {}
      );
      if (closed || myReq !== reqSeq) return;
      const existing = Array.isArray(data?.results) ? data.results : [];
      const seenKeys = new Set(
        existing.map((r) => (r.item_id ? `id:${r.item_id}` : `${r.session}:${r.seq}:${r.type}`))
      );
      const mergedResults = [...existing];
      for (const r of page?.results || []) {
        if (!r || r.type === "title") continue;
        const k = r.item_id ? `id:${r.item_id}` : `${r.session}:${r.seq}:${r.type}`;
        if (!seenKeys.has(k)) {
          seenKeys.add(k);
          mergedResults.push(r);
        }
      }
      data = {
        ...data,
        results: mergedResults,
        next: page?.next ?? null,
        partial: Boolean(page?.partial),
      };
      loadingMore = false;
      renderResults();
    } catch (err) {
      if (closed || myReq !== reqSeq || err?.name === "AbortError") return;
      loadingMore = false;
      error = err?.message || "Could not load older matches";
      renderResults();
    } finally {
      if (abortCtrl === ac) abortCtrl = null;
    }
  };

  const wireScopeButtons = () => {
    scopeSlot?.querySelectorAll("[data-search-scope]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const nextSid = btn.getAttribute("data-search-scope") || "";
        if (nextSid === scopeSessionId) return;
        scopeSessionId = nextSid;
        scopeSessionTitle = nextSid
          ? (state?.sessions || []).find((s) => s.id === nextSid)?.title || nextSid
          : "";
        activeIndex = 0;
        updateFilterUi();
        runSearch({ immediate: true });
        inputEl?.focus();
      });
    });
  };

  rootEl.querySelectorAll("[data-search-role]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const nextRole = btn.getAttribute("data-search-role") || "";
      if (nextRole === role) return;
      role = nextRole;
      activeIndex = 0;
      updateFilterUi();
      runSearch({ immediate: true });
      inputEl?.focus();
    });
  });

  wireScopeButtons();

  clearBtn?.addEventListener("click", () => {
    q = "";
    if (inputEl) inputEl.value = "";
    updateFilterUi();
    runSearch({ immediate: true });
    inputEl?.focus();
  });

  inputEl?.addEventListener("input", () => {
    q = inputEl.value;
    clearBtn?.classList.toggle("hidden", !q);
    runSearch({ immediate: false });
  });

  rootEl.addEventListener("keydown", (e) => {
    if (e.isComposing || e.keyCode === 229) return;
    if (e.key === "ArrowDown") {
      if (!navItems.length) return;
      e.preventDefault();
      activeIndex = (activeIndex + 1) % navItems.length;
      syncActiveHighlight({ scroll: true });
      return;
    }
    if (e.key === "ArrowUp") {
      if (!navItems.length) return;
      e.preventDefault();
      activeIndex = (activeIndex - 1 + navItems.length) % navItems.length;
      syncActiveHighlight({ scroll: true });
      return;
    }
    if (e.key === "Enter") {
      // Allow buttons like "Load older matches" or filter pills to activate normally when focused
      if (
        document.activeElement &&
        document.activeElement !== inputEl &&
        document.activeElement.tagName === "BUTTON"
      ) {
        return;
      }
      e.preventDefault();
      if (debounceTimer) {
        runSearch({ immediate: true });
        return;
      }
      if (activeIndex >= 0 && navItems[activeIndex]) {
        activateNavItem(navItems[activeIndex]);
      }
    }
  });

  // Initial paint + autofocus
  renderResults();
  if (q.trim()) {
    runSearch({ immediate: true });
  }
  inputEl?.focus();
  if (q && typeof inputEl?.select === "function") {
    inputEl.select();
  }

  return { cleanup, runSearch };
}

/**
 * Toggle or focus the search palette on Cmd/Ctrl+K.
 */
export function toggleSearchModal(ctx) {
  if (isSearchModalOpen()) {
    const inp = typeof document !== "undefined" ? document.getElementById("search-palette-input") : null;
    if (inp && document.activeElement !== inp) {
      inp.focus();
      inp.select?.();
      return;
    }
    ctx?.closeModal?.();
    return;
  }
  openSearchModal(ctx);
}
