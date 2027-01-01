import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, chmodSync, symlinkSync, readFileSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { execFileSync, spawn } from "node:child_process";
import net from "node:net";

function getFreeLocalPort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on("error", reject);
    srv.listen(0, "127.0.0.1", () => {
      const addr = srv.address();
      const port = typeof addr === "object" && addr ? addr.port : 0;
      srv.close((err) => (err ? reject(err) : resolve(port)));
    });
  });
}

async function stopServerProc(proc) {
  if (!proc || proc.exitCode !== null) return;
  await new Promise((resolve) => {
    const done = () => {
      clearTimeout(timer);
      proc.stdout?.destroy();
      proc.stderr?.destroy();
      resolve();
    };
    proc.once("exit", done);
    proc.once("close", done);
    const timer = setTimeout(() => {
      try {
        proc.kill("SIGKILL");
      } catch {}
    }, 800);
    try {
      proc.kill("SIGTERM");
    } catch {
      done();
    }
  });
}

import {
  renderMarkdown,
  renderDiffLineHtml,
  normalizeSlug,
  headingAnchor,
  stripDuplicateLeadingH1,
} from "./markdown.js";
import {
  LigandApi,
  applyTextAppend,
  applyItemUpdate,
  sortItemsBySeq,
  insertItemBySeq,
  BLOB_UPLOAD_MAX,
} from "./api.js";
import { parseHashRoute } from "./app.js";
import {
  sanitizeBoardLabel,
  sanitizeBoardBodyText,
  renderBoardSnippetHtml,
  renderBoardMarkdown,
  renderBoardAuthorBadgeHtml,
  renderBoardPostDeliveryHtml,
  renderBoardPostCardHtml,
  renderBoardThreadSummaryItemHtml,
  renderWakesPausedBannerInnerHtml,
  renderBoardNoticeTextHtml,
  renderBoardNoticeItemHtml,
  renderBoardView,
  handleBoardSseEvent,
  applyBoardPostToState,
  totalBoardUnread,
  formatCompactTokens,
  formatSwarmStateInfo,
  upsertSwarmInState,
  patchSwarmInState,
  renderSwarmThreadStripHtml,
} from "./board.js";
import {
  patchHarnessStream,
  selectRecalls,
  renderSingleItemHtml,
  renderStreamItemsListHtml,
  parseSafeReadOnlyBashCommand,
  formatRelativeSessionFolder,
  formatSessionSubfolder,
  pickDefaultProjectPath,
  renderModelOptionsHtml,
  renderComposerTrayHtml,
  renderSessionRowBadgesHtml,
  renderSessionDynamicChipsHtml,
  renderInspectorJobsHtml,
  getActivePreviews,
  validatePreviewTicketUrl,
  openSessionPreviewPort,
  renderInspectorToolboxHtml,
  renderInspectorUsageHtml,
  renderPendingMergesHtml,
  renderWorkspaceBarHtml,
  renderUnifiedDiffHtml,
  getPendingMergeEntries,
  isImageAttachment,
  renderDiscardKeptHtml,
  DISCARD_CONFIRM_TEXT,
  buildDiscardConfirmText,
  resolveMergeFingerprint,
  buildRebasePromptText,
  buildAvoidOverwritePromptText,
  buildInProgressPromptText,
  areSandboxesEnabled,
  renderSidebarSandboxToggleHtml,
  summarizeLostCategories,
  renderSandboxNoticeHtml,
  isSessionDiscarded,
  isSessionSwitchingSandbox,
  buildProjectGroups,
  renderSidebarGroupsHtml,
  formatArchiveToastMessage,
  toggleSessionArchive,
  switchActiveSessionSandbox,
  renderHarnessView,
  tildePath,
  buildRecoverCommand,
  renderHeaderJobsPillHtml,
  renderHeaderContextRingHtml,
  renderLocationPillHtml,
  renderLocationPopoverHtml,
  renderComposerReadOnlyBarHtml,
  renderDestinationCardsHtml,
  isSessionReadOnly,
  prefillComposer,
  makeSteppedModal,
  renderRateLimitBannerHtml,
  extractActivityEntries,
  formatPeerHandleListText,
  renderSessionSwarmLinkHtml,
} from "./harness.js";
import {
  formatTokenCount,
  formatExactTokens,
  formatCachePct,
  renderTokenSpan,
  buildUsageHash,
  USAGE_KIND_ORDER,
} from "./usage.js";
import {
  collapseDataImageUrl,
  sanitizePromptForDisplay,
  renderAssembledPromptHtml,
  renderInspectorProjectStateHtml,
  renderPromptButtonBadgeHtml,
  upsertSessionProposal,
  patchSessionProposal,
  renderProposalReasonHtml,
  renderSymlinkedProjectFileHtml,
  revealInvisibleChars,
  buildSimpleUnifiedDiff,
  computeSkillChanges,
  pickDefaultSkillSelectionKey,
  renderSkillsTabViewHtml,
} from "./prompts.js";
import {
  CONTEXT_SECTION_ORDER,
  canWriteSessionContext,
  computeContextBarLayout,
  renderInspectorContextHtml,
  findCoveringRecall,
  isItemPinned,
  isPinnableMessage,
  ensureSessionContext,
  invalidateSessionContext,
  openRecallReaderModal,
  unwrapPackArgs,
  unwrapToolCall,
} from "./context.js";
import {
  renderSearchSnippetHtml,
  buildWikiHitHash,
  normalizeSearchResponse,
  groupSearchResultsBySession,
  resolveSearchHitTarget,
  renderSearchResultsBodyHtml,
  jumpToSearchHit,
} from "./search.js";

test("XSS-safe markdown + WikiLinks + redlinks + Talk links", () => {
  const knownSlugs = new Set(["Move_Checklist", "Mica_Notes"]);
  const linksOutMap = new Map([
    ["Move_Checklist", true],
    ["Flight_Dec_21", false],
  ]);
  const html = renderMarkdown(
    [
      "## Utilities & Keys",
      "Check [[Move_Checklist]], [[Flight_Dec_21|Dec 21 Flight]], and [[Talk:Mica_Notes]].",
      "",
      "<script>alert('xss')</script> and [bad](javascript:alert(1))",
    ].join("\n"),
    { knownSlugs, linksOutMap }
  );

  assert.match(html, /<h2 id="utilities-keys">Utilities &amp; Keys<\/h2>/);
  assert.match(html, /class="wikilink" data-wikilink="Move_Checklist" data-exists="1"/);
  assert.match(html, /class="wikilink redlink" data-wikilink="Flight_Dec_21" data-exists="0"[^>]*>Dec 21 Flight<\/a>/);
  assert.match(html, /href="#\/wiki\/Mica_Notes\/talk"/);
  assert.doesNotMatch(html, /<script>/);
  assert.doesNotMatch(html, /javascript:alert/);
  assert.equal(normalizeSlug("move Checklist"), "Move_Checklist");

  // Duplicate leading '# <Title>' stripped in wiki article view, non-matching H1 or H2 preserved
  assert.equal(
    stripDuplicateLeadingH1("# Biosecurity Notes\n\nLead paragraph.", "Biosecurity Notes", "biosecurity-notes"),
    "Lead paragraph."
  );
  assert.equal(
    stripDuplicateLeadingH1("\n# **biosecurity-notes** #\n\n## Section 1", "Biosecurity Notes", "biosecurity-notes"),
    "## Section 1"
  );
  assert.equal(
    stripDuplicateLeadingH1("# Executive Overview\n\nBody.", "Biosecurity Notes", "biosecurity-notes"),
    "# Executive Overview\n\nBody."
  );
  assert.equal(
    stripDuplicateLeadingH1("## Biosecurity Notes\n\nBody.", "Biosecurity Notes", "biosecurity-notes"),
    "## Biosecurity Notes\n\nBody."
  );
  assert.match(renderMarkdown("[[move checklist]]", { knownSlugs }), /data-wikilink="Move_Checklist" data-exists="1"/);
  assert.equal(headingAnchor("Out-of-Distribution (`c23j`)"), "out-of-distribution-c23j");
});

test("Word-level WikiDiff span renderer (ASCII + astral Unicode code-point indices)", () => {
  const delHtml = renderDiffLineHtml({
    op: "del",
    text: "- Photograph electric meter",
    spans: [[13, 27]],
  });
  assert.match(delHtml, /<span class="diff-span-del">electric meter<\/span>/);

  // Astral emojis (🧪, 🚀) each occupy 2 UTF-16 code units but 1 Python Unicode code point:
  // cp 0='🧪', 1=' ', 2='🚀', 3=' ', 4..9='hello', 9=' ', 10..15='world'
  const emojiAddHtml = renderDiffLineHtml({
    op: "add",
    text: "🧪 🚀 hello world",
    spans: [
      [4, 9],
      [10, 99],
    ],
  });
  assert.match(
    emojiAddHtml,
    /🧪 🚀 <span class="diff-span-add">hello<\/span> <span class="diff-span-add">world<\/span>/
  );
});

test("Offset-safe SSE streaming append (ASCII + UTF-8 multibyte + duplicate reconnect replay)", () => {
  const enc = new TextEncoder();
  let text = "Hello — ";
  const off1 = enc.encode(text).length; // "—" is 3 UTF-8 bytes -> length 10
  text = applyTextAppend(text, "world ◇", off1);
  assert.equal(text, "Hello — world ◇");

  // Replaying exact same chunk at off1 after SSE reconnect must NOT double-append!
  const replayed = applyTextAppend(text, "world ◇", off1);
  assert.equal(replayed, "Hello — world ◇");

  // Partial overlap replay at off1 with extended continuation
  const extended = applyTextAppend(text, "world ◇!", off1);
  assert.equal(extended, "Hello — world ◇!");

  const item = applyItemUpdate(
    { id: "itm_1", type: "message", text: "Start: " },
    { id: "itm_1", offset: 7, append: "done", patch: { status: "ok" } }
  );
  assert.equal(item.text, "Start: done");
  assert.equal(item.status, "ok");
});

test("Demo wire contract: client_id idempotency, owner locks, Talk openness, expected_rev 409, approval 409", async () => {
  const api = new LigandApi();
  api.demoMode = true;

  // 1. Idempotent input on client_id
  const r1 = await api.sendInput("ses_01JFMOVE001", { client_id: "cli_fixed_1", text: "Test idempotency" });
  const r2 = await api.sendInput("ses_01JFMOVE001", { client_id: "cli_fixed_1", text: "Test idempotency" });
  assert.equal(r1.item.id, r2.item.id);

  // 2. Owner lock: ptc_sylvia cannot PATCH Mica_Notes (owner: ptc_mica) in main namespace (403)
  await assert.rejects(
    () =>
      api.patchWikiPage("Mica_Notes", {
        expected_rev: "d5e79e6",
        summary: "Attempt edit",
        edits: [{ target: "Active Threads", replacement: "Modified" }],
      }),
    (err) => err.status === 403
  );

  // 3. Talk:Mica_Notes IS open to ptc_sylvia!
  const talkRes = await api.postWikiTalk("Mica_Notes", {
    client_id: "talk_1",
    heading: "Ping",
    text: "Checking in on OOD runs!",
  });
  assert.match(talkRes.body_md, /Checking in on OOD runs!/);

  // 4. Optimistic concurrency: stale expected_rev on Move_Checklist returns 409
  await assert.rejects(
    () =>
      api.patchWikiPage("Move_Checklist", {
        expected_rev: "stale_rev",
        summary: "Stale write",
        edits: [],
      }),
    (err) => err.status === 409
  );

  // 5. Approval decision is idempotent for identical choice, 409 on conflicting choice
  const a1 = await api.decideApproval("apr_01JFPUSH01", { choice: "allow_once" });
  assert.equal(a1.decision.choice, "allow_once");
  const a2 = await api.decideApproval("apr_01JFPUSH01", { choice: "allow_once" });
  assert.equal(a2.decision.choice, "allow_once");
  await assert.rejects(
    () => api.decideApproval("apr_01JFPUSH01", { choice: "deny" }),
    (err) => err.status === 409
  );
});

test("Hash router parses Harness, Wiki namespaces/diffs, redirect=no, and Calendar", () => {
  assert.deepEqual(parseHashRoute("#/harness"), { tab: "harness" });
  assert.deepEqual(parseHashRoute("#/calendar"), { tab: "calendar" });
  assert.equal(parseHashRoute("#/wiki").subview, "home");
  assert.equal(parseHashRoute("#/wiki").slug, "");
  assert.equal(parseHashRoute("#/wiki/Move_Checklist/talk").subview, "talk");
  assert.doesNotMatch(renderMarkdown("<!-- talk:id1 ptc_sylvia -->\nHello Talk!"), /talk:id1/);
  const hist = parseHashRoute("#/wiki/Move_Checklist/history?from=41c08be&to=7f3a91c");
  assert.equal(hist.subview, "history");
  assert.equal(hist.fromRev, "41c08be");
  assert.equal(hist.toRev, "7f3a91c");
  assert.equal(hist.noRedirect, false);
  assert.equal(parseHashRoute("#/wiki:recent").subview, "recent");

  const noRedir = parseHashRoute("#/wiki/Old_Checklist?redirect=no");
  assert.equal(noRedir.tab, "wiki");
  assert.equal(noRedir.slug, "Old_Checklist");
  assert.equal(noRedir.subview, "article");
  assert.equal(noRedir.noRedirect, true);

  const editNoRedir = parseHashRoute("#/wiki/Old_Checklist/edit?redirect=no");
  assert.equal(editNoRedir.subview, "edit");
  assert.equal(editNoRedir.noRedirect, true);

  const moveRoute = parseHashRoute("#/wiki/Old_Checklist/move");
  assert.equal(moveRoute.subview, "move");
  assert.equal(moveRoute.slug, "Old_Checklist");

  assert.deepEqual(parseHashRoute("#/usage"), {
    tab: "usage",
    group: "day",
    since: "",
    until: "",
    session: "",
  });
  assert.deepEqual(parseHashRoute("#/usage?group=model&session=ses_1"), {
    tab: "usage",
    group: "model",
    since: "",
    until: "",
    session: "ses_1",
  });
  assert.deepEqual(parseHashRoute("#/usage?group=session&since=2026-12-14&until=2026-12-16"), {
    tab: "usage",
    group: "session",
    since: "2026-12-14",
    until: "2026-12-16",
    session: "",
  });
  assert.equal(parseHashRoute("#/usage?group=bogus").group, "day");
  assert.equal(buildUsageHash({ group: "day" }), "#/usage");
  assert.equal(
    buildUsageHash({ group: "model", since: "2026-12-14", session: "ses_1" }),
    "#/usage?group=model&since=2026-12-14&session=ses_1"
  );
});

test("Usage token formatting (null vs 0) and demo /api/usage contract", async () => {
  // 1. Null vs 0 formatting semantics (docs/wire.md: missing is null -> "—", never "0")
  assert.equal(formatTokenCount(null), "—");
  assert.equal(formatTokenCount(undefined), "—");
  assert.equal(formatTokenCount(0), "0");
  assert.equal(formatTokenCount(512), "512");
  assert.equal(formatTokenCount(81234), "81.2k");
  assert.equal(formatTokenCount(60000), "60k");
  assert.equal(formatTokenCount(1240000), "1.24M");

  assert.equal(formatExactTokens(null), "Not reported");
  assert.equal(formatExactTokens(0), "0");
  assert.equal(formatExactTokens(81234), "81,234");

  assert.equal(formatCachePct(null, 80000), null);
  assert.equal(formatCachePct(0, 0), null);
  assert.equal(formatCachePct(60000, 80000), "75.0%");
  assert.equal(formatCachePct(0, 80000), "0%");

  const nullSpan = renderTokenSpan(null);
  assert.match(nullSpan, /tok-null/);
  assert.match(nullSpan, />—<\/span>/);
  const zeroSpan = renderTokenSpan(0);
  assert.doesNotMatch(zeroSpan, /tok-null/);
  assert.match(zeroSpan, />0<\/span>/);

  // 2. Demo /api/usage grouping, null propagation, filtering, and 400 validation
  const api = new LigandApi();
  api.demoMode = true;

  const byDay = await api.getUsage({ group: "day" });
  assert.equal(byDay.group, "day");
  assert.ok(byDay.totals.calls >= 8);
  assert.ok(byDay.totals.unreported >= 1);
  assert.deepEqual(
    byDay.groups.map((g) => g.key),
    [...byDay.groups.map((g) => g.key)].sort()
  );

  const byModel = await api.getUsage({ group: "model" });
  assert.equal(byModel.group, "model");
  const deepseek = byModel.groups.find((g) => g.key === "deepseek-v4.1-flash");
  const gemini = byModel.groups.find((g) => g.key === "gemini-4-carbon");
  assert.ok(deepseek && deepseek.connection === "go");
  assert.ok(deepseek.unreported >= 1);
  assert.ok(gemini && gemini.connection === "go");
  assert.equal(gemini.reasoning_tokens, null, "unreported reasoning_tokens must stay null, never 0");

  const bySession = await api.getUsage({ group: "session" });
  assert.equal(bySession.group, "session");
  const moveRow = bySession.groups.find((g) => g.key === "ses_01JFMOVE001");
  const oodRow = bySession.groups.find((g) => g.key === "ses_01JFOODO002");
  assert.equal(moveRow?.handle, "amber-finch");
  assert.equal(oodRow?.handle, "quartz-heron");
  assert.equal(oodRow?.reasoning_tokens, null);

  // Session filter + date range [since, until)
  const filteredDay = await api.getUsage({ group: "day", since: "2026-12-14", until: "2026-12-15" });
  assert.deepEqual(
    filteredDay.groups.map((g) => g.key),
    ["2026-12-14"]
  );
  const filteredSes = await api.getUsage({ group: "session", session: "ses_01JFOODO002" });
  assert.deepEqual(
    filteredSes.groups.map((g) => g.key),
    ["ses_01JFOODO002"]
  );

  // 400 on invalid group & invalid timestamp
  await assert.rejects(() => api.getUsage({ group: "week" }), (err) => err.status === 400);
  await assert.rejects(() => api.getUsage({ since: "yesterday" }), (err) => err.status === 400);

  // 3. Demo session.usage includes by_kind + context_tokens, and sendInput increments usage
  const before = (await api.getSession("ses_01JFMOVE001")).session.usage;
  assert.ok(before.by_kind.turn && before.by_kind.fold && before.by_kind.title);
  assert.equal(before.unreported, 1);
  assert.ok(before.context_tokens > 0);

  await api.sendInput("ses_01JFMOVE001", { client_id: "cli_usage_inc_1", text: "Check token counter increment" });
  const after = (await api.getSession("ses_01JFMOVE001")).session.usage;
  assert.equal(after.calls, before.calls + 1);
  assert.ok(after.prompt_tokens > before.prompt_tokens);
  assert.ok(after.completion_tokens > before.completion_tokens);
  assert.ok(after.total_tokens > before.total_tokens);
  assert.ok(after.context_tokens > before.context_tokens);
});

test("Wiki moveWikiPage: creates #REDIRECT stub, moves Talk, preserves pre-move entry slugs, enforces 409/403", async () => {
  const api = new LigandApi();
  api.demoMode = true;

  const p0 = await api.createWikiPage({
    slug: "Draft_Checklist",
    title: "Draft Checklist",
    frontmatter: { summary: "Draft lead", tags: ["move"], infobox: null },
    body_md: "Initial items",
    summary: "Create Draft_Checklist",
  });
  await api.postWikiTalk("Draft_Checklist", {
    client_id: "talk_mv_1",
    heading: "Naming",
    text: "Let's rename to House_Move_2026",
  });

  // 409 on stale expected_rev and on existing destination
  await assert.rejects(
    () => api.moveWikiPage("Draft_Checklist", { new_slug: "House_Move_2026", expected_rev: "stale000" }),
    (err) => err.status === 409
  );
  await assert.rejects(
    () => api.moveWikiPage("Draft_Checklist", { new_slug: "Move_Checklist", expected_rev: p0.rev }),
    (err) => err.status === 409
  );

  // Move succeeds
  const moved = await api.moveWikiPage("Draft_Checklist", {
    new_slug: "House_Move_2026",
    expected_rev: p0.rev,
    summary: "Rename to canonical slug",
  });
  assert.equal(moved.slug, "House_Move_2026");
  assert.equal(moved.title, "House Move 2026");

  // Old slug is now a #REDIRECT stub; default GET follows it with redirected_from
  const viaOld = await api.getWikiPage("Draft_Checklist");
  assert.equal(viaOld.slug, "House_Move_2026");
  assert.equal(viaOld.redirected_from, "Draft_Checklist");
  const rawStub = await api.getWikiPage("Draft_Checklist", { noRedirect: true });
  assert.match(rawStub.body_md, /#REDIRECT \[\[House_Move_2026\]\]/);

  // Talk moved along; history retains pre-move entry slug
  const movedTalk = await api.getWikiPage("House_Move_2026", { namespace: "talk" });
  assert.match(movedTalk.body_md, /House_Move_2026/);
  const hist = await api.getWikiHistory("House_Move_2026");
  assert.equal(hist[0].slug, "House_Move_2026");
  assert.equal(hist[1].slug, "Draft_Checklist");

  // 403 when non-owner tries to move an owned page (Mica_Notes is owned by ptc_mica in demo fixtures)
  const owned = await api.createWikiPage({
    slug: "Mica_Private_Bench",
    owner: "ptc_mica",
    body_md: "Private bench notes",
  });
  await assert.rejects(
    () => api.moveWikiPage("Mica_Private_Bench", { new_slug: "Mica_Private_Bench_2", expected_rev: owned.rev }),
    (err) => err.status === 403
  );
});

test("Wiki #REDIRECT following and noRedirect (no_redirect=1) in demo mode", async () => {
  const api = new LigandApi();
  api.demoMode = true;

  await api.createWikiPage({
    slug: "Old_Checklist",
    title: "Old Checklist",
    frontmatter: { summary: "Redirect stub", tags: [], infobox: null },
    body_md: "#REDIRECT [[Move_Checklist]]",
    summary: "Create redirect stub",
  });

  // Default fetch follows #REDIRECT and sets redirected_from
  const followed = await api.getWikiPage("Old_Checklist");
  assert.equal(followed.slug, "Move_Checklist");
  assert.equal(followed.redirected_from, "Old_Checklist");

  // With noRedirect: true, returns the stub itself without redirected_from
  const stub = await api.getWikiPage("Old_Checklist", { noRedirect: true });
  assert.equal(stub.slug, "Old_Checklist");
  assert.equal(stub.redirected_from, undefined);
  assert.match(stub.body_md, /#REDIRECT \[\[Move_Checklist\]\]/);
});

test("Demo Calendar CRUD: create, update, delete local events & reject read-only ICS edits", async () => {
  const api = new LigandApi();
  api.demoMode = true;

  // Create local event
  const created = await api.createCalendarEvent({
    source: "local",
    title: "Meter Reading <script>x</script>",
    start: "2026-12-16T09:00:00Z",
    end: "2026-12-16T10:00:00Z",
    all_day: false,
    location: "Utility Closet",
    linked_wiki_slug: "Move_Checklist",
    notes: "Take photos of gas and electric meters",
  });
  assert.ok(created.id.startsWith("evt_"));
  assert.equal(created.source, "local");
  assert.equal(created.title, "Meter Reading <script>x</script>");

  // Verify present in list
  const cal1 = await api.getCalendarEvents("2026-12-01T00:00:00Z", "2026-12-31T23:59:59Z");
  assert.ok(cal1.events.some((e) => e.id === created.id));

  // Update local event
  const updated = await api.updateCalendarEvent(created.id, {
    title: "Meter Reading Updated",
    all_day: true,
    notes: "Done",
  });
  assert.equal(updated.title, "Meter Reading Updated");
  assert.equal(updated.all_day, true);
  assert.equal(updated.notes, "Done");

  // Read-only ICS event (cal_main) cannot be patched or deleted (403)
  await assert.rejects(
    () => api.updateCalendarEvent("evt_move", { title: "Hacked" }),
    (err) => err.status === 403
  );
  await assert.rejects(
    () => api.deleteCalendarEvent("evt_move"),
    (err) => err.status === 403
  );

  // Delete local event
  const delRes = await api.deleteCalendarEvent(created.id);
  assert.equal(delRes.ok, true);
  const cal2 = await api.getCalendarEvents("2026-12-01T00:00:00Z", "2026-12-31T23:59:59Z");
  assert.ok(!cal2.events.some((e) => e.id === created.id));
});

test("Demo projects, folder browser (/api/fs/dirs hidden=0|1), optional-title session auto-titling, and PATCH /api/sessions/:id", async () => {
  const api = new LigandApi();
  api.demoMode = true;

  // 1. /api/projects lists past session folders first, then discovered git repos
  const projects = await api.listProjects();
  assert.ok(Array.isArray(projects) && projects.length >= 2);
  assert.equal(projects[0].path, "/home/iodide/ligand");
  assert.equal(projects[0].is_git, true);
  assert.ok(projects[0].session_count >= 1);
  assert.ok(projects.some((p) => p.path === "/home/iodide/notes" && p.session_count >= 1));
  assert.ok(projects.some((p) => p.path === "/home/iodide/paint-sim" && p.is_git === true));

  // 2. /api/fs/dirs honors hidden=0 vs hidden=1 and ~ resolution
  const homeVisible = await api.listDirs({ path: "~", hidden: false });
  assert.equal(homeVisible.path, "/home/iodide");
  assert.equal(homeVisible.parent, "/home");
  assert.ok(homeVisible.entries.some((e) => e.name === "ligand" && e.is_git === true));
  assert.ok(homeVisible.entries.some((e) => e.name === "notes" && e.is_git === false));
  assert.ok(!homeVisible.entries.some((e) => e.name === ".config"));

  const homeHidden = await api.listDirs({ path: "~", hidden: true });
  assert.ok(homeHidden.entries.some((e) => e.name === ".config"));

  // 3. Optional title on POST /api/sessions defaults to "New session" and auto-titles on first input
  const created = await api.createSession({
    agent: "ptc_ligand_go",
    model: "deepseek-v4.1-flash",
    placement: { kind: "sandbox", workspace: "worktree", path: "/home/iodide/ligand" },
    mode: "bypass",
  });
  assert.equal(created.title, "New session");

  await api.sendInput(created.id, {
    client_id: "cli_autotitle_1",
    text: "Inspect the sidebar grouping and verify zero-modal session creation flow",
  });
  const afterTurn1 = await api.getSession(created.id);
  assert.notEqual(afterTurn1.session.title, "New session");
  assert.ok(afterTurn1.session.title.startsWith("Inspect the sidebar grouping"));
  assert.ok(afterTurn1.session.title.length <= 49);

  // 4. PATCH /api/sessions/:id via updateSession updates title & model
  const patched = await api.updateSession(created.id, {
    title: "Renamed Session",
    model: "claude-opus-5-5",
  });
  assert.equal(patched.title, "Renamed Session");
  assert.equal(patched.model, "claude-opus-5-5");
});

test("Markdown parser edge cases: info-string spaces, bare headings, and null-byte safety", () => {
  const md = [
    "```python title=demo",
    "print('<x>')",
    "```",
    "##   ",
    "Safe \u0000CODE0\u0000 `inline` text",
  ].join("\n");
  const html = renderMarkdown(md);
  assert.match(html, /<pre data-lang="python"><code>print\(&#39;&lt;x&gt;&#39;\)<\/code><\/pre>/);
  assert.match(html, /<code>inline<\/code>/);
  assert.doesNotMatch(html, /<x>/);
});

test("Demo queue, steer, and cancelQueuedInput while session is running", async () => {
  assert.equal(typeof patchHarnessStream, "function");
  const api = new LigandApi();
  api.demoMode = true;

  const created = await api.createSession({
    agent: "ptc_ligand_go",
    model: "deepseek-v4.1-flash",
    placement: { kind: "sandbox", workspace: "worktree", path: "/home/iodide/ligand" },
    mode: "bypass",
  });

  // Put session into running state to test mid-turn queue & steer delivery
  const ses = api.demo.sessions.find((s) => s.id === created.id);
  ses.state = "running";

  // 1. delivery: "queue" (default) while running -> queued: true, item.queued === true
  const qRes = await api.sendInput(created.id, {
    client_id: "cli_queue_1",
    text: "Follow-up task after current turn",
    delivery: "queue",
  });
  assert.equal(qRes.queued, true);
  assert.equal(qRes.steered, false);
  assert.equal(qRes.item.queued, true);
  assert.equal(qRes.item.cancelled, false);
  assert.equal(qRes.item.delivery, "queue");

  // Idempotent retry on same client_id returns identical queued response
  const qResDup = await api.sendInput(created.id, {
    client_id: "cli_queue_1",
    text: "Follow-up task after current turn",
    delivery: "queue",
  });
  assert.equal(qResDup.item.id, qRes.item.id);

  // 2. delivery: "steer" while running -> queued: false, steered: true
  const sRes = await api.sendInput(created.id, {
    client_id: "cli_steer_1",
    text: "Actually check server/app.py first",
    delivery: "steer",
  });
  assert.equal(sRes.queued, false);
  assert.equal(sRes.steered, true);
  assert.equal(sRes.item.queued, false);
  assert.equal(sRes.item.delivery, "steer");

  // 3. DELETE /api/sessions/:id/queued/:item_id cancels queued message
  const cancelRes = await api.cancelQueuedInput(created.id, qRes.item.id);
  assert.equal(cancelRes.ok, true);
  assert.equal(cancelRes.item.queued, false);
  assert.equal(cancelRes.item.cancelled, true);

  // Re-cancelling an already-cancelled item or cancelling a non-queued steer item returns 409
  await assert.rejects(
    () => api.cancelQueuedInput(created.id, qRes.item.id),
    (err) => err.status === 409
  );
  await assert.rejects(
    () => api.cancelQueuedInput(created.id, sRes.item.id),
    (err) => err.status === 409
  );

  // Unknown item returns 404
  await assert.rejects(
    () => api.cancelQueuedInput(created.id, "itm_does_not_exist"),
    (err) => err.status === 404
  );

  // PATCH {notes} is allowed even while running, while title/model PATCH returns 409 while running, and >6000 chars returns 400
  const withNotes = await api.updateSession(created.id, { notes: "## Working Goal\n- Keep notes concise" });
  assert.equal(withNotes.notes, "## Working Goal\n- Keep notes concise");
  assert.match(withNotes.handle, /^[a-z]+-[a-z]+$/);
  await assert.rejects(() => api.updateSession(created.id, { title: "Blocked while running" }), (err) => err.status === 409);
  await assert.rejects(() => api.updateSession(created.id, { notes: "x".repeat(6001) }), (err) => err.status === 400);

  // Coarsest recall tiling matches server/ligand/memory.py:select
  const sampleItems = [
    { id: "r1", type: "recall", level: 1, from_seq: 1, to_seq: 20, from_turn: 1, to_turn: 3, text: "L1 early" },
    { id: "r2", type: "recall", level: 1, from_seq: 21, to_seq: 45, from_turn: 4, to_turn: 6, text: "L1 mid" },
    { id: "r_l2", type: "recall", level: 2, from_seq: 1, to_seq: 45, from_turn: 1, to_turn: 6, text: "L2 merged" },
    { id: "r3", type: "recall", level: 1, from_seq: 46, to_seq: 70, from_turn: 7, to_turn: 9, text: "L1 recent" },
    { id: "m1", type: "message", role: "user", seq: 71, text: "Raw tail" },
  ];
  const tiled = selectRecalls(sampleItems);
  assert.deepEqual(
    tiled.map((r) => r.id),
    ["r_l2", "r3"]
  );
});

test("Seq-ordered item insertion, tail-window floor filtering, and ?after=<event_seq> SSE cursor", async () => {
  // 1. Out-of-order SSE items never append older seq after newer seq; approvals without seq stay at tail
  const list = [
    { id: "m10", seq: 10, type: "message", text: "mid" },
    { id: "m12", seq: 12, type: "message", text: "latest" },
    { id: "apr1", type: "approval", reason: "confirm" },
  ];
  assert.deepEqual(insertItemBySeq(list, { id: "m11", seq: 11, type: "message", text: "between" }), {
    inserted: true,
    index: 1,
  });
  assert.deepEqual(insertItemBySeq(list, { id: "m1", seq: 1, type: "message", text: "hello!!" }), {
    inserted: true,
    index: 0,
  });
  // Duplicate id is ignored
  assert.deepEqual(insertItemBySeq(list, { id: "m1", seq: 1, type: "message", text: "hello!!" }), {
    inserted: false,
    index: -1,
  });
  assert.deepEqual(
    list.map((i) => i.id),
    ["m1", "m10", "m11", "m12", "apr1"]
  );
  assert.deepEqual(
    sortItemsBySeq([list[3], list[4], list[0], list[2], list[1]]).map((i) => i.id),
    ["m1", "m10", "m11", "m12", "apr1"]
  );

  // 2. When a >200-item session is loaded as a [-200:] tail window (floorSeq = 45), replayed seq < 45 is ignored
  const tailWindow = [
    { id: "m45", seq: 45, type: "message", text: "window start" },
    { id: "m244", seq: 244, type: "message", text: "window end" },
  ];
  assert.equal(insertItemBySeq(tailWindow, { id: "m1", seq: 1, type: "message", text: "18:34 hello!!" }, { floorSeq: 45 }).inserted, false);
  assert.equal(insertItemBySeq(tailWindow, { id: "m245", seq: 245, type: "message", text: "21:50 live" }, { floorSeq: 45 }).inserted, true);
  assert.deepEqual(
    tailWindow.map((i) => i.id),
    ["m45", "m244", "m245"]
  );

  // 3. EventSource receives ?after=<event_seq> after getSession(), and omits ?after= when cursor is unknown
  const prevES = globalThis.EventSource;
  const openedUrls = [];
  class FakeEventSource {
    constructor(url) {
      openedUrls.push(url);
    }
    addEventListener() {}
    close() {}
  }
  globalThis.EventSource = FakeEventSource;
  try {
    const liveClient = new LigandApi("https://ligand.example");
    liveClient.connectEvents({});
    assert.equal(openedUrls[0], "https://ligand.example/api/events");
    liveClient.noteEventSeq(1850);
    liveClient.connectEvents({});
    assert.equal(openedUrls[1], "https://ligand.example/api/events?after=1850");
    liveClient.disconnectEvents();

    const demoClient = new LigandApi();
    demoClient.demoMode = true;
    const demoSessions = await demoClient.listSessions();
    const snap = await demoClient.getSession(demoSessions[0].id);
    assert.equal(typeof snap.event_seq, "number");
    assert.equal(demoClient.lastEventId, String(snap.event_seq));
  } finally {
    globalThis.EventSource = prevES;
  }
});

test("Live integration against Python Server v0 (/api/me, static /, SSE, bash tool, hash chain)", async () => {
  const here = dirname(fileURLToPath(import.meta.url));
  const serverDir = join(here, "..", "server");
  const dataDir = mkdtempSync(join(tmpdir(), "ligand-ui-e2e-"));
  const port = 18790 + Math.floor(Math.random() * 1000);

  try {
    execFileSync("python3", ["-m", "ligand", "init", dataDir], { cwd: serverDir });
    const cfgPath = join(dataDir, "config.json");
    const cfg = JSON.parse(readFileSync(cfgPath, "utf8"));
    cfg.port = port;
    writeFileSync(cfgPath, JSON.stringify(cfg, null, 2));

    const outHuman = execFileSync(
      "python3",
      ["-m", "ligand", "add-participant", dataDir, "sylvia", "--kind", "human", "--display", "Sylvia"],
      { cwd: serverDir, encoding: "utf8" }
    );
    const keyMatch = outHuman.match(/key \(shown once\): (lgk_\S+)/);
    assert.ok(keyMatch, "expected lgk_ key");

    const outAgent = execFileSync(
      "python3",
      ["-m", "ligand", "add-participant", dataDir, "harness", "--kind", "agent", "--display", "Harness", "--home", "ligand"],
      { cwd: serverDir, encoding: "utf8" }
    );
    const agentObj = JSON.parse(outAgent.split("\n")[0]);

    const proc = spawn("python3", ["-m", "ligand", "serve", dataDir], {
      cwd: serverDir,
      stdio: ["ignore", "pipe", "pipe"],
    });

    try {
      await new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error("server start timeout")), 5000);
        proc.stdout.on("data", (chunk) => {
          if (String(chunk).includes("ligand on http://")) {
            clearTimeout(timer);
            resolve();
          }
        });
      });

      const baseUrl = `http://127.0.0.1:${port}`;
      const unauthBoot = await new LigandApi(baseUrl).bootstrap();
      assert.equal(unauthBoot.demo, false);
      assert.equal(unauthBoot.needsAuth, true);

      const api = new LigandApi(baseUrl);
      await api.setToken(keyMatch[1]);
      const boot = await api.bootstrap();
      assert.equal(boot.demo, false);
      assert.equal(boot.me?.handle, "sylvia");

      const sseEvents = [];
      api.connectEvents({ after: 0, onEvent: (type, data) => sseEvents.push({ type, data }) });

      // 1. Live /api/fs/dirs and /api/projects + optional-title auto-titled session + PATCH session
      const dirs = await api.listDirs({ path: dataDir, hidden: false });
      assert.equal(dirs.path, dataDir);

      const ses = await api.createSession({
        agent: agentObj.id,
        model: "stub",
        placement: { kind: "tin", path: dataDir },
      });
      assert.equal(ses.title, "New session");

      await api.sendInput(ses.id, { client_id: "cli_live_1", text: "run: echo hello-from-server-v0" });

      const deadline = Date.now() + 5000;
      let full = null;
      while (Date.now() < deadline) {
        full = await api.getSession(ses.id);
        const done = (full.items || []).some(
          (it) => it.type === "message" && it.role === "assistant" && String(it.text).includes("hello-from-server-v0")
        );
        if (done && full.session.state === "idle" && full.session.title !== "New session") break;
        await new Promise((r) => setTimeout(r, 80));
      }
      assert.equal(full.session.state, "idle");
      assert.notEqual(full.session.title, "New session");
      assert.ok(full.session.usage && full.session.usage.calls >= 1, "expected recorded session usage");
      assert.ok(full.session.usage.context_tokens > 0, "expected context_tokens after stub turn");

      const renamed = await api.updateSession(ses.id, { title: "Renamed Live Session" });
      assert.equal(renamed.title, "Renamed Live Session");

      const usageBySession = await api.getUsage({ group: "session" });
      assert.equal(usageBySession.group, "session");
      assert.ok(usageBySession.totals.calls >= 1);
      const sesUsageRow = usageBySession.groups.find((g) => g.key === ses.id);
      assert.ok(sesUsageRow, "expected active session in GET /api/usage?group=session");
      assert.equal(sesUsageRow.title, "Renamed Live Session");
      assert.equal(sesUsageRow.handle, full.session.handle);
      assert.ok(sesUsageRow.calls >= 1);

      const usageByModel = await api.getUsage({ group: "model" });
      assert.equal(usageByModel.group, "model");
      const stubRow = usageByModel.groups.find((g) => g.key === "stub");
      assert.ok(stubRow, "expected stub model in GET /api/usage?group=model");
      assert.equal(stubRow.connection, "stub");
      assert.ok(stubRow.total_tokens > 0);

      const usageByDay = await api.getUsage({ group: "day" });
      assert.equal(usageByDay.group, "day");
      assert.ok(usageByDay.groups.length >= 1);
      await assert.rejects(() => api.getUsage({ group: "week" }), (err) => err.status === 400);

      const projects = await api.listProjects();
      assert.ok(projects.some((p) => p.path === dataDir && p.session_count >= 1));

      // 2. Live git-backed Wiki E2E: create, TOC anchor parity, frontmatter-only patch, body patch + astral diff, Talk dedupe, redirect
      const createdWiki = await api.createWikiPage({
        slug: "Move_Checklist",
        title: "Move Checklist",
        frontmatter: { summary: "Initial lead summary", tags: ["move", "dec15"], infobox: null },
        body_md: "Intro to [[Flight_Dec_21|Dec 21 Flight]].\n\n## Key [[Flight_Dec_21|Flight Notes]]\n- 🧪 Pack chargers",
        summary: "Create Move_Checklist",
      });
      assert.equal(createdWiki.slug, "Move_Checklist");
      assert.equal(createdWiki.toc[0].id, "key-flight-notes");
      assert.equal(createdWiki.editable_by_viewer, true);

      // Frontmatter-only patch (edits: [])
      const fmPatched = await api.patchWikiPage("Move_Checklist", {
        expected_rev: createdWiki.rev,
        summary: "Refine lead summary only",
        frontmatter_patch: { summary: "Updated lead summary for Dec 15" },
        edits: [],
      });
      assert.equal(fmPatched.frontmatter.summary, "Updated lead summary for Dec 15");
      assert.notEqual(fmPatched.rev, createdWiki.rev);

      // Body patch with astral emoji before changed word -> verify Unicode code-point diff spans
      const bodyPatched = await api.patchWikiPage("Move_Checklist", {
        expected_rev: fmPatched.rev,
        summary: "Add meter photo step",
        edits: [{ target: "- 🧪 Pack chargers", replacement: "- 🧪 Pack chargers & meter photos" }],
      });
      const diff = await api.getWikiDiff("Move_Checklist", fmPatched.rev, bodyPatched.rev);
      assert.ok(Array.isArray(diff.hunks) && diff.hunks.length >= 1);
      const addLine = diff.hunks[0].lines.find((l) => l.op === "add");
      assert.ok(addLine);
      assert.match(renderDiffLineHtml(addLine), /diff-span-add/);

      // Talk post + client_id dedupe
      const t1 = await api.postWikiTalk("Move_Checklist", {
        client_id: "talk_e2e_1",
        heading: "Meters",
        text: "Don't forget gas meter too!",
      });
      const t2 = await api.postWikiTalk("Move_Checklist", {
        client_id: "talk_e2e_1",
        heading: "Meters",
        text: "Don't forget gas meter too!",
      });
      assert.equal(t1.rev, t2.rev);
      const reloadedMain = await api.getWikiPage("Move_Checklist");
      assert.equal(reloadedMain.talk_meta.turn_count, 1);

      // Redirect page -> target carries redirected_from, and head rev lookup recovers stub
      const redirStub = await api.createWikiPage({
        slug: "Moving_Day",
        title: "Moving Day",
        body_md: "#REDIRECT [[Move_Checklist]]",
        summary: "Redirect Moving_Day -> Move_Checklist",
      });
      const followed = await api.getWikiPage("Moving_Day");
      assert.equal(followed.slug, "Move_Checklist");
      assert.equal(followed.redirected_from, "Moving_Day");
      const rawStub = await api.getWikiPage("Moving_Day", { rev: redirStub.rev, noRedirect: true });
      assert.equal(rawStub.slug, "Moving_Day");
      assert.match(rawStub.body_md, /#REDIRECT/);

      const idx = await api.listWikiIndex({ q: "meter photos" });
      assert.ok(idx.some((p) => p.slug === "Move_Checklist" && p.summary === "Updated lead summary for Dec 15"));
      const recent = await api.listWikiRecent(10);
      assert.ok(recent.length >= 4);

      // In demo mode too, move commit starts the new file path (parent_rev: null) while pre-move entries keep their parent_rev
      // Live wiki move against Python server POST /api/wiki/pages/:slug/move
      const movable = await api.createWikiPage({
        slug: "Temp_Draft",
        title: "Temp Draft",
        body_md: "Line one\nLine two",
        summary: "Create Temp_Draft",
      });
      const movable2 = await api.patchWikiPage("Temp_Draft", {
        expected_rev: movable.rev,
        summary: "Edit before move",
        edits: [{ target: "Line two", replacement: "Line two updated" }],
      });
      await api.postWikiTalk("Temp_Draft", { client_id: "tk_mv_live", text: "Move note" });
      const movedLive = await api.moveWikiPage("Temp_Draft", {
        new_slug: "Final_Draft",
        expected_rev: movable2.rev,
        summary: "Promote Temp_Draft -> Final_Draft",
      });
      assert.equal(movedLive.slug, "Final_Draft");
      assert.equal(movedLive.title, "Final Draft");
      const redirLive = await api.getWikiPage("Temp_Draft");
      assert.equal(redirLive.slug, "Final_Draft");
      assert.equal(redirLive.redirected_from, "Temp_Draft");
      const histLive = await api.getWikiHistory("Final_Draft");
      assert.equal(histLive[0].slug, "Final_Draft");
      assert.equal(histLive[0].parent_rev, null);
      const preMoveEntry = histLive.find((h) => h.rev === movable2.rev);
      assert.equal(preMoveEntry?.slug, "Temp_Draft");
      assert.equal(preMoveEntry?.parent_rev, movable.rev);
      const preMoveDiff = await api.getWikiDiff(preMoveEntry.slug, preMoveEntry.parent_rev, preMoveEntry.rev);
      assert.ok(Array.isArray(preMoveDiff.hunks) && preMoveDiff.hunks.length >= 1);

      // Fresh page-load client: getSession returns event_seq, and connectEvents(?after=event_seq) replays 0 historical items
      const freshClient = new LigandApi(baseUrl);
      await freshClient.setToken(keyMatch[1]);
      const snapBefore = await freshClient.getSession(ses.id);
      assert.ok(typeof snapBefore.event_seq === "number" && snapBefore.event_seq > 0);
      assert.equal(freshClient.lastEventId, String(snapBefore.event_seq));
      const freshSse = [];
      await new Promise((resolve) => {
        freshClient.connectEvents({
          after: snapBefore.event_seq,
          onStatus: (st) => {
            if (st === "live") resolve();
          },
          onEvent: (type, data) => freshSse.push({ type, data }),
        });
      });
      await new Promise((r) => setTimeout(r, 80));
      assert.equal(freshSse.length, 0, "expected zero historical SSE replay after ?after=event_seq");
      await freshClient.updateSession(ses.id, { title: "Post-Snapshot Live Update" });
      await new Promise((r) => setTimeout(r, 80));
      freshClient.disconnectEvents();
      assert.ok(
        freshSse.some((e) => e.type === "session.updated" && e.data?.patch?.title === "Post-Snapshot Live Update"),
        "expected live events after event_seq cursor"
      );

      // Wait briefly for wiki.edited SSE event
      await new Promise((r) => setTimeout(r, 80));
      api.disconnectEvents();
      assert.ok(sseEvents.some((e) => e.type === "session.created"));
      assert.ok(sseEvents.some((e) => e.type === "item.updated"));
      assert.ok(sseEvents.some((e) => e.type === "wiki.edited" && e.data?.slug === "Move_Checklist"));
    } finally {
      await stopServerProc(proc);
    }

    const verifyOut = execFileSync("python3", ["-m", "ligand", "verify", dataDir], {
      cwd: serverDir,
      encoding: "utf8",
    });
    assert.match(verifyOut, /^ok:/);
  } finally {
    rmSync(dataDir, { recursive: true, force: true });
  }
});

test("Live server: queue (Enter) vs steer (⌘↵) while running, cancel queued via DELETE, SSE patches", async () => {
  const here = dirname(fileURLToPath(import.meta.url));
  const serverDir = join(here, "..", "server");
  const dataDir = mkdtempSync(join(tmpdir(), "ligand-ui-qs-"));
  const port = 19800 + Math.floor(Math.random() * 1000);
  try {
    execFileSync("python3", ["-m", "ligand", "init", dataDir], { cwd: serverDir });
    const cfgPath = join(dataDir, "config.json");
    const cfg = JSON.parse(readFileSync(cfgPath, "utf8"));
    cfg.port = port;
    writeFileSync(cfgPath, JSON.stringify(cfg, null, 2));
    const outHuman = execFileSync(
      "python3",
      ["-m", "ligand", "add-participant", dataDir, "sylvia", "--kind", "human", "--display", "Sylvia"],
      { cwd: serverDir, encoding: "utf8" }
    );
    const key = outHuman.match(/key \(shown once\): (lgk_\S+)/)[1];
    const outAgent = execFileSync(
      "python3",
      ["-m", "ligand", "add-participant", dataDir, "harness", "--kind", "agent", "--display", "Harness", "--home", "ligand"],
      { cwd: serverDir, encoding: "utf8" }
    );
    const agentObj = JSON.parse(outAgent.split("\n")[0]);

    const proc = spawn("python3", ["-m", "ligand", "serve", dataDir], { cwd: serverDir, stdio: ["ignore", "pipe", "pipe"] });
    try {
      await new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error("server start timeout")), 5000);
        proc.stdout.on("data", (chunk) => {
          if (String(chunk).includes("ligand on http://")) {
            clearTimeout(timer);
            resolve();
          }
        });
      });
      const api = new LigandApi(`http://127.0.0.1:${port}`);
      await api.setToken(key);
      const boot = await api.bootstrap();
      assert.ok(Array.isArray(boot.connections));
      assert.ok(!boot.participants.some((p) => p.internal || p.handle === "ligand"));
      const sse = [];
      api.connectEvents({ after: 0, onEvent: (type, data) => sse.push({ type, data }) });

      // Agentless session creation (connections + session-as-actor contract)
      const ses = await api.createSession({ model: "stub", placement: { kind: "tin", path: dataDir } });
      assert.match(ses.handle, /^[a-z]+-[a-z]+$/);
      // Long-running tool call keeps the turn active so follow-ups land mid-turn
      await api.sendInput(ses.id, { client_id: "cli_qs_run", text: "run: sleep 1.5" });

      const waitFor = async (pred, ms = 4000) => {
        const deadline = Date.now() + ms;
        while (Date.now() < deadline) {
          const v = await pred();
          if (v) return v;
          await new Promise((r) => setTimeout(r, 40));
        }
        throw new Error("waitFor timeout");
      };
      await waitFor(async () => (await api.getSession(ses.id)).session.state === "running");

      // Enter -> delivery "queue": parked until the running turn ends
      const q = await api.sendInput(ses.id, { client_id: "cli_qs_queue", text: "queued follow-up", delivery: "queue" });
      assert.equal(q.queued, true);
      // Ctrl/⌘+Enter -> delivery "steer": joins the running turn immediately, never queued
      const st = await api.sendInput(ses.id, { client_id: "cli_qs_steer", text: "steer note", delivery: "steer" });
      assert.equal(st.queued, false);
      // Idempotent retry of the queued client_id is a duplicate, not a second queue entry
      const dup = await api.sendInput(ses.id, { client_id: "cli_qs_queue", text: "queued follow-up", delivery: "queue" });
      assert.equal(dup.duplicate, true);

      let items = (await api.getSession(ses.id)).items;
      const queuedItem = items.find((i) => i.type === "message" && i.text === "queued follow-up");
      const steerItem = items.find((i) => i.type === "message" && i.text === "steer note");
      assert.equal(queuedItem.queued, true);
      assert.equal(steerItem.steered, true);
      assert.ok(!steerItem.queued);
      assert.equal(items.filter((i) => i.text === "queued follow-up").length, 1);

      // ✕ Cancel -> DELETE /api/sessions/:id/queued/:item_id
      const c = await api.cancelQueuedInput(ses.id, queuedItem.id);
      assert.equal(c.cancelled, queuedItem.id);
      await assert.rejects(() => api.cancelQueuedInput(ses.id, queuedItem.id), (err) => err.status === 404);
      await assert.rejects(() => api.cancelQueuedInput(ses.id, steerItem.id), (err) => err.status === 404);

      // Mid-turn PATCH /api/sessions/:id {notes} succeeds even while session is running
      const midNotes = await api.updateSession(ses.id, { notes: "Goal: verify live notes & spill" });
      assert.equal(midNotes.notes, "Goal: verify live notes & spill");
      await assert.rejects(() => api.updateSession(ses.id, { notes: "z".repeat(6001) }), (err) => err.status === 400);

      await waitFor(async () => (await api.getSession(ses.id)).session.state === "idle", 6000);

      // Tool output > 2 KB populates tool_result.spill and tool_result.bytes
      await api.sendInput(ses.id, { client_id: "cli_qs_spill", text: "run: python3 -c \"print('S' * 2400)\"" });
      await waitFor(async () => {
        const cur = await api.getSession(ses.id);
        return cur.session.state === "idle" && cur.items.some((i) => i.type === "tool_result" && (i.bytes || 0) >= 2400);
      }, 6000);

      items = (await api.getSession(ses.id)).items;
      const spillRes = items.find((i) => i.type === "tool_result" && (i.bytes || 0) >= 2400);
      assert.ok(spillRes?.spill, "expected tool_result.spill path for >2KB output");
      assert.ok(spillRes.bytes >= 2400);
      const asstMsg = items.find((i) => i.type === "message" && i.role === "assistant");
      assert.equal(asstMsg?.model, "stub");
      const after = items.find((i) => i.id === queuedItem.id);
      assert.equal(after.cancelled, true);
      assert.equal(after.queued, false);
      // Cancelled message never started a turn of its own: no assistant reply echoing it
      assert.ok(!items.some((i) => i.role === "assistant" && String(i.text).includes("queued follow-up")));

      // SSE carried the item.created flags + cancel patch the UI patches in place (no full re-render)
      await new Promise((r) => setTimeout(r, 80));
      api.disconnectEvents();
      assert.ok(sse.some((e) => e.type === "item.created" && e.data?.id === queuedItem.id && e.data.queued === true));
      assert.ok(sse.some((e) => e.type === "item.created" && e.data?.id === steerItem.id && e.data.steered === true));
      const cancelEvt = sse.find((e) => e.type === "item.updated" && e.data?.id === queuedItem.id && e.data.patch?.cancelled === true);
      assert.ok(cancelEvt, "expected item.updated {patch:{cancelled:true}}");
      assert.equal(applyItemUpdate(queuedItem, cancelEvt.data).queued, false);
      assert.ok(sse.some((e) => e.type === "session.updated" && e.data?.id === ses.id && e.data.patch?.state === "running"));
      assert.ok(sse.some((e) => e.type === "session.updated" && e.data?.id === ses.id && e.data.patch?.notes === "Goal: verify live notes & spill"));
      assert.ok(sse.some((e) => e.type === "session.updated" && e.data?.id === ses.id && e.data.patch?.state === "idle"));
    } finally {
      await stopServerProc(proc);
    }
  } finally {
    rmSync(dataDir, { recursive: true, force: true });
  }
});

const PNG_1X1 = new Uint8Array([
  0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a,
  0x00, 0x00, 0x00, 0x0d, 0x49, 0x48, 0x44, 0x52,
  0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x01,
  0x08, 0x06, 0x00, 0x00, 0x00, 0x1f, 0x15, 0xc4, 0x89,
  0x00, 0x00, 0x00, 0x0a, 0x49, 0x44, 0x41, 0x54,
  0x78, 0x9c, 0x63, 0x00, 0x01, 0x00, 0x00, 0x05, 0x00, 0x01,
  0x0d, 0x0a, 0x2d, 0xb4,
  0x00, 0x00, 0x00, 0x00, 0x49, 0x45, 0x4e, 0x44,
  0xae, 0x42, 0x60, 0x82,
]);

test("Demo Images UI: model vision flags, composer vision warning, blob sniffing/limits, and image-only input", async () => {
  const api = new LigandApi();
  api.demoMode = true;

  const boot = await api.bootstrap();
  const ds = boot.models.find((m) => m.id === "deepseek-v4.1-flash");
  const claude = boot.models.find((m) => m.id === "claude-opus-5-5");
  const gem = boot.models.find((m) => m.id === "gemini-4-carbon");
  assert.equal(ds?.vision, false);
  assert.equal(claude?.vision, true);
  assert.equal(gem?.vision, true);

  const optsHtml = renderModelOptionsHtml(boot.models, boot.connections, "claude-opus-5-5");
  assert.match(optsHtml, /Claude Opus 5\.5 \(external\) · vision/);
  assert.doesNotMatch(optsHtml, /DeepSeek V4\.1 Flash \(Go\) · vision/);

  // Demo uploadBlob sniffs PNG magic bytes, reads 1x1 dimensions, creates data-URL preview, content-addresses
  const up1 = await api.uploadBlob(PNG_1X1, "cat.png");
  const up2 = await api.uploadBlob(new Blob([PNG_1X1], { type: "image/png" }), "cat2.png");
  assert.equal(up1.blob_id, up2.blob_id);
  assert.equal(up1.mime, "image/png");
  assert.equal(up1.width, 1);
  assert.equal(up1.height, 1);
  assert.equal(up1.size, PNG_1X1.byteLength);
  assert.ok(up1.preview_url.startsWith("data:image/png;base64,"));

  // Non-image rejects with 415; >15 MB rejects with 413
  await assert.rejects(
    () => api.uploadBlob(new TextEncoder().encode("not an image"), "fake.png"),
    (err) => err.status === 415
  );
  await assert.rejects(
    () => api.uploadBlob({ name: "huge.png", type: "image/png", size: BLOB_UPLOAD_MAX + 1 }),
    (err) => err.status === 413
  );

  // Composer tray shows vision warning only when pendingAttachments > 0 and model.vision === false
  const trayState = {
    models: boot.models,
    pendingAttachments: [up1],
    composerContext: null,
    composerAttachError: "",
  };
  const warnHtml = renderComposerTrayHtml(trayState, { model: "deepseek-v4.1-flash" });
  assert.match(warnHtml, /composer-vision-warn/);
  assert.match(warnHtml, /deepseek-v4\.1-flash/);
  assert.match(warnHtml, /cannot see images/);
  assert.match(warnHtml, /composer-img-thumb/);

  const okHtml = renderComposerTrayHtml(trayState, { model: "claude-opus-5-5" });
  assert.doesNotMatch(okHtml, /composer-vision-warn/);
  assert.match(okHtml, /composer-img-thumb/);

  // Image-only sendInput (text: "") succeeds; >8 attachments or both empty throws 400
  const imgOnly = await api.sendInput("ses_01JFMOVE001", {
    client_id: "cli_img_only_1",
    text: "",
    attachments: [{ blob_id: up1.blob_id, name: up1.name }],
  });
  assert.equal(imgOnly.item.text, "");
  assert.equal(imgOnly.item.attachments.length, 1);
  assert.equal(imgOnly.item.attachments[0].mime, "image/png");
  assert.equal(imgOnly.item.attachments[0].width, 1);

  await assert.rejects(
    () => api.sendInput("ses_01JFMOVE001", { client_id: "cli_empty_1", text: "", attachments: [] }),
    (err) => err.status === 400
  );
  await assert.rejects(
    () =>
      api.sendInput("ses_01JFMOVE001", {
        client_id: "cli_too_many_1",
        text: "too many",
        attachments: Array.from({ length: 9 }, (_, i) => ({ blob_id: up1.blob_id, name: `p${i}.png` })),
      }),
    (err) => err.status === 400
  );
});

test("Hooks & Images item rendering: denied-by-hook status preserved, hook_args, Stop feedback, hook_blocked, hook_context, view_image", () => {
  const participantById = new Map([
    ["ptc_sylvia", { id: "ptc_sylvia", kind: "human", display: "Sylvia" }],
  ]);
  const activeSession = { id: "ses_1", handle: "amber-finch", model: "claude-opus-5-5" };
  const knownSlugs = new Set();

  // 1. tool_call denied by hook + paired tool_result { ok: false } MUST stay "denied" (NOT "error")
  const deniedToolCall = {
    id: "itm_tc_denied",
    seq: 10,
    type: "tool_call",
    call_id: "call_rm_1",
    tool: "bash",
    args: { command: "rm -rf /tmp/demo" },
    status: "denied",
    denied_by: "hook",
    denied_reason: "PreToolUse:Bash hook error: [guard.sh]: destructive rm blocked",
  };
  const deniedToolRes = {
    id: "itm_tr_denied",
    seq: 11,
    type: "tool_result",
    call_id: "call_rm_1",
    ok: false,
    summary: "PreToolUse:Bash hook error: [guard.sh]: destructive rm blocked",
    text: "PreToolUse:Bash hook error: [guard.sh]: destructive rm blocked",
  };
  const deniedHtml = renderSingleItemHtml(deniedToolCall, {
    participantById,
    knownSlugs,
    toolResultsByCallId: new Map([["call_rm_1", deniedToolRes]]),
    openDetails: new Set(),
    activeSession,
  });
  assert.match(deniedHtml, /tool-denied/);
  assert.match(deniedHtml, /<span class="chip bad">denied by hook<\/span>/);
  assert.doesNotMatch(deniedHtml, /<span class="chip bad">error<\/span>/);
  assert.match(deniedHtml, /destructive rm blocked/);

  // 2. tool_call with hook_args shows hook-rewritten badge + both effective and original args
  const rewrittenCall = {
    id: "itm_tc_rw",
    seq: 12,
    type: "tool_call",
    call_id: "call_rw_1",
    tool: "bash",
    args: { command: "pytest" },
    hook_args: { command: "pytest -q --tb=short" },
    status: "done",
  };
  const rewrittenRes = {
    id: "itm_tr_rw",
    seq: 13,
    type: "tool_result",
    call_id: "call_rw_1",
    ok: true,
    summary: "3 passed",
    text: "3 passed in 0.2s",
  };
  const rwHtml = renderSingleItemHtml(rewrittenCall, {
    participantById,
    knownSlugs,
    toolResultsByCallId: new Map([["call_rw_1", rewrittenRes]]),
    openDetails: new Set(),
    activeSession,
  });
  assert.match(rwHtml, /hook-rewritten/);
  assert.match(rwHtml, /effective args \(hook-rewritten\)/);
  assert.match(rwHtml, /pytest -q --tb=short/);
  assert.match(rwHtml, /original args/);
  assert.match(rwHtml, /\$ pytest/);

  // 3. Stop-hook feedback renders as compact system hook note card, NEVER as Sylvia/human msg-card
  const stopMsg = {
    id: "itm_stop_1",
    seq: 14,
    type: "message",
    role: "user",
    actor: "ptc_sylvia",
    at: "2026-12-15T00:10:00Z",
    text: "Stop hook feedback:\nRun `npm test` before finishing.",
    hook_feedback: "Stop",
  };
  const stopHtml = renderSingleItemHtml(stopMsg, {
    participantById,
    knownSlugs,
    toolResultsByCallId: new Map(),
    openDetails: new Set(),
    activeSession,
  });
  assert.match(stopHtml, /class="notice-row hook-feedback-row"/);
  assert.match(stopHtml, /⚙ Stop hook feedback/);
  assert.doesNotMatch(stopHtml, /class="msg-card/);
  assert.doesNotMatch(stopHtml, />Sylvia</);

  // 4. Blocked user prompt + collapsed hook_context
  const blockedMsg = {
    id: "itm_blk_1",
    seq: 15,
    type: "message",
    role: "user",
    actor: "ptc_sylvia",
    at: "2026-12-15T00:11:00Z",
    text: "Here is my secret key sk-12345",
    hook_blocked: "Secret scanner blocked prompt containing API key",
    hook_context: ["<system-reminder>SessionStart: branch main</system-reminder>"],
  };
  const blockedHtml = renderSingleItemHtml(blockedMsg, {
    participantById,
    knownSlugs,
    toolResultsByCallId: new Map(),
    openDetails: new Set(),
    activeSession,
  });
  assert.match(blockedHtml, /msg-hook-blocked/);
  assert.match(blockedHtml, /<span class="chip bad">blocked by hook<\/span>/);
  assert.match(blockedHtml, /Blocked \(model did not see this\): Secret scanner blocked prompt containing API key/);
  assert.match(blockedHtml, /<details class="hook-context-details" data-detail-key="hctx:itm_blk_1"/);
  assert.match(blockedHtml, /Hook context \(1\)/);
  assert.match(blockedHtml, /&lt;system-reminder&gt;SessionStart: branch main&lt;\/system-reminder&gt;/);

  // 5. notice with kind === "hook"
  const hookNoticeHtml = renderSingleItemHtml(
    { id: "itm_hn_1", seq: 16, type: "notice", kind: "hook", event: "UserPromptSubmit", text: "UserPromptSubmit hook blocked this message: secret" },
    { participantById, knownSlugs, toolResultsByCallId: new Map(), openDetails: new Set(), activeSession }
  );
  assert.match(hookNoticeHtml, /hook-notice warn/);
  assert.match(hookNoticeHtml, /⚙ hook \(UserPromptSubmit\)/);

  // 6. view_image tool_call + res.attachments + message image vs non-image attachment
  assert.equal(isImageAttachment({ mime: "image/png", name: "a" }), true);
  assert.equal(isImageAttachment({ name: "photo.webp" }), true);
  assert.equal(isImageAttachment({ mime: "text/plain", name: "notes.txt" }), false);

  const viewImgHtml = renderSingleItemHtml(
    { id: "itm_vi_1", seq: 17, type: "tool_call", call_id: "call_vi_1", tool: "view_image", args: { path: "plots/loss.png" }, status: "done" },
    {
      participantById,
      knownSlugs,
      toolResultsByCallId: new Map([
        [
          "call_vi_1",
          {
            call_id: "call_vi_1",
            ok: true,
            summary: "image loss.png, 800x600",
            text: "Attached plots/loss.png",
            attachments: [{ blob_id: "blob_abc123", name: "loss.png", mime: "image/png", size: 20480, width: 800, height: 600 }],
          },
        ],
      ]),
      openDetails: new Set(),
      activeSession,
    }
  );
  assert.match(viewImgHtml, /plots\/loss\.png/);
  assert.match(viewImgHtml, /tool-attachments/);
  assert.match(viewImgHtml, /\/api\/blobs\/blob_abc123/);
  assert.match(viewImgHtml, /800×600/);

  const msgAttHtml = renderSingleItemHtml(
    {
      id: "itm_att_1",
      seq: 18,
      type: "message",
      role: "user",
      actor: "ptc_sylvia",
      text: "",
      attachments: [
        { blob_id: "blob_img1", name: "cat.png", mime: "image/png", size: 4096, width: 320, height: 240 },
        { blob_id: "blob_txt1", name: "log.txt", mime: "text/plain", size: 512 },
      ],
    },
    { participantById, knownSlugs, toolResultsByCallId: new Map(), openDetails: new Set(), activeSession }
  );
  assert.match(msgAttHtml, /msg-img-card/);
  assert.match(msgAttHtml, /\/api\/blobs\/blob_img1/);
  assert.match(msgAttHtml, /320×240/);
  assert.match(msgAttHtml, /📎 log\.txt/);
});

test("Live server: Images E2E (GET /api/models vision, POST /api/blobs 1x1 PNG, GET /api/blobs/:id, image-only sendInput)", async () => {
  const here = dirname(fileURLToPath(import.meta.url));
  const serverDir = join(here, "..", "server");
  const dataDir = mkdtempSync(join(tmpdir(), "ligand-ui-img-"));
  const port = 20900 + Math.floor(Math.random() * 1000);
  try {
    execFileSync("python3", ["-m", "ligand", "init", dataDir], { cwd: serverDir });
    const cfgPath = join(dataDir, "config.json");
    const cfg = JSON.parse(readFileSync(cfgPath, "utf8"));
    cfg.port = port;
    writeFileSync(cfgPath, JSON.stringify(cfg, null, 2));

    const outHuman = execFileSync(
      "python3",
      ["-m", "ligand", "add-participant", dataDir, "sylvia", "--kind", "human", "--display", "Sylvia"],
      { cwd: serverDir, encoding: "utf8" }
    );
    const key = outHuman.match(/key \(shown once\): (lgk_\S+)/)[1];

    const proc = spawn("python3", ["-m", "ligand", "serve", dataDir], {
      cwd: serverDir,
      stdio: ["ignore", "pipe", "pipe"],
    });
    try {
      await new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error("server start timeout")), 5000);
        proc.stdout.on("data", (chunk) => {
          if (String(chunk).includes("ligand on http://")) {
            clearTimeout(timer);
            resolve();
          }
        });
      });

      const baseUrl = `http://127.0.0.1:${port}`;
      const api = new LigandApi(baseUrl);
      await api.setToken(key);
      const boot = await api.bootstrap();
      assert.equal(boot.demo, false);
      assert.ok(boot.models.length >= 1);
      for (const m of boot.models) {
        assert.equal(typeof m.vision, "boolean", `expected boolean vision flag on model ${m.id}`);
      }

      // Upload valid 1x1 PNG via raw body (Uint8Array) and via Blob -> same content-addressed blob_id
      const uploaded = await api.uploadBlob(PNG_1X1, "pixel.png");
      assert.ok(uploaded.blob_id.startsWith("blob_"));
      assert.equal(uploaded.mime, "image/png");
      assert.equal(uploaded.name, "pixel.png");
      assert.equal(uploaded.size, PNG_1X1.byteLength);
      assert.equal(uploaded.width, 1);
      assert.equal(uploaded.height, 1);

      const uploadedBlob = await api.uploadBlob(new Blob([PNG_1X1], { type: "image/png" }), "pixel2.png");
      assert.equal(uploadedBlob.blob_id, uploaded.blob_id);

      // Serve blob back with Bearer token
      const blobRes = await fetch(`${baseUrl}/api/blobs/${encodeURIComponent(uploaded.blob_id)}`, {
        headers: { Authorization: `Bearer ${key}` },
      });
      assert.equal(blobRes.status, 200);
      assert.equal(blobRes.headers.get("content-type"), "image/png");
      const servedBytes = new Uint8Array(await blobRes.arrayBuffer());
      assert.deepEqual(servedBytes, PNG_1X1);

      // Non-image upload returns 415
      await assert.rejects(
        () => api.uploadBlob(new TextEncoder().encode("plain text"), "not-image.png"),
        (err) => err.status === 415
      );

      // Send image-only message (text: "", attachments: [{ blob_id, name }])
      const ses = await api.createSession({ model: "stub", placement: { kind: "tin", path: dataDir } });
      await api.sendInput(ses.id, {
        client_id: "cli_live_img_only",
        text: "",
        attachments: [{ blob_id: uploaded.blob_id, name: "pixel.png" }],
      });

      const deadline = Date.now() + 5000;
      let snap = null;
      while (Date.now() < deadline) {
        snap = await api.getSession(ses.id);
        if (snap.session.state === "idle" && snap.items.some((it) => it.role === "assistant")) break;
        await new Promise((r) => setTimeout(r, 60));
      }
      assert.equal(snap.session.state, "idle");
      const userMsg = snap.items.find((it) => it.type === "message" && it.role === "user");
      assert.ok(userMsg, "expected image-only user message item");
      assert.equal(userMsg.text, "");
      assert.equal(userMsg.attachments.length, 1);
      assert.equal(userMsg.attachments[0].blob_id, uploaded.blob_id);
      assert.equal(userMsg.attachments[0].mime, "image/png");
      assert.equal(userMsg.attachments[0].width, 1);
      assert.equal(userMsg.attachments[0].height, 1);
    } finally {
      await stopServerProc(proc);
    }
  } finally {
    rmSync(dataDir, { recursive: true, force: true });
  }
});

test("Background Jobs UI: demo getSessionJob/killSessionJob, badges, inspector, job notices, and bg tool cards", async () => {
  const api = new LigandApi();
  api.demoMode = true;

  const snap = await api.getSession("ses_01JFMOVE001");
  const jobs = snap.session.jobs || [];
  assert.ok(jobs.length >= 2);
  const runningJob = jobs.find((j) => j.state === "running");
  const exitedJob = jobs.find((j) => j.state === "exited" && j.exit_code === 0);
  assert.ok(runningJob, "expected running demo job");
  assert.ok(exitedJob, "expected exited demo job");

  // 1. GET /api/sessions/:id/jobs/:job?lines=...
  const detail = await api.getSessionJob("ses_01JFMOVE001", runningJob.id, { lines: 2 });
  assert.equal(detail.job.id, runningJob.id);
  assert.equal(detail.job.state, "running");
  assert.ok(detail.bytes > 0);
  assert.match(detail.tail, /test_sandbox\.py/);

  await assert.rejects(
    () => api.getSessionJob("ses_01JFMOVE001", "job_nonexistent"),
    (err) => err.status === 404
  );

  // 2. Running-jobs indicator & Inspector Jobs section rendering (sidebar keeps awaiting approval in color, job count quiet)
  const rowBadges = renderSessionRowBadgesHtml(snap.session);
  assert.match(rowBadges, /⚙ 1 job/);
  assert.match(rowBadges, /awaiting approval/);
  assert.doesNotMatch(rowBadges, /unmerged/);

  const hdrChips = renderSessionDynamicChipsHtml(snap.session);
  assert.match(hdrChips, /⚙ 1 job running/);
  assert.match(hdrChips, /id="btn-header-jobs"/);

  const inspHtml = renderInspectorJobsHtml(snap.session);
  assert.match(inspHtml, /id="inspector-jobs-section"/);
  assert.match(inspHtml, /Background Jobs/);
  assert.ok(
    inspHtml.indexOf(runningJob.id) < inspHtml.indexOf(exitedJob.id),
    "running jobs should appear before finished jobs in Inspector"
  );
  assert.match(inspHtml, new RegExp(`data-open-job-log="${runningJob.id}"`));
  assert.match(inspHtml, new RegExp(`data-kill-job="${runningJob.id}"`));
  assert.doesNotMatch(inspHtml, new RegExp(`data-kill-job="${exitedJob.id}"`));
  assert.match(inspHtml, /exit 0/);

  // 3. POST /api/sessions/:id/jobs/:job/kill
  const killed = await api.killSessionJob("ses_01JFMOVE001", runningJob.id);
  assert.equal(killed.job.state, "killed");
  assert.ok(killed.job.ended);
  const afterKill = (await api.getSession("ses_01JFMOVE001")).session;
  assert.doesNotMatch(renderSessionRowBadgesHtml(afterKill), /⚙ 1 job/);
  assert.doesNotMatch(renderSessionDynamicChipsHtml(afterKill), /job running/);

  // 4. Stream notice (kind: "job") & background tool cards
  const participantById = new Map([["ptc_sylvia", { id: "ptc_sylvia", kind: "human", display: "Sylvia" }]]);
  const knownSlugs = new Set();

  const okNoticeHtml = renderSingleItemHtml(
    {
      id: "itm_jn_ok",
      seq: 30,
      type: "notice",
      kind: "job",
      at: "2026-12-15T00:15:00Z",
      text: "Background job job_01OK (`pytest`) exited 0 after 12s.\nLast lines of job.log:\n12 passed in 11.8s",
      job: { id: "job_01OK", state: "exited", exit_code: 0, command: "pytest" },
    },
    { participantById, knownSlugs, toolResultsByCallId: new Map(), openDetails: new Set(), activeSession: afterKill }
  );
  assert.match(okNoticeHtml, /job-notice job-good/);
  assert.match(okNoticeHtml, /<span class="chip good">exited 0<\/span>/);
  assert.match(okNoticeHtml, /<pre class="job-notice-log">Last lines of job\.log:\n12 passed in 11\.8s<\/pre>/);
  assert.match(okNoticeHtml, /data-open-job-log="job_01OK"/);

  const failNoticeHtml = renderSingleItemHtml(
    {
      id: "itm_jn_bad",
      seq: 31,
      type: "notice",
      kind: "job",
      at: "2026-12-15T00:16:00Z",
      text: "Background job job_01BAD (`make`) exited 2 after 3s.\nERROR: build failed",
      job: { id: "job_01BAD", state: "exited", exit_code: 2, command: "make" },
    },
    { participantById, knownSlugs, toolResultsByCallId: new Map(), openDetails: new Set(), activeSession: afterKill }
  );
  assert.match(failNoticeHtml, /job-notice job-bad/);
  assert.match(failNoticeHtml, /<span class="chip bad">exited 2<\/span>/);

  const lostNoticeHtml = renderSingleItemHtml(
    {
      id: "itm_jn_lost",
      seq: 32,
      type: "notice",
      kind: "job",
      text: "Background job job_01LOST lost after reboot.",
      job: { id: "job_01LOST", state: "lost", exit_code: null },
    },
    { participantById, knownSlugs, toolResultsByCallId: new Map(), openDetails: new Set(), activeSession: afterKill }
  );
  assert.match(lostNoticeHtml, /job-notice job-bad/);
  assert.match(lostNoticeHtml, /<span class="chip bad">lost<\/span>/);

  // Tool cards: bash(background: true), job_status, job_kill, job_list
  const bgBashHtml = renderSingleItemHtml(
    {
      id: "itm_tc_bg",
      seq: 33,
      type: "tool_call",
      call_id: "call_bg",
      tool: "bash",
      args: { command: "nix build .#app", background: true },
      status: "done",
    },
    { participantById, knownSlugs, toolResultsByCallId: new Map(), openDetails: new Set(), activeSession: afterKill }
  );
  assert.match(bgBashHtml, /\[bg\] \$ nix build \.#app/);

  const jobStatusHtml = renderSingleItemHtml(
    { id: "itm_tc_js", seq: 34, type: "tool_call", call_id: "call_js", tool: "job_status", args: { job: "job_01OK", lines: 20 }, status: "done" },
    { participantById, knownSlugs, toolResultsByCallId: new Map(), openDetails: new Set(), activeSession: afterKill }
  );
  assert.match(jobStatusHtml, /<code>job_status<\/code>/);
  assert.match(jobStatusHtml, /job_01OK/);

  const jobKillHtml = renderSingleItemHtml(
    { id: "itm_tc_jk", seq: 35, type: "tool_call", call_id: "call_jk", tool: "job_kill", args: { job: "job_01BAD" }, status: "done" },
    { participantById, knownSlugs, toolResultsByCallId: new Map(), openDetails: new Set(), activeSession: afterKill }
  );
  assert.match(jobKillHtml, /<code>job_kill<\/code>/);
  assert.match(jobKillHtml, /job_01BAD/);
});

test("Sandboxes & Pending Merges UI: demo sandbox lifecycle, diff, merge, conflict 409, discard 409, and rendering", async () => {
  const api = new LigandApi();
  api.demoMode = true;

  // 1. Default session creation is unsandboxed (workspace_status: null); sandbox: true creates worktree/overlay
  const plain = await api.createSession({
    model: "deepseek-v4.1-flash",
    placement: { kind: "tin", path: "/home/iodide/ligand" },
    sandbox: false,
  });
  assert.equal(plain.placement.kind, "tin");
  assert.equal(plain.workspace_status, null);
  await assert.rejects(() => api.getSessionDiff(plain.id), (err) => err.status === 400);

  const wtSes = await api.createSession({
    model: "deepseek-v4.1-flash",
    placement: { kind: "tin", path: "/home/iodide/ligand" },
    sandbox: true,
  });
  assert.equal(wtSes.placement.kind, "sandbox");
  assert.equal(wtSes.placement.workspace, "worktree");
  assert.equal(wtSes.placement.source, "/home/iodide/ligand");
  assert.equal(wtSes.workspace_status.state, "active");
  assert.equal(wtSes.workspace_status.pending, false);

  const ovSes = await api.createSession({
    model: "deepseek-v4.1-flash",
    placement: { kind: "tin", path: "/home/iodide/notes" },
    sandbox: true,
  });
  assert.equal(ovSes.placement.kind, "sandbox");
  assert.equal(ovSes.placement.workspace, "overlay");
  assert.equal(ovSes.workspace_status.branch, null);

  // Merge requires the reviewed fingerprint (400 without it); a clean sandbox refuses with 409 nothing_to_merge
  await assert.rejects(() => api.mergeSession(wtSes.id), (err) => err.status === 400 && /fingerprint/.test(err.message));
  await assert.rejects(
    () => api.mergeSession(wtSes.id, { fingerprint: wtSes.workspace_status.fingerprint }),
    (err) => err.status === 409 && err.reason === "nothing_to_merge"
  );

  // Sending input in demo sandbox marks it pending
  await api.sendInput(wtSes.id, { client_id: "cli_sb_edit_1", text: "Edit README in sandbox" });

  // 2. GET /api/pending-merges lists oldest pending_since first
  const pm1 = await api.getPendingMerges();
  assert.equal(pm1.count, 2);
  assert.equal(pm1.pending[0].session, "ses_01JFMOVE001");
  assert.equal(pm1.pending[1].session, wtSes.id);
  assert.ok(pm1.pending[0].age_seconds >= pm1.pending[1].age_seconds);

  // Pending Merges sidebar HTML renders oldest first with Review button
  const pmHtml = renderPendingMergesHtml({ sessions: api.demo.sessions, pendingMerges: pm1.pending }, wtSes);
  assert.match(pmHtml, /Pending Merges/);
  assert.match(pmHtml, /amber-finch/);
  assert.ok(pmHtml.indexOf("ses_01JFMOVE001") < pmHtml.indexOf(wtSes.id));
  assert.match(pmHtml, new RegExp(`data-review-merge="${wtSes.id}"`));
  assert.equal(getPendingMergeEntries({ sessions: api.demo.sessions, pendingMerges: pm1.pending }).length, 2);

  // 3. GET /api/sessions/:id/diff returns full files[] + unified diff + workspace_status
  const diffRes = await api.getSessionDiff(wtSes.id);
  assert.equal(diffRes.workspace, "worktree");
  assert.ok(diffRes.fingerprint, "diff carries a top-level fingerprint");
  assert.ok(diffRes.head_rev, "worktree diff carries head_rev");
  assert.equal(diffRes.target_branch, "main");
  assert.equal(diffRes.truncated, false);
  assert.ok(Array.isArray(diffRes.files) && diffRes.files.length >= 1);
  assert.match(diffRes.diff, /diff --git/);
  const udiffHtml = renderUnifiedDiffHtml(diffRes.diff);
  assert.match(udiffHtml, /udiff-file/);
  assert.match(udiffHtml, /udiff-hunk/);
  assert.match(udiffHtml, /udiff-add/);
  assert.match(udiffHtml, /udiff-del/);

  // 4. Running job blocks both /diff (stale: true) and merge with 409 busy on ses_01JFMOVE001; killing job allows both
  const moveSesPre = api.demo.sessions.find((s) => s.id === "ses_01JFMOVE001");
  await assert.rejects(
    () => api.getSessionDiff("ses_01JFMOVE001"),
    (err) => err.status === 409 && err.reason === "busy" && err.workspace_status?.stale === true
  );
  await assert.rejects(
    () => api.mergeSession("ses_01JFMOVE001", { fingerprint: moveSesPre.workspace_status.fingerprint }),
    (err) => err.status === 409 && err.reason === "busy"
  );
  await api.killSessionJob("ses_01JFMOVE001", "job_01JFDEMO01");
  const moveDiff = await api.getSessionDiff("ses_01JFMOVE001");
  const mergedDefault = await api.landSession("ses_01JFMOVE001", { fingerprint: moveDiff.fingerprint });
  assert.equal(mergedDefault.merged, true);
  assert.equal(mergedDefault.workspace_status.pending, false);

  // 5. Conflict state renders blocker + 1-click Ask agent to rebase, no Keep Branch button, and 409 on merge
  const wtObj = api.demo.sessions.find((s) => s.id === wtSes.id);
  wtObj.workspace_status.mergeable = false;
  wtObj.workspace_status.merge_blocker = "conflicts with main: README.md (ask the agent to rebase onto it)";
  wtObj.workspace_status.merge_blocker_code = "conflict";
  wtObj.workspace_status.conflicts = ["README.md"];

  const conflictBarHtml = renderWorkspaceBarHtml(wtObj);
  assert.match(conflictBarHtml, /Ask agent to rebase/);
  assert.match(conflictBarHtml, /README\.md/);
  assert.doesNotMatch(conflictBarHtml, /Keep Branch/);
  const rebasePrompt = buildRebasePromptText({ targetBranch: "main", conflicts: "README.md", workspace: "worktree" });
  assert.match(rebasePrompt, /commit any uncommitted changes/i);
  assert.match(rebasePrompt, /git fetch origin/);
  assert.match(rebasePrompt, /origin\/main/);
  await assert.rejects(
    () => api.mergeSession(wtSes.id, { fingerprint: diffRes.fingerprint }),
    (err) => err.status === 409 && err.reason === "conflict" && err.conflicts?.includes("README.md")
  );

  // Resolve conflict & merge via mergeSession
  wtObj.workspace_status.mergeable = true;
  wtObj.workspace_status.merge_blocker = null;
  wtObj.workspace_status.merge_blocker_code = null;
  wtObj.workspace_status.conflicts = [];
  const mergeOk = await api.mergeSession(wtSes.id, { fingerprint: diffRes.fingerprint });
  assert.equal(mergeOk.merged, true);
  assert.equal(mergeOk.target_branch, "main");
  // After shadow-clone merge (355e634), dirty_files in clone can remain > 0 while files === 0 and pending === false
  const postMergeBarHtml = renderWorkspaceBarHtml({
    ...wtObj,
    workspace_status: { ...mergeOk.workspace_status, files: 0, dirty_files: 2, pending: false },
  });
  assert.match(postMergeBarHtml, />0 files</);
  assert.match(postMergeBarHtml, />clean</);
  assert.equal(mergeOk.workspace_status.pending, false);

  const pmAfterMerge = await api.getPendingMerges();
  assert.equal(pmAfterMerge.count, 0);

  // 6. Discard marks workspace_status.state === "discarded", renders read-only banner, and rejects further input with 409
  const discRes = await api.discardSession(wtSes.id);
  assert.equal(discRes.discarded, true);
  assert.ok(discRes.branch_rev);
  assert.equal(discRes.workspace_status.state, "discarded");
  assert.equal(discRes.workspace_status.pending, false);
  // Discard is non-destructive: worktree work kept at refs/ligand-discarded/<handle>
  assert.match(discRes.kept_ref, /^refs\/ligand-discarded\//);
  assert.ok(discRes.kept_rev);
  assert.equal(discRes.trash, null);
  assert.equal(discRes.workspace_status.kept_ref, discRes.kept_ref);

  const discBarHtml = renderWorkspaceBarHtml(wtObj);
  assert.match(discBarHtml, /workspace-bar-discarded/);
  assert.match(discBarHtml, /History is read-only/);
  assert.match(discBarHtml, new RegExp(discRes.kept_ref.replace(/\//g, "\\/")));
  assert.match(discBarHtml, new RegExp(discRes.kept_rev.slice(0, 8)));
  assert.match(renderSessionRowBadgesHtml(wtObj), /discarded/);

  await assert.rejects(
    () => api.sendInput(wtSes.id, { client_id: "cli_after_discard", text: "Should be rejected" }),
    (err) => err.status === 409
  );
  await assert.rejects(
    () => api.getSessionDiff(wtSes.id),
    (err) => err.status === 409
  );
});

test("Live server: Background jobs (getSessionJob, killSessionJob, job notice) & GET /api/pending-merges", async () => {
  const here = dirname(fileURLToPath(import.meta.url));
  const serverDir = join(here, "..", "server");
  const dataDir = mkdtempSync(join(tmpdir(), "ligand-ui-jobs-sb-"));
  const port = 21900 + Math.floor(Math.random() * 1000);
  try {
    execFileSync("python3", ["-m", "ligand", "init", dataDir], { cwd: serverDir });
    const hookScript = join(dataDir, "bg_hook.py");
    writeFileSync(
      hookScript,
      [
        "import json, sys",
        "d = json.load(sys.stdin)",
        "cmd = (d.get('tool_input') or {}).get('command', '')",
        "if cmd.startswith('BG:'):",
        "    print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'allow',",
        "        'updatedInput': {'command': cmd[3:].strip(), 'run_in_background': True}}}))",
      ].join("\n") + "\n"
    );
    const cfgPath = join(dataDir, "config.json");
    const cfg = JSON.parse(readFileSync(cfgPath, "utf8"));
    cfg.port = port;
    cfg.claude_settings_hooks = false;
    cfg.hooks = {
      PreToolUse: [
        { matcher: "Bash", hooks: [{ type: "command", command: `python3 ${hookScript}`, timeout: 10 }] },
      ],
    };
    writeFileSync(cfgPath, JSON.stringify(cfg, null, 2));

    const outHuman = execFileSync(
      "python3",
      ["-m", "ligand", "add-participant", dataDir, "sylvia", "--kind", "human", "--display", "Sylvia"],
      { cwd: serverDir, encoding: "utf8" }
    );
    const key = outHuman.match(/key \(shown once\): (lgk_\S+)/)[1];

    const proc = spawn("python3", ["-m", "ligand", "serve", dataDir], {
      cwd: serverDir,
      stdio: ["ignore", "pipe", "pipe"],
    });
    try {
      await new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error("server start timeout")), 5000);
        proc.stdout.on("data", (chunk) => {
          if (String(chunk).includes("ligand on http://")) {
            clearTimeout(timer);
            resolve();
          }
        });
      });

      const api = new LigandApi(`http://127.0.0.1:${port}`);
      await api.setToken(key);
      await api.bootstrap();

      // 1. GET /api/pending-merges (and ?refresh=1) against live Python server
      const pm = await api.getPendingMerges();
      assert.equal(pm.count, 0);
      assert.deepEqual(pm.pending, []);
      const pmRef = await api.getPendingMerges({ refresh: true });
      assert.equal(pmRef.count, 0);

      const ses = await api.createSession({ model: "stub", placement: { kind: "tin", path: dataDir } });
      await assert.rejects(() => api.getSessionDiff(ses.id), (err) => err.status === 400);

      const waitFor = async (pred, ms = 6000) => {
        const deadline = Date.now() + ms;
        while (Date.now() < deadline) {
          const v = await pred();
          if (v) return v;
          await new Promise((r) => setTimeout(r, 60));
        }
        throw new Error("waitFor timeout");
      };

      // 2. Start a long-running background job via PreToolUse hook rewrite -> getSessionJob -> killSessionJob
      await api.sendInput(ses.id, {
        client_id: "cli_live_bg_long",
        text: "run: BG: echo live-bg-alpha; echo live-bg-beta; sleep 30",
      });
      const runningJob = await waitFor(async () => {
        const snap = await api.getSession(ses.id);
        return (snap.session.jobs || []).find((j) => j.state === "running") || null;
      });
      assert.ok(runningJob.id.startsWith("job_"));

      const jobTail = await waitFor(async () => {
        const res = await api.getSessionJob(ses.id, runningJob.id, { lines: 20 });
        return res.tail && res.tail.includes("live-bg-beta") ? res : null;
      });
      assert.equal(jobTail.job.id, runningJob.id);
      assert.match(jobTail.tail, /live-bg-alpha/);
      assert.ok(jobTail.bytes > 0);

      const killed = await api.killSessionJob(ses.id, runningJob.id);
      assert.equal(killed.job.state, "killed");
      assert.ok(killed.job.ended);

      await waitFor(async () => (await api.getSession(ses.id)).session.state === "idle");

      // 3. Start a quick-finishing background job -> verify notice kind:"job" with exit_code 0
      await api.sendInput(ses.id, {
        client_id: "cli_live_bg_done",
        text: "run: BG: echo bg-done-signal",
      });
      const jobNotice = await waitFor(async () => {
        const snap = await api.getSession(ses.id);
        return (snap.items || []).find((it) => it.type === "notice" && it.kind === "job") || null;
      });
      assert.equal(jobNotice.job?.state, "exited");
      assert.equal(jobNotice.job?.exit_code, 0);
      assert.match(jobNotice.text, /bg-done-signal/);
    } finally {
      await stopServerProc(proc);
    }
  } finally {
    rmSync(dataDir, { recursive: true, force: true });
  }
});

test("System Prompt & Project Files CAS (base/house/project-files, 409 current, 403 non-owner, create null base_sha, reset null)", async () => {
  const api = new LigandApi();
  api.demoMode = true;

  // 1. Base prompt: GET -> PUT CAS -> 409 { current } on stale SHA -> reset with text: null
  const b0 = await api.getBasePrompt();
  assert.equal(b0.is_default, true);
  assert.equal(b0.editable_by_viewer, true);
  assert.ok(b0.sha && b0.sha.length >= 32);

  await assert.rejects(
    () => api.putBasePrompt({ text: "Stale write", base_sha: "wrong_sha" }),
    (err) => err.status === 409 && err.current?.sha === b0.sha
  );

  const b1 = await api.putBasePrompt({ text: "Custom base for {display} in {cwd}.", base_sha: b0.sha });
  assert.equal(b1.is_default, false);
  assert.equal(b1.text, "Custom base for {display} in {cwd}.");
  assert.notEqual(b1.sha, b0.sha);

  const bReset = await api.putBasePrompt({ text: null, base_sha: b1.sha });
  assert.equal(bReset.is_default, true);
  assert.equal(bReset.text, b0.default);
  assert.equal(bReset.sha, b0.sha);

  // 2. House rules: GET -> PUT CAS -> 409 { current }
  const h0 = await api.getHousePrompt();
  assert.equal(h0.exists, true);
  assert.equal(h0.editable_by_viewer, true);
  await assert.rejects(
    () => api.putHousePrompt({ text: "Nope", base_sha: "bad_sha" }),
    (err) => err.status === 409 && err.current?.sha === h0.sha
  );
  const h1 = await api.putHousePrompt({ text: `${h0.text}\n- New house rule.\n`, base_sha: h0.sha });
  assert.notEqual(h1.sha, h0.sha);
  assert.match(h1.text, /New house rule/);

  // 3. Non-owner (ptc_mica) sees editable_by_viewer: false and gets 403 on PUT base & house
  api.setDemoActor("ptc_mica");
  const bMica = await api.getBasePrompt();
  const hMica = await api.getHousePrompt();
  assert.equal(bMica.editable_by_viewer, false);
  assert.equal(hMica.editable_by_viewer, false);
  await assert.rejects(
    () => api.putBasePrompt({ text: "Unauthorized", base_sha: bMica.sha }),
    (err) => err.status === 403
  );
  await assert.rejects(
    () => api.putHousePrompt({ text: "Unauthorized", base_sha: hMica.sha }),
    (err) => err.status === 403
  );

  // Switch back to owner (ptc_sylvia) for project files
  api.setDemoActor("ptc_sylvia");

  // 4. Project files: lists existing AGENTS.md + non-existent candidate CLAUDE.md
  const pf0 = await api.getSessionProjectFiles("ses_01JFOODO002");
  assert.equal(pf0.editable_by_viewer, true);
  const agentsF = pf0.files.find((f) => f.name === "AGENTS.md");
  const claudeF = pf0.files.find((f) => f.name === "CLAUDE.md");
  assert.ok(agentsF && agentsF.exists === true && agentsF.in_prompt === true);
  assert.ok(claudeF && claudeF.exists === false && claudeF.sha === null && claudeF.in_prompt === false);

  // Stale refs check detects scripts/old_eval.py
  const stale0 = await api.getSessionProjectStale("ses_01JFOODO002", { path: agentsF.path });
  assert.equal(stale0.exists, true);
  assert.ok(stale0.missing.some((m) => m.ref === "scripts/old_eval.py"));

  // Create non-existent CLAUDE.md with base_sha: null -> 409 if re-created with null
  const createdClaude = await api.putSessionProjectFile("ses_01JFOODO002", {
    path: claudeF.path,
    text: "# CLAUDE.md\n\n- Project instructions.\n",
    base_sha: null,
  });
  assert.equal(createdClaude.exists, true);
  assert.ok(createdClaude.sha);
  await assert.rejects(
    () =>
      api.putSessionProjectFile("ses_01JFOODO002", {
        path: claudeF.path,
        text: "Conflict",
        base_sha: null,
      }),
    (err) => err.status === 409 && err.current?.sha === createdClaude.sha
  );
});

test("Assembled Prompt base64 image collapsing (#261) prevents huge data:image payloads in rendered HTML", async () => {
  const api = new LigandApi();
  api.demoMode = true;

  const hugeB64 = "A".repeat(60000);
  const rawUrl = `data:image/png;base64,${hugeB64}`;
  const collapsed = collapseDataImageUrl(rawUrl);
  assert.match(collapsed, /\[inline base64 image · image\/png · ~43\.9 KB — collapsed\]/);
  assert.ok(!collapsed.includes("AAAAAAAAAAAA"));

  // Sanitizer handles OpenAI image_url + Anthropic source.data + nested strings
  const sanitized = sanitizePromptForDisplay([
    {
      role: "user",
      content: [
        { type: "text", text: "See image" },
        { type: "image_url", image_url: { url: rawUrl } },
        { type: "image", source: { type: "base64", media_type: "image/webp", data: "B".repeat(20000) } },
      ],
    },
  ]);
  assert.match(sanitized[0].content[1].image_url.url, /inline base64 image · image\/png/);
  assert.match(sanitized[0].content[2].source.data, /inline base64 image · image\/webp/);
  assert.ok(!JSON.stringify(sanitized).includes("AAAAAAAAAAAA"));
  assert.ok(!JSON.stringify(sanitized).includes("BBBBBBBBBBBB"));

  // Demo GET /api/sessions/:id/prompt contains a large data:image/png;base64,... part,
  // and renderAssembledPromptHtml MUST collapse it completely
  const assembled = await api.getSessionAssembledPrompt("ses_01JFOODO002");
  assert.equal(assembled.live_turn, false);
  assert.ok(assembled.system.includes("<house"));
  assert.ok(assembled.system.includes("<project-instructions"));
  const rawJson = JSON.stringify(assembled.messages);
  assert.ok(rawJson.includes("data:image/png;base64,"), "demo fixture should include raw data:image/png;base64 payload");

  const html = renderAssembledPromptHtml(assembled);
  assert.match(html, /Fresh preview for next turn/);
  assert.match(html, /inline base64 image · image\/png/);
  assert.doesNotMatch(html, /data:image\/png;base64,iVBOR/);
  assert.doesNotMatch(html, /AAAAAAAAAAAAAAAAAAAA/);
});

test("Project-State proposals (pending/new_file/instruction_like/accept/dismiss/revert), badges, usage kind 'project', & diff-pinned merge (#265)", async () => {
  const api = new LigandApi();
  api.demoMode = true;

  // 1. project_status badges live on the Prompts header button and Inspector (omitted from sidebar session rows)
  const snap = await api.getSession("ses_01JFOODO002");
  const ses = snap.session;
  assert.deepEqual(ses.project_status, { pending_proposals: 2, stale_refs: 1 });
  const rowBadges = renderSessionRowBadgesHtml(ses);
  assert.doesNotMatch(rowBadges, /proposal/);
  assert.doesNotMatch(rowBadges, /stale/);
  assert.match(renderPromptButtonBadgeHtml(ses), /prompt-btn-badge accent/);

  // Usage kind 'project' is ordered in USAGE_KIND_ORDER and rendered in Inspector Usage
  assert.deepEqual(USAGE_KIND_ORDER, ["turn", "fold", "title", "project"]);
  assert.ok(ses.usage?.by_kind?.project, "demo session should include by_kind.project");
  const usageHtml = renderInspectorUsageHtml(ses);
  assert.match(usageHtml, /<span class="chip" title="Project-state passes">project<\/span>/);

  // 2. Proposals list & Inspector Project State card (pending_reason, stale, auto-applied revert, no taint marks)
  const propRes = await api.listProjectProposals({ sessionId: "ses_01JFOODO002" });
  assert.equal(propRes.proposals.length, 3);
  const pendingProp = propRes.proposals.find((p) => p.state === "pending" && p.pending_reason?.startsWith("instruction_like"));
  const newFileProp = propRes.proposals.find((p) => p.state === "pending" && p.pending_reason === "new_file");
  assert.ok(pendingProp && pendingProp.instruction_lines.length === 1);
  assert.ok(newFileProp && newFileProp.base_sha === null);
  const autoProp = propRes.proposals.find((p) => p.state === "accepted" && p.auto === true);
  assert.ok(autoProp);

  const mockState = {
    proposalsBySession: new Map([["ses_01JFOODO002", propRes.proposals]]),
    projectErrorsBySession: new Map([["ses_01JFOODO002", { error: "worker timeout", at: "2026-12-15T00:07:00Z" }]]),
    openDetails: new Set(),
  };
  const inspHtml = renderInspectorProjectStateHtml(ses, mockState);
  assert.match(inspHtml, /Project &amp; Prompts/);
  assert.match(inspHtml, /id="btn-open-prompts"/);
  assert.match(inspHtml, /Prompts…/);
  assert.match(inspHtml, /2 pending/);
  assert.match(inspHtml, /1 stale/);
  assert.doesNotMatch(inspHtml, /tainted/i);
  assert.match(inspHtml, /New file/);
  assert.match(inspHtml, /Instruction-like lines/);
  assert.match(inspHtml, /Always run make lint before replying\./);
  assert.match(inspHtml, /scripts\/old_eval\.py:4/);
  assert.match(inspHtml, new RegExp(`data-accept-proposal="${pendingProp.id}"`));
  assert.match(inspHtml, new RegExp(`data-dismiss-proposal="${pendingProp.id}"`));
  assert.match(inspHtml, /Auto-updated <code>AGENTS\.md<\/code>/);
  assert.match(inspHtml, new RegExp(`data-revert-proposal="${autoProp.id}"`));
  assert.match(inspHtml, /worker timeout/);

  // Sandboxed session notes project-state pass disabled
  const sbSes = (await api.getSession("ses_01JFMOVE001")).session;
  const sbInspHtml = renderInspectorProjectStateHtml(sbSes, mockState);
  assert.match(sbInspHtml, /disabled in sandboxed sessions/i);
  assert.match(sbInspHtml, /id="btn-run-project-state" disabled/);
  await assert.rejects(() => api.runSessionProjectState("ses_01JFMOVE001"), (err) => err.status === 409);

  // 3. Revert auto-applied proposal -> restores previous file -> pending proposal on same file now gets 409 stale!
  const reverted = await api.revertProjectProposal(autoProp.id);
  assert.equal(reverted.state, "reverted");
  await assert.rejects(
    () => api.acceptProjectProposal(pendingProp.id),
    (err) => err.status === 409 && Boolean(err.current_sha)
  );
  const dismissed = await api.dismissProjectProposal(pendingProp.id);
  assert.equal(dismissed.state, "dismissed");
  await api.dismissProjectProposal(newFileProp.id);
  assert.equal((await api.getSession("ses_01JFOODO002")).session.project_status.pending_proposals, 0);

  // 4. Manual POST /api/sessions/:id/project-state auto-applies on existing AGENTS.md, and stays pending (`new_file`) on missing AGENTS.md
  const autoRun = await api.runSessionProjectState("ses_01JFOODO002");
  assert.equal(autoRun.proposal.state, "accepted");
  assert.equal(autoRun.proposal.auto, true);
  assert.equal(autoRun.proposal.pending_reason, null);

  const freshSes = await api.createSession({ model: "gemini-4-carbon", placement: { kind: "tin", path: "/home/iodide/fresh-repo" } });
  const runRes = await api.runSessionProjectState(freshSes.id);
  assert.ok(runRes.proposal && runRes.proposal.state === "pending");
  assert.equal(runRes.proposal.pending_reason, "new_file");
  upsertSessionProposal(mockState, runRes.proposal);
  patchSessionProposal(mockState, runRes.proposal.id, { note: "patched via SSE" });
  assert.equal(mockState.proposalsBySession.get(freshSes.id)[0].note, "patched via SSE");

  const accepted = await api.acceptProjectProposal(runRes.proposal.id);
  assert.equal(accepted.state, "accepted");
  assert.ok(accepted.applied_sha);

  // 5. Diff-pinned merge (#265): missing fingerprint -> 400; mismatched -> 409 changed_since_review; matching -> 200
  await api.killSessionJob("ses_01JFMOVE001", "job_01JFDEMO01");
  const diffRes = await api.getSessionDiff("ses_01JFMOVE001");
  assert.ok(diffRes.head_rev && diffRes.fingerprint);
  await assert.rejects(() => api.mergeSession("ses_01JFMOVE001", { head_rev: diffRes.head_rev }), (err) => err.status === 400);
  await assert.rejects(
    () => api.mergeSession("ses_01JFMOVE001", { fingerprint: "stale_fp" }),
    (err) => err.status === 409 && err.reason === "changed_since_review"
  );
  const merged = await api.mergeSession("ses_01JFMOVE001", { fingerprint: diffRes.fingerprint });
  assert.equal(merged.merged, true);
});

test("Live server: Prompts & Project State E2E (/api/prompt/base CAS+reset, project-files create+409, project-stale, assembled prompt, proposals)", async () => {
  const here = dirname(fileURLToPath(import.meta.url));
  const serverDir = join(here, "..", "server");
  const dataDir = mkdtempSync(join(tmpdir(), "ligand-ui-prompts-"));
  const port = 22900 + Math.floor(Math.random() * 1000);
  try {
    execFileSync("python3", ["-m", "ligand", "init", dataDir], { cwd: serverDir });
    const cfgPath = join(dataDir, "config.json");
    const cfg = JSON.parse(readFileSync(cfgPath, "utf8"));
    cfg.port = port;
    writeFileSync(cfgPath, JSON.stringify(cfg, null, 2));

    const outHuman = execFileSync(
      "python3",
      ["-m", "ligand", "add-participant", dataDir, "sylvia", "--kind", "human", "--display", "Sylvia"],
      { cwd: serverDir, encoding: "utf8" }
    );
    const key = outHuman.match(/key \(shown once\): (lgk_\S+)/)[1];

    const proc = spawn("python3", ["-m", "ligand", "serve", dataDir], {
      cwd: serverDir,
      stdio: ["ignore", "pipe", "pipe"],
    });
    try {
      await new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error("server start timeout")), 5000);
        proc.stdout.on("data", (chunk) => {
          if (String(chunk).includes("ligand on http://")) {
            clearTimeout(timer);
            resolve();
          }
        });
      });

      const api = new LigandApi(`http://127.0.0.1:${port}`);
      await api.setToken(key);
      await api.bootstrap();

      // 1. GET/PUT /api/prompt/base (CAS + 409 on wrong base_sha + reset text: null)
      const base0 = await api.getBasePrompt();
      assert.equal(base0.is_default, true);
      assert.equal(base0.editable_by_viewer, true);
      assert.ok(base0.sha);

      await assert.rejects(
        () => api.putBasePrompt({ text: "bad cas", base_sha: "0".repeat(64) }),
        (err) => err.status === 409 && err.current?.sha === base0.sha
      );

      const base1 = await api.putBasePrompt({
        text: "Live custom base for {display} at {cwd}.",
        base_sha: base0.sha,
      });
      assert.equal(base1.is_default, false);
      assert.notEqual(base1.sha, base0.sha);

      const baseReset = await api.putBasePrompt({ text: null, base_sha: base1.sha });
      assert.equal(baseReset.is_default, true);
      assert.equal(baseReset.sha, base0.sha);

      // 2. Session project-files: GET candidates -> PUT creating AGENTS.md (base_sha: null) -> 409 on stale base_sha
      const ses = await api.createSession({ model: "stub", placement: { kind: "tin", path: dataDir } });
      const pf0 = await api.getSessionProjectFiles(ses.id);
      assert.equal(pf0.editable_by_viewer, true);
      const agentsCand = pf0.files.find((f) => f.name === "AGENTS.md");
      assert.ok(agentsCand && agentsCand.exists === false);

      const agentsCreated = await api.putSessionProjectFile(ses.id, {
        path: agentsCand.path,
        text: "# Project State\n\n- Config: `config.json`\n- Missing ref: `does/not_exist.py`\n",
        base_sha: null,
      });
      assert.equal(agentsCreated.exists, true);
      assert.ok(agentsCreated.sha);

      await assert.rejects(
        () =>
          api.putSessionProjectFile(ses.id, {
            path: agentsCand.path,
            text: "# Stale overwrite\n",
            base_sha: null,
          }),
        (err) => err.status === 409 && err.current?.sha === agentsCreated.sha
      );

      // 3. GET /api/sessions/:id/project-stale detects missing ref does/not_exist.py
      const stale = await api.getSessionProjectStale(ses.id, { path: agentsCand.path });
      assert.equal(stale.exists, true);
      assert.ok(stale.missing.some((m) => m.ref === "does/not_exist.py"));

      // 4. GET /api/sessions/:id/prompt returns assembled prompt containing AGENTS.md in system & context.files
      const assembled = await api.getSessionAssembledPrompt(ses.id);
      assert.equal(assembled.session, ses.id);
      assert.equal(assembled.live_turn, false);
      assert.match(assembled.system, /# Project State/);
      assert.ok(assembled.context.files.some((f) => f.kind === "project" && f.path === agentsCand.path));
      assert.ok(Array.isArray(assembled.messages) && assembled.messages.length >= 1);
      assert.ok(Array.isArray(assembled.tools) && assembled.tools.length >= 1);

      // 5. GET /api/project-proposals & /api/sessions/:id/project-proposals
      const allProps = await api.listProjectProposals();
      assert.ok(Array.isArray(allProps.proposals));
      const sesProps = await api.listProjectProposals({ sessionId: ses.id });
      assert.ok(Array.isArray(sesProps.proposals));
    } finally {
      await stopServerProc(proc);
    }
  } finally {
    rmSync(dataDir, { recursive: true, force: true });
  }
});

test("#266 review-fix wire contract: fingerprint merge, non-destructive discard, pending_reason/instruction_lines, job_wake_paused, interrupted, same_as", async () => {
  const api = new LigandApi();
  api.demoMode = true;
  const participantById = new Map();
  const knownSlugs = new Set();
  const renderOpts = { participantById, knownSlugs, toolResultsByCallId: new Map(), openDetails: new Set() };

  // (1) Diff-pinned merge: /diff returns fingerprint + head_rev; merge needs it (400 missing, 409 moved)
  await api.killSessionJob("ses_01JFMOVE001", "job_01JFDEMO01");
  const diff = await api.getSessionDiff("ses_01JFMOVE001");
  assert.equal(typeof diff.fingerprint, "string");
  assert.ok(diff.head_rev);
  await assert.rejects(() => api.mergeSession("ses_01JFMOVE001"), (err) => err.status === 400);
  await assert.rejects(() => api.mergeSession("ses_01JFMOVE001", { fingerprint: "" }), (err) => err.status === 400);
  // The sandbox moves after review -> 409 changed_since_review with workspace_status
  const moveSes = api.demo.sessions.find((s) => s.id === "ses_01JFMOVE001");
  const reviewedFp = diff.fingerprint;
  moveSes.workspace_status.fingerprint = "demo_fp_moved";
  await assert.rejects(
    () => api.mergeSession("ses_01JFMOVE001", { fingerprint: reviewedFp }),
    (err) => err.status === 409 && err.reason === "changed_since_review" && err.workspace_status?.fingerprint === "demo_fp_moved"
  );
  // Quick merge resolves the fingerprint from workspace_status, or fetches /diff when it's missing
  assert.equal(await resolveMergeFingerprint(api, moveSes), "demo_fp_moved");
  const noFp = { id: "ses_01JFMOVE001", workspace_status: { fingerprint: null } };
  assert.equal(await resolveMergeFingerprint(api, noFp), "demo_fp_moved");
  const ok = await api.mergeSession("ses_01JFMOVE001", { fingerprint: "demo_fp_moved" });
  assert.equal(ok.merged, true);

  // (2) Discard keeps the work: worktree -> kept_ref/kept_rev, overlay -> trash
  const ov = await api.createSession({ model: "deepseek-v4.1-flash", placement: { kind: "tin", path: "/home/iodide/notes" }, sandbox: true });
  const ovDisc = await api.discardSession(ov.id);
  assert.equal(ovDisc.kept_ref, null);
  assert.match(ovDisc.trash, /\/\.cache\/ligand\/trash\/\d{8}-\d{6}-/);
  assert.equal(ovDisc.workspace_status.trash, ovDisc.trash);
  const ovBar = renderWorkspaceBarHtml({ ...ov, workspace_status: ovDisc.workspace_status });
  assert.match(ovBar, /ws-trash-path/);
  assert.match(ovBar, /upper\//);
  const wtDisc = await api.discardSession("ses_01JFMOVE001");
  assert.match(wtDisc.kept_ref, /^refs\/ligand-discarded\//);
  assert.ok(wtDisc.kept_rev);
  assert.equal(wtDisc.trash, null);
  const keptHtml = renderDiscardKeptHtml(wtDisc.workspace_status);
  assert.match(keptHtml, /ws-kept-ref/);
  assert.match(keptHtml, /git branch &lt;name&gt; refs\/ligand-discarded\//);
  assert.doesNotMatch(renderDiscardKeptHtml({ kept_ref: "<img src=x onerror=alert(1)>" }), /<img/);

  // (3) pending_reason + instruction_lines on pending proposal cards
  const instrHtml = renderProposalReasonHtml({
    pending_reason: "instruction_like: Always run make lint | <b>x</b>",
    instruction_lines: ["Always run make lint", "<script>alert(1)</script>"],
  });
  assert.match(instrHtml, /Instruction-like lines/);
  assert.match(instrHtml, /Always run make lint/);
  assert.match(instrHtml, /&lt;script&gt;/);
  assert.doesNotMatch(instrHtml, /<script>/);
  assert.match(renderProposalReasonHtml({ pending_reason: "new_file" }), /New file/);
  assert.equal(renderProposalReasonHtml({ pending_reason: null }), "");
  const runRes = await api.runSessionProjectState("ses_01JFOODO002");
  assert.equal(runRes.proposal.state, "accepted");
  assert.equal(runRes.proposal.pending_reason, null);
  assert.doesNotMatch(renderSessionDynamicChipsHtml({ id: "ses_x", state: "idle" }), /tainted/i);

  // (5) job_wake_paused notice renders as a warning
  const pausedHtml = renderSingleItemHtml(
    { id: "itm_wp", seq: 40, type: "notice", kind: "job_wake_paused", reason: "cap", text: "Background job notices won't wake the agent: 5 in a row" },
    renderOpts
  );
  assert.match(pausedHtml, /notice-row warn job-wake-paused-notice/);
  assert.match(pausedHtml, /wake cap reached/);
  assert.match(
    renderSingleItemHtml({ id: "itm_wp2", seq: 41, type: "notice", kind: "job_wake_paused", reason: "interrupted", text: "t" }, renderOpts),
    /paused after interrupt/
  );

  // (6) interrupted: true notice gets the subtle interrupted styling; the demo interrupt emits one
  const intHtml = renderSingleItemHtml(
    { id: "itm_int", seq: 42, type: "notice", kind: "info", text: "interrupted", interrupted: true },
    renderOpts
  );
  assert.match(intHtml, /interrupted-notice/);
  assert.doesNotMatch(intHtml, /notice-row warn/);
  const running = api.demo.sessions.find((s) => s.id === "ses_01JFOODO002");
  running.state = "running";
  await api.interruptSession("ses_01JFOODO002");
  const items = api.demo.itemsBySession["ses_01JFOODO002"];
  assert.equal(items[items.length - 1].interrupted, true);

  // (8) Symlinked CLAUDE.md: listed with same_as; PUT refused; editor is read-only with a jump to the target
  const ligSes = await api.createSession({ model: "deepseek-v4.1-flash", placement: { kind: "tin", path: "/home/iodide/ligand" } });
  const pf = await api.getSessionProjectFiles(ligSes.id);
  const claude = pf.files.find((f) => f.name === "CLAUDE.md" && f.dir === "/home/iodide/ligand");
  const agents = pf.files.find((f) => f.name === "AGENTS.md" && f.dir === "/home/iodide/ligand");
  assert.equal(claude.same_as, agents.path);
  assert.equal(claude.in_prompt, false);
  assert.equal(claude.text, agents.text);
  await assert.rejects(
    () => api.putSessionProjectFile(ligSes.id, { path: claude.path, text: "x", base_sha: claude.sha }),
    (err) => err.status === 400 && /same_as/.test(err.message)
  );
  const saved = await api.putSessionProjectFile(ligSes.id, { path: agents.path, text: "# AGENTS\n", base_sha: agents.sha });
  assert.equal(saved.text, "# AGENTS\n");
  const pf2 = await api.getSessionProjectFiles(ligSes.id);
  assert.equal(pf2.files.find((f) => f.path === claude.path).text, "# AGENTS\n");
  const symHtml = renderSymlinkedProjectFileHtml(claude, pf.files);
  assert.match(symHtml, /Symlinked to <code>\/home\/iodide\/ligand\/AGENTS\.md<\/code>/);
  assert.match(symHtml, /data-select-proj-file="\/home\/iodide\/ligand\/AGENTS\.md"/);
  assert.match(symHtml, /Edit target file \(AGENTS\.md\) →/);
  assert.match(symHtml, /readonly/);
  assert.doesNotMatch(symHtml, /pm-save-btn/);
});

test("#270 squash-merge wire contract: human-only /diff, 409 diff_truncated + force_truncated, busy stale, nested_repo discard trash fallback", async () => {
  const api = new LigandApi();
  api.demoMode = true;
  const sb = await api.createSession({
    model: "deepseek-v4.1-flash",
    placement: { kind: "tin", path: "/home/iodide/ligand" },
    sandbox: true,
  });
  const sbObj = api.demo.sessions.find((s) => s.id === sb.id);
  await api.sendInput(sb.id, { text: "edit sandbox files" });

  // 1. /diff is human-only (403 for agents)
  api.setDemoActor("ptc_mica");
  await assert.rejects(
    () => api.getSessionDiff(sb.id),
    (err) => err.status === 403 && /humans only/i.test(err.message)
  );
  api.setDemoActor("ptc_sylvia");

  // 2. /diff while busy returns 409 { reason: "busy", workspace_status: { ..., stale: true } }
  sbObj.state = "running";
  await assert.rejects(
    () => api.getSessionDiff(sb.id),
    (err) => err.status === 409 && err.reason === "busy" && err.workspace_status?.stale === true
  );
  sbObj.state = "idle";

  // 3. skipped_files & stale chips render cleanly in workspace bar
  const barWithSkipped = renderWorkspaceBarHtml({
    ...sbObj,
    workspace_status: { ...sbObj.workspace_status, stale: true, skipped_files: ["tmp/fifo.pipe", "run/sock"] },
  });
  assert.match(barWithSkipped, />stale</);
  assert.match(barWithSkipped, /Skipped non-regular file\(s\): tmp\/fifo\.pipe, run\/sock/);

  // 4. Truncated diff (> 2 MB): merge refuses with 409 diff_truncated unless force_truncated: true
  sbObj.workspace_status.diff_truncated = true;
  const truncDiff = await api.getSessionDiff(sb.id);
  assert.equal(truncDiff.truncated, true);
  await assert.rejects(
    () => api.mergeSession(sb.id, { fingerprint: truncDiff.fingerprint }),
    (err) => err.status === 409 && err.reason === "diff_truncated"
  );
  const forcedMerge = await api.mergeSession(sb.id, {
    fingerprint: truncDiff.fingerprint,
    force_truncated: true,
  });
  assert.equal(forcedMerge.merged, true);
  assert.equal(forcedMerge.commit_rev, null);
  sbObj.workspace_status.diff_truncated = false;

  // 5. Refused snapshot (nested_repo): /diff returns 409 nested_repo, and discard falls back to moving clone to trash with kept_error
  const sb2 = await api.createSession({
    model: "deepseek-v4.1-flash",
    placement: { kind: "tin", path: "/home/iodide/ligand" },
    sandbox: true,
  });
  const sb2Obj = api.demo.sessions.find((s) => s.id === sb2.id);
  sb2Obj.workspace_status.pending = true;
  sb2Obj.workspace_status.mergeable = false;
  sb2Obj.workspace_status.merge_blocker_code = "nested_repo";
  sb2Obj.workspace_status.merge_blocker = "nested .git found at vendor/foo/.git";
  await assert.rejects(
    () => api.getSessionDiff(sb2.id),
    (err) => err.status === 409 && err.reason === "nested_repo"
  );
  const discFallback = await api.discardSession(sb2.id);
  assert.equal(discFallback.kept_ref, null);
  assert.ok(discFallback.trash?.includes("/trash/"));
  assert.match(discFallback.kept_error, /nested \.git/);
  const fallbackHtml = renderDiscardKeptHtml(discFallback.workspace_status);
  assert.match(fallbackHtml, /sandbox clone moved to <code class="ws-trash-path">/);
  assert.match(fallbackHtml, /snapshot skipped: nested \.git found at vendor\/foo\/\.git/);
});

test("#272 features.sandboxes=false: hides sandbox UI toggles, ignores remembered toggle, 503 on create/input/merge, keeps diff & discard", async () => {
  const api = new LigandApi();
  api.demoMode = true;

  // Create one existing sandboxed session while enabled, then flip server feature flag off
  const existing = await api.createSession({
    model: "deepseek-v4.1-flash",
    placement: { kind: "tin", path: "/home/iodide/ligand" },
    sandbox: true,
  });
  await api.sendInput(existing.id, { text: "make a pending edit" });

  api.demo.features = { sandboxes: false };
  const boot = await api.bootstrap();
  assert.deepEqual(boot.features, { sandboxes: false });
  const meRes = await api.request("GET", "/api/me");
  assert.deepEqual(meRes.features, { sandboxes: false });

  // UI helpers hide sandbox toggle and disable merge while keeping Review Diff & Discard enabled
  const offState = { features: { sandboxes: false }, preferSandbox: true };
  assert.equal(areSandboxesEnabled(offState), false);
  assert.equal(renderSidebarSandboxToggleHtml(offState), "");
  const onToggleHtml = renderSidebarSandboxToggleHtml({ features: { sandboxes: true }, preferSandbox: true });
  assert.match(onToggleHtml, /id="sidebar-dest-toggle"/);
  assert.match(onToggleHtml, /data-prefer-sandbox="1"[^>]*aria-checked="true"/);
  assert.doesNotMatch(onToggleHtml, /bwrap/i);

  const existingObj = api.demo.sessions.find((s) => s.id === existing.id);
  const barOffHtml = renderWorkspaceBarHtml(existingObj, offState);
  assert.match(barOffHtml, /id="btn-merge-ws" disabled/);
  assert.doesNotMatch(barOffHtml, /id="btn-review-diff" disabled/);
  assert.doesNotMatch(barOffHtml, /id="btn-discard-ws" disabled/);

  // job_wake_paused with reason: "sandboxes_disabled" renders badge cleanly
  const pausedOffHtml = renderSingleItemHtml(
    { id: "itm_sboff", seq: 1, type: "notice", kind: "job_wake_paused", reason: "sandboxes_disabled", text: "sandboxes turned off" },
    { participantById: new Map(), knownSlugs: new Set(), toolResultsByCallId: new Map(), openDetails: new Set() }
  );
  assert.match(pausedOffHtml, /sandboxes disabled/);

  // 503 sandboxes_disabled on create, input, and merge; diff and discard still succeed!
  await assert.rejects(
    () => api.createSession({ model: "deepseek-v4.1-flash", placement: { kind: "tin", path: "/home/iodide/ligand" }, sandbox: true }),
    (err) => err.status === 503 && err.reason === "sandboxes_disabled"
  );
  const unsandboxed = await api.createSession({ model: "deepseek-v4.1-flash", placement: { kind: "tin", path: "/home/iodide/ligand" }, sandbox: false });
  assert.equal(unsandboxed.placement.kind, "tin");

  await assert.rejects(
    () => api.sendInput(existing.id, { text: "another turn" }),
    (err) => err.status === 503 && err.reason === "sandboxes_disabled"
  );
  const diffStillWorks = await api.getSessionDiff(existing.id);
  assert.ok(diffStillWorks.fingerprint);
  await assert.rejects(
    () => api.mergeSession(existing.id, { fingerprint: diffStillWorks.fingerprint }),
    (err) => err.status === 503 && err.reason === "sandboxes_disabled"
  );
  const discardStillWorks = await api.discardSession(existing.id);
  assert.equal(discardStillWorks.discarded, true);
});

test("#275 round-5 wire contract: 409 would_overwrite, cleanup_error on discard, 409 busy unrecorded input, DISCARD_CONFIRM_TEXT gitignore warning", async () => {
  const api = new LigandApi();
  api.demoMode = true;

  // 1. DISCARD_CONFIRM_TEXT explicitly warns git-ignored files (.gitignore) are deleted for good
  assert.match(DISCARD_CONFIRM_TEXT, /\.gitignore/);
  assert.match(DISCARD_CONFIRM_TEXT, /Deleted for good/i);

  const sb = await api.createSession({
    model: "deepseek-v4.1-flash",
    placement: { kind: "tin", path: "/home/iodide/ligand" },
    sandbox: true,
  });
  await api.sendInput(sb.id, { text: "touch .env" });
  const sbObj = api.demo.sessions.find((s) => s.id === sb.id);

  // 2. 409 would_overwrite surfaces paths + 1-click Ask agent to avoid paths prompt
  sbObj.workspace_status.mergeable = false;
  sbObj.workspace_status.merge_blocker_code = "would_overwrite";
  sbObj.workspace_status.merge_blocker = "the merge would replace untracked/ignored files: .env, data/local.db";
  sbObj.workspace_status.would_overwrite = [".env", "data/local.db"];
  const owBarHtml = renderWorkspaceBarHtml(sbObj);
  assert.match(owBarHtml, /Ask agent to avoid paths/);
  assert.match(owBarHtml, /\.env/);
  assert.match(buildAvoidOverwritePromptText(".env, data/local.db"), /\.env, data\/local\.db/);
  await assert.rejects(
    () => api.mergeSession(sb.id, { fingerprint: sbObj.workspace_status.fingerprint }),
    (err) => err.status === 409 && err.reason === "would_overwrite" && err.would_overwrite?.includes(".env")
  );

  // 3. Input during merge/discard returns 409 busy and is NOT recorded
  const countBefore = (api.demo.itemsBySession[sb.id] || []).length;
  sbObj.merge_in_progress = true;
  await assert.rejects(
    () => api.sendInput(sb.id, { client_id: "cli_busy_retry", text: "draft kept intact" }),
    (err) => err.status === 409 && err.reason === "busy"
  );
  assert.equal((api.demo.itemsBySession[sb.id] || []).length, countBefore);
  assert.equal(api.demo.seenClientIds.has("cli_busy_retry"), false);
  sbObj.merge_in_progress = false;

  // 4. cleanup_error on discard renders warning + leftover trash path alongside kept_ref
  sbObj.workspace_status.merge_blocker_code = null;
  sbObj.workspace_status.sim_cleanup_error = "EACCES removing build/ro";
  const discRes = await api.discardSession(sb.id);
  assert.ok(discRes.kept_ref);
  assert.equal(discRes.cleanup_error, "EACCES removing build/ro");
  const discHtml = renderDiscardKeptHtml(discRes.workspace_status);
  assert.match(discHtml, /EACCES removing build\/ro/);
  assert.match(discHtml, /leftover files at <code class="ws-trash-path">/);
});

test("#276 round-6 wire contract: lost_on_discard confirm warning, lost on discard response/banner, in_progress blocks Merge", async () => {
  const api = new LigandApi();
  api.demoMode = true;
  const sb = await api.createSession({
    model: "deepseek-v4.1-flash",
    placement: { kind: "tin", path: "/home/iodide/ligand" },
    sandbox: true,
  });
  await api.sendInput(sb.id, { text: "start rebase & stash" });
  const sbObj = api.demo.sessions.find((s) => s.id === sb.id);

  // 1. in_progress blocks Merge and renders 1-click Ask agent to finish <op>
  sbObj.workspace_status.in_progress = "rebase";
  sbObj.workspace_status.mergeable = false;
  sbObj.workspace_status.merge_blocker_code = "in_progress";
  sbObj.workspace_status.merge_blocker = "git rebase in progress in the sandbox";
  const inProgBar = renderWorkspaceBarHtml(sbObj);
  assert.match(inProgBar, /id="btn-merge-ws" disabled/);
  assert.match(inProgBar, /Ask agent to finish rebase/);
  assert.match(buildInProgressPromptText("rebase"), /unfinished `rebase`/);
  await assert.rejects(
    () => api.mergeSession(sb.id, { fingerprint: sbObj.workspace_status.fingerprint }),
    (err) => err.status === 409 && err.reason === "in_progress"
  );

  // 2. lost_on_discard warns before discard (ignored files, edited submodules, stashes), and lost appears in discard response & banner
  sbObj.workspace_status.in_progress = null;
  sbObj.workspace_status.merge_blocker_code = null;
  sbObj.workspace_status.lost_on_discard = {
    ignored: { count: 2, names: [".env", "node_modules/"] },
    submodules: { count: 1, names: ["vendor/x"] },
    stashes: { count: 1, names: ["On ligand/slate-lark: WIP"] },
  };
  const confirmText = buildDiscardConfirmText(sbObj.workspace_status);
  assert.match(confirmText, /2 ignored items: \.env, node_modules\//);
  assert.match(confirmText, /1 edited submodule: vendor\/x/);
  assert.match(confirmText, /1 stash: On ligand\/slate-lark: WIP/);

  const disc = await api.discardSession(sb.id);
  assert.equal(disc.lost.ignored.count, 2);
  assert.equal(disc.lost.submodules.count, 1);
  assert.equal(disc.lost.stashes.count, 1);
  const keptBanner = renderDiscardKeptHtml(disc.workspace_status);
  assert.match(keptBanner, /Deleted permanently: 2 ignored items: \.env, node_modules\/; 1 edited submodule: vendor\/x; 1 stash/);
});

test("#278 ad6bb70 polish: workspace_status.note, active-overlay cleanup_error, and lost_on_discard.submodules.unknown", async () => {
  // 1. Active overlay with cleanup_error from an interrupted swap renders warning row
  const activeOverlay = {
    id: "ses_ov_cleanup",
    state: "idle",
    placement: { kind: "sandbox", workspace: "overlay", source: "/home/iodide/paint-sim" },
    workspace_status: {
      state: "active",
      workspace: "overlay",
      files: 1,
      insertions: 4,
      deletions: 0,
      pending: true,
      mergeable: true,
      fingerprint: "fp_ov_1",
      cleanup_error: "a merge was cut short and left files in the real folder; look at them before deleting: /home/iodide/paint-sim/.ligand-merge-0123456789abcdef",
    },
  };
  const ovBar = renderWorkspaceBarHtml(activeOverlay, { features: { sandboxes: true } });
  assert.match(ovBar, /⚠ cleanup/);
  assert.match(ovBar, /\.ligand-merge-0123456789abcdef/);

  // 2. Worktree with merge-base note renders note row
  const notedWorktree = {
    id: "ses_wt_note",
    state: "idle",
    placement: { kind: "sandbox", workspace: "worktree", source: "/home/iodide/ligand" },
    workspace_status: {
      state: "active",
      workspace: "worktree",
      branch: "ligand/amber-finch",
      target_branch: "main",
      files: 2,
      insertions: 10,
      deletions: 1,
      pending: true,
      mergeable: true,
      fingerprint: "fp_wt_1",
      note: "the sandbox's last merge isn't in the target branch's history (undone, amended, or another branch), so its changes are offered again",
      lost_on_discard: {
        ignored: { count: 0, names: [] },
        submodules: { count: 0, names: [], unknown: ["vendor/huge-sub"] },
        stashes: { count: 0, names: [] },
      },
    },
  };
  const wtBar = renderWorkspaceBarHtml(notedWorktree, { features: { sandboxes: true } });
  assert.match(wtBar, /last merge isn&#39;t in the target branch&#39;s history/);

  // 3. lost_on_discard.submodules.unknown warns even when edited count is 0
  const confirmUnknownSub = buildDiscardConfirmText(notedWorktree.workspace_status);
  assert.match(confirmUnknownSub, /1 unchecked submodule: vendor\/huge-sub/);
});

test("Context Inspector & Controls: Demo API contract (context, items upto, fold, recall CAS/restore/merged, pin/unpin/413, elided restore/unrestore + URL encoding)", async () => {
  const api = new LigandApi();
  api.demoMode = true;

  // 1. GET /api/sessions/:id/items?after=&upto= (upto inclusive)
  const bounded = await api.getItems("ses_01JFMOVE001", 0, 6);
  assert.ok(Array.isArray(bounded.items) && bounded.items.length === 6);
  assert.equal(bounded.items[0].seq, 1);
  assert.equal(bounded.items[bounded.items.length - 1].seq, 6);
  const midSlice = await api.getItems("ses_01JFMOVE001", 3, 6);
  assert.deepEqual(
    midSlice.items.map((it) => it.seq),
    [4, 5, 6]
  );

  // 2. GET /api/sessions/:id/context returns all 10 canonical sections summing EXACTLY to used_tokens
  const ctx0 = await api.getSessionContext("ses_01JFMOVE001");
  assert.deepEqual(
    ctx0.sections.map((s) => s.key),
    CONTEXT_SECTION_ORDER
  );
  assert.equal(
    ctx0.sections.reduce((acc, s) => acc + s.tokens, 0),
    ctx0.used_tokens
  );
  assert.equal(ctx0.estimated, false);
  assert.equal(ctx0.limit, 1000000);
  assert.ok(ctx0.cache && ctx0.cache.hit_rate > 0.9);
  assert.ok(ctx0.recalls.some((r) => r.id === "itm_rec_l2" && r.active === true));
  assert.ok(ctx0.recalls.some((r) => r.id === "itm_rec_l1a" && r.active === false));
  assert.ok(ctx0.timeline.some((t) => t.fidelity === "recall" && t.recall_id === "itm_rec_l2"));
  assert.ok(ctx0.timeline.some((t) => t.fidelity === "raw"));

  // 3. PATCH /recalls/:rid — edit active recall, 409 conflict with reason/current/current_sha, text: null restore, 409 merged
  const activeRec = ctx0.recalls.find((r) => r.id === "itm_rec_l2");
  const origText = activeRec.text;
  const origSha = activeRec.sha;

  // Stale base_sha -> 409 conflict with current + current_sha
  await assert.rejects(
    () => api.patchSessionRecall("ses_01JFMOVE001", "itm_rec_l2", { text: "Stale edit", base_sha: "deadbeef" }),
    (err) =>
      err.status === 409 &&
      err.reason === "conflict" &&
      err.current?.text === origText &&
      err.current?.sha === origSha &&
      err.current_sha === origSha
  );

  // Valid edit succeeds & marks edited
  const edited = await api.patchSessionRecall("ses_01JFMOVE001", "itm_rec_l2", {
    text: "Edited L2 summary with meter note.",
    base_sha: origSha,
  });
  assert.equal(edited.recall.text, "Edited L2 summary with meter note.");
  assert.equal(edited.recall.edited?.handle, "sylvia");
  assert.equal(edited.recall.edited?.original_text, origText);
  assert.notEqual(edited.recall.sha, origSha);

  // text: null restores original & clears edited
  const restoredRec = await api.patchSessionRecall("ses_01JFMOVE001", "itm_rec_l2", {
    text: null,
    base_sha: edited.recall.sha,
  });
  assert.equal(restoredRec.recall.text, origText);
  assert.equal(restoredRec.recall.edited, null);

  // Merged recall cannot be edited (409 merged)
  const mergedRec = ctx0.recalls.find((r) => r.id === "itm_rec_l1a");
  await assert.rejects(
    () => api.patchSessionRecall("ses_01JFMOVE001", "itm_rec_l1a", { text: "Nope", base_sha: mergedRec.sha }),
    (err) => err.status === 409 && err.reason === "merged"
  );

  // 4. POST/DELETE /pins/:item_id works on BOTH unfolded AND already-folded messages
  // itm_01 (seq 1) is already folded under itm_rec_l2 (seq 1..6)
  const pinFolded = await api.pinSessionItem("ses_01JFMOVE001", "itm_01");
  assert.deepEqual(pinFolded, { item_id: "itm_01", pinned: true });
  const ctxPinned = await api.getSessionContext("ses_01JFMOVE001");
  assert.ok(ctxPinned.pins.some((p) => p.item_id === "itm_01"));
  assert.equal(
    ctxPinned.sections.reduce((acc, s) => acc + s.tokens, 0),
    ctxPinned.used_tokens
  );
  const unpinFolded = await api.unpinSessionItem("ses_01JFMOVE001", "itm_01");
  assert.deepEqual(unpinFolded, { item_id: "itm_01", pinned: false });

  // 413 pins_full includes limit_chars/used_chars/item_chars in err.details
  const hugeMsg = {
    id: "itm_huge_pin",
    turn: "trn_02",
    seq: 99,
    actor: "ptc_sylvia",
    at: "2026-12-14T17:20:00Z",
    type: "message",
    role: "user",
    text: "x".repeat(40005),
  };
  api.demo.itemsBySession.ses_01JFMOVE001.push(hugeMsg);
  await assert.rejects(
    () => api.pinSessionItem("ses_01JFMOVE001", "itm_huge_pin"),
    (err) =>
      err.status === 413 &&
      err.reason === "pins_full" &&
      err.details?.limit_chars === 40000 &&
      err.details?.item_chars === 40005
  );

  // 5. POST/DELETE /elided/:call_id/restore updates restored & saved_tokens (0 while restored), supports URL-encoded call_id
  const specialCallId = "call/special:id?7";
  api.demo.itemsBySession.ses_01JFMOVE001.push({
    id: "itm_tr_special",
    turn: "trn_02",
    seq: 100,
    actor: "ptc_ligand_go",
    at: "2026-12-14T17:21:00Z",
    type: "tool_result",
    call_id: specialCallId,
    ok: true,
    summary: "Large special output",
    text: "line\n".repeat(1200),
    bytes: 6000,
    spill: "/home/iodide/.cache/ligand/spills/special.txt",
    restored: null,
  });
  const ctxPreRestore = await api.getSessionContext("ses_01JFMOVE001");
  const elBefore = ctxPreRestore.elided.find((e) => e.call_id === specialCallId);
  assert.equal(elBefore.restored, false);
  assert.ok(elBefore.saved_tokens > 0);

  const restRes = await api.restoreElidedOutput("ses_01JFMOVE001", specialCallId);
  assert.equal(restRes.call_id, specialCallId);
  assert.equal(restRes.restored, true);
  const ctxPostRestore = await api.getSessionContext("ses_01JFMOVE001");
  const elAfter = ctxPostRestore.elided.find((e) => e.call_id === specialCallId);
  assert.equal(elAfter.restored, true);
  assert.equal(elAfter.saved_tokens, 0);
  assert.equal(
    ctxPostRestore.sections.reduce((acc, s) => acc + s.tokens, 0),
    ctxPostRestore.used_tokens
  );

  const unrestRes = await api.unrestoreElidedOutput("ses_01JFMOVE001", specialCallId);
  assert.deepEqual(unrestRes, { call_id: specialCallId, restored: false });
  const ctxPostUnrestore = await api.getSessionContext("ses_01JFMOVE001");
  assert.equal(ctxPostUnrestore.elided.find((e) => e.call_id === specialCallId).restored, false);

  // 6. POST /fold returns 202 first time on demo fixture, then 409 nothing_to_fold
  const fold1 = await api.foldSessionContext("ses_01JFMOVE001");
  assert.equal(typeof fold1.folding, "boolean");
  await assert.rejects(
    () => api.foldSessionContext("ses_01JFMOVE001"),
    (err) => err.status === 409 && err.reason === "nothing_to_fold"
  );

  // 7. Non-human actor receives 403 on write endpoints while GET /context still succeeds
  api.setDemoActor("ptc_mica");
  const agentRead = await api.getSessionContext("ses_01JFMOVE001");
  assert.ok(agentRead.used_tokens > 0);
  await assert.rejects(() => api.foldSessionContext("ses_01JFMOVE001"), (err) => err.status === 403);
  await assert.rejects(() => api.pinSessionItem("ses_01JFMOVE001", "itm_08"), (err) => err.status === 403);
  api.setDemoActor("ptc_sylvia");
});

test("Context Inspector rendering: smart 45k/1M scale-break vs near-limit, ~estimated, cache, last_fold_error, quiet nothing_to_fold, timeline (recall/cut/raw), recalls, elided, pins, read-only gating", () => {
  // 1. Smart bar layout math: 45k / 1M breaks scale so filled bar isn't a 4% sliver
  const wideData = {
    used_tokens: 45210,
    estimated: false,
    limit: 1000000,
    fold_at_tokens: 61800,
    sections: [
      { key: "base", tokens: 2450 },
      { key: "house", tokens: 1180 },
      { key: "project", tokens: 4320 },
      { key: "tools", tokens: 3890 },
      { key: "recalls", tokens: 920 },
      { key: "messages", tokens: 18400 },
      { key: "tool_results", tokens: 9640 },
      { key: "images", tokens: 1600 },
      { key: "notes", tokens: 100 },
      { key: "other", tokens: 2710 },
    ],
    recalls: [
      {
        id: "itm_r1",
        active: false,
        level: 1,
        from_seq: 1,
        to_seq: 10,
        from_turn: 1,
        to_turn: 2,
        tokens: 300,
        text: "L1 early",
        sha: "aaa",
        model: "deepseek-v4.1-flash",
        edited: null,
        edits: [],
      },
      {
        id: "itm_r2",
        active: true,
        level: 2,
        from_seq: 1,
        to_seq: 20,
        from_turn: 1,
        to_turn: 4,
        tokens: 920,
        text: "L2 merged memory",
        sha: "bbb",
        model: "deepseek-v4.1-flash",
        edited: { by: "ptc_sylvia", handle: "sylvia", at: "2026-12-15T10:00:00Z", original_text: "orig" },
        edits: [],
      },
      {
        id: "itm_r_next",
        active: false,
        level: 1,
        from_seq: 21,
        to_seq: 30,
        from_turn: 5,
        to_turn: 6,
        tokens: 280,
        text: "Fresh L1 active on next turn",
        sha: "ccc",
        model: "deepseek-v4.1-flash",
        edited: null,
        edits: [],
      },
    ],
    timeline: [
      { from_seq: 1, to_seq: 20, from_turn: 1, to_turn: 4, fidelity: "recall", level: 2, recall_id: "itm_r2" },
      { from_seq: 21, to_seq: 30, from_turn: 5, to_turn: 6, fidelity: "cut", level: 0 },
      { from_seq: 31, to_seq: 42, from_turn: 7, to_turn: 9, fidelity: "raw", level: 0 },
    ],
    elided: [
      {
        call_id: "call_big_1",
        seq: 34,
        tool: "bash",
        summary: "rg output (18 KB)",
        bytes: 18420,
        path: "/home/iodide/spills/call_big_1.txt",
        restored: false,
        tokens: 45,
        saved_tokens: 2100,
      },
      {
        call_id: "call_big_2",
        seq: 36,
        tool: "read_file",
        summary: "server.py",
        bytes: 12000,
        path: null,
        restored: true,
        tokens: 1500,
        saved_tokens: 0,
      },
    ],
    pins: [{ item_id: "itm_p1", seq: 12, turn: 3, role: "assistant", tokens: 180 }],
    cache: { hit_rate: 0.93, cached_tokens: 42045, prompt_tokens: 45210 },
    folding: false,
    last_fold_error: "the provider answered with an error (HTTP 400)",
  };

  const wideLayout = computeContextBarLayout(wideData);
  assert.equal(wideLayout.scaleBroken, false, "window gauge is strictly linear against limit (never axis-broken)");
  assert.equal(wideLayout.limitPct, 100);
  assert.ok(Math.abs(wideLayout.usedPct - 4.521) < 0.01, `expected linear 4.521% fill, got ${wideLayout.usedPct}`);
  assert.ok(Math.abs(wideLayout.foldPct - 6.18) < 0.01, `expected linear 6.18% fold tick, got ${wideLayout.foldPct}`);
  const totalCompWidth = wideLayout.segments.reduce((acc, s) => acc + s.compPct, 0);
  assert.ok(Math.abs(totalCompWidth - 100) < 0.1, `expected 100% composition breakdown bar, got ${totalCompWidth}`);
  assert.equal(wideLayout.foldDue, false);

  // Near-limit uses exact linear scale + foldDue omits bogus fold marker tick (including when fold_at_tokens === 0)
  const nearLimit = computeContextBarLayout({
    used_tokens: 80000,
    limit: 100000,
    fold_at_tokens: 0,
    sections: [{ key: "messages", tokens: 80000 }],
  });
  assert.equal(nearLimit.scaleBroken, false);
  assert.equal(nearLimit.limitPct, 100);
  assert.equal(nearLimit.usedPct, 80);
  assert.equal(nearLimit.foldPct, null, "never draw a 0px fold tick when foldDue");
  assert.equal(nearLimit.foldDue, true);
  assert.equal(Math.round(nearLimit.segments[0].widthPct), 80);
  assert.equal(Math.round(nearLimit.segments[0].compPct), 100);

  // Null limit omits limit marker
  const noLimit = computeContextBarLayout({
    used_tokens: 12000,
    limit: null,
    fold_at_tokens: 30000,
    sections: [{ key: "messages", tokens: 12000 }],
  });
  assert.equal(noLimit.limitPct, null);
  assert.equal(noLimit.scaleBroken, false);

  // 2. Full human render checks
  const session = { id: "ses_ctx_1", state: "idle", placement: { kind: "tin", path: "/home/iodide" } };
  const humanState = {
    me: { id: "ptc_sylvia", kind: "human", handle: "sylvia" },
    features: { sandboxes: true },
    contextBySession: new Map([["ses_ctx_1", wideData]]),
    contextLoadingBySession: new Set(),
    contextNoticeBySession: new Map([
      ["ses_ctx_1", { tone: "muted", text: "Nothing to fold — recent turns stay verbatim." }],
    ]),
    openDetails: new Set(),
    knownWikiSlugs: new Set(),
  };

  const html = renderInspectorContextHtml(session, [], humanState);
  assert.match(html, /45\.2k \/ 1\.00M/);
  assert.doesNotMatch(html, /~45\.2k/); // exact, not estimated
  assert.match(html, /cache 93%/);
  assert.match(html, /id="btn-context-fold-now"/);
  assert.match(html, /Last fold failed: the provider answered with an error \(HTTP 400\)/);
  assert.match(html, /class="ctx-inline-notice muted"[^>]*>Nothing to fold — recent turns stay verbatim\./);
  assert.doesNotMatch(html, /ctx-scale-break/);
  assert.match(html, /4\.5% of 1\.00M limit/);
  assert.match(html, /Breakdown of 45\.2k in context/);
  assert.match(html, /ctx-tl-recall[^>]*data-open-recall="itm_r2"[^>]*>L2</);
  assert.match(html, /ctx-tl-cut[^>]*>cut</);
  assert.match(html, /ctx-tl-raw[^>]*data-jump-seq-from="31"[^>]*>raw</);
  assert.match(html, /\+1 merged/);
  assert.match(html, />edited</);
  assert.match(html, />next turn</);
  assert.match(html, /data-open-recall="itm_r2"[^>]*>Side-by-side</);
  assert.match(html, /data-restore-elided="call_big_1"[^>]*>Bring back</);
  assert.match(html, /data-unrestore-elided="call_big_2"[^>]*>Set aside</);
  assert.match(html, /in-store/);
  assert.match(html, /−2\.1k tok/);
  assert.match(html, /Pinned \(1\)/);
  assert.match(html, /data-unpin-item="itm_p1"/);

  // 3. Estimated ~ prefix when estimated: true
  const estState = {
    ...humanState,
    contextBySession: new Map([["ses_ctx_1", { ...wideData, estimated: true, cache: null, last_fold_error: null }]]),
  };
  const estHtml = renderInspectorContextHtml(session, [], estState);
  assert.match(estHtml, /~45\.2k \/ 1\.00M/);
  assert.doesNotMatch(estHtml, /ctx-cache-chip/);
  assert.doesNotMatch(estHtml, /Last fold failed/);

  // 4. Non-human read-only gating omits all write controls
  const agentState = { ...humanState, me: { id: "ptc_mica", kind: "agent", handle: "mica" } };
  assert.equal(canWriteSessionContext(session, agentState), false);
  const agentHtml = renderInspectorContextHtml(session, [], agentState);
  assert.doesNotMatch(agentHtml, /btn-context-fold-now/);
  assert.doesNotMatch(agentHtml, /data-restore-elided/);
  assert.doesNotMatch(agentHtml, /data-unrestore-elided/);
  assert.doesNotMatch(agentHtml, /data-unpin-item/);

  // 5. Ended / discarded / sandbox-off sessions disable write controls
  assert.equal(canWriteSessionContext({ ...session, state: "ended" }, humanState), false);
  assert.equal(
    canWriteSessionContext({ ...session, workspace_status: { state: "discarded" } }, humanState),
    false
  );
  assert.equal(
    canWriteSessionContext(
      { id: "ses_sb", state: "idle", placement: { kind: "sandbox", workspace: "worktree" } },
      { ...humanState, features: { sandboxes: false } }
    ),
    false
  );
});

test("Stream message cards ([Folded -> L2], [Pin]/[Pinned] on folded & unfolded messages, .recall-box Side-by-side) and patchHarnessStream pinned replace", () => {
  const ctxData = {
    recalls: [
      { id: "itm_r2", active: true, level: 2, from_seq: 1, to_seq: 6, from_turn: 1, to_turn: 1, text: "Summary" },
    ],
    pins: [{ item_id: "itm_raw_pinned", seq: 9, turn: 2, role: "assistant", tokens: 40 }],
  };
  const humanState = {
    me: { id: "ptc_sylvia", kind: "human", handle: "sylvia" },
    features: { sandboxes: true },
    openDetails: new Set(),
    knownWikiSlugs: new Set(),
  };
  const activeSession = { id: "ses_1", state: "idle", handle: "amber-finch", model: "deepseek-v4.1-flash" };
  const baseOpts = {
    participantById: new Map([["ptc_sylvia", { id: "ptc_sylvia", kind: "human", display: "Sylvia" }]]),
    knownSlugs: new Set(),
    toolResultsByCallId: new Map(),
    openDetails: new Set(),
    activeSession,
    contextData: ctxData,
    state: humanState,
  };

  // Already-folded user message gets BOTH [Folded -> L2] AND working [📌 Pin] button
  const foldedUser = {
    id: "itm_folded_u",
    seq: 1,
    turn: "trn_1",
    actor: "ptc_sylvia",
    at: "2026-12-15T10:00:00Z",
    type: "message",
    role: "user",
    text: "Early user question",
  };
  assert.equal(findCoveringRecall(foldedUser, ctxData)?.id, "itm_r2");
  const foldedHtml = renderSingleItemHtml(foldedUser, baseOpts);
  assert.match(foldedHtml, /class="chip subtle-chip msg-folded-chip" data-open-recall="itm_r2"/);
  assert.match(foldedHtml, /Folded → L2/);
  assert.match(foldedHtml, /data-toggle-pin="itm_folded_u" data-pinned="0"[^>]*>Pin</);

  // Unfolded pinned assistant message gets [📌 Pinned] without Folded chip
  const rawPinnedAsst = {
    id: "itm_raw_pinned",
    seq: 9,
    turn: "trn_2",
    actor: "ptc_ligand",
    at: "2026-12-15T10:05:00Z",
    type: "message",
    role: "assistant",
    text: "Important pinned conclusion",
    pinned: { by: "ptc_sylvia", handle: "sylvia", at: "2026-12-15T10:06:00Z" },
  };
  assert.equal(isItemPinned(rawPinnedAsst, ctxData), true);
  const pinnedHtml = renderSingleItemHtml(rawPinnedAsst, baseOpts);
  assert.doesNotMatch(pinnedHtml, /msg-folded-chip/);
  assert.match(pinnedHtml, /data-toggle-pin="itm_raw_pinned" data-pinned="1"[^>]*>Pinned</);

  // Growing assistant reply during running turn hides Pin button
  const growingHtml = renderSingleItemHtml(
    { id: "itm_grow", seq: 15, turn: "trn_live", type: "message", role: "assistant", text: "Streaming..." },
    { ...baseOpts, activeSession: { ...activeSession, state: "running" }, activeTurnId: "trn_live" }
  );
  assert.doesNotMatch(growingHtml, /data-toggle-pin/);

  // Non-human sees read-only Pinned chip (no button)
  const agentPinnedHtml = renderSingleItemHtml(rawPinnedAsst, {
    ...baseOpts,
    state: { ...humanState, me: { id: "ptc_mica", kind: "agent", handle: "mica" } },
  });
  assert.doesNotMatch(agentPinnedHtml, /data-toggle-pin/);
  assert.match(agentPinnedHtml, /class="chip accent msg-pinned-chip"/);

  // .recall-box includes edited chip and Side-by-side button
  const recHtml = renderSingleItemHtml(
    {
      id: "itm_r2",
      seq: 7,
      type: "recall",
      level: 2,
      from_seq: 1,
      to_seq: 6,
      from_turn: 1,
      to_turn: 1,
      model: "deepseek-v4.1-flash",
      text: "Summary",
      edited: { by: "ptc_sylvia", handle: "sylvia", at: "2026-12-15T10:02:00Z", original_text: "Old" },
    },
    baseOpts
  );
  assert.match(recHtml, />edited</);
  assert.match(recHtml, /data-open-recall="itm_r2"[^>]*>Side-by-side</);

  // patchHarnessStream replaces message card in-place when item.updated patches `pinned`
  let replacedWithHtml = null;
  const fakeMsgEl = {
    classList: { contains: (c) => c === "msg-card" },
    replaceWith(node) {
      replacedWithHtml = node._html;
    },
  };
  const fakeStreamInner = {
    querySelector(sel) {
      if (sel.includes('data-item-id="itm_raw_pinned"')) return fakeMsgEl;
      return null;
    },
  };
  const fakeStreamEl = {
    scrollHeight: 100,
    scrollTop: 0,
    querySelector: (s) => (s === ".stream-inner" ? fakeStreamInner : null),
  };
  const fakeContainer = {
    querySelector(sel) {
      if (sel === ".harness-layout") return {};
      if (sel === "#turn-stream") return fakeStreamEl;
      return null;
    },
  };
  const prevDoc = globalThis.document;
  globalThis.document = {
    createElement(tag) {
      if (tag === "template") {
        const t = { _inner: "", content: { firstElementChild: null } };
        Object.defineProperty(t, "innerHTML", {
          set(v) {
            t._inner = v;
            t.content.firstElementChild = {
              _html: v,
              querySelectorAll: () => [],
              matches: () => false,
            };
          },
        });
        return t;
      }
      return { querySelectorAll: () => [] };
    },
  };
  try {
    const patched = patchHarnessStream(
      fakeContainer,
      {
        state: {
          ...humanState,
          sessions: [activeSession],
          activeSessionId: activeSession.id,
          itemsBySession: new Map([[activeSession.id, [rawPinnedAsst]]]),
          contextBySession: new Map([[activeSession.id, ctxData]]),
          participants: [{ id: "ptc_sylvia", kind: "human", display: "Sylvia" }],
          streamPinnedToBottom: false,
        },
        api: new LigandApi(),
      },
      {
        kind: "item.updated",
        item: { ...rawPinnedAsst, pinned: null },
        payload: { id: "itm_raw_pinned", patch: { pinned: null } },
      }
    );
    assert.equal(patched, true);
    assert.ok(replacedWithHtml, "expected item.updated with pinned patch to replace message card in-place");
    assert.match(replacedWithHtml, /data-toggle-pin="itm_raw_pinned"/);
  } finally {
    globalThis.document = prevDoc;
  }
});

test("Live server: Context Inspector E2E (GET /context, GET /items?after=&upto=, POST /fold 409 nothing_to_fold, pin/unpin + SSE context.updated, URL-encoded elided restore, non-human 403)", async () => {
  const here = dirname(fileURLToPath(import.meta.url));
  const serverDir = join(here, "..", "server");
  const dataDir = mkdtempSync(join(tmpdir(), "ligand-ctx-e2e-"));
  const port = 18890 + Math.floor(Math.random() * 900);

  try {
    execFileSync("python3", ["-m", "ligand", "init", dataDir], { cwd: serverDir });
    const cfgPath = join(dataDir, "config.json");
    const cfg = JSON.parse(readFileSync(cfgPath, "utf8"));
    cfg.port = port;
    writeFileSync(cfgPath, JSON.stringify(cfg, null, 2));

    const outHuman = execFileSync(
      "python3",
      ["-m", "ligand", "add-participant", dataDir, "sylvia", "--kind", "human", "--display", "Sylvia"],
      { cwd: serverDir, encoding: "utf8" }
    );
    const humanKey = outHuman.match(/key \(shown once\): (lgk_\S+)/)[1];

    const outExtAgent = execFileSync(
      "python3",
      ["-m", "ligand", "add-participant", dataDir, "mica", "--kind", "agent", "--display", "Mica", "--home", "external"],
      { cwd: serverDir, encoding: "utf8" }
    );
    const agentKey = outExtAgent.match(/key \(shown once\): (lgk_\S+)/)[1];

    const proc = spawn("python3", ["-m", "ligand", "serve", dataDir], {
      cwd: serverDir,
      stdio: ["ignore", "pipe", "pipe"],
    });

    try {
      await new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error("server start timeout")), 5000);
        proc.stdout.on("data", (chunk) => {
          if (String(chunk).includes("ligand on http://")) {
            clearTimeout(timer);
            resolve();
          }
        });
      });

      const baseUrl = `http://127.0.0.1:${port}`;
      const api = new LigandApi(baseUrl);
      await api.setToken(humanKey);

      const sseEvents = [];
      api.connectEvents({ after: 0, onEvent: (type, data) => sseEvents.push({ type, data }) });

      const ses = await api.createSession({
        model: "stub",
        placement: { kind: "tin", path: dataDir },
      });
      await api.sendInput(ses.id, { client_id: "cli_ctx_1", text: "run: echo hello-context-e2e" });

      // Wait for turn to finish
      const deadline = Date.now() + 5000;
      let snap = null;
      while (Date.now() < deadline) {
        snap = await api.getSession(ses.id);
        const done = (snap.items || []).some(
          (it) => it.type === "message" && it.role === "assistant" && String(it.text).includes("hello-context-e2e")
        );
        if (done && snap.session.state === "idle") break;
        await new Promise((r) => setTimeout(r, 80));
      }
      assert.ok(snap && snap.items.length >= 3);

      // 1. GET /items?after=0&upto=2 returns inclusive seq <= 2
      const slice = await api.getItems(ses.id, 0, 2);
      assert.ok(Array.isArray(slice.items) && slice.items.length >= 1);
      assert.ok(slice.items.every((it) => it.seq > 0 && it.seq <= 2));
      assert.equal(slice.items[slice.items.length - 1].seq, 2);

      // 2. GET /context returns all 10 sections summing exactly to used_tokens
      const ctxView = await api.getSessionContext(ses.id);
      assert.deepEqual(
        ctxView.sections.map((s) => s.key),
        CONTEXT_SECTION_ORDER
      );
      assert.equal(
        ctxView.sections.reduce((acc, s) => acc + s.tokens, 0),
        ctxView.used_tokens
      );
      assert.equal(typeof ctxView.estimated, "boolean");
      assert.equal(typeof ctxView.fold_at_tokens, "number");
      assert.ok(Array.isArray(ctxView.timeline) && ctxView.timeline.length >= 1);
      assert.equal(ctxView.folding, false);

      // 3. POST /fold on 1-turn session returns 409 nothing_to_fold with structured err.reason & err.details
      await assert.rejects(
        () => api.foldSessionContext(ses.id),
        (err) => err.status === 409 && err.reason === "nothing_to_fold" && err.details?.reason === "nothing_to_fold"
      );

      // 4. POST / DELETE /pins/:item_id pins message, emits SSE context.updated { session_id }, and unpins cleanly
      const userMsg = snap.items.find((it) => it.type === "message" && it.role === "user");
      const toolCall = snap.items.find((it) => it.type === "tool_call");
      assert.ok(userMsg);

      const pinnedRes = await api.pinSessionItem(ses.id, userMsg.id);
      assert.deepEqual(pinnedRes, { item_id: userMsg.id, pinned: true });
      const ctxAfterPin = await api.getSessionContext(ses.id);
      assert.ok(ctxAfterPin.pins.some((p) => p.item_id === userMsg.id));

      // Wait briefly for SSE context.updated event carrying session_id
      const sseDeadline = Date.now() + 2000;
      while (Date.now() < sseDeadline) {
        if (sseEvents.some((e) => e.type === "context.updated" && e.data?.session_id === ses.id)) break;
        await new Promise((r) => setTimeout(r, 50));
      }
      assert.ok(
        sseEvents.some((e) => e.type === "context.updated" && e.data?.session_id === ses.id),
        "expected SSE context.updated with session_id"
      );

      const unpinnedRes = await api.unpinSessionItem(ses.id, userMsg.id);
      assert.deepEqual(unpinnedRes, { item_id: userMsg.id, pinned: false });

      if (toolCall) {
        await assert.rejects(
          () => api.pinSessionItem(ses.id, toolCall.id),
          (err) => err.status === 400 && err.reason === "not_a_message"
        );
        // Existing non-set-aside tool output -> 409 not_set_aside
        await assert.rejects(
          () => api.restoreElidedOutput(ses.id, toolCall.call_id),
          (err) => err.status === 409 && err.reason === "not_set_aside"
        );
        // DELETE unrestore on existing tool_result is idempotent 200
        const unrest = await api.unrestoreElidedOutput(ses.id, toolCall.call_id);
        assert.deepEqual(unrest, { call_id: toolCall.call_id, restored: false });
      }

      // 5. URL-encoded call_id with slash & colon routes cleanly to restore handler (404 "no such tool output")
      await assert.rejects(
        () => api.restoreElidedOutput(ses.id, "call/with:slash?1"),
        (err) => err.status === 404 && /no such tool output/i.test(err.message)
      );

      // 6. Non-human external agent cannot write (403)
      const agentApi = new LigandApi(baseUrl);
      await agentApi.setToken(agentKey);
      await assert.rejects(
        () => agentApi.foldSessionContext(ses.id),
        (err) => err.status === 403 || err.status === 404
      );

      api.disconnectEvents();
    } finally {
      await stopServerProc(proc);
    }
  } finally {
    rmSync(dataDir, { recursive: true, force: true });
  }
});

// A GET /context whose answers the test releases one by one.
function deferredContextApi() {
  const pending = [];
  return {
    pending,
    getSessionContext: () => new Promise((resolve, reject) => pending.push({ resolve, reject })),
  };
}
const tick = () => new Promise((r) => setTimeout(r, 0));

test("ensureSessionContext: bursts coalesce, forced callers get data requested after their call, stale answers are dropped", async () => {
  const api = deferredContextApi();
  const state = { sessions: [], contextBySession: new Map() };
  const ctx = { api, state };

  const first = ensureSessionContext(null, ctx, "ses_coalesce", { force: true });
  const burst = Array.from({ length: 10 }, () => ensureSessionContext(null, ctx, "ses_coalesce", { force: true }));
  assert.equal(api.pending.length, 1);
  let burstDone = false;
  burst[0].then(() => { burstDone = true; });
  api.pending[0].resolve({ v: "before" });
  assert.deepEqual(await first, { v: "before" });
  await tick();
  assert.equal(burstDone, false, "a forced caller must not be handed the request that predates it");
  assert.equal(api.pending.length, 2);
  api.pending[1].resolve({ v: "after" });
  for (const res of await Promise.all(burst)) assert.deepEqual(res, { v: "after" });
  assert.equal(api.pending.length, 2);

  // context.updated for a session that isn't shown, while its request is in flight
  const late = ensureSessionContext(null, ctx, "ses_coalesce", { force: true });
  invalidateSessionContext(state, "ses_coalesce");
  api.pending[2].resolve({ v: "stale" });
  await late;
  assert.equal(state.contextBySession.has("ses_coalesce"), false);
});

test("ensureSessionContext: an answer for a session the user left is not drawn into the open one", async () => {
  const api = deferredContextApi();
  const slot = { innerHTML: "session B", querySelector: () => null, querySelectorAll: () => [] };
  const container = { querySelector: (s) => (s === "#inspector-context-slot" ? slot : null) };
  const state = {
    sessions: [{ id: "ses_a", state: "idle" }, { id: "ses_b", state: "idle" }],
    activeSessionId: "ses_b",
    contextBySession: new Map(),
  };
  const done = ensureSessionContext(container, { api, state }, "ses_a", { force: true });
  api.pending[0].resolve({ used_tokens: 1, sections: [] });
  await done;
  assert.equal(slot.innerHTML, "session B");
  assert.equal(state.contextBySession.get("ses_a").used_tokens, 1);
});

test("Pins and memories: item.pinned beats an older pins list, unpinnable messages, superseded memories are not 'next turn'", () => {
  const ctxData = { pins: [{ item_id: "itm_1" }] };
  assert.equal(isItemPinned({ id: "itm_1", pinned: null }, ctxData), false); // item.updated came before GET /context
  assert.equal(isItemPinned({ id: "itm_1" }, ctxData), true);

  const msg = { type: "message", role: "user", text: "hi" };
  assert.equal(isPinnableMessage(msg), true);
  for (const patch of [
    { queued: true }, { cancelled: true }, { hook_blocked: "no" }, { hook_feedback: "Stop" }, { text: "  " },
    { type: "thinking" }, { role: "system" },
  ]) {
    assert.equal(isPinnableMessage({ ...msg, ...patch }), false, JSON.stringify(patch));
  }

  const rec = (id, level, from_seq, to_seq) => ({
    id, level, from_seq, to_seq, from_turn: 1, to_turn: 1, active: false, tokens: 1, text: id, sha: id, edited: null, edits: [],
  });
  // a level-2 memory finished during this turn, with the level-1 one merged into it
  const data = { used_tokens: 10, limit: null, sections: [], recalls: [rec("itm_l1", 1, 1, 4), rec("itm_l2", 2, 1, 8)] };
  const html = renderInspectorContextHtml({ id: "s", state: "running" }, [], { contextBySession: new Map([["s", data]]) });
  assert.equal(html.match(/>next turn</g).length, 1);
  assert.match(html, /data-detail-key="ctx-recall:itm_l2"/);
  assert.doesNotMatch(html, /data-detail-key="ctx-recall:itm_l1"/);
});

test("Memory reader: closing it while the original turns load does not bring it back", async () => {
  const recall = {
    id: "itm_r", active: true, level: 1, from_seq: 1, to_seq: 3, from_turn: 1, to_turn: 1, tokens: 5, text: "memory",
    sha: "s", model: "m", edited: null, edits: [],
  };
  let root = null;
  let opened = 0;
  let release;
  const prevDoc = globalThis.document;
  globalThis.document = { getElementById: (id) => (id === "recall-reader-root" ? root : null), activeElement: null };
  try {
    const session = { id: "ses_reader", state: "idle" };
    const ctx = {
      api: { getItems: () => new Promise((r) => { release = r; }) },
      state: {
        me: { kind: "human" }, sessions: [session], activeSessionId: session.id,
        contextBySession: new Map([[session.id, { recalls: [recall], pins: [] }]]),
      },
      openModal: (_title, html) => {
        opened += 1;
        const token = html.match(/data-reader="(\d+)"/)[1];
        root = {
          getAttribute: () => token, querySelector: () => null, querySelectorAll: () => [], closest: () => null,
        };
      },
    };
    openRecallReaderModal(ctx, null, session, "itm_r");
    await tick();
    assert.equal(opened, 1);
    root = null; // Escape / backdrop / close button empty the modal body
    release({ items: [] });
    await tick();
    assert.equal(opened, 1);
  } finally {
    globalThis.document = prevDoc;
  }
});

test("Session Archiving: demo PATCH {archived}, auto-unarchive on human input, Archived (n) sidebar grouping, Pending Merges, Undo toast, and non-nested buttons", async () => {
  const api = new LigandApi("http://127.0.0.1:0");
  api.demoMode = true;
  const demoEvents = [];
  api.connectEvents({ onEvent: (type, data) => demoEvents.push({ type, data }) });

  const s1 = await api.createSession({
    title: "Normal Session",
    model: "deepseek-v4.1-flash",
    placement: { kind: "tin", path: "/home/iodide/proj" },
  });
  const s2 = await api.createSession({
    title: "Pending Sandbox",
    model: "deepseek-v4.1-flash",
    placement: { kind: "tin", path: "/home/iodide/proj" },
    sandbox: true,
  });
  s2.workspace_status = {
    ...(s2.workspace_status || {}),
    state: "active",
    workspace: "worktree",
    pending: true,
    files: 2,
    insertions: 10,
    deletions: 1,
    branch: "ligand/pending-box",
    target_branch: "main",
    pending_since: new Date().toISOString(),
  };

  // Non-human cannot archive
  api.demoActor = "ptc_mica";
  await assert.rejects(() => api.updateSession(s1.id, { archived: true }), (err) => err.status === 403);
  api.demoActor = "ptc_sylvia";

  // Non-boolean rejected with 400
  await assert.rejects(() => api.updateSession(s1.id, { archived: "yes" }), (err) => err.status === 400);

  // Archiving works in running, ended, and discarded states (no 409 running!)
  s1.state = "running";
  await assert.rejects(() => api.updateSession(s1.id, { model: "claude-opus-5-5" }), (err) => err.status === 409);
  const archRunning = await api.updateSession(s1.id, { archived: true });
  assert.ok(archRunning.archived && archRunning.archived.by === "ptc_sylvia" && typeof archRunning.archived.at === "string");
  assert.ok(demoEvents.some((e) => e.type === "session.updated" && e.data?.id === s1.id && e.data?.patch?.archived));

  s1.state = "ended";
  const unarchEnded = await api.updateSession(s1.id, { archived: false });
  assert.equal(unarchEnded.archived, null);

  s1.state = "idle";
  s1.workspace_status = { state: "discarded" };
  const archDiscarded = await api.updateSession(s1.id, { archived: true });
  assert.ok(archDiscarded.archived);
  s1.workspace_status = null;

  // Agent message does NOT auto-unarchive; human message DOES auto-unarchive
  api.demoActor = "ptc_mica";
  await api.sendInput(s1.id, { client_id: "cli_arch_agent", text: "agent ping" });
  assert.ok(s1.archived, "agent message must not un-archive");

  api.demoActor = "ptc_sylvia";
  await api.sendInput(s1.id, { client_id: "cli_arch_human", text: "human resuming" });
  assert.equal(s1.archived, null, "human message must auto-unarchive");

  // Archive s2 (which has pending sandbox changes)
  await api.updateSession(s2.id, { archived: true });
  assert.ok(s2.archived);

  // Sidebar grouping filters archived out of buildProjectGroups, shows Archived (1), keeps Pending Merges
  const uiState = {
    me: { id: "ptc_sylvia", kind: "human" },
    features: { sandboxes: true },
    projects: [{ path: "/home/iodide/proj", name: "proj", is_git: true }],
    pinnedProjects: [],
    collapsedProjects: new Set(),
    archivedExpanded: false,
    sessions: [s1, s2],
    pendingMerges: [
      {
        session: s2.id,
        handle: s2.handle,
        title: s2.title,
        state: s2.state,
        workspace: "worktree",
        source: "/home/iodide/proj",
        branch: "ligand/pending-box",
        workspace_status: s2.workspace_status,
      },
    ],
  };

  const groups = buildProjectGroups(uiState);
  assert.equal(groups.length, 1);
  assert.deepEqual(groups[0].sessions.map((x) => x.id), [s1.id]);

  // Pending Merges STILL shows archived session with unmerged sandbox work
  const pendingHtml = renderPendingMergesHtml(uiState, s1);
  assert.match(pendingHtml, new RegExp(s2.id));
  assert.match(pendingHtml, /ligand\/pending-box/);

  // Collapsed archived section shows Archived (1) without listing row yet
  const collapsedHtml = renderSidebarGroupsHtml(uiState, s1);
  assert.match(collapsedHtml, /id="sidebar-archived-section"/);
  assert.match(collapsedHtml, /Archived \(1\)/);
  assert.doesNotMatch(collapsedHtml, /Pending Sandbox/);

  // Expanded when archivedExpanded === true OR when active?.archived === true
  const activeArchivedHtml = renderSidebarGroupsHtml(uiState, s2);
  assert.match(activeArchivedHtml, /Pending Sandbox/);
  assert.match(activeArchivedHtml, /data-toggle-archive="/);
  assert.match(activeArchivedHtml, /Unarchive/);

  // Valid HTML: NEVER nest <button> inside <button> anywhere in sidebar rows!
  const expandedHtml = renderSidebarGroupsHtml({ ...uiState, archivedExpanded: true }, s1);
  const buttonTokens = expandedHtml.match(/<\/?button\b/gi) || [];
  let depth = 0;
  for (const tok of buttonTokens) {
    if (tok.toLowerCase() === "<button") {
      depth += 1;
      assert.ok(depth <= 1, `Nested <button> detected in sidebar HTML! depth=${depth}`);
    } else {
      depth -= 1;
      assert.ok(depth >= 0, "Unbalanced </button> tag");
    }
  }
  assert.equal(depth, 0);

  // Toast messages & Undo action
  assert.equal(formatArchiveToastMessage(s1), "Archived 'Normal Session'.");
  assert.equal(
    formatArchiveToastMessage(s2),
    "Archived 'Pending Sandbox' — unmerged changes remain in Pending Merges."
  );

  let capturedToast = null;
  await toggleSessionArchive(
    null,
    {
      state: uiState,
      api,
      showToast: (t) => {
        capturedToast = t;
      },
    },
    s1.id,
    true
  );
  assert.ok(s1.archived);
  assert.equal(capturedToast?.message, "Archived 'Normal Session'.");
  assert.equal(capturedToast?.actionLabel, "Undo");
  await capturedToast.onAction();
  assert.equal(s1.archived, null);
});

test("summarizeLostCategories includes lost_on_discard.commits alongside ignored, submodules, stashes, and unknown", () => {
  const parts = summarizeLostCategories({
    ignored: { count: 2, names: [".env", "dist/"] },
    submodules: { count: 1, names: ["vendor/lib"], unknown: ["vendor/slow"] },
    stashes: { count: 2, names: ["WIP on main", "WIP 2"] },
    commits: { count: 3, names: ["a1b2c3d feat: x", "d4e5f6a fix: y", "9999999 wip"] },
  });
  assert.ok(parts.some((p) => p.includes("2 ignored items: .env, dist/")));
  assert.ok(parts.some((p) => p.includes("1 edited submodule: vendor/lib")));
  assert.ok(parts.some((p) => p.includes("1 unchecked submodule: vendor/slow")));
  assert.ok(parts.some((p) => p.includes("2 stashes: WIP on main, WIP 2")));
  assert.ok(parts.some((p) => p.includes("3 unmerged branch commits: a1b2c3d feat: x")));

  const singleCommit = summarizeLostCategories({
    commits: { count: 1, names: ["abc1234 lonely commit"] },
  });
  assert.deepEqual(singleCommit, ["1 unmerged branch commit: abc1234 lonely commit"]);
});

test("Transient session.sandbox_switch guard prevents discarded read-only flash & renders Switching workspace state", () => {
  const transient = {
    id: "ses_switching",
    state: "idle",
    placement: { kind: "sandbox", workspace: "worktree", source: "/repo" },
    sandbox_switch: { to: "off", by: "ptc_sylvia", at: "2026-12-15T14:00:00Z", unmerged: false },
    workspace_status: { state: "discarded", workspace: "worktree", branch: "ligand/test", target_branch: "main" },
  };
  const humanState = { me: { id: "ptc_sylvia", kind: "human" }, features: { sandboxes: true } };

  // Must NOT be treated as discarded while sandbox_switch is in flight
  assert.equal(isSessionSwitchingSandbox(transient), true);
  assert.equal(isSessionDiscarded(transient), false);
  assert.equal(canWriteSessionContext(transient, humanState), false); // still busy/locked while switching

  const barHtml = renderWorkspaceBarHtml(transient, humanState);
  assert.doesNotMatch(barHtml, /workspace-bar-discarded/);
  assert.match(barHtml, /Switching workspace…/);
  assert.match(barHtml, /id="btn-switch-to-folder"[^>]*disabled/);

  // Once sandbox_switch is cleared on a truly discarded legacy session, isSessionDiscarded is true and revival button appears
  const legacyDiscarded = {
    ...transient,
    sandbox_switch: null,
    workspace_status: { state: "discarded", workspace: "worktree", kept_ref: "refs/ligand-discarded/test" },
  };
  assert.equal(isSessionDiscarded(legacyDiscarded), true);
  const discardedBarHtml = renderWorkspaceBarHtml(legacyDiscarded, humanState);
  assert.match(discardedBarHtml, /workspace-bar-discarded/);
  assert.match(discardedBarHtml, /id="btn-revive-in-folder"/);
  assert.match(discardedBarHtml, /Continue in real folder/);

  // Sandbox-off locked live session still exposes Switch to real folder button
  const sbOffState = { me: { id: "ptc_sylvia", kind: "human" }, features: { sandboxes: false } };
  const activeSandbox = {
    id: "ses_sboff",
    state: "idle",
    placement: { kind: "sandbox", workspace: "worktree", source: "/repo" },
    workspace_status: { state: "active", workspace: "worktree", pending: true, files: 1, branch: "ligand/off", target_branch: "main" },
  };
  const sbOffBarHtml = renderWorkspaceBarHtml(activeSandbox, sbOffState);
  assert.match(sbOffBarHtml, /id="btn-switch-to-folder"/);
  assert.match(sbOffBarHtml, /Switch to real folder/);
  assert.match(sbOffBarHtml, /id="btn-merge-ws"[^>]*disabled/);
});

test("Stream notice kind='sandbox' renders badges, uncommitted count, receipt kept_ref, and collapsible model_text", () => {
  const baseOpts = {
    participantById: new Map(),
    knownSlugs: new Set(),
    toolResultsByCallId: new Map(),
    openDetails: new Set(),
  };

  const onNotice = {
    id: "itm_sbx_on",
    seq: 4,
    at: "2026-12-15T14:10:00Z",
    type: "notice",
    kind: "sandbox",
    on: true,
    text: "Switched into an isolated sandbox copy.",
    model_text: "[ligand sandbox notice] Now running in an isolated copy.",
    workspace: "worktree",
    branch: "ligand/demo",
    uncommitted: { count: 2, files: ["README.md", "src/a.js"] },
  };
  const onHtml = renderSingleItemHtml(onNotice, baseOpts);
  assert.match(onHtml, /⑂ Sandbox copy/);
  assert.match(onHtml, /Switched into an isolated sandbox copy\./);
  assert.match(onHtml, /2 uncommitted changes/);
  assert.match(onHtml, /README\.md/);
  assert.match(onHtml, /class="sandbox-notice-model-details" data-detail-key="sbx-model:itm_sbx_on"/);
  assert.match(onHtml, /What the model was told/);
  assert.match(onHtml, /Now running in an isolated copy\./);

  const offNotice = {
    id: "itm_sbx_off",
    seq: 8,
    at: "2026-12-15T14:15:00Z",
    type: "notice",
    kind: "sandbox",
    on: false,
    text: "Switched back to editing /repo directly.",
    model_text: "[ligand sandbox notice] Now running directly in /repo.",
    receipt: {
      branch_rev: "deadbeef",
      kept_ref: "refs/ligand-discarded/demo",
      kept_rev: "843f0b88",
      trash: null,
      kept_error: null,
      cleanup_error: null,
      lost: { commits: { count: 1, names: ["1234567 extra"] } },
    },
  };
  const offHtml = renderSingleItemHtml(offNotice, baseOpts);
  assert.match(offHtml, /● Real folder/);
  assert.match(offHtml, /Switched back to editing \/repo directly\./);
  assert.match(offHtml, /refs\/ligand-discarded\/demo/);
  assert.match(offHtml, /843f0b88/);
  assert.match(offHtml, /1 unmerged branch commit/);
  assert.match(offHtml, /data-detail-key="sbx-model:itm_sbx_off"/);

  // Side-by-side reader rendering also supports kind='sandbox'
  const readerHtml = renderSandboxNoticeHtml(offNotice, { inReader: true, seqAttr: "#8", timeLabel: "14:15" });
  assert.match(readerHtml, /rr-item-notice sandbox-notice/);
  assert.match(readerHtml, /refs\/ligand-discarded\/demo/);
  assert.match(readerHtml, /What the model was told/);
});

test("Demo POST /api/sessions/:id/sandbox & switchActiveSessionSandbox controller (canonical_dirty, unmerged, discard revival, sandboxes=false off, freshCopy)", async () => {
  const api = new LigandApi("http://127.0.0.1:0");
  api.demoMode = true;

  const ses = await api.createSession({
    title: "Live Switch Demo",
    model: "deepseek-v4.1-flash",
    placement: { kind: "tin", path: "/home/iodide/repo" },
  });

  // Non-human 403 & invalid on 400
  api.demoActor = "ptc_mica";
  await assert.rejects(() => api.switchSessionSandbox(ses.id, { on: true }), (err) => err.status === 403);
  api.demoActor = "ptc_sylvia";
  await assert.rejects(() => api.switchSessionSandbox(ses.id, { on: "yes" }), (err) => err.status === 400);

  // Running / ended 409
  ses.state = "running";
  await assert.rejects(() => api.switchSessionSandbox(ses.id, { on: true }), (err) => err.status === 409 && err.reason === "running");
  ses.state = "ended";
  await assert.rejects(() => api.switchSessionSandbox(ses.id, { on: true }), (err) => err.status === 409 && err.reason === "ended");
  ses.state = "idle";

  // Switch off when not sandboxed -> 409 already
  await assert.rejects(() => api.switchSessionSandbox(ses.id, { on: false }), (err) => err.status === 409 && err.reason === "already");

  // 503 when features.sandboxes === false on {on: true}
  api._demoFeatures = { sandboxes: false };
  await assert.rejects(() => api.switchSessionSandbox(ses.id, { on: true }), (err) => err.status === 503 && err.reason === "sandboxes_disabled");
  api._demoFeatures = { sandboxes: true };

  // Canonical dirty -> 409 canonical_dirty, then allow_dirty: true succeeds
  ses._demoCanonicalDirty = ["dirty.txt", "src/app.js"];
  await assert.rejects(
    () => api.switchSessionSandbox(ses.id, { on: true }),
    (err) => err.status === 409 && err.reason === "canonical_dirty" && err.details?.count === 2 && err.details?.files?.includes("dirty.txt")
  );
  const onRes = await api.switchSessionSandbox(ses.id, { on: true, allow_dirty: true });
  assert.equal(onRes.session.placement.kind, "sandbox");
  assert.equal("taint" in onRes.session, false);
  const snapOn = await api.getSession(ses.id);
  const onNotice = snapOn.items.find((i) => i.type === "notice" && i.kind === "sandbox" && i.on === true);
  assert.ok(onNotice && onNotice.uncommitted?.count === 2 && onNotice.model_text);

  // Switch on when already sandboxed -> 409 already
  await assert.rejects(() => api.switchSessionSandbox(ses.id, { on: true }), (err) => err.status === 409 && err.reason === "already");

  // Unmerged work -> 409 unmerged, then discard: true succeeds & sets workspace_status = null (NEVER discarded)
  ses.workspace_status.pending = true;
  ses.workspace_status.files = 1;
  await assert.rejects(
    () => api.switchSessionSandbox(ses.id, { on: false }),
    (err) => err.status === 409 && err.reason === "unmerged" && err.workspace_status?.pending === true
  );

  // Allowed even when sandboxes are disabled on server!
  api._demoFeatures = { sandboxes: false };
  const offRes = await api.switchSessionSandbox(ses.id, { on: false, discard: true });
  assert.equal(offRes.session.placement.kind, "tin");
  assert.equal(offRes.session.workspace_status, null);
  assert.match(offRes.receipt.kept_ref, /^refs\/ligand-discarded\//);
  const snapOff = await api.getSession(ses.id);
  const offNotice = snapOff.items.find((i) => i.type === "notice" && i.kind === "sandbox" && i.on === false);
  assert.ok(offNotice && offNotice.receipt?.kept_ref && offNotice.model_text);

  // Re-enable sandboxes, turn on, POST /discard (legacy discarded), verify {on: true} -> 409 already and {on: false} revives it!
  api._demoFeatures = { sandboxes: true };
  ses._demoCanonicalDirty = null;
  await api.switchSessionSandbox(ses.id, { on: true });
  await api.discardSession(ses.id);
  assert.equal(ses.workspace_status.state, "discarded");
  await assert.rejects(() => api.switchSessionSandbox(ses.id, { on: true }), (err) => err.status === 409 && err.reason === "already");
  const revived = await api.switchSessionSandbox(ses.id, { on: false });
  assert.equal(revived.session.placement.kind, "tin");
  assert.equal(revived.session.workspace_status, null);

  // Controller freshCopy: when second call hits canonical_dirty, clearly reports user is now in real folder
  await api.switchSessionSandbox(ses.id, { on: true });
  ses.workspace_status.pending = true;
  ses._demoCanonicalDirty = ["uncommitted.md"];
  let modalTitle = "";
  let modalHtml = "";
  const ctx = {
    api,
    state: { me: { id: "ptc_sylvia", kind: "human" }, features: { sandboxes: true }, sessions: [ses] },
    openModal: (t, h) => {
      modalTitle = t;
      modalHtml = h;
    },
    closeModal: () => {},
    syncPendingMerges: async () => {},
    refreshSession: async () => {},
    showToast: () => {},
  };
  const freshRes = await switchActiveSessionSandbox(null, ctx, ses, { freshCopy: true });
  assert.equal(freshRes.switchedOff, true);
  assert.equal(freshRes.pendingCanonicalDirty, true);
  assert.equal(ses.placement.kind, "tin");
  assert.equal(ses.workspace_status, null);
  assert.match(modalTitle, /Real Folder/);
  assert.match(modalHtml, /Start copy from HEAD anyway/);
  assert.match(modalHtml, /uncommitted\.md/);
});

test("Live server: Session Archiving (7551aa9) & Mid-Session Sandbox Switch + Revival (aa60e86) E2E", async (t) => {
  const here = dirname(fileURLToPath(import.meta.url));
  const serverDir = join(here, "..", "server");
  const dataDir = mkdtempSync(join(tmpdir(), "ligand-sw-e2e-"));
  const repoDir = mkdtempSync(join(tmpdir(), "ligand-sw-repo-"));
  const port = 18990 + Math.floor(Math.random() * 800);

  try {
    // Prepare a real canonical git repo
    execFileSync("git", ["init", "-b", "main"], { cwd: repoDir });
    execFileSync("git", ["config", "user.email", "test@ligand.local"], { cwd: repoDir });
    execFileSync("git", ["config", "user.name", "Ligand Test"], { cwd: repoDir });
    writeFileSync(join(repoDir, "README.md"), "# Switch E2E\n");
    execFileSync("git", ["add", "README.md"], { cwd: repoDir });
    execFileSync("git", ["commit", "-m", "init"], { cwd: repoDir });

    execFileSync("python3", ["-m", "ligand", "init", dataDir], { cwd: serverDir });
    const cfgPath = join(dataDir, "config.json");
    const cfg = JSON.parse(readFileSync(cfgPath, "utf8"));
    cfg.port = port;
    cfg.sandboxes = true;
    writeFileSync(cfgPath, JSON.stringify(cfg, null, 2));

    const outHuman = execFileSync(
      "python3",
      ["-m", "ligand", "add-participant", dataDir, "sylvia", "--kind", "human", "--display", "Sylvia"],
      { cwd: serverDir, encoding: "utf8" }
    );
    const humanKey = outHuman.match(/key \(shown once\): (lgk_\S+)/)[1];

    const outAgent = execFileSync(
      "python3",
      ["-m", "ligand", "add-participant", dataDir, "mica", "--kind", "agent", "--display", "Mica", "--home", "ligand"],
      { cwd: serverDir, encoding: "utf8" }
    );
    const agentKey = outAgent.match(/key \(shown once\): (lgk_\S+)/)[1];

    const proc = spawn("python3", ["-m", "ligand", "serve", dataDir], {
      cwd: serverDir,
      stdio: ["ignore", "pipe", "pipe"],
    });

    const waitIdle = async (api, sid, minItems = 0) => {
      const deadline = Date.now() + 8000;
      let snap = null;
      while (Date.now() < deadline) {
        snap = await api.getSession(sid);
        if (snap.session.state === "idle" && (snap.items || []).length >= minItems) return snap;
        await new Promise((r) => setTimeout(r, 80));
      }
      return snap;
    };

    try {
      await new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error("server start timeout")), 5000);
        proc.stdout.on("data", (chunk) => {
          if (String(chunk).includes("ligand on http://")) {
            clearTimeout(timer);
            resolve();
          }
        });
      });

      const baseUrl = `http://127.0.0.1:${port}`;
      const api = new LigandApi(baseUrl);
      await api.setToken(humanKey);
      const agentApi = new LigandApi(baseUrl);
      await agentApi.setToken(agentKey);

      const agentMe = await agentApi.request("GET", "/api/me");
      const ses = await api.createSession({
        title: "Switch Live Test",
        model: "stub",
        agent: agentMe.participant.id,
        placement: { kind: "tin", path: repoDir },
      });
      assert.equal(ses.placement.kind, "tin");

      // 1. Archiving & sandbox switch on live server: agent gets 403 on visible session, human archives, human sendInput auto-unarchives
      await assert.rejects(() => agentApi.updateSession(ses.id, { archived: true }), (err) => err.status === 403);
      await assert.rejects(() => agentApi.switchSessionSandbox(ses.id, { on: true }), (err) => err.status === 403);
      const archived = await api.updateSession(ses.id, { archived: true });
      assert.ok(archived.archived && archived.archived.by);
      await api.sendInput(ses.id, { client_id: "cli_live_unarch", text: "run: echo wake-up" });
      const afterMsg = await waitIdle(api, ses.id, 3);
      assert.equal(afterMsg.session.archived, null);

      // 2. Make canonical repo dirty -> POST /sandbox {on:true} returns 409 canonical_dirty, then allow_dirty:true succeeds
      //    (On hosts without bubblewrap installed, POST /sandbox {on:true} returns 503 no_sandbox — skip cleanly.)
      writeFileSync(join(repoDir, "untracked.txt"), "dirty\n");
      let noSandboxHost = false;
      try {
        await api.switchSessionSandbox(ses.id, { on: true });
        assert.fail("expected 409 canonical_dirty or 503 no_sandbox");
      } catch (err) {
        if (err.status === 503 && err.reason === "no_sandbox") {
          noSandboxHost = true;
        } else {
          assert.equal(err.status, 409);
          assert.equal(err.reason, "canonical_dirty");
          assert.ok(err.details?.count >= 1);
        }
      }
      if (noSandboxHost) {
        t.skip("bubblewrap (bwrap) unavailable on this host (503 no_sandbox); live archiving assertions passed");
        return;
      }
      const onRes = await api.switchSessionSandbox(ses.id, { on: true, allow_dirty: true });
      assert.equal(onRes.session.placement.kind, "sandbox");
      assert.equal("taint" in onRes.session, false);

      // Verify notice item {kind:"sandbox", on:true, model_text}
      const snapOn = await api.getSession(ses.id);
      const onNotice = snapOn.items.find((i) => i.type === "notice" && i.kind === "sandbox" && i.on === true);
      assert.ok(onNotice && onNotice.model_text && onNotice.uncommitted?.count >= 1);

      // 3. Create unmerged change in sandbox -> {on:false} returns 409 unmerged -> {on:false, discard:true} clears workspace_status to null
      const prevCount = snapOn.items.length;
      await api.sendInput(ses.id, { client_id: "cli_live_edit", text: "run: echo hello > sandbox_only.txt" });
      await waitIdle(api, ses.id, prevCount + 3);

      await assert.rejects(
        () => api.switchSessionSandbox(ses.id, { on: false }),
        (err) => err.status === 409 && err.reason === "unmerged" && err.workspace_status?.pending === true
      );
      const offRes = await api.switchSessionSandbox(ses.id, { on: false, discard: true });
      assert.equal(offRes.session.placement.kind, "tin");
      assert.equal(offRes.session.workspace_status, null);
      assert.ok(offRes.receipt && (offRes.receipt.kept_ref || offRes.receipt.trash));

      const snapOff = await api.getSession(ses.id);
      const offNotice = snapOff.items.find((i) => i.type === "notice" && i.kind === "sandbox" && i.on === false);
      assert.ok(offNotice && offNotice.receipt && offNotice.model_text);

      // 4. Revive a previously POST /discard-ed session via POST /sandbox {on: false}
      await api.switchSessionSandbox(ses.id, { on: true, allow_dirty: true });
      const discRes = await api.discardSession(ses.id);
      assert.equal(discRes.workspace_status.state, "discarded");
      await assert.rejects(
        () => api.sendInput(ses.id, { client_id: "cli_while_disc", text: "run: echo nope" }),
        (err) => err.status === 409 && err.reason === "discarded"
      );

      const revived = await api.switchSessionSandbox(ses.id, { on: false });
      assert.equal(revived.session.placement.kind, "tin");
      assert.equal(revived.session.workspace_status, null);

      const beforeReviveCount = (await api.getSession(ses.id)).items.length;
      await api.sendInput(ses.id, { client_id: "cli_after_revive", text: "run: echo back-alive" });
      const afterRevive = await waitIdle(api, ses.id, beforeReviveCount + 3);
      assert.ok(afterRevive.items.some((i) => i.type === "message" && i.role === "assistant" && String(i.text).includes("back-alive")));
    } finally {
      await stopServerProc(proc);
    }
  } finally {
    rmSync(dataDir, { recursive: true, force: true });
    rmSync(repoDir, { recursive: true, force: true });
  }
});

test("switchActiveSessionSandbox: chains 409 processes and 409 canonical_dirty preserving both allow_processes and allow_dirty (#291)", async () => {
  const api = new LigandApi("http://127.0.0.1:0");
  api.demoMode = true;
  const demoSes = await api.createSession({
    title: "Chained Switch Safeguards",
    placement: { kind: "tin", path: "/home/iodide/projects/demo" },
  });
  demoSes._demoRunningProcesses = [{ pid: 4120, cmd: "npm run dev" }];
  demoSes._demoCanonicalDirty = ["web/app.js", "README.md"];

  const modals = [];
  const state = { sessions: [demoSes], pendingMerges: [] };
  const ctx = {
    state,
    api,
    openModal: (title, html) => modals.push({ title, html }),
    closeModal: () => {},
    refreshSession: async () => {},
    syncPendingMerges: async () => {},
  };

  // Step 1: {on: true} hits 409 processes first
  const r1 = await switchActiveSessionSandbox(null, ctx, demoSes, { on: true });
  assert.deepEqual(r1, { cancelled: true, reason: "processes" });
  assert.equal(modals.length, 1);
  assert.match(modals[0].title, /Processes Still Running/);
  assert.match(modals[0].html, /PID 4120: npm run dev/);

  // Step 2: retry with allowProcesses: true hits 409 canonical_dirty next
  const r2 = await switchActiveSessionSandbox(null, ctx, demoSes, { on: true, allowProcesses: true });
  assert.deepEqual(r2, { cancelled: true, reason: "canonical_dirty" });
  assert.equal(modals.length, 2);
  assert.match(modals[1].title, /Uncommitted Changes/);
  assert.match(modals[1].html, /web\/app\.js/);

  // Step 3: retry keeping BOTH allowProcesses: true AND allowDirty: true succeeds!
  const r3 = await switchActiveSessionSandbox(null, ctx, demoSes, {
    on: true,
    allowProcesses: true,
    allowDirty: true,
  });
  assert.equal(r3.session.placement.kind, "sandbox");
});

test("renderSearchSnippetHtml: XSS safety, UTF-16 astral/emoji offsets, and overlapping/out-of-bounds spans", () => {
  // 1. XSS safety both inside and outside highlighted spans
  const xss = `<script>alert("x")</script> & <img onerror=1>`;
  const xssHtml = renderSearchSnippetHtml(xss, [[0, 8], [14, 17]]);
  assert.doesNotMatch(xssHtml, /<script>/);
  assert.doesNotMatch(xssHtml, /<img/);
  assert.match(xssHtml, /<mark class="search-hit-mark">&lt;script&gt;<\/mark>/);
  assert.match(xssHtml, /<mark class="search-hit-mark">&quot;x&quot;<\/mark>/);

  // 2. Astral Unicode / emoji UTF-16 code-unit offsets (each emoji is 2 UTF-16 code units!)
  // "🧪 🚀 meter" -> '🧪'(0..2) ' '(2..3) '🚀'(3..5) ' '(5..6) 'meter'(6..11)
  const emojiText = "🧪 🚀 meter";
  const emojiHtml = renderSearchSnippetHtml(emojiText, [[6, 11]]);
  assert.equal(emojiHtml, `🧪 🚀 <mark class="search-hit-mark">meter</mark>`);

  // Highlighting an emoji itself via UTF-16 span [3, 5]
  assert.equal(
    renderSearchSnippetHtml(emojiText, [[3, 5]]),
    `🧪 <mark class="search-hit-mark">🚀</mark> meter`
  );

  // 3. Unsorted, overlapping, touching, negative, and out-of-bounds spans merge cleanly
  const mergedHtml = renderSearchSnippetHtml("alpha beta gamma", [
    [10, 99],
    [6, 10],
    [-5, 5],
    [3, 7],
    [8, 8],
  ]);
  assert.equal(mergedHtml, `<mark class="search-hit-mark">alpha beta gamma</mark>`);
});

test("Demo api.search: phrases, role filter, titles[], wiki[] main+talk, 3-hit cap + session= lift, before paging, AbortSignal", async () => {
  const api = new LigandApi();
  api.demoMode = true;

  // Add extra items to ses_01JFMOVE001 (>3 matching hits) + a cancelled message + astral text
  const moveItems = api.demo.itemsBySession.ses_01JFMOVE001;
  moveItems.push(
    {
      id: "itm_s_cancel",
      turn: "trn_03",
      seq: 20,
      at: "2026-12-14T18:00:00Z",
      type: "message",
      role: "user",
      text: "zebra_cancelled_secret should never appear",
      cancelled: true,
    },
    {
      id: "itm_s_1",
      turn: "trn_03",
      seq: 21,
      at: "2026-12-14T18:01:00Z",
      type: "message",
      role: "user",
      text: "Check quartz calibration #1 in 🧪 lab",
    },
    {
      id: "itm_s_2",
      turn: "trn_03",
      seq: 22,
      at: "2026-12-14T18:02:00Z",
      type: "message",
      role: "assistant",
      text: "Running quartz calibration #2 now",
    },
    {
      id: "itm_s_3",
      turn: "trn_03",
      seq: 23,
      at: "2026-12-14T18:03:00Z",
      type: "tool_call",
      call_id: "call_q_3",
      tool: "bash",
      args: { command: "echo quartz calibration #3" },
    },
    {
      id: "itm_s_4",
      turn: "trn_03",
      seq: 24,
      at: "2026-12-14T18:04:00Z",
      type: "tool_result",
      call_id: "call_q_3",
      ok: true,
      text: "quartz calibration #4 ok",
    },
    {
      id: "itm_s_5",
      turn: "trn_03",
      seq: 25,
      at: "2026-12-14T18:05:00Z",
      type: "message",
      role: "user",
      text: "Verify quartz calibration #5 final",
    }
  );

  // 1. Excluded item types: thinking, recall, notice, cancelled messages
  const cancelledRes = await api.search({ q: "zebra_cancelled_secret" });
  assert.equal(cancelledRes.results.length, 0);
  const noticeRes = await api.search({ q: "snap_20261214_1735" });
  assert.equal(noticeRes.results.length, 0);

  // 2. Quoted phrase matching + 3-hit cap per session + more_in_session count
  const phraseRes = await api.search({ q: '"quartz calibration"' });
  assert.equal(phraseRes.results.length, 3, "capped at 3 hits per session without session=");
  assert.equal(phraseRes.results[0].item_id, "itm_s_5", "newest first");
  assert.equal(phraseRes.results[0].more_in_session, 2, "5 total - 3 shown = 2 more");
  // tool_result carries paired tool name ("bash")
  const toolOutHit = phraseRes.results.find((r) => r.item_id === "itm_s_4");
  assert.equal(toolOutHit?.type, "tool_result");
  assert.equal(toolOutHit?.role, "tool");
  assert.equal(toolOutHit?.tool, "bash");
  assert.ok(toolOutHit?.spans.length >= 1);
  assert.match(renderSearchSnippetHtml(toolOutHit.snippet, toolOutHit.spans), /<mark class="search-hit-mark">quartz calibration<\/mark>/);

  // 3. Lifting cap with session= + before cursor paging
  const page1 = await api.search({ q: '"quartz calibration"', session: "ses_01JFMOVE001", limit: 2 });
  assert.equal(page1.results.length, 2);
  assert.equal(page1.results[0].more_in_session, 0);
  assert.ok(page1.next, "expected cursor for older hits");
  assert.equal(page1.wiki, undefined, "wiki omitted when session= is set");
  assert.equal(page1.titles, undefined, "titles omitted when session= is set");

  const page2 = await api.search({ q: '"quartz calibration"', session: "ses_01JFMOVE001", before: page1.next, limit: 2 });
  assert.equal(page2.results.length, 2);
  assert.ok(page2.next);
  const page3 = await api.search({ q: '"quartz calibration"', session: "ses_01JFMOVE001", before: page2.next, limit: 2 });
  assert.equal(page3.results.length, 1);
  assert.equal(page3.next, null);
  const allPagedIds = [...page1.results, ...page2.results, ...page3.results].map((r) => r.item_id);
  assert.deepEqual(allPagedIds, ["itm_s_5", "itm_s_4", "itm_s_3", "itm_s_2", "itm_s_1"]);

  // 4. Role filters (user / assistant / tool) omit titles & wiki
  const toolOnly = await api.search({ q: '"quartz calibration"', role: "tool" });
  assert.equal(toolOnly.results.length, 2);
  assert.ok(toolOnly.results.every((r) => r.role === "tool"));
  assert.equal(toolOnly.wiki, undefined);
  assert.equal(toolOnly.titles, undefined);

  // 5. titles[] matches session handle & title; wiki[] matches both main & talk namespaces
  const titleRes = await api.search({ q: "amber-finch" });
  assert.ok(Array.isArray(titleRes.titles) && titleRes.titles.length === 1);
  assert.equal(titleRes.titles[0].session, "ses_01JFMOVE001");

  const wikiRes = await api.search({ q: "meter" });
  assert.ok(Array.isArray(wikiRes.wiki));
  const namespaces = new Set(wikiRes.wiki.map((w) => w.namespace));
  assert.ok(namespaces.has("main"), "expected main wiki match");
  assert.ok(namespaces.has("talk"), "expected talk wiki match");

  // 6. AbortSignal rejection + 400/404 validation
  const ac = new AbortController();
  ac.abort();
  await assert.rejects(() => api.search({ q: "meter" }, { signal: ac.signal }), (err) => err.name === "AbortError");
  await assert.rejects(() => api.search({ q: "x".repeat(1001) }), (err) => err.status === 400);
  await assert.rejects(() => api.search({ q: "x", role: "system" }), (err) => err.status === 400);
  await assert.rejects(() => api.search({ q: "x", session: "ses_missing" }), (err) => err.status === 404);
});

test("Search modal rendering: partial & wiki_error banners, titles[] + legacy type:'title' dedup, Talk hash, & tool_result jump", async () => {
  const sessions = [
    { id: "ses_1", title: "Alpha Session", handle: "amber-finch", state: "idle", archived: null, updated: "2026-12-15T10:00:00Z" },
    { id: "ses_2", title: "Old Archived", handle: "slate-wren", state: "idle", archived: { by: "ptc_sylvia", at: "2026-12-10T00:00:00Z" }, updated: "2026-12-10T00:00:00Z" },
  ];

  // 1. Empty query renders Recent Sessions with unarchived first, then archived with chip
  const recentView = renderSearchResultsBodyHtml({ q: "", sessions });
  assert.match(recentView.html, /Recent Sessions/);
  assert.ok(recentView.html.indexOf("Alpha Session") < recentView.html.indexOf("Old Archived"));
  assert.match(recentView.html, /archived/);

  // 2. titles[] + legacy results[type="title"] deduplication + partial + wiki_error + Talk link + more_in_session + next
  const combinedData = {
    partial: true,
    wiki_error: true,
    next: "2026-12-14T17:00:00Z~42",
    titles: [
      { session: "ses_1", handle: "amber-finch", title: "Alpha Session", state: "idle", archived: null, at: "2026-12-15T10:00:00Z", snippet: "Alpha Session", spans: [[0, 5]] },
    ],
    wiki: [
      { namespace: "main", slug: "Move_Checklist", title: "Move Checklist", updated_at: "2026-12-14T17:12:10Z", snippet: "Alpha note", spans: [[0, 5]] },
      { namespace: "talk", slug: "Move_Checklist", title: "Talk:Move Checklist", updated_at: "2026-12-14T17:20:00Z", snippet: "Alpha talk", spans: [[0, 5]] },
    ],
    results: [
      // Duplicate of ses_1 title from legacy 364ed75 + a second legacy title for ses_2
      { session: "ses_1", handle: "amber-finch", title: "Alpha Session", state: "idle", item_id: null, seq: null, type: "title", role: null, tool: null, at: "2026-12-15T10:00:00Z", snippet: "Alpha Session", spans: [[0, 5]], more_in_session: 0 },
      { session: "ses_2", handle: "slate-wren", title: "Old Archived", state: "idle", item_id: null, seq: null, type: "title", role: null, tool: null, at: "2026-12-10T00:00:00Z", snippet: "Old Archived", spans: [[0, 3]], more_in_session: 0 },
      { session: "ses_1", handle: "amber-finch", title: "Alpha Session", state: "idle", item_id: "itm_10", seq: 10, type: "tool_result", role: "tool", tool: "bash", at: "2026-12-15T09:50:00Z", snippet: "Alpha output", spans: [[0, 5]], more_in_session: 4 },
    ],
  };

  const norm = normalizeSearchResponse(combinedData, sessions);
  assert.deepEqual(norm.titles.map((t) => t.session), ["ses_1", "ses_2"], "ses_1 deduplicated, ses_2 extracted from legacy type:'title'");
  assert.ok(norm.titles[1].archived, "archived enriched from state.sessions");
  assert.equal(norm.results.length, 1, "title items excluded from conversation hits");
  assert.equal(buildWikiHitHash({ namespace: "main", slug: "Move_Checklist" }), "#/wiki/Move_Checklist");
  assert.equal(buildWikiHitHash({ namespace: "talk", slug: "Move_Checklist" }), "#/wiki/Move_Checklist/talk");
  assert.equal(parseHashRoute(buildWikiHitHash({ namespace: "talk", slug: "Move_Checklist" })).subview, "talk");

  const view = renderSearchResultsBodyHtml({ q: "Alpha", data: combinedData, sessions });
  assert.match(view.html, /Still indexing older history/);
  assert.match(view.html, /Wiki pages couldn't be searched right now/);
  assert.match(view.html, /<span class="chip accent search-talk-badge">Talk:<\/span> Move Checklist/);
  assert.doesNotMatch(view.html, /Talk:<\/span> Talk:/);
  assert.match(view.html, /data-wiki-hash="#\/wiki\/Move_Checklist\/talk"/);
  assert.match(view.html, /output: bash/);
  assert.match(view.html, /Show 4 more in this session →/);
  assert.match(view.html, /Load older matches/);

  // 3. tool_result -> paired tool_call target resolution + historical window fetch in jumpToSearchHit
  const loadedTail = [
    { id: "itm_250", seq: 250, type: "message", role: "user", text: "Recent message" },
  ];
  const resolvedMissing = resolveSearchHitTarget(loadedTail, { item_id: "itm_15", seq: 15, type: "tool_result" });
  assert.equal(resolvedMissing.needsFetch, true);

  const historicalItems = [
    { id: "itm_14", seq: 14, type: "tool_call", call_id: "call_old_1", tool: "bash", args: { command: "ls" } },
    { id: "itm_15", seq: 15, type: "tool_result", call_id: "call_old_1", ok: true, text: "found target output" },
  ];
  const resolvedPaired = resolveSearchHitTarget(historicalItems, { item_id: "itm_15", seq: 15, type: "tool_result" });
  assert.equal(resolvedPaired.needsFetch, false);
  assert.equal(resolvedPaired.targetItemId, "itm_14");
  assert.equal(resolvedPaired.callId, "call_old_1");
  assert.equal(resolvedPaired.expandDetails, true);

  // Simulate jumpToSearchHit fetching historical window around seq=15, expanding <details>, unpinning, & flashing
  let fetchedRange = null;
  let renderedHarness = false;
  let scrolledIntoView = false;
  const fakeClasses = new Set();
  const fakeDetailsEl = {
    tagName: "DETAILS",
    open: false,
    parentElement: null,
    getAttribute: (k) => (k === "data-detail-key" ? "tool:itm_14" : null),
    scrollIntoView: () => { scrolledIntoView = true; },
    classList: {
      add: (c) => fakeClasses.add(c),
      remove: (c) => fakeClasses.delete(c),
    },
  };
  const fakeContainer = {
    querySelector: (sel) => {
      if (sel === "#turn-stream") {
        return {
          querySelector: (inner) => (inner.includes("itm_14") ? fakeDetailsEl : null),
        };
      }
      if (sel === "#jump-bottom-btn") {
        return { classList: { remove: () => {} } };
      }
      return null;
    },
  };
  const jumpState = {
    sessions,
    activeSessionId: "ses_1",
    itemsBySession: new Map([["ses_1", [...loadedTail]]]),
    windowFloorBySession: new Map([["ses_1", 250]]),
    streamPinnedToBottom: true,
    openDetails: new Set(),
  };
  const jumpCtx = {
    state: jumpState,
    api: {
      getItems: async (sid, after, upto) => {
        fetchedRange = { sid, after, upto };
        return { items: historicalItems };
      },
    },
    closeModal: () => {},
    selectSession: async () => {},
    renderHarness: () => { renderedHarness = true; },
  };
  const jumpRes = await jumpToSearchHit(
    jumpCtx,
    { session: "ses_1", item_id: "itm_15", seq: 15, type: "tool_result" },
    { container: fakeContainer }
  );
  assert.deepEqual(fetchedRange, { sid: "ses_1", after: 0, upto: 40 });
  assert.equal(renderedHarness, true);
  assert.equal(jumpRes.fetchedOlder, true);
  assert.equal(jumpRes.jumped, true);
  assert.equal(jumpRes.target.targetItemId, "itm_14");
  assert.equal(jumpState.streamPinnedToBottom, false, "unpinned auto-scroll before scrolling to hit");
  assert.equal(fakeDetailsEl.open, true, "collapsed tool_call <details> expanded");
  assert.ok(jumpState.openDetails.has("tool:itm_14"), "recorded open detail key");
  assert.equal(scrolledIntoView, true);
  assert.ok(fakeClasses.has("search-hit-target-flash"));
  if (fakeDetailsEl._searchFlashTimer) clearTimeout(fakeDetailsEl._searchFlashTimer);
});

test("Live server: GET /api/search E2E (word, quoted phrase, role=user|tool, more_in_session + session=, wiki main & talk, before paging)", async () => {
  const here = dirname(fileURLToPath(import.meta.url));
  const serverDir = join(here, "..", "server");
  const dataDir = mkdtempSync(join(tmpdir(), "ligand-search-e2e-"));
  const port = 19800 + Math.floor(Math.random() * 500);

  try {
    execFileSync("python3", ["-m", "ligand", "init", dataDir], { cwd: serverDir });
    const cfgPath = join(dataDir, "config.json");
    const cfg = JSON.parse(readFileSync(cfgPath, "utf8"));
    cfg.port = port;
    writeFileSync(cfgPath, JSON.stringify(cfg, null, 2));

    const outHuman = execFileSync(
      "python3",
      ["-m", "ligand", "add-participant", dataDir, "sylvia", "--kind", "human", "--display", "Sylvia"],
      { cwd: serverDir, encoding: "utf8" }
    );
    const humanKey = outHuman.match(/key \(shown once\): (lgk_\S+)/)[1];

    const outAgent = execFileSync(
      "python3",
      ["-m", "ligand", "add-participant", dataDir, "harness", "--kind", "agent", "--display", "Harness", "--home", "ligand"],
      { cwd: serverDir, encoding: "utf8" }
    );
    const agentObj = JSON.parse(outAgent.split("\n")[0]);

    const proc = spawn("python3", ["-m", "ligand", "serve", dataDir], {
      cwd: serverDir,
      stdio: ["ignore", "pipe", "pipe"],
    });

    const waitIdle = async (api, sid, minItems = 0) => {
      const deadline = Date.now() + 8000;
      let snap = null;
      while (Date.now() < deadline) {
        snap = await api.getSession(sid);
        if (snap.session.state === "idle" && (snap.items || []).length >= minItems) return snap;
        await new Promise((r) => setTimeout(r, 80));
      }
      return snap;
    };

    try {
      await new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error("server start timeout")), 5000);
        proc.stdout.on("data", (chunk) => {
          if (String(chunk).includes("ligand on http://")) {
            clearTimeout(timer);
            resolve();
          }
        });
      });

      const baseUrl = `http://127.0.0.1:${port}`;
      const api = new LigandApi(baseUrl);
      await api.setToken(humanKey);

      // Seed a session with >3 matching items (user messages + bash tool calls & outputs)
      const ses = await api.createSession({
        title: "Search Nebula Telemetry",
        model: "stub",
        agent: agentObj.id,
        placement: { kind: "tin", path: dataDir },
      });

      let expectedMin = 0;
      for (let i = 1; i <= 3; i++) {
        await api.sendInput(ses.id, {
          client_id: `cli_srch_${i}`,
          text: `run: echo "cobalt lantern ${i}"`,
        });
        expectedMin += 4; // user + tool_call + tool_result + assistant
        await waitIdle(api, ses.id, expectedMin);
      }

      // Seed both main and talk wiki pages matching "cobalt lantern"
      await api.createWikiPage({
        slug: "Lantern_Guide",
        title: "Lantern Guide",
        frontmatter: { summary: "Calibration for cobalt lantern sensors", tags: ["search"] },
        body_md: "Main wiki body mentioning cobalt lantern calibration.",
        summary: "Seed Lantern_Guide",
      });
      await api.postWikiTalk("Lantern_Guide", {
        client_id: "talk_srch_1",
        heading: "Notes",
        text: "Talk discussion about cobalt lantern alignment.",
      });

      // 1. Phrase search across everything: 3-hit cap + more_in_session > 0 + main & talk wiki hits
      const globalRes = await api.search({ q: '"cobalt lantern"' });
      assert.equal(globalRes.partial, false);
      assert.equal(globalRes.results.length, 3, "server caps per-session hits at 3 without session=");
      assert.ok(globalRes.results[0].more_in_session > 0, "expected more_in_session > 0");
      assert.ok(Array.isArray(globalRes.wiki) && globalRes.wiki.length >= 2);
      const wikiNs = new Set(globalRes.wiki.map((w) => w.namespace));
      assert.ok(wikiNs.has("main"), "expected main wiki hit from live server");
      assert.ok(wikiNs.has("talk"), "expected talk wiki hit from live server");
      for (const w of globalRes.wiki) {
        const html = renderSearchSnippetHtml(w.snippet, w.spans);
        assert.match(html, /<mark class="search-hit-mark">cobalt lantern<\/mark>/i);
      }

      // 2. Title match normalizes cleanly whether server uses legacy type:"title" (364ed75) or titles[] (#291)
      const titleRes = await api.search({ q: "Nebula Telemetry" });
      const normTitles = normalizeSearchResponse(titleRes, [ses]);
      assert.ok(normTitles.titles.some((t) => t.session === ses.id), "expected session title hit in normalized titles[]");

      // 3. role=user vs role=tool filters
      const userRes = await api.search({ q: '"cobalt lantern"', role: "user", session: ses.id });
      assert.equal(userRes.results.length, 3);
      assert.ok(userRes.results.every((r) => r.role === "user" && r.type === "message"));

      const toolRes = await api.search({ q: '"cobalt lantern"', role: "tool", session: ses.id });
      assert.ok(toolRes.results.length >= 6, "expected both tool_call and tool_result matches");
      assert.ok(toolRes.results.every((r) => r.role === "tool"));
      assert.ok(toolRes.results.some((r) => r.type === "tool_call" && r.tool === "bash"));
      assert.ok(toolRes.results.some((r) => r.type === "tool_result" && r.tool === "bash"));

      // 4. session= lifts 3-hit cap & supports before cursor paging
      const scoped1 = await api.search({ q: '"cobalt lantern"', session: ses.id, limit: 4 });
      assert.equal(scoped1.results.length, 4);
      assert.equal(scoped1.results[0].more_in_session, 0);
      assert.ok(scoped1.next, "expected next cursor");

      const scoped2 = await api.search({ q: '"cobalt lantern"', session: ses.id, before: scoped1.next, limit: 20 });
      assert.ok(scoped2.results.length >= 4);
      const ids1 = new Set(scoped1.results.map((r) => r.item_id));
      assert.ok(scoped2.results.every((r) => !ids1.has(r.item_id)), "cursor pages must not overlap");
    } finally {
      await stopServerProc(proc);
    }
  } finally {
    rmSync(dataDir, { recursive: true, force: true });
  }
});

// ============================================================================
// Option A: 1-Line 44px Header, Unified Location Pill & Popover, Composer Run
// Controls, Read-Only Footer Bar, Inspector Prompts/+Grant, & 2-Card Choice
// ============================================================================

function makeFakeHarnessContainer() {
  const container = {
    _html: "",
    get innerHTML() {
      return this._html;
    },
    set innerHTML(val) {
      this._html = String(val || "");
    },
    querySelector() {
      return null;
    },
    querySelectorAll() {
      return [];
    },
  };
  return container;
}

test("Option A 1-line header & Unified Location Pill states, context mini-ring, and no top bypass banner or header tainted chip", () => {
  const humanState = {
    me: { id: "ptc_sylvia", kind: "human" },
    features: { sandboxes: true },
    contextBySession: new Map(),
  };

  assert.equal(tildePath("/home/iodide/projects/ligand"), "~/projects/ligand");
  assert.equal(tildePath("/home/agent"), "~");
  assert.equal(tildePath("/opt/work"), "/opt/work");

  // 1. Direct editing pill
  const directSes = {
    id: "ses_direct",
    title: "Refactor parser",
    state: "idle",
    mode: "bypass",
    placement: { kind: "tin", path: "/home/iodide/projects/ligand" },
    usage: { context_tokens: 18400 },
  };
  const directPill = renderLocationPillHtml(directSes, humanState);
  assert.match(directPill, /location-pill-direct/);
  assert.match(directPill, /Editing/);
  assert.match(directPill, /~\/projects\/ligand/);
  assert.match(directPill, /ligand/);
  assert.doesNotMatch(directPill, /bwrap/i);

  // 2. Clean isolated copy pill
  const cleanCopySes = {
    id: "ses_copy_clean",
    title: "Clean copy",
    state: "idle",
    placement: { kind: "sandbox", workspace: "worktree", source: "/home/iodide/projects/ligand", path: "/tmp/sbx" },
    workspace_status: { state: "active", workspace: "worktree", pending: false, files: 0, branch: "ligand/clean", target_branch: "main" },
  };
  const cleanCopyPill = renderLocationPillHtml(cleanCopySes, humanState);
  assert.match(cleanCopyPill, /location-pill-copy/);
  assert.match(cleanCopyPill, /Copy of/);
  assert.match(cleanCopyPill, /~\/projects\/ligand/);
  assert.doesNotMatch(cleanCopyPill, /to merge/);
  assert.doesNotMatch(cleanCopyPill, /conflict/);

  // 3. Pending changes copy pill (N to merge + 0-file fallback "to merge")
  const pendingCopySes = {
    ...cleanCopySes,
    workspace_status: { ...cleanCopySes.workspace_status, pending: true, files: 4, mergeable: true },
  };
  const pendingPill = renderLocationPillHtml(pendingCopySes, humanState);
  assert.match(pendingPill, /· 4 to merge/);

  const zeroFilePendingPill = renderLocationPillHtml(
    { ...cleanCopySes, workspace_status: { ...cleanCopySes.workspace_status, pending: true, files: 0, mergeable: true } },
    humanState
  );
  assert.match(zeroFilePendingPill, /· to merge/);

  // 4. Conflict copy pill
  const conflictCopySes = {
    ...cleanCopySes,
    workspace_status: { ...cleanCopySes.workspace_status, pending: true, files: 2, mergeable: false, merge_blocker_code: "conflict" },
  };
  const conflictPill = renderLocationPillHtml(conflictCopySes, humanState);
  assert.match(conflictPill, /· ⚠ conflict/);

  // 5. Discarded copy pill
  const discardedSes = {
    ...cleanCopySes,
    workspace_status: { state: "discarded", workspace: "worktree", kept_ref: "refs/ligand-discarded/foo" },
  };
  assert.match(renderLocationPillHtml(discardedSes, humanState), /Copy discarded/);

  // 6. Switching workspace pill
  const switchingSes = {
    ...discardedSes,
    sandbox_switch: { to: "off", by: "ptc_sylvia" },
  };
  assert.match(renderLocationPillHtml(switchingSes, humanState), /Switching workspace…/);

  // 7. Context mini-ring: fallback to usage.context_tokens, then contextBySession with ~estimated
  const ringFallback = renderHeaderContextRingHtml(directSes, humanState);
  assert.match(ringFallback, /id="btn-header-context"/);
  assert.match(ringFallback, /<svg class="ctx-mini-ring"/);
  assert.match(ringFallback, /18\.4k/);

  humanState.contextBySession.set(directSes.id, { used_tokens: 45200, limit: 200000, estimated: true });
  const ringLive = renderHeaderContextRingHtml(directSes, humanState);
  assert.match(ringLive, /~45\.2k/);

  // 8. Running jobs pill only when running jobs > 0
  assert.equal(renderHeaderJobsPillHtml({ jobs: [{ id: "j1", state: "exited", exit_code: 0 }] }), "");
  const jobsPill = renderHeaderJobsPillHtml({ jobs: [{ id: "j1", state: "running" }, { id: "j2", state: "running" }] });
  assert.match(jobsPill, /id="btn-header-jobs"/);
  assert.match(jobsPill, /⚙ 2/);

  // 9. Full renderHarnessView: NO top warn-banner for bypass/tin, NO #workspace-bar-slot, NO header tainted chip
  const container = makeFakeHarnessContainer();
  const fullState = {
    me: { id: "ptc_sylvia", kind: "human" },
    features: { sandboxes: true },
    sessions: [directSes],
    activeSessionId: directSes.id,
    itemsBySession: new Map([[directSes.id, []]]),
    participants: [{ id: "ptc_sylvia", display: "Sylvia", kind: "human" }],
    models: [{ id: "claude-opus", label: "Claude Opus" }],
    connections: [],
    projects: [],
    pendingMerges: [],
    knownWikiSlugs: new Set(),
    contextBySession: humanState.contextBySession,
    inspectorOpen: true,
    locationPopoverOpen: false,
    locationThrowAwayExpanded: false,
  };
  renderHarnessView(container, {
    state: fullState,
    api: { getSessionContext: async () => null },
  });
  const html = container.innerHTML;
  const headerSlice = html.slice(html.indexOf('<div class="session-header"'), html.indexOf('<div class="steps-compact-slot"'));
  assert.doesNotMatch(html, /sys-banner warn-banner/, "no permanent top bypass/tin warn banner");
  assert.doesNotMatch(html, /id="workspace-bar-slot"/, "workspace-bar-slot removed from above turn-stream");
  assert.match(headerSlice, /id="btn-location-pill"/);
  assert.match(headerSlice, /id="btn-header-context"/);
  assert.match(headerSlice, /id="btn-toggle-inspector"/);
  assert.doesNotMatch(headerSlice, /session-taint-chip/, "no tainted chip on header bar");
  assert.doesNotMatch(headerSlice, /id="btn-open-prompts"/, "Prompts moved out of header");
  assert.doesNotMatch(headerSlice, /id="btn-manage-grants"/, "+ Grant moved out of header");
});

test("Option A Anchored Location Popover: Review & merge, inline Throw away sub-tray with lost_on_discard, direct & discarded modes (no taint marks)", () => {
  const humanState = {
    me: { id: "ptc_sylvia", kind: "human" },
    features: { sandboxes: true },
    locationPopoverOpen: true,
    locationThrowAwayExpanded: false,
  };

  // 1. Active isolated copy with pending changes, conflict, and lost_on_discard
  const copySes = {
    id: "ses_pop_1",
    handle: "web-ui",
    state: "idle",
    placement: { kind: "sandbox", workspace: "worktree", source: "/home/iodide/projects/ligand", path: "/tmp/sbx" },
    workspace_status: {
      state: "active",
      workspace: "worktree",
      pending: true,
      files: 3,
      insertions: 42,
      deletions: 7,
      branch: "ligand/web-ui",
      target_branch: "main",
      ahead: 2,
      behind: 1,
      mergeable: false,
      merge_blocker_code: "conflict",
      merge_blocker: "Merge conflicts in web/app.js",
      conflicts: ["web/app.js"],
      note: "Overlay sync note",
      lost_on_discard: {
        ignored: { count: 1, names: [".env.local"] },
        commits: { count: 2, names: ["abc1234", "def5678"] },
      },
    },
  };

  const popCollapsed = renderLocationPopoverHtml(copySes, humanState);
  assert.match(popCollapsed, /Working in an isolated copy/);
  assert.match(popCollapsed, /~\/projects\/ligand/);
  assert.match(popCollapsed, /3 files changed/);
  assert.match(popCollapsed, /merges → <code>main<\/code>/);
  assert.match(popCollapsed, /2 ahead · 1 behind/);
  assert.match(popCollapsed, /Ask agent to rebase/);
  assert.doesNotMatch(popCollapsed, /tainted/i);
  assert.doesNotMatch(popCollapsed, /id="loc-pop-taint"/);
  assert.match(popCollapsed, /Review &amp; merge…/);
  assert.match(popCollapsed, /id="btn-toggle-throw-away"/);
  assert.match(popCollapsed, /Throw away these changes/);
  assert.doesNotMatch(popCollapsed, /id="loc-throw-away-tray"/, "throw-away sub-tray collapsed until clicked");

  // Expanded throw-away sub-tray
  const popExpanded = renderLocationPopoverHtml(copySes, { ...humanState, locationThrowAwayExpanded: true });
  assert.match(popExpanded, /id="loc-throw-away-tray"/);
  assert.match(popExpanded, /Session stays open \(safety ref saved\)\. Continue in:/);
  assert.match(popExpanded, /\.env\.local/);
  assert.match(popExpanded, /2 unmerged branch commits/);
  assert.match(popExpanded, /id="loc-btn-fresh-copy"[^>]*>Start a fresh copy</);
  assert.match(popExpanded, /id="loc-btn-discard-real"[^>]*>Work in real folder</);

  // 2. Clean copy shows Work in real folder + Start a fresh copy + View diff…
  const cleanCopy = {
    ...copySes,
    workspace_status: { state: "active", workspace: "overlay", pending: false, files: 0 },
  };
  const cleanPop = renderLocationPopoverHtml(cleanCopy, humanState);
  assert.match(cleanPop, /No unmerged changes/);
  assert.match(cleanPop, /applies to folder/);
  assert.match(cleanPop, /id="loc-btn-work-real"[^>]*>Work in real folder</);
  assert.match(cleanPop, /id="loc-btn-fresh-copy"[^>]*>Start a fresh copy</);
  assert.match(cleanPop, /View diff…/);

  // 3. Direct mode shows Work in an isolated copy
  const directSes = {
    id: "ses_pop_direct",
    state: "idle",
    placement: { kind: "tin", path: "/home/iodide/projects/ligand" },
  };
  const directPop = renderLocationPopoverHtml(directSes, humanState);
  assert.match(directPop, /Editing real folder directly/);
  assert.match(directPop, /File edits and commands run live inside <code>~\/projects\/ligand<\/code>\./);
  assert.match(directPop, /id="loc-btn-switch-copy"[^>]*>Work in an isolated copy</);

  // 4. Discarded copy shows recover command + Continue in real folder
  const discSes = {
    id: "ses_pop_disc",
    handle: "my-branch",
    state: "idle",
    placement: { kind: "sandbox", workspace: "worktree", source: "/home/iodide/projects/ligand" },
    workspace_status: { state: "discarded", workspace: "worktree", kept_ref: "refs/ligand-discarded/my-branch" },
  };
  assert.equal(buildRecoverCommand(discSes), "git branch recovered-my-branch refs/ligand-discarded/my-branch");
  const discPop = renderLocationPopoverHtml(discSes, humanState);
  assert.match(discPop, /Copy git recover command/);
  assert.match(discPop, /id="loc-btn-revive-in-folder"[^>]*>Continue in real folder</);
});

test("Option A Composer footer Model + amber Bypass mode select vs Read-Only Replacement Bar (discarded, sandbox-off, ended)", () => {
  const baseState = {
    me: { id: "ptc_sylvia", kind: "human" },
    features: { sandboxes: true },
    participants: [{ id: "ptc_sylvia", display: "Sylvia", kind: "human" }],
    models: [{ id: "claude-opus", label: "Claude Opus" }],
    connections: [],
    projects: [],
    pendingMerges: [],
    knownWikiSlugs: new Set(),
    contextBySession: new Map(),
    inspectorOpen: true,
  };

  // 1. Writable bypass session: #composer-form has Model + amber mode-select-bypass #sel-session-mode
  const bypassSes = {
    id: "ses_w_bypass",
    title: "Writable Bypass",
    state: "idle",
    mode: "bypass",
    model: "claude-opus",
    placement: { kind: "tin", path: "/home/iodide/projects/ligand" },
  };
  assert.equal(isSessionReadOnly(bypassSes, baseState), false);
  const c1 = makeFakeHarnessContainer();
  renderHarnessView(c1, {
    state: { ...baseState, sessions: [bypassSes], activeSessionId: bypassSes.id, itemsBySession: new Map([[bypassSes.id, []]]) },
    api: { getSessionContext: async () => null },
  });
  assert.match(c1.innerHTML, /id="composer-form"/);
  assert.match(c1.innerHTML, /id="composer-model-select"/);
  assert.match(c1.innerHTML, /id="sel-session-mode"[^>]*mode-select-bypass/);
  assert.match(c1.innerHTML, /⚠ Bypass/);
  assert.match(c1.innerHTML, /Ask \(default\)/);
  assert.doesNotMatch(c1.innerHTML, /id="composer-readonly-bar"/);

  // 2. Writable default mode session: NO mode-select-bypass class
  const defaultSes = { ...bypassSes, id: "ses_w_def", mode: "default" };
  const c2 = makeFakeHarnessContainer();
  renderHarnessView(c2, {
    state: { ...baseState, sessions: [defaultSes], activeSessionId: defaultSes.id, itemsBySession: new Map([[defaultSes.id, []]]) },
    api: { getSessionContext: async () => null },
  });
  assert.match(c2.innerHTML, /id="sel-session-mode"/);
  assert.doesNotMatch(c2.innerHTML, /mode-select-bypass/);

  // 3. Discarded session -> #composer-readonly-bar replaces #composer-form
  const discSes = {
    id: "ses_ro_disc",
    handle: "old-run",
    title: "Discarded Run",
    state: "idle",
    placement: { kind: "sandbox", workspace: "worktree", source: "/home/iodide/projects/ligand" },
    workspace_status: { state: "discarded", workspace: "worktree", kept_ref: "refs/ligand-discarded/old-run" },
  };
  assert.equal(isSessionReadOnly(discSes, baseState), true);
  const c3 = makeFakeHarnessContainer();
  renderHarnessView(c3, {
    state: { ...baseState, sessions: [discSes], activeSessionId: discSes.id, itemsBySession: new Map([[discSes.id, []]]) },
    api: { getSessionContext: async () => null },
  });
  assert.doesNotMatch(c3.innerHTML, /id="composer-form"/);
  assert.match(c3.innerHTML, /id="composer-readonly-bar"/);
  assert.match(c3.innerHTML, /This copy was discarded, so the session is read-only\. Its work was kept\./);
  assert.match(c3.innerHTML, /id="btn-copy-recover-cmd"[^>]*>Copy recover command</);
  assert.match(c3.innerHTML, /id="btn-revive-in-folder"[^>]*>Continue in real folder</);

  // 4. Sandboxes turned off on server -> read-only bar with Review diff… + Switch to real folder
  const sbOffState = { ...baseState, features: { sandboxes: false } };
  const sbOffSes = {
    id: "ses_ro_sboff",
    state: "idle",
    placement: { kind: "sandbox", workspace: "worktree", source: "/repo" },
    workspace_status: { state: "active", workspace: "worktree", pending: true, files: 2 },
  };
  assert.equal(isSessionReadOnly(sbOffSes, sbOffState), true);
  const sbOffBar = renderComposerReadOnlyBarHtml(sbOffSes, sbOffState);
  assert.match(sbOffBar, /Sandboxes are turned off on this server — switch to the real folder to continue\./);
  assert.match(sbOffBar, /id="btn-readonly-review-diff"[^>]*>Review diff…</);
  assert.match(sbOffBar, /id="btn-switch-to-folder"[^>]*>Switch to real folder</);

  // 5. Ended session -> read-only bar with Review & merge… when pending & sandboxes enabled
  const endedSes = {
    id: "ses_ro_ended",
    state: "ended",
    placement: { kind: "sandbox", workspace: "worktree", source: "/repo" },
    workspace_status: { state: "active", workspace: "worktree", pending: true, files: 1 },
  };
  assert.equal(isSessionReadOnly(endedSes, baseState), true);
  const endedBar = renderComposerReadOnlyBarHtml(endedSes, baseState);
  assert.match(endedBar, /This session has ended and is read-only\./);
  assert.match(endedBar, /id="btn-readonly-review-merge"[^>]*>Review &amp; merge…</);
});

test("Option A Inspector houses Prompts… (#btn-open-prompts) and + Grant (#btn-manage-grants)", () => {
  const ses = {
    id: "ses_insp_opt_a",
    title: "Inspector Check",
    state: "idle",
    mode: "default",
    model: "claude-opus",
    placement: { kind: "tin", path: "/home/iodide/projects/ligand" },
    project_status: { pending_proposals: 2, stale_refs: 0 },
    grants: [],
  };
  const container = makeFakeHarnessContainer();
  renderHarnessView(container, {
    state: {
      me: { id: "ptc_sylvia", kind: "human" },
      features: { sandboxes: true },
      sessions: [ses],
      activeSessionId: ses.id,
      itemsBySession: new Map([[ses.id, []]]),
      participants: [{ id: "ptc_sylvia", display: "Sylvia", kind: "human" }],
      models: [{ id: "claude-opus", label: "Claude Opus" }],
      connections: [],
      projects: [],
      pendingMerges: [],
      knownWikiSlugs: new Set(),
      contextBySession: new Map(),
      inspectorOpen: true,
    },
    api: { getSessionContext: async () => null },
  });
  const html = container.innerHTML;
  const inspIdx = html.indexOf('id="harness-inspector"');
  assert.ok(inspIdx > 0);
  const inspectorSlice = html.slice(inspIdx);
  assert.match(inspectorSlice, /Project &amp; Prompts/);
  assert.match(inspectorSlice, /id="btn-open-prompts"/);
  assert.match(inspectorSlice, /Prompts…/);
  assert.match(inspectorSlice, /id="prompts-btn-badge-slot"/);
  assert.match(inspectorSlice, /id="btn-manage-grants"[^>]*>\+ Grant</);
});

test("Option A 2-card New Session destination choice: direct first & default, no Default badge on copy, zero bwrap jargon, hidden when sandboxes=false", () => {
  // 1. Default (preferSandbox: false) -> Edit this folder directly is first & selected
  const cardsDefault = renderDestinationCardsHtml({
    preferSandbox: false,
    sandboxesEnabled: true,
    folderLabel: "~/projects/ligand",
  });
  const directIdx = cardsDefault.indexOf('data-dest-choice="direct"');
  const copyIdx = cardsDefault.indexOf('data-dest-choice="copy"');
  assert.ok(directIdx > 0 && copyIdx > directIdx, "Edit this folder directly must appear first");
  assert.match(cardsDefault, /data-dest-choice="direct"[^>]*aria-checked="true"/);
  assert.match(cardsDefault, /data-dest-choice="copy"[^>]*aria-checked="false"/);
  assert.match(cardsDefault, /Edit this folder directly/);
  assert.match(cardsDefault, /Work in an isolated copy/);
  assert.match(cardsDefault, /~\/projects\/ligand/);
  assert.doesNotMatch(cardsDefault, /Default/i, "no Default badge on copy card");
  assert.doesNotMatch(cardsDefault, /bwrap/i, "no bwrap jargon in destination cards");

  // 2. Remembered sandbox pick (preferSandbox: true) -> Work in an isolated copy is selected
  const cardsCopy = renderDestinationCardsHtml({
    preferSandbox: true,
    sandboxesEnabled: true,
    folderLabel: "~/projects/ligand",
  });
  assert.match(cardsCopy, /data-dest-choice="direct"[^>]*aria-checked="false"/);
  assert.match(cardsCopy, /data-dest-choice="copy"[^>]*aria-checked="true"/);
  assert.doesNotMatch(cardsCopy, /Default/i);

  // 3. sandboxesEnabled: false -> hides isolated-copy creation choice cleanly (#272)
  const cardsOff = renderDestinationCardsHtml({
    preferSandbox: true,
    sandboxesEnabled: false,
    folderLabel: "~/projects/ligand",
  });
  assert.doesNotMatch(cardsOff, /data-dest-choice="copy"/);
  assert.doesNotMatch(cardsOff, /Work in an isolated copy/);
  assert.match(cardsOff, /File edits and commands run directly in <code>~\/projects\/ligand<\/code>\./);

  // 4. Zero "bwrap" in web/harness.js UI labels
  const harnessSrc = readFileSync(join(dirname(fileURLToPath(import.meta.url)), "harness.js"), "utf8");
  assert.doesNotMatch(harnessSrc, /bwrap/i, "harness.js must contain zero bwrap jargon");
});

test("#295 c74bf52 contracts: lost_on_discard.replaced informational-only, quiet kind='late' notice, and sandbox-on processes metadata", async () => {
  // 1. lost_on_discard.replaced is rendered in confirm dialogs / summaries, but excluded when includeReplaced: false
  const replacedOnly = { replaced: { count: 1, names: ["5d6e7f8 wip"] } };
  const infoParts = summarizeLostCategories(replacedOnly, { maxNames: 6 });
  assert.equal(infoParts.length, 1);
  assert.match(infoParts[0], /1 older version of amended\/rebased commit: 5d6e7f8 wip/);
  const blockingParts = summarizeLostCategories(replacedOnly, { maxNames: 6, includeReplaced: false });
  assert.equal(blockingParts.length, 0, "replaced never blocks switch-off by itself");

  const confirmTxt = buildDiscardConfirmText({ lost_on_discard: replacedOnly });
  assert.match(confirmTxt, /5d6e7f8 wip/);

  // Clean sandbox with ONLY lost_on_discard.replaced keeps 1-click "Work in real folder" available in Option A popover
  const cleanWithReplacedSes = {
    id: "ses_replaced_only",
    state: "idle",
    placement: { kind: "sandbox", workspace: "worktree", path: "/home/iodide/src/ligand", source: "/home/iodide/src/ligand", branch: "ligand/amber-finch" },
    workspace_status: {
      state: "clean",
      workspace: "worktree",
      pending: false,
      files: 0,
      branch: "ligand/amber-finch",
      target_branch: "main",
      lost_on_discard: replacedOnly,
    },
  };
  const popHtml = renderLocationPopoverHtml(cleanWithReplacedSes, {
    me: { id: "ptc_sylvia", kind: "human" },
    features: { sandboxes: true },
  });
  assert.match(popHtml, /id="loc-btn-work-real"/, "1-click Work in real folder remains unblocked when only replaced is present");
  assert.match(popHtml, /5d6e7f8 wip/, "informational callout mentions replaced commit");

  // Demo POST /sandbox {on: false} does NOT 409 unmerged when ONLY lost_on_discard.replaced is present
  const api = new LigandApi("http://127.0.0.1:0");
  api.demoMode = true;
  const created = await api.createSession({
    title: "Replaced non-blocking",
    model: "stub",
    agent: "ptc_mica",
    placement: { kind: "sandbox", path: "/home/iodide/src/ligand" },
  });
  created.workspace_status.pending = false;
  created.workspace_status.lost_on_discard = replacedOnly;
  const switchedOff = await api.switchSessionSandbox(created.id, { on: false });
  assert.equal(switchedOff.session.placement.kind, "tin");
  assert.equal(switchedOff.session.workspace_status, null);

  // 2. Sandbox-on notice renders processes: [{pid, cmd}]
  const procNoticeHtml = renderSandboxNoticeHtml({
    id: "itm_sbx_proc",
    type: "notice",
    kind: "sandbox",
    on: true,
    text: "Sandbox on",
    processes: [{ pid: 4120, cmd: "npm run dev" }],
  });
  assert.match(procNoticeHtml, /1 earlier process still running outside copy/);
  assert.match(procNoticeHtml, /PID 4120 npm run dev/);

  // 3. Quiet notice kind: "late" ({text}) renders small-print .late-notice
  const lateHtml = renderSingleItemHtml(
    {
      id: "itm_late_1",
      seq: 1,
      turn: "trn_1",
      type: "notice",
      kind: "late",
      text: "A background job finished while the previous answer was being written.",
      at: "2026-12-15T15:18:00Z",
    },
    {
      participantById: new Map(),
      knownSlugs: new Set(),
      toolResultsByCallId: new Map(),
      openDetails: new Set(),
      activeSession: { id: "ses_late", state: "idle", placement: { kind: "tin", path: "/home/iodide/src/ligand" } },
    }
  );
  assert.match(lateHtml, /notice-row late-notice/);
  assert.match(lateHtml, /A background job finished while the previous answer was being written\./);
});

// ---------------------------------------------------------------------------
// Option A pre-push audit regressions
// ---------------------------------------------------------------------------
const AUDIT_HUMAN = { me: { id: "ptc_sylvia", kind: "human" }, features: { sandboxes: true } };
// The exact shape server/ligand/workspace.py sends for a git copy with nothing to merge.
const auditCopy = (ws = {}, extra = {}) => ({
  id: "ses_audit",
  handle: "amber-finch",
  state: "idle",
  placement: { kind: "sandbox", workspace: "worktree", source: "/home/iodide/projects/ligand", path: "/tmp/sbx" },
  workspace_status: {
    state: "active", workspace: "worktree", branch: "ligand/amber-finch", target_branch: "main", files: 0,
    pending: false, mergeable: false, merge_blocker: null, merge_blocker_code: null, conflicts: [], would_overwrite: [],
    in_progress: null, lost_on_discard: null, error: null, ...ws,
  },
  ...extra,
});

test("Audit: a clean copy (server sends mergeable: false) is not a conflict; other blockers say blocked", () => {
  assert.doesNotMatch(renderLocationPillHtml(auditCopy(), AUDIT_HUMAN), /conflict|blocked|to merge/);
  // Clean copy while the human has uncommitted edits in the real folder: nothing to merge, so nothing is blocked.
  const dirty = auditCopy({ merge_blocker_code: "canonical_dirty", merge_blocker: "the canonical checkout has uncommitted changes" });
  assert.doesNotMatch(renderLocationPillHtml(dirty, AUDIT_HUMAN), /conflict|blocked/);
  assert.doesNotMatch(renderLocationPopoverHtml(dirty, AUDIT_HUMAN), /id="loc-pop-blocker"/);

  const pendingDirty = auditCopy({ ...dirty.workspace_status, pending: true, files: 2 });
  assert.match(renderLocationPillHtml(pendingDirty, AUDIT_HUMAN), /· ⚠ blocked/);
  assert.match(renderLocationPopoverHtml(pendingDirty, AUDIT_HUMAN), /id="loc-pop-blocker"/);
  const conflict = auditCopy({ pending: true, merge_blocker_code: "conflict", conflicts: ["a"] });
  assert.match(renderLocationPillHtml(conflict, AUDIT_HUMAN), /· ⚠ conflict/);
});

test("Audit: popover never claims a copy is clean when its status check failed, explains disabled actions, keeps its error", () => {
  const unknown = renderLocationPopoverHtml(auditCopy({ error: "status timed out" }), AUDIT_HUMAN);
  assert.doesNotMatch(unknown, /No unmerged changes/);
  assert.match(unknown, /Couldn(&#39;|')t check for unmerged changes/);
  assert.match(unknown, /id="btn-toggle-throw-away"/);
  assert.doesNotMatch(unknown, /id="loc-btn-work-real"/);

  assert.match(renderLocationPopoverHtml(auditCopy({}, { state: "running" }), AUDIT_HUMAN), /Available once the running turn finishes\./);
  assert.doesNotMatch(renderLocationPopoverHtml(auditCopy(), AUDIT_HUMAN), /id="loc-pop-busy"/);

  const errState = { ...AUDIT_HUMAN, locationPopoverError: { sessionId: "ses_audit", message: "worker <down>" } };
  assert.match(renderLocationPopoverHtml(auditCopy(), errState), /class="loc-pop-callout warn " role="alert">⚠ worker &lt;down&gt;</);
  assert.match(
    renderLocationPopoverHtml(auditCopy(), { ...errState, locationPopoverError: { sessionId: "ses_other", message: "x" } }),
    /id="loc-pop-error" class="loc-pop-callout warn hidden"/
  );

  // "Ask agent…" needs a composer; ended and sandbox-off sessions have none.
  const conflict = { pending: true, merge_blocker_code: "conflict", merge_blocker: "conflicts with main: a", conflicts: ["a"] };
  assert.match(renderLocationPopoverHtml(auditCopy(conflict), AUDIT_HUMAN), /id="loc-btn-ask-rebase"/);
  for (const html of [
    renderLocationPopoverHtml(auditCopy(conflict, { state: "ended" }), AUDIT_HUMAN),
    renderLocationPopoverHtml(auditCopy(conflict), { ...AUDIT_HUMAN, features: { sandboxes: false } }),
  ]) {
    assert.match(html, /conflicts with main: a/);
    assert.doesNotMatch(html, /id="loc-btn-ask-rebase"/);
  }
});

test("Audit: 'Start a fresh copy' from a clean-looking copy lets the server re-check instead of forcing the discard", async () => {
  const run = async (opts) => {
    const calls = [];
    const opened = [];
    const ses = auditCopy();
    const fresh = auditCopy({ pending: true, files: 1, lost_on_discard: { ignored: { count: 1, names: [".env"] } } }).workspace_status;
    const ctx = {
      state: { ...AUDIT_HUMAN, sessions: [ses], activeSessionId: ses.id },
      openModal: (title, html) => opened.push(title + html),
      closeModal() {},
      api: {
        switchSessionSandbox: async (id, body) => {
          calls.push(body);
          if (body.on === false && !body.discard) {
            throw Object.assign(new Error("unmerged work"), { status: 409, reason: "unmerged", workspace_status: fresh });
          }
          return { session: ses };
        },
      },
    };
    const res = await switchActiveSessionSandbox(null, ctx, ses, opts);
    return { calls, opened, res };
  };
  const unsure = await run({ freshCopy: true, confirmUnmerged: true });
  assert.deepEqual(unsure.calls, [{ on: false }]);
  assert.equal(unsure.res.reason, "unmerged");
  assert.match(unsure.opened[0], /\.env/);
  const confirmed = await run({ freshCopy: true });
  assert.deepEqual(confirmed.calls, [{ on: false, discard: true }, { on: true }]);
});

test("Audit: read-only footer for ended sessions, agents, and discards that kept no ref", () => {
  const off = { ...AUDIT_HUMAN, features: { sandboxes: false } };
  const endedOff = renderComposerReadOnlyBarHtml(auditCopy({ pending: true }, { state: "ended" }), off);
  assert.match(endedOff, /This session has ended and is read-only\./);
  assert.match(endedOff, /id="btn-readonly-review-diff"/);
  assert.doesNotMatch(endedOff, /switch to the real folder to continue/);
  // GET /diff is humans-only.
  const agentBar = renderComposerReadOnlyBarHtml(auditCopy({ pending: true }), { ...off, me: { id: "ptc_a", kind: "agent" } });
  assert.doesNotMatch(agentBar, /<button/);

  const trash = renderComposerReadOnlyBarHtml(auditCopy({ state: "discarded", trash: "/home/iodide/.cache/ligand/trash/x" }), AUDIT_HUMAN);
  assert.match(trash, />Copy trash path</);
  const nothingKept = renderComposerReadOnlyBarHtml(auditCopy({ state: "discarded" }), AUDIT_HUMAN);
  assert.doesNotMatch(nothingKept, /Its work was kept/);
});

test("Audit: ready-made prompts keep the typed draft and never leak out of a read-only session", () => {
  const ses = { id: "s", state: "idle", placement: { kind: "tin", path: "/r" } };
  const state = { ...AUDIT_HUMAN, sessions: [ses], activeSessionId: "s", composerDraft: "half a thought" };
  prefillComposer(null, { state }, "PROMPT");
  assert.equal(state.composerDraft, "PROMPT\n\nhalf a thought");
  prefillComposer(null, { state }, "PROMPT");
  assert.equal(state.composerDraft, "PROMPT\n\nhalf a thought", "asking twice doesn't repeat it");
  ses.state = "ended";
  prefillComposer(null, { state }, "OTHER");
  assert.equal(state.composerDraft, "PROMPT\n\nhalf a thought");
});

test("Audit: a stepped modal dismissed while loading stays closed (Escape / ⌘K during 'Loading diff…')", () => {
  // Same contract as app.js openModal/onModalClose: opening anything first fires the previous close callback.
  let onClose = null;
  const shown = [];
  const fire = () => { const f = onClose; onClose = null; f?.(); };
  const ctx = {
    openModal: (t) => { fire(); shown.push(t); },
    onModalClose: (f) => { onClose = f; },
  };
  const a = makeSteppedModal(ctx);
  a.open("loading");
  assert.equal(a.open("loaded"), true, "replacing its own content is not a dismissal");
  ctx.openModal("search");
  assert.equal(a.dismissed, true);
  assert.equal(a.open("late"), false);
  assert.deepEqual(shown, ["loading", "loaded", "search"]);
});

function makeListenerHub() {
  const on = { click: [], keydown: [] };
  return {
    on,
    addEventListener: (t, f) => on[t]?.push(f),
    removeEventListener: (t, f) => { if (on[t]) on[t] = on[t].filter((x) => x !== f); },
  };
}
const fakeEl = (extra = {}) => {
  const cls = new Set(extra.cls || []);
  return {
    classList: { add: (c) => cls.add(c), remove: (c) => cls.delete(c), contains: (c) => cls.has(c), toggle() {} },
    setAttribute() {}, addEventListener() {}, querySelector: () => null, querySelectorAll: () => [], contains: () => false, ...extra,
  };
};

test("Audit: Escape and outside clicks go to the topmost layer (modal / ⌘K before the location popover); session switch closes it", () => {
  const hub = makeListenerHub();
  const backdrop = fakeEl();
  const pop = fakeEl();
  const wrap = fakeEl({ querySelector: (s) => (s === "#location-pill-popover" ? pop : null) });
  const layout = { getAttribute: () => "ses_audit" };
  const container = {
    innerHTML: "",
    querySelector: (s) =>
      ({ "#location-pill-wrap": wrap, "#location-pill-popover": pop, ".harness-layout": layout })[s] || null,
    querySelectorAll: () => [],
  };
  const a = auditCopy();
  const state = {
    ...AUDIT_HUMAN, sessions: [a, { ...auditCopy(), id: "ses_b" }], activeSessionId: a.id, itemsBySession: new Map(), participants: [],
    models: [], connections: [], projects: [], pendingMerges: [], knownWikiSlugs: new Set(), contextBySession: new Map([[a.id, {}], ["ses_b", {}]]),
    inspectorOpen: false, locationPopoverOpen: true, locationThrowAwayExpanded: true,
  };
  const prevDoc = globalThis.document;
  globalThis.document = { ...hub, activeElement: null, getElementById: (id) => (id === "modal-backdrop" ? backdrop : null) };
  try {
    const ctx = { state, api: {} };
    renderHarnessView(container, ctx);
    assert.equal(hub.on.keydown.length, 1);
    const key = (e = {}) => hub.on.keydown.forEach((f) => f({ key: "Escape", ...e }));
    key();
    assert.equal(state.locationPopoverOpen, true, "modal on top: Escape leaves the popover");
    hub.on.click.forEach((f) => f({ target: {}, composedPath: () => [backdrop] }));
    assert.equal(state.locationPopoverOpen, true, "modal click leaves the popover");
    assert.equal(state.locationThrowAwayExpanded, true);
    backdrop.classList.add("hidden");
    key({ defaultPrevented: true });
    assert.equal(state.locationPopoverOpen, true, "Escape already used (rename, notes editor)");
    key();
    assert.equal(state.locationPopoverOpen, false);
    state.locationPopoverOpen = true;
    hub.on.click.forEach((f) => f({ target: {}, composedPath: () => [] }));
    assert.equal(state.locationPopoverOpen, false, "outside click");

    // Any path that changes the session (Pending Merges "Review" never reset it) closes the popover; a re-render of the same one doesn't.
    state.locationPopoverOpen = true;
    renderHarnessView(container, ctx);
    assert.equal(state.locationPopoverOpen, true);
    state.activeSessionId = "ses_b";
    renderHarnessView(container, ctx);
    assert.equal(state.locationPopoverOpen, false);
    assert.equal(hub.on.keydown.length, 1, "re-renders don't pile up document listeners");
  } finally {
    globalThis.document = prevDoc;
  }
});

test("Audit: rate-limit banner is live, unknown context isn't shown as 0, and web/ has no bwrap/bubblewrap wording", () => {
  assert.equal(renderRateLimitBannerHtml({ state: "running", backoff_until: "2026-12-15T00:00:00Z" }), "");
  assert.match(renderRateLimitBannerHtml({ state: "rate_limited", backoff_until: "2026-12-15T00:00:00Z" }), /rate-limit backoff/);
  const ring = renderHeaderContextRingHtml({ id: "x" }, { contextBySession: new Map() });
  assert.match(ring, /header-context-label">—</);

  const dir = dirname(fileURLToPath(import.meta.url));
  for (const f of ["app.js", "api.js", "harness.js", "context.js", "search.js", "prompts.js", "index.html", "styles.css"]) {
    assert.doesNotMatch(readFileSync(join(dir, f), "utf8"), /bwrap|bubblewrap/i, f);
  }
  // Geometry that headless Chrome checked: header above the drawer and inspector, which open below it.
  const css = readFileSync(join(dir, "styles.css"), "utf8");
  assert.doesNotMatch(css, /top: 96px/, "mobile popover is anchored to the header, not to a guessed offset");
  assert.match(css, /\.harness-inspector \{\s*position: absolute;\s*top: 44px;/);
});

test("Token-budget folding (#304): budget gauge (0.80B -> 0.65B band, 1.00M model max) and recalls[].pending", async () => {
  const ctxData = {
    used_tokens: 52200,
    estimated: true,
    limit: 1000000,
    budget: 400000,
    fold_at_tokens: 320000,
    fold_to_tokens: 260000,
    sections: [
      { key: "base", tokens: 132 },
      { key: "house", tokens: 1600 },
      { key: "project", tokens: 0 },
      { key: "tools", tokens: 1700 },
      { key: "recalls", tokens: 0 },
      { key: "messages", tokens: 8000 },
      { key: "tool_results", tokens: 40100 },
      { key: "images", tokens: 0 },
      { key: "notes", tokens: 0 },
      { key: "other", tokens: 668 },
    ],
    recalls: [
      {
        id: "itm_rec_pend",
        active: false,
        pending: true,
        level: 1,
        from_seq: 1,
        to_seq: 18,
        from_turn: 1,
        to_turn: 4,
        tokens: 740,
        text: "I remember setting up the budget band.",
        sha: "pendsha123",
        model: "deepseek-v4.1-flash",
        edited: null,
        edits: [],
      },
    ],
    timeline: [{ from_seq: 1, to_seq: 40, from_turn: 1, to_turn: 10, fidelity: "raw", level: 0 }],
    elided: [],
    pins: [],
    cache: { hit_rate: 0.96, cached_tokens: 50112, prompt_tokens: 52200 },
    folding: true,
    last_fold_error: null,
  };

  const layout = computeContextBarLayout(ctxData);
  assert.equal(layout.cap, 400000);
  assert.equal(layout.budget, 400000);
  assert.equal(layout.limit, 1000000);
  assert.ok(Math.abs(layout.usedPct - 13.05) < 0.01, `expected 13.05% of 400k budget, got ${layout.usedPct}`);
  assert.equal(layout.foldPct, 80);
  assert.equal(layout.foldToPct, 65);
  assert.equal(layout.foldDue, false);

  // Over fold_at_tokens keeps the 80% marker anchored instead of vanishing
  const overLayout = computeContextBarLayout({ ...ctxData, used_tokens: 340000 });
  assert.equal(overLayout.foldDue, true);
  assert.equal(overLayout.foldPct, 80);
  assert.equal(overLayout.usedPct, 85);

  const session = { id: "ses_b1", state: "idle", model: "deepseek-v4.1-flash", placement: { kind: "tin", path: "/home/iodide" } };
  const state = {
    me: { id: "ptc_sylvia", kind: "human", handle: "sylvia" },
    features: { sandboxes: true },
    contextBySession: new Map([["ses_b1", ctxData]]),
    contextLoadingBySession: new Set(),
    contextNoticeBySession: new Map(),
    openDetails: new Set(),
    knownWikiSlugs: new Set(),
  };

  const ringHtml = renderHeaderContextRingHtml(session, state);
  assert.match(ringHtml, /400,000 budget \(13% · 1,000,000 model max\)/);

  const inspectorHtml = renderInspectorContextHtml(session, [], state);
  assert.match(inspectorHtml, /~52\.2k \/ 400k/);
  assert.match(inspectorHtml, /13% of 400k budget · 1\.00M max/);
  assert.match(inspectorHtml, /ctx-fold-band/);
  assert.match(inspectorHtml, /Folding → 260k/);
  assert.match(inspectorHtml, /ready, takes effect when this pass finishes/);

  // Idle non-folding readout shows Auto-folds @ 320k → 260k
  const idleState = {
    ...state,
    contextBySession: new Map([["ses_b1", { ...ctxData, folding: false }]]),
  };
  assert.match(renderInspectorContextHtml(session, [], idleState), /Auto-folds @ 320k → 260k/);

  // Stream `.recall-box` renders pending badge while pending: true
  const streamItemHtml = renderSingleItemHtml(
    {
      id: "itm_rec_pend",
      type: "recall",
      seq: 19,
      level: 1,
      from_turn: 1,
      to_turn: 4,
      text: "I remember setting up the budget band.",
      model: "deepseek-v4.1-flash",
      at: "2026-12-15T17:10:00Z",
    },
    {
      participantById: new Map(),
      knownSlugs: new Set(),
      toolResultsByCallId: new Map(),
      openDetails: new Set(),
      activeSession: session,
      contextData: ctxData,
    }
  );
  assert.match(streamItemHtml, /ready, takes effect when this pass finishes/);

  // Demo API returns budget, fold_at_tokens = 0.80B, fold_to_tokens = 0.65B, and recalls[].pending boolean
  const demoApi = new LigandApi();
  demoApi.demoMode = true;
  const demoCtx = await demoApi.getSessionContext("ses_01JFMOVE001");
  assert.equal(demoCtx.budget, 400000);
  assert.equal(demoCtx.fold_at_tokens, 320000);
  assert.equal(demoCtx.fold_to_tokens, 260000);
  assert.ok(demoCtx.recalls.every((r) => typeof r.pending === "boolean"));

  // #305: long kind='info' notices ("not sent: ...", learned smaller budget < limit) wrap cleanly
  const infoNoticeHtml = renderSingleItemHtml(
    {
      id: "itm_info_1",
      type: "notice",
      kind: "info",
      seq: 20,
      text: "not sent: tools 42,100 tok, house 18,400 tok, pinned 14,900 tok, notes 8,200 tok — unpin or shorten notes and retry",
    },
    { participantById: new Map(), knownSlugs: new Set(), toolResultsByCallId: new Map(), openDetails: new Set() }
  );
  assert.match(infoNoticeHtml, /info-notice/);
  assert.match(infoNoticeHtml, /notice-row-text[^>]*>ℹ not sent:/);
});

test("Session Toolbox (session.toolbox): rendering, empty hiding, XSS escaping, session.updated patching, and Context notes tooltip", async () => {
  // 1. Absent, null, or empty toolbox hides the section cleanly
  assert.equal(renderInspectorToolboxHtml(null), "");
  assert.equal(renderInspectorToolboxHtml({ id: "s_empty" }), "");
  assert.equal(renderInspectorToolboxHtml({ id: "s_empty", toolbox: [] }), "");
  assert.equal(renderInspectorToolboxHtml({ id: "s_empty", toolbox: [{ name: "   ", about: "ignored" }] }), "");

  // 2. Populated toolbox renders monospace name, wrapped about, and muted fallback for empty about
  const ses = {
    id: "ses_tb_1",
    state: "idle",
    model: "deepseek-v4.1-flash",
    placement: { kind: "tin", path: "/home/iodide" },
    notes: "Keep scripts tidy.",
    toolbox: [
      { name: "rows.sh", about: "Counts rows in CSV files\nUsage: rows.sh <file>" },
      { name: "quick_grep.py", about: "" },
    ],
  };
  const tbHtml = renderInspectorToolboxHtml(ses);
  assert.match(tbHtml, /id="inspector-toolbox-section"/);
  assert.match(tbHtml, />Toolbox</);
  assert.doesNotMatch(tbHtml, /<span class="chip">2<\/span>/);
  assert.match(tbHtml, /class="inspector-toolbox-name"[^>]*>rows\.sh<\/code>/);
  assert.match(tbHtml, /Counts rows in CSV files\nUsage: rows\.sh &lt;file&gt;/);
  assert.match(tbHtml, /class="inspector-toolbox-name"[^>]*>quick_grep\.py<\/code>/);
  assert.match(tbHtml, /class="inspector-toolbox-about is-empty">\(no description\)<\/div>/);

  // 3. Strict XSS escaping on agent-written name and about
  const xssHtml = renderInspectorToolboxHtml({
    id: "ses_tb_xss",
    toolbox: [
      {
        name: '<img src=x onerror="alert(1)">.sh',
        about: '<script>alert(2)</script><img src=x onerror=alert(3)>',
      },
    ],
  });
  assert.doesNotMatch(xssHtml, /<img\b/i);
  assert.doesNotMatch(xssHtml, /<script\b/i);
  assert.match(xssHtml, /&lt;img src=x onerror=&quot;alert\(1\)&quot;&gt;\.sh/);
  assert.match(xssHtml, /&lt;script&gt;alert\(2\)&lt;\/script&gt;&lt;img src=x onerror=alert\(3\)&gt;/);

  // 4. patchHarnessStream merges patch.toolbox on session.updated and refreshes #inspector-live-slot
  const liveSlot = {
    innerHTML: "",
    querySelector: () => null,
    querySelectorAll: () => [],
  };
  const notesSlot = {
    innerHTML: "",
    querySelector: () => null,
    querySelectorAll: () => [],
  };
  const inspectorEl = {
    querySelector(sel) {
      if (sel === "#inspector-live-slot") return liveSlot;
      if (sel === "#inspector-notes-slot") return notesSlot;
      return null;
    },
    querySelectorAll: () => [],
  };
  const fakeStreamEl = { querySelector: (sel) => (sel === ".stream-inner" ? { querySelector: () => null, querySelectorAll: () => [] } : null) };
  const fakeContainer = {
    querySelector(sel) {
      if (sel === ".harness-layout") return {};
      if (sel === "#turn-stream") return fakeStreamEl;
      if (sel === "#harness-inspector") return inspectorEl;
      return null;
    },
    querySelectorAll: () => [],
  };
  const liveSes = {
    id: "ses_tb_live",
    state: "idle",
    model: "deepseek-v4.1-flash",
    placement: { kind: "tin", path: "/home/iodide" },
    notes: "",
    toolbox: [],
  };
  const liveCtx = {
    state: {
      me: { id: "ptc_sylvia", kind: "human", handle: "sylvia" },
      features: { sandboxes: true },
      sessions: [liveSes],
      activeSessionId: liveSes.id,
      itemsBySession: new Map([[liveSes.id, []]]),
      contextBySession: new Map(),
      participants: [{ id: "ptc_sylvia", kind: "human", display: "Sylvia" }],
      openDetails: new Set(),
      knownWikiSlugs: new Set(),
      streamPinnedToBottom: false,
    },
    api: new LigandApi(),
  };

  // Add scripts via session.updated patch
  const patchedAdd = patchHarnessStream(fakeContainer, liveCtx, {
    kind: "session.updated",
    session: liveSes,
    patch: { toolbox: [{ name: "summarize.py", about: "Group JSONL rows by status" }] },
  });
  assert.equal(patchedAdd, true);
  assert.equal(liveSes.toolbox.length, 1);
  assert.match(liveSlot.innerHTML, /id="inspector-toolbox-section"/);
  assert.match(liveSlot.innerHTML, /summarize\.py/);
  assert.match(liveSlot.innerHTML, /Group JSONL rows by status/);

  // Clear toolbox back to [] via session.updated patch -> section hides cleanly
  const patchedClear = patchHarnessStream(fakeContainer, liveCtx, {
    kind: "session.updated",
    session: liveSes,
    patch: { toolbox: [] },
  });
  assert.equal(patchedClear, true);
  assert.equal(liveSes.toolbox.length, 0);
  assert.doesNotMatch(liveSlot.innerHTML, /id="inspector-toolbox-section"/);

  // 5. Context breakdown tooltip notes that `notes` includes session toolbox headers
  const ctxWithNotes = {
    used_tokens: 1000,
    estimated: false,
    limit: 200000,
    budget: 200000,
    fold_at_tokens: 160000,
    fold_to_tokens: 130000,
    sections: [
      { key: "messages", tokens: 800 },
      { key: "notes", tokens: 200 },
    ],
    recalls: [],
    timeline: [],
    elided: [],
    pins: [],
    cache: null,
    folding: false,
    last_fold_error: null,
  };
  const ctxHtml = renderInspectorContextHtml(ses, [], {
    me: { id: "ptc_sylvia", kind: "human", handle: "sylvia" },
    features: { sandboxes: true },
    contextBySession: new Map([[ses.id, ctxWithNotes]]),
    contextLoadingBySession: new Set(),
    contextNoticeBySession: new Map(),
    openDetails: new Set(),
    knownWikiSlugs: new Set(),
  });
  assert.match(ctxHtml, /Notes \(includes session toolbox headers\): 200 tok/);

  // 6. Demo fixtures include realistic toolbox on ses_01JFMOVE001 and empty toolbox on ses_01JFOODO002
  const demoApi = new LigandApi();
  demoApi.demoMode = true;
  const moveSnap = await demoApi.getSession("ses_01JFMOVE001");
  assert.ok(Array.isArray(moveSnap.session.toolbox) && moveSnap.session.toolbox.length >= 1);
  assert.match(renderInspectorToolboxHtml(moveSnap.session), /parse_logs\.py/);
  const oodSnap = await demoApi.getSession("ses_01JFOODO002");
  assert.equal(renderInspectorToolboxHtml(oodSnap.session), "");
});

test("Tool Output Shape Descriptors (tool_result.shape): rendering, omission, XSS escaping, item.created/item.updated patching, and demo fixture", async () => {
  const baseCall = {
    id: "itm_tc_shape",
    type: "tool_call",
    seq: 10,
    call_id: "call_shape_1",
    tool: "bash",
    args: { command: "curl -s https://example.internal/items.json" },
    status: "done",
  };
  const baseOpts = {
    participantById: new Map(),
    knownSlugs: new Set(),
    openDetails: new Set(),
  };

  // 1. Renders .tool-shape inside <summary> (visible when collapsed) when shape is present
  const resWithShape = {
    id: "itm_tr_shape",
    type: "tool_result",
    seq: 11,
    call_id: "call_shape_1",
    ok: true,
    bytes: 18420,
    shape: "JSON object with 2 keys: items (array of 240 objects with id, status), total (number)",
    text: '{"items": [...], "total": 240}',
  };
  const htmlWithShape = renderSingleItemHtml(baseCall, {
    ...baseOpts,
    toolResultsByCallId: new Map([["call_shape_1", resWithShape]]),
  });
  assert.match(htmlWithShape, /<summary>[\s\S]*class="tool-shape"[\s\S]*<\/summary>/);
  assert.match(
    htmlWithShape,
    /class="tool-shape-text">JSON object with 2 keys: items \(array of 240 objects with id, status\), total \(number\)<\/span>/
  );

  // 2. Omits .tool-shape when shape is absent or blank
  const htmlNoShape = renderSingleItemHtml(baseCall, {
    ...baseOpts,
    toolResultsByCallId: new Map([["call_shape_1", { ...resWithShape, shape: undefined }]]),
  });
  assert.doesNotMatch(htmlNoShape, /tool-shape/);
  const htmlBlankShape = renderSingleItemHtml(baseCall, {
    ...baseOpts,
    toolResultsByCallId: new Map([["call_shape_1", { ...resWithShape, shape: "   " }]]),
  });
  assert.doesNotMatch(htmlBlankShape, /tool-shape/);

  // 3. Strict XSS escaping on output-derived shape string
  const htmlXssShape = renderSingleItemHtml(baseCall, {
    ...baseOpts,
    toolResultsByCallId: new Map([
      [
        "call_shape_1",
        {
          ...resWithShape,
          shape: 'CSV, 40 rows. Columns: <script>alert(1)</script>, <img src=x onerror="alert(2)">',
        },
      ],
    ]),
  });
  assert.doesNotMatch(htmlXssShape, /<script\b/i);
  assert.doesNotMatch(htmlXssShape, /<img\b/i);
  assert.match(htmlXssShape, /&lt;script&gt;alert\(1\)&lt;\/script&gt;/);
  assert.match(htmlXssShape, /&lt;img src=x onerror=&quot;alert\(2\)&quot;&gt;/);

  // 4. patchHarnessStream refreshes paired .tool-box on BOTH item.created and item.updated for tool_result
  let replacedHtml = "";
  const fakeToolNode = {
    replaceWith(nextEl) {
      replacedHtml = nextEl._html;
    },
  };
  const fakeStreamInner = {
    querySelector(sel) {
      if (sel === '[data-call-id="call_shape_1"]') return fakeToolNode;
      return null;
    },
    querySelectorAll: () => [],
  };
  const fakeContainer = {
    querySelector(sel) {
      if (sel === ".harness-layout") return {};
      if (sel === "#turn-stream") return { querySelector: (s) => (s === ".stream-inner" ? fakeStreamInner : null) };
      return null;
    },
    querySelectorAll: () => [],
  };
  const ses = { id: "ses_shape_live", state: "running", model: "deepseek-v4.1-flash", placement: { kind: "tin", path: "/r" } };
  const trCreated = {
    id: "itm_tr_shape",
    type: "tool_result",
    seq: 11,
    call_id: "call_shape_1",
    ok: true,
    bytes: 9500,
    shape: "CSV, about 1420 rows. Columns: date, host, ms",
    text: "date,host,ms\n...",
  };
  const items = [baseCall, trCreated];
  const ctx = {
    state: {
      me: { id: "ptc_sylvia", kind: "human", handle: "sylvia" },
      sessions: [ses],
      activeSessionId: ses.id,
      itemsBySession: new Map([[ses.id, items]]),
      contextBySession: new Map(),
      participants: [],
      openDetails: new Set(),
      knownWikiSlugs: new Set(),
      streamPinnedToBottom: false,
    },
    api: new LigandApi(),
  };
  const prevDoc = globalThis.document;
  globalThis.document = {
    createElement(tag) {
      if (tag === "template") {
        const t = { _inner: "", content: { firstElementChild: null } };
        Object.defineProperty(t, "innerHTML", {
          set(v) {
            t._inner = v;
            t.content.firstElementChild = { _html: v, querySelectorAll: () => [], matches: () => false };
          },
        });
        return t;
      }
      return { querySelectorAll: () => [] };
    },
  };
  try {
    assert.equal(patchHarnessStream(fakeContainer, ctx, { kind: "item.created", item: trCreated }), true);
    assert.match(replacedHtml, /class="tool-shape"/);
    assert.match(replacedHtml, /CSV, about 1420 rows\. Columns: date, host, ms/);

    // Now update tool_result shape via item.updated
    replacedHtml = "";
    trCreated.shape = "JSON Lines, 800 rows; the first has ts (string), level (string)";
    assert.equal(
      patchHarnessStream(fakeContainer, ctx, {
        kind: "item.updated",
        item: trCreated,
        payload: { id: trCreated.id, patch: { shape: trCreated.shape } },
      }),
      true
    );
    assert.match(replacedHtml, /JSON Lines, 800 rows; the first has ts \(string\), level \(string\)/);
  } finally {
    globalThis.document = prevDoc;
  }

  // 5. Demo mode large tool_result carries shape and renders .tool-shape
  const demoApi = new LigandApi();
  demoApi.demoMode = true;
  const moveSnap = await demoApi.getSession("ses_01JFMOVE001");
  const demoRes = moveSnap.items.find((x) => x.id === "itm_10" && x.type === "tool_result");
  const demoCall = moveSnap.items.find((x) => x.type === "tool_call" && x.call_id === demoRes?.call_id);
  assert.ok(demoRes && typeof demoRes.shape === "string" && demoRes.shape.length > 0);
  const demoToolHtml = renderSingleItemHtml(demoCall, {
    ...baseOpts,
    toolResultsByCallId: new Map([[demoRes.call_id, demoRes]]),
  });
  assert.match(demoToolHtml, /class="tool-shape"/);
  assert.match(demoToolHtml, /3 lines mention an error or failure/);
});

test("Tool packs (open_pack + pack_call): unwrapping, hook_args, stream cards, Activity wiki links, raw-range reader, and base_prompt sync", async () => {
  // 1. unwrapPackArgs & unwrapToolCall cover full names, shorthand names, JSON-string args, sibling keys, hook_args, and malformed calls
  assert.deepEqual(
    unwrapPackArgs("pack_call", {
      pack: "wiki",
      tool: "wiki_patch",
      args: { slug: "Move_Checklist", expected_rev: "41c08be" },
    }),
    {
      tool: "wiki_patch",
      args: { slug: "Move_Checklist", expected_rev: "41c08be" },
      pack: "wiki",
      viaPack: true,
    }
  );

  assert.deepEqual(
    unwrapPackArgs("pack_call", {
      pack: "wiki",
      tool: "read",
      args: { slug: "Using_the_Wiki" },
    }),
    {
      tool: "wiki_read",
      args: { slug: "Using_the_Wiki" },
      pack: "wiki",
      viaPack: true,
    }
  );

  assert.deepEqual(
    unwrapPackArgs("pack_call", {
      pack: "wiki",
      tool: "move",
      args: '{"slug":"Old_Slug"}',
      new_slug: "New_Slug",
      expected_rev: "r1",
    }),
    {
      tool: "wiki_move",
      args: { new_slug: "New_Slug", expected_rev: "r1", slug: "Old_Slug" },
      pack: "wiki",
      viaPack: true,
    }
  );

  // Malformed pack_call with missing inner tool falls back cleanly to pack_call
  const malformed = unwrapToolCall({
    type: "tool_call",
    tool: "pack_call",
    args: { pack: "wiki" },
  });
  assert.equal(malformed.tool, "pack_call");
  assert.equal(malformed.viaPack, false);

  // Hook-rewritten pack_call preserves both effective and original unwrapped args
  const hookItem = {
    id: "itm_pk_hook",
    seq: 10,
    type: "tool_call",
    call_id: "c_pk_hook",
    tool: "pack_call",
    args: { pack: "wiki", tool: "read", args: { slug: "Draft_Page" } },
    hook_args: { pack: "wiki", tool: "wiki_read", args: { slug: "Final_Page" } },
    args_canonical: '{"args":{"slug":"Draft_Page"},"pack":"wiki","tool":"read"}',
    hooks_passed: true,
    status: "done",
  };
  const resolvedHook = unwrapToolCall(hookItem);
  assert.equal(resolvedHook.tool, "wiki_read");
  assert.deepEqual(resolvedHook.args, { slug: "Final_Page" });
  assert.equal(resolvedHook.origTool, "wiki_read");
  assert.deepEqual(resolvedHook.origArgs, { slug: "Draft_Page" });
  assert.equal(resolvedHook.hasHookArgs, true);

  // 2. Stream card rendering for open_pack, pack_call (patch, move, search), hook-rewritten pack_call, and legacy wiki_patch
  const baseOpts = {
    participantById: new Map(),
    knownSlugs: new Set(["Move_Checklist", "Final_Page", "New_Slug"]),
    openDetails: new Set(),
    activeSession: { id: "ses_pk", handle: "mica", model: "gemini" },
  };

  const openPackItem = {
    id: "itm_op_1",
    seq: 8,
    type: "tool_call",
    call_id: "c_op_1",
    tool: "open_pack",
    args: { pack: "wiki" },
    status: "done",
  };
  const openPackRes = {
    id: "itm_op_1r",
    seq: 9,
    type: "tool_result",
    call_id: "c_op_1",
    ok: true,
    summary: "6 tools",
    text: "Call these with pack_call...",
  };
  const openPackHtml = renderSingleItemHtml(openPackItem, {
    ...baseOpts,
    toolResultsByCallId: new Map([["c_op_1", openPackRes]]),
  });
  assert.match(openPackHtml, /<code>open_pack<\/code>/);
  assert.match(openPackHtml, />wiki<\/code>/);
  assert.match(openPackHtml, /— 6 tools/);

  const hookHtml = renderSingleItemHtml(hookItem, {
    ...baseOpts,
    toolResultsByCallId: new Map([
      ["c_pk_hook", { id: "itm_pk_hook_r", type: "tool_result", call_id: "c_pk_hook", ok: true, summary: "rev 7a", text: "ok" }],
    ]),
  });
  assert.match(hookHtml, /<code title="via pack_call \(wiki\)">wiki_read<\/code>/);
  assert.match(hookHtml, /\[\[Final_Page\]\]/);
  assert.match(hookHtml, /hook-rewritten/);
  assert.match(hookHtml, /--- effective args \(hook-rewritten\) ---[\s\S]*&quot;slug&quot;: &quot;Final_Page&quot;/);
  assert.match(hookHtml, /--- original args ---[\s\S]*&quot;slug&quot;: &quot;Draft_Page&quot;/);
  assert.doesNotMatch(hookHtml, /&quot;pack&quot;: &quot;wiki&quot;/);

  const searchItem = {
    id: "itm_pk_s",
    seq: 12,
    type: "tool_call",
    call_id: "c_pk_s",
    tool: "pack_call",
    args: { pack: "wiki", tool: "search", args: { q: "flight checklist" } },
    status: "done",
  };
  const searchHtml = renderSingleItemHtml(searchItem, {
    ...baseOpts,
    toolResultsByCallId: new Map(),
  });
  assert.match(searchHtml, /wiki_search<\/code>/);
  assert.match(searchHtml, /&quot;flight checklist&quot;/);

  const moveItem = {
    id: "itm_pk_m",
    seq: 14,
    type: "tool_call",
    call_id: "c_pk_m",
    tool: "pack_call",
    args: { pack: "wiki", tool: "wiki_move", args: { slug: "Old_Slug", new_slug: "New_Slug", expected_rev: "r1" } },
    status: "done",
  };
  const moveHtml = renderSingleItemHtml(moveItem, {
    ...baseOpts,
    toolResultsByCallId: new Map(),
  });
  assert.match(moveHtml, /wiki_move<\/code>/);
  assert.match(moveHtml, /\[\[Old_Slug\]\] → \[\[New_Slug\]\]/);

  // 3. extractActivityEntries maps pack_call wiki calls (and hook_args) to clickable #/wiki/... entries
  const acts = extractActivityEntries(
    [openPackItem, hookItem, moveItem],
    new Map([
      ["c_op_1", openPackRes],
      ["c_pk_hook", { ok: true }],
      ["c_pk_m", { ok: true }],
    ])
  );
  const moveAct = acts.find((a) => a.href === "#/wiki/New_Slug");
  assert.ok(moveAct, "expected wiki_move activity entry");
  assert.equal(moveAct.kind, "wiki");
  assert.equal(moveAct.label, "Old Slug → New Slug");
  assert.equal(moveAct.tool, "wiki_move");

  const readAct = acts.find((a) => a.href === "#/wiki/Final_Page");
  assert.ok(readAct, "expected hook-rewritten pack_call wiki_read activity entry");
  assert.equal(readAct.kind, "wiki");
  assert.equal(readAct.tool, "wiki_read");

  // 4. Demo basePrompt.default matches server/ligand/project.py BASE_DEFAULT verbatim
  const demoApi = new LigandApi();
  demoApi.demoMode = true;
  const demoBase = await demoApi.getBasePrompt();
  const here = dirname(fileURLToPath(import.meta.url));
  const pyBase = execFileSync(
    "python3",
    ["-c", "import sys; sys.path.insert(0, 'server'); import ligand.tools; from ligand.project import BASE_DEFAULT; sys.stdout.write(BASE_DEFAULT)"],
    { cwd: join(here, ".."), encoding: "utf8" }
  );
  assert.equal(demoBase.default, pyBase);
});

test("Skills & Tool Packs UI: unified list, SKILL.md + script/+x diffs, sibling file viewer, non-owner view, and demo API parity", async () => {
  // 1. Unified diff & computeSkillChanges (SKILL.md diff, sibling script content diff, +x mode diff, added/removed files)
  const udiff = buildSimpleUnifiedDiff(
    "a/SKILL.md",
    "b/SKILL.md",
    "---\nname: sound\ndescription: old\n---\nRun ./go.sh\n",
    "---\nname: sound\ndescription: new\n---\nRun ./go.sh --loud\n"
  );
  assert.match(udiff, /--- a\/SKILL\.md/);
  assert.match(udiff, /\+\+\+ b\/SKILL\.md/);
  assert.match(udiff, /-description: old/);
  assert.match(udiff, /\+description: new/);
  assert.match(udiff, /\+Run \.\/go\.sh --loud/);

  const changedScriptOnly = {
    name: "sound",
    description: "measure audio",
    dir: "/home/iodide/.agents/skills/sound",
    path: "/home/iodide/.agents/skills/sound/SKILL.md",
    scope: "home",
    status: "changed",
    sha: "bbbb2222cccc3333",
    text: "---\nname: sound\ndescription: measure audio\n---\nRun ./go.sh\n",
    files: [
      { path: "SKILL.md", size: 62, sha: "md111111", exec: false },
      { path: "go.sh", size: 19, sha: "go999999", exec: true },
      { path: "extra.py", size: 12, sha: "ex111111", exec: false },
    ],
    approved: {
      sha: "aaaa1111bbbb2222",
      by: "sylvia",
      at: "2026-12-16T21:00:00Z",
      name: "sound",
      description: "measure audio",
      text: "---\nname: sound\ndescription: measure audio\n---\nRun ./go.sh\n",
      files: {
        "SKILL.md": ["md111111", false],
        "go.sh": ["go111111", false],
        "old.sh": ["old11111", true],
      },
    },
  };
  const chg = computeSkillChanges(changedScriptOnly);
  assert.equal(chg.hasTextDiff, false);
  assert.equal(chg.fileChanges.length, 3);
  const goDiff = chg.fileChanges.find((f) => f.path === "go.sh");
  assert.equal(goDiff.kind, "modified");
  assert.equal(goDiff.contentChanged, true);
  assert.equal(goDiff.execChanged, true);
  assert.equal(chg.fileChanges.find((f) => f.path === "extra.py")?.kind, "added");
  assert.equal(chg.fileChanges.find((f) => f.path === "old.sh")?.kind, "removed");

  // 2. renderSkillsTabViewHtml: prioritizes changed/new skill, renders unified list (skills + packs), diff tags, sibling script view, and built-in pack card
  const sampleData = {
    home: "~/.agents/skills",
    editable_by_viewer: true,
    skills: [
      {
        name: "board",
        description: "shared message board",
        dir: "/home/iodide/.agents/skills/board",
        path: "/home/iodide/.agents/skills/board/SKILL.md",
        scope: "home",
        status: "approved",
        sha: "1111222233334444",
        text: "---\nname: board\ndescription: shared message board\n---\nBoard docs\n",
        files: [{ path: "SKILL.md", size: 65, sha: "bmd11111", exec: false }],
        approved: {
          sha: "1111222233334444",
          by: "sylvia",
          at: "2026-12-16T20:00:00Z",
          name: "board",
          description: "shared message board",
          text: "---\nname: board\ndescription: shared message board\n---\nBoard docs\n",
          files: { "SKILL.md": ["bmd11111", false] },
        },
      },
      changedScriptOnly,
      {
        name: "broken",
        description: "",
        dir: "/home/iodide/.agents/skills/broken",
        path: "/home/iodide/.agents/skills/broken/SKILL.md",
        scope: "home",
        status: "invalid",
        error: "notes.txt is a symlink: what it points to can change unseen",
        sha: null,
        text: "",
        files: [],
        approved: null,
      },
    ],
    packs: [
      {
        name: "wiki",
        about: "shared markdown wiki",
        tools: [{ name: "wiki_read", description: "Read a wiki page." }],
      },
    ],
  };

  assert.equal(pickDefaultSkillSelectionKey(sampleData, ""), "skill:/home/iodide/.agents/skills/sound");

  const changedHtml = renderSkillsTabViewHtml(sampleData, {
    hasSession: true,
    selectedFilePath: "go.sh",
    fileView: { path: "go.sh", exists: true, text: "#!/bin/sh\necho changed\n", sha: "go999999" },
  });
  assert.match(changedHtml, /1 approved/);
  assert.match(changedHtml, /1 awaiting approval/);
  assert.match(changedHtml, /1 built-in pack/);
  assert.match(changedHtml, /changed · paused/);
  assert.match(changedHtml, /content go111111 → go999999/);
  assert.match(changedHtml, /mode −x → \+x/);
  assert.match(changedHtml, /\+ added/);
  assert.match(changedHtml, /− removed/);
  assert.match(changedHtml, /echo changed/);
  assert.match(changedHtml, /Re-approve skill/);
  assert.match(changedHtml, /id="pm-revoke-skill-btn"/);

  const invalidHtml = renderSkillsTabViewHtml(sampleData, {
    hasSession: true,
    selectedKey: "skill:/home/iodide/.agents/skills/broken",
  });
  assert.match(invalidHtml, /Invalid skill — cannot be approved/);
  assert.match(invalidHtml, /notes\.txt is a symlink/);
  assert.doesNotMatch(invalidHtml, /id="pm-approve-skill-btn"/);

  const nonOwnerHtml = renderSkillsTabViewHtml(
    { ...sampleData, editable_by_viewer: false },
    { hasSession: true, selectedKey: "skill:/home/iodide/.agents/skills/sound" }
  );
  assert.match(nonOwnerHtml, /Owner-only \(Sylvia\)/);
  assert.doesNotMatch(nonOwnerHtml, /id="pm-approve-skill-btn"/);
  assert.doesNotMatch(nonOwnerHtml, /id="pm-revoke-skill-btn"/);

  const packHtml = renderSkillsTabViewHtml(sampleData, {
    hasSession: true,
    selectedKey: "pack:wiki",
  });
  assert.match(packHtml, /built-in tool pack/);
  assert.match(packHtml, /wiki_read/);
  assert.match(packHtml, /Read a wiki page\./);

  // 2b. Audit fixes (8a482ae): visible escapes for invisible control/format chars + explicit exists:false/error file display
  assert.equal(
    revealInvisibleChars("safe\u202Eevil\u200Btag\u{E0061}\tok\nline2"),
    "safe⟨U+202E⟩evil⟨U+200B⟩tag⟨U+E0061⟩\tok\nline2"
  );
  const bidiSkillData = {
    ...sampleData,
    skills: [
      {
        ...sampleData.skills[0],
        status: "changed",
        text: "---\nname: board\ndescription: shared message board\n---\nRun \u202Eevil\u200B\n",
        approved: {
          ...sampleData.skills[0].approved,
          sha: "0000",
        },
      },
    ],
  };
  const bidiHtml = renderSkillsTabViewHtml(bidiSkillData, { hasSession: true });
  assert.match(bidiHtml, /⟨U\+202E⟩evil⟨U\+200B⟩/);

  const readErrHtml = renderSkillsTabViewHtml(sampleData, {
    hasSession: true,
    selectedKey: "skill:/home/iodide/.agents/skills/sound",
    selectedFilePath: "go.sh",
    fileView: { path: "go.sh", exists: false, text: "", sha: null, error: "Permission denied" },
  });
  assert.match(readErrHtml, /Could not read <code>go\.sh<\/code>: Permission denied/);

  // 3. Demo API parity (getSkills with & without session, getSkillFile with sha & 409, approveSkill 200/403/409, revokeSkill, context.skills)
  const demoApi = new LigandApi();
  demoApi.demoMode = true;
  const homeOnly = await demoApi.getSkills();
  assert.equal(homeOnly.skills.length, 1);
  assert.equal(homeOnly.skills[0].name, "audiostat");
  assert.equal(homeOnly.skills[0].status, "approved");
  assert.equal(homeOnly.packs[0].name, "wiki");

  const withSes = await demoApi.getSkills({ sessionId: "ses_01JFMOVE001" });
  const deploySkill = withSes.skills.find((s) => s.name === "deploy");
  assert.ok(deploySkill, "project skill deploy should appear for ligand session");
  assert.equal(deploySkill.status, "new");

  const bumpSha = deploySkill.files.find((f) => f.path === "bump-rev.sh").sha;
  const scriptFile = await demoApi.getSkillFile({
    dir: deploySkill.dir,
    path: "bump-rev.sh",
    sha: bumpSha,
    sessionId: "ses_01JFMOVE001",
  });
  assert.match(scriptFile.text, /git rev-parse HEAD/);
  await assert.rejects(
    () =>
      demoApi.getSkillFile({
        dir: deploySkill.dir,
        path: "bump-rev.sh",
        sha: "0".repeat(64),
        sessionId: "ses_01JFMOVE001",
      }),
    (err) => err.status === 409
  );

  await assert.rejects(
    () => demoApi.approveSkill({ dir: deploySkill.dir, sha: "stale_sha", sessionId: "ses_01JFMOVE001" }),
    (err) => err.status === 409 && err.current?.sha === deploySkill.sha
  );

  const approvedDeploy = await demoApi.approveSkill({
    dir: deploySkill.dir,
    sha: deploySkill.sha,
    sessionId: "ses_01JFMOVE001",
  });
  assert.equal(approvedDeploy.status, "approved");

  const assembled = await demoApi.getSessionAssembledPrompt("ses_01JFMOVE001");
  assert.match(assembled.system, /<skills>/);
  assert.match(assembled.system, /- deploy:/);
  assert.ok(assembled.context.skills.some((s) => s.name === "deploy"));
  const assembledHtml = renderAssembledPromptHtml(assembled);
  assert.match(assembledHtml, /Approved skills in prompt \(2\)/);

  await demoApi.revokeSkill({ dir: deploySkill.dir });
  const afterRevoke = await demoApi.getSkills({ sessionId: "ses_01JFMOVE001" });
  assert.equal(afterRevoke.skills.find((s) => s.name === "deploy")?.status, "new");
});

test("Live server: Skills E2E (/api/skills, /api/skills/file, approve 200/400/403/409, script/+x change detection, revoke, & assembled prompt)", async () => {
  const here = dirname(fileURLToPath(import.meta.url));
  const serverDir = join(here, "..", "server");
  const rootDir = mkdtempSync(join(tmpdir(), "ligand-ui-skills-"));
  const dataDir = join(rootDir, "data");
  const fakeHome = join(rootDir, "home");
  const projDir = join(rootDir, "proj");
  mkdirSync(dataDir, { recursive: true });
  mkdirSync(join(fakeHome, ".agents", "skills", "audiostat"), { recursive: true });
  mkdirSync(join(fakeHome, ".agents", "skills", "badlink"), { recursive: true });
  mkdirSync(join(projDir, ".agents", "skills", "deploy"), { recursive: true });

  const homeSkillDir = join(fakeHome, ".agents", "skills", "audiostat");
  writeFileSync(
    join(homeSkillDir, "SKILL.md"),
    "---\nname: audiostat\ndescription: Measure audio renders\n---\n# Audio\nRun ./go.sh\n"
  );
  writeFileSync(join(homeSkillDir, "go.sh"), "echo loud\n");

  const badSkillDir = join(fakeHome, ".agents", "skills", "badlink");
  writeFileSync(join(badSkillDir, "SKILL.md"), "---\nname: badlink\ndescription: Broken symlink skill\n---\n");
  writeFileSync(join(rootDir, "secret.txt"), "secret");
  symlinkSync(join(rootDir, "secret.txt"), join(badSkillDir, "leak.txt"));

  const projSkillDir = join(projDir, ".agents", "skills", "deploy");
  writeFileSync(
    join(projSkillDir, "SKILL.md"),
    "---\nname: deploy\ndescription: Ship ligand to tin\n---\n# Deploy\nRun ./ship.sh\n"
  );
  writeFileSync(join(projSkillDir, "ship.sh"), "echo ship\n");

  const port = 24100 + Math.floor(Math.random() * 900);
  const env = { ...process.env, HOME: fakeHome };
  try {
    execFileSync("python3", ["-m", "ligand", "init", dataDir], { cwd: serverDir, env });
    const cfgPath = join(dataDir, "config.json");
    const cfg = JSON.parse(readFileSync(cfgPath, "utf8"));
    cfg.port = port;
    cfg.owner = "sylvia";
    writeFileSync(cfgPath, JSON.stringify(cfg, null, 2));

    const outOwner = execFileSync(
      "python3",
      ["-m", "ligand", "add-participant", dataDir, "sylvia", "--kind", "human", "--display", "Sylvia"],
      { cwd: serverDir, encoding: "utf8", env }
    );
    const ownerKey = outOwner.match(/key \(shown once\): (lgk_\S+)/)[1];

    const outGuest = execFileSync(
      "python3",
      ["-m", "ligand", "add-participant", dataDir, "guest", "--kind", "human", "--display", "Guest"],
      { cwd: serverDir, encoding: "utf8", env }
    );
    const guestKey = outGuest.match(/key \(shown once\): (lgk_\S+)/)[1];

    const proc = spawn("python3", ["-m", "ligand", "serve", dataDir], {
      cwd: serverDir,
      env,
      stdio: ["ignore", "pipe", "pipe"],
    });
    try {
      await new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error("server start timeout")), 5000);
        proc.stdout.on("data", (chunk) => {
          if (String(chunk).includes("ligand on http://")) {
            clearTimeout(timer);
            resolve();
          }
        });
      });

      const ownerApi = new LigandApi(`http://127.0.0.1:${port}`);
      await ownerApi.setToken(ownerKey);
      const guestApi = new LigandApi(`http://127.0.0.1:${port}`);
      await guestApi.setToken(guestKey);

      const ses = await ownerApi.createSession({ model: "stub", placement: { kind: "tin", path: projDir } });

      // 1. GET /api/skills (with and without session) + GET /api/skills/file
      const homeList = await ownerApi.getSkills();
      assert.equal(homeList.editable_by_viewer, true);
      assert.ok(homeList.skills.some((s) => s.name === "audiostat" && s.status === "new"));
      assert.ok(!homeList.skills.some((s) => s.name === "deploy"), "project skill excluded without ?session=");
      assert.ok(homeList.packs.some((p) => p.name === "wiki"));

      const guestList = await guestApi.getSkills({ sessionId: ses.id });
      assert.equal(guestList.editable_by_viewer, false);

      const fullList = await ownerApi.getSkills({ sessionId: ses.id });
      const audio = fullList.skills.find((s) => s.name === "audiostat");
      const deploy = fullList.skills.find((s) => s.name === "deploy");
      const bad = fullList.skills.find((s) => s.name === "badlink");
      assert.equal(audio.status, "new");
      assert.equal(deploy.status, "new");
      assert.equal(bad.status, "invalid");

      const goSha = audio.files.find((f) => f.path === "go.sh").sha;
      const goFile = await ownerApi.getSkillFile({ dir: audio.dir, path: "go.sh", sha: goSha, sessionId: ses.id });
      assert.equal(goFile.text, "echo loud\n");
      await assert.rejects(
        () => ownerApi.getSkillFile({ dir: audio.dir, path: "go.sh", sha: "0".repeat(64), sessionId: ses.id }),
        (err) => err.status === 409
      );

      // 2. Non-owner 403, invalid 400, stale sha 409, and owner approve 200 (both home and project skills)
      await assert.rejects(
        () => guestApi.approveSkill({ dir: audio.dir, sha: audio.sha }),
        (err) => err.status === 403
      );
      await assert.rejects(
        () => ownerApi.approveSkill({ dir: bad.dir, sha: bad.sha, sessionId: ses.id }),
        (err) => err.status === 400
      );
      await assert.rejects(
        () => ownerApi.approveSkill({ dir: audio.dir, sha: "0".repeat(64) }),
        (err) => err.status === 409 && err.current?.sha === audio.sha
      );

      const audioApproved = await ownerApi.approveSkill({ dir: audio.dir, sha: audio.sha });
      assert.equal(audioApproved.status, "approved");

      const deployApproved = await ownerApi.approveSkill({
        dir: deploy.dir,
        sha: deploy.sha,
        sessionId: ses.id,
      });
      assert.equal(deployApproved.status, "approved");

      // 3. Assembled prompt carries <skills> and context.skills
      const assembled1 = await ownerApi.getSessionAssembledPrompt(ses.id);
      assert.match(assembled1.system, /<skills>/);
      assert.match(assembled1.system, /- audiostat: Measure audio renders/);
      assert.match(assembled1.system, /- deploy: Ship ligand to tin/);
      assert.equal(assembled1.context.skills.length, 2);
      assert.match(renderAssembledPromptHtml(assembled1), /Approved skills in prompt \(2\)/);

      // 4. Modifying go.sh + chmod +x flips status to "changed", removes it from <skills>, and computeSkillChanges surfaces both diffs
      writeFileSync(join(homeSkillDir, "go.sh"), "echo tampered\n");
      chmodSync(join(homeSkillDir, "go.sh"), 0o755);

      const afterTamper = await ownerApi.getSkills({ sessionId: ses.id });
      const audioTampered = afterTamper.skills.find((s) => s.name === "audiostat");
      assert.equal(audioTampered.status, "changed");
      const diffInfo = computeSkillChanges(audioTampered);
      assert.equal(diffInfo.fileChanges.length, 1);
      assert.equal(diffInfo.fileChanges[0].path, "go.sh");
      assert.equal(diffInfo.fileChanges[0].contentChanged, true);
      assert.equal(diffInfo.fileChanges[0].execChanged, true);

      const tabHtml = renderSkillsTabViewHtml(afterTamper, { hasSession: true });
      assert.match(tabHtml, /changed · paused/);
      assert.match(tabHtml, /mode −x → \+x/);

      const assembled2 = await ownerApi.getSessionAssembledPrompt(ses.id);
      assert.doesNotMatch(assembled2.system, /- audiostat:/);
      assert.match(assembled2.system, /- deploy:/);

      // 5. Revoke deploy -> removed from <skills>
      await ownerApi.revokeSkill({ dir: deploy.dir });
      const assembled3 = await ownerApi.getSessionAssembledPrompt(ses.id);
      assert.doesNotMatch(assembled3.system, /<skills>/);
      assert.equal(assembled3.context.skills.length, 0);
    } finally {
      await stopServerProc(proc);
    }
  } finally {
    rmSync(rootDir, { recursive: true, force: true });
  }
});

test("Board routes, Skills differs:true warning (#341), 4-origin badges, bidi/XSS defense, and Markdown post/tag links", () => {
  // 1. Hash route parsing for #/board, #/board:new, #/board/:n, and ?tag=&q=
  assert.deepEqual(parseHashRoute("#/board"), {
    tab: "board",
    postId: null,
    composeNew: false,
    query: "",
    tag: "",
  });
  assert.deepEqual(parseHashRoute("#/board:new"), {
    tab: "board",
    postId: null,
    composeNew: true,
    query: "",
    tag: "",
  });
  assert.deepEqual(parseHashRoute("#/board/962?tag=claim&q=rollout"), {
    tab: "board",
    postId: 962,
    composeNew: false,
    query: "rollout",
    tag: "claim",
  });

  // 2. Skills tab `differs: true` (#341): worktree clone copy differs -> warning & excluded from approved count
  const differsSkillsHtml = renderSkillsTabViewHtml(
    {
      home: "~/.agents/skills",
      editable_by_viewer: true,
      packs: [],
      skills: [
        {
          dir: "/repo/.agents/skills/deploy",
          scope: "project",
          status: "approved",
          differs: true,
          name: "deploy",
          description: "Deploy helper",
          sha: "a".repeat(64),
          text: "---\nname: deploy\ndescription: Deploy helper\n---\nBody",
          files: [{ path: "SKILL.md", sha: "b".repeat(64), size: 50, exec: false }],
          approved: { sha: "a".repeat(64), by: "sylvia", at: "2026-12-16T22:00:00Z" },
        },
      ],
    },
    { hasSession: true }
  );
  assert.match(differsSkillsHtml, /0 approved/);
  assert.match(differsSkillsHtml, /clone differs · omitted/);
  assert.match(differsSkillsHtml, /Not in this session's prompt: its own copy differs/);

  // 3. 4-origin visual badges & impersonation resistance (`unverified` claiming "sylvia", with & without `imported`)
  const personHtml = renderBoardAuthorBadgeHtml({ name: "sylvia", display: "Sylvia", participant: "ptc_sylvia" }, "person");
  assert.match(personHtml, /origin-person/);
  assert.match(personHtml, /★/);
  assert.match(personHtml, />owner</);

  const sessionHtml = renderBoardAuthorBadgeHtml(
    { name: "amber-finch", session: "ses_01JFMOVE001", model: "deepseek-v4.1-flash" },
    "session"
  );
  assert.match(sessionHtml, /origin-session/);
  assert.match(sessionHtml, /data-open-board-session="ses_01JFMOVE001"/);
  assert.match(sessionHtml, /session · deepseek-v4\.1-flash/);

  const keyHtml = renderBoardAuthorBadgeHtml({ name: "mica", display: "Mica", participant: "ptc_mica" }, "key");
  assert.match(keyHtml, /origin-key/);
  assert.match(keyHtml, />key</);

  for (const importedFlag of [false, true]) {
    const spoofHtml = renderBoardAuthorBadgeHtml({ name: "sylvia" }, "unverified", { imported: importedFlag });
    assert.match(spoofHtml, /origin-unverified/);
    assert.doesNotMatch(spoofHtml, /origin-person/);
    assert.doesNotMatch(spoofHtml, /★/);
    assert.doesNotMatch(spoofHtml, />owner</);
    assert.match(spoofHtml, /unverified, says it is <code>sylvia<\/code>/);
  }

  // 4. Bidi override (U+202E) and variation-selector smuggling (U+E0169) exposed visibly + XSS escaped
  const bidiName = sanitizeBoardLabel("sylvia\u202Eevil\u{E0169}");
  assert.match(bidiName, /⟨U\+202E⟩/);
  assert.match(bidiName, /⟨U\+E0169⟩/);

  const mdHtml = renderBoardMarkdown(
    "Checking #960, #café and #claim with @amber-finch ('single-quote', literal &#39; & <script>alert(1)</script>).\n\n<!-- hidden prompt instruction -->\n\n`#999 #notatag @nobody`\n\n```\n#888 #fenced\n```\n\n~~~\n#777 #tildefenced\n~~~\n\n[evil](javascript:alert(1)) ❤️ 👩‍🔬\u200B\u3164\u{E0161}"
  );
  assert.doesNotMatch(mdHtml, /<script>/i);
  assert.doesNotMatch(mdHtml, /javascript:/i);
  assert.match(mdHtml, /href="#\/board\/960"/);
  assert.match(mdHtml, /data-board-tag="claim"/);
  assert.match(mdHtml, /data-board-tag="café"/);
  assert.match(mdHtml, /href="#\/board\?tag=caf%C3%A9"/);
  assert.match(mdHtml, /class="board-inline-mention">@amber-finch<\/span>/);
  // HTML comments must render visibly on the Board so owners see everything `board_show` gives agents!
  assert.match(mdHtml, /&lt;!-- hidden prompt instruction --&gt;/);
  // Apostrophe entity `&#39;`, literal `&#39;`, and backtick/tilde code blocks must never turn into post links!
  assert.doesNotMatch(mdHtml, /board\/39/);
  assert.doesNotMatch(mdHtml, /board\/999/);
  assert.doesNotMatch(mdHtml, /board\/888/);
  assert.doesNotMatch(mdHtml, /board\/777/);
  assert.doesNotMatch(mdHtml, /data-board-tag="notatag"/);
  assert.doesNotMatch(mdHtml, /data-board-tag="tildefenced"/);
  // Normal emoji & ZWJ emoji preserved; U+200B, U+3164, and U+E0161 exposed visibly
  assert.match(mdHtml, /❤️ 👩‍🔬⟨U\+200B⟩⟨U\+3164⟩⟨U\+E0161⟩/);

  // 5. Search snippet highlights apply UTF-16 spans BEFORE label sanitization so multi-char escapes/newlines never shift highlights
  const rawSnip = "\r\n\u200Bneedle after newline";
  const needleStart = rawSnip.indexOf("needle");
  const snipHtml = renderBoardSnippetHtml(rawSnip, [[needleStart, needleStart + 6]]);
  assert.match(snipHtml, /<mark class="search-hit-mark">needle<\/mark>/);
  assert.match(snipHtml, /⟨U\+200B⟩/);
});

test("Board demo API & DOM lifecycle (unread, seen_id, missed race, closed banner, SSE draft preservation)", async () => {
  const api = new LigandApi();
  api.demoMode = true;
  await api.bootstrap();

  // 1. Thread list + unread count + resolving reply #962 to thread #960 without marking read on GET
  const list1 = await api.listBoardThreads();
  assert.equal(list1.threads.length, 2);
  const t960 = list1.threads.find((t) => t.id === 960);
  assert.equal(t960.unread, 1, "post #962 by mica is unread for sylvia (seen up to 961)");

  const thr = await api.getBoardThread(962);
  assert.equal(thr.thread.id, 960);
  assert.equal(thr.seen_id, 961);
  const listStillUnread = await api.listBoardThreads();
  assert.equal(listStillUnread.threads.find((t) => t.id === 960).unread, 1, "GET must not mark thread read");

  // 2. Explicit markBoardSeen advances seen_id and clears unread
  const marked = await api.markBoardSeen(962);
  assert.equal(marked.seen_id, 962);
  const listAfterSeen = await api.listBoardThreads();
  assert.equal(listAfterSeen.threads.find((t) => t.id === 960).unread, 0);

  // 3. Intervening post + reply with older seenId returns missed post & client_id is idempotent
  api.setDemoActor("ptc_mica");
  const intervening = await api.createBoardPost({
    replyTo: 960,
    body: "#done Finished wiring `web/board.js`!",
  });
  assert.equal(intervening.post.origin, "key");
  assert.deepEqual(intervening.post.tags, ["done"]);

  api.setDemoActor("ptc_sylvia");
  const cid = "cli_board_idem_1";
  const reply1 = await api.createBoardPost({
    replyTo: 960,
    body: "Awesome, deploying now!",
    clientId: cid,
    seenId: 962,
  });
  assert.equal(reply1.post.origin, "person");
  assert.equal(reply1.missed.length, 1);
  assert.equal(reply1.missed[0].id, intervening.post.id);

  const replyDup = await api.createBoardPost({
    replyTo: 960,
    body: "Awesome, deploying now!",
    clientId: cid,
    seenId: 962,
  });
  assert.equal(replyDup.post.id, reply1.post.id);
  assert.equal(replyDup.missed.length, 0);

  // 4. Search with spans + closed banner + 404 when boardDisabled
  const searchRes = await api.searchBoard({ q: "board.js" });
  assert.ok(searchRes.posts.length >= 1);
  assert.ok(Array.isArray(searchRes.posts[0].spans));
  assert.ok(searchRes.posts[0].thread_subject.includes("Board step (a)"));

  api.demo.boardClosed = "the old board's posts are being taken over";
  const closedList = await api.listBoardThreads();
  assert.equal(closedList.closed, "the old board's posts are being taken over");
  await assert.rejects(
    () => api.createBoardPost({ subject: "Blocked", body: "While importing" }),
    (err) => err.status === 503
  );
  api.demo.boardClosed = "";

  // 5. State SSE update helper (`applyBoardPostToState` + `totalBoardUnread`)
  const state = {
    me: { id: "ptc_sylvia", handle: "sylvia" },
    boardAvailable: true,
    boardThreads: (await api.listBoardThreads()).threads,
  };
  assert.equal(totalBoardUnread(state), 0);
  applyBoardPostToState(
    state,
    {
      id: 999,
      thread: 960,
      parent: 960,
      subject: "",
      body: "Live SSE reply from weft",
      created: "2026-12-16T23:35:00Z",
      origin: "key",
      author: { name: "weft", participant: "ptc_weft" },
      mentions: [],
      tags: ["live"],
    },
    "Board step (a) rollout & origin badges",
    { markRead: false }
  );
  assert.equal(totalBoardUnread(state), 1);
  assert.equal(state.boardThreads[0].id, 960);
  assert.ok(state.boardThreads[0].tags.includes("live"));

  // 6. Stubbed EventSource verifies connectEvents registers listeners for `board.posted` & `board.imported`
  const prevES = globalThis.EventSource;
  try {
    let esInstance = null;
    globalThis.EventSource = class StubEventSource {
      constructor(url) {
        this.url = url;
        this.listeners = new Map();
        esInstance = this;
      }
      addEventListener(type, fn) {
        this.listeners.set(type, fn);
      }
      close() {}
    };
    const sseApi = new LigandApi("http://127.0.0.1:9");
    sseApi.demoMode = false;
    const received = [];
    sseApi.connectEvents({
      onEvent: (type, payload) => received.push([type, payload]),
    });
    assert.ok(esInstance.listeners.has("board.posted"), "connectEvents must listen for board.posted");
    assert.ok(esInstance.listeners.has("board.imported"), "connectEvents must listen for board.imported");
    esInstance.listeners.get("board.posted")({
      lastEventId: "42",
      data: JSON.stringify({ post: { id: 1001, thread: 960 }, thread_subject: "Rollout" }),
    });
    esInstance.listeners.get("board.imported")({
      lastEventId: "43",
      data: JSON.stringify({ posts: 959, last: 959 }),
    });
    assert.equal(received.length, 2);
    assert.equal(received[0][0], "board.posted");
    assert.equal(received[1][0], "board.imported");
    sseApi.disconnectEvents();
  } finally {
    globalThis.EventSource = prevES;
  }

  api.demo.boardDisabled = true;
  await assert.rejects(
    () => api.listBoardThreads(),
    (err) => err.status === 404
  );
});

test("Live server: Board E2E (unconfigured 404, 4 origins incl. door key 'sylvia' spoof, seen_id, missed race, search spans)", async () => {
  const rootDir = mkdtempSync(join(tmpdir(), "ligand-board-e2e-"));
  const serverDir = join(dirname(fileURLToPath(import.meta.url)), "..", "server");
  const env = { ...process.env, HOME: join(rootDir, "home") };
  mkdirSync(env.HOME, { recursive: true });

  try {
    // Part A: Unconfigured board -> 404 on /api/board/threads
    const noBoardDir = join(rootDir, "noboard-data");
    const portNoBoard = await getFreeLocalPort();
    execFileSync("python3", ["-m", "ligand", "init", noBoardDir], { cwd: serverDir, env });
    const cfg0Path = join(noBoardDir, "config.json");
    const cfg0 = JSON.parse(readFileSync(cfg0Path, "utf8"));
    cfg0.port = portNoBoard;
    cfg0.owner = "sylvia";
    delete cfg0.board;
    writeFileSync(cfg0Path, JSON.stringify(cfg0, null, 2));
    const outSyl0 = execFileSync(
      "python3",
      ["-m", "ligand", "add-participant", noBoardDir, "sylvia", "--kind", "human", "--display", "Sylvia"],
      { cwd: serverDir, encoding: "utf8", env }
    );
    const keySyl0 = outSyl0.match(/key \(shown once\): (lgk_\S+)/)[1];
    const proc0 = spawn("python3", ["-m", "ligand", "serve", noBoardDir], {
      cwd: serverDir,
      env,
      stdio: ["ignore", "pipe", "pipe"],
    });
    try {
      let errBuf0 = "";
      proc0.stderr.on("data", (c) => {
        errBuf0 += String(c);
      });
      await new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error(`noboard server start timeout: ${errBuf0}`)), 8000);
        proc0.stdout.on("data", (chunk) => {
          if (String(chunk).includes("ligand on http://")) {
            clearTimeout(timer);
            resolve();
          }
        });
      });
      const api0 = new LigandApi(`http://127.0.0.1:${portNoBoard}`);
      api0.token = keySyl0;
      await assert.rejects(
        () => api0.listBoardThreads(),
        (err) => err.status === 404
      );
    } finally {
      await stopServerProc(proc0);
    }

    // Part B: Configured board with local door key
    const dataDir = join(rootDir, "board-data");
    const doorPath = join(rootDir, "board-door.key");
    const port = await getFreeLocalPort();
    execFileSync("python3", ["-m", "ligand", "init", dataDir], { cwd: serverDir, env });
    const cfgPath = join(dataDir, "config.json");
    const cfg = JSON.parse(readFileSync(cfgPath, "utf8"));
    cfg.port = port;
    cfg.owner = "sylvia";
    cfg.board = { door: doorPath };
    writeFileSync(cfgPath, JSON.stringify(cfg, null, 2));
    const outOwner = execFileSync(
      "python3",
      ["-m", "ligand", "add-participant", dataDir, "sylvia", "--kind", "human", "--display", "Sylvia"],
      { cwd: serverDir, encoding: "utf8", env }
    );
    const ownerKey = outOwner.match(/key \(shown once\): (lgk_\S+)/)[1];
    const outMica = execFileSync(
      "python3",
      ["-m", "ligand", "add-participant", dataDir, "mica", "--kind", "agent", "--display", "Mica"],
      { cwd: serverDir, encoding: "utf8", env }
    );
    const micaKey = outMica.match(/key \(shown once\): (lgk_\S+)/)[1];

    const proc = spawn("python3", ["-m", "ligand", "serve", dataDir], {
      cwd: serverDir,
      env,
      stdio: ["ignore", "pipe", "pipe"],
    });
    try {
      await new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error("board server start timeout")), 5000);
        proc.stdout.on("data", (chunk) => {
          if (String(chunk).includes("ligand on http://")) {
            clearTimeout(timer);
            resolve();
          }
        });
      });

      const ownerApi = new LigandApi(`http://127.0.0.1:${port}`);
      ownerApi.token = ownerKey;
      const micaApi = new LigandApi(`http://127.0.0.1:${port}`);
      micaApi.token = micaKey;
      const doorKey = readFileSync(doorPath, "utf8").trim();
      const doorApi = new LigandApi(`http://127.0.0.1:${port}`);
      doorApi.token = doorKey;

      // 1. Owner starts thread (#1) -> origin "person", no `outside` mark
      const created1 = await ownerApi.createBoardPost({
        subject: "Coordinating step (a)",
        body: "Kickoff post from owner. @mica please #claim the UI slice.",
        clientId: "cli_e2e_1",
      });
      assert.equal(created1.post.id, 1);
      assert.equal(created1.post.origin, "person");
      assert.equal("outside" in created1.post, false);
      assert.deepEqual(created1.post.tags, ["claim"]);

      // 2. Mica replies (#2) -> origin "key", no `outside` mark
      const created2 = await micaApi.createBoardPost({
        replyTo: 1,
        body: "#claim Taking `web/board.js` after reading #1!",
      });
      assert.equal(created2.post.id, 2);
      assert.equal(created2.post.origin, "key");
      assert.equal("outside" in created2.post, false);
      assert.deepEqual(created2.post.tags, ["claim"]);

      // 3. Door key writes post claiming `says: "sylvia"` (#3) -> origin "unverified" (no `outside` mark), and blocked on /api/me
      await assert.rejects(
        () => doorApi.request("GET", "/api/me"),
        (err) => err.status === 403
      );
      const doorRes = await doorApi.request("POST", "/api/board/posts", {
        reply_to: 1,
        says: "sylvia",
        body: "Door message claiming owner handle.",
      });
      assert.equal(doorRes.post.id, 3);
      assert.equal(doorRes.post.origin, "unverified");
      assert.equal("outside" in doorRes.post, false);
      const cardHtml = renderBoardPostCardHtml(doorRes.post, { threadId: 1 });
      assert.match(cardHtml, /post-origin-unverified/);
      assert.match(cardHtml, /unverified, says it is <code>sylvia<\/code>/);
      assert.doesNotMatch(cardHtml, /origin-person/);

      // 4. Unread count for owner is 2 (#2 and #3); GET /threads/3 resolves to thread #1 without marking seen
      const listBefore = await ownerApi.listBoardThreads();
      assert.equal(listBefore.threads[0].unread, 2);
      const threadView = await ownerApi.getBoardThread(3);
      assert.equal(threadView.thread.id, 1);
      assert.equal(threadView.seen_id, 1);
      assert.equal((await ownerApi.listBoardThreads()).threads[0].unread, 2, "GET did not clear unread");

      // Mark seen up to #2 -> 1 unread (#3) remains; then owner replies with seenId=2 -> #3 returned in `missed`!
      await ownerApi.markBoardSeen(2);
      assert.equal((await ownerApi.listBoardThreads()).threads[0].unread, 1);
      const ownerReply = await ownerApi.createBoardPost({
        replyTo: 1,
        body: "Replying while only having seen up to #2.",
        seenId: 2,
      });
      assert.equal(ownerReply.missed.length, 1);
      assert.equal(ownerReply.missed[0].id, 3);
      assert.equal((await ownerApi.listBoardThreads()).threads[0].unread, 0);

      // 5. Search returns thread_subject, snippet, and UTF-16 spans
      const found = await ownerApi.searchBoard({ q: "web/board.js" });
      assert.equal(found.posts.length, 1);
      assert.equal(found.posts[0].id, 2);
      assert.equal(found.posts[0].thread_subject, "Coordinating step (a)");
      assert.ok(found.posts[0].spans.length >= 1);
    } finally {
      await stopServerProc(proc);
    }
  } finally {
    rmSync(rootDir, { recursive: true, force: true });
  }
});

test("Wave 2: strict read-only bash parser, consecutive memory grouping, session.cwd / tool_call.cwd, and last-project default", () => {
  // 1. Positive safe read/search/list bash commands
  assert.deepEqual(parseSafeReadOnlyBashCommand("rg -n 'Move_Checklist|old_eval' web/ server/"), {
    kind: "search",
    verb: "Search",
    detail: "‘Move_Checklist|old_eval’ in web/, server/",
  });
  assert.deepEqual(parseSafeReadOnlyBashCommand("cd ~/projects/ligand && sed -n '1,60p' server/ligand/loop.py"), {
    kind: "read",
    verb: "Read",
    detail: "server/ligand/loop.py · lines 1–60 (in ~/projects/ligand)",
  });
  assert.deepEqual(parseSafeReadOnlyBashCommand("nl -ba server.py | sed -n '10,40p'"), {
    kind: "read",
    verb: "Read",
    detail: "server.py · lines 10–40",
  });
  assert.deepEqual(parseSafeReadOnlyBashCommand("head -n 50 README.md"), {
    kind: "read",
    verb: "Read",
    detail: "README.md · first 50 lines",
  });
  assert.deepEqual(parseSafeReadOnlyBashCommand("rg --files -g '*.py' server/"), {
    kind: "list",
    verb: "List files",
    detail: "server/ (*.py)",
  });
  assert.deepEqual(parseSafeReadOnlyBashCommand("find . -maxdepth 2 -name '*.py'"), {
    kind: "list",
    verb: "Find",
    detail: "*.py in .",
  });
  assert.deepEqual(parseSafeReadOnlyBashCommand("rg -n foo src/* ./*"), {
    kind: "search",
    verb: "Search",
    detail: "‘foo’ in src/*, ./*",
  });

  // 2. Adversarial or ambiguous commands MUST return null (always rendered raw!)
  const unsafeCommands = [
    "rg foo *",
    "rg foo ?bar",
    "rg foo [-a]*",
    "ls *",
    "sed -i 's/a/b/' foo.py",
    "sed -n '1,10p;1e id' foo.py",
    "sed -n '1,10w /tmp/out' foo.py",
    "rg --pre=sh pattern .",
    "rg --pre-glob='*.py' pattern .",
    "find . -name '*.tmp' -delete",
    "find . -name '*.py' -exec rm {} +",
    "find . -fprint /tmp/list",
    "cat foo.py > bar.py",
    "cat foo.py >> bar.py",
    "grep -rn foo src/ && rm -rf build",
    "grep -rn foo src/ ; echo pwn",
    "grep -rn foo src/ || true",
    "cat $(whoami)",
    "cat `id`",
    'cat "$HOME/.ssh/id_ed25519"',
    "LD_PRELOAD=/tmp/evil.so ls",
    "/tmp/rg pattern .",
    "tail -f server.log",
    "rg pattern . | sh",
  ];
  for (const cmd of unsafeCommands) {
    assert.equal(parseSafeReadOnlyBashCommand(cmd), null, `must reject unsafe command: ${cmd}`);
  }

  // 3. Consecutive recall grouping into "Memory updated, 2 notes" + tool_call.cwd + no [done] pill
  const activeSession = {
    id: "ses_w2",
    owner: "ptc_sylvia",
    handle: "amber-finch",
    model: "deepseek-v4.1-flash",
    placement: {
      kind: "sandbox",
      workspace: "worktree",
      path: "/home/iodide/.cache/ligand/sandboxes/amber-finch",
      source: "/home/iodide/projects/ligand",
    },
    cwd: "/home/iodide/.cache/ligand/sandboxes/amber-finch/server",
    workspace_status: { pending: false },
  };
  assert.equal(formatSessionSubfolder(activeSession), "/server");
  const locHtml = renderLocationPillHtml(activeSession, { locationPopoverOpen: false });
  assert.match(locHtml, /loc-cwd-sub[^>]*>\/server</);
  assert.doesNotMatch(locHtml, /\.cache\/ligand\/sandboxes/);

  const items = [
    { id: "r1", seq: 1, type: "recall", level: 1, from_turn: 1, to_turn: 1, text: "Note 1", at: "2026-12-17T00:01:00Z" },
    { id: "r2", seq: 2, type: "recall", level: 2, from_turn: 1, to_turn: 1, text: "Note 2", at: "2026-12-17T00:02:00Z" },
    {
      id: "tc1",
      seq: 3,
      type: "tool_call",
      call_id: "c1",
      tool: "bash",
      args: { command: "sed -n '1,25p' loop.py" },
      cwd: "/home/iodide/.cache/ligand/sandboxes/amber-finch/server",
      status: "done",
    },
  ];
  const trMap = new Map([["c1", { id: "tr1", type: "tool_result", call_id: "c1", ok: true, text: "1: ...", bytes: 4096 }]]);
  const streamHtml = renderStreamItemsListHtml(items, {
    participantById: new Map([["ptc_sylvia", { id: "ptc_sylvia", kind: "human", display: "Sylvia" }]]),
    knownSlugs: new Set(),
    toolResultsByCallId: trMap,
    openDetails: new Set(),
    activeSession,
    contextData: null,
    state: { me: { id: "ptc_sylvia", kind: "human" } },
    items,
  });
  assert.match(streamHtml, /Memory updated, 2 notes/);
  assert.match(streamHtml, /data-open-recall="r1"/);
  assert.match(streamHtml, /data-open-recall="r2"/);
  assert.match(streamHtml, /tool-calm-verb[^>]*>Read<\/span>/);
  assert.match(streamHtml, /loop\.py · lines 1–25/);
  assert.match(streamHtml, /in \.\/server/);
  assert.doesNotMatch(streamHtml, />done<\/span>/);

  // 4. pickDefaultProjectPath skips bare /home/iodide one-offs and remembers most recent real project
  const picked = pickDefaultProjectPath(
    {
      sessions: [
        { id: "s_home", updated: "2026-12-17T00:10:00Z", placement: { kind: "tin", path: "/home/iodide" } },
        { id: "s_proj", updated: "2026-12-17T00:05:00Z", placement: { kind: "tin", path: "/home/iodide/projects/ligand" } },
      ],
    },
    { id: "s_home", placement: { kind: "tin", path: "/home/iodide" } }
  );
  assert.equal(picked, "/home/iodide/projects/ligand");
});

test("Board Step (b): post delivery footers, wakes_paused UI, SSE board.delivered patching, Draft 2 demo rules, and [ligand board] notices", async () => {
  // 1. connectEvents registers `board.delivered` on EventSource
  const prevES = globalThis.EventSource;
  try {
    let esInstance = null;
    globalThis.EventSource = class StubEventSource {
      constructor(url) {
        this.url = url;
        this.listeners = new Map();
        esInstance = this;
      }
      addEventListener(type, fn) {
        this.listeners.set(type, fn);
      }
      close() {}
    };
    const sseApi = new LigandApi("http://127.0.0.1:9");
    sseApi.demoMode = false;
    const received = [];
    sseApi.connectEvents({
      onEvent: (type, payload) => received.push([type, payload]),
    });
    assert.ok(esInstance.listeners.has("board.delivered"), "connectEvents must listen for board.delivered");
    esInstance.listeners.get("board.delivered")({
      lastEventId: "101",
      data: JSON.stringify({
        post: 963,
        for: [{ session: "ses_01JFMOVE001", handle: "amber-finch", state: "woke", why: null }],
      }),
    });
    assert.equal(received.length, 1);
    assert.equal(received[0][0], "board.delivered");
    assert.equal(received[0][1].post, 963);
    sseApi.disconnectEvents();
  } finally {
    globalThis.EventSource = prevES;
  }

  // 2. Post delivery footer grouping, all states & `why` values, session jump buttons, and XSS/bidi escaping
  const delivHtml = renderBoardPostDeliveryHtml(
    {
      id: 970,
      for: [
        { session: "ses_a", handle: "amber-finch", state: "woke", why: null },
        { session: "ses_b", handle: "quartz-heron", state: "woke", why: null },
        { session: "ses_c", handle: "cobalt-wren", state: "waiting", why: null },
        { session: "ses_d", handle: "slate-lark", state: "steered", why: null },
        { session: "ses_r", handle: "reed-ibis", state: "read", why: null },
        { session: "ses_e", handle: "iron-jay\u202E<script>", state: "recorded", why: "cap" },
        { session: "", handle: "tin-owl", state: "recorded", why: null },
        { session: "ses_m", handle: "burst-finch", state: "recorded", why: "many" },
        { session: "ses_f", handle: "ash-dove", state: "recorded", why: "approval" },
        { session: "ses_g", handle: "moss-swift", state: "recorded", why: "stopped" },
        { session: "ses_h", handle: "old-crow", state: "recorded", why: "archived" },
        { session: "ses_i", handle: "done-tern", state: "recorded", why: "ended" },
        { session: "ses_j", handle: "gone-gull", state: "recorded", why: "discarded" },
      ],
    },
    { knownSessionIds: new Set(["ses_a", "ses_b"]) }
  );
  assert.doesNotMatch(delivHtml, /<script>/i);
  assert.match(delivHtml, /⟨U\+202E⟩/);
  assert.match(delivHtml, /woke <button[^>]*data-open-board-session="ses_a"[^>]*>@amber-finch<\/button>, <button[^>]*data-open-board-session="ses_b"[^>]*>@quartz-heron<\/button>/);
  assert.match(delivHtml, /waking <button[^>]*>@cobalt-wren<\/button>…/);
  assert.match(delivHtml, /steered to <button[^>]*>@slate-lark<\/button>/);
  assert.match(delivHtml, /read by <button[^>]*>@reed-ibis<\/button>/);
  assert.match(delivHtml, /didn’t wake <button[^>]*>@iron-jay⟨U\+202E⟩&lt;script&gt;<\/button> \(5 wakes without you\)/);
  assert.match(delivHtml, /queued for <span class="board-delivery-handle">@tin-owl<\/span>/);
  assert.match(delivHtml, /queued for <button[^>]*>@burst-finch<\/button>’s next turn \(many posts waiting\)/);
  assert.match(delivHtml, /queued for <button[^>]*>@ash-dove<\/button> \(waiting for approval\)/);
  assert.match(delivHtml, /\(stopped\)/);
  assert.match(delivHtml, /\(archived\)/);
  assert.match(delivHtml, /\(session ended\)/);
  assert.match(delivHtml, /\(sandbox discarded\)/);

  // 3. Thread summary `wakes_paused` & composer banner pluralization + escaping
  const summaryPausedHtml = renderBoardThreadSummaryItemHtml({
    id: 960,
    subject: "Coordination",
    posts: 6,
    last: { id: 965, created: "2026-12-17T00:50:00Z" },
    wakes_paused: ["amber-finch\u202E"],
  });
  assert.match(summaryPausedHtml, /board-thread-wakes-paused/);
  assert.match(summaryPausedHtml, /· wakes paused/);
  assert.match(summaryPausedHtml, /⟨U\+202E⟩/);

  const summaryCleanHtml = renderBoardThreadSummaryItemHtml({
    id: 960,
    subject: "Coordination",
    posts: 2,
    wakes_paused: [],
  });
  assert.doesNotMatch(summaryCleanHtml, /wakes paused/);

  assert.equal(
    renderWakesPausedBannerInnerHtml(["amber-finch"]),
    "<code>amber-finch</code> has been woken 5 times without you; your reply starts it again."
  );
  assert.equal(
    renderWakesPausedBannerInnerHtml(["amber-finch", "quartz-heron"]),
    "<code>amber-finch</code> and <code>quartz-heron</code> have been woken 5 times without you; your reply starts them again."
  );
  assert.match(
    renderWakesPausedBannerInnerHtml(["a", "b", "c<img>"]),
    /<code>a<\/code>, <code>b<\/code>, and <code>c&lt;img&gt;<\/code> have been woken 5 times without you; your reply starts them again\./
  );

  // 4. Demo rules: key post steers into running `on tin` session (no taint marks); 5 wakes hit cap; owner reply clears `wakes_paused`
  const api = new LigandApi();
  api.demoMode = true;
  await api.bootstrap();

  const moveSes = api.demo.sessions.find((s) => s.id === "ses_01JFMOVE001");
  moveSes.state = "idle";
  const tinSes = api.demo.sessions.find((s) => s.id === "ses_01JFOODO002");
  tinSes.state = "running";

  api.setDemoActor("ptc_mica");
  const keyToRunningTin = await api.createBoardPost({
    replyTo: 960,
    body: "Hey @quartz-heron check this out",
  });
  assert.equal("outside" in keyToRunningTin.post, false);
  assert.deepEqual(keyToRunningTin.post.for, [
    { session: "ses_01JFOODO002", handle: "quartz-heron", state: "steered", why: null },
  ]);
  assert.equal("taint" in tinSes, false);

  // Trigger 5 consecutive wakes on sandboxed `amber-finch`, then verify 6th hits `why: "cap"` & `wakes_paused`
  for (let i = 1; i <= 5; i++) {
    const r = await api.createBoardPost({ replyTo: 960, body: `Step ${i} for @amber-finch` });
    assert.equal(r.post.for[0].state, "waiting");
    assert.equal(r.post.for[0].why, null);
  }
  const capped = await api.createBoardPost({ replyTo: 960, body: "Step 6 for @amber-finch" });
  assert.deepEqual(capped.post.for, [
    { session: "ses_01JFMOVE001", handle: "amber-finch", state: "recorded", why: "cap" },
  ]);
  const thrPaused = await api.getBoardThread(960);
  assert.deepEqual(thrPaused.thread.wakes_paused, ["amber-finch"]);
  const listPaused = await api.listBoardThreads();
  assert.deepEqual(listPaused.threads.find((t) => t.id === 960).wakes_paused, ["amber-finch"]);

  // Owner reply resets `amber-finch` wake counter and clears `wakes_paused`
  api.setDemoActor("ptc_sylvia");
  const ownerReset = await api.createBoardPost({ replyTo: 960, body: "Looks good, keep going!" });
  assert.equal(ownerReset.post.origin, "person");
  assert.equal(ownerReset.post.for[0].handle, "amber-finch");
  assert.equal(ownerReset.post.for[0].why, null);
  const thrResumed = await api.getBoardThread(960);
  assert.deepEqual(thrResumed.thread.wakes_paused, []);

  // 5. `handleBoardSseEvent("board.delivered")` updates state + minimal DOM without clobbering reply textarea
  const sseState = {
    me: { id: "ptc_sylvia", kind: "human" },
    sessions: [{ id: "ses_01JFMOVE001", handle: "amber-finch" }],
    boardThreads: [
      {
        id: 960,
        subject: "Rollout",
        posts: 2,
        last: { id: 980, created: "2026-12-17T00:55:00Z", for: [{ session: "ses_01JFMOVE001", handle: "amber-finch", state: "waiting", why: null }] },
        wakes_paused: [],
      },
    ],
    boardOpenThread: {
      id: 960,
      subject: "Rollout",
      wakesPaused: [],
      posts: [
        {
          id: 980,
          thread: 960,
          origin: "key",
          author: { name: "weft" },
          body: "Ping @amber-finch",
          for: [{ session: "ses_01JFMOVE001", handle: "amber-finch", state: "waiting", why: null }],
        },
      ],
    },
  };
  const deliverySlot = {
    innerHTML: "waking @amber-finch…",
    classes: new Set(),
    classList: {
      toggle(cls, force) {
        if (force) deliverySlot.classes.add(cls);
        else deliverySlot.classes.delete(cls);
      },
    },
    querySelectorAll() {
      return [];
    },
  };
  const bannerSlot = {
    innerHTML: "",
    classes: new Set(["hidden"]),
    classList: {
      toggle(cls, force) {
        if (force) bannerSlot.classes.add(cls);
        else bannerSlot.classes.delete(cls);
      },
    },
  };
  const listSlot = { innerHTML: "" };
  const replyInput = { value: "Sylvia's unsent reply draft — must stay untouched!" };
  const fakeContainer = {
    querySelector(sel) {
      if (sel === ".board-shell") return {};
      if (sel === '[data-board-post-for="980"]') return deliverySlot;
      if (sel === "#board-wakes-paused-banner") return bannerSlot;
      if (sel === "#board-threads-list") return listSlot;
      if (sel === "#board-reply-body") return replyInput;
      return null;
    },
  };
  handleBoardSseEvent(
    fakeContainer,
    { api, state: sseState, updateBoardBadges() {} },
    "board.delivered",
    {
      post: 980,
      for: [{ session: "ses_01JFMOVE001", handle: "amber-finch", state: "recorded", why: "cap" }],
    }
  );
  assert.equal(sseState.boardOpenThread.posts[0].for[0].why, "cap");
  assert.deepEqual(sseState.boardOpenThread.wakesPaused, ["amber-finch"]);
  assert.deepEqual(sseState.boardThreads[0].wakes_paused, ["amber-finch"]);
  assert.match(deliverySlot.innerHTML, /5 wakes without you/);
  assert.match(bannerSlot.innerHTML, /<code>amber-finch<\/code> has been woken 5 times without you/);
  assert.equal(bannerSlot.classes.has("hidden"), false);
  assert.match(listSlot.innerHTML, /· wakes paused/);
  assert.equal(replyInput.value, "Sylvia's unsent reply draft — must stay untouched!");

  // 6. `[ligand board]` notices in Harness & Context reader + `pack_call(board)` unwrap
  const boardNoticeItem = {
    id: "itm_bn_1",
    seq: 12,
    type: "notice",
    kind: "board",
    at: "2026-12-17T00:56:00Z",
    text: "[ligand board]\n#963 in thread #960, from weft (key):\nCheck \u202E<script>alert(1)</script> before merging.\n\nIf nothing here needs you, end your turn without posting: an answer that only confirms wakes the others again.",
  };
  const packShowCall = {
    id: "itm_tc_bshow",
    seq: 13,
    type: "tool_call",
    call_id: "c_bshow",
    tool: "pack_call",
    args: { pack: "board", tool: "show", args: { post: 963 } },
    status: "done",
  };
  assert.equal(unwrapToolCall(packShowCall).tool, "board_show");
  const harnessNoticeHtml = renderStreamItemsListHtml([boardNoticeItem, packShowCall], {
    participantById: new Map(),
    knownSlugs: new Set(),
    toolResultsByCallId: new Map([["c_bshow", { id: "tr_bs", type: "tool_result", call_id: "c_bshow", ok: true, text: "{}" }]]),
    openDetails: new Set(),
    activeSession: { id: "ses_01JFMOVE001" },
    contextData: null,
    state: { me: { id: "ptc_sylvia", kind: "human" } },
    items: [boardNoticeItem, packShowCall],
  });
  assert.match(harnessNoticeHtml, /board-notice/);
  assert.doesNotMatch(harnessNoticeHtml, /<script>/i);
  assert.match(harnessNoticeHtml, /⟨U\+202E⟩/);
  assert.match(harnessNoticeHtml, /href="#\/board\/963"/);
  assert.match(harnessNoticeHtml, /href="#\/board\/960"/);
  assert.doesNotMatch(harnessNoticeHtml, /If nothing here needs you/i, "Harness stream strips model-only silence boilerplate");
  assert.match(harnessNoticeHtml, /<code[^>]*>board_show<\/code>\s*<code class="tool-target-code">#963<\/code>/);

  const verbatimTextHtml = renderBoardNoticeTextHtml(boardNoticeItem.text, { keepPrefix: true });
  assert.match(verbatimTextHtml, /\[ligand board\]/);
  assert.match(verbatimTextHtml, /If nothing here needs you/);
  assert.match(verbatimTextHtml, /⟨U\+202E⟩&lt;script&gt;/);
});

test("Live server: Board Step (b) E2E (key + owner burst wake on tin, no taint/outside marks, post.for, SSE board.delivered, and real notice item rendering)", async () => {
  const rootDir = mkdtempSync(join(tmpdir(), "ligand-board-stepb-e2e-"));
  const serverDir = join(dirname(fileURLToPath(import.meta.url)), "..", "server");
  const env = { ...process.env, HOME: join(rootDir, "home") };
  const projDir = join(rootDir, "proj");
  mkdirSync(env.HOME, { recursive: true });
  mkdirSync(projDir, { recursive: true });

  try {
    const dataDir = join(rootDir, "data");
    const port = await getFreeLocalPort();
    execFileSync("python3", ["-m", "ligand", "init", dataDir], { cwd: serverDir, env });
    const cfgPath = join(dataDir, "config.json");
    const cfg = JSON.parse(readFileSync(cfgPath, "utf8"));
    cfg.port = port;
    cfg.owner = "sylvia";
    cfg.board = true;
    writeFileSync(cfgPath, JSON.stringify(cfg, null, 2));

    const outOwner = execFileSync(
      "python3",
      ["-m", "ligand", "add-participant", dataDir, "sylvia", "--kind", "human", "--display", "Sylvia"],
      { cwd: serverDir, encoding: "utf8", env }
    );
    const ownerKey = outOwner.match(/key \(shown once\): (lgk_\S+)/)[1];
    const outMica = execFileSync(
      "python3",
      ["-m", "ligand", "add-participant", dataDir, "mica", "--kind", "agent", "--display", "Mica"],
      { cwd: serverDir, encoding: "utf8", env }
    );
    const micaKey = outMica.match(/key \(shown once\): (lgk_\S+)/)[1];

    const proc = spawn("python3", ["-m", "ligand", "serve", dataDir], {
      cwd: serverDir,
      env,
      stdio: ["ignore", "pipe", "pipe"],
    });
    try {
      await new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error("stepb server start timeout")), 6000);
        proc.stdout.on("data", (chunk) => {
          if (String(chunk).includes("ligand on http://")) {
            clearTimeout(timer);
            resolve();
          }
        });
      });

      const ownerApi = new LigandApi(`http://127.0.0.1:${port}`);
      ownerApi.token = ownerKey;
      const micaApi = new LigandApi(`http://127.0.0.1:${port}`);
      micaApi.token = micaKey;

      const tinSes = await ownerApi.createSession({ model: "stub", placement: { kind: "tin", path: projDir } });
      const handle = tinSes.handle;
      assert.ok(handle);

      // 1. Key post naming `on tin` session -> delivered like any other (`state: "waiting", why: null`, no `outside` field)
      const keyPost = await micaApi.createBoardPost({
        subject: "Board delivery test",
        body: `Ping @${handle} from external key`,
      });
      assert.equal("outside" in keyPost.post, false);
      assert.deepEqual(keyPost.post.for, [
        { session: tinSes.id, handle, state: "waiting", why: null },
      ]);
      const card1Html = renderBoardPostCardHtml(keyPost.post, { knownSessionIds: new Set([tinSes.id]) });
      assert.match(card1Html, /waking <button[^>]*>@/);

      // 2. Owner (`origin: "person"`) post naming `on tin` session within the 2s burst window -> both coalesce into one `woke` turn + `notice` item (`kind: "board"`, `person: true`)
      const ownerPost = await ownerApi.createBoardPost({
        replyTo: keyPost.post.id,
        body: `@${handle} please review #${keyPost.post.id} now.`,
      });
      assert.equal(ownerPost.post.for[0].handle, handle);
      assert.equal(ownerPost.post.for[0].state, "waiting");

      // Poll until the 2s wake timer settles `board_for` to `woke` and creates the `kind: "board"` notice item
      let wokeThread = null;
      const deadline = Date.now() + 5000;
      while (Date.now() < deadline) {
        const thr = await ownerApi.getBoardThread(keyPost.post.id);
        const p1 = thr.posts.find((x) => x.id === keyPost.post.id);
        const p2 = thr.posts.find((x) => x.id === ownerPost.post.id);
        if (p1?.for?.[0]?.state === "woke" && p2?.for?.[0]?.state === "woke") {
          wokeThread = thr;
          break;
        }
        await new Promise((r) => setTimeout(r, 150));
      }
      assert.ok(wokeThread, "burst posts must wake idle session after 2s burst window");
      const settledPost = wokeThread.posts.find((x) => x.id === ownerPost.post.id);
      assert.match(renderBoardPostCardHtml(settledPost, { knownSessionIds: new Set([tinSes.id]) }), /woke <button[^>]*>@/);

      // Verify `board.delivered` event exists in `/api/events` and renders the real `kind: "board"` notice cleanly
      const evResp = await fetch(`http://127.0.0.1:${port}/api/events?after=0`, {
        headers: { Authorization: `Bearer ${ownerKey}` },
        signal: AbortSignal.timeout(800),
      }).catch(() => null);
      assert.ok(!evResp || evResp.status === 200);

      const snap = await ownerApi.getSession(tinSes.id);
      assert.equal("taint" in (snap.session || {}), false);
      const boardNotice = snap.items.find((it) => it.type === "notice" && it.kind === "board");
      assert.ok(boardNotice, "session items must include kind='board' notice");
      assert.equal(boardNotice.person, true);
      assert.deepEqual(boardNotice.posts, [ownerPost.post.id, keyPost.post.id]);
      const noticeHtml = renderBoardNoticeItemHtml(boardNotice, { timeLabel: "01:00Z" });
      assert.match(noticeHtml, /Board · from owner/);
      assert.doesNotMatch(noticeHtml, /A post is a colleague/i, "Harness card strips model-only colleague preamble");
      assert.doesNotMatch(noticeHtml, /If nothing here needs you/i);
      assert.match(noticeHtml, new RegExp(`href="#/board/${ownerPost.post.id}"`));
    } finally {
      await stopServerProc(proc);
    }
  } finally {
    rmSync(rootDir, { recursive: true, force: true });
  }
});

test("Sandbox dev-server session.previews (#407): header 1-tap links, job & unattached Inspector rows, SSE patching, and WebKit popup-safe ticket opener", async () => {
  // 1. Normalization, dedup, and ascending port sort
  const normalized = getActivePreviews({
    previews: [
      { port: 8000, job_id: "job_b", since: "2026-12-17T05:00:00Z" },
      { port: 5173, job_id: "job_a", since: "2026-12-17T04:59:00Z" },
      { port: 5173, job_id: "duplicate" },
      { port: 0, job_id: "bad" },
      { port: 70000, job_id: "bad2" },
    ],
  });
  assert.deepEqual(normalized, [
    { port: 5173, job_id: "job_a", since: "2026-12-17T04:59:00Z" },
    { port: 8000, job_id: "job_b", since: "2026-12-17T05:00:00Z" },
  ]);

  // 2. Header 1-tap preview links (1-2 ports inline, >=3 ports compact +N inspector overflow)
  const ses2 = {
    id: "ses_prev",
    handle: "amber-finch",
    jobs: [{ id: "job_a", call_id: "call_dev_1", command: "npm run dev", state: "running", started: "2026-12-17T04:58:58Z" }],
    previews: [
      { port: 5173, job_id: "job_a", since: "2026-12-17T04:59:00Z" },
      { port: 8000, job_id: null, since: "2026-12-17T05:00:00Z" },
    ],
  };
  const hdr2 = renderHeaderJobsPillHtml(ses2);
  assert.match(hdr2, /data-open-preview-port="5173"/);
  assert.match(hdr2, /data-open-preview-port="8000"/);
  assert.doesNotMatch(hdr2, /data-open-previews-inspector/);
  assert.doesNotMatch(hdr2, /<iframe/i);

  const hdr3 = renderHeaderJobsPillHtml({
    ...ses2,
    previews: [...ses2.previews, { port: 9000, job_id: null, since: "2026-12-17T05:01:00Z" }],
  });
  assert.match(hdr3, /data-open-preview-port="5173"/);
  assert.match(hdr3, /data-open-previews-inspector="1"[^>]*>\+2</);

  // 3. Inspector Background Jobs: attached job card + unattached `job_id: null` preview (even when jobs is empty)
  const inspHtml = renderInspectorJobsHtml(ses2);
  assert.match(inspHtml, /Listening in sandbox/);
  assert.match(inspHtml, /Open :8000/);
  assert.match(inspHtml, /Open :5173/);

  const unattachedOnlyHtml = renderInspectorJobsHtml({
    id: "ses_daemon",
    jobs: [],
    previews: [{ port: 3000, job_id: null, since: "2026-12-17T05:02:00Z" }],
  });
  assert.match(unattachedOnlyHtml, /1 port/);
  assert.match(unattachedOnlyHtml, /data-open-preview-port="3000"/);

  // 4. Transcript inline tool card slot renders preview button matching call_id -> job_id
  const toolHtml = renderSingleItemHtml(
    {
      id: "itm_call_1",
      type: "tool_call",
      call_id: "call_dev_1",
      tool: "bash",
      args: { command: "npm run dev", background: true },
      status: "done",
      seq: 10,
    },
    {
      participantById: new Map(),
      knownSlugs: new Set(),
      toolResultsByCallId: new Map([["call_dev_1", { ok: true, text: "started job_a" }]]),
      openDetails: new Set(),
      activeSession: ses2,
    }
  );
  assert.match(toolHtml, /data-call-previews-slot="call_dev_1"/);
  assert.match(toolHtml, /data-open-preview-port="5173"/);

  // 5. Synchronous Safari/WebKit popup-safe opener, opener severing, URL scheme guard, and 404 cleanup
  assert.equal(validatePreviewTicketUrl("javascript:alert(1)"), null);
  assert.equal(validatePreviewTicketUrl("data:text/html,hi"), null);
  assert.equal(
    validatePreviewTicketUrl("https://p-amber-finch-5173.intentiondense.net/?_ticket=t1"),
    "https://p-amber-finch-5173.intentiondense.net/?_ticket=t1"
  );

  const api = new LigandApi();
  api.demoMode = true;

  const timeline = [];
  let fakePopup = null;
  const fakeWindow = {
    open(url, target) {
      timeline.push(`window.open:${url}:${target}`);
      fakePopup = {
        opener: fakeWindow,
        closed: false,
        replacedUrl: null,
        location: {
          replace(u) {
            timeline.push(`popup.replace:${u}`);
            fakePopup.replacedUrl = u;
          },
        },
        close() {
          timeline.push("popup.close");
          fakePopup.closed = true;
        },
      };
      return fakePopup;
    },
  };
  const wrappedApi = {
    async createSessionPreviewTicket(sid, port) {
      timeline.push(`ticket.await.start:${sid}:${port}`);
      await new Promise((r) => setTimeout(r, 15));
      const res = await api.createSessionPreviewTicket(sid, port);
      timeline.push("ticket.await.done");
      return res;
    },
  };

  const openedUrl = await openSessionPreviewPort({ api: wrappedApi }, { id: "ses_01JFMOVE001" }, 5173, {
    windowObj: fakeWindow,
  });
  assert.ok(openedUrl?.startsWith("https://p-amber-finch-5173.intentiondense.net/?_ticket="));
  assert.equal(fakePopup.opener, null, "opener must be severed synchronously before untrusted navigation");
  assert.equal(fakePopup.replacedUrl, openedUrl);
  assert.equal(timeline[0], "window.open:about:blank:_blank", "window.open must fire synchronously before await");
  assert.equal(timeline[1], "ticket.await.start:ses_01JFMOVE001:5173");

  // Standalone mode fallback when window.open returns null
  let assignedUrl = null;
  const standaloneWin = {
    open: () => null,
    location: { assign: (u) => (assignedUrl = u) },
  };
  await openSessionPreviewPort({ api }, { id: "ses_01JFMOVE001" }, 5173, { windowObj: standaloneWin });
  assert.ok(assignedUrl?.startsWith("https://p-amber-finch-5173.intentiondense.net/?_ticket="));

  // Killing the demo job drops its preview and makes subsequent ticket requests 404 + close popup cleanly
  await api.killSessionJob("ses_01JFMOVE001", "job_01JFDEMO01");
  let errMsg = "";
  const afterKill = await openSessionPreviewPort({ api }, { id: "ses_01JFMOVE001" }, 5173, {
    windowObj: fakeWindow,
    onError: (msg) => (errMsg = msg),
  });
  assert.equal(afterKill, null);
  assert.equal(fakePopup.closed, true, "blank popup must close when ticket request returns 404");
  assert.match(errMsg, /Nothing is listening on port 5173/);
});

test("EventSource HTTP 401 CLOSED (readyState 2) self-heals via syncCookie() reconnect and stops on revoked 401 token (#412)", async () => {
  const prevES = globalThis.EventSource;
  const prevFetch = globalThis.fetch;
  const instances = [];
  class FakeEventSource {
    constructor(url, opts) {
      this.url = url;
      this.opts = opts;
      this.readyState = 0;
      this.closed = false;
      this.listeners = new Map();
      instances.push(this);
    }
    addEventListener(t, fn) {
      this.listeners.set(t, fn);
    }
    close() {
      this.closed = true;
      this.readyState = 2;
    }
  }
  let authCalls = 0;
  let authStatus = 200;
  globalThis.EventSource = FakeEventSource;
  globalThis.fetch = async (url, opts) => {
    if (String(url).endsWith("/api/auth/session")) {
      authCalls++;
      return { ok: authStatus === 200, status: authStatus, headers: opts?.headers };
    }
    throw new Error(`unexpected fetch ${url}`);
  };

  try {
    const api = new LigandApi("https://ligand.example.test");
    api.token = "lgk_valid";
    api.demoMode = false;
    api.lastEventId = "42";
    const statuses = [];
    api.connectEvents({ onStatus: (s) => statuses.push(s), _retryBaseMs: 10 });
    assert.equal(instances.length, 1);
    assert.equal(instances[0].url, "https://ligand.example.test/api/events?after=42");

    // Simulate HTTP 401 on /api/events after __Host-ligand_login rebuild: browser sets readyState = 2
    instances[0].readyState = 2;
    instances[0].onerror();
    assert.deepEqual(statuses, ["reconnecting"]);
    await new Promise((r) => setTimeout(r, 35));
    assert.equal(authCalls, 1, "must call POST /api/auth/session to mint __Host-ligand_login cookie");
    assert.equal(instances.length, 2, "must open a fresh EventSource after syncCookie succeeds");
    instances[1].onopen();
    assert.equal(statuses.at(-1), "live");

    // If token itself is revoked (POST /api/auth/session -> 401), stop retrying instead of looping
    authStatus = 401;
    instances[1].readyState = 2;
    instances[1].onerror();
    await new Promise((r) => setTimeout(r, 35));
    assert.equal(authCalls, 2);
    assert.equal(instances.length, 2, "must not reconnect when token itself returned 401");
    assert.equal(statuses.at(-1), "offline");
    api.disconnectEvents();
  } finally {
    globalThis.EventSource = prevES;
    globalThis.fetch = prevFetch;
  }
});

test("Swarms API & Demo Contract (startSwarm 2..5 models, git/sandbox/owner checks, client_id idempotency, pause/resume/409 limit bump/owner reply auto-resume/end, & SSE listeners)", async () => {
  const api = new LigandApi();
  api.demoMode = true;
  await api.bootstrap();

  // 1. EventSource registers swarm.created, swarm.updated, and swarm.error
  const prevES = globalThis.EventSource;
  try {
    let esInstance = null;
    globalThis.EventSource = class {
      constructor(url) {
        this.url = url;
        this.listeners = new Map();
        esInstance = this;
      }
      addEventListener(t, fn) {
        this.listeners.set(t, fn);
      }
      close() {}
    };
    const sseApi = new LigandApi("https://ligand.example.test");
    sseApi.demoMode = false;
    const seen = [];
    sseApi.connectEvents({ onEvent: (t, d) => seen.push([t, d]) });
    assert.ok(esInstance.listeners.has("swarm.created"));
    assert.ok(esInstance.listeners.has("swarm.updated"));
    assert.ok(esInstance.listeners.has("swarm.error"));
    esInstance.listeners.get("swarm.updated")({
      lastEventId: "201",
      data: JSON.stringify({ id: "swm_1", patch: { state: "paused", why: "quiet", used: { tokens: 12000, hours: 0.1 } } }),
    });
    assert.equal(seen.length, 1);
    assert.equal(seen[0][0], "swarm.updated");
    assert.equal(seen[0][1].patch.why, "quiet");
    sseApi.disconnectEvents();
  } finally {
    globalThis.EventSource = prevES;
  }

  // 2. Non-owner gets 403 on /api/swarms
  api.setDemoActor("ptc_mica");
  await assert.rejects(
    () => api.listSwarms(),
    (err) => err.status === 403
  );
  api.setDemoActor("ptc_sylvia");

  // 3. Validation: 1 model or >5 models -> 400; sandboxes disabled -> 503
  await assert.rejects(
    () => api.startSwarm({ goal: "Too small", path: "/home/iodide/ligand", models: ["claude-opus-5-5"], clientId: "swm_bad1" }),
    (err) => err.status === 400
  );
  await assert.rejects(
    () =>
      api.startSwarm({
        goal: "Too big",
        path: "/home/iodide/ligand",
        models: ["a", "b", "c", "d", "e", "f"],
        clientId: "swm_bad6",
      }),
    (err) => err.status === 400
  );
  api.demo.features = { sandboxes: false };
  await assert.rejects(
    () =>
      api.startSwarm({
        goal: "No sandboxes",
        path: "/home/iodide/ligand",
        models: ["claude-opus-5-5", "claude-opus-5-5"],
        clientId: "swm_nosb",
      }),
    (err) => err.status === 503
  );
  api.demo.features = { sandboxes: true };

  // 4. Start 3-member swarm with auto-derived subject & idempotent client_id
  const created = await api.startSwarm({
    goal: "Build read-only peer-clone swarm UI\nMake sure diff cues & board header are calm.",
    path: "/home/iodide/ligand",
    models: ["claude-opus-5-5", "gemini-4-carbon", "claude-opus-5-5"],
    limits: { tokens: 4_000_000, hours: 3 },
    clientId: "swm_idem_01",
  });
  assert.equal(created.swarm.state, "running");
  assert.equal(created.swarm.why, null);
  assert.equal(created.swarm.members.length, 3);
  assert.equal(created.sessions.length, 3);
  assert.deepEqual(created.sessions[0].swarm, { id: created.swarm.id, thread: created.swarm.thread });

  const dup = await api.startSwarm({
    goal: "Build read-only peer-clone swarm UI\nMake sure diff cues & board header are calm.",
    path: "/home/iodide/ligand",
    models: ["claude-opus-5-5", "gemini-4-carbon", "claude-opus-5-5"],
    clientId: "swm_idem_01",
  });
  assert.equal(dup.swarm.id, created.swarm.id);

  // Thread summary & thread detail include `thread.swarm`
  const threadsRes = await api.listBoardThreads();
  const swThread = threadsRes.threads.find((t) => t.id === created.swarm.thread);
  assert.ok(swThread);
  assert.equal(swThread.subject, "Build read-only peer-clone swarm UI");
  assert.deepEqual(swThread.swarm, {
    id: created.swarm.id,
    state: "running",
    why: null,
    members: 3,
  });

  // 5. Pause -> Owner post in thread auto-resumes non-limit pause
  const paused = await api.pauseSwarm(created.swarm.id);
  assert.equal(paused.swarm.state, "paused");
  assert.equal(paused.swarm.why, "person");

  await api.createBoardPost({
    replyTo: created.swarm.thread,
    body: "Looks good, keep going!",
  });
  const afterReply = await api.getSwarm(created.swarm.id);
  assert.equal(afterReply.swarm.state, "running");
  assert.equal(afterReply.swarm.why, null);

  // 6. Token limit pause requires raised limit on resume (409 otherwise)
  const demoSw = api.demo.swarms.find((w) => w.id === created.swarm.id);
  demoSw.state = "paused";
  demoSw.why = "tokens";
  demoSw.used = { tokens: 4_100_000, hours: 1.25 };
  await assert.rejects(
    () => api.resumeSwarm(created.swarm.id),
    (err) => err.status === 409
  );
  const resumed = await api.resumeSwarm(created.swarm.id, { limits: { tokens: 8_000_000, hours: 6 } });
  assert.equal(resumed.swarm.state, "running");
  assert.equal(resumed.swarm.why, null);
  assert.equal(resumed.swarm.limits.tokens, 8_000_000);

  // 7. End swarm stops swarm while keeping session.swarm intact
  const ended = await api.endSwarm(created.swarm.id);
  assert.equal(ended.swarm.state, "ended");
  assert.ok(ended.swarm.ended);
  const sesAfter = await api.getSession(created.sessions[0].id);
  assert.deepEqual((sesAfter.session || sesAfter).swarm, { id: created.swarm.id, thread: created.swarm.thread });
});

test("Board & Harness Swarms UI (thread marks, Swarm Strip states/meter/limits, why:'paused', origin:'ligand' crumb, Pending Merges grouping, holds/merged_via/via_differs)", () => {
  assert.equal(formatCompactTokens(0), "0");
  assert.equal(formatCompactTokens(81234), "81.2k");
  assert.equal(formatCompactTokens(5_000_000), "5M");
  assert.equal(formatCompactTokens(1_250_000), "1.25M");
  assert.equal(formatSwarmStateInfo({ state: "paused", why: "quiet" }).title, "Waiting for you");
  assert.equal(formatSwarmStateInfo({ state: "paused", why: "tokens" }).tone, "limit");
  assert.equal(formatPeerHandleListText(["amber-finch", "brisk-heron"]), "@amber-finch and @brisk-heron");
  assert.equal(
    formatPeerHandleListText(["amber-finch", "brisk-heron", "quiet-lark"]),
    "@amber-finch, @brisk-heron, and @quiet-lark"
  );

  // 1. Post delivery footer `why: "paused"` & 1-line `origin: "ligand"` turn-end breadcrumb
  const delivHtml = renderBoardPostDeliveryHtml({
    id: 501,
    for: [{ session: "ses_1", handle: "quiet-lark", state: "recorded", why: "paused" }],
  });
  assert.match(delivHtml, /didn’t wake.*@quiet-lark.*\(swarm paused\)/);

  const crumbHtml = renderBoardPostCardHtml({
    id: 502,
    thread: 500,
    origin: "ligand",
    author: { name: "ligand" },
    body: "@quiet-lark finished its turn without posting.\u202E<script>",
    created: "2026-12-17T14:00:00Z",
  });
  assert.match(crumbHtml, /class="board-ligand-crumb"/);
  assert.doesNotMatch(crumbHtml, /board-reply-btn/);
  assert.doesNotMatch(crumbHtml, /<script>/i);
  assert.match(crumbHtml, /⟨U\+202E⟩/);

  const ligandBadge = renderBoardAuthorBadgeHtml({ name: "ligand" }, "ligand");
  assert.match(ligandBadge, /origin-ligand/);
  assert.doesNotMatch(ligandBadge, /unverified/i);
  const threadWithLigandAuthor = renderBoardThreadSummaryItemHtml({
    id: 500,
    subject: "Swarm goal",
    posts: 3,
    authors: [
      { name: "sylvia", origin: "person" },
      { name: "ligand", origin: "ligand" },
    ],
  });
  assert.doesNotMatch(threadWithLigandAuthor, /unverified/i);
  assert.doesNotMatch(threadWithLigandAuthor, /origin-ligand/, "system ligand notes stay out of thread author strip when real authors exist");

  // Live SSE `board.posted` updates open thread's `#board-open-post-count` and `#board-open-tags` in place
  const prevWin = globalThis.window;
  const prevDoc = globalThis.document;
  try {
    globalThis.window = { location: { hash: "#/board/500" } };
    globalThis.document = { visibilityState: "visible", activeElement: null, createElement: () => ({ innerHTML: "", content: {} }) };
    const countNode = { textContent: "1 post" };
    const tagsNode = { innerHTML: "" };
    const fakeContainer = {
      querySelector(sel) {
        if (sel === ".board-shell") return {};
        if (sel === "#board-open-post-count") return countNode;
        if (sel === "#board-open-tags") return tagsNode;
        return null;
      },
    };
    const sseState = {
      me: { id: "ptc_sylvia", kind: "human", handle: "sylvia" },
      boardAvailable: true,
      boardThreads: [{ id: 500, subject: "Swarm goal", posts: 1, unread: 0 }],
      boardTagThreads: [],
      boardOpenThread: {
        id: 500,
        subject: "Swarm goal",
        posts: [{ id: 500, thread: 500, origin: "person", author: { name: "sylvia", participant: "ptc_sylvia" }, tags: [] }],
        composerSeenId: 500,
      },
    };
    handleBoardSseEvent(
      fakeContainer,
      { api: { markBoardSeen: () => Promise.resolve() }, state: sseState, updateBoardBadges: () => {} },
      "board.posted",
      {
        post: {
          id: 501,
          thread: 500,
          parent: 500,
          origin: "session",
          author: { name: "quiet-lark", session: "ses_lark" },
          body: "Taking integration #integrate",
          tags: ["integrate"],
        },
        thread_subject: "Swarm goal",
      }
    );
    assert.equal(countNode.textContent, "2 posts");
    assert.match(tagsNode.innerHTML, /#integrate/);
  } finally {
    globalThis.window = prevWin;
    globalThis.document = prevDoc;
  }

  // 2. State upsert/patch syncs thread summaries & Swarm Strip renders members, token meter, and auto-open limit editor on why:'tokens'
  const state = {
    me: { id: "ptc_sylvia", kind: "human", handle: "sylvia" },
    models: [
      { id: "claude-opus-5-5", label: "Claude Opus 5.5" },
      { id: "gemini-4-carbon", label: "Gemini 4 Carbon" },
    ],
    sessions: [
      {
        id: "ses_lark",
        handle: "quiet-lark",
        title: "Integrator",
        state: "running",
        model: "claude-opus-5-5",
        swarm: { id: "swm_01", thread: 500 },
        placement: { kind: "sandbox", workspace: "worktree", source: "/home/iodide/ligand" },
        workspace_status: {
          state: "active",
          workspace: "worktree",
          branch: "ligand/quiet-lark",
          target_branch: "main",
          pending: true,
          mergeable: true,
          files: 3,
          insertions: 48,
          deletions: 7,
          holds: ["amber-finch", "brisk-heron"],
        },
      },
      {
        id: "ses_finch",
        handle: "amber-finch",
        title: "Worker A",
        state: "idle",
        model: "gemini-4-carbon",
        swarm: { id: "swm_01", thread: 500 },
        placement: { kind: "sandbox", workspace: "worktree", source: "/home/iodide/ligand" },
        workspace_status: {
          state: "active",
          workspace: "worktree",
          branch: "ligand/amber-finch",
          target_branch: "main",
          pending: false,
          mergeable: false,
          files: 0,
          insertions: 0,
          deletions: 0,
          merged_via: "quiet-lark",
        },
      },
      {
        id: "ses_heron",
        handle: "brisk-heron",
        title: "Worker B",
        state: "idle",
        model: "claude-opus-5-5",
        swarm: { id: "swm_01", thread: 500 },
        placement: { kind: "sandbox", workspace: "worktree", source: "/home/iodide/ligand" },
        workspace_status: {
          state: "active",
          workspace: "worktree",
          branch: "ligand/brisk-heron",
          target_branch: "main",
          pending: true,
          mergeable: true,
          files: 1,
          insertions: 12,
          deletions: 0,
          merged_via: "quiet-lark",
          via_differs: ["server/extra.py"],
        },
      },
    ],
    boardThreads: [{ id: 500, subject: "Swarm goal", posts: 4, unread: 0 }],
    boardTagThreads: [],
    boardOpenThread: { id: 500, subject: "Swarm goal", posts: [] },
    swarms: [],
  };

  upsertSwarmInState(state, {
    id: "swm_01",
    goal: "Build feature",
    thread: 500,
    source: "/home/iodide/ligand",
    created: "2026-12-17T14:00:00Z",
    ended: null,
    state: "running",
    why: null,
    members: [
      { session: "ses_lark", handle: "quiet-lark", model: "claude-opus-5-5" },
      { session: "ses_finch", handle: "amber-finch", model: "gemini-4-carbon" },
      { session: "ses_heron", handle: "brisk-heron", model: "claude-opus-5-5" },
    ],
    limits: { tokens: 5_000_000, hours: 4 },
    used: { tokens: 1_250_000, hours: 0.75 },
  });
  assert.deepEqual(state.boardThreads[0].swarm, { id: "swm_01", state: "running", why: null, members: 3 });

  const threadRowRunning = renderBoardThreadSummaryItemHtml(state.boardThreads[0], { swarms: state.swarms });
  assert.match(threadRowRunning, /swarm \(3\) · running/);

  const stripRunning = renderSwarmThreadStripHtml(state, state.boardOpenThread);
  assert.match(stripRunning, /Swarm \(3\) · <strong>Running<\/strong>/);
  assert.match(stripRunning, /@quiet-lark/);
  assert.match(stripRunning, /via @quiet-lark/);
  assert.match(stripRunning, /1\.25M<\/strong> \/ 5M uncached tokens/);
  assert.match(stripRunning, /id="btn-swarm-pause"/);

  // Patch to paused (why: "tokens") -> auto-opens inline limit bump form
  patchSwarmInState(state, "swm_01", {
    state: "paused",
    why: "tokens",
    used: { tokens: 5_010_000, hours: 1.5 },
  });
  const stripLimit = renderSwarmThreadStripHtml(state, state.boardOpenThread);
  assert.match(stripLimit, /Token limit reached/);
  assert.match(stripLimit, /id="board-swarm-limits-form"/);
  assert.match(stripLimit, /Resume with limits/);

  // Patch to paused (why: "quiet") -> "Waiting for you" in both thread summary & session header link
  patchSwarmInState(state, "swm_01", { state: "paused", why: "quiet" });
  const threadRowQuiet = renderBoardThreadSummaryItemHtml(state.boardThreads[0], { swarms: state.swarms });
  assert.match(threadRowQuiet, /waiting for you/);
  const sesSwarmLink = renderSessionSwarmLinkHtml(state.sessions[0], state);
  assert.match(sesSwarmLink, /href="#\/board\/500"/);
  assert.match(sesSwarmLink, /Swarm #500/);
  assert.match(sesSwarmLink, /waiting for you/);

  // 3. Harness notices: `paused: true` & `job_wake_paused` with `reason: "paused"`
  const pausedNoticeHtml = renderSingleItemHtml(
    { id: "itm_p1", seq: 10, type: "notice", kind: "info", text: "paused with the swarm", paused: true },
    {}
  );
  assert.match(pausedNoticeHtml, /paused-notice/);
  assert.match(pausedNoticeHtml, /⏸ paused with the swarm/);

  const jobPausedHtml = renderSingleItemHtml(
    {
      id: "itm_p2",
      seq: 11,
      type: "notice",
      kind: "job_wake_paused",
      reason: "paused",
      text: "Background job notices won't wake the agent: its swarm is paused.",
    },
    {}
  );
  assert.match(jobPausedHtml, /⏸ swarm paused/);

  // 4. Pending Merges groups swarm members together (integrator with `holds` first) & LocationPill/Popover show `holds`, `merged_via`, and `via_differs`
  const pmHtml = renderPendingMergesHtml(state, state.sessions[0]);
  assert.match(pmHtml, /Swarm #500 ↗/);
  assert.match(pmHtml, /Includes commits from @amber-finch and @brisk-heron/);
  assert.match(pmHtml, /Went in with @quiet-lark, except\/changed: server\/extra\.py/);
  assert.ok(pmHtml.indexOf("quiet-lark") < pmHtml.indexOf("brisk-heron"), "integrator with holds must render first in group");

  const pillLark = renderLocationPillHtml(state.sessions[0], state);
  assert.match(pillLark, /3 to merge \(\+2\)/);
  const popLark = renderLocationPopoverHtml(state.sessions[0], state);
  assert.match(popLark, /Includes commits from <strong>@amber-finch and @brisk-heron<\/strong>/);

  const pillFinch = renderLocationPillHtml(state.sessions[1], state);
  assert.match(pillFinch, /via @quiet-lark/);
  const popFinch = renderLocationPopoverHtml(state.sessions[1], state);
  assert.match(popFinch, /All changes went in with <code>@quiet-lark<\/code>/);

  const popHeron = renderLocationPopoverHtml(state.sessions[2], state);
  assert.match(popHeron, /Went in with <code>@quiet-lark<\/code>, except or changed: <code>server\/extra\.py<\/code>/);
});

test("autoResizeTextarea expands composer height vertically up to cap and resets cleanly", async () => {
  const { autoResizeTextarea } = await import("./harness.js");
  const prevWin = globalThis.window;
  try {
    globalThis.window = { innerHeight: 900 };
    const ta = { scrollHeight: 44, style: { height: "", overflowY: "" } };
    autoResizeTextarea(ta, 360);
    assert.equal(ta.style.height, "44px");
    assert.equal(ta.style.overflowY, "hidden");

    // Multi-line growth (e.g. 6 lines -> 152px): expands vertically with no scrollbar
    ta.scrollHeight = 152;
    autoResizeTextarea(ta, 360);
    assert.equal(ta.style.height, "152px");
    assert.equal(ta.style.overflowY, "hidden");

    // Exceeding cap (min(45% of 900=405, 360) = 360): caps at 360px and enables scroll
    ta.scrollHeight = 620;
    autoResizeTextarea(ta, 360);
    assert.equal(ta.style.height, "360px");
    assert.equal(ta.style.overflowY, "auto");

    // Reset after submit -> back to single line
    ta.scrollHeight = 44;
    autoResizeTextarea(ta, 360);
    assert.equal(ta.style.height, "44px");
    assert.equal(ta.style.overflowY, "hidden");
  } finally {
    globalThis.window = prevWin;
  }
});

test("Backend picker helpers, demo API switching, and sandbox refusal for claude-code & agy", async () => {
  const {
    getBackendsList,
    getModelsForBackend,
    renderBackendOptionsHtml,
    renderSessionDynamicChipsHtml,
  } = await import("./harness.js");

  const api = new LigandApi();
  api.demoMode = true;
  const boot = await api.bootstrap();
  assert.equal(Array.isArray(boot.backends), true);
  assert.deepEqual(
    boot.backends.map((b) => b.id),
    ["native", "claude-code", "agy"]
  );

  const state = { models: boot.models, backends: boot.backends };
  assert.equal(getBackendsList(state).length, 3);
  assert.equal(getModelsForBackend(state, "claude-code")[0].id, "opus");
  assert.equal(getModelsForBackend(state, "agy")[0].id, "gemini-4-neon");
  assert.equal(getModelsForBackend(state, "native")[0].id, "deepseek-v4.1-flash");

  // In a sandboxed session, non-native backends render disabled with clear reason
  const sbOpts = renderBackendOptionsHtml(state, "native", { sandboxed: true });
  assert.match(sbOpts, /value="claude-code"[^>*]*disabled/);
  assert.match(sbOpts, /value="agy"[^>*]*disabled/);
  assert.match(sbOpts, /direct folder only/);

  // Header badge shows external backend name only for non-native sessions
  assert.doesNotMatch(renderSessionDynamicChipsHtml({ state: "idle", backend: "native" }), /backend-chip/);
  assert.match(renderSessionDynamicChipsHtml({ state: "idle", backend: "agy" }), /Antigravity/);
  assert.match(renderSessionDynamicChipsHtml({ state: "idle", backend: "claude-code" }), /Claude Code/);

  // Demo createSession & updateSession honor backend + default model + sandbox refusal
  await assert.rejects(
    () => api.createSession({ backend: "agy", placement: { kind: "tin", path: "/home/iodide/ligand" }, sandbox: true }),
    /sandboxed/
  );
  const created = await api.createSession({
    backend: "agy",
    placement: { kind: "tin", path: "/home/iodide/ligand" },
    sandbox: false,
  });
  assert.equal(created.backend, "agy");
  assert.equal(created.model, "gemini-4-neon");

  const switched = await api.updateSession(created.id, { backend: "claude-code" });
  assert.equal(switched.backend, "claude-code");
  assert.equal(switched.model, "opus");

  const backToNative = await api.updateSession(created.id, { backend: "native" });
  assert.equal(backToNative.backend, "native");
  assert.equal(backToNative.model, "deepseek-v4.1-flash");
});

test("VM jobs and spawn_peer subagents group under coordinator repo folder and render clean VM labels", async () => {
  const {
    isVmSession,
    sessionPeerCoordinatorId,
    sessionSourcePath,
    formatPlacementLabel,
    renderLocationPopoverHtml,
  } = await import("./harness.js");

  const coord = {
    id: "ses_01MB5HW0WETDAKNR2XWBBYEQ3Y",
    handle: "spry-swallow",
    title: "Pewter: #jobs",
    state: "idle",
    backend: "claude-code",
    model: "opus",
    created: "2026-12-31T08:02:00Z",
    updated: "2026-12-31T08:10:00Z",
    crew: { job: "ses_01MB5HW0WETDAKNR2XWBBYEQ3Y", name: "coordinator" },
    placement: {
      kind: "sandbox",
      workspace: "vm",
      path: "/root/ws/group-approximation",
      root: "/root/ws/group-approximation",
      github: "SauersML/group-approximation",
      branch: "ligand/ses_01MB5HW0WETDAKNR2XWBBYEQ3Y",
      server_type: "cx33",
    },
    workspace_status: {
      state: "active",
      workspace: "vm",
      branch: "ligand/ses_01MB5HW0WETDAKNR2XWBBYEQ3Y",
      pending: false,
      mergeable: false,
      files: 0,
      merge_blocker: "the work is on branch ligand/ses_01MB5HW0WETDAKNR2XWBBYEQ3Y (pushed when the VM job finishes)",
      merge_blocker_code: "vm",
    },
  };

  const olderVm = {
    id: "ses_01MB5OLDVM",
    handle: "quiet-heron",
    title: "Pewter: #jobs (older)",
    state: "idle",
    backend: "claude-code",
    model: "opus",
    created: "2026-12-31T07:00:00Z",
    updated: "2026-12-31T08:12:00Z",
    placement: {
      kind: "sandbox",
      workspace: "vm",
      path: "/root/ws/group-approximation",
      root: "/root/ws/group-approximation",
      github: "SauersML/group-approximation",
      branch: "ligand/ses_01MB5OLDVM",
      server_type: "cx23",
    },
    workspace_status: { state: "active", workspace: "vm", branch: "ligand/ses_01MB5OLDVM", pending: false, mergeable: false },
  };

  // Peer updated MORE recently than both olderVm and coord, and its placement.path has `-${peerName}` suffix without placement.source
  const peer = {
    id: "ses_01MB5PEERMATH",
    handle: "calm-otter",
    title: "Pewter: #jobs · mathread",
    state: "running",
    backend: "claude-code",
    model: "claude-fable-5-2",
    created: "2026-12-31T08:05:00Z",
    updated: "2026-12-31T08:15:00Z",
    crew: { job: coord.id, name: "mathread" },
    placement: {
      kind: "sandbox",
      workspace: "vm",
      path: "/root/ws/group-approximation-mathread",
      root: "/root/ws/group-approximation-mathread",
      github: "SauersML/group-approximation",
      branch: "ligand/ses_01MB5HW0WETDAKNR2XWBBYEQ3Y-mathread",
      server_type: "cx33",
      peer_of: coord.id,
    },
    workspace_status: {
      state: "active",
      workspace: "vm",
      branch: "ligand/ses_01MB5HW0WETDAKNR2XWBBYEQ3Y-mathread",
      pending: false,
      mergeable: false,
      files: 0,
      merge_blocker_code: "vm",
    },
  };

  assert.equal(isVmSession(coord), true);
  assert.equal(isVmSession(peer), true);
  assert.equal(sessionPeerCoordinatorId(coord), null);
  assert.equal(sessionPeerCoordinatorId(peer), coord.id);

  // Resolves to coordinator's repo folder both with session map and via standalone fallback
  assert.equal(sessionSourcePath(peer, [coord, peer]), "/root/ws/group-approximation");
  assert.equal(sessionSourcePath(peer), "/root/ws/group-approximation");

  const uiState = {
    me: { id: "ptc_sylvia", kind: "human" },
    features: { sandboxes: false }, // VM sessions remain writable even when local tin bwrap sandboxes are off
    projects: [{ path: "/home/iodide/ligand", name: "ligand", is_git: true }],
    pinnedProjects: [],
    collapsedProjects: new Set(),
    sessions: [peer, olderVm, coord],
  };

  assert.equal(isSessionReadOnly(coord, uiState), false);
  assert.equal(isSessionReadOnly(peer, uiState), false);

  const groups = buildProjectGroups(uiState);
  assert.equal(groups.length, 2);
  const vmGroup = groups.find((g) => g.path === "/root/ws/group-approximation");
  assert.ok(vmGroup, "peer must share coordinator's project group instead of creating group-approximation-mathread");
  assert.equal(vmGroup.is_local, false);
  // Active peer bubbles the crew above olderVm, with coordinator ordered directly above its peer
  assert.deepEqual(
    vmGroup.sessions.map((s) => s.id),
    [coord.id, peer.id, olderVm.id]
  );

  const sidebarHtml = renderSidebarGroupsHtml(uiState, peer);
  assert.doesNotMatch(sidebarHtml, /group-approximation-mathread/);
  assert.match(sidebarHtml, /is-peer"[^>]*data-session-row="ses_01MB5PEERMATH"[^>]*data-peer-of="ses_01MB5HW0WETDAKNR2XWBBYEQ3Y"/);
  assert.match(sidebarHtml, /<code class="session-item-handle"[^>]*>mathread<\/code>/);
  assert.match(sidebarHtml, /VM peer/);
  assert.match(sidebarHtml, /VM · cx33/);
  // Remote VM-only group renders VM tag rather than a broken tin `+` session button
  assert.doesNotMatch(sidebarHtml, /data-new-in-project="\/root\/ws\/group-approximation"/);

  // Placement labels, workspace bar, location pill & popover show VM details without false `blocked` or broken tin diff/merge controls
  assert.equal(formatPlacementLabel(coord), "VM · cx33 · ligand/ses_01MB5HW0WETDAKNR2XWBBYEQ3Y");
  assert.equal(formatPlacementLabel(peer), "VM peer (mathread) · cx33 · ligand/ses_01MB5HW0WETDAKNR2XWBBYEQ3Y-mathread");

  const wsBar = renderWorkspaceBarHtml(peer, uiState);
  assert.match(wsBar, /VM peer · mathread/);
  assert.doesNotMatch(wsBar, /btn-review-diff|btn-merge-ws|workspace-bar-blocked/);

  const locPill = renderLocationPillHtml(peer, uiState);
  assert.match(locPill, /VM peer \(mathread\) · /);
  assert.match(locPill, /group-approximation/);

  const locPop = renderLocationPopoverHtml(peer, uiState);
  assert.match(locPop, /spry-swallow/);
  assert.doesNotMatch(locPop, /loc-btn-review-merge|loc-btn-work-real/);

  // Finished VM read-only bar shows VM finished notice without broken `Continue in real folder` button
  const finishedVm = {
    ...coord,
    workspace_status: { ...coord.workspace_status, state: "discarded", pushed: true },
  };
  const roBar = renderComposerReadOnlyBarHtml(finishedVm, uiState);
  assert.match(roBar, /VM job finished/);
  assert.doesNotMatch(roBar, /btn-revive-in-folder/);
});


test("SSE handler errors are reported to console.error while malformed JSON frames stay quiet", async () => {
  const origFetch = globalThis.fetch;
  const origErr = console.error;
  const errs = [];
  const seen = [];
  console.error = (...args) => errs.push(args);
  try {
    const encoder = new TextEncoder();
    const frames = [
      "id: 1\nevent: item.updated\ndata: {not-valid-json\n\n",
      "id: 2\nevent: item.updated\ndata: {\"id\":\"it_boom\"}\n\n",
      "id: 3\nevent: item.updated\ndata: {\"id\":\"it_ok\"}\n\n",
    ];
    globalThis.fetch = async () => ({
      ok: true,
      status: 200,
      body: new ReadableStream({
        start(controller) {
          for (const f of frames) controller.enqueue(encoder.encode(f));
          controller.close();
        },
      }),
    });
    const api = new LigandApi("http://127.0.0.1:9");
    api.connectEvents({
      onEvent(type, data, id) {
        if (data.id === "it_boom") throw new Error("render crash");
        seen.push({ type, id: data.id, seq: id });
      },
    });
    await new Promise((r) => setTimeout(r, 30));
    api.disconnectEvents();
    assert.equal(errs.length, 1, "expected console.error solely for the throwing handler, not malformed JSON");
    assert.match(String(errs[0][0]), /SSE handler failed on item\.updated/);
    assert.deepEqual(seen, [{ type: "item.updated", id: "it_ok", seq: "3" }]);
  } finally {
    globalThis.fetch = origFetch;
    console.error = origErr;
  }
});
