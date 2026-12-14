"""The ligand wiki: Markdown pages in a git repo owned by the `ligand` user (docs/wire.md, Wiki section).

Layout: <dir>/main/<Slug>.md, <dir>/talk/<Slug>.md. Each file starts with a JSON frontmatter block between
`---` lines (JSON is valid YAML, so Obsidian still reads it):
    ---
    {"title": "...", "owner": "ptc_..."|null, "summary": "...", "tags": [...], "infobox": {...}|null}
    ---
    body markdown with [[Wiki_Links]]

A page's `rev` is the oid of the last commit that touched its file. Every write is one commit whose author is
the acting participant, with an `Ligand-Actor:` trailer; the server also emits a `wiki.edited` event into the
hash-chained log. Writes go through this module only (agents use the wiki_* tools), never the filesystem.
"""
from __future__ import annotations

import difflib
import json
import os
import re
import subprocess
import threading
from datetime import datetime, timezone

NAMESPACES = ("main", "talk")
SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-.()',]{0,120}$")
LINK_RE = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]")
REDIRECT_RE = re.compile(r"^\s*#REDIRECT\s*\[\[([^\]|#]+)", re.I)
HEADING_RE = re.compile(r"^(#{2,4})\s+(.+?)\s*#*\s*$")
FM_KEYS = ("title", "owner", "summary", "tags", "infobox")


class WikiError(Exception):
    def __init__(self, status: int, msg: str):
        super().__init__(msg)
        self.status = status


def norm_slug(s: str) -> str:
    s = (s or "").strip().replace(" ", "_")
    if s.lower().startswith("talk:"):
        s = s[5:]
    if not SLUG_RE.match(s) or ".." in s:
        raise WikiError(400, f"bad slug {s!r}")
    return s[0].upper() + s[1:]


def title_of(slug: str) -> str:
    return slug.replace("_", " ")


def anchor(text: str) -> str:
    """Same as web/wiki.js: [[Slug|label]] -> label (or Slug), then lowercase, non-alnum runs -> '-'."""
    t = re.sub(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]", lambda m: m.group(2) or m.group(1), text.lower())
    return re.sub(r"[^a-z0-9]+", "-", t).strip("-") or "section"


def split_doc(raw: str) -> tuple[dict, str]:
    if raw.startswith("---\n"):
        end = raw.find("\n---\n", 4)
        if end != -1:
            try:
                fm = json.loads(raw[4:end])
                return (fm if isinstance(fm, dict) else {}), raw[end + 5:]
            except ValueError:
                pass
    return {}, raw


def join_doc(fm: dict, body: str) -> str:
    clean = {k: fm.get(k) for k in FM_KEYS if fm.get(k) is not None}
    return "---\n" + json.dumps(clean, ensure_ascii=False, indent=1) + "\n---\n" + body.rstrip("\n") + "\n"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class Wiki:
    def __init__(self, root: str, store=None):
        self.root = root
        self.store = store
        self.lock = threading.Lock()
        for ns in NAMESPACES:
            os.makedirs(os.path.join(root, ns), exist_ok=True)
        if not os.path.isdir(os.path.join(root, ".git")):
            self._git("init", "-q", "-b", "main")
            self._git("commit", "-q", "--allow-empty", "-m", "wiki created",
                      env_author=("ligand", "ligand@localhost"))

    # ---- git ------------------------------------------------------------------------------
    def _git(self, *args, env_author: tuple[str, str] | None = None, check=True) -> str:
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": self.root, "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_CONFIG_GLOBAL": "/dev/null", "LC_ALL": "C"}
        name, email = env_author or ("ligand", "ligand@localhost")
        env.update({"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
                    "GIT_COMMITTER_NAME": "ligand", "GIT_COMMITTER_EMAIL": "ligand@localhost"})
        r = subprocess.run(["git", "-C", self.root, "-c", "core.hooksPath=/dev/null", *args],
                           capture_output=True, text=True, env=env)
        if check and r.returncode:
            raise WikiError(500, f"git {args[0]} failed: {r.stderr.strip()[:300]}")
        return r.stdout

    def _path(self, ns: str, slug: str) -> str:
        if ns not in NAMESPACES:
            raise WikiError(400, f"bad namespace {ns!r}")
        return os.path.join(ns, slug + ".md")

    def _resolve(self, ns: str, slug: str) -> str | None:
        """Existing slug for `slug` in ns: exact, else first-letter case-insensitive."""
        slug = norm_slug(slug)
        if os.path.exists(os.path.join(self.root, self._path(ns, slug))):
            return slug
        alt = slug[0].lower() + slug[1:]
        if os.path.exists(os.path.join(self.root, self._path(ns, alt))):
            return alt
        return None

    def _rev(self, rel: str) -> str:
        return self._git("log", "-1", "--format=%H", "--", rel).strip()

    def _read(self, ns: str, slug: str, rev: str | None = None) -> str:
        rel = self._path(ns, slug)
        if rev:
            if not re.fullmatch(r"[0-9a-f]{7,40}", rev):
                raise WikiError(400, "bad rev")
            r = subprocess.run(["git", "-C", self.root, "show", f"{rev}:{rel}"], capture_output=True, text=True)
            if r.returncode:
                raise WikiError(404, f"{slug} has no revision {rev}")
            return r.stdout
        with open(os.path.join(self.root, rel), encoding="utf-8") as f:
            return f.read()

    def _commit(self, rel: str, content: str, actor: dict, summary: str) -> str:
        with open(os.path.join(self.root, rel), "w", encoding="utf-8") as f:
            f.write(content)
        self._git("add", "--", rel)
        msg = (summary.strip() or "edit")[:200] + f"\n\nLigand-Actor: {actor['id']}"
        self._git("commit", "-q", "-m", msg, "--", rel,
                  env_author=(actor.get("display") or actor["handle"], f"{actor['handle']}@ligand"))
        return self._rev(rel)

    # ---- reads --------------------------------------------------------------------------------
    def _all(self, ns: str) -> list[str]:
        d = os.path.join(self.root, ns)
        return sorted(f[:-3] for f in os.listdir(d) if f.endswith(".md"))

    def page(self, slug: str, ns: str = "main", rev: str | None = None, viewer: dict | None = None,
             summary_only: bool = False, follow_redirect: bool = True) -> dict:
        found = self._resolve(ns, slug)
        if not found:
            raise WikiError(404, f"no page {slug}")
        raw = self._read(ns, found, rev)
        fm, body = split_doc(raw)
        m = REDIRECT_RE.match(body)
        if m and follow_redirect and ns == "main" and not rev:
            target = self._resolve("main", m.group(1))
            if target and target != found:
                p = self.page(target, ns, viewer=viewer, summary_only=summary_only, follow_redirect=False)
                p["redirected_from"] = found
                return p
        rel = self._path(ns, found)
        last = self._git("log", "-1", "--format=%H%x00%aI%x00%B", "--", rel).split("\x00")
        actor = re.search(r"Ligand-Actor: (\S+)", last[2] if len(last) > 2 else "")
        out = {"slug": found, "namespace": ns, "title": fm.get("title") or title_of(found),
               "rev": rev or last[0], "owner": fm.get("owner"),
               "frontmatter": {"summary": fm.get("summary", ""), "tags": fm.get("tags") or [],
                               "infobox": fm.get("infobox")},
               "updated_at": last[1] if len(last) > 1 else None, "updated_by": actor.group(1) if actor else None}
        if summary_only:
            return out
        out["editable_by_viewer"] = self.can_edit(viewer, ns, fm.get("owner")) if viewer else False
        out["body_md"] = body
        out["toc"] = [{"id": anchor(h.group(2)), "level": len(h.group(1)), "text": h.group(2)}
                      for h in (HEADING_RE.match(line) for line in body.splitlines()) if h]
        seen, links = set(), []
        for m in LINK_RE.finditer(body):
            try:
                s = norm_slug(m.group(1))
            except WikiError:
                continue
            if s not in seen:
                seen.add(s)
                links.append({"slug": s, "label": m.group(1).strip(), "exists": self._resolve("main", s) is not None})
        out["links_out"] = links
        out["backlinks"] = self.backlinks(found) if ns == "main" else []
        talk = self._resolve("talk", found)
        out["talk_meta"] = {"exists": bool(talk), "turn_count": self._talk_count(talk) if talk else 0,
                            "updated_at": self._git("log", "-1", "--format=%aI", "--",
                                                    self._path("talk", talk)).strip() if talk else None}
        return out

    def _talk_count(self, slug: str) -> int:
        return len(re.findall(r"^<!-- talk:", self._read("talk", slug), re.M))

    def backlinks(self, slug: str) -> list[dict]:
        out = []
        for s in self._all("main"):
            if s == slug:
                continue
            fm, body = split_doc(self._read("main", s))
            for m in LINK_RE.finditer(body):
                try:
                    if norm_slug(m.group(1)) == slug:
                        a, b = max(0, m.start() - 60), min(len(body), m.end() + 60)
                        out.append({"slug": s, "title": fm.get("title") or title_of(s),
                                    "snippet": body[a:b].replace("\n", " ")})
                        break
                except WikiError:
                    continue
        return out

    def index(self, q: str = "", tag: str = "", owner: str = "", ns: str = "main") -> list[dict]:
        out = []
        ql = q.lower()
        for s in self._all(ns):
            fm, body = split_doc(self._read(ns, s))
            if tag and tag not in (fm.get("tags") or []):
                continue
            if owner and fm.get("owner") != owner:
                continue
            title = fm.get("title") or title_of(s)
            if ql and ql not in title.lower() and ql not in body.lower() and ql not in s.lower():
                continue
            last = self._git("log", "-1", "--format=%aI%x00%B", "--", self._path(ns, s)).split("\x00")
            actor = re.search(r"Ligand-Actor: (\S+)", last[1] if len(last) > 1 else "")
            out.append({"slug": s, "title": title, "owner": fm.get("owner"), "summary": fm.get("summary", ""),
                        "tags": fm.get("tags") or [], "updated_at": last[0] or None,
                        "updated_by": actor.group(1) if actor else None})
        return out

    def _log(self, paths: list[str], limit: int) -> list[dict]:
        fmt = "%x1e%H%x00%P%x00%aI%x00%B%x00"
        raw = self._git("log", f"-n{int(limit)}", f"--format={fmt}", "--numstat", "--", *paths)
        out = []
        for rec in raw.split("\x1e")[1:]:
            h, parents, at, body, rest = rec.split("\x00", 4)
            ins = dels = 0
            rel = None
            for line in rest.strip().splitlines():
                parts = line.split("\t")
                if len(parts) == 3:
                    ins += int(parts[0]) if parts[0].isdigit() else 0
                    dels += int(parts[1]) if parts[1].isdigit() else 0
                    rel = parts[2]
            if not rel:
                continue
            ns, fname = rel.split("/", 1)
            slug = fname[:-3]
            actor = re.search(r"Ligand-Actor: (\S+)", body)
            out.append({"rev": h, "parent_rev": (parents.split() or [None])[0], "slug": slug, "namespace": ns,
                        "title": title_of(slug), "actor": actor.group(1) if actor else None,
                        "summary": body.split("\n\nLigand-Actor:")[0].strip(), "at": at,
                        "insertions": ins, "deletions": dels})
        return out

    def recent(self, limit: int = 50) -> list[dict]:
        return self._log(["main", "talk"], min(max(limit, 1), 500))

    def history(self, slug: str, ns: str = "main", limit: int = 50) -> list[dict]:
        found = self._resolve(ns, slug)
        if not found:
            raise WikiError(404, f"no page {slug}")
        return self._log([self._path(ns, found)], min(max(limit, 1), 500))

    def diff(self, slug: str, frm: str, to: str, ns: str = "main") -> dict:
        found = self._resolve(ns, slug)
        if not found:
            raise WikiError(404, f"no page {slug}")
        if not to:
            to = self._rev(self._path(ns, found))
        if not frm:
            frm = self._git("log", "-1", "--format=%P", to).split()[0]
        try:
            a_fm, a = split_doc(self._read(ns, found, frm))
        except WikiError:
            a_fm, a = {}, ""
        b_fm, b = split_doc(self._read(ns, found, to))
        meta = self._git("log", "-1", "--format=%aI%x00%B", to).split("\x00")
        actor = re.search(r"Ligand-Actor: (\S+)", meta[1] if len(meta) > 1 else "")
        return {"slug": found, "from_rev": frm, "to_rev": to, "actor": actor.group(1) if actor else None,
                "summary": (meta[1] if len(meta) > 1 else "").split("\n\nLigand-Actor:")[0].strip(), "at": meta[0],
                "frontmatter_changed": a_fm != b_fm, "hunks": line_diff(a.splitlines(), b.splitlines())}

    # ---- writes -------------------------------------------------------------------------------
    @staticmethod
    def can_edit(actor: dict | None, ns: str, owner: str | None) -> bool:
        if not actor:
            return False
        return ns == "talk" or not owner or owner == actor["id"] or actor["kind"] == "human"

    def _emit(self, edit: dict, actor: dict):
        if self.store:
            self.store.emit("wiki.edited", edit, actor=actor["id"])

    def create(self, actor: dict, slug: str, body_md: str, title: str = "", owner: str | None = None,
               frontmatter: dict | None = None, summary: str = "") -> dict:
        slug = norm_slug(slug)
        with self.lock:
            if self._resolve("main", slug):
                raise WikiError(409, f"{slug} already exists")
            fm = dict(frontmatter or {})
            fm.update({"title": title or fm.get("title") or title_of(slug), "owner": owner})
            rel = self._path("main", slug)
            self._commit(rel, join_doc(fm, body_md), actor, summary or f"Create {title_of(slug)}")
            edit = self._log([rel], 1)[0]
        self._emit(edit, actor)
        return self.page(slug, viewer=actor, follow_redirect=False)

    def patch(self, actor: dict, slug: str, expected_rev: str, edits: list[dict], summary: str = "",
              frontmatter_patch: dict | None = None) -> dict:
        with self.lock:
            found = self._resolve("main", slug)
            if not found:
                raise WikiError(404, f"no page {slug}")
            rel = self._path("main", found)
            head = self._rev(rel)
            if not expected_rev or not head.startswith(expected_rev) or len(expected_rev) < 7:
                raise WikiError(409, f"revision mismatch: page is at {head[:7]}; re-read it and retry")
            fm, body = split_doc(self._read("main", found))
            if not self.can_edit(actor, "main", fm.get("owner")):
                raise WikiError(403, f"{found} is owned by {fm.get('owner')}; use Talk:{found} instead")
            for i, ed in enumerate(edits or []):
                t, r = ed.get("target", ""), ed.get("replacement", "")
                if not t:
                    raise WikiError(400, f"edit {i}: empty target")
                n = body.count(t)
                if n != 1:
                    raise WikiError(400, f"edit {i}: target found {n} times (must be exactly once): {t[:60]!r}")
                body = body.replace(t, r, 1)
            if frontmatter_patch:
                allowed = {k: v for k, v in frontmatter_patch.items() if k in ("title", "summary", "tags", "infobox")}
                if "owner" in frontmatter_patch and actor["kind"] == "human":
                    allowed["owner"] = frontmatter_patch["owner"]
                fm.update(allowed)
            new = join_doc(fm, body)
            if new == self._read("main", found):
                raise WikiError(400, "no change")
            self._commit(rel, new, actor, summary or "edit")
            edit = self._log([rel], 1)[0]
        self._emit(edit, actor)
        return self.page(found, viewer=actor, follow_redirect=False)

    def talk(self, actor: dict, slug: str, text: str, heading: str = "", client_id: str = "") -> dict:
        slug = norm_slug(slug)
        if not text.strip():
            raise WikiError(400, "empty comment")
        cid = re.sub(r"[^A-Za-z0-9_\-]", "", client_id)[:80]
        with self.lock:
            rel = self._path("talk", slug)
            exists = self._resolve("talk", slug)
            raw = self._read("talk", exists) if exists else join_doc({"title": f"Talk:{title_of(slug)}"}, "")
            if cid and f"<!-- talk:{cid} " in raw:
                return self.page(slug, "talk", viewer=actor)  # retry of the same post
            fm, body = split_doc(raw)
            block = ""
            if heading.strip():
                block += f"\n## {heading.strip()}\n"
            sig = f"— {actor.get('display') or actor['handle']} ({actor['id']}), {now()}"
            block += f"\n<!-- talk:{cid or now()} {actor['id']} -->\n{text.strip()}\n\n{sig}\n"
            self._commit(rel, join_doc(fm, body.rstrip("\n") + "\n" + block), actor,
                         f"Talk: {heading.strip() or 'comment'}")
            edit = self._log([rel], 1)[0]
        self._emit(edit, actor)
        return self.page(slug, "talk", viewer=actor)


def word_spans(a: str, b: str) -> tuple[list, list]:
    """Character spans that changed in a (deleted) and b (added), on word boundaries."""
    ta, tb = re.findall(r"\s+|\w+|[^\w\s]", a), re.findall(r"\s+|\w+|[^\w\s]", b)
    sa, sb = [], []
    sm = difflib.SequenceMatcher(None, ta, tb, autojunk=False)
    pa = [0]
    for t in ta:
        pa.append(pa[-1] + len(t))
    pb = [0]
    for t in tb:
        pb.append(pb[-1] + len(t))
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op in ("replace", "delete") and i2 > i1:
            sa.append([pa[i1], pa[i2]])
        if op in ("replace", "insert") and j2 > j1:
            sb.append([pb[j1], pb[j2]])
    return sa, sb


def line_diff(a: list[str], b: list[str], ctx: int = 3) -> list[dict]:
    hunks = []
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    for group in sm.get_grouped_opcodes(ctx):
        lines = []
        for op, i1, i2, j1, j2 in group:
            if op == "equal":
                lines += [{"op": "eq", "text": t} for t in a[i1:i2]]
                continue
            dels, adds = a[i1:i2], b[j1:j2]
            for k in range(max(len(dels), len(adds))):
                d = dels[k] if k < len(dels) else None
                ad = adds[k] if k < len(adds) else None
                if d is not None and ad is not None:
                    sd, sa_ = word_spans(d, ad)
                    lines.append({"op": "del", "text": d, "spans": sd})
                    lines.append({"op": "add", "text": ad, "spans": sa_})
                elif d is not None:
                    lines.append({"op": "del", "text": d, "spans": [[0, len(d)]]})
                else:
                    lines.append({"op": "add", "text": ad, "spans": [[0, len(ad)]]})
        hunks.append({"old_start": group[0][1] + 1, "new_start": group[0][3] + 1, "lines": lines})
    return hunks
