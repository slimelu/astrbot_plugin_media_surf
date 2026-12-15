"""LRU with per-entry TTL and one lookup per key on the owning event loop."""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Hashable
from typing import Generic, TypeVar

K = TypeVar("K", bound=Hashable)
V = TypeVar("V")
_MISSING = object()


class LRUTTLCache(Generic[K, V]):
    __slots__ = ("_inflight", "_max_size", "_store", "_ttl")

    def __init__(self, *, max_size: int, ttl_seconds: float) -> None:
        if max_size < 1:
            raise ValueError("max_size must be >= 1")
        self._max_size = max_size
        self._ttl = float(ttl_seconds)
        self._store: OrderedDict[K, tuple[V, float]] = OrderedDict()
        self._inflight: dict[K, asyncio.Future] = {}

    def _lookup(self, key: K):
        if entry := self._store.get(key):
            value, expires_at = entry
            if expires_at > time.monotonic():
                self._store.move_to_end(key)
                return value
            del self._store[key]
        return _MISSING

    async def get(self, key: K) -> V | None:
        value = self._lookup(key)
        return None if value is _MISSING else value

    async def set(self, key: K, value: V) -> None:
        self._inflight.pop(key, None)
        self._store[key] = (value, time.monotonic() + self._ttl)
        self._store.move_to_end(key)
        if len(self._store) > self._max_size:
            self._store.popitem(last=False)

    async def invalidate(self, key: K) -> None:
        self._inflight.pop(key, None)
        self._store.pop(key, None)

    async def clear(self) -> None:
        self._inflight.clear()
        self._store.clear()

    async def get_or_set(self, key: K, factory: Callable[[], Awaitable[V]]) -> V:
        # All state changes are synchronous. Only the lookup or its waiters suspend.
        while True:
            cached = self._lookup(key)
            if cached is not _MISSING:
                return cached
            pending = self._inflight.get(key)
            if pending is None:
                break
            result = await asyncio.shield(pending)
            if result is not _MISSING:
                return result

        pending = self._inflight[key] = asyncio.get_running_loop().create_future()
        try:
            value = await factory()
            if self._inflight.get(key) is pending:
                await self.set(key, value)
            pending.set_result(value)
            return value
        except asyncio.CancelledError:
            pending.set_result(_MISSING)  # A surviving caller can take over.
            raise
        except BaseException as exc:
            pending.set_exception(exc)
            pending.exception()
            raise
        finally:
            if self._inflight.get(key) is pending:
                del self._inflight[key]

    def __len__(self) -> int:
        return len(self._store)
