"""The ligand wiki: Markdown pages in a git repo owned by the `ligand` user (docs/wire.md, Wiki section).

Layout: <dir>/main/<Slug>.md, <dir>/talk/<Slug>.md. Each file starts with a JSON frontmatter block between
`---` lines (JSON is valid YAML, so Obsidian still reads it):
    ---
    {"title": "...", "owner": "ptc_..."|null, "summary": "...", "tags": [...], "infobox": {...}|null}
    ---
    body markdown with [[Wiki_Links]]

A page's `rev` is the oid of the last commit that touched its file. Every write is one commit with a
`Ligand-Actor: <participant id>` trailer; edits made from an agent session also carry `Ligand-Session: <session id>`
and are authored as the session's handle (e.g. flash-amber-finch), otherwise the author is the participant. Ownership
stays per participant. The server also emits a `wiki.edited` event into the hash-chained log. Writes go through this module only (agents use the wiki_* tools), never the filesystem.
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
FM_KEYS = ("title", "owner", "summary", "tags", "infobox", "moved_from")
REV_RE = re.compile(r"[0-9a-f]{7,40}")
MAX_BODY = 500_000
WORD_DIFF_MAX = 2000   # longer lines are marked whole (SequenceMatcher is quadratic)


def one_line(s, limit: int = 200) -> str:
    """Summaries/headings: one line, no control characters (they can forge trailers or break log parsing)."""
    s = re.sub(r"[\x00-\x1f\x7f]+", " ", str(s or "")).strip()
    return s[:limit]


def check_rev(rev: str) -> str:
    if not REV_RE.fullmatch(rev or ""):
        raise WikiError(400, f"bad rev {rev[:20]!r}")
    return rev


def clean_fm(fm: dict) -> dict:
    out = {}
    for k in ("title", "summary"):
        if k in fm and fm[k] is not None:
            if not isinstance(fm[k], str):
                raise WikiError(400, f"frontmatter {k} must be a string")
            out[k] = one_line(fm[k], 300)
    if "tags" in fm and fm["tags"] is not None:
        if not isinstance(fm["tags"], list) or not all(isinstance(t, str) for t in fm["tags"]):
            raise WikiError(400, "frontmatter tags must be a list of strings")
        out["tags"] = [one_line(t, 60) for t in fm["tags"]][:30]
    if "infobox" in fm:
        if fm["infobox"] is not None and not isinstance(fm["infobox"], dict):
            raise WikiError(400, "frontmatter infobox must be an object")
        out["infobox"] = fm["infobox"]
    if "owner" in fm:
        out["owner"] = fm["owner"] if isinstance(fm["owner"], str) else None
    return out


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
    """Frontmatter + body. If a frontmatter block exists but isn't our JSON (e.g. rewritten as YAML elsewhere),
    returns {"_unparsed": True} so ownership fails closed."""
    if raw.startswith("---\n"):
        end = raw.find("\n---\n", 4)
        if end != -1:
            try:
                fm = json.loads(raw[4:end])
                if isinstance(fm, dict):
                    return fm, raw[end + 5:]
            except ValueError:
                pass
            return {"_unparsed": True}, raw[end + 5:]
    return {}, raw


def _moved_from(fm: dict) -> list[dict]:
    """Earlier names of a page as [{slug, rev}] (rev = that name's last revision before the move).
    Anything malformed (hand edits) is ignored rather than trusted."""
    raw = fm.get("moved_from")
    if not isinstance(raw, list):
        return []
    return [m for m in raw if isinstance(m, dict) and isinstance(m.get("slug"), str)
            and SLUG_RE.match(m["slug"]) and ".." not in m["slug"]
            and isinstance(m.get("rev"), str) and REV_RE.fullmatch(m["rev"])][-20:]


def join_doc(fm: dict, body: str) -> str:
    clean = {k: fm.get(k) for k in FM_KEYS if fm.get(k) is not None}
    return "---\n" + json.dumps(clean, ensure_ascii=False, indent=1) + "\n---\n" + body.rstrip("\n") + "\n"


def _trailers(body: str) -> dict:
    """Ligand-* trailers from the commit message's last paragraph (last one of each key wins). The summary is
    the single-line first paragraph, so it can't add a trailer, even on commits that have no real one."""
    paras = (body or "").strip().split("\n\n")
    if len(paras) < 2:
        return {}
    return dict(re.findall(r"^(Ligand-[A-Za-z]+): (\S+)$", paras[-1], re.M))


def _by(body: str, author: str) -> dict:
    """Who made a commit: participant id, and the session + its handle (the author name) if it came from one."""
    t = _trailers(body)
    ses = t.get("Ligand-Session")
    return {"actor": t.get("Ligand-Actor"), "session": ses, "session_handle": (author or None) if ses else None,
            "model": t.get("Ligand-Model") if ses else None}


def _summary(body: str) -> str:
    return (body or "").split("\n\nLigand-Actor:")[0].strip()


def _session_of(actor: dict) -> tuple[str, str] | None:
    """(session id, handle) when the actor is acting for a session; both must be well-formed, so the trailer,
    the author name and the signature always agree."""
    ses, h = actor.get("session"), actor.get("session_handle")
    if isinstance(ses, str) and isinstance(h, str) and re.fullmatch(r"[A-Za-z0-9_\-]{1,80}", ses) \
            and re.fullmatch(r"[a-z0-9][a-z0-9\-]{0,79}", h):
        return ses, h
    return None


def _commit_msg(summary: str, actor: dict) -> str:
    msg = f"{summary}\n\nLigand-Actor: {actor['id']}"
    ses = _session_of(actor)
    if not ses:
        return msg
    msg += f"\nLigand-Session: {ses[0]}"
    model = actor.get("model")
    if isinstance(model, str) and re.fullmatch(r"[A-Za-z0-9._:/\-]{1,80}", model):
        msg += f"\nLigand-Model: {model}"
    return msg


def _name(actor: dict) -> str:
    """Who to show: the session handle when acting for a session, else the participant's display name."""
    ses = _session_of(actor)
    return ses[1] if ses else one_line(actor.get("display") or actor["handle"], 60)


def _author(actor: dict) -> tuple[str, str]:
    return _name(actor), f"{actor['handle']}@ligand"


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
               "GIT_CONFIG_GLOBAL": "/dev/null", "LC_ALL": "C", "GIT_LITERAL_PATHSPECS": "1"}
        name, email = env_author or ("ligand", "ligand@localhost")
        env.update({"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
                    "GIT_COMMITTER_NAME": "ligand", "GIT_COMMITTER_EMAIL": "ligand@localhost"})
        r = subprocess.run(["git", "-C", self.root, "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args],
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
            r = subprocess.run(["git", "-C", self.root, "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "show", "--end-of-options", f"{rev}:{rel}"],
                               capture_output=True, text=True, env={**os.environ, "GIT_LITERAL_PATHSPECS": "1"})
            if r.returncode:
                raise WikiError(404, f"{slug} has no revision {rev}")
            return r.stdout
        with open(os.path.join(self.root, rel), encoding="utf-8") as f:
            return f.read()

    def _commit(self, rel: str, content: str, actor: dict, summary: str) -> str:
        """Write + commit as one step: if the commit fails, the file is restored, so nothing unrecorded is served."""
        if len(content.encode()) > MAX_BODY:
            raise WikiError(413, f"page too large (max {MAX_BODY} bytes)")
        msg = _commit_msg(one_line(summary) or "edit", actor)
        path = os.path.join(self.root, rel)
        existed = os.path.exists(path)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        try:
            self._git("add", "--", rel)
            self._git("commit", "-q", "-m", msg, "--", rel, env_author=_author(actor))
        except Exception:
            if existed:
                self._git("checkout", "HEAD", "--", rel, check=False)
            else:
                self._git("rm", "-q", "--cached", "--", rel, check=False)
                os.unlink(path)
            raise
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
        last = self._git("log", "-1", "--format=%H%x00%aI%x00%an%x00%B", "--", rel).split("\x00")
        by = _by(last[3] if len(last) > 3 else "", last[2] if len(last) > 2 else "")
        out = {"slug": found, "namespace": ns, "title": fm.get("title") or title_of(found),
               "rev": rev or last[0], "owner": fm.get("owner"),
               "frontmatter": {"summary": fm.get("summary", ""), "tags": fm.get("tags") or [],
                               "infobox": fm.get("infobox")},
               "updated_at": last[1] if len(last) > 1 else None, "updated_by": by["actor"],
               "updated_by_session": by["session"], "updated_by_session_handle": by["session_handle"],
               "updated_by_model": by["model"]}
        if summary_only:
            return out
        out["editable_by_viewer"] = self.can_edit(viewer, ns, fm.get("owner"), fm.get("_unparsed", False)) if viewer else False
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
        return len(re.findall(r"^<!-- talk:\S+ \S+ -->$", self._read("talk", slug), re.M))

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
            last = self._git("log", "-1", "--format=%aI%x00%an%x00%B", "--", self._path(ns, s)).split("\x00")
            by = _by(last[2] if len(last) > 2 else "", last[1] if len(last) > 1 else "")
            out.append({"slug": s, "title": title, "owner": fm.get("owner"), "summary": fm.get("summary", ""),
                        "tags": fm.get("tags") or [], "updated_at": last[0] or None,
                        "updated_by": by["actor"], "updated_by_session": by["session"],
                        "updated_by_session_handle": by["session_handle"], "updated_by_model": by["model"]})
        return out

    def _log(self, paths: list[str], limit: int, until: str | None = None) -> list[dict]:
        fmt = "%x1e%H%x00%P%x00%aI%x00%an%x00%B%x00"
        rng = ["--end-of-options", check_rev(until)] if until else []
        raw = self._git("log", f"-n{int(limit)}", f"--format={fmt}", "--numstat", *rng, "--", *paths)
        out = []
        for rec in raw.split("\x1e")[1:]:
            h, parents, at, author, body, rest = rec.split("\x00", 5)
            ins = dels = 0
            rels = []
            for line in rest.strip().splitlines():
                parts = line.split("\t")
                if len(parts) == 3:
                    ins += int(parts[0]) if parts[0].isdigit() else 0
                    dels += int(parts[1]) if parts[1].isdigit() else 0
                    rels.append(parts[2])
            if not rels:
                continue
            # a move touches several files: label the entry with the first requested path it touched
            rel = next((r for p in paths for r in rels if r == p or r.startswith(p.rstrip("/") + "/")), rels[0])
            ns, fname = rel.split("/", 1)
            slug = fname[:-3]
            by = _by(body, author)
            out.append({"rev": h, "parent_rev": self._file_parent(h, rel), "slug": slug, "namespace": ns,
                        "title": title_of(slug), "actor": by["actor"],
                        "summary": _summary(body), "at": at,
                        "insertions": ins, "deletions": dels,
                        "session": by["session"], "session_handle": by["session_handle"],
                        "model": by["model"]})
        return out

    def _file_parent(self, rev: str, rel: str):
        """The previous commit that touched this page (None for its first revision), not git's parent commit."""
        out = self._git("log", "-1", "--format=%H", "--end-of-options", f"{rev}^", "--", rel, check=False).strip()
        return out or None

    def recent(self, limit: int = 50) -> list[dict]:
        return self._log(["main", "talk"], min(max(limit, 1), 500))

    def history(self, slug: str, ns: str = "main", limit: int = 50) -> list[dict]:
        found = self._resolve(ns, slug)
        if not found:
            raise WikiError(404, f"no page {slug}")
        limit = min(max(limit, 1), 500)
        out = self._log([self._path(ns, found)], limit)
        if ns == "main":   # a moved page keeps the history it had under earlier names, up to each move
            fm, _ = split_doc(self._read(ns, found))
            for prev in _moved_from(fm):
                out += self._log([self._path(ns, prev["slug"])], limit, until=prev["rev"])
            seen, merged = set(), []
            for e in sorted(out, key=lambda e: e["at"], reverse=True):
                if e["rev"] not in seen:
                    seen.add(e["rev"])
                    merged.append(e)
            out = merged[:limit]
        return out

    def diff(self, slug: str, frm: str, to: str, ns: str = "main") -> dict:
        found = self._resolve(ns, slug)
        if not found:
            raise WikiError(404, f"no page {slug}")
        to = check_rev(to) if to else self._rev(self._path(ns, found))
        if frm:
            check_rev(frm)
        else:
            parents = self._git("log", "-1", "--format=%P", "--end-of-options", to).split()
            frm = parents[0] if parents else ""
        if frm:
            a_fm, a = split_doc(self._read(ns, found, frm))
        else:
            a_fm, a = {}, ""
        b_fm, b = split_doc(self._read(ns, found, to))
        meta = self._git("log", "-1", "--format=%aI%x00%an%x00%B", "--end-of-options", to).split("\x00")
        by = _by(meta[2] if len(meta) > 2 else "", meta[1] if len(meta) > 1 else "")
        return {"slug": found, "from_rev": frm, "to_rev": to, "actor": by["actor"],
                "summary": _summary(meta[2] if len(meta) > 2 else ""), "at": meta[0],
                "frontmatter_changed": a_fm != b_fm, "hunks": line_diff(a.splitlines(), b.splitlines()),
                "session": by["session"], "session_handle": by["session_handle"], "model": by["model"]}

    # ---- writes -------------------------------------------------------------------------------
    @staticmethod
    def can_edit(actor: dict | None, ns: str, owner: str | None, unparsed: bool = False) -> bool:
        if not actor:
            return False
        if actor["kind"] == "human" or ns == "talk":
            return True
        if unparsed:
            return False   # can't tell who owns it: fail closed for agents
        return not owner or owner == actor["id"]

    def _emit(self, edit: dict, actor: dict):
        if self.store:
            self.store.emit("wiki.edited", edit, actor=actor["id"])

    def create(self, actor: dict, slug: str, body_md: str, title: str = "", owner: str | None = None,
               frontmatter: dict | None = None, summary: str = "") -> dict:
        slug = norm_slug(slug)
        with self.lock:
            if self._resolve("main", slug):
                raise WikiError(409, f"{slug} already exists")
            if not isinstance(body_md, str):
                raise WikiError(400, "body_md must be a string")
            fm = clean_fm(dict(frontmatter or {}))
            fm.update({"title": one_line(title, 300) or fm.get("title") or title_of(slug), "owner": owner})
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
            if not self.can_edit(actor, "main", fm.get("owner"), fm.get("_unparsed", False)):
                raise WikiError(403, f"{found} is owned by {fm.get('owner')}; use Talk:{found} instead")
            if fm.get("_unparsed"):
                raise WikiError(400, f"{found} has frontmatter ligand can't read; fix it by hand first")
            for i, ed in enumerate(edits or []):
                if not isinstance(ed, dict) or not isinstance(ed.get("target", ""), str) \
                        or not isinstance(ed.get("replacement", ""), str):
                    raise WikiError(400, f"edit {i}: needs string target and replacement")
                t, r = ed.get("target", ""), ed.get("replacement", "")
                if not t:
                    raise WikiError(400, f"edit {i}: empty target")
                n = body.count(t)
                if n != 1:
                    raise WikiError(400, f"edit {i}: target found {n} times (must be exactly once): {t[:60]!r}")
                body = body.replace(t, r, 1)
            if frontmatter_patch:
                if not isinstance(frontmatter_patch, dict):
                    raise WikiError(400, "frontmatter_patch must be an object")
                allowed = clean_fm({k: v for k, v in frontmatter_patch.items() if k in ("title", "summary", "tags", "infobox")})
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

    def move(self, actor: dict, slug: str, new_slug: str, expected_rev: str, summary: str = "") -> dict:
        """Rename a page (and its Talk page). The old name becomes a redirect, so links keep working;
        history() follows the page through its earlier names. One commit."""
        new_slug = norm_slug(new_slug)
        with self.lock:
            found = self._resolve("main", slug)
            if not found:
                raise WikiError(404, f"no page {slug}")
            if found == new_slug:
                raise WikiError(400, "that is already the page's name")
            target = self._resolve("main", new_slug)
            if target and target != found:
                # allowed only onto a redirect back to this page (undoing a move)
                m = REDIRECT_RE.match(split_doc(self._read("main", target))[1])
                if not (m and self._resolve("main", m.group(1)) == found):
                    raise WikiError(409, f"{new_slug} already exists")
            old_rel, new_rel = self._path("main", found), self._path("main", new_slug)
            head = self._rev(old_rel)
            if not expected_rev or not head.startswith(expected_rev) or len(expected_rev) < 7:
                raise WikiError(409, f"revision mismatch: page is at {head[:7]}; re-read it and retry")
            fm, body = split_doc(self._read("main", found))
            if not self.can_edit(actor, "main", fm.get("owner"), fm.get("_unparsed", False)):
                raise WikiError(403, f"{found} is owned by {fm.get('owner')}; use Talk:{found} instead")
            if fm.get("_unparsed"):
                raise WikiError(400, f"{found} has frontmatter ligand can't read; fix it by hand before moving")
            if REDIRECT_RE.match(body):
                raise WikiError(400, f"{found} is a redirect; move the page it points to instead")
            if fm.get("title") in (None, "", title_of(found)):
                fm["title"] = title_of(new_slug)   # default titles follow the name; custom titles stay
            fm["moved_from"] = [*_moved_from(fm), {"slug": found, "rev": head}][-20:]
            writes = {new_rel: join_doc(fm, body),   # the stub keeps the owner, so nobody can retarget it
                      old_rel: join_doc({"owner": fm.get("owner")}, f"#REDIRECT [[{new_slug}]]\n")}
            old_talk, new_talk = self._resolve("talk", found), self._resolve("talk", new_slug)
            if old_talk and new_talk and new_talk != old_talk:
                raise WikiError(409, f"Talk:{new_slug} already exists; can't move Talk:{found} onto it")
            removes = []
            if old_talk and old_talk != new_slug:
                t_old, t_new = self._path("talk", old_talk), self._path("talk", new_slug)
                writes[t_new] = self._read("talk", old_talk)
                removes.append(t_old)
            if any(len(c.encode()) > MAX_BODY for c in writes.values()):
                raise WikiError(413, f"page too large (max {MAX_BODY} bytes)")
            touched = [*writes, *removes]
            msg = _commit_msg(one_line(summary) or f"Move {title_of(found)} to {title_of(new_slug)}", actor)
            created = [r for r in writes if not os.path.exists(os.path.join(self.root, r))]
            try:
                for rel, content in writes.items():
                    with open(os.path.join(self.root, rel), "w", encoding="utf-8") as f:
                        f.write(content)
                for rel in removes:
                    os.unlink(os.path.join(self.root, rel))
                self._git("add", "-A", "--", *touched)
                self._git("commit", "-q", "-m", msg, "--", *touched, env_author=_author(actor))
            except Exception:
                self._git("reset", "-q", "HEAD", "--", *touched, check=False)
                for rel in created:
                    if os.path.exists(os.path.join(self.root, rel)):
                        os.unlink(os.path.join(self.root, rel))
                self._git("checkout", "HEAD", "--", *[r for r in touched if r not in created], check=False)
                raise
            edit = self._log([new_rel], 1)[0]
        self._emit(edit, actor)
        return self.page(new_slug, viewer=actor, follow_redirect=False)

    def talk(self, actor: dict, slug: str, text: str, heading: str = "", client_id: str = "") -> dict:
        slug = norm_slug(slug)
        if not isinstance(text, str) or not text.strip():
            raise WikiError(400, "empty comment")
        # without a client id, two sessions of one agent posting in the same second must not look like a retry
        cid = re.sub(r"[^A-Za-z0-9_\-]", "", str(client_id or ""))[:80] \
            or re.sub(r"[^A-Za-z0-9_\-]", "", f"{now()}-{(_session_of(actor) or [''])[0]}")[:80].rstrip("-")
        # neutralise anything that could pose as a marker or a signature
        text = text.strip().replace("<!--", "&lt;!--")
        text = re.sub(r"^(\s*)— ", r"\1\\— ", text, flags=re.M)
        heading = one_line(heading, 120)
        with self.lock:
            exists = self._resolve("talk", slug)
            slug = exists or slug
            rel = self._path("talk", slug)
            raw = self._read("talk", exists) if exists else join_doc({"title": f"Talk:{title_of(slug)}"}, "")
            marker = f"<!-- talk:{cid} {actor['id']} -->"
            if re.search(r"^" + re.escape(marker) + r"$", raw, re.M):
                return self.page(slug, "talk", viewer=actor)  # retry of the same post
            fm, body = split_doc(raw)
            block = ""
            if heading:
                block += f"\n## {heading}\n"
            sig = f"— {_name(actor)}, {now()[:16].replace('T', ' ')} UTC"
            block += f"\n{marker}\n{text}\n\n{sig}\n"
            self._commit(rel, join_doc(fm, body.rstrip("\n") + "\n" + block), actor,
                         f"Talk: {heading or 'comment'}")
            edit = self._log([rel], 1)[0]
        self._emit(edit, actor)
        return self.page(slug, "talk", viewer=actor)


def word_spans(a: str, b: str) -> tuple[list, list]:
    """Character spans that changed in a (deleted) and b (added), on word boundaries."""
    if len(a) > WORD_DIFF_MAX or len(b) > WORD_DIFF_MAX:
        return [[0, len(a)]], [[0, len(b)]]
    ma = list(re.finditer(r"\w+|[^\w\s]", a))
    mb = list(re.finditer(r"\w+|[^\w\s]", b))
    sa, sb = [], []
    sm = difflib.SequenceMatcher(None, [m.group() for m in ma], [m.group() for m in mb])
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op in ("replace", "delete") and i2 > i1:
            sa.append([ma[i1].start(), ma[i2 - 1].end()])
        if op in ("replace", "insert") and j2 > j1:
            sb.append([mb[j1].start(), mb[j2 - 1].end()])
    return sa, sb


def line_diff(a: list[str], b: list[str], ctx: int = 3) -> list[dict]:
    hunks = []
    if len(a) + len(b) > 20000:
        raise WikiError(413, "diff too large to show")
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
