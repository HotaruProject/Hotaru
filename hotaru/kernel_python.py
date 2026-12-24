from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from . import deps
from .microkernel import LIMIT, check, document, mapping, token

if TYPE_CHECKING:
    from relay.sandbox import ModuleSandbox
    from .microkernel import Package


def manifest(raw: bytes) -> dict[str, Any]:
    check(0 < len(raw) <= LIMIT, "Invalid size")
    text = raw.decode("utf-8-sig")
    if text.lstrip().startswith("{"):
        return document(raw)
    try:
        tree = ast.parse(text)
        first = tree.body[0] if tree.body else None
        if not isinstance(first, ast.Assign) or len(first.targets) != 1 or not isinstance(first.targets[0], ast.Name) or first.targets[0].id != "KERNEL":
            raise ValueError("Expected KERNEL = {...}")
        for node in ast.walk(first.value):
            if isinstance(node, ast.Dict):
                keys = [ast.literal_eval(k) for k in node.keys if k is not None]
                check(len(keys) == len(node.keys) == len(set(keys)) and all(isinstance(k, str) for k in keys), "Invalid manifest keys")
        obj = mapping(ast.literal_eval(first.value), "KERNEL")
        check("python" not in obj, "Unexpected python field")
        json.dumps(obj, allow_nan=False)
        obj["python"] = text
        return obj
    except (SyntaxError, TypeError, RecursionError) as exc:
        raise ValueError("Invalid Python kernel manifest") from exc


@dataclass(frozen=True)
class Recipe:
    source: str
    specs: tuple[str, ...]
    inferred: tuple[str, ...]
    hooks: tuple[str, ...]
    timeout: int

    @classmethod
    def parse(cls, data: dict[str, Any], hooks: set[str]) -> Recipe | None:
        if "python" not in data:
            check(not hooks and not set(data).intersection(("requires", "imports", "timeout_ms", "checks")), "Python kernel source required")
            return None
        source = data["python"]
        check(isinstance(source, str) and source.strip(), "Empty kernel source")
        try:
            tree = ast.parse(source)
        except (SyntaxError, RecursionError) as exc:
            raise ValueError("Invalid Python source") from exc
        defined = {node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
        check(hooks and hooks <= defined, "Missing Python exports: " + ", ".join(sorted(hooks - defined)))
        checks = data.get("checks", [])
        check(isinstance(checks, list) and len(cast(list[Any], checks)) <= 12, "Expected up to 12 checks")
        for item in cast(list[Any], checks):
            case = mapping(item, "check", "function input expect")
            check(len(case) == 3 and isinstance(case["function"], str) and case["function"] in hooks, "Invalid kernel check")
            check(len(json.dumps(case, allow_nan=False)) <= 4096, "Kernel check too large")
        timeout = data.get("timeout_ms", 1500)
        check(type(timeout) is int and 50 <= timeout <= 5000, "timeout_ms must be 50–5000")
        requires = data.get("requires", [])
        check(isinstance(requires, list), "requires must be a list")
        planned: dict[str, str] = {}
        aliases = {"yaml": "PyYAML", "PIL": "Pillow", "bs4": "beautifulsoup4", "dateutil": "python-dateutil", "sklearn": "scikit-learn", "cv2": "opencv-python", "slugify": "python-slugify"}
        roots = sorted({path.split(".")[0] for path in deps.third_party_imports(source)})
        for key, project in mapping(data.get("imports", {}), "imports").items():
            check(key in roots, f"Unused import mapping {key}")
            aliases[key] = token(project, r"[a-zA-Z0-9][A-Za-z0-9._-]{0,99}")
        inferred: list[str] = []
        try:
            for spec in cast(list[Any], requires):
                check(isinstance(spec, str) and len(spec) <= 128, "Invalid dependency")
                req = Requirement(deps.safe_spec(spec))
                key = canonicalize_name(req.name)
                check(key not in planned, f"Duplicate requirement {key}")
                planned[key] = spec.strip()
            for root in roots:
                name = deps.safe_spec(aliases.get(root, root))
                key = canonicalize_name(name)
                if key not in planned:
                    inferred.append(name)
                    planned[key] = name
        except deps.DependencyError as exc:
            raise ValueError(str(exc)) from exc
        check(len(planned) <= 20, "Too many kernel requirements")
        return cls(source, tuple(sorted(planned.values())), tuple(inferred), tuple(sorted(hooks)), timeout)


def distribution_versions(folder: Path) -> dict[str, str]:
    return {canonicalize_name(key): value for key, value in deps.target_versions(folder).items()}


def install(root: Path, recipe: Recipe) -> tuple[str, dict[str, str]]:
    if not recipe.specs:
        return "", {}
    key = hashlib.sha256(json.dumps([sys.implementation.cache_tag, sys.platform, recipe.specs]).encode()).hexdigest()
    root = root.resolve()
    target = root / key
    lock = target / "versions.json"
    if lock.is_file():
        versions = distribution_versions(target)
        check(versions and versions == json.loads(lock.read_bytes()), "Kernel dependency cache mismatch")
        return str(target), versions
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        folder = Path(tmp) / "packages"
        folder.mkdir()
        for prefix in deps.isolated_managers(folder):
            if Path(prefix[0]).name == "pdm":
                continue
            try:
                result = subprocess.run([*prefix, *recipe.specs], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=90)
            except subprocess.TimeoutExpired as exc:
                raise ValueError("Dependency installation timed out") from exc
            if result.returncode == 0:
                break
            shutil.rmtree(folder)
            folder.mkdir()
        else:
            raise ValueError("Cannot install kernel wheels: " + ", ".join(recipe.specs))
        versions = distribution_versions(folder)
        for spec in recipe.specs:
            req = Requirement(spec)
            version = versions.get(canonicalize_name(req.name))
            check(version and req.specifier.contains(version, prereleases=True), f"Dependency mismatch: {spec}")
        (folder / "versions.json").write_text(json.dumps(versions, sort_keys=True), encoding="utf-8")
        try:
            os.rename(folder, target)
        except OSError:
            if not lock.exists() or versions != json.loads(lock.read_bytes()):
                raise
    return str(target), versions


class Worker:
    def __init__(self, runtime: Any, folder: Path, package: Package) -> None:
        self.runtime = runtime
        self.folder = folder
        self.package = package
        self.versions: dict[str, str] = {}
        self.sandbox: ModuleSandbox | None = None
        self.lock = asyncio.Lock()
        self.key = package.name + "_" + package.digest[:16]
        self.closed = False
        self.calls = 0
        self.errors = 0

    async def start(self) -> ModuleSandbox:
        from relay.sandbox import ModuleSandbox

        if self.closed:
            raise ValueError("Kernel stopped")
        if self.sandbox is not None:
            return self.sandbox
        recipe = self.package.recipe
        if recipe is None:
            raise ValueError("No Python worker")
        from relay.firewall import trusted_scope
        with trusted_scope():
            path, self.versions = await asyncio.to_thread(install, self.folder / "libraries", recipe)
        if self.closed:
            raise ValueError("Kernel stopped")
        sandbox = ModuleSandbox(self.runtime, spawn_timeout=10, idle_timeout=10, kernel_functions=recipe.hooks)
        try:
            await sandbox.start_kernel(self.key, recipe.source, path)
            if self.closed:
                raise ValueError("Kernel stopped")
        except BaseException:
            sandbox.stop_all()
            raise
        self.sandbox = sandbox
        return sandbox

    async def call(self, fn: str, payload: Any) -> Any:
        recipe = self.package.recipe
        if not recipe or fn not in recipe.hooks:
            raise ValueError("Unknown Python hook")
        check(len(json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()) <= 32768, "Kernel input too large")
        async with self.lock:
            sandbox = await self.start()
            self.calls += 1
            try:
                return await asyncio.wait_for(sandbox.compute(self.key, fn, payload), recipe.timeout / 1000)
            except BaseException:
                self.errors += 1
                self.sandbox = None
                sandbox.stop_all()
                raise

    def close(self) -> None:
        self.closed = True
        if self.sandbox is not None:
            self.sandbox.stop_all()
            self.sandbox = None
