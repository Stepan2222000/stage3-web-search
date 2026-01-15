"""
Web Search модуль — поиск цены и веса OEM запчастей через Google (Serper API).

Публичный API:
    search_web() — точка входа модуля

Внутренние модули:
    search.py — оркестрация поиска
    serper_client.py — HTTP клиент к Serper API
    filters.py — фильтрация URL (домены, aftermarket)
    weight_extractor.py — извлечение веса из snippet
    pending.py — работа с pending URLs
"""

from src.stages.web_search.search import search_web

__all__ = ["search_web"]
