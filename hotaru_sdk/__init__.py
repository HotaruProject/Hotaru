from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import re
import shlex
import threading
import time
from collections import deque
from datetime import timedelta
from pathlib import Path
from types import UnionType
from typing import (
    Any,
    Callable,
    Literal,
    TypeVar,
    Union,
    get_args,
    get_origin,
    get_type_hints,
)

from . import ui as ui

__version__ = "1.0.0"
F = TypeVar("F", bound=Callable[..., Any])


class SDKError(Exception):
    pass


class ArgumentError(SDKError):
    pass


class CheckFailed(SDKError):
    pass


def _tag(kind: str, *args: Any, **opts: Any) -> Callable[[F], F]:
    def register(fn: F) -> F:
        setattr(fn, "__sdk__", (kind, args, opts))
        return fn

    return register


def command(
    name: str | None = None, *, aliases: list[str] | None = None, description: str = ""
) -> Callable[[F], F]:
    return _tag("command", name=name, aliases=aliases or [], description=description)


def group(name: str | None = None, **kwargs: Any) -> Callable[[F], F]:
    return _tag("group", name=name, **kwargs)


def subcommand(parent: str, *, name: str | None = None) -> Callable[[F], F]:
    return _tag("subcommand", parent, name=name)


def screen(name: str | None = None) -> Callable[[F], F]:
    return _tag("screen", name=name)


def listener(event: str = "message", *, name: str | None = None) -> Callable[[F], F]:
    return _tag("watcher", event, name=name)


watcher = listener


def task(*, seconds: float = 60, name: str | None = None) -> Callable[[F], F]:
    return _tag("task", name=name, seconds=seconds)


schedule = task


def subscribe(service: str, event: str, *, seconds: float = 1) -> Callable[[F], F]:
    return _tag("subscribe", service, event, seconds=seconds)


def inline(name: str | None = None) -> Callable[[F], F]:
    return _tag("inline", name=name)


def bot_command(name: str | None = None) -> Callable[[F], F]:
    return _tag("bot", name=name)


def service(name: str) -> Callable[[F], F]:
    return _tag("service", name=name)


def error() -> Callable[[F], F]:
    return _tag("error")


def before_invoke() -> Callable[[F], F]:
    return _tag("before")


def after_invoke() -> Callable[[F], F]:
    return _tag("after")


def _rule(kind: str, value: Any) -> Callable[[F], F]:
    def decorate(fn: F) -> F:
        setattr(fn, "__rules__", [*getattr(fn, "__rules__", []), (kind, value)])
        return fn

    return decorate


def cooldown(rate: int, *, seconds: float) -> Callable[[F], F]:
    if rate < 1 or seconds <= 0:
        raise ValueError("Positive cooldown required")
    return _rule("cooldown", (rate, seconds))


def concurrency(limit: int) -> Callable[[F], F]:
    if limit < 1:
        raise ValueError("Positive concurrency required")
    return _rule("concurrency", threading.BoundedSemaphore(limit))


def check(predicate: Callable[[Context], Any]) -> Callable[[F], F]:
    return _rule("check", predicate)


def owner_only() -> Callable[[F], F]:
    return check(lambda ctx: ctx.is_owner)


def private_only() -> Callable[[F], F]:
    return check(lambda ctx: (ctx.chat_id or 0) > 0)


def group_only() -> Callable[[F], F]:
    return check(lambda ctx: (ctx.chat_id or 0) < 0)


def field(*, default: Any, **kwargs: Any) -> Any:
    return default


class Config:
    def __init__(self, ctx: Context):
        for key in get_type_hints(type(self)):
            setattr(self, key, ctx.config.get(key, getattr(type(self), key, None)))


class Cog:
    _app: Module | None = None

    @property
    def module(self) -> Module:
        if self._app is None:
            raise SDKError("Cog has not been added to a module")
        return self._app

    async def cog_load(self) -> None:
        pass

    async def cog_unload(self) -> None:
        pass


class Module:
    def __init__(self) -> None:
        self.cogs: dict[str, Cog] = {}
        self.services: dict[str, Any] = {}
        self._locales: dict[str, Any] = {}

    async def add_cog(self, cog: Cog) -> None:
        key = type(cog).__name__
        if key in self.cogs:
            raise SDKError(f"Duplicate cog {key}")
        cog._app = self
        await cog.cog_load()
        self.cogs[key] = cog

    def get_cog(self, name: str) -> Cog:
        return self.cogs[name]

    async def setup(self) -> None:
        pass

    async def teardown(self) -> None:
        pass


class Extension:
    def __init__(self, proxy: Any, name: str):
        self.proxy, self.name = proxy, name

    async def call(self, method: str, value: str) -> str:
        return await self.proxy.call(self.name, method, value)


class Extensions:
    def __init__(self, proxy: Any):
        self.proxy = proxy

    def get(self, name: str) -> Extension:
        if not self.proxy.has(name):
            raise SDKError(f"Missing service {name}")
        return Extension(self.proxy, name)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.proxy, name)


class Context:
    def __init__(self, raw: Any, invocation: Any, app: Module, root: Path):
        self.raw = raw
        self.invocation = invocation
        self.module = app
        self.root = root
        self.args: tuple[str, ...] = tuple(getattr(invocation, "args", ()))
        self.raw_args: str = getattr(invocation, "raw_args", "")
        self.chat_id: int | None = getattr(raw, "chat_id", None)
        self.message_id: int | None = getattr(raw, "message_id", None)
        self.config: dict[str, Any] = raw.config
        self.state = raw.state
        self.extensions = self.ext = Extensions(raw.ext)
        msg = getattr(raw, "_msg", {})
        self.sender_id = msg.get("from_id")
        self.is_owner = bool(msg.get("sdk_owner"))
        self.language = msg.get("language", "en")

    def __getattr__(self, key: str) -> Any:
        return getattr(self.raw, key)

    def asset(self, name: str) -> Path:
        path = (self.root / "assets" / name).resolve()
        if not path.is_relative_to(self.root / "assets") or not path.is_file():
            raise FileNotFoundError(name)
        return path

    def t(self, key: str, **params: Any) -> str:
        for language in (self.language, "en"):
            phrase = self.module._locales.get(language, {})
            for part in key.split("."):
                phrase = phrase.get(part) if isinstance(phrase, dict) else None
            if isinstance(phrase, str):
                return phrase.format(**params)
        return self.raw.t(key, **params)

    async def respond(
        self, text: str, *, view: ui.View | None = None, **kwargs: Any
    ) -> Any:
        if view:
            kwargs["buttons"] = view.bind(self.raw)
        return await self.raw.respond(text, **kwargs)

    async def reply(self, text: str, **kwargs: Any) -> Any:
        return await self.respond(text, output="reply", **kwargs)

    async def edit(self, text: str, **kwargs: Any) -> Any:
        return await self.respond(text, output="edit", **kwargs)


class User:
    @classmethod
    async def convert(cls, ctx: Context, text: str) -> Any:
        value = await ctx.raw.resolve(int(text) if text.lstrip("-").isdigit() else text)
        if not value:
            raise ArgumentError(text)
        return value


async def _await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


async def _convert(ctx: Context, text: str, target: Any) -> Any:
    if target in (str, Any, inspect.Parameter.empty):
        return text
    if get_origin(target) in (UnionType, Union):
        for t in get_args(target):
            if t is type(None):
                continue
            try:
                return await _convert(ctx, text, t)
            except (ArgumentError, ValueError):
                continue
        raise ArgumentError(text)
    if get_origin(target) is Literal:
        for option in get_args(target):
            if str(option) == text:
                return option
        raise ArgumentError(f"{text} ∉ {get_args(target)}")
    if target is timedelta:
        units = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
        parts = re.findall(r"(\d+)([smhdw])", text)
        if not parts or "".join(n + unit for n, unit in parts) != text:
            raise ArgumentError(text)
        return timedelta(seconds=sum(int(n) * units[unit] for n, unit in parts))
    if target is bool:
        if text.lower() not in ("1", "0", "true", "false", "yes", "no", "on", "off"):
            raise ArgumentError(text)
        return text.lower() in ("1", "true", "yes", "on")
    if hasattr(target, "convert"):
        return await _await(target.convert(ctx, text))
    return target(text)


async def _args(
    fn: Any, ctx: Context, words: list[str]
) -> tuple[list[Any], dict[str, Any]]:
    hints = get_type_hints(fn)
    args, kwargs = [], {}
    for p in list(inspect.signature(fn).parameters.values())[1:]:
        target = hints.get(p.name, str)
        if p.kind == p.VAR_POSITIONAL:
            args.extend([await _convert(ctx, word, target) for word in words])
            words.clear()
            continue
        if not words:
            if p.default is not p.empty:
                continue
            raise ArgumentError(p.name)
        if p.kind == p.KEYWORD_ONLY:
            kwargs[p.name] = await _convert(ctx, " ".join(words), target)
            words.clear()
        else:
            args.append(await _convert(ctx, words.pop(0), target))
    if words:
        raise ArgumentError(" ".join(words))
    return args, kwargs


def _boot(entry: str, root: str, expected: dict[str, Any]) -> dict[str, Any]:
    folder = Path(root)
    path, _, cls = entry.partition(":")
    app = getattr(importlib.import_module(path), cls)()
    if not isinstance(app, Module):
        raise SDKError("Entrypoint must be a Module")
    app._locales = {
        p.stem: json.loads(p.read_text("utf-8"))
        for p in (folder / "locales").glob("*.json")
    }
    asyncio.run(app.setup())
    exports: dict[str, Any] = {}
    hooks: dict[tuple[str, str], Any] = {}
    commands: dict[str, Any] = {}
    children: dict[tuple[str, str], Any] = {}
    hooks_by_cog: dict[Any, dict[str, Any]] = {}
    rates: dict[Any, deque[float]] = {}
    guard = threading.Lock()

    for obj in (app, *app.cogs.values()):
        hooks_by_cog[id(obj)] = {}
        for _, fn in inspect.getmembers(obj, inspect.ismethod):
            metadata = getattr(fn, "__sdk__", None)
            if not metadata:
                continue
            kind, args, opts = metadata
            key = opts.get("name") or fn.__name__
            if kind in ("error", "before", "after"):
                hooks_by_cog[id(obj)][kind] = fn
                continue
            if kind == "service":
                app.services[key] = fn
                continue
            if kind == "subcommand":
                pair = args[0], key
                if pair in children:
                    raise SDKError(f"Duplicate subcommand {pair}")
                children[pair] = fn
                continue
            if kind in ("command", "group"):
                commands[key] = fn
            kind = {"group": "command", "subscribe": "task"}.get(kind, kind)
            if (kind, key) in hooks:
                raise SDKError(f"Duplicate handler {key}")
            hooks[kind, key] = fn
    for parent, _ in children:
        if parent not in commands:
            raise SDKError(f"Unknown parent {parent}")

    async def dispatch(fn: Any, ctx: Context, key: str) -> Any:
        acquired = []
        rules = list(getattr(fn, "__rules__", []))
        kind, args, _ = fn.__sdk__
        try:
            words = (
                shlex.split(ctx.raw_args) if kind in ("group", "command", "bot") else []
            )
        except ValueError as exc:
            return await ctx.reply(str(exc), parse_mode=None)
        if kind == "group" and words and (key, words[0]) in children:
            fn = children[key, words.pop(0)]
            rules.extend(getattr(fn, "__rules__", []))
        local = hooks_by_cog[id(fn.__self__)]
        try:
            for rule, value in rules:
                if rule == "check" and not await _await(value(ctx)):
                    raise CheckFailed("check")
                if rule == "concurrency":
                    if not value.acquire(False):
                        raise CheckFailed("concurrency")
                    acquired.append(value)
                if rule == "cooldown":
                    count, duration = value
                    now = time.monotonic()
                    with guard:
                        bucket = rates.setdefault(
                            (fn.__qualname__, ctx.chat_id, ctx.sender_id), deque()
                        )
                        while bucket and bucket[0] <= now - duration:
                            bucket.popleft()
                        if len(bucket) >= count:
                            raise CheckFailed("cooldown")
                        bucket.append(now)
                        if len(rates) > 4096:
                            rates.pop(next(iter(rates)))
            if (
                kind == "watcher"
                and args
                and args[0] not in ("message", ctx.invocation.source)
            ):
                return None
            if "before" in local:
                await local["before"](ctx)
            if kind == "subscribe":
                event = await ctx.ext.peek(*args)
                if event:
                    await fn(ctx, event)
                    await ctx.ext.ack(*args, event["id"])
                return None
            try:
                positional, named = await _args(fn, ctx, words)
            except (SDKError, ValueError, TypeError, OverflowError) as exc:
                raise ArgumentError(str(exc)) from exc
            result = await fn(ctx, *positional, **named)
            if "after" in local:
                await local["after"](ctx)
            return result
        except Exception as exc:
            if "error" in local:
                return await local["error"](ctx, exc)
            if isinstance(exc, CheckFailed):
                return None
            if isinstance(exc, ArgumentError):
                text = (
                    "Проверь аргументы" if ctx.language == "ru" else "Check arguments"
                )
                await ctx.reply(f"{text} · {exc}", parse_mode=None)
                return None
            raise
        finally:
            for gate in acquired:
                gate.release()

    def wrap(kind: str, key: str, fn: Any) -> Any:
        async def handler(raw: Any, invocation: Any = None) -> Any:
            if kind == "inline":
                return await fn(raw, invocation)
            if kind == "screen":
                if not callable(getattr(invocation, "arg", None)):
                    raise SDKError("A screen interaction is required")
                return await fn(Context(raw, invocation, app, folder), invocation)
            selected = (
                hooks.get(("bot", key), fn)
                if getattr(invocation, "source", "") == "bot"
                else fn
            )
            return await dispatch(selected, Context(raw, invocation, app, folder), key)

        return handler

    for (kind, key), fn in hooks.items():
        exports[f"{kind}_{key}"] = wrap(kind, key, fn)
        if kind == "bot":
            exports.setdefault("command_" + key, exports["bot_" + key])
    for field_name, prefix in (
        ("commands", "command"),
        ("watchers", "watcher"),
        ("inline_commands", "inline"),
        ("bot_commands", "bot"),
        ("tasks", "task"),
    ):
        for key in expected.get(field_name, []):
            if f"{prefix}_{key}" not in exports:
                raise SDKError(f"Handler {key} is declared but its Cog was not loaded")

    async def teardown(raw: Any) -> None:
        for cog in reversed(list(app.cogs.values())):
            await cog.cog_unload()
        await app.teardown()

    async def migrate(raw: Any) -> None:
        ctx = Context(raw, None, app, folder)
        done = set(raw.state.get("_sdk_migrations", []))
        for file in sorted((folder / "migrations").glob("*.py")):
            if file.name not in done:
                migration = importlib.import_module("migrations." + file.stem)
                await migration.upgrade(ctx)
                done.add(file.name)
                raw.state.set("_sdk_migrations", sorted(done))

    exports.update(sdk_teardown=teardown, sdk_migrate=migrate)
    return exports
