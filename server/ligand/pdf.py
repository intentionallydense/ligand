"""PDF -> text for web_fetch, with poppler's pdftotext.

The file comes from anywhere, and a PDF parser is a large piece of C++, so it runs with nothing to reach: no network, no
files but its own program, an empty environment, limited memory and time. Inside a session's sandbox it runs as it is: the
call is in bwrap already.
"""
from __future__ import annotations

import os
import re
import resource
import shutil
import subprocess
import tempfile
import threading

TIMEOUT = 60
MEMORY = 2 * 1024 ** 3        # address space of the parser
TEXT_MAX = 20_000_000         # bytes of text kept


class PdfError(Exception):
    pass


def is_pdf(data: bytes, ctype: str = "") -> bool:
    """Whatever the server calls it, but for a web page that speaks of PDFs. Some files have a few bytes before the mark."""
    return data.startswith(b"%PDF-") or b"%PDF-" in data[:1024] and "html" not in ctype


def _argv(tool: str, jail: str | None) -> list[str]:
    cmd = [tool, "-q", "-enc", "UTF-8", "-", "-"]      # reading order, not -layout: papers have two columns
    if not jail:
        return cmd
    system = ["/nix/store"] if tool.startswith("/nix/store/") else ["/usr", "/lib", "/lib64", "/bin"]
    a = [jail, "--die-with-parent", "--unshare-all", "--new-session", "--clearenv", "--dev", "/dev", "--proc", "/proc"]
    for d in system:
        a += ["--ro-bind-try", d, d]
    return a + ["--", *cmd]


def _limits():
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY, MEMORY))
    resource.setrlimit(resource.RLIMIT_CPU, (TIMEOUT, TIMEOUT))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def to_text(data: bytes, in_sandbox: bool = False) -> tuple[str, int]:
    """(text with a "[page N]" line before each page, number of pages). PdfError says what to do instead."""
    tool = shutil.which("pdftotext")
    if not tool:
        raise PdfError("pdftotext isn't installed for the ligand worker")
    jail = None if in_sandbox else shutil.which("bwrap")
    if not in_sandbox and not jail:
        raise PdfError("bubblewrap isn't installed for the ligand worker, and PDFs are only read inside it")
    with tempfile.TemporaryFile() as src, tempfile.TemporaryFile() as err:
        src.write(data)
        src.seek(0)
        p = subprocess.Popen(_argv(os.path.realpath(tool), jail), stdin=src, stdout=subprocess.PIPE, stderr=err, preexec_fn=_limits)
        late = threading.Event()
        timer = threading.Timer(TIMEOUT, lambda: (late.set(), p.kill()))
        timer.start()
        try:
            out = p.stdout.read(TEXT_MAX + 1)      # no more than that is ever held: a small file can unpack to a huge text
            cut = len(out) > TEXT_MAX
            if cut:
                p.kill()
            p.wait()
        finally:
            timer.cancel()
            p.stdout.close()
        err.seek(0)
        why = err.read(4000).decode("utf-8", "replace").strip()[-300:]
    if late.is_set():
        raise PdfError(f"pdftotext took over {TIMEOUT} s")
    if p.returncode and not cut:
        raise PdfError("it needs a password" if "password" in why.lower() else f"pdftotext failed: {why or p.returncode}")
    pages = out[:TEXT_MAX].decode("utf-8", "replace").split("\f")
    if len(pages) > 1 and not pages[-1].strip():
        pages.pop()                     # every page ends with a form feed
    if not any(t.strip() for t in pages):
        raise PdfError("it has no text in it (probably scanned pages); `pdftoppm -png` makes images of them for view_image")
    pages = [re.sub(r"\n{3,}", "\n\n", t).strip() for t in pages]
    body = "\n\n".join(f"[page {i}]\n{t}" for i, t in enumerate(pages, 1))
    return body + (f"\n\n[ligand: only the first {TEXT_MAX} bytes of text are here]" if cut else ""), len(pages)
