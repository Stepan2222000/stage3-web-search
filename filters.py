"""Фильтрация URL по доменам и aftermarket паттернам."""

import logging
import re
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlparse

from src.config import (
    AFTERMARKET_PATTERNS,
    DOMAIN_ALLOWLIST,
    DOMAIN_BLOCKLIST,
    DOMAIN_FILTER_USE_ALLOWLIST,
    DOMAIN_FILTER_USE_BLOCKLIST,
)
from src.stages.web_search.serper_client import SerperResult

logger = logging.getLogger(__name__)

# Компилируем паттерны один раз
_compiled_patterns: Optional[list[re.Pattern]] = None


@dataclass
class FilteredResult:
    """Результат фильтрации URL."""

    url: str
    title: str
    snippet: str
    passed: bool
    filter_reason: Optional[str] = None


def filter_aftermarket_results(results: list[SerperResult]) -> list[FilteredResult]:
    """@alg: web-search/filter-aftermarket-results

    Фильтрация результатов Serper:
    1. URL без title/snippet — отфильтровать (нет данных для проверки)
    2. Домен в blocklist — отфильтровать
    3. Allowlist включён и домен не в нём — отфильтровать
    4. Aftermarket паттерн в title/snippet — отфильтровать
    """
    global _compiled_patterns
    if _compiled_patterns is None:
        _compiled_patterns = [re.compile(p, re.IGNORECASE) for p in AFTERMARKET_PATTERNS]

    filtered: list[FilteredResult] = []

    for r in results:
        # URL без title/snippet — нет данных для проверки
        if not r.title and not r.snippet:
            filtered.append(FilteredResult(
                url=r.link, title=r.title, snippet=r.snippet,
                passed=False, filter_reason="no_title_snippet"
            ))
            continue

        # Извлекаем домен
        try:
            parsed = urlparse(r.link)
            # rockauto.com -> rockauto, www.amazon.com -> amazon
            host = parsed.netloc.lower()
            parts = host.replace("www.", "").split(".")
            domain = parts[0] if parts else ""
        except Exception:
            domain = ""

        if not domain:
            filtered.append(FilteredResult(
                url=r.link, title=r.title, snippet=r.snippet,
                passed=False, filter_reason="invalid_domain"
            ))
            continue

        # Проверка allowlist (если включён и не пустой)
        if DOMAIN_FILTER_USE_ALLOWLIST and DOMAIN_ALLOWLIST:
            if domain not in DOMAIN_ALLOWLIST:
                filtered.append(FilteredResult(
                    url=r.link, title=r.title, snippet=r.snippet,
                    passed=False, filter_reason=f"not_in_allowlist:{domain}"
                ))
                continue

        # Проверка blocklist
        if DOMAIN_FILTER_USE_BLOCKLIST and domain in DOMAIN_BLOCKLIST:
            filtered.append(FilteredResult(
                url=r.link, title=r.title, snippet=r.snippet,
                passed=False, filter_reason=f"blocklist:{domain}"
            ))
            continue

        # Проверка aftermarket паттернов в title + snippet
        text = f"{r.title} {r.snippet}"
        aftermarket_match = None
        for pattern in _compiled_patterns:
            if pattern.search(text):
                aftermarket_match = pattern.pattern
                break

        if aftermarket_match:
            filtered.append(FilteredResult(
                url=r.link, title=r.title, snippet=r.snippet,
                passed=False, filter_reason=f"aftermarket:{aftermarket_match[:30]}"
            ))
            continue

        # Прошёл все проверки
        filtered.append(FilteredResult(
            url=r.link, title=r.title, snippet=r.snippet,
            passed=True
        ))

    passed_count = sum(1 for f in filtered if f.passed)
    logger.info(f"Фильтрация: {passed_count}/{len(results)} прошли")

    return filtered
