from __future__ import annotations

import asyncio
import contextvars
from concurrent.futures import ThreadPoolExecutor
from functools import partial as bind_download
import gc
import hashlib
import html
import inspect
import json
import logging
import os
import secrets
import sys
import tempfile
import time
import traceback
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterable, cast
from collections.abc import Awaitable

from .capabilities import CapabilityBroker
from .backup import BackupService
from .callbacks import CallbackBinding, CallbackContext, CallbackDenied, CallbackRouter, CallbackStore, derive_key
from .config import RuntimeConfig
from .commands import CommandParser
from goygram.types import InlineObj
from .events import EventRouter
from relay.inline import InlineManager
from relay.inline_tl import answer_tl
from relay.sandbox import ModuleSandbox
from relay.caps import CapabilityHost, PROVIDERS as CAP_PROVIDERS
from relay.rpc import delete_chat_msg
from relay.secret_policy import install_secret_chat_policy
from relay.firewall import guard_telegram, install as install_firewall, trusted_scope
from relay.jobs import route_bot_api
from relay.context import install_mt_layer
from relay.emoji import has_emoji, set_premium, to_entities, to_rich
from goygram.sugar import extract_sent_message
from goygram import GoyGram, Session
from goygram.errors import ConnectionClosedError
from .markup import kbd_to_tl
from goygram.security import bootstrap_session

log = logging.getLogger(__name__)
from .kernel import Kernel
from .kernel_panel import KernelPanel, PREFIX as KERNEL_PREFIX, callback_data
from .microkernel import CONTROL, Microkernel
from .kernel_compat import foreign
from .kernel_formats import convert_async, is_document
from .i18n import Lexicon, SUPPORTED_LANGUAGES, Translator
from .modules import ModuleStager
from .activation import ModuleManager
from .observatory import Observatory, hook_stdio as observatory_hook_stdio, install as observatory_install
from .registry import Handler
from .response import FormHandle, ModuleContextFactory, ResponseService, reply_message_id
from .screens import Screen, ScreenEngine
from .security import SecurityGate
from .state import StateStore
from .supervisor import ConnectionRecovery, ConnectionSupervisor, LoopGuard
from .tasks import TaskSupervisor

IDLE_WORKER_SECONDS = float(os.environ.get("HOTARU_IDLE_WORKER_SECONDS", "120.0"))
MAX_ACTIVE_WORKERS = int(os.environ.get("HOTARU_MAX_WORKERS", "12"))
EMOJI_PAD = "\u200b"


class InputContext:
    def __init__(self, runtime: Any, source: Any, query: Any, value: str, payload: Any) -> None:
        self.runtime = runtime
        self.source = source
        self.query = query
        self.value = value
        self.payload = payload
        self.form_nonce: str | None = None
        self.inline_message_id = getattr(query, "msg_id", None)

    async def reject(self, text: str | None = None) -> Any:
        return await self.respond(self.runtime.t("common.invalid_value") if text is None else text, alert=True)

    async def submit(self, text: str | None = None, **kwargs: Any) -> Any:
        return await self.respond(text, **kwargs)

    async def respond(self, text: str | None = None, **kwargs: Any) -> Any:
        answer = getattr(self.query, "answer", None)
        if callable(answer):
            return await cast(Awaitable[Any], answer(results=[], cache_time=0, is_personal=True))
        return None

    async def edit(self, text: str, **kwargs: Any) -> Any:
        raw_buttons: Any = kwargs.pop("buttons", None)
        if raw_buttons is None and "kbd" in kwargs:
            raw_kbd = kwargs.pop("kbd")
            if isinstance(raw_kbd, dict):
                raw_buttons = cast('dict[str, Any]', raw_kbd).get("inline_keyboard", [])
            else:
                raw_buttons = raw_kbd
        buttons: list[Any] = cast("list[Any]", raw_buttons) if isinstance(raw_buttons, list) else []
        return await self.runtime._edit_input_form(self, text, buttons, kwargs)

    async def delete(self) -> bool:
        if not await self.runtime.drop_transfer(self.source, self.inline_message_id):
            raise RuntimeError("input transfer could not be deleted")
        return True

    async def cancel(self) -> bool:
        return await self.delete()


class FormRecord:
    def __init__(self, form_id: str, source: Any, text: str, buttons: Any, options: dict[str, Any]) -> None:
        self.form_id = form_id
        self.source = source
        self.text = text
        self.buttons = buttons
        self.options = options


_downloads = ThreadPoolExecutor(max_workers=100, thread_name_prefix="hotaru-download")


@dataclass
class ModuleReview:
    module_id: str
    decision: asyncio.Future[bool]
    form: Any = None
    generation: int = -1
    members: tuple[str, ...] = ()
    pages: tuple[Screen, ...] = ()
    request: tuple[str, int] | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass
class Runtime:
    KERNEL_MODULE_ID = "kernel-core"
    config: RuntimeConfig
    started_at: float = field(default_factory=time.monotonic, init=False)
    app: Any = None
    kernel: Kernel | None = None
    microkernel: Microkernel | None = None
    kernel_panel: KernelPanel | None = None
    state: StateStore | None = None
    access: Any = None
    account_manager: Any = None
    account_login: Any = None
    _account_lock: Any = None
    capabilities: CapabilityBroker | None = None
    modules: ModuleManager | None = None
    stager: ModuleStager | None = None
    responses: ResponseService | None = None
    callbacks: CallbackRouter | None = None
    screens: ScreenEngine | None = None
    observatory: Observatory | None = None
    backups: BackupService | None = None
    context_factory: ModuleContextFactory | None = None
    tasks: TaskSupervisor | None = None
    event_router: EventRouter | None = None
    inline: InlineManager | None = None
    supervisor: ConnectionSupervisor | None = None
    security: SecurityGate | None = None
    sandbox: ModuleSandbox | None = None
    _loop_guard: LoopGuard | None = None
    _loop_guard_task: asyncio.Task[None] | None = None
    form_sender: Any = None
    cap_host: CapabilityHost | None = None
    lexicon: Lexicon | None = None
    closed: bool = False
    _relaunch: bool = False
    _inline_forms: dict[str, tuple[str, list[list[dict[str, Any]]], bool | dict[str, Any]]] | None = None
    _forms: dict[str, tuple[FormHandle, SimpleNamespace, str, object, dict[str, Any]]] | None = None
    _input_requests: dict[str, tuple[Any, ...]] | None = None
    _form_expiry: dict[str, float] | None = None
    _form_gc_task: asyncio.Task[None] | None = None
    _forum_setup_task: asyncio.Task[None] | None = None
    _forum_ready: asyncio.Event | None = None
    _app_task: asyncio.Task[None] | None = None
    _premium_cache: bool | None = None
    _premium_checked_at: float = 0.0
    _connection: ConnectionRecovery | None = None
    _connection_task: asyncio.Task[None] | None = None
    ratelimit: Any = None
    intrusion: Any = None
    _prewarm_task: asyncio.Task[None] | None = None
    _premium_task: asyncio.Task[None] | None = None
    _kernel_finish_task: asyncio.Task[None] | None = None
    _unload_tasks: dict[str, asyncio.Task[str | None]] = field(default_factory=dict, repr=False)
    _module_reviews: dict[str, ModuleReview] = field(default_factory=dict, repr=False)
    _sdk_requests: dict[str, Any] = field(default_factory=dict, repr=False)
    _module_locks: dict[str, asyncio.Lock] = field(default_factory=dict, repr=False)
    _premium_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    _restart_notice: tuple[int, int, str | None, dict[str, Any] | None, bool, float | None] | None = None
    _forum_helper: Any = None
    forum_title: str = "Hotaru Userbot"
    _form_msgs: dict[int, tuple[Any, int]] | None = None
    _form_inline_ids: dict[str, Any] | None = None
    _form_chosen: dict[str, asyncio.Event] | None = None
    _form_module_ids: dict[str, str] | None = None
    _form_media: dict[str, str] | None = None
    singularity: Any = None
    _singularity_lock: asyncio.Lock | None = None

    @classmethod
    def from_database(cls, path: str | Path | None = None) -> "Runtime":
        return cls(RuntimeConfig.from_database(path))

    def update_checkout(self) -> Any:
        from .update import update_repository

        return update_repository(Path(__file__).resolve().parent.parent)

    def build(self) -> Any:
        self.config.validate()
        if self.app is not None:
            return self.app
        self.config.session_dir.mkdir(parents=True, exist_ok=True)
        session_dir = self.config.session_dir.expanduser().resolve()
        from .accounts import parse_user_id, user_vault_path, account_home
        uid = parse_user_id(self.config.session_name)
        if uid is not None:
            from .accounts import AccountLock
            fd = os.environ.pop("HOTARU_ACCOUNT_LOCK", None)
            self._account_lock = AccountLock(session_dir, uid, int(fd) if fd is not None else None)
            home = account_home(session_dir, uid)
            home.mkdir(parents=True, exist_ok=True)
            try:
                home.chmod(0o700)
            except OSError:
                pass
            vault = user_vault_path(session_dir, uid)
            session_name = str(vault.with_suffix(""))
            guarded = [vault, vault.with_suffix(".session"), vault.with_suffix(".secret"), home]
        else:
            vault = session_dir / f"{self.config.session_name}.vault"
            session_name = str(session_dir / self.config.session_name)
            guarded = [vault, vault.with_suffix(".session"), vault.with_suffix(".secret")]
        install_firewall(*guarded)
        if self.config.tg_proxy:
            guard_telegram(True)
        elif any(os.environ.get(name) for name in ("ALL_PROXY", "all_proxy", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")):
            log.warning("proxy environment variables are set but HOTARU_TG_PROXY is not; GoyGram may route Telegram through them without a kill-switch")
        previous_disable = logging.root.manager.disable
        logging.disable(logging.INFO)
        try:
            from goygram import security as goygram_security
            read_vault = getattr(goygram_security, "_read_vault")
            session_data: dict[str, Any] = cast('dict[str, Any]', read_vault(vault, Path(session_name).name) or {}) if vault.exists() else {}
            import platform
            from .update import current_commit

            self.app = GoyGram(
                device_model="Hotaru",
                system_version=f"{platform.system()} {platform.release()}",
                app_version=f"Hotaru {current_commit()}",
                bot_token=self.config.bot_token if self.config.api_id is None else None,
                api_id=self.config.api_id,
                api_hash=self.config.api_hash,
                session_name=session_name,
                session=Session(name=session_name, path=vault, data=session_data),
                default_transport="mtproto" if self.config.api_id is not None else "api",
                proxy=self.config.tg_proxy,
            )
            install_secret_chat_policy(self.app)
            route_bot_api(self.app, self.config.tg_proxy)
            install_mt_layer(self.app)
        finally:
            logging.disable(previous_disable)
        logging.getLogger("goygram").setLevel(logging.ERROR)
        for name, logger in logging.Logger.manager.loggerDict.items():
            if name.startswith("goygram") and isinstance(logger, logging.Logger):
                logger.setLevel(logging.ERROR)
        self.responses = ResponseService()
        from .flood import FloodFallback
        self.responses.flood = FloodFallback(self)
        self.supervisor = ConnectionSupervisor()
        self.security = SecurityGate(self.config.owner_id)
        self.kernel = Kernel(
            parser=CommandParser(self.config.prefix),
            owner_id=self.config.owner_id,
            response_service=self.responses,
            form_sender=self._send_form,
        )
        self.kernel.security = self.security
        self.state = StateStore(self.config.state_path)
        from .provenance import MessageProvenance
        self.kernel.provenance = MessageProvenance(self.state.connection)
        self.kernel.provenance.install(self.app)
        self.lexicon = Lexicon(self.lexicon_dir)
        from .accounts import AccountManager
        self.account_manager = AccountManager.open(self.state, self.config.session_dir)
        self.account_manager.protect(self.state, self.config.owner_id)
        from .access import AccessManager, AccessStore
        self.access = AccessManager(self.config.owner_id, AccessStore(self.state))
        self.security.set_access(self.access)
        self.kernel.access = self.access

        user_aliases = self.state.get_setting("user_aliases", {})
        for alias, command in user_aliases.items():
            if alias.casefold() not in CONTROL:
                self.kernel.registry.register_alias(alias, command)
        self.capabilities = CapabilityBroker()
        self.context_factory = ModuleContextFactory(self.state, self.responses, self)
        cb_secret = self.state.get_setting("callback_secret")
        if not isinstance(cb_secret, str) or not cb_secret:
            cb_secret = secrets.token_hex(32)
            self.state.set_setting("callback_secret", cb_secret)
        cb_key = derive_key(cb_secret)
        self.callbacks = CallbackRouter(CallbackStore(secret=cb_key, store=self.state), runtime=self)
        self.screens = ScreenEngine(self, cb_secret)
        self.context_factory.screens = self.screens
        self.cap_host = CapabilityHost(self)
        self.context_factory.cap_host = self.cap_host
        self.context_factory.callback_router = self.callbacks
        self.screens.register("caps_page", self._caps_page)
        self.screens.register("caps_confirm", self._caps_confirm)
        self.screens.register("caps_cancel", self._caps_cancel)
        self.callbacks.register("restore_confirm", self._restore_confirm)
        self.event_router = EventRouter(self._event_error)
        self.backups = BackupService()
        self.observatory = Observatory(Path("observatory/runtime/events.jsonl"))
        observatory_install(self.observatory)
        observatory_hook_stdio()
        from .intrusion import IntrusionGuard
        self.intrusion = IntrusionGuard(self)
        from .ratelimit import ApiRateLimiter
        self.ratelimit = ApiRateLimiter(self)
        self._relaunch = False
        self.tasks = self.kernel.tasks
        self.modules = ModuleManager(tasks=self.tasks)
        self.modules.form_cleanup = self.unload_module_forms
        self.stager = ModuleStager(self.modules.loader)
        self.inline = InlineManager(self)
        self._inline_forms = {}
        self._form_media = {}
        self._forms = {}
        self._input_requests = {}
        self._form_inline_ids = {}
        self._form_chosen = {}
        self._form_module_ids = {}
        self._form_expiry = {}
        self._form_gc_task = None
        self._forum_ready = asyncio.Event()
        self.context_factory.inline_manager = self.inline
        self.context_factory.form_sender = self._send_form
        self.form_sender = self._send_form
        self.sandbox = ModuleSandbox(self)
        self.kernel.sandbox = self.sandbox
        self.kernel.context_factory = self.context_factory
        self.inline.on_inline(self._on_inline_query)
        self.inline.on_callback(self._on_inline_callback)
        self.inline.on_chosen(self._on_chosen_input)
        self.inline.on_bot_pm(self._on_bot_pm)
        self.callbacks.register("help_page", self._help_page)
        self.callbacks.register("module_detail", self._module_detail)
        self.kernel.attach(self.app)
        self.app.on_cb(self._on_callback)
        self.event_router.attach_aux(self.app)
        return self.app
    def request_restart(self) -> None:
        self._relaunch = True

    def _restart_notice_load(self) -> None:
        if self.state is None:
            return
        pending = self.state.namespace("power").get("restart_pending")
        if not isinstance(pending, dict):
            return
        pending_dict = cast('dict[str, Any]', pending)
        chat_id = pending_dict.get("chat_id")
        message_id = pending_dict.get("message_id")
        peer = pending_dict.get("peer")
        inline_id = pending_dict.get("inline_id")
        inline = cast('dict[str, Any]', inline_id) if isinstance(inline_id, dict) and isinstance(cast('dict[str, Any]', inline_id).get("id"), int) else None
        stamp = pending_dict.get("ts")
        if isinstance(chat_id, int) and isinstance(message_id, int):
            self._restart_notice = (chat_id, message_id, peer if isinstance(peer, str) else None, inline, bool(pending_dict.get("bot")), stamp if isinstance(stamp, (int, float)) else None)

    async def _restart_notice_edit_surface(self, notice: tuple[int, int, str | None, dict[str, Any] | None, bool, float | None], html: str) -> bool:
        chat_id, message_id, peer, inline_id, bot_sent, _ = notice
        plain, entities = to_entities(html)
        extra: dict[str, Any] = {"entities": entities} if entities else {}
        rich_payload = {"_": "inputRichMessageHTML", **to_rich(html)}
        bot = getattr(getattr(self, "inline", None), "bot_app", None)
        if inline_id is not None and bot is not None:
            try:
                with trusted_scope():
                    await bot.mt_messages_edit_inline_bot_message(id=inline_id, message=plain, rich_message=rich_payload, **extra)
                return True
            except Exception as exc:
                log.debug("restart notice rich inline edit failed: %s: %s", type(exc).__name__, exc)
            try:
                with trusted_scope():
                    await bot.mt_messages_edit_inline_bot_message(id=inline_id, message=plain, **extra)
                return True
            except Exception as exc:
                log.debug("restart notice inline edit failed: %s: %s", type(exc).__name__, exc)
        if bot_sent and bot is not None:
            try:
                with trusted_scope():
                    await bot.mt_messages_edit_message(peer=chat_id, id=message_id, message=plain, rich_message=rich_payload, **extra)
                return True
            except Exception as exc:
                log.debug("restart notice rich bot edit failed: %s: %s", type(exc).__name__, exc)
            try:
                with trusted_scope():
                    await bot.mt_messages_edit_message(peer=chat_id, id=message_id, message=plain, **extra)
                return True
            except Exception as exc:
                log.debug("restart notice bot edit failed: %s: %s", type(exc).__name__, exc)
        app = self.app
        if app is None:
            return False
        mt = getattr(app, "mt", None)
        if mt is None or not getattr(mt, "_init_done", False):
            return False
        if hasattr(app, "edit_rich"):
            try:
                with trusted_scope():
                    await app.edit_rich(chat_id, message_id, html)
                return True
            except Exception as exc:
                log.debug("restart notice edit_rich failed: %s: %s", type(exc).__name__, exc)
        target = bytes.fromhex(peer) if peer else None
        if target is None and hasattr(mt, "resolve_peer"):
            try:
                target = await mt.resolve_peer(chat_id)
            except Exception:
                target = chat_id
        if target is not None:
            try:
                with trusted_scope():
                    await app.mt_messages_edit_message(peer=target, id=message_id, message=plain, rich_message=rich_payload, **extra)
                return True
            except Exception as exc:
                log.debug("restart notice rich edit failed: %s: %s", type(exc).__name__, exc)
            try:
                with trusted_scope():
                    await app.mt_messages_edit_message(peer=target, id=message_id, message=plain, **extra)
                return True
            except Exception as exc:
                log.debug("restart notice edit failed: %s: %s", type(exc).__name__, exc)
        if hasattr(app, "edit_msg"):
            try:
                with trusted_scope():
                    await app.edit_msg(chat_id, message_id, plain, parse_mode="html")
                return True
            except Exception:
                pass
        return False

    async def _restart_notice_edit(self, html: str) -> None:
        notice = self._restart_notice
        if notice is not None:
            await self._restart_notice_edit_surface(notice, html)

    async def _deliver_restart_finish(self, notice: tuple[int, int, str | None, dict[str, Any] | None, bool, float | None]) -> None:
        _chat_id, _message_id, _peer, _inline_id, _bot_sent, stamp = notice
        if stamp is not None:
            diff = max(0.01, time.time() - stamp)
            took = f"{diff:.2f}s" if diff < 10 else f"{diff:.1f}s"
        else:
            took = self.t("common.unknown")
        html = self.t('kernel.power.restarted', took=took)
        for attempt in range(15):
            try:
                if await self._restart_notice_edit_surface(notice, html):
                    break
            except Exception as exc:
                log.debug("restart notice delivery attempt %s failed: %s: %s", attempt, type(exc).__name__, exc)
            await asyncio.sleep(1.0)
        if self.state is not None:
            self.state.namespace("power").delete("restart_pending")

    async def _restart_notice_progress(self, done: int, total: int) -> None:
        await self._restart_notice_edit(self.t("kernel.power.restoring", done=done, total=total))

    def _restart_notice_finish(self) -> None:
        notice = self._restart_notice
        if notice is None:
            return
        self._restart_notice = None
        asyncio.create_task(self._deliver_restart_finish(notice), name="hotaru:restart-finish")

    async def _on_callback(self, callback: Any) -> object | None:
        if callback_data(callback).startswith(KERNEL_PREFIX):
            return None
        if self.callbacks is None:
            return None
        try:
            callback._hotaru_runtime = self
        except Exception:
            pass
        log.info(
            "runtime callback data=%r chat=%s msg=%s from=%s",
            getattr(callback, "data", None),
            getattr(callback, "chat_id", None),
            getattr(callback, "msg_id", None),
            getattr(callback, "from_id", None),
        )
        if self.screens is not None and self.screens.owns(getattr(callback, "data", None)):
            try:
                return await self.screens.dispatch_transport(callback)
            except Exception as exc:
                log.error("screen dispatch failed: %s: %s\n%s", type(exc).__name__, exc, traceback.format_exc())
                try:
                    await callback.answer(self.t("runtime.callback_failed"), alert=True)
                except Exception as inner:
                    log.error("screen failure notify failed: %s: %s", type(inner).__name__, inner)
                return None
        if not isinstance(getattr(callback, "msg_id", None), int):
            log.info("runtime callback skipped non-inline msg_id=%s data=%r", type(getattr(callback, "msg_id", None)).__name__, getattr(callback, "data", None))
            return None
        try:
            return await self.callbacks.dispatch(callback)
        except CallbackDenied:
            return None
        except Exception as exc:
            log.error("callback handler failed: %s: %s\n%s", type(exc).__name__, exc, traceback.format_exc())
            try:
                await callback.answer(self.t("runtime.callback_failed"), alert=True)
            except Exception as inner:
                log.error("callback failure notify failed: %s: %s", type(inner).__name__, inner)
            return None

    async def _on_bot_pm(self, message: Any) -> None:
        if self.kernel is None:
            return
        setattr(message, "src", "bot")
        text = str(getattr(message, "text", "") or "").strip()
        if not text:
            return
        from_id = getattr(message, "from_id", None)
        if not isinstance(from_id, int) or from_id <= 0:
            user: Any = getattr(message, "from_user", None) or getattr(message, "sender", None)
            if isinstance(user, dict):
                from_id = cast('dict[str, Any]', user).get("id")
            elif user is not None and hasattr(user, "id") and isinstance(getattr(user, "id", None), int):
                from_id = getattr(user, "id", None)
        if not isinstance(from_id, int) or from_id <= 0:
            chat: Any = getattr(message, "chat", None)
            if isinstance(chat, dict):
                chat_dict = cast('dict[str, Any]', chat)
                if chat_dict.get("type") == "private":
                    from_id = chat_dict.get("id")
            elif getattr(message, "chat_id", None) is not None:
                cid = getattr(message, "chat_id")
                if isinstance(cid, int) and cid > 0:
                    from_id = cid
        if not isinstance(from_id, int) or from_id <= 0:
            return
        setattr(message, "from_id", from_id)
        owner_id = getattr(self.kernel, "owner_id", None) or getattr(self.config, "owner_id", None)
        is_owner = (owner_id is not None and from_id == owner_id) or (getattr(self, "access", None) is not None and self.access.is_owner(from_id))
        if not is_owner:
            if getattr(self, "access", None) is None:
                return
            body = text[1:].lstrip() if text.startswith("/") else text
            cmd_name = body.split()[0].split("@")[0].casefold() if body else ""
            spec = self.kernel.registry.resolve_bot_name(cmd_name) if hasattr(self.kernel.registry, "resolve_bot_name") else None
            if spec is None or not self.kernel.is_authorized(message, spec):
                return
        await self.kernel.dispatch_bot(message)

    async def _inline_ready(self) -> None:
        if self.inline is None:
            raise RuntimeError("inline bot form transport is unavailable")
        if self.inline.info is None:
            with trusted_scope():
                await self.inline.ensure_bot(allow_create=True)
        with trusted_scope():
            await self.inline.start()
        try:
            await asyncio.wait_for(self.inline.ready.wait(), timeout=15.0)
        except asyncio.TimeoutError as exc:
            raise RuntimeError("inline bot polling is not ready") from exc
        if self.inline.info is None or self.inline.bot_app is None:
            raise RuntimeError("inline bot form transport is not ready")

    async def _send_form(self, command: Any, text: str, buttons: list[Any], options: dict[str, Any] | None = None) -> Any:
        await self._inline_ready()
        assert self.inline is not None
        owner = self.kernel.owner_id if self.kernel is not None else None
        if owner is None:
            raise RuntimeError("form owner is missing")
        options = dict(options or {})
        if has_emoji(text) and not options.get("rich"):
            text = text + EMOJI_PAD
        actor = getattr(command, "from_id", None)
        if not isinstance(actor, int):
            getter = getattr(command, "get", None)
            actor = getter("from_id") if callable(getter) else None
        if not isinstance(actor, int):
            actor = int(owner)
        options.setdefault("callback_actor", actor)
        options.setdefault("command", self.kernel.command_name(getattr(command, "text", "") or "") if self.kernel is not None else None)
        options.setdefault("delete_source", bool(getattr(command, "is_me", False) or getattr(command, "out", False)))
        chat_id = getattr(command, "chat_id", None)
        if not isinstance(chat_id, (int, str)):
            raise RuntimeError("form target chat is missing")
        if getattr(command, "src", None) != "bot":
            return await self._insert_inline_form(command, text, buttons, options)
        reply_to = options.get("reply_to")
        if not isinstance(reply_to, int):
            reply_to = reply_message_id(command)
        topic_id = options.get("topic_id")
        if not isinstance(topic_id, int):
            for key in ("message_thread_id", "topic_id", "topic"):
                if hasattr(command, "get"):
                    value = command.get(key)
                    if isinstance(value, int):
                        topic_id = value
                        break
                value = getattr(command, key, None)
                if isinstance(value, int):
                    topic_id = value
                    break
        try:
            sent = await self.inline.bot_app.send_msg(chat_id, text, reply_to=reply_to if isinstance(reply_to, int) else None, topic_id=topic_id if isinstance(topic_id, int) else None, parse_mode="HTML")
        except RuntimeError as exc:
            error = str(exc).lower()
            blocked = any(item in error for item in ("chat not found", "bot was blocked", "forbidden: bot"))
            if not blocked or not await self.inline.reopen_owner_chat(chat_id):
                raise
            sent = await self.inline.bot_app.send_msg(chat_id, text, reply_to=reply_to if isinstance(reply_to, int) else None, topic_id=topic_id if isinstance(topic_id, int) else None, parse_mode="HTML")
        body: Any = cast('dict[str, Any]', sent).get("result", sent) if isinstance(sent, dict) else sent
        form_id = cast('dict[str, Any]', body).get("message_id") if isinstance(body, dict) else getattr(body, "message_id", None)
        if not isinstance(form_id, int):
            raise RuntimeError("inline form message id is missing")
        rebound: list[list[dict[str, Any]]] = []
        for row in buttons:
            if isinstance(row, dict):
                row = [cast('dict[str, Any]', row)]
            current: list[dict[str, Any]] = []
            for button in cast('list[Any]', row):
                if not isinstance(button, dict):
                    continue
                button = cast('dict[str, Any]', button)
                handle = button.get("callback_data")
                btn_item: dict[str, Any] = {"text": button.get("text", "")}
                if button.get("style"):
                    btn_item["style"] = button["style"]
                if button.get("icon_custom_emoji_id"):
                    btn_item["icon_custom_emoji_id"] = button["icon_custom_emoji_id"]
                if isinstance(handle, str) and self.callbacks is not None:
                    btn_item["callback_data"] = self.callbacks.store.rebind(handle, CallbackBinding(actor, chat_id, form_id))
                    current.append(btn_item)
                elif isinstance(button.get("url"), str):
                    btn_item["url"] = button["url"]
                    current.append(btn_item)
                else:
                    for k, v in button.items():
                        if k not in btn_item:
                            btn_item[k] = v
                    current.append(btn_item)
            rebound.append(current)
        bot_app = self.inline.bot_app
        plain, ents = to_entities(text)
        edit_data: dict[str, Any] = {"peer": chat_id, "id": form_id, "message": plain}
        if ents:
            edit_data["entities"] = ents
        tl_markup = kbd_to_tl({"inline_keyboard": rebound})
        if tl_markup is not None:
            edit_data["reply_markup"] = tl_markup
        await bot_app.mt_messages_edit_message( **edit_data)
        if options.get("delete_source") and hasattr(command, "delete"):
            await command.delete()
        return cast('dict[str, Any]', sent) if isinstance(sent, dict) else sent

    def get_form(self, key: str) -> tuple[FormHandle, SimpleNamespace, str, object, dict[str, Any]] | None:
        return (self._forms or {}).get(key)

    def register_form(self, handle: Any, source: Any, text: str, buttons: Any, options: dict[str, Any]) -> None:
        if self._forms is None:
            self._forms = {}
        key = getattr(handle, "key", None) or secrets.token_urlsafe(12)
        actions = self._form_actions(buttons)
        sent = extract_sent_message(handle.value)
        if not isinstance(sent, dict) or not isinstance(sent.get("id"), int):
            if self.observatory is not None:
                self.observatory.emit("runtime", "form_identity_missing", "debug", key=key, value_type=type(handle.value).__name__)
            raise RuntimeError("form delivery has no message identity")
        inline_id = (self._form_inline_ids or {}).get(key.split(":", 1)[1]) if key.startswith("inline:") else None
        if key.startswith("inline:") and self._inline_forms is not None and key.split(":", 1)[1] in self._inline_forms:
            buttons = self._inline_forms[key.split(":", 1)[1]][1]
        source = SimpleNamespace(src="inline" if key.startswith("inline:") else "bot", chat_id=getattr(source, "chat_id", None), id=sent["id"], inline_message_id=inline_id)
        handle._source = source
        handle._key = key
        record = dict(options)
        record["form_id"] = key
        record["module_id"] = record.get("module_id") or getattr(source, "module_id", "")
        saved_actions = options.get("actions")
        record["actions"] = saved_actions if isinstance(saved_actions, list) else actions
        self._forms[key] = (handle, source, text, buttons, record)
        ttl = options.get("ttl")
        ttl_value = float(ttl) if isinstance(ttl, (int, float)) else 0.0
        deadline = time.time() + ttl_value if ttl_value > 0 else None
        if deadline is not None:
            if self._form_expiry is None:
                self._form_expiry = {}
            self._form_expiry[key] = time.monotonic() + ttl_value
            if self._form_gc_task is None or self._form_gc_task.done():
                self._form_gc_task = asyncio.create_task(self._form_gc_loop(), name="hotaru:form-gc")

        if self.state is not None and record.get("module_id"):
            self.state.connection.execute(
                "INSERT OR REPLACE INTO form_state(form_id,module_id,source,chat_id,message_id,inline_message_id,text,buttons,options,expires) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (key, record["module_id"], getattr(source, "src", "mt"), str(getattr(source, "chat_id", "")), getattr(source, "id", None), json.dumps(getattr(source, "inline_message_id", None)), text, json.dumps(buttons, ensure_ascii=False, default=str), json.dumps(record, ensure_ascii=False, default=str), deadline),
            )
            self.state.connection.commit()
        if has_emoji(text):
            self._schedule_emoji_refresh(key)

    def _schedule_emoji_refresh(self, key: str) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(self._refresh_emoji(key))

    async def _refresh_emoji(self, key: str) -> None:
        entry = (self._forms or {}).get(key)
        if entry is None:
            return
        handle, source, text, buttons, options = entry
        if options.get("rich"):
            return
        inline_form = getattr(source, "src", None) == "inline" or str(handle.key).startswith("inline:")
        if inline_form:
            inline_id = getattr(source, "inline_message_id", None) or (self._form_inline_ids or {}).get(str(handle.key).split(":", 1)[-1])
            if inline_id is None:
                return
        try:
            await self.edit_form(handle, text, buttons=buttons)
        except Exception as exc:
            if self.observatory is not None:
                self.observatory.emit("inline", "emoji_refresh_failed", level="error", error=exc)

    async def restore_forms(self) -> int:
        if self.state is None:
            return 0
        if self._forms is None:
            self._forms = {}
        if self._form_expiry is None:
            self._form_expiry = {}
        rows = self.state.connection.execute("SELECT form_id, module_id, source, chat_id, message_id, inline_message_id, text, buttons, options, expires FROM form_state").fetchall()
        restored = 0
        for row in rows:
            try:
                source = SimpleNamespace(src=row[2], chat_id=int(row[3]) if row[3] else None, id=row[4], inline_message_id=json.loads(row[5]) if row[5] else None, module_id=row[1])
                handle = FormHandle(self, source, key=row[0])
                setattr(handle, "_key", row[0])
                buttons_raw: Any = json.loads(row[7])
                buttons_list: list[Any] = cast('list[Any]', buttons_raw) if isinstance(buttons_raw, list) else []
                options = cast('dict[str, Any]', json.loads(row[8]))
                module_id = str(row[1] or options.get("module_id", ""))
                actions = cast('list[Any]', options.get("actions", [])) if isinstance(options.get("actions"), list) else []
                if actions and self.callbacks is not None and self.kernel is not None:
                    actor = options.get("callback_actor")
                    if not isinstance(actor, int):
                        actor = int(self.kernel.owner_id or 0)
                    options["callback_actor"] = actor
                    for item in actions:
                        if not isinstance(item, dict):
                            continue
                        item_data = cast('dict[str, Any]', item)
                        row_index = item_data.get("row")
                        column_index = item_data.get("column")
                        action_id = str(item_data.get("action_id", ""))
                        if not action_id:
                            continue
                        if isinstance(row_index, int) and isinstance(column_index, int) and row_index < len(buttons_list):
                            row_val: Any = buttons_list[row_index]
                            row_items: list[Any] = [row_val] if isinstance(row_val, dict) else (cast('list[Any]', row_val) if isinstance(row_val, list) else [])
                            if column_index < len(row_items):
                                btn_val: Any = row_items[column_index]
                                if isinstance(btn_val, dict):
                                    btn = cast('dict[str, Any]', btn_val)
                                    btn["_action_id"] = action_id
                                    btn["_payload"] = item_data.get("payload")
                                    if item_data.get("nonlocals"):
                                        btn["_nonlocals"] = item_data["nonlocals"]
                                    cb_handle: Any = btn.get("callback_data")
                                    if isinstance(cb_handle, str):
                                        self.callbacks.store.issue(
                                            CallbackBinding(actor, None, 0),
                                            {"module": module_id, "action_id": action_id, "payload": item_data.get("payload")},
                                            handle=cb_handle,
                                        )
                                    if action_id in ("close", "ui_close") or action_id.startswith("close_") or action_id == hashlib.sha256((module_id + ":UiHelper.close.<locals>.handler").encode()).hexdigest()[:24]:
                                        self.callbacks.register_module_action_id(module_id, action_id, self.callbacks.default_close_handler)
                                    elif self.sandbox is not None and (
                                        self.sandbox.has_module(module_id)
                                        or not self._is_kernel_module(module_id)
                                    ):
                                        self.callbacks.register_module_action_id(module_id, action_id, self.sandbox.make_sandbox_cb(module_id, action_id))
                rehydrated: Any = None
                if module_id and self.modules is not None:
                    try:
                        rehydrated = self.modules.rehydrate_form(module_id, {"form_id": row[0], "text": row[6], "buttons": buttons_list, "options": options})
                        if asyncio.iscoroutine(rehydrated) or isinstance(rehydrated, asyncio.Future):
                            rehydrated = cast(Any, await rehydrated)
                    except Exception:
                        rehydrated = None
                if not isinstance(rehydrated, dict):
                    rehydrated = {"text": row[6], "buttons": buttons_list}
                rehydrated_data = cast('dict[str, Any]', rehydrated)
                row_text = str(rehydrated_data.get("text", row[6]))
                row_buttons: list[Any] = cast('list[Any]', rehydrated_data["buttons"]) if isinstance(rehydrated_data.get("buttons"), list) else buttons_list
                if isinstance(rehydrated_data.get("options"), dict):
                    options.update(cast('dict[str, Any]', rehydrated_data["options"]))
                self._forms[row[0]] = (handle, source, row_text, row_buttons, options)
                if str(row[0]).startswith("inline:"):
                    if self._inline_forms is None:
                        self._inline_forms = {}
                    self._inline_forms[str(row[0]).split(":", 1)[1]] = (row_text, row_buttons, bool(options.get("rich", False)))
                restored += 1
            except Exception:
                continue
        return restored

    async def refresh_forms(self) -> int:
        return await self.restore_forms()

    async def unload_module_forms(self, module_id: str) -> int:
        if self.callbacks is not None:
            self.callbacks.unregister_module(module_id)
        if self.cap_host is not None:
            await self.cap_host.close_jobs(module_id)
        if self._forms is None or getattr(self, "closed", False):
            return 0
        handles: list[Any] = []
        for handle, _source, _text, _buttons, options in tuple(self._forms.values()):
            if options.get("module_id") == module_id:
                handles.append(handle)
        for handle in handles:
            await self.delete_form(handle)
        return len(handles)

    async def restore_form_state(self) -> int:
        return await self.restore_forms()

    def _persist_form(self, key: str, source: Any, text: str, buttons: Any, options: dict[str, Any]) -> None:
        ttl = options.get("ttl")
        expires = time.time() + float(ttl) if isinstance(ttl, (int, float)) and float(ttl) > 0 else None
        if self._form_expiry is not None:
            if expires is None:
                self._form_expiry.pop(key, None)
            else:
                self._form_expiry[key] = time.monotonic() + float(ttl) if isinstance(ttl, (int, float)) else time.monotonic()
        if self.state is None:
            return
        self.state.connection.execute(
            "UPDATE form_state SET text = ?, buttons = ?, options = ?, expires = ? WHERE form_id = ?",
            (text, json.dumps(buttons, ensure_ascii=False, default=str), json.dumps(options, ensure_ascii=False, default=str), expires, key),
        )
        self.state.connection.commit()

    async def edit_form(self, handle: Any, text: str | None, buttons: Any = None, **kwargs: Any) -> Any:
        if self._form_expiry and handle.key in self._form_expiry and self._form_expiry[handle.key] <= time.monotonic():
            await self.delete_form(handle)
            raise RuntimeError("form has expired")
        entry = (self._forms or {}).get(handle.key)
        if entry is None:
            raise RuntimeError("form is not registered")
        _, source, old_text, old_buttons, options = entry
        next_text = old_text if text is None else text
        next_buttons = old_buttons if buttons is None else buttons
        options.update(kwargs)
        options["delete_source"] = False
        actor = options.get("callback_actor")
        inline_form = source.src == "inline" or str(handle.key).startswith("inline:")
        inline_id = None
        if inline_form:
            inline_id = getattr(source, "inline_message_id", None) or (self._form_inline_ids or {}).get(str(handle.key).split(":", 1)[-1])
            if inline_id is None:
                raise RuntimeError("inline form edit identity is unavailable")
        elif self.inline is None or self.inline.bot_app is None:
            raise RuntimeError("form bot transport is unavailable")
        rebound: list[list[dict[str, object]]] = []
        for row in cast('list[dict[str, object] | list[dict[str, object]]]', next_buttons or []):
            current: list[dict[str, object]] = []
            for button in row if isinstance(row, list) else [row]:
                item = dict(button)
                token = item.get("callback_data")
                if isinstance(token, str) and self.callbacks is not None:
                    if not isinstance(actor, (int, str)):
                        raise CallbackDenied("callback identity is incomplete")
                    item["callback_data"] = self.callbacks.store.rebind(token, CallbackBinding(actor, None if inline_form else source.chat_id, 0 if inline_form else source.id), scope={"form_id": handle.key, "command": options.get("command")})
                current.append(item)
            rebound.append(current)
        next_buttons = rebound
        if inline_form:
            callback = SimpleNamespace(src="mt", app=self.app, chat_id=source.chat_id, msg_id=source.id, inline_message_id=inline_id, from_id=actor, form_nonce=str(handle.key).split(":", 1)[-1])
            value = await CallbackContext(callback, self).edit(next_text, buttons=next_buttons, rich=bool(options.get("rich", False)))
        else:
            if self.inline is None or self.inline.bot_app is None:
                raise RuntimeError("form bot transport is unavailable")
            plain, entities = to_entities(next_text)
            with trusted_scope():
                value = await self.inline.bot_app.mt_messages_edit_message(peer=source.chat_id, id=source.id, message=plain, entities=entities, reply_markup=kbd_to_tl({"inline_keyboard": next_buttons}))
        if self._forms is None:
            raise RuntimeError("form is not registered")
        self._forms[handle.key] = (handle, source, next_text, next_buttons, options)
        self._persist_form(handle.key, source, next_text, next_buttons, options)
        if str(handle.key).startswith("inline:") and self._inline_forms is not None:
            self._inline_forms[str(handle.key).split(":", 1)[1]] = (next_text, next_buttons, bool(options.get("rich", False)))
        return value

    async def delete_form(self, handle: Any) -> bool:
        from relay.rpc import delete_chat_msg
        entry = (self._forms or {}).get(handle.key)
        if entry is None:
            return False
        _, source, _, _, options = entry
        if getattr(source, "src", None) == "bot":
            chat_id = getattr(source, "chat_id", None)
            message_id = getattr(source, "id", None) or getattr(source, "message_id", None)
            if self.inline is not None and self.inline.bot_app is not None and chat_id is not None and isinstance(message_id, int):
                with trusted_scope():
                    await delete_chat_msg(self.inline.bot_app, chat_id, message_id)
        elif self.app is not None:
            chat_id = getattr(source, "chat_id", None)
            message_id = getattr(source, "id", None) or getattr(source, "message_id", None)
            if chat_id is not None and isinstance(message_id, int):
                with trusted_scope():
                    app = self.inline.bot_app if getattr(source, "src", None) == "bot" and self.inline is not None else self.app
                    await delete_chat_msg(app, chat_id, message_id)
        if self.state is not None:
            self.state.connection.execute("DELETE FROM form_state WHERE form_id = ?", (handle.key,))
            self.state.connection.commit()
        if self._forms is not None:
            self._forms.pop(handle.key, None)
        if self._form_expiry is not None:
            self._form_expiry.pop(handle.key, None)
        if getattr(source, "src", None) == "inline" and self._inline_forms is not None:
            self._inline_forms.pop(options.get("form_id", handle.key), None)
        cleanup = options.get("on_unload")
        if callable(cleanup):
            value = cleanup(handle)
            if asyncio.iscoroutine(value) or isinstance(value, asyncio.Future):
                await value
        return True

    def purge_forms(self) -> int:
        if not self._form_expiry:
            return 0
        expired = [key for key, deadline in self._form_expiry.items() if deadline <= time.monotonic()]
        for key in expired:
            if self._forms is not None:
                self._forms.pop(key, None)
            if self.state is not None:
                self.state.connection.execute("DELETE FROM form_state WHERE form_id = ?", (key,))
            self._form_expiry.pop(key, None)
        if self.state is not None and expired:
            self.state.connection.commit()
        return len(expired)

    def form_count(self) -> int:
        return len(self._forms or {})

    async def _form_gc_loop(self) -> None:
        while not getattr(self, "closed", False):
            try:
                await asyncio.sleep(5.0)
                self.purge_forms()
                sandbox = getattr(self, "sandbox", None)
                if sandbox is not None:
                    for module_id in sandbox.reap_idle(IDLE_WORKER_SECONDS, max_active=MAX_ACTIVE_WORKERS):
                        if self.observatory is not None:
                            self.observatory.emit("sandbox", "worker_reaped", module=module_id)
                try:
                    now = time.monotonic()
                    if not hasattr(self, "_last_log_prune") or now - getattr(self, "_last_log_prune", 0.0) > 60.0:
                        self._last_log_prune = now
                        from hotaru.observatory import prune_logs
                        await asyncio.to_thread(prune_logs, self.config.session_dir, max_file_bytes=8 * 1024 * 1024)
                except Exception as exc:
                    log.error("log prune failed: %s", exc)
                try:
                    import ctypes as _ctypes, gc as _gc
                    _gc.collect()
                    _ctypes.CDLL(None).malloc_trim(0)
                except Exception as exc:
                    log.error("form gc trim failed: %s: %s", type(exc).__name__, exc)
                set_premium(await self.is_premium())
            except asyncio.CancelledError:
                return
            except Exception as exc:
                log.error("form gc loop failed: %s: %s\n%s", type(exc).__name__, exc, traceback.format_exc())
                await asyncio.sleep(1.0)

    def form_snapshot(self, handle: Any) -> dict[str, Any] | None:
        entry = (self._forms or {}).get(handle.key)
        if entry is None:
            return None
        _, source, text, buttons, options = entry
        return {"source": source, "text": text, "buttons": buttons, "options": dict(options)}

    def _persist_inline_form(self, key: str, source: Any, text: str, buttons: Any, options: dict[str, Any]) -> None:
        if self.state is None:
            return
        ttl = options.get("ttl")
        expires = time.time() + float(ttl) if isinstance(ttl, (int, float)) and float(ttl) > 0 else None
        self.state.connection.execute(
            "INSERT OR REPLACE INTO form_state(form_id,module_id,source,chat_id,message_id,inline_message_id,text,buttons,options,expires) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("inline:" + key, str(options.get("module_id", "")), "inline", str(getattr(source, "chat_id", "")), getattr(source, "id", None), None, text, json.dumps(buttons, ensure_ascii=False, default=str), json.dumps(options, ensure_ascii=False, default=str), expires),
        )
        self.state.connection.commit()

    def _form_actions(self, buttons: Any) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for row_index, row in enumerate(cast('list[Any]', buttons or [])):
            items = [cast('dict[str, Any]', row)] if isinstance(row, dict) else row
            if not isinstance(items, list):
                continue
            for column_index, button in enumerate(cast('list[Any]', items)):
                if isinstance(button, dict):
                    button_data = cast('dict[str, Any]', button)
                    if button_data.get("_action_id"):
                        entry = {"row": row_index, "column": column_index, "action_id": button_data["_action_id"], "payload": button_data.get("_payload")}
                        if button_data.get("_nonlocals"):
                            entry["nonlocals"] = button_data["_nonlocals"]
                        result.append(entry)
        return result

    async def _insert_inline_form(self, command: Any, text: str, buttons: list[Any], options: dict[str, Any] | None = None) -> Any:
        if self.inline is None or self.inline.info is None or self.app is None or self.app.mt is None:
            raise RuntimeError("inline insertion transport is not ready")
        chat_id = getattr(command, "chat_id", None)
        message_id = getattr(command, "id", None) or getattr(command, "message_id", None)
        if not isinstance(message_id, int):
            raise RuntimeError("inline insertion source message is missing")
        if not isinstance(options, dict):
            options = {}
        if not isinstance(options.get("topic_id"), int):
            for key in ("message_thread_id", "topic_id", "topic"):
                if hasattr(command, "get"):
                    value = command.get(key)
                    if isinstance(value, int):
                        options["topic_id"] = value
                        break
                value = getattr(command, key, None)
                if isinstance(value, int):
                    options["topic_id"] = value
                    break
        nonce = secrets.token_urlsafe(12)
        reply_to = options.get("reply_to")
        if not isinstance(reply_to, int):
            reply_to = reply_message_id(command)
        if not isinstance(reply_to, int) and not bool(getattr(command, "is_me", False) or getattr(command, "out", False)):
            reply_to = message_id
        if self._form_module_ids is None:
            self._form_module_ids = {}
        self._form_module_ids[nonce] = str(options.get("module_id") or "")
        if self._inline_forms is None:
            self._inline_forms = {}
        inline_buttons: list[list[dict[str, Any]]] = []
        action_records: list[dict[str, Any]] = []
        for row_index, row in enumerate(buttons):
            if isinstance(row, dict):
                row = [cast('dict[str, Any]', row)]
            current: list[dict[str, Any]] = []
            for column_index, button in enumerate(cast('list[Any]', row)):
                if not isinstance(button, dict):
                    continue
                button = cast('dict[str, Any]', button)
                if callable(button.get("handler")) and isinstance(button.get("input"), str):
                    token = secrets.token_urlsafe(10)
                    if self._input_requests is None:
                        self._input_requests = {}
                    ttl = button.get("input_ttl")
                    expiry = time.monotonic() + float(ttl) if isinstance(ttl, (int, float)) and float(ttl) > 0 else None
                    self._input_requests[token] = (button["handler"], button.get("payload"), command, expiry, str(button.get("input", "")), nonce)
                    current.append({"text": button.get("text", ""), "switch_inline_query_current_chat": "hotaru-input:" + token + " "})
                    continue
                if callable(button.get("handler")) and "callback" not in button:
                    action_id = self.callbacks.register_module_action(options.get("module_id", ""), button["handler"]) if self.callbacks is not None else ""
                    if action_id:
                        entry = {"row": row_index, "column": column_index, "action_id": action_id, "payload": button.get("payload")}
                        if button.get("_nonlocals"):
                            entry["nonlocals"] = button["_nonlocals"]
                        action_records.append(entry)
                        button = {**button, "_action_id": action_id, "_payload": button.get("payload")}
                handle = button.get("callback_data")
                btn_item: dict[str, Any] = {"text": button.get("text", "")}
                if button.get("style"):
                    btn_item["style"] = button["style"]
                if button.get("icon_custom_emoji_id"):
                    btn_item["icon_custom_emoji_id"] = button["icon_custom_emoji_id"]
                if isinstance(handle, str):
                    if button.get("_action_id") and not any(item.get("action_id") == button["_action_id"] for item in action_records):
                        entry = {"row": row_index, "column": column_index, "action_id": button["_action_id"], "payload": button.get("_payload")}
                        if button.get("_nonlocals"):
                            entry["nonlocals"] = button["_nonlocals"]
                        action_records.append(entry)
                    if self.callbacks is None or self.kernel is None:
                        continue
                    actor = options.get("callback_actor")
                    if not isinstance(actor, int):
                        actor = int(self.kernel.owner_id or 0)
                    btn_item["callback_data"] = self.callbacks.store.rebind(handle, CallbackBinding(actor, None, 0), scope={"form_id": "inline:" + nonce, "command": options.get("command")})
                    if button.get("_action_id"):
                        btn_item["_action_id"] = button["_action_id"]
                        btn_item["_payload"] = button.get("_payload")
                        if button.get("_nonlocals"):
                            btn_item["_nonlocals"] = button["_nonlocals"]
                    current.append(btn_item)
                elif button.get("_action_id") and self.callbacks is not None:
                    payload = button.get("_payload")
                    if not any(item.get("action_id") == button["_action_id"] for item in action_records):
                        entry = {"row": row_index, "column": column_index, "action_id": button["_action_id"], "payload": payload}
                        if button.get("_nonlocals"):
                            entry["nonlocals"] = button["_nonlocals"]
                        action_records.append(entry)
                    actor = options.get("callback_actor")
                    if not isinstance(actor, int):
                        actor = int(getattr(self.kernel, "owner_id", 0) or 0)
                    issued = self.callbacks.issue_module(options.get("module_id", ""), str(button["_action_id"]), CallbackBinding(actor, None, 0), payload)
                    btn_item["callback_data"] = issued
                    btn_item["_action_id"] = button["_action_id"]
                    btn_item["_payload"] = payload
                    if button.get("_nonlocals"):
                        btn_item["_nonlocals"] = button["_nonlocals"]
                    current.append(btn_item)
                elif isinstance(button.get("url"), str):
                    btn_item["url"] = button["url"]
                    current.append(btn_item)
                else:
                    for k, v in button.items():
                        if k not in btn_item:
                            btn_item[k] = v
                    current.append(btn_item)
            inline_buttons.append(current)
        self._inline_forms[nonce] = (text, inline_buttons, bool(options.get("rich", False)))
        photo_opt = options.get("photo")
        if isinstance(photo_opt, str) and photo_opt.startswith("https://"):
            if self._form_media is None:
                self._form_media = {}
            self._form_media[nonce] = photo_opt
        options["module_id"] = options.get("module_id", "")
        options["form_id"] = nonce
        options["actions"] = action_records or self._form_actions(buttons)
        if options["module_id"] and self.state is not None:
            self._persist_inline_form(nonce, command, text, inline_buttons, options)
        try:
            setattr(command, "_hotaru_inline_form_id", "inline:" + nonce)
        except Exception:
            pass
        if self.observatory is not None:
            self.observatory.emit("inline", "form_queued", nonce=nonce, chat=chat_id, rows=len(inline_buttons))
        sent_result, result = await self._send_inline_result(chat_id, nonce, reply_to, options.get("topic_id"), message_id)
        if options.get("delete_source", True) and chat_id is not None and bool(getattr(command, "is_me", False) or getattr(command, "out", False)):
            try:
                await self._delete_inline_source(command, chat_id, message_id)
            except Exception as exc:
                if self.observatory is not None:
                    self.observatory.emit("response", "source_cleanup_failed", error=type(exc).__name__)
        sent = extract_sent_message(sent_result)
        if isinstance(sent, dict) and isinstance(sent.get("id"), int):
            if self._form_msgs is None:
                self._form_msgs = {}
            actor = options.get("callback_actor")
            if not isinstance(actor, int):
                actor = int(getattr(self.kernel, "owner_id", 0) or 0)
            self._form_msgs[actor] = (chat_id, int(sent["id"]))
            if self.state is not None and isinstance(chat_id, int):
                self.state.set_setting("inline-reference-chat", chat_id)
                self.state.set_setting("inline-reference-message", int(sent["id"]))
            if self.observatory is not None:
                self.observatory.emit("inline", "form_sent", "debug", nonce=nonce, sent_id=int(sent["id"]), chosen=nonce in (self._form_inline_ids or {}), shape=type(sent_result).__name__)
            return sent
        if self.observatory is not None:
            self.observatory.emit("inline", "form_sent", "debug", nonce=nonce, sent_id=None, chosen=nonce in (self._form_inline_ids or {}), shape=type(sent_result).__name__)
        return cast('dict[str, Any]', result) if isinstance(result, dict) else result

    async def _send_inline_result(self, chat_id: Any, nonce: str, reply_to: Any, topic_id: Any, source_id: int | None = None) -> tuple[Any, Any]:
        if self.inline is None or self.inline.info is None or self.app is None:
            raise RuntimeError("inline insertion transport is not ready")
        if self._form_chosen is None:
            self._form_chosen = {}
        self._form_chosen.setdefault(nonce, asyncio.Event()).clear()
        with trusted_scope():
            bot = await self.app.mt.resolve_peer("@" + self.inline.info.username)
            peer = await self.app.mt.resolve_peer(chat_id)
        result: Any = None
        for attempt in range(3):
            try:
                result = await self.app.mt_messages_get_inline_bot_results(
                    bot=bot,
                    peer=peer,
                    query="hotaru-form:" + nonce,
                    offset="",
                )
                break
            except Exception as exc:
                if "BOT_RESPONSE_TIMEOUT" in str(exc) and attempt < 2:
                    if self.observatory is not None:
                        self.observatory.emit("inline", "get_results_timeout_retry", nonce=nonce, attempt=attempt)
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                raise
        if result is None:
            raise RuntimeError("inline bot returned no form result")
        body: Any = cast('dict[str, Any]', result).get("result", result) if isinstance(result, dict) else result
        if isinstance(body, dict) and isinstance(cast('dict[str, Any]', body).get("bot_results"), dict):
            body = cast('dict[str, Any]', body)["bot_results"]
        if isinstance(body, dict) and isinstance(cast('dict[str, Any]', body).get("results"), dict):
            body = cast('dict[str, Any]', body)["results"]
        if isinstance(body, dict) and isinstance(cast('dict[str, Any]', body).get("query"), dict):
            body = cast('dict[str, Any]', body)["query"]
        query_id = cast('dict[str, Any]', body).get("query_id") if isinstance(body, dict) else None
        results = cast('dict[str, Any]', body).get("results") if isinstance(body, dict) else None
        if not isinstance(query_id, (int, str)) or not isinstance(results, list) or not results:
            raise RuntimeError("inline bot returned no form result")
        reply_param: dict[str, Any] | None = None
        form = (self._inline_forms or {}).get(nonce)
        if reply_to is None and topic_id is None and source_id is not None and str(chat_id).startswith("-") and form is not None and form[2]:
            reply_to = source_id
        if isinstance(reply_to, int):
            reply_param = {"_": "inputReplyToMessage", "reply_to_msg_id": reply_to}
            if isinstance(topic_id, int):
                reply_param["top_msg_id"] = topic_id
        elif isinstance(topic_id, int):
            reply_param = {"_": "inputReplyToMessage", "reply_to_msg_id": topic_id, "top_msg_id": topic_id}
        sent_result = await self.app.mt_messages_send_inline_bot_result(
            peer=peer,
            **({"reply_to": reply_param} if reply_param is not None else {}),
            random_id=secrets.randbits(63),
            query_id=query_id,
            id=cast('dict[str, Any]', cast('list[Any]', results)[0]).get("id"),
            clear_draft=True,
            hide_via=True,
        )
        return sent_result, cast(Any, result)

    async def deliver_inline(self, command: Any, text: str, rows: list[list[dict[str, Any]]], *, rich: bool = False, reply_to: int | None = None) -> tuple[dict[str, Any] | None, str]:
        await self._inline_ready()
        chat_id = getattr(command, "chat_id", None)
        message_id = getattr(command, "id", None) or getattr(command, "message_id", None)
        if chat_id is None or self.app is None:
            raise RuntimeError("inline insertion target is missing")
        outgoing = bool(getattr(command, "is_me", False) or getattr(command, "out", False))
        if reply_to is None:
            reply_to = reply_message_id(command)
        if reply_to is None and not outgoing and isinstance(message_id, int):
            reply_to = message_id
        topic_id = None
        for key in ("message_thread_id", "topic_id", "topic"):
            value = command.get(key) if hasattr(command, "get") else getattr(command, key, None)
            if isinstance(value, int):
                topic_id = value
                break
        if has_emoji(text) and not rich:
            text = text + EMOJI_PAD
        nonce = secrets.token_urlsafe(12)
        if self._inline_forms is None:
            self._inline_forms = {}
        rich_payload = None
        if rich:
            if self.screens is not None:
                rich_payload = await self.screens.rich(text)
            else:
                from relay.emoji import to_rich
                rich_payload = {"_": "inputRichMessageHTML", **to_rich(text)}
        self._inline_forms[nonce] = (text, rows, rich_payload if rich_payload is not None else rich)
        try:
            sent_result, _ = await self._send_inline_result(chat_id, nonce, reply_to, topic_id, message_id)
        except BaseException:
            self._inline_forms.pop(nonce, None)
            (self._form_chosen or {}).pop(nonce, None)
            raise
        if outgoing and isinstance(message_id, int):
            try:
                await self._delete_inline_source(command, chat_id, message_id)
            except Exception as exc:
                if self.observatory is not None:
                    self.observatory.emit("response", "source_cleanup_failed", error=exc)
        return extract_sent_message(sent_result), nonce

    def peek_inline_id(self, nonce: str) -> Any:
        return (self._form_inline_ids or {}).get(nonce)

    async def chosen_inline_id(self, nonce: str, timeout: float = 5.0) -> Any:
        try:
            ready = (self._form_chosen or {}).get(nonce)
            if ready is not None:
                await asyncio.wait_for(ready.wait(), timeout)
        except asyncio.TimeoutError:
            pass
        finally:
            (self._inline_forms or {}).pop(nonce, None)
            (self._form_chosen or {}).pop(nonce, None)
        return (self._form_inline_ids or {}).pop(nonce, None)

    async def _delete_inline_source(self, command: Any, chat_id: int | str, message_id: int) -> None:
        if getattr(command, "src", None) == "bot":
            deleter = getattr(command, "delete", None)
            if callable(deleter):
                value = deleter()
                if asyncio.iscoroutine(value) or isinstance(value, asyncio.Future):
                    await value
            return
        await delete_chat_msg(self.app, chat_id, message_id)

    def _input_request(self, token: str) -> tuple[Any, ...] | None:
        if self.screens is not None and self.screens.owns(token):
            return self.screens.input_request(token)
        return (self._input_requests or {}).get(token)

    async def _on_inline_query(self, query: Any) -> None:
        text = (query.query or "").strip()
        if self.security is not None:
            from .security import AccessVerdict

            request = self._input_request(text.partition(" ")[0].split(":", 1)[1]) if text.startswith("hotaru-input:") else None
            authorized = request is not None and self._input_actor_matches(query, request[2])
            verdict = self.security.check(query, transport="inline", authorized=authorized)
            if verdict is not AccessVerdict.ALLOW:
                await answer_tl(query, results=[], cache_time=0, is_personal=True)
                return
        text = (query.query or "").strip()
        if text.startswith("hotaru-input:"):
            key, _, value = text.partition(" ")
            token = key.split(":", 1)[1]
            request = self._input_request(token)
            if request is None or request[3] is not None and request[3] <= time.monotonic():
                if request is not None and self._input_requests is not None:
                    self._input_requests.pop(token, None)
                await answer_tl(query, results=[], cache_time=0, is_personal=True)
                return
            if not self._input_actor_matches(query, request[2]):
                await answer_tl(query, results=[], cache_time=0, is_personal=True)
                return
            placeholder = str(request[4] or "")
            shown = value.strip() or placeholder or "OK"
            if getattr(request[2], "_hotaru_input_secret", False):
                shown = self.t("ui.input_send_secret", count=len(value.strip()))
            result = InlineObj.article(secrets.token_urlsafe(8), shown, "🔄", description=shown)
            await answer_tl(query, results=[result], cache_time=0, is_personal=True)
            return
        if text.startswith("hotaru-form:"):
            nonce = text.split(":", 1)[1]
            form = self._inline_forms.get(nonce) if self._inline_forms is not None else None
            if self.observatory is not None:
                self.observatory.emit("inline", "form_lookup", nonce=nonce, found=form is not None)
            if form is None:
                await answer_tl(query, results=[], cache_time=0, is_personal=True)
                return
            form_text, buttons, rich = form
            photo_url = (self._form_media or {}).get(nonce)
            answered = False
            if isinstance(photo_url, str) and photo_url.startswith("https://"):
                photo_result: dict[str, Any] = {
                    "type": "photo",
                    "id": "hotaru-form",
                    "photo_url": photo_url,
                    "thumbnail_url": photo_url,
                    "caption": form_text,
                    "parse_mode": "HTML",
                }
                if rich:
                    photo_result["input_message_content"] = {"rich_message": rich if isinstance(rich, dict) else {"_": "inputRichMessageHTML", **to_rich(form_text)}}
                if buttons:
                    photo_result["reply_markup"] = {"inline_keyboard": buttons}
                try:
                    await answer_tl(query, results=[photo_result], cache_time=0, is_personal=True)
                    answered = True
                except Exception:
                    answered = False
            if not answered:
                result = InlineObj.article("hotaru-form", self.t("inline.form"), form_text, parse_mode="HTML")
                if rich:
                    rich_content = rich if isinstance(rich, dict) else {"_": "inputRichMessageHTML", **to_rich(form_text)}
                    result["input_message_content"] = {"rich_message": rich_content}
                if buttons:
                    result["reply_markup"] = {"inline_keyboard": buttons}
                try:
                    await answer_tl(query, results=[result], cache_time=0, is_personal=True)
                except Exception as exc:
                    if rich and any(err in str(exc) for err in ("RICH_MESSAGE", "PHOTO_INVALID", "DOCUMENT_INVALID")):
                        log.warning("inline form rich answer failed: %s, retrying plain form", exc)
                        if self.screens is not None:
                            self.screens.clear_banner_cache()
                        result = InlineObj.article("hotaru-form", self.t("inline.form"), form_text, parse_mode="HTML")
                        if buttons:
                            result["reply_markup"] = {"inline_keyboard": buttons}
                        await answer_tl(query, results=[result], cache_time=0, is_personal=True)
                    else:
                        raise
            if self.observatory is not None:
                self.observatory.emit("inline", "form_answered", buttons=len(buttons))
            return
        results = await self._dispatch_inline_command(text, query)
        await answer_tl(query, results=results, cache_time=0, is_personal=True)

    def _input_actor_matches(self, event: Any, source: Any) -> bool:
        actor = getattr(event, "from_id", None)
        owner = getattr(source, "_hotaru_actor_id", getattr(source, "from_id", None))
        if source is None:
            owner = getattr(getattr(self.app, "session", None), "self_id", None) or getattr(self.kernel, "owner_id", None)
        if type(actor) is not int or actor <= 0 or actor != owner:
            return False
        if source is None:
            return True
        if self.access is not None and self.access.is_owner(actor):
            return True
        form = (self._forms or {}).get(str(getattr(source, "_hotaru_form_id", "")))
        command = (form[4].get("command") if form is not None else None) or getattr(source, "_hotaru_command", None) or (self.kernel.command_name(getattr(source, "text", "") or "") if self.kernel is not None else None)
        spec = self.kernel.registry.resolve_name(command) if command and self.kernel is not None else None
        return spec is not None and self.kernel is not None and self.kernel.is_authorized(SimpleNamespace(from_id=actor, chat_id=getattr(source, "chat_id", None)), spec)

    async def _on_chosen_input(self, chosen: Any) -> None:
        text = str(getattr(chosen, "query", "") or "").strip()
        if text.startswith("hotaru-form:"):
            if not self._input_actor_matches(chosen, None):
                return
            nonce = text.split(":", 1)[1]
            if nonce not in (self._inline_forms or {}) or nonce in (self._form_inline_ids or {}):
                return
            if self._form_inline_ids is None:
                self._form_inline_ids = {}
            self._form_inline_ids[nonce] = getattr(chosen, "msg_id", None)
            if self._form_chosen is None:
                self._form_chosen = {}
            self._form_chosen.setdefault(nonce, asyncio.Event()).set()
            return
        if not text.startswith("hotaru-input:"):
            return
        key, _, value = text.partition(" ")
        token = key.split(":", 1)[1]
        request = self._input_request(token)
        if request is None:
            return
        handler, payload, source, expiry, _placeholder = request[:5]
        form_nonce = request[5] if len(request) > 5 else None
        if expiry is not None and expiry <= time.monotonic():
            if self._input_requests is not None:
                self._input_requests.pop(token, None)
            return
        if not self._input_actor_matches(chosen, source):
            return
        if self._input_requests is not None:
            self._input_requests.pop(token, None)
        ctx = InputContext(self, source, chosen, value, payload)
        ctx.form_nonce = form_nonce
        try:
            try:
                signature = inspect.signature(handler)
            except (TypeError, ValueError):
                signature = None
            args = (ctx, value, payload)
            if signature is not None:
                for candidate in (args, args[:2], args[:1]):
                    try:
                        signature.bind(*candidate)
                    except TypeError:
                        continue
                    args = candidate
                    break
            result = handler(*args)
            if asyncio.iscoroutine(result) or isinstance(result, asyncio.Future):
                await result
        except Exception as exc:
            if self.observatory is not None:
                self.observatory.emit("inline", "input_error", level="error", error=exc)
        finally:
            if self._input_requests is not None:
                self._input_requests.pop(token, None)
        await self.drop_transfer(source, ctx.inline_message_id)

    async def _edit_input_form(self, ctx: InputContext, text: str, buttons: Any, options: dict[str, Any]) -> Any:
        if buttons and isinstance(buttons[0], dict):
            buttons = [buttons]
        nonce = ctx.form_nonce
        inline_id = (self._form_inline_ids or {}).get(nonce) if nonce else None
        if inline_id is None:
            inline_id = ctx.inline_message_id
        layout: list[list[dict[str, Any]]] = []
        command = ctx.source
        if nonce is None:
            nonce = secrets.token_urlsafe(12)
        if self._form_inline_ids is None:
            self._form_inline_ids = {}
        if inline_id is not None:
            self._form_inline_ids[nonce] = inline_id
        ctx.form_nonce = nonce
        module_id = str(options.get("module_id") or (self._form_module_ids or {}).get(nonce) or "")
        actor = options.get("callback_actor")
        if not isinstance(actor, int):
            actor = int(getattr(command, "from_id", 0) or getattr(self.kernel, "owner_id", 0) or 0)
        for row in cast('list[Any]', buttons or []):
            if isinstance(row, dict):
                row = [cast('dict[str, Any]', row)]
            current: list[dict[str, Any]] = []
            for button in cast('list[Any]', row):
                if not isinstance(button, dict):
                    continue
                button = cast('dict[str, Any]', button)
                if callable(button.get("handler")) and isinstance(button.get("input"), str):
                    token = secrets.token_urlsafe(10)
                    if self._input_requests is None:
                        self._input_requests = {}
                    ttl = button.get("input_ttl")
                    expiry = time.monotonic() + float(ttl) if isinstance(ttl, (int, float)) and float(ttl) > 0 else None
                    self._input_requests[token] = (button["handler"], button.get("payload"), command, expiry, str(button.get("input", "")), nonce)
                    current.append({"text": button.get("text", ""), "switch_inline_query_current_chat": "hotaru-input:" + token + " "})
                    continue
                handle = button.get("callback_data")
                btn_item: dict[str, Any] = {"text": button.get("text", "")}
                if button.get("style"):
                    btn_item["style"] = button["style"]
                if button.get("icon_custom_emoji_id"):
                    btn_item["icon_custom_emoji_id"] = button["icon_custom_emoji_id"]
                if isinstance(handle, str) and self.callbacks is not None:
                    handle = self.callbacks.store.rebind(handle, CallbackBinding(actor, None, 0))
                    btn_item["callback_data"] = handle
                    current.append(btn_item)
                    continue
                if callable(button.get("handler")) and module_id and self.callbacks is not None:
                    action_id = self.callbacks.register_module_action(module_id, button["handler"])
                    issued = self.callbacks.issue_module(module_id, str(action_id), CallbackBinding(actor, None, 0), button.get("payload"))
                    btn_item["callback_data"] = issued
                    current.append(btn_item)
                    continue
                if isinstance(button.get("url"), str):
                    btn_item["url"] = button["url"]
                    current.append(btn_item)
                elif isinstance(button.get("switch_inline_query_current_chat"), str):
                    btn_item["switch_inline_query_current_chat"] = button["switch_inline_query_current_chat"]
                    current.append(btn_item)
                else:
                    for k, v in button.items():
                        if k not in {"handler", "callback", "payload"} and k not in btn_item:
                            btn_item[k] = v
                    current.append(btn_item)
            layout.append(current)
        if self._inline_forms is None:
            self._inline_forms = {}
        self._inline_forms[nonce] = (text, layout, bool(options.get("rich", False)))
        if module_id:
            if self._form_module_ids is None:
                self._form_module_ids = {}
            self._form_module_ids[nonce] = module_id
        markup = kbd_to_tl({"inline_keyboard": layout}) if layout else None
        if inline_id is None:
            chat_id = getattr(command, "chat_id", None)
            msg_id = getattr(command, "id", None) or getattr(command, "msg_id", None)
            if self.app is not None and chat_id is not None and isinstance(msg_id, int):
                plain, raw_ents = to_entities(text)
                ents = [e for e in raw_ents if int(e.get("length", 0)) > 0]
                data_msg: dict[str, Any] = {"peer": chat_id, "id": msg_id, "message": plain}
                if ents:
                    data_msg["entities"] = ents
                if markup is not None:
                    data_msg["reply_markup"] = markup
                with trusted_scope():
                    return await self.app.mt_messages_edit_message(**data_msg)
            raise RuntimeError("form inline id is missing")
        bot = getattr(getattr(self, "inline", None), "bot_app", None)
        if bot is None:
            raise RuntimeError("inline bot is not ready")
        id_field: dict[str, Any] = cast('dict[str, Any]', inline_id) if isinstance(inline_id, dict) else {"_": "inputBotInlineMessageID", "raw": inline_id}
        if options.get("rich"):
            data: dict[str, Any] = {"id": id_field, "message": "", "rich_message": {"_": "inputRichMessageHTML", **to_rich(text)}}
        else:
            plain, raw_ents = to_entities(text)
            ents = [e for e in raw_ents if int(e.get("length", 0)) > 0]
            data = {"id": id_field, "message": plain}
            if ents:
                data["entities"] = ents

        if markup is not None:
            data["reply_markup"] = markup
        with trusted_scope():
            return await bot.mt_messages_edit_inline_bot_message(**data)

    async def drop_transfer(self, source: Any, inline_id: Any) -> bool:
        target = cast('dict[str, object]', inline_id) if isinstance(inline_id, dict) else {}
        owner = target.get("owner_id")
        if target.get("_") == "inputBotInlineMessageID64" and type(owner) is int and owner < 0:
            try:
                callback = SimpleNamespace(src="mt", app=self.app, inline_message_id=inline_id)
                await CallbackContext(callback, self).delete()
            except Exception as exc:
                if self.observatory is not None:
                    self.observatory.emit("inline", "transfer_cleanup_failed", level="error", error=exc)
                return False
            return True
        chat_id = getattr(source, "chat_id", None)
        if not isinstance(chat_id, int) and self.state is not None:
            ref_chat = self.state.get_setting("inline-reference-chat")
            if isinstance(ref_chat, int):
                chat_id = ref_chat
        if not isinstance(chat_id, int) and self._form_msgs:
            for c_id, _ in self._form_msgs.values():
                if isinstance(c_id, int):
                    chat_id = c_id
                    break
        app = self.app
        bot_id = getattr(getattr(self.inline, "info", None), "bot_id", None)
        deleted = False
        if app is not None and isinstance(chat_id, int) and isinstance(bot_id, int):
            for _ in range(3):
                try:
                    with trusted_scope():
                        peer = await app.mt.resolve_peer(chat_id)
                        hist = await app.mt_messages_get_history(peer=peer, offset_id=0, offset_date=0, add_offset=0, limit=10, max_id=0, min_id=0, hash=0)
                except Exception as exc:
                    if self.observatory is not None:
                        self.observatory.emit("inline", "transfer_cleanup_failed", level="error", error=exc)
                    return False
                body: Any = cast('dict[str, Any]', hist).get("result", hist) if isinstance(hist, dict) else hist
                messages = cast('dict[str, Any]', body).get("messages") if isinstance(body, dict) else None
                for message in cast('list[Any]', messages or []):
                    if not isinstance(message, dict):
                        continue
                    message_data = cast('dict[str, Any]', message)
                    via: Any = message_data.get("via_bot_id")
                    if isinstance(via, dict):
                        via_data = cast('dict[str, Any]', via)
                        via = via_data.get("user_id") or via_data.get("id")
                    if int(via or 0) != bot_id:
                        continue
                    if str(message_data.get("message") or "") not in {"[~]", "\u200b", "🔄"}:
                        continue
                    mid = message_data.get("id")
                    if isinstance(mid, int):
                        try:
                            with trusted_scope():
                                await delete_chat_msg(app, chat_id, mid)
                            deleted = True
                        except Exception as exc:
                            if self.observatory is not None:
                                self.observatory.emit("inline", "transfer_cleanup_failed", level="error", error=exc)
                            return False
                    break
                if deleted:
                    break
                await asyncio.sleep(0.2)
        if not deleted and self.observatory is not None:
            self.observatory.emit("inline", "transfer_cleanup_failed", level="error", error="UnresolvedMessage")
        return deleted

    async def _dispatch_inline_command(self, text: str, query: Any) -> list[dict[str, Any]]:
        kernel = self.kernel
        if kernel is None:
            return []
        registry = kernel.inline_registry
        parts = text.split()
        language = self.language()
        if not parts:
            results: list[dict[str, Any]] = []
            for spec in sorted(registry.items(), key=lambda item: item.name):
                meta = self._inline_command_meta(spec, language)
                title = meta.get("title") or spec.name
                body = meta.get("message") or html.escape(meta.get("description") or "")
                results.append(InlineObj.article(
                    f"hotaru-inline:{spec.name}",
                    f"{spec.name} · {title}" if title != spec.name else spec.name,
                    f"<b>Hotaru · {html.escape(title)}</b>\n"
                    f"<code>{html.escape(spec.name)}</code> · {html.escape(spec.module_id)}\n\n"
                    f"{body}\n\n{self.t('inline.command_hint')}",
                    description=meta.get("description") or None,
                    thumb_url=meta.get("thumb_url") or None,
                    parse_mode="HTML",
                    kbd={"inline_keyboard": [[{
                        "text": self.t("inline.command_open", command=spec.name),
                        "switch_inline_query_current_chat": f"{spec.name} ",
                        "style": "primary",
                    }]]},
                ))
            return results
        name = parts[0].casefold()
        if not name.isidentifier():
            return []
        spec = registry.resolve(name)
        if spec is None:
            return []
        args = tuple(parts[1:])
        if self.observatory is not None:
            self.observatory.emit("inline", "command", name=spec.name, module=spec.module_id)
        if spec.sandbox:
            if self.sandbox is None:
                return []
            payload: dict[str, Any] = {"query": text, "args": list(args), "inline": True}
            if self.lexicon is not None:
                payload["language"] = language
                payload["translations"] = self.lexicon.bundle(language)
            try:
                result = await self.sandbox.call(spec.module_id, f"inline_{spec.name}", [], payload, source=query, target=f"inline_{spec.name}")
            except Exception as exc:
                if self.observatory is not None:
                    self.observatory.emit("inline", "command_error", error=type(exc).__name__, detail=str(exc)[:240])
                return []
            return self._normalize_inline_results(result)
        if kernel.suspended and not self._is_kernel_module(spec.module_id):
            return []
        try:
            result = spec.handler(query, args)
            if asyncio.iscoroutine(result) or isinstance(result, asyncio.Future):
                result = await result
        except Exception as exc:
            if self.observatory is not None:
                self.observatory.emit("inline", "command_error", error=type(exc).__name__, detail=str(exc)[:240])
            return []
        return self._normalize_inline_results(result)

    def _is_kernel_module(self, module_id: str) -> bool:
        if self.modules is None:
            return False
        bindings = cast('dict[str, Any]', getattr(self.modules, "_bindings"))
        binding = bindings.get(module_id)
        if binding and binding[2]:
            return True
        active = self.modules.get(module_id)
        if active is not None:
            return self._is_kernel_path(active.loaded.path)
        return False

    def _normalize_inline_results(self, result: Any) -> list[dict[str, Any]]:
        if result is None:
            return []
        if isinstance(result, dict):
            result = [result]
        if not isinstance(result, list):
            return []
        normalized: list[dict[str, Any]] = []
        for item in cast('list[Any]', result):
            if not isinstance(item, dict):
                continue
            item = cast('dict[str, Any]', item)
            if "message" not in item and "photo" not in item and "gif" not in item and "video" not in item and "file" not in item:
                continue
            normalized.append(item)
        return normalized

    def _inline_command_meta(self, spec: Any, language: str) -> dict[str, str]:
        if self.modules is None:
            return {}
        active = self.modules.get(spec.module_id)
        if active is None:
            return {}
        manifest = active.loaded.manifest
        entry: dict[str, Any] = {}
        details = manifest.localized(language).get("inline_commands", {})
        if isinstance(details, dict):
            candidate = cast('dict[str, Any]', details).get(spec.name)
            if isinstance(candidate, dict):
                entry = cast('dict[str, Any]', candidate)
        if not entry:
            try:
                payload = self.lexicon.bundle(language) if self.lexicon is not None else {}
                kernel_value = payload.get("kernel", {})
                kernel = cast('dict[str, object]', kernel_value) if isinstance(kernel_value, dict) else {}
                module_value = kernel.get(manifest.module_id, {})
                module = cast('dict[str, object]', module_value) if isinstance(module_value, dict) else {}
                block = module.get("inline_commands", {})
                candidate = cast('dict[str, Any]', block).get(spec.name) if isinstance(block, dict) else None
                if isinstance(candidate, dict):
                    entry = cast('dict[str, Any]', candidate)
                elif isinstance(candidate, str):
                    entry = {"description": candidate}
            except Exception as exc:
                log.error("inline command metadata failed for %s: %s: %s", spec.name, type(exc).__name__, exc)
        result: dict[str, str] = {}
        for key in ("title", "description", "message", "thumb_url"):
            value = entry.get(key)
            if isinstance(value, str) and value:
                result[key] = value
        return result

    async def _render_inline_form(self, query: Any) -> None:
        text = str(query.query or "")
        if not text.startswith("hotaru-form:") or self._inline_forms is None:
            return
        nonce = text.split(":", 1)[1]
        form = self._inline_forms.get(nonce)
        if form is None:
            await query.answer(results=[], cache_time=0, is_personal=True)
            return
        body, buttons, rich = form
        kbd_rows = buttons
        photo_url = (self._form_media or {}).get(nonce)
        if isinstance(photo_url, str) and photo_url.startswith("https://"):
            photo_result: dict[str, Any] = {
                "type": "photo",
                "id": "hotaru-form",
                "photo_url": photo_url,
                "thumbnail_url": photo_url,
                "caption": body,
                "parse_mode": "HTML",
                "reply_markup": {"inline_keyboard": kbd_rows},
            }
            if rich:
                photo_result["input_message_content"] = {"rich_message": rich if isinstance(rich, dict) else {"_": "inputRichMessageHTML", **to_rich(body)}}
            try:
                await answer_tl(query, results=[photo_result], cache_time=0, is_personal=True)
                return
            except Exception as exc:
                log.error("inline form photo render failed: %s: %s", type(exc).__name__, exc)
        result = InlineObj.article("hotaru-form", self.t("inline.form"), body, parse_mode="HTML", kbd={"inline_keyboard": kbd_rows})
        if rich:
            result["input_message_content"] = {"rich_message": rich if isinstance(rich, dict) else {"_": "inputRichMessageHTML", **to_rich(body)}}
        await answer_tl(query, results=[result], cache_time=0, is_personal=True)

    async def _on_inline_callback(self, callback: Any) -> Any:
        if callback_data(callback).startswith(KERNEL_PREFIX):
            return None
        if self.security is None or self.callbacks is None:
            return None
        sender_id = getattr(callback, "from_id", None)
        if not isinstance(sender_id, int) or sender_id <= 0:
            user: Any = getattr(callback, "from_user", None) or getattr(callback, "sender", None)
            if isinstance(user, dict):
                sender_id = cast('dict[str, Any]', user).get("id")
            elif user is not None and hasattr(user, "id") and isinstance(getattr(user, "id", None), int):
                sender_id = getattr(user, "id", None)
        if isinstance(sender_id, int) and sender_id > 0:
            setattr(callback, "from_id", sender_id)
        try:
            callback._hotaru_runtime = self
        except Exception:
            pass
        log.info(
            "runtime inline callback data=%r inline_id=%s msg_id=%s from=%s",
            getattr(callback, "data", None),
            str(getattr(callback, "inline_message_id", None))[:120],
            str(getattr(callback, "msg_id", None))[:120],
            getattr(callback, "from_id", None),
        )
        if self.screens is not None and self.screens.owns(getattr(callback, "data", None)):
            try:
                return await self.screens.dispatch_transport(callback)
            except Exception as exc:
                log.error("screen dispatch failed: %s: %s\n%s", type(exc).__name__, exc, traceback.format_exc())
                try:
                    await callback.answer(self.t("runtime.callback_failed"), alert=True)
                except Exception as inner:
                    log.error("screen failure notify failed: %s: %s", type(inner).__name__, inner)
                return None
        try:
            return await self.callbacks.dispatch(callback)
        except CallbackDenied as exc:
            if self.observatory is not None:
                self.observatory.emit("inline", "callback_error", error=type(exc).__name__, detail=str(exc)[:240], tb=traceback.format_exc()[-4000:])
            return None
        except Exception as exc:
            try:
                await callback.answer(self.t('runtime.callback_failed'), alert=True)
            except Exception as inner:
                log.error("inline callback failure notify failed: %s: %s", type(inner).__name__, inner)
            if self.observatory is not None:
                self.observatory.emit(
                    "inline",
                    "callback_error",
                    error=exc,
                    detail=str(exc)[:240],
                    tb=traceback.format_exc()[-4000:],
                    src=str(getattr(callback, "src", None)),
                    chat_id=getattr(callback, "chat_id", None),
                    msg_id=str(getattr(callback, "msg_id", None))[:200],
                    msg_id_type=type(getattr(callback, "msg_id", None)).__name__,
                    inline_id=str(getattr(callback, "inline_message_id", None))[:200],
                    update_type=str(getattr(callback, "update_type", None)),
                    from_id=getattr(callback, "from_id", None),
                )
            return None

    def find_module(self, query: str, *, exact: bool = False) -> str | None:
        query = str(query or "").strip().casefold()
        if not query:
            return None
        all_ids: set[str] = set()
        if self.modules is not None:
            all_ids.update(item.loaded.manifest.module_id for item in self.modules.items())
        if self.state is not None:
            all_ids.update(self.state.module_ids())
        for d in (self.constellations_dir, self.relay_dir):
            if d.is_dir():
                for f in d.glob("*.hmod"):
                    all_ids.add(f.stem.casefold())
        if query in all_ids:
            return query
        if exact:
            return None
        for cand in sorted(all_ids):
            if cand.startswith(query):
                return cand
        for cand in sorted(all_ids):
            if query in cand:
                return cand
        import difflib
        matches = difflib.get_close_matches(query, list(all_ids), n=1, cutoff=0.5)
        return matches[0] if matches else None

    def _command_ver(self, invocation: Any) -> str:
        from .update import current_commit

        try:
            import goygram
            goygram_version = goygram.__version__
        except Exception:
            goygram_version = self.t("common.unknown")
        return f"Hotaru @{current_commit()} · goygram {goygram_version}"

    def _command_st(self, invocation: Any) -> str:
        status = self.status()
        flags = ", ".join(
            f"{self.t('runtime.service.' + key)}: "
            + (self.t("common.yes" if value else "common.no") if isinstance(value, bool) else self.t("runtime.health_" + value))
            for key, value in status.items()
        )
        lines = [self.t('runtime.health', status=self.t("runtime.health_ready" if self.health() else "runtime.health_degraded")), flags]
        if self.supervisor is not None:
            state = self.supervisor.state
            lines.append(self.t('runtime.connection', status=self.t("runtime.health_" + state.health.value, state.health.value), count=state.reconnects, mt=self.t("common.yes" if state.mt_ready else "common.no"), bot=self.t("common.yes" if state.bot_ready else "common.no")))
            if state.last_error:
                lines.append(self.t('runtime.last_error', error=state.last_error))
        if self.kernel is not None:
            lines.append(self.t('runtime.running_commands', count=self.kernel.running()))
        if self.inline is not None and self.inline.info is not None:
            inline_task = cast(asyncio.Task[Any] | None, getattr(self.inline, "_task"))
            running = inline_task is not None and not inline_task.done()
            lines.append(self.t("runtime.bot_status", name=self.inline.info.username, status=self.t("kernel.accounts.status.running" if running else "kernel.accounts.status.stopped")))
        return "\n".join(lines)

    def _command_ls(self, invocation: Any) -> str:
        if self.modules is None:
            return self.t('runtime.modules_unavailable')
        items = self.modules.items()
        if not items:
            return self.t('runtime.modules_empty')
        return self.t('runtime.modules') + "\n".join(sorted(item.loaded.manifest.module_id for item in items))

    def _module_detail_text(self, module_id: str) -> str:
        if self.modules is None:
            return self.t('runtime.module_unavailable')
        active = self.modules.get(module_id)
        if active is None:
            return self.t('runtime.module_missing', module_id=module_id)
        manifest = active.loaded.manifest
        language = self.language()
        localized = manifest.localized(language, manifest.description)
        description = localized.get("description", manifest.description)
        commands = ", ".join(
            f"{command}: {manifest.command_details(command, language).get('description', '')}".rstrip(": ")
            for command in manifest.commands
        ) or self.t("common.none")
        capabilities = ", ".join(
            self.t(f"kernel.capabilities.{item}", item) for item in manifest.capabilities
        ) if manifest.capabilities else self.t("common.none")
        return self.t('runtime.module_info', module=manifest.module_id, version=manifest.version, commands=commands, capabilities=capabilities, description=description)

    def _command_mi(self, invocation: Any) -> str:
        if len(invocation.args) != 1:
            return self.t('runtime.usage_mi', prefix=self.config.prefix)
        module_id = self.find_module(str(invocation.args[0])) or str(invocation.args[0]).casefold()
        return self._module_detail_text(module_id)

    async def _command_hlp(self, invocation: Any) -> tuple[str, list[dict[str, str]]] | str:
        page = 0
        if invocation.args:
            if len(invocation.args) != 1:
                return self.t('runtime.usage_help', prefix=self.config.prefix)
            if not invocation.args[0].isdigit():
                return self._command_mi(invocation)
            page = int(invocation.args[0])
        return self._help_render(page, invocation.chat_id, invocation.message_id)

    def _help_render(self, page: int, chat_id: int | str | None, message_id: int) -> tuple[str, list[dict[str, str]]] | str:
        if self.kernel is None or self.callbacks is None or page < 0:
            return self.t('runtime.help_unavailable')
        names = sorted(self.kernel.registry.names())
        entries: list[str] = []
        entry_ids: list[str | None] = []
        if self.modules is not None:
            active = {item.loaded.manifest.module_id: item.loaded.manifest.version for item in self.modules.items()}
            for module_id in sorted(active):
                entries.append(f"{module_id} v{active[module_id]}")
                entry_ids.append(module_id)
        if not entries:
            entries = [f"{self.config.prefix}{name}" for name in names]
            entry_ids = [None] * len(entries)
        page_size = 24
        start = page * page_size
        if start >= len(entries) and entries:
            return self.t('runtime.page_unavailable')
        current = entries[start : start + page_size]
        text = self.t('runtime.catalog') + (", ".join(current) or self.t("common.none"))
        if self.kernel.owner_id is None or chat_id is None:
            return text
        buttons: list[dict[str, str]] = []
        for module_id in entry_ids[start : start + page_size]:
            if module_id is None:
                continue
            handle = self.callbacks.store.issue(
                CallbackBinding(self.kernel.owner_id, chat_id, message_id),
                {"action": "module_detail", "payload": module_id},
            )
            buttons.append({"text": module_id, "callback_data": handle})
        if start + page_size < len(entries):
            handle = self.callbacks.store.issue(
                CallbackBinding(self.kernel.owner_id, chat_id, message_id),
                {"action": "help_page", "payload": page + 1},
            )
            buttons.append({"text": self.t('runtime.next'), "callback_data": handle})
        return text, buttons

    async def _command_bot(self, invocation: Any) -> str:
        if self.inline is None:
            return self.t('runtime.bot_unavailable')
        info = self.inline.info
        if info is None:
            try:
                info = await self.inline.ensure_bot()
            except Exception as exc:
                return self.t('runtime.bot_failed', error=type(exc).__name__)
        inline_task = cast(asyncio.Task[Any] | None, getattr(self.inline, "_task"))
        if inline_task is None or inline_task.done():
            await self.inline.start()
        inline_task = cast(asyncio.Task[Any] | None, getattr(self.inline, "_task"))
        running = inline_task is not None and not inline_task.done()
        return self.t("runtime.bot_status", name=info.username, status=self.t("kernel.accounts.status.running" if running else "kernel.accounts.status.starting"))

    @property
    def constellations_dir(self) -> Path:
        root = Path(__file__).resolve().parent
        bundled = root / "constellations"
        return bundled if bundled.is_dir() else root.parent / "constellations"

    @property
    def lexicon_dir(self) -> Path:
        root = Path(__file__).resolve().parent
        bundled = root / "lexicon"
        return bundled if bundled.is_dir() else root.parent / "lexicon"

    def language(self) -> str:
        if self.state is None:
            return "ru"
        value = self.state.get_setting("language", "ru")
        if not isinstance(value, str):
            return "ru"
        val = value.casefold().strip()
        if self.lexicon is not None and self.lexicon.is_valid_language(val):
            return val
        return val if val in SUPPORTED_LANGUAGES else "ru"

    async def is_premium(self, refresh: bool = False) -> bool:
        async with self._premium_lock:
            return await self._refresh_premium(refresh)

    async def _refresh_premium(self, refresh: bool) -> bool:
        if not refresh and self._premium_cache is not None and (time.time() - getattr(self, "_premium_checked_at", 0.0)) < 60.0:
            return bool(self._premium_cache)
        app = self.app
        if app is None or getattr(app, "mt", None) is None:
            return bool(self._premium_cache)
        try:
            with trusted_scope():
                result = await app.mt_users_get_users(id=[{"_": "inputUserSelf"}])
            body: Any = cast('dict[str, Any]', result).get("result", result) if isinstance(result, dict) else result
            if isinstance(body, dict):
                body_data = cast('dict[str, Any]', body)
                users: Any = body_data.get("users") or body_data.get("result") or []
            else:
                users = body
            first: Any = cast('list[Any]', users)[0] if isinstance(users, list) and users else None
            first_data = cast('dict[str, Any]', first) if isinstance(first, dict) else cast('dict[str, Any]', body) if isinstance(body, dict) else {}
            self._premium_cache = bool(first_data.get("premium") or first_data.get("is_premium"))
            self._premium_checked_at = time.time()
            if first_data:
                me_dict = getattr(app, "_me_cache", None)
                if isinstance(me_dict, dict):
                    for k, v in first_data.items():
                        me_dict[k] = v
                session = getattr(app, "session", None)
                if session is not None and isinstance(getattr(session, "data", None), dict):
                    user_dict = session.data.get("user")
                    if isinstance(user_dict, dict):
                        for k, v in first_data.items():
                            user_dict[k] = v
        except Exception:
            log.error("premium check failed", exc_info=True)
            return self._premium_cache if self._premium_cache is not None else False
        return bool(self._premium_cache)

    def set_language(self, language: str) -> str:
        if self.lexicon is None:
            self.lexicon = Lexicon(self.lexicon_dir)
        normalized = self.lexicon.validate_language(language)
        if self.state is None:
            raise RuntimeError("state is unavailable")
        self.state.set_setting("language", normalized)
        return normalized

    def translator(self, language: str | None = None) -> Translator:
        if self.lexicon is None:
            self.lexicon = Lexicon(self.lexicon_dir)
        return Translator(self.lexicon, language or self.language())

    def t(self, key: str, /, default: str | None = None, *, locale: str | None = None, **params: Any) -> str:
        return self.translator(locale).t(key, default, **params)

    @property
    def relay_dir(self) -> Path:
        directory = self.config.state_path.parent / "relay"
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def stage_module_url(self, source: str, destination: str | Path | None = None) -> Any:
        if self.stager is None:
            raise RuntimeError("build the runtime before staging modules")
        target = Path(destination) if destination is not None else self.relay_dir
        with trusted_scope():
            return self.stager.stage_url(source, target)

    async def _download_module_message(self, message: Any, destination: Path) -> None:
        if callable(message):
            message = None
        source = message if message is not None and hasattr(message, "get") else None
        if source is not None and not (source.get("document") or source.get("media")):
            candidate = source.get("reply_to_message") or source.get("reply")
            source = candidate if candidate is not None and hasattr(candidate, "get") and (candidate.get("document") or candidate.get("media")) else None
        if (source is None or not hasattr(source, "get")) and message is not None:
            if hasattr(message, "get_reply"):
                try:
                    rep_obj = await message.get_reply()
                    if rep_obj is not None:
                        source = rep_obj.raw if hasattr(rep_obj, "raw") else rep_obj
                except Exception:
                    pass
            if source is None or not hasattr(source, "get"):
                from hotaru.response import reply_message_id
                reply_id = reply_message_id(message)
                if isinstance(reply_id, int) and getattr(message, "src", None) != "bot":
                    peer = getattr(message, "chat_id", None) or (message.get("chat_id") if hasattr(message, "get") else None)
                    if peer is not None and self.app is not None and hasattr(self.app, "get_msg"):
                        with trusted_scope():
                            try:
                                source = await self.app.get_msg(peer, reply_id)
                            except Exception as exc:
                                log.debug("download message get_msg failed: %s", exc)
                    if source is None or not hasattr(source, "get"):
                        cap_host = getattr(self, "cap_host", None)
                        if cap_host is not None:
                            with trusted_scope():
                                source = await cap_host.call("loader", "fetch", {"op": "message", "peer": peer, "id": reply_id})
        if source is None or not hasattr(source, "get"):
            raise ValueError(self.t('runtime.file_missing'))
        media = source.get("document") if isinstance(source.get("document"), dict) else source.get("media")
        if media is None and isinstance(source.get("media"), dict):
            media = source["media"].get("document")
        if not isinstance(media, dict):
            raise ValueError(self.t('runtime.file_document'))
        from relay.files import take
        app = self.app
        if getattr(source, "src", None) == "bot":
            app = getattr(message, "app", None) or (getattr(self.inline, "bot_app", None) if self.inline is not None else None) or self.app
        with trusted_scope():
            await take(app, media, str(destination))

    async def load_module(self, source: str | Path | bytes, *, consent_screen: Any = None, caller_id: str | None = None, expected_id: str | None = None) -> tuple[Any, str]:
        candidate = await self.prepare_module(source, expected_id)
        unloading = self._unload_tasks.get(candidate.manifest.module_id)
        if unloading is not None:
            await asyncio.shield(unloading)
        task = asyncio.create_task(self._load_candidate(candidate, caller_id=caller_id))
        task.add_done_callback(lambda done: done.cancelled() or done.exception())
        return await asyncio.shield(task)

    async def prepare_module(self, source: str | Path | bytes, expected_id: str | None = None) -> Any:
        if self.stager is None or self.state is None:
            raise RuntimeError(self.t('runtime.not_ready'))
        with trusted_scope(), tempfile.TemporaryDirectory(prefix=".hotaru-candidate-") as candidate_dir:
            if isinstance(source, bytes):
                package = Path(candidate_dir) / "download.hmod"
                await asyncio.to_thread(package.write_bytes, source)
                source = package
            if isinstance(source, str) and source.startswith(("https://", "http://")):
                from .modules import fetch_url_content
                download = Path(candidate_dir) / "download.hmod"
                fetch = bind_download(fetch_url_content, source, max_bytes=self.stager.loader.max_bytes, package_path=download)
                data = await asyncio.get_running_loop().run_in_executor(_downloads, contextvars.copy_context().run, fetch)
                source = download if download.exists() else data.decode("utf-8")
                if isinstance(source, str) and not is_document(source) and not source.lstrip().startswith("HOTARU") and "\n" not in source:
                    raise ValueError("Invalid module source")
            if isinstance(source, str) and self.microkernel is not None:
                if is_document(source) or ("\n" in source and not source.lstrip().startswith("HOTARU") and foreign(source)):
                    source = await convert_async(self.microkernel.graph, source)
            if isinstance(source, str) and ("\n" in source or source.lstrip().startswith("HOTARU")):
                candidate = await asyncio.to_thread(self.stager.stage_text, source, candidate_dir)
            else:
                candidate = await asyncio.to_thread(self.stager.loader.load, source)
        if expected_id is not None and candidate.manifest.module_id != expected_id:
            raise ValueError("Module identity mismatch")
        return candidate

    def _hold_package(self, candidate: Any) -> None:
        requests = self._sdk_requests
        for handle, old in list(requests.items()):
            if old.manifest.module_id == candidate.manifest.module_id:
                requests.pop(handle, None)
        if len(requests) >= 4:
            raise ValueError("Too many pending SDK packages")
        requests[candidate.source] = candidate
        asyncio.get_running_loop().call_later(300, requests.pop, candidate.source, None)

    async def _load_candidate(self, candidate: Any, caller_id: str | None = None, *, approved: bool = False) -> tuple[Any, str]:
        module_id = candidate.manifest.module_id
        with trusted_scope():
            async with self._module_locks.setdefault(module_id, asyncio.Lock()):
                if self.stager is None or self.state is None:
                    raise RuntimeError(self.t('runtime.not_ready'))
                unloading = self._unload_tasks.get(module_id)
                if unloading is not None and unloading.done():
                    self._unload_tasks.pop(module_id, None)
                if self._is_kernel_module(module_id):
                    raise PermissionError(self.t("runtime.protected", module_id=module_id))
                caps = list(candidate.manifest.capabilities)
                if not approved and any(r.module_id == module_id or module_id in r.members for r in self._module_reviews.values()):
                    raise PermissionError("Module review already in progress")
                is_consented = self._caps_consented(module_id, candidate.manifest, candidate.digest)
                if candidate.bundle and not (is_consented or approved):
                    self._hold_package(candidate)
                    return candidate, "confirm"
                if not is_consented and not approved:
                    return candidate, "confirm"
                if caller_id == module_id and caller_id != "catalyst":
                    return candidate, "deferred"
                old_path = self.relay_dir / f"{module_id}.hmod"
                active = self.modules.get(module_id) if self.modules is not None else None
                old_loaded = active.loaded if active else await asyncio.to_thread(self.stager.loader.load, old_path) if old_path.is_file() else None
                previous = self.state.namespace(module_id).all()
                if candidate.bundle and self.microkernel is not None:
                    self.microkernel.graph.bind(candidate.manifest.extensions)
                loaded = await asyncio.to_thread(self.stager.commit, candidate, self.relay_dir)
                self._mark_caps_consent(module_id, caps, candidate.digest)
                if active is not None:
                    result = await self._reload_module(SimpleNamespace(args=(module_id,)), previous_state=previous)
                    if result == self.t("runtime.reloaded", module_id=module_id):
                        return loaded, "updated"
                    return loaded, result
                try:
                    await self.activate_module(str(loaded.path))
                except Exception as exc:
                    if old_loaded is not None:
                        await asyncio.to_thread(self.stager.commit, old_loaded, self.relay_dir)
                    else:
                        loaded.path.unlink(missing_ok=True)
                    self.state.delete_module(module_id)
                    namespace = self.state.namespace(module_id)
                    for key, value in previous.items():
                        namespace.set(key, value)
                    if self.observatory is not None:
                        self.observatory.emit("modules", "load_error", module=module_id, error=type(exc).__name__, detail=str(exc)[:240])
                    return loaded, self.t('runtime.load_failed', error=type(exc).__name__)
                if self.observatory is not None:
                    self.observatory.emit("modules", "loaded", module=module_id, version=loaded.manifest.version)
                return loaded, "loaded"

    def purge_module_data(self, module_id: str) -> None:
        module_id = module_id.casefold()
        if self.screens is not None:
            self.screens.drop_module(module_id)
        if self.state is not None:
            self.state.namespace(module_id)
            self.state.delete_module(module_id)
            workspace = self.state.path.parent / "workspaces" / module_id
            if workspace.is_dir():
                import shutil
                shutil.rmtree(workspace, ignore_errors=True)

    async def unload_module(self, module_id: str, *, purge: bool = False) -> str | None:
        if self.modules is None or self.state is None:
            raise RuntimeError(self.t('runtime.not_ready'))
        if type(purge) is not bool:
            raise ValueError("purge must be a boolean")
        module_id = module_id.casefold()
        if self._is_kernel_module(module_id):
            return self.t('runtime.protected', module_id=module_id)
        task = self._unload_tasks.get(module_id)
        if task is None:
            caller = asyncio.current_task()
            task = asyncio.create_task(self._unload_module(module_id, purge=purge, caller=caller))
            self._unload_tasks[module_id] = task
            task.add_done_callback(lambda done: done.cancelled() or done.exception())
        result = await asyncio.shield(task)
        if result is None and purge:
            async with self._module_locks.setdefault(module_id, asyncio.Lock()):
                if self._unload_tasks.get(module_id) is not task:
                    raise RuntimeError("module changed during unload")
                with trusted_scope():
                    self.purge_module_data(module_id)
        if result is not None:
            self._unload_tasks.pop(module_id, None)
        return result

    async def _unload_module(self, module_id: str, *, purge: bool = False, caller: asyncio.Task[Any] | None = None) -> str | None:
        async with self._module_locks.setdefault(module_id, asyncio.Lock()):
            if self.modules is None or self.state is None:
                raise RuntimeError(self.t('runtime.not_ready'))
            with trusted_scope():
                module_id = module_id.casefold()
                if self._is_kernel_module(module_id):
                    return self.t('runtime.protected', module_id=module_id)
                active = self.modules.get(module_id)
                self.state.namespace(module_id)
                source_path = active.loaded.path if active is not None else self.relay_dir / f"{module_id}.hmod"
                if not source_path.is_file() and active is None:
                    return self.t('runtime.module_missing', module_id=module_id)
                try:
                    if source_path.is_file():
                        self._backup_before_activation(source_path)
                    if active is not None:
                        await self.deactivate_module(module_id, caller=caller)
                    source_path.unlink(missing_ok=True)
                except Exception as exc:
                    if active is not None and self.modules.get(module_id) is None and source_path.is_file():
                        try:
                            await self.activate_module(str(source_path))
                        except Exception as inner:
                            log.error("module restore after unload failed for %s: %s: %s", module_id, type(inner).__name__, inner)
                    if self.observatory is not None:
                        self.observatory.emit("modules", "unload_error", module=module_id, error=type(exc).__name__, detail=str(exc)[:240])
                    return self.t('runtime.unload_failed', error=type(exc).__name__)
                if purge:
                    self.purge_module_data(module_id)
                if self.observatory is not None:
                    self.observatory.emit("modules", "unloaded", module=module_id, purged=purge)
                return None

    async def reset_module_database(self, module_id: str) -> str:
        if self.state is None or self.modules is None:
            raise RuntimeError(self.t('runtime.not_ready'))
        with trusted_scope():
            module_id = module_id.casefold()
            active = self.modules.get(module_id)
            relay_path = self.relay_dir / f"{module_id}.hmod"
            const_path = self.constellations_dir / f"{module_id}.hmod"
            has_file = relay_path.is_file() or const_path.is_file() or (active is not None and active.loaded.path.is_file())
            has_state = module_id in self.state.module_ids()
            if active is None and not has_file and not has_state:
                return self.t('runtime.module_missing', module_id=module_id)

            namespace = self.state.namespace(module_id)
            source_path = active.loaded.path if active is not None else None
            if source_path is not None and not source_path.is_file():
                return self.t('runtime.reset_failed', error="FileNotFoundError")
            previous = namespace.all()
            try:
                if active is not None:
                    await self.deactivate_module(module_id)
                with self.state.connection:
                    self.state.connection.execute(
                        "DELETE FROM module_state WHERE module_id = ? AND key NOT IN (?, ?, ?)",
                        (module_id, "caps-consent", "sourcepath", "moduleversion"),
                    )
                if source_path is not None:
                    await self.activate_module(str(source_path))
            except Exception as exc:
                if self.modules.get(module_id) is None:
                    with self.state.connection:
                        self.state.connection.execute("DELETE FROM module_state WHERE module_id = ?", (module_id,))
                    for key, value in previous.items():
                        namespace.set(key, value)
                    if source_path is not None:
                        try:
                            await self.activate_module(str(source_path))
                        except Exception as rollback_exc:
                            if self.observatory is not None:
                                self.observatory.emit("modules", "reset_rollback_error", module=module_id, error=type(rollback_exc).__name__)
                if self.observatory is not None:
                    self.observatory.emit("modules", "reset_reload_error", module=module_id, error=exc)
                return self.t('runtime.reset_failed', error=type(exc).__name__)

            if self.observatory is not None:
                self.observatory.emit("modules", "database_reset", module=module_id)
            return self.t('runtime.reset', module_id=module_id)

    async def _command_rs(self, invocation: Any) -> str:
        if self.modules is None or self.state is None:
            return self.t('runtime.not_ready')
        if len(invocation.args) != 1:
            return self.t('runtime.usage_reset', prefix=self.config.prefix)
        module_id = self.find_module(str(invocation.args[0]), exact=True) or str(invocation.args[0]).casefold()
        return await self.reset_module_database(module_id)

    async def _command_rl(self, invocation: Any, *, source: str | None = None) -> Any:
        if not invocation.args:
            return self.t('runtime.usage_reload', prefix=self.config.prefix)
        module_id = self.find_module(str(invocation.args[0])) or str(invocation.args[0]).casefold()
        async with self._module_locks.setdefault(module_id, asyncio.Lock()):
            return await self._reload_module(invocation, source=source)

    async def _reload_module(self, invocation: Any, *, source: str | None = None, previous_state: dict[str, Any] | None = None) -> Any:
        if len(invocation.args) not in (1, 2) or self.modules is None:
            return self.t('runtime.usage_reload', prefix=self.config.prefix)
        force = len(invocation.args) == 2 and invocation.args[1].casefold() == "force"
        if len(invocation.args) == 2 and not force:
            return self.t('runtime.usage_reload', prefix=self.config.prefix)
        with trusted_scope():
            module_id = self.find_module(str(invocation.args[0])) or str(invocation.args[0]).casefold()
            active = self.modules.get(module_id)
            if active is None:
                return self.t('runtime.module_missing', module_id=module_id)
            old_path = active.loaded.path
            old_source = active.loaded.source
            is_kernel = self._is_kernel_path(old_path)
            candidate = self.relay_dir / f"{module_id}.hmod"
            reload_path = candidate if not is_kernel and candidate.is_file() else old_path
            if reload_path == candidate:
                candidate_loaded = await asyncio.to_thread(self.modules.loader.load, candidate)
                if candidate_loaded.manifest.module_id != module_id:
                    return self.t('runtime.id_mismatch', module_id=module_id)
                if not self._caps_consented(module_id, candidate_loaded.manifest, candidate_loaded.digest):
                    if candidate_loaded.bundle:
                        self._hold_package(candidate_loaded)
                    return await self._render_caps_screen(
                        module_id, candidate_loaded.manifest, candidate_loaded.source,
                        getattr(invocation, "chat_id", None), getattr(invocation, "message_id", 0),
                    )
            await self.deactivate_module(module_id)
            try:
                if source is not None and self.stager is not None:
                    reload_path = self.stager.stage_text(source, self.relay_dir).path
                await self.activate_module(str(reload_path))
            except Exception as exc:
                if self.observatory is not None:
                    self.observatory.emit("modules", "update_error", module=module_id, error=exc)
                try:
                    if self.stager is None:
                        raise RuntimeError("module stager is unavailable")
                    if is_kernel:
                        import tempfile
                        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=old_path.parent, delete=False) as rollback:
                            rollback.write(old_source)
                        try:
                            os.replace(rollback.name, old_path)
                        finally:
                            Path(rollback.name).unlink(missing_ok=True)
                    else:
                        await asyncio.to_thread(self.stager.commit, active.loaded, old_path.parent)
                        if previous_state is not None and self.state is not None:
                            self.state.delete_module(module_id)
                            namespace = self.state.namespace(module_id)
                            for key, value in previous_state.items():
                                namespace.set(key, value)
                    await self.modules.activate_source(old_path, self.kernel, sandbox=self.sandbox, is_kernel=is_kernel)
                except Exception:
                    return self.t('runtime.rollback_failed', error=type(exc).__name__)
                if self.observatory is not None:
                    self.observatory.emit("modules", "rollback_restored", module=module_id, version=active.loaded.manifest.version)
                return self.t('runtime.rolled_back', error=type(exc).__name__)
            if self.observatory is not None:
                current = self.modules.get(module_id)
                version = current.loaded.manifest.version if current is not None else ""
                self.observatory.emit("modules", "update_applied", module=module_id, version=version)
            return self.t('runtime.reloaded', module_id=module_id)

    async def _command_ex(self, invocation: Any, ctx: Any = None) -> Any:
        if len(invocation.args) != 1 or self.modules is None:
            return self.t('runtime.usage_export', prefix=self.config.prefix)
        with trusted_scope():
            module_id = self.find_module(str(invocation.args[0])) or str(invocation.args[0]).casefold()
            active = self.modules.get(module_id)
            target_path: Path | None = None
            source_bytes: bytes | None = None
            version = "1.0.0"
            if active is not None:
                version = active.loaded.manifest.version
                if active.loaded.bundle is not None:
                    target_path = active.loaded.bundle.archive
                elif active.loaded.path.is_file():
                    target_path = active.loaded.path
                elif active.loaded.source:
                    source_bytes = str(active.loaded.source).encode("utf-8")
            if target_path is None and source_bytes is None:
                for d in (self.constellations_dir, self.relay_dir):
                    cand = d / f"{module_id}.hmod"
                    if cand.is_file():
                        target_path = cand
                        break
            if target_path is None and source_bytes is None:
                return self.t('runtime.module_missing', module_id=module_id)
            file_name = f"{module_id}.hmod"
            if active is not None and not getattr(active.loaded, "bundle", None) and active.loaded.manifest.source_format:
                target_path = None
                source_bytes = active.loaded.manifest.original_source.encode("utf-8")
                file_name = module_id + active.loaded.manifest.source_suffix
            caption = self.t('runtime.export_caption', module=module_id, version=version)
            import tempfile
            temp_path: str | None = None
            if target_path is not None:
                file_payload: Any = str(target_path)
            else:
                fd, temp_path = tempfile.mkstemp(prefix=f"hotaru-ex-{module_id}-", suffix=".hmod")
                os.close(fd)
                with open(temp_path, "wb") as f:
                    f.write(source_bytes or b"")
                file_payload = temp_path
            try:
                if ctx is not None and hasattr(ctx, "respond_file"):
                    await ctx.respond_file(file_payload, caption=caption, file_name=file_name, mime_type="application/zstd" if active and getattr(active.loaded, "bundle", None) else "text/plain")
                    return None
                if ctx is not None and hasattr(ctx, "send_file"):
                    await ctx.send_file(file_payload, file_name=file_name, caption=caption, output="auto")
                    return None
            finally:
                if temp_path is not None:
                    try:
                        os.unlink(temp_path)
                    except OSError:
                        pass
            return self.t('runtime.exported', file_name=file_name)


    def _approved_caps(self, module_id: str, digest: str | None = None) -> set[str]:
        if self.state is None or module_id not in self.state.module_ids():
            return set()
        namespace = self.state.namespace(module_id)
        consent: object = namespace.get("caps-consent")
        if isinstance(consent, list) and digest is None:
            return {value for value in cast("list[object]", consent) if isinstance(value, str)}
        if not isinstance(consent, dict):
            return set()
        consent_map = cast("dict[str, object]", consent)
        stored_digest = consent_map.get("digest")
        caps_value = consent_map.get("capabilities")
        if not isinstance(stored_digest, str) or not isinstance(caps_value, list):
            return set()
        if digest is not None and stored_digest != digest:
            return set()
        values = cast("list[object]", caps_value)
        return {value for value in values if isinstance(value, str)}

    def _caps_consented(self, module_id: str, manifest: Any, digest: str) -> bool:
        if manifest.module_id != module_id:
            return False
        if getattr(manifest, "sdk", False):
            if self.state is None:
                return False
            record = self.state.namespace(module_id).get("caps-consent")
            return isinstance(record, dict) and cast(dict[str, Any], record).get("digest") == digest and set(manifest.capabilities).issubset(self._approved_caps(module_id, digest))
        if not manifest.capabilities:
            return True
        return set(manifest.capabilities).issubset(self._approved_caps(module_id, digest if "events" in manifest.capabilities else None))

    def _mark_caps_consent(self, module_id: str, capabilities: list[str], digest: str) -> None:
        if self.state is not None:
            approved = self._approved_caps(module_id) | set(capabilities)
            self.state.namespace(module_id).set("caps-consent", {"digest": digest, "capabilities": sorted(approved)})

    async def _render_caps_screen(self, module_id: str, manifest: Any, source: str, chat_id: int | str | None, message_id: int, *, caller_id: str | None = None, notice: str | None = None) -> tuple[str, list[list[dict[str, Any]]]] | str:
        capabilities = sorted(set(manifest.capabilities) - self._approved_caps(module_id))
        if "events" in manifest.capabilities:
            capabilities = sorted(set(capabilities) | {"events"})
        if source.startswith("sdk:"):
            candidate = self._sdk_requests.get(source)
            if candidate is None or candidate.manifest.module_id != module_id:
                raise ValueError("Expired SDK package")
            capabilities = sorted(candidate.manifest.capabilities)
            versions = ", ".join(row["requirement"] for row in candidate.bundle.lock["packages"])
            if len(versions) > 1800:
                versions = ", ".join(candidate.manifest.requires)
            if len(versions) > 2200:
                raise ValueError("Dependency list too long to confirm")
            notice = f"Hotaru SDK · TAR.ZST · {len(candidate.bundle.limits.files)} files · {candidate.bundle.limits.size:,} B\nSHA-256 {candidate.digest}\n{versions}"
        cap_icons = {
            "mt": '<tg-emoji emoji-id="5258152182150077732">⚡️</tg-emoji>',
            "files": '<tg-emoji emoji-id="5257969839313526622">📁</tg-emoji>',
            "net": '<tg-emoji emoji-id="5260512129240276089">🌐</tg-emoji>',
            "state": '<tg-emoji emoji-id="5258336354642697821">💾</tg-emoji>',
            "inline": '<tg-emoji emoji-id="5258093637450866522">🤖</tg-emoji>',
            "modules": '<tg-emoji emoji-id="5226513232549664618">🧩</tg-emoji>',
            "assets": '<tg-emoji emoji-id="5258514780469075716">📥</tg-emoji>',
            "shell": '<tg-emoji emoji-id="5289601856836745198">💻</tg-emoji>',
            "logs": '<tg-emoji emoji-id="5257965810634202885">📄</tg-emoji>',
            "fetch": '<tg-emoji emoji-id="5253959125838090076">👁</tg-emoji>',
            "forum": '<tg-emoji emoji-id="5260348422266822411">💬</tg-emoji>',
        }
        caps_blocks: list[str] = []
        for cap in capabilities:
            meta = CAP_PROVIDERS.get(cap)
            c_icon = cap_icons.get(cap, '<tg-emoji emoji-id="5258476306152038031">🔒</tg-emoji>')
            if meta is not None:
                title = self.t("kernel.capabilities." + cap, meta["title"])
                detail = self.t("kernel.capability_details." + cap, meta["detail"])
            else:
                title = cap
                detail = self.t("runtime.unknown_capability", "unknown capability (denied)")
            if cap == "events":
                channels = [f"{direction} {key}.{event}" for key, spec in manifest.extensions.items() for direction in ("publish", "subscribe") for event in spec.get(direction, [])]
                detail += " · " + ", ".join(channels)
            caps_blocks.append(f"{c_icon} <b>{html.escape(title)}</b> (<code>{html.escape(cap)}</code>)<br><i>{html.escape(detail)}</i>")
        caps_body = "<br><br>".join(caps_blocks) if caps_blocks else f"<i>{html.escape(self.t('common.none'))}</i>"
        req_title = "Запрашиваемые права:" if getattr(self.config, "language", "en") == "ru" else "Requested capabilities:"
        loader_row = f'<tr><td><tg-emoji emoji-id="5258514780469075716">📥</tg-emoji> <b>Loader:</b></td><td align="right"><code>{html.escape(caller_id)}</code></td></tr>' if caller_id and caller_id != "catalyst" else ""
        notice_block = f'<blockquote expandable><b>ℹ️ Notice:</b><br>{html.escape(notice)}</blockquote>\n' if notice else ""
        card = (
            f'<table bordered striped compact>'
            f'<tr><th colspan="2" align="center"><tg-emoji emoji-id="5258476306152038031">🛡</tg-emoji> <b>Capability Consent</b></th></tr>'
            f'<tr><td><tg-emoji emoji-id="5226513232549664618">🧩</tg-emoji> <b>Module:</b></td><td align="right"><code>{html.escape(module_id)} v{html.escape(str(manifest.version))}</code></td></tr>'
            f'{loader_row}'
            f'<tr><td><tg-emoji emoji-id="5258476306152038031">🔒</tg-emoji> <b>Permissions:</b></td><td align="right"><code>{len(capabilities)}</code></td></tr>'
            f'</table>\n'
            f'{notice_block}'
            f'<blockquote expandable><b>{req_title}</b><br>{caps_body}</blockquote>'
        )
        owner_id = getattr(getattr(self, "kernel", None), "owner_id", None)
        chat_id = chat_id or owner_id or "me"
        if self.screens is None or self.kernel is None or owner_id is None or chat_id is None:
            return f"{card}\n{self.t('runtime.caps_retry')}"
        return (
            card,
            [
                [
                    self.screens.kernel_button(self.t('common.confirm'), "caps_confirm", style="success", module=module_id, source=source),
                    self.screens.kernel_button(self.t('common.cancel'), "caps_cancel", style="danger", module=module_id, source=source if source.startswith("sdk:") else ""),
                ],
            ],
        )

    async def _caps_page(self, nav: Any) -> None:
        review = self._module_reviews.get(nav.arg("review"))
        page = nav.arg("page")
        owner = getattr(self.kernel, "owner_id", None)
        if (not owner or owner != nav.actor or self.screens is None or review is None or review.decision.done()
                or review.form is not nav.form or review.generation != nav.form.gen
                or type(page) is not int or not 0 <= page < len(review.pages)):
            await nav.answer(self.t("runtime.invalid_request"), alert=True)
            return
        await nav.answer()
        await self.screens.render(nav.form, review.pages[page])
        review.generation = nav.form.gen
        if self.sandbox is not None and review.request:
            self.sandbox.refresh_screen_call(review.request, nav.form.gen)

    async def _decide_review(self, nav: Any, approve: bool) -> None:
        review = self._module_reviews.get(nav.arg("review"))
        owner = getattr(self.kernel, "owner_id", None)
        if not owner or nav.actor != owner:
            raise PermissionError("Only the owner can review modules")
        if (review is None or review.form is not nav.form or review.generation != nav.form.gen
                or review.module_id != nav.arg("module") or review.decision.done()):
            await nav.answer(self.t("runtime.invalid_request"), alert=True)
            return
        review.decision.set_result(approve)
        await nav.answer(self.t("runtime.loading_module", module_id=review.module_id) if approve else self.t("runtime.cancelled"))

    async def _caps_cancel(self, nav: Any) -> object:
        if nav.arg("review"):
            return await self._decide_review(nav, False)
        owner_id = getattr(getattr(self, "kernel", None), "owner_id", None)
        if owner_id is not None and getattr(nav, "actor", None) != owner_id:
            raise PermissionError("only the human owner can cancel module consent")
        module_id = str(nav.arg("module", "")).casefold()
        self._sdk_requests.pop(nav.arg("source", ""), None)
        return Screen(self.t('runtime.module_cancelled', module_id=module_id), toast=self.t('runtime.cancelled'))

    async def _caps_confirm(self, nav: Any) -> object:
        if nav.arg("review"):
            return await self._decide_review(nav, True)
        if self.modules is None or self.state is None or self.stager is None:
            return self.t('runtime.invalid_request')
        owner_id = getattr(getattr(self, "kernel", None), "owner_id", None)
        if owner_id is not None and getattr(nav, "actor", None) != owner_id:
            raise PermissionError("only the human owner can confirm capabilities")
        module_id = str(nav.arg("module", "")).casefold()
        form_mod = getattr(getattr(nav, "form", None), "module", None)
        if form_mod not in ("catalyst", "kernel"):
            raise PermissionError("invalid consent form")
        source = nav.arg("source")
        if not isinstance(source, str):
            return Screen(self.t('runtime.module_missing', module_id=module_id), toast=self.t('runtime.source_missing'), alert=True)
        await nav.toast(self.t('runtime.loading_module', module_id=module_id))
        try:
            if source.startswith("sdk:"):
                candidate = self._sdk_requests.pop(source, None)
                if candidate is None or candidate.manifest.module_id != module_id:
                    raise ValueError("Expired SDK package")
                loaded, action = await self._load_candidate(candidate, approved=True)
            else:
                with trusted_scope(), tempfile.TemporaryDirectory(prefix=".hotaru-consent-") as candidate_dir:
                    candidate = self.stager.stage_text(source, candidate_dir)
                if candidate.manifest.module_id != module_id:
                    raise ValueError("module approval mismatch")
                caps = list(candidate.manifest.capabilities)
                self._mark_caps_consent(module_id, caps, candidate.digest)
                loaded, action = await self.load_module(candidate.source)
            if action not in {"loaded", "updated"}:
                raise RuntimeError(action)
        except Exception as exc:
            if self.observatory is not None:
                self.observatory.emit("modules", "activation_error", module=module_id, error=type(exc).__name__, detail=str(exc)[:240])
            return Screen(self.t('runtime.load_error', error=type(exc).__name__, detail=str(exc)[:120]))
        help_mod = self.modules.get("help")
        help_ctx: Any = getattr(help_mod, "context", None)
        ns: Any = getattr(help_ctx, "namespace", None)
        card_fn: Any = cast('dict[str, Any]', ns).get("_card") if isinstance(ns, dict) else None
        if card_fn is not None:
            factory = getattr(self, "context_factory", None)
            if factory is not None:
                ctx = factory.create("help", getattr(nav, "call", None))
                return card_fn(ctx, module_id, nav.actor, None)
        return Screen(self.t('runtime.loaded', module_id=module_id, version=loaded.manifest.version))

    def create_backup(self, *, scope: str = "all", custom_key: str | bytes | None = None) -> Path:
        if self.backups is None or self.state is None or self.modules is None:
            raise RuntimeError("backup services are not ready")
        scope_cf = scope.casefold()
        include_modules = scope_cf in ("all", "full", "modules", "module", "mods", "mod")
        include_state = scope_cf in ("all", "full", "state", "db", "database")
        module_paths = [active.loaded.path for active in self.modules.items()] if include_modules else []
        state_path = self.config.state_path if include_state else None
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        destination = self.config.state_path.parent / "backups" / f"{stamp}.hbk"
        with trusted_scope():
            result = self.backups.create(
                destination,
                state_path=state_path,
                module_paths=module_paths,
                metadata={"reason": "operator", "scope": scope_cf},
                key=custom_key,
            )
            removed = self.backups.prune(destination.parent, keep=self.config.backup_keep)
        if self.observatory is not None:
            total_files = len(module_paths) + (1 if include_state else 0)
            self.observatory.emit("backup", "created", files=total_files, removed=len(removed))
        return result

    async def _command_bk(self, invocation: Any) -> tuple[str, list[dict[str, str]]] | str:
        if not invocation.args:
            try:
                archive = self.create_backup()
            except Exception as exc:
                log.error("backup creation failed: %s: %s", type(exc).__name__, exc)
                return self.t('runtime.backup_failed', error=f"{type(exc).__name__}: {exc}")
            return self.t('runtime.backup_created', name=archive.name)
        action = invocation.args[0].casefold()
        if action == "list" and len(invocation.args) == 1:
            directory = self.config.state_path.parent / "backups"
            names = sorted(path.name for path in directory.glob("*.hbk") if path.is_file())
            return self.t('runtime.backups_empty') if not names else self.t('runtime.backups') + "\n".join(names)
        if action == "test" and len(invocation.args) == 2:
            if self.backups is None:
                return self.t('runtime.backup_unavailable')
            try:
                plan = self.backups.plan(invocation.args[1])
            except Exception as exc:
                log.error("backup inspection failed for %s: %s: %s", invocation.args[1], type(exc).__name__, exc)
                return self.t('runtime.backup_invalid', error=f"{type(exc).__name__}: {exc}")
            return self.t('runtime.backup_valid', count=len(plan.files))
        if action == "restore" and len(invocation.args) == 2 and self.callbacks is not None and self.kernel is not None and self.kernel.owner_id is not None:
            if self.backups is None:
                return self.t('runtime.backup_unavailable')
            try:
                self.backups.plan(invocation.args[1])
            except Exception as exc:
                log.error("backup restore plan failed for %s: %s: %s", invocation.args[1], type(exc).__name__, exc)
                return self.t('runtime.backup_invalid', error=f"{type(exc).__name__}: {exc}")
            handle = self.callbacks.store.issue(
                CallbackBinding(self.kernel.owner_id, invocation.chat_id, invocation.message_id),
                {"action": "restore_confirm", "payload": invocation.args[1]},
            )
            return (self.t('runtime.restore_confirm'), [{"text": self.t('common.confirm'), "callback_data": handle}])
        return self.t('runtime.usage_backup', prefix=self.config.prefix)

    async def _module_detail(self, callback: Any, payload: Any) -> object:
        if not isinstance(payload, str):
            await callback.respond(self.t('runtime.invalid_module'), alert=True)
            return None
        return await callback.edit(self._module_detail_text(payload))

    async def _help_page(self, callback: Any, payload: Any) -> object:
        if not isinstance(payload, int) or payload < 0:
            await callback.respond(self.t('runtime.invalid_page'), alert=True)
            return None
        result = self._help_render(payload, callback.chat_id, callback.msg_id)
        if isinstance(result, tuple):
            text, buttons = result
            return await callback.edit(text, kbd=buttons)
        return await callback.edit(result)

    async def _restore_confirm(self, callback: Any, payload: Any) -> object:
        if not isinstance(payload, str) or self.backups is None:
            await callback.respond(self.t('runtime.invalid_restore'), alert=True)
            return None
        try:
            plan = self.backups.plan(payload)
            await self.restore_filesystem(plan, self.relay_dir)
        except Exception as exc:
            log.error("restore failed for %s: %s: %s", payload, type(exc).__name__, exc)
            await callback.respond(self.t('runtime.restore_failed'), alert=True)
            return await callback.edit(self.t('runtime.restore_error', error=f"{type(exc).__name__}: {exc}"))
        await callback.respond(self.t('runtime.restore_done'), alert=True)
        return await callback.edit(self.t("runtime.restore_done"))

    def _event_error(self, error: Exception) -> None:
        if self.observatory is not None:
            self.observatory.emit("events", "handler_error", error=type(error).__name__, detail=str(error)[:240])
        else:
            log.error("event handler failed", exc_info=error)

    def register_callback(self, action: str, handler: Any) -> None:
        if self.callbacks is None:
            raise RuntimeError("build the runtime before registering callbacks")
        self.callbacks.register(action, handler)

    def register_command(self, name: str, handler: Handler, *, kernel: bool = False) -> None:
        if self.kernel is None:
            raise RuntimeError("build the runtime before registering commands")
        self.kernel.registry.register(name, handler, kernel=kernel)

    def register_module_command(self, module_id: str, name: str, handler: Handler) -> None:
        if self.kernel is None:
            raise RuntimeError("build the runtime before registering commands")
        self.kernel.register_module_command(module_id, name, handler)

    def _backup_before_activation(self, path: str | Path) -> Path:
        if self.backups is None or self.state is None or self.modules is None:
            raise RuntimeError("backup services are not ready")
        with trusted_scope():
            candidate = Path(path)
            self.modules.loader.load(candidate)
            module_paths = [active.loaded.path for active in self.modules.items()]
            if candidate not in module_paths:
                module_paths.append(candidate)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
            destination = self.config.state_path.parent / "backups" / f"{stamp}.hbk"
            result = self.backups.create(
                destination,
                state_path=self.config.state_path,
                module_paths=module_paths,
                metadata={"reason": "module_activation", "module": str(candidate.name)},
            )
            removed = self.backups.prune(destination.parent, keep=self.config.backup_keep)
            if self.observatory is not None:
                self.observatory.emit("backup", "created", files=len(module_paths) + 1, removed=len(removed))
            return result

    def stage_module(self, source: str | Path, destination: str | Path | None = None) -> Any:
        if self.stager is None:
            raise RuntimeError("build the runtime before staging modules")
        target = Path(destination) if destination is not None else self.relay_dir
        return self.stager.stage(source, target)

    def _is_kernel_path(self, path: str | Path) -> bool:
        root = self.constellations_dir.resolve()
        try:
            return Path(path).resolve().is_relative_to(root)
        except (OSError, ValueError):
            return False

    async def activate_module(self, path: str | Path, *, health: Any = None, backup: bool = True) -> Any:
        if self.modules is None or self.kernel is None:
            raise RuntimeError("build the runtime before activating modules")
        is_kernel = self._is_kernel_path(path)
        if not is_kernel and backup:
            self._backup_before_activation(path)
        result = await self.modules.activate_source(
            path, self.kernel, health=health, sandbox=self.sandbox, is_kernel=is_kernel,
        )
        module_id = result.loaded.manifest.module_id
        unloading = self._unload_tasks.get(module_id)
        if unloading is not None and unloading.done():
            self._unload_tasks.pop(module_id, None)
        namespace = self.state.namespace(module_id) if self.state is not None else None
        if namespace is not None:
            namespace.set("sourcepath", str(result.loaded.path))
            namespace.set("moduleversion", result.loaded.manifest.version)
            namespace.delete("lasterror")
        return result


    async def deactivate_module(self, module_id: str, *, caller: asyncio.Task[Any] | None = None) -> bool:
        if self.modules is None:
            raise RuntimeError("build the runtime before deactivating modules")
        if self.callbacks is not None:
            self.callbacks.unregister_module(module_id)
        try:
            return await self.modules.deactivate(module_id, caller=caller)
        finally:
            if self.callbacks is not None:
                self.callbacks.unregister_module(module_id)

    async def restore_backup(self, plan: Any, activate: Any, *, rollback: Any | None = None, timeout: float = 10.0) -> Any:
        if self.backups is None:
            raise RuntimeError("backup service is not ready")
        return await self.backups.restore(plan, activate, rollback=rollback, timeout=timeout)

    def _rebind_state(self) -> None:
        if self.state is None:
            return
        if self.kernel is not None and self.kernel.provenance is not None:
            if hasattr(self.kernel.provenance, "set_connection"):
                self.kernel.provenance.set_connection(self.state.connection)
            else:
                self.kernel.provenance.connection = self.state.connection

        from .access import AccessManager, AccessStore
        self.access = AccessManager(self.config.owner_id, AccessStore(self.state))
        if self.security is not None:
            self.security.set_access(self.access)
        if self.kernel is not None:
            self.kernel.access = self.access

        from .accounts import AccountManager
        self.account_manager = AccountManager.open(self.state, self.config.session_dir)
        self.account_manager.protect(self.state, self.config.owner_id)

        cb_secret = self.state.get_setting("callback_secret")
        if not isinstance(cb_secret, str) or not cb_secret:
            cb_secret = secrets.token_hex(32)
            self.state.set_setting("callback_secret", cb_secret)
        cb_key = derive_key(cb_secret)
        if self.callbacks is not None:
            self.callbacks.store = CallbackStore(secret=cb_key, store=self.state, max_items=self.callbacks.store.max_items)
        else:
            self.callbacks = CallbackRouter(CallbackStore(secret=cb_key, store=self.state), runtime=self)

        if self.screens is not None:
            self.screens.rebind_state(cb_secret)
            self.screens.runtime = self

        from .flood import FloodFallback
        responses = self.responses if self.responses is not None else ResponseService()
        responses.flood = FloodFallback(self)
        self.context_factory = ModuleContextFactory(self.state, responses, self)
        self.context_factory.cap_host = self.cap_host
        self.context_factory.callback_router = self.callbacks
        self.context_factory.inline_manager = self.inline
        self.context_factory.screens = self.screens
        if self.kernel is not None:
            self.kernel.context_factory = self.context_factory

        if self.kernel is not None:
            user_aliases = self.state.get_setting("user_aliases", {})
            if isinstance(user_aliases, dict) and hasattr(self.kernel, "registry"):
                for alias, command in cast('dict[object, object]', user_aliases).items():
                    if isinstance(alias, str) and isinstance(command, str) and alias.casefold() not in CONTROL:
                        self.kernel.registry.register_alias(alias, command)
            self.kernel.suspended = self.state.get_setting("suspended") == "1"

    async def restore_filesystem(self, plan: Any, modules_path: str | Path, *, only: str = "all", key: str | bytes | None = None) -> None:
        backups = self.backups
        if backups is None or self.state is None or self.modules is None:
            raise RuntimeError(self.t('runtime.not_ready'))
        caller = asyncio.current_task()
        scope = only.casefold()
        for active in list(self.modules.items()):
            try:
                await self.deactivate_module(active.loaded.manifest.module_id, caller=caller)
            except Exception as exc:
                log.warning("restore: module %s deactivation failed: %s", active.loaded.manifest.module_id, exc)
        if self._forms is not None:
            self._forms.clear()
        if self._inline_forms is not None:
            self._inline_forms.clear()
        restore_state = scope in ("all", "full", "state", "db", "database")
        restore_modules = scope in ("all", "full", "modules", "module", "mods", "mod")
        if restore_state:
            state = self.state
            self.state = None
            state.close()
        try:
            def activate_staged(staged: str | Path) -> None:
                backups.activate_staged(
                    staged,
                    state_path=self.config.state_path if restore_state else None,
                    modules_path=modules_path if restore_modules else None,
                    only=only,
                )

            await backups.restore(
                plan,
                activate_staged,
                key=key,
            )
        finally:
            if restore_state:
                self.state = StateStore(self.config.state_path)
                self._rebind_state()
            self.modules = ModuleManager(tasks=self.tasks)
            self.modules.form_cleanup = self.unload_module_forms
            self.stager = ModuleStager(self.modules.loader)
            if self.screens is not None:
                self.screens.runtime = self
            if self.constellations_dir.is_dir():
                hmod_paths = sorted(self.constellations_dir.glob("*.hmod"))
                if hasattr(self.modules, "begin_boot"):
                    self.modules.begin_boot()
                for hmod_path in hmod_paths:
                    try:
                        candidate = self.modules.loader.load(hmod_path)
                        if self.modules.get(candidate.manifest.module_id) is None:
                            await self.activate_module(str(hmod_path))
                    except Exception as exc:
                        if self.observatory is not None:
                            self.observatory.emit("modules", "kernel_load_error", path=hmod_path.name, error=type(exc).__name__, detail=str(exc)[:240])
            if self.state is not None:
                for relay_hmod in sorted(self.relay_dir.glob("*.hmod")):
                    mid = relay_hmod.stem
                    ns = self.state.namespace(mid)
                    ns.set("sourcepath", str(relay_hmod))
            if self.kernel is not None:
                await self.restore_enabled_modules()
            if hasattr(self.modules, "end_boot"):
                await self.modules.end_boot()

    def status(self) -> dict[str, Any]:
        return {
            "runtime": "closed" if self.closed else ("ready" if self.app is not None else "new"),
            "kernel": self.kernel is not None,
            "state": self.state is not None,
            "capabilities": self.capabilities is not None,
            "modules": self.modules is not None,
            "responses": self.responses is not None,
            "callbacks": self.callbacks is not None,
            "observatory": self.observatory is not None,
            "backups": self.backups is not None,
            "tasks": self.tasks is not None,
            "event_router": self.event_router is not None,
        }

    def health(self) -> bool:
        status = self.status()
        return status["runtime"] == "ready" and all(value for key, value in status.items() if key != "runtime")

    def _load_order(self, module_ids: tuple[str, ...]) -> tuple[str, ...]:
        if self.state is None or self.modules is None:
            return module_ids
        edges: dict[str, tuple[str, ...]] = {}
        for module_id in module_ids:
            source_path = self.state.namespace(module_id).get("sourcepath")
            after: tuple[str, ...] = ()
            if isinstance(source_path, str):
                try:
                    after = getattr(self.modules.loader.load(source_path).manifest, "after", ()) or ()
                except Exception:
                    after = ()
            edges[module_id] = tuple(dep for dep in after if dep in module_ids)
        ordered: list[str] = []
        placed: set[str] = set()
        pending = dict(edges)
        while pending:
            ready = [mid for mid, deps in pending.items() if all(dep in placed for dep in deps)]
            if not ready:
                ready = list(pending)
                if self.observatory is not None:
                    self.observatory.emit("modules", "load_cycle", modules=",".join(sorted(pending)))
            for mid in sorted(ready):
                ordered.append(mid)
                placed.add(mid)
                pending.pop(mid, None)
        return tuple(ordered)

    def _load_tiers(self, module_ids: Iterable[str]) -> list[list[str]]:
        module_ids = tuple(module_ids)
        edges: dict[str, tuple[str, ...]] = {}
        for module_id in module_ids:
            after: tuple[str, ...] = ()
            if self.modules is not None:
                source_path = self.state.namespace(module_id).get("sourcepath") if self.state is not None else None
                if isinstance(source_path, str):
                    try:
                        after = getattr(self.modules.loader.load(source_path).manifest, "after", ()) or ()
                    except Exception:
                        after = ()
            edges[module_id] = tuple(dep for dep in after if dep in module_ids)
        tiers: list[list[str]] = []
        placed: set[str] = set()
        pending = dict(edges)
        while pending:
            ready = [mid for mid, deps in pending.items() if all(dep in placed for dep in deps)]
            if not ready:
                ready = list(pending)
                if self.observatory is not None:
                    self.observatory.emit("modules", "load_cycle", modules=",".join(sorted(pending)))
            tiers.append(sorted(ready))
            for mid in ready:
                placed.add(mid)
                pending.pop(mid, None)
        return tiers

    async def restore_enabled_modules(self, *, timeout: float = 60.0, on_progress: Callable[[int, int], Any] | None = None) -> tuple[str, ...]:
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        if self.state is None or self.modules is None or self.kernel is None:
            raise RuntimeError(self.t('runtime.not_ready'))
        state = self.state
        modules = self.modules
        restored: list[str] = []
        tiers = self._load_tiers(state.module_ids())
        targets = [
            mid
            for tier in tiers
            for mid in tier
            if modules.get(mid) is None and not self._is_kernel_module(mid)
        ]
        total = len(targets)
        processed = 0

        async def _restore_one(module_id: str) -> str | None:
            namespace = state.namespace(module_id)
            if modules.get(module_id) is not None:
                return None
            source_path = namespace.get("sourcepath")
            if self._is_kernel_module(module_id) or (isinstance(source_path, str) and self._is_kernel_path(source_path)):
                return None
            consent = namespace.get("caps-consent")
            expected = self.relay_dir / f"{module_id}.hmod"
            if not isinstance(source_path, str) or Path(source_path).absolute() != expected.absolute() or expected.is_symlink():
                state.delete_module(module_id)
                return None
            if not isinstance(consent, (str, list, dict)):
                self._emit_restore_event("restore_skipped", module_id, "consent missing")
                return None
            try:
                await asyncio.wait_for(self._restore_module(module_id, source_path), timeout)
                return module_id
            except asyncio.TimeoutError:
                self._emit_restore_event("restore_timeout", module_id, "activation deadline exceeded")
                return None
            except Exception as exc:
                self._emit_restore_event("restore_error", module_id, f"{type(exc).__name__}: {exc}"[:240])
                return None

        for tier in tiers:
            results = await asyncio.gather(*[_restore_one(mid) for mid in tier], return_exceptions=True)
            for r in results:
                if isinstance(r, str):
                    restored.append(r)
            processed += sum(1 for mid in tier if mid in targets)
            if on_progress is not None and total:
                try:
                    outcome = on_progress(min(processed, total), total)
                    if asyncio.iscoroutine(outcome):
                        await outcome
                except Exception as exc:
                    log.error("restore progress callback failed: %s: %s", type(exc).__name__, exc)
        return tuple(restored)

    async def _restore_module(self, module_id: str, source_path: str) -> None:
        assert self.modules is not None
        loaded = self.modules.loader.load(source_path)
        if loaded.manifest.module_id != module_id:
            raise ValueError("module id mismatch")
        if not self._caps_consented(module_id, loaded.manifest, loaded.digest):
            raise ValueError("capabilities changed; !trust required")
        await self.activate_module(source_path, backup=False)
        self._mark_caps_consent(module_id, list(loaded.manifest.capabilities), loaded.digest)
        if self.state is not None:
            self.state.namespace(module_id).set("moduleversion", loaded.manifest.version)

    def _emit_restore_event(self, event: str, module_id: str, detail: str) -> None:
        if self.observatory is not None:
            self.observatory.emit("modules", event, module=module_id, detail=detail)

    def namesession(self) -> None:
        from .accounts import account_home, account_state_path, user_vault_path
        session = self.app.session
        userid = session.self_id
        if userid is None or userid <= 0:
            raise RuntimeError("the authorized session has no valid Telegram user ID")
        if self.state is None or session.path is None:
            raise RuntimeError("session storage is not ready")
        root = self.config.session_dir.expanduser().resolve()
        if self._account_lock is None:
            from .accounts import AccountLock
            self._account_lock = AccountLock(root, userid)
        dest_db = account_state_path(root, userid)
        if self.state.path.resolve() != dest_db.resolve() and dest_db.exists():
            raise RuntimeError("Account already exists; select it with --account.")
        home = account_home(root, userid)
        home.mkdir(parents=True, exist_ok=True)
        try:
            home.chmod(0o700)
        except OSError:
            pass
        name = f"user-{userid}"
        source = session.path
        target = user_vault_path(root, userid)
        linked = source.resolve() != target.resolve()
        if linked:
            if target.exists():
                source.unlink()
                linked = False
            else:
                try:
                    os.replace(source, target)
                except OSError as exc:
                    import errno
                    import shutil
                    if exc.errno != errno.EXDEV:
                        raise
                    temporary = None
                    try:
                        with tempfile.NamedTemporaryFile(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent, delete=False) as output:
                            temporary = Path(output.name)
                            os.fchmod(output.fileno(), 0o600)
                            with source.open("rb") as incoming:
                                shutil.copyfileobj(incoming, output)
                            output.flush()
                            os.fsync(output.fileno())
                        os.replace(temporary, target)
                    finally:
                        if temporary is not None:
                            temporary.unlink(missing_ok=True)
                    source.unlink()
                linked = False
        try:
            self.state.set_setting("session-name", name)
            self.state.set_setting("active-account", userid)
        except Exception:
            raise
        session.name = str(target.with_suffix(""))
        session.path = target
        self.app.core.session_name = session.name
        if self.state.path.resolve() != dest_db.resolve():
            self.state.relocate(dest_db)
            self._rebind_state()
            self.state.set_setting("session-name", name)
            self.state.set_setting("active-account", userid)
            self.config = replace(self.config, session_name=name, state_path=dest_db)
        else:
            self.config = replace(self.config, session_name=name)
        if self.app.mt.cursor_path is not None:
            digest = hashlib.sha256(session.name.encode()).hexdigest()[:24]
            self.app.mt.cursor_path = self.app.mt.cursor_path.with_name(f"{digest}.json")
        from .accounts import bot_vault_path
        install_firewall(home, target, bot_vault_path(root, userid))

    async def authorize(self) -> None:
        if self.app is None or self.app.mt is None:
            return
        with trusted_scope():
            vault = self.app.session.path
            missing = vault is None or not vault.exists() or vault.stat().st_size == 0
            if not missing:
                from .login import check_session
                missing = not await check_session(self.app)
            if missing:
                from .login import attach_interactive_tty
                if not attach_interactive_tty():
                    if os.environ.get("HOTARU_ACCOUNT_SESSION"):
                        from .accounts import parse_user_id
                        uid = parse_user_id(self.config.session_name)
                        raise SystemExit(f"Login required; run {self.config.prefix}acca {uid} in Saved Messages.")
                    raise SystemExit("Login required; run `uv run hotaru` in a terminal.")
                from .login import install_daemon_prompt, sign_in
                fresh = True
                result = await sign_in(self)
                install_daemon_prompt(self)
            else:
                fresh = vault is not None and not vault.exists()
                result = await bootstrap_session(
                    self.app.core,
                    api_id=self.config.api_id,
                    api_hash=self.config.api_hash,
                    session_name=self.app.core.session_name,
                    session=self.app.session,
                )
        session = self.app.session
        mt_key = getattr(self.app.mt, "auth_key", None)
        if session.auth_key is None and isinstance(mt_key, (bytes, bytearray)) and mt_key:
            session.data["auth_key"] = bytes(mt_key).hex()
        if not result or session.auth_key is None:
            raise RuntimeError("GoyGram user authorization did not complete")
        if session.is_bot:
            raise RuntimeError("the primary MTProto session must belong to a user, not a bot")
        from .accounts import parse_user_id
        uid = parse_user_id(self.config.session_name)
        if uid is not None and session.self_id != uid:
            raise RuntimeError(f"Wrong account; log in as user {uid}.")
        if (fresh and result.get("source") in {"interactive", "qr", "hotaru"}) or self.config.session_name.startswith("hotaru-pending-") or (
            session.self_id is not None and session.path is not None
        ):
            from .accounts import user_vault_path
            if session.self_id and (self.config.session_name.startswith("hotaru-pending-") or session.path.resolve() != user_vault_path(self.config.session_dir, session.self_id).resolve()):
                with trusted_scope():
                    self.namesession()
        if self.kernel is not None and self.kernel.owner_id is None and session.self_id is not None:
            self.kernel.owner_id = session.self_id
            if self.security is not None:
                self.security.set_owner(session.self_id)
            if self.state is not None:
                self.state.set_setting("owner-id", session.self_id)
        if self.account_manager is not None and session.self_id is not None and self.state is not None:
            with trusted_scope():
                self._ensure_primary_account(session.self_id)
            try:
                with trusted_scope():
                    self.account_manager.sync_vaults()
            except Exception as exc:
                if self.observatory is not None:
                    self.observatory.emit("accounts", "sync_error", error=exc)

    def _ensure_primary_account(self, user_id: int) -> None:
        manager = self.account_manager
        profile = manager.ensure_primary(user_id, self.config.session_name)
        manager.actor = user_id
        if manager.state.get_setting('account-root') is None:
            manager.set_root(user_id)
        if self._account_lock is None:
            from .accounts import AccountLock
            self._account_lock = AccountLock(self.config.session_dir, user_id)
        manager.set_pid(profile.account_number, os.getpid())
        manager.state.set_setting(f"account-ready:{profile.account_number}", None)
        if self.observatory is not None:
            self.observatory.emit("accounts", "primary_registered", user_id=user_id)

    async def _kernel_setup(self) -> None:
        if self.inline is None:
            raise RuntimeError("inline bot is required")
        if self.app is None or self.app.mt is None or not getattr(self.app.mt, "auth_ready", None) or not self.app.mt.auth_ready.is_set():
            raise RuntimeError("cannot start inline bot without an active user session")
        with trusted_scope():
            try:
                await self.inline.start()
            except Exception as exc:
                self._inline_degraded(exc)
                return
            if self.inline.info is None:
                self._inline_degraded(RuntimeError("inline bot did not start"))
                return
            try:
                await asyncio.wait_for(self.inline.ready.wait(), timeout=30.0)
            except asyncio.TimeoutError as exc:
                self._inline_degraded(exc)
                return
            if self.observatory is not None:
                self.observatory.emit("inline", "started", username=self.inline.info.username)

    def _inline_degraded(self, exc: BaseException) -> None:
        if self.observatory is not None:
            self.observatory.emit("inline", "degraded", error=type(exc).__name__, detail=str(exc)[:240])

    async def _ensure_forum(self) -> None:
        from relay.proxies import ForumHelper

        helper = self._forum_helper or ForumHelper(self)
        self._forum_helper = helper
        if self.observatory is not None:
            self.observatory.emit("forum", "ensure_group_begin")
        try:
            chat = await helper.ensure_group()
            if self.observatory is not None:
                self.observatory.emit("forum", "ensure_group_done", chat=chat)
        except Exception as exc:
            if self.observatory is not None:
                self.observatory.emit("forum", "ensure_group_error", error=type(exc).__name__, detail=str(exc)[:160])

    async def _forum_after_transport(self) -> None:
        await asyncio.sleep(2.0)
        if self._forum_ready is not None:
            self._forum_ready.set()
        if self.observatory is not None:
            self.observatory.emit("forum", "transport_ready")
        await self._ensure_forum()

    async def _prewarm_sandboxes(self) -> None:
        if self.sandbox is None or self.closed or self._relaunch:
            return
        module_ids = self.sandbox.module_ids()
        live = set(self.sandbox.live_worker_ids())
        to_warm = [mid for mid in module_ids if mid not in live]
        if not to_warm:
            return
        results = await asyncio.gather(*[self.sandbox.ensure_worker(mid) for mid in to_warm], return_exceptions=True)
        if self.observatory is not None:
            for mid, res in zip(to_warm, results):
                if isinstance(res, Exception):
                    self.observatory.emit("sandbox", "prewarm_error", module=mid, error=type(res).__name__, detail=str(res)[:120])

    def get_memory_usage(self) -> int:
        pid = os.getpid()
        try:
            with open(f"/proc/{pid}/cgroup") as f:
                cg = f.read().strip().split(":")[-1]
            cg_path = f"/sys/fs/cgroup{cg}/memory.current"
            if os.path.exists(cg_path):
                with open(cg_path) as f:
                    val = int(f.read().strip())
                    if val > 0:
                        return val
        except Exception:
            pass
        total = 0
        try:
            pids: list[int] = [pid]
            seen: set[int] = set()
            for p in pids:
                if p in seen:
                    continue
                seen.add(p)
                try:
                    with open(f"/proc/{p}/status") as f:
                        for line in f:
                            if line.startswith("VmRSS:"):
                                total += int(line.split()[1]) * 1024
                                break
                    child_file = f"/proc/{p}/task/{p}/children"
                    if os.path.exists(child_file):
                        with open(child_file) as f:
                            for c in f.read().split():
                                pids.append(int(c))
                except Exception:
                    pass
        except Exception:
            pass
        return total

    async def _init_premium(self) -> None:
        try:
            prem = await self.is_premium(refresh=True)
            set_premium(prem)
        except Exception as exc:
            log.error("premium refresh failed: %s: %s", type(exc).__name__, exc)

    def _start_loop_guard(self) -> None:
        guard = LoopGuard(on_stall=self._loop_guard_stall)
        if not guard.start():
            return
        self._loop_guard = guard
        self._loop_guard_task = asyncio.create_task(guard.tick(), name="hotaru:loop-guard-tick")

    def _loop_guard_stall(self, stalls: int, stalled: float) -> None:
        if self.observatory is not None:
            self.observatory.emit("kernel", "loop_stall", "warn", stalls=stalls, blocked=round(stalled, 1),
                                  note="module code does not yield and cannot be interrupted mid-call")

    async def _start_singularity(self) -> None:
        if os.environ.get("HOTARU_ACCOUNT_SESSION") or not getattr(self.config, "singularity_enabled", True) or getattr(self.config, "weboff", False):
            return
        if self._singularity_lock is None:
            self._singularity_lock = asyncio.Lock()
        async with self._singularity_lock:
            try:
                with trusted_scope():
                    from singularity.kernel import SingularityKernel

                    if self.singularity is None:
                        self.singularity = SingularityKernel(self)
                    await self.singularity.start()
            except Exception as exc:
                log.warning("Singularity startup skipped: %s", exc)

    async def sync_web_app(self) -> dict[str, Any]:
        if not self.config.singularity_enabled or self.config.weboff:
            return {}
        if self.singularity is None:
            await self._start_singularity()
        if self.singularity is None:
            return {}
        return await self.singularity.ensure_ready()

    async def _stop_singularity(self) -> None:
        svc = self.singularity
        self.singularity = None
        if svc is not None:
            try:
                with trusted_scope():
                    await svc.stop()
            except Exception as exc:
                log.debug("Singularity stop error: %s", exc)

    def _on_fatal_connection(self, exc: BaseException) -> None:
        if self.intrusion is not None:
            self.intrusion.inspect(exc)
        exc_str = str(exc).upper()
        if any(err in exc_str for err in ("USER_DEACTIVATED", "USER_DEACTIVATED_BAN", "ACCOUNT_RESTRICTED", "FROZEN_METHOD_NOT_AVAILABLE", "PRIVACY_RESTRICTED", "AUTH_KEY_UNREGISTERED", "SESSION_REVOKED", "AUTH_KEY_INVALID", "SESSION_EXPIRED")):
            if self.inline is not None:
                asyncio.create_task(self.inline.stop())
            from hotaru.accounts import handle_account_critical_failure
            owner = self.config.owner_id or getattr(getattr(self.app, "session", None), "self_id", None) or 0
            _ = handle_account_critical_failure(self.config.session_dir, owner, f"Runtime session failure: {type(exc).__name__} ({exc})", self)
            self.request_restart()
            if self.app is not None:
                self.app.stop()

    async def run(self) -> None:
        self._start_loop_guard()
        while not self.closed:
            if self.app is None:
                self.build()
            app = self.app
            assert app is not None
            try:
                await self.authorize()
                if self.kernel is not None and self.microkernel is None:
                    self.microkernel = Microkernel(self, self.config.state_path.parent)
                    self.kernel_panel = KernelPanel(self, self.microkernel)
                    self.kernel.panel = self.kernel_panel
                session_user = getattr(getattr(app, "session", None), "data", {}).get("user", {})
                set_premium(bool(session_user.get("premium")))
                self._premium_task = asyncio.create_task(self._init_premium(), name="hotaru:init-premium")
                if app.mt is not None:
                    self._connection = ConnectionRecovery(
                        app.mt,
                        self.observatory,
                        "user",
                        on_fatal=self._on_fatal_connection,
                    )
                    if self.ratelimit is not None:
                        self._connection.rate_limiter = self.ratelimit.check
                    self._connection_task = asyncio.create_task(self._connection.watch(), name="hotaru:user-health")
                break
            except BaseException as exc:
                if self.inline is not None:
                    try:
                        await self.inline.stop()
                    except Exception:
                        pass
                exc_str = str(exc).upper()
                if any(err in exc_str for err in ("USER_DEACTIVATED", "USER_DEACTIVATED_BAN", "ACCOUNT_RESTRICTED", "FROZEN_METHOD_NOT_AVAILABLE", "PRIVACY_RESTRICTED", "AUTH_KEY_UNREGISTERED", "SESSION_REVOKED", "AUTH_KEY_INVALID", "SESSION_EXPIRED")):
                    from hotaru.accounts import handle_account_critical_failure
                    owner = self.config.owner_id or getattr(getattr(app, "session", None), "self_id", None) or 0
                    switched = handle_account_critical_failure(self.config.session_dir, owner, f"Session authorization restricted: {type(exc).__name__} ({exc})", self)
                    if switched:
                        self.request_restart()
                        return
                    if app.mt is not None:
                        try:
                            await app.mt.close()
                        except Exception:
                            pass
                    continue
                await self.close()
                raise
        if self.app is None:
            self.build()
        app = self.app
        assert app is not None
        if self.inline is not None:
            try:
                await self._kernel_setup()
            except Exception as exc:
                self._inline_degraded(exc)
        await self.restore_forms()
        if self._form_gc_task is None or self._form_gc_task.done():
            self._form_gc_task = asyncio.create_task(self._form_gc_loop(), name="hotaru:form-gc")
        if self.state is not None and self.kernel is not None:
            self.kernel.suspended = self.state.get_setting("suspended") == "1"
        if self.modules is not None and self.constellations_dir.is_dir():
            modules = self.modules
            hmod_paths = sorted(self.constellations_dir.glob("*.hmod"))
            if hasattr(modules, "begin_boot"):
                modules.begin_boot()
            async def _load_constellation(hmod_path: Path) -> None:
                try:
                    candidate = modules.loader.load(hmod_path)
                except Exception:
                    return
                if modules.get(candidate.manifest.module_id) is not None:
                    return
                try:
                    await self.activate_module(str(hmod_path))
                except Exception as exc:
                    if self.observatory is not None:
                        self.observatory.emit("modules", "kernel_load_error", path=hmod_path.name, error=type(exc).__name__, detail=str(exc)[:240])

            await asyncio.gather(*[_load_constellation(p) for p in hmod_paths], return_exceptions=True)
        self._restart_notice_load()
        await self.restore_enabled_modules(on_progress=self._restart_notice_progress)
        if self.modules is not None and hasattr(self.modules, "end_boot"):
            await self.modules.end_boot()
        if self.sandbox is not None:
            await self._prewarm_sandboxes()
        self._restart_notice_finish()
        await self._start_singularity()
        if self.supervisor is not None:
            self.supervisor.mark_ready(mt=app.mt is not None, bot=app.bot is not None)
        if self.account_manager is not None and app.session.self_id is not None:
            profile = self.account_manager.find_by_user(app.session.self_id)
            if profile is not None:
                self.account_manager.state.set_setting(f"account-ready:{profile.account_number}", os.getpid())
            if not os.environ.get("HOTARU_ACCOUNT_SESSION"):
                for profile in self.account_manager.items():
                    if profile.user_id == app.session.self_id or not profile.enabled:
                        continue
                    if self.account_manager.vault_ready(profile.account_number):
                        try:
                            self.account_manager.spawn(profile.account_number)
                        except Exception as exc:
                            log.warning("Account #%s could not start: %s", profile.account_number, type(exc).__name__, exc_info=exc)
        gc.collect()
        gc.freeze()
        self._app_task = asyncio.create_task(app.run(), name="hotaru:app")
        self._forum_setup_task = asyncio.create_task(self._forum_after_transport(), name="hotaru:forum-setup")
        try:
            await self._app_task
        finally:
            if self.supervisor is not None:
                self.supervisor.mark_stopped()

    def stop(self) -> None:
        if self.app is not None:
            self.app.stop()

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        for review in tuple(self._module_reviews.values()):
            if not review.decision.done():
                review.decision.cancel()
        if self.screens is not None:
            for interaction in tuple(self.screens.interactions):
                if interaction is not asyncio.current_task():
                    interaction.cancel()
        deadline = asyncio.get_running_loop().time() + 45.0
        stage = "start"

        async def step(label: str, awaitable: Awaitable[Any], budget: float = 10.0) -> None:
            nonlocal stage
            stage = label
            left = deadline - asyncio.get_running_loop().time()
            try:
                await asyncio.wait_for(awaitable, timeout=max(1.0, min(budget, left)))
            except (TimeoutError, asyncio.TimeoutError):
                log.error("shutdown timed out at stage=%s", label)
            except asyncio.CancelledError:
                log.warning("shutdown cancelled at stage=%s", label)
                raise
            except (ConnectionError, ConnectionClosedError) as exc:
                log.warning("shutdown stage %s closed: %s: %s", label, type(exc).__name__, exc)
            except Exception as exc:
                log.error("shutdown stage %s failed: %s: %s\n%s", label, type(exc).__name__, exc, traceback.format_exc())

        def sync(label: str, fn: Callable[[], Any]) -> None:
            nonlocal stage
            stage = label
            try:
                fn()
            except Exception as exc:
                log.error("shutdown stage %s failed: %s: %s", label, type(exc).__name__, exc)

        try:
            pending = [
                task
                for task in (
                    self._connection_task,
                    self._form_gc_task,
                    self._forum_setup_task,
                    self._prewarm_task,
                    self._premium_task,
                    self._kernel_finish_task,
                    self._loop_guard_task,
                )
                if task is not None and not task.done()
            ]
            for task in pending:
                task.cancel()
            await step("tasks", asyncio.gather(*pending, return_exceptions=True))
            if self._loop_guard is not None:
                sync("loop-guard", self._loop_guard.stop)
            if self.kernel_panel is not None:
                await step("kernel-panel", self.kernel_panel.close())
            if self.microkernel is not None:
                sync("microkernel", self.microkernel.close)
            if self.inline is not None:
                await step("inline", self.inline.stop(), 15.0)
            if self._forms is not None:
                self._forms.clear()
            if self._inline_forms is not None:
                self._inline_forms.clear()
            if self._form_expiry is not None:
                self._form_expiry.clear()
            if self.kernel is not None:
                await step("kernel", self.kernel.cancel_all())
            if self.modules is not None:
                await step(
                    "modules",
                    asyncio.gather(
                        *[self.modules.deactivate(active.loaded.manifest.module_id) for active in tuple(self.modules.items())],
                        return_exceptions=True,
                    ),
                    15.0,
                )
            if self.tasks is not None:
                await step("task-supervisor", self.tasks.close())
            if self.sandbox is not None:
                await step("sandbox", asyncio.get_running_loop().run_in_executor(None, self.sandbox.stop_all), 15.0)
            if self._connection is not None:
                await step("connection", self._connection.close())
            if self.app is not None:
                await step("app", self.app.close(), 15.0)
            await step("singularity", self._stop_singularity())
            if self.state is not None:
                sync("state", self.state.close)

        finally:
            if self.account_manager is not None:
                self.account_manager.close()
            if self._account_lock is not None:
                self._account_lock.close()
                self._account_lock = None
            if self._relaunch:
                try:
                    os.execv(sys.executable, [sys.executable, "-m", "hotaru", *sys.argv[1:]])
                except OSError:
                    log.error("relaunch failed", exc_info=True)
