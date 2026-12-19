"""Prepare the container's server binding without changing salon settings."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


def configure_container(config_path: Path) -> None:
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Корень config.json должен быть JSON-объектом")
    server = raw.get("server")
    if not isinstance(server, dict):
        server = {}
        raw["server"] = server
    server.pop("dev_mode", None)
    server.update(host="0.0.0.0", port=8080)

    fd, tmp_name = tempfile.mkstemp(dir=config_path.parent, prefix=".config_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(raw, ensure_ascii=False, indent=2) + "\n")
        os.replace(tmp_name, config_path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


if __name__ == "__main__":
    root = Path(__file__).resolve().parent.parent
    target = root / "config.json"
    if not target.is_file():
        target = root / "config.example.json"
    configure_container(target)
