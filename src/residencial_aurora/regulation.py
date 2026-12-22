"""On-demand, article-scoped retrieval from the condominium regulation."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .storage import DEFAULT_DATA_DIR, normalize


_STOP_WORDS = {
    "a", "ao", "aos", "as", "ate", "com", "da", "das", "de", "do", "dos",
    "e", "em", "essa", "esse", "esta", "este", "eu", "me", "na", "nas",
    "no", "nos", "o", "os", "ou", "para", "por", "qual", "quando", "que",
    "se", "sem", "sobre", "tem", "um", "uma", "voce", "funciona",
}

# Canonicalize common inflected forms so a singular question matches plural text.
_SEARCH_TERM_ALIASES = {"domingos": "domingo"}


class Regulation:
    """Keep the full text local and return only the best-matching article(s)."""

    def __init__(self, path: str | Path | None = None) -> None:
        regulation_path = Path(path) if path else DEFAULT_DATA_DIR / "regulamento.md"
        self._articles = self._load_articles(regulation_path)

    @staticmethod
    def _load_articles(path: Path) -> list[dict[str, str]]:
        text = path.read_text(encoding="utf-8")
        matches = list(re.finditer(r"(?m)^\*\*Art\.\s*(\d+)\.?(?:º|°)?\*\*", text))
        articles: list[dict[str, str]] = []
        for index, match in enumerate(matches):
            next_article = matches[index + 1].start() if index + 1 < len(matches) else len(text)
            next_chapter = re.search(r"(?m)^##\s+", text[match.end() : next_article])
            end = match.end() + next_chapter.start() if next_chapter else next_article
            body = text[match.start() : end].strip()
            articles.append({"numero": match.group(1), "texto": body})
        return articles

    @staticmethod
    def _terms(text: str) -> set[str]:
        return {
            _SEARCH_TERM_ALIASES.get(token, token)
            for token in re.findall(r"[a-z0-9]+", normalize(text))
            if len(token) > 2 and token not in _STOP_WORDS
        }

    def search(self, question: str) -> dict[str, Any]:
        query_terms = self._terms(question)
        if not query_terms:
            return {"trechos": []}
        scored: list[tuple[float, int, dict[str, str]]] = []
        for article in self._articles:
            article_terms = self._terms(article["texto"])
            overlap = query_terms & article_terms
            if overlap:
                # Normalize by query size so specific questions outrank generic matches.
                score = len(overlap) / len(query_terms)
                scored.append((score, len(overlap), article))
        if not scored:
            return {"trechos": []}
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        best_score = scored[0][0]
        relevant = [
            article
            for score, _count, article in scored
            if score >= max(0.35, best_score * 0.65)
        ][:2]
        return {
            "trechos": [
                {"artigo": f"Art. {article['numero']}", "texto": article["texto"]}
                for article in relevant
            ]
        }
