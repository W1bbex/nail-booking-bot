"""FastAPI authentication and authorization dependencies."""

from __future__ import annotations

from typing import Annotated, cast

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import settings
from core.database import get_db
from core.db_transactions import close_readonly_sqlite_transaction
from core.exceptions import AuthenticationError, AuthServiceUnavailableError
from core.models import User
from core.security import get_or_create_user, resolve_request_identity, sync_user_admin_role

_NO_REQUEST: Request = cast(Request, None)
_NO_DB: AsyncSession = cast(AsyncSession, None)


def _extract_request_host_info(request: Request | None) -> tuple[str | None, str | None]:
    if request is None:
        return None, None
    client = getattr(request, "client", None)
    client_host = getattr(client, "host", None) if client is not None else None
    headers = getattr(request, "headers", None)
    host_header = headers.get("host") if headers is not None else None
    return (
        str(client_host) if client_host is not None else None,
        str(host_header) if host_header is not None else None,
    )


async def get_current_user(
    request: Request = _NO_REQUEST,
    x_telegram_init_data: Annotated[str | None, Header(alias="X-Telegram-Init-Data")] = None,
    x_dev_user_id: Annotated[str | None, Header(alias="X-Dev-User-Id")] = None,
    x_forwarded_for: Annotated[str | None, Header(alias="X-Forwarded-For")] = None,
    x_real_ip: Annotated[str | None, Header(alias="X-Real-IP")] = None,
    db: Annotated[AsyncSession, Depends(get_db)] = _NO_DB,
) -> User:
    client_host, host_header = _extract_request_host_info(request)
    try:
        telegram_id, full_name = resolve_request_identity(
            client_host=client_host,
            host_header=host_header,
            x_telegram_init_data=x_telegram_init_data,
            x_dev_user_id=x_dev_user_id,
            x_forwarded_for=x_forwarded_for,
            x_real_ip=x_real_ip,
        )
    except AuthServiceUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except AuthenticationError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
        ) from exc

    user = await get_or_create_user(db, telegram_id, full_name)
    await sync_user_admin_role(db, user, telegram_id)

    is_active = bool(user.is_active)
    await close_readonly_sqlite_transaction(db, preserve_objects=(user,))

    if not is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Ваш профиль деактивирован")

    return user


async def require_admin(user: Annotated[User, Depends(get_current_user)]) -> User:
    """Only configured administrator identities can use the administrator API."""
    if not settings.is_admin(user.telegram_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Недостаточно прав: раздел доступен только администраторам",
        )
    return user
