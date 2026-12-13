from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Never, cast


_SECRET_METHODS = frozenset({
    "messagesacceptencryption",
    "messagesdiscardencryption",
    "messagesreadencryptedhistory",
    "messagesreceivedqueue",
    "messagesreportencryptedspam",
    "messagesrequestencryption",
    "messagessendencrypted",
    "messagessendencryptedfile",
    "messagessendencryptedservice",
    "messagessetencryptedtyping",
    "messagesuploadencryptedfile",
})
_SECRET_TYPES = (
    "decryptedmessage",
    "encryptedchat",
    "encryptedfile",
    "encryptedmessage",
    "inputencryptedchat",
    "inputencryptedfile",
    "messagesencryptedsent",
    "messagessentencrypted",
    "secretreply",
    "updateencryptedchat",
    "updateencryptedmessages",
    "updateencryption",
    "updatenewencryptedmessage",
)
_SECRET_LISTS = frozenset({"new_encrypted_messages", "encrypted_messages", "encrypted_chats"})
_MAX_TL_DEPTH = 64


def _wire_name(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip().casefold().removeprefix("mt_").replace(".", "").replace("_", "")


def _secret_type(value: object) -> bool:
    return _wire_name(value).startswith(_SECRET_TYPES)


def reject_secret_chat_rpc(method: str, payload: object) -> None:
    if _wire_name(method) in _SECRET_METHODS:
        raise PermissionError("secret chats are disabled in Hotaru")
    _check_payload(payload, 0)


def _check_payload(value: object, depth: int) -> None:
    if depth > _MAX_TL_DEPTH:
        raise PermissionError("MTProto payload nesting limit exceeded")
    if isinstance(value, dict):
        mapping = cast(dict[object, object], value)
        name = mapping.get("_")
        if _secret_type(name) or _wire_name(name) in _SECRET_METHODS:
            raise PermissionError("secret chats are disabled in Hotaru")
        for item in mapping.values():
            if isinstance(item, (dict, list, tuple)):
                child = cast(dict[object, object] | list[object] | tuple[object, ...], item)
                _check_payload(child, depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in cast(list[object] | tuple[object, ...], value):
            if isinstance(item, (dict, list, tuple)):
                child = cast(dict[object, object] | list[object] | tuple[object, ...], item)
                _check_payload(child, depth + 1)


def _is_secret_object(value: object) -> bool:
    return isinstance(value, dict) and _secret_type(cast(dict[object, object], value).get("_"))


def remove_secret_chat_data(value: object, *, _depth: int = 0) -> Any:
    if _depth > _MAX_TL_DEPTH or _is_secret_object(value):
        return None
    if isinstance(value, dict):
        return {
            key: remove_secret_chat_data(item, _depth=_depth + 1)
            for key, item in cast(dict[object, object], value).items()
            if key not in _SECRET_LISTS and not _is_secret_object(item)
        }
    if isinstance(value, (list, tuple)):
        items = (
            remove_secret_chat_data(item, _depth=_depth + 1)
            for item in cast(list[object] | tuple[object, ...], value)
            if not _is_secret_object(item)
        )
        return tuple(items) if isinstance(value, tuple) else list(items)
    return value


def install_secret_chat_policy(app: Any) -> None:
    mt = app.mt
    if mt is None:
        return
    core = app.core
    original = cast(Callable[..., Awaitable[Any]], core._mt_rpc)

    async def checked_call(act: str, **kwargs: Any) -> Any:
        reject_secret_chat_rpc(act, kwargs)
        return await original(act, **kwargs)

    def ignore_update(_update: dict[str, Any]) -> bool:
        return True

    def reject_manager() -> Never:
        raise PermissionError("secret chats are disabled in Hotaru")

    mt.secret_update_hook = ignore_update
    core._require_secret = reject_manager
    core._mt_rpc = checked_call
    mt.call = checked_call
