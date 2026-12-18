import { escapeHtml, renderMarkdown } from "./markdown.js";
import { formatTokenCount, formatExactTokens } from "./usage.js";
import { renderBoardNoticeTextHtml } from "./board.js";

export const CONTEXT_SECTION_ORDER = [
  "base",
  "house",
  "project",
  "tools",
  "recalls",
  "messages",
  "tool_results",
  "images",
  "notes",
  "other",
];

export const CONTEXT_SECTION_LABELS = {
  base: "Base",
  house: "House rules",
  project: "Project files",
  tools: "Tools",
  recalls: "Memories",
  messages: "Messages",
  tool_results: "Tool outputs",
  images: "Images",
  notes: "Notes",
  other: "Other",
};

const RECALL_TEXT_MAX = 8000;
const recallMaxChars = (rec) => Math.max(RECALL_TEXT_MAX, String(rec?.text || "").length);

const PACK_SHORT_TOOLS = {
  wiki: new Set(["read", "search", "create", "patch", "move", "talk"]),
  board: new Set(["read", "show", "search", "post", "reply"]),
};

export function unwrapPackArgs(toolName, rawArgs) {
  const name = String(toolName || "tool");
  const obj = rawArgs && typeof rawArgs === "object" && !Array.isArray(rawArgs) ? rawArgs : {};
  if (name !== "pack_call") {
    return { tool: name, args: obj, pack: "", viaPack: false };
  }
  const pack = typeof obj.pack === "string" ? obj.pack.trim() : "";
  let innerTool = typeof obj.tool === "string" ? obj.tool.trim() : "";
  if (pack && innerTool && PACK_SHORT_TOOLS[pack]?.has(innerTool)) {
    innerTool = `${pack}_${innerTool}`;
  }
  if (!innerTool) {
    return { tool: "pack_call", args: obj, pack, viaPack: false };
  }
  let inner = obj.args;
  if (typeof inner === "string") {
    try {
      const parsed = JSON.parse(inner);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) inner = parsed;
    } catch {
      // Leave unparsed string ignored below if invalid JSON
    }
  }
  const extra = {};
  for (const [k, v] of Object.entries(obj)) {
    if (k !== "pack" && k !== "tool" && k !== "args" && v !== null && v !== undefined) {
      extra[k] = v;
    }
  }
  const innerObj = inner && typeof inner === "object" && !Array.isArray(inner) ? inner : {};
  return {
    tool: innerTool,
    args: { ...extra, ...innerObj },
    pack,
    viaPack: true,
  };
}

export function unwrapToolCall(it) {
  const rawTool = String(it?.tool || "tool");
  const orig = unwrapPackArgs(rawTool, it?.args);
  const hasHookArgs = Boolean(it?.hook_args && typeof it.hook_args === "object" && !Array.isArray(it.hook_args));
  const eff = hasHookArgs ? unwrapPackArgs(rawTool, it.hook_args) : orig;
  return {
    tool: eff.tool,
    args: eff.args,
    origTool: orig.tool,
    origArgs: orig.args,
    pack: eff.pack || orig.pack,
    viaPack: eff.viaPack || orig.viaPack,
    origViaPack: orig.viaPack,
    hasHookArgs,
  };
}

function formatClock(iso) {
  if (!iso) return "";
  try {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    return d.toISOString().replace("T", " ").slice(11, 16) + "Z";
  } catch (_) {
    return "";
  }
}

function formatStamp(iso) {
  const clock = formatClock(iso);
  const day = String(iso || "").slice(0, 10);
  return clock && /^\d{4}-\d{2}-\d{2}$/.test(day) ? `${day} ${clock}` : clock;
}

function formatBytes(n) {
  const b = Math.max(0, Number(n || 0));
  if (b < 1024) return `${b} B`;
  if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KB`;
  return `${(b / (1024 * 1024)).toFixed(1)} MB`;
}

function baseName(path) {
  const s = String(path || "").replace(/\/+$/, "");
  if (!s) return "";
  return s.split("/").pop() || s;
}

function cssEsc(s) {
  const str = String(s ?? "");
  return typeof CSS !== "undefined" && typeof CSS.escape === "function"
    ? CSS.escape(str)
    : str.replace(/["\\]/g, "\\$&");
}

function isSessionDiscardedLocal(session) {
  if (session?.sandbox_switch) return false;
  return Boolean(session?.workspace_status?.state === "discarded");
}

function isSessionSandboxOffLockedLocal(session, state) {
  const sbEnabled = !state || !state.features || typeof state.features !== "object"
    ? true
    : state.features.sandboxes === true;
  return Boolean(session?.placement?.kind === "sandbox" && !sbEnabled && !isSessionDiscardedLocal(session));
}

export function isHumanViewer(state) {
  return state?.me?.kind === "human";
}

export function canWriteSessionContext(active, state) {
  if (!active || !isHumanViewer(state)) return false;
  if (active.state === "ended") return false;
  if (active.sandbox_switch) return false;
  if (isSessionDiscardedLocal(active)) return false;
  if (isSessionSandboxOffLockedLocal(active, state)) return false;
  return true;
}

export function summarizeLostCategories(lostObj, { maxNames = 5, includeReplaced = true } = {}) {
  if (!lostObj || typeof lostObj !== "object") return [];
  const defs = [
    ["ignored", "ignored"],
    ["submodules", "edited submodule"],
    ["stashes", "stash"],
    ["commits", "unmerged branch commit"],
  ];
  if (includeReplaced) {
    defs.push(["replaced", "older version of amended/rebased commit"]);
  }
  const parts = [];
  for (const [key, label] of defs) {
    const entry = lostObj[key];
    const count = Number(entry?.count || 0);
    if (count > 0) {
      const names = Array.isArray(entry?.names) ? entry.names.map((n) => String(n)).filter(Boolean) : [];
      const plural =
        label === "stash"
          ? count === 1
            ? "stash"
            : "stashes"
          : label === "ignored"
          ? count === 1
            ? "ignored item"
            : "ignored items"
          : key === "replaced"
          ? count === 1
            ? "older version of amended/rebased commit"
            : "older versions of amended/rebased commits"
          : count === 1
          ? label
          : `${label}s`;
      const sample = names.slice(0, maxNames).join(", ");
      const more = names.length > maxNames || count > maxNames ? ` (+${Math.max(count, names.length) - maxNames} more)` : "";
      parts.push(`${count} ${plural}${sample ? `: ${sample}${more}` : ""}`);
    }
    const unknown = Array.isArray(entry?.unknown) ? entry.unknown.map((n) => String(n)).filter(Boolean) : [];
    if (unknown.length > 0) {
      const uSample = unknown.slice(0, maxNames).join(", ");
      const uMore = unknown.length > maxNames ? ` (+${unknown.length - maxNames} more)` : "";
      parts.push(`${unknown.length} unchecked submodule${unknown.length === 1 ? "" : "s"}: ${uSample}${uMore}`);
    }
  }
  return parts;
}

export function renderSandboxNoticeHtml(it, { openDetails = null, seqAttr = "", timeLabel = "", inReader = false } = {}) {
  const isOn = Boolean(it?.on);
  const badgeHtml = isOn
    ? `<span class="chip sandbox-notice-badge is-on">⑂ Sandbox copy</span>`
    : `<span class="chip sandbox-notice-badge is-off">● Real folder</span>`;
  const textHtml = `<span class="sandbox-notice-text">${escapeHtml(it?.text || (isOn ? "Switched into an isolated sandbox copy." : "Switched back to the real folder."))}</span>`;

  let extraHtml = "";
  if (isOn && Number(it?.uncommitted?.count || 0) > 0) {
    const count = Number(it.uncommitted.count);
    const files = Array.isArray(it.uncommitted.files) ? it.uncommitted.files.map(String).filter(Boolean) : [];
    const preview = files.slice(0, 6).join(", ");
    const more = files.length > 6 || count > 6 ? ` (+${Math.max(count, files.length) - 6} more)` : "";
    extraHtml += `
      <div class="sandbox-notice-meta warn">
        ⚠ ${count} uncommitted change${count === 1 ? "" : "s"} in the real folder not in copy${preview ? `: <code>${escapeHtml(preview)}</code>${escapeHtml(more)}` : ""}
      </div>
    `;
  }
  if (isOn && Array.isArray(it?.processes) && it.processes.length > 0) {
    const procs = it.processes
      .map((p) => {
        const pid = p?.pid !== undefined && p?.pid !== null ? `PID ${p.pid}` : "";
        const cmd = p?.cmd ? String(p.cmd) : "";
        return [pid, cmd].filter(Boolean).join(" ");
      })
      .filter(Boolean);
    const preview = procs.slice(0, 5).join(", ");
    const more = procs.length > 5 ? ` (+${procs.length - 5} more)` : "";
    extraHtml += `
      <div class="sandbox-notice-meta warn">
        ⚠ ${it.processes.length} earlier process${it.processes.length === 1 ? "" : "es"} still running outside copy${preview ? `: <code>${escapeHtml(preview)}</code>${escapeHtml(more)}` : ""}
      </div>
    `;
  }

  if (!isOn && it?.receipt && typeof it.receipt === "object") {
    const r = it.receipt;
    const hints = [];
    if (r.kept_ref) {
      const rev = r.kept_rev ? ` (<code>${escapeHtml(String(r.kept_rev).slice(0, 8))}</code>)` : "";
      hints.push(`Kept at <code class="ws-kept-ref">${escapeHtml(r.kept_ref)}</code>${rev}`);
    }
    if (r.trash) {
      hints.push(`Trash: <code class="ws-trash-path">${escapeHtml(r.trash)}</code>`);
    }
    if (r.kept_error) {
      hints.push(`Snapshot note: ${escapeHtml(r.kept_error)}`);
    }
    const lostParts = r.kept_ref ? summarizeLostCategories(r.lost, { maxNames: 4 }) : [];
    if (lostParts.length) {
      hints.push(`Not kept: ${escapeHtml(lostParts.join("; "))}`);
    }
    if (r.cleanup_error) {
      hints.push(`<span class="chip warn">⚠ cleanup</span> ${escapeHtml(r.cleanup_error)}`);
    }
    if (hints.length) {
      extraHtml += `<div class="sandbox-notice-receipt">${hints.join(" · ")}</div>`;
    }
  }

  const detailKey = `sbx-model:${it?.id || ""}`;
  const isOpen = Boolean(openDetails?.has?.(detailKey));
  const modelDetailsHtml = it?.model_text
    ? `
      <details class="sandbox-notice-model-details" data-detail-key="${escapeHtml(detailKey)}" ${isOpen ? "open" : ""}>
        <summary>What the model was told</summary>
        <div class="sandbox-notice-model-text">${escapeHtml(it.model_text)}</div>
      </details>
    `
    : "";

  if (inReader) {
    return `
      <div class="rr-item rr-item-notice sandbox-notice ${isOn ? "is-on" : "is-off"}">
        <div class="rr-item-head">
          <span class="sandbox-notice-head">${badgeHtml}${seqAttr ? ` ${seqAttr}` : ""}</span>
          <span>${escapeHtml(timeLabel)}</span>
        </div>
        <div class="sandbox-notice-body">${textHtml}</div>
        ${extraHtml}
        ${modelDetailsHtml}
      </div>
    `;
  }

  return `
    <div class="notice-row sandbox-notice ${isOn ? "is-on" : "is-off"}" data-item-id="${escapeHtml(it?.id || "")}"${seqAttr}>
      <div class="sandbox-notice-head">
        <span class="sandbox-notice-head-left">
          ${badgeHtml}
          ${textHtml}
        </span>
        ${timeLabel ? `<span class="hook-feedback-time">${escapeHtml(timeLabel)}</span>` : ""}
      </div>
      ${extraHtml}
      ${modelDetailsHtml}
    </div>
  `;
}

/** Turn id of the turn running now, or null. Its assistant replies may still grow, so they can't be pinned yet. */
export function getActiveRunningTurnId(active, items) {
  if (!active || (active.state !== "running" && active.state !== "awaiting_approval") || !Array.isArray(items)) return null;
  for (let i = items.length - 1; i >= 0; i--) {
    const x = items[i];
    if (x && !x.queued && !x.cancelled && x.turn) return x.turn;
  }
  return null;
}

/** A user/assistant message the model actually sees, with text: what POST /pins accepts (context.py: pin()). */
export function isPinnableMessage(it) {
  return Boolean(
    it &&
      it.type === "message" &&
      (it.role === "user" || it.role === "assistant") &&
      !it.queued &&
      !it.cancelled &&
      !it.hook_blocked &&
      !it.hook_feedback &&
      String(it.text || "").trim()
  );
}

export function isGrowingReply(it, activeTurnId) {
  return Boolean(activeTurnId && it?.role === "assistant" && it.turn === activeTurnId);
}

/**
 * Compute linear window-gauge percentage (`0..budget` when `budget` is present, else `0..limit`, never axis-broken)
 * and `100%`-normalized composition breakdown of `used_tokens` for `GET /api/sessions/:id/context`.
 */
export function computeContextBarLayout(ctxData) {
  const used = Math.max(0, Number(ctxData?.used_tokens) || 0);
  const rawBudget = ctxData?.budget;
  const budget = rawBudget !== null && rawBudget !== undefined && Number(rawBudget) > 0 ? Number(rawBudget) : null;
  const rawLimit = ctxData?.limit;
  const limit = rawLimit !== null && rawLimit !== undefined && Number(rawLimit) > 0 ? Number(rawLimit) : null;
  const cap = budget !== null ? budget : limit;
  const rawFold = ctxData?.fold_at_tokens;
  const foldAt = rawFold !== null && rawFold !== undefined && Number(rawFold) >= 0 ? Number(rawFold) : null;
  const rawFoldTo = ctxData?.fold_to_tokens;
  const foldTo = rawFoldTo !== null && rawFoldTo !== undefined && Number(rawFoldTo) > 0 ? Number(rawFoldTo) : null;

  const foldDue = foldAt !== null && foldAt <= used;

  let barSpan;
  let usedPct = null;
  let limitPct = null;
  let foldPct = null;
  let foldToPct = null;
  if (cap !== null) {
    barSpan = Math.max(cap, used, 1);
    usedPct = Math.max(0, Math.min(100, (used / barSpan) * 100));
    limitPct = limit !== null ? Math.max(0, Math.min(100, (limit / barSpan) * 100)) : null;
    // Never draw a bogus tick at 0% when legacy fold_at_tokens is 0; keep real >0 threshold tick anchored at 80%.
    foldPct = foldAt !== null && foldAt > 0 ? Math.max(0, Math.min(100, (foldAt / barSpan) * 100)) : null;
    foldToPct =
      foldTo !== null && foldAt !== null && foldTo > 0 && foldTo < foldAt
        ? Math.max(0, Math.min(100, (foldTo / barSpan) * 100))
        : null;
  } else {
    barSpan = Math.max(used, foldAt || 0, 1);
  }

  const rawSections = Array.isArray(ctxData?.sections) ? ctxData.sections : [];
  const byKey = new Map(rawSections.map((s) => [s.key, Math.max(0, Number(s.tokens) || 0)]));
  const orderedKeys = [...CONTEXT_SECTION_ORDER];
  for (const s of rawSections) {
    if (s?.key && !orderedKeys.includes(s.key)) orderedKeys.push(s.key);
  }

  let sectionSum = 0;
  for (const key of orderedKeys) {
    sectionSum += byKey.get(key) || 0;
  }
  const compDenom = Math.max(sectionSum, used, 1);

  const segments = [];
  for (const key of orderedKeys) {
    const tokens = byKey.get(key) || 0;
    if (tokens <= 0) continue;
    const compPct = Math.max(0, Math.min(100, (tokens / compDenom) * 100));
    const widthPct = cap !== null ? Math.max(0, Math.min(100, (tokens / barSpan) * 100)) : compPct;
    const sharePct = compDenom > 0 ? Math.round((tokens / compDenom) * 100) : 0;
    segments.push({
      key,
      label: CONTEXT_SECTION_LABELS[key] || key,
      tokens,
      widthPct,
      compPct,
      sharePct,
    });
  }

  return {
    used,
    budget,
    limit,
    cap,
    foldAt,
    foldTo,
    barSpan,
    scaleBroken: false,
    usedPct,
    foldPct,
    foldToPct,
    limitPct,
    foldDue,
    segments,
  };
}

export function findCoveringRecall(item, contextData, items = null) {
  if (!item || typeof item.seq !== "number") return null;
  const seq = item.seq;
  if (contextData && Array.isArray(contextData.recalls)) {
    return (
      contextData.recalls.find(
        (r) => r && r.active && Number(r.from_seq) <= seq && seq <= Number(r.to_seq)
      ) || null
    );
  }
  if (Array.isArray(items) && items.length) {
    const recalls = items.filter((it) => it && it.type === "recall" && !it.cancelled);
    const active = recalls.filter(
      (r) =>
        !recalls.some(
          (o) =>
            o !== r &&
            Number(o.level || 1) > Number(r.level || 1) &&
            Number(o.from_seq || 0) <= Number(r.from_seq || 0) &&
            Number(r.to_seq || 0) <= Number(o.to_seq || 0)
        )
    );
    return active.find((r) => Number(r.from_seq) <= seq && seq <= Number(r.to_seq)) || null;
  }
  return null;
}

export function isItemPinned(item, contextData) {
  if (!item) return false;
  // `pinned` on the item arrives with `item.updated`, before the next GET /context: once present it wins, or an
  // unpinned message would still look pinned from the older `pins` list.
  if (item.pinned !== undefined) return Boolean(item.pinned);
  if (contextData && Array.isArray(contextData.pins)) {
    return contextData.pins.some((p) => p && p.item_id === item.id);
  }
  return false;
}

function getMergedSubRecalls(parentRecall, allRecalls) {
  const lvl = Number(parentRecall?.level || 1);
  const fromSeq = Number(parentRecall?.from_seq || 0);
  const toSeq = Number(parentRecall?.to_seq || 0);
  return (allRecalls || [])
    .filter(
      (sub) =>
        sub &&
        sub.id !== parentRecall.id &&
        !sub.active &&
        Number(sub.level || 1) < lvl &&
        Number(sub.from_seq || 0) >= fromSeq &&
        Number(sub.to_seq || 0) <= toSeq
    )
    .sort((a, b) => Number(a.from_seq || 0) - Number(b.from_seq || 0) || Number(a.level || 1) - Number(b.level || 1));
}

function findCoveringActiveRecall(subRecall, allRecalls) {
  const lvl = Number(subRecall?.level || 1);
  const fromSeq = Number(subRecall?.from_seq || 0);
  const toSeq = Number(subRecall?.to_seq || 0);
  return (
    (allRecalls || []).find(
      (r) =>
        r &&
        r.active &&
        r.id !== subRecall.id &&
        Number(r.level || 1) > lvl &&
        Number(r.from_seq || 0) <= fromSeq &&
        toSeq <= Number(r.to_seq || 0)
    ) || null
  );
}

function formatTurnSpan(fromTurn, toTurn, fromSeq, toSeq, capitalize = true) {
  if (fromTurn != null && toTurn != null) {
    const prefix = capitalize ? (fromTurn === toTurn ? "Turn" : "Turns") : (fromTurn === toTurn ? "turn" : "turns");
    return fromTurn === toTurn ? `${prefix} ${fromTurn}` : `${prefix} ${fromTurn}–${toTurn}`;
  }
  return `${capitalize ? "Seq" : "seq"} ${fromSeq ?? "?"}–${toSeq ?? "?"}`;
}

export function showContextToast(message, tone = "warn") {
  if (typeof document === "undefined" || !message) return;
  let host = document.getElementById("ligand-toast-host");
  if (!host) {
    host = document.createElement("div");
    host.id = "ligand-toast-host";
    host.className = "ligand-toast-host";
    host.setAttribute("aria-live", "polite");
    document.body.appendChild(host);
  }
  const toast = document.createElement("div");
  toast.className = `ligand-toast ${tone === "good" ? "good" : tone === "muted" ? "muted" : "warn"}`;
  toast.textContent = String(message);
  host.appendChild(toast);
  setTimeout(() => {
    toast.classList.add("fade-out");
    setTimeout(() => toast.remove(), 220);
  }, 4600);
}

// ============================================================================
// Coalesced Context Fetcher & In-Place Patcher
// ============================================================================
// session id -> { promise, next, startedAt, stale }
const inflightBySession = new Map();
// The open memory reader, told about new context data so its Edit button and text don't go stale.
let openReader = null;

const NOTICE_TTL_MS = 20000;

function setContextNotice(state, sessionId, notice) {
  state.contextNoticeBySession.set(sessionId, { ...notice, at: Date.now() });
}

/** Drop notices that no longer describe the session: a finished fold, or an old one-off message. */
function settleContextNotice(state, session, data, startedAt) {
  const sid = session?.id;
  const notice = sid ? state.contextNoticeBySession.get(sid) : null;
  if (!notice?.at) return;
  if (notice.folding) {
    if (data.folding || startedAt < notice.at) return;
    if (data.last_fold_error || session.state === "running") state.contextNoticeBySession.delete(sid);
    else setContextNotice(state, sid, { tone: "muted", text: "Folding finished." });
  } else if (Date.now() - notice.at > NOTICE_TTL_MS) {
    state.contextNoticeBySession.delete(sid);
  }
}

export function invalidateSessionContext(state, sessionId) {
  if (!state || !sessionId) return;
  state.contextBySession?.delete?.(sessionId);
  const entry = inflightBySession.get(sessionId);
  if (entry) entry.stale = true; // a response already on its way predates the change
}

function ensureContextMaps(state) {
  if (!state) return;
  if (!state.contextBySession) state.contextBySession = new Map();
  if (!state.contextLoadingBySession) state.contextLoadingBySession = new Set();
  if (!state.contextNoticeBySession) state.contextNoticeBySession = new Map();
}

function currentSession(state, sessionId) {
  return (state?.sessions || []).find((s) => s.id === sessionId) || null;
}

function patchInspectorContextSlot(container, ctx, forSession, { onPatchStream } = {}) {
  if (!container || !forSession) return;
  // A slow request may finish after the user moved to another session: never draw one session into another's slot.
  if (ctx.state?.activeSessionId !== forSession.id) return;
  const active = currentSession(ctx.state, forSession.id) || forSession;
  const slot = container.querySelector("#inspector-context-slot");
  if (!slot) return;
  const items = ctx.state?.itemsBySession?.get?.(active.id) || [];
  slot.innerHTML = renderInspectorContextHtml(active, items, ctx.state);
  wireInspectorContext(slot, container, ctx, active, { onPatchStream });
}

/**
 * Refresh folded/pinned badges in `#turn-stream` in-place when context updates arrive,
 * without touching open modals, open `<details>`, notes textarea, or composer input.
 */
export function syncStreamContextBadges(container, ctx, active) {
  if (!container || !active) return;
  const streamInner = container.querySelector("#turn-stream .stream-inner");
  if (!streamInner) return;
  const { state } = ctx;
  const ctxData = state.contextBySession?.get?.(active.id) || null;
  if (!ctxData) return;
  const items = state.itemsBySession?.get?.(active.id) || [];
  const writable = canWriteSessionContext(active, state);
  const activeTurnId = getActiveRunningTurnId(active, items);
  const cards = new Map();
  streamInner.querySelectorAll(".msg-card[data-item-id]").forEach((el) => cards.set(el.getAttribute("data-item-id"), el));

  for (const it of items) {
    if (!isPinnableMessage(it)) continue;
    const card = cards.get(it.id);
    if (!card) continue;
    const headRight = card.querySelector(".msg-head-right");
    const actorBadge = card.querySelector(".actor-badge");

    const covRecall = findCoveringRecall(it, ctxData, items);
    const existingFoldChip = card.querySelector(".msg-folded-chip");
    if (covRecall) {
      const label = `Folded → L${Number(covRecall.level || 1)}`;
      const title = `Covered by memory L${Number(covRecall.level || 1)} — click to compare side-by-side`;
      if (existingFoldChip) {
        existingFoldChip.title = title;
        existingFoldChip.setAttribute("data-open-recall", covRecall.id);
        existingFoldChip.textContent = label;
      } else if (actorBadge) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "chip subtle-chip msg-folded-chip";
        btn.setAttribute("data-open-recall", covRecall.id);
        btn.title = title;
        btn.textContent = label;
        actorBadge.appendChild(btn);
        wireSingleRecallOpener(btn, container, ctx, active);
      }
    } else if (existingFoldChip) {
      existingFoldChip.remove();
    }

    const pinned = isItemPinned(it, ctxData);
    const existingPinBtn = card.querySelector("[data-toggle-pin]");
    const existingPinChip = card.querySelector(".msg-pinned-chip");

    if (writable && !isGrowingReply(it, activeTurnId)) {
      if (existingPinChip) existingPinChip.remove();
      if (existingPinBtn) {
        existingPinBtn.setAttribute("data-pinned", pinned ? "1" : "0");
        existingPinBtn.classList.toggle("is-pinned", pinned);
        existingPinBtn.textContent = pinned ? "Pinned" : "Pin";
        existingPinBtn.title = pinned
          ? "Pinned verbatim in model context — click to unpin"
          : "Pin message verbatim in model context";
      } else if (headRight) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = `ghost-btn compact-btn msg-pin-btn ${pinned ? "is-pinned" : ""}`;
        btn.setAttribute("data-toggle-pin", it.id);
        btn.setAttribute("data-pinned", pinned ? "1" : "0");
        btn.title = pinned
          ? "Pinned verbatim in model context — click to unpin"
          : "Pin message verbatim in model context";
        btn.textContent = pinned ? "Pinned" : "Pin";
        headRight.insertBefore(btn, headRight.firstChild);
        wireSinglePinButton(btn, container, ctx, active);
      }
    } else {
      if (existingPinBtn) existingPinBtn.remove();
      if (pinned && !existingPinChip && headRight) {
        const span = document.createElement("span");
        span.className = "chip accent msg-pinned-chip";
        span.title = "Pinned verbatim in model context";
        span.textContent = "Pinned";
        headRight.insertBefore(span, headRight.firstChild);
      } else if (!pinned && existingPinChip) {
        existingPinChip.remove();
      }
    }
  }

  // Sync pending status chip on stream `.recall-box` cards as fold passes progress/finish
  const recallById = new Map((ctxData.recalls || []).map((r) => [r.id, r]));
  streamInner.querySelectorAll(".recall-box[data-item-id]").forEach((box) => {
    const rid = box.getAttribute("data-item-id");
    const rec = recallById.get(rid);
    const titleEl = box.querySelector(".recall-summary-title");
    const existingPending = box.querySelector(".recall-pending-chip");
    if (rec?.pending) {
      if (!existingPending && titleEl) {
        const chip = document.createElement("span");
        chip.className = "chip accent recall-pending-chip";
        chip.title = "Ready, takes effect when this pass finishes";
        chip.textContent = "ready, takes effect when this pass finishes";
        titleEl.appendChild(document.createTextNode(" "));
        titleEl.appendChild(chip);
      }
    } else if (existingPending) {
      existingPending.remove();
    }
  });
}

/**
 * Load GET /context, at most one request per session at a time. With `force`, the returned promise resolves with data
 * requested *after* this call: while a request is in flight, all forced calls share one follow-up request.
 */
export function ensureSessionContext(container, ctx, sessionId, { force = false, onPatchStream = null } = {}) {
  if (!ctx?.api || !ctx?.state || !sessionId) return Promise.resolve(null);
  const { state, api } = ctx;
  ensureContextMaps(state);

  const running = inflightBySession.get(sessionId);
  if (running) {
    if (!force && !running.stale) return running.promise;
    if (!running.next) {
      running.next = running.promise.then(() =>
        ensureSessionContext(container, ctx, sessionId, { force: true, onPatchStream })
      );
    }
    return running.next;
  }
  if (!force && state.contextBySession.has(sessionId)) {
    return Promise.resolve(state.contextBySession.get(sessionId));
  }

  const entry = { promise: null, next: null, startedAt: Date.now(), stale: false };
  state.contextLoadingBySession.add(sessionId);
  const run = async () => {
    let data = null;
    try {
      data = await api.getSessionContext(sessionId);
      if (entry.stale) data = null;
      else if (data) {
        state.contextBySession.set(sessionId, data);
        settleContextNotice(state, currentSession(state, sessionId), data, entry.startedAt);
      }
    } catch (_) {
      data = null; // keep what we had; the slot offers Retry if that is nothing
    }
    state.contextLoadingBySession.delete(sessionId);
    inflightBySession.delete(sessionId);
    const active = state.activeSessionId === sessionId ? currentSession(state, sessionId) : null;
    if (container && active) {
      patchInspectorContextSlot(container, ctx, active, { onPatchStream });
      syncStreamContextBadges(container, ctx, active);
      syncHeaderContextRing(container, ctx, active);
      onPatchStream?.(sessionId);
    }
    if (openReader?.sessionId === sessionId) openReader.onContext();
    return data;
  };

  inflightBySession.set(sessionId, entry);
  entry.promise = run();
  if (!state.contextBySession.has(sessionId)) {
    patchInspectorContextSlot(container, ctx, { id: sessionId }, { onPatchStream }); // "Measuring…" instead of "Retry"
  }
  return entry.promise;
}

// ============================================================================
// Header Context Mini-Ring Button (Option A 1-Line Header)
// ============================================================================
export function renderHeaderContextRingHtml(active, state) {
  if (!active) return "";
  const ctxData = state?.contextBySession?.get?.(active.id) || null;
  const rawUsed = ctxData?.used_tokens ?? active?.usage?.context_tokens;
  const hasUsed = rawUsed !== null && rawUsed !== undefined && Number.isFinite(Number(rawUsed));
  const usedTokens = hasUsed ? Math.max(0, Number(rawUsed)) : 0;
  const budget = ctxData?.budget != null && Number(ctxData.budget) > 0 ? Number(ctxData.budget) : null;
  const limit = ctxData?.limit != null && Number(ctxData.limit) > 0 ? Number(ctxData.limit) : null;
  const rawDenom = budget || limit || ctxData?.fold_at_tokens || 400000;
  const denom = Number(rawDenom) > 0 ? Number(rawDenom) : 400000;
  const pct = Math.max(0, Math.min(1, usedTokens / denom));
  const estimated = Boolean(ctxData?.estimated);
  const label = hasUsed ? `${estimated ? "~" : ""}${formatTokenCount(usedTokens)}` : "—";
  const r = 6;
  const circ = 2 * Math.PI * r;
  const dashOffset = circ * (1 - pct);
  const foldAt = ctxData?.fold_at_tokens != null ? Number(ctxData.fold_at_tokens) : null;
  const foldTo = ctxData?.fold_to_tokens != null ? Number(ctxData.fold_to_tokens) : null;
  const toneCls =
    (foldAt !== null && foldAt > 0 && usedTokens >= foldAt) || pct >= 0.8
      ? "ctx-ring-bad"
      : (foldTo !== null && foldTo > 0 && usedTokens >= foldTo) || pct >= 0.65
      ? "ctx-ring-warn"
      : "ctx-ring-accent";
  const pctLabel = Math.round(pct * 100);
  const maxSuffix = budget && limit && limit > budget ? ` · ${formatExactTokens(limit)} model max` : "";
  const denomKind = budget ? "budget" : "tokens";
  const tooltip = hasUsed
    ? `Context: ${estimated ? "~" : ""}${formatExactTokens(usedTokens)} / ${formatExactTokens(denom)} ${denomKind} (${pctLabel}%${maxSuffix}) — click to inspect`
    : "Context window — click to inspect";

  return `
    <button type="button" class="header-context-btn ${toneCls}" id="btn-header-context" title="${escapeHtml(tooltip)}" aria-label="${hasUsed ? `Context ${escapeHtml(label)} tokens` : "Context window"}">
      <svg class="ctx-mini-ring" width="16" height="16" viewBox="0 0 16 16" aria-hidden="true">
        <circle class="ctx-mini-ring-track" cx="8" cy="8" r="${r}" fill="none" stroke-width="2" />
        <circle class="ctx-mini-ring-fill" cx="8" cy="8" r="${r}" fill="none" stroke-width="2" stroke-linecap="round"
          stroke-dasharray="${circ.toFixed(2)}" stroke-dashoffset="${dashOffset.toFixed(2)}" transform="rotate(-90 8 8)" />
      </svg>
      <span class="header-context-label">${escapeHtml(label)}</span>
    </button>
  `;
}

export function wireHeaderContextRing(container, ctx, active) {
  const btn = container?.querySelector?.("#btn-header-context");
  if (!btn || btn._ligandWired) return;
  btn._ligandWired = true;
  btn.addEventListener("click", () => {
    const state = ctx?.state;
    if (state && !state.inspectorOpen) {
      state.inspectorOpen = true;
      ctx?.setInspectorOpen?.(true);
      container.querySelector(".harness-layout")?.classList.remove("inspector-collapsed");
      container.querySelector("#harness-inspector")?.classList.remove("hidden");
      const toggleBtn = container.querySelector("#btn-toggle-inspector");
      toggleBtn?.classList.add("active-toggle");
      toggleBtn?.setAttribute("aria-pressed", "true");
    }
    const sec = container.querySelector("#inspector-context-slot");
    if (sec && typeof sec.scrollIntoView === "function") {
      sec.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
    if (active?.id && state && !state.contextBySession?.has?.(active.id)) {
      ensureSessionContext(container, ctx, active.id);
    }
  });
}

export function syncHeaderContextRing(container, ctx, active) {
  const slot = container?.querySelector?.("#header-context-slot");
  if (!slot || !active) return;
  slot.innerHTML = renderHeaderContextRingHtml(active, ctx?.state);
  wireHeaderContextRing(container, ctx, active);
}

// ============================================================================
// Right-Sidebar Context Inspector Renderer
// ============================================================================
export function renderInspectorContextHtml(active, items, state) {
  if (!active) return "";
  const ctxData = state?.contextBySession?.get?.(active.id) || null;
  const isLoading = Boolean(state?.contextLoadingBySession?.has?.(active.id));
  const notice = state?.contextNoticeBySession?.get?.(active.id) || null;
  const isHuman = isHumanViewer(state);
  const writable = canWriteSessionContext(active, state);

  if (!ctxData) {
    return `
      <div class="inspector-heading">
        <span>Context</span>
        ${isLoading ? `<span class="chip muted-chip">loading…</span>` : ""}
      </div>
      <div class="inspector-empty">
        ${
          isLoading
            ? "Measuring model context window…"
            : `Context breakdown not loaded yet. <button type="button" class="ghost-btn compact-btn job-mini-btn" id="btn-context-retry">Retry</button>`
        }
      </div>
    `;
  }

  const layout = computeContextBarLayout(ctxData);
  const estPrefix = ctxData.estimated ? "~" : "";
  const usedDisplay = `${estPrefix}${formatTokenCount(layout.used)}${layout.cap ? ` / ${formatTokenCount(layout.cap)}` : ""}`;
  const usedTitle = ctxData.estimated
    ? `Estimated from session tokens-per-char ratio (${formatExactTokens(layout.used)} tokens)`
    : `Exact prompt token count reported by provider (${formatExactTokens(layout.used)} tokens)`;

  const cachePctNum = ctxData.cache ? Math.round(Number(ctxData.cache.hit_rate || 0) * 100) : null;
  const cacheChipHtml = ctxData.cache
    ? `<span class="ctx-cache-meta" title="${Number(ctxData.cache.cached_tokens || 0).toLocaleString("en-US")} / ${Number(ctxData.cache.prompt_tokens || 0).toLocaleString("en-US")} prompt tokens cached"><span class="ctx-cache-dot" aria-hidden="true"></span>cache ${cachePctNum}%</span>`
    : "";

  const foldDisabled = Boolean(ctxData.folding || active.state === "running" || !writable);
  const foldTitle = ctxData.folding
    ? "Folding is already in progress"
    : active.state === "running"
    ? "Wait for the current turn to finish before folding"
    : !writable
    ? "Session is read-only"
    : "Set aside older tool outputs and fold turns older than the last 3 user turns";
  const foldBtnHtml = isHuman
    ? `<button type="button" class="secondary-btn compact-btn job-mini-btn" id="btn-context-fold-now" ${foldDisabled ? "disabled" : ""} title="${escapeHtml(foldTitle)}">${ctxData.folding ? "Folding…" : "Fold now"}</button>`
    : "";

  // Inline notice (muted for nothing_to_fold / started; warn for busy/rate_limited)
  const noticeHtml = notice?.text
    ? notice.tone === "warn"
      ? `<div class="notice-row warn ctx-inline-notice" id="ctx-inline-notice">${escapeHtml(notice.text)}</div>`
      : `<div class="ctx-inline-notice ${notice.tone === "good" ? "good" : "muted"}" id="ctx-inline-notice">${escapeHtml(notice.text)}</div>`
    : "";

  const foldErrHtml = ctxData.last_fold_error
    ? `<div class="notice-row warn ctx-fold-error">Last fold failed: ${escapeHtml(ctxData.last_fold_error)}</div>`
    : "";

  // 1a. Honest Linear Budget/Window Gauge (0 -> budget [or limit], never axis-broken!)
  const usedOnlyLabel = `${estPrefix}${formatTokenCount(layout.used)}`;
  const pctReadout =
    layout.usedPct !== null
      ? layout.usedPct > 0 && layout.usedPct < 1
        ? "<1%"
        : layout.usedPct < 10
        ? `${layout.usedPct.toFixed(1)}%`
        : `${Math.round(layout.usedPct)}%`
      : "";

  const foldBandHtml =
    layout.foldToPct !== null && layout.foldPct !== null
      ? `<span class="ctx-fold-band" style="left:${layout.foldToPct.toFixed(2)}%;width:${Math.max(0, layout.foldPct - layout.foldToPct).toFixed(2)}%" title="Auto-fold band: starts at ${formatExactTokens(layout.foldAt)} tok (80%) and folds back to ${formatExactTokens(layout.foldTo)} tok (65%)"></span>`
      : "";

  const foldMarkerHtml =
    layout.foldPct !== null
      ? `<span class="ctx-bar-marker ctx-marker-fold${layout.foldDue ? " due" : ""}" style="left:${layout.foldPct.toFixed(2)}%" title="Auto-fold threshold: ${formatExactTokens(layout.foldAt)} tok${layout.foldTo ? ` (folds back to ${formatExactTokens(layout.foldTo)} tok)` : ""}"></span>`
      : "";

  const foldMetaText = ctxData.folding
    ? `Folding${layout.foldTo ? ` → ${formatTokenCount(layout.foldTo)}` : "…"}`
    : layout.foldDue
    ? `Auto-fold due${layout.foldTo ? ` (→ ${formatTokenCount(layout.foldTo)})` : ""}`
    : layout.foldAt !== null
    ? `Auto-folds @ ${formatTokenCount(layout.foldAt)}${layout.foldTo ? ` → ${formatTokenCount(layout.foldTo)}` : ""}`
    : "";

  const foldMetaLabel = foldMetaText
    ? `<span class="ctx-bar-meta-item ctx-meta-fold${layout.foldDue ? " due" : ""}" title="${
        layout.foldDue
          ? `Context reached the ${layout.foldAt ? formatExactTokens(layout.foldAt) : "80%"} auto-fold threshold${layout.foldTo ? ` (folds back to ${formatExactTokens(layout.foldTo)})` : ""}`
          : `All turns & tool outputs stay verbatim below ${layout.foldAt ? formatExactTokens(layout.foldAt) : "80%"}${layout.foldTo ? `; a pass folds back to ${formatExactTokens(layout.foldTo)} and updates the prefix once` : ""}`
      }">${escapeHtml(foldMetaText)}</span>`
    : "";

  const limitMetaText =
    layout.budget !== null
      ? layout.limit !== null && layout.limit > layout.budget
        ? `${pctReadout} of ${formatTokenCount(layout.budget)} budget · ${formatTokenCount(layout.limit)} max`
        : `${pctReadout} of ${formatTokenCount(layout.budget)} budget`
      : layout.limit !== null
      ? `${pctReadout} of ${formatTokenCount(layout.limit)} limit`
      : "";

  const limitMetaLabel = limitMetaText
    ? `<span class="ctx-bar-meta-item ctx-meta-limit">${escapeHtml(limitMetaText)}</span>`
    : "";

  const fillToneCls =
    layout.foldDue || (layout.usedPct !== null && layout.usedPct >= 80)
      ? " bad"
      : (layout.foldTo !== null && layout.used >= layout.foldTo) || (layout.usedPct !== null && layout.usedPct >= 65)
      ? " warn"
      : "";

  const windowGaugeHtml =
    layout.cap !== null
      ? `
        <div class="ctx-window-gauge">
          <div class="ctx-window-track" role="img" aria-label="Context fullness: ${escapeHtml(usedDisplay)} (${escapeHtml(pctReadout)})">
            ${foldBandHtml}
            <span class="ctx-window-fill${fillToneCls}" style="width:${(layout.usedPct || 0).toFixed(3)}%"></span>
            ${foldMarkerHtml}
          </div>
          <div class="ctx-bar-meta">
            ${foldMetaLabel}
            ${limitMetaLabel}
          </div>
        </div>
      `
      : foldMetaLabel
      ? `<div class="ctx-bar-meta">${foldMetaLabel}</div>`
      : "";

  // 1b. 100% Composition Breakdown of `used_tokens` currently in context
  const segNote = (key) => (key === "notes" ? " (includes session toolbox headers)" : "");
  const segmentsHtml = layout.segments
    .map(
      (seg) =>
        `<span class="ctx-bar-seg ctx-seg-${escapeHtml(seg.key)}" style="width:${seg.compPct.toFixed(3)}%" title="${escapeHtml(seg.label)}${escapeHtml(segNote(seg.key))}: ${seg.tokens.toLocaleString("en-US")} tok (${seg.sharePct}% of ${usedOnlyLabel})"></span>`
    )
    .join("");

  const legendHtml = layout.segments.length
    ? `
      <div class="ctx-legend">
        ${layout.segments
          .map(
            (seg) => `
              <span class="ctx-legend-item" title="${escapeHtml(seg.label)}${escapeHtml(segNote(seg.key))}: ${seg.tokens.toLocaleString("en-US")} tok (${seg.sharePct}%)">
                <span class="ctx-legend-dot ctx-seg-${escapeHtml(seg.key)}"></span>
                <span class="ctx-legend-label">${escapeHtml(seg.label)}</span>
                <span class="ctx-legend-val">${escapeHtml(formatTokenCount(seg.tokens))}</span>
              </span>
            `
          )
          .join("")}
      </div>
    `
    : "";

  // 2. Fidelity Timeline
  const timeline = Array.isArray(ctxData.timeline) ? ctxData.timeline : [];
  let timelineHtml = "";
  if (timeline.length > 0) {
    const firstTurn = timeline[0]?.from_turn ?? 1;
    const lastTurn = timeline[timeline.length - 1]?.to_turn ?? firstTurn;
    const tlRangeLabel = formatTurnSpan(firstTurn, lastTurn, timeline[0]?.from_seq, timeline[timeline.length - 1]?.to_seq);
    const tlSegsHtml = timeline
      .map((seg) => {
        const weight = Math.max(1, Number(seg.to_seq || 0) - Number(seg.from_seq || 0) + 1);
        const span = formatTurnSpan(seg.from_turn, seg.to_turn, seg.from_seq, seg.to_seq);
        if (seg.fidelity === "recall") {
          const lvl = Number(seg.level || 1);
          return `<button type="button" class="ctx-tl-seg ctx-tl-recall" data-open-recall="${escapeHtml(seg.recall_id || "")}" style="flex:${weight}" title="${escapeHtml(span)} (seq ${seg.from_seq}–${seg.to_seq}): Memory L${lvl} — click to compare side-by-side">L${lvl}</button>`;
        }
        if (seg.fidelity === "cut") {
          return `<span class="ctx-tl-seg ctx-tl-cut" style="flex:${weight}" title="${escapeHtml(span)} (seq ${seg.from_seq}–${seg.to_seq}): unfolded stub — temporarily omitted until folding finishes">cut</span>`;
        }
        return `<button type="button" class="ctx-tl-seg ctx-tl-raw" data-jump-seq-from="${escapeHtml(String(seg.from_seq ?? ""))}" data-jump-seq-to="${escapeHtml(String(seg.to_seq ?? ""))}" style="flex:${weight}" title="${escapeHtml(span)} (seq ${seg.from_seq}–${seg.to_seq}): verbatim in context — click to jump">raw</button>`;
      })
      .join("");
    timelineHtml = `
      <div class="ctx-subblock">
        <div class="inspector-subheading">
          <span>Fidelity timeline</span>
          <span class="ctx-submeta">${escapeHtml(tlRangeLabel)}</span>
        </div>
        <div class="ctx-timeline-strip" role="group" aria-label="Context fidelity timeline">${tlSegsHtml}</div>
      </div>
    `;
  }

  // 3. Memories (active + pending + unmerged inactive recalls)
  const allRecalls = Array.isArray(ctxData.recalls) ? ctxData.recalls : [];
  const activeRecalls = allRecalls.filter((r) => r && r.active);
  const nextTurnRecalls = allRecalls.filter(
    (r) =>
      r &&
      !r.active &&
      (r.pending ||
        !allRecalls.some(
          (a) =>
            a &&
            Number(a.level || 1) > Number(r.level || 1) &&
            Number(a.from_seq || 0) <= Number(r.from_seq || 0) &&
            Number(r.to_seq || 0) <= Number(a.to_seq || 0)
        ))
  );
  const shownRecalls = [...activeRecalls, ...nextTurnRecalls].sort(
    (a, b) => Number(a.from_seq || 0) - Number(b.from_seq || 0) || Number(a.level || 1) - Number(b.level || 1)
  );

  const memoriesHtml = shownRecalls.length
    ? `
      <div class="ctx-subblock">
        <div class="inspector-subheading">
          <span>Memories</span>
          <span class="chip">${shownRecalls.length}</span>
        </div>
        <div class="inspector-recall-list">
          ${shownRecalls
            .map((r) => {
              const key = `ctx-recall:${r.id}`;
              const isOpen = state?.openDetails?.has?.(key);
              const lvl = Number(r.level || 1);
              const span = formatTurnSpan(r.from_turn, r.to_turn, r.from_seq, r.to_seq);
              const isEdited = Boolean(r.edited || (Array.isArray(r.edits) && r.edits.length > 0));
              const isPendingPass = Boolean(r.pending);
              const isOmittedByRail = !r.active && r.pending === false;
              const isLegacyNextTurn = !r.active && r.pending === undefined;
              const mergedSubs = getMergedSubRecalls(r, allRecalls);
              const inactiveChipHtml = isPendingPass
                ? `<span class="chip accent ctx-recall-pending-chip" title="Ready, takes effect when this pass finishes">ready, takes effect when this pass finishes</span>`
                : isOmittedByRail
                ? `<span class="chip warn" title="Temporarily left out by the budget rail until the next fold pass">omitted by rail</span>`
                : isLegacyNextTurn
                ? `<span class="chip accent" title="Becomes active on the next turn">next turn</span>`
                : "";
              return `
                <details class="inspector-recall-card ctx-recall-card" data-detail-key="${escapeHtml(key)}" ${isOpen ? "open" : ""}>
                  <summary>
                    <span class="ctx-recall-sum-left">
                      <span class="ctx-recall-span">${escapeHtml(span)}</span>
                      <span class="chip">L${lvl}</span>
                      <span class="ctx-tok-mini">${escapeHtml(formatTokenCount(r.tokens))} tok</span>
                      ${isEdited ? `<span class="chip accent">edited</span>` : ""}
                      ${inactiveChipHtml}
                      ${mergedSubs.length ? `<span class="chip muted-chip" title="Merged from ${mergedSubs.length} lower-level memories">+${mergedSubs.length} merged</span>` : ""}
                    </span>
                    <button type="button" class="ghost-btn compact-btn job-mini-btn ctx-sbs-btn" data-open-recall="${escapeHtml(r.id)}" title="Open side-by-side memory reader">Side-by-side</button>
                  </summary>
                  <div class="inspector-recall-body">${renderMarkdown(r.text || "", { knownSlugs: state?.knownWikiSlugs })}</div>
                </details>
              `;
            })
            .join("")}
        </div>
      </div>
    `
    : "";

  // 3b. The note on where things stand (rewritten at the end of each fold pass; sent after the memories)
  const st = ctxData.state;
  const stateKey = "ctx-state-note";
  const stateHtml = st && st.text
    ? `
      <div class="ctx-subblock">
        <div class="inspector-subheading">
          <span>Where things stand</span>
          <span class="chip" title="Written at the end of the last fold pass, with everything up to then in view">turn ${escapeHtml(String(st.turn ?? "?"))}</span>
        </div>
        <details class="inspector-recall-card ctx-recall-card" data-detail-key="${stateKey}" ${state?.openDetails?.has?.(stateKey) ? "open" : ""}>
          <summary><span class="ctx-recall-sum-left"><span class="ctx-recall-span">Open items, what it waits on, what it relies on</span></span></summary>
          <div class="inspector-recall-body">${renderMarkdown(st.text, { knownSlugs: state?.knownWikiSlugs })}</div>
        </details>
      </div>
    `
    : "";

  // 4. Set-Aside Tool Outputs (`elided[]`)
  const elided = Array.isArray(ctxData.elided) ? ctxData.elided : [];
  const totalSaved = elided.reduce((acc, e) => acc + (e.restored ? 0 : Math.max(0, Number(e.saved_tokens) || 0)), 0);
  const elidedHtml = elided.length
    ? `
      <div class="ctx-subblock">
        <div class="inspector-subheading">
          <span>Set-aside outputs</span>
          <span class="ctx-subhead-chips">
            <span class="chip">${elided.length}</span>
            ${totalSaved > 0 ? `<span class="chip good">−${escapeHtml(formatTokenCount(totalSaved))} tok</span>` : ""}
          </span>
        </div>
        <ul class="ctx-elided-list">
          ${elided
            .map((e) => {
              const toolLabel = e.tool || "tool";
              const desc = e.summary || formatBytes(e.bytes);
              const pathChip = e.path
                ? `<code class="ctx-elided-path" title="${escapeHtml(e.path)}">${escapeHtml(baseName(e.path))}</code>`
                : `<span class="ctx-elided-nostore" title="Spill file missing or stored inline in ligand">in-store</span>`;
              const tokNote = e.restored
                ? `<span class="chip good">restored</span> <span class="ctx-tok-mini">${escapeHtml(formatTokenCount(e.tokens))} tok</span>`
                : `<span class="ctx-tok-mini">${escapeHtml(formatTokenCount(e.tokens))} tok${e.saved_tokens > 0 ? ` · saved ${escapeHtml(formatTokenCount(e.saved_tokens))}` : ""}</span>`;
              const actionBtn = isHuman
                ? e.restored
                  ? `<button type="button" class="ghost-btn compact-btn job-mini-btn" data-unrestore-elided="${escapeHtml(e.call_id)}" ${!writable ? "disabled" : ""} title="Set this tool output aside again">Set aside</button>`
                  : `<button type="button" class="secondary-btn compact-btn job-mini-btn" data-restore-elided="${escapeHtml(e.call_id)}" ${!writable || ctxData.folding ? "disabled" : ""} title="Send this tool output in full on the next turn">Bring back</button>`
                : "";
              return `
                <li class="ctx-elided-row" data-elided-call="${escapeHtml(e.call_id)}">
                  <div class="ctx-elided-main">
                    <div class="ctx-elided-top">
                      <code>${escapeHtml(toolLabel)}</code>
                      <span class="ctx-seq-tag">#${escapeHtml(String(e.seq ?? "?"))}</span>
                      ${pathChip}
                    </div>
                    <div class="ctx-elided-summary" title="${escapeHtml(desc)}">${escapeHtml(desc)}</div>
                    <div class="ctx-elided-meta">${tokNote}</div>
                  </div>
                  ${actionBtn ? `<div class="ctx-elided-actions">${actionBtn}</div>` : ""}
                </li>
              `;
            })
            .join("")}
        </ul>
      </div>
    `
    : "";

  // 5. Pinned Messages (`pins[]`)
  const pins = Array.isArray(ctxData.pins) ? ctxData.pins : [];
  const pinsHtml = pins.length
    ? `
      <div class="ctx-subblock">
        <div class="inspector-subheading">
          <span>Pinned (${pins.length})</span>
        </div>
        <ul class="ctx-pins-list">
          ${pins
            .map(
              (p) => `
                <li class="ctx-pin-row">
                  <button type="button" class="ctx-pin-jump" data-jump-item="${escapeHtml(p.item_id)}" data-jump-seq="${escapeHtml(String(p.seq ?? ""))}" title="Jump to pinned message in stream">
                    <span>📌 Turn ${escapeHtml(String(p.turn ?? "?"))} · ${escapeHtml(p.role || "message")} · ${escapeHtml(formatTokenCount(p.tokens))} tok</span>
                  </button>
                  ${
                    isHuman
                      ? `<button type="button" class="ghost-btn compact-btn job-mini-btn ctx-pin-rm" data-unpin-item="${escapeHtml(p.item_id)}" ${!writable ? "disabled" : ""} title="Unpin message" aria-label="Unpin message">✕</button>`
                      : ""
                  }
                </li>
              `
            )
            .join("")}
        </ul>
      </div>
    `
    : "";

  return `
    <div class="inspector-heading ctx-heading">
      <span class="ctx-heading-left">
        <span>Context</span>
        <span class="ctx-tok-readout" title="${escapeHtml(usedTitle)}">${escapeHtml(usedDisplay)}</span>
        ${cacheChipHtml}
      </span>
      ${foldBtnHtml}
    </div>
    ${foldErrHtml}
    ${noticeHtml}
    <div class="ctx-bar-wrap">
      ${windowGaugeHtml}
      <div class="ctx-breakdown-block">
        <div class="ctx-breakdown-caption">Breakdown of ${escapeHtml(usedOnlyLabel)} in context</div>
        <div class="ctx-bar-track" role="img" aria-label="Breakdown of ${escapeHtml(usedOnlyLabel)} tokens in context">
          <div class="ctx-bar-segments">${segmentsHtml}</div>
        </div>
      </div>
      ${legendHtml}
    </div>
    ${timelineHtml}
    ${memoriesHtml}
    ${stateHtml}
    ${elidedHtml}
    ${pinsHtml}
  `;
}

// ============================================================================
// Jump-to-Stream & Pin Helpers
// ============================================================================
function highlightAndScrollStreamEl(container, el, state) {
  if (!el) return;
  const streamEl = container?.querySelector("#turn-stream");
  if (streamEl) {
    streamEl._programmaticScroll = false;
    streamEl._smoothScrolling = false;
    // Jumping up while a reply streams: stop following the bottom first, or the next token scrolls straight back.
    if (state && typeof el.getBoundingClientRect === "function" && typeof streamEl.getBoundingClientRect === "function") {
      const a = el.getBoundingClientRect();
      const b = streamEl.getBoundingClientRect();
      if (a.top + a.height / 2 < b.top + b.height / 2 - 56 && streamEl.scrollTop > 0) state.streamPinnedToBottom = false;
    }
  }
  if (typeof el.scrollIntoView === "function") {
    el.scrollIntoView({ behavior: "smooth", block: "center" });
  }
  el.classList.remove("ctx-jump-flash");
  // Trigger reflow for repeat flashes
  void el.offsetWidth;
  el.classList.add("ctx-jump-flash");
  setTimeout(() => el.classList.remove("ctx-jump-flash"), 1600);
}

function jumpToStreamSeqRange(container, fromSeq, toSeq, state) {
  const lo = Number(fromSeq);
  const hi = Number(toSeq);
  const target = Array.from(
    container?.querySelectorAll?.("#turn-stream .stream-inner [data-item-seq]") || []
  ).find((el) => {
    const s = Number(el.getAttribute("data-item-seq"));
    return Number.isFinite(s) && s >= lo && s <= hi;
  });
  if (target) highlightAndScrollStreamEl(container, target, state);
  return Boolean(target);
}

/** The stream holds only the newest items of a long session: say so instead of jumping to some other message. */
function showNotLoadedToast() {
  showContextToast("That part of the conversation is older than the messages loaded here.", "muted");
}

function jumpToPinnedItem(container, ctx, active, itemId, seq) {
  const byId = itemId
    ? container?.querySelector(`#turn-stream .stream-inner [data-item-id="${cssEsc(itemId)}"]`)
    : null;
  if (byId) {
    highlightAndScrollStreamEl(container, byId, ctx.state);
    return;
  }
  const covering = findCoveringRecall({ seq: Number(seq) }, ctx.state.contextBySession.get(active.id));
  if (covering) openRecallReaderModal(ctx, container, active, covering.id);
  else showNotLoadedToast();
}

export async function toggleMessagePin(ctx, container, active, itemId, currentlyPinned, { triggerBtn = null, onChanged = null } = {}) {
  if (!ctx?.api || !active || !itemId) return { ok: false };
  const { api, state } = ctx;
  ensureContextMaps(state);
  if (triggerBtn) triggerBtn.disabled = true;
  try {
    const res = currentlyPinned
      ? await api.unpinSessionItem(active.id, itemId)
      : await api.pinSessionItem(active.id, itemId);
    const nextPinned = Boolean(res?.pinned);
    const list = state.itemsBySession?.get?.(active.id) || [];
    const target = list.find((x) => x.id === itemId);
    if (target) {
      target.pinned = nextPinned
        ? { by: state.me?.id || "human", handle: state.me?.handle || "human", at: new Date().toISOString() }
        : null;
    }
    if (triggerBtn) {
      triggerBtn.disabled = false;
      // Only real pin toggles change label; the inspector's ✕ button goes away with the refreshed list.
      if (triggerBtn.hasAttribute("data-pinned")) {
        triggerBtn.setAttribute("data-pinned", nextPinned ? "1" : "0");
        triggerBtn.classList.toggle("is-pinned", nextPinned);
        triggerBtn.textContent = nextPinned ? "Pinned" : "Pin";
        triggerBtn.title = nextPinned
          ? "Pinned verbatim in model context — click to unpin"
          : "Pin message verbatim in model context";
      }
    }
    if (currentlyPinned && !nextPinned && target && findCoveringRecall(target, state.contextBySession.get(active.id), list)) {
      showContextToast("Unpinned — if folded while pinned, its summary omitted it (re-pin or use session_recall to restore).");
    }
    onChanged?.(nextPinned);
    await ensureSessionContext(container, ctx, active.id, { force: true });
    return { ok: true, pinned: nextPinned };
  } catch (err) {
    if (triggerBtn) triggerBtn.disabled = false;
    if (err?.status === 413 && err?.reason === "pins_full") {
      const used = Number(err.details?.used_chars ?? 0).toLocaleString("en-US");
      const lim = Number(err.details?.limit_chars ?? 40000).toLocaleString("en-US");
      const need = Number(err.details?.item_chars ?? 0).toLocaleString("en-US");
      showContextToast(`Pinned messages full (${used} / ${lim} chars used; this message needs ${need} chars).`, "warn");
    } else {
      showContextToast(err?.message || "Could not update pin.", "warn");
    }
    return { ok: false, error: err };
  }
}

function wireSingleRecallOpener(btn, container, ctx, active) {
  if (!btn || btn._ligandRecallOpenWired) return;
  btn._ligandRecallOpenWired = true;
  btn.addEventListener("click", (e) => {
    e.preventDefault();
    e.stopPropagation();
    const rid = btn.getAttribute("data-open-recall");
    if (rid && active) {
      openRecallReaderModal(ctx, container, active, rid);
    }
  });
}

function wireSinglePinButton(btn, container, ctx, active) {
  if (!btn || btn._ligandPinWired) return;
  btn._ligandPinWired = true;
  btn.addEventListener("click", async (e) => {
    e.preventDefault();
    e.stopPropagation();
    const itemId = btn.getAttribute("data-toggle-pin");
    const isPinned = btn.getAttribute("data-pinned") === "1";
    if (!itemId || !active) return;
    await toggleMessagePin(ctx, container, active, itemId, isPinned, { triggerBtn: btn });
  });
}

export function wireStreamContextControls(root, container, ctx, active) {
  if (!root || !active) return;
  root.querySelectorAll?.("[data-open-recall]").forEach((btn) => wireSingleRecallOpener(btn, container, ctx, active));
  root.querySelectorAll?.("[data-toggle-pin]").forEach((btn) => wireSinglePinButton(btn, container, ctx, active));
}

// ============================================================================
// Wire Right-Sidebar Context Inspector Events
// ============================================================================
export function wireInspectorContext(root, container, ctx, active, { onPatchStream } = {}) {
  if (!root || !active) return;
  const { api, state } = ctx;
  ensureContextMaps(state);

  // Preserve <details> open state inside context slot
  root.querySelectorAll?.("details[data-detail-key]").forEach((det) => {
    if (det._ligandToggleWired) return;
    det._ligandToggleWired = true;
    det.addEventListener("toggle", () => {
      const key = det.getAttribute("data-detail-key");
      if (!key) return;
      if (!state.openDetails) state.openDetails = new Set();
      if (det.open) state.openDetails.add(key);
      else state.openDetails.delete(key);
    });
  });

  // Retry initial fetch
  const retryBtn = root.querySelector("#btn-context-retry");
  if (retryBtn && !retryBtn._ligandWired) {
    retryBtn._ligandWired = true;
    retryBtn.addEventListener("click", () => {
      ensureSessionContext(container, ctx, active.id, { force: true, onPatchStream });
    });
  }

  // A refused control means this view was out of date: show why, then reload it.
  const showFailedControl = () => {
    patchInspectorContextSlot(container, ctx, active, { onPatchStream });
    ensureSessionContext(container, ctx, active.id, { force: true, onPatchStream });
  };

  // Fold now
  const foldBtn = root.querySelector("#btn-context-fold-now");
  if (foldBtn && !foldBtn._ligandWired) {
    foldBtn._ligandWired = true;
    foldBtn.addEventListener("click", async () => {
      foldBtn.disabled = true;
      state.contextNoticeBySession.delete(active.id);
      try {
        const res = await api.foldSessionContext(active.id);
        const setAside = Number(res?.set_aside || 0);
        const folding = Boolean(res?.folding);
        let text = "Memory pass queued.";
        if (folding && setAside > 0) {
          text = `Folding started · set aside ${setAside} tool output${setAside === 1 ? "" : "s"}.`;
        } else if (folding) {
          text = "Folding started…";
        } else if (setAside > 0) {
          text = `Set aside ${setAside} tool output${setAside === 1 ? "" : "s"}.`;
        }
        setContextNotice(state, active.id, { tone: "muted", text, folding });
        await ensureSessionContext(container, ctx, active.id, { force: true, onPatchStream });
      } catch (err) {
        if (err?.status === 409 && err?.reason === "nothing_to_fold") {
          // Quiet muted inline line — NEVER a red error toast!
          setContextNotice(state, active.id, {
            tone: "muted",
            text: "Nothing to fold — recent turns stay verbatim.",
          });
        } else {
          let msg = err?.message || "Could not fold context.";
          if (err?.reason === "rate_limited" && err?.details?.backoff_until) {
            msg = `${msg} (resumes around ${formatClock(err.details.backoff_until)})`;
          }
          setContextNotice(state, active.id, { tone: "warn", text: msg });
        }
        showFailedControl();
      }
    });
  }

  // Timeline raw jump buttons
  root.querySelectorAll?.("[data-jump-seq-from]").forEach((btn) => {
    if (btn._ligandWired) return;
    btn._ligandWired = true;
    btn.addEventListener("click", () => {
      const found = jumpToStreamSeqRange(
        container,
        btn.getAttribute("data-jump-seq-from"),
        btn.getAttribute("data-jump-seq-to"),
        state
      );
      if (!found) showNotLoadedToast();
    });
  });

  // Side-by-side memory reader buttons (timeline + memory cards)
  root.querySelectorAll?.("[data-open-recall]").forEach((btn) => wireSingleRecallOpener(btn, container, ctx, active));

  // Elided Bring back / Set aside
  root.querySelectorAll?.("[data-restore-elided]").forEach((btn) => {
    if (btn._ligandWired) return;
    btn._ligandWired = true;
    btn.addEventListener("click", async () => {
      const callId = btn.getAttribute("data-restore-elided");
      if (!callId) return;
      btn.disabled = true;
      try {
        const res = await api.restoreElidedOutput(active.id, callId);
        const notes = [];
        if (res?.truncated) notes.push("shortened >64 KB copy");
        if (res?.path_missing) notes.push("spill file missing on disk — restored from store");
        if (notes.length) {
          setContextNotice(state, active.id, {
            tone: "muted",
            text: `Restored tool output (${notes.join("; ")}).`,
          });
        } else {
          state.contextNoticeBySession.delete(active.id);
        }
        await ensureSessionContext(container, ctx, active.id, { force: true, onPatchStream });
      } catch (err) {
        const msg =
          err?.status === 413 && err?.reason === "no_room"
            ? "No room for this output in full — fold first, then restore it."
            : err?.message || "Could not restore tool output.";
        setContextNotice(state, active.id, { tone: "warn", text: msg });
        showFailedControl();
      }
    });
  });

  root.querySelectorAll?.("[data-unrestore-elided]").forEach((btn) => {
    if (btn._ligandWired) return;
    btn._ligandWired = true;
    btn.addEventListener("click", async () => {
      const callId = btn.getAttribute("data-unrestore-elided");
      if (!callId) return;
      btn.disabled = true;
      try {
        await api.unrestoreElidedOutput(active.id, callId);
        state.contextNoticeBySession.delete(active.id);
        await ensureSessionContext(container, ctx, active.id, { force: true, onPatchStream });
      } catch (err) {
        setContextNotice(state, active.id, {
          tone: "warn",
          text: err?.message || "Could not set output aside.",
        });
        showFailedControl();
      }
    });
  });

  // Pinned list jump + unpin
  root.querySelectorAll?.("[data-jump-item]").forEach((btn) => {
    if (btn._ligandWired) return;
    btn._ligandWired = true;
    btn.addEventListener("click", () => {
      jumpToPinnedItem(
        container,
        ctx,
        active,
        btn.getAttribute("data-jump-item"),
        btn.getAttribute("data-jump-seq")
      );
    });
  });

  root.querySelectorAll?.("[data-unpin-item]").forEach((btn) => {
    if (btn._ligandWired) return;
    btn._ligandWired = true;
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      const itemId = btn.getAttribute("data-unpin-item");
      if (!itemId) return;
      await toggleMessagePin(ctx, container, active, itemId, true, { triggerBtn: btn });
    });
  });
}

// ============================================================================
// Side-by-Side Memory Reader Modal
// ============================================================================
function renderVerbatimItemsHtml(items, { active, state, ctxData, participantById }) {
  if (!items || !items.length) {
    return `<div class="inspector-empty">No original items found in this sequence range.</div>`;
  }
  const knownSlugs = state?.knownWikiSlugs;
  const writable = canWriteSessionContext(active, state);
  const activeTurnId = getActiveRunningTurnId(active, state?.itemsBySession?.get?.(active?.id));
  const toolResultsByCall = new Map();
  for (const it of items) {
    if (it.type === "tool_result" && it.call_id) {
      toolResultsByCall.set(it.call_id, it);
    }
  }

  // Assign turn numbers relative to items (fallback if turn_number not present)
  const out = [];
  for (const it of items) {
    if (!it || it.type === "tool_result" || it.type === "recall" || it.type === "steps") continue;
    const seqBadge = `<span class="ctx-seq-tag">#${escapeHtml(String(it.seq ?? "?"))}</span>`;
    const timeLabel = formatClock(it.at);
    const actor = participantById.get(it.actor);
    const actorName = actor ? actor.display : active?.handle || it.actor || it.role || "session";

    if (it.type === "message") {
      if (it.hook_feedback) {
        out.push(`
          <div class="rr-item rr-item-notice">
            <div class="rr-item-head">
              <span>⚙ ${escapeHtml(String(it.hook_feedback))} hook feedback ${seqBadge}</span>
              <span>${escapeHtml(timeLabel)}</span>
            </div>
            <div class="msg-body">${renderMarkdown(it.text || "", { knownSlugs })}</div>
          </div>
        `);
        continue;
      }
      const pinned = isItemPinned(it, ctxData);
      let pinControl = "";
      if (isPinnableMessage(it)) {
        if (writable && !isGrowingReply(it, activeTurnId)) {
          pinControl = `<button type="button" class="ghost-btn compact-btn msg-pin-btn ${pinned ? "is-pinned" : ""}" data-reader-toggle-pin="${escapeHtml(it.id)}" data-pinned="${pinned ? "1" : "0"}" title="${pinned ? "Pinned verbatim in model context — click to unpin" : "Pin verbatim in model context"}">${pinned ? "Pinned" : "Pin"}</button>`;
        } else if (pinned) {
          pinControl = `<span class="chip accent msg-pinned-chip">Pinned</span>`;
        }
      }
      out.push(`
        <article class="rr-item rr-msg role-${escapeHtml(it.role || "assistant")}" data-rr-item="${escapeHtml(it.id)}">
          <div class="rr-item-head">
            <span class="rr-item-actor">
              <strong>${escapeHtml(actorName)}</strong>
              <span class="chip">${escapeHtml(it.role || "msg")}</span>
              ${seqBadge}
            </span>
            <span class="rr-item-right">
              ${pinControl}
              <span class="rr-item-time">${escapeHtml(timeLabel)}</span>
            </span>
          </div>
          <div class="msg-body">${renderMarkdown(it.text || "", { knownSlugs })}</div>
        </article>
      `);
      continue;
    }

    if (it.type === "thinking") {
      out.push(`
        <details class="rr-item rr-thinking" data-rr-detail="${escapeHtml(it.id)}">
          <summary>
            <span>${escapeHtml(actorName)} thinking ${seqBadge}</span>
            <span class="rr-item-time">${escapeHtml(timeLabel)}</span>
          </summary>
          <div class="thinking-content">${it.redacted ? "Thinking content redacted by provider." : escapeHtml(it.text || "")}</div>
        </details>
      `);
      continue;
    }

    if (it.type === "tool_call") {
      const res = toolResultsByCall.get(it.call_id);
      const status = it.status === "denied" ? "denied" : res ? (res.ok ? "done" : "error") : it.status || "done";
      const statusCls = status === "done" ? "good" : status === "error" || status === "denied" ? "bad" : "warn";
      const resolved = unwrapToolCall(it);
      const argsStr = resolved.viaPack
        ? JSON.stringify(resolved.args, null, 2)
        : it.args_canonical ||
          (it.args && typeof it.args === "object" ? JSON.stringify(it.args, null, 2) : "");
      const shapeText = typeof res?.shape === "string" ? res.shape.trim() : "";
      const shapeHtml = shapeText
        ? `<span class="tool-shape" title="${escapeHtml(shapeText)}"><span class="tool-shape-label">Shape</span><span class="tool-shape-text">${escapeHtml(shapeText)}</span></span>`
        : "";
      out.push(`
        <details class="rr-item rr-tool" data-rr-detail="${escapeHtml(it.id)}">
          <summary>
            <span class="rr-tool-head">
              <span class="rr-tool-title"><code${resolved.viaPack && resolved.pack ? ` title="via pack_call (${escapeHtml(resolved.pack)})"` : ""}>${escapeHtml(resolved.tool || "tool")}</code> ${seqBadge}${res?.summary ? ` — ${escapeHtml(res.summary)}` : ""}</span>
              <span class="chip ${statusCls}">${escapeHtml(status)}</span>
            </span>
            ${shapeHtml}
          </summary>
          <div class="tool-content">${escapeHtml(argsStr)}${res ? `\n\n--- output ---\n${escapeHtml(res.text || res.summary || "")}` : ""}</div>
        </details>
      `);
      continue;
    }

    if (it.type === "notice") {
      if (it.kind === "sandbox") {
        out.push(
          renderSandboxNoticeHtml(it, {
            seqAttr: seqBadge,
            timeLabel,
            inReader: true,
          })
        );
        continue;
      }
      if (it.kind === "board") {
        out.push(`
          <div class="rr-item rr-item-notice rr-item-board">
            <div class="rr-item-head">
              <span>Board notice ${seqBadge}</span>
              <span>${escapeHtml(timeLabel)}</span>
            </div>
            <div class="board-notice-body">${renderBoardNoticeTextHtml(it.text || "", { keepPrefix: true })}</div>
          </div>
        `);
        continue;
      }
      if (it.kind === "late") {
        out.push(`
          <div class="rr-item rr-item-notice rr-item-late">
            <span>↳ ${escapeHtml(it.text || "Arrived while the previous answer was finishing.")}</span>
            <span class="rr-late-meta">${seqBadge} ${escapeHtml(timeLabel)}</span>
          </div>
        `);
        continue;
      }
      out.push(`
        <div class="rr-item rr-item-notice">
          <div class="rr-item-head">
            <span>ℹ ${escapeHtml(it.kind || "notice")} ${seqBadge}</span>
            <span>${escapeHtml(timeLabel)}</span>
          </div>
          <div>${escapeHtml(it.text || "")}</div>
        </div>
      `);
    }
  }
  return out.join("") || `<div class="inspector-empty">No verbatim conversation items in this range.</div>`;
}

let readerCount = 0;
// Unsaved edits, kept when the reader is closed (Escape, backdrop, another modal) and offered again on reopening.
const recallDrafts = new Map(); // `${session}:${recall}` -> { text, baseSha }

export function openRecallReaderModal(ctx, container, openedFor, initialRecallId) {
  if (!ctx?.openModal || !ctx?.api || !openedFor) return;
  const { api, state, openModal } = ctx;
  ensureContextMaps(state);

  let active = openedFor;
  const token = String(++readerCount);
  const draftKey = () => `${active.id}:${currentRecallId}`;
  let currentRecallId = initialRecallId;
  let editMode = false;
  let draftText = "";
  let baseSha = "";
  let conflictInfo = null; // { text, sha, message }
  let modalNotice = null; // { tone, text }
  let saving = false;

  let verbatimItems = null;
  let verbatimLoading = true;
  let verbatimError = "";
  let verbatimRangeKey = "";
  let contextLoading = false;
  let shown = false;
  let shownRecallId = null;
  let shownSignature = "";

  const participantById = new Map((state.participants || []).map((p) => [p.id, p]));

  const resolveRecallRecord = () => {
    const ctxData = state.contextBySession.get(active.id) || null;
    const fromCtx = (ctxData?.recalls || []).find((r) => r.id === currentRecallId) || null;
    if (fromCtx) return { recall: fromCtx, ctxData };
    const fromItems = (state.itemsBySession?.get?.(active.id) || []).find(
      (it) => it.type === "recall" && it.id === currentRecallId
    );
    if (fromItems) {
      return {
        recall: {
          ...fromItems,
          active: null, // unknown until GET /context answers; no sha either, so it can't be edited
          tokens: fromItems.tokens ?? null,
          sha: fromItems.sha || "",
          edited: fromItems.edited || null,
          edits: fromItems.edits || [],
        },
        ctxData,
      };
    }
    return { recall: null, ctxData };
  };

  const readerRoot = () => {
    const root = document.getElementById("recall-reader-root");
    return root?.getAttribute("data-reader") === token ? root : null;
  };
  // Closed, or replaced by another modal: whatever finishes later must not bring it back.
  const isClosed = () => shown && !readerRoot();

  const signature = (r, ctxData) =>
    [r?.sha, r?.active, r?.pending, Boolean(ctxData?.folding), canWriteSessionContext(active, state)].join("|");

  const loadVerbatimForRecall = async (r) => {
    if (!r) return;
    const key = `${r.from_seq}:${r.to_seq}`;
    verbatimRangeKey = key;
    verbatimLoading = true;
    verbatimError = "";
    renderModal();
    try {
      const after = Math.max(0, Number(r.from_seq || 1) - 1);
      const upto = Number(r.to_seq || 0);
      const res = await api.getItems(active.id, after, upto);
      if (verbatimRangeKey !== key) return;
      verbatimItems = Array.isArray(res?.items) ? res.items : Array.isArray(res) ? res : [];
    } catch (err) {
      if (verbatimRangeKey !== key) return;
      verbatimItems = [];
      verbatimError = err?.message || "Could not load original turns.";
    }
    verbatimLoading = false;
    renderVerbatim(); // the right column only: an edit may be under way on the left
  };

  const verbatimHtml = (r, ctxData) =>
    verbatimLoading
      ? `<div class="prompts-loading">Loading original turns (seq ${escapeHtml(String(r.from_seq))}–${escapeHtml(String(r.to_seq))})…</div>`
      : verbatimError
      ? `<div class="notice-row warn">⚠ ${escapeHtml(verbatimError)}</div>`
      : renderVerbatimItemsHtml(verbatimItems, { active, state, ctxData, participantById });

  const renderVerbatim = () => {
    const slot = readerRoot()?.querySelector("#rr-verbatim-stream");
    const { recall: r, ctxData } = resolveRecallRecord();
    if (!slot || !r) return;
    slot.innerHTML = verbatimHtml(r, ctxData);
    wireVerbatim(slot);
  };

  // Pin/unpin buttons inside the right column (original turns)
  const wireVerbatim = (root) => {
    root.querySelectorAll("[data-reader-toggle-pin]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const itemId = btn.getAttribute("data-reader-toggle-pin");
        if (!itemId) return;
        toggleMessagePin(ctx, container, active, itemId, btn.getAttribute("data-pinned") === "1", {
          triggerBtn: btn,
          onChanged: (nextPinned) => {
            const vItem = (verbatimItems || []).find((x) => x.id === itemId);
            if (vItem) vItem.pinned = nextPinned ? { by: state.me?.id, handle: state.me?.handle } : null;
          },
        });
      });
    });
  };

  /** Scroll positions, open <details>, and the caret, so a redraw of the same memory doesn't move anything. */
  const captureView = (root) => {
    if (!root || shownRecallId !== currentRecallId) return null;
    const ta = root.querySelector("#rr-edit-textarea");
    return {
      cardTop: root.closest(".modal-card")?.scrollTop || 0,
      streamTop: root.querySelector("#rr-verbatim-stream")?.scrollTop || 0,
      details: new Map(
        Array.from(root.querySelectorAll("details[data-rr-detail]")).map((d) => [d.getAttribute("data-rr-detail"), d.open])
      ),
      ta: ta && {
        focused: document.activeElement === ta,
        sel: [ta.selectionStart, ta.selectionEnd],
        top: ta.scrollTop,
      },
    };
  };
  const restoreView = (root, view) => {
    if (!view) return;
    root.querySelectorAll("details[data-rr-detail]").forEach((d) => {
      const open = view.details.get(d.getAttribute("data-rr-detail"));
      if (open !== undefined) d.open = open;
    });
    const ta = root.querySelector("#rr-edit-textarea");
    if (ta && view.ta) {
      if (view.ta.focused) ta.focus({ preventScroll: true });
      ta.setSelectionRange(view.ta.sel[0], view.ta.sel[1]);
      ta.scrollTop = view.ta.top;
    }
    const stream = root.querySelector("#rr-verbatim-stream");
    if (stream) stream.scrollTop = view.streamTop;
    const card = root.closest(".modal-card");
    if (card) card.scrollTop = view.cardTop;
  };

  const renderModal = () => {
    if (isClosed()) return;
    active = currentSession(state, active.id) || active;
    const { recall: r, ctxData } = resolveRecallRecord();
    const view = captureView(readerRoot());
    shown = true;
    shownRecallId = currentRecallId;
    shownSignature = signature(r, ctxData);
    if (!r) {
      openModal(
        "Memory Reader",
        `<div class="recall-reader-root" id="recall-reader-root" data-reader="${token}">${
          contextLoading
            ? `<div class="prompts-loading">Loading memory…</div>`
            : `<div class="notice-row warn">Memory <code>${escapeHtml(currentRecallId || "")}</code> could not be found.</div>`
        }</div>`
      );
      return;
    }

    const allRecalls = Array.isArray(ctxData?.recalls) ? ctxData.recalls : [];
    const isHuman = isHumanViewer(state);
    const writable = canWriteSessionContext(active, state);
    const folding = Boolean(ctxData?.folding);
    const span = formatTurnSpan(r.from_turn, r.to_turn, r.from_seq, r.to_seq);
    const mergedSubs = getMergedSubRecalls(r, allRecalls);
    const coveringActive = !r.active ? findCoveringActiveRecall(r, allRecalls) : null;

    // Provenance banners
    const editedBannerHtml = r.edited
      ? `
        <div class="rr-provenance-box">
          <div class="rr-provenance-head">
            <span>Edited by <strong>@${escapeHtml(r.edited.handle || r.edited.by || "human")}</strong> · ${escapeHtml(formatStamp(r.edited.at))}</span>
            ${
              isHuman && r.active && !editMode
                ? `<button type="button" class="secondary-btn compact-btn job-mini-btn" id="rr-restore-orig" ${!writable || folding || saving || !r.sha ? "disabled" : ""}>Restore original</button>`
                : ""
            }
          </div>
          ${
            r.edited.original_text
              ? `
                <details class="ctx-orig-details" data-rr-detail="original">
                  <summary>View original generated text</summary>
                  <pre class="assembled-pre rr-orig-pre">${escapeHtml(r.edited.original_text)}</pre>
                </details>
              `
              : ""
          }
        </div>
      `
      : "";

    const carriedEditsHtml =
      Array.isArray(r.edits) && r.edits.length > 0
        ? `
          <div class="rr-carried-edits">
            Earlier human edits (${escapeHtml(
              [...new Set(r.edits.map((e) => `@${e.handle || e.by || "human"}`))].join(", ")
            )})
          </div>
        `
        : "";

    const modalNoticeHtml = modalNotice?.text
      ? `<div class="notice-row ${modalNotice.tone === "warn" ? "warn" : ""}" id="rr-notice">${escapeHtml(modalNotice.text)}</div>`
      : "";

    const conflictHtml = conflictInfo
      ? `
        <div class="notice-row warn rr-conflict-box" id="rr-conflict-box">
          <div class="rr-conflict-title">⚠ ${escapeHtml(conflictInfo.message || "This memory changed on the server while you were editing. Your draft is preserved below.")}</div>
          <details class="ctx-orig-details" data-rr-detail="conflict" open>
            <summary>Latest server text (sha <code>${escapeHtml(String(conflictInfo.sha || "").slice(0, 8))}</code>)</summary>
            <pre class="assembled-pre rr-orig-pre">${escapeHtml(conflictInfo.text || "")}</pre>
          </details>
          <div class="rr-conflict-actions">
            <button type="button" class="danger-btn compact-btn" id="rr-conflict-overwrite" ${saving ? "disabled" : ""}>Overwrite with my draft</button>
            <button type="button" class="secondary-btn compact-btn" id="rr-conflict-use-latest" ${saving ? "disabled" : ""}>Use latest server text</button>
          </div>
        </div>
      `
      : "";

    let leftBodyHtml;
    const maxChars = recallMaxChars(r);
    if (editMode) {
      const charCount = draftText.length;
      const overMax = charCount > maxChars;
      leftBodyHtml = `
        ${conflictHtml}
        <div class="rr-editor-wrap">
          <textarea id="rr-edit-textarea" class="form-textarea rr-edit-textarea" maxlength="${maxChars}" rows="12" aria-label="Edit memory text" ${saving ? "readonly" : ""}></textarea>
          <div class="rr-editor-foot">
            <span class="rr-char-count ${overMax ? "bad" : ""}" id="rr-char-count">${charCount.toLocaleString("en-US")} / ${maxChars.toLocaleString("en-US")}</span>
            <div class="rr-editor-btns">
              <button type="button" class="secondary-btn compact-btn" id="rr-cancel-btn" ${saving ? "disabled" : ""}>Cancel</button>
              <button type="button" class="primary-btn compact-btn" id="rr-save-btn" ${saving || !draftText.trim() || overMax ? "disabled" : ""}>${saving ? "Saving…" : "Save"}</button>
            </div>
          </div>
        </div>
      `;
    } else {
      const isPendingPass = Boolean(r.pending);
      const isOmittedByRail = r.active === false && !coveringActive && r.pending === false;
      const inactiveNoteText = isPendingPass
        ? "Pending — ready, takes effect when this pass finishes. It can be edited once active."
        : coveringActive
        ? "Merged into a higher-level memory — read-only."
        : isOmittedByRail
        ? "Temporarily left out by the context budget rail — read-only until it fits again."
        : "Not in use yet: it becomes active at the next turn, and can be edited then.";
      const inactiveNoteHtml = r.active === false
        ? `
          <div class="notice-row rr-merged-note">
            <span>${escapeHtml(inactiveNoteText)}</span>
            ${
              coveringActive
                ? `<button type="button" class="secondary-btn compact-btn" id="rr-open-covering" data-switch-recall="${escapeHtml(coveringActive.id)}">Jump to active L${Number(coveringActive.level || 2)} memory →</button>`
                : ""
            }
          </div>
        `
        : "";
      const editBtnHtml =
        isHuman && r.active
          ? `<div class="rr-read-actions"><button type="button" class="secondary-btn compact-btn" id="rr-edit-btn" ${!writable || folding || !r.sha ? "disabled" : ""}>Edit memory</button></div>`
          : "";
      leftBodyHtml = `
        ${inactiveNoteHtml}
        <div class="rr-memory-markdown msg-body">${renderMarkdown(r.text || "", { knownSlugs: state?.knownWikiSlugs })}</div>
        ${editBtnHtml}
      `;
    }

    const mergedChildrenHtml = mergedSubs.length
      ? `
        <details class="ctx-merged-children" data-rr-detail="merged">
          <summary>Merged from ${mergedSubs.length} lower-level memor${mergedSubs.length === 1 ? "y" : "ies"}</summary>
          <div class="ctx-merged-children-list">
            ${mergedSubs
              .map((sub) => {
                const subSpan = formatTurnSpan(sub.from_turn, sub.to_turn, sub.from_seq, sub.to_seq);
                const snippet = String(sub.text || "").trim().replace(/\s+/g, " ");
                const short = snippet.length > 140 ? `${snippet.slice(0, 137)}…` : snippet;
                return `
                  <div class="ctx-merged-child-row">
                    <div class="ctx-merged-child-head">
                      <span><strong>${escapeHtml(subSpan)}</strong> <span class="chip">L${Number(sub.level || 1)}</span>${sub.edited ? ` <span class="chip accent">edited</span>` : ""}</span>
                      <button type="button" class="ghost-btn compact-btn job-mini-btn" data-switch-recall="${escapeHtml(sub.id)}">Inspect →</button>
                    </div>
                    <div class="ctx-merged-child-snippet">${escapeHtml(short)}</div>
                  </div>
                `;
              })
              .join("")}
          </div>
        </details>
      `
      : "";

    openModal(
      `Memory Reader — ${span}`,
      `
        <div class="recall-reader-root" id="recall-reader-root" data-reader="${token}">
          <div class="rr-col rr-col-memory">
            <div class="rr-col-head">
              <div class="rr-col-title">Memory</div>
              <div class="rr-chips-row">
                <span class="chip">L${Number(r.level || 1)}</span>
                <span class="chip">${escapeHtml(span)}</span>
                <span class="chip muted-chip">seq ${escapeHtml(String(r.from_seq))}–${escapeHtml(String(r.to_seq))}</span>
                ${r.tokens != null ? `<span class="chip">${escapeHtml(formatTokenCount(r.tokens))} tok</span>` : ""}
                ${r.model ? `<span class="chip"><code>${escapeHtml(r.model)}</code></span>` : ""}
                ${
                  r.active == null
                    ? ""
                    : `<span class="chip ${r.active ? "good" : r.pending ? "accent" : "muted-chip"}">${
                        r.active
                          ? "active"
                          : r.pending
                          ? "ready, takes effect when this pass finishes"
                          : coveringActive
                          ? "merged"
                          : r.pending === false
                          ? "omitted by rail"
                          : "next turn"
                      }</span>`
                }
              </div>
            </div>
            ${editedBannerHtml}
            ${carriedEditsHtml}
            ${modalNoticeHtml}
            ${leftBodyHtml}
            ${mergedChildrenHtml}
          </div>
          <div class="rr-col rr-col-verbatim">
            <div class="rr-col-head">
              <div class="rr-col-title">Original Verbatim Turns</div>
              <span class="chip muted-chip">seq ${escapeHtml(String(r.from_seq))}–${escapeHtml(String(r.to_seq))}</span>
            </div>
            <div class="rr-verbatim-stream" id="rr-verbatim-stream">
              ${verbatimHtml(r, ctxData)}
            </div>
          </div>
        </div>
      `
    );

    const rootEl = readerRoot();
    if (!rootEl) return;
    // Set as a value, not markup: the HTML parser drops a leading newline inside <textarea>.
    const ta = rootEl.querySelector("#rr-edit-textarea");
    if (ta) ta.value = draftText;
    restoreView(rootEl, view);
    wireVerbatim(rootEl);

    // Switch between parent/child recalls inside the modal
    rootEl.querySelectorAll("[data-switch-recall]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const nextId = btn.getAttribute("data-switch-recall");
        if (!nextId || saving) return; // a save still running would report its result on the wrong memory
        currentRecallId = nextId;
        editMode = false;
        conflictInfo = null;
        modalNotice = null;
        offerDraft();
        loadVerbatimForRecall(resolveRecallRecord().recall);
      });
    });

    // Enter edit mode
    rootEl.querySelector("#rr-edit-btn")?.addEventListener("click", () => {
      editMode = true;
      draftText = r.text || "";
      baseSha = r.sha || "";
      conflictInfo = null;
      modalNotice = null;
      renderModal();
      document.getElementById("rr-edit-textarea")?.focus();
    });

    // Restore original text
    rootEl.querySelector("#rr-restore-orig")?.addEventListener("click", async () => {
      saving = true;
      modalNotice = null;
      conflictInfo = null;
      renderModal();
      try {
        const res = await api.patchSessionRecall(active.id, r.id, { text: null, base_sha: r.sha });
        applyRecall(res?.recall);
        modalNotice = { tone: "good", text: "Restored original generated memory text." };
      } catch (err) {
        modalNotice =
          err?.status === 409 && err?.reason === "conflict"
            ? { tone: "warn", text: "Memory changed on the server; reloaded latest text." }
            : { tone: "warn", text: err?.message || "Could not restore original text." };
        if (isClosed()) showContextToast(modalNotice.text, "warn");
      }
      await ensureSessionContext(container, ctx, active.id, { force: true });
      saving = false;
      renderModal();
    });

    // Edit mode textarea & save/cancel/conflict buttons
    const countEl = rootEl.querySelector("#rr-char-count");
    const saveBtn = rootEl.querySelector("#rr-save-btn");
    ta?.addEventListener("input", () => {
      draftText = ta.value;
      recallDrafts.set(draftKey(), { text: draftText, baseSha });
      const len = draftText.length;
      if (countEl) {
        countEl.textContent = `${len.toLocaleString("en-US")} / ${maxChars.toLocaleString("en-US")}`;
        countEl.classList.toggle("bad", len > maxChars);
      }
      if (saveBtn) {
        saveBtn.disabled = saving || !draftText.trim() || len > maxChars;
      }
    });

    rootEl.querySelector("#rr-cancel-btn")?.addEventListener("click", () => {
      recallDrafts.delete(draftKey());
      editMode = false;
      conflictInfo = null;
      modalNotice = null;
      renderModal();
    });

    const submitSave = async (shaOverride = null) => {
      if (saving || !draftText.trim() || draftText.length > maxChars) return;
      const key = draftKey();
      const useSha = shaOverride ?? baseSha;
      recallDrafts.set(key, { text: draftText, baseSha: useSha });
      saving = true;
      modalNotice = null;
      renderModal();
      let saved = false;
      try {
        const res = await api.patchSessionRecall(active.id, r.id, { text: draftText, base_sha: useSha });
        saved = true;
        recallDrafts.delete(key);
        applyRecall(res?.recall);
      } catch (err) {
        if (err?.status === 409 && err?.reason === "conflict") {
          conflictInfo = {
            text: err.current?.text ?? err.details?.current?.text ?? "",
            sha: err.current?.sha ?? err.current_sha ?? err.details?.current_sha ?? "",
            message: "This memory changed on the server while you were editing. Your draft is preserved below.",
          };
        } else if (err?.status === 409 && (err?.reason === "folding" || err?.reason === "merged")) {
          modalNotice = {
            tone: "warn",
            text: `${err.message || "Could not save right now."} Your draft is preserved below.`,
          };
        } else {
          modalNotice = { tone: "warn", text: err?.message || "Could not save memory." };
        }
        if (isClosed()) {
          showContextToast(`Memory edit not saved: ${err?.message || "request failed"}. Reopen the memory to get your draft back.`, "warn");
        }
      }
      if (saved) {
        editMode = false;
        conflictInfo = null;
        modalNotice = { tone: "good", text: "Saved memory edit." };
      }
      // After a refusal too: the view was out of date. Either way the reader shows the current text.
      await ensureSessionContext(container, ctx, active.id, { force: true });
      saving = false;
      renderModal();
    };

    rootEl.querySelector("#rr-save-btn")?.addEventListener("click", () => submitSave());
    rootEl.querySelector("#rr-conflict-overwrite")?.addEventListener("click", () => {
      if (conflictInfo?.sha) {
        baseSha = conflictInfo.sha;
        submitSave(conflictInfo.sha);
      }
    });
    rootEl.querySelector("#rr-conflict-use-latest")?.addEventListener("click", () => {
      if (conflictInfo) {
        draftText = conflictInfo.text || "";
        baseSha = conflictInfo.sha || baseSha;
        conflictInfo = null;
        recallDrafts.set(draftKey(), { text: draftText, baseSha });
        renderModal();
      }
    });
  };

  /** Use the memory PATCH returned right away, wherever it is shown, without waiting for the next GET /context. */
  const applyRecall = (next) => {
    if (!next?.id) return;
    const fields = { text: next.text, edited: next.edited || null, edits: next.edits || [] };
    const inCtx = (state.contextBySession.get(active.id)?.recalls || []).find((x) => x.id === next.id);
    if (inCtx) Object.assign(inCtx, fields, { sha: next.sha });
    const item = (state.itemsBySession?.get?.(active.id) || []).find((x) => x.id === next.id);
    if (item) Object.assign(item, fields);
  };

  const offerDraft = () => {
    const draft = recallDrafts.get(draftKey());
    const { recall: r } = resolveRecallRecord();
    if (!draft || !r?.active || !canWriteSessionContext(active, state)) return;
    editMode = true;
    draftText = draft.text;
    baseSha = draft.baseSha;
    modalNotice = { tone: "muted", text: "Your unsaved draft from before is back." };
  };

  openReader = {
    sessionId: active.id,
    onContext: () => {
      if (isClosed()) {
        openReader = null;
        return;
      }
      if (editMode || saving || !shown || contextLoading) return; // never redraw over an edit
      active = currentSession(state, active.id) || active;
      const { recall, ctxData } = resolveRecallRecord();
      if (signature(recall, ctxData) !== shownSignature) renderModal();
    },
  };

  // The context has what items don't: sha, active, merged. Load it if missing or older than this memory.
  (async () => {
    const known = (state.contextBySession.get(active.id)?.recalls || []).some((x) => x.id === currentRecallId);
    if (!known) {
      contextLoading = true;
      renderModal();
      await ensureSessionContext(container, ctx, active.id, { force: true });
      contextLoading = false;
      if (isClosed()) return;
    }
    offerDraft();
    const { recall } = resolveRecallRecord();
    if (recall) await loadVerbatimForRecall(recall);
    else renderModal();
  })();
}
