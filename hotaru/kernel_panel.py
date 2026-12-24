from __future__ import annotations

import asyncio
import contextlib
import html
import math
import secrets
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from goygram.sugar import extract_sent_message
from relay.firewall import trusted_scope
from .microkernel import CONTROL, LIMIT, Microkernel, Package, check
from .modules import ModuleStager, fetch_url_content

MARKER = "HOTARU · KERNEL"
PREFIX = "hk1:"
WAIT = 15
LIFETIME = 120


def callback_data(callback: Any) -> str:
    raw = getattr(callback, "data", "")
    if isinstance(raw, bytes):
        return raw.decode("ascii", "ignore")
    return str(raw)


@dataclass(frozen=True)
class Request:
    owner: int
    bot: Any
    message: int
    generation: int
    action: str
    package: Package
    title: str
    start: float
    nonce: str


class KernelPanel:
    def __init__(self, runtime: Any, core: Microkernel, clock: Callable[[], float] = time.monotonic) -> None:
        self.runtime = runtime
        self.core = core
        self.clock = clock
        self.request: Request | None = None
        self.timer: asyncio.Task[None] | None = None
        self.busy = False
        self.closed = False
        self.unlocked = ""
        self.lock = asyncio.Lock()

    def tr(self, ru: str, en: str) -> str:
        return ru if self.runtime.language() == "ru" else en

    def owner(self) -> int:
        uid = getattr(getattr(self.runtime.app, "session", None), "self_id", None)
        return uid if type(uid) is int and uid > 0 else 0

    def control(self, message: Any) -> tuple[str, str] | None:
        text = str(getattr(message, "text", "") or "")
        prefix = self.runtime.kernel.parser.prefix
        if not text.startswith(prefix):
            return None
        parts = text[len(prefix):].strip().split(None, 1)
        if not parts or parts[0].casefold() not in CONTROL:
            return None
        return parts[0].casefold(), parts[1].strip() if len(parts) > 1 else ""

    def hidden(self, message: Any) -> bool:
        bot = getattr(getattr(self.runtime.inline, "info", None), "bot_id", None)
        return bool((bot and bot in (getattr(message, "chat_id", None), getattr(message, "from_id", None))) or MARKER in str(getattr(message, "text", "")) or self.control(message))

    async def intercept(self, message: Any, *, edit: bool = False) -> bool:
        command = self.control(message)
        if command is None:
            return self.hidden(message)
        owner = self.owner()
        if edit or not owner or getattr(message, "from_id", None) != owner or self.closed:
            return True
        kernel = self.runtime.kernel
        if kernel.provenance is None or await kernel.provenance.generated(message):
            return True
        from relay.denylist import is_blocked_peer, is_readonly_peer
        if is_blocked_peer(message.chat_id) or is_readonly_peer(message.chat_id):
            return True
        if self.busy:
            return True
        self.busy = True
        try:
            with trusted_scope():
                await self.command(message, *command)
        except Exception as exc:
            notice = self.tr("Не удалось открыть экран ядра", "Could not open kernel panel")
            if isinstance(exc, ValueError):
                notice += " · " + html.escape(str(exc)[:120])
            with contextlib.suppress(Exception):
                await self.runtime.app.send_msg(owner, f"{MARKER}\n{notice}", parse_mode="HTML")
        finally:
            self.busy = False
        return True

    async def source(self, message: Any, arg: str) -> bytes:
        if arg:
            check(arg.startswith("https://"), "HTTPS / .hkernel")
            return await asyncio.to_thread(fetch_url_content, ModuleStager.normalize_url(arg), max_bytes=LIMIT)
        original = await message.get_reply() if getattr(message, "get_reply", None) else None
        source = original or message
        media: dict[str, Any] = source.get("document") or source.get("media") or {}
        doc = media.get("document", media)
        check(0 < int(doc.get("size", doc.get("file_size", 0))) <= LIMIT, ".hkernel · 192 KiB")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "package.hkernel"
            await self.runtime._download_module_message(source, path)
            check(path.stat().st_size <= LIMIT, "192 KiB")
            return path.read_bytes()

    async def command(self, message: Any, cmd: str, arg: str) -> None:
        bot = self.runtime.inline.bot_app
        owner = self.owner()
        check(owner and bot, self.tr("Запусти служебного бота", "Start the companion bot"))
        graph = self.core.graph
        prefix = html.escape(self.runtime.kernel.parser.prefix)
        if cmd == "kernel" and not arg:
            lines = [f"<b>{MARKER}</b>", "", self.tr("Активное дерево", "Active tree")]
            for depth, key in graph.tree:
                lines.append("　" * depth + ("↳ " if depth else "● ") + f"<b>{key}</b>   {graph.packages[key].version}")
            lines.extend(["", self.tr("Установлены", "Installed"), "<code>" + " · ".join(graph.packages) + "</code>"])
            if self.core.fault:
                lines.append(html.escape(self.core.fault))
            lines.append(f"\n<code>{prefix}ldk</code> · {self.tr('ответ на файл', 'reply to file')}\n<code>{prefix}kernel use xray</code>\n<code>{prefix}kernel reset</code>\n<code>{prefix}ulk id</code> · <code>{prefix}rlk id</code> · <code>{prefix}exk id</code>")
            await bot.send_msg(owner, "\n".join(lines), parse_mode="HTML")
            return
        if cmd == "kernel" and arg.startswith("explain "):
            mid = arg.split(maxsplit=1)[1]
            manifest = self.core.manifest(mid)
            name, order = graph.route(mid, "command", next(iter(manifest.commands), ""), manifest.source_format)
            await bot.send_msg(owner, f"{MARKER}\n{mid} · {graph.root} → {name} · {order}")
            return
        if cmd == "ldk":
            pkg = Package.parse(await self.source(message, arg))
            action = "install"
        else:
            name = "photo" if cmd == "kernel" and arg == "reset" else arg.removeprefix("use ") if cmd == "kernel" else arg
            check(name in graph.packages, "Unknown kernel")
            pkg = graph.packages[name]
            if cmd == "exk":
                await bot.send_doc(owner, pkg.raw, file_name=name + ".hkernel", caption=MARKER)
                return
            action = {"kernel": "use", "ulk": "remove", "rlk": "reload"}[cmd]
        await self.open(action, pkg)

    async def open(self, action: str, pkg: Package) -> None:
        async with self.lock:
            check(not self.closed and self.request is None and not self.core.changing, self.tr("Уже есть запрос", "Request pending"))
            owner = self.owner()
            bot = self.runtime.inline.bot_app
            check(owner and bot, "Bot unavailable")
            generation = self.core.generation
            plan = self.core.plan(action, pkg.name, pkg.raw)
            for active in self.runtime.modules.items():
                plan.bind(active.loaded.manifest.extensions)
            label = {
                "install": self.tr("Установить и включить", "Install and activate"),
                "use": self.tr("Переключить", "Switch"),
                "remove": self.tr("Выгрузить и удалить", "Unload and remove"),
                "reload": self.tr("Перезагрузить", "Reload"),
            }[action]
            title = f"<b>{MARKER}</b>\n\n<b>{label}</b>\n<code>{pkg.name}</code>   v{pkg.version}   ·   API 1\n"
            title += f"\n{self.tr('Активное ядро', 'Active kernel')}   {self.core.graph.root} → {plan.root}"
            title += "\n" + ("WebAssembly" if "wasm" in pkg.data else "JSON") + f"   ·   SHA-256 <code>{pkg.digest[:16]}</code>"
            for key, ru, en in (("children", "Дочерние ядра", "Children"), ("provides", "Службы", "Services"), ("formats", "Форматы", "Formats")):
                if pkg.data.get(key):
                    names = ", ".join(pkg.data[key])
                    check(len(names) <= 900, "Panel limit")
                    title += f"\n{self.tr(ru, en)}   {html.escape(names)}"
            if action == "install" and pkg.name in self.core.graph.packages:
                title += "\n" + self.tr("Заменит установленную версию", "Replaces the installed version")
            title += "\n\n" + self.tr("Проверь пакет и источник. Подтверждение действует две минуты.", "Check the package and source. Approval expires in two minutes.")
            nonce = secrets.token_urlsafe(18)
            sent = await bot.send_msg(owner, title, kbd=self.buttons(nonce, action, WAIT), parse_mode="HTML", noforwards=True)
            body = extract_sent_message(sent) or {}
            mid = body.get("message_id") or body.get("id")
            if type(mid) is not int or mid <= 0 or self.closed:
                raise ValueError("Invalid message")
            req = Request(owner, bot, mid, generation, action, pkg, title, self.clock(), nonce)
            self.request = req
            self.timer = asyncio.create_task(self.tick(req), name="hotaru:kernel-confirmation")

    def buttons(self, nonce: str, action: str, left: int) -> dict[str, Any]:
        if left:
            text = self.tr(f"Подождите · {left} с", f"Wait · {left}s")
            confirm = {"text": text, "callback_data": PREFIX + "wait:" + nonce}
        else:
            confirm = {"text": self.tr("Подтвердить", "Confirm"), "callback_data": PREFIX + "ok:" + self.unlocked, "style": "danger" if action == "remove" else "success"}
        cancel = {"text": self.tr("Отмена", "Cancel"), "callback_data": PREFIX + "cancel:" + nonce}
        return {"inline_keyboard": [[confirm, cancel]]}

    async def edit(self, req: Request, text: str, keyboard: Any = None) -> None:
        with trusted_scope():
            await asyncio.wait_for(req.bot.edit_msg(req.owner, req.message, text, parse_mode="HTML", kbd=keyboard or {"inline_keyboard": []}), 6)

    async def tick(self, req: Request) -> None:
        previous = WAIT
        try:
            while self.request is req:
                await asyncio.sleep(0.25 if previous else 1)
                async with self.lock:
                    if self.request is not req:
                        return
                    age = self.clock() - req.start
                    if age >= LIFETIME:
                        self.clear()
                        await self.edit(req, MARKER + "\n" + self.tr("Время истекло", "Expired"))
                        return
                    left = max(0, math.ceil(WAIT - age))
                    if left == previous:
                        continue
                    previous = left
                    if not left:
                        self.unlocked = secrets.token_urlsafe(24)
                    try:
                        await self.edit(req, req.title, self.buttons(req.nonce, req.action, left))
                    except Exception:
                        if left == 0:
                            self.clear()
                            return
        finally:
            if self.request is req:
                self.clear()

    def clear(self) -> None:
        self.request = None
        self.unlocked = ""
        if self.timer and self.timer is not asyncio.current_task():
            self.timer.cancel()
        self.timer = None

    async def close(self) -> None:
        self.closed = True
        task = self.timer
        self.clear()
        if task:
            await asyncio.gather(task, return_exceptions=True)

    async def callback(self, cb: Any) -> None:
        data = callback_data(cb)
        async with self.lock:
            req = self.request
            if not req or self.closed or not (
                req.bot is self.runtime.inline.bot_app and getattr(cb, "app", None) is req.bot
                and getattr(cb, "from_id", None) == req.owner == self.owner()
                and getattr(cb, "chat_id", None) == req.owner and getattr(cb, "msg_id", None) == req.message
                and not getattr(cb, "inline_message_id", None)
            ):
                return
            age = self.clock() - req.start
            cancel = data == PREFIX + "cancel:" + req.nonce
            approved = bool(self.unlocked and data == PREFIX + "ok:" + self.unlocked and WAIT <= age < LIFETIME)
            if age < LIFETIME and not approved and not cancel:
                left = max(0, math.ceil(WAIT - age))
                with contextlib.suppress(Exception):
                    await cb.answer(self.tr(f"Осталось {left} с", f"{left}s remaining"))
                return
            self.clear()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(cb.answer(), 2)
            status = self.tr("Отменено", "Cancelled") if cancel else self.tr("Время истекло", "Expired")
            if approved and not self.closed and self.clock() - req.start < LIFETIME:
                try:
                    with trusted_scope():
                        await self.core.switch(req.generation, req.action, req.package.name, req.package.raw)
                    status = self.tr("Готово", "Done") + " · " + self.core.graph.root
                except Exception:
                    status = self.tr("Не применено. Текущее ядро сохранено.", "Change failed. Current kernel retained.")
            with contextlib.suppress(Exception):
                await self.edit(req, f"<b>{MARKER}</b>\n\n{status}")
