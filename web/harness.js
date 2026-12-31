import { escapeHtml, renderMarkdown } from "./markdown.js";
import {
  makeClientId,
  insertItemBySeq,
  sortItemsBySeq,
  buildDefaultBackends,
  MAX_ATTACHMENTS,
  BLOB_UPLOAD_MAX,
} from "./api.js";
import {
  formatTokenCount,
  formatExactTokens,
  formatCachePct,
  renderTokenSpan,
  USAGE_KIND_ORDER,
  USAGE_KIND_TITLES,
} from "./usage.js";
import {
  renderUnifiedDiffHtml,
  openPromptsModal,
  renderInspectorProjectStateHtml,
  wireInspectorProjectState,
  renderPromptButtonBadgeHtml,
} from "./prompts.js";
import {
  renderInspectorContextHtml,
  wireInspectorContext,
  ensureSessionContext,
  wireStreamContextControls,
  findCoveringRecall,
  isItemPinned,
  canWriteSessionContext,
  getActiveRunningTurnId,
  isPinnableMessage,
  isGrowingReply,
  syncStreamContextBadges,
  summarizeLostCategories,
  renderSandboxNoticeHtml,
  renderHeaderContextRingHtml,
  wireHeaderContextRing,
  syncHeaderContextRing,
  unwrapToolCall,
} from "./context.js";
import { openSearchModal } from "./search.js";
import { renderBoardNoticeItemHtml, formatSwarmStateInfo, formatCompactTokens } from "./board.js";

export {
  renderUnifiedDiffHtml,
  summarizeLostCategories,
  renderSandboxNoticeHtml,
  renderHeaderContextRingHtml,
};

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

export function formatAge(iso, nowMs = Date.now()) {
  if (!iso) return "";
  const ts = Date.parse(iso);
  if (!Number.isFinite(ts)) return "";
  const secs = Math.max(0, Math.floor((nowMs - ts) / 1000));
  if (secs < 60) return "just now";
  const d = Math.floor(secs / 86400);
  const h = Math.floor((secs % 86400) / 3600);
  const m = Math.floor((secs % 3600) / 60);
  if (d > 0) return `${d}d ${h}h`;
  if (h > 0) return `${h}h ${m}m`;
  return `${m}m`;
}

function formatDuration(startedIso, endedIso = null, nowMs = Date.now()) {
  if (!startedIso) return "";
  const startMs = Date.parse(startedIso);
  if (!Number.isFinite(startMs)) return "";
  const endMs = endedIso ? Date.parse(endedIso) : nowMs;
  if (!Number.isFinite(endMs)) return "";
  const secs = Math.max(0, Math.floor((endMs - startMs) / 1000));
  if (secs < 60) return `${secs}s`;
  const h = Math.floor(secs / 3600);
  const m = Math.floor((secs % 3600) / 60);
  const s = secs % 60;
  if (h > 0) return `${h}h ${m}m`;
  return `${m}m ${s}s`;
}

function getRunningJobs(session) {
  return (session?.jobs || []).filter((j) => j && j.state === "running");
}

const PREVIEW_OPEN_SVG = `<svg class="preview-open-icon" width="11" height="11" viewBox="0 0 12 12" fill="none" aria-hidden="true"><path d="M4.25 2.75H9.25V7.75M9 3L3 9" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round"/></svg>`;

export function getActivePreviews(session) {
  if (!Array.isArray(session?.previews) || !session.previews.length) return [];
  const byPort = new Map();
  for (const raw of session.previews) {
    if (!raw || typeof raw !== "object") continue;
    const port = Number(raw.port);
    if (!Number.isInteger(port) || port < 1 || port > 65535) continue;
    if (byPort.has(port)) continue;
    byPort.set(port, {
      port,
      job_id: typeof raw.job_id === "string" && raw.job_id.trim() ? raw.job_id.trim() : null,
      since: typeof raw.since === "string" && raw.since.trim() ? raw.since.trim() : null,
    });
  }
  return Array.from(byPort.values()).sort((a, b) => a.port - b.port);
}

export function validatePreviewTicketUrl(rawUrl) {
  if (typeof rawUrl !== "string" || !rawUrl.trim()) return null;
  try {
    const parsed = new URL(rawUrl.trim());
    if (parsed.protocol !== "https:" && parsed.protocol !== "http:") return null;
    return parsed.toString();
  } catch (_) {
    return null;
  }
}

// Open a sandbox dev-server preview in a new top-level tab (never an iframe), severing `opener`
// synchronously inside the tap gesture before awaiting the one-time ticket so iOS/macOS Safari
// WebKit popup blockers never swallow the tap.
export async function openSessionPreviewPort(
  ctx,
  active,
  port,
  { windowObj = typeof window !== "undefined" ? window : null, onError = null } = {}
) {
  const portNum = Number(port);
  if (!active?.id || !Number.isInteger(portNum) || portNum < 1 || portNum > 65535) {
    throw new Error("Invalid session or preview port");
  }
  let popup = null;
  if (windowObj && typeof windowObj.open === "function") {
    try {
      popup = windowObj.open("about:blank", "_blank");
      if (popup) {
        try {
          popup.opener = null;
        } catch (_) {}
      }
    } catch (_) {
      popup = null;
    }
  }
  try {
    const res = await ctx.api.createSessionPreviewTicket(active.id, portNum);
    const safeUrl = validatePreviewTicketUrl(res?.url);
    if (!safeUrl) {
      throw new Error("Server returned an invalid preview URL");
    }
    if (popup && popup.location && typeof popup.location.replace === "function") {
      popup.location.replace(safeUrl);
    } else if (windowObj?.location && typeof windowObj.location.assign === "function") {
      windowObj.location.assign(safeUrl);
    }
    return safeUrl;
  } catch (err) {
    if (popup && typeof popup.close === "function") {
      try {
        popup.close();
      } catch (_) {}
    }
    const msg = err?.status === 404 ? `Nothing is listening on port ${portNum} anymore.` : `Could not open preview :${portNum}: ${err?.message || err}`;
    if (typeof onError === "function") {
      onError(msg, err);
    } else if (windowObj && typeof windowObj.alert === "function") {
      windowObj.alert(msg);
    }
    return null;
  }
}

function renderInlinePreviewButtonsHtml(previews, { compact = false } = {}) {
  if (!Array.isArray(previews) || !previews.length) return "";
  return previews
    .map((p) => {
      const label = compact ? `:${p.port}` : `Open :${p.port}`;
      return `<button type="button" class="ghost-btn compact-btn job-mini-btn job-preview-link" data-open-preview-port="${p.port}" title="Open dev server on port ${p.port} in a new tab"><span>${label}</span>${PREVIEW_OPEN_SVG}</button>`;
    })
    .join("");
}

function getPreviewsForJobId(session, jobId) {
  if (!jobId) return [];
  return getActivePreviews(session).filter((p) => p.job_id === jobId);
}

function getPreviewsForCallId(session, callId) {
  if (!callId || !Array.isArray(session?.jobs)) return [];
  const job = session.jobs.find((j) => j && j.call_id === callId);
  if (!job?.id) return [];
  return getPreviewsForJobId(session, job.id);
}

export function isSessionSwitchingSandbox(session) {
  return Boolean(session?.sandbox_switch);
}

export function isSessionDiscarded(session) {
  if (session?.sandbox_switch) return false;
  return Boolean(session?.workspace_status?.state === "discarded");
}

export function isVmSession(session) {
  return Boolean(session?.placement?.workspace === "vm" || session?.workspace_status?.workspace === "vm");
}

export function sessionPeerCoordinatorId(session) {
  const peerOf = session?.placement?.peer_of;
  if (typeof peerOf === "string" && peerOf.trim()) return peerOf.trim();
  const crewJob = session?.crew?.job;
  if (typeof crewJob === "string" && crewJob.trim() && crewJob.trim() !== session?.id) {
    return crewJob.trim();
  }
  return null;
}

export function sessionSourcePath(session, sesById = null) {
  if (session?.placement?.source) {
    return normalizeProjectPath(session.placement.source);
  }
  const coordId = sessionPeerCoordinatorId(session);
  if (coordId) {
    const coord =
      sesById instanceof Map
        ? sesById.get(coordId)
        : Array.isArray(sesById)
        ? sesById.find((x) => x && x.id === coordId)
        : null;
    if (coord && coord !== session) {
      return normalizeProjectPath(coord?.placement?.source || coord?.placement?.path || "/home/iodide");
    }
    const rawPath = String(session?.placement?.path || "").trim();
    if (isVmSession(session) && rawPath) {
      const gh = typeof session?.placement?.github === "string" ? session.placement.github.trim() : "";
      if (gh) {
        const repoBase = gh.replace(/\.git$/, "").split("/").pop();
        const slash = rawPath.lastIndexOf("/");
        if (repoBase && slash >= 0) {
          return normalizeProjectPath(`${rawPath.slice(0, slash) || ""}/${repoBase}`);
        }
      }
      const peerName = typeof session?.crew?.name === "string" ? session.crew.name.trim() : "";
      if (peerName) {
        const suffix = `-${peerName}`;
        if (rawPath.endsWith(suffix) && rawPath.length > suffix.length) {
          return normalizeProjectPath(rawPath.slice(0, -suffix.length));
        }
      }
    }
  }
  return normalizeProjectPath(session?.placement?.path || "/home/iodide");
}

export function formatPlacementLabel(session) {
  const place = session?.placement || { kind: "tin", path: "" };
  if (place.kind === "tin") return "on tin";
  const wsKind = place.workspace || session?.workspace_status?.workspace || "worktree";
  if (wsKind === "vm") {
    const isPeer = Boolean(sessionPeerCoordinatorId(session));
    const peerName = isPeer && typeof session?.crew?.name === "string" ? session.crew.name : "";
    const stype = typeof place.server_type === "string" && place.server_type ? ` · ${place.server_type}` : "";
    const prefix = isPeer ? `VM peer${peerName ? ` (${peerName})` : ""}${stype}` : `VM${stype}`;
    const branch = place.branch || session?.workspace_status?.branch || "";
    return branch ? `${prefix} · ${branch}` : prefix;
  }
  if (wsKind === "overlay") return "sandbox · overlay";
  const branch = place.branch || session?.workspace_status?.branch || "";
  const target = place.target_branch || session?.workspace_status?.target_branch || "";
  if (branch) {
    return `sandbox · worktree (${branch}${target ? ` → ${target}` : ""})`;
  }
  return `sandbox · ${wsKind}`;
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

const BRANCH_ICON_SVG = `<svg class="loc-branch-icon" width="13" height="13" viewBox="0 0 16 16" fill="none" aria-hidden="true"><circle cx="4.5" cy="3.5" r="1.75" stroke="currentColor" stroke-width="1.4"/><circle cx="11.5" cy="5.5" r="1.75" stroke="currentColor" stroke-width="1.4"/><circle cx="4.5" cy="12.5" r="1.75" stroke="currentColor" stroke-width="1.4"/><path d="M4.5 5.25V10.75M11.5 7.25C11.5 9.6 9.5 10.25 6.25 10.25H4.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg>`;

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

export function tildePath(rawPath) {
  const norm = normalizeProjectPath(rawPath);
  const m = norm.match(/^\/(?:home|Users)\/[^/]+(\/.*)?$/);
  if (m) return `~${m[1] || ""}`;
  return norm;
}

export function buildRecoverCommand(active) {
  const ws = active?.workspace_status || {};
  if (ws.kept_ref) {
    const slug =
      String(active?.handle || "work")
        .replace(/[^a-zA-Z0-9._-]+/g, "-")
        .replace(/^-+|-+$/g, "") || "work";
    return `git branch recovered-${slug} ${ws.kept_ref}`;
  }
  if (ws.trash) return String(ws.trash);
  return "";
}

async function copyRecoverCommand(ctx, btn, active) {
  const cmd = btn?.getAttribute("data-recover-cmd") || buildRecoverCommand(active);
  if (!cmd) return;
  const what = cmd.startsWith("git ") ? "recovery command" : "trash path";
  const ok = await copyTextToClipboard(cmd);
  ctx.showToast?.({ message: ok ? `Copied ${what}` : `Could not copy — the ${what} is: ${cmd}` });
}

async function copyTextToClipboard(text) {
  const str = String(text || "");
  if (!str) return false;
  try {
    if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(str);
      return true;
    }
  } catch (_) {}
  try {
    if (typeof document !== "undefined" && document.body) {
      const ta = document.createElement("textarea");
      ta.value = str;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand?.("copy");
      ta.remove();
      return Boolean(ok);
    }
  } catch (_) {}
  return false;
}

function orderGroupSessionsWithPeers(sessions) {
  if (!Array.isArray(sessions) || sessions.length <= 1) return sessions || [];
  const inGroupById = new Map(sessions.map((s) => [s.id, s]));
  const peersByCoord = new Map();
  for (const s of sessions) {
    const coordId = sessionPeerCoordinatorId(s);
    if (coordId && inGroupById.has(coordId)) {
      let list = peersByCoord.get(coordId);
      if (!list) {
        list = [];
        peersByCoord.set(coordId, list);
      }
      list.push(s);
    }
  }
  if (!peersByCoord.size) return sessions;
  for (const list of peersByCoord.values()) {
    list.sort((a, b) => {
      const ca = String(a?.created || "");
      const cb = String(b?.created || "");
      if (ca !== cb) return ca.localeCompare(cb);
      return String(a?.id || "").localeCompare(String(b?.id || ""));
    });
  }
  const emitted = new Set();
  const out = [];
  for (const s of sessions) {
    if (emitted.has(s.id)) continue;
    const coordId = sessionPeerCoordinatorId(s);
    if (coordId && inGroupById.has(coordId)) {
      const coord = inGroupById.get(coordId);
      if (!emitted.has(coord.id)) {
        emitted.add(coord.id);
        out.push(coord);
        for (const p of peersByCoord.get(coord.id) || []) {
          if (!emitted.has(p.id)) {
            emitted.add(p.id);
            out.push(p);
          }
        }
      }
      continue;
    }
    emitted.add(s.id);
    out.push(s);
    for (const p of peersByCoord.get(s.id) || []) {
      if (!emitted.has(p.id)) {
        emitted.add(p.id);
        out.push(p);
      }
    }
  }
  return out;
}

export function buildProjectGroups(state) {
  const groups = new Map();
  const sesById = new Map((state?.sessions || []).filter(Boolean).map((s) => [s.id, s]));
  const ensureGroup = (rawPath, meta = {}, { local = false } = {}) => {
    const path = normalizeProjectPath(rawPath);
    let g = groups.get(path);
    if (!g) {
      g = {
        path,
        name: meta.name || projectDisplayName(path),
        is_git: Boolean(meta.is_git),
        is_local: Boolean(local),
        sessions: [],
      };
      groups.set(path, g);
    } else {
      if (meta.is_git) g.is_git = true;
      if (local) g.is_local = true;
      if (meta.name && !g.name) g.name = meta.name;
    }
    return g;
  };

  for (const p of state.projects || []) {
    if (p?.path) ensureGroup(p.path, p, { local: true });
  }
  for (const p of state.pinnedProjects || []) {
    if (p?.path) ensureGroup(p.path, p, { local: true });
  }
  for (const s of state.sessions || []) {
    if (s?.archived) continue;
    const g = ensureGroup(sessionSourcePath(s, sesById), {}, { local: !isVmSession(s) });
    g.sessions.push(s);
  }
  const result = Array.from(groups.values());
  for (const g of result) {
    g.sessions = orderGroupSessionsWithPeers(g.sessions);
  }
  return result;
}

export function areSandboxesEnabled(state) {
  if (!state || !state.features || typeof state.features !== "object") return true;
  return state.features.sandboxes === true;
}

export function renderDestinationCardsHtml({
  preferSandbox = false,
  sandboxesEnabled = true,
  folderLabel = "this folder",
  idPrefix = "ns-dest",
} = {}) {
  const safeFolder = escapeHtml(folderLabel || "this folder");
  if (!sandboxesEnabled) {
    return `<div class="dest-direct-only-note">File edits and commands run directly in <code>${safeFolder}</code>.</div>`;
  }
  const copySelected = Boolean(preferSandbox);
  const directSelected = !copySelected;
  return `
    <div class="dest-cards-grid" role="radiogroup" aria-label="Session workspace destination">
      <button
        type="button"
        role="radio"
        id="${escapeHtml(idPrefix)}-direct"
        class="dest-card ${directSelected ? "is-selected" : ""}"
        data-dest-choice="direct"
        aria-checked="${directSelected ? "true" : "false"}"
      >
        <div class="dest-card-head">
          <span class="dest-card-title-row">
            <span class="loc-dot-direct" aria-hidden="true"></span>
            <span class="dest-card-title">Edit this folder directly</span>
          </span>
          <span class="dest-card-radio" aria-hidden="true"></span>
        </div>
        <div class="dest-card-desc">
          File edits and commands run live inside <code class="dest-folder-label">${safeFolder}</code>. You can switch into an isolated copy mid-session.
        </div>
      </button>
      <button
        type="button"
        role="radio"
        id="${escapeHtml(idPrefix)}-copy"
        class="dest-card ${copySelected ? "is-selected" : ""}"
        data-dest-choice="copy"
        aria-checked="${copySelected ? "true" : "false"}"
      >
        <div class="dest-card-head">
          <span class="dest-card-title-row">
            <span class="dest-icon-copy" aria-hidden="true">${BRANCH_ICON_SVG}</span>
            <span class="dest-card-title">Work in an isolated copy</span>
          </span>
          <span class="dest-card-radio" aria-hidden="true"></span>
        </div>
        <div class="dest-card-desc">
          Your real folder stays untouched while the agent runs. Review the diff and merge (or switch) whenever ready.
        </div>
      </button>
    </div>
  `;
}

export function renderSidebarSandboxToggleHtml(state) {
  if (!areSandboxesEnabled(state)) return "";
  const copyOn = Boolean(state?.preferSandbox);
  return `
    <div class="dest-seg-toggle" id="sidebar-dest-toggle" role="radiogroup" aria-label="New session destination">
      <button
        type="button"
        role="radio"
        class="dest-seg-btn ${!copyOn ? "is-active" : ""}"
        data-prefer-sandbox="0"
        aria-checked="${!copyOn ? "true" : "false"}"
        title="New sessions edit the real folder directly"
      ><span class="loc-dot-direct" aria-hidden="true"></span><span>Direct</span></button>
      <button
        type="button"
        role="radio"
        class="dest-seg-btn ${copyOn ? "is-active" : ""}"
        data-prefer-sandbox="1"
        aria-checked="${copyOn ? "true" : "false"}"
        title="New sessions work in an isolated copy (review &amp; merge when ready)"
      >${BRANCH_ICON_SVG}<span>Copy</span></button>
    </div>
  `;
}

function syncSidebarDestToggleDom(container, preferSandbox) {
  const toggle = container?.querySelector?.("#sidebar-dest-toggle");
  if (!toggle) return;
  const copyOn = Boolean(preferSandbox);
  toggle.querySelectorAll("[data-prefer-sandbox]").forEach((btn) => {
    const isCopy = btn.getAttribute("data-prefer-sandbox") === "1";
    const active = isCopy === copyOn;
    btn.classList.toggle("is-active", active);
    btn.setAttribute("aria-checked", active ? "true" : "false");
  });
}

function isSessionSandboxOffLocked(active, state) {
  return (
    active?.placement?.kind === "sandbox" &&
    !isVmSession(active) &&
    !areSandboxesEnabled(state) &&
    !isSessionDiscarded(active)
  );
}

export function isSessionReadOnly(active, state) {
  return Boolean(
    !active || active.state === "ended" || isSessionDiscarded(active) || isSessionSandboxOffLocked(active, state)
  );
}

async function quickCreateSessionInPath(rawPath, container, ctx, { sandbox } = {}) {
  const { state, api, refreshSession } = ctx;
  const path = normalizeProjectPath(rawPath);
  const active = (state.sessions || []).find((s) => s.id === state.activeSessionId) || state.sessions?.[0] || null;
  const defaultModelId = state.models?.[0]?.id || "deepseek-v4.1-flash";
  const model = state.preferredModel || active?.model || defaultModelId;
  const sbEnabled = areSandboxesEnabled(state);
  const useSandbox = sbEnabled ? (sandbox !== undefined ? Boolean(sandbox) : Boolean(state.preferSandbox)) : false;

  let created;
  try {
    created = await api.createSession({
      model,
      placement: { kind: "tin", path },
      sandbox: useSandbox,
      mode: "bypass",
    });
  } catch (err) {
    if (err?.status === 503) {
      if (err?.reason === "sandboxes_disabled") {
        throw new Error(`Sandboxes are disabled on this server: ${err.message}`);
      }
      throw new Error(`Isolated copies are unavailable on this server: ${err.message}`);
    }
    throw err;
  }
  if (!state.sessions.some((s) => s.id === created.id)) {
    state.sessions.unshift(created);
  }
  state.activeSessionId = created.id;
  state.mobileSidebarOpen = false;
  state.locationPopoverOpen = false;
  state.locationThrowAwayExpanded = false;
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

export function getPendingMergeEntries(state) {
  const sesById = new Map((state?.sessions || []).map((s) => [s.id, s]));
  const byId = new Map();

  for (const pm of state?.pendingMerges || []) {
    const sid = pm?.session;
    if (!sid) continue;
    const live = sesById.get(sid);
    const ws = live?.workspace_status || pm.workspace_status;
    if (!ws || ws.state === "discarded" || ws.pending === false) continue;
    byId.set(sid, {
      session: sid,
      handle: live?.handle || pm.handle || "",
      title: live?.title || pm.title || sid,
      state: live?.state || pm.state || "idle",
      workspace: live?.placement?.workspace || pm.workspace || ws.workspace || "worktree",
      source: live?.placement?.source || pm.source || live?.placement?.path || "",
      branch: ws.branch || pm.branch || null,
      pending_since: ws.pending_since || pm.pending_since || ws.created_at || live?.created || null,
      age: pm.age || null,
      swarm: live?.swarm || pm.swarm || null,
      workspace_status: ws,
    });
  }

  for (const s of state?.sessions || []) {
    const ws = s?.workspace_status;
    if (!ws || ws.state === "discarded" || ws.pending !== true) continue;
    if (!byId.has(s.id)) {
      byId.set(s.id, {
        session: s.id,
        handle: s.handle || "",
        title: s.title || s.id,
        state: s.state || "idle",
        workspace: s.placement?.workspace || ws.workspace || "worktree",
        source: s.placement?.source || s.placement?.path || "",
        branch: ws.branch || null,
        pending_since: ws.pending_since || ws.created_at || s.created || null,
        age: null,
        swarm: s.swarm || null,
        workspace_status: ws,
      });
    }
  }

  const list = Array.from(byId.values());
  list.sort((a, b) => {
    const ta = a.pending_since ? Date.parse(a.pending_since) : Number.POSITIVE_INFINITY;
    const tb = b.pending_since ? Date.parse(b.pending_since) : Number.POSITIVE_INFINITY;
    if (Number.isFinite(ta) && Number.isFinite(tb) && ta !== tb) return ta - tb;
    return String(a.session).localeCompare(String(b.session));
  });
  return list;
}

export function formatPeerHandleListText(handles) {
  const clean = Array.isArray(handles)
    ? handles.map((h) => String(h || "").trim().replace(/^@+/, "")).filter(Boolean)
    : [];
  if (!clean.length) return "";
  if (clean.length === 1) return `@${clean[0]}`;
  if (clean.length === 2) return `@${clean[0]} and @${clean[1]}`;
  return `${clean.slice(0, -1).map((h) => `@${h}`).join(", ")}, and @${clean[clean.length - 1]}`;
}

export function renderPendingMergesHtml(state, active) {
  const entries = getPendingMergeEntries(state);
  if (!entries.length) return "";

  const renderRow = (ent) => {
    const ws = ent.workspace_status || {};
    const isAct = active && active.id === ent.session;
    const ageLabel = ent.pending_since ? formatAge(ent.pending_since) : ent.age || "";
    const wsLabel = ent.branch || (ent.workspace === "overlay" ? "overlay" : "worktree");
    const conflictBadge =
      ws.mergeable === false
        ? `<span class="chip bad" title="${escapeHtml(ws.merge_blocker || "Merge blocked")}">${
            ws.merge_blocker_code === "conflict" ? "conflict" : "blocked"
          }</span>`
        : "";
    const holds = Array.isArray(ws.holds) ? ws.holds : [];
    const viaDiffers = Array.isArray(ws.via_differs) ? ws.via_differs : [];
    const peerNoteHtml = holds.length
      ? `<div class="pm-peer-note is-holds">Includes commits from ${escapeHtml(formatPeerHandleListText(holds))}</div>`
      : ws.merged_via && viaDiffers.length
      ? `<div class="pm-peer-note is-via-differs">Went in with @${escapeHtml(ws.merged_via)}, except/changed: ${escapeHtml(
          viaDiffers.slice(0, 3).join(", ")
        )}${viaDiffers.length > 3 ? ` (+${viaDiffers.length - 3})` : ""}</div>`
      : "";
    return `
      <div class="pm-row ${isAct ? "active" : ""}">
        <button type="button" class="pm-select-btn" data-select-session="${escapeHtml(ent.session)}">
          <div class="pm-row-top">
            <span class="pm-row-title">${escapeHtml(ent.handle || ent.title)}</span>
            <span class="pm-row-badges">${conflictBadge}${ageLabel ? `<span class="pm-age">${escapeHtml(ageLabel)}</span>` : ""}</span>
          </div>
          <div class="pm-row-meta">
            <code class="pm-branch" title="${escapeHtml(wsLabel)}">${escapeHtml(wsLabel)}</code>
            <span class="diff-ins">+${Number(ws.insertions || 0)}</span>
            <span class="diff-del">-${Number(ws.deletions || 0)}</span>
          </div>
          ${peerNoteHtml}
        </button>
        <button type="button" class="secondary-btn compact-btn pm-review-btn" data-review-merge="${escapeHtml(ent.session)}" title="Review diff & merge">Review</button>
      </div>
    `;
  };

  const renderedSwarms = new Set();
  const blocks = [];
  for (const ent of entries) {
    const swId = ent.swarm?.id || "";
    if (!swId) {
      blocks.push(renderRow(ent));
      continue;
    }
    if (renderedSwarms.has(swId)) continue;
    renderedSwarms.add(swId);
    const group = entries
      .filter((x) => x.swarm?.id === swId)
      .sort((a, b) => {
        const ah = Array.isArray(a.workspace_status?.holds) ? a.workspace_status.holds.length : 0;
        const bh = Array.isArray(b.workspace_status?.holds) ? b.workspace_status.holds.length : 0;
        if (bh !== ah) return bh - ah;
        return 0;
      });
    const threadNum = Number(ent.swarm?.thread || 0);
    blocks.push(`
      <div class="pm-swarm-group" data-swarm-id="${escapeHtml(swId)}">
        ${
          threadNum
            ? `<div class="pm-swarm-head"><a href="#/board/${threadNum}" class="pm-swarm-link">Swarm #${threadNum} ↗</a><span>${group.length} pending</span></div>`
            : ""
        }
        ${group.map(renderRow).join("")}
      </div>
    `);
  }
  const rowsHtml = blocks.join("");

  return `
    <section class="pending-merges-card" id="pending-merges-section" aria-label="Pending Merges">
      <div class="pm-head">
        <span class="pm-title">Pending Merges <span class="chip warn">${entries.length}</span></span>
        <button type="button" class="ghost-btn compact-btn pm-refresh-btn" id="btn-refresh-pending-merges" title="Recompute pending sandbox merges" aria-label="Refresh pending merges">↻</button>
      </div>
      <div class="pm-list">${rowsHtml}</div>
    </section>
  `;
}

export function renderSessionRowBadgesHtml(s) {
  const badges = [];
  if (s.state === "awaiting_approval") {
    badges.push(`<span class="chip warn">awaiting approval</span>`);
  } else if (s.state === "running") {
    badges.push(`<span class="session-quiet-meta is-running"><span class="session-live-dot" aria-hidden="true"></span>running</span>`);
  }
  const runningJobs = getRunningJobs(s).length;
  if (runningJobs > 0) {
    badges.push(
      `<span class="session-quiet-meta" title="Running background shell jobs">⚙ ${runningJobs} job${runningJobs > 1 ? "s" : ""}</span>`
    );
  }
  if (s.workspace_status?.state === "discarded") {
    badges.push(`<span class="session-quiet-meta">discarded</span>`);
  }
  return badges.join("");
}

function renderSidebarSessionRowHtml(s, active, isHuman, { archivedRow = false, sesById = null } = {}) {
  const isAct = active && s.id === active.id;
  const coordId = sessionPeerCoordinatorId(s);
  const isPeer = Boolean(coordId);
  const coord = coordId && sesById instanceof Map ? sesById.get(coordId) : null;
  const peerName = isPeer && typeof s.crew?.name === "string" ? s.crew.name.trim() : "";
  const isVm = isVmSession(s);
  const placeTag =
    s.placement?.kind === "tin"
      ? "on tin"
      : isVm
      ? isPeer
        ? "VM peer"
        : s.placement?.server_type
        ? `VM · ${s.placement.server_type}`
        : "VM"
      : s.placement?.workspace || "sandbox";
  const badgesHtml = renderSessionRowBadgesHtml(s);
  const isArch = archivedRow || Boolean(s.archived);
  const archiveBtnHtml = isHuman
    ? isArch
      ? `<button type="button" class="session-archive-btn is-unarchive" data-toggle-archive="${escapeHtml(s.id)}" data-archived="1" title="Unarchive session" aria-label="Unarchive session">Unarchive</button>`
      : `<button type="button" class="session-archive-btn" data-toggle-archive="${escapeHtml(s.id)}" data-archived="0" title="Archive session" aria-label="Archive session"><svg width="13" height="13" viewBox="0 0 16 16" fill="none" aria-hidden="true"><rect x="1.5" y="2.5" width="13" height="3" rx="0.8" stroke="currentColor" stroke-width="1.4"/><path d="M3 5.5v7a1 1 0 0 0 1 1h8a1 1 0 0 0 1-1v-7" stroke="currentColor" stroke-width="1.4"/><path d="M6.2 8.8h3.6" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg></button>`
    : "";
  const displayHandle = peerName || s.handle || "";
  const handleTitle = peerName
    ? `Peer '${peerName}'${coord?.handle ? ` of ${coord.handle}` : ""}${s.handle && s.handle !== peerName ? ` (${s.handle})` : ""}`
    : "";
  const nameInnerHtml = isPeer
    ? `<span class="session-item-name-row"><span class="session-peer-glyph" aria-hidden="true">↳</span><span class="session-item-name">${escapeHtml(
        s.title || s.id
      )}</span></span>`
    : `<span class="session-item-name">${escapeHtml(s.title || s.id)}</span>`;
  return `
    <div class="session-item-wrap ${isAct ? "active" : ""}${isArch ? " is-archived" : ""}${isPeer && !archivedRow ? " is-peer" : ""}" data-session-row="${escapeHtml(s.id)}"${coordId ? ` data-peer-of="${escapeHtml(coordId)}"` : ""}>
      <button type="button" class="session-item ${isAct ? "active" : ""}" data-select-session="${escapeHtml(s.id)}">
        <div class="session-item-title">
          ${nameInnerHtml}
          <span class="session-item-badge">${badgesHtml}</span>
        </div>
        <div class="session-item-meta">
          ${displayHandle ? `<code class="session-item-handle"${handleTitle ? ` title="${escapeHtml(handleTitle)}"` : ""}>${escapeHtml(displayHandle)}</code><span>·</span>` : ""}
          ${s.swarm?.thread ? `<span class="session-item-swarm">swarm #${Number(s.swarm.thread)}</span><span>·</span>` : ""}
          <span>${escapeHtml(placeTag)}</span>
          <span>·</span>
          <span class="session-item-model">${escapeHtml(s.model || "")}</span>
        </div>
      </button>
      ${archiveBtnHtml}
    </div>
  `;
}

export function renderSidebarGroupsHtml(state, active) {
  const isHuman = state?.me?.kind === "human";
  const sesById = new Map((state?.sessions || []).filter(Boolean).map((s) => [s.id, s]));
  const projectGroups = buildProjectGroups(state);
  const groupsHtml = projectGroups
    .map((proj) => {
      const collapsed = state.collapsedProjects?.has(proj.path);
      const chevron = collapsed ? "▸" : "▾";
      const countBadge = collapsed && proj.sessions.length ? `<span class="project-count">${proj.sessions.length}</span>` : "";
      const sesHtml = !collapsed
        ? proj.sessions.map((s) => renderSidebarSessionRowHtml(s, active, isHuman, { sesById })).join("")
        : "";
      const newBtnHtml =
        proj.is_local !== false
          ? `<button type="button" class="project-new-btn" data-new-in-project="${escapeHtml(proj.path)}" title="New session in ${escapeHtml(proj.name)} (${areSandboxesEnabled(state) && state?.preferSandbox ? "isolated copy" : "direct in folder"})" aria-label="New session in ${escapeHtml(proj.name)}">+</button>`
          : `<span class="project-vm-tag" title="Remote Hetzner VM checkout (${escapeHtml(proj.path)})">VM</span>`;

      return `
        <div class="project-group" data-project-path="${escapeHtml(proj.path)}">
          <div class="project-header">
            <button type="button" class="project-toggle" data-toggle-project="${escapeHtml(proj.path)}" title="${escapeHtml(proj.path)}">
              <span class="project-chevron" aria-hidden="true">${chevron}</span>
              <span class="project-name">${escapeHtml(proj.name)}</span>
              ${countBadge}
            </button>
            ${newBtnHtml}
          </div>
          ${sesHtml ? `<div class="project-sessions">${sesHtml}</div>` : ""}
        </div>
      `;
    })
    .join("");

  const archivedSessions = (state.sessions || [])
    .filter((s) => Boolean(s?.archived))
    .slice()
    .sort((a, b) =>
      String(b.updated || b.archived?.at || "").localeCompare(String(a.updated || a.archived?.at || ""))
    );

  if (!archivedSessions.length) return groupsHtml;

  const isExpanded = Boolean(state.archivedExpanded) || Boolean(active?.archived);
  const archivedRowsHtml = isExpanded
    ? archivedSessions
        .map((s) => renderSidebarSessionRowHtml(s, active, isHuman, { archivedRow: true, sesById }))
        .join("")
    : "";

  const archivedHtml = `
    <div class="sidebar-archived-section" id="sidebar-archived-section">
      <button type="button" class="archived-section-toggle" id="btn-toggle-archived" data-toggle-archived="1" aria-expanded="${isExpanded ? "true" : "false"}">
        <span class="project-chevron" aria-hidden="true">${isExpanded ? "▾" : "▸"}</span>
        <span class="archived-section-label">Archived (${archivedSessions.length})</span>
      </button>
      ${isExpanded ? `<div class="archived-sessions-list">${archivedRowsHtml}</div>` : ""}
    </div>
  `;

  return `${groupsHtml}${archivedHtml}`;
}

const CHEVRON_DOWN_SVG = `<svg class="disclosure-chevron" width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4.5 6.25L8 9.75L11.5 6.25"/></svg>`;

function tokenizeSafeShell(raw) {
  if (typeof raw !== "string") return null;
  if (/[\r\n\0]/.test(raw)) return null;
  const s = raw.trim();
  if (!s || s.length > 600) return null;

  const tokens = [];
  let cur = "";
  let inToken = false;
  let startsUnquotedGlob = false;

  const flush = () => {
    if (inToken) {
      tokens.push({ word: cur, startsUnquotedGlob });
      cur = "";
      inToken = false;
      startsUnquotedGlob = false;
    }
  };

  for (let i = 0; i < s.length; i++) {
    const ch = s[i];
    if (ch === " " || ch === "\t") {
      flush();
      continue;
    }
    if (ch === "'") {
      inToken = true;
      i++;
      while (i < s.length && s[i] !== "'") {
        cur += s[i++];
      }
      if (i >= s.length) return null; // unclosed single quote
      continue;
    }
    if (ch === '"') {
      inToken = true;
      i++;
      while (i < s.length && s[i] !== '"') {
        const c = s[i];
        if (c === "$" || c === "`") return null; // no expansion/subshell inside double quotes
        if (c === "\\") {
          if (i + 1 >= s.length) return null;
          const nxt = s[++i];
          if (nxt === "$" || nxt === "`" || nxt === "\n") return null;
          cur += nxt === '"' || nxt === "\\" ? nxt : `\\${nxt}`;
        } else {
          cur += c;
        }
        i++;
      }
      if (i >= s.length) return null; // unclosed double quote
      continue;
    }
    if (ch === ";" || ch === ">" || ch === "<" || ch === "$" || ch === "`" || ch === "(" || ch === ")" || ch === "{" || ch === "}") {
      return null;
    }
    if (ch === "#" && !inToken) {
      return null; // trailing shell comment — keep raw
    }
    if (ch === "&") {
      if (s[i + 1] === "&" && s[i + 2] !== "&") {
        flush();
        tokens.push({ op: "&&" });
        i++;
        continue;
      }
      return null; // background `&` or `&&&`
    }
    if (ch === "|") {
      if (s[i + 1] === "|" || s[i + 1] === "&") return null; // `||` or `|&`
      flush();
      tokens.push({ op: "|" });
      continue;
    }
    if (ch === "\\") {
      if (i + 1 >= s.length) return null;
      inToken = true;
      cur += s[++i];
      continue;
    }
    if (!inToken && (ch === "*" || ch === "?" || ch === "[")) {
      startsUnquotedGlob = true;
    }
    inToken = true;
    cur += ch;
  }
  flush();
  if (tokens.some((t) => t.startsUnquotedGlob)) return null; // unquoted `*`/`?`/`[` at word start can expand to `--pre=...`
  return tokens.length ? tokens : null;
}

function parseSliceStage(words) {
  if (!words.length) return null;
  const cmd = words[0];
  if (cmd === "head" || cmd === "tail") {
    let count = "10";
    let fromLine = null;
    let idx = 1;
    while (idx < words.length) {
      const w = words[idx];
      if (w === "-n" && idx + 1 < words.length && /^\+?\d+$/.test(words[idx + 1])) {
        const v = words[++idx];
        if (cmd === "tail" && v.startsWith("+")) fromLine = v.slice(1);
        else count = v.replace(/^\+/, "");
      } else if (/^-n\+?\d+$/.test(w)) {
        const v = w.slice(2);
        if (cmd === "tail" && v.startsWith("+")) fromLine = v.slice(1);
        else count = v.replace(/^\+/, "");
      } else if (/^-\d+$/.test(w)) {
        count = w.slice(1);
      } else {
        return null; // reject -f, -F, files in pipe slice, unknown flags
      }
      idx++;
    }
    if (fromLine) return `from line ${fromLine}`;
    return cmd === "head" ? `first ${count} lines` : `last ${count} lines`;
  }
  if (cmd === "sed" && words.length === 3 && words[1] === "-n") {
    const m = words[2].match(/^(\d+)(?:,(\d+|\$))?p$/);
    if (!m) return null;
    return m[2] ? `lines ${m[1]}–${m[2] === "$" ? "end" : m[2]}` : `line ${m[1]}`;
  }
  return null;
}

const RG_BOOL_SHORT = new Set(["n", "i", "w", "F", "l", "c", "H", "h", "v", "S", "u"]);
const RG_BOOL_LONG = new Set([
  "--line-number",
  "--ignore-case",
  "--smart-case",
  "--word-regexp",
  "--fixed-strings",
  "--files-with-matches",
  "--count",
  "--hidden",
  "--no-heading",
  "--no-ignore",
  "--vimgrep",
]);
const GREP_BOOL_SHORT = new Set(["n", "r", "R", "i", "w", "F", "E", "l", "c", "H", "h", "v", "I"]);
const GREP_BOOL_LONG = new Set([
  "--line-number",
  "--recursive",
  "--ignore-case",
  "--word-regexp",
  "--fixed-strings",
  "--extended-regexp",
  "--files-with-matches",
  "--count",
]);
const SEARCH_VAL_FLAGS = new Set([
  "-C",
  "-A",
  "-B",
  "-m",
  "-g",
  "--glob",
  "-t",
  "--type",
  "-T",
  "--type-not",
  "--max-count",
  "--max-depth",
  "--color",
  "--include",
  "--exclude",
  "--exclude-dir",
]);
const SEARCH_EQ_PREFIXES = [
  "--glob=",
  "--type=",
  "--type-not=",
  "--max-count=",
  "--max-depth=",
  "--color=",
  "--include=",
  "--exclude=",
  "--exclude-dir=",
];

/**
 * Strictly parse a read-only `bash` command into a calm human header `{ kind, verb, detail }`.
 * Returns `null` for anything with redirects, extra chaining, subshells, `$` expansion, env assignments,
 * unknown flags (`rg --pre`, `sed -i`, `find -exec/-delete/-fprint`), or unknown pipe stages.
 */
export function parseSafeReadOnlyBashCommand(rawCommand) {
  const tokens = tokenizeSafeShell(rawCommand);
  if (!tokens) return null;

  const andClauses = [[]];
  for (const t of tokens) {
    if (t.op === "&&") {
      andClauses.push([]);
      if (andClauses.length > 2) return null;
    } else {
      andClauses[andClauses.length - 1].push(t);
    }
  }
  if (andClauses.some((c) => c.length === 0)) return null;

  let cwdPrefix = "";
  let mainTokens = andClauses[0];
  if (andClauses.length === 2) {
    const cdClause = andClauses[0];
    if (cdClause.some((t) => t.op)) return null;
    const cdWords = cdClause.map((t) => t.word);
    if (cdWords[0] !== "cd") return null;
    if (cdWords.length === 2 && cdWords[1] && !cdWords[1].startsWith("-")) {
      cwdPrefix = cdWords[1];
    } else if (cdWords.length === 3 && (cdWords[1] === "-P" || cdWords[1] === "-L") && cdWords[2] && !cdWords[2].startsWith("-")) {
      cwdPrefix = cdWords[2];
    } else {
      return null;
    }
    mainTokens = andClauses[1];
  }

  const pipeStages = [[]];
  for (const t of mainTokens) {
    if (t.op === "|") {
      pipeStages.push([]);
      if (pipeStages.length > 2) return null;
    } else if (t.op) {
      return null;
    } else {
      pipeStages[pipeStages.length - 1].push(t.word);
    }
  }
  if (pipeStages.some((st) => st.length === 0)) return null;

  let sliceDesc = "";
  if (pipeStages.length === 2) {
    const parsedSlice = parseSliceStage(pipeStages[1]);
    if (!parsedSlice) return null;
    sliceDesc = parsedSlice;
  }

  const words = pipeStages[0];
  const cmd = words[0];
  if (!cmd || cmd.includes("=") || cmd.includes("/")) return null;

  const cwdNote = cwdPrefix ? ` (in ${cwdPrefix})` : "";
  const sliceNote = sliceDesc ? ` · ${sliceDesc}` : "";

  if (cmd === "sed") {
    if (words.length !== 4 || words[1] !== "-n") return null;
    const m = words[2].match(/^(\d+)(?:,(\d+|\$))?p$/);
    const file = words[3];
    if (!m || !file || file === "-" || file.startsWith("-")) return null;
    const rangeLabel = m[2] ? `lines ${m[1]}–${m[2] === "$" ? "end" : m[2]}` : `line ${m[1]}`;
    return { kind: "read", verb: "Read", detail: `${file} · ${rangeLabel}${sliceNote}${cwdNote}` };
  }

  if (cmd === "head" || cmd === "tail") {
    let count = "10";
    let fromLine = null;
    const files = [];
    for (let i = 1; i < words.length; i++) {
      const w = words[i];
      if (w === "-n" && i + 1 < words.length && /^\+?\d+$/.test(words[i + 1])) {
        const v = words[++i];
        if (cmd === "tail" && v.startsWith("+")) fromLine = v.slice(1);
        else count = v.replace(/^\+/, "");
      } else if (/^-n\+?\d+$/.test(w)) {
        const v = w.slice(2);
        if (cmd === "tail" && v.startsWith("+")) fromLine = v.slice(1);
        else count = v.replace(/^\+/, "");
      } else if (/^-\d+$/.test(w)) {
        count = w.slice(1);
      } else if (w.startsWith("-")) {
        return null;
      } else {
        files.push(w);
      }
    }
    if (files.length !== 1 || files[0] === "-") return null;
    const rangeLabel = fromLine ? `from line ${fromLine}` : cmd === "head" ? `first ${count} lines` : `last ${count} lines`;
    return { kind: "read", verb: "Read", detail: `${files[0]} · ${rangeLabel}${sliceNote}${cwdNote}` };
  }

  if (cmd === "cat" || cmd === "nl") {
    const files = [];
    for (let i = 1; i < words.length; i++) {
      const w = words[i];
      if (cmd === "cat" && (w === "-n" || w === "-b")) continue;
      if (cmd === "nl" && (w === "-ba" || w === "-bt" || (w === "-b" && words[i + 1] === "a" && ++i))) continue;
      if (cmd === "nl" && w === "-n" && /^(?:ln|rn|rz)$/.test(words[i + 1] || "") && ++i) continue;
      if (w.startsWith("-")) return null;
      files.push(w);
    }
    if (files.length !== 1 || files[0] === "-") return null;
    return { kind: "read", verb: "Read", detail: `${files[0]}${sliceNote}${cwdNote}` };
  }

  if (cmd === "rg" || cmd === "grep") {
    const boolShort = cmd === "rg" ? RG_BOOL_SHORT : GREP_BOOL_SHORT;
    const boolLong = cmd === "rg" ? RG_BOOL_LONG : GREP_BOOL_LONG;
    let filesMode = false;
    let isRecursive = cmd === "rg";
    let endOfFlags = false;
    const patterns = [];
    const positionals = [];
    const globs = [];

    for (let i = 1; i < words.length; i++) {
      const w = words[i];
      if (!endOfFlags && w === "--") {
        endOfFlags = true;
        continue;
      }
      if (!endOfFlags && cmd === "rg" && w === "--files") {
        filesMode = true;
        continue;
      }
      if (!endOfFlags && w === "-e") {
        if (i + 1 >= words.length) return null;
        patterns.push(words[++i]);
        continue;
      }
      if (!endOfFlags && SEARCH_VAL_FLAGS.has(w)) {
        if (i + 1 >= words.length) return null;
        const val = words[++i];
        if (w === "-g" || w === "--glob") globs.push(val);
        continue;
      }
      if (!endOfFlags && SEARCH_EQ_PREFIXES.some((p) => w.startsWith(p))) {
        if (w.startsWith("--glob=")) globs.push(w.slice("--glob=".length));
        continue;
      }
      if (!endOfFlags && boolLong.has(w)) {
        if (w === "--recursive") isRecursive = true;
        continue;
      }
      if (!endOfFlags && /^-[A-Za-z0-9]+$/.test(w)) {
        const chars = w.slice(1).split("");
        if (!chars.every((c) => boolShort.has(c))) return null;
        if (chars.includes("r") || chars.includes("R")) isRecursive = true;
        continue;
      }
      if (!endOfFlags && w.startsWith("-")) {
        return null;
      }
      positionals.push(w);
    }

    if (filesMode) {
      if (patterns.length > 0) return null;
      const where = positionals.length ? positionals.join(", ") : ".";
      const globSuffix = globs.length ? ` (${globs.join(", ")})` : "";
      return { kind: "list", verb: "List files", detail: `${where}${globSuffix}${sliceNote}${cwdNote}` };
    }

    if (!patterns.length) {
      if (!positionals.length) return null;
      patterns.push(positionals.shift());
    }
    if (cmd === "grep" && !isRecursive && positionals.length === 0) {
      return null;
    }
    const rawPat = patterns.join(" | ");
    const shortPat = rawPat.length > 44 ? `${rawPat.slice(0, 41)}…` : rawPat;
    const where = positionals.length ? ` in ${positionals.slice(0, 3).join(", ")}${positionals.length > 3 ? "…" : ""}` : "";
    return { kind: "search", verb: "Search", detail: `‘${shortPat}’${where}${sliceNote}${cwdNote}` };
  }

  if (cmd === "ls") {
    const paths = [];
    let endOfFlags = false;
    for (let i = 1; i < words.length; i++) {
      const w = words[i];
      if (!endOfFlags && w === "--") {
        endOfFlags = true;
        continue;
      }
      if (!endOfFlags && /^-[lahtr1FSdG]+$/.test(w)) continue;
      if (!endOfFlags && w.startsWith("-")) return null;
      paths.push(w);
    }
    if (paths.length > 4) return null;
    return { kind: "list", verb: "List", detail: `${paths.length ? paths.join(", ") : "."}${sliceNote}${cwdNote}` };
  }

  if (cmd === "find") {
    const paths = [];
    let i = 1;
    while (i < words.length && !words[i].startsWith("-") && words[i] !== "!" && words[i] !== "(" && words[i] !== ")") {
      paths.push(words[i++]);
    }
    if (!paths.length || paths.length > 3) return null;
    const namePats = [];
    while (i < words.length) {
      const w = words[i];
      if ((w === "-maxdepth" || w === "-mindepth") && /^\d+$/.test(words[i + 1] || "")) {
        i += 2;
      } else if ((w === "-name" || w === "-iname" || w === "-path" || w === "-ipath") && i + 1 < words.length) {
        namePats.push(words[i + 1]);
        i += 2;
      } else if (w === "-type" && /^[fdl]$/.test(words[i + 1] || "")) {
        i += 2;
      } else if (w === "-not" || w === "!" || w === "-a" || w === "-and" || w === "-o" || w === "-or" || w === "-print") {
        i += 1;
      } else {
        return null;
      }
    }
    const what = namePats.length ? `${namePats.join(" | ")} in ` : "";
    return { kind: "list", verb: "Find", detail: `${what}${paths.join(", ")}${sliceNote}${cwdNote}` };
  }

  return null;
}

export function formatRelativeSessionFolder(targetCwd, activeSession) {
  if (!targetCwd || typeof targetCwd !== "string") return "";
  const normTarget = targetCwd.replace(/\/+$/, "") || "/";
  const base = String(activeSession?.placement?.path || "").replace(/\/+$/, "");
  if (!base || normTarget === base) return "";
  if (normTarget.startsWith(base + "/")) {
    return normTarget.slice(base.length);
  }
  const srcBase = String(activeSession?.placement?.source || "").replace(/\/+$/, "");
  if (srcBase && normTarget === srcBase) return "";
  if (srcBase && normTarget.startsWith(srcBase + "/")) {
    return normTarget.slice(srcBase.length);
  }
  return tildePath(normTarget);
}

export function formatSessionSubfolder(activeSession) {
  return formatRelativeSessionFolder(activeSession?.cwd, activeSession);
}

export function isBareHomeFolder(rawPath) {
  const norm = String(rawPath || "").trim().replace(/\/+$/, "");
  if (!norm || norm === "~" || norm === "/home/iodide") return true;
  return /^\/(?:home|Users)\/[^/]+$/.test(norm);
}

export function saveLastProjectPath(rawPath) {
  const norm = String(rawPath || "").trim().replace(/\/+$/, "");
  if (!norm || isBareHomeFolder(norm)) return;
  try {
    if (typeof localStorage !== "undefined") {
      localStorage.setItem("ligand_last_project_path", norm);
    }
  } catch (_) {
    // ignore
  }
}

export function pickDefaultProjectPath(state, active, draftPath = "") {
  if (draftPath && String(draftPath).trim()) return String(draftPath).trim();
  const activeFolder = active?.placement?.source || active?.placement?.path || "";
  if (activeFolder && !isBareHomeFolder(activeFolder)) return activeFolder;

  const recentSessions = [...(state?.sessions || [])].sort((a, b) =>
    String(b?.updated || b?.created || "").localeCompare(String(a?.updated || a?.created || ""))
  );
  for (const s of recentSessions) {
    const candidate = s?.placement?.source || s?.placement?.path || "";
    if (candidate && !isBareHomeFolder(candidate)) return candidate;
  }

  try {
    const saved = typeof localStorage !== "undefined" ? localStorage.getItem("ligand_last_project_path") : "";
    if (saved && !isBareHomeFolder(saved)) return saved;
  } catch (_) {
    // ignore
  }

  for (const p of [...(state?.projects || []), ...(state?.pinnedProjects || [])]) {
    const candidate = typeof p === "string" ? p : p?.path || "";
    if (candidate && !isBareHomeFolder(candidate)) return candidate;
  }

  return activeFolder || "/home/iodide/ligand";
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

export function getBackendsList(state) {
  if (Array.isArray(state?.backends) && state.backends.length) {
    return state.backends;
  }
  return buildDefaultBackends(state?.models || []);
}

export function getModelsForBackend(state, backendId = "native") {
  const bid = backendId || "native";
  const backends = getBackendsList(state);
  const found = backends.find((b) => b.id === bid);
  if (found && Array.isArray(found.models) && found.models.length) {
    return [...found.models];
  }
  return bid === "native" && Array.isArray(state?.models) ? [...state.models] : [];
}

export function formatBackendLabel(backendId = "native", state = null) {
  const bid = backendId || "native";
  const found = getBackendsList(state).find((b) => b.id === bid);
  if (found?.label) return found.label;
  if (bid === "claude-code") return "Claude Code";
  if (bid === "agy") return "Antigravity";
  return "Native";
}

export function renderBackendOptionsHtml(state, selectedBackend = "native", { sandboxed = false } = {}) {
  const cur = selectedBackend || "native";
  return getBackendsList(state)
    .map((b) => {
      const blocked = Boolean(sandboxed && b.sandboxes === false && b.id !== cur);
      const suffix = blocked ? " (direct folder only)" : "";
      return `<option value="${escapeHtml(b.id)}" ${b.id === cur ? "selected" : ""} ${blocked ? "disabled" : ""}>${escapeHtml(
        `${b.label || b.id}${suffix}`
      )}</option>`;
    })
    .join("");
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

export function renderSingleItemHtml(
  it,
  {
    participantById,
    knownSlugs,
    toolResultsByCallId,
    openDetails,
    activeSession = null,
    contextData = null,
    state = null,
    items = null,
    activeTurnId = null,
  }
) {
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
  const isVerifiedOwner = Boolean(
    actor &&
      actor.kind === "human" &&
      ((state?.me?.kind === "human" && state.me.id === actor.id) ||
        (activeSession?.owner && activeSession.owner === actor.id))
  );
  const replyModel = it.model || activeSession?.model || "";
  const isDefaultSessionModel = !actor && Boolean(replyModel && activeSession?.model && replyModel === activeSession.model);
  const actorKind = actor
    ? isVerifiedOwner
      ? ""
      : actor.kind === "agent"
      ? it.model || actor.model || "agent"
      : "human"
    : isDefaultSessionModel
    ? ""
    : replyModel;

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
    const isLiveMsg = isPinnableMessage(it);
    const covRecall = isLiveMsg ? findCoveringRecall(it, contextData, items) : null;
    const isPinned = isLiveMsg ? isItemPinned(it, contextData) : false;
    const writable = canWriteSessionContext(activeSession, state);
    const foldedChipHtml = covRecall
      ? `<button type="button" class="chip subtle-chip msg-folded-chip" data-open-recall="${escapeHtml(covRecall.id)}" title="Covered by memory L${Number(covRecall.level || 1)} — click to compare side-by-side">Folded → L${Number(covRecall.level || 1)}</button>`
      : "";
    const statusChips = [
      isQueued ? `<span class="chip accent queued-pill">queued</span>` : "",
      isCancelled
        ? it.moved_to
          ? `<span class="chip muted-chip" title="Moved to the end of the conversation after server restart">moved after restart</span>`
          : `<span class="chip muted-chip">cancelled</span>`
        : "",
      it.recovered && !isCancelled
        ? `<span class="chip subtle-chip" title="Queued before server restart; included on the next turn">recovered</span>`
        : "",
      isHookBlocked ? `<span class="chip bad">blocked by hook</span>` : "",
      isSteer ? `<span class="chip warn">steer</span>` : "",
      foldedChipHtml,
    ]
      .filter(Boolean)
      .join("");
    const unpinTitle = covRecall
      ? "Pinned verbatim — unpinning a folded message may leave a gap in the summary (re-pin to restore)"
      : "Pinned verbatim in model context — click to unpin";
    const pinControlHtml = isLiveMsg
      ? writable && !isGrowingReply(it, activeTurnId)
        ? `<button type="button" class="ghost-btn compact-btn msg-pin-btn ${isPinned ? "is-pinned" : ""}" data-toggle-pin="${escapeHtml(it.id)}" data-pinned="${isPinned ? "1" : "0"}" title="${isPinned ? unpinTitle : "Pin message verbatim in model context"}">${isPinned ? "Pinned" : "Pin"}</button>`
        : isPinned
        ? `<span class="chip accent msg-pinned-chip" title="Pinned verbatim in model context">Pinned</span>`
        : ""
      : "";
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
            ${pinControlHtml}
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
    const {
      tool,
      args: effectiveArgs,
      origTool,
      origArgs,
      pack,
      viaPack,
      origViaPack,
      hasHookArgs,
    } = unwrapToolCall(it);
    const cmdText = String(effectiveArgs.command || effectiveArgs.cmd || "").replace(/\s+/g, " ").trim();
    const isBgBash = tool === "bash" && Boolean(effectiveArgs.background || effectiveArgs.run_in_background);
    const safeBash =
      tool === "bash" && !isBgBash && !(it.risk && it.risk.length) && !hasHookArgs && typeof (effectiveArgs.command ?? effectiveArgs.cmd) === "string"
        ? parseSafeReadOnlyBashCommand(String(effectiveArgs.command ?? effectiveArgs.cmd))
        : null;
    const recallQuery = typeof effectiveArgs.query === "string" ? effectiveArgs.query.trim() : "";
    const wikiQuery = typeof effectiveArgs.q === "string" ? effectiveArgs.q.trim() : "";
    const targetHint = safeBash
      ? safeBash.detail
      : cmdText
      ? `${isBgBash ? "[bg] " : ""}$ ${cmdText.length > 78 ? cmdText.slice(0, 75) + "…" : cmdText}`
      : tool === "job_status" || tool === "job_kill"
      ? effectiveArgs.job || origArgs.job || ""
      : tool === "job_list"
      ? ""
      : tool === "open_pack"
      ? String(effectiveArgs.pack || origArgs.pack || "")
      : tool === "notes_update" && typeof effectiveArgs.notes === "string"
      ? `${effectiveArgs.notes.length} chars`
      : tool === "session_recall"
      ? recallQuery
        ? `"${recallQuery.length > 48 ? recallQuery.slice(0, 45) + "…" : recallQuery}"`
        : effectiveArgs.call_id || ""
      : tool === "wiki_search" || tool === "board_search"
      ? wikiQuery
        ? `"${wikiQuery.length > 48 ? wikiQuery.slice(0, 45) + "…" : wikiQuery}"`
        : ""
      : (tool === "board_show" || tool === "board_reply") && (effectiveArgs.post !== undefined || origArgs.post !== undefined)
      ? `#${effectiveArgs.post ?? origArgs.post}`
      : tool === "board_post" && typeof effectiveArgs.subject === "string" && effectiveArgs.subject.trim()
      ? `"${effectiveArgs.subject.trim().length > 48 ? effectiveArgs.subject.trim().slice(0, 45) + "…" : effectiveArgs.subject.trim()}"`
      : tool === "view_image"
      ? effectiveArgs.path || origArgs.path || ""
      : effectiveArgs.slug && effectiveArgs.new_slug
      ? `[[${effectiveArgs.slug}]] → [[${effectiveArgs.new_slug}]]`
      : effectiveArgs.slug
      ? `[[${effectiveArgs.slug}]]`
      : effectiveArgs.path || effectiveArgs.file || "";
    const hookRewrittenChipHtml = hasHookArgs
      ? `<span class="chip warn" title="PreToolUse hook modified tool arguments">hook-rewritten</span>`
      : "";
    const relToolCwd = typeof it.cwd === "string" ? formatRelativeSessionFolder(it.cwd, activeSession) : "";
    const toolCwdTipBase = tildePath(activeSession?.placement?.source || activeSession?.placement?.path || "");
    const toolCwdTip = relToolCwd.startsWith("/") ? `${toolCwdTipBase}${relToolCwd}` : relToolCwd;
    const toolCwdHtml = relToolCwd
      ? `<span class="tool-quiet-meta" title="Ran in ${escapeHtml(toolCwdTip)}">in ${escapeHtml(relToolCwd.startsWith("/") ? `.${relToolCwd}` : relToolCwd)}</span>`
      : "";
    const toolAtts = Array.isArray(res?.attachments) ? res.attachments : [];
    const imgCountChipHtml = toolAtts.length
      ? `<span class="tool-quiet-meta" title="Attached image${toolAtts.length > 1 ? "s" : ""}">${toolAtts.length} img</span>`
      : "";
    const bytesChipHtml =
      typeof res?.bytes === "number" && res.bytes >= 2048
        ? `<span class="tool-quiet-meta" title="${res.bytes} bytes">${escapeHtml(formatBytes(res.bytes))}</span>`
        : "";
    const statusChipHtml =
      status === "done"
        ? ""
        : `<span class="chip ${statusCls}">${escapeHtml(statusLabel)}</span>`;
    const shapeText = typeof res?.shape === "string" ? res.shape.trim() : "";
    const shapeHtml = shapeText
      ? `<span class="tool-shape" title="${escapeHtml(shapeText)}"><span class="tool-shape-text">${escapeHtml(shapeText)}</span></span>`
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
      ? `--- effective args (hook-rewritten) ---\n${formatToolArgsText(tool, effectiveArgs, "")}\n\n--- original args ---\n${formatToolArgsText(origTool, origArgs, origViaPack ? "" : it.args_canonical)}`
      : formatToolArgsText(origTool, origArgs, origViaPack ? "" : it.args_canonical);
    const summaryNote = denyReason
      ? ` — ${escapeHtml(denyReason.length > 120 ? denyReason.slice(0, 117) + "…" : denyReason)}`
      : res?.summary && !cmdText
      ? ` — ${escapeHtml(res.summary)}`
      : "";
    const detailKey = `tool:${it.id}`;
    const isOpen = openDetails?.has(detailKey);
    const toolTitleAttr = safeBash
      ? ` title="${escapeHtml(`bash $ ${cmdText}`)}"`
      : viaPack && pack
      ? ` title="via pack_call (${escapeHtml(pack)})"`
      : "";
    const displayVerb = safeBash ? safeBash.verb : tool || "tool";
    const verbTag = safeBash ? `<span class="tool-calm-verb"${toolTitleAttr}>${escapeHtml(displayVerb)}</span>` : `<code${toolTitleAttr}>${escapeHtml(displayVerb)}</code>`;
    const callPreviewsHtml = renderInlinePreviewButtonsHtml(getPreviewsForCallId(activeSession, it.call_id));
    const callPreviewsSlotHtml = it.call_id
      ? `<span class="tool-job-previews-slot" data-call-previews-slot="${escapeHtml(it.call_id)}">${callPreviewsHtml}</span>`
      : "";
    return `
      <details class="tool-box${isDenied ? " tool-denied" : ""}" data-item-id="${escapeHtml(it.id)}"${seqAttr} data-call-id="${escapeHtml(it.call_id || "")}" data-detail-key="${escapeHtml(detailKey)}" ${isOpen ? "open" : ""}>
        <summary>
          <span class="tool-summary-head">
            <span class="tool-summary-title">${verbTag}${targetHint ? ` <code class="tool-target-code">${escapeHtml(targetHint)}</code>` : ""}${summaryNote}</span>
            <span class="tool-summary-chips">${callPreviewsSlotHtml}${toolCwdHtml}${riskHtml}${hookRewrittenChipHtml}${imgCountChipHtml}${bytesChipHtml}${statusChipHtml}</span>
          </span>
          ${shapeHtml}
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
    const isEdited = Boolean(it.edited || (Array.isArray(it.edits) && it.edits.length > 0));
    const ctxRecall = Array.isArray(contextData?.recalls)
      ? contextData.recalls.find((r) => r && r.id === it.id)
      : null;
    const isPendingPass = Boolean(ctxRecall?.pending || it.pending);
    const turnSpan =
      it.from_turn != null && it.to_turn != null
        ? it.from_turn === it.to_turn
          ? `turn ${it.from_turn}`
          : `turns ${it.from_turn}–${it.to_turn}`
        : `seq ${it.from_seq ?? "?"}–${it.to_seq ?? "?"}`;
    return `
      <details class="recall-box" data-item-id="${escapeHtml(it.id)}"${seqAttr} data-detail-key="${escapeHtml(detailKey)}" ${isOpen ? "open" : ""}>
        <summary>
          <span class="recall-summary-title">Memory updated <span class="recall-quiet-meta">· ${escapeHtml(turnSpan)} · L${lvl}</span>${isEdited ? ` <span class="recall-quiet-meta">·</span> <span class="recall-edited-tag">edited</span>` : ""}${isPendingPass ? ` <span class="chip accent recall-pending-chip" title="Ready, takes effect when this pass finishes">ready, takes effect when this pass finishes</span>` : ""}</span>
          <span class="recall-summary-right"><button type="button" class="ghost-btn compact-btn job-mini-btn recall-sbs-btn" data-open-recall="${escapeHtml(it.id)}" title="Compare memory side-by-side with original turns">Side-by-side</button><span>${escapeHtml(formatClock(it.at))}</span>${CHEVRON_DOWN_SVG}</span>
        </summary>
        <div class="recall-content">${renderMarkdown(it.text || "", { knownSlugs })}</div>
      </details>
    `;
  }

  if (it.type === "notice") {
    if (it.kind === "sandbox") {
      return renderSandboxNoticeHtml(it, {
        openDetails,
        seqAttr,
        timeLabel: formatClock(it.at),
      });
    }
    if (it.kind === "board") {
      return renderBoardNoticeItemHtml(it, {
        seqAttr,
        timeLabel: formatClock(it.at),
        openDetails,
      });
    }
    if (it.kind === "hook") {
      const isHookWarn = /\b(error|failed|blocked|timeout|timed out|stopped|ending)\b/i.test(String(it.text || ""));
      const evLabel = it.event ? ` (${escapeHtml(it.event)})` : "";
      return `<div class="notice-row hook-notice ${isHookWarn ? "warn" : ""}" data-item-id="${escapeHtml(it.id)}"${seqAttr}><span class="hook-notice-badge">⚙ hook${evLabel}</span><span class="hook-notice-text">${escapeHtml(it.text || "")}</span></div>`;
    }
    if (it.kind === "job") {
      const job = it.job && typeof it.job === "object" ? it.job : null;
      const rawText = String(it.text || "");
      const nlIdx = rawText.indexOf("\n");
      const headline = nlIdx >= 0 ? rawText.slice(0, nlIdx).trim() : rawText.trim();
      const tailText = nlIdx >= 0 ? rawText.slice(nlIdx + 1).replace(/^\n+/, "") : "";
      let statusCls = "good";
      let statusLabel = "exited 0";
      let rowTone = "job-good";
      if (job?.state === "lost" || (!job && /\blost\b/i.test(headline))) {
        statusCls = "bad";
        statusLabel = "lost";
        rowTone = "job-bad";
      } else if (job?.state === "killed") {
        statusCls = "warn";
        statusLabel = "killed";
        rowTone = "warn";
      } else if (job?.state === "exited" && job.exit_code !== 0 && job.exit_code !== null && job.exit_code !== undefined) {
        statusCls = "bad";
        statusLabel = `exited ${job.exit_code}`;
        rowTone = "job-bad";
      } else if (job?.state === "exited" && job.exit_code === 0) {
        statusCls = "good";
        statusLabel = "exited 0";
        rowTone = "job-good";
      } else if (!job) {
        const m = headline.match(/\bexited\s+(-?\d+)/i);
        if (m) {
          const code = Number(m[1]);
          statusCls = code === 0 ? "good" : "bad";
          statusLabel = `exited ${code}`;
          rowTone = code === 0 ? "job-good" : "job-bad";
        } else {
          statusCls = "";
          statusLabel = "job";
          rowTone = "";
        }
      }
      const jobRefId = job?.id || it.job_id || "";
      const jobPreviewsSlotHtml = jobRefId
        ? `<span class="job-notice-previews-slot" data-job-previews-slot="${escapeHtml(jobRefId)}">${renderInlinePreviewButtonsHtml(getPreviewsForJobId(activeSession, jobRefId))}</span>`
        : "";
      const logBtn = job?.id
        ? `<button type="button" class="ghost-btn compact-btn" data-open-job-log="${escapeHtml(job.id)}" title="Open full job log tail">Log</button>`
        : "";
      return `
        <div class="notice-row job-notice ${rowTone}" data-item-id="${escapeHtml(it.id)}"${seqAttr}>
          <div class="job-notice-head">
            <span class="job-notice-title">
              <span class="chip ${statusCls}">${escapeHtml(statusLabel)}</span>
              <span>${escapeHtml(headline || "Background job finished")}</span>
            </span>
            <span class="job-notice-actions">
              ${jobPreviewsSlotHtml}
              ${logBtn}
              <span class="hook-feedback-time">${escapeHtml(formatClock(it.at))}</span>
            </span>
          </div>
          ${tailText ? `<pre class="job-notice-log">${escapeHtml(tailText)}</pre>` : ""}
        </div>
      `;
    }
    if (it.kind === "job_wake_paused") {
      // Background job notices stopped waking the agent (reason: "cap" | "interrupted" | "paused" | "sandboxes_disabled"); a human message or swarm resume restarts it.
      const badge =
        it.reason === "cap"
          ? "wake cap reached"
          : it.reason === "paused"
          ? "swarm paused"
          : it.reason === "interrupted"
          ? "paused after interrupt"
          : it.reason === "sandboxes_disabled"
          ? "sandboxes disabled"
          : "wake paused";
      return `<div class="notice-row warn job-wake-paused-notice" data-item-id="${escapeHtml(it.id)}"${seqAttr}><span class="chip warn">⏸ ${escapeHtml(badge)}</span><span>${escapeHtml(it.text || "Background job notices won't wake the agent until you send a message.")}</span></div>`;
    }
    if (it.paused === true) {
      return `<div class="notice-row paused-notice" data-item-id="${escapeHtml(it.id)}"${seqAttr}><span>⏸ ${escapeHtml(it.text || "paused with the swarm")}</span></div>`;
    }
    if (it.interrupted === true) {
      return `<div class="notice-row interrupted-notice" data-item-id="${escapeHtml(it.id)}"${seqAttr}><span>⏹ ${escapeHtml(it.text || "interrupted")}</span></div>`;
    }
    if (it.kind === "late") {
      return `<div class="notice-row late-notice" data-item-id="${escapeHtml(it.id)}"${seqAttr}><span>↳ ${escapeHtml(it.text || "Arrived while the previous answer was finishing.")}</span></div>`;
    }
    const isWarn = it.kind === "budget_warn" || it.kind === "rate_limit";
    return `<div class="notice-row ${it.kind === "info" ? "info-notice " : ""}${isWarn ? "warn" : ""}" data-item-id="${escapeHtml(it.id)}"${seqAttr}><span class="notice-row-text">ℹ ${escapeHtml(it.text || "")}</span></div>`;
  }

  if (it.type === "approval") {
    const decided = Boolean(it.decision);
    const scopeLabel = it.session_scope_label || "Allow similar calls for this session";
    return `
      <section class="approval-card ${decided ? "resolved" : ""}" data-item-id="${escapeHtml(it.id)}"${seqAttr} data-approval-id="${escapeHtml(it.id)}">
        <div class="approval-head">
          <div class="approval-title">
            <span class="approval-title-lead${decided ? "" : " is-pending"}">${decided ? "✓ Approval resolved" : "Approval requested"}</span>
            ${it.reason ? `<span class="approval-title-reason">${escapeHtml(it.reason)}</span>` : ""}
          </div>
          ${decided ? `<span class="chip good">${escapeHtml(it.decision.choice)}</span>` : ""}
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
                <button type="button" class="secondary-btn" data-apr-choice="allow_session" data-apr-id="${escapeHtml(it.id)}">${escapeHtml(scopeLabel)}</button>
                <button type="button" class="secondary-btn approval-deny-quiet" data-apr-toggle-steer="${escapeHtml(it.id)}">Deny / Steer…</button>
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
        <span class="steps-summary-text">Steps (${doneCount}/${latestSteps.steps.length})${doing ? ` — ${escapeHtml(doing.text)}` : ""}</span>
        ${CHEVRON_DOWN_SVG}
      </summary>
      <ul class="steps-list">${rows}</ul>
    </details>
  `;
}

export function renderStreamItemsListHtml(items, itemOpts) {
  if (!Array.isArray(items) || !items.length) return "";
  const out = [];
  let i = 0;
  while (i < items.length) {
    const it = items[i];
    if (it && it.type === "recall") {
      const run = [it];
      while (i + 1 < items.length && items[i + 1]?.type === "recall") {
        run.push(items[++i]);
      }
      if (run.length >= 2) {
        const groupKey = `recall-group:${run[0].id}`;
        const isOpen = Boolean(itemOpts?.openDetails?.has?.(groupKey));
        const firstSeq = typeof run[0].seq === "number" && Number.isFinite(run[0].seq) ? ` data-item-seq="${run[0].seq}"` : "";
        const lastTime = formatClock(run[run.length - 1].at);
        const anyPending = run.some((r) => {
          const cr = Array.isArray(itemOpts?.contextData?.recalls)
            ? itemOpts.contextData.recalls.find((x) => x && x.id === r.id)
            : null;
          return Boolean(cr?.pending || r.pending);
        });
        const pendingHtml = anyPending
          ? ` <span class="chip accent recall-pending-chip" title="Ready, takes effect when this pass finishes">ready, takes effect when this pass finishes</span>`
          : "";
        const innerHtml = run.map((r) => renderSingleItemHtml(r, itemOpts)).join("");
        out.push(`
          <details class="recall-group-box"${firstSeq} data-detail-key="${escapeHtml(groupKey)}" ${isOpen ? "open" : ""}>
            <summary>
              <span class="recall-summary-title">Memory updated, ${run.length} notes${pendingHtml}</span>
              <span class="recall-summary-right"><span>${escapeHtml(lastTime)}</span>${CHEVRON_DOWN_SVG}</span>
            </summary>
            <div class="recall-group-items">${innerHtml}</div>
          </details>
        `);
        i++;
        continue;
      }
    }
    out.push(renderSingleItemHtml(it, itemOpts));
    i++;
  }
  return out.join("");
}

export function extractActivityEntries(items, toolResultsByCallId) {
  const dedup = new Map();
  for (const it of items) {
    if (it.type !== "tool_call") continue;
    const { tool, args, viaPack } = unwrapToolCall(it);
    const res = toolResultsByCallId.get(it.call_id);
    const status =
      it.status === "denied" ? "denied" : res ? (res.ok ? "done" : "error") : it.status || "running";
    let kind = "tool";
    let label = tool;
    let href = "";
    let title = viaPack ? tool : it.args_canonical || tool;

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
      <button type="button" class="ghost-btn compact-btn" id="btn-edit-session-notes">${notesText.trim() ? "Edit" : "+ Add"}</button>
    </div>
    ${bodyHtml}
  `;
}

export function renderSessionDynamicChipsHtml(active) {
  if (!active) return "";
  const grantsHtml = (active.grants || [])
    .map((g) => {
      if (g.kind === "spend") {
        return `<span class="chip good" title="Per-session broker spend cap">spend $${Number(g.spent_usd || 0).toFixed(2)} / $${Number(g.budget_usd || 0).toFixed(2)}</span>`;
      }
      return `<span class="chip warn">${escapeHtml(g.kind)}</span>`;
    })
    .join("");
  const runningJobs = getRunningJobs(active);
  const jobsChip =
    runningJobs.length > 0
      ? `<button type="button" class="chip accent chip-btn" id="btn-header-jobs" title="View running background jobs in Inspector">⚙ ${runningJobs.length} job${runningJobs.length > 1 ? "s" : ""} running</button>`
      : "";
  const stateChip =
    active.state === "running"
      ? `<span class="chip accent">running</span>`
      : active.state === "awaiting_approval"
      ? `<span class="chip warn">awaiting approval</span>`
      : "";
  const activeBackend = active.backend || "native";
  const backendChip =
    activeBackend !== "native"
      ? `<span class="chip backend-chip" title="Driven by ${escapeHtml(formatBackendLabel(activeBackend))} CLI">${escapeHtml(
          formatBackendLabel(activeBackend)
        )}</span>`
      : "";
  const ctxTokens = active.usage?.context_tokens;
  const ctxChip =
    ctxTokens !== null && ctxTokens !== undefined
      ? `<span class="chip usage-ctx-chip" title="Latest turn prompt context size (${escapeHtml(formatExactTokens(ctxTokens))} tokens)">ctx ${escapeHtml(formatTokenCount(ctxTokens))}</span>`
      : "";
  return `${jobsChip}${stateChip}${backendChip}${ctxChip}${grantsHtml}`;
}

// Discard is non-destructive (wire.md "POST /api/sessions/:id/discard"): a worktree's files are squashed to `kept_ref`
// (snapshot commit `kept_rev`) — or if the snapshot was refused/failed, the clone itself moves to `trash` with `kept_error` —
// and an overlay's upper dir moves to `trash`. Say where, so it can be recovered.
export function renderDiscardKeptHtml(ws) {
  const keptRef = ws?.kept_ref ? String(ws.kept_ref) : "";
  const keptRev = ws?.kept_rev ? String(ws.kept_rev).slice(0, 8) : "";
  const keptError = ws?.kept_error ? String(ws.kept_error) : "";
  const cleanupError = ws?.cleanup_error ? String(ws.cleanup_error) : "";
  const trash = ws?.trash ? String(ws.trash) : "";
  const branchRev = ws?.branch_rev ? String(ws.branch_rev).slice(0, 8) : "";
  const isOverlay = ws?.workspace === "overlay";
  const lostParts = keptRef ? summarizeLostCategories(ws?.lost, { maxNames: 4 }) : [];
  const lostSuffix = lostParts.length
    ? ` Deleted permanently: ${escapeHtml(lostParts.join("; "))}.`
    : "";
  const cleanupSuffix = cleanupError
    ? ` <span class="chip warn">⚠ cleanup</span> ${escapeHtml(cleanupError)}${
        keptRef && trash ? ` (leftover files at <code class="ws-trash-path">${escapeHtml(trash)}</code>)` : ""
      }`
    : "";
  if (keptRef) {
    return `Sandbox discarded — work kept at <code class="ws-kept-ref">${escapeHtml(keptRef)}</code>${
      keptRev ? ` (<code>${escapeHtml(keptRev)}</code>)` : ""
    }; recover with <code>git branch &lt;name&gt; ${escapeHtml(keptRef)}</code>.${lostSuffix}${cleanupSuffix}`;
  }
  if (trash) {
    if (isOverlay) {
      return `Sandbox discarded — overlay changes moved to <code class="ws-trash-path">${escapeHtml(trash)}</code> (<code>upper/</code> holds the changes).${cleanupSuffix}`;
    }
    return `Sandbox discarded — sandbox clone moved to <code class="ws-trash-path">${escapeHtml(trash)}</code> (<code>.git</code> disabled in trash — copy files out)${
      keptError ? ` (snapshot skipped: ${escapeHtml(keptError)})` : ""
    }.${cleanupSuffix}`;
  }
  return `Sandbox discarded${branchRev ? ` — last branch tip <code>${escapeHtml(branchRev)}</code>` : ""}${
    keptError ? ` (${escapeHtml(keptError)})` : ""
  }.${cleanupSuffix}`;
}

export const DISCARD_CONFIRM_TEXT =
  "Discard this sandbox? Its workspace is removed and the session can't take new input.\n\n" +
  "• Kept: tracked, uncommitted, and untracked files are squashed to refs/ligand-discarded/<handle> (or moved to ~/.cache/ligand/trash/ for overlays / failed snapshots).\n" +
  "• Deleted for good (git sandboxes): files ignored by .gitignore (build output, node_modules, .env), edited submodules, git stashes, special files (FIFOs/sockets), and the agent's own commit history.";

export function buildDiscardConfirmText(ws) {
  const parts = summarizeLostCategories(ws?.lost_on_discard, { maxNames: 6 });
  if (!parts.length) return DISCARD_CONFIRM_TEXT;
  return `${DISCARD_CONFIRM_TEXT}\n\n⚠ Will be permanently deleted in this sandbox:\n• ${parts.join("\n• ")}`;
}

// Merge only what was reviewed: the server requires the fingerprint `/diff` (or workspace_status) reported.
export async function resolveMergeFingerprint(api, session) {
  const fp = session?.workspace_status?.fingerprint;
  if (typeof fp === "string" && fp) return fp;
  const latestDiff = await api.getSessionDiff(session.id);
  if (latestDiff?.workspace_status) session.workspace_status = latestDiff.workspace_status;
  return latestDiff?.fingerprint ?? latestDiff?.workspace_status?.fingerprint ?? null;
}

export function renderWorkspaceBarHtml(active, state) {
  const ws = active?.workspace_status;
  if (!ws || typeof ws !== "object") return "";
  const isHuman = state?.me?.kind === "human";
  const isLive = active?.state !== "ended";
  const isSwitching = isSessionSwitchingSandbox(active);

  if (isVmSession(active)) {
    const place = active.placement || {};
    const coordId = sessionPeerCoordinatorId(active);
    const isPeer = Boolean(coordId);
    const peerName = isPeer && typeof active.crew?.name === "string" ? active.crew.name.trim() : "";
    const branch = ws.branch || place.branch || "";
    const repo = place.github || "";
    const vmFinished = ws.state === "discarded" && !isSwitching;
    const stype = typeof place.server_type === "string" && place.server_type ? ` · ${place.server_type}` : "";
    const vmBadgeLabel = vmFinished
      ? "VM finished"
      : isPeer
      ? `VM peer${peerName ? ` · ${peerName}` : ""}`
      : `VM${stype}`;
    const statusNote = vmFinished
      ? ws.pushed
        ? "Branch pushed to GitHub; history is read-only."
        : ws.push_error
        ? `VM closed (${ws.push_error}).`
        : "VM closed; history is read-only."
      : isPeer
      ? "Peer worktree on coordinator's VM — coordinator merges branch."
      : "Pushes branch to GitHub when the VM job finishes.";
    return `
      <div class="workspace-bar ${vmFinished ? "workspace-bar-discarded" : ""}">
        <div class="workspace-bar-main">
          <div class="workspace-stats">
            <span class="chip ${vmFinished ? "muted-chip" : ""}">${escapeHtml(vmBadgeLabel)}</span>
            ${repo ? `<span><code>${escapeHtml(repo)}</code></span>` : ""}
            ${branch ? `${repo ? "<span>·</span>" : ""}<span>Branch <code>${escapeHtml(branch)}</code></span>` : ""}
            <span>·</span>
            <span>${escapeHtml(statusNote)}</span>
          </div>
        </div>
      </div>
    `;
  }

  if (ws.state === "discarded" && !isSwitching) {
    const canRevive = isHuman && isLive;
    return `
      <div class="workspace-bar workspace-bar-discarded">
        <div class="workspace-bar-main">
          <div class="workspace-stats">
            <span class="chip muted-chip">discarded</span>
            <span>${renderDiscardKeptHtml(ws)} ${canRevive ? "Continue in the real folder to resume." : "History is read-only."}</span>
          </div>
          ${
            canRevive
              ? `<div class="session-controls"><button type="button" class="primary-btn compact-btn" id="btn-revive-in-folder" title="Switch this session back to working directly in the real folder">Continue in real folder</button></div>`
              : ""
          }
        </div>
        <div id="ws-action-error" class="workspace-blocker-row hidden"></div>
      </div>
    `;
  }

  const runningJobs = getRunningJobs(active);
  const isBusy = active.state === "running" || runningJobs.length > 0 || isSwitching;
  const sbOff = !areSandboxesEnabled(state);
  const isWorktree = (ws.workspace || active.placement?.workspace) !== "overlay";
  const branchLabel = ws.branch
    ? `<span>Branch <code>${escapeHtml(ws.branch)}</code>${ws.target_branch ? ` → <code>${escapeHtml(ws.target_branch)}</code>` : ""}</span>`
    : `<span>Overlay <code>${escapeHtml(projectDisplayName(active.placement?.source || active.placement?.path || ""))}</code></span>`;
  const aheadHtml =
    Number(ws.ahead || 0) > 0
      ? `<span>·</span><span title="Commits in sandbox clone (merges squash into target branch)">${Number(ws.ahead)} ahead</span>`
      : "";
  const behindHtml = Number(ws.behind || 0) > 0 ? `<span>·</span><span>${Number(ws.behind)} behind</span>` : "";
  const fileCount = Number(ws.files ?? ws.dirty_files ?? 0);
  const ageStr = ws.pending && ws.pending_since ? formatAge(ws.pending_since) : "";
  const switchingChip = isSwitching
    ? `<span class="chip" id="ws-switching-chip">Switching workspace…</span>`
    : "";
  const pendingChip = isSwitching
    ? ""
    : ws.pending
    ? `<span class="chip warn" title="Unmerged since ${escapeHtml(ws.pending_since || "")}">unmerged${ageStr ? ` · ${escapeHtml(ageStr)}` : ""}</span>`
    : `<span class="chip good">clean</span>`;
  const staleChip = ws.stale && !isSwitching
    ? `<span class="chip" title="Last known status while turn or background job runs">stale</span>`
    : "";

  const reviewTitle = isSwitching
    ? "Switching workspace…"
    : isBusy
    ? "Wait for running turns and background jobs to finish before reviewing diff"
    : "Review exact files and unified diff before merging";
  const inProgressOp = ws.in_progress ? String(ws.in_progress) : "";
  const mergeDisabled = sbOff || !ws.pending || isBusy || ws.mergeable === false || Boolean(inProgressOp);
  const mergeTitle = isSwitching
    ? "Switching workspace…"
    : sbOff
    ? "Sandboxes are turned off on this server; existing sandboxes can be viewed, discarded, or switched to the real folder, not merged"
    : isBusy
    ? "Wait for running turns and background jobs to finish before merging"
    : inProgressOp
    ? `Git ${inProgressOp} is in progress in the sandbox; ask the agent to finish or abort it`
    : !ws.pending
    ? "No unmerged changes"
    : ws.mergeable === false
    ? ws.merge_blocker || "Merge blocked"
    : isWorktree
    ? `Squash-merge reviewed files into ${ws.target_branch || "target branch"}`
    : "Apply reviewed overlay changes into canonical folder";
  const lostPartsForTip = summarizeLostCategories(ws.lost_on_discard, { maxNames: 3 });
  const discardTitle = isSwitching
    ? "Switching workspace…"
    : isBusy
    ? "Wait for running turns and background jobs to finish before discarding"
    : lostPartsForTip.length
    ? `Discard sandbox (permanently deletes ${lostPartsForTip.join("; ")})`
    : isLive
    ? "Throw away unmerged sandbox changes and either start a fresh copy or work in the real folder"
    : "Discard this sandbox (tracked & untracked files are kept as a ref / moved to trash)";
  const switchOffTitle = isSwitching
    ? "Switching workspace…"
    : isBusy
    ? "Wait for running turns and background jobs to finish before switching"
    : "Switch this live session back to editing the real folder directly";
  const switchOffBtnHtml =
    isHuman && isLive
      ? `<button type="button" class="secondary-btn compact-btn" id="btn-switch-to-folder" ${isBusy ? "disabled" : ""} title="${escapeHtml(switchOffTitle)}">${sbOff ? "Switch to real folder" : "Work in real folder"}</button>`
      : "";
  const sbOffBannerHtml =
    sbOff && !isSwitching
      ? `<div class="workspace-blocker-row"><span class="workspace-blocker-text">⚠ Sandboxes are turned off on this server — existing sandboxes can be viewed, discarded, or switched back to the real folder.</span></div>`
      : "";

  const skippedFiles = Array.isArray(ws.skipped_files) ? ws.skipped_files : [];
  const skippedHtml = skippedFiles.length
    ? `<div class="workspace-blocker-row"><span class="workspace-blocker-text">ℹ Skipped non-regular file(s): ${escapeHtml(skippedFiles.slice(0, 8).join(", "))}${skippedFiles.length > 8 ? ` (+${skippedFiles.length - 8} more)` : ""}</span></div>`
    : "";
  const cleanupError = ws.cleanup_error ? String(ws.cleanup_error) : "";
  const cleanupHtml = cleanupError
    ? `<div class="workspace-blocker-row"><span class="workspace-blocker-text"><span class="chip warn">⚠ cleanup</span> ${escapeHtml(cleanupError)}</span></div>`
    : "";
  const wsNote = ws.note ? String(ws.note) : "";
  const noteHtml = wsNote
    ? `<div class="workspace-blocker-row"><span class="workspace-blocker-text">ℹ ${escapeHtml(wsNote)}</span></div>`
    : "";

  const blockerText =
    ws.merge_blocker ||
    ws.error ||
    (inProgressOp ? `git ${inProgressOp} in progress in sandbox — ask the agent to finish or abort it` : "") ||
    (ws.mergeable === false ? ws.merge_blocker_code : "");
  const showBlocker = ((ws.mergeable === false || Boolean(inProgressOp)) && Boolean(blockerText)) || Boolean(ws.error);
  const conflicts = Array.isArray(ws.conflicts) ? ws.conflicts : [];
  const overwritePaths = Array.isArray(ws.would_overwrite) ? ws.would_overwrite : [];
  const isInProgress = ws.merge_blocker_code === "in_progress" || Boolean(inProgressOp);
  const isConflict = !isInProgress && (ws.merge_blocker_code === "conflict" || conflicts.length > 0);
  const isOverwrite = !isInProgress && (ws.merge_blocker_code === "would_overwrite" || overwritePaths.length > 0);
  const blockerHtml = showBlocker
    ? `
      <div class="workspace-blocker-row">
        <span class="workspace-blocker-text">⚠ ${escapeHtml(blockerText)}${
          isOverwrite && overwritePaths.length && !String(blockerText).includes(overwritePaths[0])
            ? ` (${escapeHtml(overwritePaths.slice(0, 8).join(", "))})`
            : ""
        }</span>
        ${
          isInProgress
            ? `<button type="button" class="secondary-btn compact-btn" id="btn-ask-finish-op" data-git-op="${escapeHtml(inProgressOp || "rebase")}">Ask agent to finish ${escapeHtml(inProgressOp || "git op")}</button>`
            : isConflict
            ? `<button type="button" class="secondary-btn compact-btn" id="btn-ask-rebase" data-rebase-target="${escapeHtml(ws.target_branch || "main")}" data-rebase-conflicts="${escapeHtml(conflicts.join(", "))}" data-rebase-ws="${isWorktree ? "worktree" : "overlay"}">Ask agent to rebase</button>`
            : isOverwrite
            ? `<button type="button" class="secondary-btn compact-btn" id="btn-ask-avoid-overwrite" data-overwrite-paths="${escapeHtml(overwritePaths.slice(0, 12).join(", "))}">Ask agent to avoid paths</button>`
            : ""
        }
      </div>
    `
    : "";

  return `
    <div class="workspace-bar ${ws.mergeable === false ? "workspace-bar-blocked" : ""}">
      <div class="workspace-bar-main">
        <div class="workspace-stats">
          ${branchLabel}
          ${aheadHtml}
          ${behindHtml}
          <span>·</span>
          <span>${fileCount} file${fileCount === 1 ? "" : "s"}</span>
          <span class="diff-ins">+${Number(ws.insertions || 0)}</span>
          <span class="diff-del">-${Number(ws.deletions || 0)}</span>
          ${switchingChip}
          ${pendingChip}
          ${staleChip}
        </div>
        <div class="session-controls">
          <button type="button" class="secondary-btn compact-btn" id="btn-review-diff" ${isBusy ? "disabled" : ""} title="${escapeHtml(reviewTitle)}">Review Diff</button>
          <button type="button" class="good-btn compact-btn" id="btn-merge-ws" ${mergeDisabled ? "disabled" : ""} title="${escapeHtml(mergeTitle)}">Merge</button>
          ${switchOffBtnHtml}
          <button type="button" class="danger-btn compact-btn" id="btn-discard-ws" ${isBusy ? "disabled" : ""} title="${escapeHtml(discardTitle)}">Discard</button>
        </div>
      </div>
      ${sbOffBannerHtml}
      ${blockerHtml}
      ${cleanupHtml}
      ${noteHtml}
      ${skippedHtml}
      <div id="ws-action-error" class="workspace-blocker-row hidden"></div>
    </div>
  `;
}

// ============================================================================
// Option A: 1-Line Header Location Pill, Anchored Popover & Read-Only Footer
// ============================================================================
export function renderHeaderJobsPillHtml(active) {
  const previews = getActivePreviews(active);
  const runningJobs = getRunningJobs(active);
  const parts = [];
  if (previews.length > 0) {
    const shown = previews.length <= 2 ? previews : previews.slice(0, 1);
    for (const p of shown) {
      parts.push(
        `<button type="button" class="header-preview-btn" data-open-preview-port="${p.port}" title="Open dev server on port ${p.port} in a new tab" aria-label="Open preview on port ${p.port}"><span>:${p.port}</span>${PREVIEW_OPEN_SVG}</button>`
      );
    }
    if (previews.length > shown.length) {
      const extra = previews.length - shown.length;
      parts.push(
        `<button type="button" class="header-preview-more-btn" data-open-previews-inspector="1" title="${previews.length} listening preview ports — view all in Inspector">+${extra}</button>`
      );
    }
  }
  if (runningJobs.length > 0) {
    parts.push(
      `<button type="button" class="header-jobs-pill" id="btn-header-jobs" title="${runningJobs.length} running background job${runningJobs.length === 1 ? "" : "s"} — open in Inspector" aria-label="${runningJobs.length} running background job${runningJobs.length === 1 ? "" : "s"}">⚙ ${runningJobs.length}</button>`
    );
  }
  return parts.join("");
}

export function renderRateLimitBannerHtml(active) {
  if (active?.state !== "rate_limited" || !active.backoff_until) return "";
  const secs = Math.max(0, Math.ceil((new Date(active.backoff_until).getTime() - Date.now()) / 1000));
  return `<div class="sys-banner info-banner"><span>⏳ Provider rate-limit backoff (${secs}s remaining — resumes at ${escapeHtml(formatClock(active.backoff_until))})</span></div>`;
}

function renderResponsiveLocationPathHtml(sourcePath) {
  const full = tildePath(sourcePath);
  const short = projectDisplayName(sourcePath);
  if (full === short) {
    return `<span class="loc-path-single">${escapeHtml(full)}</span>`;
  }
  return `<span class="loc-path-full">${escapeHtml(full)}</span><span class="loc-path-short" aria-hidden="true">${escapeHtml(short)}</span>`;
}

export function renderSessionSwarmLinkHtml(active, state) {
  const swRef = active?.swarm;
  if (!swRef || !swRef.thread) return "";
  const tid = Number(swRef.thread);
  const full = (state?.swarms || []).find((w) => w.id === swRef.id || Number(w.thread) === tid) || null;
  const info = full ? formatSwarmStateInfo(full) : null;
  const tone = info ? info.tone : "running";
  const stateNote = info && info.tone !== "running" ? `<span class="session-swarm-state">· ${escapeHtml(info.label)}</span>` : "";
  return `
    <a
      href="#/board/${tid}"
      class="session-swarm-link is-${tone}"
      id="session-swarm-link"
      title="Open swarm thread #${tid} on Board${info ? ` (${escapeHtml(info.title)})` : ""}"
    >
      <span class="board-swarm-dot is-${tone}" aria-hidden="true"></span>
      <span>Swarm #${tid}</span>
      ${stateNote}
    </a>
  `;
}

export function renderLocationPillHtml(active, state) {
  if (!active) return "";
  const place = active.placement || { kind: "tin", path: "" };
  const sourcePath = place.source || place.path || "/home/iodide";
  const ws = active.workspace_status || null;
  const isOpen = Boolean(state?.locationPopoverOpen);
  const openCls = isOpen ? " is-open" : "";
  const expandedAttr = isOpen ? "true" : "false";

  if (isSessionSwitchingSandbox(active)) {
    return `
      <button type="button" class="location-pill location-pill-muted${openCls}" id="btn-location-pill" aria-haspopup="dialog" aria-expanded="${expandedAttr}" title="Switching workspace…">
        <span class="loc-spinner" aria-hidden="true">↻</span>
        <span class="loc-label">Switching workspace…</span>
      </button>
    `;
  }

  if (isVmSession(active)) {
    const coordId = sessionPeerCoordinatorId(active);
    const isPeer = Boolean(coordId);
    const peerName = isPeer && typeof active.crew?.name === "string" ? active.crew.name.trim() : "";
    const repoShort = place.github ? place.github.replace(/\.git$/, "").split("/").pop() : projectDisplayName(sourcePath);
    const finished = isSessionDiscarded(active);
    const stype = !finished && typeof place.server_type === "string" && place.server_type ? ` · ${place.server_type}` : "";
    const prefix = finished ? "VM finished · " : isPeer ? `VM peer${peerName ? ` (${peerName})` : ""} · ` : `VM${stype} · `;
    const tip = finished
      ? `VM job finished (${place.github || sourcePath}${ws?.branch || place.branch ? `, branch ${ws?.branch || place.branch}` : ""})`
      : `Running on Hetzner VM in ${place.path || sourcePath}${ws?.branch || place.branch ? ` (${ws?.branch || place.branch})` : ""}`;
    return `
      <button type="button" class="location-pill ${finished ? "location-pill-discarded" : "location-pill-copy"}${openCls}" id="btn-location-pill" aria-haspopup="dialog" aria-expanded="${expandedAttr}" title="${escapeHtml(tip)}">
        ${finished ? "" : `<span class="loc-icon-copy" aria-hidden="true">${BRANCH_ICON_SVG}</span>`}
        <span class="loc-label"><span class="loc-prefix">${escapeHtml(prefix)}</span>${escapeHtml(repoShort)}</span>
        <span class="loc-caret" aria-hidden="true">▾</span>
      </button>
    `;
  }

  if (isSessionDiscarded(active)) {
    return `
      <button type="button" class="location-pill location-pill-discarded${openCls}" id="btn-location-pill" aria-haspopup="dialog" aria-expanded="${expandedAttr}" title="This isolated copy was discarded — click for recovery options">
        <span class="loc-label">Copy discarded</span>
        <span class="loc-caret" aria-hidden="true">▾</span>
      </button>
    `;
  }

  const pathHtml = renderResponsiveLocationPathHtml(sourcePath);
  const fullPath = tildePath(sourcePath);
  const cwdSub = formatSessionSubfolder(active);
  const cwdTip = cwdSub.startsWith("/") ? `${fullPath}${cwdSub}` : cwdSub;
  const cwdSubHtml = cwdSub
    ? `<span class="loc-cwd-sub" title="Current shell folder: ${escapeHtml(cwdTip)}">${escapeHtml(
        cwdSub.startsWith("/") ? cwdSub : ` → ${cwdSub}`
      )}</span>`
    : "";

  if (place.kind === "tin") {
    return `
      <button type="button" class="location-pill location-pill-direct${openCls}" id="btn-location-pill" aria-haspopup="dialog" aria-expanded="${expandedAttr}" title="Editing ${escapeHtml(fullPath)} directly — click for workspace options">
        <span class="loc-dot-direct" aria-hidden="true"></span>
        <span class="loc-label">Editing ${pathHtml}${cwdSubHtml}</span>
        <span class="loc-caret" aria-hidden="true">▾</span>
      </button>
    `;
  }

  const fileCount = Number(ws?.files ?? ws?.dirty_files ?? 0);
  // `mergeable` is also false when there is simply nothing to merge, so it only means "blocked" on pending work.
  const hasPending = Boolean(ws?.pending);
  const hasConflict = hasPending && ws?.mergeable === false;
  const isOtherBlocker = Boolean(ws?.merge_blocker_code) && ws.merge_blocker_code !== "conflict" && !ws?.conflicts?.length;
  const holdsList = Array.isArray(ws?.holds) ? ws.holds : [];
  const badgeHtml = hasConflict
    ? `<span class="loc-pending-badge loc-pending-conflict">· ⚠ ${isOtherBlocker ? "blocked" : "conflict"}</span>`
    : hasPending
    ? `<span class="loc-pending-badge">· ${fileCount > 0 ? `${fileCount} to merge` : "to merge"}${
        holdsList.length ? ` (+${holdsList.length})` : ""
      }</span>`
    : ws?.merged_via
    ? `<span class="loc-pending-badge loc-merged-via">· via @${escapeHtml(ws.merged_via)}</span>`
    : "";
  const extraCls = hasConflict ? " has-conflict" : hasPending ? " has-pending" : "";
  const tip = `Working in an isolated copy of ${fullPath}${ws?.branch ? ` (${ws.branch})` : ""} — click to review, merge, or switch`;

  return `
    <button type="button" class="location-pill location-pill-copy${extraCls}${openCls}" id="btn-location-pill" aria-haspopup="dialog" aria-expanded="${expandedAttr}" title="${escapeHtml(tip)}">
      <span class="loc-icon-copy" aria-hidden="true">${BRANCH_ICON_SVG}</span>
      <span class="loc-label"><span class="loc-prefix">Copy of </span>${pathHtml}${cwdSubHtml}</span>
      ${badgeHtml}
      <span class="loc-caret" aria-hidden="true">▾</span>
    </button>
  `;
}

export function renderLocationPopoverHtml(active, state) {
  if (!active) return "";
  const place = active.placement || { kind: "tin", path: "" };
  const sourcePath = place.source || place.path || "/home/iodide";
  const displayPath = tildePath(sourcePath);
  const ws = active.workspace_status || null;
  const isHuman = state?.me?.kind === "human";
  const isLive = active.state !== "ended";
  const sbEnabled = areSandboxesEnabled(state);
  const isSwitching = isSessionSwitchingSandbox(active);
  const runningJobs = getRunningJobs(active);
  const isBusy = active.state === "running" || runningJobs.length > 0 || isSwitching;
  const canPrompt = !isSessionReadOnly(active, state) && !isSwitching;
  const errText = state?.locationPopoverError?.sessionId === active.id ? state.locationPopoverError.message : "";
  const errorHtml = `<div id="loc-pop-error" class="loc-pop-callout warn ${errText ? "" : "hidden"}" role="alert">${errText ? escapeHtml(`⚠ ${errText}`) : ""}</div>`;
  const busyHtml =
    isBusy && !isSwitching && isHuman && isLive
      ? `<div class="loc-pop-busy" id="loc-pop-busy">Available once the running ${active.state === "running" ? "turn" : `background job${runningJobs.length === 1 ? "" : "s"}`} finish${active.state === "running" || runningJobs.length === 1 ? "es" : ""}.</div>`
      : "";

  // 0. Hetzner VM session (coordinator or spawned peer)
  if (isVmSession(active)) {
    const coordId = sessionPeerCoordinatorId(active);
    const isPeer = Boolean(coordId);
    const coord = coordId ? (state?.sessions || []).find((x) => x && x.id === coordId) : null;
    const peerName = isPeer && typeof active.crew?.name === "string" ? active.crew.name.trim() : "";
    const finished = isSessionDiscarded(active);
    const branch = ws?.branch || place.branch || "";
    const repo = place.github || "";
    const stype = typeof place.server_type === "string" && place.server_type ? place.server_type : "";
    return `
      <div class="loc-pop-body">
        <div class="loc-pop-head">
          <div class="loc-pop-title">${finished ? "VM job finished" : isPeer ? `VM peer${peerName ? ` · ${escapeHtml(peerName)}` : ""}` : `Running on Hetzner VM${stype ? ` (${escapeHtml(stype)})` : ""}`}</div>
          <div class="loc-pop-subtitle">${
            isPeer
              ? `Git worktree inside <code>${escapeHtml(place.path || displayPath)}</code>${
                  coord ? ` on <code>${escapeHtml(coord.handle || coord.id)}</code>'s VM` : ""
                }.`
              : `Isolated VM checkout at <code>${escapeHtml(place.path || displayPath)}</code>.`
          }</div>
        </div>
        <div class="loc-pop-summary${finished ? " loc-pop-summary-muted" : ""}">
          ${repo ? `<div class="loc-pop-meta-line">Repo <code>${escapeHtml(repo)}</code></div>` : ""}
          ${branch ? `<div class="loc-pop-meta-line">Branch <code>${escapeHtml(branch)}</code></div>` : ""}
          <div class="loc-pop-meta-line">${
            finished
              ? ws?.pushed
                ? "Branch pushed to GitHub."
                : ws?.push_error
                ? `Push error: ${escapeHtml(String(ws.push_error))}`
                : "VM deleted."
              : isPeer
              ? "Commit locally on this branch; the coordinator merges it before finishing."
              : "Commits on this branch push to GitHub when the VM job finishes."
          }</div>
        </div>
        ${errorHtml}
      </div>
    `;
  }

  // 1. Legacy discarded copy
  if (isSessionDiscarded(active)) {
    const recoverCmd = buildRecoverCommand(active);
    return `
      <div class="loc-pop-body">
        <div class="loc-pop-head">
          <div class="loc-pop-title">Copy discarded</div>
          <div class="loc-pop-subtitle">The isolated copy for <code>${escapeHtml(displayPath)}</code> was removed.</div>
        </div>
        <div class="loc-pop-summary loc-pop-summary-muted">
          <div>${renderDiscardKeptHtml(ws)}</div>
        </div>
        ${errorHtml}
        <div class="loc-pop-actions">
          ${
            recoverCmd
              ? `<button type="button" class="secondary-btn compact-btn" id="loc-btn-copy-recover" data-recover-cmd="${escapeHtml(recoverCmd)}">${ws?.kept_ref ? "Copy git recover command" : "Copy trash path"}</button>`
              : ""
          }
          ${
            isHuman && isLive
              ? `<button type="button" class="primary-btn compact-btn" id="loc-btn-revive-in-folder" ${isBusy ? "disabled" : ""}>Continue in real folder</button>`
              : ""
          }
        </div>
        ${busyHtml}
      </div>
    `;
  }

  // 2. Direct in real folder
  if (place.kind === "tin") {
    const canSwitchToCopy = sbEnabled && isHuman && isLive;
    return `
      <div class="loc-pop-body">
        <div class="loc-pop-head">
          <div class="loc-pop-title"><span class="loc-dot-direct" aria-hidden="true"></span> Editing real folder directly</div>
          <div class="loc-pop-subtitle">File edits and commands run live inside <code>${escapeHtml(displayPath)}</code>.</div>
        </div>
        ${errorHtml}
        ${
          canSwitchToCopy
            ? `
              <div class="loc-pop-actions">
                <button type="button" class="secondary-btn compact-btn" id="loc-btn-switch-copy" ${isBusy ? "disabled" : ""}>Work in an isolated copy</button>
              </div>
              ${busyHtml}
            `
            : ""
        }
      </div>
    `;
  }

  // 3. Active isolated copy (sandbox)
  const isWorktree = (ws?.workspace || place.workspace) !== "overlay";
  const fileCount = Number(ws?.files ?? ws?.dirty_files ?? 0);
  const hasPending = Boolean(ws?.pending);
  const hasChangesText =
    fileCount > 0
      ? `${fileCount} file${fileCount === 1 ? "" : "s"} changed`
      : hasPending
      ? "Unmerged changes"
      : !ws || ws.error
      ? "Couldn't check for unmerged changes"
      : "No unmerged changes";
  const targetMetaHtml = isWorktree
    ? `merges → <code>${escapeHtml(ws?.target_branch || place.target_branch || "main")}</code>`
    : `applies to folder`;
  const branchMetaHtml = ws?.branch ? `<div class="loc-pop-meta-line">Branch <code>${escapeHtml(ws.branch)}</code></div>` : "";
  const aheadBehindParts = [];
  if (Number(ws?.ahead || 0) > 0) aheadBehindParts.push(`${Number(ws.ahead)} ahead`);
  if (Number(ws?.behind || 0) > 0) aheadBehindParts.push(`${Number(ws.behind)} behind`);
  const diffCountParts = [];
  if (Number(ws?.insertions || 0) > 0 || Number(ws?.deletions || 0) > 0) {
    diffCountParts.push(
      `<span class="diff-ins">+${Number(ws?.insertions || 0)}</span> <span class="diff-del">-${Number(ws?.deletions || 0)}</span>`
    );
  }
  const extraStatusChips = [
    isSwitching ? `<span class="chip" id="ws-switching-chip">Switching workspace…</span>` : "",
    ws?.stale && !isSwitching ? `<span class="chip">stale</span>` : "",
  ]
    .filter(Boolean)
    .join(" ");

  const inProgressOp = ws?.in_progress ? String(ws.in_progress) : "";
  const blockerText =
    ws?.merge_blocker ||
    ws?.error ||
    (inProgressOp ? `git ${inProgressOp} in progress in sandbox — ask the agent to finish or abort it` : "") ||
    (ws?.mergeable === false ? ws?.merge_blocker_code : "");
  const showBlocker =
    (((hasPending && ws?.mergeable === false) || Boolean(inProgressOp)) && Boolean(blockerText)) || Boolean(ws?.error);
  const conflicts = Array.isArray(ws?.conflicts) ? ws.conflicts : [];
  const overwritePaths = Array.isArray(ws?.would_overwrite) ? ws.would_overwrite : [];
  const isInProgress = ws?.merge_blocker_code === "in_progress" || Boolean(inProgressOp);
  const isConflict = !isInProgress && (ws?.merge_blocker_code === "conflict" || conflicts.length > 0);
  const isOverwrite = !isInProgress && (ws?.merge_blocker_code === "would_overwrite" || overwritePaths.length > 0);

  const blockerHtml = showBlocker
    ? `
      <div class="loc-pop-callout warn" id="loc-pop-blocker">
        <div class="loc-pop-callout-text">⚠ ${escapeHtml(blockerText)}${
          isOverwrite && overwritePaths.length && !String(blockerText).includes(overwritePaths[0])
            ? ` (${escapeHtml(overwritePaths.slice(0, 8).join(", "))})`
            : ""
        }</div>
        ${
          !canPrompt
            ? ""
            : isInProgress
            ? `<button type="button" class="secondary-btn compact-btn" id="loc-btn-ask-finish-op" data-git-op="${escapeHtml(inProgressOp || "rebase")}">Ask agent to finish ${escapeHtml(inProgressOp || "git op")}</button>`
            : isConflict
            ? `<button type="button" class="secondary-btn compact-btn" id="loc-btn-ask-rebase" data-rebase-target="${escapeHtml(ws?.target_branch || "main")}" data-rebase-conflicts="${escapeHtml(conflicts.join(", "))}" data-rebase-ws="${isWorktree ? "worktree" : "overlay"}">Ask agent to rebase</button>`
            : isOverwrite
            ? `<button type="button" class="secondary-btn compact-btn" id="loc-btn-ask-avoid-overwrite" data-overwrite-paths="${escapeHtml(overwritePaths.slice(0, 12).join(", "))}">Ask agent not to overwrite</button>`
            : ""
        }
      </div>
    `
    : "";

  const sbOffHtml =
    !sbEnabled && !isSwitching
      ? `<div class="loc-pop-callout warn">⚠ Sandboxes are turned off on this server — existing copies can be viewed, discarded, or switched to the real folder.</div>`
      : "";
  const noteHtml = ws?.note
    ? `<div class="loc-pop-callout">ℹ ${escapeHtml(String(ws.note))}</div>`
    : "";
  const cleanupHtml = ws?.cleanup_error
    ? `<div class="loc-pop-callout warn"><div class="loc-pop-callout-text"><span class="chip warn">⚠ cleanup</span> ${escapeHtml(String(ws.cleanup_error))}</div></div>`
    : "";
  const skippedFiles = Array.isArray(ws?.skipped_files) ? ws.skipped_files : [];
  const skippedHtml = skippedFiles.length
    ? `<div class="loc-pop-callout"><div class="loc-pop-callout-text">ℹ Skipped non-regular file(s): <code>${escapeHtml(skippedFiles.slice(0, 8).join(", "))}</code>${skippedFiles.length > 8 ? ` (+${skippedFiles.length - 8} more)` : ""}</div></div>`
    : "";

  const blockingLostParts = summarizeLostCategories(ws?.lost_on_discard, { maxNames: 6, includeReplaced: false });
  const lostParts = summarizeLostCategories(ws?.lost_on_discard, { maxNames: 6, includeReplaced: true });
  // A failed status check can't vouch that nothing would be lost, so it gets the explicit throw-away step too.
  const hasUnmergedOrLost = hasPending || blockingLostParts.length > 0 || Boolean(ws?.error);
  const replacedOnlyHtml =
    !hasUnmergedOrLost && lostParts.length > 0
      ? `<div class="loc-pop-callout">ℹ Discarding or switching off drops ${escapeHtml(lostParts.join("; "))}.</div>`
      : "";
  const throwAwayOpen = Boolean(state?.locationThrowAwayExpanded);
  const reviewLabel = sbEnabled && hasPending ? "Review &amp; merge…" : "View diff…";

  let actionsHtml = "";
  if (isHuman) {
    if (!isLive) {
      actionsHtml = `
        <div class="loc-pop-actions">
          ${
            hasPending
              ? `<button type="button" class="primary-btn compact-btn" id="loc-btn-review-merge" ${isBusy ? "disabled" : ""}>${reviewLabel}</button>`
              : ""
          }
          <button type="button" class="danger-btn compact-btn" id="loc-btn-discard-ended" ${isBusy ? "disabled" : ""}>Discard copy…</button>
        </div>
      `;
    } else if (hasUnmergedOrLost) {
      const lostListHtml = lostParts.length
        ? `
          <div class="loc-throw-away-lost">
            <strong>⚠ Permanently deleted:</strong>
            <ul>${lostParts.map((p) => `<li>${escapeHtml(p)}</li>`).join("")}</ul>
          </div>
        `
        : "";
      actionsHtml = `
        <div class="loc-pop-actions">
          <button type="button" class="primary-btn compact-btn" id="loc-btn-review-merge" ${isBusy ? "disabled" : ""}>${reviewLabel}</button>
          <button type="button" class="secondary-btn compact-btn loc-throw-away-toggle" id="btn-toggle-throw-away" aria-expanded="${throwAwayOpen ? "true" : "false"}" ${isBusy ? "disabled" : ""}>Throw away these changes <span aria-hidden="true">${throwAwayOpen ? "▴" : "▾"}</span></button>
        </div>
        ${
          throwAwayOpen
            ? `
              <div class="loc-throw-away-tray" id="loc-throw-away-tray">
                <div class="loc-throw-away-caption">Session stays open (safety ref saved). Continue in:</div>
                ${lostListHtml}
                <div class="loc-throw-away-btns">
                  ${
                    sbEnabled
                      ? `<button type="button" class="secondary-btn compact-btn" id="loc-btn-fresh-copy" ${isBusy ? "disabled" : ""}>Start a fresh copy</button>`
                      : ""
                  }
                  <button type="button" class="danger-btn compact-btn" id="loc-btn-discard-real" ${isBusy ? "disabled" : ""}>Work in real folder</button>
                </div>
              </div>
            `
            : ""
        }
      `;
    } else {
      actionsHtml = `
        <div class="loc-pop-actions">
          <button type="button" class="secondary-btn compact-btn" id="loc-btn-work-real" ${isBusy ? "disabled" : ""}>Work in real folder</button>
          ${
            sbEnabled
              ? `<button type="button" class="secondary-btn compact-btn" id="loc-btn-fresh-copy" ${isBusy ? "disabled" : ""}>Start a fresh copy</button>`
              : ""
          }
          <button type="button" class="ghost-btn compact-btn" id="loc-btn-review-merge" ${isBusy ? "disabled" : ""}>View diff…</button>
        </div>
      `;
    }
  }

  const holds = Array.isArray(ws?.holds) ? ws.holds : [];
  const viaDiffers = Array.isArray(ws?.via_differs) ? ws.via_differs : [];
  const peerGitCalloutHtml = [
    holds.length
      ? `<div class="loc-pop-callout loc-pop-peer-note"><div class="loc-pop-callout-text">Includes commits from <strong>${escapeHtml(
          formatPeerHandleListText(holds)
        )}</strong>.</div></div>`
      : "",
    !hasPending && ws?.merged_via
      ? `<div class="loc-pop-callout loc-pop-peer-note"><div class="loc-pop-callout-text">All changes went in with <code>@${escapeHtml(
          String(ws.merged_via)
        )}</code>.</div></div>`
      : "",
    hasPending && ws?.merged_via && viaDiffers.length
      ? `<div class="loc-pop-callout warn loc-pop-peer-note"><div class="loc-pop-callout-text">Went in with <code>@${escapeHtml(
          String(ws.merged_via)
        )}</code>, except or changed: <code>${escapeHtml(viaDiffers.slice(0, 6).join(", "))}</code>${
          viaDiffers.length > 6 ? ` (+${viaDiffers.length - 6} more)` : ""
        }.</div></div>`
      : "",
  ]
    .filter(Boolean)
    .join("");

  return `
    <div class="loc-pop-body">
      <div class="loc-pop-head">
        <div class="loc-pop-title">${BRANCH_ICON_SVG} Working in an isolated copy</div>
        <div class="loc-pop-subtitle">Your real folder <code>${escapeHtml(displayPath)}</code> is untouched until you merge.</div>
      </div>
      <div class="loc-pop-summary">
        <div class="loc-pop-summary-row">
          <strong>${escapeHtml(hasChangesText)}</strong>
          ${diffCountParts.join("")}
          ${extraStatusChips}
        </div>
        <div class="loc-pop-meta-line">${targetMetaHtml}${aheadBehindParts.length ? ` · ${escapeHtml(aheadBehindParts.join(" · "))}` : ""}</div>
        ${branchMetaHtml}
      </div>
      ${peerGitCalloutHtml}
      ${sbOffHtml}
      ${blockerHtml}
      ${noteHtml}
      ${cleanupHtml}
      ${skippedHtml}
      ${replacedOnlyHtml}
      ${errorHtml}
      ${actionsHtml}
      ${busyHtml}
    </div>
  `;
}

export function renderComposerReadOnlyBarHtml(active, state) {
  if (!active) return "";
  const isHuman = state?.me?.kind === "human";
  const ws = active.workspace_status || null;
  const sbEnabled = areSandboxesEnabled(state);

  if (isSessionDiscarded(active)) {
    if (isVmSession(active)) {
      const branch = ws?.branch || active.placement?.branch || "";
      const note = ws?.pushed
        ? "This VM job finished and pushed its branch to GitHub; the session is read-only."
        : "This VM job finished, so the session is read-only.";
      return `
        <div class="composer-wrap composer-readonly-bar" id="composer-readonly-bar" role="region" aria-label="Read-only session footer">
          <div class="composer-readonly-inner">
            <div class="composer-readonly-copy">
              <span>${escapeHtml(note)}</span>
              ${branch ? `<code class="readonly-kept-code">${escapeHtml(branch)}</code>` : ""}
            </div>
          </div>
        </div>
      `;
    }
    const recoverCmd = buildRecoverCommand(active);
    const keptTarget = ws?.kept_ref || ws?.trash || "";
    return `
      <div class="composer-wrap composer-readonly-bar" id="composer-readonly-bar" role="region" aria-label="Read-only session footer">
        <div class="composer-readonly-inner">
          <div class="composer-readonly-copy" ${keptTarget ? `title="${escapeHtml(keptTarget)}"` : ""}>
            <span>This copy was discarded, so the session is read-only.${keptTarget ? " Its work was kept." : ""}</span>
            ${keptTarget ? `<code class="readonly-kept-code">${escapeHtml(keptTarget)}</code>` : ""}
          </div>
          <div class="composer-readonly-actions">
            ${
              recoverCmd
                ? `<button type="button" class="secondary-btn compact-btn" id="btn-copy-recover-cmd" data-recover-cmd="${escapeHtml(recoverCmd)}">${ws?.kept_ref ? "Copy recover command" : "Copy trash path"}</button>`
                : ""
            }
            ${
              isHuman && active.state !== "ended"
                ? `<button type="button" class="primary-btn compact-btn" id="btn-revive-in-folder">Continue in real folder</button>`
                : ""
            }
          </div>
        </div>
      </div>
    `;
  }

  if (active.state !== "ended" && isSessionSandboxOffLocked(active, state)) {
    return `
      <div class="composer-wrap composer-readonly-bar" id="composer-readonly-bar" role="region" aria-label="Read-only session footer">
        <div class="composer-readonly-inner">
          <div class="composer-readonly-copy">
            <span>Sandboxes are turned off on this server — switch to the real folder to continue.</span>
          </div>
          <div class="composer-readonly-actions">
            ${
              isHuman && ws?.pending
                ? `<button type="button" class="secondary-btn compact-btn" id="btn-readonly-review-diff">Review diff…</button>`
                : ""
            }
            ${
              isHuman
                ? `<button type="button" class="primary-btn compact-btn" id="btn-switch-to-folder">Switch to real folder</button>`
                : ""
            }
          </div>
        </div>
      </div>
    `;
  }

  return `
    <div class="composer-wrap composer-readonly-bar" id="composer-readonly-bar" role="region" aria-label="Read-only session footer">
      <div class="composer-readonly-inner">
        <div class="composer-readonly-copy">
          <span>This session has ended and is read-only.</span>
        </div>
        <div class="composer-readonly-actions">
          ${
            isHuman && ws?.pending && sbEnabled
              ? `<button type="button" class="primary-btn compact-btn" id="btn-readonly-review-merge">Review &amp; merge…</button>`
              : isHuman && ws?.pending
              ? `<button type="button" class="secondary-btn compact-btn" id="btn-readonly-review-diff">Review diff…</button>`
              : ""
          }
        </div>
      </div>
    </div>
  `;
}

export function renderInspectorToolboxHtml(active) {
  const raw = Array.isArray(active?.toolbox) ? active.toolbox : [];
  const entries = raw.filter((e) => e && typeof e === "object" && String(e.name ?? "").trim());
  if (!entries.length) return "";
  const rowsHtml = entries
    .map((entry) => {
      const name = String(entry.name).trim();
      const about = typeof entry.about === "string" ? entry.about.trim() : "";
      const aboutHtml = about
        ? `<div class="inspector-toolbox-about">${escapeHtml(about)}</div>`
        : `<div class="inspector-toolbox-about is-empty">(no description)</div>`;
      return `
        <li class="inspector-toolbox-item">
          <code class="inspector-toolbox-name" title="${escapeHtml(name)}">${escapeHtml(name)}</code>
          ${aboutHtml}
        </li>
      `;
    })
    .join("");
  return `
    <div class="inspector-section" id="inspector-toolbox-section">
      <div class="inspector-heading">
        <span title="Session-local scripts in $TOOLBOX (headers count under Notes in Context)">Toolbox</span>
      </div>
      <ul class="inspector-toolbox-list">${rowsHtml}</ul>
    </div>
  `;
}

export function renderInspectorJobsHtml(active) {
  const jobs = Array.isArray(active?.jobs) ? active.jobs : [];
  const previews = getActivePreviews(active);
  if (!jobs.length && !previews.length) return "";
  const jobIds = new Set(jobs.map((j) => j?.id).filter(Boolean));
  const unattachedPreviews = previews.filter((p) => !p.job_id || !jobIds.has(p.job_id));
  const running = jobs
    .filter((j) => j.state === "running")
    .sort((a, b) => String(b.started || "").localeCompare(String(a.started || "")));
  const finished = jobs
    .filter((j) => j.state !== "running")
    .sort((a, b) => String(b.ended || b.started || "").localeCompare(String(a.ended || a.started || "")));
  const ordered = [...running, ...finished];

  const unattachedHtml = unattachedPreviews.length
    ? `
      <div class="inspector-job-card is-running" data-unattached-previews="1">
        <div class="inspector-job-top">
          <span class="inspector-preview-label">Listening in sandbox</span>
          <span class="inspector-job-actions">${renderInlinePreviewButtonsHtml(unattachedPreviews)}</span>
        </div>
      </div>
    `
    : "";

  const rowsHtml = ordered
    .map((job) => {
      const cmd = String(job.command || "").replace(/\s+/g, " ").trim();
      const shortCmd = cmd.length > 52 ? `${cmd.slice(0, 49)}…` : cmd || job.id;
      let statusHtml = "";
      if (job.state === "running") {
        statusHtml = `<span class="job-status-quiet is-running"><span class="job-status-dot is-running" aria-hidden="true"></span>running</span>`;
      } else if (job.state === "exited" && job.exit_code === 0) {
        statusHtml = `<span class="job-status-quiet is-ok"><span class="job-status-dot is-ok" aria-hidden="true"></span>exit 0</span>`;
      } else if (job.state === "exited") {
        statusHtml = `<span class="chip bad">exit ${escapeHtml(String(job.exit_code ?? "?"))}</span>`;
      } else if (job.state === "killed") {
        statusHtml = `<span class="chip warn">killed</span>`;
      } else if (job.state === "lost") {
        statusHtml = `<span class="chip bad">lost</span>`;
      } else {
        statusHtml = `<span class="job-status-quiet">${escapeHtml(job.state || "unknown")}</span>`;
      }
      const dur = formatDuration(job.started, job.ended);
      const startedClk = formatClock(job.started);
      const jobPreviewsHtml = renderInlinePreviewButtonsHtml(previews.filter((p) => p.job_id === job.id));
      return `
        <div class="inspector-job-card ${job.state === "running" ? "is-running" : ""}" data-job-id="${escapeHtml(job.id)}">
          <div class="inspector-job-top">
            <code class="inspector-job-cmd" title="${escapeHtml(cmd)}">${escapeHtml(shortCmd)}</code>
            ${statusHtml}
          </div>
          <div class="inspector-job-meta">
            <span><code>${escapeHtml(job.id)}</code>${startedClk ? ` · ${escapeHtml(startedClk)}` : ""}${dur ? ` · ${escapeHtml(dur)}` : ""}</span>
            <span class="inspector-job-actions">
              ${jobPreviewsHtml}
              <button type="button" class="ghost-btn compact-btn job-mini-btn" data-open-job-log="${escapeHtml(job.id)}">Log</button>
              ${
                job.state === "running"
                  ? `<button type="button" class="ghost-btn compact-btn job-mini-btn approval-deny-quiet" data-kill-job="${escapeHtml(job.id)}">Kill</button>`
                  : ""
              }
            </span>
          </div>
        </div>
      `;
    })
    .join("");

  const rightSummary =
    running.length > 0
      ? `${running.length} running`
      : previews.length > 0
      ? `${previews.length} port${previews.length === 1 ? "" : "s"}`
      : "";

  return `
    <div class="inspector-section" id="inspector-jobs-section">
      <div class="inspector-heading">
        <span>Background Jobs</span>
        ${rightSummary ? `<span class="inspector-meta-quiet is-accent">${escapeHtml(rightSummary)}</span>` : ""}
      </div>
      <div class="inspector-jobs-list">${unattachedHtml}${rowsHtml}</div>
    </div>
  `;
}

export function renderInspectorUsageHtml(active) {
  const u = active?.usage;
  if (!u || typeof u !== "object") return "";
  const cachePct = formatCachePct(u.cached_tokens, u.prompt_tokens);
  const byKind = u.by_kind && typeof u.by_kind === "object" ? u.by_kind : {};
  const kindOrder = USAGE_KIND_ORDER;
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
                const tip = USAGE_KIND_TITLES[k] || k;
                return `
                  <div class="inspector-usage-kind-row">
                    <span class="chip" title="${escapeHtml(tip)}">${escapeHtml(k)}</span>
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

  // 0. Context Window Inspector & Controls (replaces legacy "What agent remembers")
  const contextSectionHtml = `<div class="inspector-section" id="inspector-context-slot">${renderInspectorContextHtml(active, items, state)}</div>`;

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
              ? `<a href="${escapeHtml(act.href)}" class="activity-label">${escapeHtml(act.label)}</a>`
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

  const toolboxSectionHtml = renderInspectorToolboxHtml(active);
  const jobsSectionHtml = renderInspectorJobsHtml(active);
  const projectStateHtml = renderInspectorProjectStateHtml(active, state);
  const usageSectionHtml = renderInspectorUsageHtml(active);
  const sourcePath = sessionSourcePath(active, state?.sessions);
  const distinctSandboxPath = !isTin && place.path && sourcePath !== normalizeProjectPath(place.path) ? place.path : "";
  const peerCoordId = sessionPeerCoordinatorId(active);
  const peerCoord = peerCoordId ? (state?.sessions || []).find((x) => x && x.id === peerCoordId) : null;
  const peerRoleName = peerCoordId && typeof active.crew?.name === "string" ? active.crew.name.trim() : "";

  return `
    ${toolboxSectionHtml}

    ${jobsSectionHtml}

    ${projectStateHtml}

    ${contextSectionHtml}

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
        <span style="display:inline-flex;align-items:center;gap:6px;">
          ${active.archived ? `<span class="chip muted-chip">archived</span>` : ""}
          <span class="chip ${stateChipCls}">${escapeHtml(active.state || "idle")}</span>
        </span>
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
        ${
          peerCoordId
            ? `
              <div class="inspector-kv-row">
                <dt>Peer</dt>
                <dd><code>${escapeHtml(peerRoleName || "peer")}</code>${
                  peerCoord ? ` of <code>${escapeHtml(peerCoord.handle || peerCoord.id)}</code>` : ""
                }</dd>
              </div>
            `
            : ""
        }
        <div class="inspector-kv-row">
          <dt>Workspace</dt>
          <dd><code class="inspector-path-pill" title="${escapeHtml(sourcePath)}">${escapeHtml(sourcePath)}</code></dd>
        </div>
        ${
          distinctSandboxPath
            ? `
              <div class="inspector-kv-row">
                <dt>${isVmSession(active) ? "VM dir" : "Sandbox dir"}</dt>
                <dd><code class="inspector-path-pill" title="${escapeHtml(distinctSandboxPath)}">${escapeHtml(distinctSandboxPath)}</code></dd>
              </div>
            `
            : ""
        }
        <div class="inspector-kv-row">
          <dt>Placement</dt>
          <dd class="inspector-placement-dd">
            <span class="chip ${isTin ? "warn" : ""}" title="${escapeHtml(sourcePath)}">${escapeHtml(formatPlacementLabel(active))}</span>
            ${
              isTin && areSandboxesEnabled(state) && state?.me?.kind === "human" && active.state !== "ended"
                ? `<button type="button" class="secondary-btn compact-btn inspector-inline-btn" id="btn-switch-to-sandbox" ${active.state === "running" || getRunningJobs(active).length > 0 || isSessionSwitchingSandbox(active) ? "disabled" : ""} title="Switch this live session into an isolated sandbox copy">Work in a copy</button>`
                : ""
            }
          </dd>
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
          <dd class="inspector-grants-dd">
            <span class="inspector-grants-list">${grantsHtml}</span>
            ${
              state?.me?.kind === "human"
                ? `<button type="button" class="secondary-btn compact-btn" id="btn-manage-grants">+ Grant</button>`
                : ""
            }
          </dd>
        </div>
        <div class="inspector-kv-row">
          <dt>Items</dt>
          <dd>${items.length}</dd>
        </div>
      </dl>
      ${
        state?.me?.kind === "human"
          ? `
            <div class="inspector-session-actions">
              <button type="button" class="secondary-btn compact-btn" id="btn-inspector-toggle-archive" data-toggle-archive="${escapeHtml(active.id)}" data-archived="${active.archived ? "1" : "0"}">
                ${active.archived ? "Unarchive session" : "Archive session"}
              </button>
            </div>
          `
          : ""
      }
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

function renderComposerActionsHtml(active, state) {
  if (isSessionSwitchingSandbox(active)) {
    return `<button type="submit" class="primary-btn" id="btn-send" data-delivery="queue" disabled>Switching workspace…</button>`;
  }
  if (isSessionDiscarded(active) || isSessionSandboxOffLocked(active, state)) {
    return `<button type="submit" class="primary-btn" id="btn-send" data-delivery="queue" disabled>Send ↵</button>`;
  }
  if (active?.state === "running") {
    return `
      <button type="button" class="danger-btn" id="btn-interrupt" title="Stop current turn">Stop</button>
      <button type="button" class="secondary-btn" id="btn-queue" data-delivery="queue" title="Queue after the current turn (Enter)">Queue ↵</button>
      <button type="button" class="primary-btn" id="btn-steer" data-delivery="steer" title="Inject before the agent's next model call">Steer ⌘↵</button>
    `;
  }
  return `<button type="submit" class="primary-btn" id="btn-send" data-delivery="queue">Send ↵</button>`;
}

function composerPlaceholder(active, participantById, state) {
  if (isSessionSwitchingSandbox(active)) {
    return "Switching workspace…";
  }
  if (isSessionDiscarded(active)) {
    if (state?.me?.kind === "human" && active?.state !== "ended") {
      return "Sandbox discarded — click Continue in real folder to resume";
    }
    return "Sandbox discarded — create a new session to continue";
  }
  if (isSessionSandboxOffLocked(active, state)) {
    if (state?.me?.kind === "human" && active?.state !== "ended") {
      return "Sandboxes are turned off on this server — switch to real folder to continue";
    }
    return "Sandboxes are turned off on this server — view diff/history or discard this sandbox";
  }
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

  // Background job log modal buttons
  root.querySelectorAll?.("[data-open-job-log]").forEach((btn) => {
    if (btn._ligandJobLogWired) return;
    btn._ligandJobLogWired = true;
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      if (!active) return;
      const jobId = btn.getAttribute("data-open-job-log");
      if (!jobId) return;
      openJobLogModal(ctx, container, active, jobId);
    });
  });

  // Background job inline Kill buttons
  root.querySelectorAll?.("[data-kill-job]").forEach((btn) => {
    if (btn._ligandJobKillWired) return;
    btn._ligandJobKillWired = true;
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      if (!active) return;
      const jobId = btn.getAttribute("data-kill-job");
      if (!jobId) return;
      btn.disabled = true;
      try {
        const res = await api.killSessionJob(active.id, jobId);
        if (res?.job && Array.isArray(active.jobs)) {
          const idx = active.jobs.findIndex((j) => j.id === jobId);
          if (idx >= 0) active.jobs[idx] = res.job;
        }
        patchHarnessStream(container, ctx, { kind: "session.updated", session: active, patch: { jobs: active.jobs } });
      } catch (err) {
        window.alert(`Could not kill job ${jobId}: ${err.message}`);
        btn.disabled = false;
      }
    });
  });

  // Sandbox dev-server preview ticket buttons (`Open :5173 ↗`)
  wirePreviewButtons(root, ctx, active);

  // Wire side-by-side recall reader & message pin buttons in stream/inspector subtrees
  wireStreamContextControls(root, container, ctx, active);
}

function wirePreviewButtons(root, ctx, active) {
  root?.querySelectorAll?.("[data-open-preview-port]").forEach((btn) => {
    if (btn._ligandPreviewWired) return;
    btn._ligandPreviewWired = true;
    btn.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      if (!active) return;
      const port = Number(btn.getAttribute("data-open-preview-port"));
      if (!Number.isInteger(port) || port < 1 || port > 65535) return;
      openSessionPreviewPort(ctx, active, port);
    });
  });
}

function syncStreamJobPreviewLinks(container, ctx, active) {
  if (!container || !active) return;
  container.querySelectorAll?.("[data-call-previews-slot]").forEach((slot) => {
    const callId = slot.getAttribute("data-call-previews-slot") || "";
    slot.innerHTML = renderInlinePreviewButtonsHtml(getPreviewsForCallId(active, callId));
    wirePreviewButtons(slot, ctx, active);
  });
  container.querySelectorAll?.("[data-job-previews-slot]").forEach((slot) => {
    const jobId = slot.getAttribute("data-job-previews-slot") || "";
    slot.innerHTML = renderInlinePreviewButtonsHtml(getPreviewsForJobId(active, jobId));
    wirePreviewButtons(slot, ctx, active);
  });
}

export function buildRebasePromptText({ targetBranch = "main", conflicts = "", workspace = "worktree" } = {}) {
  if (workspace === "overlay") {
    return `The canonical folder changed in${conflicts ? `: ${conflicts}` : " conflicting files"}. Please inspect those files and reconcile the sandbox overlay so we can merge cleanly.`;
  }
  const branch = targetBranch || "main";
  return `Please commit any uncommitted changes in this sandbox, run \`git fetch origin\`, rebase onto \`origin/${branch}\`, and resolve the merge conflicts${
    conflicts ? ` in: ${conflicts}` : ""
  }.`;
}

// Put a ready-made request into the composer. Text the user already typed is kept below it, never replaced, and a
// read-only session (no composer) is left alone so the request can't surface later in another session.
export function autoResizeTextarea(ta, maxPx = 360) {
  if (!ta || !ta.style) return;
  ta.style.height = "auto";
  const sh = Number(ta.scrollHeight) || 0;
  if (sh <= 0) {
    ta.style.height = "";
    ta.style.overflowY = "";
    return;
  }
  const winH = typeof window !== "undefined" ? Number(window.innerHeight) || 0 : 0;
  const cap = winH > 0 ? Math.max(140, Math.min(maxPx, Math.floor(winH * 0.45))) : maxPx;
  const next = Math.min(sh, cap);
  ta.style.height = `${next}px`;
  ta.style.overflowY = sh > cap ? "auto" : "hidden";
}

export function prefillComposer(container, ctx, promptText) {
  const { state, closeModal } = ctx;
  closeModal?.();
  const active = (state.sessions || []).find((s) => s.id === state.activeSessionId) || null;
  if (active && isSessionReadOnly(active, state)) return;
  const ta = container?.querySelector("#composer-input");
  const typed = String((ta ? ta.value : state.composerDraft) || "");
  const next = !typed.trim() ? promptText : typed.includes(promptText) ? typed : `${promptText}\n\n${typed}`;
  state.composerDraft = next;
  state.pendingInputClientId = null;
  if (ta && !ta.disabled) {
    ta.value = next;
    autoResizeTextarea(ta);
    ta.focus();
    const caret = next.startsWith(promptText) ? promptText.length : next.length;
    try {
      ta.setSelectionRange(caret, caret);
    } catch (_) {}
  }
}

function populateRebasePrompt(container, ctx, opts = {}) {
  prefillComposer(container, ctx, buildRebasePromptText(opts));
}

function wireHeaderDynamicChips(container, ctx, active) {
  const { state } = ctx;
  const openInspectorJobs = () => {
    if (!state.inspectorOpen) {
      state.inspectorOpen = true;
      ctx.setInspectorOpen?.(true);
      container.querySelector(".harness-layout")?.classList.remove("inspector-collapsed");
      container.querySelector("#harness-inspector")?.classList.remove("hidden");
      const toggleBtn = container.querySelector("#btn-toggle-inspector");
      toggleBtn?.classList.add("active-toggle");
      toggleBtn?.setAttribute("aria-pressed", "true");
    }
    const sec = container.querySelector("#inspector-jobs-section");
    if (sec && typeof sec.scrollIntoView === "function") {
      sec.scrollIntoView({ behavior: "smooth", block: "nearest" });
    } else {
      const firstRunning = getRunningJobs(active)[0];
      if (firstRunning && active) openJobLogModal(ctx, container, active, firstRunning.id);
    }
  };
  const jobsBtn = container?.querySelector("#btn-header-jobs");
  if (jobsBtn && !jobsBtn._ligandWired) {
    jobsBtn._ligandWired = true;
    jobsBtn.addEventListener("click", openInspectorJobs);
  }
  container?.querySelectorAll?.("[data-open-previews-inspector]").forEach((btn) => {
    if (btn._ligandWired) return;
    btn._ligandWired = true;
    btn.addEventListener("click", openInspectorJobs);
  });
  wirePreviewButtons(container?.querySelector("#header-jobs-slot"), ctx, active);
}

function updatePendingMergesDom(container, ctx, active) {
  const slot = container?.querySelector("#pending-merges-slot");
  if (!slot) return;
  slot.innerHTML = renderPendingMergesHtml(ctx.state, active);
  wireSidebarEvents(container, ctx);
}

export function buildInProgressPromptText(op = "rebase") {
  const name = String(op || "git operation").trim();
  return `Git has an unfinished \`${name}\` in progress in this sandbox. Please finish or abort the \`${name}\` cleanly so we can merge.`;
}

function populateInProgressPrompt(container, ctx, op = "rebase") {
  prefillComposer(container, ctx, buildInProgressPromptText(op));
}

export function buildAvoidOverwritePromptText(pathsStr = "") {
  const list = String(pathsStr || "").trim();
  return `Merging this sandbox would overwrite untracked or git-ignored file(s) in the canonical checkout${
    list ? ` (${list})` : ""
  }. Please leave those path(s) untouched in the sandbox so we can merge safely.`;
}

function populateAvoidOverwritePrompt(container, ctx, pathsStr = "") {
  prefillComposer(container, ctx, buildAvoidOverwritePromptText(pathsStr));
}

export function formatArchiveToastMessage(session) {
  const title = session?.title || session?.id || "session";
  const hasUnmerged = Boolean(
    session?.workspace_status?.pending && session?.workspace_status?.state !== "discarded"
  );
  if (hasUnmerged) {
    return `Archived '${title}' — unmerged changes remain in Pending Merges.`;
  }
  return `Archived '${title}'.`;
}

function applySessionUpdateToState(state, updated) {
  if (!state || !updated?.id) return updated;
  const idx = (state.sessions || []).findIndex((s) => s.id === updated.id);
  if (idx >= 0) {
    Object.assign(state.sessions[idx], updated);
    if (Object.prototype.hasOwnProperty.call(updated, "workspace_status")) {
      state.sessions[idx].workspace_status = updated.workspace_status;
    }
    if (Object.prototype.hasOwnProperty.call(updated, "sandbox_switch")) {
      state.sessions[idx].sandbox_switch = updated.sandbox_switch;
    }
    if (Object.prototype.hasOwnProperty.call(updated, "archived")) {
      state.sessions[idx].archived = updated.archived;
    }
    return state.sessions[idx];
  }
  return updated;
}

export async function toggleSessionArchive(container, ctx, sessionId, archived) {
  const { state, api } = ctx;
  const target = (state.sessions || []).find((s) => s.id === sessionId);
  if (!target) return null;
  const updated = await api.updateSession(sessionId, { archived: Boolean(archived) });
  const merged = applySessionUpdateToState(state, updated || { id: sessionId, archived: archived ? { by: state.me?.id, at: new Date().toISOString() } : null });
  const active = (state.sessions || []).find((s) => s.id === state.activeSessionId) || state.sessions?.[0] || null;
  const groupsSlot = container?.querySelector("#project-groups-slot");
  if (groupsSlot) {
    groupsSlot.innerHTML =
      renderSidebarGroupsHtml(state, active) ||
      `<div style="padding:16px 10px;color:var(--muted);font-size:13px;">No projects yet. Click <strong>+ Folder…</strong> to pick one.</div>`;
    wireSidebarEvents(container, ctx);
  }
  if (active && active.id === sessionId && container) {
    updateInspectorDom(container, ctx, active, state.itemsBySession?.get(active.id) || []);
  }
  if (archived) {
    ctx.showToast?.({
      message: formatArchiveToastMessage(merged),
      actionLabel: "Undo",
      onAction: async () => {
        try {
          await toggleSessionArchive(container, ctx, sessionId, false);
        } catch (err) {
          if (typeof window !== "undefined") window.alert(`Unarchive failed: ${err.message}`);
        }
      },
    });
  }
  return merged;
}

function openCanonicalDirtyModal(
  container,
  ctx,
  session,
  err,
  { afterOff = false, allowProcesses = false } = {}
) {
  const { openModal, closeModal } = ctx;
  const files = Array.isArray(err?.details?.files)
    ? err.details.files
    : Array.isArray(err?.files)
    ? err.files
    : [];
  const count = Number(err?.details?.count ?? err?.count ?? files.length ?? 0);
  const previewFiles = files.slice(0, 20);
  const moreCount = Math.max(0, count - previewFiles.length);
  const filesListHtml = previewFiles.length
    ? `
      <ul class="switch-dirty-list">
        ${previewFiles.map((f) => `<li><code>${escapeHtml(String(f))}</code></li>`).join("")}
        ${moreCount > 0 ? `<li class="muted">…and ${moreCount} more file${moreCount === 1 ? "" : "s"}</li>` : ""}
      </ul>
    `
    : "";
  const title = afterOff
    ? "Now in Real Folder — Uncommitted Changes"
    : "Uncommitted Changes in Real Folder";
  const introHtml = afterOff
    ? `
      <div class="notice-row warn">
        <span>⚠ The previous sandbox was discarded — this session is now working in the <strong>real folder</strong>.</span>
      </div>
      <p class="switch-modal-copy">
        The real repo has <strong>${count || "uncommitted"}</strong> uncommitted change${count === 1 ? "" : "s"}. A new sandbox copy starts from the last commit (<code>HEAD</code>) and will not include them.
      </p>
    `
    : `
      <p class="switch-modal-copy">
        The real repo has <strong>${count || "uncommitted"}</strong> uncommitted change${count === 1 ? "" : "s"}. Starting a sandbox copy clones from the last commit and will not include them (they stay untouched in the real folder).
      </p>
    `;
  const confirmLabel = afterOff ? "Start copy from HEAD anyway" : "Start copy from last commit anyway";
  const cancelLabel = afterOff ? "Stay in real folder" : "Cancel";

  openModal?.(
    title,
    `
      <div class="switch-modal-body">
        ${introHtml}
        ${filesListHtml}
        <div id="switch-dirty-err" class="notice-row warn hidden"></div>
        <div class="switch-modal-actions">
          <button type="button" class="secondary-btn" id="switch-dirty-cancel">${escapeHtml(cancelLabel)}</button>
          <button type="button" class="primary-btn" id="switch-dirty-confirm">${escapeHtml(confirmLabel)}</button>
        </div>
      </div>
    `
  );
  if (typeof document === "undefined") return;
  document.querySelector("#switch-dirty-cancel")?.addEventListener("click", () => closeModal?.());
  document.querySelector("#switch-dirty-confirm")?.addEventListener("click", async () => {
    const btn = document.querySelector("#switch-dirty-confirm");
    if (btn) btn.disabled = true;
    try {
      const next = await switchActiveSessionSandbox(container, ctx, session, {
        on: true,
        allowDirty: true,
        allowProcesses,
        afterOff,
      });
      if (!next?.cancelled) closeModal?.();
    } catch (e) {
      const errEl = document.querySelector("#switch-dirty-err");
      if (errEl) {
        errEl.textContent = e?.message || "Failed to start sandbox copy";
        errEl.classList.remove("hidden");
      }
      if (btn) btn.disabled = false;
    }
  });
}

function openRunningProcessesModal(
  container,
  ctx,
  session,
  err,
  { afterOff = false, allowDirty = false } = {}
) {
  const { openModal, closeModal } = ctx;
  const procs = Array.isArray(err?.details?.processes)
    ? err.details.processes
    : Array.isArray(err?.processes)
    ? err.processes
    : [];
  const previewProcs = procs.slice(0, 20);
  const moreCount = Math.max(0, procs.length - previewProcs.length);
  const procListHtml = previewProcs.length
    ? `
      <ul class="switch-dirty-list">
        ${previewProcs
          .map((p) => {
            const pid = p?.pid != null ? `PID ${escapeHtml(String(p.pid))}: ` : "";
            const cmd = escapeHtml(String(p?.cmd || p || "process"));
            return `<li><code>${pid}${cmd}</code></li>`;
          })
          .join("")}
        ${moreCount > 0 ? `<li class="muted">…and ${moreCount} more process${moreCount === 1 ? "" : "es"}</li>` : ""}
      </ul>
    `
    : "";
  const title = afterOff
    ? "Now in Real Folder — Processes Still Running"
    : "Processes Still Running Outside Sandbox";
  const introHtml = afterOff
    ? `
      <div class="notice-row warn">
        <span>⚠ The previous sandbox was discarded — this session is now working in the <strong>real folder</strong>.</span>
      </div>
      <p class="switch-modal-copy">
        Process${procs.length === 1 ? "" : "es"} started earlier outside the sandbox ${procs.length === 1 ? "is" : "are"} still running and could keep modifying the real folder while you work in a copy.
      </p>
    `
    : `
      <p class="switch-modal-copy">
        Process${procs.length === 1 ? "" : "es"} started earlier outside the sandbox ${procs.length === 1 ? "is" : "are"} still running (for example a dev server or watcher) and could keep changing the real folder.
      </p>
    `;
  const cancelLabel = afterOff ? "Stay in real folder" : "Cancel";

  openModal?.(
    title,
    `
      <div class="switch-modal-body">
        ${introHtml}
        ${procListHtml}
        <div id="switch-procs-err" class="notice-row warn hidden"></div>
        <div class="switch-modal-actions">
          <button type="button" class="secondary-btn" id="switch-procs-cancel">${escapeHtml(cancelLabel)}</button>
          <button type="button" class="primary-btn" id="switch-procs-confirm">Start sandbox copy anyway</button>
        </div>
      </div>
    `
  );
  if (typeof document === "undefined") return;
  document.querySelector("#switch-procs-cancel")?.addEventListener("click", () => closeModal?.());
  document.querySelector("#switch-procs-confirm")?.addEventListener("click", async () => {
    const btn = document.querySelector("#switch-procs-confirm");
    if (btn) btn.disabled = true;
    try {
      const next = await switchActiveSessionSandbox(container, ctx, session, {
        on: true,
        allowDirty,
        allowProcesses: true,
        afterOff,
      });
      if (!next?.cancelled) closeModal?.();
    } catch (e) {
      const errEl = document.querySelector("#switch-procs-err");
      if (errEl) {
        errEl.textContent = e?.message || "Failed to start sandbox copy";
        errEl.classList.remove("hidden");
      }
      if (btn) btn.disabled = false;
    }
  });
}

export function openLiveSandboxDiscardModal(container, ctx, session, { reasonText = "" } = {}) {
  const { state, openModal, closeModal } = ctx;
  const ws = session?.workspace_status || {};
  const sbEnabled = areSandboxesEnabled(state);
  const lostParts = summarizeLostCategories(ws?.lost_on_discard, { maxNames: 6 });
  const confirmText = buildDiscardConfirmText(ws);
  const hasPending = Boolean(ws?.pending);
  const lostHtml = lostParts.length
    ? `
      <div class="notice-row warn">
        <div>
          <strong>⚠ Permanently deleted if you throw away this sandbox:</strong>
          <ul class="switch-dirty-list" style="margin-top:6px;">
            ${lostParts.map((p) => `<li>${escapeHtml(p)}</li>`).join("")}
          </ul>
        </div>
      </div>
    `
    : "";

  openModal?.(
    "Unmerged Sandbox Changes",
    `
      <div class="switch-modal-body">
        ${reasonText ? `<div class="notice-row warn"><span>⚠ ${escapeHtml(reasonText)}</span></div>` : ""}
        <p class="switch-modal-copy">
          This live session has unmerged work in its sandbox. Tracked, uncommitted, and untracked files are kept safely under <code>refs/ligand-discarded/</code> (or moved to trash for overlays), while ignored files, edited submodules, stashes, and unmerged branch commits are deleted.
        </p>
        ${lostHtml}
        <details class="sandbox-notice-model-details">
          <summary>Full discard details</summary>
          <div class="sandbox-notice-model-text">${escapeHtml(confirmText)}</div>
        </details>
        <div id="live-discard-err" class="notice-row warn hidden"></div>
        <div class="switch-modal-actions switch-modal-actions-stack">
          ${hasPending ? `<button type="button" class="secondary-btn" id="live-discard-review">Review &amp; merge first…</button>` : ""}
          ${sbEnabled ? `<button type="button" class="primary-btn" id="live-discard-fresh">Throw away &amp; start a fresh copy</button>` : ""}
          <button type="button" class="danger-btn" id="live-discard-real">Throw away &amp; work in real folder</button>
          <button type="button" class="ghost-btn" id="live-discard-cancel">Cancel</button>
        </div>
      </div>
    `
  );
  if (typeof document === "undefined") return;
  const setAllDisabled = (disabled) => {
    ["#live-discard-review", "#live-discard-fresh", "#live-discard-real", "#live-discard-cancel"].forEach((sel) => {
      const el = document.querySelector(sel);
      if (el) el.disabled = disabled;
    });
  };
  const showModalErr = (msg) => {
    const errEl = document.querySelector("#live-discard-err");
    if (errEl) {
      errEl.textContent = msg;
      errEl.classList.remove("hidden");
    }
  };
  document.querySelector("#live-discard-cancel")?.addEventListener("click", () => closeModal?.());
  document.querySelector("#live-discard-review")?.addEventListener("click", () => {
    closeModal?.();
    openDiffReviewModal(ctx, container, session);
  });
  document.querySelector("#live-discard-fresh")?.addEventListener("click", async () => {
    setAllDisabled(true);
    try {
      await switchActiveSessionSandbox(container, ctx, session, { freshCopy: true });
    } catch (e) {
      showModalErr(e?.message || "Failed to start a fresh copy");
      setAllDisabled(false);
    }
  });
  document.querySelector("#live-discard-real")?.addEventListener("click", async () => {
    setAllDisabled(true);
    try {
      await switchActiveSessionSandbox(container, ctx, session, { on: false, discard: true });
      closeModal?.();
    } catch (e) {
      showModalErr(e?.message || "Failed to switch to real folder");
      setAllDisabled(false);
    }
  });
}

export async function switchActiveSessionSandbox(
  container,
  ctx,
  session,
  { on, allowDirty = false, allowProcesses = false, afterOff = false, discard = false, freshCopy = false, confirmUnmerged = false } = {}
) {
  const { state, api, refreshSession, syncPendingMerges, closeModal, openModal } = ctx;
  if (!session?.id) return null;

  const askAboutUnmergedWork = (err) => {
    const ws = err.workspace_status || err.details?.workspace_status;
    if (ws) {
      session.workspace_status = ws;
      applySessionUpdateToState(state, { id: session.id, workspace_status: ws });
    }
    openLiveSandboxDiscardModal(container, ctx, session, { reasonText: err.message });
    return { cancelled: true, reason: "unmerged" };
  };

  if (freshCopy) {
    let offRes;
    try {
      // From a copy shown as clean (`confirmUnmerged`), let the server re-check first: its answer is computed right
      // then, so work that appeared since is asked about instead of thrown away.
      offRes = await api.switchSessionSandbox(session.id, confirmUnmerged ? { on: false } : { on: false, discard: true });
    } catch (err) {
      if (!confirmUnmerged || err?.status !== 409 || err?.reason !== "unmerged") throw err;
      return askAboutUnmergedWork(err);
    }
    if (offRes?.session) {
      applySessionUpdateToState(state, offRes.session);
      Object.assign(session, offRes.session);
    }
    await syncPendingMerges?.();
    try {
      const onPayload = { on: true };
      if (allowDirty) onPayload.allow_dirty = true;
      if (allowProcesses) onPayload.allow_processes = true;
      const onRes = await api.switchSessionSandbox(session.id, onPayload);
      if (onRes?.session) {
        applySessionUpdateToState(state, onRes.session);
        Object.assign(session, onRes.session);
      }
      closeModal?.();
      await syncPendingMerges?.();
      await refreshSession?.(session.id);
      ctx.showToast?.({ message: "Discarded previous sandbox and started a fresh copy." });
      return onRes;
    } catch (onErr) {
      await refreshSession?.(session.id);
      if (onErr?.status === 409 && onErr?.reason === "canonical_dirty") {
        openCanonicalDirtyModal(container, ctx, session, onErr, { afterOff: true, allowProcesses });
        return { switchedOff: true, pendingCanonicalDirty: true, cancelled: true, reason: "canonical_dirty" };
      }
      if (onErr?.status === 409 && onErr?.reason === "processes") {
        openRunningProcessesModal(container, ctx, session, onErr, { afterOff: true, allowDirty });
        return { switchedOff: true, pendingProcesses: true, cancelled: true, reason: "processes" };
      }
      if (openModal) {
        openModal(
          "Now in Real Folder",
          `
            <div class="switch-modal-body">
              <div class="notice-row warn">
                <span>⚠ The previous sandbox was discarded and this session is now working in the <strong>real folder</strong>, but starting a fresh copy failed: ${escapeHtml(onErr?.message || "unknown error")}</span>
              </div>
              <div class="switch-modal-actions">
                <button type="button" class="primary-btn" id="switch-after-off-ok">OK</button>
              </div>
            </div>
          `
        );
        if (typeof document !== "undefined") {
          document.querySelector("#switch-after-off-ok")?.addEventListener("click", () => closeModal?.());
        }
      }
      return { switchedOff: true, error: onErr };
    }
  }

  if (on === true) {
    try {
      const payload = { on: true };
      if (allowDirty) payload.allow_dirty = true;
      if (allowProcesses) payload.allow_processes = true;
      const res = await api.switchSessionSandbox(session.id, payload);
      if (res?.session) {
        applySessionUpdateToState(state, res.session);
        Object.assign(session, res.session);
      }
      await syncPendingMerges?.();
      await refreshSession?.(session.id);
      return res;
    } catch (err) {
      if (err?.status === 409 && err?.reason === "canonical_dirty") {
        openCanonicalDirtyModal(container, ctx, session, err, { afterOff, allowProcesses });
        return { cancelled: true, reason: "canonical_dirty" };
      }
      if (err?.status === 409 && err?.reason === "processes") {
        openRunningProcessesModal(container, ctx, session, err, { afterOff, allowDirty });
        return { cancelled: true, reason: "processes" };
      }
      throw err;
    }
  }

  // on === false
  try {
    const payload = discard ? { on: false, discard: true } : { on: false };
    const res = await api.switchSessionSandbox(session.id, payload);
    if (res?.session) {
      applySessionUpdateToState(state, res.session);
      Object.assign(session, res.session);
    }
    await syncPendingMerges?.();
    await refreshSession?.(session.id);
    return res;
  } catch (err) {
    if (err?.status === 409 && err?.reason === "unmerged") {
      return askAboutUnmergedWork(err);
    }
    throw err;
  }
}

function wireWorkspaceBar(container, ctx, active) {
  const slot = container?.querySelector("#workspace-bar-slot");
  if (!slot || !active) return;
  const { api, refreshSession, syncPendingMerges } = ctx;

  slot.querySelector("#btn-revive-in-folder")?.addEventListener("click", async () => {
    const btn = slot.querySelector("#btn-revive-in-folder");
    const errEl = slot.querySelector("#ws-action-error");
    if (btn) btn.disabled = true;
    errEl?.classList.add("hidden");
    try {
      await switchActiveSessionSandbox(container, ctx, active, { on: false });
    } catch (err) {
      if (errEl) {
        errEl.innerHTML = `<span class="workspace-blocker-text">⚠ Could not continue in real folder: ${escapeHtml(err.message)}</span>`;
        errEl.classList.remove("hidden");
      } else if (typeof window !== "undefined") {
        window.alert(`Could not continue in real folder: ${err.message}`);
      }
      if (btn) btn.disabled = false;
    }
  });

  slot.querySelector("#btn-switch-to-folder")?.addEventListener("click", async () => {
    const btn = slot.querySelector("#btn-switch-to-folder");
    const errEl = slot.querySelector("#ws-action-error");
    if (btn) btn.disabled = true;
    errEl?.classList.add("hidden");
    try {
      await switchActiveSessionSandbox(container, ctx, active, { on: false });
    } catch (err) {
      if (errEl) {
        errEl.innerHTML = `<span class="workspace-blocker-text">⚠ Could not switch to real folder: ${escapeHtml(err.message)}</span>`;
        errEl.classList.remove("hidden");
      } else if (typeof window !== "undefined") {
        window.alert(`Switch failed: ${err.message}`);
      }
    } finally {
      const curBtn = slot.querySelector("#btn-switch-to-folder");
      if (curBtn) curBtn.disabled = false;
    }
  });

  slot.querySelector("#btn-review-diff")?.addEventListener("click", () => {
    openDiffReviewModal(ctx, container, active);
  });

  slot.querySelector("#btn-ask-rebase")?.addEventListener("click", (e) => {
    const btn = e.currentTarget;
    populateRebasePrompt(container, ctx, {
      targetBranch: btn.getAttribute("data-rebase-target") || "main",
      conflicts: btn.getAttribute("data-rebase-conflicts") || "",
      workspace: btn.getAttribute("data-rebase-ws") || "worktree",
    });
  });

  slot.querySelector("#btn-ask-avoid-overwrite")?.addEventListener("click", (e) => {
    const paths = e.currentTarget.getAttribute("data-overwrite-paths") || "";
    populateAvoidOverwritePrompt(container, ctx, paths);
  });

  slot.querySelector("#btn-ask-finish-op")?.addEventListener("click", (e) => {
    const op = e.currentTarget.getAttribute("data-git-op") || "rebase";
    populateInProgressPrompt(container, ctx, op);
  });

  slot.querySelector("#btn-merge-ws")?.addEventListener("click", async () => {
    const btn = slot.querySelector("#btn-merge-ws");
    const errEl = slot.querySelector("#ws-action-error");
    if (btn) btn.disabled = true;
    errEl?.classList.add("hidden");
    try {
      const fingerprint = await resolveMergeFingerprint(api, active);
      if (!fingerprint) {
        throw Object.assign(new Error("no reviewable changes (the workspace has no fingerprint); open Review Diff"), {
          reason: "changed_since_review",
        });
      }
      const res = await api.mergeSession(active.id, { fingerprint });
      if (res?.workspace_status) active.workspace_status = res.workspace_status;
      await syncPendingMerges?.();
      await refreshSession(active.id);
    } catch (err) {
      if (err?.workspace_status) {
        active.workspace_status = err.workspace_status;
        ctx.updateMergeBadges?.();
        slot.innerHTML = renderWorkspaceBarHtml(active, ctx.state);
        wireWorkspaceBar(container, ctx, active);
        updatePendingMergesDom(container, ctx, active);
      }
      if (err?.reason === "changed_since_review") {
        openDiffReviewModal(ctx, container, active, {
          notice: "Sandbox or target branch changed since last check — review the updated diff before merging.",
        });
      } else if (err?.reason === "diff_truncated") {
        openDiffReviewModal(ctx, container, active, {
          notice: "Diff exceeded 2 MB and was truncated — confirm below only after reviewing the sandbox another way.",
        });
      }
      const errTarget = slot.querySelector("#ws-action-error");
      if (errTarget) {
        const conflicts = Array.isArray(err?.conflicts) ? err.conflicts : [];
        const overwritePaths = Array.isArray(err?.would_overwrite) ? err.would_overwrite : [];
        const isConflict = err?.reason === "conflict" || conflicts.length > 0;
        const isInProgress = err?.reason === "in_progress" || Boolean(active.workspace_status?.in_progress);
        const inProgOp = active.workspace_status?.in_progress || "rebase";
        const isOverwrite = err?.reason === "would_overwrite" || overwritePaths.length > 0;
        const isChanged = err?.reason === "changed_since_review";
        const isTruncated = err?.reason === "diff_truncated";
        const targetBr = active.workspace_status?.target_branch || "main";
        const wsKind = active.workspace_status?.workspace || active.placement?.workspace || "worktree";
        const owExtra =
          isOverwrite && overwritePaths.length && !String(err?.message || "").includes(overwritePaths[0])
            ? ` (${overwritePaths.slice(0, 8).join(", ")})`
            : "";
        errTarget.innerHTML = `
          <span class="workspace-blocker-text">⚠ Merge refused${err?.reason ? ` (${escapeHtml(err.reason)})` : ""}: ${escapeHtml((err?.message || "Merge failed") + owExtra)}</span>
          ${
            isChanged || isTruncated
              ? `<button type="button" class="secondary-btn compact-btn" id="btn-review-updated-diff">${isTruncated ? "Review truncated diff…" : "Review updated diff"}</button>`
              : isInProgress
              ? `<button type="button" class="secondary-btn compact-btn" id="btn-ask-inprog-err">Ask agent to finish ${escapeHtml(inProgOp)}</button>`
              : isConflict
              ? `<button type="button" class="secondary-btn compact-btn" id="btn-ask-rebase-err">Ask agent to rebase</button>`
              : isOverwrite
              ? `<button type="button" class="secondary-btn compact-btn" id="btn-ask-overwrite-err">Ask agent to avoid paths</button>`
              : ""
          }
        `;
        errTarget.classList.remove("hidden");
        errTarget.querySelector("#btn-review-updated-diff")?.addEventListener("click", () => {
          openDiffReviewModal(ctx, container, active);
        });
        errTarget.querySelector("#btn-ask-inprog-err")?.addEventListener("click", () => {
          populateInProgressPrompt(container, ctx, inProgOp);
        });
        errTarget.querySelector("#btn-ask-rebase-err")?.addEventListener("click", () => {
          populateRebasePrompt(container, ctx, {
            targetBranch: targetBr,
            conflicts: conflicts.join(", "),
            workspace: wsKind,
          });
        });
        errTarget.querySelector("#btn-ask-overwrite-err")?.addEventListener("click", () => {
          populateAvoidOverwritePrompt(container, ctx, overwritePaths.slice(0, 12).join(", "));
        });
      } else {
        window.alert(`Merge failed: ${err.message}`);
      }
      const curBtn = slot.querySelector("#btn-merge-ws");
      if (curBtn) curBtn.disabled = false;
    }
  });

  slot.querySelector("#btn-discard-ws")?.addEventListener("click", async () => {
    if (active.state !== "ended" && ctx.state?.me?.kind === "human") {
      openLiveSandboxDiscardModal(container, ctx, active);
      return;
    }
    if (!window.confirm(buildDiscardConfirmText(active.workspace_status))) {
      return;
    }
    const btn = slot.querySelector("#btn-discard-ws");
    if (btn) btn.disabled = true;
    try {
      const res = await api.discardSession(active.id);
      if (res?.workspace_status) active.workspace_status = res.workspace_status;
      await syncPendingMerges?.();
      await refreshSession(active.id);
    } catch (err) {
      window.alert(`Discard failed: ${err.message}`);
      if (btn) btn.disabled = false;
    }
  });
}

function isModalLayerOpen() {
  if (typeof document === "undefined") return false;
  const backdrop = document.getElementById?.("modal-backdrop");
  return Boolean(backdrop && !backdrop.classList.contains("hidden"));
}

// Keep the popover inside .harness-main, which clips it: slide it left when the pill sits too far right, and let it
// scroll when it would run past the bottom.
function positionLocationPopover(container) {
  const pop = container?.querySelector?.("#location-pill-popover");
  const main = container?.querySelector?.(".harness-main");
  if (!pop || !main || typeof pop.getBoundingClientRect !== "function" || pop.classList.contains("hidden")) return;
  pop.style.marginLeft = "";
  pop.style.maxHeight = "";
  const box = main.getBoundingClientRect();
  const rect = pop.getBoundingClientRect();
  if (!box.width || !rect.width) return;
  const gap = 10;
  const shift = Math.min(rect.right - (box.right - gap), rect.left - (box.left + gap));
  if (shift > 0) pop.style.marginLeft = `${-Math.ceil(shift)}px`;
  pop.style.maxHeight = `${Math.max(140, Math.floor(box.bottom - rect.top - gap))}px`;
}

function closeLocationPopover(container, state) {
  if (!state) return;
  state.locationPopoverOpen = false;
  state.locationThrowAwayExpanded = false;
  state.locationPopoverError = null;
  const pop = container?.querySelector?.("#location-pill-popover");
  if (pop) pop.classList.add("hidden");
  const pill = container?.querySelector?.("#btn-location-pill");
  if (pill) {
    pill.classList.remove("is-open");
    pill.setAttribute("aria-expanded", "false");
  }
}

function wireLocationPopoverContents(container, ctx, active) {
  const pop = container?.querySelector?.("#location-pill-popover");
  if (!pop || !active) return;
  const { state, api, refreshSession, syncPendingMerges } = ctx;

  // Live `session.updated` events replace the popover's DOM while a request is in flight, so the message lives in
  // state and goes to whatever popover is on screen now, not to the (possibly detached) one that was clicked.
  const showPopError = (msg) => {
    const livePop = container.querySelector("#location-pill-popover");
    if (!state.locationPopoverOpen || state.activeSessionId !== active.id || !livePop) {
      if (typeof window !== "undefined") window.alert(msg);
      return;
    }
    state.locationPopoverError = { sessionId: active.id, message: msg };
    const current = (state.sessions || []).find((s) => s.id === active.id) || active;
    updateLocationPillAndPopoverDom(container, ctx, current);
  };

  pop.querySelector("#btn-toggle-throw-away")?.addEventListener("click", (e) => {
    e.stopPropagation();
    state.locationThrowAwayExpanded = !state.locationThrowAwayExpanded;
    pop.innerHTML = renderLocationPopoverHtml(active, state);
    wireLocationPopoverContents(container, ctx, active);
    positionLocationPopover(container);
    pop.querySelector("#btn-toggle-throw-away")?.focus?.();
  });

  pop.querySelector("#loc-btn-review-merge")?.addEventListener("click", () => {
    closeLocationPopover(container, state);
    openDiffReviewModal(ctx, container, active);
  });

  pop.querySelector("#loc-btn-ask-rebase")?.addEventListener("click", (e) => {
    const btn = e.currentTarget;
    closeLocationPopover(container, state);
    populateRebasePrompt(container, ctx, {
      targetBranch: btn.getAttribute("data-rebase-target") || "main",
      conflicts: btn.getAttribute("data-rebase-conflicts") || "",
      workspace: btn.getAttribute("data-rebase-ws") || "worktree",
    });
  });

  pop.querySelector("#loc-btn-ask-avoid-overwrite")?.addEventListener("click", (e) => {
    const paths = e.currentTarget.getAttribute("data-overwrite-paths") || "";
    closeLocationPopover(container, state);
    populateAvoidOverwritePrompt(container, ctx, paths);
  });

  pop.querySelector("#loc-btn-ask-finish-op")?.addEventListener("click", (e) => {
    const op = e.currentTarget.getAttribute("data-git-op") || "rebase";
    closeLocationPopover(container, state);
    populateInProgressPrompt(container, ctx, op);
  });

  pop.querySelector("#loc-btn-copy-recover")?.addEventListener("click", (e) => copyRecoverCommand(ctx, e.currentTarget, active));

  const runSwitchAction = async (btn, opts, failPrefix) => {
    if (btn) btn.disabled = true;
    state.locationPopoverError = null;
    pop.querySelector("#loc-pop-error")?.classList.add("hidden");
    try {
      const res = await switchActiveSessionSandbox(container, ctx, active, opts);
      if (state.activeSessionId === active.id) closeLocationPopover(container, state);
      return res;
    } catch (err) {
      showPopError(`${failPrefix}: ${err?.message || "request failed"}`);
      if (btn) btn.disabled = false;
      return null;
    }
  };

  pop.querySelector("#loc-btn-fresh-copy")?.addEventListener("click", (e) => {
    // Inside the throw-away tray the loss was already spelled out and accepted; elsewhere the copy only looked clean.
    const confirmed = Boolean(e.currentTarget.closest?.("#loc-throw-away-tray"));
    runSwitchAction(e.currentTarget, { freshCopy: true, confirmUnmerged: !confirmed }, "Could not start a fresh copy");
  });

  pop.querySelector("#loc-btn-discard-real")?.addEventListener("click", (e) => {
    runSwitchAction(e.currentTarget, { on: false, discard: true }, "Could not switch to real folder");
  });

  pop.querySelector("#loc-btn-work-real")?.addEventListener("click", (e) => {
    runSwitchAction(e.currentTarget, { on: false }, "Could not switch to real folder");
  });

  pop.querySelector("#loc-btn-switch-copy")?.addEventListener("click", (e) => {
    runSwitchAction(e.currentTarget, { on: true }, "Could not start an isolated copy");
  });

  pop.querySelector("#loc-btn-revive-in-folder")?.addEventListener("click", (e) => {
    runSwitchAction(e.currentTarget, { on: false }, "Could not continue in real folder");
  });

  pop.querySelector("#loc-btn-discard-ended")?.addEventListener("click", async (e) => {
    if (typeof window !== "undefined" && !window.confirm(buildDiscardConfirmText(active.workspace_status))) {
      return;
    }
    const btn = e.currentTarget;
    if (btn) btn.disabled = true;
    try {
      const res = await api.discardSession(active.id);
      if (res?.workspace_status) active.workspace_status = res.workspace_status;
      closeLocationPopover(container, state);
      await syncPendingMerges?.();
      await refreshSession(active.id);
    } catch (err) {
      showPopError(`Discard failed: ${err?.message || "request failed"}`);
      if (btn) btn.disabled = false;
    }
  });
}

function wireLocationPillAndPopover(container, ctx, active) {
  if (!container) return;
  if (typeof container._ligandLocationPopoverCleanup === "function") {
    container._ligandLocationPopoverCleanup();
    container._ligandLocationPopoverCleanup = null;
  }
  const wrap = container.querySelector("#location-pill-wrap");
  if (!wrap || !active) return;
  const { state } = ctx;

  const pillBtn = wrap.querySelector("#btn-location-pill");
  const popEl = wrap.querySelector("#location-pill-popover");

  if (pillBtn && !pillBtn._ligandWired) {
    pillBtn._ligandWired = true;
    pillBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      state.locationPopoverOpen = !state.locationPopoverOpen;
      state.locationPopoverError = null;
      if (!state.locationPopoverOpen) {
        state.locationThrowAwayExpanded = false;
      }
      if (popEl) {
        popEl.innerHTML = state.locationPopoverOpen ? renderLocationPopoverHtml(active, state) : "";
        popEl.classList.toggle("hidden", !state.locationPopoverOpen);
        if (state.locationPopoverOpen) {
          wireLocationPopoverContents(container, ctx, active);
          positionLocationPopover(container);
        }
      }
      pillBtn.classList.toggle("is-open", state.locationPopoverOpen);
      pillBtn.setAttribute("aria-expanded", state.locationPopoverOpen ? "true" : "false");
    });
  }

  if (state.locationPopoverOpen && popEl) {
    wireLocationPopoverContents(container, ctx, active);
    positionLocationPopover(container);
  }

  if (typeof document !== "undefined") {
    const onDocClick = (e) => {
      if (!state.locationPopoverOpen) return;
      // composedPath() is fixed at dispatch, so it still holds when a handler has already re-rendered the target.
      const path = typeof e.composedPath === "function" ? e.composedPath() : [];
      const liveWrap = container.querySelector("#location-pill-wrap");
      if (liveWrap && (path.includes(liveWrap) || liveWrap.contains(e.target))) return;
      // A modal or the ⌘K palette sits above the popover: clicks in it (or on its backdrop) are for that layer only.
      const backdrop = document.getElementById?.("modal-backdrop");
      if (backdrop && path.includes(backdrop)) return;
      closeLocationPopover(container, state);
    };
    const onDocKeydown = (e) => {
      if (e.key !== "Escape" || !state.locationPopoverOpen || e.defaultPrevented || e.isComposing) return;
      if (isModalLayerOpen()) return; // Escape closes the topmost layer only; app.js closes the modal.
      if (!container.querySelector("#location-pill-popover")) return;
      closeLocationPopover(container, state);
      container.querySelector("#btn-location-pill")?.focus?.();
    };
    const onResize = () => positionLocationPopover(container);
    document.addEventListener("click", onDocClick);
    document.addEventListener("keydown", onDocKeydown);
    if (typeof window !== "undefined") window.addEventListener?.("resize", onResize);
    container._ligandLocationPopoverCleanup = () => {
      document.removeEventListener("click", onDocClick);
      document.removeEventListener("keydown", onDocKeydown);
      if (typeof window !== "undefined") window.removeEventListener?.("resize", onResize);
    };
  }
}

function updateLocationPillAndPopoverDom(container, ctx, active) {
  const wrap = container?.querySelector?.("#location-pill-wrap");
  if (!wrap || !active) return;
  const { state } = ctx;
  const isOpen = Boolean(state?.locationPopoverOpen);
  // Live updates land while someone is reading or tabbing through the popover: keep their focus and scroll.
  const focusId =
    typeof document !== "undefined" && document.activeElement && wrap.contains?.(document.activeElement)
      ? document.activeElement.id
      : "";
  const prevScroll = wrap.querySelector("#location-pill-popover")?.scrollTop || 0;
  wrap.innerHTML = `
    ${renderLocationPillHtml(active, state)}
    <div class="location-popover ${isOpen ? "" : "hidden"}" id="location-pill-popover" role="dialog" aria-label="Workspace location details">
      ${isOpen ? renderLocationPopoverHtml(active, state) : ""}
    </div>
  `;
  wireLocationPillAndPopover(container, ctx, active);
  if (isOpen && prevScroll) {
    const pop = wrap.querySelector("#location-pill-popover");
    if (pop) pop.scrollTop = prevScroll;
  }
  if (focusId) (wrap.querySelector(`#${focusId}`) || wrap.querySelector("#btn-location-pill"))?.focus?.();
}

function wireComposerReadOnlyBar(container, ctx, active) {
  const bar = container?.querySelector?.("#composer-readonly-bar");
  if (!bar || !active) return;

  bar.querySelector("#btn-copy-recover-cmd")?.addEventListener("click", (e) => copyRecoverCommand(ctx, e.currentTarget, active));

  bar.querySelector("#btn-revive-in-folder")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      await switchActiveSessionSandbox(container, ctx, active, { on: false });
    } catch (err) {
      if (typeof window !== "undefined") window.alert(`Could not continue in real folder: ${err.message}`);
      btn.disabled = false;
    }
  });

  bar.querySelector("#btn-switch-to-folder")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      await switchActiveSessionSandbox(container, ctx, active, { on: false });
    } catch (err) {
      if (typeof window !== "undefined") window.alert(`Could not switch to real folder: ${err.message}`);
      btn.disabled = false;
    }
  });

  bar.querySelector("#btn-readonly-review-diff")?.addEventListener("click", () => {
    openDiffReviewModal(ctx, container, active);
  });

  bar.querySelector("#btn-readonly-review-merge")?.addEventListener("click", () => {
    openDiffReviewModal(ctx, container, active);
  });
}

function wireInspectorSessionActions(root, container, ctx, active) {
  if (!root || !active) return;
  const grantBtn = root.querySelector("#btn-manage-grants");
  if (grantBtn && !grantBtn._ligandWired) {
    grantBtn._ligandWired = true;
    grantBtn.addEventListener("click", () => {
      openGrantsModal(ctx, active);
    });
  }
  const switchToSbBtn = root.querySelector("#btn-switch-to-sandbox");
  if (switchToSbBtn && !switchToSbBtn._ligandWired) {
    switchToSbBtn._ligandWired = true;
    switchToSbBtn.addEventListener("click", async () => {
      switchToSbBtn.disabled = true;
      try {
        await switchActiveSessionSandbox(container, ctx, active, { on: true });
      } catch (err) {
        if (typeof window !== "undefined") window.alert(`Could not switch to sandbox copy: ${err.message}`);
      } finally {
        const cur = root.querySelector("#btn-switch-to-sandbox");
        if (cur) cur.disabled = false;
      }
    });
  }
  const archBtn = root.querySelector("#btn-inspector-toggle-archive");
  if (archBtn && !archBtn._ligandWired) {
    archBtn._ligandWired = true;
    archBtn.addEventListener("click", async () => {
      const sid = archBtn.getAttribute("data-toggle-archive");
      const currentlyArchived = archBtn.getAttribute("data-archived") === "1";
      if (!sid) return;
      archBtn.disabled = true;
      try {
        await toggleSessionArchive(container, ctx, sid, !currentlyArchived);
      } catch (err) {
        if (typeof window !== "undefined") window.alert(`Archive update failed: ${err.message}`);
        archBtn.disabled = false;
      }
    });
  }
}

function wireSidebarEvents(container, ctx) {
  const { state, refreshSession } = ctx;
  const refreshMergesBtn = container.querySelector("#btn-refresh-pending-merges");
  if (refreshMergesBtn && !refreshMergesBtn._ligandWired) {
    refreshMergesBtn._ligandWired = true;
    refreshMergesBtn.addEventListener("click", async () => {
      refreshMergesBtn.disabled = true;
      try {
        await ctx.syncPendingMerges?.({ refresh: true });
        const active = (state.sessions || []).find((s) => s.id === state.activeSessionId) || state.sessions?.[0] || null;
        updatePendingMergesDom(container, ctx, active);
        if (active) {
          patchHarnessStream(container, ctx, { kind: "session.updated", session: active, patch: { workspace_status: active.workspace_status } });
        }
      } finally {
        refreshMergesBtn.disabled = false;
      }
    });
  }

  container.querySelectorAll("[data-review-merge]").forEach((btn) => {
    if (btn._ligandWired) return;
    btn._ligandWired = true;
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      const sid = btn.getAttribute("data-review-merge");
      if (!sid) return;
      state.activeSessionId = sid;
      state.mobileSidebarOpen = false;
      state.streamPinnedToBottom = true;
      await refreshSession(sid);
      const ses = (state.sessions || []).find((s) => s.id === sid);
      if (ses) openDiffReviewModal(ctx, container, ses);
    });
  });

  container.querySelectorAll("[data-toggle-project]").forEach((btn) => {
    if (btn._ligandWired) return;
    btn._ligandWired = true;
    btn.addEventListener("click", () => {
      const path = btn.getAttribute("data-toggle-project");
      if (!path) return;
      if (state.collapsedProjects.has(path)) state.collapsedProjects.delete(path);
      else state.collapsedProjects.add(path);
      const groupsSlot = container.querySelector("#project-groups-slot");
      const active = (state.sessions || []).find((s) => s.id === state.activeSessionId) || state.sessions?.[0] || null;
      if (groupsSlot) {
        groupsSlot.innerHTML =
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
      state.locationPopoverOpen = false;
      state.locationThrowAwayExpanded = false;
      state.streamPinnedToBottom = true;
      await refreshSession(sid);
    });
  });

  const archToggle = container.querySelector("[data-toggle-archived]");
  if (archToggle && !archToggle._ligandWired) {
    archToggle._ligandWired = true;
    archToggle.addEventListener("click", () => {
      const active = (state.sessions || []).find((s) => s.id === state.activeSessionId) || state.sessions?.[0] || null;
      const currentlyOpen = Boolean(state.archivedExpanded) || Boolean(active?.archived);
      state.archivedExpanded = !currentlyOpen;
      const groupsSlot = container.querySelector("#project-groups-slot");
      if (groupsSlot) {
        groupsSlot.innerHTML =
          renderSidebarGroupsHtml(state, active) ||
          `<div style="padding:16px 10px;color:var(--muted);font-size:13px;">No projects yet. Click <strong>+ Folder…</strong> to pick one.</div>`;
        wireSidebarEvents(container, ctx);
      }
    });
  }

  container.querySelectorAll("#project-groups-slot [data-toggle-archive]").forEach((btn) => {
    if (btn._ligandWired) return;
    btn._ligandWired = true;
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      const sid = btn.getAttribute("data-toggle-archive");
      const currentlyArchived = btn.getAttribute("data-archived") === "1";
      if (!sid) return;
      btn.disabled = true;
      try {
        await toggleSessionArchive(container, ctx, sid, !currentlyArchived);
      } catch (err) {
        if (typeof window !== "undefined") window.alert(`Archive update failed: ${err.message}`);
        btn.disabled = false;
      }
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
    if (!active || isSessionDiscarded(active) || isSessionSandboxOffLocked(active, state) || isSessionSwitchingSandbox(active)) return;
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
      if (ta) {
        ta.value = "";
        autoResizeTextarea(ta);
      }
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
      // Keep composerDraft, pendingAttachments, composerContext, and textarea value intact (e.g. 409 busy during merge/discard)
      const isBusy = err?.status === 409 && err?.reason === "busy";
      state.composerAttachError = isBusy
        ? `⏳ ${err.message || "Merge or discard in progress"} — your draft is kept; press Send again in a moment.`
        : `⚠ Send failed (your draft is kept — safe to retry): ${err.message}`;
      if (container?.querySelector("#composer-tray")) {
        updateComposerTray(container, ctx, active);
        ta?.focus();
      } else {
        window.alert(state.composerAttachError);
      }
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
      wireInspectorSessionActions(liveSlot, container, ctx, active);
      wireInspectorContext(liveSlot.querySelector("#inspector-context-slot"), container, ctx, active);
      wireInspectorProjectState(liveSlot, container, ctx, active, {
        onUpdate: () => updateInspectorDom(container, ctx, active, ctx.state.itemsBySession.get(active.id) || []),
      });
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
      wireInspectorSessionActions(inspectorEl, container, ctx, active);
      wireInspectorContext(inspectorEl.querySelector("#inspector-context-slot"), container, ctx, active);
      wireInspectorProjectState(inspectorEl, container, ctx, active, {
        onUpdate: () => updateInspectorDom(container, ctx, active, ctx.state.itemsBySession.get(active.id) || []),
      });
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
  const contextData = state.contextBySession?.get?.(active.id) || null;
  const activeTurnId = getActiveRunningTurnId(active, items);
  const itemRenderOpts = {
    participantById,
    knownSlugs,
    toolResultsByCallId,
    openDetails: state.openDetails,
    activeSession: active,
    contextData,
    state,
    items,
    activeTurnId,
  };

  if (evt.kind === "context.updated") {
    if (!evt.sessionId || evt.sessionId === active.id) {
      const ctxSlot = container.querySelector("#inspector-context-slot");
      if (ctxSlot) {
        ctxSlot.innerHTML = renderInspectorContextHtml(active, items, state);
        wireInspectorContext(ctxSlot, container, ctx, active);
      }
      syncStreamContextBadges(container, ctx, active);
      syncHeaderContextRing(container, ctx, active);
    }
    return true;
  }

  if (evt.kind === "session.created") {
    const groupsSlot = container.querySelector("#project-groups-slot");
    if (groupsSlot) {
      groupsSlot.innerHTML =
        renderSidebarGroupsHtml(state, active) ||
        `<div style="padding:16px 10px;color:var(--muted);font-size:13px;">No projects yet. Click <strong>+ Folder…</strong> to pick one.</div>`;
      wireSidebarEvents(container, ctx);
    }
    updatePendingMergesDom(container, ctx, active);
    return true;
  }

  if (evt.kind === "project.proposals" || evt.kind === "project.error") {
    if (!evt.sessionId || evt.sessionId === active.id) {
      updateInspectorDom(container, ctx, active, items);
    }
    return true;
  }

  if (evt.kind === "session.merge") {
    updatePendingMergesDom(container, ctx, active);
    updateLocationPillAndPopoverDom(container, ctx, active);
    const wsSlot = container.querySelector("#workspace-bar-slot");
    if (wsSlot) {
      wsSlot.innerHTML = renderWorkspaceBarHtml(active, state);
      wireWorkspaceBar(container, ctx, active);
    }
    return true;
  }

  if (evt.kind === "session.updated") {
    const ses = evt.session;
    if (!ses) return true;
    const needsSidebarRebuild = !evt.patch || "archived" in evt.patch || "placement" in evt.patch;
    if (needsSidebarRebuild) {
      const groupsSlot = container.querySelector("#project-groups-slot");
      if (groupsSlot) {
        groupsSlot.innerHTML =
          renderSidebarGroupsHtml(state, active) ||
          `<div style="padding:16px 10px;color:var(--muted);font-size:13px;">No projects yet. Click <strong>+ Folder…</strong> to pick one.</div>`;
        wireSidebarEvents(container, ctx);
      }
    } else {
      // Update sidebar row in place (including running background jobs + unmerged/discarded badges)
      const row = container.querySelector(`.session-item[data-select-session="${cssEsc(ses.id)}"]`);
      if (row) {
        const nameEl = row.querySelector(".session-item-name");
        if (nameEl) nameEl.textContent = ses.title || ses.id;
        const badgeEl = row.querySelector(".session-item-badge");
        if (badgeEl) {
          badgeEl.innerHTML = renderSessionRowBadgesHtml(ses);
        }
        const modelEl = row.querySelector(".session-item-model");
        if (modelEl) modelEl.textContent = ses.model || "";
      }
    }
    if (!evt.patch || "workspace_status" in evt.patch || "state" in evt.patch || "title" in evt.patch || "placement" in evt.patch) {
      updatePendingMergesDom(container, ctx, active);
    }

    if (ses.id === active.id) {
      if (evt.patch && typeof evt.patch === "object" && "toolbox" in evt.patch) {
        active.toolbox = evt.patch.toolbox;
      } else if (ses !== active && "toolbox" in ses) {
        active.toolbox = ses.toolbox;
      }
      if (evt.patch && "placement" in evt.patch) {
        // Placement switched (tin <-> sandbox): fall back to full harness render so header pill,
        // popover, composer, and inspector all refresh in sync while preserving scroll/caret.
        return false;
      }
      const nowReadOnly = isSessionReadOnly(active, state);
      const hasReadOnlyBar = Boolean(container.querySelector("#composer-readonly-bar"));
      if (nowReadOnly !== hasReadOnlyBar) {
        return false;
      }
      const titleEl = container.querySelector("#session-title-text");
      if (titleEl && !container.querySelector("#rename-inline-form")) {
        titleEl.textContent = active.title || active.id;
        titleEl.title = active.title || active.id;
      }
      const switching = isSessionSwitchingSandbox(active);
      const discarded = isSessionDiscarded(active) || isSessionSandboxOffLocked(active, state);
      const composerLocked = discarded || switching;
      const modeSel = container.querySelector("#sel-session-mode");
      if (modeSel) {
        modeSel.value = active.mode || "default";
        modeSel.disabled = active.state === "running" || composerLocked;
        modeSel.classList.toggle("mode-select-bypass", active.mode === "bypass");
      }
      const activeBackend = active.backend || "native";
      const isSandboxed = active.placement?.kind === "sandbox" && active.placement?.workspace !== "vm";   // a VM job runs cc/agy on its VM (Sylvia 12-31)
      const backendSel = container.querySelector("#composer-backend-select");
      if (backendSel) {
        backendSel.innerHTML = renderBackendOptionsHtml(state, activeBackend, { sandboxed: isSandboxed });
        backendSel.value = activeBackend;
        backendSel.disabled = active.state === "running" || composerLocked;
      }
      const modelSel = container.querySelector("#composer-model-select");
      if (modelSel) {
        const backendModels = getModelsForBackend(state, activeBackend);
        if (active.model && !backendModels.some((m) => m.id === active.model)) {
          backendModels.unshift({ id: active.model, label: active.model });
        }
        modelSel.innerHTML = renderModelOptionsHtml(backendModels, state.connections, active.model || "");
        if (active.model) modelSel.value = active.model;
        modelSel.disabled = active.state === "running" || composerLocked;
      }
      const bannerSlot = container.querySelector("#session-banner-slot");
      if (bannerSlot) bannerSlot.innerHTML = renderRateLimitBannerHtml(active);
      const jobsSlot = container.querySelector("#header-jobs-slot");
      if (jobsSlot) {
        jobsSlot.innerHTML = renderHeaderJobsPillHtml(active);
        wireHeaderDynamicChips(container, ctx, active);
      }
      const chipsSlot = container.querySelector("#session-dynamic-chips");
      if (chipsSlot) {
        chipsSlot.innerHTML = renderSessionDynamicChipsHtml(active);
        wireHeaderDynamicChips(container, ctx, active);
      }
      syncHeaderContextRing(container, ctx, active);
      const promptsBadgeSlot = container.querySelector("#prompts-btn-badge-slot");
      if (promptsBadgeSlot) {
        promptsBadgeSlot.innerHTML = renderPromptButtonBadgeHtml(active);
      }
      if (!evt.patch || "swarm" in evt.patch) {
        const swSlot = container.querySelector("#session-swarm-slot");
        if (swSlot) swSlot.innerHTML = renderSessionSwarmLinkHtml(active, state);
      }
      if (
        !evt.patch ||
        "cwd" in evt.patch ||
        "workspace_status" in evt.patch ||
        "sandbox_switch" in evt.patch ||
        "state" in evt.patch ||
        "jobs" in evt.patch
      ) {
        updateLocationPillAndPopoverDom(container, ctx, active);
      }
      const wsSlot = container.querySelector("#workspace-bar-slot");
      if (
        wsSlot &&
        (!evt.patch || "workspace_status" in evt.patch || "sandbox_switch" in evt.patch || "state" in evt.patch || "jobs" in evt.patch)
      ) {
        wsSlot.innerHTML = renderWorkspaceBarHtml(active, state);
        wireWorkspaceBar(container, ctx, active);
      }

      // Update composer actions & placeholder without touching #composer-input value/focus!
      const actionsEl = container.querySelector("#composer-actions");
      const actionsMode = switching ? "switching" : discarded ? "discarded" : active.state === "running" ? "running" : "idle";
      if (actionsEl && actionsEl.dataset.mode !== actionsMode) {
        actionsEl.dataset.mode = actionsMode;
        actionsEl.innerHTML = renderComposerActionsHtml(active, state);
        const submitComposer = createSubmitComposer(container, ctx);
        wireComposerActions(container, ctx, active, submitComposer);
      }
      const ta = container.querySelector("#composer-input");
      if (ta) {
        ta.placeholder = composerPlaceholder(active, participantById, state);
        ta.disabled = composerLocked;
      }
      const fileInp = container.querySelector("#file-attach-input");
      if (fileInp) fileInp.disabled = composerLocked;
      updateComposerTray(container, ctx, active);
      updateInspectorDom(container, ctx, active, items);
      if (!evt.patch || "previews" in evt.patch || "jobs" in evt.patch) {
        syncStreamJobPreviewLinks(container, ctx, active);
      }
      // Pin buttons depend on the state too: a finished turn's reply can be pinned, an ended session's can't.
      if (!evt.patch || "state" in evt.patch || "workspace_status" in evt.patch || "sandbox_switch" in evt.patch) {
        syncStreamContextBadges(container, ctx, active);
      }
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
        const html = renderSingleItemHtml(tc, itemRenderOpts);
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
      const html = renderSingleItemHtml(it, itemRenderOpts);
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
    if (it.type === "tool_result" && it.call_id) {
      const tc = items.find((x) => x.type === "tool_call" && x.call_id === it.call_id);
      const existingTc = streamInner.querySelector(`[data-call-id="${cssEsc(it.call_id)}"]`);
      if (tc && existingTc) {
        const html = renderSingleItemHtml(tc, itemRenderOpts);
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
              "attachments" in patch ||
              "pinned" in patch));
        if (needsCardReplace) {
          const tpl = document.createElement("template");
          tpl.innerHTML = renderSingleItemHtml(it, itemRenderOpts).trim();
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
        tpl.innerHTML = renderSingleItemHtml(it, itemRenderOpts).trim();
        const fresh = tpl.content.firstElementChild;
        if (fresh) {
          existing.replaceWith(fresh);
          wireItemSubtree(fresh, container, ctx, active);
        }
      }
    } else {
      const emptyEl = streamInner.querySelector(".stream-empty");
      if (emptyEl) emptyEl.remove();
      const html = renderSingleItemHtml(it, itemRenderOpts);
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

  if (evt.kind === "swarm.updated") {
    const swSlot = container.querySelector("#session-swarm-slot");
    if (swSlot && active) {
      swSlot.innerHTML = renderSessionSwarmLinkHtml(active, state);
    }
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
  // The popover belongs to one session: whichever path switched it (sidebar, search, Pending Merges…), close it.
  const prevSessionId = container.querySelector(".harness-layout")?.getAttribute?.("data-session") || "";
  if (prevSessionId && prevSessionId !== (active?.id || "")) {
    state.locationPopoverOpen = false;
    state.locationThrowAwayExpanded = false;
    state.locationPopoverError = null;
  }
  const items = active ? sortItemsBySeq(state.itemsBySession.get(active.id) || []) : [];
  const participantById = new Map((state.participants || []).map((p) => [p.id, p]));
  const knownSlugs = state.knownWikiSlugs;

  const { latestSteps, toolResultsByCallId } = getLatestStepsAndToolResults(items);
  const pendingMergesHtml = renderPendingMergesHtml(state, active);
  const sidebarItemsHtml = renderSidebarGroupsHtml(state, active);

  let mainHtml = `
    <div style="padding:32px;color:var(--muted);">No sessions yet. Create one to start.</div>
    <div style="padding:0 32px;"><button type="button" class="secondary-btn mobile-sessions-btn mobile-sessions-btn-empty" id="btn-mob-sessions">☰ Projects</button></div>
  `;

  if (active) {
    const place = active.placement || { kind: "tin", path: "" };
    const isBypass = active.mode === "bypass";
    const switching = isSessionSwitchingSandbox(active);
    const readOnly = isSessionReadOnly(active, state);
    const composerLocked = readOnly || switching;

    // Only show transient provider rate-limit backoff banners (no permanent bypass/tin top warn banner)
    const bannerHtml = renderRateLimitBannerHtml(active);

    const compactStepsHtml = renderCompactStepsHtml(latestSteps, state);

    const contextData = state.contextBySession?.get?.(active.id) || null;
    const activeTurnId = getActiveRunningTurnId(active, items);
    const streamItemsHtml = renderStreamItemsListHtml(items, {
      participantById,
      knownSlugs,
      toolResultsByCallId,
      openDetails: state.openDetails,
      activeSession: active,
      contextData,
      state,
      items,
      activeTurnId,
    });

    // Backend & model lists for inline composer pickers
    const activeBackend = active.backend || "native";
    const isSandboxed = active.placement?.kind === "sandbox" && active.placement?.workspace !== "vm";   // a VM job runs cc/agy on its VM
    const backendOpts = renderBackendOptionsHtml(state, activeBackend, { sandboxed: isSandboxed });
    const availableModels = getModelsForBackend(state, activeBackend);
    if (active.model && !availableModels.some((m) => m.id === active.model)) {
      availableModels.unshift({ id: active.model, label: active.model });
    }
    const selectedModel = active.model || (activeBackend === "native" ? state.preferredModel : "") || availableModels[0]?.id || "";
    const modelOpts = renderModelOptionsHtml(availableModels, state.connections, selectedModel);

    // Composer tray (vision warning, attach error, context pill, pending image thumbnails)
    const composerTrayHtml = renderComposerTrayHtml(state, active);

    const composerAreaHtml = readOnly
      ? renderComposerReadOnlyBarHtml(active, state)
      : `
        <form class="composer-wrap composer-form ${composerLocked ? "composer-discarded" : ""}" id="composer-form">
          <div class="composer-inner">
            <div class="composer-tray" id="composer-tray">${composerTrayHtml}</div>
            <div class="composer-row">
              <textarea id="composer-input" class="composer-textarea" rows="1" ${composerLocked ? "disabled" : ""} placeholder="${escapeHtml(
                composerPlaceholder(active, participantById, state)
              )}">${escapeHtml(state.composerDraft || "")}</textarea>
            </div>
            <div class="composer-toolbar">
              <div class="composer-toolbar-left">
                <select id="composer-backend-select" class="inline-select composer-backend-select" aria-label="Backend" title="Agent harness backend" ${active.state === "running" || composerLocked ? "disabled" : ""}>
                  ${backendOpts}
                </select>
                <select id="composer-model-select" class="inline-select composer-model-select" aria-label="Model" ${active.state === "running" || composerLocked ? "disabled" : ""}>
                  ${modelOpts}
                </select>
                <select id="sel-session-mode" class="inline-select composer-mode-select ${isBypass ? "mode-select-bypass" : ""}" aria-label="Permissions mode" ${active.state === "running" || composerLocked ? "disabled" : ""}>
                  <option value="default" ${!isBypass ? "selected" : ""}>Ask (default)</option>
                  <option value="bypass" ${isBypass ? "selected" : ""}>⚠ Bypass</option>
                </select>
                <label class="ghost-btn compact-btn composer-attach-btn" title="Attach images (PNG, JPEG, GIF, WebP — max 8, 15 MB each)">
                  <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M13.5 7.5l-5.8 5.8a3.2 3.2 0 01-4.5-4.5l5.8-5.8a2.1 2.1 0 013 3L6.2 11.8a1.1 1.1 0 01-1.5-1.5l5.3-5.3"/></svg>
                  <input type="file" id="file-attach-input" accept="image/png,image/jpeg,image/gif,image/webp" multiple class="hidden" ${composerLocked ? "disabled" : ""}>
                </label>
              </div>
              <div class="composer-actions" id="composer-actions" data-mode="${switching ? "switching" : active.state === "running" ? "running" : "idle"}">
                ${renderComposerActionsHtml(active, state)}
              </div>
            </div>
          </div>
        </form>
      `;

    mainHtml = `
      <div class="session-header" id="session-header">
        <div class="session-header-left">
          <button type="button" class="ghost-btn icon-btn mobile-sessions-btn" id="btn-mob-sessions" title="Projects &amp; Sessions" aria-label="Toggle Projects Sidebar">☰</button>
          <div class="session-title-wrap" id="session-title-wrap">
            <h1 class="session-title" id="session-title-text" title="${escapeHtml(active.title || active.id)}">${escapeHtml(active.title || active.id)}</h1>
            <button type="button" class="ghost-btn compact-btn rename-btn" id="btn-rename-session" title="Rename session" aria-label="Rename session">✎</button>
          </div>
          <div class="location-pill-wrap" id="location-pill-wrap">
            ${renderLocationPillHtml(active, state)}
            <div class="location-popover ${state.locationPopoverOpen ? "" : "hidden"}" id="location-pill-popover" role="dialog" aria-label="Workspace location details">
              ${state.locationPopoverOpen ? renderLocationPopoverHtml(active, state) : ""}
            </div>
          </div>
          <span class="session-swarm-slot" id="session-swarm-slot">${renderSessionSwarmLinkHtml(active, state)}</span>
        </div>
        <div class="session-header-right">
          <span class="header-jobs-slot" id="header-jobs-slot">${renderHeaderJobsPillHtml(active)}</span>
          <span class="header-context-slot" id="header-context-slot">${renderHeaderContextRingHtml(active, state)}</span>
          <button type="button" class="ghost-btn icon-btn header-inspector-btn ${state.inspectorOpen ? "active-toggle" : ""}" id="btn-toggle-inspector" aria-label="Toggle Inspector" aria-pressed="${state.inspectorOpen ? "true" : "false"}" title="Toggle Inspector">
            <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
              <rect x="1.5" y="2.25" width="13" height="11.5" rx="1.8" stroke="currentColor" stroke-width="1.35"/>
              <line x1="10.25" y1="2.5" x2="10.25" y2="13.5" stroke="currentColor" stroke-width="1.35"/>
            </svg>
          </button>
        </div>
      </div>

      <div class="session-banner-slot" id="session-banner-slot">${bannerHtml}</div>

      <div class="steps-compact-slot" id="compact-steps-slot">${compactStepsHtml}</div>

      <div class="stream-stage">
        <div class="turn-stream" id="turn-stream" tabindex="0" aria-label="Turn stream">
          <div class="stream-inner">
            ${streamItemsHtml || `<div class="stream-empty" style="color:var(--muted);text-align:center;padding:28px 0;">Empty session — send a message below.</div>`}
          </div>
        </div>
        <button type="button" class="jump-bottom-btn ${state.streamPinnedToBottom ? "hidden" : ""}" id="jump-bottom-btn">↓ Jump to latest</button>
      </div>

      ${composerAreaHtml}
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
        <div class="sidebar-search-wrap">
          <button type="button" class="sidebar-search-btn" id="btn-sidebar-search" title="Search all sessions, messages, tools, and wiki (⌘K / Ctrl+K)" aria-label="Search all">
            <span class="sidebar-search-left"><svg class="search-svg-icon" width="13.5" height="13.5" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="7" cy="7" r="4.6"/><path d="M10.5 10.5L14 14"/></svg><span>Search all…</span></span>
            <kbd class="kbd-hint">⌘K</kbd>
          </button>
        </div>
        <div class="sidebar-head">
          <span class="sidebar-title">Projects</span>
          <div class="sidebar-actions">
            <button type="button" class="secondary-btn compact-btn" id="btn-browse-folder" title="Browse or pin a project folder">+ Folder</button>
            <button type="button" class="primary-btn compact-btn" id="btn-advanced-session" title="Start a new session">+ New</button>
          </div>
        </div>
        <div class="session-list">
          <div id="pending-merges-slot">${pendingMergesHtml}</div>
          <div id="project-groups-slot">
            ${sidebarItemsHtml || `<div style="padding:16px 10px;color:var(--muted);font-size:13px;">No projects yet. Click <strong>+ Folder…</strong> to pick one.</div>`}
          </div>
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

  // Wire details, approvals, queued cancellations, notes editor, project state, and wikilinks across main & inspector
  wireInspectorNotes(container, ctx, active);
  wireItemSubtree(container, container, ctx, active);
  if (active) {
    wireInspectorSessionActions(container.querySelector("#harness-inspector"), container, ctx, active);
    wireInspectorContext(container.querySelector("#inspector-context-slot"), container, ctx, active);
    wireInspectorProjectState(container.querySelector("#harness-inspector"), container, ctx, active, {
      onUpdate: () => updateInspectorDom(container, ctx, active, state.itemsBySession.get(active.id) || []),
    });
    if (!state.contextBySession?.has?.(active.id)) {
      ensureSessionContext(container, ctx, active.id);
    }
  }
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

  container.querySelector("#btn-sidebar-search")?.addEventListener("click", () => {
    state.mobileSidebarOpen = false;
    container.querySelector("#session-sidebar")?.classList.remove("mobile-open");
    openSearchModal(ctx);
  });

  container.querySelectorAll("#sidebar-dest-toggle [data-prefer-sandbox]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const nextSandbox = btn.getAttribute("data-prefer-sandbox") === "1";
      ctx.setPreferSandbox?.(nextSandbox);
      syncSidebarDestToggleDom(container, nextSandbox);
    });
  });

  container.querySelector("#chk-prefer-sandbox")?.addEventListener("change", (e) => {
    ctx.setPreferSandbox?.(Boolean(e.target.checked));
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

  container.querySelector("#composer-backend-select")?.addEventListener("change", async (e) => {
    const newBackend = e.target.value || "native";
    ctx.setPreferredBackend?.(newBackend);
    if (!active) return;
    try {
      const updated = await api.updateSession(active.id, { backend: newBackend });
      Object.assign(active, updated || { backend: newBackend });
      patchHarnessStream(container, ctx, {
        kind: "session.updated",
        session: active,
        patch: { backend: active.backend || "native", model: active.model },
      });
    } catch (err) {
      window.alert(`Backend update failed: ${err.message}`);
      renderHarnessView(container, ctx);
    }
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
    const nextMode = e.target.value;
    e.target.classList.toggle("mode-select-bypass", nextMode === "bypass");
    try {
      const updated = await api.updateSession(active.id, { mode: nextMode });
      Object.assign(active, updated || { mode: nextMode });
      patchHarnessStream(container, ctx, { kind: "session.updated", session: active, patch: { mode: active.mode } });
    } catch (err) {
      window.alert(`Mode update failed: ${err.message}`);
      renderHarnessView(container, ctx);
    }
  });

  // Header right controls (running jobs pill + context mini-ring), location pill & popover, read-only footer
  wireHeaderDynamicChips(container, ctx, active);
  wireHeaderContextRing(container, ctx, active);
  wireLocationPillAndPopover(container, ctx, active);
  wireComposerReadOnlyBar(container, ctx, active);
  wireWorkspaceBar(container, ctx, active);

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
  if (ta) autoResizeTextarea(ta);
  if (ta && taHadFocus) {
    ta.focus();
    try {
      ta.setSelectionRange(taSel[0], taSel[1]);
    } catch (_) {}
  }
  ta?.addEventListener("input", () => {
    state.composerDraft = ta.value;
    state.pendingInputClientId = null;
    autoResizeTextarea(ta);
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

// A modal that loads in steps re-opens itself when data arrives. Once the user has dismissed it (Escape, backdrop,
// ⌘K, another modal), `open` does nothing, so a late response can't pop back up over what they are doing now.
export function makeSteppedModal(ctx) {
  let swapping = false;
  const modal = {
    dismissed: false,
    open(title, html) {
      if (modal.dismissed) return false;
      swapping = true;
      try {
        ctx.openModal(title, html);
      } finally {
        swapping = false;
      }
      ctx.onModalClose?.(() => {
        if (!swapping) modal.dismissed = true;
      });
      return true;
    },
  };
  return modal;
}

function openJobLogModal(ctx, container, session, jobId) {
  const { api } = ctx;
  const modal = makeSteppedModal(ctx);
  const openModal = modal.open;
  const renderLoading = () => {
    openModal(
      `Background Job — ${jobId}`,
      `<div style="color:var(--muted);font-size:13px;">Loading log tail for <code>${escapeHtml(jobId)}</code>…</div>`
    );
  };

  const loadAndRender = async () => {
    try {
      const res = await api.getSessionJob(session.id, jobId, { lines: 80 });
      const job = res?.job || (session.jobs || []).find((j) => j.id === jobId) || { id: jobId, state: "unknown" };
      if (res?.job && Array.isArray(session.jobs)) {
        const idx = session.jobs.findIndex((j) => j.id === jobId);
        if (idx >= 0) session.jobs[idx] = res.job;
      }
      const chipCls =
        job.state === "running"
          ? "accent"
          : job.state === "exited" && job.exit_code === 0
          ? "good"
          : job.state === "killed"
          ? "warn"
          : "bad";
      const chipLabel =
        job.state === "exited" ? `exit ${job.exit_code ?? "?"}` : job.state || "unknown";
      const dur = formatDuration(job.started, job.ended);
      const tailText = res?.tail || "";
      if (modal.dismissed) return;
      openModal(
        `Background Job — ${job.id}`,
        `
          <div class="job-modal-meta">
            <div class="job-modal-meta-row">
              <span class="chip ${chipCls}">${escapeHtml(chipLabel)}</span>
              ${job.pid ? `<span class="chip">pid ${escapeHtml(String(job.pid))}</span>` : ""}
              ${typeof res?.bytes === "number" ? `<span class="chip">${escapeHtml(formatBytes(res.bytes))}</span>` : ""}
              ${dur ? `<span class="chip">${escapeHtml(dur)}</span>` : ""}
            </div>
            <div class="job-modal-cmd"><code>$ ${escapeHtml(job.command || "")}</code></div>
            ${job.log ? `<div class="job-modal-path">Log: <code>${escapeHtml(job.log)}</code></div>` : ""}
          </div>
          <pre class="job-log-pre">${escapeHtml(tailText || "(no output yet)")}</pre>
          <div id="job-modal-err" class="notice-row warn hidden"></div>
          <div class="job-modal-foot">
            <button type="button" class="secondary-btn" id="btn-job-modal-refresh">↻ Refresh</button>
            <div style="display:flex;gap:8px;align-items:center;">
              ${
                job.state === "running"
                  ? `<button type="button" class="danger-btn" id="btn-job-modal-kill">Kill Job</button>`
                  : ""
              }
              <button type="button" class="primary-btn" id="btn-job-modal-close">Close</button>
            </div>
          </div>
        `
      );
      document.querySelector("#btn-job-modal-close")?.addEventListener("click", () => ctx.closeModal?.());
      document.querySelector("#btn-job-modal-refresh")?.addEventListener("click", () => loadAndRender());
      document.querySelector("#btn-job-modal-kill")?.addEventListener("click", async () => {
        const killBtn = document.querySelector("#btn-job-modal-kill");
        if (killBtn) killBtn.disabled = true;
        try {
          const killed = await api.killSessionJob(session.id, jobId);
          if (killed?.job && Array.isArray(session.jobs)) {
            const idx = session.jobs.findIndex((j) => j.id === jobId);
            if (idx >= 0) session.jobs[idx] = killed.job;
          }
          patchHarnessStream(container, ctx, { kind: "session.updated", session, patch: { jobs: session.jobs } });
          await loadAndRender();
        } catch (err) {
          const errEl = document.querySelector("#job-modal-err");
          if (errEl) {
            errEl.textContent = `Kill failed: ${err.message}`;
            errEl.classList.remove("hidden");
          }
          if (killBtn) killBtn.disabled = false;
        }
      });
    } catch (err) {
      if (modal.dismissed) return;
      openModal(
        `Background Job — ${jobId}`,
        `
          <div class="notice-row warn">Could not load job log: ${escapeHtml(err.message)}</div>
          <div style="display:flex;justify-content:flex-end;">
            <button type="button" class="secondary-btn" id="btn-job-err-close">Close</button>
          </div>
        `
      );
      document.querySelector("#btn-job-err-close")?.addEventListener("click", () => ctx.closeModal?.());
    }
  };

  renderLoading();
  loadAndRender();
}

function openDiffReviewModal(ctx, container, session, { notice = "" } = {}) {
  const { api, closeModal, refreshSession, syncPendingMerges } = ctx;
  const modal = makeSteppedModal(ctx);
  const openModal = modal.open;
  openModal(
    `Review Sandbox Diff — ${session.handle || session.title || session.id}`,
    `<div style="color:var(--muted);font-size:13px;">Loading diff…</div>`
  );

  (async () => {
    try {
      const diffRes = await api.getSessionDiff(session.id);
      if (diffRes?.workspace_status) {
        session.workspace_status = diffRes.workspace_status;
        ctx.updateMergeBadges?.();
        patchHarnessStream(container, ctx, {
          kind: "session.updated",
          session,
          patch: { workspace_status: session.workspace_status },
        });
      }
      if (modal.dismissed) return;
      const ws = diffRes?.workspace_status || session.workspace_status || {};
      const files = Array.isArray(diffRes?.files) ? diffRes.files : [];
      const diffText = typeof diffRes === "string" ? diffRes : diffRes?.diff || "";
      const targetName = diffRes?.target_branch || ws.target_branch || "folder";
      const wsKind = diffRes?.workspace || ws.workspace || session.placement?.workspace || "worktree";
      const runningJobs = getRunningJobs(session);
      const isBusy = session.state === "running" || runningJobs.length > 0;
      const sbOff = !areSandboxesEnabled(ctx.state);
      const inProgOp = ws.in_progress ? String(ws.in_progress) : "";
      const canPrompt = !isSessionReadOnly(session, ctx.state);
      const canMerge = !sbOff && !inProgOp && Boolean(ws.pending) && ws.mergeable !== false && !isBusy && ws.state !== "discarded";

      const filesTableHtml = files.length
        ? `
          <div class="diff-files-table-wrap">
            <table class="diff-files-table">
              <thead>
                <tr>
                  <th>Status</th>
                  <th>File</th>
                  <th style="text-align:right;">Changes</th>
                </tr>
              </thead>
              <tbody>
                ${files
                  .map((f) => {
                    const stCls = f.status === "added" ? "good" : f.status === "deleted" ? "bad" : "accent";
                    const changeCell = f.binary
                      ? `<span class="chip">binary</span>`
                      : `<span class="diff-ins">+${Number(f.insertions || 0)}</span> <span class="diff-del">-${Number(f.deletions || 0)}</span>`;
                    return `
                      <tr>
                        <td><span class="chip ${stCls}">${escapeHtml(f.status || "modified")}</span></td>
                        <td><code>${escapeHtml(f.path || "")}</code></td>
                        <td style="text-align:right;white-space:nowrap;">${changeCell}</td>
                      </tr>
                    `;
                  })
                  .join("")}
              </tbody>
            </table>
          </div>
        `
        : `<div class="notice-row">No uncommitted or unmerged file changes in this sandbox.</div>`;

      const isTruncated = Boolean(diffRes?.truncated);
      const truncatedHtml = isTruncated
        ? `
          <div class="notice-row warn">
            <div style="display:flex;flex-direction:column;gap:6px;">
              <span><strong>Diff output exceeded 2 MB and was truncated.</strong> Merge is refused unless you confirm you reviewed the full sandbox changes another way.</span>
              <label style="display:inline-flex;align-items:center;gap:7px;cursor:pointer;font-weight:500;">
                <input type="checkbox" id="diff-modal-force-truncated" />
                <span>I reviewed the sandbox another way — allow merge of truncated diff</span>
              </label>
            </div>
          </div>
        `
        : "";

      const skippedFiles = Array.isArray(ws.skipped_files) ? ws.skipped_files : [];
      const skippedModalHtml = skippedFiles.length
        ? `<div class="notice-row">ℹ Skipped non-regular file(s) omitted from snapshot: <code>${escapeHtml(skippedFiles.slice(0, 12).join(", "))}</code>${skippedFiles.length > 12 ? ` (+${skippedFiles.length - 12} more)` : ""}</div>`
        : "";

      const conflicts = Array.isArray(ws.conflicts) ? ws.conflicts : [];
      const isInProg = ws.merge_blocker_code === "in_progress" || Boolean(inProgOp);
      const isConflict = !isInProg && (ws.merge_blocker_code === "conflict" || conflicts.length > 0);
      const modalBlockerText =
        ws.merge_blocker ||
        (inProgOp ? `git ${inProgOp} in progress in sandbox — ask the agent to finish or abort it` : "") ||
        ws.merge_blocker_code;
      const blockerHtml =
        ((Boolean(ws.pending) && ws.mergeable === false) || Boolean(inProgOp)) && modalBlockerText
          ? `
            <div class="notice-row warn diff-modal-blocker">
              <span>⚠ ${escapeHtml(modalBlockerText)}</span>
              ${
                !canPrompt
                  ? ""
                  : isInProg
                  ? `<button type="button" class="secondary-btn compact-btn" id="diff-modal-finish-op">Ask agent to finish ${escapeHtml(inProgOp || "rebase")}</button>`
                  : isConflict
                  ? `<button type="button" class="secondary-btn compact-btn" id="diff-modal-rebase">Ask agent to rebase</button>`
                  : ""
              }
            </div>
          `
          : "";
      const lostModalParts = summarizeLostCategories(ws.lost_on_discard, { maxNames: 6 });
      const lostModalWarnHtml = lostModalParts.length
        ? `<div class="notice-row warn">⚠ Discarding this sandbox permanently deletes: ${escapeHtml(lostModalParts.join("; "))}.</div>`
        : "";
      const activeCleanupError = diffRes?.cleanup_error || ws.cleanup_error || "";
      const cleanupModalHtml = activeCleanupError
        ? `<div class="notice-row warn"><span class="chip warn">⚠ cleanup</span> ${escapeHtml(String(activeCleanupError))}</div>`
        : "";
      const diffNote = diffRes?.note || ws.note || "";
      const noteModalHtml = diffNote
        ? `<div class="notice-row warn">ℹ ${escapeHtml(String(diffNote))}</div>`
        : "";
      const modalHolds = Array.isArray(diffRes?.holds)
        ? diffRes.holds
        : Array.isArray(ws.holds)
        ? ws.holds
        : [];
      const modalViaDiffers = Array.isArray(ws.via_differs) ? ws.via_differs : [];
      const peersModalHtml = [
        modalHolds.length
          ? `<div class="notice-row diff-modal-peers-note" id="diff-modal-holds-note"><span>Includes commits from <strong>${escapeHtml(
              formatPeerHandleListText(modalHolds)
            )}</strong> — merging this copy also marks any teammate whose changes are completely included here as merged.</span></div>`
          : "",
        !ws.pending && ws.merged_via
          ? `<div class="notice-row diff-modal-peers-note" id="diff-modal-via-note"><span>All changes in this copy already went in with <code>@${escapeHtml(
              String(ws.merged_via)
            )}</code>.</span></div>`
          : "",
        ws.pending && ws.merged_via && modalViaDiffers.length
          ? `<div class="notice-row warn diff-modal-peers-note" id="diff-modal-via-note"><span>Went in with <code>@${escapeHtml(
              String(ws.merged_via)
            )}</code>, except or changed: <code>${escapeHtml(modalViaDiffers.slice(0, 8).join(", "))}</code>${
              modalViaDiffers.length > 8 ? ` (+${modalViaDiffers.length - 8} more)` : ""
            }.</span></div>`
          : "",
      ]
        .filter(Boolean)
        .join("");

      const mergeLabel = wsKind === "overlay" ? `Merge into ${escapeHtml(targetName)}` : `Squash & Merge into ${escapeHtml(targetName)}`;

      openModal(
        `Review Diff — ${ws.branch || (wsKind === "overlay" ? "overlay" : session.handle || "sandbox")}`,
        `
          <div class="diff-modal-summary">
            <span class="chip">${escapeHtml(wsKind)}</span>
            ${ws.branch ? `<span><code>${escapeHtml(ws.branch)}</code>${ws.target_branch ? ` → <code>${escapeHtml(ws.target_branch)}</code>` : ""}</span>` : ""}
            ${diffRes?.base_rev ? `<span class="chip">base ${escapeHtml(String(diffRes.base_rev).slice(0, 8))}</span>` : ""}
            ${diffRes?.target_rev ? `<span class="chip">target ${escapeHtml(String(diffRes.target_rev).slice(0, 8))}</span>` : ""}
            <span>${files.length} file${files.length === 1 ? "" : "s"}</span>
            <span class="diff-ins">+${Number(ws.insertions || 0)}</span>
            <span class="diff-del">-${Number(ws.deletions || 0)}</span>
          </div>
          ${peersModalHtml}
          ${notice ? `<div class="notice-row warn">⚠ ${escapeHtml(notice)}</div>` : ""}
          ${blockerHtml}
          ${cleanupModalHtml}
          ${skippedModalHtml}
          ${lostModalWarnHtml}
          ${truncatedHtml}
          ${noteModalHtml}
          ${filesTableHtml}
          ${renderUnifiedDiffHtml(diffText)}
          <div id="diff-modal-err" class="notice-row warn hidden"></div>
          <div class="diff-modal-foot">
            <button type="button" class="danger-btn" id="diff-modal-discard" ${isBusy || ws.state === "discarded" ? "disabled" : ""}>Discard Sandbox</button>
            <div style="display:flex;gap:8px;flex-wrap:wrap;">
              <button type="button" class="secondary-btn" id="diff-modal-close">Close</button>
              <button type="button" class="good-btn" id="diff-modal-merge" ${canMerge && !isTruncated ? "" : "disabled"}>${mergeLabel}</button>
            </div>
          </div>
        `
      );

      const forceTruncCheckbox = document.querySelector("#diff-modal-force-truncated");
      forceTruncCheckbox?.addEventListener("change", () => {
        const mergeBtn = document.querySelector("#diff-modal-merge");
        if (mergeBtn && canMerge) {
          mergeBtn.disabled = !forceTruncCheckbox.checked;
        }
      });

      document.querySelector("#diff-modal-close")?.addEventListener("click", closeModal);
      document.querySelector("#diff-modal-finish-op")?.addEventListener("click", () => {
        populateInProgressPrompt(container, ctx, inProgOp || "rebase");
      });
      document.querySelector("#diff-modal-rebase")?.addEventListener("click", () => {
        populateRebasePrompt(container, ctx, {
          targetBranch: ws.target_branch || "main",
          conflicts: conflicts.join(", "),
          workspace: wsKind,
        });
      });
      document.querySelector("#diff-modal-merge")?.addEventListener("click", async () => {
        const mergeBtn = document.querySelector("#diff-modal-merge");
        const errEl = document.querySelector("#diff-modal-err");
        const forceTruncated = Boolean(document.querySelector("#diff-modal-force-truncated")?.checked);
        if (isTruncated && !forceTruncated) {
          if (errEl) {
            errEl.textContent = "Confirm above that you reviewed the truncated sandbox changes another way before merging.";
            errEl.classList.remove("hidden");
          }
          return;
        }
        if (mergeBtn) mergeBtn.disabled = true;
        errEl?.classList.add("hidden");
        try {
          // Pin the merge to exactly the diff shown in this modal (409 changed_since_review if it moved).
          const merged = await api.mergeSession(session.id, {
            fingerprint: diffRes?.fingerprint ?? diffRes?.workspace_status?.fingerprint,
            ...(forceTruncated ? { force_truncated: true } : {}),
          });
          if (merged?.workspace_status) session.workspace_status = merged.workspace_status;
          const wentIn = Array.isArray(merged?.went_in) ? merged.went_in : [];
          closeModal();
          await Promise.all([
            syncPendingMerges?.(),
            refreshSession(session.id),
            ...wentIn.map((w) => (w?.session ? refreshSession(w.session).catch(() => {}) : Promise.resolve())),
          ]);
          if (wentIn.length) {
            const full = wentIn.filter((w) => !Array.isArray(w.differs) || w.differs.length === 0).map((w) => w.handle);
            const part = wentIn.filter((w) => Array.isArray(w.differs) && w.differs.length > 0);
            const msgParts = [];
            if (full.length) msgParts.push(`also landed ${formatPeerHandleListText(full)}`);
            if (part.length) {
              msgParts.push(
                `${part.map((w) => `@${w.handle}`).join(", ")} still differ${part.length === 1 ? "s" : ""}`
              );
            }
            if (msgParts.length) {
              ctx.showToast?.(`Merged — ${msgParts.join("; ")}.`);
            }
          }
        } catch (err) {
          if (err?.workspace_status) {
            session.workspace_status = err.workspace_status;
            ctx.updateMergeBadges?.();
            patchHarnessStream(container, ctx, {
              kind: "session.updated",
              session,
              patch: { workspace_status: session.workspace_status },
            });
          }
          if (errEl) {
            const errConflicts = Array.isArray(err?.conflicts) ? err.conflicts : [];
            const errOverwrites = Array.isArray(err?.would_overwrite) ? err.would_overwrite : [];
            const conflictRefusal = err?.reason === "conflict" || errConflicts.length > 0;
            const overwriteRefusal = err?.reason === "would_overwrite" || errOverwrites.length > 0;
            const changedRefusal = err?.reason === "changed_since_review";
            const owExtra =
              overwriteRefusal && errOverwrites.length && !String(err?.message || "").includes(errOverwrites[0])
                ? ` (${errOverwrites.slice(0, 8).join(", ")})`
                : "";
            errEl.innerHTML = `
              <span>⚠ Merge refused${err?.reason ? ` (${escapeHtml(err.reason)})` : ""}: ${escapeHtml((err?.message || "Merge failed") + owExtra)}</span>
              ${
                changedRefusal
                  ? `<button type="button" class="secondary-btn compact-btn" id="diff-modal-err-reload">Reload updated diff</button>`
                  : !canPrompt
                  ? ""
                  : conflictRefusal
                  ? `<button type="button" class="secondary-btn compact-btn" id="diff-modal-err-rebase">Ask agent to rebase</button>`
                  : overwriteRefusal
                  ? `<button type="button" class="secondary-btn compact-btn" id="diff-modal-err-overwrite">Ask agent to avoid paths</button>`
                  : ""
              }
            `;
            errEl.classList.remove("hidden");
            errEl.querySelector("#diff-modal-err-reload")?.addEventListener("click", () => {
              openDiffReviewModal(ctx, container, session);
            });
            errEl.querySelector("#diff-modal-err-rebase")?.addEventListener("click", () => {
              populateRebasePrompt(container, ctx, {
                targetBranch: ws.target_branch || "main",
                conflicts: errConflicts.join(", "),
                workspace: wsKind,
              });
            });
            errEl.querySelector("#diff-modal-err-overwrite")?.addEventListener("click", () => {
              populateAvoidOverwritePrompt(container, ctx, errOverwrites.slice(0, 12).join(", "));
            });
          }
          if (mergeBtn) mergeBtn.disabled = false;
        }
      });
      document.querySelector("#diff-modal-discard")?.addEventListener("click", async () => {
        if (session.state !== "ended" && ctx.state?.me?.kind === "human") {
          openLiveSandboxDiscardModal(container, ctx, session);
          return;
        }
        if (!window.confirm(buildDiscardConfirmText(session.workspace_status))) {
          return;
        }
        const discBtn = document.querySelector("#diff-modal-discard");
        if (discBtn) discBtn.disabled = true;
        try {
          const disc = await api.discardSession(session.id);
          if (disc?.workspace_status) session.workspace_status = disc.workspace_status;
          closeModal();
          await syncPendingMerges?.();
          await refreshSession(session.id);
        } catch (err) {
          const errEl = document.querySelector("#diff-modal-err");
          if (errEl) {
            errEl.textContent = `Discard failed: ${err.message}`;
            errEl.classList.remove("hidden");
          }
          if (discBtn) discBtn.disabled = false;
        }
      });
    } catch (err) {
      if (err?.workspace_status) {
        session.workspace_status = err.workspace_status;
        ctx.updateMergeBadges?.();
        patchHarnessStream(container, ctx, {
          kind: "session.updated",
          session,
          patch: { workspace_status: session.workspace_status },
        });
      }
      if (modal.dismissed) return;
      const isBusyNow = session.state === "running" || getRunningJobs(session).length > 0;
      const canDiscard = !isBusyNow && session.workspace_status?.state !== "discarded";
      openModal(
        "Review Sandbox Diff",
        `
          <div class="notice-row warn">⚠ Could not snapshot sandbox diff${err?.reason ? ` (${escapeHtml(err.reason)})` : ""}: ${escapeHtml(err.message)}</div>
          <div id="diff-err-discard-msg" class="notice-row warn hidden"></div>
          <div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;">
            ${canDiscard ? `<button type="button" class="danger-btn" id="diff-err-discard">Discard Sandbox</button>` : `<span></span>`}
            <button type="button" class="secondary-btn" id="diff-err-close">Close</button>
          </div>
        `
      );
      document.querySelector("#diff-err-close")?.addEventListener("click", closeModal);
      document.querySelector("#diff-err-discard")?.addEventListener("click", async () => {
        if (!window.confirm(buildDiscardConfirmText(session.workspace_status))) return;
        const btn = document.querySelector("#diff-err-discard");
        if (btn) btn.disabled = true;
        try {
          const disc = await api.discardSession(session.id);
          if (disc?.workspace_status) session.workspace_status = disc.workspace_status;
          closeModal();
          await syncPendingMerges?.();
          await refreshSession(session.id);
        } catch (dErr) {
          const msgEl = document.querySelector("#diff-err-discard-msg");
          if (msgEl) {
            msgEl.textContent = `Discard failed: ${dErr.message}`;
            msgEl.classList.remove("hidden");
          }
          if (btn) btn.disabled = false;
        }
      });
    }
  })();
}

function openFolderBrowserModal(ctx, container, { initialPath = "", onPickFolder = null, onCancel = null } = {}) {
  const { state, api, closeModal } = ctx;
  const modal = makeSteppedModal(ctx);
  const openModal = modal.open;
  const active = (state.sessions || []).find((s) => s.id === state.activeSessionId) || state.sessions?.[0] || null;
  let currentPath = initialPath || active?.placement?.source || active?.placement?.path || "~";
  const pickerOnly = typeof onPickFolder === "function";
  let showHidden = false;
  const sbEnabled = areSandboxesEnabled(state);
  let useSandbox = sbEnabled && Boolean(state.preferSandbox);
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
          <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;">
            <button type="button" class="secondary-btn" id="fb-cancel">${pickerOnly ? "← Back" : "Cancel"}</button>
            ${
              !pickerOnly && sbEnabled
                ? `
                  <div class="dest-seg-toggle" id="fb-dest-toggle" role="radiogroup" aria-label="New session destination">
                    <button type="button" role="radio" class="dest-seg-btn ${!useSandbox ? "is-active" : ""}" data-fb-sandbox="0" aria-checked="${!useSandbox ? "true" : "false"}" title="Edit this folder directly"><span class="loc-dot-direct" aria-hidden="true"></span><span>Direct</span></button>
                    <button type="button" role="radio" class="dest-seg-btn ${useSandbox ? "is-active" : ""}" data-fb-sandbox="1" aria-checked="${useSandbox ? "true" : "false"}" title="Work in an isolated copy">${BRANCH_ICON_SVG}<span>Copy</span></button>
                  </div>
                `
                : ""
            }
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            ${
              pickerOnly
                ? `<button type="button" class="primary-btn" id="fb-select-folder" ${!currentDir ? "disabled" : ""}>Use This Folder</button>`
                : `
                  <button type="button" class="secondary-btn" id="fb-pin" ${!currentDir ? "disabled" : ""}>Pin Project</button>
                  <button type="button" class="primary-btn" id="fb-new-here" ${!currentDir ? "disabled" : ""}>New Session Here</button>
                `
            }
          </div>
        </div>
      `
    );

    document.querySelector("#fb-cancel")?.addEventListener("click", () => {
      if (typeof onCancel === "function") {
        onCancel();
      } else {
        closeModal();
      }
    });

    document.querySelector("#fb-select-folder")?.addEventListener("click", () => {
      if (!currentDir?.path || typeof onPickFolder !== "function") return;
      onPickFolder(normalizeProjectPath(currentDir.path));
    });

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

    document.querySelectorAll("#fb-dest-toggle [data-fb-sandbox]").forEach((btn) => {
      btn.addEventListener("click", () => {
        useSandbox = btn.getAttribute("data-fb-sandbox") === "1";
        ctx.setPreferSandbox?.(useSandbox);
        document.querySelectorAll("#fb-dest-toggle [data-fb-sandbox]").forEach((b) => {
          const isCopy = b.getAttribute("data-fb-sandbox") === "1";
          const active = isCopy === useSandbox;
          b.classList.toggle("is-active", active);
          b.setAttribute("aria-checked", active ? "true" : "false");
        });
        syncSidebarDestToggleDom(container, useSandbox);
      });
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
        await quickCreateSessionInPath(targetPath, container, ctx, { sandbox: useSandbox });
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
      if (modal.dismissed) return;
      currentDir = res;
      if (!currentIsGit) {
        currentIsGit =
          isKnownGit(res.path) || (res.entries || []).some((e) => e.name === ".git");
      }
      renderModal();
    } catch (err) {
      if (modal.dismissed) return;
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

function pickDefaultGitProjectPath(state, active, draftPath = "") {
  if (draftPath) return normalizeProjectPath(draftPath);
  const gitPaths = new Set();
  for (const pr of [...(state?.projects || []), ...(state?.pinnedProjects || [])]) {
    if (pr?.path && pr.is_git) gitPaths.add(normalizeProjectPath(pr.path));
  }
  const candidate = pickDefaultProjectPath(state, active, "");
  if (!gitPaths.size || gitPaths.has(candidate)) return candidate;
  const firstGit = [...gitPaths][0];
  return firstGit || candidate;
}

function renderCreateModalModeSwitchHtml(isSwarm, canSwarm) {
  if (!canSwarm) return "";
  return `
    <div class="ns-mode-switch" role="tablist" aria-label="Session or Swarm">
      <button type="button" role="tab" class="ns-mode-tab ${!isSwarm ? "is-active" : ""}" data-ns-tab="single" aria-selected="${!isSwarm ? "true" : "false"}">Single session</button>
      <button type="button" role="tab" class="ns-mode-tab ${isSwarm ? "is-active" : ""}" data-ns-tab="swarm" aria-selected="${isSwarm ? "true" : "false"}">Swarm (2–5 agents)</button>
    </div>
  `;
}

export function openNewSwarmModal(ctx, container, draft = {}) {
  const { state, api, openModal, closeModal, navigate } = ctx;
  const active = (state.sessions || []).find((s) => s.id === state.activeSessionId) || state.sessions?.[0] || null;
  const defaultModel =
    draft.model || state.preferredModel || active?.model || state.models?.[0]?.id || "deepseek-v4.1-flash";
  const modelList = state.models?.length ? state.models : [{ id: defaultModel, label: defaultModel }];
  const defaultPath = pickDefaultGitProjectPath(state, active, draft.path);
  const sbEnabled = areSandboxesEnabled(state);
  const boardClosed = String(state.boardClosed || "");
  const canSwarm = state?.me?.kind === "human" && state?.boardAvailable !== false;

  let memberModels =
    Array.isArray(draft.models) && draft.models.length >= 2 && draft.models.length <= 5
      ? [...draft.models]
      : [defaultModel, defaultModel, defaultModel];
  let limitTokens = Number(draft.limitTokens || 5_000_000);
  let limitHours = Number(draft.limitHours || 4);
  let limitsExpanded = Boolean(draft.limitsExpanded);
  let submitClientId = draft.clientId || "";

  const isKnownNonGit = (p) => {
    const norm = normalizeProjectPath(p);
    const hit = [...(state?.projects || []), ...(state?.pinnedProjects || [])].find(
      (pr) => normalizeProjectPath(pr?.path || "") === norm
    );
    return Boolean(hit && hit.is_git === false);
  };

  const renderMemberRowsHtml = () =>
    memberModels
      .map(
        (modId, idx) => `
          <div class="nsw-member-row" data-member-idx="${idx}">
            <span class="nsw-member-num">Agent ${idx + 1}</span>
            <select class="form-select nsw-member-select" data-member-select="${idx}" aria-label="Agent ${idx + 1} model">
              ${renderModelOptionsHtml(modelList, state.connections, modId)}
            </select>
            <button
              type="button"
              class="ghost-btn compact-btn nsw-remove-member"
              data-remove-member="${idx}"
              title="Remove member"
              aria-label="Remove Agent ${idx + 1}"
              ${memberModels.length <= 2 ? "disabled" : ""}
            >✕</button>
          </div>
        `
      )
      .join("");

  const blockerBannerHtml = !sbEnabled
    ? `<div class="notice-row warn" id="nsw-sb-off">⚠ Swarms require sandboxes enabled on this server so each teammate works in its own git clone.</div>`
    : boardClosed
    ? `<div class="notice-row warn" id="nsw-board-closed">⚠ Board is temporarily read-only: ${escapeHtml(boardClosed)}</div>`
    : "";

  openModal(
    "New Swarm",
    `
      ${renderCreateModalModeSwitchHtml(true, canSwarm)}
      <form id="new-swarm-form" style="display:flex;flex-direction:column;gap:12px;">
        ${blockerBannerHtml}
        <div class="form-field">
          <label for="nsw-path">Git project folder</label>
          <div class="ns-path-row">
            <input id="nsw-path" class="form-input" type="text" value="${escapeHtml(defaultPath)}" required>
            <button type="button" class="secondary-btn compact-btn" id="nsw-browse-btn">Browse…</button>
          </div>
          <div id="nsw-nongit-hint" class="nsw-field-warn${isKnownNonGit(defaultPath) ? "" : " hidden"}">Swarms need a git repository so teammates can fetch commits from each other.</div>
        </div>
        <div class="form-field">
          <label for="nsw-goal">Goal</label>
          <textarea
            id="nsw-goal"
            class="form-textarea"
            rows="4"
            maxlength="16000"
            placeholder="Describe what they should accomplish together — posted as #1 on the board thread and wakes all members…"
            required
          >${escapeHtml(draft.goal || "")}</textarea>
        </div>
        <div class="form-field">
          <label for="nsw-subject">Thread subject <span style="font-weight:400;color:var(--muted);">(optional — defaults to first line of goal)</span></label>
          <input id="nsw-subject" class="form-input" type="text" maxlength="160" value="${escapeHtml(draft.subject || "")}" placeholder="Optional short subject">
        </div>
        <div class="form-field">
          <div class="nsw-members-head">
            <label>Members (<span id="nsw-member-count">${memberModels.length}</span> of 5)</label>
            <div class="nsw-members-tools">
              <button type="button" class="ghost-btn compact-btn" id="nsw-same-model" title="Set every row to Agent 1's model">Match Agent 1</button>
              <button type="button" class="secondary-btn compact-btn" id="nsw-add-member" ${memberModels.length >= 5 ? "disabled" : ""}>+ Add member</button>
            </div>
          </div>
          <div id="nsw-members-list" class="nsw-members-list">
            ${renderMemberRowsHtml()}
          </div>
        </div>
        <details class="nsw-limits-details" id="nsw-limits-details" ${limitsExpanded ? "open" : ""}>
          <summary id="nsw-limits-summary">Shared limits · <span id="nsw-limits-summary-text">${escapeHtml(
            formatCompactTokens(limitTokens)
          )} uncached tokens · ${escapeHtml(String(limitHours))}h running</span></summary>
          <div class="nsw-limits-grid">
            <div class="form-field">
              <label for="nsw-limit-tokens">Uncached token cap</label>
              <input id="nsw-limit-tokens" class="form-input" type="number" min="1" max="1000000000" step="1" value="${escapeHtml(
                String(limitTokens)
              )}" required>
              <span class="nsw-limit-hint">Prompt minus cached input + completion across all members.</span>
            </div>
            <div class="form-field">
              <label for="nsw-limit-hours">Running hours cap</label>
              <input id="nsw-limit-hours" class="form-input" type="number" min="0.1" max="336" step="any" value="${escapeHtml(
                String(limitHours)
              )}" required>
              <span class="nsw-limit-hint">Pauses do not count toward running time.</span>
            </div>
          </div>
        </details>
        <div id="nsw-err" class="notice-row warn hidden"></div>
        <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:4px;">
          <button type="button" class="secondary-btn" id="nsw-cancel">Cancel</button>
          <button type="submit" class="primary-btn" id="nsw-submit" ${!sbEnabled || boardClosed ? "disabled" : ""}>Start Swarm</button>
        </div>
      </form>
    `
  );

  const snapshotDraft = () => ({
    path: (document.querySelector("#nsw-path")?.value || defaultPath).trim() || defaultPath,
    goal: document.querySelector("#nsw-goal")?.value || "",
    subject: document.querySelector("#nsw-subject")?.value || "",
    models: [...memberModels],
    limitTokens: Number(document.querySelector("#nsw-limit-tokens")?.value || 5_000_000),
    limitHours: Number(document.querySelector("#nsw-limit-hours")?.value || 4),
    limitsExpanded: Boolean(document.querySelector("#nsw-limits-details")?.open),
  });

  document.querySelector('[data-ns-tab="single"]')?.addEventListener("click", () => {
    const snap = snapshotDraft();
    openNewSessionModal(ctx, container, {
      path: snap.path,
      title: snap.subject,
      model: snap.models[0] || defaultModel,
      sandbox: true,
    });
  });

  const resetIdempotency = () => {
    submitClientId = "";
  };

  const syncMembersDom = () => {
    const listEl = document.querySelector("#nsw-members-list");
    const countEl = document.querySelector("#nsw-member-count");
    const addBtn = document.querySelector("#nsw-add-member");
    if (listEl) listEl.innerHTML = renderMemberRowsHtml();
    if (countEl) countEl.textContent = String(memberModels.length);
    if (addBtn) addBtn.disabled = memberModels.length >= 5;
    listEl?.querySelectorAll("[data-member-select]").forEach((sel) => {
      sel.addEventListener("change", () => {
        const i = Number(sel.getAttribute("data-member-select"));
        if (Number.isInteger(i) && i >= 0 && i < memberModels.length) {
          memberModels[i] = sel.value;
          resetIdempotency();
        }
      });
    });
    listEl?.querySelectorAll("[data-remove-member]").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (memberModels.length <= 2) return;
        const i = Number(btn.getAttribute("data-remove-member"));
        if (Number.isInteger(i) && i >= 0 && i < memberModels.length) {
          memberModels.splice(i, 1);
          resetIdempotency();
          syncMembersDom();
        }
      });
    });
  };
  syncMembersDom();

  document.querySelector("#nsw-add-member")?.addEventListener("click", () => {
    if (memberModels.length >= 5) return;
    memberModels.push(memberModels[memberModels.length - 1] || defaultModel);
    resetIdempotency();
    syncMembersDom();
  });

  document.querySelector("#nsw-same-model")?.addEventListener("click", () => {
    const first = memberModels[0] || defaultModel;
    memberModels = memberModels.map(() => first);
    resetIdempotency();
    syncMembersDom();
  });

  document.querySelector("#nsw-path")?.addEventListener("input", (e) => {
    resetIdempotency();
    const warnEl = document.querySelector("#nsw-nongit-hint");
    if (warnEl) warnEl.classList.toggle("hidden", !isKnownNonGit(e.target.value));
  });
  document.querySelector("#nsw-goal")?.addEventListener("input", resetIdempotency);
  document.querySelector("#nsw-subject")?.addEventListener("input", resetIdempotency);

  const syncLimitsSummary = () => {
    resetIdempotency();
    const tok = Math.max(0, Number(document.querySelector("#nsw-limit-tokens")?.value || 0));
    const hrs = Number(document.querySelector("#nsw-limit-hours")?.value || 0);
    const sumEl = document.querySelector("#nsw-limits-summary-text");
    if (sumEl) {
      sumEl.textContent = `${formatCompactTokens(tok)} uncached tokens · ${hrs}h running`;
    }
  };
  document.querySelector("#nsw-limit-tokens")?.addEventListener("input", syncLimitsSummary);
  document.querySelector("#nsw-limit-hours")?.addEventListener("input", syncLimitsSummary);

  document.querySelector("#nsw-browse-btn")?.addEventListener("click", () => {
    const snap = snapshotDraft();
    openFolderBrowserModal(ctx, container, {
      initialPath: snap.path,
      onPickFolder: (pickedPath) => {
        openNewSwarmModal(ctx, container, { ...snap, path: pickedPath });
      },
      onCancel: () => {
        openNewSwarmModal(ctx, container, snap);
      },
    });
  });

  document.querySelector("#nsw-cancel")?.addEventListener("click", closeModal);

  let inFlight = false;
  document.querySelector("#new-swarm-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (inFlight || !sbEnabled || boardClosed) return;
    const path = normalizeProjectPath(document.querySelector("#nsw-path")?.value?.trim() || defaultPath);
    const goal = (document.querySelector("#nsw-goal")?.value || "").trim();
    const subject = (document.querySelector("#nsw-subject")?.value || "").trim();
    const tokVal = Math.round(Number(document.querySelector("#nsw-limit-tokens")?.value || 5_000_000));
    const hrsVal = Number(document.querySelector("#nsw-limit-hours")?.value || 4);
    const errEl = document.querySelector("#nsw-err");
    const submitBtn = document.querySelector("#nsw-submit");

    if (!goal) {
      if (errEl) {
        errEl.textContent = "Describe the goal for the swarm.";
        errEl.classList.remove("hidden");
      }
      return;
    }
    if (!submitClientId) submitClientId = makeClientId("swm");
    inFlight = true;
    const origText = submitBtn?.textContent || "Start Swarm";
    if (submitBtn) {
      submitBtn.disabled = true;
      submitBtn.textContent = `Creating ${memberModels.length} sandboxes…`;
    }
    errEl?.classList.add("hidden");

    try {
      const res = await api.startSwarm({
        goal,
        subject,
        path,
        models: [...memberModels],
        limits: { tokens: tokVal, hours: hrsVal },
        clientId: submitClientId,
      });
      saveLastProjectPath(path);
      if (res?.swarm) {
        ctx.upsertSwarm?.(res.swarm);
      }
      if (Array.isArray(res?.sessions)) {
        for (const ses of res.sessions) {
          const idx = state.sessions.findIndex((s) => s.id === ses.id);
          if (idx >= 0) state.sessions[idx] = ses;
          else state.sessions.unshift(ses);
        }
        ctx.updateMergeBadges?.();
      }
      state.collapsedProjects?.delete(path);
      closeModal();
      if (res?.swarm?.thread) {
        navigate?.(`#/board/${res.swarm.thread}`);
      }
    } catch (err) {
      inFlight = false;
      if (submitBtn) {
        submitBtn.disabled = false;
        submitBtn.textContent = origText;
      }
      if (errEl) {
        errEl.textContent = err?.message || "Could not start swarm.";
        errEl.classList.remove("hidden");
      }
    }
  });
}

export function openNewSessionModal(ctx, container, draft = {}) {
  if (draft?.swarmMode) {
    return openNewSwarmModal(ctx, container, draft);
  }
  const { state, api, openModal, closeModal, refreshSession } = ctx;
  const active = (state.sessions || []).find((s) => s.id === state.activeSessionId) || state.sessions?.[0] || null;
  const defaultPath = pickDefaultProjectPath(state, active, draft.path);
  const sbEnabled = areSandboxesEnabled(state);
  const canSwarm = state?.me?.kind === "human" && state?.boardAvailable !== false;
  let selectedSandbox =
    sbEnabled && (draft.sandbox !== undefined ? Boolean(draft.sandbox) : Boolean(state.preferSandbox));
  const backends = getBackendsList(state);
  let selectedBackend =
    draft.backend ||
    (!selectedSandbox && state.preferredBackend && backends.some((b) => b.id === state.preferredBackend)
      ? state.preferredBackend
      : "native");
  const curBackendMeta = () => backends.find((b) => b.id === selectedBackend) || backends[0];
  if (curBackendMeta()?.sandboxes === false) {
    selectedSandbox = false;
  }
  const initModels = getModelsForBackend(state, selectedBackend);
  const candidateModel =
    draft.model ||
    (selectedBackend === "native" ? state.preferredModel : "") ||
    (active && (active.backend || "native") === selectedBackend ? active.model : "") ||
    initModels[0]?.id ||
    "deepseek-v4.1-flash";
  const defaultModel = initModels.some((m) => m.id === candidateModel) ? candidateModel : initModels[0]?.id || candidateModel;
  const modelList = initModels.length ? initModels : [{ id: defaultModel, label: defaultModel }];
  const backendOpts = renderBackendOptionsHtml(state, selectedBackend, { sandboxed: false });
  const modelOpts = renderModelOptionsHtml(modelList, state.connections, defaultModel);
  const initTitle = draft.title || "";
  const initMode = draft.mode || "bypass";
  const initGrantSpend = Boolean(draft.grantSpend);
  const initSpendUsd = draft.spendUsd !== undefined ? Number(draft.spendUsd) : 10;

  openModal(
    "New Session",
    `
      ${renderCreateModalModeSwitchHtml(false, canSwarm)}
      <form id="new-ses-form" style="display:flex;flex-direction:column;gap:12px;">
        <div class="form-field">
          <label for="ns-path">Project folder</label>
          <div class="ns-path-row">
            <input id="ns-path" class="form-input" type="text" value="${escapeHtml(defaultPath)}">
            <button type="button" class="secondary-btn compact-btn" id="ns-browse-btn">Browse…</button>
          </div>
        </div>
        <div class="form-field">
          <label>Where should this session's edits go?</label>
          <div id="ns-dest-slot">
            ${renderDestinationCardsHtml({
              preferSandbox: selectedSandbox,
              sandboxesEnabled: sbEnabled,
              folderLabel: tildePath(defaultPath),
              idPrefix: "ns-dest",
            })}
          </div>
        </div>
        <div class="form-field">
          <label for="ns-title">Title (optional)</label>
          <input id="ns-title" class="form-input" type="text" value="${escapeHtml(initTitle)}" placeholder="Leave blank to auto-title from first message">
        </div>
        <div style="display:grid;grid-template-columns:minmax(130px,0.8fr) minmax(0,1.2fr);gap:10px;">
          <div class="form-field">
            <label for="ns-backend">Backend</label>
            <select id="ns-backend" class="form-select">${backendOpts}</select>
          </div>
          <div class="form-field">
            <label for="ns-model">Model</label>
            <select id="ns-model" class="form-select">${modelOpts}</select>
          </div>
        </div>
        <div id="ns-backend-note" class="notice-row ${curBackendMeta()?.sandboxes === false ? "" : "hidden"}" style="font-size:12.5px;">
          External CLI drivers (Claude Code and Antigravity) run directly in the project folder.
        </div>
        <div class="form-field">
          <label for="ns-mode">Permissions mode</label>
          <select id="ns-mode" class="form-select">
            <option value="bypass" ${initMode === "bypass" ? "selected" : ""}>Bypass (run tools without prompts; capabilities still gated by grants)</option>
            <option value="default" ${initMode === "default" ? "selected" : ""}>Ask (confirm outward actions)</option>
          </select>
        </div>
        <div class="form-field">
          <label>Optional initial capability grant</label>
          <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;">
            <label style="font-weight:400;"><input type="checkbox" id="ns-grant-spend" ${initGrantSpend ? "checked" : ""}> Can spend up to $</label>
            <input type="number" id="ns-spend-usd" class="form-input" value="${escapeHtml(String(initSpendUsd))}" min="1" step="1" style="width:86px;">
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

  const wireDestCards = () => {
    const slot = document.querySelector("#ns-dest-slot");
    if (!slot) return;
    const cards = Array.from(slot.querySelectorAll("[data-dest-choice]"));
    const applyChoice = (useCopy, { focusCard = false } = {}) => {
      if (useCopy && curBackendMeta()?.sandboxes === false) {
        useCopy = false;
      }
      selectedSandbox = sbEnabled && Boolean(useCopy);
      ctx.setPreferSandbox?.(selectedSandbox);
      syncSidebarDestToggleDom(container, selectedSandbox);
      cards.forEach((c) => {
        const isCopy = c.getAttribute("data-dest-choice") === "copy";
        const isSel = isCopy === selectedSandbox;
        c.classList.toggle("is-selected", isSel);
        c.setAttribute("aria-checked", isSel ? "true" : "false");
        if (focusCard && isSel) c.focus?.();
      });
    };
    cards.forEach((card) => {
      card.addEventListener("click", () => {
        applyChoice(card.getAttribute("data-dest-choice") === "copy");
      });
      card.addEventListener("keydown", (e) => {
        if (["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(e.key)) {
          e.preventDefault();
          applyChoice(!selectedSandbox, { focusCard: true });
        }
      });
    });
  };
  wireDestCards();

  document.querySelector("#ns-backend")?.addEventListener("change", (e) => {
    selectedBackend = e.target.value || "native";
    ctx.setPreferredBackend?.(selectedBackend);
    const nextModels = getModelsForBackend(state, selectedBackend);
    const nextDefault =
      (selectedBackend === "native" && state.preferredModel && nextModels.some((m) => m.id === state.preferredModel)
        ? state.preferredModel
        : nextModels[0]?.id) || "";
    const modelSel = document.querySelector("#ns-model");
    if (modelSel) {
      modelSel.innerHTML = renderModelOptionsHtml(nextModels, state.connections, nextDefault);
      if (nextDefault) modelSel.value = nextDefault;
    }
    const noteEl = document.querySelector("#ns-backend-note");
    const noSandbox = curBackendMeta()?.sandboxes === false;
    noteEl?.classList.toggle("hidden", !noSandbox);
    if (noSandbox && selectedSandbox) {
      selectedSandbox = false;
      const slot = document.querySelector("#ns-dest-slot");
      slot?.querySelectorAll("[data-dest-choice]").forEach((c) => {
        const isDirect = c.getAttribute("data-dest-choice") === "direct";
        c.classList.toggle("is-selected", isDirect);
        c.setAttribute("aria-checked", isDirect ? "true" : "false");
      });
    }
  });

  document.querySelector('[data-ns-tab="swarm"]')?.addEventListener("click", () => {
    const curPath = (document.querySelector("#ns-path")?.value || defaultPath).trim() || defaultPath;
    const curModel = document.querySelector("#ns-model")?.value || defaultModel;
    const curTitle = (document.querySelector("#ns-title")?.value || "").trim();
    openNewSwarmModal(ctx, container, {
      path: curPath,
      model: curModel,
      models: [curModel, curModel, curModel],
      subject: curTitle,
    });
  });

  document.querySelector("#ns-path")?.addEventListener("input", (e) => {
    const raw = (e.target.value || "").trim();
    const label = raw ? tildePath(raw) : "this folder";
    const slot = document.querySelector("#ns-dest-slot");
    if (!slot) return;
    slot.querySelectorAll(".dest-folder-label, .dest-direct-only-note code").forEach((el) => {
      el.textContent = label;
    });
  });

  document.querySelector("#ns-browse-btn")?.addEventListener("click", () => {
    const snapDraft = {
      path: (document.querySelector("#ns-path")?.value || defaultPath).trim() || defaultPath,
      sandbox: selectedSandbox,
      title: document.querySelector("#ns-title")?.value || "",
      backend: document.querySelector("#ns-backend")?.value || selectedBackend,
      model: document.querySelector("#ns-model")?.value || defaultModel,
      mode: document.querySelector("#ns-mode")?.value || "bypass",
      grantSpend: Boolean(document.querySelector("#ns-grant-spend")?.checked),
      spendUsd: Number(document.querySelector("#ns-spend-usd")?.value || 10),
    };
    openFolderBrowserModal(ctx, container, {
      initialPath: snapDraft.path,
      onPickFolder: (pickedPath) => {
        openNewSessionModal(ctx, container, { ...snapDraft, path: pickedPath });
      },
      onCancel: () => {
        openNewSessionModal(ctx, container, snapDraft);
      },
    });
  });

  document.querySelector("#ns-cancel")?.addEventListener("click", closeModal);
  document.querySelector("#new-ses-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const path = normalizeProjectPath(document.querySelector("#ns-path").value.trim() || "/home/iodide/ligand");
    saveLastProjectPath(path);
    const sandbox = sbEnabled && Boolean(selectedSandbox);
    if (sbEnabled) {
      ctx.setPreferSandbox?.(sandbox);
      syncSidebarDestToggleDom(container, sandbox);
    }
    const placement = { kind: "tin", path };
    const grants = [];
    if (document.querySelector("#ns-grant-spend").checked) {
      grants.push({ kind: "spend", budget_usd: Number(document.querySelector("#ns-spend-usd").value || 10), spent_usd: 0 });
    }
    const rawTitle = document.querySelector("#ns-title").value.trim();
    const chosenBackend = document.querySelector("#ns-backend")?.value || selectedBackend || "native";
    const payload = {
      model: document.querySelector("#ns-model").value,
      ...(chosenBackend !== "native" ? { backend: chosenBackend } : {}),
      placement,
      sandbox,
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
      state.locationPopoverOpen = false;
      state.locationThrowAwayExpanded = false;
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
