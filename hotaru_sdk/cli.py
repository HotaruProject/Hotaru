from __future__ import annotations

import argparse
import ast
import json
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

import tomli_w
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from . import __version__
from .bundle import (
    IDENT,
    RESERVED,
    Bundle,
    build,
    files,
    lock,
    project,
    require,
    spec,
    validate_lock,
    zstd,
)


def new(root: Path, name: str) -> None:
    require(
        re.fullmatch(IDENT, name) and name not in RESERVED | sys.stdlib_module_names,
        "Invalid project name",
    )
    require(not (root / "hotaru.toml").exists(), "Project already exists")
    package = root / "src" / name
    require(not package.exists(), "Package already exists")
    for directory in (
        package / "cogs",
        package / "services",
        root / "assets",
        root / "locales",
    ):
        directory.mkdir(exist_ok=True, parents=True)
    for folder in (package, package / "cogs", package / "services"):
        (folder / "__init__.py").touch()
    data = {
        "package": {
            "id": name,
            "name": name.title(),
            "version": "1.0.0",
            "entrypoint": f"{name}.main:App",
        },
        "runtime": {"sdk": "^1.0.0", "python": ">=3.11"},
        "dependencies": {},
        "permissions": {},
        "resources": {"concurrency": 8},
    }
    (root / "hotaru.toml").write_text(tomli_w.dumps(data), encoding="utf-8")
    (package / "main.py").write_text(
        """from hotaru_sdk import Module
from .cogs.greetings import Greetings


class App(Module):
    async def setup(self):
        await self.add_cog(Greetings())
""",
        encoding="utf-8",
    )
    (package / "cogs/greetings.py").write_text(
        """from hotaru_sdk import Cog, Context, command
from ..services.greeting import display_name


class Greetings(Cog):
    @command(aliases=["hi"])
    async def hello(self, ctx: Context, *, name: str = "Hotaru"):
        await ctx.reply(ctx.t("greeting", name=display_name(name)), parse_mode=None)
""",
        encoding="utf-8",
    )
    (package / "services/greeting.py").write_text(
        """def display_name(name: str) -> str:
    return name.strip()[:80]
""",
        encoding="utf-8",
    )
    for lang, text in (("en", "Hello, {name}!"), ("ru", "Привет, {name}!")):
        path = root / f"locales/{lang}.json"
        if not path.exists():
            path.write_text(
                json.dumps({"greeting": text}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
    lock(root, [])


def cog(root: Path, name: str) -> None:
    require(re.fullmatch(IDENT, name), "Invalid Cog name")
    info = project(root)
    package = root / "src" / info["manifest"]["id"]
    entry, cls = info["entrypoint"].split(":")
    require(
        entry == package.name + ".main",
        "Automatic registration requires the standard main.py layout",
    )
    main = package / "main.py"
    source = main.read_text("utf-8")
    class_node = next(
        n
        for n in ast.parse(source).body
        if isinstance(n, ast.ClassDef) and n.name == cls
    )
    setup = next(
        (
            n
            for n in class_node.body
            if isinstance(n, ast.AsyncFunctionDef) and n.name == "setup"
        ),
        None,
    )
    if setup is None or setup.end_lineno is None or setup.lineno == setup.end_lineno:
        raise ValueError("Expected a multiline setup()")
    title = "".join(part.capitalize() for part in name.split("_"))
    target = package / "cogs" / f"{name}.py"
    target.parent.mkdir(exist_ok=True)
    with target.open("x", encoding="utf-8") as f:
        f.write(f'''from hotaru_sdk import Cog, Context, command


class {title}(Cog):
    @command()
    async def {name}(self, ctx: Context):
        await ctx.reply("{name}")
''')
    lines = source.splitlines(keepends=True)
    lines.insert(setup.end_lineno, f"        await self.add_cog({title}())\n")
    lines.insert(class_node.lineno - 1, f"from .cogs.{name} import {title}\n\n\n")
    try:
        main.write_text("".join(lines), encoding="utf-8")
        project(root)
    except BaseException:
        main.write_text(source, encoding="utf-8")
        target.unlink()
        raise


def migrate(source: Path, root: Path) -> None:
    tree = ast.parse(source.read_text("utf-8"))
    assignment = tree.body[0] if tree.body else None
    if (
        not isinstance(assignment, ast.Assign)
        or ast.unparse(assignment.targets[0]) != "HOTARU"
    ):
        raise ValueError("Expected a Classic module")
    raw = ast.literal_eval(assignment.value)
    unsupported = set(raw) - {
        "id",
        "name",
        "version",
        "commands",
        "capabilities",
        "aliases",
        "requires",
        "extensions",
        "config_schema",
        "lexicon",
        "developer",
        "after",
        "banner",
    }
    require(not unsupported, f"Manual migration needed for {sorted(unsupported)}")
    name = raw["id"]
    require(not root.exists(), "Target already exists")
    handlers = {n.name for n in tree.body if isinstance(n, ast.AsyncFunctionDef)}
    parts = [
        "from hotaru_sdk import Cog, Context, Module, command",
        "from . import classic",
        "",
        "",
        "class Commands(Cog):",
    ]
    require(raw["commands"], "Expected a command module")
    for key in raw["commands"]:
        require(
            re.fullmatch(IDENT, key) and "command_" + key in handlers,
            f"Missing command_{key}",
        )
        aliases = [a for a, target in raw.get("aliases", {}).items() if target == key]
        parts.extend(
            [
                f"    @command(name={key!r}, aliases={aliases!r})",
                f"    async def run_{key}(self, ctx: Context, *args: str):",
                f"        return await classic.command_{key}(ctx.raw, ctx.invocation)",
                "",
            ]
        )
    parts.extend(
        [
            "",
            "class App(Module):",
            "    async def setup(self):",
            "        await self.add_cog(Commands())",
            "",
        ]
    )
    with tempfile.TemporaryDirectory(dir=root.parent) as tmp:
        out = Path(tmp)
        new(out, name)
        package = out / "src" / name
        shutil.rmtree(package / "cogs")
        shutil.rmtree(package / "services")
        (package / "classic.py").write_text(source.read_text("utf-8"), encoding="utf-8")
        (package / "main.py").write_text("\n".join(parts), encoding="utf-8")
        manifest = tomllib.loads((out / "hotaru.toml").read_text("utf-8"))
        manifest["package"].update(
            name=raw.get("name", name),
            version=raw["version"],
            author=raw.get("developer", ""),
            after=raw.get("after", []),
            banner=raw.get("banner", ""),
        )
        manifest["permissions"] = {cap: True for cap in raw["capabilities"]}
        manifest["extensions"] = raw.get("extensions", {})
        manifest["config"] = raw.get("config_schema", {})
        for text in raw.get("requires", []):
            req = Requirement(spec(text))
            extras = "[" + ",".join(sorted(req.extras)) + "]" if req.extras else ""
            manifest["dependencies"][req.name + extras] = str(req.specifier) or "*"
        (out / "hotaru.toml").write_text(tomli_w.dumps(manifest), encoding="utf-8")
        for path in (out / "locales").glob("*.json"):
            path.unlink()
        for lang, dictionary in raw.get("lexicon", {}).items():
            require(
                re.fullmatch("[A-Za-z]{2,8}(?:[-_][A-Za-z0-9]{1,8})*", lang),
                "Invalid locale",
            )
            (out / "locales" / (lang + ".json")).write_text(
                json.dumps(dictionary, ensure_ascii=False), encoding="utf-8"
            )
        project(out)
        shutil.copytree(out, root)


def signature(path: Path, key: Path, sign: bool) -> None:
    import hashlib

    try:
        from nacl.exceptions import BadSignatureError
        from nacl.signing import SigningKey, VerifyKey
    except ImportError as exc:
        raise ValueError(
            "Install hotaru-sdk[signing] to sign or verify packages"
        ) from exc

    with path.open("rb") as stream:
        message = (
            b"Hotaru SDK package v1\0" + hashlib.file_digest(stream, "sha256").digest()
        )
    detached = path.with_suffix(".hmod.sig")
    material = bytes.fromhex(key.read_text("utf-8").strip())
    if sign:
        signing = SigningKey(material)
        detached.write_bytes(signing.sign(message).signature)
        print(signing.verify_key.encode().hex())
    else:
        try:
            VerifyKey(material).verify(message, detached.read_bytes())
        except BadSignatureError as exc:
            raise ValueError("Invalid package signature") from exc
        print("Signature verified")


def cli() -> None:
    parser = argparse.ArgumentParser(prog="hotaru-sdk")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("new", "init", "cog", "add", "remove"):
        sub.add_parser(name).add_argument("name")
    for name in ("check", "lint", "doctor", "clean", "docs", "update"):
        sub.add_parser(name)
    for name in ("build", "lock"):
        part = sub.add_parser(name)
        part.add_argument(
            "--offline",
            action="store_true",
            help="Include compatible wheels for the current platform",
        )
        if name == "build":
            part.add_argument("--frozen", action="store_true")
    for name in ("sign", "verify"):
        part = sub.add_parser(name)
        part.add_argument("file", type=Path)
        part.add_argument("--key", required=True, type=Path)
    for name in ("inspect", "unpack", "migrate"):
        part = sub.add_parser(name)
        part.add_argument("file", type=Path)
        if name != "inspect":
            part.add_argument("target", type=Path)
    for name in ("run", "dev"):
        part = sub.add_parser(name)
        part.add_argument("command", nargs="?")
        part.add_argument("--lang", default="en")
        part.add_argument("--chat", type=int, default=42)
    args = parser.parse_args()
    root = Path.cwd()
    action = args.action
    index = root / "hotaru.toml"
    if action in ("init", "new"):
        folder = root if action == "init" else root / args.name
        require(action == "init" or not folder.exists(), "Target already exists")
        new(folder, args.name)
        print(folder)
    elif action == "doctor":
        print(f"SDK {__version__} · Python {sys.version.split()[0]} · {sys.platform}")
        print("Resolver", shutil.which("uv") or "python -m pip")
        print("Zstandard", "Python" if zstd else shutil.which("zstd") or "missing")
        print("Runtime", import_runtime())
    elif action == "migrate":
        migrate(args.file, args.target)
        print("Review hotaru.toml, then run hotaru-sdk lock")
    elif action in ("sign", "verify"):
        signature(args.file, args.key, action == "sign")
    elif action == "cog":
        cog(root, args.name)
    elif action in ("add", "remove"):
        raw = tomllib.loads(index.read_text("utf-8"))
        req = Requirement(spec(args.name))
        deps = raw.setdefault("dependencies", {})
        for key in list(deps):
            if canonicalize_name(Requirement(key).name) == canonicalize_name(req.name):
                del deps[key]
        if action == "add":
            extras = "[" + ",".join(sorted(req.extras)) + "]" if req.extras else ""
            deps[req.name + extras] = str(req.specifier) or "*"
        original = index.read_bytes()
        try:
            index.write_text(tomli_w.dumps(raw), encoding="utf-8")
            lock(root, project(root)["manifest"]["requires"])
        except BaseException:
            index.write_bytes(original)
            raise
    elif action in ("update", "lock"):
        lock(
            root, project(root)["manifest"]["requires"], getattr(args, "offline", False)
        )
    elif action == "build":
        print(build(root, args.offline, args.frozen))
    elif action in ("inspect", "unpack"):
        bundle = Bundle(args.file)
        try:
            if action == "inspect":
                print(
                    json.dumps(
                        {
                            **bundle.info,
                            "sha256": bundle.digest,
                            "files": len(bundle.limits.files),
                            "size": bundle.limits.size,
                            "lock": bundle.lock,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                args.target.mkdir(parents=True, exist_ok=False)
                for file, rel, _ in files(bundle.root):
                    dest = args.target / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(file, dest)
        finally:
            bundle.cleanup()
    elif action in ("check", "lint", "docs", "clean"):
        info = project(root)
        manifest = info["manifest"]
        if action == "clean":
            (root / "dist" / (manifest["id"] + ".hmod")).unlink(missing_ok=True)
            return
        if action == "docs":
            pages = ["# " + manifest["name"], ""]
            for name in manifest["commands"]:
                pages.extend(
                    [
                        "## ." + name,
                        "",
                        manifest["lexicon"]["en"]["commands"][name]["description"],
                        "",
                    ]
                )
            (root / "dist").mkdir(exist_ok=True)
            (root / "dist" / "COMMANDS.md").write_text(
                "\n".join(pages), encoding="utf-8"
            )
            return
        validate_lock(
            json.loads((root / "hotaru.lock").read_text("utf-8")), manifest["requires"]
        )
        if action == "lint":
            for file, rel, _ in files(root):
                if rel.endswith(".py"):
                    for i, line in enumerate(file.read_text("utf-8").splitlines(), 1):
                        require(
                            not line.endswith((" ", "\t")),
                            f"{rel}:{i} trailing whitespace",
                        )
        print(
            f"{manifest['id']} {manifest['version']} · {len(manifest['commands'])} commands · OK"
        )
    elif action in ("run", "dev"):
        import asyncio

        if not import_runtime():
            raise ValueError(
                "Install Hotaru develop in the CLI environment to use its sandbox"
            )
        from .simulator import simulate

        asyncio.run(simulate(root, args.command, args.lang, args.chat, action == "dev"))


def import_runtime() -> bool:
    from importlib.util import find_spec

    return find_spec("hotaru") is not None and find_spec("relay") is not None


def main() -> None:
    try:
        cli()
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        SyntaxError,
        RuntimeError,
        subprocess.SubprocessError,
    ) as exc:
        sys.exit(f"hotaru-sdk: {exc}")


if __name__ == "__main__":
    main()
