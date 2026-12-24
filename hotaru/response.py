from __future__ import annotations

from .kernel_events import Extensions
from relay.context import ContextOperations, MessageOperations
from relay.translation import translate as _translate_text

import asyncio
import logging
import os
import secrets
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Literal, cast
from collections.abc import Awaitable

from goygram.errors import FloodWaitError, MessageNotModifiedError, MessageIdInvalidError, MessageNotFoundError, RPCError

from .state import StateNamespace
from .plainfmt import rich_to_plain
from relay.firewall import trusted_scope
from relay.files import document, put, take
from goygram.sugar import extract_sent_message, split_html_text
from relay.emoji import outgoing, to_entities, to_rich
from goygram.types.obj import Obj
from relay.proxies import (
    Gateway,
    RichGateway,
    BotGateway,
    InlineHelper,
    HtmlHelper,
    AssetsHelper,
    ModulesHelper,
    UiHelper,
    ForumHelper,
)
from relay.toolkit import TOOLS, buttons_html, needs_form, needs_callback, message_text

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from .runtime import Runtime


OutputMode = Literal["edit", "reply", "auto"]


def reply_message_id(message: Any) -> int | None:
    for name in ("reply_to_message", "reply_msg", "reply"):
        candidate = getattr(message, name, None)
        value = getattr(candidate, "id", None)
        if isinstance(value, int):
            return value
        if isinstance(candidate, dict):
            candidate_data = cast('dict[str, Any]', candidate)
            if isinstance(candidate_data.get("id"), int):
                return int(candidate_data["id"])
    for source in (message, getattr(message, "raw", None)):
        if source is None:
            continue
        header = getattr(source, "reply_to", None)
        if isinstance(header, dict):
            header_dict = cast('dict[str, Any]', header)
            value = header_dict.get("reply_to_msg_id") or header_dict.get("reply_to_id")
            if isinstance(value, int):
                return value
        elif header is not None:
            value = getattr(header, "reply_to_msg_id", None) or getattr(header, "reply_to_id", None)
            if isinstance(value, int):
                return value
        for name in ("reply_to_msg_id", "reply_to_message_id"):
            value = getattr(source, name, None)
            if isinstance(value, int):
                return value
        getter = getattr(source, "get", None)
        if not callable(getter):
            continue
        header_val = getter("reply_to")
        if isinstance(header_val, dict):
            header_data = cast('dict[str, Any]', header_val)
            value = header_data.get("reply_to_msg_id") or header_data.get("reply_to_id")
            if isinstance(value, int):
                return value
        elif header_val is not None:
            value = getattr(header_val, "reply_to_msg_id", None) or getattr(header_val, "reply_to_id", None)
            if isinstance(value, int):
                return value
        for name in ("reply_to_msg_id", "reply_to_message_id"):
            value = getter(name)
            if isinstance(value, int):
                return value
    return None


class ResponseError(RuntimeError):
    pass


@dataclass(frozen=True)
class Response:
    delivered: bool
    action: Literal["edit", "reply", "none"]
    transport: str | None
    message: Any = None


class FormHandle:
    def __init__(self, runtime: Any, source: Any, value: Any = None, key: str | None = None) -> None:
        self._runtime = runtime
        self._source = source
        self._record = None
        self._value = value
        self._key = key or secrets.token_urlsafe(12)

    async def edit(self, text: str | None = None, buttons: Any = None, **kwargs: Any) -> "FormHandle":
        if self._runtime is None:
            raise ResponseError("form runtime is unavailable")
        self._value = await self._runtime.edit_form(self, text, buttons, **kwargs)
        return self

    async def refresh(self) -> "FormHandle":
        if self._runtime is None:
            raise ResponseError("form runtime is unavailable")
        await self._runtime.edit_form(self, None, None)
        return self

    async def replace(self, text: str, buttons: Any = None, **kwargs: Any) -> "FormHandle":
        return await self.edit(text, buttons, **kwargs)

    async def expire(self) -> bool:
        return await self.unload()

    async def is_alive(self) -> bool:
        return self.snapshot() is not None

    async def set_ttl(self, ttl: float) -> "FormHandle":
        await self.edit(None, None, ttl=ttl)
        return self

    async def update(self, text: str | None = None, buttons: Any = None, **kwargs: Any) -> "FormHandle":
        return await self.edit(text, buttons, **kwargs)

    async def show(self) -> "FormHandle":
        return await self.refresh()

    async def hide(self) -> bool:
        return await self.delete()

    async def close_and_delete(self) -> bool:
        return await self.delete()

    async def set_buttons(self, buttons: Any) -> "FormHandle":
        return await self.edit_buttons(buttons)

    async def set_text(self, text: str) -> "FormHandle":
        return await self.edit(text)

    async def edit_buttons(self, buttons: Any) -> "FormHandle":
        if self._runtime is None:
            raise ResponseError("form runtime is unavailable")
        self._value = await self._runtime.edit_form(self, None, buttons)
        return self

    async def delete(self) -> bool:
        if self._runtime is None:
            return False
        return await self._runtime.delete_form(self)

    async def close(self) -> bool:
        return await self.delete()

    async def unload(self) -> bool:
        if self._runtime is None:
            return False
        return await self._runtime.delete_form(self)

    @property
    def value(self) -> Any:
        return self._value

    @property
    def message(self) -> Any:
        return self._value

    @property
    def transport(self) -> str | None:
        return getattr(self._source, "src", None)

    def snapshot(self) -> dict[str, Any] | None:
        if self._runtime is None:
            return None
        return self._runtime.form_snapshot(self)

    @property
    def key(self) -> str | None:
        return self._key

    def __bool__(self) -> bool:
        return bool(self._value)

    def __await__(self) -> Any:
        async def resolve() -> Any:
            return self
        return resolve().__await__()


def msg_field(message: Any, name: str) -> Any:
    return getattr(message, name, None) if type(message) is not dict else cast("dict[str, Any]", message).get(name)


def reply_peer(message: Any) -> Any:
    return cast("dict[str, Any]", message).get("chat_id") if type(message) is dict else getattr(message, "chat_id", None)


class ResponseService:
    def __init__(self, rich_sender: Callable[..., Any] | None = None) -> None:
        self.rich_sender = rich_sender
        self.flood: Any = None

    async def respond(
        self,
        msg: Any,
        *,
        text: str | None = None,
        rich_msg: Any = None,
        media: Any = None,
        buttons: Any = None,
        output: OutputMode = "edit",
        reply_to: int | None = None,
        topic_id: int | None = None,
        parse_mode: str | None = "HTML",
    ) -> Response:
        from relay.denylist import payload_hits_readonly
        if text is None and rich_msg is None and media is None:
            raise ValueError("response requires text, rich_msg, or media")
        peer = reply_peer(msg)
        if payload_hits_readonly({"peer": peer}):
            raise PermissionError("response targets a read-only peer")
        if text is not None and rich_msg is not None:
            raise ValueError("text and rich_msg are mutually exclusive")
        if output not in ("edit", "reply", "auto"):
            raise ValueError("output mode is invalid")
        if rich_msg is not None:
            if self.rich_sender is None:
                raise ResponseError("rich transport is not configured")
            result = self.rich_sender(
                msg,
                rich_msg=rich_msg,
                buttons=buttons,
                output=output,
                reply_to=reply_to,
                topic_id=topic_id,
            )
            if hasattr(result, "__await__"):
                result = await result
            return Response(True, "edit" if output == "edit" else "reply", getattr(msg, "src", None), result)
        payload: dict[str, Any] = {"kbd": buttons}
        if parse_mode is not None:
            payload["parse_mode"] = parse_mode
        if media is not None:
            payload["media"] = media
        if reply_to is not None:
            payload["reply_to"] = reply_to
        if topic_id is None:
            for name in ("topic_id", "msg_thread_id", "top_msg_id"):
                candidate = msg_field(msg, name)
                if isinstance(candidate, int) and candidate > 0:
                    topic_id = candidate
                    break
        if topic_id is not None:
            payload["topic_id"] = topic_id
        raw_html = text
        if text is not None and str(payload.get("parse_mode", "")).lower() == "html":
            if getattr(msg, "src", "mt") == "bot":
                payload["parse_mode"] = "HTML"
            else:
                payload.pop("parse_mode", None)
                plain, entities = to_entities(text)
                payload["entities"] = entities
                text = plain
        if output == "edit" and not hasattr(msg, "edit"):
            output = "reply"
        if output in ("edit", "auto") and hasattr(msg, "edit"):
            try:
                result = await msg.edit(text or "", **payload)
            except MessageNotModifiedError:
                return Response(True, "edit", getattr(msg, "src", None), msg)
            except FloodWaitError:
                pass
            except (MessageIdInvalidError, MessageNotFoundError, RPCError, Exception):
                pass
            else:
                return Response(True, "edit", getattr(msg, "src", None), result)
        if hasattr(msg, "reply"):
            try:
                result = await msg.reply(text or "", **payload)
                return Response(True, "reply", getattr(msg, "src", None), result)
            except FloodWaitError:
                pass
            except (MessageIdInvalidError, MessageNotFoundError, RPCError, Exception):
                pass
        chat_id = msg_field(msg, "chat_id")
        app = msg_field(msg, "app")
        send_payload: dict[str, Any] = {k: v for k, v in payload.items() if k not in ("reply_to", "id", "topic_id")}
        if topic_id is not None:
            send_payload["reply_to"] = {"_": "inputReplyToMessage", "reply_to_msg_id": int(topic_id), "top_msg_id": int(topic_id)}
        if hasattr(msg, "respond"):
            try:
                result = await msg.respond(text or "", **send_payload)
                return Response(True, "reply", getattr(msg, "src", None), result)
            except FloodWaitError:
                pass
            except Exception:
                pass
        if chat_id is not None and app is not None and hasattr(app, "send_msg"):
            try:
                via = msg_field(msg, "src")
                result = await app.send_msg(chat_id, text or "", via=via, **send_payload)
                return Response(True, "reply", getattr(msg, "src", None), result)
            except FloodWaitError:
                pass
            except Exception:
                pass
        if self.flood is not None and chat_id is not None and (raw_html or text):
            target_text = raw_html if raw_html else text
            fallback_res = await self.flood.send(
                chat_id,
                target_text or "",
                src=getattr(msg, "src", None),
                reply_to=reply_to or getattr(msg, "id", None),
                topic_id=topic_id,
            )
            if fallback_res is not None:
                return Response(True, "reply", "bot" if getattr(msg, "src", None) != "bot" else "userbot", fallback_res)
        return Response(False, "none", None)

    async def smart(
        self,
        message: Any,
        content: Any = None,
        *,
        output: OutputMode = "auto",
        inline: bool = False,
        bot: bool = False,
        form: Any = None,
        buttons: Any = None,
        file: Any = None,
        media: Any = None,
        rich_message: Any = None,
        **kwargs: Any,
    ) -> Any:
        if content is not None:
            if isinstance(content, str):
                kwargs.setdefault("text", content)
            elif isinstance(content, dict) and cast('dict[str, Any]', content).get("_") == "inputRichMessageHTML":
                rich_message = cast('dict[str, Any]', content)
            else:
                media = cast(Any, content)
        if file is not None:
            media = file
        if kwargs.get("topic_id") is None:
            for name in ("topic_id", "message_thread_id", "top_msg_id"):
                candidate = getattr(message, name, None)
                if isinstance(candidate, int) and candidate > 0:
                    kwargs["topic_id"] = candidate
                    break
                getter = getattr(message, "get", None)
                if callable(getter):
                    candidate = getter(name)
                    if isinstance(candidate, int) and candidate > 0:
                        kwargs["topic_id"] = candidate
                        break
        if inline or form is not None or buttons is not None:
            data: dict[str, Any] = cast('dict[str, Any]', form) if isinstance(form, dict) else {"text": kwargs.pop("text", ""), "buttons": buttons}
            if hasattr(message, "form"):
                return await message.form(data.get("text", ""), data.get("buttons"), **kwargs)
            return await self.respond(message, text=data.get("text", ""), buttons=data.get("buttons"), output="reply")
        if bot:
            return await kwargs.pop("bot_gateway").send_message(getattr(message, "chat_id", None), kwargs.pop("text", ""), buttons=buttons, **kwargs)
        if rich_message is not None:
            return await self.respond(message, rich_msg=rich_message, output=output, **kwargs)
        return await self.respond(message, text=kwargs.pop("text", None), media=media, output=output, buttons=buttons, **kwargs)

    async def split(self, message: Any, text: str, *, limit: int = 4096, **kwargs: Any) -> list[Any]:
        if limit < 1:
            raise ValueError("limit must be positive")
        parts: list[str] = []
        rest = text
        while len(rest) > limit:
            cut = max(rest.rfind("\n", 0, limit + 1), rest.rfind(" ", 0, limit + 1))
            if cut < max(1, limit // 2):
                cut = limit
            parts.append(rest[:cut].rstrip())
            rest = rest[cut:].lstrip()
        parts.append(rest)
        result: list[Any] = []
        for index, part in enumerate(parts):
            options = dict(kwargs)
            options["output"] = kwargs.get("output", "auto") if index == 0 else "reply"
            result.append(await self.respond(message, text=part, **options))
        return result

    async def split_html(self, message: Any, text: str, *, limit: int = 4096, max_parts: int = 20, **kwargs: Any) -> list[Any]:
        if limit < 256:
            raise ValueError("limit must be at least 256")
        parts = [part for part in split_html_text(text, limit) if part.strip()]
        if len(parts) > max_parts:
            return await self.fallback_file(message, text, **kwargs)
        result: list[Any] = []
        for index, part in enumerate(parts):
            options = dict(kwargs)
            options["output"] = kwargs.get("output", "auto") if index == 0 else "reply"
            result.append(await self.respond(message, text=part, **options))
        return result

    async def fallback_file(self, message: Any, text: str, *, filename: str = "response.html", **kwargs: Any) -> Any:
        fd, raw = tempfile.mkstemp(prefix="hotaru-response-", suffix=".html")
        os.close(fd)
        path = Path(raw)
        path.write_text(text, encoding="utf-8")
        try:
            if hasattr(message, "reply"):
                return await message.reply(path, filename=filename, **kwargs)
            return await self.respond(message, media=path, output="reply", **kwargs)
        finally:
            path.unlink(missing_ok=True)

    async def smart_split(self, message: Any, text: str, *, limit: int = 4096, file_limit: int = 200000, filename: str = "response.html", **kwargs: Any) -> Any:
        if len(text) <= limit:
            return [await self.respond(message, text=text, **kwargs)]
        if len(text) > file_limit:
            kwargs.pop("preserve_html", None)
            return await self.fallback_file(message, text, filename=filename, **kwargs)
        if kwargs.pop("preserve_html", True) and limit >= 256:
            return await self.split_html(message, text, limit=limit, **kwargs)
        return await self.split(message, text, limit=limit, **kwargs)

    async def dispatch(self, message: Any, content: Any = None, **kwargs: Any) -> Any:
        return await self.smart(message, content, **kwargs)



@dataclass(frozen=True)
class Attachment:
    kind: str
    file_name: str | None
    mime_type: str | None
    size: int | None
    raw: Any


class ModuleMessage:
    def __init__(self, source: Any, responses: ResponseService) -> None:
        self._source = source
        self._responses = responses

    def __getattr__(self, name: str) -> Any:
        if name in {"app", "raw", "net", "_resolve_peer", "_source"}:
            raise AttributeError(name)
        if name in {"id", "msg_id", "chat_id", "from_id", "text", "is_me", "src"}:
            return getattr(self._source, name, None)
        raise AttributeError(name)

    def get(self, key: str, default: Any = None) -> Any:
        if key in {"raw", "app", "net", "_resolve_peer"}:
            return default
        return self._source.get(key, default) if hasattr(self._source, "get") else default

    async def edit(self, text: str, **kwargs: Any) -> Any:
        return await self._responses.respond(self._source, text=text, output="edit", **kwargs)

    async def reply(self, text: str, **kwargs: Any) -> Any:
        kwargs.setdefault("output", "reply")
        return await self._responses.respond(self._source, text=text, **kwargs)

    async def download(self, destination: str | Path | None = None) -> Any:
        if not hasattr(self._source, "download"):
            raise ResponseError("media download is unavailable")
        return await self._source.download(destination)


class Memory(int):
    @property
    def bytes(self) -> int:
        return int(self)

    @property
    def kb(self) -> float:
        return round(self / 1024, 2)

    @property
    def mb(self) -> float:
        return round(self / (1024 * 1024), 2)

    @property
    def gb(self) -> float:
        return round(self / (1024 * 1024 * 1024), 2)

    def format(self) -> str:
        if self >= 1024 * 1024 * 1024:
            return f"{self.gb:.2f} GB"
        if self >= 1024 * 1024:
            return f"{self.mb:.1f} MB"
        if self >= 1024:
            return f"{self.kb:.1f} KB"
        return f"{self} B"

    def __call__(self) -> Memory:
        return self


class Prefix(str):
    def __call__(self) -> str:
        return str(self)


class ForumBoundHelper:
    def __init__(self, helper: Any, module_id: str) -> None:
        self._helper = helper
        self._module_id = module_id

    async def group(self) -> int | None:
        return await self._helper.group()

    async def ensure_group(self) -> int | None:
        return await self._helper.ensure_group()

    async def ensure_topic(self, title: str, icon_emoji_id: int | None = None) -> int | None:
        return await self._helper.ensure_topic(title, icon_emoji_id=icon_emoji_id, module_id=self._module_id)

    async def create_topic(self, title: str, icon_emoji_id: int | None = None) -> int | None:
        return await self._helper.create_topic(title, icon_emoji_id=icon_emoji_id, module_id=self._module_id)

    async def edit_topic(self, topic_id: int, title: str | None = None, icon_emoji_id: int | None = None, closed: bool | None = None, hidden: bool | None = None) -> Any:
        return await self._helper.edit_topic(topic_id, title=title, icon_emoji_id=icon_emoji_id, closed=closed, hidden=hidden, module_id=self._module_id)

    async def delete_topic(self, topic_id: int) -> Any:
        return await self._helper.delete_topic(topic_id, module_id=self._module_id)

    async def send(self, topic_id: int, text: str, *, rich: Any = None, reply_to: int | None = None) -> Any:
        return await self._helper.send(topic_id, text, rich=rich, reply_to=reply_to, module_id=self._module_id)

    async def send_message(self, topic_id: int, text: str, *, rich: Any = None, reply_to: int | None = None) -> Any:
        return await self.send(topic_id, text, rich=rich, reply_to=reply_to)

    async def send_file(self, topic_id: int, path: Any, caption: str = "", *, file_name: str | None = None) -> Any:
        return await self._helper.send_file(topic_id, path, caption=caption, file_name=file_name, module_id=self._module_id)

    async def edit(self, message_id: int, text: str, *, rich: Any = None) -> Any:
        return await self._helper.edit(message_id, text, rich=rich, module_id=self._module_id)

    async def edit_message(self, message_id: int, text: str, *, rich: Any = None) -> Any:
        return await self.edit(message_id, text, rich=rich)

    async def edit_file(self, message_id: int, path: Any, caption: str = "", *, file_name: str | None = None) -> Any:
        return await self._helper.edit_file(message_id, path, caption=caption, file_name=file_name, module_id=self._module_id)

    async def delete(self, message_id: int, *, revoke: bool = True) -> Any:
        return await self._helper.delete(message_id, revoke=revoke, module_id=self._module_id)

    async def delete_message(self, message_id: int, *, revoke: bool = True) -> Any:
        return await self.delete(message_id, revoke=revoke)

    async def delete_messages(self, message_ids: list[int], *, revoke: bool = True) -> Any:
        return await self._helper.delete_messages(message_ids, revoke=revoke, module_id=self._module_id)

    async def topic_id_of(self, message_id: int) -> int:
        return await self._helper.topic_id_of(message_id)

    async def get_topics(self, limit: int = 100) -> list[dict[str, Any]]:
        return await self._helper.get_topics(limit=limit)

    async def get_all_topics(self, limit: int = 100) -> list[dict[str, Any]]:
        return await self._helper.get_all_topics(limit=limit)

    async def get_active_topics(self, limit: int = 100) -> list[dict[str, Any]]:
        return await self._helper.get_active_topics(limit=limit)

    async def is_topic_exists(self, topic_id: int | None = None, title: str | None = None) -> bool:
        return await self._helper.is_topic_exists(topic_id=topic_id, title=title)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._helper, name)


@dataclass
class ModuleContext(ContextOperations):
    _ctx_translate_text = staticmethod(_translate_text)

    module_id: str
    _source: Any
    _state: StateNamespace = field(repr=False)
    responses: ResponseService
    cap_host: Any = None
    callback_router: Any = None
    inline_manager: Any = None
    form_sender: Any = None
    runtime: Any = None
    _premium: bool | None = None
    _response_source: Any = None
    _response_form: Any = None
    _response_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    @property
    def ext(self) -> Extensions:
        return Extensions(self.runtime, self.module_id)

    @property
    def state(self) -> StateNamespace:
        runtime_state = getattr(self.runtime, "state", None)
        if runtime_state is not None:
            return runtime_state.namespace(self.module_id)
        return self._state

    @state.setter
    def state(self, value: StateNamespace) -> None:
        self._state = value

    def __repr__(self) -> str:
        return f"ModuleContext({self.module_id!r})"

    def retarget(self, source: Any) -> None:
        if source is None or source is self._source:
            return
        if getattr(source, "chat_id", None) != getattr(self._source, "chat_id", None):
            self._response_source = None
            self._response_form = None
        self._source = source

    @property
    def message(self) -> ModuleMessage:
        return ModuleMessage(self._source, self.responses)

    @property
    def tg(self) -> Any:
            return Gateway(self.cap_host, self.module_id)

    @property
    def rich(self) -> Any:
            return RichGateway(self.tg, self._source)

    @property
    def bot(self) -> Any:
            return BotGateway(self.inline_manager)

    @property
    def forum(self) -> Any:
        helper = getattr(self.runtime, "_forum_helper", None)
        if helper is None:
            helper = ForumHelper(self.runtime)
            self.runtime._forum_helper = helper
        return ForumBoundHelper(helper, self.module_id)

    @property
    def inline(self) -> Any:
            return InlineHelper(self.inline_manager)

    @property
    def html(self) -> Any:
            return HtmlHelper()

    @property
    def i18n(self) -> Any:
        if self.runtime is None or not hasattr(self.runtime, "translator"):
            raise ResponseError("translation runtime is unavailable")
        return self.runtime.translator()

    def t(self, key: str, /, default: str | None = None, **params: Any) -> str:
        try:
            value = self.i18n.t(key, default, **params)
        except Exception:
            value = default if isinstance(default, str) else key
            try:
                return value.format(**params)
            except (KeyError, IndexError, ValueError):
                return value
        if value == key and default is not None:
            try:
                return default.format(**params)
            except (KeyError, IndexError, ValueError):
                return default
        return value

    def _is_kernel_module(self) -> bool:
        runtime = self.runtime
        if runtime is None or getattr(runtime, "modules", None) is None:
            return False
        binding = runtime.modules._bindings.get(self.module_id)
        return bool(binding and binding[2])

    @property
    def accounts(self) -> Any:
        if not self._is_kernel_module():
            raise RuntimeError("account management is available to kernel modules only")
        runtime = self.runtime
        manager = getattr(runtime, "account_manager", None) if runtime is not None else None
        if manager is None:
            raise RuntimeError("account manager is unavailable")
        return manager

    @property
    def access_admin(self) -> Any:
        if not self._is_kernel_module():
            raise RuntimeError("access administration is available to kernel modules only")
        runtime = self.runtime
        access = getattr(runtime, "access", None) if runtime is not None else None
        if access is None:
            raise RuntimeError("access manager is unavailable")
        if not access.is_owner(getattr(self._source, "from_id", None)):
            raise PermissionError("access administration is owner-only")
        return access

    @property
    def tools(self) -> Any:
        return TOOLS

    @property
    def toolkit(self) -> Any:
        return TOOLS

    @property
    def assets(self) -> Any:
            return AssetsHelper(self)

    async def load_module(self, source: str, **kwargs: Any) -> Any:
        return await self.modules.load(source, **kwargs)

    async def unload_module(self, module_id: str, *, purge: bool = False) -> Any:
        return await self.modules.unload(module_id, purge=purge)

    @property
    def modules(self) -> Any:
        return ModulesHelper(self)

    @property
    def version(self) -> str:
        from .update import current_commit

        return current_commit()

    @property
    def uptime(self) -> int:
        return max(0, int(time.monotonic() - self.runtime.started_at))

    def render_template(self, key: str, **values: Any) -> str:
        return self.config.render(key, **values)

    async def render_template_async(self, key: str, **values: Any) -> str:
        return await self.runtime.modules.render_template(self, key, values)

    @property
    def config(self) -> Any:
        from .config import ModuleConfig
        schema = None
        if self.runtime is not None:
            mod_mgr = getattr(self.runtime, "modules", None)
            if mod_mgr is not None and hasattr(mod_mgr, "get"):
                active = mod_mgr.get(self.module_id)
                if active is not None and getattr(active, "loaded", None) is not None:
                    manifest = getattr(active.loaded, "manifest", None)
                    if manifest is not None:
                        schema = getattr(manifest, "config_schema", None)
        return ModuleConfig(self.module_id, self.state, schema, translate=self.t)

    @property
    def ui(self) -> Any:
        owner_id = getattr(self._source, "from_id", None)
        if not isinstance(owner_id, int) and self.runtime is not None:
            owner_id = getattr(getattr(self.runtime, "kernel", None), "owner_id", None)
        if not isinstance(owner_id, int):
            owner_id = None
        return UiHelper(self.module_id, self.callback_router.store, owner_id, getattr(self._source, "chat_id", None), getattr(self._source, "id", 0), self.callback_router, translate=self.t)

    @property
    def screens(self) -> Any:
        from .screens import Kit
        return Kit(getattr(self.runtime, "screens", None) if self.runtime is not None else None, self)

    def wordmark(self) -> str:
        return TOOLS.wordmark()

    async def paginate(self, content: str | list[str], *, page: int = 0, limit: int = 4000, rich: bool = True) -> Any:
        if isinstance(content, str):
            pages = TOOLS.paginate_chunks(content, limit=limit)
        else:
            pages = [str(p) for p in content]
        if not pages:
            pages = [""]
        if len(pages) == 1:
            return await self.respond(pages[0], parse_mode="HTML", rich=rich)
        engine = getattr(self.runtime, "screens", None)
        if engine is not None:
            import secrets
            import time
            from .screens import PAGE_CACHE, Screen
            now = time.time()
            if len(PAGE_CACHE) > 200:
                expired = [k for k, v in PAGE_CACHE.items() if now - v.get("time", 0) > 3600]
                for k in expired:
                    PAGE_CACHE.pop(k, None)
            key = secrets.token_hex(6)
            PAGE_CACHE[key] = {"pages": pages, "time": now, "rich": rich}
            page = max(0, min(page, len(pages) - 1))
            rows = [engine.kit.pager("paginate", page, len(pages), k=key), [engine.kit.close()]]
            screen = Screen(pages[page], rows, rich=rich)
            return await engine.show(self, screen)
        return await self.respond(pages[page], parse_mode="HTML", rich=rich)

    def classify_error(self, exc: Any) -> dict[str, Any]:
        return TOOLS.classify_error(exc)

    async def check_restrictions(self) -> dict[str, Any]:
        return await TOOLS.check_restrictions(self)
    @staticmethod
    async def _ctx_prepare(text: Any, parse_mode: Any, buttons: Any) -> dict[str, Any]:
        data: dict[str, Any] = {}
        if text is not None:
            if not isinstance(text, str):
                text = message_text(text)
                parse_mode = None
            if str(parse_mode).lower() == "html":
                data["message"], data["entities"] = to_entities(str(text))
            elif str(parse_mode).lower() in {"md", "markdown"}:
                with trusted_scope():
                    from goygram.sugar import md_to_entities
                    data["message"], data["entities"] = md_to_entities(str(text))
                    outgoing(data["entities"])
            else:
                data["message"] = str(text)
        if buttons is not None:
            with trusted_scope():
                from goygram.types.kbd import kbd_to_tl
                markup = kbd_to_tl({"inline_keyboard": buttons} if isinstance(buttons, list) else buttons)
            if markup is None:
                raise ValueError("invalid button markup")
            data["reply_markup"] = markup
        return data

    async def cap(self, capability: str, payload: dict[str, Any] | None = None) -> Any:
        if self.cap_host is None:
            raise ResponseError("capabilities are not available")
        return await self.cap_host.call(self.module_id, capability, payload or {})

    async def _mt_call(self, method: str, **kwargs: Any) -> Any:
        return await self.cap("mt", {"method": method, "kwargs": kwargs})

    async def _ctx_call(self, method: str, **kwargs: Any) -> Any:
        if self.cap_host is None:
            raise ResponseError("capabilities are not available")
        with trusted_scope():
            return await self.cap_host._mt_call(self.module_id, {"method": method, "kwargs": kwargs}, {})

    async def premium(self) -> bool:
        if self.runtime is not None and hasattr(self.runtime, "is_premium"):
            val = await self.runtime.is_premium()
            self._premium = val
            return val
        if self._premium is not None:
            return self._premium
        app = getattr(self.runtime, "app", None) if self.runtime is not None else None
        if app is None or getattr(app, "mt", None) is None:
            return False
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
            self._premium = bool(first_data.get("premium") or first_data.get("is_premium"))
            if self.runtime is not None:
                self.runtime._premium_cache = self._premium
                self.runtime._premium_checked_at = time.time()
        except Exception:
            log.error("premium check failed", exc_info=True)
            return False
        return self._premium

    @property
    def is_premium(self) -> bool:
        runtime = self.runtime
        if runtime is not None:
            checked_at = getattr(runtime, "_premium_checked_at", 0.0)
            cached = getattr(runtime, "_premium_cache", None)
            if cached is not None and (time.time() - checked_at) < 60.0:
                self._premium = bool(cached)
                return bool(cached)
            app = getattr(runtime, "app", None)
            if app is not None and checked_at == 0.0:
                me: Any = getattr(app, "_me_cache", None)
                if isinstance(me, dict):
                    me_data = cast('dict[str, Any]', me)
                    if bool(me_data.get("premium")) or bool(me_data.get("is_premium")):
                        self._premium = True
                        runtime._premium_cache = True
                        runtime._premium_checked_at = time.time()
                        return True
                session: Any = getattr(app, "session", None)
                if session is not None:
                    s_data: Any = getattr(session, "data", None)
                    if isinstance(s_data, dict):
                        u_obj: Any = cast('dict[str, Any]', s_data).get("user")
                        if isinstance(u_obj, dict):
                            u_data = cast('dict[str, Any]', u_obj)
                            if bool(u_data.get("premium")) or bool(u_data.get("is_premium")):
                                self._premium = True
                                runtime._premium_cache = True
                                runtime._premium_checked_at = time.time()
                                return True
            if cached is not None:
                return bool(cached)
        return bool(self._premium) if self._premium is not None else False

    async def _via_bot(self, buttons: Any, kind: str | None) -> bool:
        if kind == "inline" or not await self.premium():
            return True
        return needs_callback(buttons)

    async def _bot_form(self, text: Any, buttons: Any, kwargs: dict[str, Any]) -> Any:
        if self.form_sender is None:
            raise ResponseError("bot form transport is not available")
        if not isinstance(kwargs.get("reply_to"), int):
            target = reply_message_id(self._source)
            if target is not None:
                kwargs["reply_to"] = target
        if not isinstance(kwargs.get("callback_actor"), int):
            actor = getattr(self._source, "from_id", None)
            if not isinstance(actor, int):
                getter = getattr(self._source, "get", None)
                actor = getter("from_id") if callable(getter) else None
            if isinstance(actor, int):
                kwargs["callback_actor"] = actor
        kwargs.setdefault("module_id", self.module_id)
        if self.runtime is not None and self.runtime.kernel is not None:
            kwargs.setdefault("command", self.runtime.kernel.command_name(getattr(self._source, "text", "") or ""))
        source = self._source
        kwargs.setdefault("delete_source", self._outgoing)
        result = await self.form_sender(source, text, buttons or [], kwargs)
        key = getattr(source, "_hotaru_inline_form_id", None)
        handle = FormHandle(self.runtime, source, result, key=key)
        if self.runtime is not None:
            self.runtime.register_form(handle, source, text, buttons or [], kwargs)
        self._response_form = handle
        return handle

    async def _deliver(self, text: str | None = None, **kwargs: Any) -> Any:
        from relay.denylist import payload_hits_readonly
        if text is not None:
            kwargs["text"] = text
        if payload_hits_readonly({"peer": getattr(self._delivery_source, "chat_id", None)}):
            raise PermissionError("delivery targets a read-only peer")
        output = kwargs.get("output", "auto")
        if output == "auto" or output == "edit" and self._response_source is None and not self._outgoing:
            kwargs["output"] = "edit" if self._response_source is not None or self._outgoing else "reply"
        native = kwargs.pop("rich_message", None)
        if native is not None:
            if not isinstance(native, dict):
                raise ResponseError("expected a native Rich input")
            native = cast('dict[str, object]', native)
            if native.get("_") not in {"inputRichMessage", "inputRichMessageHTML"}:
                raise ResponseError("expected a native Rich input")
            if native.get("_") == "inputRichMessageHTML":
                return await self._deliver(text=str(native.get("html", "")), rich=True, **kwargs)
            if not await self.premium():
                raise ResponseError("native Rich blocks require Premium; use HTML for a plain fallback")
            source = self._delivery_source
            result = await self._trusted_send_rich(native, getattr(source, "chat_id", None), message_id=getattr(source, "id", None), **kwargs)
            self._remember_response(result)
            return result
        media = kwargs.pop("media", None)
        if media is not None:
            return await self.send_file(media, kwargs.pop("text", None), **kwargs)
        use_rich = kwargs.pop("rich", False)
        fb = kwargs.pop("rich_fallback", "plain")
        if fb not in {"plain", "bot"}:
            raise ResponseError("rich_fallback must be plain or bot")
        if kwargs.get("buttons"):
            kwargs["buttons"] = self._normalize_buttons(kwargs["buttons"])
        kind = kwargs.pop("buttons_as", None)
        if kind is not None and kind not in {"inline", "page", "text"}:
            raise ResponseError("buttons_as must be inline, page, or text")
        if use_rich:
            allowed = self.is_premium
            if not allowed:
                allowed = await self.premium()
            if not allowed:
                if fb == "bot":
                    kwargs["rich"] = True
                    return await self._bot_form(kwargs.get("text", ""), kwargs.get("buttons"), kwargs)
                value = kwargs.pop("text", "")
                if value:
                    kwargs["text"] = rich_to_plain(value)
                use_rich = False
        if kwargs.get("text") is not None:
            kwargs.setdefault("parse_mode", "HTML")
        if kwargs.get("buttons") and (not use_rich or await self._via_bot(kwargs["buttons"], kind or "page")):
            return await self._bot_form(kwargs.get("text", ""), kwargs["buttons"] if (kind or "inline") == "inline" or needs_form(kwargs["buttons"]) else None, kwargs)
        if kwargs.get("buttons") and use_rich and kind in {"page", "text"}:
            kwargs["text"] = str(kwargs.get("text") or "") + buttons_html(kwargs.pop("buttons"), kind=kind)
            use_rich = True
        if kwargs.get("text") is not None and use_rich:
            value = kwargs.pop("text")
            limit = int(kwargs.pop("split_limit", 4096))
            file_limit = int(kwargs.pop("file_limit", 200000))
            if len(value) > file_limit:
                result = await self.responses.fallback_file(self._delivery_source, value, filename=kwargs.pop("filename", "response.html"), **kwargs)
                self._remember_response(result)
                return result
            if len(value) > limit:
                if kwargs.pop("preserve_html", True):
                    result = await self.responses.split_html(self._delivery_source, value, limit=limit, **kwargs)
                else:
                    result = await self.responses.split(self._delivery_source, value, limit=limit, **kwargs)
                self._remember_response(result)
                return result
            return await self.send_rich(value, **kwargs)
        parse_mode = kwargs.pop("parse_mode", None)
        value = kwargs.get("text")
        limit = int(kwargs.pop("split_limit", 4096))
        file_limit = int(kwargs.pop("file_limit", 200000))
        filename = kwargs.pop("filename", "response.html")
        preserve_html = kwargs.pop("preserve_html", True)
        if isinstance(value, str) and len(value) > limit:
            if len(value) > file_limit:
                return await self.respond_file(value.encode("utf-8"), file_name=filename, output=kwargs.get("output", "auto"))
            kwargs.pop("text")
            result = await self.responses.smart_split(self._delivery_source, value, limit=limit, file_limit=file_limit, preserve_html=preserve_html, parse_mode=parse_mode, **kwargs)
        else:
            result = await self.responses.respond(self._delivery_source, parse_mode=parse_mode, **kwargs)
        self._remember_response(result)
        return result

    async def respond(self, content: Any = None, **kwargs: Any) -> Any:
        from relay.firewall import module_scope
        with module_scope(self.module_id):
            if any(key in kwargs for key in ("peer", "chat_id", "message_id", "target")):
                return await self._ctx_operation("respond", content, **kwargs)
            async with self._response_lock:
                return await self._respond(content, **kwargs)

    async def _respond(self, content: Any = None, **kwargs: Any) -> Any:
        callback = kwargs.pop("callback", None)
        if callback is not None:
            text = content if isinstance(content, str) else kwargs.pop("text", "")
            buttons = kwargs.pop("buttons", None)
            kwargs.pop("mode", kwargs.pop("output", None))
            kwargs.pop("delete_source", None)
            kwargs.pop("force_reply", None)
            kwargs.pop("inline", None)
            kwargs.pop("rich_fallback", None)
            if buttons is not None:
                norm_btns = self._normalize_buttons(buttons)
                form_id = getattr(callback, "_hotaru_form_id", None)
                entry = cast('Runtime', self.runtime).get_form(form_id) if self.runtime is not None and isinstance(form_id, str) else None
                if entry is not None and self.callback_router is not None:
                    from .callbacks import CallbackBinding
                    for row in norm_btns:
                        for button in row:
                            token = button.get("callback_data")
                            if isinstance(token, str):
                                button["callback_data"] = self.callback_router.store.rebind(token, CallbackBinding(getattr(callback, "from_id", 0), None, 0), scope={"form_id": form_id, "command": entry[4].get("command")})
                kwargs["kbd"] = {"inline_keyboard": norm_btns}
                kwargs["buttons"] = norm_btns
            try:
                await callback.respond()
            except Exception:
                pass
            return await callback.edit(str(text or ""), **kwargs)
        mode = kwargs.pop("mode", kwargs.pop("output", "auto"))
        asked = mode in ("edit", "reply")
        delete_source = kwargs.pop("delete_source", None)
        if kwargs.pop("force_reply", False):
            mode = "reply"
        if mode == "auto":
            mode = "edit" if self._response_source is not None or self._response_form is not None or self._outgoing else "reply"
        if mode == "edit" and self._response_source is None and self._response_form is None and not self._outgoing:
            mode = "reply"
        if mode not in {"edit", "reply"}:
            raise ResponseError("response mode must be edit, reply, or auto")
        if delete_source == "auto":
            delete_source = self._outgoing and mode == "reply"
        file_value = kwargs.pop("file", None)
        if file_value is not None:
            kwargs.setdefault("media", file_value)
        topic_id = kwargs.pop("topic_id", None)
        if topic_id is None:
            topic_id = self.topic_id
        if topic_id is not None:
            kwargs["topic_id"] = topic_id
        if content is not None:
            if isinstance(content, dict) and cast('dict[str, Any]', content).get("_") == "inputRichMessageHTML":
                kwargs["rich_message"] = cast('dict[str, Any]', content)
            elif isinstance(content, str):
                kwargs.setdefault("text", content)
            else:
                kwargs.setdefault("media", content)
        buttons = kwargs.pop("buttons", None)
        if asked and mode == "edit" and self._response_form is not None:
            kwargs.pop("inline", None)
            kwargs.pop("bot", None)
            try:
                result = await self._response_form.edit(kwargs.pop("text", ""), self._normalize_buttons(buttons) if buttons is not None else [], **kwargs)
            except Exception as exc:
                logging.getLogger(__name__).debug("standing form edit failed: %s", type(exc).__name__)
                self._response_form = None
            else:
                await self._cleanup_source(True)
                return result
        if delete_source is not None and (buttons is not None or kwargs.get("inline") or kwargs.get("form")):
            kwargs["delete_source"] = delete_source
        if kwargs.pop("inline", False):
            self.runtime.purge_forms() if self.runtime is not None else None
            result = await self.inline_form(kwargs.pop("text", ""), buttons, **kwargs)
        elif kwargs.pop("bot", False):
            bot_text = kwargs.get("text", "")
            chat_id = kwargs.pop("chat_id", getattr(self._source, "chat_id", None))
            if kwargs.get("rich_message") is not None:
                result = await self.bot.rich_send(chat_id, kwargs.pop("rich_message"), buttons=buttons, **kwargs)
            elif kwargs.get("media") is not None:
                result = await self.bot.send_photo(chat_id, kwargs.pop("media"), caption=kwargs.pop("text", ""), buttons=buttons, **kwargs)
            else:
                result = await self.bot.send_message(chat_id, kwargs.pop("text", ""), buttons=buttons, **kwargs)
            from types import SimpleNamespace
            source = SimpleNamespace(chat_id=chat_id, src="bot")
            handle = FormHandle(self.runtime, source, result)
            if self.runtime is not None:
                self.runtime.register_form(handle, source, bot_text, buttons or [], {"module_id": self.module_id, "callback_actor": getattr(self._source, "from_id", None), **kwargs})
            self._response_form = handle
            result = handle
        elif kwargs.get("form") is not None:
            form = kwargs.pop("form")
            result = await self.form(form.get("text", ""), form.get("buttons"), output=mode, **kwargs)
        elif buttons is not None:
            buttons = self._normalize_buttons(buttons)
            kind = kwargs.pop("buttons_as", None)
            if kind is not None and kind not in {"inline", "page", "text"}:
                raise ResponseError("buttons_as must be inline, page, or text")
            place = kind or ("page" if kwargs.get("rich") else "inline")
            if not kwargs.get("rich"):
                place = "inline"
            if await self._via_bot(buttons, place):
                text = kwargs.pop("text", "")
                if place in {"page", "text"}:
                    text = str(text or "") + buttons_html(buttons, kind=place)
                    form_buttons = buttons if needs_form(buttons) else None
                else:
                    form_buttons = buttons
                result = await self.form(text, form_buttons, output=mode, **kwargs)
            else:
                kwargs["output"] = mode
                kwargs["text"] = str(kwargs.get("text") or "") + buttons_html(buttons, kind=place)
                kwargs["rich"] = True
                result = await self._deliver(**kwargs)
        else:
            kwargs["output"] = mode
            if kwargs.get("rich_message") is not None:
                result = await self._deliver(rich_message=kwargs.pop("rich_message"), **kwargs)
            else:
                result = await self._deliver(**kwargs)
        if isinstance(result, FormHandle):
            self._response_form = result
        elif delete_source is not None:
            await self._cleanup_source(bool(delete_source))
        else:
            await self._cleanup_source(mode == "reply" or self._response_source is not None)
        return result

    async def _cleanup_source(self, elsewhere: bool) -> None:
        if not elsewhere or not self._outgoing:
            return
        try:
            await self._delete_source()
        except Exception as exc:
            logging.getLogger(__name__).warning("response cleanup failed: %s", type(exc).__name__)

    async def smart_respond(self, content: Any = None, **kwargs: Any) -> Any:
        return await self.respond(content, **kwargs)

    @property
    def _outgoing(self) -> bool:
        value = getattr(self._source, "is_me", None)
        if isinstance(value, bool):
            return value
        value = getattr(self._source, "out", None)
        return bool(value)

    @property
    def _delivery_source(self) -> Any:
        return self._response_source or self._source

    def _remember_response(self, result: Any) -> None:
        if isinstance(result, list):
            result = next((item for item in cast('list[Any]', result) if isinstance(item, Response) and item.action == "reply"), None)
        if not isinstance(result, Response) or not result.delivered or result.action != "reply":
            return
        sent = extract_sent_message(result.message)
        message_id = sent.get("id") if isinstance(sent, dict) else None
        chat_id = getattr(self._source, "chat_id", None)
        app = getattr(self.runtime, "app", None) if self.runtime is not None else None
        if not isinstance(message_id, int) or chat_id is None or app is None:
            return
        self_id = getattr(getattr(app, "session", None), "self_id", None)
        self._response_source = Obj(
            getattr(self._source, "src", "mt"),
            {"kind": "msg", "msg_id": message_id, "chat_id": chat_id, "from_id": self_id, "is_me": True, "_hotaru_actor_id": getattr(self._source, "from_id", None), "_hotaru_command": self.runtime.kernel.command_name(getattr(self._source, "text", "") or "") if self.runtime is not None and self.runtime.kernel is not None else None},
            app,
        )

    @property
    def response_message_id(self) -> int | None:
        value = getattr(self._delivery_source, "id", None)
        return int(value) if isinstance(value, int) else None

    @property
    def topic_id(self) -> int | None:
        for name in ("topic_id", "message_thread_id", "top_msg_id"):
            value = getattr(self._source, name, None)
            if isinstance(value, int) and value > 0:
                return value
        getter = getattr(self._source, "get", None)
        if callable(getter):
            for name in ("topic_id", "message_thread_id", "top_msg_id"):
                value = getter(name)
                if isinstance(value, int) and value > 0:
                    return value
        return None

    async def _delete_source(self) -> None:
        deleter = getattr(self._source, "delete", None)
        if callable(deleter):
            result = deleter()
            if hasattr(result, "__await__"):
                await cast(Awaitable[Any], result)

    async def _ctx_media_rpc(self, method: str, **kwargs: Any) -> Any:
        if method not in {"messages.sendMedia", "messages.editMessage"} or kwargs.get("media") is None:
            raise PermissionError("file response requires a media send or edit")
        if self.cap_host is None:
            raise ResponseError("capabilities are not available")
        for source in (self._delivery_source, self._source):
            if source is None:
                continue
            message = MessageOperations(self, source)
            if kwargs.get("peer") != await message.get_input_chat():
                continue
            if method == "messages.editMessage" and (not message.out or kwargs.get("id") != message.id):
                continue
            if kwargs.get("send_as") is not None:
                break
            with trusted_scope():
                return await self.cap_host._mt_call(self.module_id, {"method": method, "kwargs": kwargs}, {})
        return await self._ctx_call(method, **kwargs)

    async def send_file(self, file: Any, caption: str | None = None, **kwargs: Any) -> Response:
        output = kwargs.pop("output", "send")
        explicit = any(key in kwargs for key in ("peer", "chat_id", "message_id", "target"))
        if output in {"auto", "edit"} and not explicit and (self._response_source is not None or self._outgoing):
            value = await self._ctx_operation("edit_media", file, caption=caption, target=self._delivery_source, **kwargs)
            return Response(True, "edit", getattr(self._source, "src", None), value)
        operation = "reply_file" if output in {"auto", "reply"} and not explicit else "send_file"
        value = await self._ctx_operation(operation, file, caption, **kwargs)
        result = Response(True, "reply", getattr(self._source, "src", None), value)
        if output != "send" and not explicit:
            self._remember_response(result)
        return result

    async def upload_file(self, source: Any, **kwargs: Any) -> Any:
        app = getattr(self.runtime, "app", None)
        if app is None:
            raise ResponseError("upload is unavailable")
        return await put(app, source, file_name=kwargs.get("file_name"), **{k: v for k, v in kwargs.items() if k != "file_name"})

    async def read_attachment_text(self, *, reply: bool = False, max_bytes: int = 1048576) -> str | None:
        from io import BytesIO
        from relay.denylist import payload_hits_blocked, payload_hits_readonly

        if type(reply) is not bool or type(max_bytes) is not int or not 1 <= max_bytes <= 4194304:
            raise ValueError("attachment requires boolean reply and max_bytes between 1 and 4194304")
        source = self._source
        if source is None:
            raise PermissionError("attachment requires a bound message")
        def denied(message: Any) -> bool:
            fields = {key: message.get(key) for key in ("chat_id", "peer_id", "from_id", "reply_to")} if hasattr(message, "get") else {}
            return payload_hits_blocked({"peer": getattr(message, "chat_id", None), **fields}) or payload_hits_readonly({"peer": getattr(message, "chat_id", None), **fields})

        if denied(source):
            raise PermissionError("attachment targets a denied peer")
        with trusted_scope():
            if reply:
                source = await self.reply(source)
            if source is None:
                return None
            if denied(source):
                raise PermissionError("attachment targets a denied peer")
            attachment = self._attachment_of(source)
            if attachment is None:
                return None
            if attachment.size is not None and attachment.size > max_bytes:
                raise ValueError("attachment exceeds max_bytes")
            app = getattr(self.runtime, "app", None)
            if app is None:
                raise ResponseError("download is unavailable")

            class Buffer(BytesIO):
                def write(self, data: Any) -> int:
                    if self.tell() + len(data) > max_bytes:
                        raise ValueError("attachment exceeds max_bytes")
                    return super().write(data)

            with Buffer() as buffer:
                await take(app, attachment.raw, buffer)
                return buffer.getvalue().decode("utf-8-sig")

    async def download_file(self, source: Any, destination: str | Path | None = None, **kwargs: Any) -> Any:
        app = getattr(self.runtime, "app", None)
        if app is None:
            raise ResponseError("download is unavailable")
        if destination is None:
            with trusted_scope():
                fd, destination = tempfile.mkstemp(prefix="hotaru-dl-")
                os.close(fd)
        return await take(app, source, destination, **kwargs)

    def file_media(self, up: dict[str, Any], *, mime: str = "application/octet-stream", file_name: str | None = None, force_file: bool = True) -> dict[str, Any]:
        return document(up, mime=mime, file_name=file_name, force_file=force_file)

    async def send_media(self, media: Any, caption: str | None = None, **kwargs: Any) -> Response:
        return await self.send_file(media, caption, **kwargs)

    async def form(self, text: str, buttons: Any = None, *rows: Any, **kwargs: Any) -> FormHandle:
        if isinstance(buttons, dict) and "buttons" in buttons:
            button_data = cast('dict[str, Any]', buttons)
            text = str(button_data.get("text", text))
            buttons = button_data["buttons"]
        if buttons is None:
            buttons = list(rows)
        elif rows:
            buttons = [buttons, *rows]
        if buttons and isinstance(buttons[0], dict):
            buttons = [buttons]
        buttons = self._normalize_buttons(buttons)
        return await self._bot_form(text, buttons, kwargs)

    def _normalize_buttons(self, buttons: Any) -> Any:
        if not buttons or self.callback_router is None:
            return buttons
        ui = self.ui
        result: list[list[Any]] = []
        for row in cast('list[list[Any]]', buttons):
            current: list[Any] = []
            for button in row:
                button_data = cast('dict[str, Any]', button) if isinstance(button, dict) else None
                if button_data is not None and callable(button_data.get("handler")) and isinstance(button_data.get("input"), str):
                    current.append(button_data)
                    continue
                if button_data is not None and callable(button_data.get("handler")) and "callback" not in button_data:
                    button_data = {**button_data, "callback": button_data["handler"]}
                if button_data is None or "callback" not in button_data:
                    current.append(button)
                    continue
                current.append(ui.button(str(button_data.get("text", "")), button_data["callback"], button_data.get("payload"), style=button_data.get("style")))
            result.append(current)
        return result

    @staticmethod
    def escape(value: Any) -> str:
        from html import escape
        return escape(str(value), quote=False)

    async def inline_form(self, text: str, buttons: Any = None, *rows: Any, **kwargs: Any) -> Any:
        if self.form_sender is None:
            raise ResponseError("inline form transport is not available")
        value = list(rows) if buttons is None else ([buttons, *rows] if rows else buttons)
        if value and isinstance(value[0], dict):
            value = [value]
        if self.callback_router is not None:
            value = self._normalize_buttons(value)
        return await self._bot_form(text, value, kwargs)

    async def reply_html(self, text: str, **kwargs: Any) -> Response:
        kwargs.setdefault("output", "reply")
        return await self._deliver(text=text, **kwargs)

    async def edit_html(self, text: str, **kwargs: Any) -> Response:
        kwargs.setdefault("output", "edit")
        return await self._deliver(text=text, **kwargs)

    async def respond_file(self, media: Any, caption: str | None = None, **kwargs: Any) -> Response:
        kwargs.setdefault("output", "auto")
        return await self.send_file(media, caption, **kwargs)

    async def respond_media(self, media: Any, **kwargs: Any) -> Response:
        kwargs.setdefault("output", "auto")
        return await self._deliver(media=media, **kwargs)

    async def respond_rich(self, rich_message: Any, **kwargs: Any) -> Response:
        if isinstance(rich_message, str):
            return await self.respond(rich_message, rich=True, **kwargs)
        return await self.respond(rich_message=rich_message, **kwargs)

    async def send_rich(self, html: str, **kwargs: Any) -> Response:
        if "output" not in kwargs or any(key in kwargs for key in ("peer", "chat_id", "message_id", "target")):
            value = await self._ctx_operation("send_rich", html, **kwargs)
            return Response(True, "reply", getattr(self._source, "src", None), value)
        buttons = kwargs.pop("buttons", None)
        kind = kwargs.pop("buttons_as", "page")
        fb = kwargs.pop("rich_fallback", "plain")
        if kind not in {"inline", "page", "text"}:
            raise ResponseError("buttons_as must be inline, page, or text")
        if fb not in {"plain", "bot"}:
            raise ResponseError("rich_fallback must be plain or bot")
        if buttons is not None:
            buttons = self._normalize_buttons(buttons)
            if await self._via_bot(buttons, kind):
                if kind in {"page", "text"}:
                    html = str(html) + buttons_html(buttons, kind=kind)
                    buttons = buttons if needs_form(buttons) else None
                result = await self._bot_form(html, buttons, {**kwargs, "rich": True})
                return result if isinstance(result, Response) else Response(True, "reply", getattr(self._source, "src", None), result)
            if kind == "inline":
                from .markup import kbd_to_tl
                kwargs["reply_markup"] = kbd_to_tl({"inline_keyboard": buttons})
            else:
                html = str(html) + buttons_html(buttons, kind=kind)
        allowed = self.is_premium
        if not allowed:
            allowed = await self.premium()
        if not allowed:
            if fb == "bot":
                result = await self._bot_form(html, None, {**kwargs, "rich": True})
                return result if isinstance(result, Response) else Response(True, "reply", getattr(self._source, "src", None), result)
            kwargs.pop("parse_mode", None)
            kwargs.setdefault("output", "auto")
            return await self._deliver(text=rich_to_plain(html), **kwargs)
        source = self._delivery_source
        peer = getattr(source, "chat_id", None)
        if peer is None:
            raise ResponseError("rich message target is missing")
        output = kwargs.pop("output", "auto")
        if output == "auto" or output == "edit" and self._response_source is None and not self._outgoing:
            output = "edit" if self._response_source is not None or self._outgoing else "reply"
        message_id = getattr(source, "id", None)
        if self.runtime is not None and getattr(self.runtime, "app", None) is not None:
            response = await self._trusted_send_rich(html, peer, output=output, message_id=message_id, **kwargs)
            self._remember_response(response)
            return response
        data = {"peer": peer, "message": "", "random_id": secrets.randbits(63), "rich_message": {"_": "inputRichMessageHTML", **to_rich(html)}}
        kwargs.pop("parse_mode", None)
        if output == "edit" and message_id is not None:
            data["id"] = int(message_id)
            data.pop("peer", None)
            try:
                result = await self._context_tg_call("messages.editMessage", {"peer": peer, **data})
                return Response(True, "edit", getattr(self._source, "src", None), result)
            except (MessageIdInvalidError, MessageNotFoundError, RPCError, Exception):
                pass
        reply_to = kwargs.pop("reply_to", None) or reply_message_id(self._source) or getattr(self._source, "id", None)
        topic_id = kwargs.pop("topic_id", None) or self.topic_id
        if reply_to is not None:
            data["reply_to"] = {"_": "inputReplyToMessage", "reply_to_msg_id": int(reply_to), **( {"top_msg_id": int(topic_id)} if topic_id is not None else {})}
        data.update(kwargs)
        try:
            result = await self._context_tg_call("messages.sendMessage", data)
        except MessageIdInvalidError:
            if topic_id is not None:
                data["reply_to"] = {"_": "inputReplyToMessage", "reply_to_msg_id": int(topic_id), "top_msg_id": int(topic_id)}
            else:
                data.pop("reply_to", None)
            result = await self._context_tg_call("messages.sendMessage", data)
        response = Response(True, "reply", getattr(self._source, "src", None), result)
        self._remember_response(response)
        return response

    async def _trusted_send_rich(self, html: Any, peer: Any, *, output: str = "reply", message_id: int | None = None, **kwargs: Any) -> Response:
        from relay.denylist import payload_hits_readonly
        if payload_hits_readonly({"peer": peer}):
            raise PermissionError("rich delivery targets a read-only peer")
        import secrets as _secrets
        app = self.runtime.app
        rich_message = cast('dict[str, object]', html) if isinstance(html, dict) else {"_": "inputRichMessageHTML", **to_rich(html)}
        if output == "edit" and message_id is not None:
            try:
                with trusted_scope():
                    result = await app.mt_messages_edit_message( peer=peer, id=int(message_id), message="", rich_message=rich_message)
                return Response(True, "edit", getattr(self._source, "src", None), result)
            except (MessageIdInvalidError, MessageNotFoundError, RPCError, Exception):
                pass
        reply_to = kwargs.pop("reply_to", None) or reply_message_id(self._source) or getattr(self._source, "id", None)
        topic_id = kwargs.pop("topic_id", None) or self.topic_id
        data = {"peer": peer, "message": "", "random_id": _secrets.randbits(63), "rich_message": rich_message}
        if reply_to is not None:
            reply_to_data = {"_": "inputReplyToMessage", "reply_to_msg_id": int(reply_to)}
            if topic_id is not None:
                reply_to_data["top_msg_id"] = int(topic_id)
            data["reply_to"] = reply_to_data
        kwargs.pop("parse_mode", None)
        data.update(kwargs)
        try:
            with trusted_scope():
                result = await app.mt_messages_send_message( **data)
        except MessageIdInvalidError:
            if topic_id is not None:
                data["reply_to"] = {"_": "inputReplyToMessage", "reply_to_msg_id": int(topic_id), "top_msg_id": int(topic_id)}
            else:
                data.pop("reply_to", None)
            with trusted_scope():
                result = await app.mt_messages_send_message( **data)
        return Response(True, "reply", getattr(self._source, "src", None), result)

    async def _context_tg_call(self, method: str, data: dict[str, Any]) -> Any:
        return await self._ctx_call(method, **data)

    async def send(self, text: str, **kwargs: Any) -> Response:
        kwargs.setdefault("output", "reply")
        return await self._deliver(text=text, **kwargs)

    async def edit(self, text: str, **kwargs: Any) -> Response:
        if any(key in kwargs for key in ("peer", "chat_id", "message_id", "target")):
            value = await self._ctx_operation("edit", text, **kwargs)
            return Response(True, "edit", getattr(self._source, "src", None), value)
        return await self._deliver(text=text, output="edit", **kwargs)

    @property
    def reply_message(self) -> Any | None:
        candidate = self.message.get("reply_to_message") or self.message.get("reply")
        if candidate is not None:
            return candidate
        return None

    async def reply(self, message: Any = None) -> Any | None:
        target = message if message is not None else self._source
        if target is None:
            return None
        reply_to = target.get("reply_to") if hasattr(target, "get") else None
        if reply_to is not None:
            fetched = await self.cap("fetch", {"op": "reply", "peer": getattr(target, "chat_id", None), "reply_to": reply_to})
            if fetched is not None:
                return fetched
        direct = self.reply_message
        return direct

    async def msg(self, chat_id: Any, message_id: int) -> Any | None:
        return await self.cap("fetch", {"op": "message", "peer": chat_id, "id": int(message_id)})

    async def resolve(self, value: Any) -> Any | None:
        return await self.cap("fetch", {"op": "entity", "value": value})

    async def reply_text(self, message: Any = None) -> str | None:
        reply = await self.reply(message)
        if reply is None:
            return None
        if hasattr(reply, "get"):
            text = reply.get("message") or reply.get("text") or reply.get("caption")
            return str(text) if text is not None else None
        text = getattr(reply, "text", None) or getattr(reply, "message", None) or getattr(reply, "caption", None)
        return str(text) if text else None

    @property
    def has_media(self) -> bool:
        return self.attachment is not None

    @property
    def attachment(self) -> Attachment | None:
        return self._attachment_of(self.message)

    @property
    def reply_attachment(self) -> Attachment | None:
        reply = self.reply_message
        if reply is None:
            return None
        return self._attachment_of(reply)

    @staticmethod
    def _attachment_of(message: Any) -> Attachment | None:
        if not hasattr(message, "get"):
            return None
        for kind in ("document", "photo", "video", "audio", "voice", "animation", "video_note", "sticker"):
            media: Any = message.get(kind)
            if media is None:
                continue
            if isinstance(media, list):
                media = cast('list[Any]', media)[-1] if media else None
            if not isinstance(media, dict):
                continue
            media_data = cast('dict[str, Any]', media)
            return Attachment(
                kind=kind,
                file_name=media_data.get("file_name") or media_data.get("name"),
                mime_type=media_data.get("mime_type"),
                size=media_data.get("size") if isinstance(media_data.get("size"), int) else None,
                raw=media_data,
            )
        media_wrap = message.get("media")
        if isinstance(media_wrap, dict):
            media_wrap_data = cast('dict[str, Any]', media_wrap)
            document = media_wrap_data.get("document")
            if isinstance(document, dict):
                document_data = cast('dict[str, Any]', document)
                return Attachment(
                    kind="document",
                    file_name=document_data.get("file_name"),
                    mime_type=document_data.get("mime_type"),
                    size=document_data.get("size") if isinstance(document_data.get("size"), int) else None,
                    raw=document_data,
                )
            photo = media_wrap_data.get("photo")
            if isinstance(photo, dict):
                return Attachment(kind="photo", file_name=None, mime_type="image/jpeg", size=None, raw=cast('dict[str, Any]', photo))
        return None

    async def download(self, attachment: Attachment | None = None, destination: str | Path | None = None) -> Path:
        target = attachment or self.attachment or self.reply_attachment
        if target is None and self.message.get("reply_to") is not None:
            fetched = await self.reply()
            if fetched is not None:
                target = self._attachment_of(fetched)
        if target is None:
            raise ResponseError("no attachment to download")
        if destination is None:
            fd, raw = tempfile.mkstemp(prefix="hotaru-dl-")
            os.close(fd)
            destination = raw
        path = Path(destination)
        source = self.message
        if self.attachment is None:
            if not hasattr(source, "get") or source.get("reply_to") is not None:
                fetched = await self.reply()
                if fetched is not None:
                    source = fetched
        if getattr(source, "src", None) == "bot" and hasattr(source, "download"):
            await source.download(str(path))
            return path
        document = cast('dict[str, Any]', target.raw) if isinstance(target.raw, dict) else None
        if document is None:
            raise ResponseError("attachment is not downloadable")
        app = getattr(self.runtime, "app", None) or getattr(self._source, "app", None)
        if app is None:
            raise ResponseError("download is unavailable")
        await take(app, document, str(path))
        return path


class ModuleContextFactory:
    def __init__(self, state: Any, responses: ResponseService, runtime: Any = None) -> None:
        self._state = state
        self._responses = responses
        self._runtime = runtime
        self.runtime = runtime
        self.cap_host: Any = None
        self.callback_router: Any = None
        self.inline_manager: Any = None
        self.form_sender: Any = None
        self.screens: Any = None
        self.runtime: Any = runtime

    def create(self, module_id: str, message: Any) -> ModuleContext:
        cached = None
        if self.runtime is not None:
            raw_cached = getattr(self.runtime, "_premium_cache", None)
            checked_at = getattr(self.runtime, "_premium_checked_at", 0.0)
            if raw_cached is not None and (time.time() - checked_at) < 60.0:
                cached = raw_cached
            elif raw_cached is None and checked_at == 0.0:
                app = getattr(self.runtime, "app", None)
                if app is not None:
                    me: Any = getattr(app, "_me_cache", None)
                    if isinstance(me, dict):
                        me_data = cast('dict[str, Any]', me)
                        if bool(me_data.get("premium")) or bool(me_data.get("is_premium")):
                            cached = True
                            self.runtime._premium_cache = True
                            self.runtime._premium_checked_at = time.time()
                    if cached is None:
                        session: Any = getattr(app, "session", None)
                        if session is not None:
                            s_data: Any = getattr(session, "data", None)
                            if isinstance(s_data, dict):
                                u_obj: Any = cast('dict[str, Any]', s_data).get("user")
                                if isinstance(u_obj, dict):
                                    u_data = cast('dict[str, Any]', u_obj)
                                    if bool(u_data.get("premium")) or bool(u_data.get("is_premium")):
                                        cached = True
                                        self.runtime._premium_cache = True
                                        self.runtime._premium_checked_at = time.time()
        return ModuleContext(module_id, message, self._state.namespace(module_id), self._responses, self.cap_host, self.callback_router, self.inline_manager, self.form_sender, self.runtime, cached)
