"""Pure Telegram initData verification, identity resolution, user sync, and phone utilities."""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import time
from typing import Any
from urllib.parse import parse_qsl

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import is_configured_bot_token, settings
from core.exceptions import AuthenticationError, AuthServiceUnavailableError
from core.logger import setup_logger
from core.models import Master, User
from core.sqlite_errors import matches_sqlite_constraint

logger = setup_logger("security")

MAX_AUTH_AGE_SECONDS = 10800  # 3 hours
TRUSTED_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}


def _extract_host_name(raw_host: str) -> str:
    cleaned = raw_host.strip().lower()
    if not cleaned:
        return ""
    if cleaned.startswith("["):
        end_bracket = cleaned.find("]")
        if end_bracket > 1:
            return cleaned[1:end_bracket]
        return cleaned
    if cleaned.count(":") == 1:
        host_part, _ = cleaned.rsplit(":", 1)
        return host_part.strip()
    return cleaned


def is_proxied_external(
    *,
    client_host: str | None = None,
    host_header: str | None = None,
    x_forwarded_for: str | None = None,
    x_real_ip: str | None = None,
) -> bool:
    """Return True when request metadata indicates an external or reverse-proxied origin."""
    if isinstance(x_forwarded_for, str) and x_forwarded_for.strip():
        parts = [p.strip() for p in x_forwarded_for.split(",") if p.strip()]
        if any(_extract_host_name(ip) not in TRUSTED_LOCAL_HOSTS for ip in parts):
            return True
    if isinstance(x_real_ip, str) and x_real_ip.strip():
        if _extract_host_name(x_real_ip) not in TRUSTED_LOCAL_HOSTS:
            return True
    if isinstance(client_host, str) and client_host.strip():
        if _extract_host_name(client_host) not in TRUSTED_LOCAL_HOSTS:
            return True
    if isinstance(host_header, str) and host_header.strip():
        if _extract_host_name(host_header) not in TRUSTED_LOCAL_HOSTS:
            return True
    return False


def validate_telegram_init_data(init_data: str, bot_token: str) -> dict[str, Any]:
    """Validate Telegram WebApp initData HMAC-SHA256 signature and auth_date freshness."""
    if not init_data:
        raise ValueError("Пустой initData")
    if not bot_token:
        raise ValueError("Отсутствует токен бота для валидации")

    pairs: dict[str, Any] = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = pairs.pop("hash", None)
    if not received_hash:
        raise ValueError("Отсутствует параметр hash в initData")

    check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    calculated_hash = hmac.new(secret_key, check_string.encode("utf-8"), hashlib.sha256).hexdigest()

    if not isinstance(received_hash, str) or not received_hash.isascii():
        raise ValueError("Подпись Telegram initData не прошла проверку подлинности")
    if not hmac.compare_digest(calculated_hash, received_hash):
        raise ValueError("Подпись Telegram initData не прошла проверку подлинности")

    try:
        auth_date = int(pairs.get("auth_date", "0") or 0)
    except (ValueError, TypeError):
        auth_date = 0

    if not auth_date or (time.time() - auth_date > MAX_AUTH_AGE_SECONDS) or (auth_date > time.time() + 60):
        raise ValueError("Срок действия сессии Telegram истёк или некорректен (auth_date)")

    if "user" in pairs:
        try:
            pairs["user"] = json.loads(pairs["user"])
        except json.JSONDecodeError as exc:
            raise ValueError("Некорректный JSON поля user в Telegram initData") from exc

    return pairs


def resolve_request_identity(
    *,
    client_host: str | None = None,
    host_header: str | None = None,
    x_telegram_init_data: str | None = None,
    x_dev_user_id: str | None = None,
    x_forwarded_for: str | None = None,
    x_real_ip: str | None = None,
) -> tuple[int, str]:
    """Resolve authenticated (telegram_id, full_name) from headers or local dev mode."""
    init_data_str = x_telegram_init_data if isinstance(x_telegram_init_data, str) else None
    is_external = is_proxied_external(
        client_host=client_host,
        host_header=host_header,
        x_forwarded_for=x_forwarded_for,
        x_real_ip=x_real_ip,
    )

    if settings.dev_mode and not is_external and (not init_data_str or init_data_str.startswith("dev")):
        if x_dev_user_id and x_dev_user_id.isascii() and x_dev_user_id.isdigit():
            telegram_id = int(x_dev_user_id)
            if telegram_id > 0:
                return telegram_id, f"Тестовый пользователь #{telegram_id}"
        telegram_id = settings.admin_telegram_ids[0] if settings.admin_telegram_ids else 999000111
        return telegram_id, "Тестовый администратор (Dev)"

    if not is_configured_bot_token(settings.bot_token):
        raise AuthServiceUnavailableError("Бот ещё не подключён к Telegram")
    if not init_data_str:
        raise AuthenticationError(
            "Доступ разрешён только из Telegram Mini App (отсутствует X-Telegram-Init-Data)"
        )

    try:
        parsed = validate_telegram_init_data(init_data_str, settings.bot_token)
        tg_user = parsed.get("user")
        if not isinstance(tg_user, dict):
            raise ValueError("Некорректные данные пользователя в initData")
        telegram_id = int(tg_user.get("id", 0))
        first = tg_user.get("first_name") or ""
        last = tg_user.get("last_name") or ""
        full_name = f"{first} {last}".strip() or "Telegram пользователь"
    except ValueError as exc:
        logger.warning(f"Auth failed: {exc}")
        raise AuthenticationError(f"Ошибка проверки Telegram авторизации: {exc}") from exc
    except Exception as exc:
        logger.warning(f"Auth failed unexpectedly ({type(exc).__name__}): {exc}")
        raise AuthenticationError("Ошибка проверки Telegram авторизации") from exc

    if not telegram_id:
        raise AuthenticationError("Не удалось определить Telegram ID")
    return telegram_id, full_name


async def get_or_create_user(db: AsyncSession, telegram_id: int, full_name: str) -> User:
    """Return existing user by Telegram ID or create a new record safely under concurrency."""
    user = (await db.execute(select(User).where(User.telegram_id == telegram_id))).scalar_one_or_none()
    if user is not None:
        return user

    user = User(
        telegram_id=telegram_id,
        full_name=full_name,
        role="admin" if settings.is_admin(telegram_id) else "client",
        is_active=True,
    )
    db.add(user)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if not matches_sqlite_constraint(
            exc, sqlite3.SQLITE_CONSTRAINT_UNIQUE, "UNIQUE constraint failed: users.telegram_id"
        ):
            raise
        user = (await db.execute(select(User).where(User.telegram_id == telegram_id))).scalar_one_or_none()
        if user is None:
            await db.rollback()
            raise
    return user


async def sync_user_admin_role(db: AsyncSession, user: User, telegram_id: int) -> None:
    """Synchronize stored user.role with configured admin_telegram_ids and active master binding."""
    if settings.is_admin(telegram_id):
        if user.role != "admin":
            user.role = "admin"
            await db.commit()
        return

    if user.role == "admin":
        bound_master = (
            await db.execute(
                select(Master)
                .where(Master.telegram_id == telegram_id, Master.archived_at.is_(None))
                .order_by(Master.id.desc())
            )
        ).scalars().first()
        user.role = "master" if bound_master else "client"
        await db.commit()


def canonical_phone_digits(phone: str) -> str:
    """Extracts digits and normalizes Russian national 11-digit '8...' numbers to '7...'."""
    raw = (phone or "").strip()
    digits = "".join(ch for ch in raw if ch.isascii() and ch.isdigit())
    if not raw.startswith("+") and len(digits) == 11 and digits.startswith("8"):
        return "7" + digits[1:]
    return digits


def normalize_phone(raw: str) -> str:
    """Normalizes a phone string into canonical E.164-like form when possible."""
    digits = canonical_phone_digits(raw)
    if digits:
        return "+" + digits
    return (raw or "").strip()


def deterministic_virtual_telegram_id(phone: str, salt: str = "") -> int:
    """Generates a deterministic negative virtual telegram ID from client phone."""
    clean = canonical_phone_digits(phone) or "0000000000"
    seed = f"{clean}#{salt}" if salt else clean
    digest = int(hashlib.sha256(seed.encode("utf-8")).hexdigest()[:15], 16)
    return -(digest % (10**15) + 1)
