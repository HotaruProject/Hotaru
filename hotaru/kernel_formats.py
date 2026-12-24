from __future__ import annotations

import re
from typing import Any, cast
from .microkernel import Graph, ID, LIMIT, SERVICE, VERSION, check, document, mapping, requirements, token


def source_info(raw: object) -> tuple[str, str, str]:
    if raw is None:
        return "", "", ""
    source = mapping(raw, "source", "format suffix text")
    fmt = token(source.get("format"), SERVICE + r"@[1-9][0-9]{0,3}")
    suffix = token(source.get("suffix"), r"\.[a-z][a-z0-9]{0,15}")
    text = source.get("text")
    if not isinstance(text, str) or len(text.encode()) > LIMIT or suffix in (".hmod", ".hkernel"):
        raise ValueError("Invalid source metadata")
    check(document(text.encode()).get("format") == fmt, "Invalid source format")
    return fmt, suffix, text


def convert(graph: Graph, source: str) -> str:
    original = document(source.encode())
    fmt = token(original.get("format"), SERVICE + r"@[1-9][0-9]{0,3}")
    if fmt not in graph.formats:
        raise ValueError(f"Missing format {fmt}")
    provider, adapter = graph.formats[fmt]
    data = original
    if "decode" in adapter:
        if not provider.program:
            raise ValueError("Adapter unavailable")
        data = document(provider.program.run(adapter["decode"], original).encode())
    commands_field = adapter.get("commands", "commands")
    reply_field = adapter.get("reply", "reply")
    check(not set(data) - {"format", "id", "version", commands_field, "extensions"}, "Unknown module field")
    commands = mapping(data.get(commands_field), commands_field)
    check(0 < len(commands) <= 64, "Expected 1–64 commands")
    manifest: dict[str, Any] = {
        "id": token(data.get("id"), ID),
        "version": token(data.get("version"), VERSION),
        "commands": list(commands),
        "capabilities": [],
        "extensions": requirements(data.get("extensions", {})),
        "source": {"format": fmt, "suffix": adapter["suffix"], "text": source},
    }
    lines = [f"HOTARU = {manifest!r}"]
    for name, steps in commands.items():
        token(name)
        items: list[Any] = cast(list[Any], steps) if isinstance(steps, list) else [steps]
        check(len(items) == 1, "Expected one reply")
        entry = items[0]
        if isinstance(entry, dict):
            step = mapping(cast(dict[str, Any], entry), "reply")
            check(set(step) == {reply_field}, "Unsupported action")
            entry = step[reply_field]
        if not isinstance(entry, str) or not 0 < len(entry) <= 4096:
            raise ValueError("Invalid reply")
        lines.extend(("", f"async def command_{name}(ctx, invocation):", f"    await ctx.respond({entry!r}, parse_mode=None)"))
    return "\n".join(lines) + "\n"


def is_document(source: str) -> bool:
    return bool(re.match(r"^\ufeff?\s*\{", source))
