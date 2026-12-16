// Zero-dependency, XSS-safe Markdown + Obsidian [[WikiLink]] + word-diff span renderer.

export function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

export function normalizeSlug(raw) {
  const trimmed = String(raw ?? "").trim().replace(/^Talk:/i, "");
  if (!trimmed) return "";
  const underscored = trimmed.replace(/\s+/g, "_");
  return underscored.charAt(0).toUpperCase() + underscored.slice(1);
}

export function slugToTitle(slug) {
  return String(slug ?? "").replace(/_/g, " ");
}

function normalizeHeadingComparison(str) {
  return String(str || "")
    .trim()
    .replace(/\[\[([^\]|]+)(?:\|([^\]]+))?\]\]/g, (_, s, l) => l || s)
    .replace(/^`+|`+$/g, "")
    .replace(/^\*+|\*+$/g, "")
    .replace(/[_-]+/g, " ")
    .replace(/\s+/g, " ")
    .trim()
    .toLowerCase();
}

export function stripDuplicateLeadingH1(md, title, slug = "") {
  if (!md) return "";
  const lines = String(md).replace(/\r\n/g, "\n").split("\n");
  let idx = 0;
  while (idx < lines.length && (!lines[idx].trim() || /^\s*<!--.*-->\s*$/.test(lines[idx]))) {
    idx++;
  }
  if (idx >= lines.length) return String(md);
  const m = lines[idx].match(/^#\s+(.+?)\s*#*\s*$/);
  if (!m) return String(md);
  const h1Norm = normalizeHeadingComparison(m[1]);
  if (!h1Norm) return String(md);
  const candidates = [title, slug, slug ? slugToTitle(slug) : ""]
    .map(normalizeHeadingComparison)
    .filter(Boolean);
  if (!candidates.includes(h1Norm)) return String(md);
  const leadingComments = lines.slice(0, idx).filter((l) => l.trim());
  const rest = lines.slice(idx + 1);
  while (rest.length && !rest[0].trim()) {
    rest.shift();
  }
  return [...leadingComments, ...rest].join("\n");
}

export function headingAnchor(text) {
  return String(text ?? "")
    .toLowerCase()
    .replace(/\[\[([^\]|]+)(?:\|([^\]]+))?\]\]/g, (_, s, l) => l || s)
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "") || "section";
}

function resolveWikiTarget(rawTarget, opts = {}) {
  const slug = normalizeSlug(rawTarget);
  const lower = slug.toLowerCase();
  if (opts.linksOutMap) {
    if (opts.linksOutMap.has(slug)) return { slug, exists: opts.linksOutMap.get(slug) };
    for (const [k, v] of opts.linksOutMap.entries()) {
      if (k.toLowerCase() === lower) return { slug: k, exists: v };
    }
  }
  if (opts.knownSlugs) {
    if (opts.knownSlugs.has(slug)) return { slug, exists: true };
    for (const k of opts.knownSlugs) {
      if (k.toLowerCase() === lower) return { slug: k, exists: true };
    }
    return { slug, exists: false };
  }
  return { slug, exists: true };
}

function sanitizeHref(url) {
  const raw = String(url ?? "").trim();
  if (/^(https?:\/\/|mailto:|#\/|#)/i.test(raw)) {
    return escapeHtml(raw);
  }
  return "#";
}

/**
 * Render inline markdown after HTML-escaping untrusted text.
 * @param {string} raw
 * @param {{ knownSlugs?: Set<string>, linksOutMap?: Map<string, boolean> }} opts
 */
export function renderInline(raw, opts = {}) {
  const codeTokens = [];
  let text = String(raw ?? "").replace(/\u0000/g, "");

  // Extract inline `code` spans before escaping/formatting.
  text = text.replace(/`([^`\n]+)`/g, (_, code) => {
    const idx = codeTokens.push(`<code>${escapeHtml(code)}</code>`) - 1;
    return `\u0000CODE${idx}\u0000`;
  });

  // Strip HTML comments (e.g. Talk page <!-- talk:... --> dedupe markers) outside code spans unless keepComments is set.
  if (!opts.keepComments) {
    text = text.replace(/<!--[\s\S]*?-->/g, "");
  }

  // Extract [[WikiLink]] or [[Target|Label]] before escaping.
  const linkTokens = [];
  text = text.replace(/\[\[([^\]|\n]+)(?:\|([^\]\n]+))?\]\]/g, (_, rawTarget, rawLabel) => {
    const targetTrim = rawTarget.trim();
    const isTalk = /^Talk:/i.test(targetTrim);
    const resolved = isTalk
      ? { slug: normalizeSlug(targetTrim), exists: true }
      : resolveWikiTarget(targetTrim, opts);
    const slug = resolved.slug;
    const exists = resolved.exists;
    const label = (rawLabel ? rawLabel.trim() : targetTrim.replace(/_/g, " "));
    const href = isTalk
      ? `#/wiki/${encodeURIComponent(slug)}/talk`
      : `#/wiki/${encodeURIComponent(slug)}`;
    const cls = exists ? "wikilink" : "wikilink redlink";
    const dataAttrs = `data-wikilink="${escapeHtml(slug)}" data-exists="${exists ? "1" : "0"}" data-talk="${isTalk ? "1" : "0"}"`;
    const html = `<a href="${href}" class="${cls}" ${dataAttrs}>${escapeHtml(label)}</a>`;
    const idx = linkTokens.push(html) - 1;
    return `\u0000WIKI${idx}\u0000`;
  });

  // Extract standard markdown links [label](url).
  text = text.replace(/\[([^\]\n]+)\]\(([^)\s]+)\)/g, (_, label, url) => {
    const safeUrl = sanitizeHref(url);
    const ext = /^https?:\/\//i.test(url.trim()) ? ' target="_blank" rel="noopener noreferrer"' : "";
    const html = `<a href="${safeUrl}"${ext}>${escapeHtml(label)}</a>`;
    const idx = linkTokens.push(html) - 1;
    return `\u0000WIKI${idx}\u0000`;
  });

  let safe = escapeHtml(text);

  // Bold & italic
  safe = safe.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  safe = safe.replace(/(^|[\s(])\*([^*]+)\*(?=[\s).,!?:;]|$)/g, "$1<em>$2</em>");
  safe = safe.replace(/~~([^~]+)~~/g, "<del>$1</del>");

  // Restore tokens
  safe = safe.replace(/\u0000WIKI(\d+)\u0000/g, (_, i) => linkTokens[Number(i)] || "");
  safe = safe.replace(/\u0000CODE(\d+)\u0000/g, (_, i) => codeTokens[Number(i)] || "");

  return safe;
}

/**
 * Render full markdown document to safe HTML string.
 */
export function renderMarkdown(md, opts = {}) {
  const lines = String(md ?? "").replace(/\r\n/g, "\n").split("\n");
  const out = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];

    // Fenced code block (``` or ~~~)
    const fence = line.match(/^(`{3,}|~{3,})([^\n]*)$/);
    if (fence) {
      const fenceChar = fence[1][0];
      const fenceLen = fence[1].length;
      const closeRe = new RegExp(`^\\${fenceChar}{${fenceLen},}\\s*$`);
      const langName = fence[2].trim().split(/\s+/)[0] || "";
      const lang = langName ? ` data-lang="${escapeHtml(langName)}"` : "";
      const buf = [];
      i++;
      while (i < lines.length && !closeRe.test(lines[i])) {
        buf.push(escapeHtml(lines[i]));
        i++;
      }
      if (i < lines.length) i++;
      out.push(`<pre${lang}><code>${buf.join("\n")}</code></pre>`);
      continue;
    }

    // Blank line or standalone HTML comment marker (e.g. <!-- talk:id actor -->)
    if (!line.trim() || (!opts.keepComments && /^\s*<!--.*-->\s*$/.test(line))) {
      i++;
      continue;
    }

    // Redirect directive
    const redir = line.match(/^#REDIRECT\s+\[\[([^\]]+)\]\]\s*$/i);
    if (redir) {
      out.push(`<p class="redirect-note">↳ Redirects to ${renderInline(`[[${redir[1]}]]`, opts)}</p>`);
      i++;
      continue;
    }

    // Heading
    const heading = line.match(/^(#{1,4})\s+(.+?)\s*$/);
    if (heading) {
      const level = Math.min(4, Math.max(1, heading[1].length));
      const id = headingAnchor(heading[2]);
      out.push(`<h${level} id="${escapeHtml(id)}">${renderInline(heading[2], opts)}</h${level}>`);
      i++;
      continue;
    }

    // Horizontal rule
    if (/^(-{3,}|\*{3,})\s*$/.test(line.trim())) {
      out.push("<hr>");
      i++;
      continue;
    }

    // Blockquote
    if (/^>\s?/.test(line)) {
      const qLines = [];
      while (i < lines.length && /^>\s?/.test(lines[i])) {
        qLines.push(lines[i].replace(/^>\s?/, ""));
        i++;
      }
      out.push(`<blockquote>${renderMarkdown(qLines.join("\n"), opts)}</blockquote>`);
      continue;
    }

    // Pipe table
    if (
      line.includes("|") &&
      i + 1 < lines.length &&
      /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1])
    ) {
      const parseRow = (r) =>
        r
          .trim()
          .replace(/^\||\|$/g, "")
          .split("|")
          .map((c) => c.trim());
      const headers = parseRow(line);
      i += 2;
      const bodyRows = [];
      while (i < lines.length && lines[i].includes("|") && lines[i].trim()) {
        bodyRows.push(parseRow(lines[i]));
        i++;
      }
      const thHtml = headers.map((h) => `<th>${renderInline(h, opts)}</th>`).join("");
      const tbHtml = bodyRows
        .map((r) => `<tr>${r.map((c) => `<td>${renderInline(c, opts)}</td>`).join("")}</tr>`)
        .join("");
      out.push(`<table class="md-table"><thead><tr>${thHtml}</tr></thead><tbody>${tbHtml}</tbody></table>`);
      continue;
    }

    // Unordered or ordered list
    const ulMatch = line.match(/^\s*[-*+]\s+(.+)$/);
    const olMatch = line.match(/^\s*\d+\.\s+(.+)$/);
    if (ulMatch || olMatch) {
      const tag = olMatch ? "ol" : "ul";
      const re = olMatch ? /^\s*\d+\.\s+(.+)$/ : /^\s*[-*+]\s+(.+)$/;
      const items = [];
      while (i < lines.length) {
        const m = lines[i].match(re);
        if (!m) break;
        let itemText = m[1];
        // Task checkbox syntax
        const cb = itemText.match(/^\[( |x|X)\]\s+(.*)$/);
        if (cb) {
          const checked = cb[1].toLowerCase() === "x" ? "☑" : "☐";
          items.push(`<li><span aria-hidden="true">${checked}</span> ${renderInline(cb[2], opts)}</li>`);
        } else {
          items.push(`<li>${renderInline(itemText, opts)}</li>`);
        }
        i++;
      }
      out.push(`<${tag}>${items.join("")}</${tag}>`);
      continue;
    }

    // Paragraph
    const pLines = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      (pLines.length === 0 ||
        !/^(#{1,4}\s+|`{3,}|~{3,}|>\s?|\s*[-*+]\s+|\s*\d+\.\s+|(-{3,}|\*{3,})\s*$)/.test(lines[i]))
    ) {
      pLines.push(lines[i]);
      i++;
    }
    out.push(`<p>${pLines.map((l) => renderInline(l, opts)).join("<br>")}</p>`);
  }

  return out.join("\n");
}

/**
 * Render a single WikiDiff line with character/word-level highlight spans:
 * spans = [[start, end], ...] in Unicode code-point indices on `line.text`.
 */
export function renderDiffLineHtml(line) {
  const op = line.op || "eq";
  const prefix = op === "add" ? "+ " : op === "del" ? "- " : "  ";
  const text = String(line.text ?? "");
  const spans = Array.isArray(line.spans) ? line.spans : [];
  if (!spans.length || op === "eq") {
    return `<div class="diff-line op-${escapeHtml(op)}"><span>${escapeHtml(prefix + text)}</span></div>`;
  }

  const cps = Array.from(text);
  const spanCls = op === "add" ? "diff-span-add" : "diff-span-del";
  const sorted = [...spans]
    .filter((s) => Array.isArray(s) && s.length === 2 && s[1] > s[0])
    .sort((a, b) => a[0] - b[0]);

  let cursor = 0;
  let inner = escapeHtml(prefix);
  for (const [rawStart, rawEnd] of sorted) {
    const start = Math.max(cursor, Math.min(cps.length, rawStart));
    const end = Math.max(start, Math.min(cps.length, rawEnd));
    if (start > cursor) {
      inner += escapeHtml(cps.slice(cursor, start).join(""));
    }
    if (end > start) {
      inner += `<span class="${spanCls}">${escapeHtml(cps.slice(start, end).join(""))}</span>`;
    }
    cursor = end;
  }
  if (cursor < cps.length) {
    inner += escapeHtml(cps.slice(cursor).join(""));
  }
  return `<div class="diff-line op-${escapeHtml(op)}"><span>${inner}</span></div>`;
}
