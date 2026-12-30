import { LigandApi, applyItemUpdate, insertItemBySeq, sortItemsBySeq } from "./api.js";
import { escapeHtml, normalizeSlug, slugToTitle } from "./markdown.js";
import { renderHarnessView, patchHarnessStream, openNewSwarmModal } from "./harness.js";
import { openPromptsModal, notifyPromptUpdated, upsertSessionProposal, patchSessionProposal } from "./prompts.js";
import { ensureSessionContext, invalidateSessionContext } from "./context.js";
import { openSearchModal, toggleSearchModal } from "./search.js";
import { renderWikiView } from "./wiki.js";
import {
  renderBoardView,
  handleBoardSseEvent,
  totalBoardUnread,
  upsertSwarmInState,
  patchSwarmInState,
} from "./board.js";
import { renderCalendarView } from "./calendar.js";
import { renderUsageView } from "./usage.js";

const api = new LigandApi();
const now = new Date();

function loadPreferredModel() {
  try {
    return (typeof localStorage !== "undefined" && localStorage.getItem("ligand_preferred_model")) || "";
  } catch (_) {
    return "";
  }
}

function loadPreferredBackend() {
  try {
    return (typeof localStorage !== "undefined" && localStorage.getItem("ligand_preferred_backend")) || "native";
  } catch (_) {
    return "native";
  }
}

function loadPinnedProjects() {
  try {
    if (typeof localStorage === "undefined") return [];
    const raw = localStorage.getItem("ligand_pinned_projects");
    const parsed = raw ? JSON.parse(raw) : [];
    return Array.isArray(parsed)
      ? parsed.filter((p) => p && typeof p.path === "string" && p.path.trim())
      : [];
  } catch (_) {
    return [];
  }
}

function loadInspectorOpen() {
  try {
    if (typeof localStorage !== "undefined") {
      const raw = localStorage.getItem("ligand_inspector_open");
      if (raw === "0" || raw === "false") return false;
      if (raw === "1" || raw === "true") return true;
    }
    if (typeof window !== "undefined" && typeof window.innerWidth === "number") {
      return window.innerWidth >= 1160;
    }
    return true;
  } catch (_) {
    return true;
  }
}

function loadInitialOpenDetails() {
  try {
    if (typeof window !== "undefined" && typeof window.innerWidth === "number" && window.innerWidth <= 820) {
      return new Set();
    }
  } catch (_) {
    // ignore
  }
  return new Set(["steps-pinned"]);
}

function loadPreferSandbox() {
  try {
    if (typeof localStorage !== "undefined") {
      const raw = localStorage.getItem("ligand_prefer_sandbox");
      return raw === "1" || raw === "true";
    }
    return false;
  } catch (_) {
    return false;
  }
}

const state = {
  me: null,
  features: { sandboxes: false },
  participants: [],
  connections: [],
  models: [],
  backends: [],
  projects: [],
  pendingMerges: [],
  preferSandbox: loadPreferSandbox(),
  preferredModel: loadPreferredModel(),
  preferredBackend: loadPreferredBackend(),
  pinnedProjects: loadPinnedProjects(),
  collapsedProjects: new Set(),
  archivedExpanded: false,
  sessions: [],
  activeSessionId: null,
  itemsBySession: new Map(),
  windowFloorBySession: new Map(),
  turnToSession: new Map(),
  proposalsBySession: new Map(),
  projectErrorsBySession: new Map(),
  contextBySession: new Map(),
  contextLoadingBySession: new Set(),
  contextNoticeBySession: new Map(),
  knownWikiSlugs: new Set(),
  wikiSummaryCache: new Map(),
  currentWikiPage: null,
  boardAvailable: null,
  boardThreads: [],
  boardMore: false,
  boardActiveTag: "",
  boardTagThreads: [],
  boardTagMore: false,
  boardClosed: "",
  boardNewDraft: { subject: "", body: "", clientId: "" },
  boardReplyDrafts: new Map(),
  boardOpenThread: null,
  swarms: [],
  swarmLimitsOpenId: null,
  swarmConfirmEndId: null,
  swarmStripError: null,
  presence: new Map(),
  composerContext: null,
  composerDraft: "",
  pendingInputClientId: null,
  pendingAttachments: [],
  stepsExpanded: true,
  openDetails: loadInitialOpenDetails(),
  streamPinnedToBottom: true,
  inspectorOpen: loadInspectorOpen(),
  mobileSidebarOpen: false,
  locationPopoverOpen: false,
  locationThrowAwayExpanded: false,
  locationPopoverError: null,
  notesEditingSessionId: null,
  notesDraft: "",
  notesBaseValue: "",
  calYear: now.getUTCFullYear(),
  calMonth: now.getUTCMonth(),
};

function setInspectorOpen(open) {
  state.inspectorOpen = Boolean(open);
  try {
    if (typeof localStorage !== "undefined") {
      localStorage.setItem("ligand_inspector_open", state.inspectorOpen ? "1" : "0");
    }
  } catch (_) {}
}

function setPreferSandbox(enabled) {
  state.preferSandbox = Boolean(enabled);
  try {
    if (typeof localStorage !== "undefined") {
      localStorage.setItem("ligand_prefer_sandbox", state.preferSandbox ? "1" : "0");
    }
  } catch (_) {}
}

function setPreferredModel(modelId) {
  const val = String(modelId || "").trim();
  state.preferredModel = val;
  try {
    if (typeof localStorage !== "undefined") {
      if (val) localStorage.setItem("ligand_preferred_model", val);
      else localStorage.removeItem("ligand_preferred_model");
    }
  } catch (_) {}
}

function setPreferredBackend(backendId) {
  const val = String(backendId || "native").trim() || "native";
  state.preferredBackend = val;
  try {
    if (typeof localStorage !== "undefined") {
      localStorage.setItem("ligand_preferred_backend", val);
    }
  } catch (_) {}
}

function pinProject({ path, name, is_git = false }) {
  const norm = String(path || "").trim().replace(/\/+$/, "") || "/";
  const label = name || (norm === "/" ? "/" : norm.split("/").pop() || norm);
  const existingIdx = state.pinnedProjects.findIndex((p) => p.path === norm);
  const entry = { path: norm, name: label, is_git: Boolean(is_git) };
  if (existingIdx >= 0) {
    state.pinnedProjects[existingIdx] = entry;
  } else {
    state.pinnedProjects.unshift(entry);
  }
  try {
    if (typeof localStorage !== "undefined") {
      localStorage.setItem("ligand_pinned_projects", JSON.stringify(state.pinnedProjects));
    }
  } catch (_) {}
}

function ensurePreferredModel() {
  if (!state.preferredModel && state.models.length) {
    state.preferredModel = state.models[0].id;
  }
}

const hasDom = typeof document !== "undefined";
const mainView = hasDom ? document.getElementById("main-view") : null;
const connPill = hasDom ? document.getElementById("conn-pill") : null;
const demoBanner = hasDom ? document.getElementById("demo-banner") : null;
const modalBackdrop = hasDom ? document.getElementById("modal-backdrop") : null;
const modalTitle = hasDom ? document.getElementById("modal-title") : null;
const modalBody = hasDom ? document.getElementById("modal-body") : null;
const selectionBtn = hasDom ? document.getElementById("selection-ask-btn") : null;

// --- Theme ---
function initTheme() {
  const saved = localStorage.getItem("ligand_theme");
  if (saved === "light" || saved === "dark") {
    document.documentElement.setAttribute("data-theme", saved);
  }
  document.getElementById("theme-btn")?.addEventListener("click", () => {
    const cur = document.documentElement.getAttribute("data-theme");
    const prefersDark = window.matchMedia("(prefers-color-scheme: dark)").matches;
    const next = cur ? (cur === "dark" ? "light" : "dark") : prefersDark ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    localStorage.setItem("ligand_theme", next);
  });
}

// --- Modal helpers ---
let modalCloseCallback = null;

function runModalCloseCallback() {
  if (typeof modalCloseCallback === "function") {
    const fn = modalCloseCallback;
    modalCloseCallback = null;
    try {
      fn();
    } catch (_) {}
  }
}

function onModalClose(fn) {
  modalCloseCallback = typeof fn === "function" ? fn : null;
}

function openModal(title, html) {
  runModalCloseCallback();
  modalTitle.textContent = title;
  modalBody.innerHTML = html;
  const isSearch = Boolean(modalBody.querySelector(".search-palette-root"));
  const card = modalBackdrop?.querySelector(".modal-card");
  if (card) {
    card.classList.toggle("modal-card-wide", Boolean(modalBody.querySelector(".recall-reader-root")));
    card.classList.toggle("modal-card-search", isSearch);
  }
  modalBackdrop.classList.toggle("modal-backdrop-search", isSearch);
  modalBackdrop.classList.remove("hidden");
}

function closeModal() {
  runModalCloseCallback();
  modalBackdrop.classList.add("hidden");
  modalBackdrop.classList.remove("modal-backdrop-search");
  const card = modalBackdrop?.querySelector(".modal-card");
  card?.classList.remove("modal-card-wide");
  card?.classList.remove("modal-card-search");
  modalBody.innerHTML = "";
}

// --- Interactive Toast Notifications (e.g. Archive Undo) ---
function showToast({ message = "", actionLabel = "", onAction = null, durationMs = 7000, tone = "" } = {}) {
  if (!hasDom || !message) return null;
  let stack = document.getElementById("toast-stack");
  if (!stack && document.body) {
    stack = document.createElement("div");
    stack.id = "toast-stack";
    stack.className = "toast-stack";
    stack.setAttribute("role", "status");
    stack.setAttribute("aria-live", "polite");
    document.body.appendChild(stack);
  }
  if (!stack) return null;

  const toast = document.createElement("div");
  toast.className = `toast-item${tone ? ` toast-${tone}` : ""}`;
  toast.innerHTML = `
    <span class="toast-msg">${escapeHtml(message)}</span>
    <span class="toast-actions">
      ${actionLabel ? `<button type="button" class="toast-action-btn">${escapeHtml(actionLabel)}</button>` : ""}
      <button type="button" class="toast-dismiss-btn" aria-label="Dismiss" title="Dismiss">✕</button>
    </span>
  `;

  let timer = null;
  const dismiss = () => {
    if (timer) {
      clearTimeout(timer);
      timer = null;
    }
    toast.remove();
  };

  if (actionLabel && typeof onAction === "function") {
    const actionBtn = toast.querySelector(".toast-action-btn");
    actionBtn?.addEventListener("click", async () => {
      actionBtn.disabled = true;
      try {
        await onAction();
      } finally {
        dismiss();
      }
    });
  }
  toast.querySelector(".toast-dismiss-btn")?.addEventListener("click", dismiss);

  // The composer / read-only footer holds Send and the recovery buttons: sit above it, not on top of it.
  const footer = mainView?.querySelector(".composer-wrap");
  const footerTop = footer ? footer.getBoundingClientRect().top : 0;
  stack.style.bottom = footerTop > 0 ? `${Math.round(window.innerHeight - footerTop + 10)}px` : "";

  stack.appendChild(toast);
  if (durationMs > 0) {
    timer = setTimeout(dismiss, durationMs);
  }
  return { element: toast, dismiss };
}

if (hasDom) {
  document.getElementById("modal-close")?.addEventListener("click", closeModal);
  modalBackdrop?.addEventListener("click", (e) => {
    if (e.target === modalBackdrop) closeModal();
  });
  document.getElementById("btn-topbar-search")?.addEventListener("click", () => {
    openSearchModal(buildCtx());
  });
  window.addEventListener("keydown", (e) => {
    if ((e.metaKey || e.ctrlKey) && !e.altKey && String(e.key || "").toLowerCase() === "k") {
      e.preventDefault();
      toggleSearchModal(buildCtx());
      return;
    }
    if (e.key === "Escape" && !e.isComposing && !modalBackdrop.classList.contains("hidden")) closeModal();
  });
}

// --- Redlink Sheet ("Create" or "Ask Harness to draft") ---
function askHarnessToDraft(slug) {
  closeModal();
  const cleanSlug = normalizeSlug(slug);
  state.composerContext = {
    view: "wiki",
    slug: cleanSlug,
    rev: "",
    selection: `Redlink stub request for [[${cleanSlug}]]`,
  };
  state.composerDraft = `Please draft a concise Wikipedia-style stub for [[${cleanSlug}]] using what we already know in the wiki and calendar.`;
  state.pendingInputClientId = null;
  navigate("#/harness");
}

function openRedlinkSheet(slug) {
  const cleanSlug = normalizeSlug(slug);
  const title = slugToTitle(cleanSlug);
  openModal(
    `Missing Page: ${title}`,
    `
      <p style="margin:0;color:var(--text-secondary);">
        <code>[[${escapeHtml(cleanSlug)}]]</code> does not exist yet. Would you like to create it directly or ask the Harness to draft it?
      </p>
      <div style="display:flex;gap:10px;flex-wrap:wrap;justify-content:flex-end;margin-top:6px;">
        <button type="button" class="secondary-btn" id="rl-create">Create manually</button>
        <button type="button" class="primary-btn" id="rl-draft">Ask Harness to draft [[${escapeHtml(cleanSlug)}]]</button>
      </div>
    `
  );
  document.getElementById("rl-create")?.addEventListener("click", () => {
    closeModal();
    navigate(`#/wiki:create?slug=${encodeURIComponent(cleanSlug)}`);
  });
  document.getElementById("rl-draft")?.addEventListener("click", () => {
    askHarnessToDraft(cleanSlug);
  });
}

// --- Participant & Connection Modal ---
if (hasDom) document.getElementById("actor-btn")?.addEventListener("click", () => {
  const actorOpts = (state.participants || [])
    .map(
      (p) =>
        `<option value="${escapeHtml(p.id)}" ${p.id === api.demoActor ? "selected" : ""}>${escapeHtml(p.display)} (${escapeHtml(p.id)})</option>`
    )
    .join("");
  const connRowsHtml = (state.connections || [])
    .map(
      (c) =>
        `<div style="display:flex;align-items:center;justify-content:space-between;gap:8px;font-size:12.5px;padding:5px 8px;border:1px solid var(--line);border-radius:var(--radius-sm);background:var(--surface-2);">
          <span><strong>${escapeHtml(c.label || c.id)}</strong> <code style="color:var(--muted);">${escapeHtml(c.kind || "")}</code></span>
          <span class="chip ${c.status === "ok" ? "good" : "warn"}">${escapeHtml(c.status || "unknown")}</span>
        </div>`
    )
    .join("");

  openModal(
    "Participant & Connections",
    `
      <form id="conn-settings-form" style="display:flex;flex-direction:column;gap:12px;">
        ${
          connRowsHtml
            ? `
              <div class="form-field">
                <label>Configured model connections</label>
                <div style="display:flex;flex-direction:column;gap:6px;">${connRowsHtml}</div>
              </div>
            `
            : ""
        }
        ${
          api.demoMode
            ? `
              <div class="form-field">
                <label for="cs-demo-actor">Demo viewer identity (test page owner locks & approvals)</label>
                <select id="cs-demo-actor" class="form-select">${actorOpts}</select>
              </div>
            `
            : ""
        }
        <div class="form-field">
          <label for="cs-token">Bearer token (optional — sliding cookie auth is used by default on tin)</label>
          <input id="cs-token" type="password" class="form-input" value="${escapeHtml(api.token)}" placeholder="ptc_... bearer key">
        </div>
        <div class="form-field">
          <label>System Prompts &amp; House Rules</label>
          <div>
            <button type="button" class="secondary-btn compact-btn" id="cs-edit-prompts">Edit House Rules &amp; Base Prompt…</button>
          </div>
        </div>
        <div style="display:flex;justify-content:flex-end;gap:8px;">
          <button type="button" class="secondary-btn" id="cs-cancel">Cancel</button>
          <button type="submit" class="primary-btn">Save</button>
        </div>
      </form>
    `
  );
  document.getElementById("cs-cancel")?.addEventListener("click", closeModal);
  document.getElementById("cs-edit-prompts")?.addEventListener("click", () => {
    const activeSes = (state.sessions || []).find((s) => s.id === state.activeSessionId) || null;
    openPromptsModal(buildCtx(), {
      session: activeSes,
      initialTab: "house",
      container: mainView,
    });
  });
  document.getElementById("conn-settings-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const demoSel = document.getElementById("cs-demo-actor");
    if (demoSel) {
      api.setDemoActor(demoSel.value);
    }
    const tokEl = document.getElementById("cs-token");
    if (tokEl && tokEl.value.trim() !== api.token) {
      await api.setToken(tokEl.value);  // also sets the HttpOnly cookie SSE needs
      location.reload();
      return;
    }
    updateActorBadge();
    closeModal();
    await renderCurrentRoute();
  });
});

function updateActorBadge() {
  const lbl = document.getElementById("actor-label");
  if (!lbl) return;
  if (api.demoMode) {
    const ptc = state.participants.find((p) => p.id === api.demoActor);
    lbl.textContent = `${ptc?.handle || "sylvia"} (demo)`;
  } else {
    lbl.textContent = state.me?.handle || state.me?.display || "Sign in";
  }
}

function updateMergeBadges() {
  const sesById = new Map((state.sessions || []).map((s) => [s.id, s]));
  const pendingIds = new Set();
  for (const s of state.sessions || []) {
    if (s?.workspace_status?.pending === true && s?.workspace_status?.state !== "discarded") {
      pendingIds.add(s.id);
    }
  }
  for (const pm of state.pendingMerges || []) {
    const sid = pm?.session;
    if (!sid) continue;
    const live = sesById.get(sid);
    if (live) {
      if (live.workspace_status?.pending === true && live.workspace_status?.state !== "discarded") {
        pendingIds.add(sid);
      }
    } else if (pm.workspace_status?.state !== "discarded" && pm.workspace_status?.pending !== false) {
      pendingIds.add(sid);
    }
  }
  const mergeCount = pendingIds.size;
  const tip = `${mergeCount} unmerged sandbox session${mergeCount === 1 ? "" : "s"}`;
  for (const id of ["nav-merge-badge", "mob-merge-badge"]) {
    const el = document.getElementById(id);
    if (!el) continue;
    el.textContent = String(mergeCount);
    el.title = tip;
    el.classList.toggle("hidden", mergeCount === 0);
  }
}

async function syncPendingMerges({ refresh = false } = {}) {
  try {
    const res = await api.getPendingMerges({ refresh });
    const pending = Array.isArray(res?.pending) ? res.pending : [];
    state.pendingMerges = pending;
    if (refresh) {
      const sesById = new Map((state.sessions || []).map((s) => [s.id, s]));
      for (const pm of pending) {
        const s = sesById.get(pm.session);
        if (s && pm.workspace_status) {
          s.workspace_status = pm.workspace_status;
        }
      }
    }
    updateMergeBadges();
    return res;
  } catch (_) {
    updateMergeBadges();
    return { count: 0, pending: [] };
  }
}

function updateApprovalBadges() {
  let pendingCount = 0;
  for (const s of state.sessions) {
    if (s.state === "awaiting_approval") pendingCount += 1;
  }
  for (const items of state.itemsBySession.values()) {
    for (const it of items) {
      if (it.type === "approval" && !it.decision) {
        pendingCount = Math.max(pendingCount, 1);
      }
    }
  }
  for (const id of ["nav-approval-badge", "mob-approval-badge"]) {
    const el = document.getElementById(id);
    if (!el) continue;
    el.textContent = String(pendingCount);
    el.classList.toggle("hidden", pendingCount === 0);
  }
}

function updateBoardBadges() {
  if (!hasDom) return;
  const disabled = state.boardAvailable === false;
  document.querySelectorAll('[data-nav="board"]').forEach((el) => {
    el.classList.toggle("hidden", disabled);
  });
  const unread = disabled ? 0 : totalBoardUnread(state);
  const tip = `${unread} unread board post${unread === 1 ? "" : "s"}`;
  for (const id of ["nav-board-badge", "mob-board-badge"]) {
    const el = document.getElementById(id);
    if (!el) continue;
    el.textContent = String(unread);
    el.title = tip;
    el.classList.toggle("hidden", unread === 0);
  }
}

function updateConnPill(mode) {
  if (!connPill) return;
  if (mode === "live") {
    connPill.textContent = "● live";
    connPill.className = "status-pill live";
    demoBanner?.classList.add("hidden");
  } else if (mode === "demo") {
    connPill.textContent = "◇ demo fixtures";
    connPill.className = "status-pill warn";
    demoBanner?.classList.remove("hidden");
  } else if (mode === "reconnecting") {
    connPill.textContent = "↻ reconnecting…";
    connPill.className = "status-pill warn";
  } else if (mode === "unauthorized") {
    connPill.textContent = "🔒 key needed";
    connPill.className = "status-pill warn";
  } else {
    connPill.textContent = "offline";
    connPill.className = "status-pill bad";
  }
}

// --- Route Parsing ---
function safeDecode(str) {
  try {
    return decodeURIComponent(str);
  } catch (_) {
    return str;
  }
}

export function parseHashRoute(hashStr) {
  const raw = (hashStr || "#/harness").replace(/^#/, "");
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
  if (pathPart.startsWith("/board")) {
    const segs = pathPart.split("/").filter(Boolean); // ["board", postId?]
    const rawNum = segs[1] ? safeDecode(segs[1]).trim() : "";
    const postId = /^\d{1,15}$/.test(rawNum) ? Number(rawNum) : null;
    return {
      tab: "board",
      postId,
      composeNew: false,
      query: params.get("q") || "",
      tag: params.get("tag") || "",
    };
  }
  if (pathPart.startsWith("/calendar")) {
    return { tab: "calendar" };
  }
  if (pathPart.startsWith("/usage")) {
    const rawGroup = params.get("group") || "day";
    const group = ["day", "session", "model"].includes(rawGroup) ? rawGroup : "day";
    return {
      tab: "usage",
      group,
      since: params.get("since") || "",
      until: params.get("until") || "",
      session: params.get("session") || "",
    };
  }
  if (pathPart.startsWith("/wiki:index")) {
    return { tab: "wiki", subview: "index", query: params.get("q") || "" };
  }
  if (pathPart.startsWith("/wiki:recent")) {
    return { tab: "wiki", subview: "recent" };
  }
  if (pathPart.startsWith("/wiki:create")) {
    return { tab: "wiki", subview: "create", querySlug: params.get("slug") || "" };
  }
  if (pathPart.startsWith("/wiki")) {
    const segs = pathPart.split("/").filter(Boolean); // ["wiki", slug?, sub?]
    if (!segs[1]) {
      return {
        tab: "wiki",
        slug: "",
        subview: "home",
        query: params.get("q") || "",
        noRedirect: false,
      };
    }
    const slug = safeDecode(segs[1]);
    const subview = segs[2] || "article";
    return {
      tab: "wiki",
      slug,
      subview,
      rev: params.get("rev") || "",
      fromRev: params.get("from") || "",
      toRev: params.get("to") || "",
      noRedirect: params.get("redirect") === "no" || params.get("no_redirect") === "1",
    };
  }
  return { tab: "harness" };
}

function navigate(hash) {
  if (window.location.hash === hash) {
    renderCurrentRoute();
  } else {
    window.location.hash = hash;
  }
}

function setContextPill(pill) {
  state.composerContext = pill;
}

async function refreshSession(sessionId) {
  if (!sessionId) return;
  const [data, proposalsRes] = await Promise.all([
    api.getSession(sessionId),
    api.listProjectProposals({ sessionId }).catch(() => null),
  ]);
  if (typeof data?.event_seq === "number") {
    api.noteEventSeq(data.event_seq);
  }
  const ses = data.session || data;
  if (proposalsRes && Array.isArray(proposalsRes.proposals)) {
    state.proposalsBySession.set(ses.id, proposalsRes.proposals);
  }
  const snapItems = sortItemsBySeq(Array.isArray(data.items) ? [...data.items] : []);
  let minSeq = Number.POSITIVE_INFINITY;
  let maxSeq = -1;
  for (const it of snapItems) {
    if (typeof it?.seq === "number" && Number.isFinite(it.seq)) {
      if (it.seq < minSeq) minSeq = it.seq;
      if (it.seq > maxSeq) maxSeq = it.seq;
    }
  }
  if (snapItems.length >= 200 && Number.isFinite(minSeq) && minSeq > 1) {
    state.windowFloorBySession.set(ses.id, minSeq);
  } else {
    state.windowFloorBySession.delete(ses.id);
  }
  const prevItems = state.itemsBySession.get(ses.id) || [];
  const snapIds = new Set(snapItems.map((i) => i.id));
  for (const prev of prevItems) {
    if (
      prev?.id &&
      !snapIds.has(prev.id) &&
      typeof prev.seq === "number" &&
      maxSeq >= 0 &&
      prev.seq > maxSeq
    ) {
      snapItems.push(prev);
      snapIds.add(prev.id);
    }
  }
  const items = sortItemsBySeq(snapItems);
  if (data.pending_approval && !items.some((i) => i.type === "approval" && i.id === data.pending_approval.id)) {
    items.push({ type: "approval", ...data.pending_approval });
  }
  const idx = state.sessions.findIndex((s) => s.id === ses.id);
  if (idx >= 0) state.sessions[idx] = ses;
  else state.sessions.unshift(ses);
  state.itemsBySession.set(ses.id, items);
  updateApprovalBadges();
  updateMergeBadges();
  if (parseHashRoute(window.location.hash).tab === "harness" && state.activeSessionId === ses.id) {
    // Not awaited with the session: it may be slow the first time, and one loader keeps answers in order.
    ensureSessionContext(mainView, buildCtx(), ses.id, { force: true });
  } else {
    invalidateSessionContext(state, ses.id);
  }
  if (parseHashRoute(window.location.hash).tab === "harness") {
    renderHarnessView(mainView, buildCtx());
  }
}

async function fullSync() {
  const [sessions, wikiIdx, projects, pendingRes, boardRes, swarmsRes] = await Promise.all([
    api.listSessions().catch(() => []),
    api.listWikiIndex().catch(() => []),
    api.listProjects().catch(() => []),
    api.getPendingMerges().catch(() => ({ count: 0, pending: [] })),
    api
      .listBoardThreads({ limit: 30 })
      .then((res) => ({ ok: true, res }))
      .catch((err) => ({ ok: false, status: err?.status || 0 })),
    state.me?.kind === "human" ? api.listSwarms().catch(() => null) : Promise.resolve(null),
  ]);
  state.sessions = Array.isArray(sessions) ? sessions : sessions?.sessions || [];
  state.projects = Array.isArray(projects) ? projects : projects?.projects || [];
  state.pendingMerges = Array.isArray(pendingRes?.pending) ? pendingRes.pending : [];
  if (swarmsRes && Array.isArray(swarmsRes.swarms)) {
    state.swarms = [];
    for (const sw of swarmsRes.swarms) {
      upsertSwarmInState(state, sw);
    }
  }
  if (boardRes?.ok) {
    state.boardAvailable = true;
    const incoming = Array.isArray(boardRes.res?.threads) ? boardRes.res.threads : [];
    const prevById = new Map((state.boardThreads || []).map((t) => [Number(t.id), t]));
    const merged = incoming.map((t) => {
      const prev = prevById.get(Number(t.id));
      if (prev?.last?.id && t?.last?.id && Number(prev.last.id) > Number(t.last.id)) {
        return prev;
      }
      return t;
    });
    for (const prev of state.boardThreads || []) {
      if (!merged.some((t) => Number(t.id) === Number(prev.id)) && prev?.last?.id && incoming[0]?.last?.id && Number(prev.last.id) > Number(incoming[0].last.id)) {
        merged.unshift(prev);
      }
    }
    merged.sort((a, b) => Number(b.last?.id || b.id || 0) - Number(a.last?.id || a.id || 0));
    state.boardThreads = merged;
    state.boardMore = Boolean(boardRes.res?.more);
    state.boardClosed = boardRes.res?.closed ? String(boardRes.res.closed) : "";
    for (const sw of state.swarms || []) {
      upsertSwarmInState(state, sw);
    }
  } else if (boardRes?.status === 404) {
    state.boardAvailable = false;
    state.boardThreads = [];
    state.boardMore = false;
    state.boardClosed = "";
  }
  for (const pg of Array.isArray(wikiIdx) ? wikiIdx : wikiIdx?.pages || []) {
    if (pg.slug) state.knownWikiSlugs.add(pg.slug);
    const summary = pg.summary ?? pg.frontmatter?.summary ?? "";
    if (pg.slug && summary) state.wikiSummaryCache.set(pg.slug, summary);
  }
  if (!state.activeSessionId && state.sessions[0]) {
    const firstNonArchived = state.sessions.find((s) => !s.archived) || state.sessions[0];
    state.activeSessionId = firstNonArchived.id;
  }
  if (state.activeSessionId) {
    await refreshSession(state.activeSessionId).catch(() => {});
  }
  updateApprovalBadges();
  updateMergeBadges();
  updateBoardBadges();
}

async function selectSession(sessionId, { pinToBottom = true } = {}) {
  if (!sessionId) return;
  state.activeSessionId = sessionId;
  state.mobileSidebarOpen = false;
  state.locationPopoverOpen = false;
  state.locationThrowAwayExpanded = false;
  state.locationPopoverError = null;
  state.streamPinnedToBottom = Boolean(pinToBottom);
  if (typeof window !== "undefined" && parseHashRoute(window.location.hash).tab !== "harness") {
    window.location.hash = "#/harness";
    document.querySelectorAll("[data-nav]").forEach((el) => {
      el.classList.toggle("active", el.getAttribute("data-nav") === "harness");
    });
    document.getElementById("app")?.classList.add("route-harness");
  }
  await refreshSession(sessionId);
}

function buildCtx() {
  return {
    state,
    api,
    openModal,
    closeModal,
    onModalClose,
    showToast,
    navigate,
    refreshSession,
    selectSession,
    renderHarness: () => {
      if (mainView) renderHarnessView(mainView, buildCtx());
    },
    openSearchModal: (opts) => openSearchModal(buildCtx(), opts),
    openNewSwarmModal: (draft) => openNewSwarmModal(buildCtx(), mainView, draft),
    upsertSwarm: (sw) => upsertSwarmInState(state, sw),
    patchSwarm: (id, patch) => patchSwarmInState(state, id, patch),
    setContextPill,
    setPreferredModel,
    setPreferredBackend,
    setPreferSandbox,
    setInspectorOpen,
    syncPendingMerges,
    updateMergeBadges,
    updateBoardBadges,
    pinProject,
    openRedlinkSheet,
    askHarnessToDraft,
  };
}

async function renderCurrentRoute() {
  document.getElementById("wiki-popover")?.classList.add("hidden");
  selectionBtn?.classList.add("hidden");

  const route = parseHashRoute(window.location.hash);
  document.querySelectorAll("[data-nav]").forEach((el) => {
    el.classList.toggle("active", el.getAttribute("data-nav") === route.tab);
  });

  // Viewport-locked shell only for the harness (its panes scroll internally); wiki/calendar use window scroll.
  document.getElementById("app")?.classList.toggle("route-harness", route.tab === "harness");

  if (route.tab !== "harness") {
    state.locationPopoverOpen = false;
    state.locationThrowAwayExpanded = false;
    state.locationPopoverError = null;
  }

  const ctx = buildCtx();
  if (route.tab === "board") {
    await renderBoardView(mainView, ctx, route);
  } else if (route.tab === "wiki") {
    await renderWikiView(mainView, ctx, route);
  } else if (route.tab === "calendar") {
    await renderCalendarView(mainView, ctx);
  } else if (route.tab === "usage") {
    await renderUsageView(mainView, ctx, route);
  } else {
    renderHarnessView(mainView, ctx);
  }
}

// --- Live SSE Handling (docs/wire.md + Server v0) ---
function handleSseEvent(type, data) {
  if (type === "stream.resync") {
    fullSync().then(() => renderCurrentRoute());
    return;
  }

  if (type === "participant.created" && data?.id) {
    if (!state.participants.some((p) => p.id === data.id)) {
      state.participants.push(data);
    }
    return;
  }

  if (type === "session.created" && data?.id) {
    if (!state.sessions.some((s) => s.id === data.id)) {
      state.sessions.unshift(data);
      if (!state.activeSessionId) state.activeSessionId = data.id;
      updateMergeBadges();
      if (parseHashRoute(window.location.hash).tab === "harness") {
        const ctx = buildCtx();
        if (!patchHarnessStream(mainView, ctx, { kind: "session.created", data })) {
          renderHarnessView(mainView, ctx);
        }
      }
    }
    return;
  }

  if (type === "session.merge") {
    syncPendingMerges().then(() => {
      if (parseHashRoute(window.location.hash).tab === "harness") {
        const ctx = buildCtx();
        patchHarnessStream(mainView, ctx, { kind: "session.merge", data });
      }
    });
    return;
  }

  if (type === "turn.started" && data?.id && data?.session) {
    state.turnToSession.set(data.id, data.session);
    return;
  }

  if (type === "turn.ended") {
    return;
  }

  if (type === "session.updated" && data?.id) {
    const ses = state.sessions.find((s) => s.id === data.id);
    if (ses && data.patch) {
      Object.assign(ses, data.patch);
      if ("workspace_status" in data.patch) {
        const ws = ses.workspace_status;
        if (!ws || ws.state === "discarded" || !ws.pending) {
          state.pendingMerges = (state.pendingMerges || []).filter((pm) => pm.session !== ses.id);
        }
      }
      updateApprovalBadges();
      updateMergeBadges();
      const curTab = parseHashRoute(window.location.hash).tab;
      if (curTab === "harness") {
        const ctx = buildCtx();
        if (!patchHarnessStream(mainView, ctx, { kind: "session.updated", session: ses, patch: data.patch })) {
          if (state.activeSessionId === ses.id) {
            renderHarnessView(mainView, ctx);
          }
        }
      } else if (
        curTab === "board" &&
        ses.swarm?.id &&
        ("state" in data.patch || "workspace_status" in data.patch || "model" in data.patch || "backend" in data.patch)
      ) {
        handleBoardSseEvent(mainView, buildCtx(), "swarm.member_session_updated", { session: ses });
      }
    }
    return;
  }

  if (type === "item.created" && data?.id) {
    const sid = data.session || state.turnToSession.get(data.turn) || state.activeSessionId;
    if (!sid) return;
    const list = state.itemsBySession.get(sid) || [];
    const floorSeq = state.windowFloorBySession.get(sid) || 0;
    const { inserted } = insertItemBySeq(list, data, { floorSeq });
    if (inserted) {
      state.itemsBySession.set(sid, list);
      if (parseHashRoute(window.location.hash).tab === "harness" && state.activeSessionId === sid) {
        const ctx = buildCtx();
        if (!patchHarnessStream(mainView, ctx, { kind: "item.created", item: data })) {
          renderHarnessView(mainView, ctx);
        }
      }
    }
    return;
  }

  if (type === "item.updated" && data?.id) {
    for (const [sid, list] of state.itemsBySession.entries()) {
      const idx = list.findIndex((x) => x.id === data.id);
      if (idx >= 0) {
        list[idx] = applyItemUpdate(list[idx], data);
        if (parseHashRoute(window.location.hash).tab === "harness" && state.activeSessionId === sid) {
          const ctx = buildCtx();
          if (!patchHarnessStream(mainView, ctx, { kind: "item.updated", item: list[idx], payload: data })) {
            renderHarnessView(mainView, ctx);
          }
        }
        break;
      }
    }
    return;
  }

  if ((type === "approval.requested" || type === "approval.resolved") && data?.id) {
    const sid = data.session || state.activeSessionId;
    let item = null;
    if (sid) {
      const list = state.itemsBySession.get(sid) || [];
      const idx = list.findIndex((x) => x.type === "approval" && x.id === data.id);
      item = { type: "approval", ...data };
      if (idx >= 0) list[idx] = item;
      else list.push(item);
      state.itemsBySession.set(sid, list);
    }
    updateApprovalBadges();
    if (parseHashRoute(window.location.hash).tab === "harness" && state.activeSessionId === sid) {
      const ctx = buildCtx();
      if (!patchHarnessStream(mainView, ctx, { kind: "approval", item })) {
        renderHarnessView(mainView, ctx);
      }
    }
    return;
  }

  if (type === "project.proposal" && data?.id && data?.session) {
    upsertSessionProposal(state, data);
    if (parseHashRoute(window.location.hash).tab === "harness" && state.activeSessionId === data.session) {
      const ctx = buildCtx();
      patchHarnessStream(mainView, ctx, { kind: "project.proposals", sessionId: data.session });
    }
    return;
  }

  if (type === "project.proposal.updated" && data?.id && data?.patch) {
    const sid = patchSessionProposal(state, data.id, data.patch) || data.session || state.activeSessionId;
    if (parseHashRoute(window.location.hash).tab === "harness" && sid && state.activeSessionId === sid) {
      const ctx = buildCtx();
      patchHarnessStream(mainView, ctx, { kind: "project.proposals", sessionId: sid });
    }
    return;
  }

  if (type === "project.error" && data?.session) {
    state.projectErrorsBySession.set(data.session, {
      error: data.error || "Project-state pass failed",
      at: new Date().toISOString(),
    });
    if (parseHashRoute(window.location.hash).tab === "harness" && state.activeSessionId === data.session) {
      const ctx = buildCtx();
      patchHarnessStream(mainView, ctx, { kind: "project.error", sessionId: data.session });
    }
    return;
  }

  if (type === "prompt.updated") {
    notifyPromptUpdated(data);
    return;
  }

  if (type === "board.posted" || type === "board.imported" || type === "board.delivered") {
    handleBoardSseEvent(mainView, buildCtx(), type, data);
    return;
  }

  if (type === "swarm.created" && data?.swarm) {
    upsertSwarmInState(state, data.swarm);
    const curTab = parseHashRoute(window.location.hash).tab;
    if (curTab === "board") {
      handleBoardSseEvent(mainView, buildCtx(), type, data);
    } else if (curTab === "harness") {
      patchHarnessStream(mainView, buildCtx(), { kind: "swarm.updated", swarm: data.swarm });
    }
    return;
  }

  if (type === "swarm.updated" && data?.id && data?.patch) {
    patchSwarmInState(state, data.id, data.patch);
    const curTab = parseHashRoute(window.location.hash).tab;
    if (curTab === "board") {
      handleBoardSseEvent(mainView, buildCtx(), type, data);
    } else if (curTab === "harness") {
      patchHarnessStream(mainView, buildCtx(), { kind: "swarm.updated", id: data.id, patch: data.patch });
    }
    return;
  }

  if (type === "context.updated") {
    const sid = data?.session_id || data?.session || null;
    if (!sid) return;
    if (sid === state.activeSessionId && parseHashRoute(window.location.hash).tab === "harness") {
      ensureSessionContext(mainView, buildCtx(), sid, { force: true });
    } else {
      invalidateSessionContext(state, sid);
    }
    return;
  }

  if (type === "wiki.edited" && data?.slug) {
    state.knownWikiSlugs.add(data.slug);
    state.wikiSummaryCache.delete(data.slug);
    const route = parseHashRoute(window.location.hash);
    if (
      route.tab === "wiki" &&
      route.subview !== "edit" &&
      (route.subview === "recent" || route.slug === data.slug)
    ) {
      renderCurrentRoute();
    }
    return;
  }

  if (type === "presence" && data?.participant) {
    state.presence.set(data.participant, data);
    renderPresenceStrip();
  }
}

function renderPresenceStrip() {
  const strip = document.getElementById("presence-strip");
  if (!strip) return;
  const pMap = new Map(state.participants.map((p) => [p.id, p]));
  strip.innerHTML = Array.from(state.presence.values())
    .slice(0, 4)
    .map((pr) => {
      const pt = pMap.get(pr.participant);
      return `<span class="presence-dot" title="Viewing ${escapeHtml(pr.viewing || "harness")}">● ${escapeHtml(
        pt?.display || pr.participant
      )}</span>`;
    })
    .join("");
}

// --- Floating Selection Helper inside Wiki Articles ---
if (hasDom) document.addEventListener("selectionchange", () => {
  if (!selectionBtn) return;
  const sel = window.getSelection();
  if (!sel || sel.isCollapsed || sel.rangeCount === 0) {
    selectionBtn.classList.add("hidden");
    return;
  }
  const text = sel.toString().trim();
  const articleEl = document.getElementById("wiki-article-body");
  if (!text || !articleEl || !articleEl.contains(sel.anchorNode)) {
    selectionBtn.classList.add("hidden");
    return;
  }
  const rect = sel.getRangeAt(0).getBoundingClientRect();
  selectionBtn.style.left = `${Math.max(12, Math.min(window.innerWidth - 220, rect.left))}px`;
  selectionBtn.style.top = `${Math.max(56, rect.top - 38)}px`;
  selectionBtn.classList.remove("hidden");
  selectionBtn.onclick = () => {
    setContextPill({
      view: "wiki",
      slug: articleEl.getAttribute("data-slug") || "",
      rev: articleEl.getAttribute("data-rev") || "",
      selection: text.slice(0, 280),
    });
    sel.removeAllRanges();
    selectionBtn.classList.add("hidden");
    navigate("#/harness");
  };
});

// --- Reconnect button ---
if (hasDom) document.getElementById("reconnect-btn")?.addEventListener("click", async () => {
  const boot = await api.retryLive();
  if (boot.needsAuth) {
    updateConnPill("unauthorized");
    openAuthPrompt();
    return;
  }
  state.me = boot.me;
  state.features = boot.features || { sandboxes: false };
  state.participants = boot.participants;
  state.connections = boot.connections || [];
  state.models = boot.models;
  state.backends = boot.backends || [];
  ensurePreferredModel();
  updateActorBadge();
  updateConnPill(boot.demo ? "demo" : "live");
  api.resetEventCursor();
  await fullSync();
  api.connectEvents({
    after: api.lastEventId,
    onStatus: (st) => updateConnPill(st),
    onEvent: handleSseEvent,
  });
  await renderCurrentRoute();
});

function openAuthPrompt() {
  openModal(
    "Sign in to Ligand",
    `
      <form id="auth-prompt-form" style="display:flex;flex-direction:column;gap:12px;">
        <p style="margin:0;color:var(--text-secondary);font-size:13.5px;">
          Enter your participant bearer key (<code>lgk_...</code>). This sets an <code>HttpOnly</code> session cookie for live SSE updates.
        </p>
        <div class="form-field">
          <label for="ap-key">Participant key</label>
          <input id="ap-key" type="password" class="form-input" placeholder="lgk_..." required>
        </div>
        <div id="ap-err" class="notice-row warn hidden"></div>
        <div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;">
          <button type="button" class="secondary-btn" id="ap-use-demo">Preview offline demo fixtures</button>
          <button type="submit" class="primary-btn">Sign in</button>
        </div>
      </form>
    `
  );
  document.getElementById("ap-use-demo")?.addEventListener("click", async () => {
    api.demoMode = true;
    const bootInfo = await api.bootstrap();
    state.me = bootInfo.me;
    state.features = bootInfo.features || { sandboxes: false };
    state.participants = bootInfo.participants;
    state.connections = bootInfo.connections || [];
    state.models = bootInfo.models;
    state.backends = bootInfo.backends || [];
    ensurePreferredModel();
    updateActorBadge();
    updateConnPill("demo");
    closeModal();
    await fullSync();
    await renderCurrentRoute();
  });
  document.getElementById("auth-prompt-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const key = document.getElementById("ap-key").value.trim();
    await api.setToken(key);
    const bootInfo = await api.bootstrap();
    if (bootInfo.needsAuth) {
      const errEl = document.getElementById("ap-err");
      if (errEl) {
        errEl.textContent = "Key rejected (401 Unauthorized). Check the lgk_... key.";
        errEl.classList.remove("hidden");
      }
      return;
    }
    location.reload();
  });
}

// --- Boot ---
async function boot() {
  initTheme();
  if (api.token) await api.syncCookie();
  const bootInfo = await api.bootstrap();
  if (bootInfo.needsAuth) {
    updateConnPill("unauthorized");
    window.addEventListener("hashchange", () => renderCurrentRoute());
    await renderCurrentRoute();
    openAuthPrompt();
    return;
  }
  state.me = bootInfo.me;
  state.features = bootInfo.features || { sandboxes: false };
  state.participants = bootInfo.participants;
  state.connections = bootInfo.connections || [];
  state.models = bootInfo.models;
  ensurePreferredModel();
  updateActorBadge();
  updateConnPill(bootInfo.demo ? "demo" : "live");

  await fullSync();
  api.connectEvents({
    after: api.lastEventId,
    onStatus: (st) => updateConnPill(st),
    onEvent: handleSseEvent,
  });

  window.addEventListener("hashchange", () => renderCurrentRoute());
  await renderCurrentRoute();
}

if (typeof window !== "undefined" && document.getElementById("main-view")) {
  boot();
}
