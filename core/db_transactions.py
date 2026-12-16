"""Keyed async locking and SQLite BEGIN IMMEDIATE transaction helpers."""
import asyncio
import random
import sqlite3
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date
from typing import AsyncGenerator, Dict, Optional, Sequence
from weakref import WeakKeyDictionary, WeakSet

from sqlalchemy import Engine, event, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.pool import StaticPool

from core.models import Booking

_CONFIGURED_ENGINES: WeakSet[Engine] = WeakSet()


def configure_sqlite_engine(
    sync_engine: Engine,
    *,
    enable_wal: bool = True,
    busy_timeout_ms: int = 30000,
    enable_immediate: bool = True,
) -> None:
    """Attach SQLite PRAGMA and BEGIN mode listeners idempotently."""
    if sync_engine in _CONFIGURED_ENGINES:
        return
    _CONFIGURED_ENGINES.add(sync_engine)

    @event.listens_for(sync_engine, "connect")
    def _on_sqlite_connect(dbapi_connection, _connection_record) -> None:
        if enable_immediate:
            dbapi_connection.isolation_level = None
        cursor = dbapi_connection.cursor()
        if enable_wal:
            cursor.execute("PRAGMA journal_mode=WAL")
        if busy_timeout_ms > 0:
            cursor.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    if enable_immediate:

        @event.listens_for(sync_engine, "begin")
        def _on_sqlite_begin(conn) -> None:
            mode = conn.get_execution_options().get("sqlite_begin_mode")
            stmt = "BEGIN IMMEDIATE" if mode == "IMMEDIATE" else "BEGIN"
            conn.exec_driver_sql(stmt)


def date_lock_key(target_date: date) -> str:
    """Return canonical lock key for a salon booking date."""
    return f"date:{target_date.isoformat()}"


@dataclass(slots=True)
class _LoopTransactionState:
    cond: asyncio.Condition = field(default_factory=asyncio.Condition)
    active_shared: int = 0
    waiting_exclusive: int = 0
    exclusive_held: bool = False
    key_locks: Dict[str, asyncio.Lock] = field(default_factory=dict)
    key_refs: Dict[str, int] = field(default_factory=dict)


class _ExclusiveLockProxy:
    """Compatibility wrapper exposing asyncio.Lock-like methods over the exclusive RW gate."""

    def __init__(self, manager: "KeyedAsyncLockManager") -> None:
        self._manager = manager

    def locked(self) -> bool:
        return self._manager.is_exclusive_locked()

    async def acquire(self) -> bool:
        await self._manager.acquire_exclusive()
        return True

    def release(self) -> None:
        self._manager.release_exclusive()

    async def __aenter__(self) -> "_ExclusiveLockProxy":
        await self._manager.acquire_exclusive()
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        self._manager.release_exclusive()


class KeyedAsyncLockManager:
    """Per-event-loop RW gate with dead-lock-free canonically sorted keyed locks."""

    def __init__(self) -> None:
        self._states: WeakKeyDictionary[asyncio.AbstractEventLoop, _LoopTransactionState] = (
            WeakKeyDictionary()
        )

    def _state(self) -> _LoopTransactionState:
        loop = asyncio.get_running_loop()
        state = self._states.get(loop)
        if state is None:
            state = _LoopTransactionState()
            self._states[loop] = state
        return state

    def is_exclusive_locked(self) -> bool:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        state = self._states.get(loop)
        return state.exclusive_held if state is not None else False

    async def acquire_exclusive(self) -> None:
        state = self._state()
        async with state.cond:
            state.waiting_exclusive += 1
            try:
                while state.exclusive_held or state.active_shared > 0:
                    await state.cond.wait()
            finally:
                state.waiting_exclusive -= 1
            state.exclusive_held = True

    def release_exclusive(self) -> None:
        state = self._state()
        if not state.exclusive_held:
            return
        state.exclusive_held = False
        # asyncio.Condition.notify_all requires holding its underlying lock; schedule safely via task if needed.
        loop = asyncio.get_running_loop()
        if state.cond.locked():
            loop.create_task(self._notify_exclusive_released(state))
            return
        # Acquire synchronously only when uncontended; fallback to task otherwise.
        loop.create_task(self._notify_exclusive_released(state))

    async def _notify_exclusive_released(self, state: _LoopTransactionState) -> None:
        async with state.cond:
            state.cond.notify_all()

    async def _acquire_shared(self, keys: Sequence[str]) -> list[str]:
        state = self._state()
        ordered = sorted(set(keys))
        async with state.cond:
            while state.exclusive_held or state.waiting_exclusive > 0:
                await state.cond.wait()
            state.active_shared += 1

        acquired: list[str] = []
        try:
            for key in ordered:
                lock = state.key_locks.get(key)
                if lock is None:
                    lock = asyncio.Lock()
                    state.key_locks[key] = lock
                state.key_refs[key] = state.key_refs.get(key, 0) + 1
                try:
                    await lock.acquire()
                except BaseException:
                    state.key_refs[key] -= 1
                    if state.key_refs[key] <= 0:
                        state.key_refs.pop(key, None)
                        if not lock.locked():
                            state.key_locks.pop(key, None)
                    raise
                acquired.append(key)
        except BaseException:
            await self._release_shared(acquired)
            raise
        return ordered

    async def _release_shared(self, ordered: Sequence[str]) -> None:
        state = self._state()
        for key in reversed(ordered):
            lock = state.key_locks.get(key)
            if lock is not None and lock.locked():
                lock.release()
            remaining = state.key_refs.get(key, 0) - 1
            if remaining <= 0:
                state.key_refs.pop(key, None)
                if lock is not None and not lock.locked():
                    state.key_locks.pop(key, None)
            else:
                state.key_refs[key] = remaining

        async with state.cond:
            if state.active_shared > 0:
                state.active_shared -= 1
            if state.active_shared == 0:
                state.cond.notify_all()

    @asynccontextmanager
    async def scoped_lock(
        self,
        *,
        keys: Sequence[str] = (),
        exclusive: bool = False,
    ) -> AsyncGenerator[None, None]:
        if exclusive or not keys:
            await self.acquire_exclusive()
            try:
                yield
            finally:
                state = self._state()
                async with state.cond:
                    state.exclusive_held = False
                    state.cond.notify_all()
            return

        ordered = await self._acquire_shared(keys)
        try:
            yield
        finally:
            await self._release_shared(ordered)

    def exclusive_lock_proxy(self) -> _ExclusiveLockProxy:
        return _ExclusiveLockProxy(self)


transaction_manager = KeyedAsyncLockManager()


def _is_sqlite_session(session: AsyncSession) -> bool:
    bind = session.bind
    return bind is not None and bind.dialect.name == "sqlite"


def _is_static_pool_sqlite(session: AsyncSession) -> bool:
    bind = session.bind
    if bind is None or bind.dialect.name != "sqlite":
        return False
    engine = bind if isinstance(bind, AsyncEngine) else bind.engine
    return isinstance(engine.pool, StaticPool)


def _is_sqlite_busy_error(exc: OperationalError) -> bool:
    orig = getattr(exc, "orig", None)
    code = getattr(orig, "sqlite_errorcode", None)
    if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return True
    msg = str(exc).lower()
    return "database is locked" in msg or "database table is locked" in msg


async def _begin_immediate_if_sqlite(session: AsyncSession, *, max_attempts: int = 8) -> None:
    if not _is_sqlite_session(session) or _is_static_pool_sqlite(session) or session.in_transaction():
        return

    for attempt in range(max_attempts):
        try:
            await session.connection(execution_options={"sqlite_begin_mode": "IMMEDIATE"})
            return
        except OperationalError as exc:
            if not _is_sqlite_busy_error(exc) or attempt == max_attempts - 1:
                raise
            if session.in_transaction():
                await session.rollback()
            backoff = min(0.25, 0.015 * (2**attempt)) + random.uniform(0.0, 0.015)
            await asyncio.sleep(backoff)


@asynccontextmanager
async def serializable_write(
    session: AsyncSession,
    *,
    keys: Sequence[str] = (),
    exclusive: bool = False,
) -> AsyncGenerator[None, None]:
    """Serialize conflicting write scopes in-loop and open BEGIN IMMEDIATE on SQLite."""
    use_exclusive = exclusive or not keys or _is_static_pool_sqlite(session)
    async with transaction_manager.scoped_lock(
        keys=() if use_exclusive else keys,
        exclusive=use_exclusive,
    ):
        await _begin_immediate_if_sqlite(session)
        yield


async def _peek_booking_date(session: AsyncSession, booking_id: int) -> Optional[date]:
    stmt = select(Booking.booking_date).where(Booking.id == booking_id)
    bind = session.bind
    if not session.in_transaction() and isinstance(bind, AsyncEngine):
        async with bind.connect() as peek_conn:
            return (await peek_conn.execute(stmt)).scalar_one_or_none()
    return (await session.execute(stmt)).scalar_one_or_none()


@asynccontextmanager
async def booking_record_write(
    session: AsyncSession,
    booking_id: int,
    *,
    extra_dates: Sequence[date] = (),
) -> AsyncGenerator[Optional[Booking], None]:
    """Lock the booking's date(s), start an IMMEDIATE transaction, and load fresh ORM relations."""
    if _is_static_pool_sqlite(session):
        async with serializable_write(session, exclusive=True):
            booking = (
                await session.execute(
                    select(Booking)
                    .options(
                        selectinload(Booking.client_user),
                        selectinload(Booking.master),
                        selectinload(Booking.service),
                    )
                    .execution_options(populate_existing=True)
                    .where(Booking.id == booking_id)
                )
            ).scalar_one_or_none()
            yield booking
            return

    for _ in range(3):
        peek_date = await _peek_booking_date(session, booking_id)
        lock_dates = [d for d in (peek_date, *extra_dates) if d is not None]
        keys = [date_lock_key(d) for d in lock_dates] if lock_dates else [f"booking:{booking_id}"]
        async with serializable_write(session, keys=keys):
            booking = (
                await session.execute(
                    select(Booking)
                    .options(
                        selectinload(Booking.client_user),
                        selectinload(Booking.master),
                        selectinload(Booking.service),
                    )
                    .execution_options(populate_existing=True)
                    .where(Booking.id == booking_id)
                )
            ).scalar_one_or_none()
            if booking is not None and date_lock_key(booking.booking_date) not in keys:
                continue
            yield booking
            return

    async with serializable_write(session, exclusive=True):
        booking = (
            await session.execute(
                select(Booking)
                .options(
                    selectinload(Booking.client_user),
                    selectinload(Booking.master),
                    selectinload(Booking.service),
                )
                .execution_options(populate_existing=True)
                .where(Booking.id == booking_id)
            )
        ).scalar_one_or_none()
        yield booking
