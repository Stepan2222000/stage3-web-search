"""HTTP клиент для Serper API (Google Search)."""

import asyncio
import logging
import random
import re
from dataclasses import dataclass, field
from typing import Optional

import httpx

from src.config import (
    SERPER_API_KEY,
    SERPER_GL,
    SERPER_HL,
    SERPER_NUM_RESULTS,
    SERPER_RETRY_BASE_DELAY,
    SERPER_RETRY_COUNT,
    SERPER_SEMAPHORE,
)

logger = logging.getLogger(__name__)

SERPER_URL = "https://google.serper.dev/search"

_semaphore: Optional[asyncio.Semaphore] = None
_semaphore_loop: Optional[asyncio.AbstractEventLoop] = None


async def _get_semaphore() -> asyncio.Semaphore:
    """Получить семафор с проверкой текущего event loop."""
    global _semaphore, _semaphore_loop
    loop = asyncio.get_running_loop()
    if _semaphore is None or _semaphore_loop != loop:
        _semaphore = asyncio.Semaphore(SERPER_SEMAPHORE)
        _semaphore_loop = loop
    return _semaphore


class SerperFatalError(Exception):
    """FATAL: Serper API недоступен (неверный ключ, запрещённый доступ)."""

    def __init__(self, message: str, status_code: Optional[int] = None):
        self.status_code = status_code
        super().__init__(message)


@dataclass
class SerperResult:
    """Результат одного URL из выдачи Serper."""

    link: str
    title: str
    snippet: str


@dataclass
class SerperSearchResult:
    """Результат поиска через Serper."""

    success: bool
    results: list[SerperResult] = field(default_factory=list)
    error: Optional[str] = None
    is_fatal: bool = False


async def search_price_serper(article: str) -> SerperSearchResult:
    """@alg: web-search/search-price-serper

    Поиск цены OEM через Serper.
    Запрос: '"{article}" OEM price buy in usa'
    """
    # Нормализация: убираем спецсимволы
    normalized = re.sub(r"[^\w\s-]", " ", article)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    query = f'{normalized} OEM price buy in usa'
    return await _search_serper(query, "price")


async def search_weight_serper(article: str) -> SerperSearchResult:
    """@alg: web-search/search-weight-serper

    Поиск веса через Serper.
    Запрос: '"{article}" weight' (БЕЗ "kg" — не отсекать источники с lb/oz)
    """
    normalized = re.sub(r"[^\w\s-]", " ", article)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    query = f'{normalized} weight'
    return await _search_serper(query, "weight")


async def _search_serper(query: str, search_type: str) -> SerperSearchResult:
    """Выполняет поиск через Serper API с retry."""
    semaphore = await _get_semaphore()

    async with semaphore:
        logger.info(f"Serper [{search_type}]: {query[:60]}...")

        for attempt in range(SERPER_RETRY_COUNT + 1):
            try:
                async with httpx.AsyncClient(timeout=30.0) as client:
                    response = await client.post(
                        SERPER_URL,
                        json={"q": query, "gl": SERPER_GL, "hl": SERPER_HL, "num": SERPER_NUM_RESULTS},
                        headers={"X-API-KEY": SERPER_API_KEY, "Content-Type": "application/json"},
                    )

                    if response.status_code == 200:
                        data = response.json()
                        results = [
                            SerperResult(link=item["link"], title=item.get("title", ""), snippet=item.get("snippet", ""))
                            for item in data.get("organic", [])
                            if item.get("link")
                        ]
                        logger.info(f"Serper [{search_type}]: {len(results)} результатов")
                        return SerperSearchResult(success=True, results=results)

                    status = response.status_code

                    # Fatal: неверный ключ или запрет
                    if status in (401, 403):
                        raise SerperFatalError(f"Serper FATAL: HTTP {status}", status_code=status)

                    # Retryable: rate limit или серверные ошибки
                    if status in (429, 500, 502, 503, 504) and attempt < SERPER_RETRY_COUNT:
                        delay = SERPER_RETRY_BASE_DELAY * (2**attempt) + random.random()
                        logger.warning(f"Serper HTTP {status}, retry {attempt + 1} через {delay:.1f}s")
                        await asyncio.sleep(delay)
                        continue

                    return SerperSearchResult(success=False, error=f"HTTP {status}")

            except SerperFatalError:
                raise
            except (httpx.TimeoutException, httpx.RequestError) as e:
                if attempt < SERPER_RETRY_COUNT:
                    delay = SERPER_RETRY_BASE_DELAY * (2**attempt) + random.random()
                    logger.warning(f"Serper {type(e).__name__}, retry через {delay:.1f}s")
                    await asyncio.sleep(delay)
                    continue
                return SerperSearchResult(success=False, error=str(e))

        return SerperSearchResult(success=False, error="All retries exhausted")
