"""Images: what a blob really is (magic bytes, never the declared type), its size in pixels, and which models
can see images. Stdlib only, so there is no decoder: images are passed through as-is or rejected."""
from __future__ import annotations

import base64
import re
import struct

UPLOAD_MAX = 15 * 1024 * 1024    # bytes, POST /api/blobs (Mica: ~15 MB)
VIEW_MAX = 5 * 1024 * 1024       # bytes, view_image (it is resent on every step until it is set aside or folded)
MAX_SIDE = 8000                  # pixels per side; larger images are not sent to a model
IMAGE_MIMES = ("image/png", "image/jpeg", "image/gif", "image/webp")


def sniff(data: bytes) -> str | None:
    """The image type from the first bytes, or None if it isn't PNG, JPEG, GIF or WebP."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def dimensions(data: bytes, mime: str) -> tuple[int, int] | None:
    """(width, height) read from the header, or None when it can't be found."""
    try:
        if mime == "image/png" and data[12:16] == b"IHDR":
            return struct.unpack(">II", data[16:24])
        if mime == "image/gif":
            return struct.unpack("<HH", data[6:10])
        if mime == "image/webp":
            kind = data[12:16]
            if kind == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
                w, h = struct.unpack("<HH", data[26:30])
                return w & 0x3FFF, h & 0x3FFF
            if kind == b"VP8L" and data[20] == 0x2F:
                b = int.from_bytes(data[21:25], "little")
                return (b & 0x3FFF) + 1, ((b >> 14) & 0x3FFF) + 1
            if kind == b"VP8X":
                return int.from_bytes(data[24:27], "little") + 1, int.from_bytes(data[27:30], "little") + 1
            return None
        if mime == "image/jpeg":
            i = 2
            while i + 9 < len(data):
                if data[i] != 0xFF:
                    return None
                marker = data[i + 1]
                if marker == 0xFF:          # fill byte
                    i += 1
                    continue
                if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                    i += 2
                    continue
                seg = struct.unpack(">H", data[i + 2:i + 4])[0]
                if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):   # SOFn
                    h, w = struct.unpack(">HH", data[i + 5:i + 9])
                    return w, h
                i += 2 + seg
    except (struct.error, IndexError):
        return None
    return None


def check(data: bytes, limit: int = UPLOAD_MAX) -> tuple[str, tuple[int, int] | None]:
    """(mime, dims) for an acceptable image; ValueError with a reason a person or model can act on otherwise."""
    if len(data) > limit:
        raise ValueError(f"image is {len(data) / 1e6:.1f} MB; the limit is {limit / 1e6:.0f} MB")
    mime = sniff(data)
    if not mime:
        raise ValueError("not a PNG, JPEG, GIF or WebP image (checked by content, not by name)")
    return mime, dimensions(data, mime)


def too_big(dims) -> bool:
    return bool(dims) and max(dims) > MAX_SIDE


def data_url(data: bytes, mime: str) -> str:
    return f"data:{mime};base64," + base64.b64encode(data).decode()


# Which models take image input. Order of precedence: an explicit `vision: true|false` on the model's config
# entry; what the provider's /models says (if it says anything); this table; else False.
VISION_PATTERNS = [
    r"gpt-4o", r"gpt-4\.1", r"gpt-5", r"\bo[34]\b", r"claude", r"gemini", r"gemma-3",
    r"kimi-k2\.5", r"kimi-k[3-9]", r"-vl\b", r"\bvl-", r"vision", r"glm-\d+(\.\d+)?v\b", r"omni",
    r"llama-4", r"pixtral", r"mistral-(medium|small)-3",
]


def provider_says(info: dict | None) -> bool | None:
    """Image support from a provider's model entry, for the shapes models.dev / OpenRouter / others use."""
    if not isinstance(info, dict):
        return None
    for path in (("modalities", "input"), ("architecture", "input_modalities"), ("input_modalities",)):
        v = info
        for k in path:
            v = v.get(k) if isinstance(v, dict) else None
        if isinstance(v, list):
            return any(isinstance(x, str) and (x == "image" or x.startswith("image/")) for x in v)  # Go lists mimes
    caps = info.get("capabilities")
    if isinstance(caps, dict) and isinstance(caps.get("vision"), bool):
        return caps["vision"]
    return None


def table_says(model_id: str) -> bool:
    mid = model_id.lower()
    return any(re.search(p, mid) for p in VISION_PATTERNS)
