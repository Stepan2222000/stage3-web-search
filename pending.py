"""Работа с pending URLs для режима восстановления.

Хранение в БД: image_scraper.pending_urls (validation_info)
"""

import asyncio
import logging
from dataclasses import dataclass
from typing import Optional

import asyncpg

from src.config import VALIDATION_INFO

logger = logging.getLogger(__name__)

# Connection pool (инициализируется лениво)
_pool: Optional[asyncpg.Pool] = None


@dataclass
class PendingURL:
    """URL для скрейпинга через Scrapfly."""

    url: str
    needs_price: bool
    needs_weight: bool
    title: Optional[str] = None
    snippet: Optional[str] = None


async def _get_pool() -> asyncpg.Pool:
    """Получить connection pool (lazy initialization)."""
    global _pool
    if _pool is None:
        _pool = await asyncpg.create_pool(**VALIDATION_INFO.to_dict())
        logger.info("Создан connection pool для pending URLs")
    return _pool


async def check_pending_urls(smart_article: str) -> bool:
    """@alg: web-search/check-pending-urls

    Проверка наличия pending URLs для артикула.
    Если есть — режим ВОССТАНОВЛЕНИЕ (пропустить Serper).
    """
    pool = await _get_pool()
    async with pool.acquire() as conn:
        count = await conn.fetchval(
            """
            SELECT COUNT(*) FROM image_scraper.pending_urls
            WHERE smart_article = $1
            """,
            smart_article,
        )
    has_pending = count > 0
    if has_pending:
        logger.info(f"Pending URLs найдены для {smart_article}: режим ВОССТАНОВЛЕНИЕ")
    return has_pending


async def load_pending_urls(smart_article: str) -> list[PendingURL]:
    """@alg: web-search/load-pending-urls

    Загрузка pending URLs для восстановления.
    После загрузки — переход к Scrapfly (task 3.14).
    """
    pool = await _get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT url, needs_price, needs_weight, title, snippet
            FROM image_scraper.pending_urls
            WHERE smart_article = $1
            ORDER BY id
            """,
            smart_article,
        )

    urls = [
        PendingURL(
            url=row["url"],
            needs_price=row["needs_price"],
            needs_weight=row["needs_weight"],
            title=row["title"],
            snippet=row["snippet"],
        )
        for row in rows
    ]
    logger.info(f"Загружено pending URLs для {smart_article}: {len(urls)}")
    return urls


async def save_pending_urls(smart_article: str, urls: list[PendingURL]) -> None:
    """@alg: web-search/save-pending-urls

    Сохранение URL в pending для Scrapfly.
    Структура: smart_article, url, needs_price, needs_weight, title, snippet.
    """
    if not urls:
        return

    pool = await _get_pool()
    async with pool.acquire() as conn:
        # Используем INSERT ... ON CONFLICT для идемпотентности
        await conn.executemany(
            """
            INSERT INTO image_scraper.pending_urls
                (smart_article, url, needs_price, needs_weight, title, snippet)
            VALUES ($1, $2, $3, $4, $5, $6)
            ON CONFLICT (smart_article, url) DO UPDATE
            SET needs_price = EXCLUDED.needs_price,
                needs_weight = EXCLUDED.needs_weight,
                title = EXCLUDED.title,
                snippet = EXCLUDED.snippet
            """,
            [
                (
                    smart_article,
                    u.url,
                    u.needs_price,
                    u.needs_weight,
                    u.title[:500] if u.title else None,
                    u.snippet[:500] if u.snippet else None,
                )
                for u in urls
            ],
        )
    logger.info(f"Сохранено pending URLs для {smart_article}: {len(urls)}")


async def clear_pending_urls(smart_article: str) -> None:
    """Очистка pending URLs после успешной обработки."""
    pool = await _get_pool()
    async with pool.acquire() as conn:
        deleted = await conn.execute(
            """
            DELETE FROM image_scraper.pending_urls
            WHERE smart_article = $1
            """,
            smart_article,
        )
    logger.info(f"Pending URLs очищены для {smart_article}: {deleted}")


async def close_pool() -> None:
    """Закрыть connection pool (при завершении)."""
    global _pool
    if _pool is not None:
        try:
            await asyncio.wait_for(_pool.close(), timeout=5.0)
        except asyncio.TimeoutError:
            logger.warning("Таймаут закрытия connection pool, принудительное завершение")
            _pool.terminate()
        _pool = None
        logger.info("Connection pool закрыт")
