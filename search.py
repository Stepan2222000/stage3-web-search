"""Основная логика модуля Web Search."""

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlparse

from src.config import PRIORITY_DOMAINS
from src.stages.currency import ExchangeAPIError
from src.stages.web_search.aggregator import AggregatedResult, aggregate_results
from src.stages.web_search.data_validator import validate_results
from src.stages.web_search.filters import FilteredResult, filter_aftermarket_results
from src.stages.web_search.pending import (
    PendingURL,
    check_pending_urls,
    load_pending_urls,
    save_pending_urls,
    load_pending_snippet_weights,
    save_pending_snippet_weights,
)
from src.stages.web_search.results_storage import (
    save_scrapfly_result_atomic,
    save_web_search_result,
    mark_web_search_incomplete,
    get_web_search_result,
    try_acquire_processing,
)
from src.stages.web_search.scrapfly_client import (
    ScrapflyFatalError,
    ScrapflyCreditsExhausted,
    scrape_url,
)
from src.stages.web_search.serper_client import (
    SerperFatalError,
    SerperSearchResult,
    search_price_serper,
    search_weight_serper,
)
from src.stages.web_search.weight_extractor import (
    ExtractedWeight,
    try_extract_weight_from_snippets,
)
from src.stages.web_search.storage import save_filter_audit_batch

logger = logging.getLogger(__name__)


class NoSearchFlagsError(Exception):
    """Аномалия: оба флага false (нет целей поиска)."""

    pass


class FatalAPIError(Exception):
    """Критическая ошибка API (STOP BATCH)."""

    def __init__(self, message: str, original_error: Optional[Exception] = None):
        self.original_error = original_error
        super().__init__(message)


class ExchangeAPIFailed(Exception):
    """@alg: web-search/exit-exchange-api-failed

    Exchange Rate API недоступен — STOP batch.
    """

    def __init__(self, message: str, original_error: Optional[Exception] = None):
        self.original_error = original_error
        super().__init__(message)


@dataclass
class WebSearchResult:
    """Результат работы модуля Web Search."""

    smart_article: str
    pending_urls: list[PendingURL] = field(default_factory=list)
    extracted_weights: list[ExtractedWeight] = field(default_factory=list)
    is_recovery_mode: bool = False
    error: Optional[str] = None

    # Финальные результаты после Scrapfly
    aggregated: Optional[AggregatedResult] = None
    status: Optional[str] = None  # "done" или None (incomplete)

    # DEBUG: Промежуточные данные для детального отчёта
    debug_serper_results: list = field(default_factory=list)  # Сырые результаты Serper
    debug_filtered_results: list = field(default_factory=list)  # После фильтрации
    debug_scrapfly_results: list = field(default_factory=list)  # Результаты Scrapfly
    debug_validated_prices: list = field(default_factory=list)  # Валидация цен
    debug_validated_weights: list = field(default_factory=list)  # Валидация весов


async def search_web(
    smart_article: str,
    search_price: bool,
    search_weight: bool,
) -> WebSearchResult:
    """@alg: web-search/start

    Точка входа модуля Web Search.
    Устанавливает статус 'processing', проверяет pending_urls.
    """
    logger.info(f"Web Search START: {smart_article}, price={search_price}, weight={search_weight}")

    # ========================================================================
    # ЗАЩИТА ОТ ПОВТОРНОЙ ОБРАБОТКИ
    # 1. Если status='done' — уже готов, пропускаем
    # 2. Если status='processing' — уже обрабатывается другим процессом
    # ========================================================================
    existing = await get_web_search_result(smart_article)
    if existing and existing.get("status") == "done":
        logger.info(f"ПРОПУСК {smart_article}: уже обработан (status='done')")
        return WebSearchResult(
            smart_article=smart_article,
            status="done",
            aggregated=AggregatedResult(
                min_price_usa=existing.get("min_price_usa"),
                min_price_source_url=existing.get("min_price_source_url"),
                min_price_brand=existing.get("min_price_brand"),
                weight_kg=existing.get("weight_kg"),
                weight_source=existing.get("weight_source"),
                all_prices=existing.get("all_prices") or [],
                search_stats=existing.get("search_stats") or {},
            ),
        )

    # @alg: web-search/check-processing-status
    # Атомарный захват артикула (защита от race condition)
    if not await try_acquire_processing(smart_article):
        logger.warning(f"ПРОПУСК {smart_article}: уже обрабатывается другим процессом")
        return WebSearchResult(
            smart_article=smart_article,
            status="already_processing",
            error="Артикул уже обрабатывается другим процессом",
        )
    # ========================================================================

    # @alg: web-search/check-pending-urls
    # Проверка: новый поиск или восстановление
    if await check_pending_urls(smart_article):
        # Режим ВОССТАНОВЛЕНИЕ — загружаем pending, пропускаем Serper
        urls = await load_pending_urls(smart_article)
        extracted_weights = await load_pending_snippet_weights(smart_article)
        logger.info(f"Режим ВОССТАНОВЛЕНИЕ: {len(urls)} pending URLs")
        return WebSearchResult(
            smart_article=smart_article,
            pending_urls=urls,
            extracted_weights=extracted_weights,
            is_recovery_mode=True,
        )

    # @alg: web-search/check-search-flags
    # Проверка флагов поиска
    if not search_price and not search_weight:
        # @alg: web-search/exit-no-search-flags
        logger.error(f"АНОМАЛИЯ: оба флага false для {smart_article}")
        raise NoSearchFlagsError(f"Нет целей поиска для {smart_article}")

    # @alg: web-search/run-searches
    # Параллельный запуск поисков
    try:
        price_result, weight_result, price_urls, weight_urls = await _run_searches(
            smart_article, search_price, search_weight
        )
    except SerperFatalError as e:
        # @alg: web-search/exit-fatal-api-error
        logger.critical(f"FATAL API ERROR: {e}")
        raise FatalAPIError(str(e), original_error=e)

    # @alg: web-search/check-search-errors
    # Проверка ошибок (не fatal — продолжаем с пустыми результатами)
    if price_result and not price_result.success:
        logger.warning(f"Ошибка поиска цены: {price_result.error}")
    if weight_result and not weight_result.success:
        logger.warning(f"Ошибка поиска веса: {weight_result.error}")

    # Собираем результаты от обоих поисков с указанием источника
    all_serper_results = []
    debug_serper = []  # DEBUG: сырые результаты с источником
    if price_result and price_result.results:
        all_serper_results.extend(price_result.results)
        for r in price_result.results:
            debug_serper.append({"url": r.link, "title": r.title, "snippet": r.snippet, "source": "price_search"})
    if weight_result and weight_result.results:
        all_serper_results.extend(weight_result.results)
        for r in weight_result.results:
            debug_serper.append({"url": r.link, "title": r.title, "snippet": r.snippet, "source": "weight_search"})

    if not all_serper_results:
        logger.info(f"Нет результатов от Serper для {smart_article}")
        aggregated = AggregatedResult(
            min_price_usa=None,
            min_price_source_url=None,
            min_price_brand=None,
            weight_kg=None,
            weight_source=None,
            all_prices=[],
            search_stats={"serper_results": 0},
        )
        await save_web_search_result(smart_article, aggregated, status="done")
        return WebSearchResult(
            smart_article=smart_article,
            status="done",
            aggregated=aggregated,
            debug_serper_results=debug_serper,
        )

    # @alg: web-search/filter-aftermarket-results
    filtered = filter_aftermarket_results(all_serper_results)

    # DEBUG: сохраняем результаты фильтрации
    debug_filtered = [
        {"url": f.url, "title": f.title, "snippet": f.snippet, "passed": f.passed, "filter_reason": f.filter_reason}
        for f in filtered
    ]

    # REQ-12: Аудит фильтрации — сохраняем отфильтрованные URL с причиной
    rejected = [f for f in filtered if not f.passed]
    if rejected:
        await save_filter_audit_batch(
            smart_article,
            [(f.url, f.filter_reason or "unknown", f.title, f.snippet) for f in rejected],
        )

    # @alg: web-search/check-filtered-urls
    passed = [f for f in filtered if f.passed]
    if not passed:
        logger.info(f"Все URL отфильтрованы для {smart_article}")
        aggregated = AggregatedResult(
            min_price_usa=None,
            min_price_source_url=None,
            min_price_brand=None,
            weight_kg=None,
            weight_source=None,
            all_prices=[],
            search_stats={
                "serper_results": len(all_serper_results),
                "filtered_out": "all",
                "total_urls": len(filtered),
            },
        )
        await save_web_search_result(smart_article, aggregated, status="done")
        return WebSearchResult(
            smart_article=smart_article,
            status="done",
            aggregated=aggregated,
            debug_serper_results=debug_serper,
            debug_filtered_results=debug_filtered,
        )

    # @alg: web-search/try-extract-weight-from-snippets
    extracted_weights = []
    urls_with_weight_found: set[str] = set()
    if search_weight:
        extracted_weights = try_extract_weight_from_snippets(passed)
        urls_with_weight_found = {w.url for w in extracted_weights}

    # @alg: web-search/merge-prioritize-urls
    pending_urls = _merge_prioritize_urls(
        passed,
        price_urls,
        weight_urls,
        urls_with_weight_found,
    )

    # @alg: web-search/save-pending-urls
    if pending_urls:
        await save_pending_urls(smart_article, pending_urls)
        if extracted_weights:
            await save_pending_snippet_weights(smart_article, extracted_weights)

    logger.info(
        f"Web Search DONE: {smart_article}, "
        f"pending={len(pending_urls)}, weights_from_snippet={len(extracted_weights)}"
    )

    return WebSearchResult(
        smart_article=smart_article,
        pending_urls=pending_urls,
        extracted_weights=extracted_weights,
        debug_serper_results=debug_serper,
        debug_filtered_results=debug_filtered,
    )


async def _run_searches(
    article: str, search_price: bool, search_weight: bool
) -> tuple[Optional[SerperSearchResult], Optional[SerperSearchResult], set[str], set[str]]:
    """@alg: web-search/run-searches

    Параллельный запуск поисков цены и веса.
    Ошибка одного поиска НЕ отменяет другой.

    Возвращает:
    - price_result: результат поиска цены
    - weight_result: результат поиска веса
    - price_urls: множество URL из price-поиска (для определения флагов)
    - weight_urls: множество URL из weight-поиска (для определения флагов)
    """
    tasks = []

    if search_price:
        tasks.append(search_price_serper(article))
    else:
        tasks.append(asyncio.sleep(0, result=None))

    if search_weight:
        tasks.append(search_weight_serper(article))
    else:
        tasks.append(asyncio.sleep(0, result=None))

    results = await asyncio.gather(*tasks, return_exceptions=True)

    price_result = None
    weight_result = None

    # Обрабатываем результаты
    if search_price:
        r = results[0]
        if isinstance(r, SerperFatalError):
            raise r
        if isinstance(r, Exception):
            price_result = SerperSearchResult(success=False, error=str(r))
        else:
            price_result = r

    if search_weight:
        # Weight всегда на позиции 1 (price или sleep на позиции 0)
        r = results[1]
        if isinstance(r, SerperFatalError):
            raise r
        if isinstance(r, Exception):
            weight_result = SerperSearchResult(success=False, error=str(r))
        else:
            weight_result = r

    # Собираем множества URL по источникам для определения флагов
    price_urls: set[str] = set()
    weight_urls: set[str] = set()

    if price_result and price_result.results:
        price_urls = {r.link for r in price_result.results}
    if weight_result and weight_result.results:
        weight_urls = {r.link for r in weight_result.results}

    return price_result, weight_result, price_urls, weight_urls


def _merge_prioritize_urls(
    filtered: list[FilteredResult],
    price_urls: set[str],
    weight_urls: set[str],
    urls_with_weight_found: set[str],
) -> list[PendingURL]:
    """@alg: web-search/merge-prioritize-urls

    Объединение и приоритизация URL:
    1. Дедупликация по домен + path (query string игнорируется)
    2. Приоритетные домены ПЕРВЫМИ
    3. Остальные по порядку появления

    ОПРЕДЕЛЕНИЕ ФЛАГОВ ПО ИСТОЧНИКУ:
    - needs_price = URL пришёл из price-поиска
    - needs_weight = URL пришёл из weight-поиска (и вес не извлечён из snippet)
    """
    # Дедупликация: ключ = домен + path
    seen: dict[str, FilteredResult] = {}
    for f in filtered:
        try:
            parsed = urlparse(f.url)
            key = f"{parsed.netloc}{parsed.path}".lower()
        except Exception:
            key = f.url

        if key not in seen:
            seen[key] = f

    unique = list(seen.values())

    # Сортировка: приоритетные домены первыми
    def priority_key(f: FilteredResult) -> tuple[int, int]:
        try:
            parsed = urlparse(f.url)
            host = parsed.netloc.lower().replace("www.", "")
            domain = host.split(".")[0] if host else ""
        except Exception:
            domain = ""

        # Приоритет: чем меньше индекс в PRIORITY_DOMAINS, тем выше
        if domain in PRIORITY_DOMAINS:
            return (0, PRIORITY_DOMAINS.index(domain))
        return (1, 0)

    unique.sort(key=priority_key)

    # Формируем pending URLs с флагами ПО ИСТОЧНИКУ
    result = []
    for f in unique:
        # Флаги определяются по тому, ОТКУДА пришла ссылка
        needs_price = f.url in price_urls
        needs_weight = f.url in weight_urls and f.url not in urls_with_weight_found

        # Если ничего не нужно — не добавляем (вес уже извлечён из snippet)
        if not needs_price and not needs_weight:
            continue

        result.append(PendingURL(
            url=f.url,
            needs_price=needs_price,
            needs_weight=needs_weight,
            title=f.title,
            snippet=f.snippet,
        ))

    logger.info(
        f"Merge: {len(filtered)} → {len(unique)} уникальных → {len(result)} pending"
    )
    return result


async def run_scrapfly_pipeline(
    smart_article: str,
    pending_urls: list[PendingURL],
    snippet_weights: list[ExtractedWeight],
) -> WebSearchResult:
    """@alg: web-search/scrape-with-scrapfly

    Скрейпинг pending_urls через Scrapfly AI extraction.
    После скрейпинга: валидация → агрегация → сохранение.

    Args:
        smart_article: Артикул
        pending_urls: URL для скрейпинга (из save_pending_urls)
        snippet_weights: Веса извлечённые из snippet (передаются для агрегации)

    Returns:
        WebSearchResult с aggregated и status

    Raises:
        ScrapflyFatalError: неверный ключ или запрет
        ExchangeAPIFailed: Exchange API недоступен
    """
    from src.stages.web_search.scrapfly_client import ScrapflyResult

    logger.info(f"Scrapfly pipeline START: {smart_article}, {len(pending_urls)} URLs")

    scrapfly_results: list[ScrapflyResult] = []
    debug_scrapfly: list[dict] = []  # DEBUG: результаты Scrapfly
    credits_exhausted = False

    # @alg: web-search/scrape-with-scrapfly (loop)
    # Скрейпим каждый URL, сохраняем атомарно
    for pending in pending_urls:
        try:
            result = await scrape_url(
                url=pending.url,
                article=smart_article,
                needs_price=pending.needs_price,
                needs_weight=pending.needs_weight,
            )
            scrapfly_results.append(result)

            # DEBUG: сохраняем результат Scrapfly
            debug_scrapfly.append({
                "url": result.url,
                "success": result.success,
                "price": result.price,
                "currency": result.currency,
                "is_oem": result.is_oem,
                "brand": result.brand,
                "article_found": result.article_found,
                "in_stock": result.in_stock,
                "weight": result.weight,
                "weight_unit": result.weight_unit,
                "error": result.error,
                "exception": result.exception,  # Полный текст ошибки (без ограничения)
                "explanation": result.explanation,  # Объяснение от модели, почему данные не найдены
            })

            # Атомарное сохранение: INSERT + DELETE pending в одной транзакции
            await save_scrapfly_result_atomic(smart_article, result)

        except ScrapflyFatalError:
            # FATAL: неверный ключ — STOP batch
            raise

        except ScrapflyCreditsExhausted:
            # Credits кончились — прерываем, но сохраняем что есть
            logger.warning(f"Scrapfly credits exhausted at {pending.url}")
            credits_exhausted = True
            break

    if not scrapfly_results and not snippet_weights:
        # Ничего не получили — но это не ошибка, просто нет данных
        logger.info(f"No results for {smart_article}")
        aggregated = AggregatedResult(
            min_price_usa=None,
            min_price_source_url=None,
            min_price_brand=None,
            weight_kg=None,
            weight_source=None,
            all_prices=[],
            search_stats={"total_urls": len(pending_urls), "scraped": 0},
        )
        await save_web_search_result(smart_article, aggregated, status="done")
        return WebSearchResult(
            smart_article=smart_article,
            pending_urls=pending_urls,
            extracted_weights=snippet_weights,
            aggregated=aggregated,
            status="done",
            debug_scrapfly_results=debug_scrapfly,
        )

    # @alg: web-search/check-exchange-status
    # Валидация результатов (может бросить ExchangeAPIError)
    try:
        validated_prices, validated_weights = await validate_results(
            scrapfly_results, smart_article
        )
    except ExchangeAPIError as e:
        # @alg: web-search/exit-exchange-api-failed
        logger.critical(f"Exchange API failed: {e}")
        await mark_web_search_incomplete(smart_article, error=str(e))
        raise ExchangeAPIFailed(str(e), original_error=e)

    # DEBUG: сохраняем результаты валидации
    debug_validated_prices = [
        {
            "url": vp.url,
            "price_original": vp.price_original,
            "currency": vp.currency,
            "price_usd": float(vp.price_usd) if vp.price_usd else None,
            "brand": vp.brand,
            "is_valid": vp.is_valid,
            "validation_reason": vp.validation_reason,
        }
        for vp in validated_prices
    ]
    debug_validated_weights = [
        {
            "url": vw.url,
            "weight_original": vw.weight_original,
            "weight_unit": vw.weight_unit,
            "weight_kg": float(vw.weight_kg) if vw.weight_kg else None,
            "is_valid": vw.is_valid,
        }
        for vw in validated_weights
    ]

    # @alg: web-search/aggregate-results
    aggregated = aggregate_results(
        validated_prices=validated_prices,
        validated_weights=validated_weights,
        snippet_weights=snippet_weights,
    )

    # @alg: web-search/save-results
    if credits_exhausted:
        # Credits кончились — сохраняем status=NULL (incomplete)
        await mark_web_search_incomplete(smart_article, error="credits_exhausted")
        return WebSearchResult(
            smart_article=smart_article,
            pending_urls=pending_urls,
            extracted_weights=snippet_weights,
            aggregated=aggregated,
            status=None,  # incomplete
            error="credits_exhausted",
            debug_scrapfly_results=debug_scrapfly,
            debug_validated_prices=debug_validated_prices,
            debug_validated_weights=debug_validated_weights,
        )

    # @alg: web-search/exit-done
    await save_web_search_result(smart_article, aggregated, status="done")

    logger.info(
        f"Scrapfly pipeline DONE: {smart_article}, "
        f"price=${float(aggregated.min_price_usa) if aggregated.min_price_usa else 'N/A'}, "
        f"weight={float(aggregated.weight_kg) if aggregated.weight_kg else 'N/A'}kg"
    )

    return WebSearchResult(
        smart_article=smart_article,
        pending_urls=pending_urls,
        extracted_weights=snippet_weights,
        aggregated=aggregated,
        status="done",
        debug_scrapfly_results=debug_scrapfly,
        debug_validated_prices=debug_validated_prices,
        debug_validated_weights=debug_validated_weights,
    )


async def full_web_search(
    smart_article: str,
    search_price: bool,
    search_weight: bool,
) -> WebSearchResult:
    """@alg: web-search/full-start

    Полный цикл Web Search: Serper → фильтрация → Scrapfly → сохранение.

    Объединяет search_web + run_scrapfly_pipeline в один вызов.

    Args:
        smart_article: Артикул
        search_price: Нужна ли цена
        search_weight: Нужен ли вес

    Returns:
        WebSearchResult с финальными результатами

    Raises:
        NoSearchFlagsError: оба флага false
        FatalAPIError: Serper API критическая ошибка
        ScrapflyFatalError: Scrapfly API критическая ошибка
        ExchangeAPIFailed: Exchange API недоступен
    """
    # Шаг 1: Serper поиск + фильтрация + pending
    result = await search_web(smart_article, search_price, search_weight)

    # Защита от race condition: если уже обрабатывается или готов — не трогаем БД
    if result.status in ("already_processing", "done"):
        return result

    if not result.pending_urls:
        # Нет URL для скрейпинга — сохраняем пустой результат
        aggregated = AggregatedResult(
            min_price_usa=None,
            min_price_source_url=None,
            min_price_brand=None,
            weight_kg=None,
            weight_source=None,
            all_prices=[],
            search_stats={"serper_results": 0, "filtered_out": "all"},
        )
        await save_web_search_result(smart_article, aggregated, status="done")
        result.aggregated = aggregated
        result.status = "done"
        return result

    # Шаг 2: Scrapfly скрейпинг + валидация + агрегация
    final_result = await run_scrapfly_pipeline(
        smart_article=smart_article,
        pending_urls=result.pending_urls,
        snippet_weights=result.extracted_weights,
    )

    # Объединяем debug данные от обоих этапов
    final_result.debug_serper_results = result.debug_serper_results
    final_result.debug_filtered_results = result.debug_filtered_results

    return final_result
