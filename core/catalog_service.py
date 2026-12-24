from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import settings
from core.db_transactions import serializable_write
from core.exceptions import DomainError, DomainPermissionError, EntityNotFoundError
from core.logger import setup_logger
from core.master_binding_service import commit_master_telegram_binding
from core.models import (
    ACTIVE_BOOKING_STATUSES,
    Booking,
    Master,
    Service,
    to_money,
)

logger = setup_logger("catalog_service")


async def get_all_masters(session: AsyncSession, include_inactive: bool = True) -> list[Master]:
    stmt = select(Master).where(Master.archived_at.is_(None)).order_by(Master.id)
    if not include_inactive:
        stmt = stmt.where(Master.is_active.is_(True))
    res = await session.execute(stmt)
    return list(res.scalars().all())


async def get_master_by_id(session: AsyncSession, master_id: int) -> Master | None:
    res = await session.execute(select(Master).where(Master.id == master_id))
    return res.scalar_one_or_none()


async def get_service_by_id(session: AsyncSession, service_id: int) -> Service | None:
    res = await session.execute(select(Service).where(Service.id == service_id))
    return res.scalar_one_or_none()


async def get_master_by_telegram_id(session: AsyncSession, telegram_id: int) -> Master | None:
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
    telegram_username: str | None = None,
    telegram_id: int | None = None,
    admin_telegram_id: int | None = None,
) -> Master:
    if admin_telegram_id is not None and not settings.is_admin(admin_telegram_id):
        raise DomainPermissionError("Недостаточно прав администратора")

    clean_name = full_name.strip()
    if not clean_name:
        raise DomainError("Имя мастера не может быть пустым")
    if experience_years < 0:
        raise DomainError("Стаж мастера не может быть отрицательным")

    clean_tg = telegram_username.strip().lstrip("@") if telegram_username else None
    master = Master(
        full_name=clean_name,
        specialization=specialization.strip(),
        experience_years=int(experience_years),
        is_active=bool(is_active),
        telegram_username=clean_tg or None,
    )
    if telegram_id is not None:
        async with serializable_write(session, exclusive=True):
            session.add(master)
            await session.flush()
            bound = await commit_master_telegram_binding(
                session,
                master,
                telegram_id,
                clear_invite=True,
                allow_rebind_same_master=True,
            )
            logger.info(f"Master #{bound.id} '{bound.full_name}' created with telegram_id={bound.telegram_id}")
            return bound

    session.add(master)
    await session.commit()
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
        raise DomainError(
            f"Невозможно деактивировать мастера «{master.full_name}»: есть неподтверждённая запись "
            f"#{pending_booking.id} на {pending_booking.booking_date.strftime('%d.%m.%Y')}. "
            "Сначала подтвердите, переназначьте или отмените её."
        )


def _apply_master_text_fields(
    master: Master,
    *,
    full_name: str | None,
    specialization: str | None,
    experience_years: int | None,
    telegram_username: str | None,
) -> None:
    if full_name is not None:
        clean_name = full_name.strip()
        if not clean_name:
            raise DomainError("Имя мастера не может быть пустым")
        master.full_name = clean_name
    if specialization is not None:
        master.specialization = specialization.strip()
    if experience_years is not None:
        if experience_years < 0:
            raise DomainError("Стаж мастера не может быть отрицательным")
        master.experience_years = int(experience_years)
    if telegram_username is not None:
        clean_tg = telegram_username.strip().lstrip("@")
        master.telegram_username = clean_tg if clean_tg else None


async def update_master(
    session: AsyncSession,
    master_id: int,
    full_name: str | None = None,
    specialization: str | None = None,
    experience_years: int | None = None,
    is_active: bool | None = None,
    telegram_username: str | None = None,
    telegram_id: int | None = None,
    admin_telegram_id: int | None = None,
    *,
    clear_telegram_id: bool = False,
) -> Master:
    if admin_telegram_id is not None and not settings.is_admin(admin_telegram_id):
        raise DomainPermissionError("Недостаточно прав администратора")

    async with serializable_write(session, exclusive=True):
        res = await session.execute(select(Master).where(Master.id == master_id, Master.archived_at.is_(None)))
        master = res.scalar_one_or_none()
        if not master:
            raise EntityNotFoundError("Мастер не найден")

        _apply_master_text_fields(
            master,
            full_name=full_name,
            specialization=specialization,
            experience_years=experience_years,
            telegram_username=telegram_username,
        )
        if is_active is not None:
            target_active = bool(is_active)
            if not target_active and master.is_active:
                await _ensure_master_can_be_deactivated(session, master)
            master.is_active = target_active
        if clear_telegram_id:
            master.telegram_id = None
            master.bind_token_hash = None
            master.bind_token_expires_at = None
        elif telegram_id is not None:
            bound = await commit_master_telegram_binding(
                session,
                master,
                telegram_id,
                clear_invite=True,
                allow_rebind_same_master=True,
            )
            logger.info(f"Master #{bound.id} '{bound.full_name}' updated")
            return bound

        await session.commit()
        logger.info(f"Master #{master.id} '{master.full_name}' updated")
        return master


async def toggle_master_active(
    session: AsyncSession,
    master_id: int,
    admin_telegram_id: int | None = None,
    *,
    target_active: bool | None = None,
) -> Master:
    if admin_telegram_id is not None and not settings.is_admin(admin_telegram_id):
        raise DomainPermissionError("Недостаточно прав администратора")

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
        logger.info(f"Master #{master.id} '{master.full_name}' active set to {master.is_active}")
        return master


async def delete_master(
    session: AsyncSession,
    master_id: int,
    admin_telegram_id: int | None = None,
) -> Master:
    if admin_telegram_id is not None and not settings.is_admin(admin_telegram_id):
        raise DomainPermissionError("Удаление мастера доступно только администраторам")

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
            raise DomainError(
                f"Невозможно удалить мастера «{master.full_name}»: есть активная запись #{active_booking.id} "
                f"на {active_booking.booking_date.strftime('%d.%m.%Y')}. Сначала отмените или завершите запись."
            )

        master.is_active = False
        master.archived_at = datetime.now(UTC)
        await session.commit()
        logger.info(f"Master #{master.id} '{master.full_name}' archived by admin {admin_telegram_id}")
        return master


async def get_all_services(
    session: AsyncSession,
    include_inactive: bool = True,
    *,
    order_by_price: bool = False,
) -> list[Service]:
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
    description: str | None = None,
    duration_minutes: int = 60,
    price: float | Decimal = 0.0,
    is_active: bool = True,
    admin_telegram_id: int | None = None,
) -> Service:
    if admin_telegram_id is not None and not settings.is_admin(admin_telegram_id):
        raise DomainPermissionError("Недостаточно прав администратора")

    clean_name = name.strip()
    clean_category = category.strip()
    if not clean_name:
        raise DomainError("Название услуги не может быть пустым")
    if not clean_category:
        raise DomainError("Категория услуги не может быть пустой")
    if duration_minutes <= 0:
        raise DomainError("Длительность услуги должна быть больше 0 минут")
    money_price = to_money(price)
    if money_price < 0:
        raise DomainError("Цена услуги не может быть отрицательной")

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
    logger.info(f"Service #{service.id} '{service.name}' created in category '{service.category}'")
    return service


def _apply_service_text_fields(
    service: Service,
    *,
    category: str | None,
    name: str | None,
    description: str | None,
    clear_description: bool,
) -> None:
    if category is not None:
        clean_cat = category.strip()
        if not clean_cat:
            raise DomainError("Категория не может быть пустой")
        service.category = clean_cat
    if name is not None:
        clean_name = name.strip()
        if not clean_name:
            raise DomainError("Название услуги не может быть пустым")
        service.name = clean_name
    if clear_description:
        service.description = None
    elif description is not None:
        clean_desc = description.strip()
        service.description = clean_desc if clean_desc else None


def _apply_service_field_updates(
    service: Service,
    *,
    category: str | None,
    name: str | None,
    description: str | None,
    duration_minutes: int | None,
    price: float | Decimal | None,
    is_active: bool | None,
    clear_description: bool,
) -> None:
    _apply_service_text_fields(
        service,
        category=category,
        name=name,
        description=description,
        clear_description=clear_description,
    )
    if duration_minutes is not None:
        if duration_minutes <= 0:
            raise DomainError("Длительность услуги должна быть больше 0")
        service.duration_minutes = int(duration_minutes)
    if price is not None:
        money_price = to_money(price)
        if money_price < 0:
            raise DomainError("Цена услуги не может быть отрицательной")
        service.price = money_price
    if is_active is not None:
        service.is_active = bool(is_active)


async def update_service(
    session: AsyncSession,
    service_id: int,
    category: str | None = None,
    name: str | None = None,
    description: str | None = None,
    duration_minutes: int | None = None,
    price: float | Decimal | None = None,
    is_active: bool | None = None,
    admin_telegram_id: int | None = None,
    *,
    clear_description: bool = False,
) -> Service:
    if admin_telegram_id is not None and not settings.is_admin(admin_telegram_id):
        raise DomainPermissionError("Недостаточно прав администратора")

    async with serializable_write(session, exclusive=True):
        res = await session.execute(select(Service).where(Service.id == service_id, Service.archived_at.is_(None)))
        service = res.scalar_one_or_none()
        if not service:
            raise EntityNotFoundError("Услуга не найдена")

        _apply_service_field_updates(
            service,
            category=category,
            name=name,
            description=description,
            duration_minutes=duration_minutes,
            price=price,
            is_active=is_active,
            clear_description=clear_description,
        )

        await session.commit()
        logger.info(f"Service #{service.id} '{service.name}' updated")
        return service


async def delete_service(
    session: AsyncSession,
    service_id: int,
    admin_telegram_id: int | None = None,
) -> Service:
    if admin_telegram_id is not None and not settings.is_admin(admin_telegram_id):
        raise DomainPermissionError("Удаление услуги доступно только администраторам")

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
            raise DomainError(
                f"Невозможно удалить услугу «{service.name}»: есть активная запись #{active_booking.id} "
                f"на {active_booking.booking_date.strftime('%d.%m.%Y')}. Сначала отмените или завершите запись."
            )

        service.is_active = False
        service.archived_at = datetime.now(UTC)
        await session.commit()
        logger.info(f"Service #{service.id} '{service.name}' archived by admin {admin_telegram_id}")
        return service


async def update_service_price(
    session: AsyncSession,
    service_id: int,
    new_price: float | Decimal,
    admin_telegram_id: int,
) -> Service:
    if not settings.is_admin(admin_telegram_id):
        raise DomainPermissionError("Действие разрешено только администраторам")
    money_price = to_money(new_price)
    if money_price < 0:
        raise DomainError("Цена услуги не может быть отрицательной")

    async with serializable_write(session, exclusive=True):
        res = await session.execute(
            select(Service).where(Service.id == service_id, Service.archived_at.is_(None))
        )
        service = res.scalar_one_or_none()
        if not service:
            raise EntityNotFoundError("Услуга не найдена")

        service.price = money_price
        await session.commit()
        logger.info(f"Service #{service.id} '{service.name}' price updated to {service.price} by admin {admin_telegram_id}")
        return service


async def toggle_service_active(
    session: AsyncSession,
    service_id: int,
    admin_telegram_id: int,
    *,
    target_active: bool | None = None,
) -> Service:
    if not settings.is_admin(admin_telegram_id):
        raise DomainPermissionError("Действие разрешено только администраторам")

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
        logger.info(f"Service #{service.id} '{service.name}' active state set to {service.is_active}")
        return service
