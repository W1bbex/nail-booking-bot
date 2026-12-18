import hashlib
import hmac
import json
import sqlite3
import time
from typing import Any, Dict, Optional, cast
from urllib.parse import parse_qsl

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import is_configured_bot_token, settings
from core.database import get_db
from core.db_transactions import close_readonly_sqlite_transaction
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


def _is_proxied_external(
    request: Optional[Request] = None,
    x_forwarded_for: Optional[str] = None,
    x_real_ip: Optional[str] = None,
) -> bool:
    """Detects whether the incoming request originated from an external network."""
    # 1. Direct socket peer and Host header checks
    if request is not None:
        if request.client and request.client.host:
            if request.client.host.strip().lower() not in TRUSTED_LOCAL_HOSTS:
                return True
        raw_host = request.headers.get("host") if hasattr(request, "headers") else None
        if isinstance(raw_host, str) and raw_host.strip():
            if _extract_host_name(raw_host) not in TRUSTED_LOCAL_HOSTS:
                return True

    # 2. X-Real-IP check
    if isinstance(x_real_ip, str) and x_real_ip.strip():
        if x_real_ip.strip().lower() not in TRUSTED_LOCAL_HOSTS:
            return True

    # 3. X-Forwarded-For chain inspection (any external hop indicates external traversal)
    if isinstance(x_forwarded_for, str) and x_forwarded_for.strip():
        for raw in x_forwarded_for.split(","):
            cleaned = raw.strip().lower()
            if cleaned and cleaned not in TRUSTED_LOCAL_HOSTS:
                return True

    return False



def validate_telegram_init_data(init_data: str, bot_token: str) -> Dict[str, Any]:
    if not init_data:
        raise ValueError("Отсутствуют данные авторизации Telegram (initData)")

    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = pairs.pop("hash", None)
    if not received_hash:
        raise ValueError("Отсутствует контрольный хеш hash в initData")

    check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    calculated_hash = hmac.new(secret_key, check_string.encode("utf-8"), hashlib.sha256).hexdigest()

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
        except Exception:
            pass

    return pairs


def _resolve_request_identity(
    *,
    request: Optional[Request],
    x_telegram_init_data: Optional[str],
    x_dev_user_id: Optional[str],
    x_forwarded_for: Optional[str],
    x_real_ip: Optional[str],
) -> tuple[int, str]:
    init_data_str = x_telegram_init_data if isinstance(x_telegram_init_data, str) else None
    is_external = _is_proxied_external(request, x_forwarded_for, x_real_ip)

    if settings.dev_mode and not is_external and (not init_data_str or init_data_str.startswith("dev")):
        if x_dev_user_id and x_dev_user_id.isascii() and x_dev_user_id.isdigit():
            telegram_id = int(x_dev_user_id)
            return telegram_id, f"Тестовый пользователь #{telegram_id}"
        telegram_id = settings.admin_telegram_ids[0] if settings.admin_telegram_ids else 999000111
        return telegram_id, "Тестовый администратор (Dev)"

    if not is_configured_bot_token(settings.bot_token):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Бот ещё не подключён к Telegram",
        )
    if not init_data_str:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Доступ разрешён только из Telegram Mini App (отсутствует X-Telegram-Init-Data)",
        )

    try:
        parsed = validate_telegram_init_data(init_data_str, settings.bot_token)
        tg_user = parsed.get("user") or {}
        telegram_id = int(tg_user.get("id", 0))
        first = tg_user.get("first_name") or ""
        last = tg_user.get("last_name") or ""
        full_name = f"{first} {last}".strip() or "Telegram пользователь"
    except Exception as e:
        logger.warning(f"Auth failed: {e}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Ошибка проверки Telegram авторизации: {e}",
        )

    if not telegram_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Не удалось определить Telegram ID")
    return telegram_id, full_name


async def _get_or_create_user(db: AsyncSession, telegram_id: int, full_name: str) -> User:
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


async def _sync_user_admin_role(db: AsyncSession, user: User, telegram_id: int) -> None:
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


async def get_current_user(
    request: Request = cast(Request, None),
    x_telegram_init_data: Optional[str] = Header(None, alias="X-Telegram-Init-Data"),
    x_dev_user_id: Optional[str] = Header(None, alias="X-Dev-User-Id"),
    x_forwarded_for: Optional[str] = Header(None, alias="X-Forwarded-For"),
    x_real_ip: Optional[str] = Header(None, alias="X-Real-IP"),
    db: AsyncSession = Depends(get_db),
) -> User:
    telegram_id, full_name = _resolve_request_identity(
        request=request,
        x_telegram_init_data=x_telegram_init_data,
        x_dev_user_id=x_dev_user_id,
        x_forwarded_for=x_forwarded_for,
        x_real_ip=x_real_ip,
    )
    user = await _get_or_create_user(db, telegram_id, full_name)
    await _sync_user_admin_role(db, user, telegram_id)

    is_active = bool(user.is_active)
    await close_readonly_sqlite_transaction(db, preserve_objects=(user,))

    if not is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Ваш профиль деактивирован")

    return user


async def require_admin(user: User = Depends(get_current_user)) -> User:
    """Only configured administrator identities can use the administrator API."""
    if not settings.is_admin(user.telegram_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Недостаточно прав: раздел доступен только администраторам",
        )
    return user

def canonical_phone_digits(phone: str) -> str:
    """Extracts digits and normalizes Russian national 11-digit '8...' numbers to '7...'."""
    raw = (phone or "").strip()
    digits = "".join(ch for ch in raw if ch.isdigit())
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
