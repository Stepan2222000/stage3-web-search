"""Валидация и конвертация данных от Scrapfly.

@alg: web-search/extract-validate-data

Проверка цен:
- brand != null (или brand=null + is_oem=true как fallback)
- brand в OEM_BRANDS (гибкое сравнение: регистр/спецсимволы игнорируются, вхождение OK)
- цена в границах (PRICE_MIN_VALID, PRICE_MAX_VALID)
- артикул совпадает с искомым

Примечание: is_oem от AI используется только как fallback, когда brand не определён.

Конвертация:
- Валюты → USD через currency.py
- Веса → kg через WEIGHT_CONVERSION
"""

import logging
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from src.config import (
    OEM_BRANDS,
    PRICE_MIN_VALID,
    PRICE_MAX_VALID,
    WEIGHT_CONVERSION,
)
from src.stages.currency import convert_to_usd, ExchangeAPIError
from src.stages.web_search.scrapfly_client import ScrapflyResult

logger = logging.getLogger(__name__)


@dataclass
class ValidatedPrice:
    """Результат валидации цены."""

    url: str
    price_usd: Optional[Decimal]  # None если невалидна
    price_original: Optional[float]
    currency: Optional[str]
    brand: Optional[str]
    is_valid: bool
    validation_reason: Optional[str]  # Причина невалидности


@dataclass
class ValidatedWeight:
    """Результат валидации веса."""

    url: str
    weight_kg: Optional[Decimal]  # None если невалиден
    weight_original: Optional[float]
    weight_unit: Optional[str]
    is_valid: bool


def normalize_article(article: str) -> str:
    """Нормализация артикула: удалить спецсимволы, uppercase."""
    if not article:
        return ""
    # Убираем всё кроме букв и цифр
    normalized = re.sub(r"[^A-Za-z0-9]", "", article)
    return normalized.upper()


def articles_match(target_article: str, found_article: str) -> bool:
    """@alg: web-search/extract-validate-data (article matching)

    Проверка совпадения артикулов.

    Правила:
    - Точное совпадение после нормализации
    - Substring только с разделителями ("ABC123-NEW" OK, "ABC123456" NOT OK)

    Args:
        target_article: Искомый артикул
        found_article: Артикул найденный на странице

    Returns:
        True если артикулы совпадают
    """
    if not target_article or not found_article:
        return False

    target_norm = normalize_article(target_article)
    found_norm = normalize_article(found_article)

    if not target_norm or not found_norm:
        return False

    # Точное совпадение
    if target_norm == found_norm:
        return True

    # Substring с разделителем в оригинале
    # "ABC123-NEW" содержит "ABC123" — OK
    # "ABC123456" содержит "ABC123" — NOT OK (нет разделителя)

    # Ищем target в found
    if target_norm in found_norm:
        # Проверяем есть ли разделитель после target в оригинале
        # Упрощённая проверка: если длина found больше target, проверяем символ после
        idx = found_norm.find(target_norm)
        end_idx = idx + len(target_norm)

        if end_idx == len(found_norm):
            # Target в конце — OK
            return True

        # Проверяем оригинальную строку на наличие разделителя
        # Нормализованная не подходит — смотрим оригинал
        found_clean = found_article.upper()
        target_clean = target_article.upper()

        # Пытаемся найти target в оригинале с разделителем
        pattern = re.escape(target_clean) + r"[\s\-_./]"
        if re.search(pattern, found_clean):
            return True

    return False


def normalize_brand(brand: Optional[str]) -> Optional[str]:
    """Нормализация бренда для сравнения с OEM_BRANDS.

    Обрабатывает варианты написания:
    - "Mercedes-Benz" → "MERCEDES BENZ"
    - "mercedes benz" → "MERCEDES BENZ"
    """
    if not brand:
        return None
    # Заменяем дефисы на пробелы для унификации с OEM_BRANDS
    return brand.upper().strip().replace("-", " ")


def _normalize_for_comparison(s: str) -> str:
    """Убрать ВСЕ спецсимволы, только буквы и цифры, uppercase.

    "Sea-Doo" → "SEADOO"
    "CAN AM" → "CANAM"
    "Mercedes-Benz" → "MERCEDESBENZ"
    """
    return re.sub(r"[^A-Za-z0-9]", "", s).upper()


# Кэш нормализованных OEM брендов (создаётся один раз)
_OEM_BRANDS_NORMALIZED: set[str] = set()


def _get_oem_brands_normalized() -> set[str]:
    """Получить кэш нормализованных OEM брендов."""
    global _OEM_BRANDS_NORMALIZED
    if not _OEM_BRANDS_NORMALIZED:
        _OEM_BRANDS_NORMALIZED = {_normalize_for_comparison(b) for b in OEM_BRANDS}
    return _OEM_BRANDS_NORMALIZED


# Минимальная длина OEM бренда для substring-match (защита от "KN" в "UNKNOWNBRAND")
_MIN_OEM_LENGTH_FOR_SUBSTRING = 3


def is_brand_oem(brand: Optional[str]) -> bool:
    """Проверить является ли бренд OEM.

    Гибкое сравнение:
    - Нечувствительно к регистру и спецсимволам
    - Вхождение: если OEM бренд (≥3 символов) является частью brand — OK

    Примеры:
    - "Sea-Doo" → SEADOO совпадает с SEADOO в списке → True
    - "Genuine Sea-Doo Parts" → содержит SEADOO → True
    - "Unknown Brand" → "KN" слишком короткий, не совпадает → False
    """
    if not brand:
        return False

    brand_norm = _normalize_for_comparison(brand)
    if not brand_norm:
        return False

    oem_normalized = _get_oem_brands_normalized()

    # Точное совпадение (любая длина)
    if brand_norm in oem_normalized:
        return True

    # Вхождение: OEM бренд ≥3 символов является substring в brand
    for oem in oem_normalized:
        if len(oem) >= _MIN_OEM_LENGTH_FOR_SUBSTRING and oem in brand_norm:
            return True

    return False


async def validate_price(
    result: ScrapflyResult,
    target_article: str,
) -> ValidatedPrice:
    """@alg: web-search/extract-validate-data

    Валидация цены от Scrapfly.

    Проверки (REQ-4, REQ-5):
    1. brand != null (или brand=null + is_oem=true как fallback)
    2. brand в OEM_BRANDS (гибкое сравнение: без учёта регистра/спецсимволов + вхождение)
    3. цена в границах
    4. артикул совпадает с искомым
    5. валюта известна (или конвертируется через fallback)

    Примечание: is_oem от AI используется только если бренд не определён.

    Returns:
        ValidatedPrice с price_usd или validation_reason
    """
    url = result.url

    # Нет данных о цене — пропускаем
    if result.price is None:
        return ValidatedPrice(
            url=url,
            price_usd=None,
            price_original=None,
            currency=None,
            brand=None,
            is_valid=False,
            validation_reason="price_null",
        )

    # REQ-4.1: brand != null (fallback: brand=null + is_oem=true)
    if result.brand is None:
        if result.is_oem is not True:
            return ValidatedPrice(
                url=url,
                price_usd=None,
                price_original=result.price,
                currency=result.currency,
                brand=None,
                is_valid=False,
                validation_reason="brand_null",
            )
        validated_brand = None
    else:
        # REQ-4.2: brand в OEM_BRANDS (гибкое сравнение)
        # Если бренд прошёл проверку — is_oem от AI игнорируется (AI может ошибаться)
        if not is_brand_oem(result.brand):
            return ValidatedPrice(
                url=url,
                price_usd=None,
                price_original=result.price,
                currency=result.currency,
                brand=result.brand,
                is_valid=False,
                validation_reason="brand_not_oem",
            )
        validated_brand = result.brand

    # REQ-5: Артикул должен быть найден и совпадать
    if not result.article_found:
        return ValidatedPrice(
            url=url,
            price_usd=None,
            price_original=result.price,
            currency=result.currency,
            brand=validated_brand,
            is_valid=False,
            validation_reason="article_not_found",
        )

    if not articles_match(target_article, result.article_found):
        return ValidatedPrice(
            url=url,
            price_usd=None,
            price_original=result.price,
            currency=result.currency,
            brand=validated_brand,
            is_valid=False,
            validation_reason="article_mismatch",
        )

    # Проверка наличия товара: товары не в наличии невалидны
    if result.in_stock is False:
        return ValidatedPrice(
            url=url,
            price_usd=None,
            price_original=result.price,
            currency=result.currency,
            brand=validated_brand,
            is_valid=False,
            validation_reason="out_of_stock",
        )

    # REQ-3: Валюта известна
    currency = result.currency.upper().strip() if result.currency else None
    if not currency:
        return ValidatedPrice(
            url=url,
            price_usd=None,
            price_original=result.price,
            currency=currency,
            brand=validated_brand,
            is_valid=False,
            validation_reason="currency_unknown",
        )

    # REQ-3: Конвертация в USD (может бросить ExchangeAPIError)
    price_usd = await convert_to_usd(result.price, currency)

    if price_usd is None:
        return ValidatedPrice(
            url=url,
            price_usd=None,
            price_original=result.price,
            currency=currency,
            brand=validated_brand,
            is_valid=False,
            validation_reason="currency_conversion_failed",
        )

    # REQ-4.4: Цена в границах
    if float(price_usd) < PRICE_MIN_VALID or float(price_usd) > PRICE_MAX_VALID:
        return ValidatedPrice(
            url=url,
            price_usd=price_usd,
            price_original=result.price,
            currency=currency,
            brand=validated_brand,
            is_valid=False,
            validation_reason="price_out_of_range",
        )

    # Всё OK — валидная цена
    return ValidatedPrice(
        url=url,
        price_usd=price_usd,
        price_original=result.price,
        currency=currency,
        brand=validated_brand,
        is_valid=True,
        validation_reason=None,
    )


def validate_weight(result: ScrapflyResult) -> ValidatedWeight:
    """@alg: web-search/extract-validate-data (weight)

    Валидация и конвертация веса от Scrapfly.

    REQ-3.1: Конвертация в килограммы
    - lb → kg: × 0.453592
    - oz → kg: × 0.0283495
    - g → kg: × 0.001
    - kg: без изменений
    - unit=null или неизвестная → ПРОПУСКАЕМ

    Returns:
        ValidatedWeight с weight_kg или невалидный результат
    """
    url = result.url

    # Нет данных о весе или вес <= 0
    if result.weight is None or result.weight <= 0:
        return ValidatedWeight(
            url=url,
            weight_kg=None,
            weight_original=result.weight,
            weight_unit=result.weight_unit,
            is_valid=False,
        )

    # Нет единицы измерения
    weight_unit = result.weight_unit
    if not weight_unit:
        return ValidatedWeight(
            url=url,
            weight_kg=None,
            weight_original=result.weight,
            weight_unit=None,
            is_valid=False,
        )

    # Нормализуем единицу
    unit_norm = weight_unit.lower().strip()

    # Неизвестная единица
    if unit_norm not in WEIGHT_CONVERSION:
        return ValidatedWeight(
            url=url,
            weight_kg=None,
            weight_original=result.weight,
            weight_unit=weight_unit,
            is_valid=False,
        )

    # Конвертируем
    factor = WEIGHT_CONVERSION[unit_norm]
    weight_kg = Decimal(str(result.weight)) * Decimal(str(factor))
    weight_kg = weight_kg.quantize(Decimal("0.0001"))

    return ValidatedWeight(
        url=url,
        weight_kg=weight_kg,
        weight_original=result.weight,
        weight_unit=weight_unit,
        is_valid=True,
    )


async def validate_results(
    results: list[ScrapflyResult],
    target_article: str,
) -> tuple[list[ValidatedPrice], list[ValidatedWeight]]:
    """Валидация списка результатов Scrapfly.

    Args:
        results: Результаты от Scrapfly
        target_article: Искомый артикул

    Returns:
        (validated_prices, validated_weights)

    Raises:
        ExchangeAPIError: если API курсов недоступен
    """
    validated_prices = []
    validated_weights = []

    for result in results:
        # Валидация цены (может бросить ExchangeAPIError)
        if result.price is not None:
            price = await validate_price(result, target_article)
            validated_prices.append(price)

        # Валидация веса
        if result.weight is not None:
            weight = validate_weight(result)
            validated_weights.append(weight)

    logger.info(
        f"Validated: {len(validated_prices)} prices "
        f"({sum(1 for p in validated_prices if p.is_valid)} valid), "
        f"{len(validated_weights)} weights "
        f"({sum(1 for w in validated_weights if w.is_valid)} valid)"
    )

    return validated_prices, validated_weights
