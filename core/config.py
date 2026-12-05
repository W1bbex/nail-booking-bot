import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

from core.logger import setup_logger

logger = setup_logger("config")

BASE_DIR = Path(os.environ.get("NAIL_BASE_DIR") or Path(__file__).resolve().parent.parent).resolve()
ENV_PATH = BASE_DIR / ".env"
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "studio.db"

# Load environment variables without shell-style interpolation
load_dotenv(dotenv_path=ENV_PATH, interpolate=False)

BUNDLED_CONFIG_PATH = BASE_DIR / "config.json"


def resolve_config_path(base_dir: Path = BASE_DIR, override: str | None = None) -> Path:
    raw = (os.getenv("NAIL_CONFIG_PATH", "") if override is None else override).strip()
    if not raw:
        return base_dir / "config.json"
    candidate = Path(raw)
    return candidate.resolve() if candidate.is_absolute() else (base_dir / candidate).resolve()


def ensure_persisted_config(config_path: Path, seed_path: Path = BUNDLED_CONFIG_PATH) -> Path:
    """Seed persistent config file from bundled template when absent without overwriting live settings."""
    if config_path == seed_path or config_path.is_file() or not seed_path.is_file():
        return config_path
    if config_path.parent:
        config_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=config_path.parent, prefix=".config_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(seed_path.read_text(encoding="utf-8"))
        os.replace(tmp_name, config_path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return config_path


CONFIG_PATH = ensure_persisted_config(resolve_config_path(BASE_DIR), BUNDLED_CONFIG_PATH)


def get_salon_timezone(name: str) -> ZoneInfo:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Часовой пояс студии должен быть непустым именем IANA")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(
            f"Часовой пояс студии {name!r} недоступен. Проверьте имя IANA и установите зависимость tzdata."
        ) from exc


def get_salon_now() -> datetime:
    tz_name = settings.salon.get("timezone") or "Europe/Moscow"
    return datetime.now(get_salon_timezone(tz_name)).replace(tzinfo=None)


class Settings:
    def __init__(self) -> None:
        # Tier 1: Secrets from environment
        self.bot_token: str = os.getenv("BOT_TOKEN", "").strip()

        # Tier 2: Operational config from JSON
        if not CONFIG_PATH.is_file():
            logger.critical(f"Missing configuration file: {CONFIG_PATH}")
            sys.exit(1)

        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                raw_config: Any = json.load(f)

            if not isinstance(raw_config, dict):
                raise ValueError("Корневой элемент конфигурации должен быть JSON-объектом")

            self.salon: Dict[str, Any] = raw_config.get("salon") if isinstance(raw_config.get("salon"), dict) else {}
            get_salon_timezone(self.salon.get("timezone") or "Europe/Moscow")
            self.server: Dict[str, Any] = raw_config.get("server") if isinstance(raw_config.get("server"), dict) else {}
            self.booking: Dict[str, Any] = raw_config.get("booking") if isinstance(raw_config.get("booking"), dict) else {}

            raw_admin_ids = raw_config.get("admin_telegram_ids", [])
            if not isinstance(raw_admin_ids, list):
                raw_admin_ids = []
            parsed_admins: List[int] = []
            for item in raw_admin_ids:
                try:
                    parsed_admins.append(int(item))
                except (ValueError, TypeError):
                    logger.warning(f"Ignoring invalid admin telegram ID: {item}")
            self.admin_telegram_ids: List[int] = parsed_admins

            self.initial_masters: List[Dict[str, Any]] = raw_config.get("initial_masters") if isinstance(raw_config.get("initial_masters"), list) else []
            self.initial_services: List[Dict[str, Any]] = raw_config.get("initial_services") if isinstance(raw_config.get("initial_services"), list) else []

            # Server convenience
            raw_host = self.server.get("host")
            self.host: str = raw_host.strip() if isinstance(raw_host, str) and raw_host.strip() else "127.0.0.1"
            try:
                raw_port = self.server.get("port")
                self.port: int = int(raw_port) if raw_port is not None and not isinstance(raw_port, bool) else 8080
            except (ValueError, TypeError):
                logger.warning("Invalid server port in config.json, defaulting to 8080")
                self.port = 8080
            raw_pub = self.server.get("public_url")
            self.public_url: str = (
                raw_pub.strip()
                if isinstance(raw_pub, str) and raw_pub.strip()
                else f"http://{self.host}:{self.port}"
            )
            self.dev_mode: bool = bool(self.server.get("dev_mode", False))
            if os.getenv("NAIL_LOCAL_PREVIEW") == "1":
                self.host = "127.0.0.1"
                self.dev_mode = True
                self.public_url = f"http://127.0.0.1:{self.port}"
            if self.dev_mode and self.host not in ("127.0.0.1", "::1", "localhost"):
                raise ValueError("dev_mode разрешён только на локальном интерфейсе")

            # Explicit trusted CORS origins (no wildcard regex in production)
            parsed_pub = urlparse(self.public_url)
            pub_origin = (
                f"{parsed_pub.scheme}://{parsed_pub.netloc}"
                if parsed_pub.scheme and parsed_pub.netloc
                else ""
            )
            configured_origins = self.server.get("allowed_origins", [])
            origins_set = {"https://web.telegram.org"}
            if pub_origin:
                origins_set.add(pub_origin)
            if isinstance(configured_origins, list):
                for o in configured_origins:
                    if isinstance(o, str) and o.strip():
                        origins_set.add(o.strip().rstrip("/"))
            if self.dev_mode or self.host in ("127.0.0.1", "::1", "localhost"):
                origins_set.add(f"http://127.0.0.1:{self.port}")
                origins_set.add(f"http://localhost:{self.port}")
            self.allowed_origins: List[str] = sorted(origins_set)
        except Exception as e:
            logger.critical(f"Failed to load or validate configuration from {CONFIG_PATH}: {e}")
            sys.exit(1)

        # Database connection URL
        self.database_url: str = f"sqlite+aiosqlite:///{DB_PATH.as_posix()}"

    def is_admin(self, telegram_id: int | None) -> bool:
        if not telegram_id:
            return False
        return int(telegram_id) in self.admin_telegram_ids


settings = Settings()
