"""Stdlib-only HTML -> Markdown for web_fetch.

Parses into a small tree (tolerant of unclosed/stray tags, depth-capped), picks <main>/<article>
over <body>, drops boilerplate (nav, footer, scripts, svg...), and renders headings, paragraphs,
links, lists, code, tables, images with alt text, blockquotes and equations (as TeX where the page has it).
"""
from __future__ import annotations

import re
from html.parser import HTMLParser
from urllib.parse import urljoin

SKIP = {"script", "style", "svg", "noscript", "nav", "footer", "header", "aside", "form", "iframe",
        "template", "head", "title", "object", "canvas"}
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
BLOCK = {"address", "article", "blockquote", "body", "dd", "details", "dialog", "div", "dl", "dt",
         "fieldset", "figcaption", "figure", "h1", "h2", "h3", "h4", "h5", "h6", "hgroup", "hr",
         "html", "li", "main", "ol", "p", "pre", "section", "summary", "table", "tbody", "td",
         "tfoot", "th", "thead", "tr", "ul", "caption", "center"}
# start tag -> (open tags it implicitly closes, tags that stop the search)
_P_CLOSERS = {t for t in BLOCK if t not in {"html", "body"}}
IMPLICIT = {
    "li": ({"li"}, {"ul", "ol", "table", "blockquote"}),
    "dt": ({"dt", "dd"}, {"dl", "table"}),
    "dd": ({"dt", "dd"}, {"dl", "table"}),
    "tr": ({"tr", "td", "th"}, {"table"}),
    "td": ({"td", "th"}, {"tr", "table"}),
    "th": ({"td", "th"}, {"tr", "table"}),
    "thead": ({"thead", "tbody", "tr", "td", "th"}, {"table"}),
    "tbody": ({"thead", "tbody", "tr", "td", "th"}, {"table"}),
    "tfoot": ({"thead", "tbody", "tr", "td", "th"}, {"table"}),
}
MAX_DEPTH = 150        # tree depth cap: deeper tags are flattened into their deepest kept ancestor
MAX_LIST_INDENT = 8    # list nesting levels that still add indentation


class Node:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag, attrs=None, parent=None):
        self.tag, self.attrs, self.children, self.parent = tag, dict(attrs or {}), [], parent


class _TreeBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("#root")
        self.stack = [self.root]
        self.skip_tag, self.skip_depth = None, 0
        self.base_href = None

    def _in(self, tags):
        return any(n.tag in tags for n in self.stack)

    def _pop_to(self, i):
        del self.stack[i:]

    def handle_starttag(self, tag, attrs):
        if tag == "base" and self.base_href is None:
            self.base_href = dict(attrs).get("href")
        if self.skip_tag:
            if tag == self.skip_tag:
                self.skip_depth += 1
            return
        # <header> inside main/article usually holds the page title, so keep it there
        if tag in SKIP and not (tag == "header" and self._in({"main", "article"})):
            if tag not in VOID:
                self.skip_tag, self.skip_depth = tag, 1
            return
        closers, stops = IMPLICIT.get(tag, (None, None))
        if closers is None and tag in _P_CLOSERS:
            closers, stops = {"p"}, BLOCK - {"p"}
        if closers:
            for i in range(len(self.stack) - 1, 0, -1):
                t = self.stack[i].tag
                if t in closers:
                    self._pop_to(i)
                    break
                if t in stops:
                    break
        node = Node(tag, attrs, self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in VOID and len(self.stack) < MAX_DEPTH:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        if tag == "base" and self.base_href is None:
            self.base_href = dict(attrs).get("href")
        if self.skip_tag or tag in SKIP:
            return
        self.handle_starttag(tag, attrs)
        if tag not in VOID and self.stack[-1].tag == tag:
            self.stack.pop()

    def handle_endtag(self, tag):
        if self.skip_tag:
            if tag == self.skip_tag:
                self.skip_depth -= 1
                if self.skip_depth == 0:
                    self.skip_tag = None
            return
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                self._pop_to(i)
                return
        # stray end tag: ignore

    def handle_data(self, data):
        if not self.skip_tag and data:
            # \x00/\x01 are the renderer's internal markers
            self.stack[-1].children.append(data.replace("\x00", "").replace("\x01", ""))


def _find_all(node, tags, out):
    """Outermost descendants with a tag in `tags`, in document order."""
    for c in node.children:
        if isinstance(c, Node):
            if c.tag in tags:
                out.append(c)
            else:
                _find_all(c, tags, out)
    return out


def _raw_text(node):
    parts = []

    def walk(n):
        for c in n.children:
            if isinstance(c, str):
                parts.append(c)
            elif c.tag == "br":
                parts.append("\n")
            else:
                walk(c)
    walk(node)
    return "".join(parts)


def _linear(node) -> str:
    """MathML without TeX in it, written as TeX: what stands above, below or under what must not run together."""
    if isinstance(node, str):
        return " ".join(node.split())
    if node.tag in ("annotation", "annotation-xml"):
        return ""
    done = [(isinstance(c, Node), _linear(c)) for c in node.children]     # once each: twice would double at every level
    kids, parts = [t for _, t in done], [t for is_node, t in done if is_node]
    if node.tag == "mfrac" and len(parts) == 2:
        return f"\\frac{{{parts[0]}}}{{{parts[1]}}}"
    if node.tag == "msqrt":
        return f"\\sqrt{{{''.join(kids)}}}"
    if node.tag == "mroot" and len(parts) == 2:
        return f"\\sqrt[{parts[1]}]{{{parts[0]}}}"
    if node.tag in ("msub", "munder") and len(parts) == 2:
        return f"{parts[0]}_{{{parts[1]}}}"
    if node.tag in ("msup", "mover") and len(parts) == 2:
        return f"{parts[0]}^{{{parts[1]}}}"
    if node.tag in ("msubsup", "munderover") and len(parts) == 3:
        return f"{parts[0]}_{{{parts[1]}}}^{{{parts[2]}}}"
    if node.tag == "mtr":
        return " & ".join(parts)
    if node.tag == "mtable":
        return " \\\\ ".join(parts)
    return "".join(kids)


def _tex(math) -> str:
    """The TeX a page keeps in its MathML (arXiv: alttext; KaTeX, pandoc: an annotation), or else made from it."""
    tex = math.attrs.get("alttext") or next((_raw_text(n) for n in _find_all(math, {"annotation"}, [])
                                             if "tex" in (n.attrs.get("encoding") or "").lower()), "")
    return " ".join(tex.split()) or _linear(math)


def _fence(text, char="`", minimum=3):
    longest = max((len(m) for m in re.findall(re.escape(char) + "+", text)), default=0)
    return char * max(minimum, longest + 1)


def _lang(node):
    for n in [node] + [c for c in node.children if isinstance(c, Node) and c.tag == "code"]:
        for cls in n.attrs.get("class", "").split():
            for pre in ("language-", "lang-"):
                if cls.startswith(pre):
                    return cls[len(pre):]
    return ""


class _Renderer:
    def __init__(self, base_url, store=None, has_math=None):
        self.base = base_url
        self.lines = []           # finished output lines
        self.buf = []             # inline fragments of the block being built
        self.prefix = []          # indentation / "> " stack
        self.marker = None        # pending list marker for the next emitted line
        self.store = store if store is not None else []   # verbatim snippets (code), by placeholder
        self.list_depth = 0
        self.has_math = has_math if has_math is not None else {}   # node -> whether there's a formula in it, looked up once

    # --- output plumbing ---
    def _keep(self, s):
        self.store.append(s)
        return f"\x00{len(self.store) - 1}\x00"

    def _line_prefix(self):
        if self.marker is not None:
            p = "".join(self.prefix[:-1]) + self.marker
            self.marker = None
            return p
        return "".join(self.prefix)

    def flush(self):
        text = re.sub(r"\s+", " ", "".join(self.buf))   # \x01 marks a <br>
        self.buf = []
        for ln in text.split("\x01"):
            ln = ln.strip()
            if ln:
                self.lines.append(self._line_prefix() + ln)

    def blank(self):
        self.flush()
        if self.lines and self.lines[-1].strip(" >") != "":
            self.lines.append("".join(self.prefix).rstrip())

    def url(self, u):
        u = (u or "").strip()
        if not u or u.lower().startswith(("javascript:", "vbscript:", "data:")):
            return ""
        return urljoin(self.base, u) if self.base else u

    # --- rendering ---
    def children(self, node):
        for c in node.children:
            if isinstance(c, str):
                self.buf.append(c)
            else:
                self.render(c)

    def render(self, node):
        tag = node.tag
        if "katex-html" in (node.attrs.get("class") or "").split():     # the same formula again, as positioned letters
            return
        h = getattr(self, "_" + tag, None)
        if h:
            h(node)
        elif tag in BLOCK:
            self.blank() if self.list_depth == 0 else self.flush()
            self.children(node)
            self.blank() if self.list_depth == 0 else self.flush()
        else:
            self.children(node)

    def _heading(self, node, n):
        self.blank()
        self.buf.append("#" * n + " ")
        self.children(node)
        if "".join(self.buf).strip("# \t\n") == "":
            self.buf = []
        self.blank()

    def _h1(self, n): self._heading(n, 1)
    def _h2(self, n): self._heading(n, 2)
    def _h3(self, n): self._heading(n, 3)
    def _h4(self, n): self._heading(n, 4)
    def _h5(self, n): self._heading(n, 5)
    def _h6(self, n): self._heading(n, 6)

    def _br(self, node):
        self.buf.append("\x01")

    def _hr(self, node):
        self.blank()
        self.lines.append("".join(self.prefix) + "---")
        self.blank()

    def _a(self, node):
        href = self.url(node.attrs.get("href"))
        if not href:
            return self.children(node)
        start = len(self.buf)
        self.children(node)
        inner = "".join(self.buf[start:])
        if not inner.strip():
            del self.buf[start:]
            return
        self.buf[start:] = ["[" + inner.strip() + f"]({href})"]

    def _math(self, node):
        tex = _tex(node)
        if tex:
            mark = "$$" if node.attrs.get("display") == "block" else "$"
            self.buf.append(self._keep(f"{mark}{tex}{mark}"))

    def _img(self, node):
        if "mwe-math-fallback" in (node.attrs.get("class") or ""):      # Wikipedia: a picture of the formula beside it
            near = node.parent.parent or node.parent
            if near not in self.has_math:
                self.has_math[near] = bool(_find_all(near, {"math"}, []))
            if self.has_math[near]:
                return
        alt = (node.attrs.get("alt") or "").strip()
        if alt:
            src = self.url(node.attrs.get("src"))
            self.buf.append(f"![{alt}]({src})" if src else f"![{alt}]")

    def _code(self, node):
        t = _raw_text(node)
        if t:
            f = _fence(t, minimum=1)
            pad = " " if t.startswith("`") or t.endswith("`") else ""
            self.buf.append(self._keep(f"{f}{pad}{t}{pad}{f}"))

    _kbd = _samp = _tt = _code

    def _pre(self, node):
        self.blank()
        t = _raw_text(node)
        if t.startswith("\n"):
            t = t[1:]
        t = t.rstrip("\n")
        f = _fence(t)
        self.lines.append(self._line_prefix() + self._keep(f"{f}{_lang(node)}\n{t}\n{f}"))
        self.blank()

    def _blockquote(self, node):
        self.blank()
        self.prefix.append("> ")
        self.children(node)
        self.flush()
        quote = "".join(self.prefix).rstrip()
        while self.lines and self.lines[-1] == quote:   # no trailing ">" lines
            self.lines.pop()
        self.prefix.pop()
        if self.lines:
            self.lines.append("".join(self.prefix).rstrip())

    def _list(self, node, ordered):
        self.flush() if self.list_depth else self.blank()
        self.list_depth += 1
        n = int(node.attrs.get("start") or 1) if ordered and (node.attrs.get("start") or "1").isdigit() else 1
        for c in node.children:
            if isinstance(c, str):
                if c.strip():   # stray text directly inside a list
                    self.buf.append(c)
                continue
            if c.tag != "li":
                self.render(c)
                continue
            self.flush()
            if self.marker is not None:   # parent item had no text of its own
                self.lines.append(self._line_prefix().rstrip())
            marker = f"{n}. " if ordered else "- "
            n += 1
            # past MAX_LIST_INDENT levels items stop indenting further (depth guard on the output width)
            self.prefix.append(" " * len(marker) if self.list_depth <= MAX_LIST_INDENT else "")
            self.marker = marker
            self.children(c)
            self.flush()
            if self.marker is not None:   # empty item
                self.marker = None
            self.prefix.pop()
        self.list_depth -= 1
        self.flush() if self.list_depth else self.blank()

    def _ul(self, node): self._list(node, False)
    def _ol(self, node): self._list(node, True)
    _menu = _ul

    def _cell(self, node):
        sub = _Renderer(self.base, self.store, self.has_math)
        sub.children(node)
        sub.flush()
        return " ".join(ln.strip() for ln in sub.lines if ln.strip()).replace("|", "\\|")

    def _table(self, node):
        self.blank()
        rows = []
        for tr in _find_all(node, {"tr"}, []):
            cells = [c for c in tr.children if isinstance(c, Node) and c.tag in ("td", "th")]
            if cells:
                rows.append(([self._cell(c) for c in cells], all(c.tag == "th" for c in cells)))
        cap = [c for c in node.children if isinstance(c, Node) and c.tag == "caption"]
        if cap:
            self.buf.append(self._cell(cap[0]))
            self.blank()
        pre = "".join(self.prefix)
        for i, (cells, is_head) in enumerate(rows):
            self.lines.append(pre + "| " + " | ".join(cells) + " |")
            if i == 0 and (is_head or len(rows) > 1):
                self.lines.append(pre + "|" + "|".join(" --- " for _ in cells) + "|")
        self.blank()


def html_to_markdown(html: str, base_url: str = "") -> str:
    """Convert an HTML document to Markdown, preferring <main>/<article> content over the full body."""
    p = _TreeBuilder()
    try:
        p.feed(html)
        p.close()
    except Exception:  # noqa: BLE001 - html.parser is lenient, but never let a bad page kill the fetch
        pass
    if p.base_href:
        base_url = urljoin(base_url, p.base_href)
    roots = _find_all(p.root, {"main"}, []) or _find_all(p.root, {"article"}, []) \
        or _find_all(p.root, {"body"}, []) or [p.root]
    r = _Renderer(base_url)
    for root in roots:
        r.render(root) if root is not p.root else r.children(root)
        r.blank()
    r.flush()
    out = "\n".join(ln.rstrip() for ln in r.lines)
    out = re.sub(r"\n{3,}", "\n\n", out).strip("\n")
    # verbatim snippets go back in last so their whitespace is untouched; prefix continuation lines
    def put(m):
        return r.store[int(m.group(1))]

    def put_line(line):
        m = re.match(r"^(.*?)\x00(\d+)\x00$", line)
        if m and r.store[int(m.group(2))].count("\n") and "\x00" not in m.group(1):
            pre = m.group(1)
            cont = re.sub(r"[^> ]", " ", pre)
            body = r.store[int(m.group(2))].split("\n")
            return "\n".join([pre + body[0]] + [(cont + b) if b else cont.rstrip() for b in body[1:]])
        return re.sub(r"\x00(\d+)\x00", put, line)
    return "\n".join(put_line(ln) for ln in out.split("\n"))
