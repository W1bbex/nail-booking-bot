import sqlite3
from datetime import datetime, timezone
from decimal import Decimal
from typing import List, Optional

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import settings
from core.db_transactions import serializable_write
from core.exceptions import EntityNotFoundError
from core.logger import setup_logger
from core.models import (
    ACTIVE_BOOKING_STATUSES,
    Booking,
    Master,
    Service,
    User,
    to_money,
)
from core.sqlite_errors import matches_sqlite_constraint

logger = setup_logger("catalog_service")


async def get_all_masters(session: AsyncSession, include_inactive: bool = True) -> List[Master]:
    stmt = select(Master).where(Master.archived_at.is_(None)).order_by(Master.id)
    if not include_inactive:
        stmt = stmt.where(Master.is_active.is_(True))
    res = await session.execute(stmt)
    return list(res.scalars().all())


async def get_master_by_id(session: AsyncSession, master_id: int) -> Optional[Master]:
    res = await session.execute(select(Master).where(Master.id == master_id))
    return res.scalar_one_or_none()


async def get_service_by_id(session: AsyncSession, service_id: int) -> Optional[Service]:
    res = await session.execute(select(Service).where(Service.id == service_id))
    return res.scalar_one_or_none()


async def get_master_by_telegram_id(session: AsyncSession, telegram_id: int) -> Optional[Master]:
    res = await session.execute(
        select(Master)
        .where(
            Master.telegram_id == telegram_id,
            Master.archived_at.is_(None),
        )
        .order_by(Master.id.desc())
    )
    return res.scalars().first()


async def create_master(
    session: AsyncSession,
    full_name: str,
    specialization: str,
    experience_years: int = 3,
    is_active: bool = True,
    telegram_username: Optional[str] = None,
    admin_telegram_id: Optional[int] = None,
) -> Master:
    if admin_telegram_id is not None and not settings.is_admin(admin_telegram_id):
        raise PermissionError("Недостаточно прав администратора")

    clean_name = full_name.strip()
    if not clean_name:
        raise ValueError("Имя мастера не может быть пустым")
    if experience_years < 0:
        raise ValueError("Стаж мастера не может быть отрицательным")

    clean_tg = telegram_username.strip().lstrip("@") if telegram_username else None
    master = Master(
        full_name=clean_name,
        specialization=specialization.strip(),
        experience_years=int(experience_years),
        is_active=bool(is_active),
        telegram_username=clean_tg or None,
    )
    session.add(master)
    await session.commit()
    await session.refresh(master)
    logger.info(f"Master #{master.id} '{master.full_name}' created")
    return master


async def _ensure_master_can_be_deactivated(session: AsyncSession, master: Master) -> None:
    pending_booking = (
        await session.execute(
            select(Booking).where(
                Booking.master_id == master.id,
                Booking.status.in_(("pending", "awaiting_client_choice")),
            )
        )
    ).scalars().first()
    if pending_booking is not None:
        raise ValueError(
            f"Невозможно деактивировать мастера «{master.full_name}»: есть неподтверждённая запись "
            f"#{pending_booking.id} на {pending_booking.booking_date.strftime('%d.%m.%Y')}. "
            "Сначала подтвердите, переназначьте или отмените её."
        )


async def update_master(
    session: AsyncSession,
    master_id: int,
    full_name: Optional[str] = None,
    specialization: Optional[str] = None,
    experience_years: Optional[int] = None,
    is_active: Optional[bool] = None,
    telegram_username: Optional[str] = None,
    admin_telegram_id: Optional[int] = None,
) -> Master:
    if admin_telegram_id is not None and not settings.is_admin(admin_telegram_id):
        raise PermissionError("Недостаточно прав администратора")

    async with serializable_write(session, exclusive=True):
        res = await session.execute(select(Master).where(Master.id == master_id, Master.archived_at.is_(None)))
        master = res.scalar_one_or_none()
        if not master:
            raise EntityNotFoundError("Мастер не найден")

        if full_name is not None:
            clean_name = full_name.strip()
            if not clean_name:
                raise ValueError("Имя мастера не может быть пустым")
            master.full_name = clean_name
        if specialization is not None:
            master.specialization = specialization.strip()
        if experience_years is not None:
            if experience_years < 0:
                raise ValueError("Стаж мастера не может быть отрицательным")
            master.experience_years = int(experience_years)
        if is_active is not None:
            target_active = bool(is_active)
            if not target_active and master.is_active:
                await _ensure_master_can_be_deactivated(session, master)
            master.is_active = target_active
        if telegram_username is not None:
            clean_tg = telegram_username.strip().lstrip("@")
            master.telegram_username = clean_tg if clean_tg else None

        await session.commit()
        await session.refresh(master)
        logger.info(f"Master #{master.id} '{master.full_name}' updated")
        return master


async def toggle_master_active(
    session: AsyncSession,
    master_id: int,
    admin_telegram_id: Optional[int] = None,
    *,
    target_active: Optional[bool] = None,
) -> Master:
    if admin_telegram_id is not None and not settings.is_admin(admin_telegram_id):
        raise PermissionError("Недостаточно прав администратора")

    async with serializable_write(session, exclusive=True):
        res = await session.execute(select(Master).where(Master.id == master_id, Master.archived_at.is_(None)))
        master = res.scalar_one_or_none()
        if not master:
            raise EntityNotFoundError("Мастер не найден")

        next_active = bool(target_active) if target_active is not None else not master.is_active
        if not next_active and master.is_active:
            await _ensure_master_can_be_deactivated(session, master)

        master.is_active = next_active
        await session.commit()
        await session.refresh(master)
        logger.info(f"Master #{master.id} '{master.full_name}' active set to {master.is_active}")
        return master


async def delete_master(
    session: AsyncSession,
    master_id: int,
    admin_telegram_id: Optional[int] = None,
) -> Master:
    if admin_telegram_id is not None and not settings.is_admin(admin_telegram_id):
        raise PermissionError("Удаление мастера доступно только администраторам")

    async with serializable_write(session, exclusive=True):
        res = await session.execute(select(Master).where(Master.id == master_id, Master.archived_at.is_(None)))
        master = res.scalar_one_or_none()
        if not master:
            raise EntityNotFoundError("Мастер не найден")

        active_booking = (await session.execute(
            select(Booking).where(
                Booking.master_id == master_id,
                Booking.status.in_(ACTIVE_BOOKING_STATUSES),
            )
        )).scalars().first()
        if active_booking:
            raise ValueError(
                f"Невозможно удалить мастера «{master.full_name}»: есть активная запись #{active_booking.id} "
                f"на {active_booking.booking_date.strftime('%d.%m.%Y')}. Сначала отмените или завершите запись."
            )

        master.is_active = False
        master.archived_at = datetime.now(timezone.utc)
        await session.commit()
        await session.refresh(master)
        logger.info(f"Master #{master.id} '{master.full_name}' archived by admin {admin_telegram_id}")
        return master


async def get_all_services(
    session: AsyncSession,
    include_inactive: bool = True,
    *,
    order_by_price: bool = False,
) -> List[Service]:
    order_col = Service.price if order_by_price else Service.name
    stmt = select(Service).where(Service.archived_at.is_(None)).order_by(Service.category, order_col)
    if not include_inactive:
        stmt = stmt.where(Service.is_active.is_(True))
    res = await session.execute(stmt)
    return list(res.scalars().all())


async def create_service(
    session: AsyncSession,
    category: str,
    name: str,
    description: Optional[str] = None,
    duration_minutes: int = 60,
    price: float | Decimal = 0.0,
    is_active: bool = True,
    admin_telegram_id: Optional[int] = None,
) -> Service:
    if admin_telegram_id is not None and not settings.is_admin(admin_telegram_id):
        raise PermissionError("Недостаточно прав администратора")

    clean_name = name.strip()
    clean_category = category.strip()
    if not clean_name:
        raise ValueError("Название услуги не может быть пустым")
    if not clean_category:
        raise ValueError("Категория услуги не может быть пустой")
    if duration_minutes <= 0:
        raise ValueError("Длительность услуги должна быть больше 0 минут")
    money_price = to_money(price)
    if money_price < 0:
        raise ValueError("Цена услуги не может быть отрицательной")

    clean_desc = description.strip() if description is not None else None
    service = Service(
        category=clean_category,
        name=clean_name,
        description=clean_desc or None,
        duration_minutes=int(duration_minutes),
        price=money_price,
        is_active=bool(is_active),
    )
    session.add(service)
    await session.commit()
    await session.refresh(service)
    logger.info(f"Service #{service.id} '{service.name}' created in category '{service.category}'")
    return service


async def update_service(
    session: AsyncSession,
    service_id: int,
    category: Optional[str] = None,
    name: Optional[str] = None,
    description: Optional[str] = None,
    duration_minutes: Optional[int] = None,
    price: Optional[float | Decimal] = None,
    is_active: Optional[bool] = None,
    admin_telegram_id: Optional[int] = None,
    *,
    clear_description: bool = False,
) -> Service:
    if admin_telegram_id is not None and not settings.is_admin(admin_telegram_id):
        raise PermissionError("Недостаточно прав администратора")

    async with serializable_write(session, exclusive=True):
        res = await session.execute(select(Service).where(Service.id == service_id, Service.archived_at.is_(None)))
        service = res.scalar_one_or_none()
        if not service:
            raise EntityNotFoundError("Услуга не найдена")

        if category is not None:
            clean_cat = category.strip()
            if not clean_cat:
                raise ValueError("Категория не может быть пустой")
            service.category = clean_cat
        if name is not None:
            clean_name = name.strip()
            if not clean_name:
                raise ValueError("Название услуги не может быть пустым")
            service.name = clean_name
        if clear_description:
            service.description = None
        elif description is not None:
            clean_desc = description.strip()
            service.description = clean_desc if clean_desc else None
        if duration_minutes is not None:
            if duration_minutes <= 0:
                raise ValueError("Длительность услуги должна быть больше 0")
            service.duration_minutes = int(duration_minutes)
        if price is not None:
            money_price = to_money(price)
            if money_price < 0:
                raise ValueError("Цена услуги не может быть отрицательной")
            service.price = money_price
        if is_active is not None:
            service.is_active = bool(is_active)

        await session.commit()
        await session.refresh(service)
        logger.info(f"Service #{service.id} '{service.name}' updated")
        return service


async def delete_service(
    session: AsyncSession,
    service_id: int,
    admin_telegram_id: Optional[int] = None,
) -> Service:
    if admin_telegram_id is not None and not settings.is_admin(admin_telegram_id):
        raise PermissionError("Удаление услуги доступно только администраторам")

    async with serializable_write(session, exclusive=True):
        res = await session.execute(select(Service).where(Service.id == service_id, Service.archived_at.is_(None)))
        service = res.scalar_one_or_none()
        if not service:
            raise EntityNotFoundError("Услуга не найдена")

        active_booking = (await session.execute(
            select(Booking).where(
                Booking.service_id == service_id,
                Booking.status.in_(ACTIVE_BOOKING_STATUSES),
            )
        )).scalars().first()
        if active_booking:
            raise ValueError(
                f"Невозможно удалить услугу «{service.name}»: есть активная запись #{active_booking.id} "
                f"на {active_booking.booking_date.strftime('%d.%m.%Y')}. Сначала отмените или завершите запись."
            )

        service.is_active = False
        service.archived_at = datetime.now(timezone.utc)
        await session.commit()
        await session.refresh(service)
        logger.info(f"Service #{service.id} '{service.name}' archived by admin {admin_telegram_id}")
        return service


async def update_service_price(
    session: AsyncSession,
    service_id: int,
    new_price: float | Decimal,
    admin_telegram_id: int,
) -> Service:
    if not settings.is_admin(admin_telegram_id):
        raise PermissionError("Действие разрешено только администраторам")
    money_price = to_money(new_price)
    if money_price <= 0:
        raise ValueError("Цена услуги должна быть больше нуля")

    async with serializable_write(session, exclusive=True):
        res = await session.execute(
            select(Service).where(Service.id == service_id, Service.archived_at.is_(None))
        )
        service = res.scalar_one_or_none()
        if not service:
            raise EntityNotFoundError("Услуга не найдена")

        service.price = money_price
        await session.commit()
        await session.refresh(service)
        logger.info(f"Service #{service.id} '{service.name}' price updated to {service.price} by admin {admin_telegram_id}")
        return service


async def toggle_service_active(
    session: AsyncSession,
    service_id: int,
    admin_telegram_id: int,
    *,
    target_active: Optional[bool] = None,
) -> Service:
    if not settings.is_admin(admin_telegram_id):
        raise PermissionError("Действие разрешено только администраторам")

    async with serializable_write(session, exclusive=True):
        res = await session.execute(
            select(Service).where(Service.id == service_id, Service.archived_at.is_(None))
        )
        service = res.scalar_one_or_none()
        if not service:
            raise EntityNotFoundError("Услуга не найдена")

        if target_active is not None:
            service.is_active = bool(target_active)
        else:
            service.is_active = not service.is_active
        await session.commit()
        await session.refresh(service)
        logger.info(f"Service #{service.id} '{service.name}' active state set to {service.is_active}")
        return service


async def bind_master_by_telegram(
    session: AsyncSession,
    telegram_id: int,
    username: Optional[str],
) -> Optional[Master]:
    if not username:
        return None
    clean_name = username.strip().lstrip("@").lower()
    if not clean_name:
        return None

    res = await session.execute(
        select(Master).where(
            func.lower(func.replace(Master.telegram_username, "@", "")) == clean_name,
            Master.archived_at.is_(None),
        ).order_by(Master.id.desc())
    )
    master = res.scalars().first()
    if not master:
        return None

    if master.telegram_id is not None and master.telegram_id != telegram_id:
        logger.warning(
            f"Refusing to rebind Master #{master.id} (@{clean_name}) from telegram_id {master.telegram_id} to {telegram_id}"
        )
        return None

    existing_owner = (
        await session.execute(
            select(Master).where(
                Master.telegram_id == telegram_id,
                Master.archived_at.is_(None),
                Master.id != master.id,
            )
        )
    ).scalars().first()
    if existing_owner is not None:
        logger.warning(
            f"Refusing to bind telegram_id {telegram_id} to Master #{master.id} (@{clean_name}): "
            f"already bound to Master #{existing_owner.id}"
        )
        return None

    master.telegram_id = telegram_id
    user_res = await session.execute(select(User).where(User.telegram_id == telegram_id))
    user = user_res.scalar_one_or_none()
    if user:
        if not settings.is_admin(telegram_id):
            user.role = "master"
    else:
        user = User(
            telegram_id=telegram_id,
            full_name=master.full_name,
            role="admin" if settings.is_admin(telegram_id) else "master",
        )
        session.add(user)

    master_id = master.id
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        if matches_sqlite_constraint(
            exc,
            sqlite3.SQLITE_CONSTRAINT_UNIQUE,
            "UNIQUE constraint failed: masters.telegram_id",
        ):
            logger.warning(
                f"Concurrent bind conflict for Master #{master_id} (@{clean_name}, telegram_id={telegram_id})"
            )
            return None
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
            await session.execute(select(User).where(User.telegram_id == telegram_id))
        ).scalar_one_or_none()
        if master_ref is None or existing_user is None:
            raise
        if master_ref.telegram_id is not None and master_ref.telegram_id != telegram_id:
            return None
        master_ref.telegram_id = telegram_id
        if not settings.is_admin(telegram_id):
            existing_user.role = "master"
        try:
            await session.commit()
        except IntegrityError as retry_exc:
            await session.rollback()
            if matches_sqlite_constraint(
                retry_exc,
                sqlite3.SQLITE_CONSTRAINT_UNIQUE,
                "UNIQUE constraint failed: masters.telegram_id",
            ):
                logger.warning(
                    f"Concurrent bind conflict for Master #{master_id} (@{clean_name}, telegram_id={telegram_id})"
                )
                return None
            raise
        master = master_ref
    await session.refresh(master)
    logger.info(f"Master #{master.id} '{master.full_name}' successfully bound to telegram_id {telegram_id} (@{clean_name})")
    return master
