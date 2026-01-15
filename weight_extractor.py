"""Извлечение веса из title/snippet."""

import logging
import re
from dataclasses import dataclass
from typing import Optional

from src.stages.web_search.filters import FilteredResult

logger = logging.getLogger(__name__)


@dataclass
class ExtractedWeight:
    """Результат извлечения веса."""

    url: str
    value: float
    unit: str
    value_kg: float


def extract_weight(text: str) -> Optional[tuple[float, str, float]]:
    """
    Извлекает вес из текста.
    Returns: Tuple[value, unit, value_in_kg] или None
    """
    if not text:
        return None

    # Исключения — ложные срабатывания
    exclusions = r"weight\s*(class|range)|light\s*weight|tongue\s*weight|trailer\s*weight|curb\s*weight|tensile\s*strength"
    if re.search(exclusions, text, re.IGNORECASE):
        text = re.sub(exclusions + r"[^.;]*", "", text, flags=re.IGNORECASE)

    patterns = [
        # Weight: 4.5 kg / Weight, 31 kg / Weight [kg]: 0,048
        (r"[Ww]eight\s*(?:\[kg\])?\s*[:;\s,·]+\s*(\d+(?:[.,]\d+)?)\s*(kg|kr|kgs)", "kg"),
        (r"[Ww]eight\s*(?:\[lb\])?\s*[:;\s,·]+\s*(\d+(?:[.,]\d+)?)\s*(lb|lbs)", "lb"),
        # Gross/Net/Shipping/Item Weight
        (r"(?:Gross|Net|Shipping|Product|Item|Empty)\s*[Ww]eight\s*[:;\s,]+\s*(\d+(?:[.,]\d+)?)\s*(kg|kr|kgs|g)", "kg"),
        (r"(?:Gross|Net|Shipping|Product|Item)\s*[Ww]eight\s*[:;\s,]+\s*(\d+(?:[.,]\d+)?)\s*(lb|lbs)", "lb"),
        # Weight of 0.229 kg
        (r"[Ww]eight\s+of\s+(\d+(?:[.,]\d+)?)\s*(kg|kr|lb|lbs)", None),
        # В контексте: ; 8.61 kg
        (r"[;,:\s]\s*(\d+(?:[.,]\d+)?)\s*(kg|kr|kgs)(?:\s*[;,.\s/·]|$)", "kg"),
        (r"[;,:\s]\s*(\d+(?:[.,]\d+)?)\s*(lb|lbs)(?:\s*[;,.\s/·]|$)", "lb"),
        # Просто число + единица
        (r"(\d+(?:[.,]\d+)?)\s*(kg|kr|kgs)(?:\s|$|[;,./])", "kg"),
        (r"(\d+(?:[.,]\d+)?)\s*(lb|lbs)(?:\s|$|[;,./])", "lb"),
    ]

    for pattern, default_unit in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            try:
                value = float(match.group(1).replace(",", "."))
                unit_raw = match.group(2).lower()

                if unit_raw in ("kg", "kr", "kgs"):
                    unit = "kg"
                    value_kg = value
                elif unit_raw in ("lb", "lbs"):
                    unit = "lb"
                    value_kg = value * 0.453592
                elif unit_raw == "g":
                    unit = "kg"
                    value_kg = value / 1000
                else:
                    continue

                # Валидация: 1 г — 500 кг
                if 0.001 <= value_kg <= 500:
                    return (value, unit, round(value_kg, 4))

            except (ValueError, IndexError):
                continue

    return None


def try_extract_weight_from_snippets(results: list[FilteredResult]) -> list[ExtractedWeight]:
    """@alg: web-search/try-extract-weight-from-snippets

    Попытка извлечь вес из title и snippet.
    Если вес найден — сохраняем сразу, URL НЕ идёт в Scrapfly для weight.
    """
    extracted: list[ExtractedWeight] = []

    for r in results:
        if not r.passed:
            continue

        # Ищем в title + snippet
        text = f"{r.title} {r.snippet}"
        result = extract_weight(text)

        if result:
            value, unit, value_kg = result
            extracted.append(ExtractedWeight(
                url=r.url,
                value=value,
                unit=unit,
                value_kg=value_kg,
            ))
            logger.info(f"Вес из snippet: {value} {unit} ({value_kg} kg) — {r.url[:50]}")

    logger.info(f"Извлечено весов из snippets: {len(extracted)}")
    return extracted
