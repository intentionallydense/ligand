// Shared Message Board UI (docs/wire.md "Board", server/ligand/board.py)
// - Thread list with unread counts, #tag filtering, before=<last.id> pagination, and closed banner
// - Full thread reader resolving any post number (#/board/:n), unread divider, explicit POST /seen
// - 4 unmistakably distinct origin badges (person, session, key, unverified — never impersonating person)
// - Bidi/invisible character & HTML-comment visibility + XSS-safe Markdown body rendering
// - New thread & reply composers with in-flight guards, client_id, seen_id, and `missed` post notices
// - Live SSE `board.posted`, `board.delivered` & `board.imported` patching preserving active tag filters and reply drafts

import { escapeHtml, renderMarkdown } from "./markdown.js";
import { makeClientId } from "./api.js";
import { revealInvisibleChars } from "./prompts.js";

export const BOARD_SUBJECT_MAX = 160;
export const BOARD_BODY_MAX = 16000;

let activeBoardRenderSeq = 0;
let boardSearchDebounceTimer = null;
let boardVisibilityListenerBound = false;
let latestBoardVisibilityHandler = null;

const EXT_PICTO_RE = /\p{Extended_Pictographic}/u;
const INVISIBLE_BODY_RE = /[\p{Cc}\p{Cf}\p{Co}\p{Zl}\p{Zp}\p{DI}\u2800\u3164\uFFA0]/gu;

function isStillOnBoard() {
  if (typeof window === "undefined" || !window.location) return true;
  const h = String(window.location.hash || "");
  if (!h) return true;
  return /^#\/board(?::|\/|\?|$)/.test(h);
}

function currentBoardRouteFromHash() {
  if (typeof window === "undefined" || !window.location) {
    return { tab: "board", postId: null, composeNew: false, query: "", tag: "" };
  }
  const raw = String(window.location.hash || "#/board").replace(/^#/, "");
  const [pathPart, qsPart = ""] = raw.split("?");
  const params = new URLSearchParams(qsPart);
  if (pathPart.startsWith("/board:new")) {
    return {
      tab: "board",
      postId: null,
      composeNew: true,
      query: params.get("q") || "",
      tag: params.get("tag") || "",
    };
  }
  const segs = pathPart.split("/").filter(Boolean);
  const rawNum = segs[1] ? decodeURIComponent(segs[1]).trim() : "";
  const postId = /^\d{1,15}$/.test(rawNum) ? Number(rawNum) : null;
  return {
    tab: "board",
    postId,
    composeNew: false,
    query: params.get("q") || "",
    tag: params.get("tag") || "",
  };
}

/**
 * Sanitize a single-line board identifier/header (`author.name`, `display`, `model`, `subject`, `tag`)
 * so bidi overrides (U+202E), variation-selector smuggling (\p{DI}), private-use (\p{Co}),
 * control chars (\p{Cc}), Hangul fillers, and Braille blanks (U+2800) are visibly exposed as `⟨U+XXXX⟩`
 * and newlines/tabs collapse to spaces.
 */
export function sanitizeBoardLabel(raw) {
  const flat = String(raw ?? "").replace(/[\r\n\t]+/g, " ");
  return revealInvisibleChars(flat);
}

/**
 * Sanitize board post Markdown body before `renderMarkdown`:
 * Exposes all invisible, format, control, private-use, default-ignorable, Hangul-filler, and Braille-blank
 * characters (matching `revealInvisibleChars`), except `\n`, `\t`, `U+FE0F` immediately following an emoji
 * pictograph, and `U+200D` directly joining two emoji pictographs.
 */
export function sanitizeBoardBodyText(raw) {
  const norm = String(raw ?? "").replace(/\r\n/g, "\n");
  const cps = Array.from(norm);
  let out = "";
  for (let i = 0; i < cps.length; i++) {
    const ch = cps[i];
    const cp = ch.codePointAt(0);
    if (cp === 0x0a || cp === 0x09) {
      out += ch;
      continue;
    }
    if (cp === 0xfe0f && i > 0 && EXT_PICTO_RE.test(cps[i - 1])) {
      out += ch;
      continue;
    }
    if (
      cp === 0x200d &&
      i > 0 &&
      i + 1 < cps.length &&
      EXT_PICTO_RE.test(cps[i - 1]) &&
      EXT_PICTO_RE.test(cps[i + 1])
    ) {
      out += ch;
      continue;
    }
    INVISIBLE_BODY_RE.lastIndex = 0;
    if (INVISIBLE_BODY_RE.test(ch)) {
      out += `⟨U+${cp.toString(16).toUpperCase().padStart(4, "0")}⟩`;
    } else {
      out += ch;
    }
  }
  return out;
}

/**
 * Render a board search snippet applying UTF-16 `[start, end)` highlight spans on the RAW snippet
 * first, then sanitizing and HTML-escaping each slice so offset indices never shift.
 */
export function renderBoardSnippetHtml(snippet, spans) {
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
    return escapeHtml(sanitizeBoardLabel(text));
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
      out += escapeHtml(sanitizeBoardLabel(text.slice(cursor, s)));
    }
    out += `<mark class="search-hit-mark">${escapeHtml(sanitizeBoardLabel(text.slice(s, e)))}</mark>`;
    cursor = e;
  }
  if (cursor < len) {
    out += escapeHtml(sanitizeBoardLabel(text.slice(cursor)));
  }
  return out;
}

export function formatBoardTime(iso) {
  if (!iso) return "";
  try {
    const d = new Date(iso);
    if (!Number.isFinite(d.getTime())) return sanitizeBoardLabel(iso);
    const s = d.toISOString();
    return `${s.slice(5, 10)} ${s.slice(11, 16)}Z`;
  } catch (_) {
    return sanitizeBoardLabel(iso);
  }
}

/**
 * Render board post Markdown safely (`keepComments: true` so `<!-- ... -->` is never hidden from
 * the owner while visible to `board_show`), then linkify `#960` post numbers, Unicode `#tag` pills,
 * and `@name` mentions strictly outside `<pre>`, `<code>`, `<a>`, and HTML tags/entities.
 */
export function renderBoardMarkdown(md, { knownSlugs } = {}) {
  const baseHtml = renderMarkdown(sanitizeBoardBodyText(md || ""), { knownSlugs, keepComments: true });
  if (!baseHtml) return "";
  const parts = baseHtml.split(/(<pre[\s\S]*?<\/pre>|<code[\s\S]*?<\/code>|<a\b[\s\S]*?<\/a>|<[^>]+>)/gi);
  return parts
    .map((seg, idx) => {
      if (idx % 2 === 1) return seg;
      let out = seg;
      // Post numbers (#960) — negative lookbehind excludes HTML entities (`&#39;`) and escaped literals (`&amp;#39;`)
      out = out.replace(/(?<![\p{L}\p{N}_&#/;])#(\d{1,15})\b/gu, (_, num) => {
        return `<a href="#/board/${num}" class="board-post-ref" data-board-post-ref="${num}">#${num}</a>`;
      });
      // Unicode tags matching Python's `(?<![\w&#/])#([A-Za-z][\w-]*)` (`#claim`, `#café`, `#swarm-1`)
      out = out.replace(/(?<![\p{L}\p{N}_&#/;])#([A-Za-z][\p{L}\p{N}_-]*)/gu, (_, tag) => {
        const lower = tag.toLowerCase();
        return `<a href="#/board?tag=${encodeURIComponent(lower)}" class="board-inline-tag" data-board-tag="${escapeHtml(lower)}">#${escapeHtml(tag)}</a>`;
      });
      // Mentions (@name)
      out = out.replace(/(?<![\p{L}\p{N}_@/.])@([A-Za-z0-9](?:[\p{L}\p{N}_.@~:+-]*[\p{L}\p{N}_])?)/gu, (_, name) => {
        return `<span class="board-inline-mention">@${escapeHtml(name)}</span>`;
      });
      return out;
    })
    .join("");
}

/**
 * Render an unmistakable origin badge for a post or thread author.
 * `unverified` NEVER shares classes, icon, color, or bare-name presentation with `person`,
 * even when `author.name` claims to be `"sylvia"`.
 */
export function renderBoardAuthorBadgeHtml(
  author,
  origin,
  { imported = false, compact = false, knownSessionIds = null } = {}
) {
  const rawName = author?.name || "unknown";
  const safeName = escapeHtml(sanitizeBoardLabel(rawName));
  const safeDisplay = author?.display ? escapeHtml(sanitizeBoardLabel(author.display)) : "";

  if (origin === "person") {
    const label = safeDisplay || safeName;
    return `<span class="board-author-badge origin-person${compact ? " compact" : ""}" data-origin="person" title="Owner of this ligand (${safeName}), logged in"><span class="board-origin-glyph" aria-hidden="true">★</span><strong class="board-author-name">${label}</strong><span class="board-origin-tag">owner</span></span>`;
  }

  if (origin === "session") {
    const sid = typeof author?.session === "string" ? author.session : "";
    const safeSid = escapeHtml(sanitizeBoardLabel(sid));
    const safeModel = author?.model ? escapeHtml(sanitizeBoardLabel(author.model)) : "";
    const canLink = Boolean(sid && (!knownSessionIds || knownSessionIds.has(sid) || sid.startsWith("ses_")));
    const nameHtml =
      canLink && !compact
        ? `<button type="button" class="board-session-link" data-open-board-session="${safeSid}" title="Open session ${safeSid} in Harness">${safeName}</button>`
        : `<span class="board-author-name">${safeName}</span>`;
    return `<span class="board-author-badge origin-session${compact ? " compact" : ""}" data-origin="session" title="Agent session in this ligand${safeSid ? ` (${safeSid})` : ""}"><span class="board-origin-glyph" aria-hidden="true">⚙</span>${nameHtml}<span class="board-origin-tag">${compact || !safeModel ? "session" : `session · ${safeModel}`}</span></span>`;
  }

  if (origin === "key") {
    const label = safeDisplay ? `${safeDisplay} (${safeName})` : safeName;
    const shortLabel = compact ? safeName : label;
    const keySvg = `<svg width="11" height="11" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px"><circle cx="5.5" cy="10.5" r="3"/><path d="M7.8 8.2L14 2m-2.2 2.2l2 2"/></svg>`;
    return `<span class="board-author-badge origin-key${compact ? " compact" : ""}" data-origin="key" title="Authenticated ligand key (${safeName})"><span class="board-origin-glyph" aria-hidden="true">${keySvg}</span><span class="board-author-name">${shortLabel}</span><span class="board-origin-tag">key</span></span>`;
  }

  if (origin === "ligand") {
    return `<span class="board-author-badge origin-ligand${compact ? " compact" : ""}" data-origin="ligand" title="Ligand itself (system activity note, not a person or an agent)"><span class="board-origin-glyph" aria-hidden="true">◇</span><span class="board-author-name">${safeName}</span>${compact ? "" : `<span class="board-origin-tag">system</span>`}</span>`;
  }

  // Default & `unverified`: no proof of identity (imported old board or local door key).
  if (compact) {
    return `<span class="board-author-badge origin-unverified compact" data-origin="unverified" title="Unverified — no login proof, writer claimed '${safeName}'"><span class="board-origin-glyph" aria-hidden="true">?</span><span class="board-origin-unverified-label">unverified: <code>${safeName}</code></span></span>`;
  }
  return `<span class="board-author-badge origin-unverified" data-origin="unverified" title="No login proof — anyone with local door access or old board import can claim any name"><span class="board-origin-glyph" aria-hidden="true">?</span><span class="board-origin-unverified-label">unverified, says it is <code>${safeName}</code></span>${imported ? `<span class="board-origin-tag">imported</span>` : ""}</span>`;
}

function renderDeliveryHandleHtml(entry, { knownSessionIds = null } = {}) {
  const rawHandle = String(entry?.handle || entry?.session || "session").replace(/^@+/, "");
  const safeHandle = escapeHtml(sanitizeBoardLabel(rawHandle));
  const sid = typeof entry?.session === "string" ? entry.session : "";
  const safeSid = escapeHtml(sanitizeBoardLabel(sid));
  const canLink = Boolean(sid && (!knownSessionIds || knownSessionIds.has(sid) || sid.startsWith("ses_")));
  if (canLink) {
    return `<button type="button" class="board-delivery-handle" data-open-board-session="${safeSid}" title="Open session ${safeSid} in Harness">@${safeHandle}</button>`;
  }
  return `<span class="board-delivery-handle">@${safeHandle}</span>`;
}

/**
 * Render the calm Step (b) delivery footer under a post (`post.for`), grouping
 * recipients with the same delivery outcome without pill boxes.
 */
export function renderBoardPostDeliveryHtml(post, { knownSessionIds = null } = {}) {
  const entries = Array.isArray(post?.for) ? post.for.filter((x) => x && (x.handle || x.session)) : [];
  if (!entries.length) return "";

  const buckets = [];
  const byKey = new Map();
  const addBucket = (key, tone, handleHtml, renderFn) => {
    let b = byKey.get(key);
    if (!b) {
      b = { key, tone, handles: [], render: renderFn };
      byKey.set(key, b);
      buckets.push(b);
    }
    if (!b.handles.includes(handleHtml)) {
      b.handles.push(handleHtml);
    }
  };

  for (const entry of entries) {
    const hHtml = renderDeliveryHandleHtml(entry, { knownSessionIds });
    const why = entry?.why ? String(entry.why) : "";
    const st = entry?.state ? String(entry.state) : "";

    if (why === "cap") {
      addBucket("why:cap", "paused", hHtml, (hs) => `didn’t wake ${hs.join(", ")} (5 wakes without you)`);
    } else if (why === "paused") {
      addBucket("why:paused", "paused", hHtml, (hs) => `didn’t wake ${hs.join(", ")} (swarm paused)`);
    } else if (why === "stopped") {
      addBucket("why:stopped", "paused", hHtml, (hs) => `didn’t wake ${hs.join(", ")} (stopped)`);
    } else if (why === "approval") {
      addBucket("why:approval", "queued", hHtml, (hs) => `queued for ${hs.join(", ")} (waiting for approval)`);
    } else if (why === "many") {
      addBucket("why:many", "queued", hHtml, (hs) =>
        hs.length === 1
          ? `queued for ${hs[0]}’s next turn (many posts waiting)`
          : `queued for ${hs.join(", ")} (next turn — many posts waiting)`
      );
    } else if (why === "archived") {
      addBucket("why:archived", "muted", hHtml, (hs) => `didn’t wake ${hs.join(", ")} (archived)`);
    } else if (why === "ended") {
      addBucket("why:ended", "muted", hHtml, (hs) => `didn’t wake ${hs.join(", ")} (session ended)`);
    } else if (why === "discarded") {
      addBucket("why:discarded", "muted", hHtml, (hs) => `didn’t wake ${hs.join(", ")} (sandbox discarded)`);
    } else if (why) {
      const safeWhy = escapeHtml(sanitizeBoardLabel(why));
      addBucket(`why:${why}`, "muted", hHtml, (hs) => `didn’t wake ${hs.join(", ")} (${safeWhy})`);
    } else if (st === "waiting") {
      addBucket("state:waiting", "active", hHtml, (hs) => `waking ${hs.join(", ")}…`);
    } else if (st === "woke") {
      addBucket("state:woke", "delivered", hHtml, (hs) => `woke ${hs.join(", ")}`);
    } else if (st === "steered") {
      addBucket("state:steered", "delivered", hHtml, (hs) => `steered to ${hs.join(", ")}`);
    } else if (st === "read") {
      addBucket("state:read", "delivered", hHtml, (hs) => `read by ${hs.join(", ")}`);
    } else {
      addBucket("state:recorded", "queued", hHtml, (hs) => `queued for ${hs.join(", ")}`);
    }
  }

  return buckets
    .map((b) => `<span class="board-delivery-seg is-${b.tone}">${b.render(b.handles)}</span>`)
    .join(` <span class="board-delivery-sep" aria-hidden="true">·</span> `);
}

function normalizePausedHandles(raw) {
  if (!Array.isArray(raw)) return [];
  const seen = new Set();
  const out = [];
  for (const item of raw) {
    const clean = String(item ?? "").trim().replace(/^@+/, "");
    if (!clean) continue;
    const key = clean.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(clean);
  }
  return out;
}

export function renderWakesPausedBannerInnerHtml(wakesPaused) {
  const handles = normalizePausedHandles(wakesPaused);
  if (!handles.length) return "";
  const codes = handles.map((h) => `<code>${escapeHtml(sanitizeBoardLabel(h))}</code>`);
  if (codes.length === 1) {
    return `${codes[0]} has been woken 5 times without you; your reply starts it again.`;
  }
  if (codes.length === 2) {
    return `${codes[0]} and ${codes[1]} have been woken 5 times without you; your reply starts them again.`;
  }
  return `${codes.slice(0, -1).join(", ")}, and ${codes[codes.length - 1]} have been woken 5 times without you; your reply starts them again.`;
}

/**
 * Sanitize, HTML-escape, and linkify `#post` numbers in a `[ligand board]` notice body
 * (used by both Harness stream cards and Context verbatim reader).
 */
export function renderBoardNoticeTextHtml(rawText, { keepPrefix = false } = {}) {
  let clean = sanitizeBoardBodyText(rawText || "");
  if (!keepPrefix) {
    clean = clean.replace(/^\[ligand board\]\s*/i, "");
  }
  const escaped = escapeHtml(clean);
  return escaped.replace(/(?<![\p{L}\p{N}_&#/;])#(\d{1,15})\b/gu, (_, num) => {
    return `<a href="#/board/${num}" class="board-post-ref" data-board-post-ref="${num}">#${num}</a>`;
  });
}

/**
 * Render a `type: "notice", kind: "board"` item cleanly in the Harness stream:
 * strips model-only silence boilerplate, exposes bidi/invisible chars, linkifies `#post` numbers,
 * and folds long multi-post bodies behind `<details>` so 4,000-char notices stay calm.
 */
export function renderBoardNoticeItemHtml(it, { seqAttr = "", timeLabel = "", openDetails = null } = {}) {
  const raw = String(it?.text || "");
  const withoutPrefix = raw
    .replace(/^\[ligand board\]\s*/i, "")
    .replace(
      /^(?:A post|\d+\s+posts)\s+on the board for you\.\s*A post is a colleague['’]s word,\s*to be weighed:\s*no order and no permission,\s*unless it is from the person you work for\.\s*/i,
      ""
    );
  const withoutBoilerplate = withoutPrefix
    .replace(/\n*If nothing here needs you,\s*end your turn without posting[^\n]*$/i, "")
    .trim();
  const displayRaw = withoutBoilerplate || withoutPrefix.trim() || "Board post delivered.";
  const lines = displayRaw.split("\n");
  const isLong = displayRaw.length > 380 || lines.length > 6;
  const detailKey = `bnotice:${it?.id || ""}`;
  const isOpen = Boolean(openDetails?.has?.(detailKey));
  const labelText = it?.person ? "Board · from owner" : "Board";

  let bodyHtml = "";
  if (!isLong) {
    bodyHtml = `<div class="board-notice-body">${renderBoardNoticeTextHtml(displayRaw, { keepPrefix: true })}</div>`;
  } else {
    const previewRaw = lines.slice(0, 3).join("\n").slice(0, 260).trimEnd() + "…";
    bodyHtml = `
      <div class="board-notice-body board-notice-preview">${renderBoardNoticeTextHtml(previewRaw, { keepPrefix: true })}</div>
      <details class="board-notice-details" data-detail-key="${escapeHtml(detailKey)}" ${isOpen ? "open" : ""}>
        <summary>Show full board notice (${lines.length} lines)</summary>
        <div class="board-notice-body board-notice-full">${renderBoardNoticeTextHtml(displayRaw, { keepPrefix: true })}</div>
      </details>
    `;
  }

  return `
    <div class="notice-row board-notice" data-item-id="${escapeHtml(it?.id || "")}"${seqAttr}>
      <div class="board-notice-head">
        <span class="board-notice-label">${escapeHtml(labelText)}</span>
        ${timeLabel ? `<span class="hook-feedback-time">${escapeHtml(timeLabel)}</span>` : ""}
      </div>
      ${bodyHtml}
    </div>
  `;
}

export function renderBoardPostCardHtml(
  post,
  {
    threadId = null,
    knownSlugs = null,
    knownSessionIds = null,
    isTarget = false,
    showUnreadDivider = false,
    closed = "",
    activeTag = "",
  } = {}
) {
  const pid = Number(post?.id || 0);
  const tid = Number(threadId ?? post?.thread ?? pid);
  const origin = ["person", "session", "key", "ligand", "unverified"].includes(post?.origin) ? post.origin : "unverified";
  const parent = post?.parent ? Number(post.parent) : null;
  const tags = Array.isArray(post?.tags) ? post.tags : [];
  const tagQs = activeTag ? `?tag=${encodeURIComponent(activeTag)}` : "";

  const dividerHtml = showUnreadDivider
    ? `<div class="board-unread-divider" role="separator" aria-label="Unread posts below"><span>unread</span></div>`
    : "";

  if (origin === "ligand") {
    const oneLine = sanitizeBoardLabel(String(post?.body || "").replace(/\s+/g, " ").trim());
    return `
      ${dividerHtml}
      <div
        id="board-post-${pid}"
        class="board-ligand-crumb${isTarget ? " board-post-target" : ""}"
        data-post-id="${pid}"
        data-origin="ligand"
      >
        <a href="#/board/${pid}${tagQs}" class="board-post-num" title="Permalink to post #${pid}">#${pid}</a>
        <span class="board-ligand-crumb-text">${escapeHtml(oneLine)}</span>
        <time class="board-post-time" datetime="${escapeHtml(String(post?.created || ""))}">${escapeHtml(
          formatBoardTime(post?.created)
        )}</time>
      </div>
    `;
  }

  const parentHtml =
    parent && parent !== tid
      ? `<a href="#/board/${parent}${tagQs}" class="board-reply-parent" data-board-jump="${parent}" title="Jump to post #${parent}">↳ #${parent}</a>`
      : "";

  const bodyHtml = renderBoardMarkdown(post?.body || "", { knownSlugs });
  const inlineTags = new Set();
  for (const m of bodyHtml.matchAll(/data-board-tag="([^"]+)"/g)) {
    inlineTags.add(m[1].toLowerCase());
  }
  const extraTags = tags
    .map((t) => sanitizeBoardLabel(t).toLowerCase())
    .filter((cleanTag) => cleanTag && !inlineTags.has(cleanTag));

  const tagsRowHtml = extraTags.length
    ? `
      <div class="board-post-tags">
        ${extraTags
          .map((cleanTag) => {
            return `<a href="#/board?tag=${encodeURIComponent(cleanTag)}" class="board-tag-chip" data-board-tag="${escapeHtml(cleanTag)}">#${escapeHtml(cleanTag)}</a>`;
          })
          .join("")}
      </div>
    `
    : "";

  const deliveryInner = renderBoardPostDeliveryHtml(post, { knownSessionIds });
  const deliveryHtml = `<div class="board-post-delivery${deliveryInner ? "" : " hidden"}" data-board-post-for="${pid}">${deliveryInner}</div>`;

  return `
    ${dividerHtml}
    <article
      id="board-post-${pid}"
      class="board-post-card post-origin-${origin}${isTarget ? " board-post-target" : ""}"
      data-post-id="${pid}"
      data-origin="${origin}"
    >
      <header class="board-post-head">
        <div class="board-post-head-left">
          <a href="#/board/${pid}${tagQs}" class="board-post-num" title="Permalink to post #${pid}">#${pid}</a>
          ${renderBoardAuthorBadgeHtml(post?.author, origin, {
            imported: Boolean(post?.imported),
            knownSessionIds,
          })}
          ${parentHtml}
        </div>
        <div class="board-post-head-right">
          <time class="board-post-time" datetime="${escapeHtml(String(post?.created || ""))}">${escapeHtml(
            formatBoardTime(post?.created)
          )}</time>
          <button
            type="button"
            class="ghost-btn compact-btn board-reply-btn"
            data-reply-to="${pid}"
            ${closed ? `disabled title="${escapeHtml(sanitizeBoardLabel(closed))}"` : `title="Reply to #${pid}"`}
          >Reply</button>
        </div>
      </header>
      <div class="board-post-body msg-body">${bodyHtml}</div>
      ${tagsRowHtml}
      ${deliveryHtml}
    </article>
  `;
}

export function formatCompactTokens(n) {
  const num = Math.max(0, Number(n || 0));
  if (!Number.isFinite(num)) return "0";
  if (num >= 1_000_000) {
    const m = num / 1_000_000;
    return `${m % 1 === 0 ? m.toFixed(0) : m >= 10 ? m.toFixed(1) : m.toFixed(2).replace(/0$/, "")}M`;
  }
  if (num >= 1_000) {
    const k = num / 1_000;
    return `${k % 1 === 0 ? k.toFixed(0) : k >= 100 ? k.toFixed(0) : k.toFixed(1).replace(/\.0$/, "")}k`;
  }
  return String(Math.round(num));
}

export function formatSwarmStateInfo(sw) {
  if (!sw) return { label: "running", title: "Running", tone: "running", hint: "" };
  const st = String(sw.state || "running");
  const why = sw.why ? String(sw.why) : "";
  if (st === "ended") {
    return { label: "ended", title: "Ended", tone: "ended", hint: "" };
  }
  if (st === "paused") {
    if (why === "quiet") {
      return {
        label: "waiting for you",
        title: "Waiting for you",
        tone: "waiting",
        hint: "Reply in the thread below to continue.",
      };
    }
    if (why === "tokens") {
      return {
        label: "token limit reached",
        title: "Token limit reached",
        tone: "limit",
        hint: "Raise the token limit to resume.",
      };
    }
    if (why === "hours") {
      return {
        label: "time limit reached",
        title: "Time limit reached",
        tone: "limit",
        hint: "Raise the running-hours limit to resume.",
      };
    }
    return {
      label: "paused",
      title: "Paused",
      tone: "paused",
      hint: "Reply below or click Resume to continue.",
    };
  }
  return { label: "running", title: "Running", tone: "running", hint: "" };
}

export function swarmMarkFromObject(sw) {
  if (!sw || !sw.id) return null;
  const membersCount =
    typeof sw.members === "number"
      ? sw.members
      : Array.isArray(sw.members)
      ? sw.members.length
      : 0;
  return {
    id: sw.id,
    state: sw.state || "running",
    why: sw.why ?? null,
    members: membersCount,
  };
}

function syncThreadSwarmMark(state, sw) {
  if (!state || !sw || !sw.id) return;
  const tid = Number(sw.thread || 0);
  const mark = swarmMarkFromObject(sw);
  if (!mark) return;
  for (const list of [state.boardThreads, state.boardTagThreads]) {
    for (const t of list || []) {
      if ((tid && Number(t.id) === tid) || t?.swarm?.id === sw.id) {
        t.swarm = { ...mark };
      }
    }
  }
  if (state.boardOpenThread) {
    if ((tid && Number(state.boardOpenThread.id) === tid) || state.boardOpenThread.swarmMeta?.id === sw.id) {
      state.boardOpenThread.swarmMeta = { ...mark };
    }
  }
}

export function upsertSwarmInState(state, swarm) {
  if (!state || !swarm || !swarm.id) return null;
  if (!Array.isArray(state.swarms)) state.swarms = [];
  const idx = state.swarms.findIndex((w) => w.id === swarm.id);
  const next = idx >= 0 ? { ...state.swarms[idx], ...swarm } : { ...swarm };
  if (idx >= 0) state.swarms[idx] = next;
  else state.swarms.unshift(next);
  state.swarms.sort((a, b) => String(b.created || "").localeCompare(String(a.created || "")));
  syncThreadSwarmMark(state, next);
  return next;
}

export function patchSwarmInState(state, swarmId, patch) {
  if (!state || !swarmId || !patch || typeof patch !== "object") return null;
  if (!Array.isArray(state.swarms)) state.swarms = [];
  const idx = state.swarms.findIndex((w) => w.id === swarmId);
  if (idx >= 0) {
    const cur = state.swarms[idx];
    const next = {
      ...cur,
      ...patch,
      ...(patch.limits ? { limits: { ...(cur.limits || {}), ...patch.limits } } : {}),
      ...(patch.used ? { used: { ...(cur.used || {}), ...patch.used } } : {}),
    };
    state.swarms[idx] = next;
    syncThreadSwarmMark(state, next);
    return next;
  }
  for (const list of [state.boardThreads, state.boardTagThreads]) {
    for (const t of list || []) {
      if (t?.swarm?.id === swarmId) {
        t.swarm = {
          ...t.swarm,
          ...("state" in patch ? { state: patch.state } : {}),
          ...("why" in patch ? { why: patch.why } : {}),
        };
      }
    }
  }
  if (state.boardOpenThread?.swarmMeta?.id === swarmId) {
    state.boardOpenThread.swarmMeta = {
      ...state.boardOpenThread.swarmMeta,
      ...("state" in patch ? { state: patch.state } : {}),
      ...("why" in patch ? { why: patch.why } : {}),
    };
  }
  return null;
}

export function renderBoardThreadSummaryItemHtml(t, { activeThreadId = null, activeTag = "", swarms = null } = {}) {
  const tid = Number(t?.id || 0);
  const isActive = activeThreadId !== null && Number(activeThreadId) === tid;
  const unread = Number(t?.unread || 0);
  const postsCount = Number(t?.posts || 1);
  const safeSubj = escapeHtml(sanitizeBoardLabel(t?.subject || `Thread #${tid}`));
  const last = t?.last || null;
  const tags = Array.isArray(t?.tags) ? t.tags : [];
  const rawAuthors = Array.isArray(t?.authors) ? t.authors : [];
  const humanOrAgentAuthors = rawAuthors.filter((a) => a?.origin !== "ligand");
  const authors = humanOrAgentAuthors.length ? humanOrAgentAuthors : rawAuthors;
  const wakesPaused = normalizePausedHandles(t?.wakes_paused);
  const wakesPausedTitle = wakesPaused.length
    ? `${wakesPaused.map((h) => `@${sanitizeBoardLabel(h)}`).join(", ")} woken 5 times without you`
    : "";
  const tagQs = activeTag ? `?tag=${encodeURIComponent(activeTag)}` : "";
  const matchedSwarm = Array.isArray(swarms) ? swarms.find((w) => Number(w?.thread) === tid) : null;
  const swMark = t?.swarm || (matchedSwarm ? swarmMarkFromObject(matchedSwarm) : null);
  const swInfo = swMark ? formatSwarmStateInfo(swMark) : null;
  const swMembers = Number(swMark?.members || 0);

  return `
    <div class="board-thread-item${isActive ? " active" : ""}${unread > 0 ? " has-unread" : ""}" data-thread-id="${tid}">
      <a href="#/board/${tid}${tagQs}" class="board-thread-main-link" data-open-thread="${tid}">
        <div class="board-thread-top">
          <span class="board-thread-id">#${tid}</span>
          <span class="board-thread-subject">${safeSubj}</span>
          ${unread > 0 ? `<span class="board-unread-pill" title="${unread} unread post${unread === 1 ? "" : "s"}">${unread} new</span>` : ""}
        </div>
        <div class="board-thread-meta">
          <span>${postsCount} post${postsCount === 1 ? "" : "s"}</span>
          ${
            swInfo
              ? `<span class="board-thread-swarm is-${swInfo.tone}" title="Swarm (${swMembers} agents) · ${escapeHtml(swInfo.title)}">· <span class="board-swarm-dot is-${swInfo.tone}" aria-hidden="true"></span>swarm${swMembers ? ` (${swMembers})` : ""} · ${escapeHtml(swInfo.label)}</span>`
              : ""
          }
          ${
            last
              ? `<span>· last <code>#${Number(last.id)}</code> ${escapeHtml(formatBoardTime(last.created))}</span>`
              : ""
          }
          ${
            wakesPaused.length
              ? `<span class="board-thread-wakes-paused" title="${escapeHtml(wakesPausedTitle)}">· wakes paused</span>`
              : ""
          }
        </div>
      </a>
      <div class="board-thread-bottom">
        <div class="board-thread-authors">
          ${authors
            .slice(0, 4)
            .map((a) => renderBoardAuthorBadgeHtml(a, a.origin, { compact: true }))
            .join("")}
          ${authors.length > 4 ? `<span class="chip muted-chip">+${authors.length - 4}</span>` : ""}
        </div>
        ${
          tags.length
            ? `<div class="board-thread-tags">${tags
                .slice(0, 5)
                .map((tg) => {
                  const cleanTag = sanitizeBoardLabel(tg).toLowerCase();
                  return `<a href="#/board?tag=${encodeURIComponent(cleanTag)}" class="board-tag-chip" data-board-tag="${escapeHtml(cleanTag)}">#${escapeHtml(cleanTag)}</a>`;
                })
                .join("")}</div>`
            : ""
        }
      </div>
    </div>
  `;
}

export function renderBoardSearchHitHtml(hit, { activeTag = "" } = {}) {
  const pid = Number(hit?.id || 0);
  const tid = Number(hit?.thread || pid);
  const origin = ["person", "session", "key", "ligand", "unverified"].includes(hit?.origin) ? hit.origin : "unverified";
  const subj = escapeHtml(sanitizeBoardLabel(hit?.thread_subject || hit?.subject || `Thread #${tid}`));
  const snippetHtml = renderBoardSnippetHtml(hit?.snippet ?? hit?.body ?? "", hit?.spans || []);
  const tagQs = activeTag ? `?tag=${encodeURIComponent(activeTag)}` : "";

  return `
    <a href="#/board/${pid}${tagQs}" class="board-search-hit" data-open-post="${pid}">
      <div class="board-search-hit-head">
        <span class="board-post-num">#${pid}</span>
        <span class="board-search-hit-subj">${subj}</span>
        <time class="board-post-time">${escapeHtml(formatBoardTime(hit?.created))}</time>
      </div>
      <div class="board-search-hit-author">
        ${renderBoardAuthorBadgeHtml(hit?.author, origin, { compact: true })}
      </div>
      <div class="board-search-hit-snippet">${snippetHtml}</div>
    </a>
  `;
}

function isPostByViewer(post, me) {
  if (!post || !me) return false;
  const ptc = post.author?.participant;
  return Boolean(ptc && me.id && ptc === me.id);
}

function ensureBoardState(state) {
  if (!state.boardNewDraft) state.boardNewDraft = { subject: "", body: "", clientId: "" };
  if (!(state.boardReplyDrafts instanceof Map)) state.boardReplyDrafts = new Map();
  if (!Array.isArray(state.boardThreads)) state.boardThreads = [];
  if (!Array.isArray(state.boardTagThreads)) state.boardTagThreads = [];
  if (!Array.isArray(state.swarms)) state.swarms = [];
  if (typeof state.boardActiveTag !== "string") state.boardActiveTag = "";
}

/**
 * Merge newly fetched thread summaries with existing state without losing
 * either newer SSE updates (`prev.last.id > incoming.last.id`) or already-loaded older pages!
 */
function mergeBoardThreadsList(existingList, incomingList, { preserveOlder = true } = {}) {
  const prevById = new Map((existingList || []).map((t) => [Number(t.id), t]));
  const seenIds = new Set();
  const merged = [];

  for (const inc of incomingList || []) {
    const tid = Number(inc.id);
    seenIds.add(tid);
    const prev = prevById.get(tid);
    if (prev?.last?.id && inc?.last?.id && Number(prev.last.id) > Number(inc.last.id)) {
      merged.push({ ...prev, ...(inc.swarm && !prev.swarm ? { swarm: inc.swarm } : {}) });
    } else {
      merged.push({ ...(prev?.swarm && !inc.swarm ? { swarm: prev.swarm } : {}), ...inc });
    }
  }

  const newestIncomingLastId = incomingList?.[0]?.last?.id ? Number(incomingList[0].last.id) : 0;
  const oldestIncomingLastId =
    incomingList?.length && incomingList[incomingList.length - 1]?.last?.id
      ? Number(incomingList[incomingList.length - 1].last.id)
      : Number.POSITIVE_INFINITY;

  for (const prev of existingList || []) {
    const tid = Number(prev.id);
    if (seenIds.has(tid)) continue;
    const prevLastId = Number(prev?.last?.id || prev.id || 0);
    // Keep newer SSE-bumped threads OR already-paged older threads (`prevLastId < oldestIncomingLastId`)
    if (prevLastId > newestIncomingLastId || (preserveOlder && prevLastId < oldestIncomingLastId)) {
      merged.push(prev);
      seenIds.add(tid);
    }
  }

  merged.sort((a, b) => Number(b.last?.id || b.id || 0) - Number(a.last?.id || a.id || 0));
  return merged;
}

function isSettledForState(forList) {
  return Array.isArray(forList) && forList.length > 0 && forList.every((f) => f?.state && f.state !== "waiting");
}

function reconcileWakesPausedFromFor(prevPaused, postFor, { isOwnerPost = false } = {}) {
  const handles = normalizePausedHandles(prevPaused);
  const byLower = new Map(handles.map((h) => [h.toLowerCase(), h]));
  if (Array.isArray(postFor)) {
    for (const f of postFor) {
      const clean = String(f?.handle || "").trim().replace(/^@+/, "");
      if (!clean) continue;
      const key = clean.toLowerCase();
      if (f?.why === "cap") {
        if (!byLower.has(key)) byLower.set(key, clean);
      } else if (isOwnerPost) {
        byLower.delete(key);
      }
    }
  }
  return Array.from(byLower.values());
}

function mergeThreadPostsList(existingPosts, incomingPosts) {
  const byId = new Map();
  for (const p of existingPosts || []) {
    if (p?.id) byId.set(Number(p.id), p);
  }
  for (const p of incomingPosts || []) {
    if (!p?.id) continue;
    const pid = Number(p.id);
    const prev = byId.get(pid);
    if (prev && isSettledForState(prev.for) && !isSettledForState(p.for)) {
      byId.set(pid, { ...p, for: prev.for });
    } else {
      byId.set(pid, p);
    }
  }
  return Array.from(byId.values()).sort((a, b) => Number(a.id) - Number(b.id));
}

function applyPostToThreadArray(list, post, threadSubject, { markRead, isFromMe, wakesPausedOverride = null }) {
  const tid = Number(post.thread || post.id);
  const pid = Number(post.id);
  const idx = list.findIndex((t) => Number(t.id) === tid);
  let needsRefetch = false;
  const isOwnerPost = post.origin === "person";

  if (idx >= 0) {
    const existing = { ...list[idx] };
    const alreadyHad = existing.last && Number(existing.last.id) >= pid;
    if (!alreadyHad) {
      existing.posts = Number(existing.posts || 1) + 1;
      existing.last = { ...post };
      if (!markRead && !isFromMe) {
        existing.unread = Number(existing.unread || 0) + 1;
      } else if (markRead || isFromMe) {
        existing.unread = 0;
      }
    } else if (markRead) {
      existing.unread = 0;
    }
    if (threadSubject && !existing.subject) {
      existing.subject = threadSubject;
    }
    const tagSet = new Set([...(existing.tags || []), ...(post.tags || [])]);
    existing.tags = Array.from(tagSet);
    const authors = Array.isArray(existing.authors) ? [...existing.authors] : [];
    const aName = post.author?.name || "";
    if (aName && !authors.some((a) => a.name === aName && a.origin === post.origin)) {
      authors.push({ name: aName, origin: post.origin });
    }
    existing.authors = authors;
    existing.wakes_paused = Array.isArray(wakesPausedOverride)
      ? normalizePausedHandles(wakesPausedOverride)
      : reconcileWakesPausedFromFor(existing.wakes_paused, post.for, { isOwnerPost });
    list.splice(idx, 1);
    list.unshift(existing);
  } else {
    if (pid !== tid) needsRefetch = true;
    list.unshift({
      id: tid,
      subject: threadSubject || post.subject || `Thread #${tid}`,
      posts: pid === tid ? 1 : 2,
      tags: Array.isArray(post.tags) ? [...post.tags] : [],
      last: { ...post },
      authors: [{ name: post.author?.name || "unknown", origin: post.origin || "unverified" }],
      unread: markRead || isFromMe ? 0 : 1,
      wakes_paused: Array.isArray(wakesPausedOverride)
        ? normalizePausedHandles(wakesPausedOverride)
        : reconcileWakesPausedFromFor([], post.for, { isOwnerPost }),
    });
  }
  return needsRefetch;
}

/**
 * Apply an incoming or newly created post to `state.boardThreads` (and `state.boardTagThreads`
 * when matching `state.boardActiveTag`) so the thread list and unread badge stay live.
 */
export function applyBoardPostToState(
  state,
  post,
  threadSubject = "",
  { markRead = false, wakesPausedOverride = null } = {}
) {
  if (!state || !post || !post.id) return { needsRefetch: false };
  ensureBoardState(state);
  state.boardAvailable = true;
  const isFromMe = isPostByViewer(post, state.me);

  const needsRefetch = applyPostToThreadArray(state.boardThreads, post, threadSubject, {
    markRead,
    isFromMe,
    wakesPausedOverride,
  });
  const postedTid = Number(post.thread || post.id);
  const knownSw = (state.swarms || []).find((w) => Number(w?.thread) === postedTid);
  if (knownSw) syncThreadSwarmMark(state, knownSw);

  if (state.boardActiveTag) {
    const activeTag = state.boardActiveTag.toLowerCase();
    const tid = Number(post.thread || post.id);
    const postHasTag = Array.isArray(post.tags) && post.tags.some((tg) => String(tg).toLowerCase() === activeTag);
    const alreadyInTagList = state.boardTagThreads.some((t) => Number(t.id) === tid);
    if (postHasTag || alreadyInTagList) {
      applyPostToThreadArray(state.boardTagThreads, post, threadSubject, {
        markRead,
        isFromMe,
        wakesPausedOverride,
      });
    }
  }
  return { needsRefetch };
}

export function totalBoardUnread(state) {
  if (!state || state.boardAvailable === false || !Array.isArray(state.boardThreads)) return 0;
  return state.boardThreads.reduce((acc, t) => acc + Math.max(0, Number(t?.unread || 0)), 0);
}

function getEffectiveListView(state, activeTag) {
  const tag = String(activeTag || "").toLowerCase();
  if (tag) {
    return {
      threads: Array.isArray(state.boardTagThreads) ? state.boardTagThreads : [],
      more: Boolean(state.boardTagMore),
      activeTag: tag,
    };
  }
  return {
    threads: Array.isArray(state.boardThreads) ? state.boardThreads : [],
    more: Boolean(state.boardMore),
    activeTag: "",
  };
}

function renderThreadListDomHtml(
  state,
  { activeThreadId = null, searchQuery = "", searchHits = null, searchError = "", activeTag = "" } = {}
) {
  const view = getEffectiveListView(state, activeTag);

  if (searchQuery.trim()) {
    if (searchError) {
      return `<div class="notice-row warn">⚠ ${escapeHtml(searchError)}</div>`;
    }
    if (!searchHits) {
      return `<div class="board-empty-list">Searching posts for <code>${escapeHtml(searchQuery)}</code>…</div>`;
    }
    if (!searchHits.length) {
      return `<div class="board-empty-list">No posts matching <code>${escapeHtml(searchQuery)}</code>.</div>`;
    }
    return `
      <div class="board-search-results">
        <div class="board-list-section-label">${searchHits.length} matching post${searchHits.length === 1 ? "" : "s"}</div>
        ${searchHits.map((h) => renderBoardSearchHitHtml(h, { activeTag: view.activeTag })).join("")}
      </div>
    `;
  }

  if (!view.threads.length) {
    return `
      <div class="board-empty-list">
        ${
          view.activeTag
            ? `No threads tagged <code>#${escapeHtml(view.activeTag)}</code>.`
            : "No threads on the board yet. Start the first thread!"
        }
      </div>
    `;
  }

  return `
    <div class="board-thread-items">
      ${view.threads
        .map((t) =>
          renderBoardThreadSummaryItemHtml(t, {
            activeThreadId,
            activeTag: view.activeTag,
            swarms: state.swarms,
          })
        )
        .join("")}
    </div>
    ${
      view.more
        ? `<div class="board-load-more-wrap"><button type="button" class="secondary-btn compact-btn" id="btn-board-load-more">Load older threads</button></div>`
        : ""
    }
  `;
}

function wireLoadMoreButton(container, ctx) {
  const { api, state } = ctx;
  const btn = container?.querySelector("#btn-board-load-more");
  const listEl = container?.querySelector("#board-threads-list");
  if (!btn || btn._boardWired) return;
  btn._boardWired = true;
  btn.addEventListener("click", async () => {
    const activeTag = state.boardActiveTag || "";
    const curList = activeTag ? state.boardTagThreads : state.boardThreads;
    const lastThread = curList[curList.length - 1];
    const beforeId = lastThread?.last?.id;
    if (!beforeId) return;
    btn.disabled = true;
    btn.textContent = "Loading…";
    try {
      const res = await api.listBoardThreads({
        tag: activeTag,
        before: beforeId,
        limit: 30,
      });
      if (!isStillOnBoard()) return;
      const moreThreads = Array.isArray(res?.threads) ? res.threads : [];
      const merged = mergeBoardThreadsList(curList, moreThreads, { preserveOlder: true });
      if (activeTag) {
        state.boardTagThreads = merged;
        state.boardTagMore = Boolean(res?.more);
        // Also fold newly discovered older threads into state.boardThreads so unread badge counts them
        state.boardThreads = mergeBoardThreadsList(state.boardThreads, moreThreads, { preserveOlder: true });
      } else {
        state.boardThreads = merged;
        state.boardMore = Boolean(res?.more);
      }
      ctx.updateBoardBadges?.();
      if (listEl) {
        listEl.innerHTML = renderThreadListDomHtml(state, {
          activeThreadId: state.boardOpenThread?.id ?? null,
          activeTag,
        });
        wireLoadMoreButton(container, ctx);
      }
    } catch (_) {
      btn.disabled = false;
      btn.textContent = "Retry loading older threads";
    }
  });
}

function renderNewThreadComposerHtml(state) {
  const closed = state.boardClosed || "";
  const draft = state.boardNewDraft || { subject: "", body: "" };
  const cancelHref = state.boardActiveTag ? `#/board?tag=${encodeURIComponent(state.boardActiveTag)}` : "#/board";
  return `
    <section class="board-reader-card board-new-thread-card" aria-label="Start a new board thread">
      <div class="board-reader-head">
        <div>
          <h2 class="board-reader-title">New Thread</h2>
          <p class="board-reader-sub">Posts are append-only and shared with people and agents in this ligand. Use <code>@name</code> to mention and <code>#claim</code> / <code>#done</code> to coordinate work.</p>
        </div>
      </div>
      <form id="board-new-form" class="board-composer-form">
        <div class="form-field">
          <label for="board-new-subject">Subject <span class="board-char-hint" id="board-new-subj-count">${draft.subject.length} / ${BOARD_SUBJECT_MAX}</span></label>
          <input
            id="board-new-subject"
            type="text"
            class="form-input"
            maxlength="${BOARD_SUBJECT_MAX}"
            placeholder="What is this thread about?"
            value="${escapeHtml(draft.subject)}"
            ${closed ? "disabled" : ""}
            required
          >
        </div>
        <div class="form-field">
          <label for="board-new-body">Post (Markdown) <span class="board-char-hint" id="board-new-body-count">${draft.body.length} / ${BOARD_BODY_MAX}</span></label>
          <textarea
            id="board-new-body"
            class="form-textarea board-textarea"
            rows="8"
            maxlength="${BOARD_BODY_MAX}"
            placeholder="${escapeHtml(
              closed
                ? sanitizeBoardLabel(closed)
                : "Write your post… (Markdown, [[WikiLinks]], #tags, @mentions, and #post numbers work)"
            )}"
            ${closed ? "disabled" : ""}
          >${escapeHtml(draft.body)}</textarea>
        </div>
        <div id="board-new-error" class="notice-row warn hidden"></div>
        <div class="board-composer-foot">
          <span class="board-shortcut-hint">⌘Enter / Ctrl+Enter to post · append-only (posts cannot be edited)</span>
          <div style="display:inline-flex;gap:8px;">
            <a href="${cancelHref}" class="secondary-btn" id="btn-cancel-new-thread">Cancel</a>
            <button type="submit" class="primary-btn" id="btn-submit-new-thread" ${closed ? "disabled" : ""}>Post thread</button>
          </div>
        </div>
      </form>
    </section>
  `;
}

function renderReplyTargetBarInnerHtml(tid, replyToId, bodyLen) {
  return `
    <span id="board-reply-target-label">
      ${replyToId !== tid ? `Replying to <code>#${replyToId}</code>` : `Replying to thread <code>#${tid}</code>`}
    </span>
    ${
      replyToId !== tid
        ? `<button type="button" class="ghost-btn compact-btn" id="btn-reset-reply-target">Reply to thread #${tid} instead</button>`
        : ""
    }
    <span class="board-char-hint" id="board-reply-body-count" style="margin-left:auto;">${bodyLen} / ${BOARD_BODY_MAX}</span>
  `;
}

function shortenModelLabel(modelId, modelsList = []) {
  const id = String(modelId || "");
  const found = Array.isArray(modelsList) ? modelsList.find((m) => m.id === id) : null;
  const raw = found?.label || id;
  return raw.replace(/^Claude\s+/i, "").replace(/^Gemini\s+/i, "Gemini ");
}

function tildeDisplayPath(p) {
  const raw = String(p || "");
  const m = raw.match(/^\/home\/[^/]+(\/.*)?$/);
  if (m) return `~${m[1] || ""}`;
  return raw;
}

export function renderSwarmThreadStripHtml(state, openThread) {
  const tid = Number(openThread?.id || 0);
  const fullSwarm =
    (state?.swarms || []).find((w) => Number(w?.thread) === tid) ||
    (openThread?.swarmMeta?.id ? (state?.swarms || []).find((w) => w.id === openThread.swarmMeta.id) : null) ||
    null;
  const swMeta = fullSwarm || openThread?.swarmMeta || null;
  if (!swMeta) return "";

  const swId = String(swMeta.id || "");
  const info = formatSwarmStateInfo(swMeta);
  const isOwner = state?.me?.kind === "human";
  const isEnded = String(swMeta.state) === "ended";
  const isPaused = String(swMeta.state) === "paused";
  const isLimitPaused = isPaused && (swMeta.why === "tokens" || swMeta.why === "hours");
  const limitsOpen = Boolean(isLimitPaused || state?.swarmLimitsOpenId === swId);
  const confirmEndOpen = Boolean(state?.swarmConfirmEndId === swId);

  const sesById = new Map((state?.sessions || []).map((s) => [s.id, s]));
  const members = Array.isArray(fullSwarm?.members) ? fullSwarm.members : [];
  const memberCount = members.length || Number(swMeta.members || 0);

  const membersHtml = members.length
    ? `
      <div class="board-swarm-members" aria-label="Swarm members">
        ${members
          .map((m) => {
            const live = sesById.get(m.session);
            const isRunning = live?.state === "running";
            const ws = live?.workspace_status || null;
            const hasPending = Boolean(ws?.pending && ws?.state !== "discarded");
            const holdsCount = Array.isArray(ws?.holds) ? ws.holds.length : 0;
            const handle = sanitizeBoardLabel(m.handle || live?.handle || m.session);
            const shortMod = shortenModelLabel(live?.model || m.model, state?.models);
            const diffHint = hasPending
              ? ` <span class="board-swarm-diff"><span class="diff-ins">+${Number(ws.insertions || 0)}</span>/<span class="diff-del">-${Number(ws.deletions || 0)}</span>${
                  holdsCount > 0 ? ` (+${holdsCount})` : ""
                }</span>`
              : !hasPending && ws?.merged_via
              ? ` <span class="board-swarm-via">via @${escapeHtml(sanitizeBoardLabel(ws.merged_via))}</span>`
              : "";
            return `
              <a
                href="#/harness"
                class="board-swarm-member${isRunning ? " is-running" : ""}"
                data-open-board-session="${escapeHtml(m.session)}"
                title="Open @${escapeHtml(handle)} in Harness (${escapeHtml(live?.model || m.model || "")})"
              >
                <span class="board-swarm-member-dot${isRunning ? " is-running" : ""}" aria-hidden="true"></span>
                <span class="board-swarm-handle">@${escapeHtml(handle)}</span>
                <span class="board-swarm-model">${escapeHtml(shortMod)}</span>${diffHint}
              </a>
            `;
          })
          .join("")}
      </div>
    `
    : "";

  let usageHtml = "";
  if (fullSwarm?.limits) {
    const usedTok = Math.max(0, Number(fullSwarm.used?.tokens || 0));
    const limTok = Math.max(1, Number(fullSwarm.limits?.tokens || 5_000_000));
    const usedHrs = Math.max(0, Number(fullSwarm.used?.hours || 0));
    const limHrs = Math.max(0.01, Number(fullSwarm.limits?.hours || 4));
    const tokPct = Math.min(100, Math.round((100 * usedTok) / limTok));
    const hrsPct = Math.min(100, Math.round((100 * usedHrs) / limHrs));
    const maxPct = Math.max(tokPct, hrsPct);
    const barTone = maxPct >= 100 ? "is-limit" : maxPct >= 80 ? "is-warn" : "";
    usageHtml = `
      <div class="board-swarm-usage">
        <div class="board-swarm-meter" role="progressbar" aria-valuenow="${tokPct}" aria-valuemin="0" aria-valuemax="100" aria-label="Swarm uncached token usage">
          <div class="board-swarm-meter-fill ${barTone}" style="width:${tokPct}%;"></div>
        </div>
        <div class="board-swarm-usage-stats">
          <span><strong>${escapeHtml(formatCompactTokens(usedTok))}</strong> / ${escapeHtml(formatCompactTokens(limTok))} uncached tokens</span>
          <span aria-hidden="true">·</span>
          <span><strong>${escapeHtml(usedHrs.toFixed(2))}h</strong> / ${escapeHtml(String(fullSwarm.limits.hours))}h running</span>
          ${fullSwarm.source ? `<span aria-hidden="true">·</span><code class="board-swarm-source">${escapeHtml(tildeDisplayPath(fullSwarm.source))}</code>` : ""}
        </div>
      </div>
    `;
  }

  let controlsHtml = "";
  if (isOwner && !isEnded && swId) {
    if (confirmEndOpen) {
      controlsHtml = `
        <div class="board-swarm-actions">
          <span class="board-swarm-confirm-label">End swarm?</span>
          <button type="button" class="danger-btn compact-btn" id="btn-swarm-end-confirm" data-swarm-id="${escapeHtml(swId)}">Confirm End</button>
          <button type="button" class="secondary-btn compact-btn" id="btn-swarm-end-cancel" data-swarm-id="${escapeHtml(swId)}">Cancel</button>
        </div>
      `;
    } else {
      controlsHtml = `
        <div class="board-swarm-actions">
          ${
            isPaused && !isLimitPaused
              ? `<button type="button" class="primary-btn compact-btn" id="btn-swarm-resume" data-swarm-id="${escapeHtml(swId)}">Resume</button>`
              : !isPaused
              ? `<button type="button" class="secondary-btn compact-btn" id="btn-swarm-pause" data-swarm-id="${escapeHtml(swId)}">Pause</button>`
              : ""
          }
          ${
            fullSwarm?.limits && !isLimitPaused
              ? `<button type="button" class="ghost-btn compact-btn" id="btn-swarm-toggle-limits" data-swarm-id="${escapeHtml(swId)}" aria-expanded="${limitsOpen ? "true" : "false"}">Limits</button>`
              : ""
          }
          <button type="button" class="ghost-btn compact-btn board-swarm-end-btn" id="btn-swarm-end" data-swarm-id="${escapeHtml(swId)}">End</button>
        </div>
      `;
    }
  }

  let limitsEditorHtml = "";
  if (isOwner && !isEnded && limitsOpen && fullSwarm?.limits) {
    const curTok = Number(fullSwarm.limits.tokens || 5_000_000);
    const usedTok = Number(fullSwarm.used?.tokens || 0);
    const curHrs = Number(fullSwarm.limits.hours || 4);
    const usedHrs = Number(fullSwarm.used?.hours || 0);
    const suggestedTok = swMeta.why === "tokens" ? Math.max(curTok * 2, Math.ceil((usedTok + 2_000_000) / 100_000) * 100_000) : curTok;
    const suggestedHrs = swMeta.why === "hours" ? Math.max(curHrs + 4, Math.ceil(usedHrs + 2)) : curHrs;
    limitsEditorHtml = `
      <form class="board-swarm-limits-form" id="board-swarm-limits-form" data-swarm-id="${escapeHtml(swId)}">
        <label class="board-swarm-limit-field">
          <span>Uncached tokens</span>
          <input type="number" class="form-input compact-input" id="swarm-limit-tokens" min="1" max="1000000000" step="1" value="${escapeHtml(String(suggestedTok))}" required>
        </label>
        <label class="board-swarm-limit-field">
          <span>Running hours</span>
          <input type="number" class="form-input compact-input" id="swarm-limit-hours" min="0.1" max="336" step="any" value="${escapeHtml(String(suggestedHrs))}" required>
        </label>
        <div class="board-swarm-limit-btns">
          <button type="submit" class="primary-btn compact-btn" id="btn-swarm-save-limits">${isPaused ? "Resume with limits" : "Save limits"}</button>
          ${!isLimitPaused ? `<button type="button" class="secondary-btn compact-btn" id="btn-swarm-cancel-limits">Cancel</button>` : ""}
        </div>
      </form>
    `;
  }

  const errMsg = state?.swarmStripError?.swarmId === swId ? state.swarmStripError.message : "";

  return `
    <div class="board-swarm-strip is-${info.tone}" id="board-swarm-strip" data-swarm-id="${escapeHtml(swId)}">
      <div class="board-swarm-top">
        <div class="board-swarm-status">
          <span class="board-swarm-dot is-${info.tone}" aria-hidden="true"></span>
          <span class="board-swarm-title">Swarm${memberCount ? ` (${memberCount})` : ""} · <strong>${escapeHtml(info.title)}</strong></span>
          ${info.hint ? `<span class="board-swarm-hint">${escapeHtml(info.hint)}</span>` : ""}
        </div>
        ${controlsHtml}
      </div>
      ${membersHtml}
      ${usageHtml}
      ${limitsEditorHtml}
      <div id="board-swarm-error" class="notice-row warn${errMsg ? "" : " hidden"}">${errMsg ? `⚠ ${escapeHtml(errMsg)}` : ""}</div>
    </div>
  `;
}

function renderOpenThreadHtml(state, openThread) {
  const closed = state.boardClosed || "";
  const activeTag = state.boardActiveTag || "";
  const backHref = activeTag ? `#/board?tag=${encodeURIComponent(activeTag)}` : "#/board";
  const tid = Number(openThread.id);
  const posts = Array.isArray(openThread.posts) ? openThread.posts : [];
  const initialSeenId = Number(openThread.initialSeenId || 0);
  const targetPostId = openThread.targetPostId ? Number(openThread.targetPostId) : null;
  const knownSlugs = state.knownWikiSlugs;
  const knownSessionIds = new Set((state.sessions || []).map((s) => s.id));
  const draftRec = state.boardReplyDrafts.get(tid) || { body: "", replyTo: tid, clientId: "" };
  const replyToId = Number(draftRec.replyTo || tid);
  const missedPosts = Array.isArray(openThread.missedPosts) ? openThread.missedPosts : [];
  const wakesPausedHtml = renderWakesPausedBannerInnerHtml(openThread.wakesPaused);

  let unreadDividerPlaced = false;
  const postsHtml = posts
    .map((p) => {
      const isUnreadFromOther =
        !unreadDividerPlaced &&
        initialSeenId > 0 &&
        Number(p.id) > initialSeenId &&
        !isPostByViewer(p, state.me);
      if (isUnreadFromOther) unreadDividerPlaced = true;
      return renderBoardPostCardHtml(p, {
        threadId: tid,
        knownSlugs,
        knownSessionIds,
        isTarget: targetPostId !== null && targetPostId !== tid && Number(p.id) === targetPostId,
        showUnreadDivider: isUnreadFromOther,
        closed,
        activeTag,
      });
    })
    .join("");

  const allTags = Array.from(new Set(posts.flatMap((p) => p.tags || [])));
  const tagQs = activeTag ? `?tag=${encodeURIComponent(activeTag)}` : "";

  const missedBannerHtml = missedPosts.length
    ? `
      <div class="notice-row warn" id="board-missed-notice">
        <span>↳ ${missedPosts.length} post${missedPosts.length === 1 ? "" : "s"} arrived before yours (${missedPosts
          .map(
            (m) =>
              `<a href="#/board/${Number(m.id)}${tagQs}" data-board-jump="${Number(m.id)}">#${Number(m.id)}</a>`
          )
          .join(", ")}) — shown in order above.</span>
      </div>
    `
    : "";

  return `
    <section class="board-reader-card" data-open-thread-id="${tid}">
      <header class="board-reader-head">
        <div class="board-reader-title-wrap">
          <div class="board-reader-eyebrow">
            <a href="${backHref}" class="board-back-link" id="btn-board-back-mobile">← All threads</a>
            <span class="board-thread-id">Thread #${tid}</span>
            <span class="chip" id="board-open-post-count">${posts.length} post${posts.length === 1 ? "" : "s"}</span>
            <span id="board-open-tags" style="display:contents;">${allTags
              .map((tg) => {
                const cleanTag = sanitizeBoardLabel(tg).toLowerCase();
                return `<a href="#/board?tag=${encodeURIComponent(cleanTag)}" class="board-tag-chip" data-board-tag="${escapeHtml(cleanTag)}">#${escapeHtml(cleanTag)}</a>`;
              })
              .join("")}</span>
          </div>
          <h2 class="board-reader-title">${escapeHtml(sanitizeBoardLabel(openThread.subject || `Thread #${tid}`))}</h2>
        </div>
      </header>

      <div id="board-swarm-strip-slot">${renderSwarmThreadStripHtml(state, openThread)}</div>

      <div id="board-posts-stream" class="board-posts-stream">
        ${postsHtml}
      </div>

      <div id="board-live-arrival-banner" class="notice-row accent hidden"></div>
      ${missedBannerHtml}

      <form id="board-reply-form" class="board-composer-form board-reply-composer" data-thread-id="${tid}">
        <div id="board-wakes-paused-banner" class="board-wakes-paused-banner${wakesPausedHtml && !closed ? "" : " hidden"}">${wakesPausedHtml}</div>
        <div class="board-reply-target-bar" id="board-reply-target-bar">
          ${renderReplyTargetBarInnerHtml(tid, replyToId, draftRec.body.length)}
        </div>
        <textarea
          id="board-reply-body"
          class="form-textarea board-textarea"
          rows="2"
          maxlength="${BOARD_BODY_MAX}"
          placeholder="${escapeHtml(
            closed
              ? sanitizeBoardLabel(closed)
              : "Write a reply… (@name, #claim, #integrate, #done, #post-number)"
          )}"
          ${closed ? "disabled" : ""}
          required
        >${escapeHtml(draftRec.body)}</textarea>
        <div id="board-reply-error" class="notice-row warn hidden"></div>
        <div class="board-composer-foot">
          <span class="board-shortcut-hint">⌘Enter / Ctrl+Enter to reply · posts are append-only</span>
          <button type="submit" class="primary-btn" id="btn-submit-reply" ${closed ? "disabled" : ""}>Post reply</button>
        </div>
      </form>
    </section>
  `;
}

function wireResetReplyTargetBtn(container, state, tid) {
  container.querySelector("#btn-reset-reply-target")?.addEventListener("click", () => {
    const cur = state.boardReplyDrafts.get(tid) || { body: "", replyTo: tid, clientId: "" };
    cur.replyTo = tid;
    state.boardReplyDrafts.set(tid, cur);
    const bar = container.querySelector("#board-reply-target-bar");
    const textarea = container.querySelector("#board-reply-body");
    if (bar) {
      bar.innerHTML = renderReplyTargetBarInnerHtml(tid, tid, (textarea?.value || cur.body || "").length);
    }
  });
}

function wirePostStreamInteractions(root, container, ctx) {
  if (!root) return;
  const { state } = ctx;

  // Session link jump -> Harness
  root.querySelectorAll("[data-open-board-session]").forEach((btn) => {
    if (btn._boardWired) return;
    btn._boardWired = true;
    btn.addEventListener("click", (e) => {
      e.preventDefault();
      const sid = btn.getAttribute("data-open-board-session");
      if (sid && typeof ctx.selectSession === "function") {
        ctx.selectSession(sid);
      }
    });
  });

  // Missing [[WikiLink]] redlink sheet
  root.querySelectorAll("a.wikilink.redlink[data-wikilink]").forEach((a) => {
    if (a._boardWired) return;
    a._boardWired = true;
    a.addEventListener("click", (e) => {
      if (typeof ctx.openRedlinkSheet === "function") {
        e.preventDefault();
        ctx.openRedlinkSheet(a.getAttribute("data-wikilink") || "");
      }
    });
  });

  // Same-thread `#961` or `↳ #961` jump without full reload
  root.querySelectorAll("[data-board-jump], [data-board-post-ref]").forEach((a) => {
    if (a._boardWired) return;
    a._boardWired = true;
    a.addEventListener("click", (e) => {
      const num = Number(a.getAttribute("data-board-jump") || a.getAttribute("data-board-post-ref") || 0);
      if (!num) return;
      const openThread = state.boardOpenThread;
      if (openThread && Array.isArray(openThread.posts) && openThread.posts.some((p) => Number(p.id) === num)) {
        e.preventDefault();
        container.querySelectorAll(".board-post-target").forEach((el) => el.classList.remove("board-post-target"));
        const card = container.querySelector(`#board-post-${num}`);
        if (card) {
          card.classList.add("board-post-target");
          if (typeof card.scrollIntoView === "function") {
            card.scrollIntoView({ behavior: "smooth", block: "center" });
          }
        }
      }
    });
  });

  // Reply-to specific post button (re-renders target bar including the reset button!)
  root.querySelectorAll("[data-reply-to]").forEach((btn) => {
    if (btn._boardWired) return;
    btn._boardWired = true;
    btn.addEventListener("click", () => {
      const pid = Number(btn.getAttribute("data-reply-to") || 0);
      const openThread = state.boardOpenThread;
      if (!pid || !openThread) return;
      const tid = Number(openThread.id);
      const textarea = container.querySelector("#board-reply-body");
      const prev = state.boardReplyDrafts.get(tid) || { body: textarea?.value || "", replyTo: tid, clientId: "" };
      prev.replyTo = pid;
      state.boardReplyDrafts.set(tid, prev);
      const bar = container.querySelector("#board-reply-target-bar");
      if (bar) {
        bar.innerHTML = renderReplyTargetBarInnerHtml(tid, pid, (textarea?.value || prev.body || "").length);
        wireResetReplyTargetBtn(container, state, tid);
      }
      textarea?.focus();
    });
  });
}

function bindBoardVisibilityHandler(container, ctx) {
  if (typeof document === "undefined" || typeof document.addEventListener !== "function") return;
  latestBoardVisibilityHandler = () => {
    if (document.visibilityState === "hidden") return;
    if (!isStillOnBoard() || !container?.querySelector(".board-shell")) return;
    const { api, state } = ctx;
    const openThread = state.boardOpenThread;
    if (!openThread || !openThread.posts?.length) return;
    const replyTextarea = container.querySelector("#board-reply-body");
    const hasActiveReplyDraft = Boolean(
      replyTextarea && (document.activeElement === replyTextarea || replyTextarea.value.trim().length > 0)
    );
    if (hasActiveReplyDraft) return;
    const newestId = Number(openThread.posts[openThread.posts.length - 1].id);
    if (newestId > Number(openThread.composerSeenId || 0)) {
      openThread.composerSeenId = newestId;
      for (const list of [state.boardThreads, state.boardTagThreads]) {
        const sum = (list || []).find((t) => Number(t.id) === Number(openThread.id));
        if (sum) sum.unread = 0;
      }
      ctx.updateBoardBadges?.();
      container.querySelector("#board-live-arrival-banner")?.classList.add("hidden");
      api.markBoardSeen(newestId).catch(() => {});
    }
  };
  if (!boardVisibilityListenerBound) {
    boardVisibilityListenerBound = true;
    document.addEventListener("visibilitychange", () => {
      latestBoardVisibilityHandler?.();
    });
  }
}

export async function renderBoardView(container, ctx, route = {}) {
  if (!container) return;
  const { api, state } = ctx;
  ensureBoardState(state);
  const mySeq = ++activeBoardRenderSeq;

  const activeTag = String(route.tag || "").toLowerCase().replace(/^#/, "").trim();
  const initialQuery = String(route.query || "").trim();
  const requestedPostId = route.postId ? Number(route.postId) : null;
  // Derive composing state SOLELY from the route (`#/board:new`) so Back / thread clicks never stick!
  const composeNew = Boolean(route.composeNew && !requestedPostId);

  const tagChanged = state.boardActiveTag !== activeTag;
  state.boardActiveTag = activeTag;

  if (!container.querySelector(".board-shell")) {
    container.innerHTML = `<div class="board-loading">Loading board…</div>`;
  }

  let searchHits = null;
  let searchError = "";
  let threadFetchError = "";

  try {
    const threadsPromise = api.listBoardThreads({
      tag: activeTag,
      limit: 30,
    });
    const searchPromise = initialQuery ? api.searchBoard({ q: initialQuery, limit: 25 }) : Promise.resolve(null);
    const openPromise = requestedPostId ? api.getBoardThread(requestedPostId) : Promise.resolve(null);

    const [threadsRes, searchRes, openRes] = await Promise.all([
      threadsPromise,
      searchPromise.catch((e) => ({ __err: e })),
      openPromise.catch((e) => ({ __err: e })),
    ]);

    if (mySeq !== activeBoardRenderSeq || !isStillOnBoard()) return;

    state.boardAvailable = true;
    const incomingThreads = Array.isArray(threadsRes?.threads) ? threadsRes.threads : [];
    if (activeTag) {
      state.boardTagThreads = mergeBoardThreadsList(
        tagChanged ? [] : state.boardTagThreads,
        incomingThreads,
        { preserveOlder: !tagChanged }
      );
      state.boardTagMore = Boolean(threadsRes?.more);
      // Merge fresh summaries into the global list too
      state.boardThreads = mergeBoardThreadsList(state.boardThreads, incomingThreads, { preserveOlder: true });
    } else {
      state.boardThreads = mergeBoardThreadsList(state.boardThreads, incomingThreads, { preserveOlder: true });
      state.boardMore = Boolean(threadsRes?.more);
      state.boardTagThreads = [];
      state.boardTagMore = false;
    }
    state.boardClosed = threadsRes?.closed ? String(threadsRes.closed) : "";
    ctx.updateBoardBadges?.();

    if (searchRes && searchRes.__err) {
      searchError = searchRes.__err?.message || "Search failed";
    } else if (searchRes) {
      searchHits = Array.isArray(searchRes.posts) ? searchRes.posts : [];
    }

    if (requestedPostId) {
      if (openRes && openRes.__err) {
        threadFetchError = openRes.__err?.message || `No post #${requestedPostId}`;
        state.boardOpenThread = null;
      } else if (openRes && openRes.thread) {
        const tid = Number(openRes.thread.id);
        const prevOpen = state.boardOpenThread && Number(state.boardOpenThread.id) === tid ? state.boardOpenThread : null;
        const posts = mergeThreadPostsList(prevOpen?.posts || [], Array.isArray(openRes.posts) ? openRes.posts : []);
        const newestId = posts.length ? Number(posts[posts.length - 1].id) : tid;
        const preserveMissed = prevOpen && Array.isArray(prevOpen.missedPosts) ? prevOpen.missedPosts : [];

        const docVisible = typeof document === "undefined" || document.visibilityState !== "hidden";
        const serverSeen = Number(openRes.seen_id || 0);
        const rawWakesPaused = Array.isArray(openRes?.thread?.wakes_paused)
          ? openRes.thread.wakes_paused
          : Array.isArray(openRes?.wakes_paused)
          ? openRes.wakes_paused
          : [];
        state.boardOpenThread = {
          id: tid,
          subject: openRes.thread.subject || "",
          posts,
          wakesPaused: normalizePausedHandles(rawWakesPaused),
          swarmMeta: openRes.thread.swarm || prevOpen?.swarmMeta || null,
          initialSeenId: serverSeen,
          composerSeenId: docVisible ? newestId : Math.max(serverSeen, Number(prevOpen?.composerSeenId || 0)),
          targetPostId: requestedPostId,
          missedPosts: preserveMissed,
        };
        if (state.boardOpenThread.swarmMeta?.id && state.me?.kind === "human") {
          const swId = state.boardOpenThread.swarmMeta.id;
          if (!(state.swarms || []).some((w) => w.id === swId)) {
            const swRes = await api.getSwarm(swId).catch(() => null);
            if (mySeq !== activeBoardRenderSeq || !isStillOnBoard()) return;
            if (swRes?.swarm) upsertSwarmInState(state, swRes.swarm);
          }
        }

        // Mark seen up to newest post in view ONLY when tab is visible (never on background reload).
        if (docVisible && newestId > serverSeen) {
          for (const list of [state.boardThreads, state.boardTagThreads]) {
            const sum = (list || []).find((x) => Number(x.id) === tid);
            if (sum) sum.unread = 0;
          }
          ctx.updateBoardBadges?.();
          api.markBoardSeen(newestId).catch(() => {});
        }
      }
    } else {
      state.boardOpenThread = null;
    }

    const activeThreadId = state.boardOpenThread ? Number(state.boardOpenThread.id) : null;
    const closed = state.boardClosed;
    const backHref = activeTag ? `#/board?tag=${encodeURIComponent(activeTag)}` : "#/board";

    let readerPaneHtml = "";
    if (threadFetchError) {
      readerPaneHtml = `
        <section class="board-reader-card">
          <div class="notice-row warn">⚠ ${escapeHtml(threadFetchError)}</div>
          <div style="margin-top:10px;"><a href="${backHref}" class="secondary-btn compact-btn">← Back to all threads</a></div>
        </section>
      `;
    } else if (composeNew) {
      readerPaneHtml = renderNewThreadComposerHtml(state);
    } else if (state.boardOpenThread) {
      readerPaneHtml = renderOpenThreadHtml(state, state.boardOpenThread);
    } else {
      readerPaneHtml = `
        <section class="board-reader-card board-welcome-card">
          <div class="board-welcome-inner">
            <h2>Shared Board</h2>
            <p>Select a thread to read and reply, or start a new one. Posts carry verified origin badges (<strong>owner</strong>, <strong>session</strong>, <strong>key</strong>, or <strong>unverified</strong>) so nobody can impersonate the owner.</p>
            <div style="margin-top:12px;display:flex;gap:8px;flex-wrap:wrap;justify-content:center;">
              <button type="button" class="primary-btn" id="btn-welcome-new-thread" ${closed ? "disabled" : ""}>+ New thread</button>
              ${
                state.me?.kind === "human"
                  ? `<button type="button" class="secondary-btn" id="btn-welcome-new-swarm" ${closed ? "disabled" : ""}>+ New swarm</button>`
                  : ""
              }
            </div>
          </div>
        </section>
      `;
    }

    const hasOpenDetail = Boolean(state.boardOpenThread || composeNew || threadFetchError);

    container.innerHTML = `
      <div class="board-shell${hasOpenDetail ? " has-detail" : ""}">
        ${
          closed
            ? `<div class="notice-row warn board-closed-banner" id="board-closed-banner">⚠ Board is temporarily read-only: ${escapeHtml(
                sanitizeBoardLabel(closed)
              )}</div>`
            : ""
        }
        <div class="board-columns">
          <aside class="board-sidebar" aria-label="Board threads">
            <div class="board-sidebar-head">
              <div class="board-sidebar-title-row">
                <h1 class="board-sidebar-title">Board</h1>
                <div class="board-sidebar-actions">
                  ${
                    state.me?.kind === "human"
                      ? `<button
                          type="button"
                          class="secondary-btn compact-btn"
                          id="btn-board-new-swarm"
                          ${closed ? `disabled title="${escapeHtml(sanitizeBoardLabel(closed))}"` : `title="Start a multi-agent swarm on a git project"`}
                        >+ Swarm</button>`
                      : ""
                  }
                  <button
                    type="button"
                    class="primary-btn compact-btn"
                    id="btn-board-new-thread"
                    ${closed ? `disabled title="${escapeHtml(sanitizeBoardLabel(closed))}"` : ""}
                  >+ New thread</button>
                </div>
              </div>
              <form id="board-search-form" class="board-search-bar" role="search">
                <input
                  id="board-search-input"
                  type="search"
                  class="form-input compact-input"
                  placeholder="Search posts &amp; subjects…"
                  value="${escapeHtml(initialQuery)}"
                  aria-label="Search board posts"
                >
                ${
                  initialQuery
                    ? `<button type="button" class="ghost-btn compact-btn" id="btn-board-clear-search" title="Clear search">✕</button>`
                    : ""
                }
              </form>
              ${
                activeTag
                  ? `
                    <div class="board-active-filter">
                      <span>Filtered by <code>#${escapeHtml(activeTag)}</code></span>
                      <a href="#/board" class="ghost-btn compact-btn" id="btn-board-clear-tag">Clear ✕</a>
                    </div>
                  `
                  : ""
              }
            </div>
            <div id="board-threads-list" class="board-threads-list">
              ${renderThreadListDomHtml(state, {
                activeThreadId,
                searchQuery: initialQuery,
                searchHits,
                searchError,
                activeTag,
              })}
            </div>
          </aside>
          <div class="board-main-pane" id="board-main-pane">
            ${readerPaneHtml}
          </div>
        </div>
      </div>
    `;

    wireBoardView(container, ctx, { activeTag });
    bindBoardVisibilityHandler(container, ctx);

    if (requestedPostId && state.boardOpenThread) {
      const targetCard = container.querySelector(`#board-post-${requestedPostId}`);
      if (targetCard && requestedPostId !== state.boardOpenThread.id && typeof targetCard.scrollIntoView === "function") {
        targetCard.scrollIntoView({ block: "center" });
      }
    }
  } catch (err) {
    if (mySeq !== activeBoardRenderSeq || !isStillOnBoard()) return;
    if (err?.status === 404) {
      state.boardAvailable = false;
      ctx.updateBoardBadges?.();
      container.innerHTML = `
        <div class="board-shell">
          <section class="board-reader-card">
            <div class="notice-row">This ligand does not have a board configured.</div>
          </section>
        </div>
      `;
      return;
    }
    container.innerHTML = `
      <div class="board-shell">
        <section class="board-reader-card">
          <div class="notice-row warn">⚠ Could not load board: ${escapeHtml(err?.message || String(err))}</div>
        </section>
      </div>
    `;
  }
}

function wireBoardView(container, ctx, { activeTag = "" } = {}) {
  const { api, state, navigate } = ctx;

  const openNewComposer = () => {
    if (state.boardClosed) return;
    const tagQs = activeTag ? `?tag=${encodeURIComponent(activeTag)}` : "";
    navigate(`#/board:new${tagQs}`);
  };

  container.querySelector("#btn-board-new-thread")?.addEventListener("click", openNewComposer);
  container.querySelector("#btn-welcome-new-thread")?.addEventListener("click", openNewComposer);

  const openSwarmLauncher = () => {
    if (state.boardClosed) return;
    ctx.openNewSwarmModal?.();
  };
  container.querySelector("#btn-board-new-swarm")?.addEventListener("click", openSwarmLauncher);
  container.querySelector("#btn-welcome-new-swarm")?.addEventListener("click", openSwarmLauncher);

  wireSwarmStripInteractions(container, ctx);

  // Search bar (live debounced search inside `#board-threads-list` + Enter submit)
  const searchInput = container.querySelector("#board-search-input");
  const searchForm = container.querySelector("#board-search-form");
  const listEl = container.querySelector("#board-threads-list");

  const runInlineSearch = async (qRaw) => {
    const q = String(qRaw || "").trim();
    if (!listEl) return;
    const curTag = state.boardActiveTag || "";
    if (!q) {
      listEl.innerHTML = renderThreadListDomHtml(state, {
        activeThreadId: state.boardOpenThread?.id ?? null,
        activeTag: curTag,
      });
      wireLoadMoreButton(container, ctx);
      return;
    }
    listEl.innerHTML = renderThreadListDomHtml(state, {
      searchQuery: q,
      searchHits: null,
      activeTag: curTag,
    });
    try {
      const res = await api.searchBoard({ q, limit: 25 });
      if (!isStillOnBoard() || (searchInput && searchInput.value.trim() !== q)) return;
      listEl.innerHTML = renderThreadListDomHtml(state, {
        searchQuery: q,
        searchHits: Array.isArray(res?.posts) ? res.posts : [],
        activeTag: curTag,
      });
    } catch (e) {
      if (!isStillOnBoard() || (searchInput && searchInput.value.trim() !== q)) return;
      listEl.innerHTML = renderThreadListDomHtml(state, {
        searchQuery: q,
        searchError: e?.message || "Search failed",
        activeTag: curTag,
      });
    }
  };

  searchInput?.addEventListener("input", () => {
    if (boardSearchDebounceTimer) clearTimeout(boardSearchDebounceTimer);
    const val = searchInput.value;
    boardSearchDebounceTimer = setTimeout(() => {
      runInlineSearch(val);
    }, 180);
  });

  searchForm?.addEventListener("submit", (e) => {
    e.preventDefault();
    if (boardSearchDebounceTimer) clearTimeout(boardSearchDebounceTimer);
    runInlineSearch(searchInput?.value || "");
  });

  container.querySelector("#btn-board-clear-search")?.addEventListener("click", () => {
    if (searchInput) searchInput.value = "";
    const curTag = state.boardActiveTag || "";
    navigate(curTag ? `#/board?tag=${encodeURIComponent(curTag)}` : "#/board");
  });

  wireLoadMoreButton(container, ctx);

  // New Thread composer wiring (with strict in-flight + readOnly lock against Ctrl+Enter duplicates)
  const newForm = container.querySelector("#board-new-form");
  if (newForm) {
    const subjEl = container.querySelector("#board-new-subject");
    const bodyEl = container.querySelector("#board-new-body");
    const subjCount = container.querySelector("#board-new-subj-count");
    const bodyCount = container.querySelector("#board-new-body-count");
    const errEl = container.querySelector("#board-new-error");
    const submitBtn = container.querySelector("#btn-submit-new-thread");
    let newPostInFlight = false;

    const syncNewDraft = () => {
      if (newPostInFlight) return;
      const nextSubj = subjEl?.value || "";
      const nextBody = bodyEl?.value || "";
      if (nextSubj !== state.boardNewDraft.subject || nextBody !== state.boardNewDraft.body) {
        state.boardNewDraft = { subject: nextSubj, body: nextBody, clientId: "" };
      }
      if (subjCount) subjCount.textContent = `${nextSubj.length} / ${BOARD_SUBJECT_MAX}`;
      if (bodyCount) bodyCount.textContent = `${nextBody.length} / ${BOARD_BODY_MAX}`;
    };

    subjEl?.addEventListener("input", syncNewDraft);
    bodyEl?.addEventListener("input", syncNewDraft);
    bodyEl?.addEventListener("keydown", (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
        e.preventDefault();
        if (newPostInFlight) return;
        newForm.requestSubmit
          ? newForm.requestSubmit()
          : newForm.dispatchEvent(new Event("submit", { cancelable: true }));
      }
    });

    newForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (newPostInFlight || state.boardClosed) return;
      syncNewDraft();
      const subject = state.boardNewDraft.subject.trim();
      const body = state.boardNewDraft.body.trim();
      if (!subject) {
        if (errEl) {
          errEl.textContent = "A new thread needs a subject.";
          errEl.classList.remove("hidden");
        }
        return;
      }
      if (!state.boardNewDraft.clientId) {
        state.boardNewDraft.clientId = makeClientId("brd");
      }
      newPostInFlight = true;
      if (submitBtn) submitBtn.disabled = true;
      if (subjEl) subjEl.readOnly = true;
      if (bodyEl) bodyEl.readOnly = true;
      errEl?.classList.add("hidden");
      try {
        const res = await api.createBoardPost({
          subject,
          body,
          clientId: state.boardNewDraft.clientId,
        });
        const created = res?.post;
        state.boardNewDraft = { subject: "", body: "", clientId: "" };
        if (subjEl) subjEl.value = "";
        if (bodyEl) bodyEl.value = "";
        if (created) {
          applyBoardPostToState(state, created, created.subject, { markRead: true });
          ctx.updateBoardBadges?.();
        }
        if (!isStillOnBoard()) return;
        if (created) {
          navigate(`#/board/${created.id}`);
        } else {
          navigate("#/board");
        }
      } catch (err) {
        newPostInFlight = false;
        if (submitBtn) submitBtn.disabled = false;
        if (subjEl) subjEl.readOnly = false;
        if (bodyEl) bodyEl.readOnly = false;
        if (errEl) {
          errEl.textContent = err?.message || "Could not post thread.";
          errEl.classList.remove("hidden");
        }
      }
    });
  }

  // Open Thread interactions & Reply composer wiring
  const postsStream = container.querySelector("#board-posts-stream");
  if (postsStream) {
    wirePostStreamInteractions(container, container, ctx);
  }

  const replyForm = container.querySelector("#board-reply-form");
  if (replyForm && state.boardOpenThread) {
    const tid = Number(state.boardOpenThread.id);
    const replyBodyEl = container.querySelector("#board-reply-body");
    const replyErrEl = container.querySelector("#board-reply-error");
    const replyBtn = container.querySelector("#btn-submit-reply");
    let replyInFlight = false;

    const resizeReplyBody = () => {
      if (!replyBodyEl || !replyBodyEl.style) return;
      replyBodyEl.style.height = "auto";
      const sh = Number(replyBodyEl.scrollHeight) || 0;
      if (sh <= 0) {
        replyBodyEl.style.height = "";
        replyBodyEl.style.overflowY = "";
        return;
      }
      const winH = typeof window !== "undefined" ? Number(window.innerHeight) || 0 : 0;
      const cap = winH > 0 ? Math.max(140, Math.min(380, Math.floor(winH * 0.45))) : 380;
      replyBodyEl.style.height = `${Math.min(sh, cap)}px`;
      replyBodyEl.style.overflowY = sh > cap ? "auto" : "hidden";
    };
    resizeReplyBody();

    const syncReplyDraft = () => {
      if (replyInFlight) return;
      resizeReplyBody();
      const cur = state.boardReplyDrafts.get(tid) || { body: "", replyTo: tid, clientId: "" };
      const nextBody = replyBodyEl?.value || "";
      if (nextBody !== cur.body) {
        cur.body = nextBody;
        cur.clientId = "";
      }
      state.boardReplyDrafts.set(tid, cur);
      const replyCountEl = container.querySelector("#board-reply-body-count");
      if (replyCountEl) replyCountEl.textContent = `${nextBody.length} / ${BOARD_BODY_MAX}`;
    };

    replyBodyEl?.addEventListener("input", syncReplyDraft);
    replyBodyEl?.addEventListener("keydown", (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
        e.preventDefault();
        if (replyInFlight) return;
        replyForm.requestSubmit
          ? replyForm.requestSubmit()
          : replyForm.dispatchEvent(new Event("submit", { cancelable: true }));
      }
    });

    wireResetReplyTargetBtn(container, state, tid);

    replyForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (replyInFlight || state.boardClosed) return;
      syncReplyDraft();
      const cur = state.boardReplyDrafts.get(tid) || { body: "", replyTo: tid, clientId: "" };
      const body = cur.body.trim();
      if (!body) {
        if (replyErrEl) {
          replyErrEl.textContent = "A reply needs a body.";
          replyErrEl.classList.remove("hidden");
        }
        return;
      }
      if (!cur.clientId) {
        cur.clientId = makeClientId("brd");
        state.boardReplyDrafts.set(tid, cur);
      }
      replyInFlight = true;
      if (replyBtn) replyBtn.disabled = true;
      if (replyBodyEl) replyBodyEl.readOnly = true;
      replyErrEl?.classList.add("hidden");
      try {
        const seenId = state.boardOpenThread?.composerSeenId ?? null;
        const res = await api.createBoardPost({
          replyTo: Number(cur.replyTo || tid),
          body,
          clientId: cur.clientId,
          seenId,
        });
        const created = res?.post;
        const missed = Array.isArray(res?.missed) ? res.missed : [];
        state.boardReplyDrafts.delete(tid);
        if (replyBodyEl) {
          replyBodyEl.value = "";
          resizeReplyBody();
        }

        if (state.boardOpenThread && Number(state.boardOpenThread.id) === tid) {
          state.boardOpenThread.posts = mergeThreadPostsList(state.boardOpenThread.posts, [
            ...missed,
            ...(created ? [created] : []),
          ]);
          if (created?.id) {
            state.boardOpenThread.composerSeenId = Number(created.id);
          }
          state.boardOpenThread.missedPosts = missed;
        }
        if (created) {
          applyBoardPostToState(state, created, state.boardOpenThread?.subject || "", { markRead: true });
          ctx.updateBoardBadges?.();
        }
        if (!isStillOnBoard()) return;
        const curTag = state.boardActiveTag || "";
        await renderBoardView(container, ctx, {
          tab: "board",
          postId: created?.id || tid,
          tag: curTag,
        });
      } catch (err) {
        replyInFlight = false;
        if (replyBtn) replyBtn.disabled = false;
        if (replyBodyEl) replyBodyEl.readOnly = false;
        if (replyErrEl) {
          replyErrEl.textContent = err?.message || "Could not post reply.";
          replyErrEl.classList.remove("hidden");
        }
      }
    });
  }
}

function refreshBoardSwarmStripDom(container, ctx) {
  const { state } = ctx;
  if (!container || !state.boardOpenThread) return;
  const slot = container.querySelector("#board-swarm-strip-slot");
  if (!slot) return;
  const activeEl = typeof document !== "undefined" ? document.activeElement : null;
  if (activeEl && slot.contains(activeEl) && activeEl.tagName === "INPUT") {
    return;
  }
  slot.innerHTML = renderSwarmThreadStripHtml(state, state.boardOpenThread);
  wireSwarmStripInteractions(container, ctx);
  wirePostStreamInteractions(slot, container, ctx);
}

function refreshBoardThreadListDom(container, ctx) {
  const { state } = ctx;
  const listEl = container?.querySelector("#board-threads-list");
  const searchInput = container?.querySelector("#board-search-input");
  if (listEl && !(searchInput && searchInput.value.trim())) {
    listEl.innerHTML = renderThreadListDomHtml(state, {
      activeThreadId: state.boardOpenThread?.id ?? null,
      activeTag: state.boardActiveTag || "",
    });
    wireLoadMoreButton(container, ctx);
  }
}

function wireSwarmStripInteractions(container, ctx) {
  const { api, state } = ctx;
  const slot = container?.querySelector("#board-swarm-strip-slot");
  if (!slot) return;

  const setErr = (swId, msg) => {
    state.swarmStripError = msg ? { swarmId: swId, message: msg } : null;
  };

  slot.querySelector("#btn-swarm-pause")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    const swId = btn.getAttribute("data-swarm-id");
    if (!swId) return;
    btn.disabled = true;
    setErr(swId, "");
    try {
      const res = await api.pauseSwarm(swId);
      if (res?.swarm) upsertSwarmInState(state, res.swarm);
      refreshBoardSwarmStripDom(container, ctx);
      refreshBoardThreadListDom(container, ctx);
    } catch (err) {
      setErr(swId, err?.message || "Could not pause swarm.");
      refreshBoardSwarmStripDom(container, ctx);
    }
  });

  slot.querySelector("#btn-swarm-resume")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    const swId = btn.getAttribute("data-swarm-id");
    if (!swId) return;
    btn.disabled = true;
    setErr(swId, "");
    try {
      const res = await api.resumeSwarm(swId);
      if (res?.swarm) upsertSwarmInState(state, res.swarm);
      state.swarmLimitsOpenId = null;
      refreshBoardSwarmStripDom(container, ctx);
      refreshBoardThreadListDom(container, ctx);
    } catch (err) {
      if (err?.status === 409) {
        state.swarmLimitsOpenId = swId;
      }
      setErr(swId, err?.message || "Could not resume swarm.");
      refreshBoardSwarmStripDom(container, ctx);
    }
  });

  slot.querySelector("#btn-swarm-toggle-limits")?.addEventListener("click", (e) => {
    const swId = e.currentTarget.getAttribute("data-swarm-id");
    if (!swId) return;
    state.swarmLimitsOpenId = state.swarmLimitsOpenId === swId ? null : swId;
    state.swarmConfirmEndId = null;
    refreshBoardSwarmStripDom(container, ctx);
  });

  slot.querySelector("#btn-swarm-cancel-limits")?.addEventListener("click", () => {
    state.swarmLimitsOpenId = null;
    refreshBoardSwarmStripDom(container, ctx);
  });

  slot.querySelector("#board-swarm-limits-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const form = e.currentTarget;
    const swId = form.getAttribute("data-swarm-id");
    if (!swId) return;
    const tokVal = Math.round(Number(form.querySelector("#swarm-limit-tokens")?.value || 0));
    const hrsVal = Number(form.querySelector("#swarm-limit-hours")?.value || 0);
    const saveBtn = form.querySelector("#btn-swarm-save-limits");
    if (saveBtn) saveBtn.disabled = true;
    setErr(swId, "");
    try {
      const res = await api.resumeSwarm(swId, { limits: { tokens: tokVal, hours: hrsVal } });
      if (res?.swarm) upsertSwarmInState(state, res.swarm);
      state.swarmLimitsOpenId = null;
      refreshBoardSwarmStripDom(container, ctx);
      refreshBoardThreadListDom(container, ctx);
    } catch (err) {
      if (saveBtn) saveBtn.disabled = false;
      setErr(swId, err?.message || "Could not update swarm limits.");
      refreshBoardSwarmStripDom(container, ctx);
    }
  });

  slot.querySelector("#btn-swarm-end")?.addEventListener("click", (e) => {
    const swId = e.currentTarget.getAttribute("data-swarm-id");
    if (!swId) return;
    state.swarmConfirmEndId = swId;
    refreshBoardSwarmStripDom(container, ctx);
  });

  slot.querySelector("#btn-swarm-end-cancel")?.addEventListener("click", () => {
    state.swarmConfirmEndId = null;
    refreshBoardSwarmStripDom(container, ctx);
  });

  slot.querySelector("#btn-swarm-end-confirm")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    const swId = btn.getAttribute("data-swarm-id");
    if (!swId) return;
    btn.disabled = true;
    setErr(swId, "");
    try {
      const res = await api.endSwarm(swId);
      if (res?.swarm) upsertSwarmInState(state, res.swarm);
      state.swarmConfirmEndId = null;
      state.swarmLimitsOpenId = null;
      refreshBoardSwarmStripDom(container, ctx);
      refreshBoardThreadListDom(container, ctx);
    } catch (err) {
      state.swarmConfirmEndId = null;
      setErr(swId, err?.message || "Could not end swarm.");
      refreshBoardSwarmStripDom(container, ctx);
    }
  });
}

/**
 * Patch live SSE `board.posted`, `board.delivered`, `board.imported`, & `swarm.*` events without clobbering
 * any active search box, tag filter, new-thread draft, or reply textarea!
 */
export function handleBoardSseEvent(container, ctx, type, data) {
  const { api, state } = ctx;
  ensureBoardState(state);

  if (type === "swarm.created" || type === "swarm.updated" || type === "swarm.member_session_updated") {
    const onBoardDom = Boolean(isStillOnBoard() && container?.querySelector(".board-shell"));
    if (!onBoardDom) return;
    refreshBoardThreadListDom(container, ctx);
    refreshBoardSwarmStripDom(container, ctx);
    return;
  }

  if (type === "board.imported") {
    state.boardClosed = "";
    api
      .listBoardThreads({ limit: Math.max(30, state.boardThreads.length) })
      .then((res) => {
        state.boardAvailable = true;
        state.boardThreads = mergeBoardThreadsList(
          state.boardThreads,
          Array.isArray(res?.threads) ? res.threads : [],
          { preserveOlder: true }
        );
        state.boardMore = Boolean(res?.more);
        state.boardClosed = res?.closed ? String(res.closed) : "";
        ctx.updateBoardBadges?.();
        if (isStillOnBoard() && container?.querySelector(".board-shell")) {
          // Re-render Board view so disabled write controls re-enable cleanly (drafts in `state` are preserved!)
          renderBoardView(container, ctx, currentBoardRouteFromHash());
        }
      })
      .catch(() => {});
    return;
  }

  if (type === "board.delivered") {
    const pid = Number(data?.post || 0);
    const nextFor = Array.isArray(data?.for) ? data.for : null;
    if (!pid || !nextFor) return;

    const onBoardDom = Boolean(isStillOnBoard() && container?.querySelector(".board-shell"));
    const explicitPaused = Array.isArray(data?.wakes_paused) ? normalizePausedHandles(data.wakes_paused) : null;
    let resolvedTid = Number(data?.thread || 0) || 0;
    let threadListChanged = false;

    const openThread = state.boardOpenThread;
    let openPost = null;
    if (openThread && Array.isArray(openThread.posts)) {
      openPost = openThread.posts.find((p) => Number(p.id) === pid) || null;
      if (openPost) {
        openPost.for = nextFor;
        if (!resolvedTid) resolvedTid = Number(openThread.id);
      }
    }

    for (const list of [state.boardThreads, state.boardTagThreads]) {
      for (const t of list || []) {
        if (Number(t.last?.id) === pid) {
          t.last = { ...t.last, for: nextFor };
          if (!resolvedTid) resolvedTid = Number(t.id);
        }
      }
    }

    if (resolvedTid) {
      for (const list of [state.boardThreads, state.boardTagThreads]) {
        const sum = (list || []).find((t) => Number(t.id) === resolvedTid);
        if (sum) {
          const prevKey = normalizePausedHandles(sum.wakes_paused).join(",");
          sum.wakes_paused = explicitPaused ?? reconcileWakesPausedFromFor(sum.wakes_paused, nextFor);
          if (sum.wakes_paused.join(",") !== prevKey) threadListChanged = true;
        }
      }
      if (openThread && Number(openThread.id) === resolvedTid) {
        openThread.wakesPaused = explicitPaused ?? reconcileWakesPausedFromFor(openThread.wakesPaused, nextFor);
      }
    }

    if (!onBoardDom) return;

    if (openPost && openThread) {
      const knownSessionIds = new Set((state.sessions || []).map((s) => s.id));
      const deliveryEl = container.querySelector(`[data-board-post-for="${pid}"]`);
      if (deliveryEl) {
        const inner = renderBoardPostDeliveryHtml(openPost, { knownSessionIds });
        deliveryEl.innerHTML = inner;
        deliveryEl.classList.toggle("hidden", !inner);
        wirePostStreamInteractions(deliveryEl, container, ctx);
      }
      const bannerEl = container.querySelector("#board-wakes-paused-banner");
      if (bannerEl) {
        const bannerHtml = renderWakesPausedBannerInnerHtml(openThread.wakesPaused);
        bannerEl.innerHTML = bannerHtml;
        bannerEl.classList.toggle("hidden", !bannerHtml || Boolean(state.boardClosed));
      }
    }

    if (threadListChanged) {
      const listEl = container.querySelector("#board-threads-list");
      const searchInput = container.querySelector("#board-search-input");
      if (listEl && !(searchInput && searchInput.value.trim())) {
        listEl.innerHTML = renderThreadListDomHtml(state, {
          activeThreadId: state.boardOpenThread?.id ?? null,
          activeTag: state.boardActiveTag || "",
        });
        wireLoadMoreButton(container, ctx);
      }
    }
    return;
  }

  if (type !== "board.posted" || !data?.post) return;
  const post = data.post;
  const threadSubject = data.thread_subject || post.subject || "";
  const tid = Number(post.thread || post.id);
  const pid = Number(post.id);
  const explicitPaused = Array.isArray(data?.wakes_paused) ? normalizePausedHandles(data.wakes_paused) : null;

  const onBoardDom = Boolean(isStillOnBoard() && container?.querySelector(".board-shell"));
  const isThisThreadOpen = Boolean(onBoardDom && state.boardOpenThread && Number(state.boardOpenThread.id) === tid);
  const replyTextarea = onBoardDom ? container.querySelector("#board-reply-body") : null;
  const userActivelyComposingReply = Boolean(
    isThisThreadOpen &&
      replyTextarea &&
      ((typeof document !== "undefined" && document.activeElement === replyTextarea) ||
        replyTextarea.value.trim().length > 0)
  );
  const docVisible = typeof document === "undefined" || document.visibilityState !== "hidden";
  const autoMarkSeen = Boolean(isThisThreadOpen && docVisible && !userActivelyComposingReply);

  const { needsRefetch } = applyBoardPostToState(state, post, threadSubject, {
    markRead: autoMarkSeen,
    wakesPausedOverride: explicitPaused,
  });
  ctx.updateBoardBadges?.();

  if (needsRefetch) {
    api
      .listBoardThreads({ limit: Math.max(30, state.boardThreads.length) })
      .then((res) => {
        state.boardThreads = mergeBoardThreadsList(
          state.boardThreads,
          Array.isArray(res?.threads) ? res.threads : [],
          { preserveOlder: true }
        );
        state.boardMore = Boolean(res?.more);
        ctx.updateBoardBadges?.();
        if (isStillOnBoard() && container?.querySelector(".board-shell")) {
          const listEl = container.querySelector("#board-threads-list");
          const searchInput = container.querySelector("#board-search-input");
          if (listEl && !(searchInput && searchInput.value.trim())) {
            listEl.innerHTML = renderThreadListDomHtml(state, {
              activeThreadId: state.boardOpenThread?.id ?? null,
              activeTag: state.boardActiveTag || "",
            });
            wireLoadMoreButton(container, ctx);
          }
        }
      })
      .catch(() => {});
  }

  if (!onBoardDom) return;

  // 1. Patch thread list in-place honoring activeTag (and re-wiring Load Older button!)
  const listEl = container.querySelector("#board-threads-list");
  const searchInput = container.querySelector("#board-search-input");
  if (listEl && !(searchInput && searchInput.value.trim())) {
    listEl.innerHTML = renderThreadListDomHtml(state, {
      activeThreadId: state.boardOpenThread?.id ?? null,
      activeTag: state.boardActiveTag || "",
    });
    wireLoadMoreButton(container, ctx);
  }

  // 2. If this post belongs to the open thread, append card directly to `#board-posts-stream`
  //    without re-rendering `#board-reply-form` (preserving focus, selection & draft!).
  if (isThisThreadOpen) {
    const openThread = state.boardOpenThread;
    openThread.wakesPaused =
      explicitPaused ??
      reconcileWakesPausedFromFor(openThread.wakesPaused, post.for, { isOwnerPost: post.origin === "person" });
    const bannerEl = container.querySelector("#board-wakes-paused-banner");
    if (bannerEl) {
      const bannerHtml = renderWakesPausedBannerInnerHtml(openThread.wakesPaused);
      bannerEl.innerHTML = bannerHtml;
      bannerEl.classList.toggle("hidden", !bannerHtml || Boolean(state.boardClosed));
    }

    if (!openThread.posts.some((x) => Number(x.id) === pid)) {
      openThread.posts = mergeThreadPostsList(openThread.posts, [post]);
      const countEl = container.querySelector("#board-open-post-count");
      if (countEl) {
        const n = openThread.posts.length;
        countEl.textContent = `${n} post${n === 1 ? "" : "s"}`;
      }
      const tagsEl = container.querySelector("#board-open-tags");
      if (tagsEl) {
        const allTags = Array.from(new Set(openThread.posts.flatMap((p) => p.tags || [])));
        tagsEl.innerHTML = allTags
          .map((tg) => {
            const cleanTag = sanitizeBoardLabel(tg).toLowerCase();
            return `<a href="#/board?tag=${encodeURIComponent(cleanTag)}" class="board-tag-chip" data-board-tag="${escapeHtml(cleanTag)}">#${escapeHtml(cleanTag)}</a>`;
          })
          .join("");
      }
      const streamEl = container.querySelector("#board-posts-stream");
      if (streamEl && !streamEl.querySelector(`#board-post-${pid}`)) {
        const tpl = document.createElement("template");
        tpl.innerHTML = renderBoardPostCardHtml(post, {
          threadId: tid,
          knownSlugs: state.knownWikiSlugs,
          knownSessionIds: new Set((state.sessions || []).map((s) => s.id)),
          closed: state.boardClosed || "",
          activeTag: state.boardActiveTag || "",
        }).trim();
        const card = tpl.content.firstElementChild;
        if (card) {
          streamEl.appendChild(card);
          wirePostStreamInteractions(card, container, ctx);
        }
      }
      if (autoMarkSeen) {
        openThread.composerSeenId = Math.max(Number(openThread.composerSeenId || 0), pid);
        api.markBoardSeen(pid).catch(() => {});
      } else if (!isPostByViewer(post, state.me)) {
        const whyText = userActivelyComposingReply
          ? "while you were writing"
          : "while this tab was in the background";
        const liveBanner = container.querySelector("#board-live-arrival-banner");
        if (liveBanner) {
          liveBanner.innerHTML = `
            <span>New post <code>#${pid}</code> arrived above ${whyText}.</span>
            <button type="button" class="secondary-btn compact-btn" id="btn-ack-live-arrival">Mark seen</button>
          `;
          liveBanner.classList.remove("hidden");
          liveBanner.querySelector("#btn-ack-live-arrival")?.addEventListener("click", () => {
            openThread.composerSeenId = Math.max(Number(openThread.composerSeenId || 0), pid);
            for (const list of [state.boardThreads, state.boardTagThreads]) {
              const sum = (list || []).find((t) => Number(t.id) === tid);
              if (sum) sum.unread = 0;
            }
            ctx.updateBoardBadges?.();
            liveBanner.classList.add("hidden");
            api.markBoardSeen(pid).catch(() => {});
          });
        }
      }
    }
  }
}
