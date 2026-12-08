"""Тесты ранжирования новостей перед созданием постов.

Проверяется только чистая логика: приоритетные темы, событийные слова,
свежесть, стабильный порядок при равных баллах и квоты выбора. Сеть,
БД и Telegram здесь не нужны.
"""

from __future__ import annotations

from datetime import timedelta

from bot.parsers.rss import FeedItem
from bot.services.ranking import rank_items, select_items
from tests.helpers import T0


def make_item(
    title: str,
    *,
    lead: str = "Достаточно длинный лид, чтобы он не считался заметкой-заглушкой.",
    url: str | None = None,
    source: str = "VGC",
    published_at=T0,
) -> FeedItem:
    return FeedItem(
        url=url or "https://example.com/" + title.replace(" ", "-").lower(),
        source=source,
        title=title,
        lead=lead,
        published_at=published_at,
    )


def titles(ranked) -> list[str]:
    return [entry.item.title for entry in ranked]


def test_priority_keyword_ranks_first() -> None:
    ranked = rank_items(
        [
            make_item("Nintendo announces a new console"),
            make_item("GTA 6 gets a new trailer"),
        ],
        priority_keywords=("GTA 6",),
        now=T0,
    )

    assert titles(ranked)[0] == "GTA 6 gets a new trailer"


def test_event_words_add_score() -> None:
    ranked = rank_items(
        [
            make_item("A quiet feature about a studio"),
            make_item("Studio delays its game release date"),
        ],
        priority_keywords=(),
        now=T0,
    )

    assert titles(ranked)[0] == "Studio delays its game release date"


def test_fresher_news_beats_older_with_same_text() -> None:
    ranked = rank_items(
        [
            make_item("Same news", url="https://example.com/old", published_at=T0 - timedelta(hours=20)),
            make_item("Same news", url="https://example.com/new", published_at=T0),
        ],
        priority_keywords=(),
        now=T0,
    )

    assert ranked[0].item.url == "https://example.com/new"


def test_equal_scores_have_stable_order() -> None:
    items = [
        make_item("News", url="https://example.com/b"),
        make_item("News", url="https://example.com/a"),
    ]

    first = rank_items(items, priority_keywords=(), now=T0)
    second = rank_items(list(reversed(items)), priority_keywords=(), now=T0)

    assert [entry.item.url for entry in first] == [entry.item.url for entry in second]


def test_select_items_respects_limit() -> None:
    ranked = rank_items(
        [make_item(f"News {index}", url=f"https://example.com/{index}") for index in range(5)],
        priority_keywords=(),
        now=T0,
    )

    assert len(select_items(ranked, limit=2)) == 2
    assert select_items(ranked, limit=0) == []


def test_select_items_respects_source_availability() -> None:
    ranked = rank_items(
        [
            make_item("VGC one", url="https://example.com/v1", source="VGC"),
            make_item("VGC two", url="https://example.com/v2", source="VGC"),
            make_item("IGN one", url="https://example.com/i1", source="IGN"),
        ],
        priority_keywords=(),
        now=T0,
    )

    selected = select_items(
        ranked, limit=2, available_by_source={"VGC": 1, "IGN": 1}
    )

    assert {entry.item.source for entry in selected} == {"VGC", "IGN"}
