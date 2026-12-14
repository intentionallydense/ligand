import { escapeHtml, renderMarkdown } from "./markdown.js";
import { makeClientId } from "./api.js";

function formatClock(iso) {
  if (!iso) return "";
  try {
    const d = new Date(iso);
    return d.toISOString().replace("T", " ").slice(11, 16) + "Z";
  } catch (_) {
    return "";
  }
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
  const agents = (state.participants || []).filter((p) => p.kind === "agent");
  const defaultAgentId = agents[0]?.id || "ptc_ligand_go";
  const active = (state.sessions || []).find((s) => s.id === state.activeSessionId) || state.sessions?.[0] || null;
  const defaultModelId = state.models?.[0]?.id || "deepseek-v4.1-flash";
  const model = state.preferredModel || active?.model || defaultModelId;
  const placement = api.demoMode
    ? { kind: "sandbox", workspace: "worktree", path }
    : { kind: "tin", path };

  const created = await api.createSession({
    agent: defaultAgentId,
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

export function renderHarnessView(container, ctx) {
  const { state, api, openModal, closeModal, navigate, refreshSession, setContextPill } = ctx;
  const sessions = state.sessions || [];
  const active = sessions.find((s) => s.id === state.activeSessionId) || sessions[0] || null;
  if (active && state.activeSessionId !== active.id) {
    state.activeSessionId = active.id;
  }
  const items = active ? state.itemsBySession.get(active.id) || [] : [];
  const participantById = new Map((state.participants || []).map((p) => [p.id, p]));
  const knownSlugs = state.knownWikiSlugs;

  // Latest pinned steps item wins
  let latestSteps = null;
  const toolResultsByCallId = new Map();
  for (const it of items) {
    if (it.type === "steps" && Array.isArray(it.steps)) latestSteps = it;
    if (it.type === "tool_result" && it.call_id) toolResultsByCallId.set(it.call_id, it);
  }

  const projectGroups = buildProjectGroups(state);
  const sidebarItemsHtml = projectGroups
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
                    ${stateBadge}
                  </div>
                  <div class="session-item-meta">
                    <span>${escapeHtml(placeTag)}</span>
                    <span>·</span>
                    <span>${escapeHtml(s.model || "")}</span>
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

  let mainHtml = `<div style="padding:32px;color:var(--muted);">No sessions yet. Create one to start.</div>`;

  if (active) {
    const place = active.placement || { kind: "sandbox", workspace: "worktree", path: "" };
    const isTin = place.kind === "tin";
    const isBypass = active.mode === "bypass";

    const grantsHtml = (active.grants || [])
      .map((g) => {
        if (g.kind === "spend") {
          return `<span class="chip good" title="Per-session broker spend cap">spend $${Number(g.spent_usd || 0).toFixed(2)} / $${Number(g.budget_usd || 0).toFixed(2)}</span>`;
        }
        return `<span class="chip warn">${escapeHtml(g.kind)}</span>`;
      })
      .join("");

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

    // Pinned steps
    let stepsHtml = "";
    if (latestSteps && latestSteps.steps.length) {
      const doneCount = latestSteps.steps.filter((s) => s.state === "done").length;
      const doing = latestSteps.steps.find((s) => s.state === "doing");
      const rows = latestSteps.steps
        .map((st) => {
          const icon = st.state === "done" ? "✓" : st.state === "doing" ? "▸" : "○";
          return `<li class="step-row ${escapeHtml(st.state)}"><span>${icon}</span><span>${escapeHtml(st.text)}</span></li>`;
        })
        .join("");
      stepsHtml = `
        <details class="steps-pinned" ${state.stepsExpanded ? "open" : ""}>
          <summary class="steps-summary">
            <span>Steps (${doneCount}/${latestSteps.steps.length})${doing ? ` — ${escapeHtml(doing.text)}` : ""}</span>
            <span style="font-size:11.5px;color:var(--muted);">toggle</span>
          </summary>
          <ul class="steps-list">${rows}</ul>
        </details>
      `;
    }

    // Render ordered items
    const streamItemsHtml = items
      .map((it) => {
        if (it.type === "steps") return ""; // shown in pinned header
        if (it.type === "tool_result" && it.call_id) return ""; // paired inside tool_call card

        const actor = participantById.get(it.actor);
        const actorName = actor ? actor.display : it.actor || "system";
        const actorKind = actor ? (actor.kind === "agent" ? actor.model || "agent" : "human") : "";

        if (it.type === "message") {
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
          const attHtml = (it.attachments || []).length
            ? `<div style="margin-top:8px;display:flex;gap:6px;flex-wrap:wrap;">${it.attachments
                .map(
                  (a) =>
                    `<a class="chip" href="/api/blobs/${encodeURIComponent(a.blob_id)}" target="_blank" rel="noopener noreferrer">📎 ${escapeHtml(a.name || a.blob_id)}</a>`
                )
                .join("")}</div>`
            : "";
          return `
            <article class="msg-card role-${escapeHtml(it.role || "assistant")}">
              <div class="msg-head">
                <span class="actor-badge">
                  ${escapeHtml(actorName)}
                  ${actorKind ? `<span class="actor-kind">${escapeHtml(actorKind)}</span>` : ""}
                </span>
                <span>${escapeHtml(formatClock(it.at))}</span>
              </div>
              ${cvHtml}
              <div class="msg-body">${renderMarkdown(it.text || "", { knownSlugs })}</div>
              ${attHtml}
            </article>
          `;
        }

        if (it.type === "thinking") {
          return `
            <details class="thinking-box">
              <summary>
                <span>💭 ${escapeHtml(actorName)} thinking${it.redacted ? " (redacted)" : ""}</span>
                <span>${escapeHtml(formatClock(it.at))}</span>
              </summary>
              <div class="thinking-content">${it.redacted ? "Thinking content redacted by provider." : escapeHtml(it.text || "")}</div>
            </details>
          `;
        }

        if (it.type === "tool_call") {
          const res = toolResultsByCallId.get(it.call_id);
          const status = res ? (res.ok ? "done" : "error") : it.status || "running";
          const statusCls = status === "done" ? "good" : status === "error" || status === "denied" ? "bad" : "warn";
          const riskHtml = (it.risk || []).map((r) => `<span class="chip warn">${escapeHtml(r)}</span>`).join(" ");
          const blobHtml = res?.body_ref
            ? `<div style="margin-top:6px;"><a href="/api/blobs/${encodeURIComponent(res.body_ref.blob_id)}" target="_blank" rel="noopener noreferrer">Download full output (${Math.round((res.body_ref.size || 0) / 1024)} KB)</a></div>`
            : "";
          return `
            <details class="tool-box">
              <summary>
                <span>⚙ <code>${escapeHtml(it.tool || "tool")}</code> ${res?.summary ? `— ${escapeHtml(res.summary)}` : ""}</span>
                <span style="display:inline-flex;gap:6px;align-items:center;">${riskHtml}<span class="chip ${statusCls}">${escapeHtml(status)}</span></span>
              </summary>
              <div class="tool-content">${escapeHtml(it.args_canonical || JSON.stringify(it.args || {}, null, 2))}${
            res ? `\n\n--- result ---\n${escapeHtml(res.text || res.summary || "")}` : ""
          }</div>
              ${blobHtml}
            </details>
          `;
        }

        if (it.type === "notice") {
          const isWarn = it.kind === "budget_warn" || it.kind === "rate_limit";
          return `<div class="notice-row ${isWarn ? "warn" : ""}"><span>ℹ ${escapeHtml(it.text || "")}</span></div>`;
        }

        if (it.type === "approval") {
          const decided = Boolean(it.decision);
          const scopeLabel = it.session_scope_label || "Allow similar calls for this session";
          return `
            <section class="approval-card ${decided ? "resolved" : ""}" data-approval-id="${escapeHtml(it.id)}">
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
      })
      .join("");

    // Model list for inline composer picker (include active.model if not in state.models)
    const availableModels = state.models?.length ? [...state.models] : [];
    if (active.model && !availableModels.some((m) => m.id === active.model)) {
      availableModels.unshift({ id: active.model, label: active.model });
    }
    const selectedModel = active.model || state.preferredModel || availableModels[0]?.id || "";
    const modelOpts = availableModels
      .map(
        (m) =>
          `<option value="${escapeHtml(m.id)}" ${m.id === selectedModel ? "selected" : ""}>${escapeHtml(m.label || m.id)}</option>`
      )
      .join("");

    // Active context pill in composer
    const cp = state.composerContext;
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

    const pendingFilesHtml = (state.pendingAttachments || [])
      .map(
        (a, idx) =>
          `<span class="chip">📎 ${escapeHtml(a.name)} <button type="button" class="ghost-btn compact-btn" data-rm-att="${idx}" style="min-height:18px;padding:0 4px;">✕</button></span>`
      )
      .join("");

    mainHtml = `
      ${banners.join("")}
      <div class="session-header">
        <div class="session-header-top">
          <div class="session-title-group">
            <button type="button" class="secondary-btn compact-btn mobile-sessions-btn" id="btn-mob-sessions">☰ Projects</button>
            <div class="session-title-wrap" id="session-title-wrap">
              <h1 class="session-title">${escapeHtml(active.title || active.id)}</h1>
              <button type="button" class="ghost-btn compact-btn rename-btn" id="btn-rename-session" title="Rename session" aria-label="Rename session">✎</button>
            </div>
            <span class="chip ${isTin ? "warn" : ""}" title="${escapeHtml(place.path || "")}">
              ${isTin ? "on tin" : `sandbox · ${escapeHtml(place.workspace || "worktree")}`}
            </span>
            ${active.taint ? `<span class="chip warn" title="Untrusted external content read this turn; outward tools require approval">tainted</span>` : ""}
            ${grantsHtml}
          </div>
          <div class="session-controls">
            <select id="sel-session-mode" class="inline-select" aria-label="Permissions mode" ${active.state === "running" ? "disabled" : ""}>
              <option value="default" ${active.mode === "default" ? "selected" : ""}>mode: default (ask)</option>
              <option value="bypass" ${active.mode === "bypass" ? "selected" : ""}>mode: bypass</option>
            </select>
            <button type="button" class="secondary-btn compact-btn" id="btn-manage-grants">+ Grant</button>
          </div>
        </div>
        ${workspaceBarHtml}
      </div>

      ${stepsHtml}

      <div class="turn-stream" id="turn-stream">
        <div class="stream-inner">
          ${streamItemsHtml || `<div style="color:var(--muted);text-align:center;padding:28px 0;">Empty session — send a message below.</div>`}
        </div>
      </div>

      <form class="composer-wrap" id="composer-form">
        <div class="composer-inner">
          ${
            composerPillHtml || pendingFilesHtml
              ? `<div class="composer-pills">${composerPillHtml}${pendingFilesHtml}</div>`
              : ""
          }
          <div class="composer-row">
            <label class="secondary-btn icon-btn" title="Attach file" style="cursor:pointer;">
              📎
              <input type="file" id="composer-file" class="hidden">
            </label>
            <textarea id="composer-input" class="composer-textarea" rows="1" placeholder="Message ${escapeHtml(
              participantById.get(active.agent)?.display || active.model || "harness"
            )}… (Enter to send, Shift+Enter for newline)">${escapeHtml(state.composerDraft || "")}</textarea>
            ${
              active.state === "running"
                ? `<button type="button" class="danger-btn" id="btn-interrupt">Stop</button>`
                : `<button type="submit" class="primary-btn" id="btn-send">Send</button>`
            }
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

  container.innerHTML = `
    <div class="harness-layout">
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
    </div>
  `;

  // Scroll stream to bottom on initial render
  const streamEl = container.querySelector("#turn-stream");
  if (streamEl) streamEl.scrollTop = streamEl.scrollHeight;

  // Event wiring
  const stepsEl = container.querySelector(".steps-pinned");
  stepsEl?.addEventListener("toggle", () => {
    state.stepsExpanded = stepsEl.open;
  });

  container.querySelector("#btn-mob-sessions")?.addEventListener("click", () => {
    state.mobileSidebarOpen = !state.mobileSidebarOpen;
    container.querySelector("#session-sidebar")?.classList.toggle("mobile-open", state.mobileSidebarOpen);
  });

  container.querySelectorAll("[data-toggle-project]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const path = btn.getAttribute("data-toggle-project");
      if (!path) return;
      if (state.collapsedProjects.has(path)) state.collapsedProjects.delete(path);
      else state.collapsedProjects.add(path);
      renderHarnessView(container, ctx);
    });
  });

  container.querySelectorAll("[data-new-in-project]").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      const path = btn.getAttribute("data-new-in-project");
      if (!path) return;
      btn.disabled = true;
      try {
        await quickCreateSessionInPath(path, container, ctx);
      } catch (err) {
        window.alert(`Could not create session: ${err.message}`);
        btn.disabled = false;
      }
    });
  });

  container.querySelectorAll("[data-select-session]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const sid = btn.getAttribute("data-select-session");
      state.activeSessionId = sid;
      state.mobileSidebarOpen = false;
      await refreshSession(sid);
    });
  });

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
      renderHarnessView(container, ctx);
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

  // Approval buttons
  container.querySelectorAll("[data-apr-toggle-steer]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-apr-toggle-steer");
      const row = container.querySelector(`#steer-row-${CSS.escape(id)}`);
      row?.classList.toggle("hidden");
      container.querySelector(`#steer-note-${CSS.escape(id)}`)?.focus();
    });
  });

  container.querySelectorAll("[data-apr-choice]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const aprId = btn.getAttribute("data-apr-id");
      const choice = btn.getAttribute("data-apr-choice");
      const noteEl = container.querySelector(`#steer-note-${CSS.escape(aprId)}`);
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

  // Composer context & attachments
  container.querySelector("#btn-clear-ctx")?.addEventListener("click", () => {
    setContextPill(null);
    renderHarnessView(container, ctx);
  });

  container.querySelectorAll("[data-rm-att]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const idx = Number(btn.getAttribute("data-rm-att"));
      state.pendingAttachments.splice(idx, 1);
      renderHarnessView(container, ctx);
    });
  });

  container.querySelector("#composer-file")?.addEventListener("change", async (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    try {
      const uploaded = await api.uploadBlob(file);
      state.pendingAttachments.push(uploaded);
      renderHarnessView(container, ctx);
    } catch (err) {
      window.alert(`Upload failed: ${err.message}`);
    }
  });

  const ta = container.querySelector("#composer-input");
  ta?.addEventListener("input", () => {
    state.composerDraft = ta.value;
    // Reset retry client_id whenever draft content changes
    state.pendingInputClientId = null;
  });

  ta?.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      container.querySelector("#composer-form")?.requestSubmit();
    }
  });

  container.querySelector("#btn-interrupt")?.addEventListener("click", async () => {
    if (!active) return;
    await api.interruptSession(active.id);
    await refreshSession(active.id);
  });

  container.querySelector("#composer-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!active) return;
    const text = (ta?.value || "").trim();
    if (!text && !state.pendingAttachments.length) return;

    // Preserve same client_id if retrying after a mobile network blip!
    if (!state.pendingInputClientId) {
      state.pendingInputClientId = makeClientId("cli");
    }
    const sendBtn = container.querySelector("#btn-send");
    if (sendBtn) sendBtn.disabled = true;

    try {
      await api.sendInput(active.id, {
        client_id: state.pendingInputClientId,
        text,
        attachments: [...state.pendingAttachments],
        context_view: state.composerContext || null,
      });
      state.composerDraft = "";
      state.pendingInputClientId = null;
      state.pendingAttachments = [];
      state.composerContext = null;
      await refreshSession(active.id);
    } catch (err) {
      window.alert(`Send failed (safe to retry — idempotent client_id kept): ${err.message}`);
      if (sendBtn) sendBtn.disabled = false;
    }
  });

  // Intercept internal [[WikiLinks]] inside messages
  container.querySelectorAll("a[data-wikilink]").forEach((a) => {
    a.addEventListener("click", (e) => {
      const exists = a.getAttribute("data-exists") === "1";
      const slug = a.getAttribute("data-wikilink");
      if (!exists) {
        e.preventDefault();
        ctx.openRedlinkSheet(slug);
      }
    });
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
  const agents = (state.participants || []).filter((p) => p.kind === "agent");
  const agentOpts = (agents.length ? agents : [{ id: "ptc_ligand_go", display: "Ligand Harness" }])
    .map((a) => `<option value="${escapeHtml(a.id)}">${escapeHtml(a.display)} (${escapeHtml(a.model || a.handle)})</option>`)
    .join("");
  const defaultModel = state.preferredModel || active?.model || state.models?.[0]?.id || "deepseek-v4.1-flash";
  const modelOpts = (state.models?.length ? state.models : [{ id: defaultModel, label: defaultModel }])
    .map(
      (m) =>
        `<option value="${escapeHtml(m.id)}" ${m.id === defaultModel ? "selected" : ""}>${escapeHtml(m.label || m.id)}</option>`
    )
    .join("");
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
          <label for="ns-agent">Agent participant</label>
          <select id="ns-agent" class="form-select">${agentOpts}</select>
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
      agent: document.querySelector("#ns-agent").value,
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
