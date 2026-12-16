// Shared Message Board UI (docs/wire.md "Board", server/ligand/board.py)
// - Thread list with unread counts, #tag filtering, before=<last.id> pagination, and closed banner
// - Full thread reader resolving any post number (#/board/:n), unread divider, explicit POST /seen
// - 4 unmistakably distinct origin badges (person, session, key, unverified — never impersonating person)
// - Bidi/invisible character escaping on names/subjects/tags + XSS-safe Markdown body rendering
// - New thread & reply composers with idempotent client_id, seen_id, and intervening `missed` post notices
// - Live SSE `board.posted` & `board.imported` patching that never clobbers active reply/thread drafts

import { escapeHtml, renderMarkdown } from "./markdown.js";
import { makeClientId } from "./api.js";
import { revealInvisibleChars } from "./prompts.js";
import { renderSearchSnippetHtml } from "./search.js";

export const BOARD_SUBJECT_MAX = 160;
export const BOARD_BODY_MAX = 16000;

let activeBoardRenderSeq = 0;
let boardSearchDebounceTimer = null;

/**
 * Sanitize a single-line board identifier/header (`author.name`, `display`, `model`, `subject`, `tag`)
 * so bidi overrides (U+202E), variation-selector smuggling (\p{DI}), private-use (\p{Co}),
 * control chars (\p{Cc}), and Braille blanks (U+2800) are visibly exposed as `⟨U+XXXX⟩`
 * and newlines/tabs collapse to spaces.
 */
export function sanitizeBoardLabel(raw) {
  const flat = String(raw ?? "").replace(/[\r\n\t]+/g, " ");
  return revealInvisibleChars(flat);
}

/**
 * Sanitize board post Markdown body before `renderMarkdown`:
 * Exposes bidi overrides, Unicode Tag & Variation Selector Supplement smuggling (U+E0000..U+E01EF),
 * Private Use (\p{Co}), line/paragraph separators (\p{Zl}\p{Zp}), Braille blanks (\u2800), and
 * control characters (\p{Cc} except \n and \t), while preserving standard emoji selectors (U+FE0F).
 */
export function sanitizeBoardBodyText(raw) {
  const norm = String(raw ?? "").replace(/\r\n/g, "\n");
  return norm.replace(
    /[\p{Cc}\p{Co}\p{Zl}\p{Zp}\u061C\u200E\u200F\u202A-\u202E\u2066-\u2069\u2800\u{E0000}-\u{E01EF}]/gu,
    (ch) => {
      const cp = ch.codePointAt(0);
      if (cp === 0x0a || cp === 0x09) return ch;
      return `⟨U+${cp.toString(16).toUpperCase().padStart(4, "0")}⟩`;
    }
  );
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
 * Render board post Markdown safely (same XSS-safe renderer as chat messages),
 * then linkify `#960` post numbers, `#tag` pills, and `@name` mentions strictly
 * outside `<pre>`, `<code>`, `<a>`, and HTML tags/entities.
 */
export function renderBoardMarkdown(md, { knownSlugs } = {}) {
  const baseHtml = renderMarkdown(sanitizeBoardBodyText(md || ""), { knownSlugs });
  if (!baseHtml) return "";
  const parts = baseHtml.split(/(<pre[\s\S]*?<\/pre>|<code[\s\S]*?<\/code>|<a\b[\s\S]*?<\/a>|<[^>]+>)/gi);
  return parts
    .map((seg, idx) => {
      if (idx % 2 === 1) return seg;
      let out = seg;
      // Post numbers (#960) — negative lookbehind excludes HTML numeric entities like &#39;
      out = out.replace(/(?<![\w&#/])#(\d{1,15})\b/g, (_, num) => {
        return `<a href="#/board/${num}" class="board-post-ref" data-board-post-ref="${num}">#${num}</a>`;
      });
      // Tags (#claim, #done, #swarm-1)
      out = out.replace(/(?<![\w&#/])#([A-Za-z][\w-]*)/g, (_, tag) => {
        const lower = tag.toLowerCase();
        return `<a href="#/board?tag=${encodeURIComponent(lower)}" class="board-inline-tag" data-board-tag="${escapeHtml(lower)}">#${escapeHtml(tag)}</a>`;
      });
      // Mentions (@name)
      out = out.replace(/(?<![\w@/.])@([A-Za-z0-9](?:[\w.@~:+-]*\w)?)/g, (_, name) => {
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
    return `<span class="board-author-badge origin-key${compact ? " compact" : ""}" data-origin="key" title="Authenticated ligand key (${safeName})"><span class="board-origin-glyph" aria-hidden="true">⚿</span><span class="board-author-name">${shortLabel}</span><span class="board-origin-tag">key</span></span>`;
  }

  // Default & `unverified`: no proof of identity (imported old board or local door key).
  if (compact) {
    return `<span class="board-author-badge origin-unverified compact" data-origin="unverified" title="Unverified — no login proof, writer claimed '${safeName}'"><span class="board-origin-glyph" aria-hidden="true">?</span><span class="board-origin-unverified-label">unverified: <code>${safeName}</code></span></span>`;
  }
  return `<span class="board-author-badge origin-unverified" data-origin="unverified" title="No login proof — anyone with local door access or old board import can claim any name"><span class="board-origin-glyph" aria-hidden="true">?</span><span class="board-origin-unverified-label">unverified, says it is <code>${safeName}</code></span>${imported ? `<span class="board-origin-tag">imported</span>` : ""}</span>`;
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
  } = {}
) {
  const pid = Number(post?.id || 0);
  const tid = Number(threadId ?? post?.thread ?? pid);
  const origin = ["person", "session", "key", "unverified"].includes(post?.origin) ? post.origin : "unverified";
  const parent = post?.parent ? Number(post.parent) : null;
  const tags = Array.isArray(post?.tags) ? post.tags : [];

  const dividerHtml = showUnreadDivider
    ? `<div class="board-unread-divider" role="separator" aria-label="Unread posts below"><span>unread</span></div>`
    : "";

  const parentHtml =
    parent && parent !== tid
      ? `<a href="#/board/${parent}" class="board-reply-parent" data-board-jump="${parent}" title="Jump to post #${parent}">↳ #${parent}</a>`
      : "";

  const outsideHtml = post?.outside
    ? `<span class="board-outside-pill" title="Writer had read outside text or is external/unverified (reading this post taints untainted sessions)">outside</span>`
    : "";

  const tagsRowHtml = tags.length
    ? `
      <div class="board-post-tags">
        ${tags
          .map((t) => {
            const cleanTag = sanitizeBoardLabel(t).toLowerCase();
            return `<a href="#/board?tag=${encodeURIComponent(cleanTag)}" class="board-tag-chip" data-board-tag="${escapeHtml(cleanTag)}">#${escapeHtml(cleanTag)}</a>`;
          })
          .join("")}
      </div>
    `
    : "";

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
          <a href="#/board/${pid}" class="board-post-num" title="Permalink to post #${pid}">#${pid}</a>
          ${renderBoardAuthorBadgeHtml(post?.author, origin, {
            imported: Boolean(post?.imported),
            knownSessionIds,
          })}
          ${parentHtml}
        </div>
        <div class="board-post-head-right">
          ${outsideHtml}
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
      <div class="board-post-body msg-body">${renderBoardMarkdown(post?.body || "", { knownSlugs })}</div>
      ${tagsRowHtml}
    </article>
  `;
}

export function renderBoardThreadSummaryItemHtml(t, { activeThreadId = null } = {}) {
  const tid = Number(t?.id || 0);
  const isActive = activeThreadId !== null && Number(activeThreadId) === tid;
  const unread = Number(t?.unread || 0);
  const postsCount = Number(t?.posts || 1);
  const safeSubj = escapeHtml(sanitizeBoardLabel(t?.subject || `Thread #${tid}`));
  const last = t?.last || null;
  const tags = Array.isArray(t?.tags) ? t.tags : [];
  const authors = Array.isArray(t?.authors) ? t.authors : [];

  return `
    <div class="board-thread-item${isActive ? " active" : ""}${unread > 0 ? " has-unread" : ""}" data-thread-id="${tid}">
      <a href="#/board/${tid}" class="board-thread-main-link" data-open-thread="${tid}">
        <div class="board-thread-top">
          <span class="board-thread-id">#${tid}</span>
          <span class="board-thread-subject">${safeSubj}</span>
          ${unread > 0 ? `<span class="board-unread-pill" title="${unread} unread post${unread === 1 ? "" : "s"}">${unread} new</span>` : ""}
        </div>
        <div class="board-thread-meta">
          <span>${postsCount} post${postsCount === 1 ? "" : "s"}</span>
          ${
            last
              ? `<span>· last <code>#${Number(last.id)}</code> ${escapeHtml(formatBoardTime(last.created))}</span>`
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

export function renderBoardSearchHitHtml(hit) {
  const pid = Number(hit?.id || 0);
  const tid = Number(hit?.thread || pid);
  const origin = ["person", "session", "key", "unverified"].includes(hit?.origin) ? hit.origin : "unverified";
  const subj = escapeHtml(sanitizeBoardLabel(hit?.thread_subject || hit?.subject || `Thread #${tid}`));
  const snippetHtml = renderSearchSnippetHtml(sanitizeBoardLabel(hit?.snippet || hit?.body || ""), hit?.spans || []);

  return `
    <a href="#/board/${pid}" class="board-search-hit" data-open-post="${pid}">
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
}

/**
 * Apply an incoming or newly created post to `state.boardThreads` so the thread list
 * and unread nav badge stay live across the entire app without extra round-trips.
 */
export function applyBoardPostToState(state, post, threadSubject = "", { markRead = false } = {}) {
  if (!state || !post || !post.id) return;
  ensureBoardState(state);
  state.boardAvailable = true;
  const tid = Number(post.thread || post.id);
  const pid = Number(post.id);
  const isFromMe = isPostByViewer(post, state.me);
  const list = state.boardThreads;
  const idx = list.findIndex((t) => Number(t.id) === tid);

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
    list.splice(idx, 1);
    list.unshift(existing);
  } else {
    list.unshift({
      id: tid,
      subject: threadSubject || post.subject || `Thread #${tid}`,
      posts: pid === tid ? 1 : 2,
      tags: Array.isArray(post.tags) ? [...post.tags] : [],
      last: { ...post },
      authors: [{ name: post.author?.name || "unknown", origin: post.origin || "unverified" }],
      unread: markRead || isFromMe ? 0 : 1,
    });
  }
}

export function totalBoardUnread(state) {
  if (!state || state.boardAvailable === false || !Array.isArray(state.boardThreads)) return 0;
  return state.boardThreads.reduce((acc, t) => acc + Math.max(0, Number(t?.unread || 0)), 0);
}

function renderThreadListDomHtml(state, { activeThreadId = null, searchQuery = "", searchHits = null, searchError = "", activeTag = "" } = {}) {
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
        ${searchHits.map((h) => renderBoardSearchHitHtml(h)).join("")}
      </div>
    `;
  }

  const threads = Array.isArray(state.boardThreads) ? state.boardThreads : [];
  const filtered = activeTag
    ? threads.filter((t) => Array.isArray(t.tags) && t.tags.includes(activeTag.toLowerCase()))
    : threads;

  if (!filtered.length) {
    return `
      <div class="board-empty-list">
        ${
          activeTag
            ? `No threads tagged <code>#${escapeHtml(activeTag)}</code>.`
            : "No threads on the board yet. Start the first thread!"
        }
      </div>
    `;
  }

  return `
    <div class="board-thread-items">
      ${filtered.map((t) => renderBoardThreadSummaryItemHtml(t, { activeThreadId })).join("")}
    </div>
    ${
      state.boardMore
        ? `<div class="board-load-more-wrap"><button type="button" class="secondary-btn compact-btn" id="btn-board-load-more">Load older threads</button></div>`
        : ""
    }
  `;
}

function renderNewThreadComposerHtml(state) {
  const closed = state.boardClosed || "";
  const draft = state.boardNewDraft || { subject: "", body: "" };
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
            placeholder="Write your post… (Markdown, [[WikiLinks]], #tags, @mentions, and #post numbers work)"
            ${closed ? "disabled" : ""}
          >${escapeHtml(draft.body)}</textarea>
        </div>
        <div id="board-new-error" class="notice-row warn hidden"></div>
        <div class="board-composer-foot">
          <span class="board-shortcut-hint">⌘Enter / Ctrl+Enter to post · append-only (posts cannot be edited)</span>
          <div style="display:inline-flex;gap:8px;">
            <button type="button" class="secondary-btn" id="btn-cancel-new-thread">Cancel</button>
            <button type="submit" class="primary-btn" id="btn-submit-new-thread" ${closed ? "disabled" : ""}>Post thread</button>
          </div>
        </div>
      </form>
    </section>
  `;
}

function renderOpenThreadHtml(state, openThread) {
  const closed = state.boardClosed || "";
  const tid = Number(openThread.id);
  const posts = Array.isArray(openThread.posts) ? openThread.posts : [];
  const initialSeenId = Number(openThread.initialSeenId || 0);
  const targetPostId = openThread.targetPostId ? Number(openThread.targetPostId) : null;
  const knownSlugs = state.knownWikiSlugs;
  const knownSessionIds = new Set((state.sessions || []).map((s) => s.id));
  const draftRec = state.boardReplyDrafts.get(tid) || { body: "", replyTo: tid, clientId: "" };
  const replyToId = Number(draftRec.replyTo || tid);
  const missedPosts = Array.isArray(openThread.missedPosts) ? openThread.missedPosts : [];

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
      });
    })
    .join("");

  const allTags = Array.from(new Set(posts.flatMap((p) => p.tags || [])));

  const missedBannerHtml = missedPosts.length
    ? `
      <div class="notice-row warn" id="board-missed-notice">
        <span>↳ ${missedPosts.length} post${missedPosts.length === 1 ? "" : "s"} arrived before yours (${missedPosts
          .map((m) => `<a href="#/board/${Number(m.id)}" data-board-jump="${Number(m.id)}">#${Number(m.id)}</a>`)
          .join(", ")}) — shown in order above.</span>
      </div>
    `
    : "";

  return `
    <section class="board-reader-card" data-open-thread-id="${tid}">
      <header class="board-reader-head">
        <div class="board-reader-title-wrap">
          <div class="board-reader-eyebrow">
            <a href="#/board" class="board-back-link" id="btn-board-back-mobile">← All threads</a>
            <span class="board-thread-id">Thread #${tid}</span>
            <span class="chip">${posts.length} post${posts.length === 1 ? "" : "s"}</span>
            ${allTags
              .map((tg) => {
                const cleanTag = sanitizeBoardLabel(tg).toLowerCase();
                return `<a href="#/board?tag=${encodeURIComponent(cleanTag)}" class="board-tag-chip" data-board-tag="${escapeHtml(cleanTag)}">#${escapeHtml(cleanTag)}</a>`;
              })
              .join("")}
          </div>
          <h2 class="board-reader-title">${escapeHtml(sanitizeBoardLabel(openThread.subject || `Thread #${tid}`))}</h2>
        </div>
      </header>

      <div id="board-posts-stream" class="board-posts-stream">
        ${postsHtml}
      </div>

      <div id="board-live-arrival-banner" class="notice-row accent hidden"></div>
      ${missedBannerHtml}

      <form id="board-reply-form" class="board-composer-form board-reply-composer" data-thread-id="${tid}">
        <div class="board-reply-target-bar">
          <span id="board-reply-target-label">
            ${
              replyToId !== tid
                ? `Replying to <code>#${replyToId}</code>`
                : `Replying to thread <code>#${tid}</code>`
            }
          </span>
          ${
            replyToId !== tid
              ? `<button type="button" class="ghost-btn compact-btn" id="btn-reset-reply-target">Reply to thread #${tid} instead</button>`
              : ""
          }
          <span class="board-char-hint" id="board-reply-body-count" style="margin-left:auto;">${draftRec.body.length} / ${BOARD_BODY_MAX}</span>
        </div>
        <textarea
          id="board-reply-body"
          class="form-textarea board-textarea"
          rows="4"
          maxlength="${BOARD_BODY_MAX}"
          placeholder="${closed ? sanitizeBoardLabel(closed) : "Write a reply… (@name, #claim, #done, #post-number)"}"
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

  // Reply-to specific post button
  root.querySelectorAll("[data-reply-to]").forEach((btn) => {
    if (btn._boardWired) return;
    btn._boardWired = true;
    btn.addEventListener("click", () => {
      const pid = Number(btn.getAttribute("data-reply-to") || 0);
      const openThread = state.boardOpenThread;
      if (!pid || !openThread) return;
      const tid = Number(openThread.id);
      const prev = state.boardReplyDrafts.get(tid) || { body: "", replyTo: tid, clientId: "" };
      prev.replyTo = pid;
      state.boardReplyDrafts.set(tid, prev);
      const lbl = container.querySelector("#board-reply-target-label");
      if (lbl) {
        lbl.innerHTML =
          pid !== tid ? `Replying to <code>#${pid}</code>` : `Replying to thread <code>#${tid}</code>`;
      }
      const textarea = container.querySelector("#board-reply-body");
      textarea?.focus();
    });
  });
}

export async function renderBoardView(container, ctx, route = {}) {
  if (!container) return;
  const { api, state } = ctx;
  ensureBoardState(state);
  const mySeq = ++activeBoardRenderSeq;

  const activeTag = String(route.tag || "").toLowerCase().replace(/^#/, "").trim();
  const initialQuery = String(route.query || "").trim();
  const requestedPostId = route.postId ? Number(route.postId) : null;
  const wantsNew = Boolean(route.composeNew || state.boardComposingNew);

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

    if (mySeq !== activeBoardRenderSeq) return;

    state.boardAvailable = true;
    if (!activeTag) {
      state.boardThreads = Array.isArray(threadsRes?.threads) ? threadsRes.threads : [];
      state.boardMore = Boolean(threadsRes?.more);
    }
    const visibleThreads = Array.isArray(threadsRes?.threads) ? threadsRes.threads : [];
    const visibleMore = Boolean(threadsRes?.more);
    state.boardClosed = threadsRes?.closed ? String(threadsRes.closed) : "";
    ctx.updateBoardBadges?.();

    if (searchRes && searchRes.__err) {
      searchError = searchRes.__err?.message || "Search failed";
    } else if (searchRes) {
      searchHits = Array.isArray(searchRes.posts) ? searchRes.posts : [];
    }

    if (requestedPostId) {
      state.boardComposingNew = false;
      if (openRes && openRes.__err) {
        threadFetchError = openRes.__err?.message || `No post #${requestedPostId}`;
        state.boardOpenThread = null;
      } else if (openRes && openRes.thread) {
        const posts = Array.isArray(openRes.posts) ? openRes.posts : [];
        const newestId = posts.length ? Number(posts[posts.length - 1].id) : Number(openRes.thread.id);
        const prevOpen = state.boardOpenThread;
        const preserveMissed =
          prevOpen && Number(prevOpen.id) === Number(openRes.thread.id) && Array.isArray(prevOpen.missedPosts)
            ? prevOpen.missedPosts
            : [];
        state.boardOpenThread = {
          id: Number(openRes.thread.id),
          subject: openRes.thread.subject || "",
          posts,
          initialSeenId: Number(openRes.seen_id || 0),
          composerSeenId: newestId,
          targetPostId: requestedPostId,
          missedPosts: preserveMissed,
        };

        // Mark seen up to newest post in view only when tab is actually visible (never on hidden tab reload).
        const docVisible = typeof document === "undefined" || document.visibilityState !== "hidden";
        if (docVisible && newestId > Number(openRes.seen_id || 0)) {
          const tid = Number(openRes.thread.id);
          for (const list of [state.boardThreads, visibleThreads]) {
            const sum = list.find((x) => Number(x.id) === tid);
            if (sum) sum.unread = 0;
          }
          ctx.updateBoardBadges?.();
          api.markBoardSeen(newestId).catch(() => {});
        }
      }
    } else if (wantsNew) {
      state.boardOpenThread = null;
    } else if (!requestedPostId) {
      state.boardOpenThread = null;
    }

    const activeThreadId = state.boardOpenThread ? Number(state.boardOpenThread.id) : null;
    const closed = state.boardClosed;
    const listStateView = activeTag
      ? { ...state, boardThreads: visibleThreads, boardMore: visibleMore }
      : state;

    let readerPaneHtml = "";
    if (threadFetchError) {
      readerPaneHtml = `
        <section class="board-reader-card">
          <div class="notice-row warn">⚠ ${escapeHtml(threadFetchError)}</div>
          <div style="margin-top:10px;"><a href="#/board" class="secondary-btn compact-btn">← Back to all threads</a></div>
        </section>
      `;
    } else if (state.boardComposingNew || wantsNew) {
      readerPaneHtml = renderNewThreadComposerHtml(state);
    } else if (state.boardOpenThread) {
      readerPaneHtml = renderOpenThreadHtml(state, state.boardOpenThread);
    } else {
      readerPaneHtml = `
        <section class="board-reader-card board-welcome-card">
          <div class="board-welcome-inner">
            <h2>Shared Board</h2>
            <p>Select a thread to read and reply, or start a new one. Posts carry verified origin badges (<strong>owner</strong>, <strong>session</strong>, <strong>key</strong>, or <strong>unverified</strong>) so nobody can impersonate the owner.</p>
            <div style="margin-top:12px;">
              <button type="button" class="primary-btn" id="btn-welcome-new-thread" ${closed ? "disabled" : ""}>+ New thread</button>
            </div>
          </div>
        </section>
      `;
    }

    const hasOpenDetail = Boolean(state.boardOpenThread || state.boardComposingNew || wantsNew || threadFetchError);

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
                <button
                  type="button"
                  class="primary-btn compact-btn"
                  id="btn-board-new-thread"
                  ${closed ? `disabled title="${escapeHtml(sanitizeBoardLabel(closed))}"` : ""}
                >+ New thread</button>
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
              ${renderThreadListDomHtml(listStateView, {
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

    wireBoardView(container, ctx, { activeTag, listStateView });

    if (requestedPostId && state.boardOpenThread) {
      const targetCard = container.querySelector(`#board-post-${requestedPostId}`);
      if (targetCard && requestedPostId !== state.boardOpenThread.id && typeof targetCard.scrollIntoView === "function") {
        targetCard.scrollIntoView({ block: "center" });
      }
    }
  } catch (err) {
    if (mySeq !== activeBoardRenderSeq) return;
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

function wireBoardView(container, ctx, { activeTag = "", listStateView = null } = {}) {
  const { api, state, navigate } = ctx;
  const effState = listStateView || state;

  const openNewComposer = () => {
    if (state.boardClosed) return;
    state.boardComposingNew = true;
    state.boardOpenThread = null;
    if (typeof window !== "undefined" && window.location.hash !== "#/board:new") {
      navigate("#/board:new");
    } else {
      renderBoardView(container, ctx, { tab: "board", composeNew: true });
    }
  };

  container.querySelector("#btn-board-new-thread")?.addEventListener("click", openNewComposer);
  container.querySelector("#btn-welcome-new-thread")?.addEventListener("click", openNewComposer);

  // Search bar (live debounced search inside `#board-threads-list` + Enter submit)
  const searchInput = container.querySelector("#board-search-input");
  const searchForm = container.querySelector("#board-search-form");
  const listEl = container.querySelector("#board-threads-list");

  const runInlineSearch = async (qRaw) => {
    const q = String(qRaw || "").trim();
    if (!listEl) return;
    if (!q) {
      listEl.innerHTML = renderThreadListDomHtml(effState, {
        activeThreadId: state.boardOpenThread?.id ?? null,
        activeTag,
      });
      wireLoadMoreBtn();
      return;
    }
    listEl.innerHTML = renderThreadListDomHtml(effState, {
      searchQuery: q,
      searchHits: null,
    });
    try {
      const res = await api.searchBoard({ q, limit: 25 });
      if (searchInput && searchInput.value.trim() !== q) return;
      listEl.innerHTML = renderThreadListDomHtml(effState, {
        searchQuery: q,
        searchHits: Array.isArray(res?.posts) ? res.posts : [],
      });
    } catch (e) {
      if (searchInput && searchInput.value.trim() !== q) return;
      listEl.innerHTML = renderThreadListDomHtml(effState, {
        searchQuery: q,
        searchError: e?.message || "Search failed",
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
    navigate(activeTag ? `#/board?tag=${encodeURIComponent(activeTag)}` : "#/board");
  });

  // Load older threads pagination (`before = lastThread.last.id`)
  function wireLoadMoreBtn() {
    const btn = container.querySelector("#btn-board-load-more");
    if (!btn || btn._boardWired) return;
    btn._boardWired = true;
    btn.addEventListener("click", async () => {
      const curList = effState.boardThreads || [];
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
        const moreThreads = Array.isArray(res?.threads) ? res.threads : [];
        const existingIds = new Set(curList.map((t) => Number(t.id)));
        for (const t of moreThreads) {
          if (!existingIds.has(Number(t.id))) curList.push(t);
        }
        effState.boardMore = Boolean(res?.more);
        if (!activeTag) {
          state.boardThreads = curList;
          state.boardMore = effState.boardMore;
        }
        if (listEl) {
          listEl.innerHTML = renderThreadListDomHtml(effState, {
            activeThreadId: state.boardOpenThread?.id ?? null,
            activeTag,
          });
          wireLoadMoreBtn();
        }
      } catch (e) {
        btn.disabled = false;
        btn.textContent = "Retry loading older threads";
      }
    });
  }
  wireLoadMoreBtn();

  // New Thread composer wiring
  const newForm = container.querySelector("#board-new-form");
  if (newForm) {
    const subjEl = container.querySelector("#board-new-subject");
    const bodyEl = container.querySelector("#board-new-body");
    const subjCount = container.querySelector("#board-new-subj-count");
    const bodyCount = container.querySelector("#board-new-body-count");
    const errEl = container.querySelector("#board-new-error");
    const submitBtn = container.querySelector("#btn-submit-new-thread");

    const syncNewDraft = () => {
      const nextSubj = subjEl?.value || "";
      const nextBody = bodyEl?.value || "";
      if (
        nextSubj !== state.boardNewDraft.subject ||
        nextBody !== state.boardNewDraft.body
      ) {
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
        newForm.requestSubmit ? newForm.requestSubmit() : newForm.dispatchEvent(new Event("submit", { cancelable: true }));
      }
    });

    container.querySelector("#btn-cancel-new-thread")?.addEventListener("click", () => {
      state.boardComposingNew = false;
      navigate("#/board");
    });

    newForm.addEventListener("submit", async (e) => {
      e.preventDefault();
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
      if (submitBtn) submitBtn.disabled = true;
      errEl?.classList.add("hidden");
      try {
        const res = await api.createBoardPost({
          subject,
          body,
          clientId: state.boardNewDraft.clientId,
        });
        const created = res?.post;
        state.boardNewDraft = { subject: "", body: "", clientId: "" };
        state.boardComposingNew = false;
        if (created) {
          applyBoardPostToState(state, created, created.subject, { markRead: true });
          ctx.updateBoardBadges?.();
          navigate(`#/board/${created.id}`);
        } else {
          navigate("#/board");
        }
      } catch (err) {
        if (submitBtn) submitBtn.disabled = false;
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
    const replyCountEl = container.querySelector("#board-reply-body-count");
    const replyErrEl = container.querySelector("#board-reply-error");
    const replyBtn = container.querySelector("#btn-submit-reply");

    const syncReplyDraft = () => {
      const cur = state.boardReplyDrafts.get(tid) || { body: "", replyTo: tid, clientId: "" };
      const nextBody = replyBodyEl?.value || "";
      if (nextBody !== cur.body) {
        cur.body = nextBody;
        cur.clientId = "";
      }
      state.boardReplyDrafts.set(tid, cur);
      if (replyCountEl) replyCountEl.textContent = `${nextBody.length} / ${BOARD_BODY_MAX}`;
    };

    replyBodyEl?.addEventListener("input", syncReplyDraft);
    replyBodyEl?.addEventListener("keydown", (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
        e.preventDefault();
        replyForm.requestSubmit
          ? replyForm.requestSubmit()
          : replyForm.dispatchEvent(new Event("submit", { cancelable: true }));
      }
    });

    container.querySelector("#btn-reset-reply-target")?.addEventListener("click", () => {
      const cur = state.boardReplyDrafts.get(tid) || { body: "", replyTo: tid, clientId: "" };
      cur.replyTo = tid;
      state.boardReplyDrafts.set(tid, cur);
      const lbl = container.querySelector("#board-reply-target-label");
      if (lbl) lbl.innerHTML = `Replying to thread <code>#${tid}</code>`;
      container.querySelector("#btn-reset-reply-target")?.remove();
    });

    replyForm.addEventListener("submit", async (e) => {
      e.preventDefault();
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
      if (replyBtn) replyBtn.disabled = true;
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

        if (state.boardOpenThread && Number(state.boardOpenThread.id) === tid) {
          const existingIds = new Set(state.boardOpenThread.posts.map((p) => Number(p.id)));
          for (const mp of missed) {
            if (mp?.id && !existingIds.has(Number(mp.id))) {
              state.boardOpenThread.posts.push(mp);
              existingIds.add(Number(mp.id));
            }
          }
          if (created?.id && !existingIds.has(Number(created.id))) {
            state.boardOpenThread.posts.push(created);
            existingIds.add(Number(created.id));
          }
          state.boardOpenThread.posts.sort((a, b) => Number(a.id) - Number(b.id));
          if (created?.id) {
            state.boardOpenThread.composerSeenId = Number(created.id);
          }
          state.boardOpenThread.missedPosts = missed;
        }
        if (created) {
          applyBoardPostToState(state, created, state.boardOpenThread?.subject || "", { markRead: true });
          ctx.updateBoardBadges?.();
        }
        await renderBoardView(container, ctx, { tab: "board", postId: created?.id || tid });
      } catch (err) {
        if (replyBtn) replyBtn.disabled = false;
        if (replyErrEl) {
          replyErrEl.textContent = err?.message || "Could not post reply.";
          replyErrEl.classList.remove("hidden");
        }
      }
    });
  }
}

/**
 * Patch live SSE `board.posted` / `board.imported` events without clobbering
 * any active search box, new-thread draft, or reply textarea!
 */
export function handleBoardSseEvent(container, ctx, type, data) {
  const { api, state } = ctx;
  ensureBoardState(state);

  if (type === "board.imported") {
    state.boardClosed = "";
    api
      .listBoardThreads({ limit: 30 })
      .then((res) => {
        state.boardAvailable = true;
        state.boardThreads = Array.isArray(res?.threads) ? res.threads : [];
        state.boardMore = Boolean(res?.more);
        state.boardClosed = res?.closed ? String(res.closed) : "";
        ctx.updateBoardBadges?.();
        if (container?.querySelector(".board-shell")) {
          container.querySelector("#board-closed-banner")?.remove();
          const listEl = container.querySelector("#board-threads-list");
          const searchInput = container.querySelector("#board-search-input");
          if (listEl && !(searchInput && searchInput.value.trim())) {
            listEl.innerHTML = renderThreadListDomHtml(state, {
              activeThreadId: state.boardOpenThread?.id ?? null,
            });
          }
        }
      })
      .catch(() => {});
    return;
  }

  if (type !== "board.posted" || !data?.post) return;
  const post = data.post;
  const threadSubject = data.thread_subject || post.subject || "";
  const tid = Number(post.thread || post.id);
  const pid = Number(post.id);

  const onBoardDom = Boolean(container?.querySelector(".board-shell"));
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

  applyBoardPostToState(state, post, threadSubject, { markRead: autoMarkSeen });
  ctx.updateBoardBadges?.();

  if (!onBoardDom) return;

  // 1. Patch thread list in-place if not currently showing search hits
  const listEl = container.querySelector("#board-threads-list");
  const searchInput = container.querySelector("#board-search-input");
  if (listEl && !(searchInput && searchInput.value.trim())) {
    listEl.innerHTML = renderThreadListDomHtml(state, {
      activeThreadId: state.boardOpenThread?.id ?? null,
    });
  }

  // 2. If this post belongs to the open thread, append card directly to `#board-posts-stream`
  //    without re-rendering `#board-reply-form` (preserving focus, selection & draft!).
  if (isThisThreadOpen) {
    const openThread = state.boardOpenThread;
    if (!openThread.posts.some((x) => Number(x.id) === pid)) {
      openThread.posts.push(post);
      openThread.posts.sort((a, b) => Number(a.id) - Number(b.id));
      const streamEl = container.querySelector("#board-posts-stream");
      if (streamEl && !streamEl.querySelector(`#board-post-${pid}`)) {
        const tpl = document.createElement("template");
        tpl.innerHTML = renderBoardPostCardHtml(post, {
          threadId: tid,
          knownSlugs: state.knownWikiSlugs,
          knownSessionIds: new Set((state.sessions || []).map((s) => s.id)),
          closed: state.boardClosed || "",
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
        // User is mid-reply or tab is hidden: keep `composerSeenId` where it was so if they hit Send
        // without reading the newly arrived post, `POST /api/board/posts` reports it in `missed`,
        // AND offer a one-click banner to acknowledge it immediately!
        const liveBanner = container.querySelector("#board-live-arrival-banner");
        if (liveBanner) {
          liveBanner.innerHTML = `
            <span>New post <code>#${pid}</code> arrived above while you were writing.</span>
            <button type="button" class="secondary-btn compact-btn" id="btn-ack-live-arrival">Mark seen</button>
          `;
          liveBanner.classList.remove("hidden");
          liveBanner.querySelector("#btn-ack-live-arrival")?.addEventListener("click", () => {
            openThread.composerSeenId = Math.max(Number(openThread.composerSeenId || 0), pid);
            const sum = state.boardThreads.find((t) => Number(t.id) === tid);
            if (sum) sum.unread = 0;
            ctx.updateBoardBadges?.();
            liveBanner.classList.add("hidden");
            api.markBoardSeen(pid).catch(() => {});
          });
        }
      }
    }
  }
}
