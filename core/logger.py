from __future__ import annotations

import logging
import re
from logging.handlers import RotatingFileHandler

from core.config import BASE_DIR

LOGS_DIR = BASE_DIR / "logs"
LOG_FILE = LOGS_DIR / "app.log"

_LOGGER_STATE: dict[str, bool] = {"configured": False}

_BOT_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]+")
_QUERY_SECRET_RE = re.compile(r"([?&](?:key|token|api_key|secret)=)[^&\s]+", re.IGNORECASE)
_PROXY_CREDS_RE = re.compile(r"((?:https?|socks5h?)://)[^:@/\s]+:[^@/\s]+@", re.IGNORECASE)


def _redact_secrets(text: str) -> str:
    masked = _BOT_TOKEN_RE.sub("bot<redacted>", text)
    masked = _QUERY_SECRET_RE.sub(r"\1<redacted>", masked)
    return _PROXY_CREDS_RE.sub(r"\1<redacted>@", masked)


class _SecretRedactingFilter(logging.Filter):
    """Mask Telegram bot tokens, URL secret parameters, and proxy credentials in logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            return True
        masked = _redact_secrets(rendered)
        if masked != rendered:
            record.msg = masked
            record.args = ()
        return True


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
        secret_filter = _SecretRedactingFilter()

        # Console handler
        console_handler = logging.StreamHandler()
        console_handler.setLevel(logging.INFO)
        console_handler.setFormatter(formatter)
        console_handler.addFilter(secret_filter)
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
        file_handler.addFilter(secret_filter)
        root_logger.addHandler(file_handler)

        _LOGGER_STATE["configured"] = True

    return logger
