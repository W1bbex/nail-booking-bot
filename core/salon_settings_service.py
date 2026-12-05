import json
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional

import core.config as core_config
from core.config import get_salon_timezone, settings
from core.logger import setup_logger

logger = setup_logger("salon_settings_service")


def update_salon_settings(
    salon_data: Dict[str, Any],
    config_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Validate, atomically persist, and apply studio settings to runtime config."""
    if "timezone" in salon_data:
        get_salon_timezone(salon_data["timezone"])
    new_salon = dict(settings.salon)
    new_salon.update(salon_data)

    target_path = config_path or core_config.CONFIG_PATH
    tmp_path: Optional[str] = None
    try:
        raw_config: Dict[str, Any] = {}
        if target_path.is_file():
            with open(target_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    raw_config = loaded
        raw_config["salon"] = new_salon

        if target_path.parent:
            target_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=target_path.parent, prefix=".config_", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(raw_config, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, target_path)
        tmp_path = None
        settings.salon.clear()
        settings.salon.update(new_salon)
        logger.info("Salon settings updated and persisted to config.json")
    except Exception as e:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        logger.error(f"Failed to persist salon settings to config.json: {e}")
        raise
    return settings.salon
