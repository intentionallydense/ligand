import { escapeHtml } from "./markdown.js";

function formatShortSha(sha) {
  if (!sha) return "—";
  return String(sha).slice(0, 8);
}

function formatByteSize(bytes) {
  const b = Math.max(0, Number(bytes) || 0);
  if (b < 1024) return `${b} B`;
  if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KB`;
  return `${(b / (1024 * 1024)).toFixed(1)} MB`;
}

function baseName(path) {
  const s = String(path || "").replace(/\/+$/, "");
  if (!s) return "";
  return s.split("/").pop() || s;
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

// A CLAUDE.md symlinked to AGENTS.md (`same_as`): the server refuses writes through the symlink, so the editor is
// read-only and offers a 1-click switch to the target entry (wired through the [data-select-proj-file] handler).
export function renderSymlinkedProjectFileHtml(selected, files = []) {
  const targetName = baseName(selected.same_as) || selected.same_as;
  const targetListed = (files || []).some((f) => f.path === selected.same_as);
  return `
    <div class="prompts-meta-row">
      <code class="prompts-path-code" title="${escapeHtml(selected.path)}">${escapeHtml(selected.path)}</code>
      <span class="chip warn">symlink → ${escapeHtml(selected.same_as)}</span>
    </div>
    <div class="notice-row prompts-symlink-note" id="pm-symlink-note">
      <span>Symlinked to <code>${escapeHtml(selected.same_as)}</code> — it appears once in the prompt; ligand only writes the real file.</span>
      ${
        targetListed
          ? `<button type="button" class="secondary-btn compact-btn" id="pm-edit-symlink-target" data-select-proj-file="${escapeHtml(selected.same_as)}">Edit target file (${escapeHtml(targetName)}) →</button>`
          : ""
      }
    </div>
    <textarea id="pm-editor-textarea" class="form-textarea prompts-editor-textarea" rows="13" readonly aria-readonly="true">${escapeHtml(selected.text || "")}</textarea>
    <div class="prompts-foot">
      <span class="prompts-shortcut-hint">Read-only symlink</span>
    </div>
  `;
}

// Why a project-state proposal wasn't auto-applied (wire.md "pending_reason"): `new_file`, `tainted: <reasons>`,
// or `instruction_like: <lines>` (the flagged lines are also in `instruction_lines`).
export function renderProposalReasonHtml(p) {
  const reason = typeof p?.pending_reason === "string" ? p.pending_reason.trim() : "";
  const lines = Array.isArray(p?.instruction_lines) ? p.instruction_lines.filter((l) => String(l ?? "").trim()) : [];
  if (!reason && !lines.length) return "";
  let label = "Needs review";
  let detail = reason;
  let tone = "warn";
  if (reason === "new_file") {
    label = "New file";
    detail = "creating an instruction file always needs a human";
    tone = "accent";
  } else if (reason.startsWith("tainted")) {
    label = "Tainted session";
    detail = reason.replace(/^tainted:?\s*/, "");
  } else if (reason.startsWith("instruction_like")) {
    label = "Instruction-like lines";
    detail = lines.length ? "" : reason.replace(/^instruction_like:?\s*/, "");
  }
  const linesHtml = lines.length
    ? `
      <div class="proposal-instruction-lines">
        <div class="proposal-instruction-head">Flagged as instructions to the agent (not project facts):</div>
        <ul>
          ${lines.map((l) => `<li><code>${escapeHtml(String(l))}</code></li>`).join("")}
        </ul>
      </div>
    `
    : "";
  return `
    <div class="proposal-reason-note" title="${escapeHtml(reason)}">
      <span class="chip ${tone}">${escapeHtml(label)}</span>
      ${detail ? `<span class="proposal-reason-detail">${escapeHtml(detail)}</span>` : ""}
    </div>
    ${linesHtml}
  `;
}

// Render control (`Cc`), format (`Cf`, e.g. bidi overrides U+202E, zero-width U+200B, Unicode tags U+E0061), private-use and
// default-ignorable (`DI`, e.g. variation selectors, which can spell out whole hidden sentences)
// characters—except ordinary `\n` and `\t`—as visible `⟨U+XXXX⟩` escapes so file views and diffs never hide them.
export function revealInvisibleChars(text) {
  const norm = String(text ?? "").replace(/\r\n/g, "\n");
  return norm.replace(/[\p{Cc}\p{Cf}\p{Co}\p{Zl}\p{Zp}\p{DI}\u2800\u3164\uFFA0]/gu, (ch) => {
    const cp = ch.codePointAt(0);
    if (cp === 0x0a || cp === 0x09) return ch;
    return `⟨U+${cp.toString(16).toUpperCase().padStart(4, "0")}⟩`;
  });
}

export function renderUnifiedDiffHtml(diffText) {
  const text = revealInvisibleChars(String(diffText || ""));
  if (!text.trim()) {
    return `<div class="diff-empty-note">No diff lines.</div>`;
  }
  const lines = text.split("\n");
  return `
    <div class="unified-diff-view">
      ${lines
        .map((ln) => {
          let cls = "udiff-ctx";
          if (ln.startsWith("diff --git ") || ln.startsWith("diff --ligand ")) cls = "udiff-file";
          else if (ln.startsWith("+++ ") || ln.startsWith("--- ") || ln.startsWith("index ")) cls = "udiff-meta";
          else if (ln.startsWith("@@")) cls = "udiff-hunk";
          else if (ln.startsWith("+")) cls = "udiff-add";
          else if (ln.startsWith("-")) cls = "udiff-del";
          return `<div class="udiff-line ${cls}">${escapeHtml(ln || " ")}</div>`;
        })
        .join("")}
    </div>
  `;
}

// ============================================================================
// Skills & Tool Packs Diff + Unified Tab Rendering (docs/wire.md, "Skills")
// ============================================================================
export function buildSimpleUnifiedDiff(oldLabel, newLabel, oldText, newText, contextLines = 3) {
  const aAll = String(oldText ?? "").replace(/\r\n/g, "\n").split("\n");
  const bAll = String(newText ?? "").replace(/\r\n/g, "\n").split("\n");
  if (aAll.length && aAll[aAll.length - 1] === "" && String(oldText ?? "").endsWith("\n")) aAll.pop();
  if (bAll.length && bAll[bAll.length - 1] === "" && String(newText ?? "").endsWith("\n")) bAll.pop();
  if (aAll.length === bAll.length && aAll.every((v, i) => v === bAll[i])) return "";

  // Peel common prefix and suffix so typical edits build a tiny LCS table.
  let start = 0;
  while (start < aAll.length && start < bAll.length && aAll[start] === bAll[start]) start++;
  let endA = aAll.length;
  let endB = bAll.length;
  while (endA > start && endB > start && aAll[endA - 1] === bAll[endB - 1]) {
    endA--;
    endB--;
  }

  const aMid = aAll.slice(start, endA);
  const bMid = bAll.slice(start, endB);
  const ops = [];
  for (let i = 0; i < start; i++) ops.push({ op: " ", line: aAll[i], ai: i, bi: i });

  if (aMid.length * bMid.length <= 250000) {
    const m = aMid.length;
    const n = bMid.length;
    const dp = Array.from({ length: m + 1 }, () => new Int32Array(n + 1));
    for (let i = m - 1; i >= 0; i--) {
      for (let j = n - 1; j >= 0; j--) {
        dp[i][j] = aMid[i] === bMid[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
      }
    }
    let i = 0;
    let j = 0;
    while (i < m && j < n) {
      if (aMid[i] === bMid[j]) {
        ops.push({ op: " ", line: aMid[i], ai: start + i, bi: start + j });
        i++;
        j++;
      } else if (dp[i + 1][j] >= dp[i][j + 1]) {
        ops.push({ op: "-", line: aMid[i], ai: start + i, bi: start + j });
        i++;
      } else {
        ops.push({ op: "+", line: bMid[j], ai: start + i, bi: start + j });
        j++;
      }
    }
    while (i < m) {
      ops.push({ op: "-", line: aMid[i], ai: start + i, bi: start + j });
      i++;
    }
    while (j < n) {
      ops.push({ op: "+", line: bMid[j], ai: start + i, bi: start + j });
      j++;
    }
  } else {
    aMid.forEach((ln, idx) => ops.push({ op: "-", line: ln, ai: start + idx, bi: start }));
    bMid.forEach((ln, idx) => ops.push({ op: "+", line: ln, ai: endA, bi: start + idx }));
  }

  for (let k = 0; k < aAll.length - endA; k++) {
    ops.push({ op: " ", line: aAll[endA + k], ai: endA + k, bi: endB + k });
  }

  // Group changed indices into hunks with `contextLines` context.
  const changedIdxs = [];
  ops.forEach((o, idx) => {
    if (o.op !== " ") changedIdxs.push(idx);
  });
  if (!changedIdxs.length) return "";

  const ranges = [];
  for (const idx of changedIdxs) {
    const lo = Math.max(0, idx - contextLines);
    const hi = Math.min(ops.length - 1, idx + contextLines);
    if (ranges.length && lo <= ranges[ranges.length - 1][1] + 1) {
      ranges[ranges.length - 1][1] = Math.max(ranges[ranges.length - 1][1], hi);
    } else {
      ranges.push([lo, hi]);
    }
  }

  const out = [`--- ${oldLabel}`, `+++ ${newLabel}`];
  for (const [lo, hi] of ranges) {
    const slice = ops.slice(lo, hi + 1);
    const aCount = slice.filter((x) => x.op !== "+").length;
    const bCount = slice.filter((x) => x.op !== "-").length;
    const aStart = (slice[0]?.ai ?? 0) + (aCount === 0 ? 0 : 1);
    const bStart = (slice[0]?.bi ?? 0) + (bCount === 0 ? 0 : 1);
    out.push(`@@ -${aStart},${aCount} +${bStart},${bCount} @@`);
    for (const item of slice) {
      out.push(`${item.op}${item.line}`);
    }
  }
  return out.join("\n");
}

export function computeSkillChanges(skill) {
  if (!skill || skill.status !== "changed" || !skill.approved) {
    return { hasTextDiff: false, textDiff: "", fileChanges: [] };
  }
  const appr = skill.approved;
  const oldText = String(appr.text ?? "");
  const newText = String(skill.text ?? "");
  const hasTextDiff = oldText !== newText;
  const textDiff = hasTextDiff ? buildSimpleUnifiedDiff("a/SKILL.md", "b/SKILL.md", oldText, newText) : "";

  const oldMap = appr.files && typeof appr.files === "object" ? appr.files : {};
  const curMap = new Map();
  for (const f of Array.isArray(skill.files) ? skill.files : []) {
    if (f && typeof f.path === "string") curMap.set(f.path, f);
  }
  const allPaths = Array.from(new Set([...Object.keys(oldMap), ...curMap.keys()])).sort();
  const fileChanges = [];

  for (const rel of allPaths) {
    const oldPair = Array.isArray(oldMap[rel]) ? oldMap[rel] : null;
    const curRec = curMap.get(rel) || null;
    if (!oldPair && curRec) {
      fileChanges.push({
        path: rel,
        kind: "added",
        contentChanged: true,
        execChanged: false,
        oldSha: null,
        newSha: curRec.sha || null,
        oldExec: false,
        newExec: Boolean(curRec.exec),
        size: curRec.size ?? 0,
        inspectable: true,
      });
    } else if (oldPair && !curRec) {
      fileChanges.push({
        path: rel,
        kind: "removed",
        contentChanged: true,
        execChanged: false,
        oldSha: oldPair[0] || null,
        newSha: null,
        oldExec: Boolean(oldPair[1]),
        newExec: false,
        size: 0,
        inspectable: false,
      });
    } else if (oldPair && curRec) {
      const oldSha = oldPair[0] || null;
      const oldExec = Boolean(oldPair[1]);
      const newSha = curRec.sha || null;
      const newExec = Boolean(curRec.exec);
      const contentChanged = oldSha !== newSha;
      const execChanged = oldExec !== newExec;
      if (!contentChanged && !execChanged) continue;
      // If SKILL.md only changed text and its text diff is already rendered, skip duplicate row unless +x changed too.
      if (rel === "SKILL.md" && hasTextDiff && !execChanged) continue;
      fileChanges.push({
        path: rel,
        kind: "modified",
        contentChanged,
        execChanged,
        oldSha,
        newSha,
        oldExec,
        newExec,
        size: curRec.size ?? 0,
        inspectable: true,
      });
    }
  }
  return { hasTextDiff, textDiff, fileChanges };
}

export function pickDefaultSkillSelectionKey(skillsData, currentKey = "") {
  const skills = Array.isArray(skillsData?.skills) ? skillsData.skills : [];
  const packs = Array.isArray(skillsData?.packs) ? skillsData.packs : [];
  const validKeys = new Set([
    ...skills.map((s) => `skill:${s.dir}`),
    ...packs.map((p) => `pack:${p.name}`),
  ]);
  if (currentKey && validKeys.has(currentKey)) return currentKey;
  const needsReview = skills.find((s) => s.status === "changed" || s.status === "new");
  if (needsReview) return `skill:${needsReview.dir}`;
  if (skills.length) return `skill:${skills[0].dir}`;
  if (packs.length) return `pack:${packs[0].name}`;
  return "";
}

export function renderSkillsTabViewHtml(
  skillsData,
  {
    hasSession = false,
    selectedKey = "",
    selectedFilePath = "SKILL.md",
    fileView = null,
    fileLoading = false,
    fileError = "",
    statusNotice = "",
    statusTone = "",
    externalBannerHtml = "",
  } = {}
) {
  if (!skillsData || typeof skillsData !== "object") {
    return `<div class="prompts-loading">Loading skills &amp; tool packs…</div>`;
  }
  const skills = Array.isArray(skillsData.skills) ? skillsData.skills : [];
  const packs = Array.isArray(skillsData.packs) ? skillsData.packs : [];
  const editable = Boolean(skillsData.editable_by_viewer);
  const homeDir = skillsData.home || "~/.agents/skills";
  const effectiveKey = pickDefaultSkillSelectionKey(skillsData, selectedKey);

  const approvedCount = skills.filter((s) => s.status === "approved" && !s.differs).length;
  const pendingCount = skills.filter((s) => s.status === "new" || s.status === "changed").length;

  const statusBadgeForSkill = (s) => {
    if (s.status === "approved" && s.differs) return `<span class="chip warn">clone differs · omitted</span>`;
    if (s.status === "approved") return `<span class="chip good">in prompt</span>`;
    if (s.status === "changed") return `<span class="chip warn">changed · paused</span>`;
    if (s.status === "new") return `<span class="chip accent">new · unapproved</span>`;
    return `<span class="chip bad">invalid</span>`;
  };

  const listItemsHtml =
    skills.length || packs.length
      ? [
          ...skills.map((s) => {
            const key = `skill:${s.dir}`;
            const isSel = key === effectiveKey;
            const summary = s.description || s.error || "";
            return `
              <button type="button" class="prompts-file-pill skills-item-pill ${isSel ? "active" : ""}" data-select-skill-item="${escapeHtml(key)}" title="${escapeHtml(s.dir || "")}">
                <span class="prompts-file-pill-name"><code>${escapeHtml(s.name || baseName(s.dir))}</code></span>
                <span class="skills-pill-summary">${escapeHtml(summary)}</span>
                <span class="prompts-file-pill-badges">
                  <span class="chip muted-chip">${escapeHtml(s.scope === "project" ? "project" : "home")}</span>
                  ${statusBadgeForSkill(s)}
                </span>
              </button>
            `;
          }),
          ...packs.map((p) => {
            const key = `pack:${p.name}`;
            const isSel = key === effectiveKey;
            const toolCount = Array.isArray(p.tools) ? p.tools.length : 0;
            return `
              <button type="button" class="prompts-file-pill skills-item-pill ${isSel ? "active" : ""}" data-select-skill-item="${escapeHtml(key)}" title="Built-in tool pack: ${escapeHtml(p.name)}">
                <span class="prompts-file-pill-name"><code>${escapeHtml(p.name)}</code></span>
                <span class="skills-pill-summary">${escapeHtml(p.about || "")}</span>
                <span class="prompts-file-pill-badges">
                  <span class="chip">built-in pack</span>
                  <span class="chip good">${toolCount} tool${toolCount === 1 ? "" : "s"}</span>
                </span>
              </button>
            `;
          }),
        ].join("")
      : `<div class="inspector-muted">No skills in <code>${escapeHtml(homeDir)}</code>${hasSession ? " or this project" : ""} and no tool packs enabled.</div>`;

  let detailHtml = "";
  if (effectiveKey.startsWith("pack:")) {
    const packName = effectiveKey.slice("pack:".length);
    const pack = packs.find((p) => p.name === packName);
    if (pack) {
      const tools = Array.isArray(pack.tools) ? pack.tools : [];
      detailHtml = `
        <div class="skills-detail-card">
          <div class="prompts-meta-row">
            <span class="prompts-file-pill-name"><code>${escapeHtml(pack.name)}</code></span>
            <span class="chip">built-in tool pack</span>
            <span class="chip good">always available</span>
            <span class="chip">${tools.length} tool${tools.length === 1 ? "" : "s"}</span>
          </div>
          ${pack.about ? `<p class="prompts-hint">${escapeHtml(pack.about)}</p>` : ""}
          <div class="prompts-meta-bar">
            <span>Costs one line in <code>open_pack</code> until opened; agents call its tools via <code>pack_call(pack="${escapeHtml(pack.name)}", tool=..., args={...})</code>.</span>
          </div>
          <div class="skills-pack-tools">
            ${
              tools.length
                ? tools
                    .map(
                      (t) => `
                        <div class="skills-pack-tool-row">
                          <code>${escapeHtml(t.name || "")}</code>
                          <span>${escapeHtml(t.description || "")}</span>
                        </div>
                      `
                    )
                    .join("")
                : `<div class="inspector-muted">No tools in pack.</div>`
            }
          </div>
        </div>
      `;
    }
  } else if (effectiveKey.startsWith("skill:")) {
    const dir = effectiveKey.slice("skill:".length);
    const skill = skills.find((s) => s.dir === dir);
    if (skill) {
      const files = Array.isArray(skill.files) ? skill.files : [];
      const activeFile =
        files.find((f) => f.path === selectedFilePath)?.path ||
        (files.some((f) => f.path === "SKILL.md") ? "SKILL.md" : files[0]?.path || "SKILL.md");

      const changes = computeSkillChanges(skill);
      const changedPathsSet = new Set(changes.fileChanges.map((fc) => fc.path));
      if (changes.hasTextDiff) changedPathsSet.add("SKILL.md");

      let statusBannerHtml = "";
      if (skill.status === "invalid") {
        statusBannerHtml = `<div class="notice-row warn">⚠ Invalid skill — cannot be approved: ${escapeHtml(skill.error || "invalid skill folder")}</div>`;
      } else if (skill.status === "new") {
        statusBannerHtml = `<div class="notice-row">Not in any session's prompt yet. Review <code>SKILL.md</code> and every file in this folder before approving.</div>`;
      } else if (skill.status === "changed") {
        const who = skill.approved?.by || "owner";
        const when = skill.approved?.at ? ` on ${String(skill.approved.at).slice(0, 10)}` : "";
        statusBannerHtml = `<div class="notice-row warn">⚠ Changed on disk since <code>${escapeHtml(who)}</code> approved it${escapeHtml(when)} — withheld from prompts until re-approved.</div>`;
      } else if (skill.status === "approved" && skill.differs) {
        const who = skill.approved?.by || "owner";
        const when = skill.approved?.at ? ` on ${String(skill.approved.at).slice(0, 10)}` : "";
        statusBannerHtml = `<div class="notice-row warn">⚠ Not in this session's prompt: its own copy differs from the approved skill (approved by <code>${escapeHtml(who)}</code>${escapeHtml(when)}).</div>`;
      } else if (skill.status === "approved") {
        const who = skill.approved?.by || "owner";
        const when = skill.approved?.at ? ` on ${String(skill.approved.at).slice(0, 10)}` : "";
        statusBannerHtml = `<div class="prompts-meta-bar"><span>Approved by <code>${escapeHtml(who)}</code>${escapeHtml(when)} · 1 line in <code>&lt;skills&gt;</code></span></div>`;
      }

      const changesHtml =
        skill.status === "changed" && (changes.hasTextDiff || changes.fileChanges.length)
          ? `
            <div class="skills-changes-box">
              <div class="assembled-box-label">Changes since approved (${formatShortSha(skill.approved?.sha)} → ${formatShortSha(skill.sha)})</div>
              ${
                changes.fileChanges.length
                  ? `
                    <ul class="skills-file-diff-list">
                      ${changes.fileChanges
                        .map((fc) => {
                          const tags = [];
                          if (fc.kind === "added") tags.push(`<span class="chip accent">+ added</span>`);
                          else if (fc.kind === "removed") tags.push(`<span class="chip bad">− removed</span>`);
                          else {
                            if (fc.contentChanged) {
                              tags.push(
                                `<span class="chip warn">content ${escapeHtml(formatShortSha(fc.oldSha))} → ${escapeHtml(formatShortSha(fc.newSha))}</span>`
                              );
                            }
                            if (fc.execChanged) {
                              tags.push(
                                `<span class="chip warn">mode ${fc.oldExec ? "+x" : "−x"} → ${fc.newExec ? "+x" : "−x"}</span>`
                              );
                            }
                          }
                          return `
                            <li class="skills-file-diff-row">
                              <code>${escapeHtml(fc.path)}</code>
                              <span class="skills-file-diff-tags">${tags.join(" ")}</span>
                              ${
                                fc.inspectable
                                  ? `<button type="button" class="secondary-btn compact-btn" data-select-skill-file="${escapeHtml(fc.path)}">Inspect</button>`
                                  : ""
                              }
                            </li>
                          `;
                        })
                        .join("")}
                    </ul>
                  `
                  : ""
              }
              ${changes.hasTextDiff ? renderUnifiedDiffHtml(changes.textDiff) : ""}
            </div>
          `
          : "";

      const filesPillsHtml = files.length
        ? `
          <div class="skills-files-bar" role="tablist" aria-label="Files in skill folder">
            ${files
              .map((f) => {
                const isFileSel = f.path === activeFile;
                const isModified = changedPathsSet.has(f.path);
                return `
                  <button
                    type="button"
                    class="skills-subfile-btn ${isFileSel ? "active" : ""} ${isModified ? "modified" : ""}"
                    data-select-skill-file="${escapeHtml(f.path)}"
                    title="${escapeHtml(f.path)} (${formatByteSize(f.size)}, sha ${formatShortSha(f.sha)})"
                  >
                    <code>${escapeHtml(f.path)}</code>
                    <span class="skills-subfile-meta">${escapeHtml(formatByteSize(f.size))}${f.exec ? " · +x" : ""}</span>
                  </button>
                `;
              })
              .join("")}
          </div>
        `
        : "";

      let fileContentHtml = "";
      if (activeFile === "SKILL.md" && (skill.text || !files.length)) {
        fileContentHtml = `<pre class="assembled-pre skills-file-pre">${escapeHtml(revealInvisibleChars(skill.text || ""))}</pre>`;
      } else if (fileLoading) {
        fileContentHtml = `<div class="prompts-loading">Loading <code>${escapeHtml(activeFile)}</code>…</div>`;
      } else if (fileError) {
        fileContentHtml = `<div class="notice-row warn">⚠ ${escapeHtml(fileError)}</div>`;
      } else if (fileView && fileView.path === activeFile) {
        if (fileView.error || fileView.exists === false) {
          fileContentHtml = `<div class="notice-row warn">⚠ Could not read <code>${escapeHtml(activeFile)}</code>: ${escapeHtml(fileView.error || "file could not be read")}</div>`;
        } else {
          fileContentHtml = `
            ${fileView.truncated ? `<div class="notice-row warn">⚠ File preview truncated at 256 KB.</div>` : ""}
            <pre class="assembled-pre skills-file-pre">${escapeHtml(revealInvisibleChars(fileView.text || ""))}</pre>
          `;
        }
      } else {
        fileContentHtml = `<div class="prompts-loading">Select a file above to inspect its contents.</div>`;
      }

      const canApprove = editable && (skill.status === "new" || skill.status === "changed");
      const canRevoke =
        editable && (skill.status === "approved" || skill.status === "changed" || Boolean(skill.approved));

      detailHtml = `
        <div class="skills-detail-card">
          <div class="prompts-meta-row">
            <span class="prompts-file-pill-name"><code>${escapeHtml(skill.name || baseName(skill.dir))}</code></span>
            <span class="chip muted-chip">${escapeHtml(skill.scope === "project" ? "project skill" : "home skill")}</span>
            ${statusBadgeForSkill(skill)}
            <code class="prompts-path-code" title="${escapeHtml(skill.dir || "")}">${escapeHtml(skill.dir || "")}</code>
            ${skill.sha ? `<span class="chip" title="Tree SHA-256 (all files &amp; +x bits): ${escapeHtml(skill.sha)}">tree ${escapeHtml(formatShortSha(skill.sha))}</span>` : ""}
            ${!editable ? `<span class="chip warn">Owner-only (Sylvia)</span>` : `<span class="chip good">owner</span>`}
          </div>
          ${skill.description ? `<p class="prompts-hint">${escapeHtml(skill.description)}</p>` : ""}
          ${externalBannerHtml}
          ${statusBannerHtml}
          ${changesHtml}
          ${filesPillsHtml}
          ${fileContentHtml}
          <div id="pm-status-row" class="notice-row ${statusTone} ${statusNotice ? "" : "hidden"}">${escapeHtml(statusNotice)}</div>
          <div class="prompts-foot">
            <span class="prompts-shortcut-hint">${
              editable
                ? "Approval hashes every file path, content & +x bit in the folder"
                : "Owner-only (Sylvia) — read-only inspection"
            }</span>
            <div style="display:inline-flex;gap:8px;flex-wrap:wrap;">
              ${
                canRevoke
                  ? `<button type="button" class="danger-btn" id="pm-revoke-skill-btn" data-skill-dir="${escapeHtml(skill.dir)}">Revoke</button>`
                  : ""
              }
              ${
                canApprove
                  ? `<button type="button" class="primary-btn" id="pm-approve-skill-btn" data-skill-dir="${escapeHtml(skill.dir)}" data-skill-sha="${escapeHtml(skill.sha || "")}">${
                      skill.status === "changed" ? "Re-approve skill" : "Approve skill"
                    }</button>`
                  : ""
              }
            </div>
          </div>
        </div>
      `;
    }
  }

  return `
    <div class="prompts-meta-bar">
      <span>home: <code>${escapeHtml(homeDir)}</code></span>
      <span>${hasSession ? "project: <code>.agents/skills</code>, <code>.claude/skills</code>" : "(open a session to also inspect project skills)"}</span>
      <span class="chip good">${approvedCount} approved</span>
      ${pendingCount > 0 ? `<span class="chip warn">${pendingCount} awaiting approval</span>` : ""}
      ${packs.length > 0 ? `<span class="chip">${packs.length} built-in pack${packs.length === 1 ? "" : "s"}</span>` : ""}
    </div>
    <div class="prompts-file-list">${listItemsHtml}</div>
    ${detailHtml}
  `;
}

// ============================================================================
// Vision Base64 Collapsing for Assembled Prompt Viewer (#261)
// ============================================================================
const DATA_IMAGE_B64_RE = /data:(image\/[a-zA-Z0-9.+-]+);base64,([A-Za-z0-9+/=\r\n]+)/g;

function estimateBase64Bytes(b64) {
  const clean = String(b64 || "").replace(/\s+/g, "");
  if (!clean) return 0;
  const padding = clean.endsWith("==") ? 2 : clean.endsWith("=") ? 1 : 0;
  return Math.max(0, Math.floor((clean.length * 3) / 4) - padding);
}

export function formatCollapsedImageTag(mime, approxBytes) {
  return `[inline base64 image · ${mime || "image/unknown"} · ~${formatByteSize(approxBytes)} — collapsed]`;
}

export function collapseDataImageUrl(str) {
  if (typeof str !== "string" || !str.includes("data:image/")) return str;
  return str.replace(DATA_IMAGE_B64_RE, (_full, mime, payload) => {
    const bytes = estimateBase64Bytes(payload);
    return formatCollapsedImageTag(mime, bytes);
  });
}

/**
 * Recursively sanitize provider message payloads before rendering in the DOM,
 * collapsing any inline base64 `data:image/...;base64,...` strings or Anthropic
 * `{ type: "image", source: { type: "base64", media_type, data } }` blocks so
 * multi-megabyte vision payloads never freeze the browser.
 */
export function sanitizePromptForDisplay(value) {
  if (typeof value === "string") {
    return collapseDataImageUrl(value);
  }
  if (Array.isArray(value)) {
    return value.map((item) => sanitizePromptForDisplay(item));
  }
  if (value && typeof value === "object") {
    if (
      value.type === "image" &&
      value.source &&
      typeof value.source === "object" &&
      value.source.type === "base64" &&
      typeof value.source.data === "string"
    ) {
      const mime = value.source.media_type || "image/unknown";
      const bytes = estimateBase64Bytes(value.source.data);
      return {
        ...value,
        source: {
          ...value.source,
          data: formatCollapsedImageTag(mime, bytes),
        },
      };
    }
    const out = {};
    for (const [k, v] of Object.entries(value)) {
      if (k === "url" && typeof v === "string" && v.startsWith("data:image/")) {
        out[k] = collapseDataImageUrl(v);
      } else {
        out[k] = sanitizePromptForDisplay(v);
      }
    }
    return out;
  }
  return value;
}

function renderMessageContentHtml(content) {
  if (typeof content === "string") {
    const safe = collapseDataImageUrl(content);
    return `<pre class="assembled-pre">${escapeHtml(safe)}</pre>`;
  }
  if (Array.isArray(content)) {
    return content
      .map((part) => {
        if (!part || typeof part !== "object") {
          return `<pre class="assembled-pre">${escapeHtml(collapseDataImageUrl(String(part ?? "")))}</pre>`;
        }
        if (part.type === "text" && typeof part.text === "string") {
          return `<pre class="assembled-pre">${escapeHtml(collapseDataImageUrl(part.text))}</pre>`;
        }
        if (part.type === "image_url") {
          const rawUrl = typeof part.image_url === "string" ? part.image_url : part.image_url?.url || "";
          const collapsed = collapseDataImageUrl(rawUrl);
          return `<div class="assembled-img-part"><span class="chip accent">image_url</span> <code>${escapeHtml(collapsed)}</code></div>`;
        }
        if (part.type === "image" && part.source?.type === "base64") {
          const mime = part.source.media_type || "image/unknown";
          const bytes = estimateBase64Bytes(part.source.data || "");
          return `<div class="assembled-img-part"><span class="chip accent">image</span> <code>${escapeHtml(formatCollapsedImageTag(mime, bytes))}</code></div>`;
        }
        const sanitized = sanitizePromptForDisplay(part);
        return `<pre class="assembled-pre">${escapeHtml(JSON.stringify(sanitized, null, 2))}</pre>`;
      })
      .join("");
  }
  if (content && typeof content === "object") {
    return `<pre class="assembled-pre">${escapeHtml(JSON.stringify(sanitizePromptForDisplay(content), null, 2))}</pre>`;
  }
  return `<span class="inspector-muted">(empty)</span>`;
}

export function renderAssembledPromptHtml(data) {
  if (!data || typeof data !== "object") {
    return `<div class="notice-row">No assembled prompt data available.</div>`;
  }
  const live = Boolean(data.live_turn);
  const ctx = data.context || {};
  const ctxFiles = Array.isArray(ctx.files) ? ctx.files : [];
  const ctxSkills = Array.isArray(ctx.skills) ? ctx.skills : [];
  const tools = Array.isArray(data.tools) ? data.tools : [];
  const messages = Array.isArray(data.messages) ? data.messages : [];
  const systemText = collapseDataImageUrl(String(data.system || ""));

  const filesHtml = ctxFiles.length
    ? `
      <ul class="assembled-files-list">
        ${ctxFiles
          .map(
            (f) => `
              <li class="assembled-file-row">
                <span class="chip ${f.kind === "house" ? "accent" : ""}">${escapeHtml(f.kind || "file")}</span>
                <code class="assembled-file-path" title="${escapeHtml(f.path || "")}">${escapeHtml(f.path || "")}</code>
                <span class="chip" title="SHA-256: ${escapeHtml(f.sha || "")}">${escapeHtml(formatShortSha(f.sha))}</span>
                ${f.truncated ? `<span class="chip warn">truncated</span>` : ""}
              </li>
            `
          )
          .join("")}
      </ul>
    `
    : `<div class="inspector-muted" style="font-size:12.5px;">No house rules or project instruction files included in this prompt.</div>`;

  const toolsHtml = tools.length
    ? tools
        .map((t) => {
          const fn = t?.function && typeof t.function === "object" ? t.function : t || {};
          const name = fn.name || t?.name || "tool";
          const desc = fn.description || "";
          const params = fn.parameters || t?.input_schema || null;
          return `
            <details class="assembled-sub-details">
              <summary>
                <code>${escapeHtml(name)}</code>
                ${desc ? `<span class="assembled-tool-desc">${escapeHtml(desc.length > 90 ? `${desc.slice(0, 87)}…` : desc)}</span>` : ""}
              </summary>
              ${params ? `<pre class="assembled-pre">${escapeHtml(JSON.stringify(sanitizePromptForDisplay(params), null, 2))}</pre>` : `<div class="inspector-muted" style="padding:6px 8px;">No parameter schema.</div>`}
            </details>
          `;
        })
        .join("")
    : `<div class="inspector-muted" style="padding:8px;">No tool schemas attached.</div>`;

  const messagesHtml = messages.length
    ? messages
        .map((m, idx) => {
          const role = m?.role || "unknown";
          const roleCls = role === "system" ? "accent" : role === "assistant" ? "good" : role === "tool" ? "warn" : "";
          const toolCalls = Array.isArray(m?.tool_calls) ? m.tool_calls : [];
          const tcHtml = toolCalls.length
            ? `<pre class="assembled-pre">${escapeHtml(JSON.stringify(sanitizePromptForDisplay(toolCalls), null, 2))}</pre>`
            : "";
          return `
            <div class="assembled-msg-card">
              <div class="assembled-msg-head">
                <span class="chip ${roleCls}">#${idx} ${escapeHtml(role)}</span>
                ${m?.tool_call_id ? `<code style="font-size:11px;color:var(--muted);">${escapeHtml(m.tool_call_id)}</code>` : ""}
              </div>
              ${renderMessageContentHtml(m?.content)}
              ${tcHtml}
            </div>
          `;
        })
        .join("")
    : `<div class="inspector-muted" style="padding:8px;">No messages in assembled prompt.</div>`;

  return `
    <div class="assembled-wrap">
      <div class="assembled-status-bar">
        <span class="chip ${live ? "accent" : "good"}">${live ? "Snapshot of running turn" : "Fresh preview for next turn"}</span>
        ${
          ctx.base
            ? `<span class="chip" title="Base prompt SHA-256: ${escapeHtml(ctx.base.sha || "")}">base: ${ctx.base.is_default ? "default" : "custom"} (${escapeHtml(formatShortSha(ctx.base.sha))})</span>`
            : ""
        }
        ${ctx.loaded ? `<span class="assembled-meta-note">Loaded ${escapeHtml(formatClock(ctx.loaded))}</span>` : ""}
        <button type="button" class="secondary-btn compact-btn" id="btn-refresh-assembled" style="margin-left:auto;">↻ Refresh</button>
      </div>
      ${ctx.error ? `<div class="notice-row warn">⚠ Context load error: ${escapeHtml(ctx.error)}</div>` : ""}
      <div class="assembled-files-box">
        <div class="assembled-box-label">Loaded context files (${ctxFiles.length})</div>
        ${filesHtml}
        ${
          ctxSkills.length
            ? `
              <div class="assembled-box-label" style="margin-top:8px;">Approved skills in prompt (${ctxSkills.length})</div>
              <ul class="assembled-files-list">
                ${ctxSkills
                  .map(
                    (sk) => `
                      <li class="assembled-file-row">
                        <span class="chip good">skill</span>
                        <code>${escapeHtml(sk.name || "")}</code>
                        <code class="assembled-file-path" title="${escapeHtml(sk.path || "")}">${escapeHtml(sk.path || "")}</code>
                        <span class="chip" title="Tree SHA-256: ${escapeHtml(sk.sha || "")}">${escapeHtml(formatShortSha(sk.sha))}</span>
                      </li>
                    `
                  )
                  .join("")}
              </ul>
            `
            : ""
        }
      </div>
      <details class="assembled-section" open>
        <summary>
          <span>System Prompt</span>
          <span class="chip">${systemText.length.toLocaleString("en-US")} chars</span>
        </summary>
        <div class="assembled-section-body">
          <pre class="assembled-pre">${escapeHtml(systemText)}</pre>
        </div>
      </details>
      <details class="assembled-section">
        <summary>
          <span>Tools</span>
          <span class="chip">${tools.length}</span>
        </summary>
        <div class="assembled-section-body assembled-tools-list">${toolsHtml}</div>
      </details>
      <details class="assembled-section" open>
        <summary>
          <span>Messages</span>
          <span class="chip">${messages.length}</span>
        </summary>
        <div class="assembled-section-body assembled-msgs-list">${messagesHtml}</div>
      </details>
    </div>
  `;
}

// ============================================================================
// Header Badge & Right Inspector Project State Card
// ============================================================================
export function renderPromptButtonBadgeHtml(active) {
  const ps = active?.project_status;
  if (!ps || typeof ps !== "object") return "";
  const pending = Number(ps.pending_proposals || 0);
  const stale = Number(ps.stale_refs || 0);
  if (pending <= 0 && stale <= 0) return "";
  const cls = pending > 0 ? "accent" : "warn";
  const count = pending > 0 ? pending : stale;
  const parts = [];
  if (pending > 0) parts.push(`${pending} pending proposal${pending === 1 ? "" : "s"}`);
  if (stale > 0) parts.push(`${stale} stale ref${stale === 1 ? "" : "s"}`);
  return `<span class="prompt-btn-badge ${cls}" title="${escapeHtml(parts.join(" · "))}">${count}</span>`;
}

export function renderInspectorProjectStateHtml(active, state) {
  if (!active) return "";
  const isSandboxed = active.placement?.kind === "sandbox";
  const ps = active.project_status || { pending_proposals: 0, stale_refs: null };
  const proposals = state?.proposalsBySession?.get?.(active.id) || [];
  const pending = proposals.filter((p) => p && p.state === "pending");
  const autoApplied = proposals.filter((p) => p && p.state === "accepted" && p.auto === true).slice(0, 5);
  const projErr = state?.projectErrorsBySession?.get?.(active.id) || null;

  const pendingCount = Math.max(Number(ps.pending_proposals || 0), pending.length);
  const staleCount = ps.stale_refs;

  const statusChips = [
    pendingCount > 0
      ? `<span class="chip accent" title="Pending AGENTS.md proposals">${pendingCount} pending</span>`
      : "",
    typeof staleCount === "number" && staleCount > 0
      ? `<span class="chip warn" title="Missing file references in AGENTS.md">${staleCount} stale</span>`
      : typeof staleCount === "number" && staleCount === 0 && !isSandboxed
      ? `<span class="chip good" title="No missing file refs in AGENTS.md">clean</span>`
      : "",
  ]
    .filter(Boolean)
    .join("");

  const runDisabled = isSandboxed || active.state === "running";
  const runTitle = isSandboxed
    ? "Project-state pass is disabled in sandboxed sessions"
    : active.state === "running"
    ? "Wait for current turn to finish"
    : "Run project-state pass now to refresh AGENTS.md";

  const errHtml = projErr
    ? `
      <div class="notice-row warn project-err-banner">
        <span>⚠ Project state: ${escapeHtml(projErr.error || "Pass failed")}</span>
        <button type="button" class="ghost-btn compact-btn" data-dismiss-project-error="${escapeHtml(active.id)}" aria-label="Dismiss error" style="min-height:20px;padding:0 5px;">✕</button>
      </div>
    `
    : "";

  const sandboxNoteHtml = isSandboxed
    ? `<div class="inspector-empty">Auto project-state pass is disabled in sandboxed sessions (edits to <code>AGENTS.md</code> merge with your sandbox).</div>`
    : "";

  const pendingCardsHtml = pending
    .map((p) => {
      const fileLabel = baseName(p.path) || "AGENTS.md";
      const isNewFile = p.base_sha === null || p.base_sha === undefined;
      const staleList = Array.isArray(p.stale) ? p.stale : [];
      const staleFixHtml = staleList.length
        ? `
          <div class="proposal-stale-note">
            <span>Stale refs addressed:</span>
            ${staleList
              .map((m) => `<code>${escapeHtml(m.ref)}${m.line != null ? `:${m.line}` : ""}</code>`)
              .join(" ")}
          </div>
        `
        : "";
      const fullKey = `prop-full:${p.id}`;
      const isFullOpen = state?.openDetails?.has?.(fullKey);
      return `
        <div class="proposal-card proposal-pending" data-proposal-id="${escapeHtml(p.id)}">
          <div class="proposal-head">
            <span class="proposal-path" title="${escapeHtml(p.path || "")}">
              <code>${escapeHtml(fileLabel)}</code>
              ${isNewFile ? `<span class="chip accent">New file</span>` : ""}
            </span>
            ${p.model ? `<span class="proposal-model">${escapeHtml(p.model)}</span>` : ""}
          </div>
          ${renderProposalReasonHtml(p)}
          ${
            p.tainted
              ? `<div class="proposal-taint-warn"><span class="chip warn">⚠ From tainted session — verify carefully</span></div>`
              : ""
          }
          ${p.note ? `<div class="proposal-stale-note">${escapeHtml(p.note)}</div>` : ""}
          ${staleFixHtml}
          <div class="proposal-diff-box">${renderUnifiedDiffHtml(p.diff || "")}</div>
          <details class="proposal-full-details" data-detail-key="${escapeHtml(fullKey)}" ${isFullOpen ? "open" : ""}>
            <summary>View full proposed file</summary>
            <pre class="assembled-pre proposal-full-pre">${escapeHtml(p.proposed_text || "")}</pre>
          </details>
          <div class="notice-row warn hidden proposal-err-slot" data-proposal-err="${escapeHtml(p.id)}"></div>
          <div class="proposal-actions">
            <button type="button" class="good-btn compact-btn" data-accept-proposal="${escapeHtml(p.id)}">Accept</button>
            <button type="button" class="secondary-btn compact-btn" data-dismiss-proposal="${escapeHtml(p.id)}">Dismiss</button>
          </div>
        </div>
      `;
    })
    .join("");

  const autoRowsHtml = autoApplied
    .map((p) => {
      const fileLabel = baseName(p.path) || "AGENTS.md";
      const detKey = `prop-auto:${p.id}`;
      const isOpen = state?.openDetails?.has?.(detKey);
      return `
        <details class="proposal-auto-row" data-proposal-id="${escapeHtml(p.id)}" data-detail-key="${escapeHtml(detKey)}" ${isOpen ? "open" : ""}>
          <summary>
            <span class="proposal-auto-title">Auto-updated <code>${escapeHtml(fileLabel)}</code>${p.model ? ` · ${escapeHtml(p.model)}` : ""}</span>
            <span class="proposal-auto-time">${escapeHtml(formatClock(p.decided_at || p.created))}</span>
          </summary>
          <div class="proposal-auto-body">
            <div class="proposal-diff-box">${renderUnifiedDiffHtml(p.diff || "")}</div>
            <div class="notice-row warn hidden proposal-err-slot" data-proposal-err="${escapeHtml(p.id)}"></div>
            <div class="proposal-actions">
              <button type="button" class="danger-btn compact-btn" data-revert-proposal="${escapeHtml(p.id)}">Revert</button>
            </div>
          </div>
        </details>
      `;
    })
    .join("");

  const emptyNoteHtml =
    !isSandboxed && !pendingCardsHtml && !autoRowsHtml
      ? `<div class="inspector-empty">No pending <code>AGENTS.md</code> proposals. Click <strong>↻ Update state</strong> to run a pass now.</div>`
      : "";

  const badgeHtml = renderPromptButtonBadgeHtml(active);

  return `
    <div class="inspector-section" id="inspector-project-state-section">
      <div class="inspector-heading">
        <span style="display:inline-flex;align-items:center;gap:6px;flex-wrap:wrap;">
          <span>Project &amp; Prompts</span>
          ${statusChips}
        </span>
        <span class="project-state-head-actions">
          <button type="button" class="secondary-btn compact-btn" id="btn-open-prompts" title="System prompt, skills, house rules, AGENTS.md &amp; exact model view">Prompts…<span id="prompts-btn-badge-slot">${badgeHtml}</span></button>
          <button type="button" class="secondary-btn compact-btn job-mini-btn" id="btn-run-project-state" ${runDisabled ? "disabled" : ""} title="${escapeHtml(runTitle)}">↻ Update state</button>
        </span>
      </div>
      ${errHtml}
      ${sandboxNoteHtml}
      <div id="project-state-run-msg" class="notice-row hidden" style="font-size:11.5px;padding:6px 8px;"></div>
      ${pendingCardsHtml}
      ${autoRowsHtml ? `<div class="proposal-auto-list">${autoRowsHtml}</div>` : ""}
      ${emptyNoteHtml}
    </div>
  `;
}

export function upsertSessionProposal(state, proposal) {
  if (!state || !proposal?.id || !proposal?.session) return;
  if (!state.proposalsBySession) state.proposalsBySession = new Map();
  const list = [...(state.proposalsBySession.get(proposal.session) || [])];
  const idx = list.findIndex((p) => p.id === proposal.id);
  if (idx >= 0) list[idx] = { ...list[idx], ...proposal };
  else list.unshift(proposal);
  list.sort((a, b) => String(b.created || "").localeCompare(String(a.created || "")));
  state.proposalsBySession.set(proposal.session, list);
}

export function patchSessionProposal(state, id, patch) {
  if (!state?.proposalsBySession || !id || !patch) return null;
  for (const [sid, list] of state.proposalsBySession.entries()) {
    const idx = list.findIndex((p) => p.id === id);
    if (idx >= 0) {
      const next = [...list];
      next[idx] = { ...next[idx], ...patch };
      state.proposalsBySession.set(sid, next);
      return sid;
    }
  }
  return null;
}

export function wireInspectorProjectState(root, container, ctx, active, { onUpdate } = {}) {
  if (!root || !active) return;
  const { api, state, refreshSession } = ctx;

  for (const sel of ["#btn-open-prompts", "#btn-inspector-edit-files"]) {
    const btn = root.querySelector(sel);
    if (btn && !btn._ligandWired) {
      btn._ligandWired = true;
      btn.addEventListener("click", () => {
        openPromptsModal(ctx, { session: active, initialTab: "project", container });
      });
    }
  }

  const runBtn = root.querySelector("#btn-run-project-state");
  if (runBtn && !runBtn._ligandWired) {
    runBtn._ligandWired = true;
    runBtn.addEventListener("click", async () => {
      runBtn.disabled = true;
      const msgEl = root.querySelector("#project-state-run-msg");
      if (msgEl) {
        msgEl.textContent = "Running project-state pass…";
        msgEl.className = "notice-row";
      }
      try {
        const res = await api.runSessionProjectState(active.id);
        if (res?.proposal) {
          upsertSessionProposal(state, res.proposal);
          state.projectErrorsBySession?.delete?.(active.id);
          await refreshSession(active.id);
          onUpdate?.();
        } else if (msgEl) {
          msgEl.textContent = "AGENTS.md is already up to date (no changes needed).";
          msgEl.className = "notice-row";
          runBtn.disabled = active.state === "running" || active.placement?.kind === "sandbox";
        }
      } catch (err) {
        if (msgEl) {
          msgEl.textContent = `⚠ ${err?.message || "Project-state pass failed"}`;
          msgEl.className = "notice-row warn";
        }
        runBtn.disabled = active.state === "running" || active.placement?.kind === "sandbox";
      }
    });
  }

  root.querySelectorAll("[data-dismiss-project-error]").forEach((btn) => {
    if (btn._ligandWired) return;
    btn._ligandWired = true;
    btn.addEventListener("click", () => {
      const sid = btn.getAttribute("data-dismiss-project-error");
      if (sid) state.projectErrorsBySession?.delete?.(sid);
      onUpdate?.();
    });
  });

  const handleProposalAction = (selector, attr, actionFn, staleVerb) => {
    root.querySelectorAll(selector).forEach((btn) => {
      if (btn._ligandWired) return;
      btn._ligandWired = true;
      btn.addEventListener("click", async (e) => {
        e.stopPropagation();
        const pid = btn.getAttribute(attr);
        if (!pid) return;
        const card = btn.closest("[data-proposal-id]");
        const errEl = card?.querySelector(`[data-proposal-err]`);
        errEl?.classList.add("hidden");
        btn.disabled = true;
        try {
          const updated = await actionFn(pid);
          if (updated?.id) {
            upsertSessionProposal(state, updated);
          }
          await refreshSession(active.id);
          onUpdate?.();
        } catch (err) {
          if (errEl) {
            errEl.textContent =
              err?.status === 409
                ? `⚠ ${err.message || `File changed on disk before ${staleVerb}`} — open Edit files to inspect.`
                : `⚠ ${err?.message || `Could not ${staleVerb} proposal.`}`;
            errEl.classList.remove("hidden");
          }
          btn.disabled = false;
        }
      });
    });
  };

  handleProposalAction("[data-accept-proposal]", "data-accept-proposal", (pid) => api.acceptProjectProposal(pid), "accept");
  handleProposalAction("[data-dismiss-proposal]", "data-dismiss-proposal", (pid) => api.dismissProjectProposal(pid), "dismiss");
  handleProposalAction("[data-revert-proposal]", "data-revert-proposal", (pid) => api.revertProjectProposal(pid), "revert");
}

// ============================================================================
// Tabbed "Prompts & Instructions" Modal
// ============================================================================
let activeModalListener = null;

/**
 * Notify an open Prompts modal of an incoming `prompt.updated` SSE event
 * without ever overwriting an active editor textarea.
 */
export function notifyPromptUpdated(evt) {
  if (typeof activeModalListener === "function") {
    try {
      activeModalListener(evt);
    } catch (_) {}
  }
}

export function openPromptsModal(ctx, { session = null, initialTab = "project", container = null } = {}) {
  const { api, openModal, closeModal, refreshSession } = ctx;
  const hasSession = Boolean(session && session.id);
  let currentTab =
    !hasSession && (initialTab === "project" || initialTab === "assembled") ? "house" : initialTab;

  // Per-tab cached state (kept across tab switches within this modal open)
  let projectFilesData = null;
  let selectedProjectPath = "";
  let creatingProjectPath = "";
  let projectStaleData = null;
  let houseData = null;
  let baseData = null;
  let skillsData = null;
  let selectedSkillKey = "";
  let selectedSkillFilePath = "SKILL.md";
  const skillFilesCache = new Map();
  let skillFileLoading = false;
  let skillFileError = "";
  let assembledData = null;

  let loadedSha = null;
  let conflictCurrent = null;
  let externalUpdateBanner = "";
  let statusNotice = "";
  let statusTone = ""; // "" | "good" | "warn"
  let loading = false;
  let loadSeq = 0;
  let lastLocalSave = { kind: "", at: 0 };

  const modalTitleStr = hasSession
    ? `Prompts & Instructions — ${session.handle || session.title || session.id}`
    : "Prompts & Instructions";

  const isModalStillOpen = () => {
    const backdrop = typeof document !== "undefined" ? document.getElementById("modal-backdrop") : null;
    return Boolean(backdrop && !backdrop.classList.contains("hidden") && document.getElementById("prompts-modal-root"));
  };

  activeModalListener = (evt) => {
    if (!isModalStillOpen()) {
      activeModalListener = null;
      return;
    }
    if (!evt || typeof evt !== "object") return;
    const isOwnRecentSave =
      evt.kind === lastLocalSave.kind && Date.now() - lastLocalSave.at < 1500 && (!evt.sha || evt.sha === loadedSha);
    if (isOwnRecentSave) return;
    let matchesCurrent = false;
    if (currentTab === "base" && evt.kind === "base" && (!evt.sha || evt.sha !== loadedSha)) matchesCurrent = true;
    if (currentTab === "house" && evt.kind === "house" && (!evt.sha || evt.sha !== loadedSha)) matchesCurrent = true;
    if (currentTab === "skills" && evt.kind === "skills") matchesCurrent = true;
    if (
      currentTab === "project" &&
      evt.kind === "project" &&
      (!evt.path || evt.path === selectedProjectPath) &&
      (!evt.sha || evt.sha !== loadedSha)
    ) {
      matchesCurrent = true;
    }
    if (matchesCurrent) {
      const bannerEl = document.getElementById("pm-external-update");
      if (bannerEl) {
        bannerEl.classList.remove("hidden");
      }
    }
  };

  const renderTabsHtml = () => {
    const pendingSkillsCount = Array.isArray(skillsData?.skills)
      ? skillsData.skills.filter((s) => s.status === "new" || s.status === "changed").length
      : 0;
    const tabs = [
      { id: "project", label: "Project Files", disabled: !hasSession },
      {
        id: "skills",
        label: pendingSkillsCount > 0 ? `Skills (${pendingSkillsCount})` : "Skills",
        disabled: false,
      },
      { id: "house", label: "House Rules", disabled: false },
      { id: "base", label: "Base Prompt", disabled: false },
      { id: "assembled", label: "Assembled Prompt", disabled: !hasSession },
    ];
    return `
      <div class="prompts-tabs" role="tablist" aria-label="Prompt layers">
        ${tabs
          .map(
            (t) => `
              <button
                type="button"
                role="tab"
                class="prompts-tab ${currentTab === t.id ? "active" : ""}"
                data-prompts-tab="${t.id}"
                aria-selected="${currentTab === t.id ? "true" : "false"}"
                ${t.disabled ? 'disabled title="Open a session to inspect project files or assembled prompt"' : ""}
              >${escapeHtml(t.label)}</button>
            `
          )
          .join("")}
      </div>
    `;
  };

  const renderConflictBarHtml = () => {
    if (!conflictCurrent) return "";
    return `
      <div class="notice-row warn prompts-conflict-bar" id="pm-conflict-bar">
        <span>⚠ File changed on disk (latest sha <code>${escapeHtml(formatShortSha(conflictCurrent.sha))}</code>).</span>
        <span style="display:inline-flex;gap:6px;flex-wrap:wrap;">
          <button type="button" class="secondary-btn compact-btn" id="pm-conflict-reload">Reload latest</button>
          <button type="button" class="danger-btn compact-btn" id="pm-conflict-overwrite">Overwrite with current sha</button>
        </span>
      </div>
    `;
  };

  const renderExternalBannerHtml = () => `
    <div class="notice-row warn prompts-conflict-bar ${externalUpdateBanner ? "" : "hidden"}" id="pm-external-update">
      <span>⚠ Updated externally — your editor text was preserved.</span>
      <button type="button" class="secondary-btn compact-btn" id="pm-reload-external">Reload latest</button>
    </div>
  `;

  const renderProjectTabHtml = () => {
    if (!projectFilesData) {
      return `<div class="prompts-loading">Loading project instruction files…</div>`;
    }
    const files = Array.isArray(projectFilesData.files) ? projectFilesData.files : [];
    const editable = Boolean(projectFilesData.editable_by_viewer);
    const selected = files.find((f) => f.path === selectedProjectPath) || files[0] || null;
    if (selected && selected.path !== selectedProjectPath) {
      selectedProjectPath = selected.path;
    }

    const fileListHtml = files.length
      ? files
          .map((f) => {
            const isSel = selected && f.path === selected.path;
            const isState = projectFilesData.state_file && f.path === projectFilesData.state_file;
            return `
              <button type="button" class="prompts-file-pill ${isSel ? "active" : ""}" data-select-proj-file="${escapeHtml(f.path)}" title="${escapeHtml(f.path)}">
                <span class="prompts-file-pill-name"><code>${escapeHtml(f.name)}</code></span>
                <span class="prompts-file-pill-dir">${escapeHtml(f.dir || "")}</span>
                <span class="prompts-file-pill-badges">
                  ${f.in_prompt ? `<span class="chip good">in prompt</span>` : ""}
                  ${isState ? `<span class="chip accent">state file</span>` : ""}
                  ${f.same_as ? `<span class="chip" title="Symlinked to ${escapeHtml(f.same_as)}">symlink</span>` : ""}
                  ${!f.exists ? `<span class="chip muted-chip">missing</span>` : ""}
                </span>
              </button>
            `;
          })
          .join("")
      : `<div class="inspector-muted">No candidate instruction files found for this folder.</div>`;

    let editorHtml = "";
    if (selected) {
      const isCreating = !selected.exists && creatingProjectPath === selected.path;
      const missingRefs =
        selected.exists && projectStaleData && projectStaleData.path === selected.path
          ? projectStaleData.missing || []
          : [];
      const staleHtml = missingRefs.length
        ? `
          <div class="prompts-stale-box">
            ${missingRefs
              .map(
                (m) =>
                  `<div class="prompts-stale-item">⚠ Stale ref on line ${escapeHtml(String(m.line ?? "?"))}: <code>${escapeHtml(m.ref || "")}</code></div>`
              )
              .join("")}
          </div>
        `
        : "";

      if (!selected.exists && !isCreating) {
        editorHtml = `
          <div class="prompts-create-card">
            <div class="prompts-meta-row">
              <code>${escapeHtml(selected.path)}</code>
              <span class="chip muted-chip">does not exist yet</span>
            </div>
            <p class="prompts-hint">
              This candidate file is automatically discovered when present and injected into the session's system prompt.
            </p>
            <div>
              <button type="button" class="primary-btn" id="pm-create-project-file" ${editable ? "" : "disabled"}>+ Create ${escapeHtml(selected.name)}</button>
              ${!editable ? `<span class="chip warn" style="margin-left:8px;">Humans only</span>` : ""}
            </div>
          </div>
        `;
      } else if (selected.same_as) {
        editorHtml = renderSymlinkedProjectFileHtml(selected, files);
      } else {
        const draftText = isCreating ? `# ${selected.name}\n\n` : selected.text || "";
        editorHtml = `
          <div class="prompts-meta-row">
            <code class="prompts-path-code" title="${escapeHtml(selected.path)}">${escapeHtml(selected.path)}</code>
            ${selected.exists ? `<span class="chip" title="SHA-256: ${escapeHtml(selected.sha || "")}">sha ${escapeHtml(formatShortSha(selected.sha))}</span>` : `<span class="chip accent">new file (base_sha: null)</span>`}
            ${selected.same_as ? `<span class="chip warn">symlink → ${escapeHtml(selected.same_as)}</span>` : ""}
            ${!editable ? `<span class="chip warn">Read-only (humans only)</span>` : ""}
          </div>
          ${staleHtml}
          ${renderExternalBannerHtml()}
          ${renderConflictBarHtml()}
          <textarea id="pm-editor-textarea" class="form-textarea prompts-editor-textarea" rows="13" ${editable ? "" : "readonly"} placeholder="Project layout, commands, conventions, current status…">${escapeHtml(draftText)}</textarea>
          <div id="pm-status-row" class="notice-row ${statusTone} ${statusNotice ? "" : "hidden"}">${escapeHtml(statusNotice)}</div>
          <div class="prompts-foot">
            <span class="prompts-shortcut-hint">${editable ? "⌘↵ save · CAS via base_sha" : "View-only"}</span>
            <div style="display:inline-flex;gap:8px;">
              ${isCreating ? `<button type="button" class="secondary-btn" id="pm-cancel-create">Cancel</button>` : ""}
              ${
                editable
                  ? `<button type="button" class="primary-btn" id="pm-save-btn">${isCreating ? `Create ${escapeHtml(selected.name)}` : "Save"}</button>`
                  : ""
              }
            </div>
          </div>
        `;
      }
    }

    return `
      <div class="prompts-meta-bar">
        <span>cwd: <code>${escapeHtml(projectFilesData.cwd || "")}</code></span>
        ${projectFilesData.root ? `<span>git root: <code>${escapeHtml(projectFilesData.root)}</code></span>` : `<span>(outside git repo)</span>`}
      </div>
      <div class="prompts-file-list">${fileListHtml}</div>
      ${editorHtml}
    `;
  };

  const renderHouseTabHtml = () => {
    if (!houseData) {
      return `<div class="prompts-loading">Loading house rules…</div>`;
    }
    const editable = Boolean(houseData.editable_by_viewer);
    const exists = Boolean(houseData.exists);
    return `
      <div class="prompts-meta-row">
        <code class="prompts-path-code" title="${escapeHtml(houseData.path || "")}">${escapeHtml(houseData.path || "~/.claude/CLAUDE.md")}</code>
        ${exists ? `<span class="chip" title="SHA-256: ${escapeHtml(houseData.sha || "")}">sha ${escapeHtml(formatShortSha(houseData.sha))}</span>` : `<span class="chip muted-chip">not created yet</span>`}
        ${!editable ? `<span class="chip warn">Owner-only (Sylvia)</span>` : `<span class="chip good">owner editable</span>`}
      </div>
      ${
        houseData.truncated
          ? `<div class="notice-row warn">⚠ House rules file is truncated in prompts because it exceeds the 32,000-character per-file cap.</div>`
          : ""
      }
      ${
        !exists && editable
          ? `<div class="notice-row">File does not exist yet — saving below will create it with <code>base_sha: null</code>.</div>`
          : ""
      }
      ${renderExternalBannerHtml()}
      ${renderConflictBarHtml()}
      <textarea id="pm-editor-textarea" class="form-textarea prompts-editor-textarea" rows="13" ${editable ? "" : "readonly"} placeholder="Shared house rules read by every agent on tin…">${escapeHtml(houseData.text || "")}</textarea>
      <div id="pm-status-row" class="notice-row ${statusTone} ${statusNotice ? "" : "hidden"}">${escapeHtml(statusNotice)}</div>
      <div class="prompts-foot">
        <span class="prompts-shortcut-hint">${editable ? "⌘↵ save · Shared by every agent on tin" : "Owner-only (Sylvia) — read-only view"}</span>
        ${
          editable
            ? `<button type="button" class="primary-btn" id="pm-save-btn">${exists ? "Save House Rules" : "Create House Rules"}</button>`
            : ""
        }
      </div>
    `;
  };

  const renderBaseTabHtml = () => {
    if (!baseData) {
      return `<div class="prompts-loading">Loading base prompt…</div>`;
    }
    const editable = Boolean(baseData.editable_by_viewer);
    const isDefault = Boolean(baseData.is_default);
    return `
      <div class="prompts-meta-row">
        <span class="chip ${isDefault ? "good" : "accent"}">${isDefault ? "default" : "customized"}</span>
        <span class="chip" title="SHA-256: ${escapeHtml(baseData.sha || "")}">sha ${escapeHtml(formatShortSha(baseData.sha))}</span>
        ${!editable ? `<span class="chip warn">Owner-only (Sylvia)</span>` : `<span class="chip good">owner editable</span>`}
      </div>
      <div class="prompts-hint">
        Placeholders: <code>{display}</code> (agent/session handle), <code>{model}</code> (model id), and <code>{cwd}</code> (session folder). All other braces are literal.
      </div>
      ${renderExternalBannerHtml()}
      ${renderConflictBarHtml()}
      <textarea id="pm-editor-textarea" class="form-textarea prompts-editor-textarea" rows="12" ${editable ? "" : "readonly"}>${escapeHtml(baseData.text || "")}</textarea>
      <div id="pm-status-row" class="notice-row ${statusTone} ${statusNotice ? "" : "hidden"}">${escapeHtml(statusNotice)}</div>
      <div class="prompts-foot">
        <span class="prompts-shortcut-hint">${editable ? "⌘↵ save · Stored in Ligand DB" : "Owner-only (Sylvia) — read-only view"}</span>
        ${
          editable
            ? `
              <div style="display:inline-flex;gap:8px;flex-wrap:wrap;">
                <button type="button" class="secondary-btn" id="pm-reset-base-btn" ${isDefault ? "disabled" : ""}>Reset to default</button>
                <button type="button" class="primary-btn" id="pm-save-btn">Save Base Prompt</button>
              </div>
            `
            : ""
        }
      </div>
    `;
  };

  const renderSkillsTabHtml = () => {
    selectedSkillKey = pickDefaultSkillSelectionKey(skillsData, selectedSkillKey);
    let activeFileView = null;
    if (selectedSkillKey.startsWith("skill:")) {
      const dir = selectedSkillKey.slice("skill:".length);
      const sk = (skillsData?.skills || []).find((s) => s.dir === dir);
      const fRec = (sk?.files || []).find((f) => f.path === selectedSkillFilePath);
      if (sk && fRec && selectedSkillFilePath !== "SKILL.md") {
        activeFileView = skillFilesCache.get(`${sk.dir}::${fRec.sha}::${fRec.path}`) || null;
      }
    }
    return renderSkillsTabViewHtml(skillsData, {
      hasSession,
      selectedKey: selectedSkillKey,
      selectedFilePath: selectedSkillFilePath,
      fileView: activeFileView,
      fileLoading: skillFileLoading,
      fileError: skillFileError,
      statusNotice,
      statusTone,
      externalBannerHtml: renderExternalBannerHtml(),
    });
  };

  const renderAssembledTabHtml = () => {
    if (!assembledData) {
      return `<div class="prompts-loading">Loading exact assembled prompt…</div>`;
    }
    return renderAssembledPromptHtml(assembledData);
  };

  const renderModalBody = () => {
    let tabBody = "";
    if (loading) {
      tabBody = `<div class="prompts-loading">Loading…</div>`;
    } else if (currentTab === "project") {
      tabBody = renderProjectTabHtml();
    } else if (currentTab === "skills") {
      tabBody = renderSkillsTabHtml();
    } else if (currentTab === "house") {
      tabBody = renderHouseTabHtml();
    } else if (currentTab === "base") {
      tabBody = renderBaseTabHtml();
    } else if (currentTab === "assembled") {
      tabBody = renderAssembledTabHtml();
    }

    openModal(
      modalTitleStr,
      `
        <div id="prompts-modal-root" class="prompts-modal-root">
          ${renderTabsHtml()}
          <div class="prompts-tab-panel">${tabBody}</div>
        </div>
      `
    );

    wireModalEvents();
  };

  const loadTabData = async (tab, { force = false } = {}) => {
    const seq = ++loadSeq;
    currentTab = tab;
    conflictCurrent = null;
    externalUpdateBanner = "";
    statusNotice = "";
    statusTone = "";
    loading = true;
    renderModalBody();

    try {
      if (tab === "project" && hasSession) {
        if (!projectFilesData || force) {
          projectFilesData = await api.getSessionProjectFiles(session.id);
        }
        const files = projectFilesData?.files || [];
        if (!selectedProjectPath || !files.some((f) => f.path === selectedProjectPath)) {
          const pref =
            files.find((f) => f.path === projectFilesData.state_file) ||
            files.find((f) => f.exists) ||
            files[0];
          selectedProjectPath = pref ? pref.path : "";
        }
        const sel = files.find((f) => f.path === selectedProjectPath);
        loadedSha = sel && sel.exists ? sel.sha : null;
        if (sel && sel.exists) {
          projectStaleData = await api
            .getSessionProjectStale(session.id, { path: sel.path })
            .catch(() => null);
        } else {
          projectStaleData = null;
        }
      } else if (tab === "skills") {
        if (!skillsData || force) {
          skillsData = await api.getSkills({ sessionId: hasSession ? session.id : "" });
        }
        selectedSkillKey = pickDefaultSkillSelectionKey(skillsData, selectedSkillKey);
        skillFileError = "";
        skillFileLoading = false;
        loadedSha = null;
        if (selectedSkillKey.startsWith("skill:") && selectedSkillFilePath !== "SKILL.md") {
          const dir = selectedSkillKey.slice("skill:".length);
          const sk = (skillsData?.skills || []).find((s) => s.dir === dir);
          const fRec = (sk?.files || []).find((f) => f.path === selectedSkillFilePath);
          if (sk && fRec) {
            const cacheKey = `${sk.dir}::${fRec.sha || ""}::${selectedSkillFilePath}`;
            if (!skillFilesCache.has(cacheKey)) {
              const fetched = await api
                .getSkillFile({
                  dir: sk.dir,
                  path: selectedSkillFilePath,
                  sha: fRec.sha || "",
                  sessionId: hasSession ? session.id : "",
                })
                .catch(async (e) => {
                  if (e?.status === 409) {
                    skillsData = await api.getSkills({ sessionId: hasSession ? session.id : "" }).catch(() => skillsData);
                    statusNotice = `⚠ ${selectedSkillFilePath} changed since the skill list was loaded — reloaded. Other files may have changed too: look at all of them again before approving.`;
                    statusTone = "warn";
                  } else {
                    skillFileError = e?.message || `Failed to read ${selectedSkillFilePath}.`;
                  }
                  return null;
                });
              if (fetched) {
                if (fetched.exists !== false && !fetched.error && fRec.sha && fetched.sha !== fRec.sha) {
                  skillsData = await api.getSkills({ sessionId: hasSession ? session.id : "" }).catch(() => skillsData);
                  statusNotice = `⚠ ${selectedSkillFilePath} changed since the skill list was loaded — reloaded. Other files may have changed too: look at all of them again before approving.`;
                  statusTone = "warn";
                } else {
                  skillFilesCache.set(cacheKey, fetched);
                }
              }
            }
          } else {
            selectedSkillFilePath = "SKILL.md";
          }
        }
      } else if (tab === "house") {
        if (!houseData || force) {
          houseData = await api.getHousePrompt();
        }
        loadedSha = houseData?.exists ? houseData.sha : null;
      } else if (tab === "base") {
        if (!baseData || force) {
          baseData = await api.getBasePrompt();
        }
        loadedSha = baseData?.sha ?? null;
      } else if (tab === "assembled" && hasSession) {
        assembledData = await api.getSessionAssembledPrompt(session.id);
        loadedSha = null;
      }
      if (seq !== loadSeq) return;
      loading = false;
      renderModalBody();
    } catch (err) {
      if (seq !== loadSeq) return;
      loading = false;
      statusNotice = `⚠ ${err?.message || "Failed to load prompt data."}`;
      statusTone = "warn";
      openModal(
        modalTitleStr,
        `
          <div id="prompts-modal-root" class="prompts-modal-root">
            ${renderTabsHtml()}
            <div class="notice-row warn">${escapeHtml(statusNotice)}</div>
            <div style="display:flex;justify-content:flex-end;gap:8px;">
              <button type="button" class="secondary-btn" id="pm-retry-load">↻ Retry</button>
              <button type="button" class="secondary-btn" id="pm-close-err">Close</button>
            </div>
          </div>
        `
      );
      wireModalEvents();
      document.getElementById("pm-retry-load")?.addEventListener("click", () => loadTabData(tab, { force: true }));
      document.getElementById("pm-close-err")?.addEventListener("click", () => closeModal?.());
    }
  };

  const doSave = async (overrideSha = undefined) => {
    const ta = document.getElementById("pm-editor-textarea");
    const saveBtn = document.getElementById("pm-save-btn");
    if (!ta) return;
    const text = ta.value;
    const shaToSend = overrideSha !== undefined ? overrideSha : loadedSha;
    if (saveBtn) saveBtn.disabled = true;
    statusNotice = "";
    statusTone = "";
    conflictCurrent = null;

    try {
      if (currentTab === "project" && hasSession) {
        const selRec = (projectFilesData?.files || []).find((f) => f.path === selectedProjectPath);
        if (selRec?.same_as) {
          throw new Error(`${baseName(selectedProjectPath)} is a symlink to ${selRec.same_as}; edit that file instead`);
        }
        const saved = await api.putSessionProjectFile(session.id, {
          path: selectedProjectPath,
          text,
          base_sha: shaToSend,
        });
        lastLocalSave = { kind: "project", at: Date.now() };
        creatingProjectPath = "";
        projectFilesData = await api.getSessionProjectFiles(session.id);
        projectStaleData = await api
          .getSessionProjectStale(session.id, { path: selectedProjectPath })
          .catch(() => null);
        loadedSha = saved?.sha ?? null;
        statusNotice = `Saved ${baseName(selectedProjectPath)} (sha ${formatShortSha(loadedSha)}). Takes effect on next turn.`;
        statusTone = "";
        await refreshSession?.(session.id);
      } else if (currentTab === "house") {
        houseData = await api.putHousePrompt({ text, base_sha: shaToSend });
        lastLocalSave = { kind: "house", at: Date.now() };
        loadedSha = houseData?.sha ?? null;
        statusNotice = `Saved house rules (sha ${formatShortSha(loadedSha)}). Takes effect on next turn.`;
        statusTone = "";
      } else if (currentTab === "base") {
        baseData = await api.putBasePrompt({ text, base_sha: shaToSend });
        lastLocalSave = { kind: "base", at: Date.now() };
        loadedSha = baseData?.sha ?? null;
        statusNotice = `Saved base prompt (sha ${formatShortSha(loadedSha)}). Takes effect on next turn.`;
        statusTone = "";
      }
      externalUpdateBanner = "";
      renderModalBody();
    } catch (err) {
      if (err?.status === 409) {
        conflictCurrent = err.current || err.data?.current || { sha: err.current_sha || null, text: "" };
        statusNotice = "";
        // Preserve the user's current textarea content across conflict banner render!
        const preservedDraft = ta.value;
        renderModalBody();
        const nextTa = document.getElementById("pm-editor-textarea");
        if (nextTa) nextTa.value = preservedDraft;
      } else {
        statusNotice = `⚠ ${err?.message || "Save failed."}`;
        statusTone = "warn";
        const statusEl = document.getElementById("pm-status-row");
        if (statusEl) {
          statusEl.textContent = statusNotice;
          statusEl.className = "notice-row warn";
        }
        if (saveBtn) saveBtn.disabled = false;
      }
    }
  };

  const doResetBase = async (overrideSha = undefined) => {
    const resetBtn = document.getElementById("pm-reset-base-btn");
    if (resetBtn) resetBtn.disabled = true;
    const shaToSend = overrideSha !== undefined ? overrideSha : loadedSha;
    try {
      baseData = await api.putBasePrompt({ text: null, base_sha: shaToSend });
      lastLocalSave = { kind: "base", at: Date.now() };
      loadedSha = baseData?.sha ?? null;
      conflictCurrent = null;
      statusNotice = "Base prompt reset to default.";
      statusTone = "";
      renderModalBody();
    } catch (err) {
      if (err?.status === 409) {
        conflictCurrent = err.current || err.data?.current || null;
        renderModalBody();
      } else {
        statusNotice = `⚠ ${err?.message || "Reset failed."}`;
        statusTone = "warn";
        const statusEl = document.getElementById("pm-status-row");
        if (statusEl) {
          statusEl.textContent = statusNotice;
          statusEl.className = "notice-row warn";
        }
        if (resetBtn) resetBtn.disabled = false;
      }
    }
  };

  const ensureSelectedSkillFileLoaded = async (skill, relPath) => {
    selectedSkillFilePath = relPath;
    skillFileError = "";
    if (!skill || relPath === "SKILL.md") {
      skillFileLoading = false;
      renderModalBody();
      return;
    }
    const fRec = (skill.files || []).find((f) => f.path === relPath);
    const cacheKey = `${skill.dir}::${fRec?.sha || ""}::${relPath}`;
    if (skillFilesCache.has(cacheKey)) {
      skillFileLoading = false;
      renderModalBody();
      return;
    }
    skillFileLoading = true;
    renderModalBody();
    try {
      const fetched = await api.getSkillFile({
        dir: skill.dir,
        path: relPath,
        sha: fRec?.sha || "",
        sessionId: hasSession ? session.id : "",
      });
      if (fetched && fetched.exists !== false && !fetched.error && fRec?.sha && fetched.sha !== fRec.sha) {
        skillFileLoading = false;
        skillsData = await api.getSkills({ sessionId: hasSession ? session.id : "" });
        statusNotice = `⚠ ${relPath} changed on disk since the list was loaded — refreshed. Other files may have changed too: look at all of them again before approving.`;
        statusTone = "warn";
        if (isModalStillOpen() && currentTab === "skills") renderModalBody();
        return;
      }
      skillFilesCache.set(cacheKey, fetched);
      skillFileLoading = false;
      if (isModalStillOpen() && currentTab === "skills") renderModalBody();
    } catch (err) {
      skillFileLoading = false;
      if (err?.status === 409) {
        skillsData = await api.getSkills({ sessionId: hasSession ? session.id : "" }).catch(() => skillsData);
        statusNotice = `⚠ ${relPath} changed on disk since the list was loaded — refreshed. Other files may have changed too: look at all of them again before approving.`;
        statusTone = "warn";
        skillFileError = "";
      } else {
        skillFileError = err?.message || `Failed to read ${relPath}.`;
      }
      if (isModalStillOpen() && currentTab === "skills") renderModalBody();
    }
  };

  const doApproveSkill = async (dir, sha) => {
    const btn = document.getElementById("pm-approve-skill-btn");
    if (btn) btn.disabled = true;
    statusNotice = "";
    statusTone = "";
    try {
      const updated = await api.approveSkill({
        dir,
        sha,
        sessionId: hasSession ? session.id : "",
      });
      lastLocalSave = { kind: "skills", at: Date.now() };
      loadedSha = updated?.sha ?? null;
      if (skillsData && Array.isArray(skillsData.skills)) {
        skillsData.skills = skillsData.skills.map((s) => (s.dir === dir ? updated : s));
      } else {
        skillsData = await api.getSkills({ sessionId: hasSession ? session.id : "" });
      }
      externalUpdateBanner = "";
      statusNotice = `Approved ${updated?.name || baseName(dir)} (tree ${formatShortSha(updated?.sha)}). Takes effect on next turn.`;
      statusTone = "good";
      renderModalBody();
    } catch (err) {
      if (err?.status === 409 && (err.current || err.data?.current)) {
        const cur = err.current || err.data.current;
        if (skillsData && Array.isArray(skillsData.skills)) {
          skillsData.skills = skillsData.skills.map((s) => (s.dir === dir ? cur : s));
        }
        statusNotice = `⚠ The skill changed on disk since you opened it — refreshed to current files (tree ${formatShortSha(cur?.sha)}). Review the updated files before approving.`;
        statusTone = "warn";
        if (selectedSkillFilePath !== "SKILL.md") {
          await ensureSelectedSkillFileLoaded(cur, selectedSkillFilePath);
        } else {
          renderModalBody();
        }
      } else {
        statusNotice = `⚠ ${err?.message || "Skill approval failed."}`;
        statusTone = "warn";
        renderModalBody();
      }
    }
  };

  const doRevokeSkill = async (dir) => {
    const btn = document.getElementById("pm-revoke-skill-btn");
    if (btn) btn.disabled = true;
    statusNotice = "";
    statusTone = "";
    try {
      await api.revokeSkill({ dir });
      lastLocalSave = { kind: "skills", at: Date.now() };
      loadedSha = null;
      skillsData = await api.getSkills({ sessionId: hasSession ? session.id : "" });
      externalUpdateBanner = "";
      const rec = (skillsData?.skills || []).find((s) => s.dir === dir);
      statusNotice = `Revoked approval for ${rec?.name || baseName(dir)}. Left out of prompts starting next turn.`;
      statusTone = "";
      renderModalBody();
    } catch (err) {
      statusNotice = `⚠ ${err?.message || "Revoke failed."}`;
      statusTone = "warn";
      renderModalBody();
    }
  };

  const wireModalEvents = () => {
    document.querySelectorAll("[data-prompts-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const nextTab = btn.getAttribute("data-prompts-tab");
        if (!nextTab || nextTab === currentTab) return;
        creatingProjectPath = "";
        loadTabData(nextTab, { force: nextTab === "assembled" });
      });
    });

    document.querySelectorAll("[data-select-skill-item]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const nextKey = btn.getAttribute("data-select-skill-item");
        if (!nextKey || nextKey === selectedSkillKey) return;
        selectedSkillKey = nextKey;
        selectedSkillFilePath = "SKILL.md";
        skillFileError = "";
        skillFileLoading = false;
        statusNotice = "";
        statusTone = "";
        renderModalBody();
      });
    });

    document.querySelectorAll("[data-select-skill-file]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const relPath = btn.getAttribute("data-select-skill-file");
        if (!relPath || !selectedSkillKey.startsWith("skill:")) return;
        const dir = selectedSkillKey.slice("skill:".length);
        const sk = (skillsData?.skills || []).find((s) => s.dir === dir);
        ensureSelectedSkillFileLoaded(sk, relPath);
      });
    });

    document.getElementById("pm-approve-skill-btn")?.addEventListener("click", (e) => {
      const btn = e.currentTarget;
      const dir = btn?.getAttribute("data-skill-dir") || "";
      const sha = btn?.getAttribute("data-skill-sha") || "";
      if (dir) doApproveSkill(dir, sha);
    });

    document.getElementById("pm-revoke-skill-btn")?.addEventListener("click", (e) => {
      const btn = e.currentTarget;
      const dir = btn?.getAttribute("data-skill-dir") || "";
      if (dir) doRevokeSkill(dir);
    });

    document.querySelectorAll("[data-select-proj-file]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const nextPath = btn.getAttribute("data-select-proj-file");
        if (!nextPath || nextPath === selectedProjectPath) return;
        selectedProjectPath = nextPath;
        creatingProjectPath = "";
        conflictCurrent = null;
        externalUpdateBanner = "";
        statusNotice = "";
        const sel = (projectFilesData?.files || []).find((f) => f.path === selectedProjectPath);
        loadedSha = sel && sel.exists ? sel.sha : null;
        projectStaleData =
          sel && sel.exists && hasSession
            ? await api.getSessionProjectStale(session.id, { path: sel.path }).catch(() => null)
            : null;
        renderModalBody();
      });
    });

    document.getElementById("pm-create-project-file")?.addEventListener("click", () => {
      creatingProjectPath = selectedProjectPath;
      loadedSha = null;
      conflictCurrent = null;
      statusNotice = "";
      renderModalBody();
      document.getElementById("pm-editor-textarea")?.focus();
    });

    document.getElementById("pm-cancel-create")?.addEventListener("click", () => {
      creatingProjectPath = "";
      renderModalBody();
    });

    document.getElementById("pm-save-btn")?.addEventListener("click", () => doSave());

    document.getElementById("pm-reset-base-btn")?.addEventListener("click", () => doResetBase());

    document.getElementById("pm-conflict-reload")?.addEventListener("click", () => {
      conflictCurrent = null;
      loadTabData(currentTab, { force: true });
    });

    document.getElementById("pm-conflict-overwrite")?.addEventListener("click", () => {
      const curSha = conflictCurrent ? conflictCurrent.sha ?? null : loadedSha;
      doSave(curSha);
    });

    document.getElementById("pm-reload-external")?.addEventListener("click", () => {
      externalUpdateBanner = "";
      loadTabData(currentTab, { force: true });
    });

    document.getElementById("btn-refresh-assembled")?.addEventListener("click", () => {
      loadTabData("assembled", { force: true });
    });

    const ta = document.getElementById("pm-editor-textarea");
    ta?.addEventListener("keydown", (e) => {
      if (e.isComposing || e.keyCode === 229) return;
      if ((e.metaKey || e.ctrlKey) && e.key === "Enter" && !ta.readOnly) {
        e.preventDefault();
        doSave();
      }
    });
  };

  loadTabData(currentTab, { force: true });
}
