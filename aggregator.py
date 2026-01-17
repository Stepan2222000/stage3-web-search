"""Агрегация результатов Web Search.

Агрегация (REQ-6):
- min_price_usa = минимальная из валидных цен
- weight_kg = минимальный из найденных весов (из РАЗНЫХ URL)
- weight_source = "snippet" (из Serper) или "scrapfly" (со страницы)
- all_prices содержит ВСЕ цены (валидные и невалидные) с причиной
"""

import logging
from dataclasses import dataclass
from decimal import Decimal
from statistics import median
from typing import Optional

from src.stages.web_search.data_validator import ValidatedPrice, ValidatedWeight
from src.stages.web_search.weight_extractor import ExtractedWeight

logger = logging.getLogger(__name__)


# ============================================================================
# OUTLIER FILTERING: Фильтрация выбросов для цен и весов
# ============================================================================
# Этот блок добавлен для фильтрации аномально низких/высоких значений
# перед выбором минимальной цены/веса. Использует жёсткие правила:
# - 2-3 значения: минимум < следующий × 0.6 → отбрасываем
# - 4-6 значений: минимум < следующий × 0.65 ИЛИ < медиана × 0.5 → отбрасываем
# - 7-9 значений: минимум < следующий × 0.7 ИЛИ < медиана × 0.45 → отбрасываем
# - ≥10 значений: минимум < Q1 - 1.2×IQR → отбрасываем
# - Для 2 значений: максимум > минимум × 10 → отбрасываем максимум
# ============================================================================


def _calculate_iqr(values: list[Decimal]) -> Optional[tuple[Decimal, Decimal, Decimal]]:
    """Вычислить IQR (Interquartile Range) для списка значений.
    
    Returns:
        (iqr, q1, q3) или None если недостаточно данных
    """
    if len(values) < 4:
        return None
    sorted_vals = sorted(values)
    n = len(sorted_vals)
    q1_idx = n // 4
    q3_idx = (3 * n) // 4
    q1 = sorted_vals[q1_idx]
    q3 = sorted_vals[q3_idx]
    return q3 - q1, q1, q3


def _filter_outliers(values: list[Decimal]) -> tuple[list[Decimal], int, Optional[str]]:
    """Фильтрация выбросов из списка значений (жёсткий режим).
    
    Args:
        values: Список значений для фильтрации
        
    Returns:
        (filtered_values, outliers_count, reason) где:
        - filtered_values: значения после фильтрации
        - outliers_count: количество отброшенных выбросов
        - reason: причина отбрасывания (для логирования)
    """
    if len(values) < 2:
        return values, 0, None
    
    sorted_vals = sorted(values)
    filtered = sorted_vals.copy()
    outliers_count = 0
    reason = None
    
    # Итеративная фильтрация (максимум 2 итерации)
    for iteration in range(2):
        if len(filtered) < 2:
            break
            
        min_val = filtered[0]
        count = len(filtered)
        
        if count == 2 or count == 3:
            # Проверяем минимум и максимум
            if len(filtered) > 1:
                second_min = filtered[1]
                max_val = filtered[-1]
                
                # Если максимум слишком большой относительно минимума - отбрасываем максимум
                if count == 2 and max_val > min_val * Decimal("10"):
                    filtered.remove(max_val)
                    outliers_count += 1
                    reason = f"max > min×10 ({float(max_val):.2f} > {float(min_val):.2f}×10)"
                    continue
                
                # Минимум < следующий × 0.6
                if min_val < second_min * Decimal("0.6"):
                    filtered.remove(min_val)
                    outliers_count += 1
                    reason = f"min < next×0.6 ({float(min_val):.2f} < {float(second_min):.2f}×0.6)"
                    continue
        
        elif count >= 4 and count <= 6:
            # Минимум < следующий × 0.65 ИЛИ < медиана × 0.5
            second_min = filtered[1]
            med = Decimal(str(median([float(v) for v in filtered])))
            
            if min_val < second_min * Decimal("0.65"):
                filtered.remove(min_val)
                outliers_count += 1
                reason = f"min < next×0.65 ({float(min_val):.2f} < {float(second_min):.2f}×0.65)"
                continue
            elif min_val < med * Decimal("0.5"):
                filtered.remove(min_val)
                outliers_count += 1
                reason = f"min < median×0.5 ({float(min_val):.2f} < {float(med):.2f}×0.5)"
                continue
        
        elif count >= 7 and count <= 9:
            # Минимум < следующий × 0.7 ИЛИ < медиана × 0.45
            second_min = filtered[1]
            med = Decimal(str(median([float(v) for v in filtered])))
            
            if min_val < second_min * Decimal("0.7"):
                filtered.remove(min_val)
                outliers_count += 1
                reason = f"min < next×0.7 ({float(min_val):.2f} < {float(second_min):.2f}×0.7)"
                continue
            elif min_val < med * Decimal("0.45"):
                filtered.remove(min_val)
                outliers_count += 1
                reason = f"min < median×0.45 ({float(min_val):.2f} < {float(med):.2f}×0.45)"
                continue
        
        elif count >= 10:
            # Статистический метод: Q1 - 1.2×IQR
            iqr_result = _calculate_iqr(filtered)
            if iqr_result:
                iqr, q1, q3 = iqr_result
                threshold = q1 - Decimal("1.2") * iqr
                if min_val < threshold:
                    filtered.remove(min_val)
                    outliers_count += 1
                    reason = f"min < Q1-1.2×IQR ({float(min_val):.2f} < {float(threshold):.2f})"
                    continue
        
        # Если не отбросили - выходим
        break
    
    if outliers_count > 0:
        logger.debug(f"Filtered {outliers_count} outlier(s): {reason}")
    
    return filtered, outliers_count, reason


# ============================================================================
# КОНЕЦ БЛОКА OUTLIER FILTERING
# ============================================================================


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

    # ============================================================================
    # OUTLIER FILTERING: Фильтрация выбросов для цен
    # ============================================================================
    price_outliers_count = 0
    price_outlier_reason = None
    outlier_prices_set: set[Decimal] = set()  # Множество цен-выбросов для пометки в all_prices
    
    if len(valid_prices) >= 2:
        # Извлекаем только значения цен для фильтрации
        price_values = [price for price, _, _ in valid_prices]
        filtered_price_values, price_outliers_count, price_outlier_reason = _filter_outliers(price_values)
        
        # Если были отброшены выбросы - пересоздаём список valid_prices и помечаем выбросы
        if price_outliers_count > 0:
            filtered_prices_set = set(filtered_price_values)
            outlier_prices_set = {price for price, _, _ in valid_prices if price not in filtered_prices_set}
            valid_prices = [(price, url, brand) for price, url, brand in valid_prices if price in filtered_prices_set]
    
    # Помечаем отброшенные выбросы в all_prices_data
    if outlier_prices_set:
        for price_entry in all_prices_data:
            if price_entry.get("price_usd") is not None:
                price_usd_decimal = Decimal(str(price_entry["price_usd"]))
                if price_usd_decimal in outlier_prices_set:
                    price_entry["is_outlier"] = True
                    price_entry["outlier_reason"] = price_outlier_reason
                else:
                    price_entry["is_outlier"] = False
            else:
                price_entry["is_outlier"] = False
    else:
        # Если выбросов не было - помечаем все как не-выбросы
        for price_entry in all_prices_data:
            price_entry["is_outlier"] = False
    # ============================================================================
    # КОНЕЦ БЛОКА OUTLIER FILTERING для цен
    # ============================================================================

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

    # ============================================================================
    # OUTLIER FILTERING: Фильтрация выбросов для весов (snippet)
    # ============================================================================
    weight_outliers_count = 0
    weight_outlier_reason = None
    
    if snippet_weights_kg:
        if len(snippet_weights_kg) >= 2:
            filtered_snippet_weights, weight_outliers_count, weight_outlier_reason = _filter_outliers(snippet_weights_kg)
            snippet_weights_kg = filtered_snippet_weights
        
        if snippet_weights_kg:
            weight_kg = min(snippet_weights_kg)
            weight_source = "snippet"
    else:
        # Если нет из snippet — берём из scrapfly
        scrapfly_weights_kg: list[Decimal] = []
        for vw in validated_weights:
            if vw.is_valid and vw.weight_kg is not None:
                scrapfly_weights_kg.append(vw.weight_kg)

        # ============================================================================
        # OUTLIER FILTERING: Фильтрация выбросов для весов (scrapfly)
        # ============================================================================
        if scrapfly_weights_kg:
            if len(scrapfly_weights_kg) >= 2:
                filtered_scrapfly_weights, scrapfly_outliers_count, scrapfly_outlier_reason = _filter_outliers(scrapfly_weights_kg)
                scrapfly_weights_kg = filtered_scrapfly_weights
                # Обновляем счётчики если были отброшены выбросы из scrapfly
                if scrapfly_outliers_count > 0:
                    weight_outliers_count = scrapfly_outliers_count
                    weight_outlier_reason = scrapfly_outlier_reason
            
            if scrapfly_weights_kg:
                weight_kg = min(scrapfly_weights_kg)
                weight_source = "scrapfly"
        # ============================================================================
        # КОНЕЦ БЛОКА OUTLIER FILTERING для весов
        # ============================================================================

    # === Статистика ===
    search_stats = {
        "total_prices": len(validated_prices),
        "valid_prices": len(valid_prices),
        "invalid_prices": len(validated_prices) - len(valid_prices),
        "snippet_weights_count": len(snippet_weights),
        "scrapfly_weights_count": len(validated_weights),
        "scrapfly_valid_weights": sum(1 for w in validated_weights if w.is_valid),
        # ============================================================================
        # OUTLIER FILTERING: Статистика по отброшенным выбросам
        # ============================================================================
        "price_outliers_filtered": price_outliers_count,
        "price_outlier_reason": price_outlier_reason,
        "weight_outliers_filtered": weight_outliers_count,
        "weight_outlier_reason": weight_outlier_reason,
        # ============================================================================
        # КОНЕЦ БЛОКА OUTLIER FILTERING в статистике
        # ============================================================================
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
