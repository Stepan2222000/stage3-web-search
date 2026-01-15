"""Сохранение результатов Web Search в БД.

@alg: web-search/save-results

Атомарные транзакции (REQ-2):
- INSERT в scrapfly_results + DELETE из pending_urls в ОДНОЙ транзакции
- Гарантия консистентности при падении

Статусы web_search_results (REQ-7):
- 'done' — работа ЗАВЕРШЕНА (результаты могут быть null)
- NULL — работа НЕ завершена (credits кончились, API error)
"""

import asyncio
import json
import logging
from typing import Optional

import asyncpg

from src.config import VALIDATION_INFO
from src.stages.web_search.scrapfly_client import ScrapflyResult
from src.stages.web_search.aggregator import AggregatedResult

logger = logging.getLogger(__name__)

# Connection pool
_pool: Optional[asyncpg.Pool] = None


async def _get_pool() -> asyncpg.Pool:
    """Получить connection pool."""
    global _pool
    if _pool is None:
        _pool = await asyncpg.create_pool(**VALIDATION_INFO.to_dict())
    return _pool


async def save_scrapfly_result_atomic(
    smart_article: str,
    result: ScrapflyResult,
) -> None:
    """@alg: web-search/scrape-with-scrapfly (storage)

    Сохранить результат Scrapfly и удалить из pending_urls.
    АТОМАРНО в одной транзакции (REQ-2).

    Args:
        smart_article: Артикул
        result: Результат от Scrapfly
    """
    pool = await _get_pool()

    async with pool.acquire() as conn:
        async with conn.transaction():
            # INSERT в scrapfly_results
            await conn.execute(
                """
                INSERT INTO image_scraper.scrapfly_results (
                    smart_article, url, price, currency, is_oem, brand,
                    article_found, in_stock, weight, weight_unit, error, raw_response
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
                ON CONFLICT (smart_article, url) DO UPDATE SET
                    price = EXCLUDED.price,
                    currency = EXCLUDED.currency,
                    is_oem = EXCLUDED.is_oem,
                    brand = EXCLUDED.brand,
                    article_found = EXCLUDED.article_found,
                    in_stock = EXCLUDED.in_stock,
                    weight = EXCLUDED.weight,
                    weight_unit = EXCLUDED.weight_unit,
                    error = EXCLUDED.error,
                    raw_response = EXCLUDED.raw_response,
                    created_at = NOW()
                """,
                smart_article,
                result.url,
                result.price,
                result.currency,
                result.is_oem,
                result.brand,
                result.article_found,
                result.in_stock,
                result.weight,
                result.weight_unit,
                result.error,
                result.raw_response[:2000] if result.raw_response else None,
            )

            # DELETE из pending_urls
            await conn.execute(
                """
                DELETE FROM image_scraper.pending_urls
                WHERE smart_article = $1 AND url = $2
                """,
                smart_article,
                result.url,
            )

    logger.debug(f"Saved scrapfly result (atomic): {result.url[:50]}...")


async def save_scrapfly_results_batch(
    smart_article: str,
    results: list[ScrapflyResult],
) -> None:
    """Сохранить батч результатов Scrapfly атомарно."""
    for result in results:
        await save_scrapfly_result_atomic(smart_article, result)

    logger.info(f"Saved {len(results)} scrapfly results for {smart_article}")


async def save_web_search_result(
    smart_article: str,
    aggregated: AggregatedResult,
    status: str = "done",
) -> None:
    """@alg: web-search/save-results

    Сохранить агрегированный результат в web_search_results.

    REQ-7: Статусы
    - 'done' — работа ЗАВЕРШЕНА (результаты могут быть null)
    - NULL — работа НЕ завершена

    Args:
        smart_article: Артикул
        aggregated: Агрегированный результат
        status: Статус ('done' или None)
    """
    pool = await _get_pool()

    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO image_scraper.web_search_results (
                smart_article, status, min_price_usa, min_price_source_url,
                min_price_brand, weight_kg, weight_source, all_prices, search_stats
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
            ON CONFLICT (smart_article) DO UPDATE SET
                status = EXCLUDED.status,
                min_price_usa = EXCLUDED.min_price_usa,
                min_price_source_url = EXCLUDED.min_price_source_url,
                min_price_brand = EXCLUDED.min_price_brand,
                weight_kg = EXCLUDED.weight_kg,
                weight_source = EXCLUDED.weight_source,
                all_prices = EXCLUDED.all_prices,
                search_stats = EXCLUDED.search_stats,
                updated_at = NOW()
            """,
            smart_article,
            status,
            aggregated.min_price_usa,
            aggregated.min_price_source_url,
            aggregated.min_price_brand,
            aggregated.weight_kg,
            aggregated.weight_source,
            json.dumps(aggregated.all_prices),
            json.dumps(aggregated.search_stats),
        )

    logger.info(
        f"Saved web_search_result for {smart_article}: "
        f"status={status}, price=${float(aggregated.min_price_usa) if aggregated.min_price_usa else 'N/A'}, "
        f"weight={float(aggregated.weight_kg) if aggregated.weight_kg else 'N/A'}kg"
    )


async def mark_web_search_incomplete(smart_article: str, error: Optional[str] = None) -> None:
    """Пометить Web Search как незавершённый (status=NULL).

    Используется при:
    - Credits кончились
    - Exchange API недоступен
    - Критическая ошибка

    Args:
        smart_article: Артикул
        error: Причина (опционально)
    """
    pool = await _get_pool()

    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO image_scraper.web_search_results (
                smart_article, status, search_stats
            ) VALUES ($1, NULL, $2)
            ON CONFLICT (smart_article) DO UPDATE SET
                status = NULL,
                search_stats = image_scraper.web_search_results.search_stats || EXCLUDED.search_stats,
                updated_at = NOW()
            """,
            smart_article,
            json.dumps({"error": error}) if error else "{}",
        )

    logger.warning(f"Marked web_search incomplete for {smart_article}: {error or 'unknown'}")


async def get_web_search_result(smart_article: str) -> Optional[dict]:
    """Получить сохранённый результат Web Search."""
    pool = await _get_pool()

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT smart_article, status, min_price_usa, min_price_source_url,
                   min_price_brand, weight_kg, weight_source, all_prices, search_stats
            FROM image_scraper.web_search_results
            WHERE smart_article = $1
            """,
            smart_article,
        )

    if not row:
        return None

    return {
        "smart_article": row["smart_article"],
        "status": row["status"],
        "min_price_usa": float(row["min_price_usa"]) if row["min_price_usa"] else None,
        "min_price_source_url": row["min_price_source_url"],
        "min_price_brand": row["min_price_brand"],
        "weight_kg": float(row["weight_kg"]) if row["weight_kg"] else None,
        "weight_source": row["weight_source"],
        "all_prices": row["all_prices"],
        "search_stats": row["search_stats"],
    }


async def close_pool() -> None:
    """Закрыть connection pool."""
    global _pool
    if _pool is not None:
        try:
            await asyncio.wait_for(_pool.close(), timeout=5.0)
        except asyncio.TimeoutError:
            logger.warning("Таймаут закрытия connection pool, принудительное завершение")
            _pool.terminate()
        _pool = None
        logger.info("Results storage pool closed")
