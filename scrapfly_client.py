"""HTTP клиент для Scrapfly API с AI extraction.

Скрейпинг страниц через Scrapfly с динамическими промптами.
- Retry для внешних ошибок (timeout, 503)
- JSON невалидный = НЕ retry, сохранить error="invalid_json"
- Семафор для ограничения параллельных запросов
"""

import asyncio
import json
import logging
import random
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlparse

import httpx

from src.config import (
    SCRAPFLY_API_KEY,
    SCRAPFLY_SEMAPHORE,
    SCRAPFLY_TIMEOUT,
    SCRAPFLY_RETRY_COUNT,
    SCRAPFLY_RETRY_BASE_DELAY,
    JS_RENDER_MODE,
    JS_RENDER_DOMAINS,
    OEM_BRANDS,
)

logger = logging.getLogger(__name__)

SCRAPFLY_URL = "https://api.scrapfly.io/scrape"

_semaphore: Optional[asyncio.Semaphore] = None
_semaphore_loop: Optional[asyncio.AbstractEventLoop] = None


async def _get_semaphore() -> asyncio.Semaphore:
    """Получить семафор с проверкой текущего event loop."""
    global _semaphore, _semaphore_loop
    loop = asyncio.get_running_loop()
    if _semaphore is None or _semaphore_loop != loop:
        _semaphore = asyncio.Semaphore(SCRAPFLY_SEMAPHORE)
        _semaphore_loop = loop
    return _semaphore


class ScrapflyFatalError(Exception):
    """FATAL: Scrapfly API недоступен (неверный ключ, запрещённый доступ)."""

    def __init__(self, message: str, status_code: Optional[int] = None):
        self.status_code = status_code
        super().__init__(message)


class ScrapflyCreditsExhausted(Exception):
    """Credits кончились — STOP batch."""
    pass


@dataclass
class ScrapflyResult:
    """Результат скрейпинга одного URL."""

    url: str
    success: bool

    # Данные о цене
    price: Optional[float] = None
    currency: Optional[str] = None
    is_oem: Optional[bool] = None
    brand: Optional[str] = None
    article_found: Optional[str] = None
    in_stock: Optional[bool] = None

    # Данные о весе
    weight: Optional[float] = None
    weight_unit: Optional[str] = None

    # Ошибки и исключения
    error: Optional[str] = None
    exception: Optional[str] = None  # Полный текст ошибки/исключения (без ограничения)
    raw_response: Optional[object] = None  # Сырой ответ от Scrapfly/AI (для анализа ошибок)
    
    # Объяснение от модели
    explanation: Optional[str] = None  # Объяснение, почему данные не найдены


def _build_prompt(article: str, needs_price: bool, needs_weight: bool) -> str:
    """Построить динамический промпт для AI extraction."""
    # Формируем список OEM брендов для промпта
    brands_list = ', '.join(sorted(OEM_BRANDS))

    if needs_price and needs_weight:
        return f'''Извлеки цену и вес товара с артикулом "{article}".

ОБЯЗАТЕЛЬНО: Верни ТОЛЬКО валидный JSON без пояснений.

Формат JSON:
{{
  "price": <число или null>,
  "currency": "<3-буквенный код валюты или null>",
  "is_oem": <true/false>,
  "brand": "<название бренда или null>",
  "article_found": "<артикул найденный на странице или null>",
  "in_stock": <true/false/null>,
  "weight": <число или null>,
  "weight_unit": "<kg/lb/oz/g или null>",
  "explanation": "<краткое объяснение, почему данные не найдены или null, если все данные найдены - верни null>"
}}

Известные OEM бренды (это НЕ полный список, могут быть другие!):
{brands_list}

Правила определения is_oem:
- is_oem = true если бренд из списка выше ИЛИ это явно оригинальная запчасть производителя автомобиля
- is_oem = false если это aftermarket, replica, подделка, или неизвестный бренд
- Извлекай данные только для точного артикула, не для похожих товаров

ВАЖНО: Товары, которых нет в наличии (in_stock = false), не подходят и не должны считаться валидными.
КРИТИЧЕСКИ ВАЖНО: Цену нельзя выдумывать или домысливать. Если цена не указана на странице — верни null. Цена должна быть реально видна на странице.
В поле explanation укажи краткую причину, почему цена/данные не найдены (например: "цена не видна на странице", "артикул не найден", "цена загружается через JavaScript" и т.д.). Если все данные найдены — верни null в explanation.'''

    elif needs_price:
        return f'''Извлеки цену товара с артикулом "{article}".

ОБЯЗАТЕЛЬНО: Верни ТОЛЬКО валидный JSON без пояснений.

Формат JSON:
{{
  "price": <число или null>,
  "currency": "<3-буквенный код валюты или null>",
  "is_oem": <true/false>,
  "brand": "<название бренда или null>",
  "article_found": "<артикул найденный на странице или null>",
  "in_stock": <true/false/null>,
  "explanation": "<краткое объяснение, почему данные не найдены или null, если все данные найдены - верни null>"
}}

Известные OEM бренды (это НЕ полный список, могут быть другие!):
{brands_list}

Правила определения is_oem:
- is_oem = true если бренд из списка выше ИЛИ это явно оригинальная запчасть производителя автомобиля
- is_oem = false если это aftermarket, replica, подделка, или неизвестный бренд
- Извлекай цену только для точного артикула, не для похожих товаров
- Если артикул не найден на странице — верни null во всех полях

ВАЖНО: Товары, которых нет в наличии (in_stock = false), не подходят и не должны считаться валидными.
КРИТИЧЕСКИ ВАЖНО: Цену нельзя выдумывать или домысливать. Если цена не указана на странице — верни null. Цена должна быть реально видна на странице.
В поле explanation укажи краткую причину, почему цена/данные не найдены (например: "цена не видна на странице", "артикул не найден", "цена загружается через JavaScript" и т.д.). Если все данные найдены — верни null в explanation.'''

    else:  # needs_weight only
        return f'''Извлеки вес товара с артикулом "{article}".

ОБЯЗАТЕЛЬНО: Верни ТОЛЬКО валидный JSON без пояснений.

Формат JSON:
{{
  "weight": <число или null>,
  "unit": "<kg/lb/oz/g или null>",
  "article_found": "<артикул найденный на странице или null>"
}}

Правила:
- Извлекай вес только для точного артикула, не для похожих товаров
- Если найдено несколько весов — используй shipping weight (вес для отправки)'''


def _should_render_js(url: str) -> bool:
    """Определить нужен ли JS render для URL."""
    if JS_RENDER_MODE == "all":
        return True
    if JS_RENDER_MODE == "none":
        return False

    try:
        parsed = urlparse(url)
        domain = parsed.netloc.lower().replace("www.", "")
    except Exception:
        return False

    domain_in_list = any(d in domain for d in JS_RENDER_DOMAINS)

    if JS_RENDER_MODE == "allowlist":
        return domain_in_list
    elif JS_RENDER_MODE == "blocklist":
        return not domain_in_list

    return False


def _parse_ai_response(raw: str, needs_price: bool, needs_weight: bool) -> dict:
    """Парсинг JSON ответа от AI.

    Returns:
        dict с полями или пустой dict при ошибке парсинга
    """
    try:
        # Пытаемся найти JSON в ответе
        # AI может вернуть markdown с ```json ... ```
        text = raw.strip()
        if text.startswith("```"):
            # Убираем markdown wrapper
            lines = text.split("\n")
            if lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            text = "\n".join(lines)

        data = json.loads(text)
        return data
    except (json.JSONDecodeError, ValueError):
        return {}


async def scrape_url(
    url: str,
    article: str,
    needs_price: bool,
    needs_weight: bool,
) -> ScrapflyResult:
    """@alg: web-search/scrape-with-scrapfly

    Скрейпинг одного URL через Scrapfly AI extraction.

    Args:
        url: URL страницы
        article: Артикул для поиска
        needs_price: Извлекать цену
        needs_weight: Извлекать вес

    Returns:
        ScrapflyResult с данными или ошибкой

    Raises:
        ScrapflyFatalError: неверный ключ или запрет
        ScrapflyCreditsExhausted: credits кончились
    """
    semaphore = await _get_semaphore()

    prompt = _build_prompt(article, needs_price, needs_weight)
    render_js = _should_render_js(url)

    async with semaphore:
        logger.info(f"Scrapfly: {url[:60]}... (js={render_js})")

        for attempt in range(SCRAPFLY_RETRY_COUNT + 1):
            try:
                async with httpx.AsyncClient(timeout=SCRAPFLY_TIMEOUT) as client:
                    params = {
                        "key": SCRAPFLY_API_KEY,
                        "url": url,
                        "render_js": str(render_js).lower(),
                        "extraction_prompt": prompt,
                        "country": "us",
                    }

                    response = await client.get(SCRAPFLY_URL, params=params)

                    # Проверяем статус
                    if response.status_code == 200:
                        raw_text = response.text
                        try:
                            data = response.json()
                        except ValueError as e:
                            logger.warning(f"Scrapfly invalid JSON for {url[:50]}...: {e}")
                            return ScrapflyResult(
                                url=url,
                                success=False,
                                error="invalid_json",
                                exception=str(e),
                                raw_response=raw_text,
                            )

                        # Проверяем ошибки в result.error
                        error_info = data.get("result", {}).get("error") or {}
                        error_code = error_info.get("code")

                        # Credits exhausted — критическая ошибка
                        if error_code == "ERR::ACCOUNT::NO_CREDITS":
                            raise ScrapflyCreditsExhausted("Scrapfly credits exhausted")

                        # Любая другая ошибка от Scrapfly (403, 404, блокировка и т.д.)
                        if error_code:
                            error_msg = f"{error_code}: {error_info.get('message', 'unknown')}"
                            http_code = error_info.get("http_code")
                            if http_code:
                                error_msg = f"HTTP {http_code} - {error_msg}"
                            logger.warning(f"Scrapfly error for {url[:50]}...: {error_msg}")
                            return ScrapflyResult(
                                url=url,
                                success=False,
                                error=error_msg,
                                exception=str(error_info),  # Полный текст ошибки без ограничения
                                raw_response=data,
                            )

                        # Получаем AI extraction result
                        # ВАЖНО: данные в result.extracted_data.data (уже dict!)
                        # Используем `or {}` т.к. .get() вернёт None если ключ есть но значение None
                        extracted_data = data.get("result", {}).get("extracted_data") or {}
                        parsed = extracted_data.get("data")  # Это уже dict, не строка!

                        if not parsed:
                            # AI не вернул данные — запрос прошёл, но данных нет
                            return ScrapflyResult(
                                url=url,
                                success=True,
                            )

                        # extracted_data.data уже распарсен, не нужно парсить!
                        # Успешный результат
                        return ScrapflyResult(
                            url=url,
                            success=True,
                            price=parsed.get("price"),
                            currency=parsed.get("currency"),
                            is_oem=parsed.get("is_oem"),
                            brand=parsed.get("brand"),
                            article_found=parsed.get("article_found"),
                            in_stock=parsed.get("in_stock"),
                            weight=parsed.get("weight"),
                            weight_unit=parsed.get("weight_unit") or parsed.get("unit"),
                            explanation=parsed.get("explanation"),
                        )

                    status = response.status_code

                    # Fatal: неверный ключ или запрет
                    if status in (401, 403):
                        raise ScrapflyFatalError(f"Scrapfly FATAL: HTTP {status}", status_code=status)

                    # Credits exhausted
                    if status == 402:
                        raise ScrapflyCreditsExhausted("Scrapfly credits exhausted (HTTP 402)")

                    # Retryable: rate limit или серверные ошибки
                    if status in (429, 500, 502, 503, 504) and attempt < SCRAPFLY_RETRY_COUNT:
                        delay = SCRAPFLY_RETRY_BASE_DELAY * (2 ** attempt) + random.random()
                        logger.warning(f"Scrapfly HTTP {status}, retry {attempt + 1} через {delay:.1f}s")
                        await asyncio.sleep(delay)
                        continue

                    # Другие ошибки — возвращаем результат с ошибкой
                    return ScrapflyResult(
                        url=url,
                        success=False,
                        error=f"http_{status}",
                        raw_response=response.text,
                    )

            except (ScrapflyFatalError, ScrapflyCreditsExhausted):
                raise
            except httpx.TimeoutException:
                if attempt < SCRAPFLY_RETRY_COUNT:
                    delay = SCRAPFLY_RETRY_BASE_DELAY * (2 ** attempt) + random.random()
                    logger.warning(f"Scrapfly timeout, retry через {delay:.1f}s")
                    await asyncio.sleep(delay)
                    continue
                return ScrapflyResult(url=url, success=False, error="timeout")
            except httpx.RequestError as e:
                if attempt < SCRAPFLY_RETRY_COUNT:
                    delay = SCRAPFLY_RETRY_BASE_DELAY * (2 ** attempt) + random.random()
                    logger.warning(f"Scrapfly {type(e).__name__}, retry через {delay:.1f}s")
                    await asyncio.sleep(delay)
                    continue
                return ScrapflyResult(url=url, success=False, error=str(e)[:100])

        return ScrapflyResult(url=url, success=False, error="all_retries_exhausted")


async def scrape_urls_batch(
    urls: list[tuple[str, str, bool, bool]],
) -> list[ScrapflyResult]:
    """Скрейпинг батча URL.

    Args:
        urls: список (url, article, needs_price, needs_weight)

    Returns:
        список ScrapflyResult

    Raises:
        ScrapflyFatalError: при критической ошибке
        ScrapflyCreditsExhausted: при исчерпании credits
    """
    results = []
    for url, article, needs_price, needs_weight in urls:
        try:
            result = await scrape_url(url, article, needs_price, needs_weight)
            results.append(result)
        except (ScrapflyFatalError, ScrapflyCreditsExhausted):
            # Критические ошибки — прерываем весь batch
            raise
        except Exception as e:
            # Другие ошибки — логируем и продолжаем
            logger.error(f"Unexpected error scraping {url}: {e}")
            results.append(ScrapflyResult(url=url, success=False, error=str(e)[:100]))

    return results
