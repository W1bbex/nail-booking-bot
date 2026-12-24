"""Keyed async locking and SQLite BEGIN IMMEDIATE transaction helpers."""

from __future__ import annotations

import asyncio
import random
import sqlite3
from collections.abc import AsyncGenerator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from weakref import WeakKeyDictionary, WeakSet, WeakValueDictionary

from sqlalchemy import Engine, event, select
from sqlalchemy.engine import Connection, ExecutionContext
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.pool import StaticPool

from core.logger import setup_logger
from core.models import Booking

logger = setup_logger("db_transactions")

_CONFIGURED_ENGINES: WeakSet[Engine] = WeakSet()
# Conservative read-only prefix allowlist: any other SQL start (including WITH/CTE,
# leading comments, or PRAGMA) marks sqlite_tx_has_writes=True so auto-rollback never
# discards a potential write when upgrading to BEGIN IMMEDIATE.
_SQLITE_READ_ONLY_PREFIXES = frozenset(
    {"SELECT", "EXPLAIN", "BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE"}
)


def _attach_sqlite_immediate_listeners(sync_engine: Engine) -> None:
    @event.listens_for(sync_engine, "begin")
    def _on_sqlite_begin(conn: Connection) -> None:
        mode = conn.get_execution_options().get("sqlite_begin_mode")
        effective_mode = "IMMEDIATE" if mode == "IMMEDIATE" else "DEFERRED"
        stmt = "BEGIN IMMEDIATE" if effective_mode == "IMMEDIATE" else "BEGIN"
        conn.exec_driver_sql(stmt)
        conn.info["sqlite_begin_mode"] = effective_mode
        conn.info["sqlite_tx_has_writes"] = False

    @event.listens_for(sync_engine, "before_cursor_execute")
    def _on_sqlite_before_execute(
        conn: Connection,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: ExecutionContext | None,
        _executemany: bool,
    ) -> None:
        if not conn.in_transaction():
            return
        stripped = statement.lstrip()
        if not stripped:
            return
        first_word = stripped.split(None, 1)[0].upper()
        if first_word not in _SQLITE_READ_ONLY_PREFIXES:
            conn.info["sqlite_tx_has_writes"] = True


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
    def _on_sqlite_connect(dbapi_connection: Any, _connection_record: Any) -> None:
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
        _attach_sqlite_immediate_listeners(sync_engine)


def date_lock_key(target_date: date) -> str:
    """Return canonical lock key for a salon booking date."""
    return f"date:{target_date.isoformat()}"


@dataclass(slots=True)
class _LoopTransactionState:
    exclusive_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    exclusive_gate: asyncio.Event = field(default_factory=asyncio.Event)
    no_shared: asyncio.Event = field(default_factory=asyncio.Event)
    active_shared: int = 0
    exclusive_held: bool = False
    key_locks: WeakValueDictionary[str, asyncio.Lock] = field(default_factory=WeakValueDictionary)

    def __post_init__(self) -> None:
        self.exclusive_gate.set()
        self.no_shared.set()


class _ExclusiveLockProxy:
    """Compatibility wrapper exposing asyncio.Lock-like methods over the exclusive RW gate."""

    def __init__(self, manager: KeyedAsyncLockManager) -> None:
        self._manager = manager

    def locked(self) -> bool:
        return self._manager.is_exclusive_locked()

    async def acquire(self) -> bool:
        await self._manager.acquire_exclusive()
        return True

    def release(self) -> None:
        self._manager.release_exclusive()

    async def __aenter__(self) -> _ExclusiveLockProxy:
        await self._manager.acquire_exclusive()
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        self._manager.release_exclusive()


class KeyedAsyncLockManager:
    """Per-event-loop RW gate with deadlock-free canonically sorted keyed locks.

    Lock acquisition order:
    - Exclusive scope: acquire ``exclusive_lock`` -> clear ``exclusive_gate`` (blocking new
      shared readers/writers so exclusive writers cannot starve) -> await ``no_shared``.
    - Keyed scope: wait while ``exclusive_gate`` is cleared -> increment ``active_shared`` ->
      acquire per-key locks strictly in ``sorted(set(keys))`` order via ``AsyncExitStack``.
    """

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
        await state.exclusive_lock.acquire()
        try:
            state.exclusive_gate.clear()
            await state.no_shared.wait()
        except BaseException:
            state.exclusive_gate.set()
            state.exclusive_lock.release()
            raise
        state.exclusive_held = True

    def release_exclusive(self) -> None:
        state = self._state()
        if not state.exclusive_held:
            return
        state.exclusive_held = False
        state.exclusive_gate.set()
        state.exclusive_lock.release()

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
                self.release_exclusive()
            return

        state = self._state()
        while not state.exclusive_gate.is_set():
            await state.exclusive_gate.wait()
        state.active_shared += 1
        state.no_shared.clear()

        try:
            locks: list[asyncio.Lock] = []
            for key in sorted(set(keys)):
                lock = state.key_locks.get(key)
                if lock is None:
                    lock = asyncio.Lock()
                    state.key_locks[key] = lock
                locks.append(lock)
            async with AsyncExitStack() as stack:
                for lock in locks:
                    await stack.enter_async_context(lock)
                yield
        finally:
            state.active_shared -= 1
            if state.active_shared == 0:
                state.no_shared.set()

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


async def close_readonly_sqlite_transaction(
    session: AsyncSession,
    *,
    preserve_objects: Sequence[object] = (),
) -> bool:
    """Close a clean read-only SQLite DEFERRED autobegin transaction so writes can BEGIN IMMEDIATE."""
    if not isinstance(session, AsyncSession):
        return False
    if not _is_sqlite_session(session) or _is_static_pool_sqlite(session):
        return False
    if not session.in_transaction():
        return False
    if session.new or session.dirty or session.deleted:
        return False

    conn = await session.connection()
    if conn.info.get("sqlite_begin_mode") == "IMMEDIATE":
        return False
    if conn.info.get("sqlite_tx_has_writes", True):
        return False

    for obj in preserve_objects:
        if obj in session:
            session.expunge(obj)
    await session.rollback()
    return True


async def _begin_immediate_if_sqlite(session: AsyncSession, *, max_attempts: int = 8) -> None:
    if not _is_sqlite_session(session) or _is_static_pool_sqlite(session):
        return

    if session.in_transaction():
        if not await close_readonly_sqlite_transaction(session):
            conn = await session.connection()
            if conn.info.get("sqlite_begin_mode") != "IMMEDIATE":
                logger.warning(
                    "SQLite transaction remains in DEFERRED mode because an active or unverified statement ran before serializable_write"
                )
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
    """Acquire in-process write locks and start SQLite BEGIN IMMEDIATE.

    Concurrency layers:
    1. KeyedAsyncLockManager: per-event-loop RW gate + sorted key locks (prevents in-loop
       races and deadlocks when multiple keys are locked). Non-reentrant.
    2. SQLite BEGIN IMMEDIATE + busy_timeout / bounded backoff: serializes cross-process
       writers before any write statement runs; clean read-only DEFERRED autobegin
       transactions are rolled back and upgraded automatically.
    3. DB constraints & triggers (partial unique index + overlap triggers): final
       integrity backstop.

    Transaction contract:
    - Callers own explicit ``await session.commit()`` on mutation paths.
    - On any unhandled exception (including ``CancelledError``), an active transaction
      on ``session`` is rolled back automatically before releasing the lock.
    - Do not nest ``serializable_write`` calls on the same event loop.
    """
    use_exclusive = exclusive or not keys or _is_static_pool_sqlite(session)
    async with transaction_manager.scoped_lock(
        keys=() if use_exclusive else keys,
        exclusive=use_exclusive,
    ):
        await _begin_immediate_if_sqlite(session)
        try:
            yield
        except BaseException:
            if isinstance(session, AsyncSession) and session.in_transaction():
                try:
                    await session.rollback()
                except Exception:
                    logger.warning(
                        "Failed to rollback session on serializable_write exit",
                        exc_info=True,
                    )
            raise


async def _peek_booking_date(session: AsyncSession, booking_id: int) -> date | None:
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
) -> AsyncGenerator[Booking | None, None]:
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
                await session.rollback()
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
