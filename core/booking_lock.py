import asyncio
from weakref import WeakKeyDictionary


class _LoopAwareAsyncLock:
    """Async mutex proxy maintaining a dedicated asyncio.Lock per running event loop."""

    def __init__(self) -> None:
        self._locks: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()

    def _get(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        lock = self._locks.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[loop] = lock
        return lock

    def locked(self) -> bool:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        lock = self._locks.get(loop)
        return lock.locked() if lock is not None else False

    async def acquire(self) -> bool:
        return await self._get().acquire()

    def release(self) -> None:
        self._get().release()

    async def __aenter__(self) -> "_LoopAwareAsyncLock":
        await self._get().acquire()
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        self._get().release()


# Global async mutex serializing bookings, catalog changes, and interval blocks.
booking_lock = _LoopAwareAsyncLock()
