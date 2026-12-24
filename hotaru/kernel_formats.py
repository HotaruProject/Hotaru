from __future__ import annotations

import re
from typing import Any, cast
from .kernel_compat import foreign, translate
from .microkernel import CONTROL, Graph, ID, LIMIT, SERVICE, VERSION, check, document, mapping, requirements, token


def source_info(raw: object) -> tuple[str, str, str]:
    if raw is None:
        return "", "", ""
    source = mapping(raw, "source", "format suffix text")
    fmt = token(source.get("format"), SERVICE + r"@[1-9][0-9]{0,3}")
    suffix = token(source.get("suffix"), r"\.[a-z][a-z0-9]{0,15}")
    text = source.get("text")
    if not isinstance(text, str) or len(text.encode()) > LIMIT or suffix in (".hmod", ".hkernel"):
        raise ValueError("Invalid source metadata")
    if fmt == "compat.loader@1":
        check(suffix == ".py" and foreign(text), "Invalid compatibility source")
    else:
        check(suffix != ".py" and (suffix == ".hpack") == (fmt == "hotaru.pack@1"), "Invalid suffix")
        check(document(text.encode()).get("format") == fmt, "Invalid source format")
    return fmt, suffix, text


async def convert_async(graph: Graph, source: str) -> str:
    if is_document(source):
        original = document(source.encode())
        fmt = original.get("format")
        if isinstance(fmt, str) and fmt in graph.formats:
            provider, adapter = graph.formats[fmt]
            decoder = adapter.get("decode", "")
            if decoder.startswith("py:"):
                result = await graph.workers[provider.name].call(decoder[3:], original)
                return convert(graph, source, decoded=mapping(result, "decoded module"))
    return convert(graph, source)


def convert(graph: Graph, source: str, *, decoded: dict[str, Any] | None = None) -> str:
    if not is_document(source):
        check("loader" in graph.adapters, "Install the compat kernel to import loader.Module")
        return translate(source)
    original = document(source.encode())
    fmt = token(original.get("format"), SERVICE + r"@[1-9][0-9]{0,3}")
    if fmt == "hotaru.pack@1":
        mapping(original, "hpack", "format kernel_api manifest body")
        check(type(original.get("kernel_api")) is int and original["kernel_api"] == 1, "Expected kernel_api 1")
        metadata = mapping(original.get("manifest"), "manifest")
        body = original.get("body")
        check("source" not in metadata and isinstance(body, str) and body, "Invalid hpack body")
        metadata["source"] = {"format": fmt, "suffix": ".hpack", "text": source}
        return f"HOTARU = {metadata!r}\n{body}\n"
    if fmt not in graph.formats:
        raise ValueError(f"Missing format {fmt}")
    provider, adapter = graph.formats[fmt]
    data = original
    if decoded is not None:
        data = decoded
    elif "decode" in adapter:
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
        check(name not in CONTROL and 1 <= len(items) <= 12, "Expected 1–12 actions")
        lines.extend(("", f"async def command_{name}(ctx, invocation):", "    value = ''"))
        for index, entry in enumerate(items):
            if isinstance(entry, dict):
                step = mapping(cast(dict[str, Any], entry), "action")
                check(len(step) == 1, "Expected one action")
                if reply_field in step:
                    entry = step[reply_field]
                elif step.get("args") is True:
                    lines.append("    value = invocation.raw_args")
                    continue
                elif "call" in step:
                    service, _, method = token(step["call"], SERVICE + r"\." + ID).rpartition(".")
                    check(service in manifest["extensions"], f"Undeclared extension {service}")
                    lines.append(f"    value = await ctx.ext.call({service!r}, {method!r}, value)")
                    continue
                else:
                    raise ValueError("Unsupported action")
            check(index == len(items) - 1, "Reply must be the last action")
            if not isinstance(entry, str) or not 0 < len(entry) <= 4096:
                raise ValueError("Invalid reply")
            lines.append(f"    await ctx.respond({entry!r}.replace('{{value}}', value), parse_mode=None)")
        check(lines[-1].startswith("    await ctx.respond("), "Missing reply")
    return "\n".join(lines) + "\n"


def is_document(source: str) -> bool:
    return bool(re.match(r"^\ufeff?\s*\{", source))
