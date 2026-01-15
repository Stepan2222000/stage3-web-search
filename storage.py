"""Сохранение результатов Web Search в БД.

Аудит фильтрации (REQ-12): отфильтрованные URL с причиной.
"""

import logging
from typing import Optional

import asyncpg

from src.config import VALIDATION_INFO

logger = logging.getLogger(__name__)

# Connection pool (используем тот же что в pending.py)
_pool: Optional[asyncpg.Pool] = None


async def _get_pool() -> asyncpg.Pool:
    """Получить connection pool."""
    global _pool
    if _pool is None:
        _pool = await asyncpg.create_pool(**VALIDATION_INFO.to_dict())
    return _pool


async def save_filter_audit(
    smart_article: str,
    url: str,
    filter_reason: str,
    title: Optional[str] = None,
    snippet: Optional[str] = None,
) -> None:
    """@alg: web-search/filter-aftermarket-results (аудит)

    Сохранение отфильтрованного URL с причиной (REQ-12).
    """
    pool = await _get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO image_scraper.web_search_filter_audit
                (smart_article, url, filter_reason, title, snippet)
            VALUES ($1, $2, $3, $4, $5)
            """,
            smart_article,
            url,
            filter_reason,
            title[:500] if title else None,  # Ограничиваем размер
            snippet[:500] if snippet else None,
        )


async def save_filter_audit_batch(
    smart_article: str,
    filtered_results: list[tuple[str, str, Optional[str], Optional[str]]],
) -> None:
    """Пакетное сохранение отфильтрованных URL.

    filtered_results: list[(url, filter_reason, title, snippet)]
    """
    if not filtered_results:
        return

    pool = await _get_pool()
    async with pool.acquire() as conn:
        await conn.executemany(
            """
            INSERT INTO image_scraper.web_search_filter_audit
                (smart_article, url, filter_reason, title, snippet)
            VALUES ($1, $2, $3, $4, $5)
            """,
            [
                (
                    smart_article,
                    url,
                    reason,
                    title[:500] if title else None,
                    snippet[:500] if snippet else None,
                )
                for url, reason, title, snippet in filtered_results
            ],
        )
    logger.info(f"Сохранён аудит фильтрации для {smart_article}: {len(filtered_results)} URL")
