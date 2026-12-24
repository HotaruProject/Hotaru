import ast
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

config = Path(__file__).resolve().parent
source = config.parent / "hotaru_sdk"
metadata = (config / "pyproject.toml").read_text("utf-8")
version = tomllib.loads(metadata)["project"]["version"]
module = ast.parse((source / "__init__.py").read_text("utf-8"))
versions = [
    ast.literal_eval(node.value)
    for node in module.body
    if isinstance(node, ast.Assign)
    and any(isinstance(t, ast.Name) and t.id == "__version__" for t in node.targets)
]
if versions != [version]:
    sys.exit("SDK metadata and __version__ differ")
if (
    os.getenv("GITHUB_REF_TYPE") == "tag"
    and os.getenv("GITHUB_REF_NAME") != f"sdk-v{version}"
):
    sys.exit(f"Expected tag sdk-v{version}")

destination = config / "dist"
if destination.exists() and any(destination.iterdir()):
    sys.exit("Empty sdk/dist before rebuilding")
with tempfile.TemporaryDirectory() as tmp:
    stage = Path(tmp)
    (stage / "pyproject.toml").write_text(
        metadata.split("[tool.hatch.build.targets.wheel.force-include]")[0],
        encoding="utf-8",
    )
    shutil.copyfile(config / "README.md", stage / "README.md")
    shutil.copytree(
        source,
        stage / "hotaru_sdk",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    subprocess.run(
        [sys.executable, "-m", "build", "--outdir", str(destination), str(stage)],
        check=True,
    )
if {p.name for p in destination.iterdir()} != {
    f"hotaru_sdk-{version}-py3-none-any.whl",
    f"hotaru_sdk-{version}.tar.gz",
}:
    sys.exit("Expected exactly one universal SDK wheel and one source archive")
