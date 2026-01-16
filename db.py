"""Единый connection pool для модуля web_search.

Централизованное управление соединениями с БД.
Все файлы модуля используют этот pool через get_pool().
"""

import asyncio
import logging
import threading
from typing import Optional

import asyncpg

from src.config import VALIDATION_INFO

logger = logging.getLogger(__name__)

# Единый connection pool для всего модуля
_pool: Optional[asyncpg.Pool] = None
_pool_lock: asyncio.Lock | None = None
_pool_lock_loop: asyncio.AbstractEventLoop | None = None
_pool_lock_guard = threading.Lock()


def _get_lock() -> asyncio.Lock:
    """Получить lock (создаётся лениво в текущем event loop)."""
    global _pool_lock, _pool_lock_loop
    loop = asyncio.get_running_loop()
    if _pool_lock is None or _pool_lock_loop is not loop:
        with _pool_lock_guard:
            if _pool_lock is None or _pool_lock_loop is not loop:
                _pool_lock = asyncio.Lock()
                _pool_lock_loop = loop
    return _pool_lock


async def get_pool() -> asyncpg.Pool:
    """Получить connection pool (lazy initialization с защитой от race condition)."""
    global _pool
    if _pool is not None:
        return _pool

    async with _get_lock():
        # Double-check после захвата lock
        if _pool is None:
            _pool = await asyncpg.create_pool(**VALIDATION_INFO.to_dict())
            logger.info("web_search: создан единый connection pool")
    return _pool


async def close_pool() -> None:
    """Закрыть connection pool при завершении."""
    global _pool
    if _pool is not None:
        try:
            await asyncio.wait_for(_pool.close(), timeout=5.0)
        except asyncio.TimeoutError:
            logger.warning("Таймаут закрытия pool, принудительное завершение")
            _pool.terminate()
        _pool = None
        logger.info("web_search: connection pool закрыт")
