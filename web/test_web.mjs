import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { execFileSync, spawn } from "node:child_process";

import {
  renderMarkdown,
  renderDiffLineHtml,
  normalizeSlug,
  headingAnchor,
} from "./markdown.js";
import {
  LigandApi,
  applyTextAppend,
  applyItemUpdate,
} from "./api.js";
import { parseHashRoute } from "./app.js";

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
  assert.match(renderMarkdown("[[move checklist]]", { knownSlugs }), /data-wikilink="Move_Checklist" data-exists="1"/);
  assert.equal(headingAnchor("Out-of-Distribution (`c23j`)"), "out-of-distribution-c23j");
});

test("Word-level WikiDiff span renderer", () => {
  const delHtml = renderDiffLineHtml({
    op: "del",
    text: "- Photograph electric meter",
    spans: [[13, 27]],
  });
  assert.match(delHtml, /<span class="diff-span-del">electric meter<\/span>/);
});

test("Offset-safe SSE streaming append (Python codepoint offsets + emoji + duplicate reconnect replay)", () => {
  let text = "Hello 🐈 — ";
  const off1 = Array.from(text).length; // Python len("Hello 🐈 — ") === 10 codepoints (UTF-16 .length is 11!)
  text = applyTextAppend(text, "world ◇", off1);
  assert.equal(text, "Hello 🐈 — world ◇");

  // Replaying exact same chunk at off1 after SSE reconnect must NOT double-append!
  const replayed = applyTextAppend(text, "world ◇", off1);
  assert.equal(replayed, "Hello 🐈 — world ◇");

  // Partial overlap replay at off1 with extended continuation
  const extended = applyTextAppend(text, "world ◇!", off1);
  assert.equal(extended, "Hello 🐈 — world ◇!");

  const item = applyItemUpdate(
    { id: "itm_1", type: "message", text: "Start: " },
    { id: "itm_1", field: "text", offset: 7, append: "done", patch: { status: "ok" } }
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

test("Hash router parses Harness, Wiki namespaces/diffs, and Calendar", () => {
  assert.deepEqual(parseHashRoute("#/harness"), { tab: "harness" });
  assert.deepEqual(parseHashRoute("#/calendar"), { tab: "calendar" });
  assert.equal(parseHashRoute("#/wiki/Move_Checklist/talk").subview, "talk");
  const hist = parseHashRoute("#/wiki/Move_Checklist/history?from=41c08be&to=7f3a91c");
  assert.equal(hist.subview, "history");
  assert.equal(hist.fromRev, "41c08be");
  assert.equal(hist.toRev, "7f3a91c");
  assert.equal(parseHashRoute("#/wiki:recent").subview, "recent");
});

test("Live integration against Weft's Python Server v0 (HTTP + Bearer SSE + bash tool + hash chain)", async () => {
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
      // Wait for server listen banner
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
      // 1. Unauthenticated bootstrap detects live server (401 -> needsAuth: true, NOT demoMode!)
      const unauthApi = new LigandApi(baseUrl);
      const unauthBoot = await unauthApi.bootstrap();
      assert.equal(unauthBoot.demo, false);
      assert.equal(unauthBoot.needsAuth, true);

      // 2. Authenticated bootstrap + live fetch-SSE stream
      const api = new LigandApi(baseUrl);
      api.setToken(keyMatch[1]);
      const boot = await api.bootstrap();
      assert.equal(boot.demo, false);
      assert.equal(boot.needsAuth, false);
      assert.equal(boot.participants.length, 2);

      const sseEvents = [];
      api.connectEvents({
        onEvent: (type, data) => sseEvents.push({ type, data }),
      });

      const ses = await api.createSession({
        title: "E2E Stub Session",
        agent: agentObj.id,
        model: "stub",
        placement: { kind: "tin", path: dataDir },
      });
      assert.match(ses.id, /^ses_/);

      await api.sendInput(ses.id, {
        client_id: "cli_live_1",
        text: "run: echo hello-from-server-v0",
        context_view: { view: "wiki", slug: "Move_Checklist", rev: "7f3a91c", selection: "meters" },
      });

      // Wait until turn finishes and session returns to idle
      const deadline = Date.now() + 5000;
      let full = null;
      while (Date.now() < deadline) {
        full = await api.getSession(ses.id);
        const hasOutput = (full.items || []).some(
          (it) => it.type === "message" && it.role === "assistant" && String(it.text).includes("hello-from-server-v0")
        );
        if (hasOutput && full.session.state === "idle") break;
        await new Promise((r) => setTimeout(r, 80));
      }

      api.disconnectEvents();
      assert.ok(full, "fetched session");
      assert.equal(full.session.state, "idle");
      assert.ok(
        full.items.some((it) => it.type === "tool_result" && String(it.text).includes("hello-from-server-v0")),
        "bash tool_result captured"
      );
      assert.ok(sseEvents.some((e) => e.type === "item.created"), "received live SSE item.created over Bearer fetch stream");
      assert.ok(sseEvents.some((e) => e.type === "item.updated"), "received live SSE item.updated over Bearer fetch stream");
    } finally {
      proc.kill("SIGTERM");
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
