"""Three-channel secure Telegram binding service for studio masters.

Channels supported without silent username auto-bind:
1. One-time cryptographic invite deep-links (`https://t.me/<bot>?start=bind_<token>`),
   persisted only as SHA-256 hash + 24h TTL and burned atomically on use.
2. Explicit numeric Telegram ID assignment by studio administrators.
3. Two-step confirmation flow when an unbound master with matching @username runs /start
   without an invite token (admins approve or decline via inline buttons).
"""
import hashlib
import hmac
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import settings
from core.db_transactions import serializable_write
from core.exceptions import BookingConflictError, EntityNotFoundError
from core.logger import setup_logger
from core.models import Master, User
from core.sqlite_errors import matches_sqlite_constraint

logger = setup_logger("master_binding_service")

MASTER_BIND_INVITE_PREFIX = "bind_"
DEFAULT_BIND_INVITE_TTL_HOURS = 24


@dataclass(frozen=True, slots=True)
class MasterBindInvite:
    master_id: int
    master_name: str
    token: str
    expires_at: datetime
    deep_link: Optional[str] = None


def _utc_now_naive() -> datetime:
    """Return current UTC timestamp as naive datetime matching SQLite DateTime columns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _hash_bind_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.strip().encode("utf-8")).hexdigest()


def _normalize_username(username: Optional[str]) -> Optional[str]:
    if not username:
        return None
    cleaned = username.strip().lstrip("@").lower()
    return cleaned or None


def _validate_positive_telegram_id(telegram_id: int) -> int:
    if isinstance(telegram_id, bool) or not isinstance(telegram_id, int) or telegram_id <= 0:
        raise ValueError("Telegram ID мастера должен быть положительным целым числом")
    return int(telegram_id)


def _ensure_user_master_role(
    session: AsyncSession,
    existing_user: Optional[User],
    master: Master,
    telegram_id: int,
) -> None:
    if existing_user is not None:
        if not settings.is_admin(telegram_id):
            existing_user.role = "master"
    else:
        session.add(
            User(
                telegram_id=telegram_id,
                full_name=master.full_name,
                role="admin" if settings.is_admin(telegram_id) else "master",
            )
        )


async def commit_master_telegram_binding(
    session: AsyncSession,
    master: Master,
    telegram_id: int,
    *,
    clear_invite: bool = True,
    allow_rebind_same_master: bool = False,
) -> Master:
    """Atomically bind a master record to a validated Telegram user ID and promote User.role."""
    valid_tg_id = _validate_positive_telegram_id(telegram_id)

    if (
        not allow_rebind_same_master
        and master.telegram_id is not None
        and master.telegram_id != valid_tg_id
    ):
        raise BookingConflictError("Мастер уже привязан к другому Telegram-аккаунту")

    existing_owner = (
        await session.execute(
            select(Master).where(
                Master.telegram_id == valid_tg_id,
                Master.archived_at.is_(None),
                Master.id != master.id,
            )
        )
    ).scalars().first()
    if existing_owner is not None:
        raise BookingConflictError("Этот Telegram ID уже привязан к другому мастеру")

    master.telegram_id = valid_tg_id
    if clear_invite:
        master.bind_token_hash = None
        master.bind_token_expires_at = None

    user = (await session.execute(select(User).where(User.telegram_id == valid_tg_id))).scalar_one_or_none()
    _ensure_user_master_role(session, user, master, valid_tg_id)

    master_id = master.id
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        if matches_sqlite_constraint(
            exc,
            sqlite3.SQLITE_CONSTRAINT_UNIQUE,
            "UNIQUE constraint failed: masters.telegram_id",
        ) or "uq_masters_active_telegram_id" in str(exc):
            raise BookingConflictError("Этот Telegram ID уже привязан к другому мастеру") from exc
        if not matches_sqlite_constraint(
            exc,
            sqlite3.SQLITE_CONSTRAINT_UNIQUE,
            "UNIQUE constraint failed: users.telegram_id",
        ):
            raise

        master_ref = (
            await session.execute(
                select(Master).where(Master.id == master_id, Master.archived_at.is_(None))
            )
        ).scalar_one_or_none()
        existing_user = (
            await session.execute(select(User).where(User.telegram_id == valid_tg_id))
        ).scalar_one_or_none()
        if master_ref is None or existing_user is None:
            raise
        if (
            not allow_rebind_same_master
            and master_ref.telegram_id is not None
            and master_ref.telegram_id != valid_tg_id
        ):
            raise BookingConflictError("Мастер уже привязан к другому Telegram-аккаунту") from exc

        master_ref.telegram_id = valid_tg_id
        if clear_invite:
            master_ref.bind_token_hash = None
            master_ref.bind_token_expires_at = None
        _ensure_user_master_role(session, existing_user, master_ref, valid_tg_id)
        try:
            await session.commit()
        except IntegrityError as retry_exc:
            await session.rollback()
            if matches_sqlite_constraint(
                retry_exc,
                sqlite3.SQLITE_CONSTRAINT_UNIQUE,
                "UNIQUE constraint failed: masters.telegram_id",
            ) or "uq_masters_active_telegram_id" in str(retry_exc):
                raise BookingConflictError("Этот Telegram ID уже привязан к другому мастеру") from retry_exc
            raise
        master = master_ref

    await session.refresh(master)
    logger.info(f"Master #{master.id} '{master.full_name}' bound to telegram_id {valid_tg_id}")
    return master


async def create_master_bind_invite(
    session: AsyncSession,
    master_id: int,
    admin_telegram_id: Optional[int] = None,
    *,
    ttl_hours: int = DEFAULT_BIND_INVITE_TTL_HOURS,
    bot_username: Optional[str] = None,
) -> MasterBindInvite:
    """Create a single-use SHA-256-hashed invite link for binding a master account."""
    if admin_telegram_id is not None and not settings.is_admin(admin_telegram_id):
        raise PermissionError("Действие разрешено только администраторам")

    async with serializable_write(session, exclusive=True):
        master = (
            await session.execute(
                select(Master).where(Master.id == master_id, Master.archived_at.is_(None))
            )
        ).scalar_one_or_none()
        if master is None:
            raise EntityNotFoundError("Мастер не найден")

        raw_token = secrets.token_urlsafe(24)
        expires_at = _utc_now_naive() + timedelta(hours=max(1, int(ttl_hours)))
        master.bind_token_hash = _hash_bind_token(raw_token)
        master.bind_token_expires_at = expires_at
        await session.commit()

        clean_bot = bot_username.strip().lstrip("@") if bot_username else ""
        deep_link = (
            f"https://t.me/{clean_bot}?start={MASTER_BIND_INVITE_PREFIX}{raw_token}"
            if clean_bot
            else None
        )
        return MasterBindInvite(
            master_id=master.id,
            master_name=master.full_name,
            token=raw_token,
            expires_at=expires_at,
            deep_link=deep_link,
        )


async def bind_master_by_invite_token(
    session: AsyncSession,
    telegram_id: int,
    raw_token: str,
) -> Master:
    """Consume a single-use invite token and bind the master to telegram_id."""
    valid_tg_id = _validate_positive_telegram_id(telegram_id)
    cleaned_token = (raw_token or "").strip()
    if not cleaned_token:
        raise ValueError("Пустой токен привязки мастера")
    token_hash = _hash_bind_token(cleaned_token)

    async with serializable_write(session, exclusive=True):
        master = (
            await session.execute(
                select(Master).where(
                    Master.bind_token_hash == token_hash,
                    Master.archived_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if master is None or not master.bind_token_hash:
            raise ValueError("Ссылка-приглашение недействительна или уже использована")

        if (
            master.bind_token_expires_at is None
            or master.bind_token_expires_at.replace(tzinfo=None) <= _utc_now_naive()
        ):
            master.bind_token_hash = None
            master.bind_token_expires_at = None
            await session.commit()
            raise ValueError("Срок действия ссылки-приглашения истёк. Запросите новую у администратора")

        if not hmac.compare_digest(master.bind_token_hash, token_hash):
            raise ValueError("Ссылка-приглашение недействительна или уже использована")

        return await commit_master_telegram_binding(
            session,
            master,
            valid_tg_id,
            clear_invite=True,
            allow_rebind_same_master=False,
        )


async def bind_master_by_admin_telegram_id(
    session: AsyncSession,
    master_id: int,
    telegram_id: Optional[int],
    admin_telegram_id: Optional[int] = None,
) -> Master:
    """Explicitly bind (or unbind when telegram_id=None) a master by numeric Telegram ID."""
    if admin_telegram_id is not None and not settings.is_admin(admin_telegram_id):
        raise PermissionError("Действие разрешено только администраторам")

    async with serializable_write(session, exclusive=True):
        master = (
            await session.execute(
                select(Master).where(Master.id == master_id, Master.archived_at.is_(None))
            )
        ).scalar_one_or_none()
        if master is None:
            raise EntityNotFoundError("Мастер не найден")

        if telegram_id is None:
            master.telegram_id = None
            master.bind_token_hash = None
            master.bind_token_expires_at = None
            await session.commit()
            await session.refresh(master)
            return master

        return await commit_master_telegram_binding(
            session,
            master,
            telegram_id,
            clear_invite=True,
            allow_rebind_same_master=True,
        )


async def find_pending_username_bind_candidate(
    session: AsyncSession,
    telegram_id: int,
    username: Optional[str],
) -> Optional[Master]:
    """Read-only lookup for an unbound master matching @username (never auto-binds)."""
    if telegram_id <= 0:
        return None
    clean_name = _normalize_username(username)
    if not clean_name:
        return None

    already_bound = (
        await session.execute(
            select(Master.id).where(
                Master.telegram_id == telegram_id,
                Master.archived_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if already_bound is not None:
        return None

    res = await session.execute(
        select(Master)
        .where(
            func.lower(func.replace(Master.telegram_username, "@", "")) == clean_name,
            Master.telegram_id.is_(None),
            Master.archived_at.is_(None),
        )
        .order_by(Master.id.desc())
    )
    return res.scalars().first()


async def approve_master_bind_request(
    session: AsyncSession,
    master_id: int,
    candidate_telegram_id: int,
    admin_telegram_id: int,
) -> Master:
    """Confirm a 2-step @username master binding request on behalf of an administrator."""
    if not settings.is_admin(admin_telegram_id):
        raise PermissionError("Действие разрешено только администраторам")

    async with serializable_write(session, exclusive=True):
        master = (
            await session.execute(
                select(Master).where(Master.id == master_id, Master.archived_at.is_(None))
            )
        ).scalar_one_or_none()
        if master is None:
            raise EntityNotFoundError("Мастер не найден")

        return await commit_master_telegram_binding(
            session,
            master,
            candidate_telegram_id,
            clear_invite=True,
            allow_rebind_same_master=False,
        )
