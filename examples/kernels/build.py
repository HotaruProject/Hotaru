import base64
import json
from pathlib import Path

from wasmtime import wat2wasm

root = Path(__file__).resolve().parent
binary = wat2wasm((root / "queue.wat").read_text(encoding="utf-8"))
package = {
    "id": "queue",
    "version": "1.0.0",
    "kernel_api": 1,
    "wasm": base64.b64encode(binary).decode("ascii"),
}
(root / "queue.hkernel").write_text(json.dumps(package, indent=2) + "\n", encoding="utf-8")
