"""web_fetch HTML -> Markdown conversion (no network beyond a loopback server)."""
import json
import tempfile
import os
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ligand import pdf, tools as T  # noqa: E402
from ligand.htmlmd import html_to_markdown as md  # noqa: E402

BASE = "https://docs.example.com/v2/guide/page.html"


class Boilerplate(unittest.TestCase):
    def test_nav_footer_dropped_main_preferred(self):
        h = """<html><body><header><a href="/">Logo</a></header><nav><a href="/x">NavLink</a></nav>
        <aside>Sidebar</aside><div>Outside main</div>
        <main><h1>Title</h1><p>Body text.</p></main><footer>Copyright</footer></body></html>"""
        out = md(h, BASE)
        self.assertTrue(out.startswith("# Title"), out)
        self.assertIn("Body text.", out)
        for junk in ("Logo", "NavLink", "Sidebar", "Outside main", "Copyright"):
            self.assertNotIn(junk, out)

    def test_article_then_body_fallback(self):
        self.assertEqual(md("<body><p>x</p><article><p>A</p></article></body>"), "A")
        self.assertEqual(md("<body><nav>n</nav><p>Plain body</p></body>"), "Plain body")
        self.assertEqual(md("just text &amp; more"), "just text & more")

    def test_script_style_svg_do_not_leak(self):
        h = """<main><script>var secret = "LEAK1";</script><style>.a{color:red} LEAK2</style>
        <svg><text>LEAK3</text><path d="M0"/></svg><noscript>LEAK4</noscript><template>LEAK5</template>
        <form><input name=q>LEAK6</form><iframe src="x">LEAK7</iframe><p>kept</p></main>"""
        out = md(h)
        self.assertEqual(out, "kept")

    def test_header_inside_article_kept(self):
        out = md("<article><header><h1>Post</h1></header><p>t</p><footer>by me</footer></article>")
        self.assertEqual(out, "# Post\n\nt")


class Structure(unittest.TestCase):
    def test_headings_and_paragraphs(self):
        out = md("<main><h1>One</h1><p>a\n   b</p><p>c</p><h3>Three</h3><h6>Six</h6></main>")
        self.assertEqual(out, "# One\n\na b\n\nc\n\n### Three\n\n###### Six")

    def test_links_resolved(self):
        out = md('<p><a href="../api/x.html#f">rel</a> <a href="/root">abs</a> '
                 '<a href="https://o.org/">ext</a> <a href="javascript:alert(1)">js</a> '
                 '<a href="#top"></a></p>', BASE)
        self.assertEqual(out, "[rel](https://docs.example.com/v2/api/x.html#f) "
                              "[abs](https://docs.example.com/root) [ext](https://o.org/) js")
        self.assertNotIn("javascript", out)

    def test_base_href(self):
        self.assertEqual(md('<head><base href="https://cdn.x/a/"></head><p><a href="b">b</a></p>', BASE),
                         "[b](https://cdn.x/a/b)")

    def test_code_fence_keeps_indentation(self):
        code = "def f(x):\n    if x:\n\n\n        return  1  # a < b\n"
        out = md(f'<p>Use <code>a  b</code>:</p><pre class="language-python"><code>{code.replace("<", "&lt;")}'
                 f"</code></pre>")
        self.assertIn("Use `a  b`:", out)
        self.assertIn("```python\ndef f(x):\n    if x:\n\n\n        return  1  # a < b\n```", out)

    def test_backticks_in_code(self):
        self.assertEqual(md("<p><code>a`b</code></p>"), "``a`b``")
        self.assertIn("````\n```\n````", md("<pre>```</pre>"))

    def test_lists_nested(self):
        h = "<ul><li>a<ul><li>a1</li><li>a2<ol><li>x</li><li>y</li></ol></li></ul></li><li>b</li></ul>"
        self.assertEqual(md(h), "- a\n  - a1\n  - a2\n    1. x\n    2. y\n- b")
        self.assertEqual(md('<ol start="3"><li>c<li>d</ol>'), "3. c\n4. d")

    def test_entities(self):
        out = md("<p>&lt;div&gt; &amp;&amp; &quot;q&quot; &#8212; &mdash; caf&eacute; &copy;</p>")
        self.assertEqual(out, '<div> && "q" — — café ©')

    def test_table(self):
        h = ("<table><tr><th>Key</th><th>Default</th></tr><tr><td><code>port</code></td><td>80|81</td></tr>"
             "<tr><td>debug</td><td>off</td></tr></table>")
        self.assertEqual(md(h), "| Key | Default |\n| --- | --- |\n| `port` | 80\\|81 |\n| debug | off |")

    def test_br_img_blockquote(self):
        out = md('<p>one<br>two</p><p><img src="/a.png" alt="Diagram"><img src="/b.png"></p>'
                 '<blockquote><p>q1</p><p>q2</p></blockquote><p>after</p>', BASE)
        self.assertEqual(out, "one\ntwo\n\n![Diagram](https://docs.example.com/a.png)\n\n> q1\n>\n> q2\n\nafter")

    def test_newlines_capped(self):
        out = md("<div><p>a</p><div></div><div><p></p></div><br><br><br><p>b</p></div>")
        self.assertNotIn("\n\n\n", out)
        self.assertEqual(out, "a\n\nb")


class Malformed(unittest.TestCase):
    def test_unclosed_and_stray(self):
        out = md("<main><p>one<p>two</span></div><ul><li>a<li>b</ul><h2>t</h3><p>end")
        self.assertEqual(out, "one\n\ntwo\n\n- a\n- b\n\n## t\n\nend")

    def test_unclosed_skip_tag_swallows_rest_only(self):
        self.assertEqual(md("<p>before</p><script>never closed <p>x"), "before")

    def test_deep_nesting(self):
        n = 5000
        self.assertIn("deep", md("<div>" * n + "deep" + "</div>" * n))
        lists = md("<ul><li>x" * n + "leaf" + "</li></ul>" * n)
        self.assertIn("leaf", lists)
        self.assertLess(max(len(ln) for ln in lists.split("\n")), 100)   # indentation is capped

    def test_garbage(self):
        for h in ["", "<", "</>", "<<<>>>", "<a href=", "<table><td>x", "<pre><code>x", "&#99999999;",
                  "<svg/><p>ok</p>", "<!-- unterminated", "<![CDATA[x"]:
            self.assertIsInstance(md(h, BASE), str)
        self.assertEqual(md("<svg/><p>ok</p>"), "ok")
        self.assertEqual(md('<head><base href="https://cdn.x/"/></head><a href="y">y</a>'), "[y](https://cdn.x/y)")


def make_pdf(*texts, pad=0):
    """A small valid PDF, one page per text."""
    n = len(texts)
    objs = [b"<</Type/Catalog/Pages 2 0 R>>",
            b"<</Type/Pages/Count %d/Kids[%s]>>" % (n, b" ".join(b"%d 0 R" % (4 + 2 * i) for i in range(n))),
            b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]
    for i, t in enumerate(texts):
        s = b"BT /F1 12 Tf 72 720 Td (%s) Tj ET" % t.encode()
        objs += [b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Resources<</Font<</F1 3 0 R>>>>/Contents %d 0 R>>" % (5 + 2 * i),
                 b"<</Length %d>>stream\n%s\nendstream" % (len(s), s)]
    if pad:
        objs.append(b"<</Length %d>>stream\n%s\nendstream" % (pad, b"\0" * pad))
    out, at = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        at.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (i, o)
    x = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1) + b"".join(b"%010d 00000 n \n" % a for a in at)
    return out + b"trailer<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, x)


def can_read_pdfs():
    try:
        return pdf.to_text(make_pdf("x"))[1] == 1
    except (pdf.PdfError, OSError):
        return False


class Equations(unittest.TestCase):
    def test_tex_from_the_page(self):
        self.assertEqual(md("<p>size <math alttext='d_{k}'><mi>d</mi><mi>k</mi></math>, so</p>"), "size $d_{k}$, so")
        self.assertEqual(md("<math display='block' alttext='a *b* _c_'></math>"), "$$a *b* _c_$$")
        katex = ("<span class='katex'><span class='katex-mathml'><math><semantics><mi>x</mi><annotation encoding='application/x-tex'>"
                 "x^2</annotation></semantics></math></span><span class='katex-html'><span>x2</span></span></span>")
        self.assertEqual(md(f"<p>a {katex} b</p>"), "a $x^2$ b")

    def test_tex_made_from_mathml(self):
        self.assertEqual(md("<math><mfrac><mi>a</mi><msqrt><msub><mi>d</mi><mi>k</mi></msub></msqrt></mfrac>"
                            "<msubsup><mo>∑</mo><mn>1</mn><mi>n</mi></msubsup></math>"), r"$\frac{a}{\sqrt{d_{k}}}∑_{1}^{n}$")
        self.assertEqual(md("<p><math><mfrac><mi>a</mi></mfrac></math> t</p>"), "$a$ t")      # malformed: still its text

    def test_wikipedia_pictures_of_formulas(self):
        img = "<img class='mwe-math-fallback-image-inline' alt='x^2' src='/x.svg'>"
        self.assertEqual(md(f"<p>a <span><span><math alttext='x^2'></math></span>{img}</span> b</p>"), "a $x^2$ b")
        self.assertIn("x^2", md(f"<p>a {img}</p>"))
        t = time.monotonic()
        md("<p>" + img * 10_000 + "</p>")
        self.assertLess(time.monotonic() - t, 5)

    def test_deep_nesting_takes_no_longer(self):
        t = time.monotonic()
        self.assertEqual(md("<math>" + "<mrow>" * 5000 + "x"), "$x$")
        self.assertLess(time.monotonic() - t, 5)


class WebFetchTool(unittest.TestCase):
    """web_fetch end to end against a loopback server: HTML converted, other types untouched."""

    def setUp(self):
        pages = {"/p.html": ("text/html; charset=utf-8", b"<nav>menu</nav><main><h1>Hi</h1><a href='x'>x</a></main>"),
                 "/t.txt": ("text/plain", b"<b>raw</b>  text\n\n\n\nkept"),
                 "/j": ("application/json", b'{"a": "<p>"}')}

        pages.update({"/a.pdf": ("application/pdf", make_pdf("Hello page one", "Second page")),
                      "/unmarked": ("application/octet-stream", make_pdf("Served as bytes")),
                      "/empty.pdf": ("application/pdf", make_pdf("")),
                      "/long.pdf": ("application/pdf", make_pdf(*["many words " * 50] * 40)),
                      "/about.html": ("text/html", b"<!-- %PDF-1.4 --><p>On PDFs</p>"),
                      "/broken.pdf": ("application/pdf", b"%PDF-1.4\nnothing else"),
                      "/big.pdf": ("application/pdf", make_pdf("Behind the padding", pad=T.FETCH_MAX)),
                      "/about-pdf.txt": ("text/plain", b"x" * 2000 + b"%PDF-1.4 is the first line of a PDF"),
                      "/pic": ("image/png", b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR"),
                      "/wide": ("text/plain; charset=utf-16", "hi".encode("utf-16"))})

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path.startswith("/go"):   # redirect to localhost, a different host name for the same server
                    self.send_response(302)
                    cred = "u:pw@" if self.path == "/go-cred" else ""
                    self.send_header("location", f"http://{cred}localhost:{self.server.server_address[1]}/p.html")
                    self.end_headers()
                    return
                ctype, body = pages.get(self.path, ("text/plain", b""))
                self.send_response(200 if self.path in pages else 404)
                self.send_header("content-type", ctype)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def test_fetch(self):
        ctx = T.Ctx(cwd="/tmp")
        r = T.web_fetch(ctx, self.base + "/p.html")
        self.assertTrue(r.ok)
        self.assertEqual(r.text, f"# Hi\n\n[x]({self.base}/x)")
        r = T.web_fetch(ctx, self.base + "/t.txt")
        self.assertEqual(r.text, "<b>raw</b>  text\n\n\n\nkept")
        self.assertEqual(T.web_fetch(ctx, self.base + "/j").text, '{"a": "<p>"}')
        r = T.web_fetch(ctx, self.base + "/missing")
        self.assertFalse(r.ok)
        self.assertTrue(r.text.startswith("fetch failed:"))
        self.assertFalse(T.web_fetch(ctx, "ftp://x").ok)

    def test_egress_trail(self):
        ctx = T.Ctx(cwd="/tmp")
        r = T.web_fetch(ctx, self.base + "/p.html")
        self.assertEqual((r.egress["redirects"], r.egress["status"], r.egress["final"]), ([], 200, self.base + "/p.html"))
        self.assertNotIn("->", r.summary)
        r = T.web_fetch(ctx, self.base + "/go")
        port = self.srv.server_address[1]
        self.assertEqual((r.ok, r.egress["redirects"]), (True, [f"http://localhost:{port}/p.html"]))
        self.assertEqual(r.egress["final"], f"http://localhost:{port}/p.html")
        self.assertTrue(r.summary.endswith("-> localhost"), r.summary)
        r = T.web_fetch(ctx, self.base + "/go-cred")   # credentials in a redirect: stripped from the log, fetched or not
        self.assertEqual(r.egress["redirects"], [f"http://localhost:{port}/p.html"])
        self.assertEqual(r.egress["final"], f"http://localhost:{port}/p.html")
        r = T.web_fetch(ctx, self.base + "/missing")
        self.assertEqual((r.ok, r.egress["status"]), (False, 404))

    def test_egress_logged_host_side(self):
        from ligand import sandbox as S
        with tempfile.TemporaryDirectory() as d, mock.patch.object(S, "cache_dir", lambda sid: d + "/" + sid):
            S.dispatch("web_fetch", {"url": self.base + "/go"}, T.Ctx(cwd="/tmp", session="s1"))
            S.dispatch("web_fetch", {"url": self.base + "/p.html"}, T.Ctx(cwd="/tmp"))   # no session: nowhere to log
            lines = [json.loads(x) for x in open(d + "/s1/egress.jsonl")]
            self.assertEqual(len(lines), 1)
            self.assertEqual(lines[0]["url"], self.base + "/go")
            self.assertEqual(oct(os.stat(d + "/s1").st_mode & 0o777), "0o700")

    def test_arxiv_pdf_is_its_web_version(self):
        ctx, asked = T.Ctx(cwd="/tmp"), []
        html = b"<article class='ltx_document'><p>of size <math alttext='d_{k}'><mi>d</mi></math></p></article>"

        def get(answers):
            def f(url, trail=None):
                asked.append(url)
                if isinstance(answers[len(asked) - 1], Exception):
                    raise answers[len(asked) - 1]
                return answers[len(asked) - 1]
            asked.clear()
            return mock.patch.object(T, "_get", f)
        for url in ("https://arxiv.org/pdf/1706.03762v7", "https://www.arxiv.org/pdf/1706.03762v7.pdf#page=2"):
            with get([(html, "text/html")]):
                r = T.web_fetch(ctx, url)
            self.assertEqual(asked, ["https://arxiv.org/html/1706.03762v7"])
            self.assertTrue(r.ok and r.text.endswith("of size $d_{k}$"))
        for first in (OSError("404"), (b"<p>No HTML for this paper</p>", "text/html")):
            with get([first, (b"the file", "text/plain")]):
                self.assertEqual(T.web_fetch(ctx, "https://arxiv.org/pdf/hep-th/9711200").text, "the file")
            self.assertEqual(asked[1], "https://arxiv.org/pdf/hep-th/9711200")
        with get([(b"x", "text/plain")]):
            T.web_fetch(ctx, "https://example.com/?u=https://arxiv.org/pdf/1706.03762")
        self.assertEqual(len(asked), 1)

    def test_not_text(self):
        ctx = T.Ctx(cwd="/tmp")
        r = T.web_fetch(ctx, self.base + "/pic")
        self.assertFalse(r.ok)
        self.assertIn("not text (image/png)", r.text)
        self.assertEqual(T.web_fetch(ctx, self.base + "/about.html").text, "On PDFs")
        self.assertTrue(T.web_fetch(ctx, self.base + "/wide").ok)
        self.assertTrue(T.web_fetch(ctx, self.base + "/about-pdf.txt").text.endswith("first line of a PDF"))

    def test_pdf_without_the_tools(self):
        with mock.patch.object(pdf.shutil, "which", lambda n: None):
            r = T.web_fetch(T.Ctx(cwd="/tmp"), self.base + "/a.pdf")
        self.assertFalse(r.ok)
        self.assertIn("pdftotext isn't installed", r.text)
        with mock.patch.object(pdf.shutil, "which", lambda n: None if n == "bwrap" else "/usr/bin/" + n):
            r = T.web_fetch(T.Ctx(cwd="/tmp"), self.base + "/a.pdf")
        self.assertIn("bubblewrap isn't installed", r.text)     # never parsed outside it

    @unittest.skipUnless(can_read_pdfs(), "needs pdftotext and a working bwrap")
    def test_pdf(self):
        ctx = T.Ctx(cwd="/tmp")
        r = T.web_fetch(ctx, self.base + "/a.pdf")
        self.assertEqual((r.ok, r.text.split("\n\n", 1)[1]), (True, "[page 1]\nHello page one\n\n[page 2]\nSecond page"))
        self.assertTrue(r.summary.startswith("PDF, 2 pages"))
        self.assertIn("Served as bytes", T.web_fetch(ctx, self.base + "/unmarked").text)
        self.assertIn("Behind the padding", T.web_fetch(ctx, self.base + "/big.pdf").text)
        r = T.web_fetch(ctx, self.base + "/empty.pdf")
        self.assertFalse(r.ok)
        self.assertIn("scanned", r.text)
        r = T.web_fetch(ctx, self.base + "/broken.pdf")
        self.assertFalse(r.ok)
        self.assertNotIn("%PDF", r.text)
        with mock.patch.object(pdf, "TEXT_MAX", 2000):
            r = T.web_fetch(ctx, self.base + "/long.pdf")
        self.assertTrue(r.ok and r.text.endswith("only the first 2000 bytes of text are here]"), r.text[-200:])
        self.assertLess(len(r.text), 2600)
        with mock.patch.object(pdf, "TIMEOUT", 0.0001), mock.patch.object(pdf, "_limits", None):
            self.assertIn("took over", T.web_fetch(ctx, self.base + "/long.pdf").text)
        with mock.patch.object(T, "PDF_MAX", 100):
            self.assertIn("over", T.web_fetch(ctx, self.base + "/a.pdf").text)


if __name__ == "__main__":
    unittest.main()
