from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

logger = logging.getLogger("nail_studio.config")

BASE_DIR = Path(os.environ.get("NAIL_BASE_DIR") or Path(__file__).resolve().parent.parent).resolve()
ENV_PATH = BASE_DIR / ".env"
DATA_DIR = BASE_DIR / "data"
PREVIEW_ADMIN_TELEGRAM_ID = 999000999


def get_env_value(key: str, default: str = "") -> str:
    """Read an environment variable through the centralized config module."""
    return os.getenv(key, default)


def has_env_var(key: str) -> bool:
    """Return True when an environment variable is set (even if empty)."""
    return key in os.environ


def copy_process_env() -> dict[str, str]:
    """Return a mutable copy of the current process environment for child processes."""
    return os.environ.copy()


def is_local_preview_enabled() -> bool:
    return os.getenv("NAIL_LOCAL_PREVIEW") == "1"


def is_configured_bot_token(token: str | None) -> bool:
    """Return True when BOT_TOKEN looks like a real Telegram token rather than a demo placeholder."""
    cleaned = (token or "").strip()
    return bool(
        cleaned
        and "AAFakeToken" not in cleaned
        and not cleaned.startswith("123456789:")
    )


_ENV_STATE: dict[str, bool] = {"loaded": False}


def ensure_env_loaded(*, force: bool = False) -> None:
    """Load environment variables from .env once without shell-style interpolation."""
    if _ENV_STATE["loaded"] and not force:
        return
    load_dotenv(dotenv_path=ENV_PATH, interpolate=False)
    _ENV_STATE["loaded"] = True


ensure_env_loaded()

DB_PATH = DATA_DIR / ("preview.db" if is_local_preview_enabled() else "studio.db")
BUNDLED_CONFIG_PATH = BASE_DIR / "config.example.json"


def resolve_config_path(base_dir: Path = BASE_DIR, override: str | None = None) -> Path:
    raw = (os.getenv("NAIL_CONFIG_PATH", "") if override is None else override).strip()
    if not raw:
        if is_local_preview_enabled():
            return base_dir / "data" / "preview_config.json"
        persisted = base_dir / "data" / "config.json"
        if persisted.is_file():
            return persisted
        local_cfg = base_dir / "config.json"
        if local_cfg.is_file():
            return local_cfg
        template_cfg = base_dir / "config.example.json"
        if template_cfg.is_file():
            return template_cfg
        return local_cfg
    candidate = Path(raw)
    return candidate.resolve() if candidate.is_absolute() else (base_dir / candidate).resolve()


CONFIG_PATH = resolve_config_path(BASE_DIR)


def ensure_runtime_dirs() -> None:
    """Create runtime data directories and verify write permissions before startup."""
    logs_dir = BASE_DIR / "logs"
    for runtime_dir in (DATA_DIR, logs_dir):
        runtime_dir.mkdir(parents=True, exist_ok=True)
        try:
            fd, probe_path = tempfile.mkstemp(dir=runtime_dir, prefix=".write_check_", suffix=".tmp")
            os.close(fd)
            os.unlink(probe_path)
        except OSError as exc:
            uid = os.getuid() if hasattr(os, "getuid") else "n/a"
            gid = os.getgid() if hasattr(os, "getgid") else "n/a"
            raise PermissionError(
                f"Каталог {runtime_dir} недоступен для записи текущему процессу (uid={uid}, gid={gid}): {exc}"
            ) from exc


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


def is_valid_salon_local_datetime(
    target_date: date,
    local_time: time,
    tz_name: str | None = None,
) -> bool:
    """Return False when a local wall-clock time falls inside a DST spring-forward gap."""
    effective_tz = tz_name or str(settings.salon.get("timezone") or "Europe/Moscow")
    tz = get_salon_timezone(effective_tz)
    naive = datetime.combine(target_date, local_time)
    aware = naive.replace(tzinfo=tz, fold=0)
    roundtrip = aware.astimezone(UTC).astimezone(tz).replace(tzinfo=None)
    return roundtrip == naive


def salon_local_to_utc(
    target_date: date,
    local_time: time,
    tz_name: str | None = None,
    *,
    fold: int = 0,
) -> datetime:
    """Convert a salon-local date/time into an aware UTC datetime."""
    effective_tz = tz_name or str(settings.salon.get("timezone") or "Europe/Moscow")
    tz = get_salon_timezone(effective_tz)
    return datetime.combine(target_date, local_time).replace(tzinfo=tz, fold=fold).astimezone(UTC)


def convert_salon_naive_datetime(
    value: datetime,
    from_tz_name: str,
    to_tz_name: str,
) -> datetime:
    """Re-anchor a naive salon-local timestamp from one IANA timezone into another."""
    from_tz = get_salon_timezone(from_tz_name)
    to_tz = get_salon_timezone(to_tz_name)
    if value.tzinfo is not None:
        return value.astimezone(to_tz).replace(tzinfo=None)
    return value.replace(tzinfo=from_tz, fold=0).astimezone(to_tz).replace(tzinfo=None)


def _resolve_config_target_path(
    config_path: Path | None,
    explicit_config_path: Path | None,
) -> Path:
    target_path = config_path or explicit_config_path or CONFIG_PATH
    if (
        is_local_preview_enabled()
        and config_path is None
        and explicit_config_path is None
        and target_path in (BUNDLED_CONFIG_PATH, BASE_DIR / "data" / "config.json")
    ):
        return ensure_persisted_config(DATA_DIR / "preview_config.json", seed_path=target_path)
    return target_path


def _validate_booking_hours(booking: dict[str, Any]) -> None:
    raw_start = booking.get("work_start_hour", 10)
    raw_end = booking.get("work_end_hour", 21)
    if type(raw_start) is not int or type(raw_end) is not int:
        raise ValueError("work_start_hour и work_end_hour должны быть целыми числами")
    if not (0 <= raw_start <= 22) or not (1 <= raw_end <= 23) or raw_start >= raw_end:
        raise ValueError(
            "Некорректные рабочие часы в booking: требуется 0 <= work_start_hour < work_end_hour <= 23"
        )


def _parse_admin_ids(raw_admin_ids: Any) -> list[int]:
    if not isinstance(raw_admin_ids, list):
        return []
    parsed_admins: list[int] = []
    for item in raw_admin_ids:
        try:
            parsed_admins.append(int(item))
        except (ValueError, TypeError):
            logger.warning(f"Ignoring invalid admin telegram ID: {item}")
    return parsed_admins


def _resolve_server_binding(server: dict[str, Any], *, is_preview: bool) -> tuple[str, int, str]:
    raw_host = server.get("host")
    host = raw_host.strip() if isinstance(raw_host, str) and raw_host.strip() else "127.0.0.1"
    try:
        raw_port = server.get("port")
        port = int(raw_port) if raw_port is not None and not isinstance(raw_port, bool) else 8080
    except (ValueError, TypeError):
        logger.warning("Invalid server port in config.json, defaulting to 8080")
        port = 8080

    env_host = os.getenv("NAIL_SERVER_HOST", "").strip()
    if env_host:
        host = env_host
    env_port_raw = os.getenv("NAIL_SERVER_PORT", "").strip()
    if env_port_raw:
        try:
            env_port = int(env_port_raw)
        except ValueError as port_exc:
            raise ValueError(f"Некорректный порт NAIL_SERVER_PORT={env_port_raw!r}") from port_exc
        if not (1 <= env_port <= 65535):
            raise ValueError(f"Порт NAIL_SERVER_PORT={env_port} должен быть в диапазоне 1..65535")
        port = env_port

    raw_pub = server.get("public_url")
    public_url = (
        raw_pub.strip()
        if isinstance(raw_pub, str) and raw_pub.strip()
        else f"http://{host}:{port}"
    )

    legacy_dev_flag = bool(server.get("dev_mode", False)) or bool(os.getenv("NAIL_DEV_MODE", "").strip())
    if not is_preview and legacy_dev_flag:
        logger.warning(
            "Ignoring legacy dev_mode / NAIL_DEV_MODE configuration; "
            "local preview is enabled exclusively via NAIL_LOCAL_PREVIEW=1."
        )
    if is_preview:
        host = "127.0.0.1"
        public_url = f"http://127.0.0.1:{port}"
    if is_preview and host not in ("127.0.0.1", "::1", "localhost"):
        raise ValueError("dev_mode разрешён только на локальном интерфейсе")
    return host, port, public_url


def _build_allowed_origins(
    server: dict[str, Any],
    *,
    host: str,
    port: int,
    public_url: str,
    dev_mode: bool,
) -> list[str]:
    parsed_pub = urlparse(public_url)
    origins_set = {"https://web.telegram.org"}
    if parsed_pub.scheme and parsed_pub.netloc:
        origins_set.add(f"{parsed_pub.scheme}://{parsed_pub.netloc}")
    configured_origins = server.get("allowed_origins", [])
    if isinstance(configured_origins, list):
        for origin in configured_origins:
            if isinstance(origin, str) and origin.strip():
                origins_set.add(origin.strip().rstrip("/"))
    if dev_mode or host in ("127.0.0.1", "::1", "localhost"):
        origins_set.add(f"http://127.0.0.1:{port}")
        origins_set.add(f"http://localhost:{port}")
    return sorted(origins_set)


class Settings:
    def __init__(self, config_path: Path | None = None, *, lazy: bool = False) -> None:
        self._loaded: bool = False
        self._explicit_config_path: Path | None = config_path
        if not lazy:
            self.load(config_path=config_path)

    def ensure_loaded(self) -> Settings:
        if not self._loaded:
            init_config(config_path=self._explicit_config_path)
        return self

    def reload(self, config_path: Path | None = None) -> Settings:
        return init_config(config_path=config_path)

    def reset(self) -> None:
        for key in list(self.__dict__):
            if key not in ("_loaded", "_explicit_config_path"):
                del self.__dict__[key]
        self._loaded = False

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        if not self._loaded:
            self.ensure_loaded()
            if name in self.__dict__:
                return self.__dict__[name]
        raise AttributeError(f"'{type(self).__name__}' object has no attribute '{name}'")

    def load(self, config_path: Path | None = None) -> Settings:
        from core.logger import setup_logger

        setup_logger("config")
        ensure_env_loaded()

        # Tier 1: Secrets from environment
        self.bot_token: str = os.getenv("BOT_TOKEN", "").strip()
        target_path = _resolve_config_target_path(config_path, self._explicit_config_path)
        if not target_path.is_file():
            logger.critical(f"Missing configuration file: {target_path}")
            sys.exit(1)

        try:
            with open(target_path, encoding="utf-8") as f:
                raw_config: Any = json.load(f)
            if not isinstance(raw_config, dict):
                raise ValueError("Корневой элемент конфигурации должен быть JSON-объектом")

            raw_salon = raw_config.get("salon")
            self.salon: dict[str, Any] = raw_salon if isinstance(raw_salon, dict) else {}
            get_salon_timezone(self.salon.get("timezone") or "Europe/Moscow")

            raw_server = raw_config.get("server")
            self.server: dict[str, Any] = raw_server if isinstance(raw_server, dict) else {}
            raw_booking = raw_config.get("booking")
            self.booking: dict[str, Any] = raw_booking if isinstance(raw_booking, dict) else {}
            _validate_booking_hours(self.booking)

            self.admin_telegram_ids: list[int] = _parse_admin_ids(raw_config.get("admin_telegram_ids", []))
            raw_masters = raw_config.get("initial_masters")
            self.initial_masters: list[dict[str, Any]] = raw_masters if isinstance(raw_masters, list) else []
            raw_services = raw_config.get("initial_services")
            self.initial_services: list[dict[str, Any]] = raw_services if isinstance(raw_services, list) else []

            is_preview = is_local_preview_enabled()
            self.dev_mode: bool = is_preview
            self.host, self.port, self.public_url = _resolve_server_binding(
                self.server, is_preview=is_preview
            )
            if is_preview and PREVIEW_ADMIN_TELEGRAM_ID not in self.admin_telegram_ids:
                self.admin_telegram_ids = [*self.admin_telegram_ids, PREVIEW_ADMIN_TELEGRAM_ID]
            self.allowed_origins: list[str] = _build_allowed_origins(
                self.server,
                host=self.host,
                port=self.port,
                public_url=self.public_url,
                dev_mode=self.dev_mode,
            )
        except Exception as e:
            logger.critical(f"Failed to load or validate configuration from {target_path}: {e}")
            sys.exit(1)

        effective_db_path = (DATA_DIR / "preview.db") if is_preview else DB_PATH
        self.db_path: Path = effective_db_path
        self.database_url: str = f"sqlite+aiosqlite:///{effective_db_path.as_posix()}"
        self._loaded = True
        return self

    def is_admin(self, telegram_id: int | None) -> bool:
        if not telegram_id:
            return False
        return int(telegram_id) in self.admin_telegram_ids


settings: Settings = Settings(lazy=True)


def init_config(config_path: Path | None = None) -> Settings:
    """Explicitly prepare runtime directories, environment variables, and configuration."""
    ensure_env_loaded()
    ensure_runtime_dirs()
    target_path = config_path or resolve_config_path(BASE_DIR)
    if (BASE_DIR / "data" / "config.json").is_file():
        seed_path = BASE_DIR / "data" / "config.json"
    elif (BASE_DIR / "config.json").is_file():
        seed_path = BASE_DIR / "config.json"
    else:
        seed_path = BUNDLED_CONFIG_PATH
    persisted_path = ensure_persisted_config(target_path, seed_path)
    return settings.load(config_path=persisted_path)


def get_settings() -> Settings:
    """Return initialized Settings instance, loading configuration lazily on first call."""
    return settings.ensure_loaded()
