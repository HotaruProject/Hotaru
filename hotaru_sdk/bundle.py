from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import weakref
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version

from . import __version__

try:
    import zstandard as zstd
except ImportError:
    zstd = None

MIB = 1 << 20
MAX_ARCHIVE = 512 * MIB
MAX_TOTAL = 2048 * MIB
MAX_FILES = 10000
MAGIC = b"\x28\xb5\x2f\xfd"
IDENT = r"[a-z][a-z0-9_]{0,47}"
RESERVED = {
    "hotaru",
    "hotaru_sdk",
    "relay",
    "goygram",
    "sitecustomize",
    "usercustomize",
}
CONTROL = {"ldk", "ulk", "rlk", "exk", "kernel"}
ROOTS = {"src", "assets", "locales", "migrations", "wheels"}
ALIASES = {
    "yaml": "PyYAML",
    "PIL": "Pillow",
    "bs4": "beautifulsoup4",
    "dateutil": "python-dateutil",
    "cv2": "opencv-python",
    "slugify": "python-slugify",
}


def require(ok: object, message: str) -> None:
    if not ok:
        raise ValueError(message)


def safe_path(name: str) -> str:
    parts = name.split("/")
    require(
        len(name.encode()) <= 255
        and len(parts) <= 24
        and all(
            p
            and p not in {".", ".."}
            and not p.startswith(".")
            and "\\" not in p
            and ":" not in p
            and p.isprintable()
            for p in parts
        ),
        f"Invalid package path {name!r}",
    )
    require(
        name in {"hotaru.toml", "hotaru.lock"} or len(parts) > 1 and parts[0] in ROOTS,
        f"Unknown package path {name}",
    )
    if parts[0] in {"src", "migrations"}:
        require(name.endswith(".py"), "Expected Python source")
    if parts[0] == "wheels":
        require(len(parts) == 2 and name.endswith(".whl"), "Expected wheel")
    if parts[0] == "locales":
        require(
            len(parts) == 2 and name.endswith(".json"), "Expected JSON language file"
        )
    return name


class Limits:
    def __init__(self) -> None:
        self.files: set[str] = set()
        self.size = self.code = self.meta = 0

    def add(self, name: str, size: int) -> None:
        safe_path(name)
        require(name.casefold() not in self.files, f"Duplicate entry {name}")
        self.files.add(name.casefold())
        self.size += size
        if name.startswith(("src/", "migrations/")):
            self.code += size
        elif not name.startswith(("assets/", "wheels/")):
            self.meta += size
        require(
            0 <= size <= 256 * MIB
            and self.size <= MAX_TOTAL
            and self.code <= 64 * MIB
            and self.meta <= 8 * MIB
            and len(self.files) <= MAX_FILES,
            f"Package limit exceeded at {name}",
        )


def files(root: Path):
    limits = Limits()
    for base in sorted({"hotaru.toml", "hotaru.lock"} | ROOTS):
        start = root / base
        require(not start.is_symlink(), f"Link in project {base}")
        if not start.exists():
            continue
        for path in sorted(start.rglob("*")) if start.is_dir() else [start]:
            if "__pycache__" in path.parts or path.name.endswith(".pyc"):
                continue
            require(not path.is_symlink(), f"Link in project {path}")
            if path.is_dir():
                continue
            require(path.is_file(), f"Not a regular file {path}")
            name = path.relative_to(root).as_posix()
            size = path.stat().st_size
            limits.add(name, size)
            yield path, name, size


def zstd_command() -> str:
    binary = shutil.which("zstd")
    if binary is None:
        raise ValueError("Install zstd or run uv tool install --reinstall hotaru-sdk")
    return binary


@contextmanager
def compressed(path: Path):
    with path.open("wb") as out:
        if zstd is not None:
            with zstd.ZstdCompressor(level=7, write_checksum=True).stream_writer(
                out
            ) as writer:
                yield writer
            return
        with subprocess.Popen(
            [zstd_command(), "-q", "-7", "-c", "-T1"], stdin=subprocess.PIPE, stdout=out
        ) as proc:
            assert proc.stdin is not None
            with proc.stdin as writer:
                yield writer
            require(proc.wait() == 0, "Zstandard compression failed")


def pack(root: Path, destination: Path) -> Path:
    project(root)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        path = Path(tmp) / "build.hmod"
        with (
            compressed(path) as writer,
            tarfile.open(mode="w|", fileobj=writer, format=tarfile.USTAR_FORMAT) as tar,
        ):
            for file, name, size in files(root):
                entry = tarfile.TarInfo(name)
                entry.size = size
                entry.mode = 0o644
                with file.open("rb") as src:
                    tar.addfile(entry, src)
        require(
            path.stat().st_size <= MAX_ARCHIVE, "Compressed package exceeds 512 MiB"
        )
        os.replace(path, destination)
    return destination


@contextmanager
def decompressed(path: Path):
    codec = zstd
    if codec is None:
        binary = zstd_command()
        result = subprocess.run(
            [binary, "-l", str(path.resolve())],
            check=False,
            stdout=subprocess.PIPE,
            timeout=60,
        )
        rows = result.stdout.splitlines()
        require(
            result.returncode == 0
            and len(rows) == 2
            and rows[1].split()[:2] == [b"1", b"0"],
            "Expected a single Zstandard frame",
        )
        with (
            path.open("rb") as src,
            subprocess.Popen(
                [binary, "-q", "-d", "-M64MB", "-c"], stdin=src, stdout=subprocess.PIPE
            ) as proc,
        ):
            assert proc.stdout is not None
            with proc.stdout as stream:
                yield stream.read
            require(proc.wait() == 0, "Invalid Zstandard frame")
        return
    with path.open("rb") as source:
        reader = codec.ZstdDecompressor(max_window_size=64 * MIB).decompressobj()
        buf = bytearray()
        offset = 0

        def read(n: int) -> bytes:
            nonlocal offset
            if offset >= MIB:
                del buf[:offset]
                offset = 0
            while len(buf) - offset < n and not reader.eof:
                chunk = source.read(1024)
                require(chunk, "Truncated Zstandard frame")
                try:
                    buf.extend(reader.decompress(chunk))
                except codec.ZstdError as exc:
                    raise ValueError("Invalid Zstandard frame") from exc
            block = bytes(buf[offset : offset + n])
            offset += len(block)
            return block

        yield read
        require(
            reader.eof and not reader.unused_data and not source.read(1),
            "Expected a single Zstandard frame",
        )


def extract(path: Path, root: Path) -> Limits:
    require(path.stat().st_size <= MAX_ARCHIVE, "Compressed package exceeds 512 MiB")
    limits = Limits()
    with decompressed(path) as read:

        def take(n: int) -> bytes:
            block = read(n)
            require(len(block) == n, "Truncated TAR.ZST")
            return block

        while True:
            block = take(512)
            if block == bytes(512):
                require(take(512) == bytes(512), "Missing TAR terminator")
                rest = read(10241)
                require(
                    len(rest) <= 10240 and not any(rest) and len(rest) % 512 == 0,
                    "Unexpected archive trailer",
                )
                break
            require(block[257:263] == b"ustar\x00", "Expected POSIX USTAR")
            item = tarfile.TarInfo.frombuf(block, "utf-8", "strict")
            require(
                item.type in {tarfile.REGTYPE, tarfile.AREGTYPE} and not item.linkname,
                "Only regular files accepted",
            )
            limits.add(item.name, item.size)
            target = root / item.name
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as out:
                remaining = item.size
                while remaining:
                    size = min(remaining, MIB)
                    out.write(take(size))
                    remaining -= size
            require(not any(take(-item.size % 512)), "Invalid padding")
    require("hotaru.toml" in limits.files, "No hotaru.toml")
    return limits


def spec(value: str) -> str:
    require(
        isinstance(value, str)
        and len(value) <= 160
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+\[\],!~=<>\-*]*", value),
        f"Invalid dependency {value}",
    )
    req = Requirement(value)
    require(
        canonicalize_name(req.name).replace("-", "_") not in RESERVED
        and not req.url
        and not req.marker,
        f"Reserved dependency {value}",
    )
    return value


def _literal(node: ast.expr) -> Any:
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError) as exc:
        raise ValueError(
            f"Decorator metadata must be literal at line {node.lineno}"
        ) from exc


def analyze(root: Path, raw: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    package = raw["package"]
    name = package["id"]
    require(
        re.fullmatch(IDENT, name)
        and name not in RESERVED
        and name not in sys.stdlib_module_names,
        "Invalid package id",
    )
    require(
        re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][a-zA-Z0-9.]+)?", package["version"]),
        "Expected package version x.y.z",
    )
    entry, _, cls = package["entrypoint"].partition(":")
    require(
        entry.split(".")[0] == name
        and all(i.isidentifier() for i in entry.split("."))
        and cls.isidentifier(),
        "Invalid entry point",
    )
    entry_file = root / "src" / (entry.replace(".", "/") + ".py")
    require(entry_file.is_file(), f"Missing {entry}.py")
    runtime = raw.get("runtime", {})
    api = runtime.get("sdk", "^1.0.0")
    if api.startswith("^"):
        api = f">={api[1:]},<{Version(api[1:]).major + 1}"
    elif api[0].isdigit():
        api = "==" + api
    require(Version(__version__) in SpecifierSet(api), "Incompatible SDK version")
    require(
        Version(".".join(map(str, sys.version_info[:3])))
        in SpecifierSet(runtime.get("python", ">=3.11")),
        "Incompatible Python version",
    )
    perms = raw.get("permissions", {})
    require(all(type(v) is bool for v in perms.values()), "Permissions must be boolean")
    caps = sorted(k for k, v in perms.items() if v)
    manifest: dict[str, Any] = {
        "id": name,
        "version": package["version"],
        "name": package.get("name", name),
        "developer": package.get("author", ""),
        "banner": package.get("banner", ""),
        "commands": [],
        "aliases": {},
        "watchers": [],
        "tasks": {},
        "bot_commands": [],
        "inline_commands": [],
        "capabilities": caps,
        "extensions": raw.get("extensions", {}),
        "config_schema": raw.get("config", {}),
        "after": package.get("after", []),
        "fade": "sdk_teardown",
    }
    imports: set[str] = set()
    found: set[str] = set()
    lexicon = {
        p.stem: json.loads(p.read_text("utf-8"))
        for p in sorted((root / "locales").glob("*.json"))
    }
    en = lexicon.setdefault("en", {})
    en.setdefault("description", package.get("description", ""))
    manifest["lexicon"] = lexicon
    for path, rel, _ in files(root):
        if not rel.startswith(("src/", "migrations/")):
            continue
        require(
            not rel.startswith("src/") or rel.startswith(f"src/{name}/"),
            f"Expected src/{name}/",
        )
        source = path.read_text("utf-8")
        tree = ast.parse(source, rel)
        compile(tree, rel, "exec", dont_inherit=True)
        if path == entry_file:
            require(
                any(isinstance(n, ast.ClassDef) and n.name == cls for n in tree.body),
                f"Missing class {cls}",
            )
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(i.name.split(".")[0] for i in node.names)
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                imports.add(node.module.split(".")[0])
            if isinstance(node, ast.ClassDef) and any(
                ast.unparse(b).split(".")[-1] == "Config" for b in node.bases
            ):
                for field in node.body:
                    if (
                        not isinstance(field, ast.AnnAssign)
                        or not isinstance(field.target, ast.Name)
                        or not field.value
                    ):
                        continue
                    kind = ast.unparse(field.annotation)
                    attrs: dict[str, Any] = (
                        {
                            k.arg: _literal(k.value)
                            for k in field.value.keywords
                            if k.arg
                        }
                        if isinstance(field.value, ast.Call)
                        else {"default": _literal(field.value)}
                    )
                    if "choices" in attrs:
                        kind = "choice"
                        attrs["options"] = attrs.pop("choices")
                    manifest["config_schema"][field.target.id] = {"type": kind, **attrs}
            if not isinstance(node, ast.AsyncFunctionDef):
                continue
            for dec in node.decorator_list:
                call = dec if isinstance(dec, ast.Call) else None
                label = ast.unparse(call.func if call else dec).split(".")[-1]
                if label not in (
                    "command",
                    "group",
                    "subcommand",
                    "task",
                    "schedule",
                    "watcher",
                    "listener",
                    "inline",
                    "bot_command",
                    "subscribe",
                ):
                    continue
                opts = {k.arg: _literal(k.value) for k in call.keywords} if call else {}
                arg = _literal(call.args[0]) if call and call.args else None
                key = (
                    opts.get("name")
                    or (
                        arg
                        if label in ("command", "group", "inline", "bot_command")
                        else None
                    )
                    or node.name
                )
                require(
                    isinstance(key, str) and re.fullmatch(IDENT, key),
                    f"Invalid handler {key}",
                )
                if label == "subcommand":
                    continue
                if label in ("command", "group"):
                    aliases = opts.get("aliases", [])
                    require(isinstance(aliases, list), "aliases must be a list")
                    for alias in [key, *aliases]:
                        require(
                            re.fullmatch(IDENT, alias) and alias not in CONTROL | found,
                            f"Duplicate or reserved command {alias}",
                        )
                        found.add(alias)
                    manifest["commands"].append(key)
                    manifest["aliases"].update({a: key for a in aliases})
                    en.setdefault("commands", {}).setdefault(
                        key,
                        {
                            "description": opts.get("description")
                            or ast.get_docstring(node)
                            or key
                        },
                    )
                elif label in ("task", "schedule", "subscribe"):
                    interval = opts.get("seconds", opts.get("interval", 60))
                    require(
                        type(interval) in (int, float)
                        and 0.25 <= interval <= 86400
                        and key not in manifest["tasks"],
                        f"Invalid task {key}",
                    )
                    manifest["tasks"][key] = {"interval": interval, "autostart": True}
                else:
                    bucket = {
                        "inline": "inline_commands",
                        "bot_command": "bot_commands",
                    }.get(label, "watchers")
                    require(key not in manifest[bucket], f"Duplicate {key}")
                    manifest[bucket].append(key)
    if any((root / "migrations").glob("*.py")):
        require("state" in caps, "Migrations require state")
        manifest["rise"] = "sdk_migrate"
    deps = {
        canonicalize_name(Requirement(spec(k + (v if v != "*" else ""))).name): spec(
            k + (v if v != "*" else "")
        )
        for k, v in raw.get("dependencies", {}).items()
    }
    for item in sorted(
        imports - sys.stdlib_module_names - {name, "hotaru_sdk", "__future__"}
    ):
        dist = spec(raw.get("imports", {}).get(item, ALIASES.get(item, item)))
        deps.setdefault(canonicalize_name(dist), dist)
    require(len(deps) <= 128, "Too many direct dependencies")
    manifest["requires"] = sorted(deps.values())
    return manifest, sorted(imports)


def project(root: Path) -> dict[str, Any]:
    with (root / "hotaru.toml").open("rb") as fp:
        raw = tomllib.load(fp)
    require(
        not set(raw)
        - {
            "package",
            "runtime",
            "permissions",
            "dependencies",
            "extensions",
            "imports",
            "config",
            "build",
            "resources",
        },
        "Unknown manifest section",
    )
    require(
        raw.get("build", {}).get("compression", "zstd") == "zstd",
        "Only zstd compression is supported",
    )
    resources = raw.get("resources", {})
    require(not set(resources) - {"concurrency"}, "Unsupported resource setting")
    concurrency = resources.get("concurrency", 8)
    require(
        type(concurrency) is int and 1 <= concurrency <= 32,
        "Expected concurrency 1 to 32",
    )
    manifest, imports = analyze(root, raw)
    return {
        "manifest": manifest,
        "imports": imports,
        "entrypoint": raw["package"]["entrypoint"],
        "concurrency": concurrency,
    }


def input_hash(specs: list[str]) -> str:
    return hashlib.sha256(json.dumps(specs).encode()).hexdigest()


def pip_lock(src: Path) -> list[dict[str, Any]]:
    report = src.with_suffix(".json")
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--dry-run",
            "--ignore-installed",
            "--only-binary=:all:",
            "--report",
            str(report),
            "-r",
            str(src),
        ],
        check=True,
        timeout=180,
        stdout=subprocess.DEVNULL,
    )
    rows = []
    for item in json.loads(report.read_text("utf-8"))["install"]:
        meta = item["metadata"]
        digest = item["download_info"]["archive_info"]["hashes"]["sha256"]
        rows.append(
            {
                "requirement": spec(f"{meta['name']}=={meta['version']}"),
                "hashes": [digest],
            }
        )
    return sorted(rows, key=lambda row: row["requirement"])


def lock(root: Path, specs: list[str], offline: bool = False) -> None:
    rows = []
    if specs:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "requirements.in"
            src.write_text("\n".join(specs) + "\n")
            if not shutil.which("uv"):
                rows = pip_lock(src)
            else:
                cmd = [
                    "uv",
                    "pip",
                    "compile",
                    str(src),
                    "--generate-hashes",
                    "--no-header",
                    "--no-annotate",
                    "--no-build",
                    "--no-strip-extras",
                    "--python",
                    sys.executable,
                ]
                result = subprocess.run(
                    cmd, check=True, text=True, stdout=subprocess.PIPE, timeout=180
                )
                for line in result.stdout.replace("\\\n", " ").splitlines():
                    if not line or line.startswith("#"):
                        continue
                    req, *hashes = line.split()
                    rows.append(
                        {
                            "requirement": spec(req),
                            "hashes": [
                                h.removeprefix("--hash=sha256:") for h in hashes
                            ],
                        }
                    )
    data = {"format": 1, "input": input_hash(specs), "packages": rows}
    validate_lock(data, specs)
    (root / "hotaru.lock").write_text(json.dumps(data, sort_keys=True, indent=2) + "\n")
    if offline and rows:
        download_wheels(root, data)


def validate_lock(data: dict[str, Any], specs: list[str]) -> list[str]:
    require(
        data.get("format") == 1 and data.get("input") == input_hash(specs),
        "Dependencies changed. Run hotaru-sdk lock",
    )
    lines: list[str] = []
    pinned: dict[str, str] = {}
    for row in data["packages"]:
        req = Requirement(spec(row["requirement"]))
        (pin,) = req.specifier
        key = canonicalize_name(req.name)
        require(
            pin.operator == "==" and "*" not in pin.version and key not in pinned,
            "Invalid version pin",
        )
        pinned[key] = pin.version
        hashes = row["hashes"]
        require(
            0 < len(hashes) <= 1024
            and all(re.fullmatch("[0-9a-f]{64}", h) for h in hashes),
            "Invalid lock hashes",
        )
        lines.append(str(req) + "".join(" --hash=sha256:" + h for h in hashes))
    for text in specs:
        req = Requirement(text)
        key = canonicalize_name(req.name)
        require(
            key in pinned and req.specifier.contains(pinned[key], prereleases=True),
            f"Lock mismatch for {text}",
        )
    require(len(lines) <= 512 and bool(lines) == bool(specs), "Invalid lock size")
    return lines


def download_wheels(root: Path, data: dict[str, Any]) -> None:
    import urllib.request

    wheels = root / "wheels"
    wheels.mkdir(exist_ok=True)
    from packaging.tags import sys_tags
    from packaging.utils import parse_wheel_filename

    allowed = set(sys_tags())
    for row in data["packages"]:
        req = Requirement(row["requirement"])
        (pin,) = req.specifier
        with urllib.request.urlopen(
            f"https://pypi.org/pypi/{req.name}/{pin.version}/json", timeout=30
        ) as response:
            urls = json.load(response)["urls"]
        for item in urls:
            name = item["filename"]
            if (
                not name.endswith(".whl")
                or not parse_wheel_filename(name)[3] & allowed
                or item["digests"]["sha256"] not in row["hashes"]
            ):
                continue
            require(
                Path(name).name == name
                and item["url"].startswith("https://files.pythonhosted.org/"),
                "Invalid wheel",
            )
            with (
                urllib.request.urlopen(item["url"], timeout=60) as src,
                (wheels / name).open("wb") as dest,
            ):
                shutil.copyfileobj(src, dest)
            with (wheels / name).open("rb") as fp:
                require(
                    hashlib.file_digest(fp, "sha256").hexdigest() in row["hashes"],
                    "Wheel checksum mismatch",
                )
            break
        else:
            raise ValueError(f"No wheel available for {req.name}")


class Bundle:
    def __init__(self, path: Path, folder: Path | None = None):
        if folder:
            folder.mkdir(parents=True, exist_ok=True)
        require(
            path.is_file()
            and not path.is_symlink()
            and path.stat().st_size <= MAX_ARCHIVE,
            "Invalid package file or size",
        )
        self.root = Path(tempfile.mkdtemp(prefix="hmod-", dir=folder))
        self.cleanup = weakref.finalize(self, shutil.rmtree, self.root, True)
        self.archive = self.root / "package.hmod"
        try:
            with path.open("rb") as src, self.archive.open("xb") as dst:
                shutil.copyfileobj(src, dst, MIB)
            with self.archive.open("rb") as fp:
                self.digest: str = hashlib.file_digest(fp, "sha256").hexdigest()
            self.limits = extract(self.archive, self.root)
            self.info = project(self.root)
            self.manifest = self.info["manifest"]
            self.lock = json.loads((self.root / "hotaru.lock").read_text("utf-8"))
            self.requirements = validate_lock(self.lock, self.manifest["requires"])
        except BaseException:
            self.cleanup()
            raise

    def prepare(self) -> str:
        sdk = self.root / "api" / "hotaru_sdk"
        sdk.mkdir(parents=True, exist_ok=True)
        for name in ("__init__.py", "ui.py"):
            shutil.copyfile(Path(__file__).with_name(name), sdk / name)
        if self.requirements and not (self.root / "lib").exists():
            with tempfile.TemporaryDirectory(dir=self.root) as tmp:
                folder = Path(tmp)
                reqs = folder / "requirements.txt"
                reqs.write_text("\n".join(self.requirements) + "\n")
                uv = shutil.which("uv")
                if not uv:
                    # The installer puts uv here, outside the default systemd PATH.
                    uv = shutil.which("uv", path=str(Path.home() / ".local" / "bin"))
                cmd = (
                    [uv, "pip", "install", "--no-build", "--python", sys.executable]
                    if uv
                    else [sys.executable, "-m", "pip", "install", "--only-binary=:all:"]
                )
                if (self.root / "wheels").is_dir():
                    cmd.extend(
                        ["--no-index", "--find-links", str(self.root / "wheels")]
                    )
                cmd.extend(
                    [
                        "--require-hashes",
                        "--target",
                        str(folder / "lib"),
                        "-r",
                        str(reqs),
                    ]
                )
                subprocess.run(
                    cmd,
                    check=True,
                    timeout=180,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                )
                os.replace(folder / "lib", self.root / "lib")
        if getattr(os, "geteuid", lambda: -1)() == 0:
            for path in self.root.rglob("*"):
                if not path.is_symlink():
                    path.chmod(0o755 if path.is_dir() else 0o644)
            self.root.chmod(0o755)
        return str(self.root)


def build(root: Path, offline: bool = False, frozen: bool = False) -> Path:
    info = project(root)
    specs = info["manifest"]["requires"]
    index = root / "hotaru.lock"
    if not frozen and (
        not index.exists()
        or json.loads(index.read_text())["input"] != input_hash(specs)
    ):
        lock(root, specs)
    data = json.loads(index.read_text())
    validate_lock(data, specs)
    if offline:
        download_wheels(root, data)
    return pack(root, root / "dist" / (info["manifest"]["id"] + ".hmod"))
