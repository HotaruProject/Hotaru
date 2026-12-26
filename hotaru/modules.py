from __future__ import annotations

import __future__
import ast
import hashlib
import html
import json
import os
import secrets
import shutil
import weakref
import re
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

from relay.firewall import trusted_scope
from hotaru_sdk.bundle import Bundle, MAGIC, MAX_ARCHIVE


class ModuleValidationError(ValueError):
    pass


def _object_dict() -> dict[str, object]:
    return {}


@dataclass(frozen=True)
class ModuleManifest:
    module_id: str
    version: str
    commands: tuple[str, ...]
    capabilities: tuple[str, ...]
    watchers: tuple[str, ...] = ()
    tasks: dict[str, dict[str, object]] | None = None
    aliases: dict[str, str] | None = None
    config_schema: dict[str, object] | None = None
    lexicon: dict[str, dict[str, object]] | None = None
    requires: tuple[str, ...] = ()
    after: tuple[str, ...] = ()
    inline_commands: tuple[str, ...] = ()
    rise: str = ""
    fade: str = ""
    template_fields: dict[str, dict[str, Any]] | None = None
    banner: str = ""
    bot_commands: tuple[str, ...] = ()
    name: str = ""
    developer: str = ""
    extensions: dict[str, Any] = field(default_factory=dict)
    source_format: str = ""
    source_suffix: str = ""
    original_source: str = ""
    sdk: bool = False

    @property
    def description(self) -> str:
        value = self.localized("en").get("description", "")
        return value if isinstance(value, str) else ""

    def __post_init__(self) -> Any:
        if not self.name:
            object.__setattr__(self, "name", self.module_id)
        if self.tasks is None:
            object.__setattr__(self, "tasks", {})
        if self.aliases is None:
            object.__setattr__(self, "aliases", {})
        if self.config_schema is None:
            object.__setattr__(self, "config_schema", {})
        if self.lexicon is None:
            object.__setattr__(self, "lexicon", {})

    def localized(self, language: str, fallback: str | None = None) -> dict[str, object]:
        if self.lexicon:
            selected = self.lexicon.get(language) or self.lexicon.get("en") or {}
        else:
            selected = _kernel_lexicon_lookup(self.module_id, language)
        result = dict(selected)
        if "description" not in result and fallback is not None:
            result["description"] = fallback
        return result

    def command_details(self, command: str, language: str, fallback: str | None = None) -> dict[str, str]:
        localized = self.localized(language)
        commands = localized.get("commands", {})
        value = cast('dict[str, object]', commands).get(command, _object_dict()) if isinstance(commands, dict) else _object_dict()
        details = cast('dict[object, object]', value) if isinstance(value, dict) else {}
        if "description" not in details:
            details = {"description": _kernel_command_description(self.module_id, command, language) or fallback, **details}
        return {key: value for key, value in cast('dict[object, object]', details).items() if isinstance(key, str) and isinstance(value, str)}


_kernel_lexicon_cache: object | None = None


def _kernel_lexicon() -> object:
    global _kernel_lexicon_cache
    if _kernel_lexicon_cache is None:
        from .i18n import Lexicon

        root = Path(__file__).resolve().parent
        bundled = root / "lexicon"
        _kernel_lexicon_cache = Lexicon(bundled if bundled.is_dir() else root.parent / "lexicon")
    return _kernel_lexicon_cache


def _kernel_lexicon_lookup(module_id: str, language: str) -> dict[str, object]:
    try:
        from .i18n import Lexicon

        payload = cast(Lexicon, _kernel_lexicon()).bundle(language)
        kernel = payload.get("kernel", {})
        block = cast('dict[str, object]', kernel).get(module_id) if isinstance(kernel, dict) else None
        if isinstance(block, dict):
            return cast('dict[str, object]', block)
    except Exception:
        pass
    return {}


def _kernel_command_description(module_id: str, command: str, language: str) -> str | None:
    try:
        from .i18n import Lexicon

        payload = cast(Lexicon, _kernel_lexicon()).bundle(language)
        kernel = payload.get("kernel", {})
        module_value = cast('dict[str, object]', kernel).get(module_id, _object_dict()) if isinstance(kernel, dict) else _object_dict()
        module = cast('dict[str, object]', module_value) if isinstance(module_value, dict) else {}
        commands_value = module.get("commands", {})
        commands = cast('dict[str, object]', commands_value) if isinstance(commands_value, dict) else {}
        entry = commands.get(command)
        if isinstance(entry, dict):
            description = cast('dict[str, object]', entry).get("description")
            if isinstance(description, str):
                return description
    except Exception:
        pass
    return None


@dataclass(frozen=True)
class LoadedModule:
    path: Path
    digest: str
    source: str
    manifest: ModuleManifest
    bundle: Bundle | None = None


class HmodLoader:
    def __init__(self, *, max_bytes: int = 100 * 1024 * 1024) -> None:
        if max_bytes < 1:
            raise ValueError("max_bytes must be positive")
        self.max_bytes = max_bytes
        self._packages: weakref.WeakValueDictionary[str, Bundle] = weakref.WeakValueDictionary()

    def _package(self, path: Path) -> LoadedModule:
        with path.open("rb") as stream:
            hasher = hashlib.sha256()
            while data := stream.read(1024 * 1024):
                hasher.update(data)
            digest = hasher.hexdigest()
        bundle = self._packages.get(digest)
        if bundle is None:
            base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
            bundle = Bundle(path, base.resolve() / "hotaru" / "module-deps" / "packages")
            if bundle.digest != digest:
                raise ModuleValidationError("Package changed during validation")
            self._packages[digest] = bundle
        manifest = replace(self._build_manifest(cast(dict[object, object], bundle.manifest)), sdk=True, source_format="hotaru.sdk@1", source_suffix=".hmod")
        return LoadedModule(path, digest, "sdk:" + secrets.token_urlsafe(24), manifest, bundle)

    def load(self, path: str | Path) -> LoadedModule:
        candidate = Path(path)
        self._validate_path(candidate)
        try:
            size = candidate.stat().st_size
        except OSError as exc:
            raise ModuleValidationError("module cannot be inspected") from exc
        with candidate.open("rb") as stream:
            packaged = stream.read(4) == MAGIC
        if packaged:
            if size > MAX_ARCHIVE:
                raise ModuleValidationError("SDK package exceeds 512 MiB")
            try:
                return self._package(candidate)
            except Exception as exc:
                raise ModuleValidationError(f"Invalid SDK package: {exc}") from exc
        if size > self.max_bytes:
            raise ModuleValidationError("module exceeds the size limit")
        try:
            source = candidate.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise ModuleValidationError("module is not valid UTF-8") from exc
        try:
            tree = ast.parse(source, filename=str(candidate), mode="exec")
            manifest = self._manifest(tree)
            for definition in (manifest.template_fields or {}).values():
                if "provider" in definition:
                    target = "template_" + definition["provider"]
                    handlers = [node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == target]
                    if len(handlers) != 1 or len(handlers[0].args.args) != 1 or handlers[0].args.vararg or handlers[0].args.kwarg or handlers[0].args.kwonlyargs:
                        raise ModuleValidationError(f"{target}: expected async def {target}(ctx)")
            compile(tree, str(candidate), "exec", flags=__future__.annotations.compiler_flag, dont_inherit=True)
        except ModuleValidationError:
            raise
        except (SyntaxError, ValueError, TypeError) as exc:
            raise ModuleValidationError("module failed validation") from exc
        digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
        return LoadedModule(candidate, digest, source, manifest)

    def _validate_path(self, path: Path) -> None:
        if path.suffix != ".hmod":
            raise ModuleValidationError("module must use the .hmod extension")
        if path.is_symlink() or not path.is_file():
            raise ModuleValidationError("module path must be a regular file")

    @staticmethod
    def _manifest(tree: ast.Module) -> ModuleManifest:
        if not tree.body or not isinstance(tree.body[0], (ast.Assign, ast.AnnAssign)):
            raise ModuleValidationError("HOTARU must be the first statement")
        statement = tree.body[0]
        if isinstance(statement, ast.Assign):
            if len(statement.targets) != 1 or not isinstance(statement.targets[0], ast.Name):
                raise ModuleValidationError("first statement must assign HOTARU")
            if statement.targets[0].id != "HOTARU":
                raise ModuleValidationError("first statement must assign HOTARU")
            value = statement.value
        else:
            if not isinstance(statement.target, ast.Name) or statement.target.id != "HOTARU":
                raise ModuleValidationError("first statement must assign HOTARU")
            value = statement.value
        try:
            if value is None:
                raise ModuleValidationError("HOTARU must be a literal mapping")
            raw = ast.literal_eval(value)
        except (ValueError, TypeError) as exc:
            raise ModuleValidationError("HOTARU must be a literal mapping") from exc
        if not isinstance(raw, dict):
            raise ModuleValidationError("HOTARU must be a mapping")
        return HmodLoader._build_manifest(cast('dict[object, object]', raw))

    @staticmethod
    def _build_manifest(raw: dict[object, object]) -> ModuleManifest:
        required = ("id", "version", "commands", "capabilities")
        if any(key not in raw for key in required):
            raise ModuleValidationError("manifest is missing required fields")
        module_id = str(raw["id"]).strip()
        version = raw["version"]
        commands = raw["commands"]
        capabilities = raw["capabilities"]
        name_val = raw.get("name")
        name = str(name_val).strip() if isinstance(name_val, str) and name_val.strip() else module_id
        if not module_id or len(module_id) > 128 or "/" in module_id or "\\" in module_id or "\x00" in module_id:
            raise ModuleValidationError("manifest id is invalid")
        if not isinstance(version, str) or not version:
            raise ModuleValidationError("manifest version is invalid")
        if not HmodLoader._strings(commands) or not HmodLoader._strings(capabilities):
            raise ModuleValidationError("manifest lists must contain strings")
        for cmd in cast('list[str]', commands):
            if not cmd or any(c.isspace() for c in cmd):
                raise ModuleValidationError(f"manifest command is invalid: {cmd}")

        watchers = raw.get("watchers", [])
        if not HmodLoader._strings(watchers):
            raise ModuleValidationError("manifest watchers must contain strings")

        tasks = raw.get("tasks", {})
        if not isinstance(tasks, dict):
            raise ModuleValidationError("manifest tasks must be a dictionary")

        aliases = raw.get("aliases", {})
        if not isinstance(aliases, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in cast('dict[object, object]', aliases).items()):
            raise ModuleValidationError("manifest aliases must be a string to string dictionary")

        config_schema = raw.get("config_schema", {})
        if not isinstance(config_schema, dict):
            raise ModuleValidationError("manifest config_schema must be a dictionary")

        from .config import ConfigSchema, ConfigValidationError

        try:
            ConfigSchema.from_manifest(config_schema)
        except (ConfigValidationError, ValueError, TypeError) as exc:
            raise ModuleValidationError(f"manifest config_schema: {exc}") from exc

        translations = raw.get("lexicon", raw.get("translations", {}))
        if not isinstance(translations, dict):
            raise ModuleValidationError("manifest lexicon must be a dictionary")
        
        requires = raw.get("requires", [])
        if not HmodLoader._strings(requires):
            raise ModuleValidationError("manifest requires must contain strings")

        after = raw.get("after", [])
        if not HmodLoader._strings(after):
            raise ModuleValidationError("manifest after must contain module ids")
        for dep in cast('list[str]', after):
            if not dep or "/" in dep or "\\" in dep:
                raise ModuleValidationError(f"manifest after entry is invalid: {dep}")

        inline_commands = raw.get("inline_commands", [])
        if not HmodLoader._strings(inline_commands):
            raise ModuleValidationError("manifest inline_commands must contain strings")
        for inline_name in cast('list[str]', inline_commands):
            if not inline_name or any(c.isspace() for c in inline_name):
                raise ModuleValidationError(f"manifest inline command is invalid: {inline_name}")

        rise = raw.get("rise", "")
        if not isinstance(rise, str):
            raise ModuleValidationError("manifest rise must be a string")
        if rise and any(c.isspace() for c in rise):
            raise ModuleValidationError("manifest rise is invalid")

        fade = raw.get("fade", "")
        if not isinstance(fade, str):
            raise ModuleValidationError("manifest fade must be a string")
        if fade and any(c.isspace() for c in fade):
            raise ModuleValidationError("manifest fade is invalid")

        developer_val = raw.get("developer", "")
        developer = developer_val.strip()[:128] if isinstance(developer_val, str) else ""

        banner = raw.get("banner", "")
        if not isinstance(banner, str):
            raise ModuleValidationError("manifest banner must be a string")
        banner = banner.strip()

        bot_commands = raw.get("bot_commands", [])
        if not HmodLoader._strings(bot_commands):
            raise ModuleValidationError("manifest bot_commands must contain strings")
        if banner and not (banner.startswith("https://") or banner.startswith("http://")):
            raise ModuleValidationError("manifest banner must be a valid URL")
        for language, translation in cast('dict[object, object]', translations).items():
            if not isinstance(language, str) or not re.fullmatch(r"[A-Za-z]{2,8}(?:[-_][A-Za-z0-9]{1,8})*", language) or not isinstance(translation, dict):
                raise ModuleValidationError("manifest translations are invalid")
            if "description" in translation and not isinstance(translation["description"], str):
                raise ModuleValidationError("manifest translation description is invalid")
            translated_commands = cast('dict[str, object]', translation).get("commands", {})
            if not isinstance(translated_commands, dict):
                raise ModuleValidationError("manifest translation commands are invalid")
            if not set(cast('dict[object, object]', translated_commands)).issubset(set(cast('list[str]', commands))):
                raise ModuleValidationError("manifest translation contains an unknown command")
            translated_inline = cast('dict[str, object]', translation).get("inline_commands", {})
            if not isinstance(translated_inline, dict):
                raise ModuleValidationError("manifest translation inline commands are invalid")
            if not set(cast('dict[object, object]', translated_inline)).issubset(set(cast('list[object]', raw.get("inline_commands", [])))):
                raise ModuleValidationError("manifest translation contains an unknown inline command")
            for inline_name, meta in cast('dict[object, object]', translated_inline).items():
                if not isinstance(inline_name, str) or not isinstance(meta, dict):
                    raise ModuleValidationError("manifest inline command translation is invalid")
                for meta_key, meta_value in cast('dict[object, object]', meta).items():
                    if meta_key not in {"title", "description", "message", "thumb_url"} or not isinstance(meta_value, str):
                        raise ModuleValidationError("manifest inline command translation values are invalid")
            for command, details in cast('dict[object, object]', translated_commands).items():
                if not isinstance(command, str) or not isinstance(details, dict):
                    raise ModuleValidationError("manifest command translation is invalid")
                if any(not isinstance(value, str) for value in cast('dict[object, object]', details).values()):
                    raise ModuleValidationError("manifest command translation values are invalid")

        from relay.toolkit import template_fields, template_render

        publications: dict[str, dict[str, Any]] = {}
        published = raw.get("template_fields", {})
        if not isinstance(published, dict) or len(cast('dict[object, object]', published)) > 64:
            raise ModuleValidationError("manifest template_fields must contain at most 64 fields")
        if published and module_id == "hotaru":
            raise ModuleValidationError("hotaru template namespace is reserved")
        for name, entry in cast('dict[object, object]', published).items():
            if not isinstance(name, str) or "/" in name or not isinstance(entry, dict):
                raise ModuleValidationError("invalid published template field")
            definition = dict(cast('dict[str, Any]', entry))
            scope = definition.pop("scope", "private")
            consumers = definition.pop("modules", [])
            if scope not in ("private", "shared", "global") or not isinstance(consumers, list):
                raise ModuleValidationError("template scope must be private/shared/global")
            consumers = cast("list[object]", consumers)
            if scope == "shared":
                if not consumers or len(consumers) > 64 or any(not isinstance(item, str) or not item or "/" in item or "\\" in item for item in consumers):
                    raise ModuleValidationError("shared template fields require module IDs")
            elif consumers:
                raise ModuleValidationError("modules requires shared scope")
            provider = definition.pop("provider", None)
            has_value = "value" in definition
            value = definition.pop("value", None)
            if has_value == (provider is not None):
                raise ModuleValidationError("template field requires exactly one value or provider")
            if provider is not None and (not isinstance(provider, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", provider)):
                raise ModuleValidationError("invalid template provider name")
            try:
                metadata = template_fields({name: definition})[name]
                if has_value:
                    template_render("{" + name + "}", {name: metadata}, {name: value})
            except ValueError as exc:
                raise ModuleValidationError(str(exc)) from exc
            publications[name] = dict(metadata, scope=scope, modules=consumers)
            publications[name]["value" if has_value else "provider"] = value if has_value else provider

        from .kernel_formats import source_info
        from .microkernel import CONTROL, requirements
        try:
            extensions = requirements(raw.get("extensions", {}))
            if any(x.get("publish") or x.get("subscribe") for x in extensions.values()) and "events" not in cast(list[str], capabilities):
                raise ModuleValidationError("Event channels require the events capability")
            fmt, suffix, original = source_info(raw.get("source"))
        except ValueError as exc:
            raise ModuleValidationError(str(exc)) from exc
        if any(cmd.casefold() in CONTROL for cmd in cast(list[str], commands)):
            raise ModuleValidationError("kernel control command is reserved")
        return ModuleManifest(
            module_id,
            version,
            tuple(cast("list[str]", commands)),
            tuple(cast("list[str]", capabilities)),
            tuple(cast("list[str]", watchers)),
            cast("dict[str, dict[str, object]]", tasks),
            cast("dict[str, str]", aliases),
            cast("dict[str, object]", config_schema),
            cast("dict[str, dict[str, object]]", translations),
            tuple(cast("list[str]", requires)),
            tuple(cast("list[str]", after)),
            tuple(cast("list[str]", inline_commands)),
            rise,
            fade,
            publications,
            banner,
            tuple(cast("list[str]", bot_commands)),
            name=name,
            developer=developer,
            extensions=extensions,
            source_format=fmt,
            source_suffix=suffix,
            original_source=original,
        )

    @staticmethod
    def _strings(value: object) -> bool:
        return isinstance(value, list) and all(isinstance(item, str) and item for item in cast('list[object]', value))


class ModuleFetchError(ValueError):
    pass


def extract_blob_content(content_bytes: bytes, url: str | None = None) -> bytes:
    try:
        text = content_bytes.decode("utf-8", errors="replace")
    except Exception:
        return content_bytes
    if not any(token in text[:500].lower() for token in ("<!doctype", "<html", "<head", "<body")):
        return content_bytes

    scripts = re.findall(r"<script[^>]*type=[\"']application/json[\"'][^>]*>(.*?)</script>", text, re.DOTALL)
    for s in scripts:
        if "rawLines" in s or "rawBlobUrl" in s or "raw_path" in s:
            try:
                d = cast('dict[str, Any]', json.loads(s))
                def find_key(obj: Any, key: str) -> Any:
                    if isinstance(obj, dict):
                        for k, v in cast('dict[str, Any]', obj).items():
                            if k == key:
                                return v
                            res = find_key(v, key)
                            if res is not None:
                                return res
                    elif isinstance(obj, list):
                        for v in cast('list[Any]', obj):
                            res = find_key(v, key)
                            if res is not None:
                                return res
                    return None
                rl = find_key(d, "rawLines")
                if isinstance(rl, list) and rl:
                    return "\n".join(str(line) for line in cast('list[Any]', rl)).encode("utf-8")
                ru = find_key(d, "rawBlobUrl") or find_key(d, "raw_path")
                if isinstance(ru, str) and ru:
                    target_ru = ru
                    if url and target_ru.startswith("/"):
                        target_ru = urllib.parse.urljoin(url, target_ru)
                    return fetch_url_content(target_ru)
            except Exception:
                pass

    match_url = re.search(r'["\'](?:rawBlobUrl|raw_path)["\']\s*:\s*["\']([^"\']+)["\']', text)
    if match_url:
        target_url = match_url.group(1).replace("\\/", "/")
        if url and target_url.startswith("/"):
            target_url = urllib.parse.urljoin(url, target_url)
        try:
            return fetch_url_content(target_url)
        except Exception:
            pass

    match_raw_link = re.search(r'<a[^>]+href="([^"]+/(?:raw|plain)/[^"]+)"', text, re.IGNORECASE)
    if match_raw_link:
        target_link = match_raw_link.group(1)
        if url and target_link.startswith("/"):
            target_link = urllib.parse.urljoin(url, target_link)
        try:
            return fetch_url_content(target_link)
        except Exception:
            pass

    td_lines = re.findall(r'<td[^>]*class="[^"]*blob-code[^"]*"[^>]*>(.*?)</td>', text, re.DOTALL)
    if td_lines:
        clean_lines = [html.unescape(re.sub(r'<[^>]+>', '', line)).rstrip("\r\n") for line in td_lines]
        combined = "\n".join(clean_lines).strip()
        if "HOTARU = " in combined or combined.startswith("{") or combined.startswith("import ") or combined.startswith("from "):
            return combined.encode("utf-8")

    for tag in ("textarea", "code", "pre"):
        matches = re.findall(rf"<{tag}[^>]*>(.*?)</{tag}>", text, re.DOTALL | re.IGNORECASE)
        for m in matches:
            decoded = html.unescape(m).strip()
            if "HOTARU = " in decoded or decoded.startswith("{") or decoded.startswith("import ") or decoded.startswith("from "):
                return decoded.encode("utf-8")

    return content_bytes


def fetch_url_content(url: str, *, timeout: float = 15.0, max_bytes: int = 20 * 1024 * 1024, package_path: Path | None = None) -> bytes:
    current_url = ModuleStager.normalize_url(url)
    data = b""
    for _ in range(10):
        req = urllib.request.Request(
            current_url,
            headers={
                "Accept": "*/*",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 Hotaru/1.0",
            },
            method="GET",
        )
        with trusted_scope():
            try:
                with urllib.request.urlopen(req, timeout=timeout) as response:
                    final_url = str(response.geturl())
                    if final_url != current_url:
                        norm = ModuleStager.normalize_url(final_url)
                        if norm != final_url:
                            current_url = norm
                            continue
                    content_length = response.headers.get("Content-Length")
                    head = response.read(4) if package_path is not None else b""
                    if package_path is not None and head == MAGIC:
                        if content_length and int(content_length) > MAX_ARCHIVE:
                            raise ModuleFetchError("SDK package exceeds 512 MiB")
                        with package_path.open("xb") as out:
                            out.write(head)
                            while chunk := response.read(1024 * 1024):
                                if out.tell() + len(chunk) > MAX_ARCHIVE:
                                    raise ModuleFetchError("SDK package exceeds 512 MiB")
                                out.write(chunk)
                        return b""
                    if content_length is not None and int(content_length) > max_bytes:
                        raise ModuleFetchError("download exceeds the size limit")
                    data = head + response.read(max_bytes + 1)
                    if len(data) > max_bytes:
                        raise ModuleFetchError("download exceeds the size limit")
                    break
            except urllib.error.HTTPError as exc:
                if exc.code in (301, 302, 303, 307, 308):
                    location = exc.headers.get("Location")
                    if location:
                        current_url = ModuleStager.normalize_url(urllib.parse.urljoin(current_url, location))
                        continue
                raise ModuleFetchError(f"download failed with status {exc.code}") from exc
            except (OSError, urllib.error.URLError) as exc:
                raise ModuleFetchError("download failed") from exc

    return extract_blob_content(data, current_url)


class ModuleStager:
    def __init__(self, loader: HmodLoader | None = None) -> None:
        self.loader = loader or HmodLoader()

    @staticmethod
    def normalize_url(value: str) -> str:
        parsed = urllib.parse.urlparse(value)
        try:
            _ = parsed.port
        except ValueError as exc:
            raise ModuleFetchError("module URL must be a valid URL") from exc
        if parsed.scheme not in ("https", "http") or parsed.username or parsed.password:
            raise ModuleFetchError("module URL must be a valid HTTP or HTTPS URL")
        host = (parsed.hostname or "").casefold()
        if not host:
            raise ModuleFetchError("module URL must contain a host")
        parts = [urllib.parse.unquote(part) for part in parsed.path.split("/") if part]
        if any(part in {".", ".."} or "\\" in part for part in parts):
            raise ModuleFetchError("module URL path is unsafe")
        if host == "github.com" and len(parts) >= 4 and parts[2] in ("blob", "raw"):
            owner, repo, _, *rest = parts
            return "https://raw.githubusercontent.com/" + "/".join([owner, repo, *rest])
        if host == "gist.github.com" and len(parts) >= 2 and parts[-1] != "raw":
            return f"https://gist.githubusercontent.com/{'/'.join(parts)}/raw"
        if host in ("gitlab.com", "invent.kde.org") or "gitlab" in host:
            if "-/blob" in parsed.path:
                return value.replace("-/blob/", "-/raw/")
        if host == "bitbucket.org" and len(parts) >= 4 and parts[2] == "src":
            owner, repo, _, *rest = parts
            return "https://bitbucket.org/" + "/".join([owner, repo, "raw", *rest])
        if host == "pastebin.com" and len(parts) == 1 and parts[0] != "raw":
            return f"https://pastebin.com/raw/{parts[0]}"
        if host == "rentry.co" and len(parts) == 1 and parts[0] != "raw":
            return f"https://rentry.co/{parts[0]}/raw"
        if host in ("hastebin.com", "haste.tunnels.msm.io") and len(parts) >= 1 and parts[0] != "raw":
            return f"https://hastebin.com/raw/{parts[0]}"
        if host in ("ghostbin.com", "ghostbin.me") and len(parts) >= 1 and parts[-1] != "raw":
            return f"https://ghostbin.com/{parts[0]}/raw"
        if host == "dpaste.org" and len(parts) >= 1 and not parts[0].endswith(".txt"):
            return f"https://dpaste.org/{parts[0]}.txt"
        return value

    def stage_url(self, value: str, destination: str | Path, *, timeout: float = 10.0) -> LoadedModule:
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        data = fetch_url_content(value, timeout=timeout, max_bytes=self.loader.max_bytes)
        fd, temporary = tempfile.mkstemp(prefix=".hotaru-source-", suffix=".hmod")
        path = Path(temporary)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.chmod(path, 0o600)
            return self.stage(path, destination)
        finally:
            path.unlink(missing_ok=True)

    def stage_text(self, source: str, destination: str | Path) -> LoadedModule:
        fd, temporary = tempfile.mkstemp(prefix=".hotaru-source-", suffix=".hmod")
        path = Path(temporary)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(source)
            os.chmod(path, 0o600)
            return self.stage(path, destination)
        finally:
            path.unlink(missing_ok=True)

    def stage(self, source: str | Path, destination: str | Path) -> LoadedModule:
        return self.commit(self.loader.load(source), destination)

    def commit(self, loaded: LoadedModule, destination: str | Path) -> LoadedModule:
        from .registry import KERNEL_MODULES

        if loaded.manifest.module_id in KERNEL_MODULES:
            raise ModuleValidationError("kernel module identity is reserved")
        root = Path(destination)
        if root.exists():
            if root.is_symlink() or not root.is_dir():
                raise ModuleValidationError("staging destination must be a regular directory")
        else:
            root.mkdir(parents=True, exist_ok=True)
        os.chmod(root, 0o700)
        fd, temporary = tempfile.mkstemp(prefix=".hotaru-module-", suffix=".hmod", dir=root)
        temporary_path = Path(temporary)
        try:
            with os.fdopen(fd, "wb") as handle:
                if loaded.bundle:
                    with loaded.bundle.archive.open("rb") as stream:
                        shutil.copyfileobj(stream, handle, 1024 * 1024)
                else:
                    handle.write(loaded.source.encode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary_path, 0o600)
            target = root / f"{loaded.manifest.module_id}.hmod"
            os.replace(temporary_path, target)
            return replace(loaded, path=target)
        finally:
            temporary_path.unlink(missing_ok=True)


class ModuleCatalog:
    def __init__(self, loader: HmodLoader | None = None) -> None:
        self.loader = loader or HmodLoader()
        self._items: dict[str, LoadedModule] = {}

    def discover(self, root: str | Path) -> tuple[LoadedModule, ...]:
        directory = Path(root)
        if not directory.is_dir():
            return ()
        found: list[LoadedModule] = []
        for path in sorted(directory.glob("*.hmod")):
            loaded = self.loader.load(path)
            if loaded.manifest.module_id in self._items or any(
                item.manifest.module_id == loaded.manifest.module_id for item in found
            ):
                raise ModuleValidationError("duplicate module id")
            found.append(loaded)
        for loaded in found:
            self._items[loaded.manifest.module_id] = loaded
        return tuple(found)

    def get(self, module_id: str) -> LoadedModule | None:
        return self._items.get(module_id)

    def items(self) -> tuple[LoadedModule, ...]:
        return tuple(self._items.values())
