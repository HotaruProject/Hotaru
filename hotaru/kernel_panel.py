from __future__ import annotations

import asyncio
import contextlib
import html
import json
import math
import secrets
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from goygram.sugar import extract_sent_message
from relay.firewall import trusted_scope
from .microkernel import BUILTINS, CONTROL, EVENTS, LIMIT, STORE_LIMIT, Microkernel, Package, Profile, bundled, check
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
    package: Package | Profile
    title: str
    start: float
    nonce: str


@dataclass(frozen=True)
class Menu:
    owner: int
    bot: Any
    message: int
    generation: int
    start: float
    choices: dict[str, tuple[str, str, int]]


class KernelPanel:
    def __init__(self, runtime: Any, core: Microkernel, clock: Callable[[], float] = time.monotonic) -> None:
        self.runtime = runtime
        self.core = core
        self.clock = clock
        self.menu: Menu | None = None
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

    async def source(self, message: Any, arg: str, *, profile: bool = False) -> bytes:
        limit = STORE_LIMIT if profile else LIMIT
        hint = ".hkprofile · 8 MiB" if profile else ".hkernel · 192 KiB"
        if arg:
            check(arg.startswith("https://"), "HTTPS / " + hint)
            return await asyncio.to_thread(fetch_url_content, ModuleStager.normalize_url(arg), max_bytes=limit)
        original = await message.get_reply() if getattr(message, "get_reply", None) else None
        source = original or message
        media: dict[str, Any] = source.get("document") or source.get("media") or {}
        doc = media.get("document", media)
        check(0 < int(doc.get("size", doc.get("file_size", 0))) <= limit, hint)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "package.hkernel"
            await self.runtime._download_module_message(source, path)
            check(path.stat().st_size <= limit, hint)
            return path.read_bytes()

    async def export_profile(self) -> None:
        owner = self.owner()
        bot = self.runtime.inline.bot_app
        check(owner and bot and not self.closed, "Panel unavailable")
        prefix = html.escape(self.runtime.kernel.parser.prefix)
        caption = MARKER + "\n" + self.tr(
            f"Ядра и активное дерево. Для переноса ответь на файл командой {prefix}kernel import",
            f"Kernels and active tree. To transfer, reply to the file with {prefix}kernel import",
        )
        await bot.send_doc(owner, Profile.export(self.core.graph), file_name="hotaru.hkprofile", caption=caption)

    async def show(self, selected: str = "", page: int = 0, menu: Menu | None = None) -> None:
        owner = self.owner()
        bot = self.runtime.inline.bot_app
        graph = self.core.graph
        check(owner and bot and not self.closed and not self.request, "Panel unavailable")
        generation = self.core.generation
        choices: dict[str, tuple[str, str, int]] = {}
        rows: list[list[dict[str, str]]] = []
        prefix = html.escape(self.runtime.kernel.parser.prefix)

        def button(label: str, action: str, name: str = "", index: int = page) -> dict[str, str]:
            key = PREFIX + "menu:" + secrets.token_urlsafe(18)
            choices[key] = (action, name, index)
            return {"text": label, "callback_data": key}

        lines = [f"<b>{MARKER}</b>", ""]
        if selected:
            pkg = graph.packages[selected]
            lines.append(f"<b>{selected}</b>   v{pkg.version}   ·   API 1")
            lines.append(self.tr("Встроенное", "Built-in") if selected in BUILTINS else self.tr("Установлено", "Installed"))
            if graph.root == selected:
                lines.append(self.tr("Сейчас активно", "Currently active"))
            lines.append("SHA-256\n<code>" + pkg.digest + "</code>")
            lines.append(self.stats(selected))
            if pkg.recipe:
                lines.append(self.dependencies(pkg))
                lines.append(f"<code>{prefix}kernel deps {selected}</code>")
            for field in ("order", "balance", "children", "fallback", "provides", "formats", "adapters", "needs"):
                value = pkg.data.get(field)
                if value:
                    detail = value if isinstance(value, str) else ", ".join(value)
                    lines.append(f"\n<b>{field}</b>   {html.escape(detail[:520])}")
            if graph.root != selected:
                rows.append([button(self.tr("Включить", "Activate"), "use", selected)])
            if selected not in BUILTINS:
                rows.append([button(self.tr("Перезагрузить", "Reload"), "reload", selected), button(self.tr("Выгрузить", "Unload"), "remove", selected)])
                previous = self.core.previous.get(selected)
                if previous:
                    version = Package.parse(previous).version
                    rows.append([button(self.tr("Вернуть", "Restore") + " v" + version, "rollback", selected)])
            rows.append([button(self.tr("Скачать пакет", "Export package"), "export", selected)])
            rows.append([button(self.tr("‹ Все ядра", "‹ All kernels"), "show")])
        else:
            lines.append(self.tr("Активное дерево", "Active tree"))
            for depth, key in graph.tree:
                lines.append("　" * depth + ("↳ " if depth else "● ") + f"<b>{key}</b>   {graph.packages[key].version}")
            if self.core.fault:
                lines.append(html.escape(self.core.fault))
            lines.extend(["", self.tr("Задачи", "Tasks") + f"   {self.core.active}   ·   " + self.tr("Очереди", "Queues") + f"   {len(self.core.queues)}"])
            lines.append(self.tr(f"Ответь <code>{prefix}ldk</code> на файл .hkernel", f"Reply to a .hkernel with <code>{prefix}ldk</code>"))
            keys = list(graph.packages)
            pages = math.ceil(len(keys) / 6)
            for key in keys[6 * page:6 * page + 6]:
                rows.append([button(("● " if key == graph.root else "") + key + "   ·   " + graph.packages[key].version, "show", key)])
            if pages > 1:
                rows.append([button("‹", "show", index=(page - 1) % pages), button(f"{page + 1} / {pages}   ›", "show", index=(page + 1) % pages)])
            rows.append([button(self.tr("Статистика", "Statistics"), "stats"), button(self.tr("Библиотеки", "Libraries"), "deps")])
            rows.append([button(self.tr("Скачать профиль ядер", "Export kernel profile"), "profile")])
            if "loader" not in graph.adapters and "compat" not in graph.packages:
                rows.append([button(self.tr("Подключить Hikka / Heroku", "Enable Hikka / Heroku"), "install", "compat")])
            if graph.root != "photo":
                rows.append([button(self.tr("Вернуться к Photo", "Return to Photo"), "use", "photo")])
        rows.append([button(self.tr("Закрыть", "Close"), "close")])
        text = "\n".join(lines)
        keyboard = {"inline_keyboard": rows}
        if menu:
            mid = menu.message
            await bot.edit_msg(owner, mid, text, parse_mode="HTML", kbd=keyboard)
        else:
            sent = await bot.send_msg(owner, text, parse_mode="HTML", kbd=keyboard, noforwards=True)
            body = extract_sent_message(sent) or {}
            mid = body.get("message_id") or body.get("id")
        if type(mid) is int and mid > 0 and not self.closed:
            self.menu = Menu(owner, bot, mid, generation, self.clock(), choices)

    def bound(self, cb: Any, session: Menu | Request) -> bool:
        return bool(
            not self.closed and session.bot is self.runtime.inline.bot_app and getattr(cb, "app", None) is session.bot
            and getattr(cb, "from_id", None) == session.owner == self.owner()
            and getattr(cb, "chat_id", None) == session.owner and getattr(cb, "msg_id", None) == session.message
            and not getattr(cb, "inline_message_id", None)
        )

    async def navigate(self, cb: Any, data: str) -> None:
        async with self.lock:
            menu = self.menu
            if not menu or not self.bound(cb, menu) or data not in menu.choices:
                return
            if menu.generation != self.core.generation or self.clock() - menu.start >= LIFETIME:
                self.menu = None
                with contextlib.suppress(Exception):
                    await cb.answer(self.tr("Открой меню заново", "Reopen the menu"))
                return
            action, name, page = menu.choices[data]
            self.menu = None
            with contextlib.suppress(Exception):
                await asyncio.wait_for(cb.answer(), 2)
            if self.closed or self.owner() != menu.owner or menu.bot is not self.runtime.inline.bot_app:
                return
            try:
                with trusted_scope():
                    if action == "show":
                        await self.show(name, page, menu)
                        return
                    if action in ("stats", "deps"):
                        await self.report(action)
                        self.menu = menu
                        return
                    if action == "profile":
                        await self.export_profile()
                        self.menu = menu
                        return
                    if action == "export":
                        pkg = self.core.graph.packages[name]
                        await menu.bot.send_doc(menu.owner, pkg.raw, file_name=name + ".hkernel", caption=MARKER)
                        self.menu = menu
                        return
                    if action == "install":
                        await self.begin(action, bundled(name))
                    elif action != "close":
                        pkg = Package.parse(self.core.previous[name]) if action == "rollback" else self.core.graph.packages[name]
                        await self.begin(action, pkg)
                    text = self.tr("Закрыто", "Closed") if action == "close" else self.tr("Проверь запрос ниже", "Review the request below")
            except Exception as exc:
                text = self.tr("Действие недоступно", "Action unavailable")
                if isinstance(exc, ValueError):
                    text += " · " + html.escape(str(exc)[:140])
            with contextlib.suppress(Exception):
                await menu.bot.edit_msg(menu.owner, menu.message, MARKER + "\n" + text, kbd={"inline_keyboard": []}, parse_mode="HTML")

    def stats(self, key: str) -> str:
        stats = self.core.graph.dispatcher.lanes[key].stats()
        active = self.tr("активно", "running")
        waiting = self.tr("ждут", "waiting")
        rejected = self.tr("отказов", "rejected")
        recovery = self.tr("резерв", "fallbacks")
        return (f"✓ {stats['done']}   × {stats['failed']}   ·   p95 {stats['p95_ms']} ms\n"
                f"{active} {stats['running']}   ·   {waiting} {stats['waiting']}   ·   {rejected} {stats['rejected']}   ·   {recovery} {stats['fallbacks']}")

    def dependencies(self, package: Package) -> str:
        recipe = package.recipe
        if not recipe:
            return ""
        specs = ", ".join(recipe.specs) or self.tr("стандартная библиотека", "standard library")
        line = f"Python   ·   {recipe.timeout} ms\n<code>{html.escape(specs)}</code>"
        if recipe.inferred:
            line += "\n" + self.tr("Из импортов", "From imports") + "   " + html.escape(", ".join(recipe.inferred))
        return line

    async def report(self, kind: str, selected: str = "") -> None:
        graph = self.core.graph
        check(not selected or selected in graph.packages, "Unknown kernel")
        heading = self.tr("Статистика", "Statistics") if kind == "stats" else self.tr("Библиотеки", "Libraries")
        header = f"<b>{MARKER}</b>   ·   {heading}"
        lines = [header]
        for key, package in graph.packages.items():
            if selected and key != selected:
                continue
            if kind == "stats":
                detail = self.stats(key)
            elif package.recipe:
                worker = graph.workers[key]
                detail = self.dependencies(package)
                if worker.versions:
                    versions = ", ".join(f"{name}=={version}" for name, version in sorted(worker.versions.items()))
                    detail += "\n" + self.tr("Установлено", "Installed") + "   " + html.escape(versions[:800])
                detail += f"\n{self.tr('Вызовы', 'Calls')} {worker.calls}   ·   {self.tr('Ошибки', 'Errors')} {worker.errors}"
            else:
                continue
            lines.append(f"<b>{key}</b>   v{package.version}\n{detail}")
        if len(lines) == 1:
            lines.append(self.tr("Нет Python-зависимостей", "No Python dependencies"))
        page = lines[0]
        for line in lines[1:]:
            if len(page) + len(line) > 3990:
                await self.runtime.inline.bot_app.send_msg(self.owner(), page, parse_mode="HTML", noforwards=True)
                page = header
            page += "\n\n" + line
        await self.runtime.inline.bot_app.send_msg(self.owner(), page, parse_mode="HTML", noforwards=True)

    async def command(self, message: Any, cmd: str, arg: str) -> None:
        bot = self.runtime.inline.bot_app
        owner = self.owner()
        check(owner and bot, self.tr("Запусти служебного бота", "Start the companion bot"))
        graph = self.core.graph
        if cmd == "kernel" and not arg:
            async with self.lock:
                await self.show()
            return
        if cmd == "kernel" and arg.partition(" ")[0] in ("stats", "deps"):
            report, _, selected = arg.partition(" ")
            await self.report(report, selected.strip())
            return
        if cmd == "kernel" and arg == "export":
            await self.export_profile()
            return
        if cmd == "kernel" and arg == "import":
            raw = await self.source(message, "", profile=True)
            profile = await asyncio.to_thread(Profile.parse, raw)
            await self.open("import", profile)
            return
        if cmd == "kernel" and (arg == "check" or arg.startswith("check ")):
            package = Package.parse(await self.source(message, arg[5:].strip()))
            plan = self.core.plan("install", package.name, package.raw)
            affected = self.core.validate_modules(plan)
            self.core.encode(plan, self.core.revisions(plan))
            title = self.tr("Манифест и связи проверены. Библиотеки не скачивались, код не запускался.", "Manifest and links checked. No downloads or code execution.")
            detail = self.describe(package)
            if affected:
                detail += "\n" + self.tr("Затронутые модули", "Affected modules") + "   " + html.escape(", ".join(affected)[:240])
            await bot.send_msg(owner, f"<b>{MARKER}</b>\n\n{title}\n{detail}", noforwards=True, parse_mode="HTML")
            return
        if cmd == "kernel" and arg == "install compat":
            check("compat" not in graph.packages, self.tr("Ядро уже установлено", "Kernel already installed"))
            await self.open("install", bundled("compat"))
            return
        if cmd == "kernel" and arg.startswith("rollback "):
            key = arg.split(maxsplit=1)[1]
            check(key in self.core.previous, self.tr("Нет предыдущей версии", "No previous version"))
            await self.open("rollback", Package.parse(self.core.previous[key]))
            return
        if cmd == "kernel" and arg.startswith("explain "):
            parts = arg.split()
            mid = parts[1]
            manifest = self.core.manifest(mid)
            command = parts[2] if len(parts) > 2 else next(iter(manifest.commands), "")
            event = parts[3] if len(parts) > 3 else "command"
            check(event in EVENTS, "Unknown event")
            services = graph.bind(manifest.extensions)
            path, order = await graph.dispatcher.select(mid, event, command, manifest.source_format, getattr(message, "chat_id", None), services, advance=False)
            text = f"{MARKER}\n{mid} · {command} · {event}\n" + " → ".join(path) + f" · {order}"
            if services:
                text += "\n" + ", ".join(services)
            await bot.send_msg(owner, html.escape(text), noforwards=True, parse_mode="HTML")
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

    def describe(self, pkg: Package | Profile) -> str:
        if isinstance(pkg, Profile):
            lines = [f"SHA-256 <code>{pkg.digest}</code>"]
            lines.append(self.tr("Другие установленные ядра сохранятся.", "Other installed kernels will be kept."))
            for key, entry in pkg.members.items():
                old = self.core.graph.packages.get(key)
                marker = "+" if old is None else "=" if old.raw == entry.raw else "↻"
                version = f"{old.version} → {entry.version}" if old and old.raw != entry.raw else entry.version
                kind = "WASM" if "wasm" in entry.data else "JSON"
                if entry.recipe:
                    kind = self.dependencies(entry) + (" + WASM" if "wasm" in entry.data else "")
                lines.append(f"{marker} <code>{key}</code>   {version}   ·   {kind}")
            if pkg.members:
                lines.append(self.tr("+ новое   ↻ замена   = без изменений", "+ new   ↻ replace   = unchanged"))
            return "\n".join(lines)
        title = f"<code>{pkg.name}</code>   v{pkg.version}   ·   API 1"
        kind = "Python + WebAssembly" if pkg.recipe and "wasm" in pkg.data else "Python" if pkg.recipe else "WebAssembly" if "wasm" in pkg.data else "JSON"
        title += f"\n{kind}   ·   SHA-256 <code>{pkg.digest}</code>"
        if pkg.recipe:
            title += "\n" + self.dependencies(pkg)
            title += "\n" + self.tr("Функции", "Functions") + "   " + ", ".join(pkg.recipe.hooks)
        for key in ("order", "balance", "fallback", "needs", "limits"):
            if key in pkg.data:
                title += f"\n{key}   " + html.escape(json.dumps(pkg.data[key], ensure_ascii=False).strip('"'))
        for key, ru, en in (("children", "Дочерние ядра", "Children"), ("provides", "Службы", "Services"), ("formats", "Форматы", "Formats"), ("adapters", "Адаптеры", "Adapters")):
            if pkg.data.get(key):
                names = ", ".join(pkg.data[key])
                check(len(names) <= 900, "Panel limit")
                title += f"\n{self.tr(ru, en)}   {html.escape(names)}"
        return title

    async def open(self, action: str, pkg: Package | Profile) -> None:
        async with self.lock:
            await self.begin(action, pkg)

    async def begin(self, action: str, pkg: Package | Profile) -> None:
        check(not self.closed and self.request is None and not self.core.changing, self.tr("Уже есть запрос", "Request pending"))
        owner = self.owner()
        bot = self.runtime.inline.bot_app
        check(owner and bot, "Bot unavailable")
        generation = self.core.generation
        plan = self.core.plan(action, pkg.name, pkg.raw)
        affected = self.core.validate_modules(plan)
        self.core.encode(plan, self.core.revisions(plan))
        label = {
            "import": self.tr("Импортировать профиль", "Import profile"),
            "install": self.tr("Установить и включить", "Install and activate"),
            "use": self.tr("Переключить", "Switch"),
            "remove": self.tr("Выгрузить и удалить", "Unload and remove"),
            "rollback": self.tr("Вернуть предыдущую версию", "Restore previous version"),
            "reload": self.tr("Перезагрузить", "Reload"),
        }[action]
        title = f"<b>{MARKER}</b>\n\n<b>{label}</b>\n{self.describe(pkg)}"
        title += f"\n{self.tr('Активное ядро', 'Active kernel')}   {self.core.graph.root} → {plan.root}"
        if affected:
            title += "\n" + self.tr("Затронутые модули", "Affected modules") + "   " + html.escape(", ".join(affected)[:240])
        if action == "install" and pkg.name in self.core.graph.packages:
            title += "\n" + self.tr("Заменит установленную версию", "Replaces the installed version")
        if action == "remove" and pkg.name in self.core.previous:
            title += "\n" + self.tr("Будет удалена и предыдущая версия.", "The previous version will also be removed.")
        if any(self.core.events.queues.values()):
            title += "\n" + self.tr("Непрочитанные события будут удалены.", "Unread module events will be discarded.")
        title += "\n\n" + self.tr("Проверь пакет и источник. Подтверждение действует две минуты.", "Check the package and source. Approval expires in two minutes.")
        check(len(title) <= 4096, self.tr("Слишком много данных для подтверждения. Установи пакеты по одному.", "Too much information to confirm. Install packages separately."))
        nonce = secrets.token_urlsafe(18)
        sent = await bot.send_msg(owner, title, kbd=self.buttons(nonce, action, WAIT), parse_mode="HTML", noforwards=True)
        body = extract_sent_message(sent) or {}
        mid = body.get("message_id") or body.get("id")
        if type(mid) is not int or mid <= 0 or self.closed:
            raise ValueError("Invalid message")
        req = Request(owner, bot, mid, generation, action, pkg, title, self.clock(), nonce)
        self.menu = None
        self.request = req
        self.timer = asyncio.create_task(self.tick(req), name="hotaru:kernel-confirmation")

    def buttons(self, nonce: str, action: str, left: int) -> dict[str, Any]:
        if left:
            text = self.tr(f"Подождите · {left} с", f"Wait · {left}s")
            progress = (WAIT - left) * 5 // WAIT
            text = "●" * progress + "○" * (5 - progress) + "  " + text
            confirm = {"text": text, "callback_data": PREFIX + "wait:" + nonce}
        else:
            confirm = {"text": self.tr("Подтвердить", "Confirm"), "callback_data": PREFIX + "ok:" + self.unlocked, "style": "danger" if action == "remove" else "success"}
        cancel = {"text": self.tr("Отмена", "Cancel"), "callback_data": PREFIX + "cancel:" + nonce}
        return {"inline_keyboard": [[confirm], [cancel]]}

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
                        with contextlib.suppress(Exception):
                            await self.edit(req, MARKER + "\n" + self.tr("Время истекло", "Expired"))
                        return
                    left = max(0, math.ceil(WAIT - age))
                    if left == previous:
                        continue
                    previous = left
                    if not left and not self.unlocked:
                        self.unlocked = secrets.token_urlsafe(24)
                    try:
                        await self.edit(req, req.title, self.buttons(req.nonce, req.action, left))
                    except Exception:
                        if left == 0:
                            previous = -1
                if previous == -1:
                    await asyncio.sleep(1)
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
        self.menu = None
        task = self.timer
        self.clear()
        if task:
            await asyncio.gather(task, return_exceptions=True)

    async def callback(self, cb: Any) -> None:
        data = callback_data(cb)
        if data.startswith(PREFIX + "menu:"):
            await self.navigate(cb, data)
            return
        async with self.lock:
            req = self.request
            if not req or not self.bound(cb, req):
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
            if approved and self.bound(cb, req) and self.clock() - req.start < LIFETIME:
                try:
                    preparing = self.tr("Подготовка окружения и проверка пакетов…", "Preparing environment and checking packages…")
                    with contextlib.suppress(Exception):
                        await self.edit(req, f"<b>{MARKER}</b>\n\n{preparing}")
                    check(self.bound(cb, req) and self.clock() - req.start < LIFETIME, "Expired")
                    with trusted_scope():
                        await self.core.switch(req.generation, req.action, req.package.name, req.package.raw)
                    status = self.tr("Готово", "Done") + " · " + self.core.graph.root
                except asyncio.TimeoutError:
                    status = self.tr("Время ожидания истекло. Текущее ядро сохранено.", "Timed out. Current kernel retained.")
                except ValueError as exc:
                    status = self.tr("Не применено", "Change failed") + " · " + html.escape(str(exc)[:240])
                except Exception:
                    status = self.tr("Не применено. Текущее ядро сохранено.", "Change failed. Current kernel retained.")
            with contextlib.suppress(Exception):
                await self.edit(req, f"<b>{MARKER}</b>\n\n{status}")
