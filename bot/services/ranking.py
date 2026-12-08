"""Детерминированное ранжирование новостей перед созданием постов.

Зачем это нужно: после перехода на широкий фильтр из пяти игровых лент
может приходить несколько десятков записей за проход. Создавать пост и
качать картинку для каждой — значит забить очередь и диск случайным
шумом. Вместо «взять первые N» записи сортируются по понятным признакам,
а квота оставляет лучшие.

Оценка намеренно простая и полностью строковая — без ИИ, эмбеддингов и
случайности:

* совпадение с приоритетными ключами (GTA 6, Rockstar) — главный бонус;
* событийные слова (анонс, релиз, задержка, утечка) — небольшой бонус;
* свежесть публикации;
* содержательный лид (короткий лид чаще встречается у заметок-заглушек).

При равных баллах порядок задаёт SHA-1 от URL: он стабилен между
запусками и тестами, в отличие от встроенного ``hash`` (тот солится
случайно в каждом процессе).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, Mapping, Sequence

from bot.filters.keywords import KeywordMatcher, build_matcher
from bot.models import utcnow
from bot.parsers.rss import FeedItem

# Веса подобраны так, чтобы приоритетная тема почти всегда обгоняла
# обычную свежую новость, но не делала остальные невидимыми навсегда.
PRIORITY_BONUS = 100.0
EVENT_BONUS = 20.0
MAX_EVENT_HITS = 3
FRESHNESS_BONUS = 24.0
LEAD_BONUS = 5.0
LEAD_BONUS_MIN = 120

#: Слова, которые обычно означают событие, а не заметку или гайд.
EVENT_KEYWORDS: tuple[str, ...] = (
    "announce",
    "announced",
    "announcement",
    "reveal",
    "revealed",
    "release date",
    "release window",
    "launch",
    "launched",
    "delay",
    "delayed",
    "postpone",
    "postponed",
    "patch",
    "update",
    "hotfix",
    "dlc",
    "expansion",
    "leak",
    "leaked",
    "rumor",
    "rumour",
    "acquisition",
    "acquire",
    "acquired",
    "merger",
    "layoff",
    "layoffs",
    "shutdown",
    "shut down",
    "cancel",
    "cancelled",
    "canceled",
    "trailer",
    "gameplay",
    "demo",
    "beta",
    "early access",
    "pre-order",
    "preorder",
)


@dataclass(frozen=True, slots=True)
class RankedItem:
    """Запись ленты с оценкой и объяснением, почему она получила баллы."""

    item: FeedItem
    score: float
    priority: tuple[str, ...] = ()
    events: tuple[str, ...] = ()


def _tiebreak(url: str) -> str:
    """Стабильный псевдослучайный порядок для записей с равным баллом."""
    return hashlib.sha1(url.encode("utf-8")).hexdigest()


def freshness_bonus(item: FeedItem, now: datetime) -> float:
    """Бонус за свежесть: максимум сутки, дальше — ноль.

    Запись без даты публикации не наказывается: источники иногда её не
    отдают, и это не значит, что новость старая.
    """
    if item.published_at is None:
        return 0.0
    age_hours = (now - item.published_at).total_seconds() / 3600.0
    if age_hours < 0:
        age_hours = 0.0
    return max(0.0, FRESHNESS_BONUS - age_hours)


def score_item(
    item: FeedItem,
    *,
    now: datetime,
    priority_matcher: KeywordMatcher,
    event_matcher: KeywordMatcher,
) -> RankedItem:
    """Посчитать балл одной записи (чистая функция, удобно тестировать)."""
    text = f"{item.title} {item.lead}"
    priority = priority_matcher.find(text)
    events = event_matcher.find(text)

    score = 0.0
    score += PRIORITY_BONUS * len(priority)
    score += EVENT_BONUS * min(len(events), MAX_EVENT_HITS)
    score += freshness_bonus(item, now)
    if len(item.lead) >= LEAD_BONUS_MIN:
        score += LEAD_BONUS

    return RankedItem(
        item=item,
        score=score,
        priority=priority,
        events=events,
    )


def rank_items(
    items: Iterable[FeedItem],
    *,
    priority_keywords: Sequence[str] = (),
    now: datetime | None = None,
) -> list[RankedItem]:
    """Отсортировать записи от лучшей к худшей.

    Сортировка стабильна и воспроизводима: при равном балле решает
    SHA-1 от URL, а не порядок прихода из параллельных лент.
    """
    moment = now or utcnow()
    priority_matcher = build_matcher(tuple(priority_keywords))
    event_matcher = build_matcher(EVENT_KEYWORDS)

    ranked = [
        score_item(
            item,
            now=moment,
            priority_matcher=priority_matcher,
            event_matcher=event_matcher,
        )
        for item in items
    ]
    ranked.sort(key=lambda entry: (-entry.score, _tiebreak(entry.item.url)))
    return ranked


def select_items(
    ranked: Sequence[RankedItem],
    *,
    limit: int,
    available_by_source: Mapping[str, int] | None = None,
) -> list[RankedItem]:
    """Взять не больше ``limit`` записей, уважая остатки бюджета источника.

    ``available_by_source`` используется только в первом проходе после
    установки, когда каждой ленте разрешено ограниченное число постов.
    Если бюджет источника исчерпан, его запись пропускается и место
    достаётся следующей по списку — иначе один сайт занял бы все слоты.
    """
    if limit <= 0:
        return []

    selected: list[RankedItem] = []
    used: dict[str, int] = {}
    for entry in ranked:
        source = entry.item.source
        if available_by_source is not None:
            available = available_by_source.get(source)
            if available is not None and used.get(source, 0) >= available:
                continue
        selected.append(entry)
        used[source] = used.get(source, 0) + 1
        if len(selected) >= limit:
            break
    return selected


__all__ = [
    "EVENT_KEYWORDS",
    "PRIORITY_BONUS",
    "RankedItem",
    "freshness_bonus",
    "rank_items",
    "score_item",
    "select_items",
]
