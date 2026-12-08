"""Конвейер новости: лента → фильтр → ранжирование → квота → пост → анонс.

Задача T11: связать готовые части T03–T07 в один обработчик, который
получает записи от опроса RSS. После перехода на широкий фильтр (режим
``exclude``) один проход может принести десятки записей, поэтому между
фильтром и созданием поста появился выбор лучших.

Порядок шагов:

1. **фильтр** — ``include`` (только ключи) или ``exclude`` (всё, кроме
   шума); см. :func:`bot.filters.keywords.filter_decision`;
2. **ранжирование** — приоритетные темы, событийные слова, свежесть;
3. **квота** — не больше ``MAX_POSTS_PER_POLL`` за проход и
   ``MAX_POSTS_PER_DAY`` за скользящие 24 часа;
4. **дедупликация** — ``check_news`` вызывается **до** ``mark_url_seen``:
   пакетный проход собирает записи с ``mark_seen=False`` и помечает их
   только после обработки, иначе ступень 1 «URL/GUID» сочла бы дублем всё;
5. **создание поста** в ``pending`` с оценкой и состоянием дедупликации;
6. **картинка** — только для отобранных записей; ошибка или нехватка
   места не отменяет новость, карточка и публикация работают без фото;
7. **анонс** — уведомление админам без контента и кнопкой перехвата.

Анонсы отправляются **пакетом за один проход опроса**, а не по одному:
``announce_posts`` сам оставляет до ``QUEUE_VISIBLE_LIMIT`` самых свежих
постов и шлёт их по старшинству. Иначе первый запуск (в лентах сразу
сотня записей) завалил бы админов сотней личных сообщений.

Первый проход после установки ограничен той же десяткой: остальная
история лент запоминается как просмотренная и в очередь не попадает —
бот работает с новостями, появившимися после запуска.

Конвейер ничего не публикует: в канал пост уходит только по кнопке админа.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Mapping, Sequence

from aiogram import Bot

from bot.config import Settings
from bot.db import Database, DuplicatePostError
from bot.filters.dedup import check_news
from bot.filters.keywords import filter_decision
from bot.models import Post, utcnow
from bot.parsers.rss import (
    SOURCES,
    FeedItem,
    PollOutcome,
    jitter_delay,
    poll_all_sources,
)
from bot.services.images import try_download_image
from bot.services.queue import announce_posts
from bot.services.ranking import rank_items, select_items

logger = logging.getLogger(__name__)


class ImportBudget:
    """Сколько постов ещё можно создать в первом проходе после установки.

    Счётчик общий на проход: пять лент опрашиваются параллельно, но
    подписчик вызывается по очереди, поэтому проверка и списание
    не разъезжаются.
    """

    __slots__ = ("total", "left")

    def __init__(self, limit: int) -> None:
        self.total = max(0, int(limit))
        self.left = self.total

    @property
    def exhausted(self) -> bool:
        """Свободных мест больше нет."""
        return self.left <= 0

    def spend(self) -> None:
        """Занять одно место (вызывать только после успешного создания поста)."""
        if self.left > 0:
            self.left -= 1


async def process_feed_item(
    db: Database,
    settings: Settings,
    item: FeedItem,
    *,
    now: datetime | None = None,
    budget: ImportBudget | None = None,
) -> Post | None:
    """Провести одну запись через фильтр, дедупликацию и картинку.

    Возвращает созданный пост (``pending``) или ``None``, если запись
    не по теме, оказалась дублем или не влезла в лимит первого прохода.

    Уведомления здесь не отправляются: их делает :func:`announce_created`
    пакетом, чтобы соблюсти лимит видимой очереди.

    Ошибки скачивания картинки не пробрасываются: пост уже создан и
    должен остаться в очереди даже при сбое сети.
    """
    decision = filter_decision(item.title, item.lead, settings)
    if not decision.accepted:
        logger.debug(
            "Не прошло фильтр (%s): %s",
            ", ".join(decision.keywords) or settings.news_filter_mode,
            item.title,
        )
        return None

    verdict = await check_news(
        db,
        settings,
        title=item.title,
        lead=item.lead,
        url=item.url,
        guid=item.guid,
        now=now,
    )
    if verdict.is_duplicate:
        logger.info("Дубль пропущен: %s", item.title)
        return None
    if verdict.is_gray_zone:
        logger.info(
            "Серая зона %.0f%%, покажу админу: %s",
            (verdict.score or 0.0) * 100,
            item.title,
        )

    if budget is not None and budget.exhausted:
        # Первый проход: берём только самые свежие записи, остальное — история.
        logger.debug("Первая загрузка ленты: пропущено — %s", item.title)
        return None

    try:
        post = await db.create_post(
            item.url,
            guid=item.guid,
            source=item.source,
            title_original=item.title,
            lead=item.lead,
            dedup_score=verdict.score,
            dedup_state=verdict.state,
            created_at=now,
        )
    except DuplicatePostError:
        # URL уже есть в БД: параллельный опрос успел раньше.
        logger.info("Пост уже создан: %s", item.url)
        return None

    if budget is not None:
        budget.spend()

    image = await try_download_image(item.image_url, settings)
    if image is not None:
        post = await db.set_image(
            post.id, image_path=str(image.path), image_url=item.image_url
        )
    else:
        logger.info("Пост #%s без картинки: %s", post.id, item.title)

    return post


async def announce_created(
    bot: Bot,
    db: Database,
    settings: Settings,
    posts: Sequence[Post],
) -> None:
    """Разослать уведомления о пачке новых постов (до видимого лимита).

    ``announce_posts`` оставляет ``QUEUE_VISIBLE_LIMIT`` самых свежих и
    отправляет их в порядке FIFO. Ошибка рассылки не откатывает посты:
    они уже в БД и останутся в очереди.
    """
    if not posts:
        return
    try:
        await announce_posts(bot, db, settings, posts)
    except Exception:
        logger.exception(
            "Не удалось разослать уведомления о %d новых постах", len(posts)
        )


async def handle_feed_items(
    bot: Bot,
    db: Database,
    settings: Settings,
    items: Sequence[FeedItem],
    *,
    now: datetime | None = None,
    budget: ImportBudget | None = None,
    budgets: Mapping[str, ImportBudget] | None = None,
    limit: int | None = None,
) -> list[Post]:
    """Провести пачку записей через фильтр, ранжирование, квоту и анонс.

    Порядок важен для диска и очереди: сначала отбрасывается явный шум,
    затем записи сортируются по важности, и только для попавших в квоту
    создаётся пост и качается картинка. Так широкий поток новостей не
    забивает очередь и не тратит место на записи, которые всё равно
    были бы отброшены.

    :param budget: общий бюджет первого прохода (тесты и одиночные вызовы).
    :param budgets: бюджет по имени источника — так первый проход после
        установки даёт каждой ленте свою долю мест.
    :param limit: сколько постов создать за проход; по умолчанию
        ``MAX_POSTS_PER_POLL``. Суточный остаток считает вызывающий цикл.
    """
    moment = now or utcnow()
    cap = settings.max_posts_per_poll if limit is None else max(0, int(limit))

    accepted: list[FeedItem] = []
    rejected = 0
    for item in items:
        decision = filter_decision(item.title, item.lead, settings)
        if not decision.accepted:
            rejected += 1
            logger.debug(
                "Фильтр отклонил (%s): %s",
                ", ".join(decision.keywords) or settings.news_filter_mode,
                item.title,
            )
            continue
        accepted.append(item)

    if rejected:
        logger.info("Фильтр: принято %d, отклонено %d", len(accepted), rejected)

    ranked = rank_items(
        accepted, priority_keywords=settings.priority_keywords, now=moment
    )
    available = (
        {source: item_budget.left for source, item_budget in budgets.items()}
        if budgets is not None
        else None
    )
    selected = select_items(ranked, limit=cap, available_by_source=available)

    if len(ranked) > len(selected):
        logger.info(
            "Квота прохода: кандидатов %d, отобрано %d, отложено %d",
            len(ranked),
            len(selected),
            len(ranked) - len(selected),
        )
        for entry in ranked[len(selected) : len(selected) + 5]:
            logger.debug(
                "Квота отбросила (%.1f): %s", entry.score, entry.item.title
            )

    created: list[Post] = []
    for entry in selected:
        item = entry.item
        if entry.priority:
            logger.info(
                "Приоритет (%s): %s", ", ".join(entry.priority), item.title
            )
        item_budget = (
            budgets.get(item.source) if budgets is not None else budget
        )
        post = await process_feed_item(
            db, settings, item, now=moment, budget=item_budget
        )
        if post is not None:
            created.append(post)

    await announce_created(bot, db, settings, created)
    return created


async def handle_feed_item(
    bot: Bot,
    db: Database,
    settings: Settings,
    item: FeedItem,
    *,
    now: datetime | None = None,
    budget: ImportBudget | None = None,
) -> Post | None:
    """Обработать одну запись (обёртка над :func:`handle_feed_items`)."""
    created = await handle_feed_items(
        bot, db, settings, [item], now=now, budget=budget
    )
    return created[0] if created else None


async def handle_collected(
    bot: Bot,
    db: Database,
    settings: Settings,
    items: Sequence[FeedItem],
    *,
    budgets: Mapping[str, ImportBudget] | None = None,
    now: datetime | None = None,
) -> list[Post]:
    """Обработать пачку с учётом суточной квоты.

    Квота считается по постам за последние 24 часа, а не по календарным
    суткам: так после полуночи очередь не получает второй полный лимит
    за один час. Если остаток нулевой, новые записи не создаются — цикл
    пометит их просмотренными после возврата, и в очередь они не вернутся.
    """
    moment = now or utcnow()
    created_last_day = await db.count_created_since(
        moment - timedelta(hours=24)
    )
    remaining = max(0, settings.max_posts_per_day - created_last_day)
    limit = min(settings.max_posts_per_poll, remaining)
    if limit <= 0:
        if items:
            logger.warning(
                "Суточная квота %d постов исчерпана: пропущено %d новых записей",
                settings.max_posts_per_day,
                len(items),
            )
        return []

    logger.debug(
        "Суточная квота: создано %d за 24 ч, осталось %d, лимит прохода %d",
        created_last_day,
        remaining,
        limit,
    )
    return await handle_feed_items(
        bot,
        db,
        settings,
        items,
        now=moment,
        budgets=budgets,
        limit=limit,
    )


# ----------------------------------------------------------------------
# Фоновый цикл опроса и анонсов
# ----------------------------------------------------------------------
async def _sleep_or_stop(timeout_sec: float, stop_event: asyncio.Event) -> bool:
    """Подождать паузу или досрочную остановку. ``True`` — пора выходить."""
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=max(0.0, timeout_sec))
    except asyncio.TimeoutError:
        return False
    return True


async def poll_news_loop(
    bot: Bot,
    db: Database,
    settings: Settings,
    *,
    stop_event: asyncio.Event | None = None,
) -> None:
    """Опрашивать все ленты и анонсировать новости пачкой до остановки.

    Один проход = опрос всех «свободных» источников (параллельно) + одна
    рассылка уведомлений. Пауза между проходами — ``POLL_INTERVAL_MIN_SEC``…
    ``POLL_INTERVAL_MAX_SEC`` со случайным сдвигом.

    ``Retry-After`` (429) ставит на паузу **только провинившийся источник**:
    остальные продолжают работать, а общая пауза не растягивается на час
    из-за одной ленты. Сетевые сбои не останавливают цикл.
    """
    stop = stop_event if stop_event is not None else asyncio.Event()
    # key источника → момент (loop.time), раньше которого его не опрашиваем.
    snoozed_until: dict[str, float] = {}
    loop = asyncio.get_running_loop()

    enabled = [source for source in SOURCES if source.enabled]
    if not enabled:
        logger.warning("Нет включённых RSS-источников — опрос не запущен.")
        return
    # Первый разбор каждой ленты — это её история, а не новости. Берём
    # не больше видимой очереди, поделив её между источниками, чтобы один
    # сайт не занял все места своими старыми гайдами.
    per_source = max(1, int(settings.queue_visible_limit) // max(1, len(enabled)))
    first_imports: dict[str, ImportBudget] = {
        source.key: ImportBudget(per_source) for source in enabled
    }

    while not stop.is_set():
        moment = loop.time()
        due = [
            source
            for source in enabled
            if snoozed_until.get(source.key, 0.0) <= moment
        ]
        if not due:
            # Все источники попросили подождать — спим до ближайшего.
            wait = min(snoozed_until.values()) - moment
            if await _sleep_or_stop(wait, stop):
                break
            continue

        collected: list[FeedItem] = []
        keys_by_name = {source.name: source.key for source in due}

        async def on_item(item: FeedItem) -> None:
            # Собираем, а не создаём сразу: решение о квоте принимается
            # после того, как видны все записи прохода.
            collected.append(item)

        try:
            outcomes: list[PollOutcome] = await poll_all_sources(
                db,
                settings,
                sources=due,
                on_item=on_item,
                mark_seen=False,
            )
        except Exception:
            # Ошибка БД или бага в конвейере не должна убивать фоновый цикл.
            logger.exception("Проход опроса RSS завершился ошибкой")
            outcomes = []

        budgets = {
            source.name: first_imports[source.key]
            for source in due
            if source.key in first_imports
        }
        if collected:
            try:
                await handle_collected(
                    bot, db, settings, collected, budgets=budgets or None
                )
            except Exception:
                # Записи не помечаем: следующий проход попробует их снова.
                logger.exception("Обработка пачки новостей завершилась ошибкой")
            else:
                # Помечаем после обработки, в том числе отброшенные квотой:
                # иначе они вернулись бы в следующем проходе и заняли места.
                for item in collected:
                    await db.mark_url_seen(
                        item.url, guid=item.guid, source=item.source
                    )

        for outcome in outcomes:
            key = keys_by_name.get(outcome.source, outcome.source)
            if outcome.retry_after:
                snoozed_until[key] = loop.time() + outcome.retry_after
                logger.warning(
                    "Источник %s попросил паузу %.0f с",
                    outcome.source,
                    outcome.retry_after,
                )
            if outcome.entries:
                # Лента разобрана — её история больше не «первая».
                first_imports.pop(key, None)

        delay = jitter_delay(settings)
        logger.debug("Следующий проход опроса через %.0f с", delay)
        if await _sleep_or_stop(delay, stop):
            break

    logger.info("Опрос RSS остановлен.")


__all__ = [
    "ImportBudget",
    "announce_created",
    "handle_collected",
    "handle_feed_item",
    "handle_feed_items",
    "poll_news_loop",
    "process_feed_item",
]
