from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Locator, Page
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from . import selectors as sel
from .apply.blockers import BLOCKER_RENDER_TIMEOUT_MS, close_stale_contacts_alert
from .browser import HH_BASE_URL, goto_hh, has_login_form
from .config import ResumeConfig, is_resume_url_placeholder
from .selector_groups.resume_list import RESUME_LIST_CARD_LINK_PREFIX
from .selector_groups.resume_page import RESUME_BUMP_RENEWAL_TEXT, RESUME_CARD_LINK_TEMPLATE

logger = logging.getLogger("hhru_bot.bump")

BUMP_TIMEOUT_MS = 10_000
# Короткий таймаут для опционального disabled-hint (#139): элемент — сигнал
# «поднимать рано», он либо отрисуется быстро, либо детерминированно
# отсутствует (кнопка активна). Ждать полный BUMP_TIMEOUT_MS тут не нужно —
# аналогично OPTIONAL_FIELD_TIMEOUT_MS в apply/steps.py.
BUMP_HINT_TIMEOUT_MS = 1_500

# #1189: budget ожидания монтажа модалки контактов перед close-проверкой —
# BLOCKER_RENDER_TIMEOUT_MS из apply/blockers.py: та же гонка монтажа оверлея
# (боевой прогон 2026-09-20: клик на ~5-й секунде опередил монтаж, census-визит
# на 6-й секунде попап уже виден; без бюджета быстрый прогон кликает «впритык»
# до перехвата, #1161) — один источник значения вместо двух одинаковых
# констант (#1231).

# #1188: бюджет ожидания состояния кулдауна на карточке после сбоя клика.
# Если поднятие всё же ушло, SPA перерисовывает карточку (кнопка → hint)
# быстро; полный BUMP_TIMEOUT_MS не нужен — верификатор работает только в
# сбоевом пути и завершается, как только виден любой из двух сигналов.
BUMP_POST_CLICK_STATE_WAIT_MS = 5_000

# Живой факт 2026-09-08 (census /applicant/resumes): кнопка поднятия мигрировала
# со СТРАНИЦЫ резюме на СПИСОК резюме и живёт внутри карточки конкретного резюме
# (div[data-qa='resume'] > a[data-qa='resume-card-link-<id>']). Прежний поток
# открывал /resume/<id> и не находил кнопку вовсе (healthcheck NOT_FOUND).
RESUMES_LIST_URL = f"{HH_BASE_URL}/applicant/resumes"


def _classify_card_timeout(page: Page, card_link: Locator) -> str:
    """Вердикт после таймаута ожидания якоря карточки; ``""`` — карточка нашлась.

    #1076: таймаут ожидания якоря — НЕ доказательство «резюме удалено».
    Список /applicant/resumes рендерится лениво (гидрация React, #858):
    карточка может появиться позже ``BUMP_TIMEOUT_MS``. Доказательство
    отсутствия — отрисованный список (другие карточки есть) БЕЗ нашей
    карточки. Не отрисовавшийся список — состояние страницы не подтверждено:
    даём списку второй бюджет ожидания и повторяем поиск карточки; если и
    тогда пусто — честное «не подтверждено», не «удалено» (uncertain ни в
    какую сторону, ранний выход до действия: acted=False по #163).
    """
    any_card = page.locator(RESUME_LIST_CARD_LINK_PREFIX)
    # Гидрация-гейт (#858, ревью PR #1079): count() — срез DOM, а не
    # видимости: SSR-разметка содержит якоря resume-card-link-* ещё ДО
    # гидрации, при этом якорь НАШЕГО резюме может появиться только после
    # клиентского рендера. Ожидания разделены (nit-ревью PR #1079): таймаут
    # ВИДИМОСТИ списка — состояние страницы не подтверждено независимо от
    # count() (SSR-якоря в DOM ≠ отрисованный список, fail-closed #5);
    # «удалено» — только когда список подтверждённо видим, а повторный
    # поиск карточки в нём таймаутнул.
    try:
        any_card.first.wait_for(state="visible", timeout=BUMP_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        return (
            "список резюме не отрисовался за "
            f"{BUMP_TIMEOUT_MS // 1000} с (гидрация/медленная загрузка) — наличие "
            "резюме не подтверждено; повторите запуск позже"
        )
    except PlaywrightError:
        return "ошибка при поиске карточки резюме в списке — поднятие отменено"
    try:
        card_link.first.wait_for(state="visible", timeout=BUMP_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        return "резюме не найдено в списке /applicant/resumes (удалено или недоступно)"
    except PlaywrightError:
        return "ошибка при поиске карточки резюме в списке — поднятие отменено"
    return ""


@dataclass
class BumpResult:
    resume_id: str
    success: bool
    reason: str = ""
    # #163: реальное действие на hh.ru выполнено (клик по кнопке поднятия).
    # False у всех ранних выходов (плейсхолдер, форма входа, hint «рано»,
    # кнопка не найдена) и у dry-run: на hh.ru не осталось следа, поэтому
    # команда не пишет такие исходы в actions и не ждёт throttle.wait.
    acted: bool = False
    # #176: действие могло выполниться, но результат неизвестен — Playwright
    # бросил исключение во время/сразу после клика (navigation timeout,
    # target closed). fail-closed: acted=True + uncertain=True, чтобы команда
    # гарантированно писала action со статусом 'uncertain' (кулдаун 4ч и
    # дневной лимит его видят) и выдерживала троттл-паузу.
    uncertain: bool = False
    # #1205: отказ «рано поднимать» по СОСТОЯНИЮ КАРТОЧКИ (hint или
    # renewal-текст кулдауна) — не сбой: команда печатает [skip], не считает
    # failed и не валит exit-код, как локальный «Пропуск: рано поднимать».
    skipped: bool = False
    # Только для отказов исполнителя live-канала (#1293).
    overlay_census: list[dict] | None = None


def _renewal_skip_reason(text: str) -> str:
    """Честный skip-вердикт по renewal-тексту карточки (#1205).

    Текст «Поднять в 03:13» — единственный носитель серверного окна hh.ru
    (локальный кулдаун и серверный расходятся, живой факт чека Г #1203:
    локальный истёк, hh.ru своё окно продлил до 03:13). Время показываем
    как есть — сверку делает человек; парсить в дату нечего: окно в тексте
    уже локальное для пользователя.
    """
    window = ""
    match = re.search(r"\d{1,2}:\d{2}", text)
    if match:
        window = f" (серверное окно hh.ru до {match.group(0)})"
    return f"hh.ru: поднимать ещё рано{window} — карточка в кулдауне («{text}»)"


def _post_click_verdict(
    card: Locator, resume_id: str, exc: PlaywrightError, reason_suffix: str = ""
) -> BumpResult | None:
    """Вердикт после исключения Playwright в момент клика поднятия (#1188).

    Тот же паттерн внешнего источника истины, что post-click верификация
    отклика (#207): исключение само по себе ничего не доказывает (клик мог
    уйти, мог быть перехвачен модалкой контактов #1161). Состояние кулдауна
    на карточке — серверное состояние hh.ru:

    - hint «поднимать рано» ИЛИ renewal-текст кулдауна отрисован → поднятие
      засчитано (success); renewal-текст — фактическое кулдаун-состояние
      карточки hh.ru (#1205, census 2026-09-21: hint-элемента в кулдауне нет,
      есть resume-renewal-manual-text «Поднять в HH:MM»);
    - кнопка поднятия активна → hh.ru клик не засчитывал (перехваченный
      клик он не видел, кулдаун не начался) → определённый failed: без
      uncertain и без кулдауна 4ч, съедавшего по действию за прогон;
      ложный failed здесь безопасен — повторный bump hh.ru отклонит
      «рано поднимать» (анти-фрод решает сам).
    - не подтвердился ни один сигнал → состояние страницы не прочитано:
      None → вызывающий код держит прежний fail-closed uncertain (#176).

    ``reason_suffix`` — пометка о закрытой модалке контактов, если она была.
    """

    cooldown_state = card.locator(sel.RESUME_BUMP_DISABLED_HINT).or_(
        card.locator(RESUME_BUMP_RENEWAL_TEXT)
    )
    state = cooldown_state.or_(card.locator(sel.RESUME_BUMP_BUTTON))
    try:
        # Гонка рендера (CLAUDE.md п.4): строгие проверки — только после
        # явного ожидания любого из двух сигналов.
        state.first.wait_for(state="visible", timeout=BUMP_POST_CLICK_STATE_WAIT_MS)
        bumped = (
            card.locator(sel.RESUME_BUMP_DISABLED_HINT).first.is_visible()
            or card.locator(RESUME_BUMP_RENEWAL_TEXT).first.is_visible()
        )
    except PlaywrightError:
        return None
    if bumped:
        return BumpResult(
            resume_id,
            True,
            "success; поднятие подтверждено состоянием карточки после сбоя клика — "
            "кулдаун-состояние отрисовано" + reason_suffix + f" (Playwright: {exc})",
            acted=True,
        )
    return BumpResult(
        resume_id,
        False,
        "клик поднятия упал с исключением; карточка после сбоя подтверждена: кнопка "
        "поднятия активна — hh.ru поднятие не засчитывал" + reason_suffix + f" (Playwright: {exc})",
        acted=True,
    )


def bump_resume(page: Page, resume: ResumeConfig, dry_run: bool) -> BumpResult:
    if is_resume_url_placeholder(resume.resume_url):
        return BumpResult(
            resume.id,
            False,
            "В конфиге указан плейсхолдер resume_url; укажите реальный URL "
            "(получить можно через list-resumes)",
        )
    # Кнопка поднятия живёт на СПИСКЕ резюме (живой факт 2026-09-08, см.
    # RESUMES_LIST_URL выше): карточка резюме резолвится по resume-card-link-<id>,
    # кнопка/hint скоплены внутри неё — на мульти-резюме аккаунта жмём кнопку
    # именно этого резюме, а не первую попавшуюся.
    logger.info("Открываю список резюме: %s", RESUMES_LIST_URL)
    goto_hh(page, RESUMES_LIST_URL)
    if has_login_form(page):
        return BumpResult(
            resume.id,
            False,
            "Сессия недействительна: страница содержит форму входа. Выполните login.",
        )
    # resume_id уже нормализован на уровне ResumeConfig (#1076: query/fragment
    # отрезает config._resume_id_from_url) — единый источник для селекторов,
    # истории и edit-роутов, здесь локального разбора нет.
    card_link = page.locator(RESUME_CARD_LINK_TEMPLATE.format(resume_id=resume.resume_id))
    try:
        card_link.first.wait_for(state="visible", timeout=BUMP_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        # Раньше этот случай ловил banner-чек на странице резюме (#972); на
        # списке недоступное/удалённое резюме — просто отсутствие карточки.
        # #1076: таймаут — два разных состояния (медленная гидрация списка
        # против реального отсутствия), классифицирует _classify_card_timeout.
        # Ранний выход до действия: acted=False (#163), failed/retry.
        reason = _classify_card_timeout(page, card_link)
        if reason:
            return BumpResult(resume.id, False, reason)
    except PlaywrightError:
        # cycle-review #139-паттерн: не-timeout аномалия — fail-closed отказ,
        # а не traceback и не тихий переход к кнопке.
        return BumpResult(
            resume.id, False, "ошибка при поиске карточки резюме в списке — поднятие отменено"
        )
    # ancestor-резолв от того же .first, что и ожидание выше: якорь уникален по
    # resume_id, но единый locator убирает рассинхрон, если шаблон когда-нибудь
    # станет множественным (ревью #1064).
    card = card_link.first.locator("xpath=ancestor::div[@data-qa='resume'][1]")

    # #139: гонка рендера — раньше hint читался сразу через count() > 0, без
    # ожидания. Непрогрузившаяся страница давала 0 совпадений (не
    # «подсказки нет», а «ещё не отрисовалось»), и код шёл жать кнопку поднятия
    # в обход кулдауна hh.ru. Приводим к тому же приёму, что и кнопка ниже:
    # ждём (короткий таймаут — опциональный элемент), ловим PlaywrightTimeoutError
    # как «сигналов кулдауна нет» = легитимное отсутствие.
    # #1205: кулдаун hh.ru рендерится двумя формами — старый hint
    # resume-update-button-disabled и фактический renewal-текст
    # resume-renewal-manual-text «Поднять в HH:MM» (живой census 2026-09-21:
    # в кулдауне кнопки и hint НЕТ, есть только текст). Ждём оба одним or_
    # (короткий таймаут у обоих общий), различаем после.
    cooldown_state = card.locator(sel.RESUME_BUMP_DISABLED_HINT).or_(
        card.locator(RESUME_BUMP_RENEWAL_TEXT)
    )
    try:
        cooldown_state.first.wait_for(state="visible", timeout=BUMP_HINT_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        pass
    except PlaywrightError:
        # cycle-review #139: не-timeout ошибка (strict-mode violation и т.п.) —
        # аномалия, а не легитимное «hint нет». Раньше пробрасывалась наружу
        # необработанным traceback вместо fail-closed BumpResult; steps.py
        # (эталон) в этой же ситуации явно возвращает отказ, а не падает.
        return BumpResult(
            resume.id, False, "ошибка при проверке подсказки кулдауна — поднятие отменено"
        )
    else:
        renewal = card.locator(RESUME_BUMP_RENEWAL_TEXT).first
        if renewal.is_visible():
            return BumpResult(
                resume.id,
                False,
                _renewal_skip_reason(" ".join(renewal.inner_text().split())),
                skipped=True,
            )
        return BumpResult(resume.id, False, "hh.ru сообщает, что поднимать ещё рано", skipped=True)

    bump_button = card.locator(sel.RESUME_BUMP_BUTTON)
    try:
        bump_button.wait_for(timeout=BUMP_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        return BumpResult(resume.id, False, "кнопка поднятия резюме не найдена на странице")

    if dry_run:
        logger.info("[DRY-RUN] Поднял бы резюме '%s' в поиске", resume.id)
        return BumpResult(resume.id, True, "dry-run")

    # #1189: модалка «Контакты в резюме могли устареть» смонтирована при заходе
    # на /applicant/resumes и перехватывает клик поднятия (боевой сбой #1161:
    # 30с hit-target таймаут → acted+uncertain и кулдаун 4ч впустую). Закрываем
    # dismiss-кнопкой «Закрыть» (не мутация профиля) прямо перед кликом —
    # минимальное окно повторного монтажа. render-wait закрывает гонку монтажа
    # (прогон 2026-09-20: на ~5-й секунде попап ещё не виден, клик обгонял
    # его впритык к перехвату). dry-run вышел выше: ноль кликов.
    stale_contacts_closed = close_stale_contacts_alert(
        page, render_wait_ms=BLOCKER_RENDER_TIMEOUT_MS
    )

    # #176: клик по кнопке поднятия — единственное необратимое действие bump.
    # Playwright может бросить исключение уже ПОСЛЕ того, как клик уйдёт на
    # hh.ru (navigation timeout, target closed при редиректе после действия).
    # Проброс исключения наружу рвёт цикл команды ДО record_action/throttle.wait
    # — поднятие на hh.ru произошло, но локальная история об этом не узнала
    # (обход кулдауна 4ч и повторное поднятие). fail-closed в сторону «действие
    # выполнено»: любой PlaywrightError в этой точке = acted+uncertain, запись
    # и пауза гарантированы; ложный «acted» хуже лишь лишней паузой, пропущенный
    # — повторным поднятием для анти-фрода hh.ru.
    try:
        bump_button.click()
    except PlaywrightError as exc:
        logger.warning(
            "Клик поднятия резюме '%s' упал с исключением (%s) — действие могло "
            "уйти на hh.ru, исход считаем неопределённым",
            resume.id,
            exc,
        )
        # #1189: если клик перехватила модалка контактов, исход обязан это
        # называть — бездиагностный uncertain (#1161) повторяется на каждом
        # следующем запуске. Модалку закрываем dismiss-кнопкой, чтобы она не
        # съела и следующий прогон; render-wait — тот же, что на pre-click
        # пути: модалка может монтироваться сразу ПОСЛЕ исключения
        # (cycle-review #1190), мгновенный is_visible её не увидит.
        stale_closed = close_stale_contacts_alert(page, render_wait_ms=BLOCKER_RENDER_TIMEOUT_MS)
        suffix = (
            "; модалка «Контакты в резюме могли устареть» закрыта кликом «Закрыть»"
            if stale_closed
            else ""
        )
        # #1188: пост-клик вердикт по внешнему источнику истины (состояние
        # кулдауна на карточке) — перехваченный клик больше не слепой
        # uncertain; None = состояние не прочитано, fail-closed #176 ниже.
        verdict = _post_click_verdict(card, resume.id, exc, suffix)
        if verdict is not None:
            return verdict
        if stale_closed:
            return BumpResult(
                resume.id,
                False,
                "в момент сбоя была видима модалка «Контакты в резюме могли "
                "устареть» (закрыта кликом «Закрыть»); состояние кулдауна на "
                f"карточке не подтвердилось, исход неопределён (Playwright: {exc})",
                acted=True,
                uncertain=True,
            )
        return BumpResult(
            resume.id,
            False,
            f"клик поднятия выполнен, исход неопределён (Playwright: {exc})",
            acted=True,
            uncertain=True,
        )
    logger.info("Резюме '%s' поднято в поиске", resume.id)
    # #1189: срабатывание попапа не должно остаться невидимым — пометка в
    # reason успеха (как _relocation_confirmed_suffix у apply).
    reason = "success"
    if stale_contacts_closed:
        reason += "; модалка контактов закрыта кликом «Закрыть» (#1189)"
    return BumpResult(resume.id, True, reason, acted=True)
