"""Token usage: one record per model call, per-session totals, and aggregates for GET /api/usage (docs/wire.md).

A provider's `usage` comes in several dialects (OpenAI, DeepSeek, Anthropic-compatible); `normalize` maps them onto
prompt / completion / cached / reasoning / total tokens. A count the provider didn't report is None, never 0, and
totals skip it (a total is None only when no call reported that count; `unreported` counts calls with no usage).
"""
from __future__ import annotations

FIELDS = ("prompt_tokens", "completion_tokens", "cached_tokens", "reasoning_tokens", "total_tokens")
KINDS = ("turn", "fold", "title")


def _int(v):
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)) and v >= 0:
        return int(v)
    return None


def _first(*vals):
    for v in vals:
        n = _int(v)
        if n is not None:
            return n
    return None


def normalize(raw) -> dict:
    """Provider usage (or None) -> {prompt_tokens, completion_tokens, cached_tokens, reasoning_tokens, total_tokens}."""
    if not isinstance(raw, dict) or not raw:
        return {k: None for k in FIELDS}
    pd = raw.get("prompt_tokens_details") or raw.get("input_tokens_details") or {}
    cd = raw.get("completion_tokens_details") or raw.get("output_tokens_details") or {}
    pd = pd if isinstance(pd, dict) else {}
    cd = cd if isinstance(cd, dict) else {}
    prompt = _first(raw.get("prompt_tokens"), raw.get("input_tokens"))
    completion = _first(raw.get("completion_tokens"), raw.get("output_tokens"))
    cached = _first(pd.get("cached_tokens"), raw.get("prompt_cache_hit_tokens"), raw.get("cache_read_input_tokens"),
                    raw.get("cached_tokens"))
    reasoning = _first(cd.get("reasoning_tokens"), raw.get("reasoning_tokens"))
    total = _first(raw.get("total_tokens"))
    if total is None and prompt is not None and completion is not None:
        total = prompt + completion
    return {"prompt_tokens": prompt, "completion_tokens": completion, "cached_tokens": cached,
            "reasoning_tokens": reasoning, "total_tokens": total}


def reported(rec: dict) -> bool:
    return any(rec.get(k) is not None for k in FIELDS)


def empty() -> dict:
    return {"calls": 0, "unreported": 0, **{k: None for k in FIELDS}}


def add(tot: dict, rec: dict) -> dict:
    """Add one call record into totals (in place, returned)."""
    tot["calls"] += 1
    if not reported(rec):
        tot["unreported"] += 1
    for k in FIELDS:
        if rec.get(k) is not None:
            tot[k] = (tot[k] or 0) + rec[k]
    return tot


def session_totals(prev: dict | None, rec: dict) -> dict:
    """The session's `usage` field after one more call: overall totals, `by_kind`, and `context_tokens` (the prompt
    size of the latest turn call that reported one: roughly how full the model's context is)."""
    out = {**empty(), **{k: v for k, v in (prev or {}).items() if k not in ("by_kind",)}}
    out["by_kind"] = {k: dict(v) for k, v in ((prev or {}).get("by_kind") or {}).items()}
    out.setdefault("context_tokens", None)
    add(out, rec)
    add(out["by_kind"].setdefault(rec["kind"], empty()), rec)
    if rec["kind"] == "turn" and rec.get("prompt_tokens") is not None:
        out["context_tokens"] = rec["prompt_tokens"]
    return out


def aggregate(rows: list[dict], group: str) -> list[dict]:
    """rows (usage records) -> [{key, ...totals}] grouped by day (UTC date of `started`), session, or model."""
    groups: dict = {}
    for r in rows:
        if group == "day":
            key = r["started"][:10]
        elif group == "session":
            key = r["session"]
        else:
            key = r["model"]
        g = groups.get(key)
        if g is None:
            g = groups[key] = {"key": key, **empty()}
            if group == "model":
                g["connection"] = r.get("connection")
            g["first"] = g["last"] = r["started"]
        add(g, r)
        g["first"], g["last"] = min(g["first"], r["started"]), max(g["last"], r["started"])
    out = list(groups.values())
    if group == "day":
        out.sort(key=lambda g: g["key"])
    else:
        out.sort(key=lambda g: (-(g["total_tokens"] or 0), g["key"] or ""))
    return out
