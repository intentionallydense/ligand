"""web_fetch HTML -> Markdown conversion (no network beyond a loopback server)."""
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ligand import tools as T  # noqa: E402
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


class WebFetchTool(unittest.TestCase):
    """web_fetch end to end against a loopback server: HTML converted, other types untouched, tainted."""

    def setUp(self):
        pages = {"/p.html": ("text/html; charset=utf-8", b"<nav>menu</nav><main><h1>Hi</h1><a href='x'>x</a></main>"),
                 "/t.txt": ("text/plain", b"<b>raw</b>  text\n\n\n\nkept"),
                 "/j": ("application/json", b'{"a": "<p>"}')}

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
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
        self.assertTrue(r.ok and r.taints)
        self.assertEqual(r.text, f"# Hi\n\n[x]({self.base}/x)")
        r = T.web_fetch(ctx, self.base + "/t.txt")
        self.assertEqual(r.text, "<b>raw</b>  text\n\n\n\nkept")
        self.assertEqual(T.web_fetch(ctx, self.base + "/j").text, '{"a": "<p>"}')
        r = T.web_fetch(ctx, self.base + "/missing")
        self.assertFalse(r.ok)
        self.assertTrue(r.text.startswith("fetch failed:") and r.taints)
        self.assertFalse(T.web_fetch(ctx, "ftp://x").ok)


if __name__ == "__main__":
    unittest.main()
