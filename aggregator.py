"""Агрегация результатов Web Search.

@alg: web-search/aggregate-results

Агрегация (REQ-6):
- min_price_usa = минимальная из валидных цен
- weight_kg = минимальный из найденных весов (из РАЗНЫХ URL)
- weight_source = "snippet" (из Serper) или "scrapfly" (со страницы)
- all_prices содержит ВСЕ цены (валидные и невалидные) с причиной
"""

import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from src.stages.web_search.data_validator import ValidatedPrice, ValidatedWeight
from src.stages.web_search.weight_extractor import ExtractedWeight

logger = logging.getLogger(__name__)


@dataclass
class AggregatedResult:
    """Агрегированный результат Web Search."""

    # Минимальная цена
    min_price_usa: Optional[Decimal]
    min_price_source_url: Optional[str]
    min_price_brand: Optional[str]

    # Вес
    weight_kg: Optional[Decimal]
    weight_source: Optional[str]  # "snippet" или "scrapfly"

    # Полная история для аудита (JSONB)
    all_prices: list[dict]

    # Статистика
    search_stats: dict


def aggregate_results(
    validated_prices: list[ValidatedPrice],
    validated_weights: list[ValidatedWeight],
    snippet_weights: list[ExtractedWeight],
) -> AggregatedResult:
    """@alg: web-search/aggregate-results

    Агрегация результатов поиска.

    REQ-6:
    - min_price_usa = минимальная из валидных цен
    - weight_kg = минимальный из найденных весов (из РАЗНЫХ URL)
    - weight_source = "snippet" (из Serper) или "scrapfly" (со страницы)
    - all_prices содержит ВСЕ цены (валидные и невалидные) с причиной

    Args:
        validated_prices: Валидированные цены от Scrapfly
        validated_weights: Валидированные веса от Scrapfly
        snippet_weights: Веса извлечённые из snippet (Serper)

    Returns:
        AggregatedResult с агрегированными данными
    """
    # === Агрегация цен ===
    all_prices_data = []
    valid_prices: list[tuple[Decimal, str, Optional[str]]] = []  # (price, url, brand)

    for p in validated_prices:
        price_entry = {
            "url": p.url,
            "price_original": float(p.price_original) if p.price_original else None,
            "currency": p.currency,
            "price_usd": float(p.price_usd) if p.price_usd else None,
            "brand": p.brand,
            "is_valid": p.is_valid,
            "validation_reason": p.validation_reason,
        }
        all_prices_data.append(price_entry)

        if p.is_valid and p.price_usd is not None:
            valid_prices.append((p.price_usd, p.url, p.brand))

    # Находим минимальную цену
    min_price_usa: Optional[Decimal] = None
    min_price_source_url: Optional[str] = None
    min_price_brand: Optional[str] = None

    if valid_prices:
        min_price_usa, min_price_source_url, min_price_brand = min(
            valid_prices, key=lambda x: x[0]
        )

    # === Агрегация весов ===
    # Приоритет: snippet (уже извлечён из Serper) → scrapfly (со страницы)
    weight_kg: Optional[Decimal] = None
    weight_source: Optional[str] = None

    # Сначала проверяем snippet weights
    snippet_weights_kg: list[Decimal] = []
    for sw in snippet_weights:
        if sw.value_kg is not None:
            snippet_weights_kg.append(Decimal(str(sw.value_kg)))

    if snippet_weights_kg:
        weight_kg = min(snippet_weights_kg)
        weight_source = "snippet"
    else:
        # Если нет из snippet — берём из scrapfly
        scrapfly_weights_kg: list[Decimal] = []
        for vw in validated_weights:
            if vw.is_valid and vw.weight_kg is not None:
                scrapfly_weights_kg.append(vw.weight_kg)

        if scrapfly_weights_kg:
            weight_kg = min(scrapfly_weights_kg)
            weight_source = "scrapfly"

    # === Статистика ===
    search_stats = {
        "total_prices": len(validated_prices),
        "valid_prices": len(valid_prices),
        "invalid_prices": len(validated_prices) - len(valid_prices),
        "snippet_weights_count": len(snippet_weights),
        "scrapfly_weights_count": len(validated_weights),
        "scrapfly_valid_weights": sum(1 for w in validated_weights if w.is_valid),
    }

    logger.info(
        f"Aggregated: min_price=${float(min_price_usa) if min_price_usa else 'N/A'}, "
        f"weight={float(weight_kg) if weight_kg else 'N/A'}kg ({weight_source or 'none'})"
    )

    return AggregatedResult(
        min_price_usa=min_price_usa,
        min_price_source_url=min_price_source_url,
        min_price_brand=min_price_brand,
        weight_kg=weight_kg,
        weight_source=weight_source,
        all_prices=all_prices_data,
        search_stats=search_stats,
    )
