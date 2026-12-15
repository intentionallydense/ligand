import { escapeHtml, renderMarkdown } from "./markdown.js";
import { makeClientId, insertItemBySeq, sortItemsBySeq, MAX_ATTACHMENTS, BLOB_UPLOAD_MAX } from "./api.js";
import { formatTokenCount, formatExactTokens, formatCachePct, renderTokenSpan } from "./usage.js";

function formatClock(iso) {
  if (!iso) return "";
  try {
    const d = new Date(iso);
    return d.toISOString().replace("T", " ").slice(11, 16) + "Z";
  } catch (_) {
    return "";
  }
}

function formatBytes(n) {
  const b = Number(n || 0);
  if (b < 1024) return `${b} B`;
  if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KB`;
  return `${(b / (1024 * 1024)).toFixed(1)} MB`;
}

function renderApprovalPreview(preview) {
  if (!preview || typeof preview !== "object") {
    return `<div class="approval-preview">No preview attached.</div>`;
  }
  if (preview.kind === "command") {
    return `
      <div class="approval-preview">
        <div style="color:var(--muted);font-size:11.5px;margin-bottom:3px;">cwd: ${escapeHtml(preview.cwd || ".")}</div>
        <div><strong>$ ${escapeHtml(preview.cmd || "")}</strong></div>
      </div>
    `;
  }
  if (preview.kind === "diff") {
    const hunks = (preview.hunks || [])
      .map((h) => {
        const lines = (h.lines || [])
          .map((ln) => {
            const cls = ln.startsWith("+") ? "op-add" : ln.startsWith("-") ? "op-del" : "op-eq";
            return `<div class="diff-line ${cls}"><span>${escapeHtml(ln)}</span></div>`;
          })
          .join("");
        return `<div class="diff-hunk-head">${escapeHtml(h.header || "@@")}</div>${lines}`;
      })
      .join("");
    return `
      <div class="approval-preview" style="padding:0;">
        <div class="diff-hunk-head">Target: <strong>${escapeHtml(preview.target || "")}</strong></div>
        ${hunks}
      </div>
    `;
  }
  if (preview.kind === "outbound") {
    return `
      <div class="approval-preview">
        <div><strong>${escapeHtml(preview.channel || "outbound")}</strong> → <code>${escapeHtml(preview.recipient || "")}</code></div>
        <div style="margin-top:6px;white-space:pre-wrap;">${escapeHtml(preview.body_preview || "")}</div>
      </div>
    `;
  }
  if (preview.kind === "grant") {
    return `
      <div class="approval-preview">
        Requesting capability grant: <strong>${escapeHtml(preview.grant_kind || "spend")}</strong>
        ${preview.requested_usd != null ? ` up to <strong>$${Number(preview.requested_usd).toFixed(2)}</strong>` : ""}
      </div>
    `;
  }
  return `<div class="approval-preview">${escapeHtml(JSON.stringify(preview))}</div>`;
}

function normalizeProjectPath(raw) {
  const s = String(raw || "").trim();
  if (!s) return "/home/iodide";
  if (s === "/") return "/";
  return s.replace(/\/+$/, "") || "/";
}

function projectDisplayName(path) {
  const norm = normalizeProjectPath(path);
  if (norm === "/") return "/";
  return norm.split("/").pop() || norm;
}

function buildProjectGroups(state) {
  const groups = new Map();
  const ensureGroup = (rawPath, meta = {}) => {
    const path = normalizeProjectPath(rawPath);
    let g = groups.get(path);
    if (!g) {
      g = {
        path,
        name: meta.name || projectDisplayName(path),
        is_git: Boolean(meta.is_git),
        sessions: [],
      };
      groups.set(path, g);
    } else {
      if (meta.is_git) g.is_git = true;
      if (meta.name && !g.name) g.name = meta.name;
    }
    return g;
  };

  for (const p of state.projects || []) {
    if (p?.path) ensureGroup(p.path, p);
  }
  for (const p of state.pinnedProjects || []) {
    if (p?.path) ensureGroup(p.path, p);
  }
  for (const s of state.sessions || []) {
    const g = ensureGroup(s.placement?.path || "/home/iodide");
    g.sessions.push(s);
  }
  return Array.from(groups.values());
}

async function quickCreateSessionInPath(rawPath, container, ctx) {
  const { state, api, refreshSession } = ctx;
  const path = normalizeProjectPath(rawPath);
  const active = (state.sessions || []).find((s) => s.id === state.activeSessionId) || state.sessions?.[0] || null;
  const defaultModelId = state.models?.[0]?.id || "deepseek-v4.1-flash";
  const model = state.preferredModel || active?.model || defaultModelId;
  const placement = api.demoMode
    ? { kind: "sandbox", workspace: "worktree", path }
    : { kind: "tin", path };

  const created = await api.createSession({
    model,
    placement,
    mode: "bypass",
  });
  if (!state.sessions.some((s) => s.id === created.id)) {
    state.sessions.unshift(created);
  }
  state.activeSessionId = created.id;
  state.mobileSidebarOpen = false;
  state.collapsedProjects?.delete(path);
  await refreshSession(created.id);
  container.querySelector("#composer-input")?.focus();
}

function cssEsc(s) {
  const str = String(s ?? "");
  return typeof CSS !== "undefined" && typeof CSS.escape === "function"
    ? CSS.escape(str)
    : str.replace(/["\\]/g, "\\$&");
}

function getLatestStepsAndToolResults(items) {
  let latestSteps = null;
  const toolResultsByCallId = new Map();
  for (const it of items) {
    if (it.type === "steps" && Array.isArray(it.steps)) latestSteps = it;
    if (it.type === "tool_result" && it.call_id) toolResultsByCallId.set(it.call_id, it);
  }
  return { latestSteps, toolResultsByCallId };
}

export function selectRecalls(items) {
  const recalls = (items || []).filter((it) => it && it.type === "recall" && !it.cancelled);
  return recalls
    .filter(
      (r) =>
        !recalls.some(
          (o) =>
            o !== r &&
            Number(o.level || 1) > Number(r.level || 1) &&
            Number(o.from_seq || 0) <= Number(r.from_seq || 0) &&
            Number(r.to_seq || 0) <= Number(o.to_seq || 0)
        )
    )
    .sort((a, b) => Number(a.from_seq || 0) - Number(b.from_seq || 0));
}

function renderSidebarGroupsHtml(state, active) {
  const projectGroups = buildProjectGroups(state);
  return projectGroups
    .map((proj) => {
      const collapsed = state.collapsedProjects?.has(proj.path);
      const chevron = collapsed ? "▸" : "▾";
      const gitBadge = proj.is_git ? `<span class="project-git-badge">git</span>` : "";
      const countBadge = collapsed && proj.sessions.length ? `<span class="project-count">${proj.sessions.length}</span>` : "";
      const sesHtml = !collapsed
        ? proj.sessions
            .map((s) => {
              const isAct = active && s.id === active.id;
              const placeTag = s.placement?.kind === "tin" ? "on tin" : s.placement?.workspace || "sandbox";
              const stateBadge =
                s.state === "awaiting_approval"
                  ? `<span class="chip warn">approval</span>`
                  : s.state === "running"
                  ? `<span class="chip accent">running</span>`
                  : "";
              return `
                <button type="button" class="session-item ${isAct ? "active" : ""}" data-select-session="${escapeHtml(s.id)}">
                  <div class="session-item-title">
                    <span class="session-item-name">${escapeHtml(s.title || s.id)}</span>
                    <span class="session-item-badge">${stateBadge}</span>
                  </div>
                  <div class="session-item-meta">
                    ${s.handle ? `<code class="session-item-handle">${escapeHtml(s.handle)}</code><span>·</span>` : ""}
                    <span>${escapeHtml(placeTag)}</span>
                    <span>·</span>
                    <span class="session-item-model">${escapeHtml(s.model || "")}</span>
                  </div>
                </button>
              `;
            })
            .join("")
        : "";

      return `
        <div class="project-group" data-project-path="${escapeHtml(proj.path)}">
          <div class="project-header">
            <button type="button" class="project-toggle" data-toggle-project="${escapeHtml(proj.path)}" title="${escapeHtml(proj.path)}">
              <span class="project-chevron" aria-hidden="true">${chevron}</span>
              <span class="project-name">${escapeHtml(proj.name)}</span>
              ${gitBadge}
              ${countBadge}
            </button>
            <button type="button" class="project-new-btn" data-new-in-project="${escapeHtml(proj.path)}" title="New session in ${escapeHtml(proj.name)}" aria-label="New session in ${escapeHtml(proj.name)}">+</button>
          </div>
          ${sesHtml ? `<div class="project-sessions">${sesHtml}</div>` : ""}
        </div>
      `;
    })
    .join("");
}

export function isImageAttachment(a) {
  if (!a || typeof a !== "object") return false;
  if (String(a.mime || "").toLowerCase().startsWith("image/")) return true;
  return /\.(png|jpe?g|gif|webp)$/i.test(String(a.name || ""));
}

function attachmentUrl(a) {
  if (!a) return "";
  if (a.preview_url) return a.preview_url;
  if (a.blob_id) return `/api/blobs/${encodeURIComponent(a.blob_id)}`;
  return "";
}

function formatAttachmentMeta(a) {
  if (!a) return "";
  const parts = [];
  if (a.width && a.height) parts.push(`${a.width}×${a.height}`);
  if (typeof a.size === "number" && a.size > 0) parts.push(formatBytes(a.size));
  return parts.join(" · ");
}

function renderImageAttachmentCard(a) {
  const url = attachmentUrl(a);
  const name = a.name || a.blob_id || "image";
  const meta = formatAttachmentMeta(a);
  return `
    <figure class="msg-img-card">
      <button type="button" class="msg-img-thumb-btn" data-open-image="${escapeHtml(url)}" data-img-name="${escapeHtml(name)}" data-img-meta="${escapeHtml(meta)}" title="View full image: ${escapeHtml(name)}">
        <img src="${escapeHtml(url)}" alt="${escapeHtml(name)}" loading="lazy">
      </button>
      <figcaption class="msg-img-caption">
        <span class="msg-img-name" title="${escapeHtml(name)}">${escapeHtml(name)}</span>
        ${meta ? `<span class="msg-img-meta">${escapeHtml(meta)}</span>` : ""}
      </figcaption>
    </figure>
  `;
}

function renderAttachmentsHtml(attachments, extraImgClass = "") {
  const list = Array.isArray(attachments) ? attachments : [];
  if (!list.length) return "";
  const images = list.filter(isImageAttachment);
  const files = list.filter((a) => !isImageAttachment(a));
  const imgHtml = images.length
    ? `<div class="msg-attachments-images${extraImgClass ? ` ${extraImgClass}` : ""}">${images.map(renderImageAttachmentCard).join("")}</div>`
    : "";
  const fileHtml = files.length
    ? `<div class="msg-attachments-files">${files
        .map(
          (a) =>
            `<a class="chip" href="/api/blobs/${encodeURIComponent(a.blob_id)}" target="_blank" rel="noopener noreferrer">📎 ${escapeHtml(a.name || a.blob_id)}</a>`
        )
        .join("")}</div>`
    : "";
  return `${imgHtml}${fileHtml}`;
}

export function renderModelOptionsHtml(models, connections, selectedId) {
  const list = Array.isArray(models) && models.length ? models : selectedId ? [{ id: selectedId, label: selectedId }] : [];
  const connById = new Map((connections || []).map((c) => [c.id, c]));
  const distinctConns = new Set(list.map((m) => m.connection || "").filter(Boolean));
  const formatOptLabel = (m) => `${m.label || m.id}${m.vision === true ? " · vision" : ""}`;
  if (distinctConns.size <= 1) {
    return list
      .map((m) => `<option value="${escapeHtml(m.id)}" ${m.id === selectedId ? "selected" : ""}>${escapeHtml(formatOptLabel(m))}</option>`)
      .join("");
  }
  const byGroup = new Map();
  for (const m of list) {
    const cid = m.connection || "_other";
    if (!byGroup.has(cid)) byGroup.set(cid, []);
    byGroup.get(cid).push(m);
  }
  return Array.from(byGroup.entries())
    .map(([cid, groupModels]) => {
      const label = connById.get(cid)?.label || (cid === "_other" ? "Other" : cid);
      const opts = groupModels
        .map((m) => `<option value="${escapeHtml(m.id)}" ${m.id === selectedId ? "selected" : ""}>${escapeHtml(formatOptLabel(m))}</option>`)
        .join("");
      return `<optgroup label="${escapeHtml(label)}">${opts}</optgroup>`;
    })
    .join("");
}

function getSelectedModelInfo(state, active) {
  const modelId = active?.model || state?.preferredModel || state?.models?.[0]?.id || "";
  const meta = (state?.models || []).find((m) => m.id === modelId) || null;
  return { modelId, meta };
}

export function renderComposerTrayHtml(state, active) {
  const cp = state.composerContext;
  const pending = state.pendingAttachments || [];
  const { modelId, meta } = getSelectedModelInfo(state, active);
  const showVisionWarn = pending.length > 0 && meta && meta.vision === false;
  const visionWarnHtml = showVisionWarn
    ? `
      <div class="composer-vision-warn" id="composer-vision-warn" role="alert">
        <span>⚠ <code>${escapeHtml(modelId)}</code> cannot see images — the server will send a text placeholder unless you switch to a vision model.</span>
      </div>
    `
    : "";

  const errHtml = state.composerAttachError
    ? `
      <div class="composer-attach-error" id="composer-attach-error" role="alert">
        <span>${escapeHtml(state.composerAttachError)}</span>
        <button type="button" class="ghost-btn compact-btn" id="btn-clear-att-err" style="min-height:20px;padding:0 5px;" aria-label="Dismiss error">✕</button>
      </div>
    `
    : "";

  const composerPillHtml = cp
    ? `
      <span class="context-pill">
        <span>📎 Context: <strong>${escapeHtml(cp.view)}</strong>${cp.slug ? `/${escapeHtml(cp.slug)}` : ""}${
        cp.selection ? ` (“${escapeHtml(cp.selection.slice(0, 42))}${cp.selection.length > 42 ? "…" : ""}”)` : ""
      }</span>
        <button type="button" class="ghost-btn compact-btn" id="btn-clear-ctx" style="min-height:20px;padding:0 4px;" aria-label="Remove context">✕</button>
      </span>
    `
    : "";

  const pendingFilesHtml = pending
    .map((a, idx) => {
      const url = attachmentUrl(a);
      const isImg = isImageAttachment(a);
      const metaText = formatAttachmentMeta(a);
      const name = a.name || a.blob_id || "image";
      return `
        <div class="composer-img-pill" data-att-idx="${idx}">
          ${
            isImg && url
              ? `<img class="composer-img-thumb" src="${escapeHtml(url)}" alt="${escapeHtml(name)}">`
              : `<span class="composer-img-icon" aria-hidden="true">📎</span>`
          }
          <div class="composer-img-info">
            <span class="composer-img-name" title="${escapeHtml(name)}">${escapeHtml(name)}</span>
            ${metaText ? `<span class="composer-img-meta">${escapeHtml(metaText)}</span>` : ""}
          </div>
          <button type="button" class="ghost-btn compact-btn composer-img-rm" data-rm-att="${idx}" title="Remove attachment" aria-label="Remove ${escapeHtml(name)}">✕</button>
        </div>
      `;
    })
    .join("");

  const pillsHtml =
    composerPillHtml || pendingFilesHtml
      ? `<div class="composer-pills">${composerPillHtml}${pendingFilesHtml}</div>`
      : "";

  return `${visionWarnHtml}${errHtml}${pillsHtml}`;
}

function formatToolArgsText(tool, argsObj, canonical = "") {
  const obj = argsObj && typeof argsObj === "object" ? argsObj : {};
  const cmd = String(obj.command || obj.cmd || "").replace(/\s+/g, " ").trim();
  if (cmd) return `$ ${obj.command || obj.cmd}`;
  if (tool === "notes_update" && typeof obj.notes === "string") return obj.notes;
  return canonical || JSON.stringify(obj, null, 2);
}

export function renderSingleItemHtml(it, { participantById, knownSlugs, toolResultsByCallId, openDetails, activeSession = null }) {
  if (!it) return "";
  if (it.type === "steps") return ""; // shown in inspector & compact steps bar
  if (it.type === "tool_result" && it.call_id) return ""; // paired inside tool_call card

  const seqAttr =
    typeof it.seq === "number" && Number.isFinite(it.seq) ? ` data-item-seq="${it.seq}"` : "";

  const actor = participantById?.get(it.actor);
  // /api/participants contains only humans + external agents (sylvia, mica, weft);
  // internal session turns (!actor) display session.handle + (it.model || session.model).
  const actorName = actor
    ? actor.display
    : activeSession?.handle || it.actor || "session";
  const actorKind = actor
    ? actor.kind === "agent"
      ? it.model || actor.model || "agent"
      : "human"
    : it.model || activeSession?.model || "";

  if (it.type === "message") {
    // Stop-hook feedback arrives as a user-role message with hook_feedback: "Stop" (docs/wire.md:334).
    // Render as a compact system hook note card, NEVER as the human speaking.
    if (it.hook_feedback) {
      const fbLabel = typeof it.hook_feedback === "string" ? it.hook_feedback : "Hook";
      return `
        <div class="notice-row hook-feedback-row" data-item-id="${escapeHtml(it.id)}"${seqAttr}>
          <div class="hook-feedback-head">
            <span class="hook-notice-badge">⚙ ${escapeHtml(fbLabel)} hook feedback</span>
            <span class="hook-feedback-time">${escapeHtml(formatClock(it.at))}</span>
          </div>
          <div class="hook-feedback-body msg-body">${renderMarkdown(it.text || "", { knownSlugs })}</div>
        </div>
      `;
    }

    const isQueued = Boolean(it.queued && !it.cancelled);
    const isCancelled = Boolean(it.cancelled);
    const isHookBlocked = typeof it.hook_blocked === "string" && Boolean(it.hook_blocked);
    const isSteer = it.role === "user" && Boolean(it.steered || it.delivery === "steer") && !isQueued && !isCancelled;
    const hookContextList = Array.isArray(it.hook_context) ? it.hook_context.filter(Boolean) : [];
    const cv = it.context_view;
    const cvHtml = cv
      ? `
        <div>
          <a href="${cv.view === "wiki" && cv.slug ? `#/wiki/${encodeURIComponent(cv.slug)}` : `#/${encodeURIComponent(cv.view || "wiki")}`}" class="context-pill">
            <span>📎 ${escapeHtml(cv.view)}${cv.slug ? `: ${escapeHtml(cv.slug.replace(/_/g, " "))}` : ""}${cv.rev ? ` @ ${escapeHtml(cv.rev.slice(0, 7))}` : ""}</span>
            ${cv.selection ? `<span class="context-pill-quote">“${escapeHtml(cv.selection)}”</span>` : ""}
          </a>
        </div>
      `
      : "";
    const hctxKey = `hctx:${it.id}`;
    const hctxHtml = hookContextList.length
      ? `
        <details class="hook-context-details" data-detail-key="${escapeHtml(hctxKey)}" ${openDetails?.has(hctxKey) ? "open" : ""}>
          <summary>⚙ Hook context (${hookContextList.length})</summary>
          <div class="hook-context-content">${escapeHtml(hookContextList.join("\n\n"))}</div>
        </details>
      `
      : "";
    const attHtml = renderAttachmentsHtml(it.attachments);
    const statusChips = [
      isQueued ? `<span class="chip accent queued-pill">queued</span>` : "",
      isCancelled ? `<span class="chip muted-chip">cancelled</span>` : "",
      isHookBlocked ? `<span class="chip bad">blocked by hook</span>` : "",
      isSteer ? `<span class="chip warn">steer</span>` : "",
    ]
      .filter(Boolean)
      .join("");
    const cancelBtn = isQueued
      ? `<button type="button" class="ghost-btn compact-btn cancel-queued-btn" data-cancel-queued="${escapeHtml(it.id)}" title="Cancel queued message">✕ Cancel</button>`
      : "";
    const blockedCalloutHtml = isHookBlocked
      ? `<div class="hook-blocked-callout">Blocked (model did not see this): ${escapeHtml(it.hook_blocked)}</div>`
      : "";
    const cardClasses = [
      "msg-card",
      `role-${escapeHtml(it.role || "assistant")}`,
      isQueued ? "msg-queued" : "",
      isCancelled ? "msg-cancelled" : "",
      isHookBlocked ? "msg-hook-blocked" : "",
    ]
      .filter(Boolean)
      .join(" ");

    return `
      <article class="${cardClasses}" data-item-id="${escapeHtml(it.id)}"${seqAttr}>
        <div class="msg-head">
          <span class="actor-badge">
            ${escapeHtml(actorName)}
            ${actorKind ? `<span class="actor-kind">${escapeHtml(actorKind)}</span>` : ""}
            ${statusChips}
          </span>
          <span class="msg-head-right">
            ${cancelBtn}
            <span>${escapeHtml(formatClock(it.at))}</span>
          </span>
        </div>
        ${cvHtml}
        ${hctxHtml}
        <div class="msg-body">${it.text ? renderMarkdown(it.text, { knownSlugs }) : ""}</div>
        ${attHtml}
        ${blockedCalloutHtml}
      </article>
    `;
  }

  if (it.type === "thinking") {
    const detailKey = `think:${it.id}`;
    const isOpen = openDetails?.has(detailKey);
    const modelNote = !actor && actorKind ? ` (${escapeHtml(actorKind)})` : "";
    return `
      <details class="thinking-box" data-item-id="${escapeHtml(it.id)}"${seqAttr} data-detail-key="${escapeHtml(detailKey)}" ${isOpen ? "open" : ""}>
        <summary>
          <span>${escapeHtml(actorName)}${modelNote} thinking${it.redacted ? " (redacted)" : ""}</span>
          <span>${escapeHtml(formatClock(it.at))}</span>
        </summary>
        <div class="thinking-content">${it.redacted ? "Thinking content redacted by provider." : escapeHtml(it.text || "")}</div>
      </details>
    `;
  }

  if (it.type === "tool_call") {
    const res = toolResultsByCallId?.get(it.call_id);
    // Preserve status === "denied" even when paired tool_result { ok: false } exists!
    const status =
      it.status === "denied" ? "denied" : res ? (res.ok ? "done" : "error") : it.status || "running";
    const isDenied = status === "denied";
    const isDeniedByHook = it.denied_by === "hook";
    const denyReason = it.denied_reason || (isDenied ? res?.summary || "" : "");
    const statusCls = status === "done" ? "good" : status === "error" || status === "denied" ? "bad" : "warn";
    const statusLabel = isDenied && isDeniedByHook ? "denied by hook" : status;
    const riskHtml = (it.risk || []).map((r) => `<span class="chip warn">${escapeHtml(r)}</span>`).join(" ");
    const blobHtml = res?.body_ref
      ? `<div style="margin-top:6px;"><a href="/api/blobs/${encodeURIComponent(res.body_ref.blob_id)}" target="_blank" rel="noopener noreferrer">Download full output (${Math.round((res.body_ref.size || 0) / 1024)} KB)</a></div>`
      : "";
    const args = it.args && typeof it.args === "object" ? it.args : {};
    const hasHookArgs = Boolean(it.hook_args && typeof it.hook_args === "object");
    const effectiveArgs = hasHookArgs ? it.hook_args : args;
    const cmdText = String(effectiveArgs.command || effectiveArgs.cmd || "").replace(/\s+/g, " ").trim();
    const recallQuery = typeof effectiveArgs.query === "string" ? effectiveArgs.query.trim() : "";
    const targetHint = cmdText
      ? `$ ${cmdText.length > 78 ? cmdText.slice(0, 75) + "…" : cmdText}`
      : it.tool === "notes_update" && typeof effectiveArgs.notes === "string"
      ? `${effectiveArgs.notes.length} chars`
      : it.tool === "session_recall"
      ? recallQuery
        ? `"${recallQuery.length > 48 ? recallQuery.slice(0, 45) + "…" : recallQuery}"`
        : effectiveArgs.call_id || ""
      : it.tool === "view_image"
      ? effectiveArgs.path || args.path || ""
      : effectiveArgs.slug && effectiveArgs.new_slug
      ? `[[${effectiveArgs.slug}]] → [[${effectiveArgs.new_slug}]]`
      : effectiveArgs.slug
      ? `[[${effectiveArgs.slug}]]`
      : effectiveArgs.path || effectiveArgs.file || "";
    const hookRewrittenChipHtml = hasHookArgs
      ? `<span class="chip warn" title="PreToolUse hook modified tool arguments">hook-rewritten</span>`
      : "";
    const toolAtts = Array.isArray(res?.attachments) ? res.attachments : [];
    const imgCountChipHtml = toolAtts.length
      ? `<span class="chip" title="Attached image${toolAtts.length > 1 ? "s" : ""}">🖼 ${toolAtts.length}</span>`
      : "";
    const bytesChipHtml =
      typeof res?.bytes === "number" && res.bytes >= 2048
        ? `<span class="chip" title="${res.bytes} bytes">${escapeHtml(formatBytes(res.bytes))}</span>`
        : "";
    const spillHtml = res?.spill
      ? `<div class="tool-spill-meta">Full output (${escapeHtml(formatBytes(res.bytes || 0))}) saved at <code>${escapeHtml(res.spill)}</code></div>`
      : "";
    const toolAttsHtml = toolAtts.length
      ? `<div class="tool-attachments">${renderAttachmentsHtml(toolAtts, "tool-attachments-images")}</div>`
      : "";
    const denyCalloutHtml = denyReason
      ? `<div class="tool-hook-denied">${isDeniedByHook ? "⚙ Denied by hook: " : "Denied: "}${escapeHtml(denyReason)}</div>`
      : "";
    const toolBodyText = hasHookArgs
      ? `--- effective args (hook-rewritten) ---\n${formatToolArgsText(it.tool, it.hook_args, "")}\n\n--- original args ---\n${formatToolArgsText(it.tool, args, it.args_canonical)}`
      : formatToolArgsText(it.tool, args, it.args_canonical);
    const summaryNote = denyReason
      ? ` — ${escapeHtml(denyReason.length > 120 ? denyReason.slice(0, 117) + "…" : denyReason)}`
      : res?.summary && !cmdText
      ? ` — ${escapeHtml(res.summary)}`
      : "";
    const detailKey = `tool:${it.id}`;
    const isOpen = openDetails?.has(detailKey);
    return `
      <details class="tool-box${isDenied ? " tool-denied" : ""}" data-item-id="${escapeHtml(it.id)}"${seqAttr} data-call-id="${escapeHtml(it.call_id || "")}" data-detail-key="${escapeHtml(detailKey)}" ${isOpen ? "open" : ""}>
        <summary>
          <span class="tool-summary-title"><code>${escapeHtml(it.tool || "tool")}</code>${targetHint ? ` <code style="color:var(--text-secondary);font-weight:400;">${escapeHtml(targetHint)}</code>` : ""}${summaryNote}</span>
          <span style="display:inline-flex;gap:6px;align-items:center;flex-shrink:0;">${riskHtml}${hookRewrittenChipHtml}${imgCountChipHtml}${bytesChipHtml}<span class="chip ${statusCls}">${escapeHtml(statusLabel)}</span></span>
        </summary>
        ${denyCalloutHtml}
        <div class="tool-content">${escapeHtml(toolBodyText)}${
      res ? `\n\n--- output ---\n${escapeHtml(res.text || res.summary || "")}` : ""
    }</div>
        ${toolAttsHtml}
        ${spillHtml}
        ${blobHtml}
      </details>
    `;
  }

  if (it.type === "recall") {
    const detailKey = `recall:${it.id}`;
    const isOpen = openDetails?.has(detailKey);
    const lvl = Number(it.level || 1);
    const turnSpan =
      it.from_turn != null && it.to_turn != null
        ? it.from_turn === it.to_turn
          ? `turn ${it.from_turn}`
          : `turns ${it.from_turn}–${it.to_turn}`
        : `seq ${it.from_seq ?? "?"}–${it.to_seq ?? "?"}`;
    return `
      <details class="recall-box" data-item-id="${escapeHtml(it.id)}"${seqAttr} data-detail-key="${escapeHtml(detailKey)}" ${isOpen ? "open" : ""}>
        <summary>
          <span class="recall-summary-title">Memory: ${escapeHtml(turnSpan)} <span class="chip">L${lvl}</span></span>
          <span style="display:inline-flex;gap:6px;align-items:center;">${
            it.model ? `<code>${escapeHtml(it.model)}</code>` : ""
          }<span>${escapeHtml(formatClock(it.at))}</span></span>
        </summary>
        <div class="recall-content">${renderMarkdown(it.text || "", { knownSlugs })}</div>
      </details>
    `;
  }

  if (it.type === "notice") {
    if (it.kind === "hook") {
      const isHookWarn = /\b(error|failed|blocked|timeout|timed out|stopped|ending)\b/i.test(String(it.text || ""));
      const evLabel = it.event ? ` (${escapeHtml(it.event)})` : "";
      return `<div class="notice-row hook-notice ${isHookWarn ? "warn" : ""}" data-item-id="${escapeHtml(it.id)}"${seqAttr}><span class="hook-notice-badge">⚙ hook${evLabel}</span><span class="hook-notice-text">${escapeHtml(it.text || "")}</span></div>`;
    }
    const isWarn = it.kind === "budget_warn" || it.kind === "rate_limit";
    return `<div class="notice-row ${isWarn ? "warn" : ""}" data-item-id="${escapeHtml(it.id)}"${seqAttr}><span>ℹ ${escapeHtml(it.text || "")}</span></div>`;
  }

  if (it.type === "approval") {
    const decided = Boolean(it.decision);
    const scopeLabel = it.session_scope_label || "Allow similar calls for this session";
    return `
      <section class="approval-card ${decided ? "resolved" : ""}" data-item-id="${escapeHtml(it.id)}"${seqAttr} data-approval-id="${escapeHtml(it.id)}">
        <div class="approval-head">
          <div class="approval-title">
            <span>${decided ? "✓ Approval resolved" : "🔒 Approval requested"}</span>
            <span style="font-weight:400;color:var(--text-secondary);">— ${escapeHtml(it.reason || "")}</span>
          </div>
          <span class="chip ${decided ? "good" : "warn"}">${decided ? escapeHtml(it.decision.choice) : "awaiting decision"}</span>
        </div>
        ${renderApprovalPreview(it.preview)}
        ${
          decided
            ? `<div style="font-size:12.5px;color:var(--muted);">Decided <strong>${escapeHtml(it.decision.choice)}</strong> by ${escapeHtml(
                participantById.get(it.decision.by)?.display || it.decision.by || ""
              )}${it.decision.note ? ` — “${escapeHtml(it.decision.note)}”` : ""}</div>`
            : `
              <div class="approval-actions">
                <button type="button" class="good-btn" data-apr-choice="allow_once" data-apr-id="${escapeHtml(it.id)}">Approve once</button>
                <button type="button" class="primary-btn" data-apr-choice="allow_session" data-apr-id="${escapeHtml(it.id)}">${escapeHtml(scopeLabel)}</button>
                <button type="button" class="danger-btn" data-apr-toggle-steer="${escapeHtml(it.id)}">Deny / Steer…</button>
              </div>
              <div class="approval-steer-row hidden" id="steer-row-${escapeHtml(it.id)}">
                <input type="text" class="approval-steer-input" id="steer-note-${escapeHtml(it.id)}" placeholder="Optional redirect note (e.g. 'Don't push yet — add router return first')">
                <button type="button" class="danger-btn" data-apr-choice="deny" data-apr-id="${escapeHtml(it.id)}">Send Deny</button>
              </div>
            `
        }
      </section>
    `;
  }

  return "";
}

function renderCompactStepsHtml(latestSteps, state) {
  if (!latestSteps || !latestSteps.steps?.length) return "";
  const doneCount = latestSteps.steps.filter((s) => s.state === "done").length;
  const doing = latestSteps.steps.find((s) => s.state === "doing");
  const isOpen = state.openDetails ? state.openDetails.has("steps-pinned") : Boolean(state.stepsExpanded);
  const rows = latestSteps.steps
    .map((st) => {
      const icon = st.state === "done" ? "✓" : st.state === "doing" ? "▸" : "○";
      return `<li class="step-row ${escapeHtml(st.state)}"><span>${icon}</span><span>${escapeHtml(st.text)}</span></li>`;
    })
    .join("");
  return `
    <details class="steps-pinned" data-detail-key="steps-pinned" ${isOpen ? "open" : ""}>
      <summary class="steps-summary">
        <span>Steps (${doneCount}/${latestSteps.steps.length})${doing ? ` — ${escapeHtml(doing.text)}` : ""}</span>
        <span style="font-size:11.5px;color:var(--muted);">toggle</span>
      </summary>
      <ul class="steps-list">${rows}</ul>
    </details>
  `;
}

function extractActivityEntries(items, toolResultsByCallId) {
  const dedup = new Map();
  for (const it of items) {
    if (it.type !== "tool_call") continue;
    const args = it.args && typeof it.args === "object" ? it.args : {};
    const tool = String(it.tool || "tool");
    const res = toolResultsByCallId.get(it.call_id);
    const status =
      it.status === "denied" ? "denied" : res ? (res.ok ? "done" : "error") : it.status || "running";
    let kind = "tool";
    let label = tool;
    let href = "";
    let title = it.args_canonical || tool;

    const filePath = args.path || args.file || args.file_path || args.target;
    if (tool === "wiki_move" && args.slug && args.new_slug) {
      kind = "wiki";
      label = `${String(args.slug).replace(/_/g, " ")} → ${String(args.new_slug).replace(/_/g, " ")}`;
      href = `#/wiki/${encodeURIComponent(args.new_slug)}`;
      title = `${tool}(${args.slug} -> ${args.new_slug})`;
    } else if (tool.startsWith("wiki_") && args.slug) {
      kind = "wiki";
      label = String(args.slug).replace(/_/g, " ");
      href = `#/wiki/${encodeURIComponent(args.slug)}`;
      title = `${tool}(${args.slug})`;
    } else if (typeof filePath === "string" && filePath.trim()) {
      kind = "file";
      label = filePath.trim();
      title = `${tool}: ${label}`;
    } else if (tool === "bash" || typeof args.command === "string" || typeof args.cmd === "string") {
      kind = "cmd";
      const rawCmd = String(args.command || args.cmd || "").trim().split("\n")[0];
      label = rawCmd.length > 58 ? `${rawCmd.slice(0, 58)}…` : rawCmd || tool;
      title = rawCmd || tool;
    }

    const key = `${kind}:${label}`;
    dedup.delete(key);
    dedup.set(key, { kind, label, href, title, status, tool });
  }
  return Array.from(dedup.values()).reverse().slice(0, 25);
}

function renderInspectorNotesHtml(active, state) {
  if (!active) return "";
  const notesText = typeof active.notes === "string" ? active.notes : "";
  const isEditing = state?.notesEditingSessionId === active.id;
  if (isEditing) {
    const draft = typeof state.notesDraft === "string" ? state.notesDraft : notesText;
    const remoteChanged = notesText !== (state.notesBaseValue ?? notesText);
    return `
      <div class="inspector-heading">
        <span>Notes</span>
        <span id="notes-char-count" class="chip ${draft.length > 6000 ? "bad" : ""}">${draft.length}/6000</span>
      </div>
      <div id="notes-remote-notice" class="notice-row warn ${remoteChanged ? "" : "hidden"}" style="font-size:11.5px;padding:6px 8px;">
        <span>Agent updated notes —</span>
        <button type="button" class="ghost-btn compact-btn" id="btn-reload-remote-notes">Load latest</button>
      </div>
      <textarea id="inspector-notes-textarea" class="form-textarea inspector-notes-textarea" rows="8" maxlength="6000" placeholder="Working summary: goal, key decisions, current state, next steps (Markdown, ≤ 6000 chars)…">${escapeHtml(draft)}</textarea>
      <div id="notes-save-error" class="notice-row warn hidden" style="font-size:11.5px;padding:6px 8px;"></div>
      <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;">
        <span style="font-size:11px;color:var(--muted);">⌘↵ save · Esc cancel</span>
        <div style="display:inline-flex;gap:6px;">
          <button type="button" class="secondary-btn compact-btn" id="btn-cancel-session-notes">Cancel</button>
          <button type="button" class="primary-btn compact-btn" id="btn-save-session-notes">Save</button>
        </div>
      </div>
    `;
  }

  const bodyHtml = notesText.trim()
    ? `<div class="inspector-notes-body">${renderMarkdown(notesText, { knownSlugs: state?.knownWikiSlugs })}</div>`
    : `<div class="inspector-empty">Agent working notes (<code>notes_update</code>). Click <strong>+ Add</strong> to seed or edit any time.</div>`;

  return `
    <div class="inspector-heading">
      <span>Notes</span>
      <span style="display:inline-flex;align-items:center;gap:6px;">
        ${notesText.trim() ? `<span class="chip" title="${notesText.length} / 6000 chars">${notesText.length}c</span>` : ""}
        <button type="button" class="ghost-btn compact-btn" id="btn-edit-session-notes">${notesText.trim() ? "Edit" : "+ Add"}</button>
      </span>
    </div>
    ${bodyHtml}
  `;
}

function renderSessionDynamicChipsHtml(active) {
  if (!active) return "";
  const grantsHtml = (active.grants || [])
    .map((g) => {
      if (g.kind === "spend") {
        return `<span class="chip good" title="Per-session broker spend cap">spend $${Number(g.spent_usd || 0).toFixed(2)} / $${Number(g.budget_usd || 0).toFixed(2)}</span>`;
      }
      return `<span class="chip warn">${escapeHtml(g.kind)}</span>`;
    })
    .join("");
  const stateChip =
    active.state === "running"
      ? `<span class="chip accent">running</span>`
      : active.state === "awaiting_approval"
      ? `<span class="chip warn">awaiting approval</span>`
      : "";
  const taintChip = active.taint
    ? `<span class="chip warn" title="Untrusted external content read this turn; outward tools require approval">tainted</span>`
    : "";
  const ctxTokens = active.usage?.context_tokens;
  const ctxChip =
    ctxTokens !== null && ctxTokens !== undefined
      ? `<span class="chip usage-ctx-chip" title="Latest turn prompt context size (${escapeHtml(formatExactTokens(ctxTokens))} tokens)">ctx ${escapeHtml(formatTokenCount(ctxTokens))}</span>`
      : "";
  return `${stateChip}${taintChip}${ctxChip}${grantsHtml}`;
}

function renderInspectorUsageHtml(active) {
  const u = active?.usage;
  if (!u || typeof u !== "object") return "";
  const cachePct = formatCachePct(u.cached_tokens, u.prompt_tokens);
  const byKind = u.by_kind && typeof u.by_kind === "object" ? u.by_kind : {};
  const kindOrder = ["turn", "fold", "title"];
  const kindKeys = [
    ...kindOrder.filter((k) => byKind[k]),
    ...Object.keys(byKind).filter((k) => !kindOrder.includes(k)),
  ];
  const byKindHtml =
    kindKeys.length > 1
      ? `
        <div class="inspector-subsection">
          <div class="inspector-subheading"><span>By kind</span></div>
          <div class="inspector-usage-kinds">
            ${kindKeys
              .map((k) => {
                const kt = byKind[k];
                const unrep = kt.unreported > 0 ? ` · ${kt.unreported} unrep` : "";
                return `
                  <div class="inspector-usage-kind-row">
                    <span class="chip">${escapeHtml(k)}</span>
                    <span class="inspector-usage-kind-meta">${Number(kt.calls || 0)}×${escapeHtml(unrep)} · ${renderTokenSpan(kt.total_tokens)}</span>
                  </div>
                `;
              })
              .join("")}
          </div>
        </div>
      `
      : "";

  return `
    <div class="inspector-section" id="inspector-usage-section">
      <div class="inspector-heading">
        <span>Usage</span>
        <a href="#/usage?session=${encodeURIComponent(active.id)}" class="inspector-usage-link">Usage details →</a>
      </div>
      <dl class="inspector-kv inspector-usage-kv">
        <div class="inspector-kv-row">
          <dt>Context</dt>
          <dd>${renderTokenSpan(u.context_tokens)}</dd>
        </div>
        <div class="inspector-kv-row">
          <dt>Prompt</dt>
          <dd>${renderTokenSpan(u.prompt_tokens)} <span class="inspector-usage-sep">/</span> cached ${renderTokenSpan(u.cached_tokens)}${
            cachePct ? ` <span class="inspector-usage-pct">(${escapeHtml(cachePct)})</span>` : ""
          }</dd>
        </div>
        <div class="inspector-kv-row">
          <dt>Completion</dt>
          <dd>${renderTokenSpan(u.completion_tokens)} <span class="inspector-usage-sep">/</span> reasoning ${renderTokenSpan(u.reasoning_tokens)}</dd>
        </div>
        <div class="inspector-kv-row">
          <dt>Total</dt>
          <dd>${renderTokenSpan(u.total_tokens, "tok-strong")}</dd>
        </div>
        <div class="inspector-kv-row">
          <dt>Calls</dt>
          <dd><span class="tok-num">${Number(u.calls || 0).toLocaleString("en-US")}</span>${
            u.unreported > 0
              ? ` <span class="chip warn usage-unrep-chip">${u.unreported} unreported</span>`
              : ""
          }</dd>
        </div>
      </dl>
      ${byKindHtml}
    </div>
  `;
}

function renderInspectorLiveHtml(active, items, latestSteps, toolResultsByCallId, state) {
  const place = active.placement || { kind: "sandbox", workspace: "worktree", path: "" };
  const isTin = place.kind === "tin";

  // 0. Coarsest Recall Tiling ("What the agent remembers")
  const tiledRecalls = selectRecalls(items);
  const memoriesSectionHtml = tiledRecalls.length
    ? `
      <div class="inspector-section">
        <div class="inspector-heading">
          <span>What agent remembers</span>
          <span class="chip">${tiledRecalls.length}</span>
        </div>
        <div class="inspector-recall-list">
          ${tiledRecalls
            .map((r) => {
              const key = `insp-recall:${r.id}`;
              const isOpen = state?.openDetails?.has(key);
              const lvl = Number(r.level || 1);
              const span =
                r.from_turn != null && r.to_turn != null
                  ? r.from_turn === r.to_turn
                    ? `Turn ${r.from_turn}`
                    : `Turns ${r.from_turn}–${r.to_turn}`
                  : `Seq ${r.from_seq ?? "?"}–${r.to_seq ?? "?"}`;
              return `
                <details class="inspector-recall-card" data-detail-key="${escapeHtml(key)}" ${isOpen ? "open" : ""}>
                  <summary>
                    <span>${escapeHtml(span)}</span>
                    <span class="chip">L${lvl}</span>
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

  // 1. Steps section
  let stepsBody = `<div class="inspector-empty">No active checklist yet.</div>`;
  let stepsBadge = "";
  if (latestSteps && latestSteps.steps?.length) {
    const doneCount = latestSteps.steps.filter((s) => s.state === "done").length;
    stepsBadge = `<span class="chip">${doneCount}/${latestSteps.steps.length}</span>`;
    stepsBody = `
      <ul class="steps-list inspector-steps-list">
        ${latestSteps.steps
          .map((st) => {
            const icon = st.state === "done" ? "✓" : st.state === "doing" ? "▸" : "○";
            return `<li class="step-row ${escapeHtml(st.state)}"><span>${icon}</span><span>${escapeHtml(st.text)}</span></li>`;
          })
          .join("")}
      </ul>
    `;
  }

  // 2. Activity / Files & Commands Touched
  const activities = extractActivityEntries(items, toolResultsByCallId);
  const activityBody = activities.length
    ? `
      <ul class="activity-list">
        ${activities
          .map((act) => {
            const icon = act.kind === "file" ? "📄" : act.kind === "wiki" ? "📖" : act.kind === "cmd" ? "⌘" : "⚙";
            const dotCls = act.status === "done" ? "good" : act.status === "error" || act.status === "denied" ? "bad" : "warn";
            const labelHtml = act.href
              ? `<a href="${act.href}" class="activity-label">${escapeHtml(act.label)}</a>`
              : `<span class="activity-label ${act.kind === "cmd" || act.kind === "file" ? "mono" : ""}">${escapeHtml(act.label)}</span>`;
            return `
              <li class="activity-row" title="${escapeHtml(act.title)}">
                <span class="activity-icon" aria-hidden="true">${icon}</span>
                ${labelHtml}
                <span class="activity-dot ${dotCls}" title="${escapeHtml(act.status)}"></span>
              </li>
            `;
          })
          .join("")}
      </ul>
    `
    : `<div class="inspector-empty">No files or commands touched yet.</div>`;

  // 3. Session & Queue Info
  const queuedItems = items.filter((it) => it.type === "message" && it.queued && !it.cancelled);
  const grantsHtml = (active.grants || []).length
    ? (active.grants || [])
        .map((g) => {
          if (g.kind === "spend") {
            return `<span class="chip good">spend $${Number(g.spent_usd || 0).toFixed(2)} / $${Number(g.budget_usd || 0).toFixed(2)}</span>`;
          }
          return `<span class="chip warn">${escapeHtml(g.kind)}</span>`;
        })
        .join(" ")
    : `<span class="inspector-muted">none</span>`;

  const queuedHtml = queuedItems.length
    ? `
      <div class="inspector-subsection">
        <div class="inspector-subheading">
          <span>Queued Messages</span>
          <span class="chip accent">${queuedItems.length}</span>
        </div>
        <ul class="inspector-queue-list">
          ${queuedItems
            .map((q) => {
              const snippet = String(q.text || "").trim().replace(/\s+/g, " ");
              const short = snippet.length > 72 ? `${snippet.slice(0, 72)}…` : snippet || "(attachment)";
              return `
                <li class="inspector-queue-item">
                  <span class="inspector-queue-text" title="${escapeHtml(snippet)}">${escapeHtml(short)}</span>
                  <button type="button" class="ghost-btn compact-btn cancel-queued-btn" data-cancel-queued="${escapeHtml(q.id)}" title="Cancel queued message" aria-label="Cancel queued message">✕</button>
                </li>
              `;
            })
            .join("")}
        </ul>
      </div>
    `
    : "";

  const stateChipCls =
    active.state === "running"
      ? "accent"
      : active.state === "awaiting_approval" || active.state === "rate_limited"
      ? "warn"
      : "good";

  const usageSectionHtml = renderInspectorUsageHtml(active);

  return `
    ${memoriesSectionHtml}

    <div class="inspector-section">
      <div class="inspector-heading">
        <span>Steps</span>
        ${stepsBadge}
      </div>
      ${stepsBody}
    </div>

    <div class="inspector-section">
      <div class="inspector-heading">
        <span>Activity</span>
        ${activities.length ? `<span class="chip">${activities.length}</span>` : ""}
      </div>
      ${activityBody}
    </div>

    ${usageSectionHtml}

    <div class="inspector-section">
      <div class="inspector-heading">
        <span>Session</span>
        <span class="chip ${stateChipCls}">${escapeHtml(active.state || "idle")}</span>
      </div>
      <dl class="inspector-kv">
        ${
          active.handle
            ? `
              <div class="inspector-kv-row">
                <dt>Handle</dt>
                <dd><code id="inspector-session-handle">${escapeHtml(active.handle)}</code></dd>
              </div>
            `
            : ""
        }
        <div class="inspector-kv-row">
          <dt>Workspace</dt>
          <dd><code class="inspector-path-pill" title="${escapeHtml(place.path || "")}">${escapeHtml(place.path || "/home/iodide")}</code></dd>
        </div>
        <div class="inspector-kv-row">
          <dt>Placement</dt>
          <dd><span class="chip ${isTin ? "warn" : ""}">${isTin ? "on tin" : `sandbox · ${escapeHtml(place.workspace || "worktree")}`}</span></dd>
        </div>
        <div class="inspector-kv-row">
          <dt>Model</dt>
          <dd><code>${escapeHtml(active.model || "—")}</code></dd>
        </div>
        <div class="inspector-kv-row">
          <dt>Mode</dt>
          <dd><span class="chip ${active.mode === "bypass" ? "warn" : ""}">${escapeHtml(active.mode || "default")}</span></dd>
        </div>
        <div class="inspector-kv-row">
          <dt>Grants</dt>
          <dd class="inspector-grants-dd">${grantsHtml}</dd>
        </div>
        <div class="inspector-kv-row">
          <dt>Items</dt>
          <dd>${items.length}</dd>
        </div>
      </dl>
      ${queuedHtml}
    </div>
  `;
}

function renderInspectorHtml(active, items, latestSteps, toolResultsByCallId, state) {
  if (!active) {
    return `<div class="inspector-empty">Select a session to inspect notes, steps, files, and queue.</div>`;
  }
  return `
    <div class="inspector-section" id="inspector-notes-slot">
      ${renderInspectorNotesHtml(active, state)}
    </div>
    <div class="inspector-live-slot" id="inspector-live-slot">
      ${renderInspectorLiveHtml(active, items, latestSteps, toolResultsByCallId, state)}
    </div>
  `;
}

function renderComposerActionsHtml(active) {
  if (active?.state === "running") {
    return `
      <button type="button" class="danger-btn" id="btn-interrupt" title="Stop current turn">Stop</button>
      <button type="button" class="secondary-btn" id="btn-queue" data-delivery="queue" title="Queue after the current turn (Enter)">Queue ↵</button>
      <button type="button" class="primary-btn" id="btn-steer" data-delivery="steer" title="Inject before the agent's next model call">Steer ⌘↵</button>
    `;
  }
  return `<button type="submit" class="primary-btn" id="btn-send" data-delivery="queue">Send ↵</button>`;
}

function composerPlaceholder(active, participantById) {
  if (active?.state === "running") {
    return "Queue (Enter) or steer (Cmd+Enter)…";
  }
  const agentName = active?.handle || participantById.get(active?.agent)?.display || active?.model || "harness";
  return `Message ${agentName}…`;
}

function updateJumpButtonVisibility(container, show) {
  const btn = container?.querySelector("#jump-bottom-btn");
  if (!btn) return;
  btn.classList.toggle("hidden", !show);
}

function scrollStreamToBottom(streamEl, container, state, smooth = false) {
  if (!streamEl) return;
  streamEl._programmaticScroll = true;
  if (smooth && typeof streamEl.scrollTo === "function") {
    // Intermediate smooth-scroll frames are >56px from bottom; don't treat them as the user unpinning.
    streamEl._smoothScrolling = true;
    streamEl.scrollTo({ top: streamEl.scrollHeight, behavior: "smooth" });
  } else {
    streamEl.scrollTop = streamEl.scrollHeight;
  }
  state.streamPinnedToBottom = true;
  updateJumpButtonVisibility(container, false);
  const clearFlag = () => {
    streamEl._programmaticScroll = false;
  };
  if (typeof requestAnimationFrame === "function") {
    requestAnimationFrame(clearFlag);
  } else {
    setTimeout(clearFlag, 0);
  }
}

function wireDetailsInRoot(root, state) {
  if (!root) return;
  const attach = (det) => {
    if (!det || det._ligandToggleWired) return;
    det._ligandToggleWired = true;
    det.addEventListener("toggle", () => {
      const key = det.getAttribute("data-detail-key");
      if (!key) return;
      if (!state.openDetails) state.openDetails = new Set();
      if (det.open) state.openDetails.add(key);
      else state.openDetails.delete(key);
      if (key === "steps-pinned") state.stepsExpanded = det.open;
    });
  };
  if (typeof root.matches === "function" && root.matches("details[data-detail-key]")) {
    attach(root);
  }
  root.querySelectorAll?.("details[data-detail-key]").forEach(attach);
}

function wireItemSubtree(root, container, ctx, active) {
  if (!root) return;
  const { state, api, refreshSession } = ctx;
  wireDetailsInRoot(root, state);

  // Cancel queued message buttons
  root.querySelectorAll?.("[data-cancel-queued]").forEach((btn) => {
    if (btn._ligandCancelWired) return;
    btn._ligandCancelWired = true;
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      if (!active) return;
      const itemId = btn.getAttribute("data-cancel-queued");
      if (!itemId) return;
      btn.disabled = true;
      try {
        await api.cancelQueuedInput(active.id, itemId);
        const list = state.itemsBySession.get(active.id) || [];
        const target = list.find((x) => x.id === itemId);
        if (target) {
          target.queued = false;
          target.cancelled = true;
          patchHarnessStream(container, ctx, {
            kind: "item.updated",
            item: target,
            payload: { id: itemId, patch: { queued: false, cancelled: true } },
          });
        } else if (api.demoMode) {
          await refreshSession(active.id);
        }
      } catch (err) {
        window.alert(`Cancel queued message failed: ${err.message}`);
        btn.disabled = false;
      }
    });
  });

  // Approval steer toggle & choice buttons
  root.querySelectorAll?.("[data-apr-toggle-steer]").forEach((btn) => {
    if (btn._ligandAprWired) return;
    btn._ligandAprWired = true;
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-apr-toggle-steer");
      const row = container.querySelector(`#steer-row-${cssEsc(id)}`);
      row?.classList.toggle("hidden");
      container.querySelector(`#steer-note-${cssEsc(id)}`)?.focus();
    });
  });

  root.querySelectorAll?.("[data-apr-choice]").forEach((btn) => {
    if (btn._ligandAprChoiceWired) return;
    btn._ligandAprChoiceWired = true;
    btn.addEventListener("click", async () => {
      const aprId = btn.getAttribute("data-apr-id");
      const choice = btn.getAttribute("data-apr-choice");
      const noteEl = container.querySelector(`#steer-note-${cssEsc(aprId)}`);
      const note = choice === "deny" && noteEl ? noteEl.value.trim() : "";
      btn.disabled = true;
      try {
        await api.decideApproval(aprId, { choice, note });
        if (active) await refreshSession(active.id);
      } catch (err) {
        window.alert(`Approval failed: ${err.message}`);
        btn.disabled = false;
      }
    });
  });

  // Intercept internal [[WikiLinks]] inside messages
  root.querySelectorAll?.("a[data-wikilink]").forEach((a) => {
    if (a._ligandWikiWired) return;
    a._ligandWikiWired = true;
    a.addEventListener("click", (e) => {
      const exists = a.getAttribute("data-exists") === "1";
      const slug = a.getAttribute("data-wikilink");
      if (!exists) {
        e.preventDefault();
        ctx.openRedlinkSheet(slug);
      }
    });
  });

  // Open image attachments in modal lightbox (or new tab fallback)
  root.querySelectorAll?.("[data-open-image]").forEach((btn) => {
    if (btn._ligandImgWired) return;
    btn._ligandImgWired = true;
    btn.addEventListener("click", (e) => {
      e.preventDefault();
      const url = btn.getAttribute("data-open-image");
      const name = btn.getAttribute("data-img-name") || "Image";
      const meta = btn.getAttribute("data-img-meta") || "";
      if (!url) return;
      if (typeof ctx.openModal === "function") {
        ctx.openModal(
          name,
          `
            <div class="img-lightbox">
              <img src="${escapeHtml(url)}" alt="${escapeHtml(name)}" class="img-lightbox-img">
              <div class="img-lightbox-foot">
                <span class="img-lightbox-meta">${escapeHtml(meta)}</span>
                <a href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer" class="secondary-btn compact-btn">Open original ↗</a>
              </div>
            </div>
          `
        );
      } else if (typeof window !== "undefined") {
        window.open(url, "_blank", "noopener,noreferrer");
      }
    });
  });
}

function wireSidebarEvents(container, ctx) {
  const { state, refreshSession } = ctx;
  container.querySelectorAll("[data-toggle-project]").forEach((btn) => {
    if (btn._ligandWired) return;
    btn._ligandWired = true;
    btn.addEventListener("click", () => {
      const path = btn.getAttribute("data-toggle-project");
      if (!path) return;
      if (state.collapsedProjects.has(path)) state.collapsedProjects.delete(path);
      else state.collapsedProjects.add(path);
      const listEl = container.querySelector(".session-list");
      const active = (state.sessions || []).find((s) => s.id === state.activeSessionId) || state.sessions?.[0] || null;
      if (listEl) {
        listEl.innerHTML =
          renderSidebarGroupsHtml(state, active) ||
          `<div style="padding:16px 10px;color:var(--muted);font-size:13px;">No projects yet. Click <strong>+ Folder…</strong> to pick one.</div>`;
        wireSidebarEvents(container, ctx);
      } else {
        renderHarnessView(container, ctx);
      }
    });
  });

  container.querySelectorAll("[data-new-in-project]").forEach((btn) => {
    if (btn._ligandWired) return;
    btn._ligandWired = true;
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      const path = btn.getAttribute("data-new-in-project");
      if (!path) return;
      btn.disabled = true;
      try {
        state.streamPinnedToBottom = true;
        await quickCreateSessionInPath(path, container, ctx);
      } catch (err) {
        window.alert(`Could not create session: ${err.message}`);
        btn.disabled = false;
      }
    });
  });

  container.querySelectorAll("[data-select-session]").forEach((btn) => {
    if (btn._ligandWired) return;
    btn._ligandWired = true;
    btn.addEventListener("click", async () => {
      const sid = btn.getAttribute("data-select-session");
      state.activeSessionId = sid;
      state.mobileSidebarOpen = false;
      state.streamPinnedToBottom = true;
      await refreshSession(sid);
    });
  });
}

function wireComposerActions(container, ctx, active, submitComposer) {
  const { api, refreshSession } = ctx;
  container.querySelector("#btn-interrupt")?.addEventListener("click", async () => {
    if (!active) return;
    const btn = container.querySelector("#btn-interrupt");
    if (btn) btn.disabled = true;
    try {
      await api.interruptSession(active.id);
      if (api.demoMode) await refreshSession(active.id);
    } catch (err) {
      window.alert(`Stop failed: ${err.message}`);
      if (btn) btn.disabled = false;
    }
  });
  container.querySelector("#btn-queue")?.addEventListener("click", () => {
    submitComposer("queue");
  });
  container.querySelector("#btn-steer")?.addEventListener("click", () => {
    submitComposer("steer");
  });
}

function wireComposerTray(container, ctx, active) {
  const { state, setContextPill } = ctx;
  const trayEl = container?.querySelector("#composer-tray");
  if (!trayEl) return;

  trayEl.querySelector("#btn-clear-ctx")?.addEventListener("click", () => {
    setContextPill?.(null);
    updateComposerTray(container, ctx, active);
  });

  trayEl.querySelector("#btn-clear-att-err")?.addEventListener("click", () => {
    state.composerAttachError = "";
    updateComposerTray(container, ctx, active);
  });

  trayEl.querySelectorAll("[data-rm-att]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const idx = Number(btn.getAttribute("data-rm-att"));
      if (Number.isInteger(idx) && idx >= 0 && idx < (state.pendingAttachments || []).length) {
        state.pendingAttachments.splice(idx, 1);
      }
      state.composerAttachError = "";
      updateComposerTray(container, ctx, active);
    });
  });
}

function updateComposerTray(container, ctx, active) {
  const trayEl = container?.querySelector("#composer-tray");
  if (!trayEl) return;
  trayEl.innerHTML = renderComposerTrayHtml(ctx.state, active);
  wireComposerTray(container, ctx, active);
}

function createSubmitComposer(container, ctx) {
  return async function submitComposer(deliveryOverride) {
    const { state, api, refreshSession } = ctx;
    const active = (state.sessions || []).find((s) => s.id === state.activeSessionId) || null;
    if (!active) return;
    const ta = container.querySelector("#composer-input");
    const text = (ta?.value || "").trim();
    const pending = state.pendingAttachments || [];
    if (!text && !pending.length) return;
    if (pending.length > MAX_ATTACHMENTS) {
      state.composerAttachError = `At most ${MAX_ATTACHMENTS} images per message (currently ${pending.length}).`;
      updateComposerTray(container, ctx, active);
      return;
    }

    const delivery =
      deliveryOverride === "steer" && active.state === "running"
        ? "steer"
        : deliveryOverride === "steer"
        ? "queue"
        : "queue";

    if (!state.pendingInputClientId) {
      state.pendingInputClientId = makeClientId("cli");
    }

    const actionBtns = container.querySelectorAll("#composer-actions button");
    actionBtns.forEach((b) => {
      if (b.id !== "btn-interrupt") b.disabled = true;
    });

    try {
      const res = await api.sendInput(active.id, {
        client_id: state.pendingInputClientId,
        text,
        attachments: pending.map((a) => ({ blob_id: a.blob_id, name: a.name })),
        context_view: state.composerContext || null,
        delivery,
      });
      state.composerDraft = "";
      if (ta) ta.value = "";
      state.pendingInputClientId = null;
      state.pendingAttachments = [];
      state.composerContext = null;
      state.composerAttachError = "";
      updateComposerTray(container, ctx, active);

      if (api.demoMode) {
        await refreshSession(active.id);
      } else if (res?.item?.id) {
        const list = state.itemsBySession.get(active.id) || [];
        const { inserted } = insertItemBySeq(list, res.item);
        if (inserted) {
          state.itemsBySession.set(active.id, list);
          patchHarnessStream(container, ctx, { kind: "item.created", item: res.item });
        }
      }
      ta?.focus();
    } catch (err) {
      window.alert(`Send failed (safe to retry — idempotent client_id kept): ${err.message}`);
    } finally {
      const currentBtns = container.querySelectorAll("#composer-actions button");
      currentBtns.forEach((b) => {
        if (b.id !== "btn-interrupt") b.disabled = false;
      });
    }
  };
}

function wireInspectorNotes(container, ctx, active) {
  if (!container || !active) return;
  const { state, api } = ctx;
  const slot = container.querySelector("#inspector-notes-slot");
  if (!slot) return;

  const rerenderSlot = () => {
    slot.innerHTML = renderInspectorNotesHtml(active, state);
    wireInspectorNotes(container, ctx, active);
    wireItemSubtree(slot, container, ctx, active);
  };

  const editBtn = slot.querySelector("#btn-edit-session-notes");
  if (editBtn && !editBtn._ligandWired) {
    editBtn._ligandWired = true;
    editBtn.addEventListener("click", () => {
      state.notesEditingSessionId = active.id;
      state.notesDraft = typeof active.notes === "string" ? active.notes : "";
      state.notesBaseValue = state.notesDraft;
      rerenderSlot();
      const ta = slot.querySelector("#inspector-notes-textarea");
      ta?.focus();
    });
  }

  const ta = slot.querySelector("#inspector-notes-textarea");
  const countEl = slot.querySelector("#notes-char-count");
  const errEl = slot.querySelector("#notes-save-error");
  const saveBtn = slot.querySelector("#btn-save-session-notes");
  const cancelBtn = slot.querySelector("#btn-cancel-session-notes");
  const reloadBtn = slot.querySelector("#btn-reload-remote-notes");

  const cancelEdit = () => {
    state.notesEditingSessionId = null;
    state.notesDraft = "";
    state.notesBaseValue = "";
    rerenderSlot();
  };

  const saveEdit = async () => {
    if (!ta) return;
    const nextNotes = ta.value;
    if (nextNotes.length > 6000) {
      if (errEl) {
        errEl.textContent = `Notes are ${nextNotes.length} chars (max 6000).`;
        errEl.classList.remove("hidden");
      }
      return;
    }
    errEl?.classList.add("hidden");
    if (saveBtn) saveBtn.disabled = true;
    try {
      const updated = await api.updateSession(active.id, { notes: nextNotes });
      active.notes = typeof updated?.notes === "string" ? updated.notes : nextNotes;
      state.notesEditingSessionId = null;
      state.notesDraft = "";
      state.notesBaseValue = "";
      rerenderSlot();
    } catch (err) {
      if (errEl) {
        errEl.textContent = err.message || "Could not save notes.";
        errEl.classList.remove("hidden");
      }
      if (saveBtn) saveBtn.disabled = false;
    }
  };

  if (ta && !ta._ligandWired) {
    ta._ligandWired = true;
    ta.addEventListener("input", () => {
      state.notesDraft = ta.value;
      if (countEl) {
        countEl.textContent = `${ta.value.length}/6000`;
        countEl.classList.toggle("bad", ta.value.length > 6000);
      }
    });
    ta.addEventListener("keydown", (e) => {
      if (e.isComposing || e.keyCode === 229) return;
      if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
        e.preventDefault();
        saveEdit();
      } else if (e.key === "Escape") {
        e.preventDefault();
        cancelEdit();
      }
    });
  }

  if (cancelBtn && !cancelBtn._ligandWired) {
    cancelBtn._ligandWired = true;
    cancelBtn.addEventListener("click", cancelEdit);
  }
  if (saveBtn && !saveBtn._ligandWired) {
    saveBtn._ligandWired = true;
    saveBtn.addEventListener("click", saveEdit);
  }
  if (reloadBtn && !reloadBtn._ligandWired) {
    reloadBtn._ligandWired = true;
    reloadBtn.addEventListener("click", () => {
      const fresh = typeof active.notes === "string" ? active.notes : "";
      state.notesDraft = fresh;
      state.notesBaseValue = fresh;
      if (ta) ta.value = fresh;
      if (countEl) {
        countEl.textContent = `${fresh.length}/6000`;
        countEl.classList.toggle("bad", fresh.length > 6000);
      }
      slot.querySelector("#notes-remote-notice")?.classList.add("hidden");
    });
  }
}

function updateInspectorDom(container, ctx, active, items) {
  const inspectorEl = container.querySelector("#harness-inspector");
  const { latestSteps, toolResultsByCallId } = getLatestStepsAndToolResults(items);
  if (inspectorEl && active) {
    const liveSlot = inspectorEl.querySelector("#inspector-live-slot");
    const notesSlot = inspectorEl.querySelector("#inspector-notes-slot");
    if (liveSlot && notesSlot) {
      liveSlot.innerHTML = renderInspectorLiveHtml(active, items, latestSteps, toolResultsByCallId, ctx.state);
      wireItemSubtree(liveSlot, container, ctx, active);
      const isEditingActiveNotes =
        ctx.state.notesEditingSessionId === active.id && Boolean(notesSlot.querySelector("#inspector-notes-textarea"));
      if (isEditingActiveNotes) {
        const remoteChanged = (active.notes || "") !== (ctx.state.notesBaseValue ?? "");
        notesSlot.querySelector("#notes-remote-notice")?.classList.toggle("hidden", !remoteChanged);
      } else {
        notesSlot.innerHTML = renderInspectorNotesHtml(active, ctx.state);
        wireInspectorNotes(container, ctx, active);
        wireItemSubtree(notesSlot, container, ctx, active);
      }
    } else {
      inspectorEl.innerHTML = renderInspectorHtml(active, items, latestSteps, toolResultsByCallId, ctx.state);
      wireInspectorNotes(container, ctx, active);
      wireItemSubtree(inspectorEl, container, ctx, active);
    }
  } else if (inspectorEl) {
    inspectorEl.innerHTML = renderInspectorHtml(active, items, latestSteps, toolResultsByCallId, ctx.state);
  }
  const stepsSlot = container.querySelector("#compact-steps-slot");
  if (stepsSlot) {
    stepsSlot.innerHTML = renderCompactStepsHtml(latestSteps, ctx.state);
    wireDetailsInRoot(stepsSlot, ctx.state);
  }
}

function insertStreamNodeBySeq(streamInner, node, seq) {
  if (!streamInner || !node) return;
  const numSeq = typeof seq === "number" && Number.isFinite(seq) ? seq : null;
  if (numSeq === null) {
    streamInner.appendChild(node);
    return;
  }
  const children = streamInner.children;
  for (let i = children.length - 1; i >= 0; i--) {
    const raw = children[i].getAttribute("data-item-seq");
    if (raw !== null && raw !== "") {
      const childSeq = Number(raw);
      if (Number.isFinite(childSeq) && childSeq <= numSeq) {
        const afterEl = children[i].nextElementSibling;
        if (afterEl) streamInner.insertBefore(node, afterEl);
        else streamInner.appendChild(node);
        return;
      }
    }
  }
  if (streamInner.firstElementChild) {
    streamInner.insertBefore(node, streamInner.firstElementChild);
  } else {
    streamInner.appendChild(node);
  }
}

export function patchHarnessStream(container, ctx, evt) {
  if (!container || !evt) return false;
  const layoutEl = container.querySelector(".harness-layout");
  const streamEl = container.querySelector("#turn-stream");
  const streamInner = streamEl?.querySelector(".stream-inner");
  if (!layoutEl || !streamEl || !streamInner) return false;

  const { state } = ctx;
  const sessions = state.sessions || [];
  const active = sessions.find((s) => s.id === state.activeSessionId) || null;
  if (!active) return false;

  const items = state.itemsBySession.get(active.id) || [];
  const participantById = new Map((state.participants || []).map((p) => [p.id, p]));
  const knownSlugs = state.knownWikiSlugs;
  const { toolResultsByCallId } = getLatestStepsAndToolResults(items);

  if (evt.kind === "session.created") {
    const listEl = container.querySelector(".session-list");
    if (listEl) {
      listEl.innerHTML =
        renderSidebarGroupsHtml(state, active) ||
        `<div style="padding:16px 10px;color:var(--muted);font-size:13px;">No projects yet. Click <strong>+ Folder…</strong> to pick one.</div>`;
      wireSidebarEvents(container, ctx);
    }
    return true;
  }

  if (evt.kind === "session.updated") {
    const ses = evt.session;
    if (!ses) return true;
    // Update sidebar row in place
    const row = container.querySelector(`[data-select-session="${cssEsc(ses.id)}"]`);
    if (row) {
      const nameEl = row.querySelector(".session-item-name");
      if (nameEl) nameEl.textContent = ses.title || ses.id;
      const badgeEl = row.querySelector(".session-item-badge");
      if (badgeEl) {
        badgeEl.innerHTML =
          ses.state === "awaiting_approval"
            ? `<span class="chip warn">approval</span>`
            : ses.state === "running"
            ? `<span class="chip accent">running</span>`
            : "";
      }
      const modelEl = row.querySelector(".session-item-model");
      if (modelEl) modelEl.textContent = ses.model || "";
    }

    if (ses.id === active.id) {
      const titleEl = container.querySelector("#session-title-text");
      if (titleEl && !container.querySelector("#rename-inline-form")) {
        titleEl.textContent = active.title || active.id;
      }
      const modeSel = container.querySelector("#sel-session-mode");
      if (modeSel) {
        modeSel.value = active.mode || "default";
        modeSel.disabled = active.state === "running";
      }
      const modelSel = container.querySelector("#composer-model-select");
      if (modelSel) {
        if (active.model && !Array.from(modelSel.options).some((o) => o.value === active.model)) {
          const opt = document.createElement("option");
          opt.value = active.model;
          opt.textContent = active.model;
          modelSel.insertBefore(opt, modelSel.firstChild);
        }
        if (active.model) modelSel.value = active.model;
        modelSel.disabled = active.state === "running";
      }
      const chipsSlot = container.querySelector("#session-dynamic-chips");
      if (chipsSlot) {
        chipsSlot.innerHTML = renderSessionDynamicChipsHtml(active);
      }

      // Update composer actions & placeholder without touching #composer-input value/focus!
      const actionsEl = container.querySelector("#composer-actions");
      const actionsMode = active.state === "running" ? "running" : "idle";
      if (actionsEl && actionsEl.dataset.mode !== actionsMode) {
        actionsEl.dataset.mode = actionsMode;
        actionsEl.innerHTML = renderComposerActionsHtml(active);
        const submitComposer = createSubmitComposer(container, ctx);
        wireComposerActions(container, ctx, active, submitComposer);
      }
      const ta = container.querySelector("#composer-input");
      if (ta) {
        ta.placeholder = composerPlaceholder(active, participantById);
      }
      updateComposerTray(container, ctx, active);
      updateInspectorDom(container, ctx, active, items);
    }
    return true;
  }

  if (evt.kind === "item.created") {
    const it = evt.item;
    if (!it) return true;
    if (it.type === "steps") {
      updateInspectorDom(container, ctx, active, items);
      return true;
    }
    if (it.type === "tool_result" && it.call_id) {
      const tc = items.find((x) => x.type === "tool_call" && x.call_id === it.call_id);
      const existingTc = streamInner.querySelector(`[data-call-id="${cssEsc(it.call_id)}"]`);
      if (tc && existingTc) {
        const html = renderSingleItemHtml(tc, {
          participantById,
          knownSlugs,
          toolResultsByCallId,
          openDetails: state.openDetails,
          activeSession: active,
        });
        const tpl = document.createElement("template");
        tpl.innerHTML = html.trim();
        const nextEl = tpl.content.firstElementChild;
        if (nextEl) {
          existingTc.replaceWith(nextEl);
          wireItemSubtree(nextEl, container, ctx, active);
        }
      }
      updateInspectorDom(container, ctx, active, items);
      if (state.streamPinnedToBottom) scrollStreamToBottom(streamEl, container, state, false);
      return true;
    }

    const emptyEl = streamInner.querySelector(".stream-empty");
    if (emptyEl) emptyEl.remove();

    const existing = streamInner.querySelector(`[data-item-id="${cssEsc(it.id)}"]`);
    if (!existing) {
      const html = renderSingleItemHtml(it, {
        participantById,
        knownSlugs,
        toolResultsByCallId,
        openDetails: state.openDetails,
        activeSession: active,
      });
      if (html) {
        const tpl = document.createElement("template");
        tpl.innerHTML = html.trim();
        const node = tpl.content.firstElementChild;
        if (node) {
          insertStreamNodeBySeq(streamInner, node, it.seq);
          wireItemSubtree(node, container, ctx, active);
        }
      }
    }
    updateInspectorDom(container, ctx, active, items);
    if (state.streamPinnedToBottom) scrollStreamToBottom(streamEl, container, state, false);
    return true;
  }

  if (evt.kind === "item.updated") {
    const it = evt.item;
    if (!it) return true;
    if (it.type === "steps") {
      updateInspectorDom(container, ctx, active, items);
      return true;
    }
    const existing = streamInner.querySelector(`[data-item-id="${cssEsc(it.id)}"]`);
    if (existing) {
      if (it.type === "thinking") {
        const contentEl = existing.querySelector(".thinking-content");
        if (contentEl) {
          contentEl.textContent = it.redacted ? "Thinking content redacted by provider." : it.text || "";
        }
      } else if (it.type === "message") {
        const patch = evt.payload?.patch;
        const needsCardReplace =
          Boolean(it.hook_feedback) ||
          !existing.classList.contains("msg-card") ||
          (patch &&
            ("queued" in patch ||
              "cancelled" in patch ||
              "hook_blocked" in patch ||
              "hook_context" in patch ||
              "hooks_checked" in patch ||
              "hook_feedback" in patch ||
              "attachments" in patch));
        if (needsCardReplace) {
          const tpl = document.createElement("template");
          tpl.innerHTML = renderSingleItemHtml(it, {
            participantById,
            knownSlugs,
            toolResultsByCallId,
            openDetails: state.openDetails,
            activeSession: active,
          }).trim();
          const fresh = tpl.content.firstElementChild;
          if (fresh) {
            existing.replaceWith(fresh);
            wireItemSubtree(fresh, container, ctx, active);
          }
        } else {
          const isQueued = Boolean(it.queued && !it.cancelled);
          const isCancelled = Boolean(it.cancelled);
          existing.classList.toggle("msg-queued", isQueued);
          existing.classList.toggle("msg-cancelled", isCancelled);
          const bodyEl = existing.querySelector(".msg-body");
          if (bodyEl) {
            bodyEl.innerHTML = it.text ? renderMarkdown(it.text, { knownSlugs }) : "";
          }
          wireItemSubtree(existing, container, ctx, active);
        }
      } else {
        const tpl = document.createElement("template");
        tpl.innerHTML = renderSingleItemHtml(it, {
          participantById,
          knownSlugs,
          toolResultsByCallId,
          openDetails: state.openDetails,
          activeSession: active,
        }).trim();
        const fresh = tpl.content.firstElementChild;
        if (fresh) {
          existing.replaceWith(fresh);
          wireItemSubtree(fresh, container, ctx, active);
        }
      }
    } else {
      const emptyEl = streamInner.querySelector(".stream-empty");
      if (emptyEl) emptyEl.remove();
      const html = renderSingleItemHtml(it, {
        participantById,
        knownSlugs,
        toolResultsByCallId,
        openDetails: state.openDetails,
        activeSession: active,
      });
      if (html) {
        const tpl = document.createElement("template");
        tpl.innerHTML = html.trim();
        const node = tpl.content.firstElementChild;
        if (node) {
          insertStreamNodeBySeq(streamInner, node, it.seq);
          wireItemSubtree(node, container, ctx, active);
        }
      }
    }

    if (
      it.type === "tool_call" ||
      (it.type === "message" && (!evt.payload || (evt.payload.patch && ("queued" in evt.payload.patch || "cancelled" in evt.payload.patch))))
    ) {
      updateInspectorDom(container, ctx, active, items);
    }
    if (state.streamPinnedToBottom) scrollStreamToBottom(streamEl, container, state, false);
    return true;
  }

  if (evt.kind === "approval" && evt.item) {
    const it = evt.item;
    const html = renderSingleItemHtml(it, {
      participantById,
      knownSlugs,
      toolResultsByCallId,
      openDetails: state.openDetails,
      activeSession: active,
    });
    const tpl = document.createElement("template");
    tpl.innerHTML = html.trim();
    const fresh = tpl.content.firstElementChild;
    const existing = streamInner.querySelector(`[data-approval-id="${cssEsc(it.id)}"]`);
    if (fresh) {
      if (existing) existing.replaceWith(fresh);
      else {
        streamInner.querySelector(".stream-empty")?.remove();
        streamInner.appendChild(fresh);
      }
      wireItemSubtree(fresh, container, ctx, active);
    }
    updateInspectorDom(container, ctx, active, items);
    if (state.streamPinnedToBottom) scrollStreamToBottom(streamEl, container, state, false);
    return true;
  }

  return false;
}

export function renderHarnessView(container, ctx) {
  const { state, api, openModal, closeModal, refreshSession, setContextPill } = ctx;
  if (!state.openDetails) {
    state.openDetails = new Set(state.stepsExpanded === false ? [] : ["steps-pinned"]);
  }
  if (typeof state.streamPinnedToBottom !== "boolean") {
    state.streamPinnedToBottom = true;
  }
  if (typeof state.inspectorOpen !== "boolean") {
    state.inspectorOpen = true;
  }

  const sessions = state.sessions || [];
  const active = sessions.find((s) => s.id === state.activeSessionId) || sessions[0] || null;
  if (active && state.activeSessionId !== active.id) {
    state.activeSessionId = active.id;
  }
  const items = active ? sortItemsBySeq(state.itemsBySession.get(active.id) || []) : [];
  const participantById = new Map((state.participants || []).map((p) => [p.id, p]));
  const knownSlugs = state.knownWikiSlugs;

  const { latestSteps, toolResultsByCallId } = getLatestStepsAndToolResults(items);
  const sidebarItemsHtml = renderSidebarGroupsHtml(state, active);

  let mainHtml = `<div style="padding:32px;color:var(--muted);">No sessions yet. Create one to start.</div>`;

  if (active) {
    const place = active.placement || { kind: "sandbox", workspace: "worktree", path: "" };
    const isTin = place.kind === "tin";
    const isBypass = active.mode === "bypass";

    // Safety / rate-limit banners
    const banners = [];
    if (isBypass || isTin) {
      const parts = [];
      if (isTin) parts.push(`Running directly <strong>on tin</strong> (<code>${escapeHtml(place.path || "/home/iodide")}</code>)`);
      if (isBypass) parts.push(`<strong>bypass mode</strong> active (outward actions run without prompts; all turns logged)`);
      banners.push(`<div class="sys-banner warn-banner"><span>⚠ ${parts.join(" · ")}</span></div>`);
    }
    if (active.state === "rate_limited" && active.backoff_until) {
      const secs = Math.max(0, Math.ceil((new Date(active.backoff_until).getTime() - Date.now()) / 1000));
      banners.push(`<div class="sys-banner info-banner"><span>⏳ Provider rate-limit backoff (${secs}s remaining — resumes at ${escapeHtml(formatClock(active.backoff_until))})</span></div>`);
    }

    // Sandbox workspace diff/land bar
    const ws = active.workspace_status;
    const workspaceBarHtml = ws
      ? `
        <div class="workspace-bar">
          <div class="workspace-stats">
            <span>Branch <code>${escapeHtml(ws.branch || "")}</code></span>
            <span>·</span>
            <span>${Number(ws.dirty_files || 0)} files</span>
            <span class="diff-ins">+${Number(ws.insertions || 0)}</span>
            <span class="diff-del">-${Number(ws.deletions || 0)}</span>
          </div>
          <div class="session-controls">
            <button type="button" class="secondary-btn compact-btn" id="btn-review-diff">Review Diff</button>
            <button type="button" class="good-btn compact-btn" id="btn-land-merge" ${ws.mergeable === false ? "disabled" : ""}>Merge & Land</button>
            <button type="button" class="secondary-btn compact-btn" id="btn-land-branch">Keep Branch</button>
            <button type="button" class="danger-btn compact-btn" id="btn-discard-ws">Discard</button>
          </div>
        </div>
      `
      : "";

    const compactStepsHtml = renderCompactStepsHtml(latestSteps, state);

    const streamItemsHtml = items
      .map((it) =>
        renderSingleItemHtml(it, {
          participantById,
          knownSlugs,
          toolResultsByCallId,
          openDetails: state.openDetails,
          activeSession: active,
        })
      )
      .join("");

    // Model list for inline composer picker
    const availableModels = state.models?.length ? [...state.models] : [];
    if (active.model && !availableModels.some((m) => m.id === active.model)) {
      availableModels.unshift({ id: active.model, label: active.model });
    }
    const selectedModel = active.model || state.preferredModel || availableModels[0]?.id || "";
    const modelOpts = renderModelOptionsHtml(availableModels, state.connections, selectedModel);

    // Composer tray (vision warning, attach error, context pill, pending image thumbnails)
    const composerTrayHtml = renderComposerTrayHtml(state, active);

    mainHtml = `
      ${banners.join("")}
      <div class="session-header">
        <div class="session-header-top">
          <div class="session-title-group">
            <button type="button" class="secondary-btn compact-btn mobile-sessions-btn" id="btn-mob-sessions">☰ Projects</button>
            <div class="session-title-wrap" id="session-title-wrap">
              <h1 class="session-title" id="session-title-text">${escapeHtml(active.title || active.id)}</h1>
              <button type="button" class="ghost-btn compact-btn rename-btn" id="btn-rename-session" title="Rename session" aria-label="Rename session">✎</button>
            </div>
            <span class="chip ${isTin ? "warn" : ""}" title="${escapeHtml(place.path || "")}">
              ${isTin ? "on tin" : `sandbox · ${escapeHtml(place.workspace || "worktree")}`}
            </span>
            <span class="session-dynamic-chips" id="session-dynamic-chips">
              ${renderSessionDynamicChipsHtml(active)}
            </span>
          </div>
          <div class="session-controls">
            <select id="sel-session-mode" class="inline-select" aria-label="Permissions mode" ${active.state === "running" ? "disabled" : ""}>
              <option value="default" ${active.mode === "default" ? "selected" : ""}>mode: default (ask)</option>
              <option value="bypass" ${active.mode === "bypass" ? "selected" : ""}>mode: bypass</option>
            </select>
            <button type="button" class="secondary-btn compact-btn" id="btn-manage-grants">+ Grant</button>
            <button type="button" class="secondary-btn compact-btn ${state.inspectorOpen ? "active-toggle" : ""}" id="btn-toggle-inspector" aria-pressed="${state.inspectorOpen ? "true" : "false"}" title="Toggle right inspector panel">Inspector</button>
          </div>
        </div>
        ${workspaceBarHtml}
      </div>

      <div class="steps-compact-slot" id="compact-steps-slot">${compactStepsHtml}</div>

      <div class="stream-stage">
        <div class="turn-stream" id="turn-stream" tabindex="0" aria-label="Turn stream">
          <div class="stream-inner">
            ${streamItemsHtml || `<div class="stream-empty" style="color:var(--muted);text-align:center;padding:28px 0;">Empty session — send a message below.</div>`}
          </div>
        </div>
        <button type="button" class="jump-bottom-btn ${state.streamPinnedToBottom ? "hidden" : ""}" id="jump-bottom-btn">↓ Jump to latest</button>
      </div>

      <form class="composer-wrap composer-form" id="composer-form">
        <div class="composer-inner">
          <div class="composer-tray" id="composer-tray">${composerTrayHtml}</div>
          <div class="composer-row">
            <label class="secondary-btn icon-btn" title="Attach images (PNG, JPEG, GIF, WebP — max 8, 15 MB each)" style="cursor:pointer;">
              📎
              <input type="file" id="file-attach-input" accept="image/png,image/jpeg,image/gif,image/webp" multiple class="hidden">
            </label>
            <textarea id="composer-input" class="composer-textarea" rows="1" placeholder="${escapeHtml(
              composerPlaceholder(active, participantById)
            )}">${escapeHtml(state.composerDraft || "")}</textarea>
            <div class="composer-actions" id="composer-actions" data-mode="${active.state === "running" ? "running" : "idle"}">
              ${renderComposerActionsHtml(active)}
            </div>
          </div>
          <div class="composer-toolbar">
            <select id="composer-model-select" class="inline-select composer-model-select" aria-label="Model" ${active.state === "running" ? "disabled" : ""}>
              ${modelOpts}
            </select>
            <span class="composer-path-hint" title="${escapeHtml(place.path || "")}">${escapeHtml(projectDisplayName(place.path))}</span>
          </div>
        </div>
      </form>
    `;
  }

  const inspectorHtml = renderInspectorHtml(active, items, latestSteps, toolResultsByCallId, state);

  // A full re-render (refreshSession after an approval, rename, mode change…) must not jump the
  // stream or steal the composer's or notes editor's focus/caret when it stays on the same session.
  const prevLayout = container.querySelector(".harness-layout");
  const sameSession = Boolean(active && prevLayout && prevLayout.getAttribute("data-session") === active.id);
  const prevStream = sameSession ? container.querySelector("#turn-stream") : null;
  const prevScrollTop = prevStream ? prevStream.scrollTop : null;
  const prevTa = sameSession ? container.querySelector("#composer-input") : null;
  const taHadFocus = Boolean(prevTa && typeof document !== "undefined" && document.activeElement === prevTa);
  const taSel = taHadFocus ? [prevTa.selectionStart, prevTa.selectionEnd] : null;
  const prevNotesTa = sameSession ? container.querySelector("#inspector-notes-textarea") : null;
  const notesHadFocus = Boolean(prevNotesTa && typeof document !== "undefined" && document.activeElement === prevNotesTa);
  const notesSel = notesHadFocus ? [prevNotesTa.selectionStart, prevNotesTa.selectionEnd] : null;

  container.innerHTML = `
    <div class="harness-layout ${state.inspectorOpen ? "" : "inspector-collapsed"}" data-session="${escapeHtml(active?.id || "")}">
      <aside class="session-sidebar ${state.mobileSidebarOpen ? "mobile-open" : ""}" id="session-sidebar">
        <div class="sidebar-head">
          <span class="sidebar-title">Projects</span>
          <div class="sidebar-actions">
            <button type="button" class="primary-btn compact-btn" id="btn-browse-folder">+ Folder…</button>
            <button type="button" class="secondary-btn compact-btn icon-btn" id="btn-advanced-session" title="Advanced new session…" aria-label="Advanced new session">⚙</button>
          </div>
        </div>
        <div class="session-list">
          ${sidebarItemsHtml || `<div style="padding:16px 10px;color:var(--muted);font-size:13px;">No projects yet. Click <strong>+ Folder…</strong> to pick one.</div>`}
        </div>
      </aside>
      <section class="harness-main">
        ${mainHtml}
      </section>
      <aside class="harness-inspector ${state.inspectorOpen ? "" : "hidden"}" id="harness-inspector" aria-label="Session Inspector">
        ${inspectorHtml}
      </aside>
    </div>
  `;

  // Smart sticky scroll setup on #turn-stream
  const streamEl = container.querySelector("#turn-stream");
  if (streamEl) {
    if (state.streamPinnedToBottom) {
      scrollStreamToBottom(streamEl, container, state, false);
    } else if (prevScrollTop != null) {
      streamEl._programmaticScroll = true;
      streamEl.scrollTop = prevScrollTop;
      const clear = () => { streamEl._programmaticScroll = false; };
      if (typeof requestAnimationFrame === "function") requestAnimationFrame(clear);
      else setTimeout(clear, 0);
    }
    streamEl.addEventListener(
      "scroll",
      () => {
        if (streamEl._programmaticScroll) return;
        const distFromBottom = streamEl.scrollHeight - streamEl.scrollTop - streamEl.clientHeight;
        const pinned = distFromBottom <= 56;
        if (streamEl._smoothScrolling) {
          if (!pinned) return;
          streamEl._smoothScrolling = false;
        }
        state.streamPinnedToBottom = pinned;
        updateJumpButtonVisibility(container, !pinned);
      },
      { passive: true }
    );
    // While tokens stream, every append re-pins scrollTop before the scroll event can observe the
    // user's wheel/touch movement, so detect upward intent directly and unpin immediately.
    const unpinFromUser = () => {
      if (streamEl.scrollHeight - streamEl.clientHeight <= 1) return;
      streamEl._programmaticScroll = false;
      streamEl._smoothScrolling = false;
      state.streamPinnedToBottom = false;
      updateJumpButtonVisibility(container, true);
    };
    const innerCanScrollUp = (target) => {
      for (let el = target; el && el !== streamEl; el = el.parentElement) {
        if (el.scrollTop > 0 && el.scrollHeight > el.clientHeight) return true;
      }
      return false;
    };
    streamEl.addEventListener(
      "wheel",
      (e) => {
        if (e.deltaY < 0 && !innerCanScrollUp(e.target)) unpinFromUser();
      },
      { passive: true }
    );
    let touchY = null;
    streamEl.addEventListener("touchstart", (e) => { touchY = e.touches?.[0]?.clientY ?? null; }, { passive: true });
    streamEl.addEventListener(
      "touchmove",
      (e) => {
        const y = e.touches?.[0]?.clientY;
        if (touchY != null && y != null && y - touchY > 6 && !innerCanScrollUp(e.target)) unpinFromUser();
      },
      { passive: true }
    );
    streamEl.addEventListener("keydown", (e) => {
      if (["PageUp", "ArrowUp", "Home"].includes(e.key)) unpinFromUser();
    });
  }

  container.querySelector("#jump-bottom-btn")?.addEventListener("click", () => {
    scrollStreamToBottom(container.querySelector("#turn-stream"), container, state, true);
  });

  // Wire details, approvals, queued cancellations, notes editor, and wikilinks across main & inspector
  wireInspectorNotes(container, ctx, active);
  wireItemSubtree(container, container, ctx, active);
  if (notesHadFocus) {
    const nextNotesTa = container.querySelector("#inspector-notes-textarea");
    if (nextNotesTa) {
      nextNotesTa.focus();
      if (notesSel) {
        try {
          nextNotesTa.setSelectionRange(notesSel[0], notesSel[1]);
        } catch (_) {}
      }
    }
  }

  // Mobile sidebar & inspector toggles
  container.querySelector("#btn-mob-sessions")?.addEventListener("click", () => {
    state.mobileSidebarOpen = !state.mobileSidebarOpen;
    container.querySelector("#session-sidebar")?.classList.toggle("mobile-open", state.mobileSidebarOpen);
  });

  container.querySelector("#btn-toggle-inspector")?.addEventListener("click", () => {
    state.inspectorOpen = !state.inspectorOpen;
    ctx.setInspectorOpen?.(state.inspectorOpen);
    const layout = container.querySelector(".harness-layout");
    const insp = container.querySelector("#harness-inspector");
    const btn = container.querySelector("#btn-toggle-inspector");
    layout?.classList.toggle("inspector-collapsed", !state.inspectorOpen);
    insp?.classList.toggle("hidden", !state.inspectorOpen);
    btn?.classList.toggle("active-toggle", state.inspectorOpen);
    btn?.setAttribute("aria-pressed", state.inspectorOpen ? "true" : "false");
  });

  wireSidebarEvents(container, ctx);

  container.querySelector("#btn-browse-folder")?.addEventListener("click", () => {
    openFolderBrowserModal(ctx, container);
  });

  container.querySelector("#btn-advanced-session")?.addEventListener("click", () => {
    openNewSessionModal(ctx, container);
  });

  container.querySelector("#btn-rename-session")?.addEventListener("click", () => {
    if (!active) return;
    const wrap = container.querySelector("#session-title-wrap");
    if (!wrap) return;
    wrap.innerHTML = `
      <form class="rename-inline-form" id="rename-inline-form">
        <input type="text" id="rename-title-input" class="form-input rename-input" value="${escapeHtml(active.title || "")}" aria-label="Session title">
        <button type="submit" class="primary-btn compact-btn">Save</button>
        <button type="button" class="ghost-btn compact-btn" id="btn-rename-cancel">Cancel</button>
      </form>
    `;
    const inp = wrap.querySelector("#rename-title-input");
    inp?.focus();
    inp?.select();
    wrap.querySelector("#btn-rename-cancel")?.addEventListener("click", () => {
      renderHarnessView(container, ctx);
    });
    inp?.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        e.preventDefault();
        renderHarnessView(container, ctx);
      }
    });
    wrap.querySelector("#rename-inline-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const nextTitle = (inp?.value || "").trim();
      if (!nextTitle || nextTitle === active.title) {
        renderHarnessView(container, ctx);
        return;
      }
      try {
        const updated = await api.updateSession(active.id, { title: nextTitle });
        Object.assign(active, updated || { title: nextTitle });
        renderHarnessView(container, ctx);
      } catch (err) {
        window.alert(`Rename failed: ${err.message}`);
      }
    });
  });

  container.querySelector("#composer-model-select")?.addEventListener("change", async (e) => {
    const newModel = e.target.value;
    ctx.setPreferredModel?.(newModel);
    if (!active) return;
    try {
      const updated = await api.updateSession(active.id, { model: newModel });
      Object.assign(active, updated || { model: newModel });
      patchHarnessStream(container, ctx, { kind: "session.updated", session: active });
    } catch (err) {
      window.alert(`Model update failed: ${err.message}`);
      renderHarnessView(container, ctx);
    }
  });

  container.querySelector("#sel-session-mode")?.addEventListener("change", async (e) => {
    if (!active) return;
    try {
      const updated = await api.updateSession(active.id, { mode: e.target.value });
      Object.assign(active, updated);
      renderHarnessView(container, ctx);
    } catch (err) {
      window.alert(`Mode update failed: ${err.message}`);
      renderHarnessView(container, ctx);
    }
  });

  container.querySelector("#btn-manage-grants")?.addEventListener("click", () => {
    if (active) openGrantsModal(ctx, active);
  });

  // Sandbox diff / land / discard
  container.querySelector("#btn-review-diff")?.addEventListener("click", async () => {
    if (!active) return;
    const res = await api.getSessionDiff(active.id);
    const diffText = typeof res === "string" ? res : res?.diff || "No diff.";
    openModal("Sandbox Workspace Diff", `<pre class="approval-preview" style="max-height:55dvh;overflow:auto;">${escapeHtml(diffText)}</pre>`);
  });

  container.querySelector("#btn-land-merge")?.addEventListener("click", async () => {
    if (!active) return;
    await api.landSession(active.id, "merge");
    await refreshSession(active.id);
  });

  container.querySelector("#btn-land-branch")?.addEventListener("click", async () => {
    if (!active) return;
    await api.landSession(active.id, "branch");
    await refreshSession(active.id);
  });

  container.querySelector("#btn-discard-ws")?.addEventListener("click", async () => {
    if (!active) return;
    if (!window.confirm("Discard all uncommitted sandbox changes in this worktree/overlay?")) return;
    await api.discardSession(active.id);
    await refreshSession(active.id);
  });

  // Composer context, image attachments, paste & drag-and-drop
  wireComposerTray(container, ctx, active);

  const handleAttachFiles = async (rawFiles, { fromPaste = false } = {}) => {
    const files = Array.from(rawFiles || []).filter(Boolean);
    if (!files.length) return;
    if (!Array.isArray(state.pendingAttachments)) state.pendingAttachments = [];
    state.composerAttachError = "";

    const errors = [];
    const extForMime = (mime) => {
      if (mime === "image/jpeg") return "jpg";
      if (mime === "image/gif") return "gif";
      if (mime === "image/webp") return "webp";
      return "png";
    };

    for (let i = 0; i < files.length; i++) {
      const file = files[i];
      if (state.pendingAttachments.length >= MAX_ATTACHMENTS) {
        errors.push(`Maximum ${MAX_ATTACHMENTS} images per message (extra files skipped).`);
        break;
      }
      const rawName = String(file.name || "").trim();
      const uploadName =
        fromPaste && (!rawName || rawName === "image.png")
          ? `paste-${Date.now()}${i > 0 ? `-${i}` : ""}.${extForMime(file.type)}`
          : rawName || `image.${extForMime(file.type)}`;
      if (typeof file.size === "number" && file.size > BLOB_UPLOAD_MAX) {
        errors.push(`${uploadName}: exceeds 15 MB limit (${(file.size / 1e6).toFixed(1)} MB).`);
        continue;
      }
      try {
        const uploaded = await api.uploadBlob(file, uploadName);
        state.pendingAttachments.push(uploaded);
        state.pendingInputClientId = null;
        updateComposerTray(container, ctx, active);
      } catch (err) {
        const reason =
          err?.status === 413
            ? "exceeds 15 MB limit"
            : err?.status === 415
            ? "unsupported format (use PNG, JPEG, GIF or WebP)"
            : err?.message || "upload failed";
        errors.push(`${uploadName}: ${reason}`);
      }
    }

    if (errors.length) {
      state.composerAttachError = errors.join(" · ");
      updateComposerTray(container, ctx, active);
    }
  };

  container.querySelector("#file-attach-input")?.addEventListener("change", async (e) => {
    const picked = Array.from(e.target.files || []);
    e.target.value = "";
    if (!picked.length) return;
    await handleAttachFiles(picked);
  });

  const submitComposer = createSubmitComposer(container, ctx);
  wireComposerActions(container, ctx, active, submitComposer);

  const ta = container.querySelector("#composer-input");
  if (ta && taHadFocus) {
    ta.focus();
    try {
      ta.setSelectionRange(taSel[0], taSel[1]);
    } catch (_) {}
  }
  ta?.addEventListener("input", () => {
    state.composerDraft = ta.value;
    state.pendingInputClientId = null;
  });

  ta?.addEventListener("paste", (e) => {
    const cd = e.clipboardData;
    if (!cd) return;
    const imgFiles = [];
    if (cd.items && cd.items.length) {
      for (const item of Array.from(cd.items)) {
        if (item.kind === "file" && String(item.type || "").startsWith("image/")) {
          const f = item.getAsFile();
          if (f) imgFiles.push(f);
        }
      }
    } else if (cd.files && cd.files.length) {
      for (const f of Array.from(cd.files)) {
        if (String(f.type || "").startsWith("image/")) imgFiles.push(f);
      }
    }
    if (imgFiles.length) {
      e.preventDefault();
      handleAttachFiles(imgFiles, { fromPaste: true });
    }
  });

  // Drag-and-drop image upload on .harness-main / #composer-form
  const mainEl = container.querySelector(".harness-main");
  const formEl = container.querySelector("#composer-form");
  if (mainEl && active) {
    let dragDepth = 0;
    const hasFiles = (e) => {
      const types = Array.from(e.dataTransfer?.types || []);
      return types.includes("Files");
    };
    const setDragHighlight = (on) => {
      formEl?.classList.toggle("drag-over", on);
      mainEl.classList.toggle("drag-over", on);
    };
    mainEl.addEventListener("dragenter", (e) => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      dragDepth += 1;
      setDragHighlight(true);
    });
    mainEl.addEventListener("dragover", (e) => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      if (e.dataTransfer) e.dataTransfer.dropEffect = "copy";
    });
    mainEl.addEventListener("dragleave", (e) => {
      if (!hasFiles(e)) return;
      dragDepth = Math.max(0, dragDepth - 1);
      if (dragDepth === 0) setDragHighlight(false);
    });
    mainEl.addEventListener("drop", (e) => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      dragDepth = 0;
      setDragHighlight(false);
      const dropped = Array.from(e.dataTransfer?.files || []);
      if (dropped.length) handleAttachFiles(dropped);
    });
  }

  ta?.addEventListener("keydown", (e) => {
    if (e.isComposing || e.keyCode === 229) return;
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
      e.preventDefault();
      submitComposer("steer");
      return;
    }
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      submitComposer("queue");
    }
  });

  container.querySelector("#composer-form")?.addEventListener("submit", (e) => {
    e.preventDefault();
    submitComposer("queue");
  });
}

function openFolderBrowserModal(ctx, container) {
  const { state, api, openModal, closeModal } = ctx;
  const active = (state.sessions || []).find((s) => s.id === state.activeSessionId) || state.sessions?.[0] || null;
  let currentPath = active?.placement?.path || "~";
  let showHidden = false;
  let currentDir = null;
  let currentIsGit = false;
  let filterText = "";

  const isKnownGit = (path) =>
    Boolean((state.projects || []).some((p) => normalizeProjectPath(p.path) === normalizeProjectPath(path) && p.is_git));

  const renderModal = () => {
    const entries = (currentDir?.entries || []).filter((ent) => {
      if (!filterText) return true;
      return ent.name.toLowerCase().includes(filterText.toLowerCase());
    });

    const rowsHtml = entries.length
      ? entries
          .map(
            (ent) => `
              <button type="button" class="fb-row" data-fb-path="${escapeHtml(ent.path)}" data-fb-git="${ent.is_git ? "1" : "0"}">
                <span class="fb-row-name">📁 ${escapeHtml(ent.name)}</span>
                ${ent.is_git ? `<span class="project-git-badge">git</span>` : ""}
              </button>
            `
          )
          .join("")
      : `<div class="fb-empty">${currentDir ? "No subdirectories found." : "Loading…"}</div>`;

    openModal(
      "Browse Folders",
      `
        <div class="fb-toolbar">
          <button type="button" class="secondary-btn compact-btn" id="fb-parent" ${!currentDir?.parent ? "disabled" : ""}>↑ Parent</button>
          <code class="fb-path-pill" title="${escapeHtml(currentDir?.path || currentPath)}">${escapeHtml(currentDir?.path || currentPath)}</code>
          <label class="fb-hidden-toggle">
            <input type="checkbox" id="fb-hidden" ${showHidden ? "checked" : ""}> Show hidden
          </label>
        </div>
        <input type="text" id="fb-filter" class="form-input" value="${escapeHtml(filterText)}" placeholder="Filter folders or jump to path (/… or ~, press Enter)">
        <div id="fb-err" class="notice-row warn hidden"></div>
        <div class="fb-list">${rowsHtml}</div>
        <div class="fb-footer">
          <button type="button" class="secondary-btn" id="fb-cancel">Cancel</button>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <button type="button" class="secondary-btn" id="fb-pin" ${!currentDir ? "disabled" : ""}>Pin Project</button>
            <button type="button" class="primary-btn" id="fb-new-here" ${!currentDir ? "disabled" : ""}>New Session Here</button>
          </div>
        </div>
      `
    );

    document.querySelector("#fb-cancel")?.addEventListener("click", closeModal);

    document.querySelector("#fb-parent")?.addEventListener("click", () => {
      if (currentDir?.parent) {
        filterText = "";
        loadDir(currentDir.parent, isKnownGit(currentDir.parent));
      }
    });

    document.querySelector("#fb-hidden")?.addEventListener("change", (e) => {
      showHidden = Boolean(e.target.checked);
      loadDir(currentDir?.path || currentPath, currentIsGit);
    });

    const filterInput = document.querySelector("#fb-filter");
    filterInput?.addEventListener("input", () => {
      filterText = filterInput.value;
      const listEl = document.querySelector(".fb-list");
      if (!listEl || !currentDir) return;
      const filtered = (currentDir.entries || []).filter(
        (ent) => !filterText || ent.name.toLowerCase().includes(filterText.toLowerCase())
      );
      listEl.innerHTML = filtered.length
        ? filtered
            .map(
              (ent) => `
                <button type="button" class="fb-row" data-fb-path="${escapeHtml(ent.path)}" data-fb-git="${ent.is_git ? "1" : "0"}">
                  <span class="fb-row-name">📁 ${escapeHtml(ent.name)}</span>
                  ${ent.is_git ? `<span class="project-git-badge">git</span>` : ""}
                </button>
              `
            )
            .join("")
        : `<div class="fb-empty">No matching folders.</div>`;
      wireRows();
    });

    filterInput?.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        const val = filterInput.value.trim();
        if (val.startsWith("/") || val.startsWith("~")) {
          filterText = "";
          loadDir(val, isKnownGit(val));
        }
      }
    });

    const wireRows = () => {
      document.querySelectorAll("[data-fb-path]").forEach((row) => {
        row.addEventListener("click", () => {
          const nextPath = row.getAttribute("data-fb-path");
          const nextGit = row.getAttribute("data-fb-git") === "1";
          filterText = "";
          loadDir(nextPath, nextGit);
        });
      });
    };
    wireRows();

    document.querySelector("#fb-pin")?.addEventListener("click", () => {
      if (!currentDir?.path) return;
      const path = normalizeProjectPath(currentDir.path);
      const hasDotGit = (currentDir.entries || []).some((e) => e.name === ".git");
      ctx.pinProject?.({
        path,
        name: projectDisplayName(path),
        is_git: currentIsGit || hasDotGit || isKnownGit(path),
      });
      closeModal();
      renderHarnessView(container, ctx);
    });

    document.querySelector("#fb-new-here")?.addEventListener("click", async () => {
      if (!currentDir?.path) return;
      const targetPath = currentDir.path;
      const btn = document.querySelector("#fb-new-here");
      if (btn) btn.disabled = true;
      try {
        closeModal();
        await quickCreateSessionInPath(targetPath, container, ctx);
      } catch (err) {
        window.alert(`Could not create session: ${err.message}`);
      }
    });
  };

  const loadDir = async (path, knownGit = false) => {
    currentPath = path;
    currentIsGit = knownGit;
    try {
      const res = await api.listDirs({ path, hidden: showHidden });
      currentDir = res;
      if (!currentIsGit) {
        currentIsGit =
          isKnownGit(res.path) || (res.entries || []).some((e) => e.name === ".git");
      }
      renderModal();
    } catch (err) {
      if (!currentDir) renderModal();
      const errEl = document.querySelector("#fb-err");
      if (errEl) {
        errEl.textContent = err.message || "Could not list directory.";
        errEl.classList.remove("hidden");
      }
    }
  };

  renderModal();
  loadDir(currentPath, isKnownGit(currentPath));
}

function openNewSessionModal(ctx, container) {
  const { state, api, openModal, closeModal, refreshSession } = ctx;
  const active = (state.sessions || []).find((s) => s.id === state.activeSessionId) || state.sessions?.[0] || null;
  const defaultModel = state.preferredModel || active?.model || state.models?.[0]?.id || "deepseek-v4.1-flash";
  const modelList = state.models?.length ? state.models : [{ id: defaultModel, label: defaultModel }];
  const modelOpts = renderModelOptionsHtml(modelList, state.connections, defaultModel);
  const defaultPath = active?.placement?.path || "/home/iodide/ligand";

  openModal(
    "Advanced New Session",
    `
      <form id="new-ses-form" style="display:flex;flex-direction:column;gap:12px;">
        <div class="form-field">
          <label for="ns-title">Title (optional)</label>
          <input id="ns-title" class="form-input" type="text" placeholder="Leave blank to auto-title from first message">
        </div>
        <div class="form-field">
          <label for="ns-model">Model</label>
          <select id="ns-model" class="form-select">${modelOpts}</select>
        </div>
        <div class="form-field">
          <label for="ns-place">Placement</label>
          <select id="ns-place" class="form-select">
            <option value="tin:live" ${!api.demoMode ? "selected" : ""}>On tin — live filesystem (supported in Server v0)</option>
            <option value="sandbox:worktree" ${api.demoMode ? "selected" : ""}>Sandbox — git worktree</option>
            <option value="sandbox:overlay">Sandbox — copy-on-write overlay</option>
          </select>
        </div>
        <div class="form-field">
          <label for="ns-path">Workspace path</label>
          <input id="ns-path" class="form-input" type="text" value="${escapeHtml(defaultPath)}">
        </div>
        <div class="form-field">
          <label for="ns-mode">Permissions mode</label>
          <select id="ns-mode" class="form-select">
            <option value="bypass">bypass (Sylvia default; capabilities still gated by grants)</option>
            <option value="default">default (ask on outward actions)</option>
          </select>
        </div>
        <div class="form-field">
          <label>Optional initial capability grant</label>
          <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;">
            <label style="font-weight:400;"><input type="checkbox" id="ns-grant-spend"> Can spend up to $</label>
            <input type="number" id="ns-spend-usd" class="form-input" value="10" min="1" step="1" style="width:86px;">
          </div>
        </div>
        <div id="ns-err" class="notice-row warn hidden"></div>
        <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:4px;">
          <button type="button" class="secondary-btn" id="ns-cancel">Cancel</button>
          <button type="submit" class="primary-btn">Create Session</button>
        </div>
      </form>
    `
  );

  document.querySelector("#ns-cancel")?.addEventListener("click", closeModal);
  document.querySelector("#new-ses-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const [pKind, pWs] = document.querySelector("#ns-place").value.split(":");
    const path = normalizeProjectPath(document.querySelector("#ns-path").value.trim() || "/home/iodide/ligand");
    const placement = pKind === "tin" ? { kind: "tin", path } : { kind: "sandbox", workspace: pWs, path };
    const grants = [];
    if (document.querySelector("#ns-grant-spend").checked) {
      grants.push({ kind: "spend", budget_usd: Number(document.querySelector("#ns-spend-usd").value || 10), spent_usd: 0 });
    }
    const rawTitle = document.querySelector("#ns-title").value.trim();
    const payload = {
      model: document.querySelector("#ns-model").value,
      placement,
      mode: document.querySelector("#ns-mode").value,
      grants,
    };
    if (rawTitle) payload.title = rawTitle;
    try {
      const created = await api.createSession(payload);
      if (!state.sessions.some((s) => s.id === created.id)) {
        state.sessions.unshift(created);
      }
      state.activeSessionId = created.id;
      state.collapsedProjects?.delete(path);
      closeModal();
      await refreshSession(created.id);
      container?.querySelector("#composer-input")?.focus();
    } catch (err) {
      const errEl = document.querySelector("#ns-err");
      if (errEl) {
        errEl.textContent = err.message;
        errEl.classList.remove("hidden");
      }
    }
  });
}

function openGrantsModal(ctx, session) {
  const { api, openModal, closeModal, refreshSession } = ctx;
  const existingHtml = (session.grants || [])
    .map(
      (g) => `
        <div class="history-row">
          <span><strong>${escapeHtml(g.kind)}</strong>${g.budget_usd != null ? ` ($${Number(g.spent_usd || 0).toFixed(2)} / $${Number(g.budget_usd).toFixed(2)})` : ""}</span>
          <button type="button" class="danger-btn compact-btn" data-revoke-grant="${escapeHtml(g.kind)}">Revoke</button>
        </div>
      `
    )
    .join("");

  openModal(
    `Capability Grants — ${session.title}`,
    `
      <div style="font-size:13px;color:var(--text-secondary);">
        Paid provider keys stay inside the <code>ligand</code> secret broker unless a per-session <strong>spend</strong> budget grant is active.
      </div>
      <div class="history-list">${existingHtml || `<div style="color:var(--muted);">No active capability grants on this session.</div>`}</div>
      <hr style="border:none;border-top:1px solid var(--line);width:100%;">
      <form id="grant-add-form" style="display:flex;gap:8px;flex-wrap:wrap;align-items:flex-end;">
        <div class="form-field">
          <label for="gr-usd">Set / update spend cap (USD)</label>
          <input id="gr-usd" type="number" class="form-input" value="15" min="1" step="1" style="width:120px;">
        </div>
        <button type="submit" class="primary-btn">Grant Spend Cap</button>
      </form>
    `
  );

  document.querySelectorAll("[data-revoke-grant]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      await api.updateGrant(session.id, { action: "remove", kind: btn.getAttribute("data-revoke-grant") });
      closeModal();
      await refreshSession(session.id);
    });
  });

  document.querySelector("#grant-add-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const grant = { kind: "spend", budget_usd: Number(document.querySelector("#gr-usd").value || 15), spent_usd: 0 };
    await api.updateGrant(session.id, { action: "add", grant });
    closeModal();
    await refreshSession(session.id);
  });
}
