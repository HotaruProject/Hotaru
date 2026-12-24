import hashlib
import json
import subprocess
import sys
import tempfile
from importlib.metadata import version
from pathlib import Path

(wheel,) = Path(sys.argv[1]).glob("*.whl")
with tempfile.TemporaryDirectory() as temp:
    workspace = Path(temp)
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--only-binary=:all:",
            str(wheel.resolve()),
        ],
        cwd=workspace,
        check=True,
    )

    def cli(*args: str) -> str:
        return subprocess.check_output(
            ["hotaru-sdk", *args], cwd=workspace, encoding="utf-8"
        ).strip()

    if cli("--version") != version("hotaru-sdk"):
        sys.exit("Unexpected CLI version")
    print(cli("doctor"))
    cli("new", "orbit")
    workspace /= "orbit"
    cli("cog", "tools")
    cli("check")
    cli("build", "--frozen")
    package = "dist/orbit.hmod"
    data = (workspace / package).read_bytes()
    info = json.loads(cli("inspect", package))
    if (
        not data.startswith(b"\x28\xb5\x2f\xfd")
        or info["sha256"] != hashlib.sha256(data).hexdigest()
    ):
        sys.exit("Invalid Zstandard package or digest")
    if not {"hello", "tools"}.issubset(info["manifest"]["commands"]):
        sys.exit("Missing commands")
    cli("build", "--frozen")
    if (workspace / package).read_bytes() != data:
        sys.exit("Non-reproducible module build")
    cli("unpack", package, "out")
    for file in [
        "hotaru.toml",
        "hotaru.lock",
        "src/orbit/cogs/tools.py",
        "locales/ru.json",
    ]:
        if (workspace / "out" / file).read_bytes() != (workspace / file).read_bytes():
            sys.exit(f"Mismatch in {file}")
    print("SDK round trip OK")
