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

TIMEOUT = 60
MEMORY = 2 * 1024 ** 3        # address space of the parser
TEXT_MAX = 20_000_000         # bytes of text kept


class PdfError(Exception):
    pass


def is_pdf(data: bytes) -> bool:
    return b"%PDF-" in data[:1024]      # whatever the server calls it; some files have a few bytes before the mark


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
    try:
        p = subprocess.run(_argv(os.path.realpath(tool), jail), input=data, capture_output=True, timeout=TIMEOUT, preexec_fn=_limits)
    except subprocess.TimeoutExpired:
        raise PdfError(f"pdftotext took over {TIMEOUT} s") from None
    if p.returncode:
        why = p.stderr.decode("utf-8", "replace").strip()[-300:]
        raise PdfError("it needs a password" if "password" in why.lower() else f"pdftotext failed: {why or p.returncode}")
    pages = p.stdout[:TEXT_MAX].decode("utf-8", "replace").split("\f")
    if len(pages) > 1 and not pages[-1].strip():
        pages.pop()                     # every page ends with a form feed
    if not any(t.strip() for t in pages):
        raise PdfError("it has no text in it (probably scanned pages); `pdftoppm -png` makes images of them for view_image")
    pages = [re.sub(r"\n{3,}", "\n\n", t).strip() for t in pages]
    body = "\n\n".join(f"[page {i}]\n{t}" for i, t in enumerate(pages, 1))
    return body + (f"\n\n[ligand: only the first {TEXT_MAX} bytes of text are here]" if len(p.stdout) > TEXT_MAX else ""), len(pages)
