import {
  escapeHtml,
  normalizeSlug,
  slugToTitle,
  stripDuplicateLeadingH1,
  renderInline,
  renderMarkdown,
  renderDiffLineHtml,
} from "./markdown.js";
import { makeClientId } from "./api.js";

function formatTimestamp(iso) {
  if (!iso) return "";
  try {
    return new Date(iso).toISOString().replace("T", " ").slice(0, 16) + " UTC";
  } catch (_) {
    return String(iso);
  }
}

export async function renderWikiView(container, ctx, route) {
  const { state, api, navigate, setContextPill, openRedlinkSheet } = ctx;
  let subview = route.subview || "article"; // home | article | talk | history | edit | index | recent | create
  let slug = route.slug || "";
  if (subview === "home" || (!slug && subview === "article")) {
    if (state.knownWikiSlugs.has("Main_Page")) {
      slug = "Main_Page";
      subview = "article";
    } else if (api.demoMode && state.knownWikiSlugs.has("Move_Checklist")) {
      slug = "Move_Checklist";
      subview = "article";
    } else {
      subview = "index";
    }
  }
  const participantById = new Map((state.participants || []).map((p) => [p.id, p]));
  const actorLabel = (id) => participantById.get(id)?.display || id || "unknown";
  const editorHtml = (actorId, sessionHandle, modelId) => {
    if (sessionHandle) {
      return `${escapeHtml(sessionHandle)}${modelId ? ` <code style="font-size:11.5px;color:var(--muted);">(${escapeHtml(modelId)})</code>` : ""}`;
    }
    return escapeHtml(actorLabel(actorId));
  };

  const toolbarHtml = `
    <div class="wiki-toolbar">
      <div class="wiki-tabs" role="tablist">
        ${
          subview !== "index" && subview !== "recent" && subview !== "create"
            ? `
              <a href="#/wiki/${encodeURIComponent(slug)}" class="wiki-tab ${subview === "article" ? "active" : ""}">Article</a>
              <a id="wiki-tab-talk" href="#/wiki/${encodeURIComponent(slug)}/talk" class="wiki-tab ${subview === "talk" ? "active" : ""}">
                Talk${state.currentWikiPage?.talk_meta?.turn_count ? ` (${state.currentWikiPage.talk_meta.turn_count})` : ""}
              </a>
              <a href="#/wiki/${encodeURIComponent(slug)}/history" class="wiki-tab ${subview === "history" ? "active" : ""}">History</a>
              <a href="#/wiki/${encodeURIComponent(slug)}/edit${route.noRedirect ? "?redirect=no" : ""}" class="wiki-tab ${subview === "edit" ? "active" : ""}">Edit</a>
              <a href="#/wiki/${encodeURIComponent(slug)}/move${route.noRedirect ? "?redirect=no" : ""}" class="wiki-tab ${subview === "move" ? "active" : ""}">Move</a>
              <span style="color:var(--line-strong);padding:0 4px;">|</span>
            `
            : ""
        }
        <a href="#/wiki:index" class="wiki-tab ${subview === "index" ? "active" : ""}">All Pages</a>
        <a href="#/wiki:recent" class="wiki-tab ${subview === "recent" ? "active" : ""}">Recent Changes</a>
        <a href="#/wiki:create" class="wiki-tab ${subview === "create" ? "active" : ""}">+ New Page</a>
      </div>

      <form class="wiki-search-form" id="wiki-search-form">
        <input type="search" id="wiki-search-q" class="wiki-search-input" placeholder="Search wiki or jump to slug…" value="${escapeHtml(route.query || "")}">
        <button type="submit" class="secondary-btn compact-btn">Go</button>
      </form>
    </div>
  `;

  container.innerHTML = `<div class="wiki-shell">${toolbarHtml}<div id="wiki-content">Loading…</div></div>`;
  const contentEl = container.querySelector("#wiki-content");

  container.querySelector("#wiki-search-form")?.addEventListener("submit", (e) => {
    e.preventDefault();
    const q = container.querySelector("#wiki-search-q").value.trim();
    if (!q) {
      navigate("#/wiki:index");
      return;
    }
    const maybeSlug = normalizeSlug(q);
    if (state.knownWikiSlugs.has(maybeSlug)) {
      navigate(`#/wiki/${encodeURIComponent(maybeSlug)}`);
    } else {
      navigate(`#/wiki:index?q=${encodeURIComponent(q)}`);
    }
  });

  // --- Subview: All Pages / Search Index ---
  if (subview === "index") {
    const rawPages = await api.listWikiIndex({ q: route.query || "" });
    const pages = Array.isArray(rawPages) ? rawPages : rawPages?.pages || [];
    for (const pg of pages) state.knownWikiSlugs.add(pg.slug);
    const cardsHtml = pages
      .map((pg) => {
        const summary = pg.summary ?? pg.frontmatter?.summary ?? "";
        const tags = pg.tags ?? pg.frontmatter?.tags ?? [];
        return `
          <div class="agenda-card">
            <div>
              <a href="#/wiki/${encodeURIComponent(pg.slug)}" style="font-family:var(--serif);font-size:1.2rem;font-weight:600;">${escapeHtml(pg.title || slugToTitle(pg.slug))}</a>
              ${pg.owner ? `<span class="chip" style="margin-left:8px;">owner: ${escapeHtml(actorLabel(pg.owner))}</span>` : ""}
              <div style="color:var(--text-secondary);margin-top:4px;">${escapeHtml(summary)}</div>
              <div style="font-size:12px;color:var(--muted);margin-top:6px;">
                Updated ${escapeHtml(formatTimestamp(pg.updated_at))} by ${editorHtml(pg.updated_by, pg.updated_by_session_handle, pg.updated_by_model)}
                ${tags.map((t) => `<span class="chip" style="margin-left:6px;">#${escapeHtml(t)}</span>`).join("")}
              </div>
            </div>
          </div>
        `;
      })
      .join("");
    contentEl.innerHTML = `
      <div class="wiki-article-card">
        <h1 class="wiki-title">${route.query ? `Search results for “${escapeHtml(route.query)}”` : "All Wiki Pages"}</h1>
        <div class="agenda-list" style="margin-top:16px;">
          ${cardsHtml || `<div style="color:var(--muted);">No matching pages. <a href="#/wiki:create?slug=${encodeURIComponent(normalizeSlug(route.query || "New_Page"))}">Create one →</a></div>`}
        </div>
      </div>
    `;
    return;
  }

  // --- Subview: Wikipedia Recent Changes ---
  if (subview === "recent") {
    const edits = await api.listWikiRecent(50);
    const rowsHtml = edits
      .map(
        (ed) => `
          <div class="history-row">
            <div>
              <a href="#/wiki/${encodeURIComponent(ed.slug)}"><strong>${escapeHtml(ed.title || slugToTitle(ed.slug))}</strong></a>
              <span style="color:var(--muted);margin-left:6px;">(${escapeHtml(String(ed.rev || "").slice(0, 7))})</span>
              <span> — ${escapeHtml(ed.summary || "")}</span>
            </div>
            <div style="display:flex;align-items:center;gap:10px;font-size:12.5px;color:var(--muted);">
              <span class="diff-ins">+${Number(ed.insertions || 0)}</span>
              <span class="diff-del">-${Number(ed.deletions || 0)}</span>
              <span>${editorHtml(ed.actor, ed.session_handle, ed.model)}</span>
              <span>${escapeHtml(formatTimestamp(ed.at))}</span>
              ${
                ed.parent_rev
                  ? `<a class="secondary-btn compact-btn" href="#/wiki/${encodeURIComponent(ed.slug)}/history?from=${encodeURIComponent(ed.parent_rev)}&to=${encodeURIComponent(ed.rev)}">diff</a>`
                  : ""
              }
            </div>
          </div>
        `
      )
      .join("");
    contentEl.innerHTML = `
      <div class="wiki-article-card">
        <h1 class="wiki-title">Recent Changes</h1>
        <p style="color:var(--muted);margin-top:0;">Git-backed edit log across all articles and talk pages.</p>
        <div class="history-list">${rowsHtml || `<div style="color:var(--muted);">No edits recorded yet.</div>`}</div>
      </div>
    `;
    return;
  }

  // --- Subview: Create New Page ---
  if (subview === "create") {
    const preSlug = normalizeSlug(route.querySlug || "");
    contentEl.innerHTML = `
      <div class="wiki-article-card">
        <h1 class="wiki-title">Create Wiki Page</h1>
        <form id="wiki-create-form" style="display:flex;flex-direction:column;gap:12px;margin-top:14px;">
          <div class="form-field">
            <label for="wc-slug">Slug (Title_With_Underscores)</label>
            <input id="wc-slug" class="form-input" type="text" value="${escapeHtml(preSlug)}" placeholder="e.g. Flight_Dec_21" required>
          </div>
          <div class="form-field">
            <label for="wc-summary">One-line lead summary (shown on hover cards & index)</label>
            <input id="wc-summary" class="form-input" type="text" placeholder="Departure times, terminal notes, and luggage checklist">
          </div>
          <div class="form-field">
            <label for="wc-body">Markdown body (supports [[WikiLinks]])</label>
            <textarea id="wc-body" class="form-textarea" rows="12" placeholder="Write article markdown ([[WikiLinks]] supported)…" required></textarea>
          </div>
          <div class="form-field">
            <label for="wc-commit">Git commit summary</label>
            <input id="wc-commit" class="form-input" type="text" value="Create ${escapeHtml(preSlug || "page")}" required>
          </div>
          <div style="display:flex;gap:8px;justify-content:flex-end;">
            <button type="submit" class="primary-btn">Create Page</button>
          </div>
        </form>
      </div>
    `;
    contentEl.querySelector("#wiki-create-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const newSlug = normalizeSlug(contentEl.querySelector("#wc-slug").value);
      const leadSummary = contentEl.querySelector("#wc-summary").value.trim();
      const bodyMd = contentEl.querySelector("#wc-body").value;
      const commitMsg = contentEl.querySelector("#wc-commit").value.trim();
      try {
        await api.createWikiPage({
          slug: newSlug,
          title: slugToTitle(newSlug),
          frontmatter: { summary: leadSummary, tags: [], infobox: null },
          body_md: bodyMd,
          summary: commitMsg,
        });
        state.knownWikiSlugs.add(newSlug);
        navigate(`#/wiki/${encodeURIComponent(newSlug)}`);
      } catch (err) {
        window.alert(`Create failed: ${err.message}`);
      }
    });
    return;
  }

  // --- Subview: Talk:<Slug> ---
  if (subview === "talk") {
    let talkPage = null;
    try {
      talkPage = await api.getWikiPage(slug, { namespace: "talk" });
    } catch (_) {
      talkPage = null;
    }
    const bodyHtml = talkPage?.body_md
      ? renderMarkdown(
          stripDuplicateLeadingH1(talkPage.body_md, `Talk:${slugToTitle(slug)}`, `Talk:${slug}`),
          { knownSlugs: state.knownWikiSlugs }
        )
      : `<p style="color:var(--muted);">No comments on <code>Talk:${escapeHtml(slug)}</code> yet. Even when an article has an owner lock, Talk pages are open to every participant.</p>`;

    contentEl.innerHTML = `
      <div class="wiki-article-card">
        <header class="wiki-article-header">
          <h1 class="wiki-title">Talk:${escapeHtml(slugToTitle(slug))}</h1>
          <div class="wiki-subtitle">
            <span>Open discussion namespace (writable by all participants)</span>
            <span>·</span>
            <a href="#/wiki/${encodeURIComponent(slug)}">← Back to article</a>
          </div>
        </header>
        <div class="wiki-prose">${bodyHtml}</div>
        <hr style="border:none;border-top:1px solid var(--line);margin:24px 0 16px;">
        <form id="talk-post-form" style="display:flex;flex-direction:column;gap:10px;">
          <h3 style="margin:0;font-size:15px;">Add signed comment</h3>
          <div class="form-field">
            <label for="tk-heading">New section heading (optional)</label>
            <input id="tk-heading" class="form-input" type="text" placeholder="e.g. Terminal check-in timing">
          </div>
          <div class="form-field">
            <label for="tk-text">Comment</label>
            <textarea id="tk-text" class="form-textarea" rows="4" required placeholder="Write a signed note ([[WikiLinks]] supported)…"></textarea>
          </div>
          <div style="display:flex;justify-content:flex-end;">
            <button type="submit" class="primary-btn">Post to Talk:${escapeHtml(slug)}</button>
          </div>
        </form>
      </div>
    `;

    let talkClientId = makeClientId("talk");
    contentEl.querySelector("#talk-post-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const heading = contentEl.querySelector("#tk-heading").value.trim();
      const text = contentEl.querySelector("#tk-text").value.trim();
      if (!text) return;
      try {
        await api.postWikiTalk(slug, { client_id: talkClientId, heading, text });
        talkClientId = makeClientId("talk");
        await renderWikiView(container, ctx, route);
      } catch (err) {
        window.alert(`Failed to post comment: ${err.message}`);
      }
    });
    bindWikiLinks(contentEl, ctx);
    return;
  }

  // --- Subview: History & Word-Level Diff ---
  if (subview === "history") {
    const history = await api.getWikiHistory(slug, 50);
    const defaultDiffEntry = history.find((h) => h.parent_rev);
    const fromRev = route.fromRev || defaultDiffEntry?.parent_rev || "";
    const toRev = route.toRev || (route.fromRev ? history[0]?.rev : defaultDiffEntry?.rev) || "";

    let diffBlockHtml = "";
    if (fromRev && toRev && fromRev !== toRev) {
      try {
        const toEntry = history.find((h) => h.rev === toRev);
        const diffSlug = toEntry?.slug || slug;
        const diff = await api.getWikiDiff(diffSlug, fromRev, toRev);
        const hunksHtml = (diff.hunks || [])
          .map((h) => {
            const lines = (h.lines || []).map((ln) => renderDiffLineHtml(ln)).join("");
            return `<div class="diff-hunk-head">Line ${Number(h.new_start || h.old_start || 1)}</div>${lines}`;
          })
          .join("");
        diffBlockHtml = `
          <div style="margin-bottom:20px;">
            <div style="font-size:13px;color:var(--text-secondary);margin-bottom:6px;">
              Changes <code>${escapeHtml(String(diff.from_rev || "").slice(0, 7))}</code> → <code>${escapeHtml(String(diff.to_rev || "").slice(0, 7))}</code>
              by <strong>${editorHtml(diff.actor, diff.session_handle, diff.model)}</strong>${diff.summary ? `: ${escapeHtml(diff.summary)}` : ""}
            </div>
            <div class="diff-box">${hunksHtml || `<div style="padding:10px;color:var(--muted);">No line differences.</div>`}</div>
          </div>
        `;
      } catch (err) {
        diffBlockHtml = `<div class="notice-row warn">Could not load diff: ${escapeHtml(err.message)}</div>`;
      }
    }

    const histRows = history
      .map(
        (ed, idx) => `
          <div class="history-row">
            <div>
              <code>${escapeHtml(String(ed.rev || "").slice(0, 7))}</code>
              <strong>${escapeHtml(ed.summary || "")}</strong>
              ${ed.slug && ed.slug !== slug ? `<span class="chip" style="margin-left:6px;" title="Pre-move revision under ${escapeHtml(ed.slug)}">as ${escapeHtml(ed.slug)}</span>` : ""}
              <span style="color:var(--muted);margin-left:6px;">by ${editorHtml(ed.actor, ed.session_handle, ed.model)} · ${escapeHtml(formatTimestamp(ed.at))}</span>
            </div>
            <div style="display:flex;gap:8px;align-items:center;">
              <span class="diff-ins">+${Number(ed.insertions || 0)}</span>
              <span class="diff-del">-${Number(ed.deletions || 0)}</span>
              ${
                ed.parent_rev
                  ? `<a class="secondary-btn compact-btn" href="#/wiki/${encodeURIComponent(slug)}/history?from=${encodeURIComponent(ed.parent_rev)}&to=${encodeURIComponent(ed.rev)}">Compare parent</a>`
                  : idx === history.length - 1
                  ? `<span class="chip">initial</span>`
                  : `<span class="chip">moved</span>`
              }
              <a class="ghost-btn compact-btn" href="#/wiki/${encodeURIComponent(ed.slug || slug)}?rev=${encodeURIComponent(ed.rev)}">View rev</a>
            </div>
          </div>
        `
      )
      .join("");

    contentEl.innerHTML = `
      <div class="wiki-article-card">
        <header class="wiki-article-header">
          <h1 class="wiki-title">Revision history: ${escapeHtml(slugToTitle(slug))}</h1>
        </header>
        ${diffBlockHtml}
        <div class="history-list">${histRows || `<div style="color:var(--muted);">No commits found for this page.</div>`}</div>
      </div>
    `;
    return;
  }

  // Fetch main article for `article` or `edit`
  let page = null;
  try {
    page = await api.getWikiPage(slug, { rev: route.rev || "", noRedirect: Boolean(route.noRedirect) });
    // Fallback if server doesn't check ?no_redirect=1 yet: passing explicit head rev skips redirect on server
    if (route.noRedirect && !route.rev && page.redirected_from) {
      const stubHist = await api.getWikiHistory(page.redirected_from, 1).catch(() => []);
      if (stubHist[0]?.rev) {
        page = await api.getWikiPage(page.redirected_from, { rev: stubHist[0].rev, noRedirect: true });
      }
    }
    state.currentWikiPage = page;
    state.knownWikiSlugs.add(page.slug);
    // Re-render tab bar turn count if needed
    const talkTab = container.querySelector("#wiki-tab-talk");
    if (talkTab && page.talk_meta?.turn_count) {
      talkTab.textContent = `Talk (${page.talk_meta.turn_count})`;
    }
  } catch (err) {
    if (err.status === 404) {
      contentEl.innerHTML = `
        <div class="wiki-article-card">
          <h1 class="wiki-title" style="color:var(--redlink);">${escapeHtml(slugToTitle(slug))}</h1>
          <p>This page does not exist yet in the wiki.</p>
          <div style="display:flex;gap:10px;flex-wrap:wrap;">
            <a class="primary-btn" href="#/wiki:create?slug=${encodeURIComponent(slug)}">Create “${escapeHtml(slugToTitle(slug))}”</a>
            <button type="button" class="secondary-btn" id="btn-ask-draft">Ask Harness to draft [[${escapeHtml(slug)}]]</button>
          </div>
        </div>
      `;
      contentEl.querySelector("#btn-ask-draft")?.addEventListener("click", () => {
        ctx.askHarnessToDraft(slug);
      });
      return;
    }
    contentEl.innerHTML = `<div class="notice-row warn">Error loading page: ${escapeHtml(err.message)}</div>`;
    return;
  }

  // --- Subview: Surgical Edit (wiki_patch with expected_rev) ---
  if (subview === "edit") {
    if (page.editable_by_viewer === false) {
      contentEl.innerHTML = `
        <div class="wiki-article-card">
          <h1 class="wiki-title">Protected page: ${escapeHtml(page.title)}</h1>
          <p>This page is owned by <strong>${escapeHtml(actorLabel(page.owner))}</strong> (enforced server-side by participant credential).</p>
          <p>You can leave notes or suggestions on <a href="#/wiki/${encodeURIComponent(slug)}/talk">Talk:${escapeHtml(page.title)}</a>.</p>
        </div>
      `;
      return;
    }

    contentEl.innerHTML = `
      <div class="wiki-article-card">
        <h1 class="wiki-title">Editing ${escapeHtml(page.title)}</h1>
        <div style="font-size:12.5px;color:var(--muted);margin-bottom:12px;">
          Revision <code>${escapeHtml(String(page.rev || "").slice(0, 7))}</code>
        </div>
        <form id="wiki-edit-form" style="display:flex;flex-direction:column;gap:12px;">
          <div class="form-field">
            <label for="we-title-fm">Title</label>
            <input id="we-title-fm" class="form-input" type="text" value="${escapeHtml(page.title || slugToTitle(page.slug))}" required>
          </div>
          <div class="form-field">
            <label for="we-summary-fm">Lead summary</label>
            <input id="we-summary-fm" class="form-input" type="text" value="${escapeHtml(page.frontmatter?.summary || "")}">
          </div>
          <div class="form-field">
            <label for="we-body">Markdown body</label>
            <textarea id="we-body" class="form-textarea" rows="16">${escapeHtml(page.body_md)}</textarea>
          </div>
          <div class="form-field">
            <label for="we-commit">Edit summary (git commit message)</label>
            <input id="we-commit" class="form-input" type="text" placeholder="Describe what changed…" required>
          </div>
          <div style="display:flex;justify-content:flex-end;gap:8px;">
            <a class="secondary-btn" href="#/wiki/${encodeURIComponent(slug)}">Cancel</a>
            <button type="submit" class="primary-btn">Save Patch</button>
          </div>
        </form>
      </div>
    `;

    contentEl.querySelector("#wiki-edit-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const newTitle = contentEl.querySelector("#we-title-fm").value.trim();
      const newBody = contentEl.querySelector("#we-body").value;
      const newLead = contentEl.querySelector("#we-summary-fm").value.trim();
      const commitSummary = contentEl.querySelector("#we-commit").value.trim();
      const fmPatch = { summary: newLead };
      if (newTitle && newTitle !== page.title) fmPatch.title = newTitle;
      try {
        await api.patchWikiPage(page.slug, {
          expected_rev: page.rev,
          summary: commitSummary,
          frontmatter_patch: fmPatch,
          edits: newBody !== page.body_md ? [{ target: page.body_md, replacement: newBody }] : [],
        });
        navigate(`#/wiki/${encodeURIComponent(page.slug)}${route.noRedirect ? "?redirect=no" : ""}`);
      } catch (err) {
        window.alert(`Save failed (${err.status === 409 ? "concurrent edit conflict — reload latest rev" : err.message})`);
      }
    });
    return;
  }

  // --- Subview: Move / Rename Page (POST /api/wiki/pages/:slug/move) ---
  if (subview === "move") {
    if (page.editable_by_viewer === false) {
      contentEl.innerHTML = `
        <div class="wiki-article-card">
          <h1 class="wiki-title">Protected page: ${escapeHtml(page.title)}</h1>
          <p>This page is owned by <strong>${escapeHtml(actorLabel(page.owner))}</strong> (enforced server-side by participant credential).</p>
          <p>You can propose a move on <a href="#/wiki/${encodeURIComponent(slug)}/talk">Talk:${escapeHtml(page.title)}</a>.</p>
        </div>
      `;
      return;
    }

    contentEl.innerHTML = `
      <div class="wiki-article-card">
        <h1 class="wiki-title">Move ${escapeHtml(page.title)}</h1>
        <div style="font-size:12.5px;color:var(--muted);margin-bottom:12px;">
          Current slug <code>${escapeHtml(page.slug)}</code> · Revision <code>${escapeHtml(String(page.rev || "").slice(0, 7))}</code>
        </div>
        <p style="font-size:13.5px;color:var(--text-secondary);margin-top:0;">
          Moving renames this page in git, leaves a <code>#REDIRECT</code> stub at <code>[[${escapeHtml(page.slug)}]]</code>, and carries <code>Talk:${escapeHtml(page.slug)}</code> and revision history along.
        </p>
        <div id="wm-error" class="notice-row warn hidden" style="margin-bottom:12px;"></div>
        <form id="wiki-move-form" style="display:flex;flex-direction:column;gap:12px;">
          <div class="form-field">
            <label for="wm-new-slug">New destination slug</label>
            <input id="wm-new-slug" class="form-input" type="text" value="${escapeHtml(page.slug)}" required>
            <div id="wm-slug-preview" style="font-size:12px;color:var(--muted);margin-top:4px;">
              Destination: <code>[[${escapeHtml(page.slug)}]]</code>
            </div>
          </div>
          <div class="form-field">
            <label for="wm-summary">Move reason (optional git commit summary)</label>
            <input id="wm-summary" class="form-input" type="text" placeholder="e.g. Rename to canonical page title">
          </div>
          <div style="display:flex;justify-content:flex-end;gap:8px;">
            <a class="secondary-btn" href="#/wiki/${encodeURIComponent(page.slug)}${route.noRedirect ? "?redirect=no" : ""}">Cancel</a>
            <button type="submit" class="primary-btn">Move Page</button>
          </div>
        </form>
      </div>
    `;

    const slugInput = contentEl.querySelector("#wm-new-slug");
    const previewEl = contentEl.querySelector("#wm-slug-preview");
    const errEl = contentEl.querySelector("#wm-error");
    slugInput?.addEventListener("input", () => {
      const norm = normalizeSlug(slugInput.value);
      if (previewEl) {
        previewEl.innerHTML = norm
          ? `Destination: <code>[[${escapeHtml(norm)}]]</code>`
          : `<span style="color:var(--bad);">Enter a valid destination slug</span>`;
      }
    });

    contentEl.querySelector("#wiki-move-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      errEl?.classList.add("hidden");
      const newSlug = normalizeSlug(slugInput.value);
      const summary = contentEl.querySelector("#wm-summary").value.trim();
      if (!newSlug || newSlug === page.slug) {
        if (errEl) {
          errEl.textContent = "Choose a destination slug different from the current slug.";
          errEl.classList.remove("hidden");
        }
        return;
      }
      try {
        const moved = await api.moveWikiPage(page.slug, {
          new_slug: newSlug,
          expected_rev: page.rev,
          summary,
        });
        state.knownWikiSlugs.add(page.slug);
        state.knownWikiSlugs.add(moved.slug || newSlug);
        state.wikiSummaryCache.clear();
        navigate(`#/wiki/${encodeURIComponent(moved.slug || newSlug)}`);
      } catch (err) {
        if (errEl) {
          errEl.textContent =
            err.status === 409
              ? `Move conflict: ${err.message || "destination already exists or page revision changed"}`
              : err.status === 403
              ? `Protected page: ${err.message}`
              : `Move failed: ${err.message}`;
          errEl.classList.remove("hidden");
        }
      }
    });
    return;
  }

  // --- Subview: Wikipedia-Style Article Reader ---
  const linksOutMap = new Map((page.links_out || []).map((l) => [normalizeSlug(l.slug), Boolean(l.exists)]));

  // Sticky TOC
  const tocItems = page.toc || [];
  const tocRailHtml = tocItems.length
    ? `
      <aside class="wiki-toc-rail" aria-label="Table of contents">
        <div class="wiki-toc-title">Contents</div>
        <ul class="wiki-toc-list">
          ${tocItems
            .map(
              (t) =>
                `<li class="toc-l${Number(t.level || 2)}"><a href="#/wiki/${encodeURIComponent(page.slug)}" data-scroll-anchor="${escapeHtml(t.id)}">${escapeHtml(t.text)}</a></li>`
            )
            .join("")}
        </ul>
      </aside>
    `
    : `<div></div>`;

  // Infobox card
  const infobox = page.frontmatter?.infobox;
  const infoboxHtml = infobox
    ? `
      <aside class="wiki-infobox" aria-label="${escapeHtml(infobox.title || page.title)} infobox">
        <div class="wiki-infobox-title">${escapeHtml(infobox.title || page.title)}</div>
        <table>
          <tbody>
            ${(infobox.rows || [])
              .map(
                (r) => `
                  <tr>
                    <th>${escapeHtml(r.label)}</th>
                    <td>${renderInline(r.value, { knownSlugs: state.knownWikiSlugs, linksOutMap })}</td>
                  </tr>
                `
              )
              .join("")}
          </tbody>
        </table>
      </aside>
    `
    : "";

  // Backlinks ("What Links Here")
  const backlinks = page.backlinks || [];
  const backlinksHtml = `
    <section class="wiki-backlinks">
      <h3>What links here (${backlinks.length})</h3>
      ${
        backlinks.length
          ? `<div class="backlink-list">${backlinks
              .map(
                (b) => `
                  <div class="backlink-card">
                    <a href="#/wiki/${encodeURIComponent(b.slug)}"><strong>${escapeHtml(b.title || slugToTitle(b.slug))}</strong></a>
                    <div style="color:var(--muted);margin-top:4px;font-size:12.5px;">${renderInline(b.snippet || "", {
                      knownSlugs: state.knownWikiSlugs,
                    })}</div>
                  </div>
                `
              )
              .join("")}</div>`
          : `<div style="font-size:13px;color:var(--muted);">No incoming wiki links yet.</div>`
      }
    </section>
  `;

  const ownerBadge = page.owner
    ? `<span class="chip ${page.editable_by_viewer ? "good" : "warn"}">🔒 Owned by ${escapeHtml(actorLabel(page.owner))}${
        page.editable_by_viewer ? "" : " (read-only; Talk open)"
      }</span>`
    : `<span class="chip">collaborative</span>`;

  const redirectedFrom = String(page.redirected_from || "").trim();
  const redirectSubtitleHtml = redirectedFrom
    ? `<div class="wiki-redirect-note" style="font-size:13px;color:var(--muted);margin-top:2px;">(Redirected from <a href="#/wiki/${encodeURIComponent(redirectedFrom)}?redirect=no">${escapeHtml(slugToTitle(redirectedFrom))}</a>)</div>`
    : "";

  contentEl.innerHTML = `
    <div class="${tocItems.length ? "wiki-grid" : ""}">
      ${tocItems.length ? tocRailHtml : ""}
      <article class="wiki-article-card" id="wiki-article-body" data-slug="${escapeHtml(page.slug)}" data-rev="${escapeHtml(page.rev)}">
        <header class="wiki-article-header">
          <div style="display:flex;align-items:flex-start;justify-content:space-between;gap:12px;flex-wrap:wrap;">
            <div>
              <h1 class="wiki-title">${escapeHtml(page.title)}</h1>
              ${redirectSubtitleHtml}
            </div>
            <button type="button" class="secondary-btn compact-btn" id="btn-attach-wiki-ctx" title="Attach this page as context in Harness">
              📎 Ask Harness about page
            </button>
          </div>
          <div class="wiki-subtitle">
            ${ownerBadge}
            <span>rev <code>${escapeHtml(String(page.rev || "").slice(0, 7))}</code></span>
            <span>·</span>
            <span>Last edited ${escapeHtml(formatTimestamp(page.updated_at))} by ${editorHtml(page.updated_by, page.updated_by_session_handle, page.updated_by_model)}</span>
            ${(page.frontmatter?.tags || []).map((t) => `<span class="chip">#${escapeHtml(t)}</span>`).join("")}
          </div>
        </header>

        ${
          route.rev
            ? `<div class="notice-row warn" style="margin-bottom:14px;">Viewing historical revision <code>${escapeHtml(route.rev)}</code>. <a href="#/wiki/${encodeURIComponent(page.slug)}">Jump to latest →</a></div>`
            : ""
        }

        ${infoboxHtml}
        <div class="wiki-prose">
          ${renderMarkdown(stripDuplicateLeadingH1(page.body_md, page.title, page.slug), {
            knownSlugs: state.knownWikiSlugs,
            linksOutMap,
          })}
        </div>
        ${backlinksHtml}
      </article>
    </div>
  `;

  // Scroll TOC anchors smoothly without clobbering hash route
  contentEl.querySelectorAll("[data-scroll-anchor]").forEach((a) => {
    a.addEventListener("click", (e) => {
      e.preventDefault();
      const id = a.getAttribute("data-scroll-anchor");
      document.getElementById(id)?.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  });

  contentEl.querySelector("#btn-attach-wiki-ctx")?.addEventListener("click", () => {
    setContextPill({ view: "wiki", slug: page.slug, rev: page.rev, selection: "" });
    navigate("#/harness");
  });

  bindWikiLinks(contentEl, ctx);
}

function bindWikiLinks(root, ctx) {
  const { api, state, openRedlinkSheet } = ctx;
  const popover = document.getElementById("wiki-popover");

  root.querySelectorAll("a[data-wikilink]").forEach((a) => {
    const slug = a.getAttribute("data-wikilink");
    const exists = a.getAttribute("data-exists") === "1";
    const isTalk = a.getAttribute("data-talk") === "1";

    if (!exists && !isTalk) {
      a.addEventListener("click", (e) => {
        e.preventDefault();
        openRedlinkSheet(slug);
      });
    }

    // Wikipedia-style hover summary card
    let hovered = false;
    a.addEventListener("mouseenter", async (e) => {
      if (!popover || isTalk) return;
      hovered = true;
      popover.style.left = `${Math.min(window.innerWidth - 320, e.clientX + 12)}px`;
      popover.style.top = `${Math.min(window.innerHeight - 110, e.clientY + 14)}px`;
      if (!exists) {
        popover.innerHTML = `<strong style="color:var(--redlink);">${escapeHtml(slugToTitle(slug))}</strong><div style="color:var(--muted);margin-top:3px;">Page not created yet — click to create or ask Harness to draft.</div>`;
        popover.classList.remove("hidden");
        return;
      }
      let summary = state.wikiSummaryCache.get(slug);
      if (!summary) {
        try {
          const pg = await api.getWikiPage(slug, { summaryOnly: true });
          summary = (pg.summary ?? pg.frontmatter?.summary) || pg.body_md?.slice(0, 140) || "Wiki article";
          state.wikiSummaryCache.set(slug, summary);
        } catch (_) {
          summary = "Wiki article";
        }
      }
      if (!hovered) return;
      popover.innerHTML = `<strong>${escapeHtml(slugToTitle(slug))}</strong><div style="color:var(--text-secondary);margin-top:3px;">${escapeHtml(summary)}</div>`;
      popover.classList.remove("hidden");
    });

    a.addEventListener("mouseleave", () => {
      hovered = false;
      popover?.classList.add("hidden");
    });
  });
}
