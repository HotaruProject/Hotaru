from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import inspect
import json
import logging
import os
import secrets
import stat
import shutil
import sqlite3
import tempfile
import zipfile
import struct
import zlib
from dataclasses import dataclass
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Awaitable, Callable, TypeVar, TypedDict, cast

from nacl.bindings import (
    crypto_secretstream_xchacha20poly1305_state as Stream,
    crypto_secretstream_xchacha20poly1305_init_push as stream_writer,
    crypto_secretstream_xchacha20poly1305_init_pull as stream_reader,
    crypto_secretstream_xchacha20poly1305_push as push,
    crypto_secretstream_xchacha20poly1305_pull as pull,
    crypto_secretstream_xchacha20poly1305_TAG_FINAL as FINAL,
    crypto_secretstream_xchacha20poly1305_HEADERBYTES as HEADER,
    crypto_secretstream_xchacha20poly1305_ABYTES as OVERHEAD,
)
from hotaru_sdk.bundle import MAGIC as PACKAGE, MAX_ARCHIVE

from goygram.ext import aes_gcm_decrypt, aes_gcm_encrypt

from .modules import HmodLoader, ModuleValidationError

T = TypeVar("T")
STREAM = b"HBK4"
CHUNK = 1024 * 1024
STREAM_LIMIT = 2 * 1024 * CHUNK
MAGIC = b"HBK3"
MAGIC_V2 = b"HBK2"
NONCE_SIZE = 12
KEY_CONTEXT = b"hotaru-backup-v1"

log = logging.getLogger(__name__)


class BackupError(ValueError):
    pass


class DryRunResult(TypedDict):
    format: int
    files: tuple[str, ...]
    metadata: dict[str, object]


@dataclass(frozen=True)
class RestorePlan:
    archive: Path
    files: tuple[str, ...]
    metadata: dict[str, object]


class BackupService:
    def __init__(self, *, max_bytes: int = 64 * 1024 * 1024) -> None:
        if max_bytes < 1:
            raise ValueError("max_bytes must be positive")
        self.max_bytes = max_bytes

    def create(
        self,
        output: str | Path,
        *,
        state_path: str | Path | None = None,
        module_paths: Sequence[str | Path] = (),
        metadata: dict[str, object] | None = None,
        key: str | bytes | None = None,
    ) -> Path:
        files: list[tuple[str, Path]] = []
        snapshot: Path | None = None
        if state_path is not None:
            state = self._regular(Path(state_path))
            snapshot = self._snapshot_state(state, dir=state.parent)
            files.append(("state/state.sqlite3", snapshot))
        for path in sorted((Path(item) for item in module_paths), key=lambda item: str(item)):
            module = self._regular(path)
            if module.suffix != ".hmod":
                raise BackupError("backup accepts only .hmod modules")
            files.append((f"modules/{module.name}", module))
        if not files:
            raise BackupError("backup requires state or modules")
        self._validate_metadata(metadata or {})
        manifest = {
            "format": 1,
            "metadata": metadata or {},
            "files": {
                name: {"sha256": self._digest(path), "size": path.stat().st_size}
                for name, path in files
            },
        }
        destination = Path(output)
        destination.parent.mkdir(parents=True, exist_ok=True)
        fd, sealed = tempfile.mkstemp(prefix=".hotaru-", suffix=".hbk", dir=destination.parent)
        os.close(fd)
        sealed_path = Path(sealed)
        try:
            for name, _ in files:
                self._validate_name(name)
            if len({name for name, _ in files}) != len(files):
                raise BackupError("backup contains duplicate paths")
            if any(name.startswith("modules/") and self._header(path) == PACKAGE for name, path in files):
                self._write_stream(sealed_path, files, manifest, key)
                os.replace(sealed_path, destination)
                return destination
            if sum(path.stat().st_size for _, path in files) > self.max_bytes:
                raise BackupError("backup exceeds the expanded size limit")
            raw_entries: list[tuple[str, bytes]] = [(name, path.read_bytes()) for name, path in files]
            if sum(len(data) for _, data in raw_entries) > self.max_bytes:
                raise BackupError("backup exceeds the expanded size limit")
            packed = self._pack_container(manifest, raw_entries)
            if len(packed) > self.max_bytes:
                raise BackupError("backup exceeds the size limit")
            nonce = secrets.token_bytes(NONCE_SIZE)
            try:
                ciphertext = aes_gcm_encrypt(self._key(key), nonce, packed, MAGIC)
            except Exception as exc:
                log.error("backup encryption failed for %s: %s: %s", destination, type(exc).__name__, exc)
                raise BackupError(f"backup encryption failed: {type(exc).__name__}: {exc}") from exc
            sealed_path.write_bytes(MAGIC + nonce + ciphertext)
            if sealed_path.stat().st_size > self.max_bytes:
                raise BackupError("backup exceeds the size limit")
            os.replace(sealed_path, destination)
            destination.chmod(0o600)
            log.info("backup created at %s (%d bytes)", destination, destination.stat().st_size)
            return destination
        finally:
            sealed_path.unlink(missing_ok=True)
            if snapshot is not None:
                snapshot.unlink(missing_ok=True)

    @staticmethod
    def _pack_container(manifest: Mapping[str, object], files: Sequence[tuple[str, bytes]]) -> bytes:
        manifest_bytes = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
        out = bytearray()
        out.extend(struct.pack(">BBI", 1, 1, len(manifest_bytes)))
        out.extend(manifest_bytes)
        out.extend(struct.pack(">I", len(files)))
        for name, data in files:
            name_bytes = name.encode("utf-8")
            comp = zlib.compress(data, level=9)
            sha = hashlib.sha256(data).digest()
            out.extend(struct.pack(">H", len(name_bytes)))
            out.extend(name_bytes)
            out.extend(struct.pack(">QQ32s", len(data), len(comp), sha))
            out.extend(comp)
        return bytes(out)

    @staticmethod
    def _validate_name(name: str) -> None:
        if "\x00" in name or "\\" in name or not (
            name == "state/state.sqlite3"
            or (name.startswith("modules/") and name.count("/") == 1 and Path(name).suffix == ".hmod")
        ):
            raise BackupError("backup contains an unsafe path")

    def _unpack_container(self, raw: bytes) -> tuple[dict[str, object], dict[str, bytes]]:
        if len(raw) < 6:
            raise BackupError("backup container header is truncated")
        version, compression, mlen = struct.unpack_from(">BBI", raw, 0)
        if (version, compression) != (1, 1):
            raise BackupError("backup container format is unsupported")
        pos = 6
        if len(raw) < pos + mlen + 4:
            raise BackupError("backup manifest is truncated")
        try:
            decoded = cast(object, json.loads(raw[pos:pos + mlen].decode("utf-8")))
        except (ValueError, UnicodeError) as exc:
            raise BackupError("backup manifest is invalid") from exc
        if not isinstance(decoded, dict):
            raise BackupError("backup manifest is unsupported")
        manifest = cast('dict[str, object]', decoded)
        records_value = manifest.get("files")
        if manifest.get("format") != 1 or not isinstance(records_value, dict):
            raise BackupError("backup manifest is unsupported")
        records = cast('dict[str, object]', records_value)
        pos += mlen
        nfiles, = struct.unpack_from(">I", raw, pos)
        pos += 4
        files: dict[str, bytes] = {}
        remaining = self.max_bytes
        for _ in range(nfiles):
            if len(raw) < pos + 2:
                raise BackupError("backup record is truncated")
            nlen, = struct.unpack_from(">H", raw, pos)
            pos += 2
            if len(raw) < pos + nlen + 48:
                raise BackupError("backup record metadata is truncated")
            try:
                name = raw[pos:pos + nlen].decode("utf-8")
            except UnicodeError as exc:
                raise BackupError("backup contains an invalid filename") from exc
            self._validate_name(name)
            if name in files:
                raise BackupError("backup contains duplicate paths")
            pos += nlen
            orig_len, comp_len, sha = struct.unpack_from(">QQ32s", raw, pos)
            pos += 48
            if len(raw) < pos + comp_len:
                raise BackupError("backup record payload is truncated")
            comp_data = raw[pos:pos + comp_len]
            pos += comp_len
            if orig_len > remaining:
                raise BackupError("backup exceeds the expanded size limit")
            decoder = zlib.decompressobj()
            try:
                decomp = decoder.decompress(comp_data, orig_len + 1)
            except zlib.error as exc:
                raise BackupError("backup record compression is invalid") from exc
            if len(decomp) > orig_len:
                raise BackupError("backup record exceeds its declared size")
            if not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
                raise BackupError("backup record compression is invalid")
            if len(decomp) != orig_len or hashlib.sha256(decomp).digest() != sha:
                raise BackupError(f"checksum verification failed for {name}")
            record_value = records.get(name)
            record = cast('dict[str, object]', record_value) if isinstance(record_value, dict) else None
            if record is None or len(decomp) != record.get("size") or hashlib.sha256(decomp).hexdigest() != record.get("sha256"):
                raise BackupError("backup manifest does not match archive")
            remaining -= len(decomp)
            files[name] = decomp
        if pos != len(raw) or not files or set(files) != set(records):
            raise BackupError("backup manifest does not match archive")
        self._validate_metadata(manifest.get("metadata", {}))
        for name, data in files.items():
            if name == "state/state.sqlite3":
                self._validate_state(data)
            else:
                self._validate_module(data)
        return manifest, files

    @staticmethod
    def _header(path: Path) -> bytes:
        with path.open("rb") as stream:
            return stream.read(4)

    def _write_stream(self, output: Path, files: list[tuple[str, Path]], manifest: Any, key: str | bytes | None) -> None:
        encoded = json.dumps(manifest, separators=(",", ":")).encode()
        if len(encoded) > CHUNK or sum(p.stat().st_size for _, p in files) > STREAM_LIMIT:
            raise BackupError("SDK backup exceeds size limit")
        state = Stream()
        with output.open("wb") as out:
            out.write(STREAM + stream_writer(state, self._key(key)))
            header = push(state, encoded, STREAM)
            out.write(struct.pack(">I", len(header)) + header)
            for name, path in files:
                bound = MAX_ARCHIVE if name.startswith("modules/") and self._header(path) == PACKAGE else self.max_bytes
                if path.stat().st_size > bound:
                    raise BackupError("Backup member too large")
                digest = hashlib.sha256()
                with path.open("rb") as source:
                    while chunk := source.read(CHUNK):
                        digest.update(chunk)
                        out.write(push(state, chunk, STREAM))
                if digest.hexdigest() != manifest["files"][name]["sha256"]:
                    raise BackupError("Backup source changed")
            out.write(push(state, b"", STREAM, FINAL))

    def _read_stream(self, path: Path, key: str | bytes | None, folder: Path) -> DryRunResult:
        state = Stream()
        try:
            with path.open("rb") as source:
                if source.read(4) != STREAM:
                    raise BackupError("Wrong backup format")
                stream_reader(state, source.read(HEADER), self._key(key))
                size = struct.unpack(">I", source.read(4))[0]
                if not OVERHEAD < size <= CHUNK + OVERHEAD:
                    raise BackupError("Invalid backup header")
                raw, tag = pull(state, source.read(size), STREAM)
                manifest = json.loads(raw)
                if tag or manifest["format"] != 1 or not manifest["files"]:
                    raise BackupError("Invalid backup manifest")
                self._validate_metadata(manifest["metadata"])
                remaining = STREAM_LIMIT
                for name, record in manifest["files"].items():
                    self._validate_name(name)
                    length = record["size"]
                    limit = self.max_bytes if name.startswith("state/") else MAX_ARCHIVE
                    if type(length) is not int or not 0 <= length <= min(remaining, limit):
                        raise BackupError("Backup member too large")
                    remaining -= length
                    target = folder / name
                    target.parent.mkdir(mode=0o700, exist_ok=True)
                    digest = hashlib.sha256()
                    with target.open("xb") as out:
                        while length:
                            count = min(length, CHUNK)
                            data, tag = pull(state, source.read(count + OVERHEAD), STREAM)
                            if tag or len(data) != count:
                                raise BackupError("Invalid backup chunk")
                            digest.update(data)
                            out.write(data)
                            length -= count
                    if digest.hexdigest() != record["sha256"]:
                        raise BackupError("Backup digest mismatch")
                    if name.startswith("state/"):
                        self._validate_state(target.read_bytes())
                    else:
                        if target.stat().st_size > self.max_bytes and self._header(target) != PACKAGE:
                            raise BackupError("Classic module too large")
                        HmodLoader().load(target)
                if pull(state, source.read(OVERHEAD), STREAM) != (b"", FINAL) or source.read(1):
                    raise BackupError("Invalid backup terminator")
                return {"format": 1, "metadata": manifest["metadata"], "files": tuple(sorted(manifest["files"]))}
        except BackupError:
            raise
        except Exception as exc:
            raise BackupError("SDK backup verification failed") from exc

    def dry_run(self, archive_path: str | Path, key: str | bytes | None = None) -> DryRunResult:
        archive = self._regular(Path(archive_path))
        if archive.suffix != ".hbk":
            raise BackupError("backup must use the .hbk extension")
        if self._header(archive) == STREAM:
            with tempfile.TemporaryDirectory() as tmp:
                return self._read_stream(archive, key, Path(tmp))
        if archive.stat().st_size > self.max_bytes:
            raise BackupError("backup exceeds the size limit")
        fmt, payload = self._unseal(archive, key=key)
        if fmt == 3:
            manifest, files = self._unpack_container(payload)
            metadata = manifest.get("metadata", {})
            return {"format": 1, "files": tuple(sorted(files)), "metadata": cast('dict[str, object]', metadata) if isinstance(metadata, dict) else {}}
        else:
            fd, temporary = tempfile.mkstemp(prefix=".hotaru-open-", suffix=".zip")
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
            plain = Path(temporary)
            try:
                with zipfile.ZipFile(plain) as source:
                    return self._inspect(source)
            except BackupError:
                raise
            except Exception as exc:
                log.error("backup inspection failed for %s: %s: %s", archive, type(exc).__name__, exc)
                raise BackupError(f"backup archive is invalid: {type(exc).__name__}: {exc}") from exc
            finally:
                plain.unlink(missing_ok=True)

    def _unseal(self, archive: Path, key: str | bytes | None = None) -> tuple[int, bytes]:
        data = archive.read_bytes()
        if data.startswith(MAGIC):
            magic = MAGIC
            fmt = 3
        elif data.startswith(MAGIC_V2):
            magic = MAGIC_V2
            fmt = 2
        else:
            raise BackupError("backup is not encrypted")
        if len(data) <= len(magic) + NONCE_SIZE:
            raise BackupError("backup is truncated")
        nonce = data[len(magic):len(magic) + NONCE_SIZE]
        ciphertext = data[len(magic) + NONCE_SIZE:]
        plaintext: bytes | None = None
        if key:
            try:
                plaintext = aes_gcm_decrypt(self._key(key), nonce, ciphertext, magic)
            except Exception as exc:
                log.error("backup decryption failed for %s: %s: %s", archive, type(exc).__name__, exc)
                raise BackupError(f"backup decryption failed: {type(exc).__name__}: {exc}") from exc
        else:
            try:
                plaintext = aes_gcm_decrypt(self._key(None), nonce, ciphertext, magic)
            except Exception as exc:
                log.error("backup decryption failed for %s: %s: %s", archive, type(exc).__name__, exc)
                raise BackupError(f"backup decryption failed: {type(exc).__name__}: {exc}") from exc
        if len(plaintext) > self.max_bytes:
            raise BackupError("backup exceeds the expanded size limit")
        return fmt, plaintext

    @staticmethod
    def _key(custom_key: str | bytes | None = None) -> bytes:
        if custom_key:
            raw = custom_key.encode("utf-8") if isinstance(custom_key, str) else custom_key
            return hashlib.sha256(raw).digest()
        from .state import master_key

        return hmac.new(master_key(), KEY_CONTEXT, hashlib.sha256).digest()

    def _inspect(self, source: zipfile.ZipFile) -> DryRunResult:
        names = source.namelist()
        if len(names) != len(set(names)):
            raise BackupError("backup contains duplicate paths")
        if "manifest.json" not in names or not any(name == "state/state.sqlite3" or name.startswith("modules/") for name in names):
            raise BackupError("backup manifest or content is missing")
        if sum(info.file_size for info in source.infolist()) > self.max_bytes:
            raise BackupError("backup exceeds the expanded size limit")
        for info in source.infolist():
            name = info.filename
            if name != "manifest.json":
                self._validate_name(name)
            if stat.S_ISLNK(info.external_attr >> 16):
                raise BackupError("backup contains a symlink")
        try:
            decoded = cast(object, json.loads(source.read("manifest.json")))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise BackupError("backup manifest is invalid") from exc
        if not isinstance(decoded, dict):
            raise BackupError("backup manifest is unsupported")
        manifest = cast('dict[str, object]', decoded)
        records_value = manifest.get("files")
        if manifest.get("format") != 1 or not isinstance(records_value, dict):
            raise BackupError("backup manifest is unsupported")
        records = cast('dict[str, object]', records_value)
        expected = {"manifest.json", *records}
        if set(names) != expected:
            raise BackupError("backup archive contains unexpected files")
        for name, record_value in records.items():
            record = cast('dict[str, object]', record_value) if isinstance(record_value, dict) else None
            if name not in names or name == "manifest.json" or record is None:
                raise BackupError("backup manifest does not match archive")
            data = source.read(name)
            if len(data) != record.get("size") or hashlib.sha256(data).hexdigest() != record.get("sha256"):
                raise BackupError("backup checksum verification failed")
            if name == "state/state.sqlite3":
                self._validate_state(data)
            elif name.startswith("modules/"):
                self._validate_module(data)
        metadata = manifest.get("metadata", {})
        self._validate_metadata(metadata)
        return {"format": 1, "files": tuple(sorted(records)), "metadata": cast('dict[str, object]', metadata) if isinstance(metadata, dict) else {}}

    @classmethod
    def _validate_metadata(cls, value: object, depth: int = 0) -> None:
        if depth > 4:
            raise BackupError("backup metadata is too deep")
        if isinstance(value, dict):
            mapping = cast('dict[object, object]', value)
            if len(mapping) > 64:
                raise BackupError("backup metadata has too many fields")
            for key, item in mapping.items():
                if not isinstance(key, str):
                    raise BackupError("backup metadata keys must be strings")
                lowered = key.casefold()
                if any(secret in lowered for secret in ("token", "password", "api_hash", "auth_key", "vault")):
                    raise BackupError("backup metadata contains a sensitive key")
                cls._validate_metadata(item, depth + 1)
        elif isinstance(value, list):
            values = cast('list[object]', value)
            if len(values) > 64:
                raise BackupError("backup metadata list is too large")
            for item in values:
                cls._validate_metadata(item, depth + 1)
        elif not isinstance(value, (str, int, float, bool)) and value is not None:
            raise BackupError("backup metadata is not JSON-compatible")

    def prune(self, directory: str | Path, *, keep: int = 7) -> tuple[Path, ...]:
        if keep < 1:
            raise ValueError("keep must be positive")
        root = Path(directory)
        if not root.is_dir():
            return ()
        archives = sorted(
            (path for path in root.glob("*.hbk") if path.is_file() and not path.is_symlink()),
            key=lambda path: (path.stat().st_mtime_ns, path.name),
            reverse=True,
        )
        removed: list[Path] = []
        for path in archives[keep:]:
            path.unlink()
            removed.append(path)
        return tuple(removed)

    def plan(self, archive_path: str | Path, key: str | bytes | None = None) -> RestorePlan:
        archive = self._regular(Path(archive_path))
        result = self.dry_run(archive, key=key)
        return RestorePlan(archive, result["files"], result["metadata"])

    def stage(self, archive_path: str | Path, directory: str | Path | None = None, key: str | bytes | None = None) -> Path:
        archive = self._regular(Path(archive_path))
        if archive.suffix == ".hbk" and self._header(archive) == STREAM:
            with tempfile.TemporaryDirectory() as tmp:
                checked = self._read_stream(archive, key, Path(tmp))
                return self._stage_files({name: Path(tmp) / name for name in checked["files"]}, directory)
        if archive.suffix != ".hbk" or archive.stat().st_size > self.max_bytes:
            raise BackupError("backup extension or size is invalid")
        fmt, payload = self._unseal(archive, key=key)
        if fmt == 3:
            _, files = self._unpack_container(payload)
        else:
            fd, temporary = tempfile.mkstemp(prefix=".hotaru-stage-", suffix=".zip")
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
            plain = Path(temporary)
            try:
                with zipfile.ZipFile(plain) as source:
                    result = self._inspect(source)
                    files = {name: source.read(name) for name in result["files"]}
            except BackupError:
                raise
            except Exception as exc:
                log.error("backup staging failed for %s: %s: %s", archive, type(exc).__name__, exc)
                raise BackupError(f"backup archive is invalid: {type(exc).__name__}: {exc}") from exc
            finally:
                plain.unlink(missing_ok=True)
        return self._stage_files(files, directory)

    @staticmethod
    def _stage_files(files: Mapping[str, bytes | Path], directory: str | Path | None) -> Path:
        destination = Path(directory) if directory is not None else Path(tempfile.mkdtemp(prefix="hotaru-restore-"))
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        try:
            destination.mkdir(parents=True, exist_ok=True)
            root_fd = os.open(destination, flags)
            try:
                os.fchmod(root_fd, 0o700)
                for name, data in files.items():
                    folder, filename = name.split("/")
                    try:
                        os.mkdir(folder, mode=0o700, dir_fd=root_fd)
                    except FileExistsError:
                        pass
                    folder_fd = os.open(folder, flags, dir_fd=root_fd)
                    try:
                        os.fchmod(folder_fd, 0o700)
                        fd = os.open(filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder_fd)
                        with os.fdopen(fd, "wb") as stream:
                            if isinstance(data, Path):
                                with data.open("rb") as source:
                                    shutil.copyfileobj(source, stream, CHUNK)
                            else:
                                stream.write(data)
                    finally:
                        os.close(folder_fd)
            finally:
                os.close(root_fd)
        except OSError as exc:
            raise BackupError("restore destination is unsafe or unavailable") from exc
        return destination

    def activate_staged(
        self,
        staged: str | Path,
        *,
        state_path: str | Path | None = None,
        modules_path: str | Path | None = None,
        only: str = "all",
    ) -> None:
        source = Path(staged)
        scope = only.casefold()
        restore_state = scope in ("all", "full", "state", "db", "database")
        restore_modules = scope in ("all", "full", "modules", "module", "mods", "mod")

        state_source = source / "state/state.sqlite3"
        modules_source = source / "modules"

        if restore_state and state_path is not None and state_source.is_file():
            self._validate_state(state_source.read_bytes())
        elif restore_state and scope in ("state", "db", "database"):
            raise BackupError("staged restore is missing state database")
        else:
            restore_state = False

        if restore_modules and modules_path is not None and modules_source.is_dir():
            pass
        elif restore_modules and scope in ("modules", "module", "mods", "mod"):
            raise BackupError("staged restore is missing modules")
        else:
            restore_modules = False

        if not restore_state and not restore_modules:
            raise BackupError("staged restore has no matching components")

        target_state = Path(state_path) if restore_state and state_path is not None else None
        target_modules = Path(modules_path) if restore_modules and modules_path is not None else None

        state_temp: Path | None = None
        modules_temp: Path | None = None
        state_backup: Path | None = None
        modules_backup: Path | None = None
        state_replaced = False
        modules_replaced = False

        try:
            if restore_state and target_state is not None:
                target_state.parent.mkdir(parents=True, exist_ok=True)
                state_fd, state_temp_name = tempfile.mkstemp(prefix=".hotaru-activate-", suffix=".sqlite3", dir=target_state.parent)
                os.close(state_fd)
                state_temp = Path(state_temp_name)
                state_backup = target_state.with_name(f".{target_state.name}.rollback")
                shutil.copy2(state_source, state_temp)
                state_temp.chmod(0o600)

            if restore_modules and target_modules is not None:
                target_modules.parent.mkdir(parents=True, exist_ok=True)
                modules_temp = Path(tempfile.mkdtemp(prefix=".hotaru-modules-", dir=target_modules.parent))
                modules_backup = target_modules.with_name(f".{target_modules.name}.rollback")
                for item in modules_source.iterdir():
                    if item.is_symlink() or not item.is_file() or item.suffix != ".hmod":
                        raise BackupError("staged module tree contains an unsafe file")
                    shutil.copy2(item, modules_temp / item.name)
                    (modules_temp / item.name).chmod(0o600)

            if restore_state and target_state is not None and state_temp is not None:
                if target_state.exists():
                    rollback_state = self._snapshot_state(self._regular(target_state), dir=target_state.parent)
                    if state_backup is not None:
                        if state_backup.exists():
                            state_backup.unlink(missing_ok=True)
                        try:
                            os.replace(rollback_state, state_backup)
                        except OSError as err:
                            if err.errno == 18:
                                shutil.copy2(rollback_state, state_backup)
                                rollback_state.unlink(missing_ok=True)
                            else:
                                raise
                    self._remove_sqlite_sidecars(target_state)
                else:
                    self._remove_sqlite_sidecars(target_state)
                try:
                    os.replace(state_temp, target_state)
                except OSError as err:
                    if err.errno == 18:
                        shutil.copy2(state_temp, target_state)
                        state_temp.unlink(missing_ok=True)
                    else:
                        raise
                state_replaced = True

            if restore_modules and target_modules is not None and modules_temp is not None:
                if target_modules.exists():
                    if target_modules.is_symlink():
                        raise BackupError("module target is a symlink")
                    if modules_backup is not None:
                        if modules_backup.exists():
                            shutil.rmtree(modules_backup, ignore_errors=True)
                        try:
                            os.replace(target_modules, modules_backup)
                        except OSError as err:
                            if err.errno == 18:
                                shutil.copytree(target_modules, modules_backup)
                                shutil.rmtree(target_modules, ignore_errors=True)
                            else:
                                raise
                try:
                    os.replace(modules_temp, target_modules)
                except OSError as err:
                    if err.errno == 18:
                        if target_modules.exists():
                            shutil.rmtree(target_modules, ignore_errors=True)
                        shutil.copytree(modules_temp, target_modules)
                        shutil.rmtree(modules_temp, ignore_errors=True)
                    else:
                        raise
                modules_replaced = True
        except Exception as exc:
            if modules_replaced and target_modules is not None:
                shutil.rmtree(target_modules, ignore_errors=True)
            if modules_backup is not None and modules_backup.exists() and target_modules is not None:
                try:
                    os.replace(modules_backup, target_modules)
                except OSError:
                    shutil.copytree(modules_backup, target_modules, dirs_exist_ok=True)
            if state_replaced and target_state is not None:
                target_state.unlink(missing_ok=True)
            if state_backup is not None and state_backup.exists() and target_state is not None:
                try:
                    os.replace(state_backup, target_state)
                except OSError:
                    shutil.copy2(state_backup, target_state)
            raise BackupError(f"atomic restore activation failed: {exc}") from exc
        finally:
            if state_temp is not None:
                state_temp.unlink(missing_ok=True)
            if modules_temp is not None and modules_temp.exists():
                shutil.rmtree(modules_temp, ignore_errors=True)
            if state_backup is not None:
                state_backup.unlink(missing_ok=True)
            if modules_backup is not None and modules_backup.exists():
                shutil.rmtree(modules_backup, ignore_errors=True)

    async def restore(
        self,
        archive_path: str | Path | RestorePlan,
        activate: Callable[[Path], T | Awaitable[T]],
        *,
        rollback: Callable[[], object | Awaitable[object]] | None = None,
        timeout: float = 10.0,
        key: str | bytes | None = None,
    ) -> T:
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        plan = archive_path if isinstance(archive_path, RestorePlan) else self.plan(archive_path, key=key)
        staged = self.stage(plan.archive, key=key)
        try:
            result = activate(staged)
            if inspect.isawaitable(result):
                result = await asyncio.wait_for(result, timeout=timeout)
            return result
        except Exception as exc:
            log.error("restore activation failed: %s: %s", type(exc).__name__, exc, exc_info=True)
            if rollback is not None:
                recovery = rollback()
                if inspect.isawaitable(recovery):
                    await asyncio.wait_for(recovery, timeout=timeout)
            cause = getattr(exc, "__cause__", None)
            err_msg = f"{exc}" if not cause or str(cause) == str(exc) else f"{exc}: {cause}"
            raise BackupError(f"restore activation failed: {err_msg}") from exc
        finally:
            self._remove_tree(staged)

    @staticmethod
    def _regular(path: Path) -> Path:
        if path.is_symlink() or not path.is_file():
            raise BackupError("backup input must be a regular file")
        return path

    @staticmethod
    def _remove_tree(path: Path) -> None:
        if not path.exists():
            return
        for child in sorted(path.rglob("*"), reverse=True):
            if child.is_dir() and not child.is_symlink():
                child.rmdir()
            else:
                child.unlink()
        path.rmdir()

    @staticmethod
    def _validate_module(data: bytes) -> None:
        fd, temporary = tempfile.mkstemp(prefix=".hotaru-module-", suffix=".hmod")
        os.close(fd)
        path = Path(temporary)
        try:
            path.write_bytes(data)
            HmodLoader().load(path)
        except (ModuleValidationError, OSError) as exc:
            raise BackupError("backup module is invalid") from exc
        finally:
            path.unlink(missing_ok=True)

    @staticmethod
    def _remove_sqlite_sidecars(path: Path) -> None:
        for suffix in ("-wal", "-shm"):
            path.with_name(path.name + suffix).unlink(missing_ok=True)

    @staticmethod
    def _validate_state(data: bytes) -> None:
        fd, temporary = tempfile.mkstemp(prefix=".hotaru-check-", suffix=".sqlite3")
        os.close(fd)
        path = Path(temporary)
        try:
            path.write_bytes(data)
            with contextlib.closing(sqlite3.connect(path)) as connection:
                check = connection.execute("PRAGMA integrity_check").fetchone()
                table = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'module_state'"
                ).fetchone()
        except sqlite3.DatabaseError as exc:
            raise BackupError("backup state database is invalid") from exc
        finally:
            path.unlink(missing_ok=True)
        if check != ("ok",) or table != (1,):
            raise BackupError("backup state schema is invalid")

    @staticmethod
    def _snapshot_state(path: Path, dir: Path | None = None) -> Path:
        fd, temporary = tempfile.mkstemp(prefix=".hotaru-state-", suffix=".sqlite3", dir=dir)
        os.close(fd)
        snapshot = Path(temporary)
        try:
            with contextlib.closing(sqlite3.connect(path)) as source, contextlib.closing(sqlite3.connect(snapshot)) as target:
                source.backup(target)
                check = target.execute("PRAGMA integrity_check").fetchone()
                if check != ("ok",):
                    raise BackupError("SQLite integrity check failed")
            return snapshot
        except BackupError:
            snapshot.unlink(missing_ok=True)
            raise
        except (sqlite3.DatabaseError, OSError) as exc:
            snapshot.unlink(missing_ok=True)
            raise BackupError("SQLite snapshot failed") from exc

    @staticmethod
    def _digest(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
