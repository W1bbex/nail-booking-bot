from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler

from core.config import BASE_DIR

LOGS_DIR = BASE_DIR / "logs"
LOG_FILE = LOGS_DIR / "app.log"

_LOGGER_STATE: dict[str, bool] = {"configured": False}


def setup_logger(name: str = "main") -> logging.Logger:
    full_name = f"nail_studio.{name}" if not name.startswith("nail_studio") else name
    logger = logging.getLogger(full_name)

    if not _LOGGER_STATE["configured"]:
        root_logger = logging.getLogger()
        root_logger.setLevel(logging.INFO)

        formatter = logging.Formatter(
            fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )

        # Console handler
        console_handler = logging.StreamHandler()
        console_handler.setLevel(logging.INFO)
        console_handler.setFormatter(formatter)
        root_logger.addHandler(console_handler)

        # Rotated file handler (10MB, 5 backups)
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            LOG_FILE,
            maxBytes=10 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setLevel(logging.INFO)
        file_handler.setFormatter(formatter)
        root_logger.addHandler(file_handler)

        _LOGGER_STATE["configured"] = True

    return logger
