"""Tool packs: groups of tools that cost one line in every request instead of their full descriptions.

The model always has two tools, open_pack and pack_call, whose descriptions never change during a session (the provider's
cache). open_pack gives a pack's tools and their arguments as ordinary output; pack_call makes a call. resolve() turns a
pack_call into the call it stands for before anything looks at it, so hooks, risk flags and limits see `wiki_patch` and its own
arguments. The session keeps what the model sent. Calls by a tool's own name work too: the provider isn't told of those
tools, but histories from before packs have such calls in them, and models repeat what they see."""
from __future__ import annotations

import json

from . import tools as T

KINDS = {"string": str, "array": list, "object": dict, "integer": int, "number": (int, float), "boolean": bool}


class Pack:
    def __init__(self, name: str, about: str, tools: dict, note: str = ""):
        self.name, self.about, self.tools, self.note = name, about, tools, note


def schemas(packs: dict[str, Pack]) -> list[dict]:
    if not packs:
        return []
    names = {"type": "string", "enum": sorted(packs)}
    return [
        T._schema("open_pack", "Show the tools in a tool pack and their arguments; then call them with pack_call. Packs: "
                  + " ".join(f"{p.name} ({p.about})." for p in packs.values()), {"pack": names}, ["pack"]),
        T._schema("pack_call", "Call a tool from a tool pack. Open the pack first if its tools aren't in view.",
                  {"pack": names, "tool": {"type": "string"},
                   "args": {"type": "object", "description": "the tool's own arguments", "additionalProperties": True}},
                  ["pack", "tool", "args"])]


def show(schema: dict) -> str:
    """A tool as text: name(arguments), what it does."""
    f = schema["function"]
    need = f["parameters"]["required"]
    args = {k: v for k, v in f["parameters"]["properties"].items()}
    return f"{f['name']}: {f['description']}\n  args: " + json.dumps(
        {"required": {k: args[k] for k in need}, **({"optional": {k: v for k, v in args.items() if k not in need}}
                                                    if len(args) > len(need) else {})}, ensure_ascii=False)


def open_pack(packs: dict[str, Pack], pack: str = "") -> T.ToolResult:
    p = packs.get(pack) if isinstance(pack, str) else None
    if not p:
        return T.ToolResult(False, f"no pack {pack!r}; there is: {', '.join(sorted(packs)) or 'none'}", "no such pack")
    first = next(iter(p.tools))
    return T.ToolResult(True, "\n\n".join(
        [f'Call these with pack_call, e.g. pack_call(pack="{p.name}", tool="{first}", args={{...}}).' + (" " + p.note if p.note else "")]
        + [show(s) for s, _ in p.tools.values()]), f"{len(p.tools)} tools")


def resolve(packs: dict[str, Pack], name: str, args: dict) -> tuple[str, dict, str | None]:
    """(tool, its args, what is wrong with the call). Anything but a pack_call is returned as it is."""
    if name != "pack_call":
        return name, args, None
    p = packs.get(args.get("pack")) if isinstance(args.get("pack"), str) else None
    if not p:
        return name, args, f"no pack {args.get('pack')!r}; there is: {', '.join(sorted(packs)) or 'none'}"
    tool = args.get("tool") if isinstance(args.get("tool"), str) else ""
    if tool not in p.tools and f"{p.name}_{tool}" in p.tools:   # "read" for wiki_read
        tool = f"{p.name}_{tool}"
    if tool not in p.tools:
        return name, args, f"no tool {args.get('tool')!r} in the {p.name} pack; it has: {', '.join(p.tools)}"
    schema, inner = p.tools[tool][0], args.get("args")
    extra = {k: v for k, v in args.items() if k not in ("pack", "tool", "args")}
    if isinstance(inner, str):   # some models write the object as text
        try:
            inner = json.loads(inner)
        except ValueError:
            pass
    if inner is None:
        inner = {}
    if not isinstance(inner, dict):
        return tool, {}, f"args must be an object\n\n{show(schema)}"
    props, need = schema["function"]["parameters"]["properties"], schema["function"]["parameters"]["required"]
    inner = {k: v for k, v in {**extra, **inner}.items() if v is not None or k in need}   # or put them next to `args`
    wrong = [f"missing: {', '.join(k for k in need if k not in inner)}"] * any(k not in inner for k in need) \
        + [f"unknown: {', '.join(k for k in inner if k not in props)}"] * any(k not in props for k in inner) \
        + [f"{k} must be of type {props[k]['type']}" for k, v in inner.items()
           if k in props and (not isinstance(v, KINDS[props[k]["type"]]) or isinstance(v, bool) != (props[k]["type"] == "boolean"))]
    return tool, inner, f"bad arguments ({'; '.join(wrong)})\n\n{show(schema)}" if wrong else None
