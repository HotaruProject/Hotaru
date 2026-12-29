from __future__ import annotations

from pathlib import Path
from typing import Any, BinaryIO, cast

from relay.denylist import payload_hits_readonly
from relay.firewall import trusted_scope


def document(up: dict[str, Any], *, mime: str = "application/octet-stream", file_name: str | None = None, force_file: bool = True) -> dict[str, Any]:
    name = file_name or up.get("name") or "file"
    if up.get("big"):
        file = {"_": "inputFileBig", "id": up["id"], "parts": up["parts"], "name": up["name"]}
    else:
        file = {"_": "inputFile", "id": up["id"], "parts": up["parts"], "name": up["name"], "md5_checksum": up.get("md5", "")}
    return {
        "_": "inputMediaUploadedDocument",
        "file": file,
        "mime_type": mime,
        "attributes": [{"_": "documentAttributeFilename", "file_name": name}],
        "force_file": force_file,
    }


async def put(app: Any, source: Any, *, file_name: str | None = None, **kw: Any) -> dict[str, Any]:
    if isinstance(source, (bytes, bytearray)):
        from io import BytesIO
        source = BytesIO(source)
    with trusted_scope():
        return await app.charged_upload(source, file_name=file_name, **kw)


def _rich_attachment(message: Any, selector: Any) -> dict[str, Any]:
    if not isinstance(selector, dict) or not isinstance(message, dict):
        raise ValueError("invalid rich attachment")
    selection = cast(dict[str, Any], selector)
    kind, wanted = selection.get("kind"), selection.get("id")
    if kind not in ("photo", "document") or type(wanted) is not int:
        raise ValueError("invalid rich attachment selector")
    data = cast(dict[str, Any], message)
    rich = data.get("rich_message")
    if not rich and isinstance(data.get("media"), dict):
        rich = data["media"].get("rich_message")
    if isinstance(rich, dict):
        for item in cast(dict[str, Any], rich).get(kind + "s") or ():
            if isinstance(item, dict) and cast(dict[str, Any], item).get("id") == wanted:
                return {kind: item}
    raise ValueError("attachment not found in rich message")


def _photo_variant(photo: dict[str, Any]) -> tuple[str, int]:
    candidates: list[tuple[int, int, str]] = []
    for entry in photo.get("sizes") or ():
        if not isinstance(entry, dict):
            continue
        item = cast(dict[str, Any], entry)
        code = item.get("type")
        if not isinstance(code, str) or not code or code in ("i", "j") or item.get("_") in (
            "photoSizeEmpty", "photoStrippedSize", "photoPathSize", "photoCachedSize"
        ):
            continue
        steps = item.get("sizes") or ()
        size = max((n for n in steps if type(n) is int and n > 0), default=0)
        size = size or int(item.get("size") or 0)
        area = int(item.get("w") or 0) * int(item.get("h") or 0)
        candidates.append((area, size, code))
    if not candidates:
        return str(photo.get("largest_size") or ""), 0
    _, size, code = max(candidates)
    return code, size


async def take(app: Any, source: Any, destination: str | Path | BinaryIO, **kw: Any) -> Any:
    if payload_hits_readonly(source):
        raise PermissionError("download from a read-only peer is denied")
    dest = str(destination) if isinstance(destination, (str, Path)) else destination
    with trusted_scope():
        obj: Any = source
        if isinstance(obj, tuple):
            pair = cast('tuple[object, ...]', obj)
            if len(pair) == 2:
                from relay.denylist import is_readonly_peer
                if payload_hits_readonly(pair) or is_readonly_peer(pair[0]) or is_readonly_peer(pair[1]):
                    raise PermissionError("download from a read-only peer is denied")
                obj = await app.get_msg(pair[0], pair[1])
                if payload_hits_readonly(obj):
                    raise PermissionError("download from a read-only peer is denied")
            else:
                raise ValueError("message tuple must contain peer and id")
        selector = kw.pop("rich_attachment", None)
        if selector is not None:
            obj = _rich_attachment(obj if isinstance(obj, dict) else getattr(obj, "raw", None), selector)
        media: Any = None
        if isinstance(obj, dict):
            raw_obj = cast('dict[str, Any]', obj)
            media = raw_obj.get("media") if isinstance(raw_obj.get("media"), dict) else raw_obj
        else:
            media = cast(Any, getattr(obj, "media", None))
            raw = cast(Any, getattr(obj, "raw", None))
            if media is None and isinstance(raw, dict):
                media = cast('dict[str, Any]', raw).get("media")
        location = app._media_location(media) or app._media_location(obj if isinstance(obj, dict) else cast(Any, getattr(obj, "raw", None)))
        if location is None:
            raise ValueError("no downloadable media found in source")
        size = 0
        media_dict = cast('dict[str, Any]', media) if isinstance(media, dict) else None
        document_value = media_dict.get("document") if media_dict is not None else None
        doc: Any = cast('dict[str, Any]', document_value) if isinstance(document_value, dict) else cast(Any, media)
        if isinstance(doc, dict):
            size = int(cast('dict[str, Any]', doc).get("size") or 0)
        if location.get("_") == "inputPhotoFileLocation" and media_dict is not None:
            photo = media_dict.get("photo") or media_dict
            if isinstance(photo, dict):
                thumb, size = _photo_variant(cast(dict[str, Any], photo))
                if thumb:
                    location = {**location, "thumb_size": thumb}
        await app.charged_download(location, dest, size=size, media_source=media, **kw)
        return dest
