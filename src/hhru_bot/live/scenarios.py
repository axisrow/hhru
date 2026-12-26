"""Сценарии этапа 2 поверх live-канала (#1161/#1162, эпик #588).

Сценарий — это ПОСЛЕДОВАТЕЛЬНОСТЬ примитивов исполнителя S2 (#1160: клик,
чтение DOM-состояния, ожидание условия, запись текста), а не новая семантика
результата. Вся боевая семантика (кулдаун/лимиты/dry-run/статусы history у
bump; дедуп/лимиты/история/анкеты у apply) живёт в командах и боевых модулях —
здесь только маппинг «шаг боевого пути -> вызов примитива канала».

Модуль импортируется без playwright и без пакета ``hhru_bot.live``-транспорта
(#1159, в полёте): сервер импортируется лениво в :meth:`LiveChannel.start`, а
сценарная функция принимает channel-like объект (unit-тесты гоняют её с
FakeChannel на голом main). При расхождении имён действий S2 правится только
таблица ``ACTION_*`` ниже и тест-стражи рядом (test_bump_live/test_apply_live).
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

# Якоря и классификация известных модалок — данные реестра (#1229); решение
# по census принимает единая точка resolve_overlay_action (#1230), сценарные
# точки исполняют её вердикты. Fail-closed: записи нет — прежнее поведение,
# unknown — отказ + census.
from .modal_registry import (
    ACTION_CONTINUE,
    ACTION_DISMISS,
    ACTION_SKIP,
    ACTION_UNKNOWN,
    GEO_REGION_MODAL,
    MODAL_REGISTRY,
    RELOCATION_MODAL,
    VISIBILITY_MODAL,
    ModalRecord,
    match_census_text,
)
from .overlay_settle import wait_overlay_settled

# --- Маппинг сценария на действия канала (единая точка контракта S2). ------
# Имена = ACTION_ALLOWLIST extensions/hhru-live (content.js): check_element и
# get_page_state — этап 1 (#930), click_element/wait_element — исполнитель #1160,
# fill_element — текстовый примитив S4 (#1162: заполнение письма). Расхождение
# имён правится таблицей и тест-стражами рядом (test_bump_live /
# test_apply_live), одним коммитом.
ACTION_GET_STATE = "get_page_state"
ACTION_CHECK = "check_element"
ACTION_CLICK = "click_element"
ACTION_WAIT = "wait_element"
ACTION_FILL = "fill_element"
ACTION_LIST_OVERLAYS = "list_overlays"
ACTION_DISMISS_OVERLAY = "dismiss_overlay"

# Состояния для wait: элемент появился/исчез в бюджете ожидания.
WAIT_STATE_VISIBLE = "visible"
WAIT_STATE_HIDDEN = "hidden"

# Транспортные коды, при которых команда УЖЕ ушла в браузер, но исход
# неизвестен (коды protocol.py #1159). Ошибка после форварда с таким кодом —
# честное «действие могло выполниться»; всё остальное (нет клиента, отказ
# policy-ядра расширения, элемент не найден) — клик НЕ произошёл.
# response_lost (#1181): background.js доставил команду во вкладку, но ответ
# потерян («message port closed before a response») — executor мог кликнуть,
# а страница уйти в навигацию посреди ожидания; content_script_unreachable —
# по умолчанию команда НЕ доставлена («Receiving end does not exist»), клика
# не было. ОДНО исключение (#1224): на клике КНОПКИ ОТКЛИКА тот же код даёт
# навигирующий клик — hh.ru не перехватил JS (редкий shape полной формы),
# синхронный <a href> убивает контент-скрипт вместе с ответом. Там факт
# решает перечитка вкладки (_tab_on_response_form), а не этот набор.
FORWARD_UNKNOWN_CODES = frozenset(
    {"timeout", "client_disconnected", "bad_response", "unexpected_message", "response_lost"}
)

# Позитивный маркер успеха (#1161): после реального поднятия hh.ru убирает
# кнопку и показывает disabled-хинт «поднимать рано» (тот же элемент, что
# читает боевой bump.py ДО клика). Бюджет шире боевого BUMP_TIMEOUT_MS:
# ре-рендер списка идёт через сеть и гидрацию React.
MARKER_TIMEOUT_MS = 15_000
# Второй позитивный маркер: кнопка исчезла из карточки, а хинт не появился
# (например, исчерпан дневной лимит hh.ru). Короткий добивочный бюджет.
MARKER_GONE_TIMEOUT_MS = 3_000

# Скоуп кнопки/hint своей карточкой — боевой bump ищет кнопку ВНУТРИ карточки
# резюме (card.locator(...)), на мульти-резюме аккаунта плоский селектор кнопки
# матчил бы чужую карточку. :has() — нативный CSS Chrome; если матчер S2 его
# не примет, клик честно откажется (PrimitiveError, не наш клик), не промахнётся.
RESUME_CARD_SCOPE_TEMPLATE = "[data-qa='resume']:has(a[data-qa='resume-card-link-{resume_id}'])"


# --- Единая точка решения overlay-policy (#1230). ---------------------------
# Вердикты: skip/dismiss/continue переиспользуют константы действий реестра
# (#1229), refuse — честный отказ fail-closed (у записи нет разрешённого
# действия).
VERDICT_REFUSE = "refuse"


@dataclass(frozen=True)
class OverlayVerdict:
    """Вердикт resolve_overlay_action: действие + запись реестра и census-узел,
    на которых оно решено (у continue оба None — действий нет)."""

    action: str
    record: ModalRecord | None = None
    overlay: dict | None = None


def _match_registry(text: str, registry: tuple[ModalRecord, ...]) -> ModalRecord | None:
    """Запись по подстроке census-текста в переданном реестре (тот же приём
    подстроки, что match_census_text; реестр выбирает вызывающий, #1230)."""
    for record in registry:
        if record.text_marker and record.text_marker in text:
            return record
    return None


def _dismissable(overlay: dict) -> bool:
    """Гейт dismiss'а (#1218, боевой census 2026-09-23): только safe-overlay
    с close-контролами; ambiguous-узел и узел без кнопки не закрываются."""
    return overlay.get("disposition") == "safe" and bool(overlay.get("closeControls"))


def resolve_overlay_action(
    census: list[dict] | None,
    registry: tuple[ModalRecord, ...] = MODAL_REGISTRY,
) -> OverlayVerdict:
    """Единая точка решения policy поверх реестра (#1230): census -> вердикт.

    Порядок правил — по убыванию честности, деградации вердиктов нет:

    1. refuse — запись с действием unknown на узле type=="modal" (гейт типа —
       ревью PR #1233: тост с маркером модалки не отказывает apply, прецедент
       #998). Доминирует над вторым проходом: refuse-worthy оверлей не
       маскируется соседним dismissable.
    2. dismiss — запись skip/dismiss-действия на dismissable узле: сценарий
       закроет safe-overlay и перепроверит свой якорь (у видимости — warning
       data-qa, #1218). Владелец dismiss'а — запись с минимальным priority
       (равные — первый в census): совместный census [stale_contacts,
       видимость] закрывает видимость (10 < 20), чей warning перечитывает
       потребитель, а не чужую модалку (ревью PR #1239). skip-запись без
       dismissable узла во всём census — терминальный skip (#1216);
       dismiss-запись без гейта вердикта не даёт.
    3. continue — незнакомый overlay (записи нет — действия нет, #1229),
       пустой census или битая запись (не-dict пропускается, прецедент ревью
       PR #1233). Клик-семантика остаётся исполнителю: allowApply (#1221) и
       верхний matching-предок (#1215) в CLI не дублируются — функция только
       интерпретирует census, кликов не решает.
    """
    overlays = [overlay for overlay in census or [] if isinstance(overlay, dict)]
    for overlay in overlays:
        record = _match_registry(str(overlay.get("text") or ""), registry)
        if (
            record is not None
            and record.action == ACTION_UNKNOWN
            and overlay.get("type") == "modal"
        ):
            return OverlayVerdict(VERDICT_REFUSE, record, overlay)
    skip_fallback: OverlayVerdict | None = None
    dismiss_best: OverlayVerdict | None = None
    best_priority = 0
    for overlay in overlays:
        record = _match_registry(str(overlay.get("text") or ""), registry)
        if record is None or record.action in (ACTION_UNKNOWN, ACTION_CONTINUE):
            continue
        if _dismissable(overlay):
            # Владелец dismiss'а — запись с меньшим priority (равные — первый
            # в census), а не первый узел census: чужая dismissable модалка
            # не должна съедать попытку блокируемой записи.
            if dismiss_best is None or record.priority < best_priority:
                dismiss_best = OverlayVerdict(ACTION_DISMISS, record, overlay)
                best_priority = record.priority
        elif record.action == ACTION_SKIP and skip_fallback is None:
            skip_fallback = OverlayVerdict(ACTION_SKIP, record, overlay)
    return dismiss_best or skip_fallback or OverlayVerdict(ACTION_CONTINUE)


def _is_hh_ru_host(netloc: str) -> bool:
    """Строгий гейт хоста вкладки: ровно hh.ru или его поддомен.

    endswith("hh.ru") пропускал бы произвольные хосты вида evil-hh.ru —
    гейт читает и кликает в этой вкладке, строгость стоит столько же.
    """
    return netloc == "hh.ru" or netloc.endswith(".hh.ru")


# --- Бюджеты сценария apply (#1162). Верхняя граница — response_timeout ---
# сервера #1159 (30 с): каждый wait-бюджет умещается в ответ канала целиком.
FORM_WAIT_TIMEOUT_MS = 15_000  # модалка отклика после клика по кнопке (гонка монтажа)
PAGE_FORM_WAIT_TIMEOUT_MS = 10_000  # второй shape: textarea полной страницы
PANEL_WAIT_TIMEOUT_MS = 5_000  # панель выбора резюме открылась/закрылась
# Закрытие панели пикера — кликом по КОНТЕЙНЕРУ тоггла, не по внутреннему
# узлу [data-qa='resume-title']. Боевой путь закрывает панель кликом по
# предку role=button (apply_form.APPLY_RESUME_TOGGLE, steps.py:956 — текстовый
# узел вложен в Magritte-контейнер, «этим предком и закрывать»), но его
# Playwright-цепочка `>> xpath=ancestor::…` исполнителю невалидна (executor.js
# resolver — plain CSS). Бой 2026-10-09 (вак. 137661057, #1249): синтетический
# .click() по внутреннему узлу панель ОТКРЫЛ, повторный НЕ закрыл — кликабельный
# контейнер карточки без своего data-qa (дамп probe_136244658_form.html:
# div[role=button].magritte-card с resume-title внутри). `:has()` выбирает
# ровно карточку с resume-title (Chrome 105+, live-канал на свежем chromium);
# мульти-матч исполнитель откажет ambiguous_target — fail-closed, не «кликнем
# первый молча».
RESUME_TOGGLE_CARD_SELECTOR = "div[role='button']:has([data-qa='resume-title'])"
LETTER_WAIT_TIMEOUT_MS = 5_000  # textarea после клика по letter-toggle
SUBMIT_WAIT_TIMEOUT_MS = 20_000  # success-маркеры после submit-клика
# Перечитка вкладки после навигирующего клика кнопки (#1224): инъекция
# контент-скрипта новой страницы отстаёт от коммита навигации, первый вызов
# отвечает content_script_unreachable. Бюджет — рендер формы; задержка — шаг
# ретрая. Не путать с wait_*_TIMEOUT_MS: это сценарные паузы, не бюджеты
# ожидания ответа канала.
TAB_RECHECK_BUDGET_S = 10.0
TAB_RECHECK_DELAY_S = 1.0
# Маркер shape «модалка» (надёжный маркер — id формы, не letter-toggle, #1006).
APPLY_MODAL_FORM = "form#RESPONSE_MODAL_FORM_ID"
# Якоря известных модалок (видимость #1218, гео-диалог #1226, контакты #1189)
# живут данными в modal_registry (#1229) — не константами сценария.


class ApplyLiveResult:
    """Исход apply_via_live — структурно совместим с ApplyProgress.finish() и
    action_status() (success/uncertain/acted/skipped/skip_reason), как
    BumpResult у боевого bump. question_texts — census-тексты вопросов анкеты
    для очереди обучения (#482); их пишет команда, не сценарий.
    overlay_census — полный снимок list_overlays отказного вердикта (#1228):
    None — census недоступен (мёртвый канал, best-effort)."""

    def __init__(
        self,
        resume_id: str,
        vacancy_id: str,
        success: bool,
        reason: str,
        *,
        acted: bool = False,
        uncertain: bool = False,
        skipped: bool = False,
        skip_reason: str = "",
        question_texts: list[str] | None = None,
        overlay_census: list[dict] | None = None,
    ) -> None:
        self.resume_id = resume_id
        self.vacancy_id = vacancy_id
        self.success = success
        self.reason = reason
        self.acted = acted
        self.uncertain = uncertain
        self.skipped = skipped
        self.skip_reason = skip_reason
        self.question_texts = question_texts or []
        self.overlay_census = overlay_census


def apply_via_live(
    channel,
    resume,
    vacancy,
    letter: str,
    dry_run: bool,
    *,
    verify=None,
    before_submit=None,
    require_resume_select: bool = True,
    allow_relocation: bool = False,
):
    """Отклик на вакансию через живую вкладку (#1162): зеркало боевого пути.

    Каждый шаг pipeline.py (#207/#1099/#176) превращён в примитив канала,
    вердикты те же. Анкеты не отвечаются (вопросы — в очередь, вакансия skip).
    Попап подтверждения переезда (#1251, симметрия CLI-пути #1135):
    ``allow_relocation and not dry_run`` → клик relocation-warning-confirm
    (мутация профиля, гейтится конфигом — решение владельца #1132) и форме
    даётся второй бюджет ожидания; без флага — честный skip с census
    (RELOCATION_NOT_ALLOWED), финализируемый внешней сверкой #207, как
    post_navigation-блокер CLI-пути. ``verify`` — внешний источник серой зоны
    #207: found → success, not_found → вердикт сайта, не прочитан →
    uncertain+acted; отказ канала при submit — uncertain+acted (#176).
    Dry-run останавливается ДО клика по кнопке отклика: one-click shape через
    канал недоказуем (stop-before-click fail-closed, #1099).
    """
    from ..browser import LOGIN_FORM
    from ..config import is_resume_url_placeholder
    from ..history import SKIP_REASONS
    from ..selector_groups.apply_form import (
        APPLY_COVER_LETTER_TEXTAREA,
        APPLY_COVER_LETTER_TEXTAREA_FORM,
        APPLY_COVER_LETTER_TOGGLE,
        APPLY_COVER_LETTER_TOGGLE_POPUP,
        APPLY_QUESTION_BODY,
        APPLY_QUESTION_TEXT,
        APPLY_RESUME_DROPDOWN,
        APPLY_RESUME_OPTION,
        APPLY_RESUME_SELECT,
        APPLY_SUBMIT_BUTTON,
    )
    from ..selector_groups.vacancy_page import (
        VACANCY_ALREADY_RESPONDED_AGAIN,
        VACANCY_ALREADY_RESPONDED_CHAT,
        VACANCY_APPLY_BUTTON,
        VACANCY_RELOCATION_CONFIRM,
    )

    resume_id = resume.resume_id
    vacancy_id = vacancy.vacancy_id

    # Только терминальная ошибка: после успешного восстановления шага
    # его снимок не должен попадать в отказ следующего шага.
    refusal: BaseException | None = None

    def _result(
        success: bool,
        reason: str,
        *,
        acted: bool = False,
        uncertain: bool = False,
        skipped: bool = False,
        skip_reason: str = "",
        question_texts: list[str] | None = None,
    ) -> ApplyLiveResult:
        # Единая точка сборки отказного вердикта (#1228): каждый fail/uncertain
        # несёт полный census list_overlays в payload (overlay_census) и в
        # CLI-вывод (суффикс reason) — достройка в отдельных обработчиках
        # (#1220/#1221) перенесена сюда. Skips — не отказные: у них свой
        # честный skip_reason.
        census = None
        if not success and not skipped:
            if isinstance(refusal, (PrimitiveError, ChannelError)) and refusal.census_reported:
                census = refusal.overlay_census
            else:
                census = _overlays_best_effort()
            reason += _overlay_census_suffix(census)
        return ApplyLiveResult(
            resume_id,
            vacancy_id,
            success,
            reason,
            acted=acted,
            uncertain=uncertain,
            skipped=skipped,
            skip_reason=skip_reason,
            question_texts=question_texts,
            overlay_census=census,
        )

    # Позитивные success-маркеры submit (#7): только структурные data-qa;
    # vacancy-response-link-top (кнопка отклика позади модалки) и legacy
    # селекторы не идут — ложный positive дал бы выдуманный success.
    success_markers = (
        "[data-qa='vacancy-response-sent-message']",
        "[data-qa='vacancy-response-success']",
        "[data-qa='responded-success-attach-cover-letter']",
    )
    textarea_selector = f"{APPLY_COVER_LETTER_TEXTAREA}, {APPLY_COVER_LETTER_TEXTAREA_FORM}"
    already_selector = f"{VACANCY_ALREADY_RESPONDED_AGAIN}, {VACANCY_ALREADY_RESPONDED_CHAT}"

    def _wait(selector: str, state: str, timeout_ms: int) -> bool:
        try:
            return channel.wait(selector, state, timeout_ms)
        except (ChannelError, PrimitiveError) as exc:
            raise _ScenarioInterrupted(f"канал/исполнитель: {exc}") from exc

    def _click(selector: str, wait_for: dict) -> bool:
        try:
            return channel.click_wait_met(selector, wait_for, allow_apply=True)
        except PrimitiveError as exc:
            if exc.forwarded:
                raise _ScenarioInterrupted(f"клик отправлен, исход неопределён ({exc})") from exc
            raise _RefusedBeforeAction(f"{exc}") from exc
        except ChannelError as exc:
            raise _ScenarioInterrupted(f"канал: {exc}") from exc

    def _click_relocation_confirm(wait_for: dict) -> tuple[bool, bool]:
        """Клик confirm попапа переезда; возвращает (clicked, met).

        Отличается от _click тем, что НЕ сливает факты: пометка мутации #1135
        вешается по ДОСТАВЛЕННОМУ клику (CLI-зеркало: on_relocation_confirmed
        сразу после _close_specific, до проверок формы), пост-wait формы —
        отдельный факт: форма после подтверждения может не отрисоваться,
        срабатывание попапа обязано остаться видимым в reason любого исхода.
        """
        try:
            result = channel.click(VACANCY_RELOCATION_CONFIRM, wait_for=wait_for, allow_apply=True)
        except PrimitiveError as exc:
            if exc.forwarded:
                raise _ScenarioInterrupted(f"клик отправлен, исход неопределён ({exc})") from exc
            raise _RefusedBeforeAction(f"{exc}") from exc
        except ChannelError as exc:
            raise _ScenarioInterrupted(f"канал: {exc}") from exc
        return bool(result.get("clicked")), bool((result.get("wait") or {}).get("met"))

    def _read(selector: str) -> dict:
        try:
            return channel.check(selector)
        except PrimitiveError as exc:
            # Не-forwarded отказ (цель/policy) — действия не было; в серой
            # зоне он не должен стоить acted+uncertain, как _click.
            if exc.forwarded:
                raise _ScenarioInterrupted(f"чтение не выполнено ({exc})") from exc
            raise _RefusedBeforeAction(str(exc)) from exc
        except ChannelError as exc:
            raise _ScenarioInterrupted(f"канал: {exc}") from exc

    def _fill(selector: str, text: str) -> dict:
        try:
            return channel.fill(selector, text)
        except PrimitiveError as exc:
            # Та же классификация: отказ записи (ambiguous/policy) — мутации
            # hh.ru не было, fail-closed решает вердикт сайта, не uncertain.
            if exc.forwarded:
                raise _ScenarioInterrupted(f"запись письма не выполнена ({exc})") from exc
            raise _RefusedBeforeAction(str(exc)) from exc
        except ChannelError as exc:
            raise _ScenarioInterrupted(f"канал: {exc}") from exc

    def _visibility_skip_if_warned():
        """Skip, если на форме висит warning скрытого резюме (#1214).

        Определяется РЯДОМ С ОБЁРТКАМИ примитивов, а не в секции формы:
        policy_refused внутри модалки видимости приходит из шагов, которые
        исполняются до секции формы (боевой случай 2026-09-23 — отказ клика
        в модалке до Lines-пикера), и обработчики отказов зовут этот хелпер
        из любой точки сценария. Warning — ОБЪЯСНЕНИЕ неудавшегося выбора
        резюме, не терминальный признак (ревью PR #1215; зеркало
        apply/steps.py); терминален только провал выбора. Закрывать ли
        overlay перед вердиктом — решает общий механизм (#1230):
        resolve_overlay_action вернёт dismiss для safe-узла (#1218) или
        терминальный skip (#1216); data-qa-якорь — запись VISIBILITY_MODAL
        реестра (#1229), из живых дампов probe testing 2026-09-09.
        """
        warning_selector = f"[data-qa='{VISIBILITY_MODAL.data_qa}']"
        warning = _read(warning_selector)
        if not (warning.get("found") or warning.get("visible")):
            return None
        # Вердикт dismiss — одна попытка; warning исчез → штатный флоу
        # продолжается (пикер выберет публичное резюме), остался →
        # честный skip ниже.
        if _dismiss_once_per_policy():
            warning = _read(warning_selector)
            if not (warning.get("found") or warning.get("visible")):
                return None
        detail = str(warning.get("text") or "").strip()
        suffix = f": {detail[:120]}" if detail else ""
        return _result(
            False,
            f"{VISIBILITY_MODAL.reason}{suffix}",
            skipped=True,
            skip_reason=VISIBILITY_MODAL.skip_reason,
        )

    def _overlays_best_effort() -> list[dict] | None:
        """Census оверлеев best-effort; None — census недоступен (ревью PR #1233).

        Единый скан всех потребителей list_overlays. Широкий лов оставлен
        НАМЕРЕННО: channel-like фейки команд не реализуют list_overlays, их
        AttributeError проглатывается (census у командных прогонов нет); битая
        запись payload (не-dict, расширение несовпадающей версии) нормализуется —
        иначе AttributeError из цикла скана выбрасывался бы из apply_via_live
        вопреки контракту «любой сбой — прежний вердикт». None (сбой) и []
        (подтверждённо пусто) различаются: census-суффикс к отказу печатает
        «нет» только для второго, мёртвый канал остаётся немым.
        """
        try:
            overlays = channel.list_overlays()
        except Exception:  # noqa: BLE001 — census best-effort, вердикт прежний
            return None
        return [overlay for overlay in overlays or [] if isinstance(overlay, dict)]

    def _settled_overlays() -> list[dict] | None:
        """Устойчивый снимок оверлеев для вердиктных точек (#1231).

        Модалки монтируются в окне 1.5-8 с (relocation-класс #1135):
        одиночный снимок может быть домонтировочным, и вердикт по нему —
        вердикт по устаревшему DOM. Читает через лямбду: доступ к
        несуществующему list_overlays у старых channel-like фейков поднимается
        ВНУТРИ ридера и глотается best-effort ловом wait_overlay_settled —
        None, гейт ведёт себя как сегодня. Диагностический census-суффикс
        отказов (#1228) остаётся одиночным `_overlays_best_effort`: вердикт
        к моменту суффикса уже принят, замедлять его стабилизацией не нужно.
        """
        return wait_overlay_settled(lambda: channel.list_overlays())

    def _overlay_line(overlay: dict, text_limit: int) -> str:
        """Единый формат census-строки: id type/disposition close=N: текст.

        Известная модалка (#1229) помечается суффиксом [name->action] —
        матчинг реестра при отказах называет оператору запись каталога и её
        действие; незнакомый overlay остаётся без пометки.
        """
        text = str(overlay.get("text") or "").strip()
        line = (
            f"{overlay.get('id')} {overlay.get('type')}/{overlay.get('disposition')} "
            f"close={overlay.get('closeControls')}: {text[:text_limit]}"
        )
        record = match_census_text(text)
        if record is not None:
            line += f" [{record.name}->{record.action}]"
        return line

    def _dismiss_once_per_policy() -> bool:
        """Одна попытка закрыть оверлей по dismiss-вердикту общего механизма.

        Решение (матч реестра + гейты safe/closeControls, #1218) принял
        resolve_overlay_action (#1230); здесь только исполнение его
        dismiss-вердикта. Жёсткий гейт всё равно у исполнителя: он
        re-классифицирует overlay в момент клика и кликает только
        close-контрол — переключатель видимости (мутация профиля) не
        нажимается ни этим сценарием, ни каналом.

        True — попытка dismiss'а СОСТОЯЛАСЬ: вызывающий код перечитывает
        warning и решает (исчез → флоу продолжается, остался → честный
        skip #1216). Отказ самого dismiss_overlay — тоже сделанная
        попытка: response_lost (#176-семантика) означает, что close-клик
        мог уйти и модалка могла закрыться — решает перечитка warning'а
        (read-only check бесплатен), а не классификация отказа (ревью
        #1219); refused-отказы (overlay_not_found/not_safe/no_close_
        control) проходят тот же путь безвредно — warning остался бы.
        False — вердикт не dismiss (skip/refuse/continue) или census не
        читается: попытки нет, skip #1216 без изменений; повторных
        попыток нет.

        Определён РЯДОМ С _visibility_skip_if_warned ДО try: probe зовётся
        из обработчика отказов, достижимого до секции формы, — def внутри
        try давал бы NameError мимо best-effort except (ревью PR #1216,
        round 2).
        """
        verdict = resolve_overlay_action(_overlays_best_effort())
        if verdict.action != ACTION_DISMISS or verdict.overlay is None:
            return False
        try:
            channel.dismiss_overlay(str(verdict.overlay.get("id")))
        except (ChannelError, PrimitiveError):
            pass  # попытка сделана: решит перечитка warning'а, не классификация отказа
        return True

    def _grey_zone(reason: str, *, acted: bool, uncertain: bool, skip_reason: str | None = None):
        """Финализация fail-исхода ПОСЛЕ клика по кнопке отклика (#207).

        found → success; not_found → вердикт сайта (uncertain снимается —
        список подтверждённо прочитан, отклик не ушёл); не прочитан/упал →
        uncertain+acted (#176). Словарь вердиктов боевого
        _finalize_post_click_failure, ничего не расширяем. ``skip_reason`` —
        терминальный skip вместо fail на ветке not_found (попап переезда
        #1251: вакансия детерминированно блокирована для аккаунта — зеркало
        skip-вердикта post_navigation-блокера CLI-пути, _finalize_blocker);
        без верификатора CLI-путь отдаёт skip-вердикт блокера напрямую.
        """
        if verify is None:
            if skip_reason is not None:
                return _result(False, reason, skipped=True, skip_reason=skip_reason)
            return _result(False, reason, acted=acted, uncertain=uncertain)
        try:
            verdict = verify(vacancy_id, resume_id)
        except Exception as exc:  # noqa: BLE001 — сбой проверки = «не проверили»
            return _result(
                False,
                f"{reason}; внешняя проверка упала ({exc}) — исход неопределён",
                acted=True,
                uncertain=True,
            )
        if getattr(verdict, "found", False):
            # Инвариант #1135 «мутация профиля видима в actions.reason» — на
            # ОБЕХ success-точках, как CLI-зеркало (_finalize_blocker и
            # _finalize_post_click_failure): found-реконсиляция после
            # кликнутого confirm без пометки сделала бы срабатывание
            # невидимым в статистике/аудите.
            return _result(
                True,
                f"внешняя сверка подтвердила отклик в /applicant/negotiations ({verdict.detail})"
                + ("; попап переезда подтверждён кликом (#1135)" if relocation_confirmed else ""),
                acted=True,
            )
        if getattr(verdict, "indeterminate", False):
            return _result(
                False,
                f"{reason}; внешняя проверка недоступна ({verdict.detail}) — исход неопределён",
                acted=True,
                uncertain=True,
            )
        if skip_reason is not None:
            return _result(
                False,
                f"{reason}; внешняя проверка: отклика в /applicant/negotiations нет",
                skipped=True,
                skip_reason=skip_reason,
            )
        return _result(
            False,
            f"{reason}; внешняя проверка: отклика в /applicant/negotiations нет",
            acted=acted,
            uncertain=False,
        )

    def _overlay_census_suffix(overlays: list[dict] | None) -> str:
        """Census оверлеев к отказу исполнителя (#1220, DX по образцу #1214).

        policy_refused называет только ВЕРХНИЙ overlay клика; соседние
        остаются неназванными, а состояние «пассивно невоспроизводимо» —
        модалка к моменту census уже закрыта. Отказ — «действия не было»,
        вкладка жива: list_overlays рядом с вердиктом дёшев и называет
        каждый overlay (id/type/disposition/closeControls/текст). Сборка
        перенесена в единую точку _result (#1228): инвариант каждого
        отказного вердикта, а не достройка отдельных обработчиков.
        Best-effort: None (мёртвый канал) — пустой суффикс, вердикт прежний.
        """
        if overlays is None:
            return ""
        census = [_overlay_line(overlay, 60) for overlay in overlays]
        if not census:
            return "; оверлеи: нет"
        shown = census[:12]
        extra = f" | +ещё {len(census) - len(shown)}" if len(census) > len(shown) else ""
        return "; оверлеи: " + " | ".join(shown) + extra

    def _geo_dialog_detail(overlays: list[dict] | None) -> str:
        """Census-строка гео-диалога региона, '' если его нет (#1226).

        Вердикт принял resolve_overlay_action (#1230): refuse записи
        GEO_REGION_MODAL (действие unknown — код диалог не закрывает и не
        отвечает, кнопки не подтверждены живым DOM) с гейтом type == "modal"
        из ревью PR #1233 — тост с «Ваш регион» отказывать apply не может
        (прецедент #998). Здесь только имя блокера для reason. Снимок
        передаёт вызывающий: вердиктные точки дают УСТОЙЧИВЫЙ census
        (#1231) — модалка, смонтировавшаяся после первого чтения, видна
        во втором проходе; None (канал/таймаут) — '' , прежнее поведение.
        """
        verdict = resolve_overlay_action(overlays)
        if verdict.action == VERDICT_REFUSE and verdict.record is GEO_REGION_MODAL:
            # refuse-вердикт всегда несёт узел; пустая защита — хелпер только
            # называет блокер, аномалия не должна ронять сценарий.
            if verdict.overlay is not None:
                return _overlay_line(verdict.overlay, 200)
        return ""

    def _relocation_detail(overlays: list[dict] | None) -> str:
        """Census-строка попапа подтверждения переезда, '' если его нет (#1251).

        Тот же механизм refuse-вердикта (#1230), что у гео-диалога: запись
        RELOCATION_MODAL — действие unknown (реестр мутацию confirm не
        авторизует никогда), гейт type == "modal" отсекает тосты (#998).
        Здесь только имя блокера для reason; решение — клик confirm при
        ``allow_relocation`` или честный skip — принимает секция формы по
        семантике CLI-пути (apply/blockers.handle_post_click_blockers).
        """
        verdict = resolve_overlay_action(overlays)
        if verdict.action == VERDICT_REFUSE and verdict.record is RELOCATION_MODAL:
            if verdict.overlay is not None:
                return _overlay_line(verdict.overlay, 200)
        return ""

    def _tab_on_response_form() -> bool:
        """Вкладка уже на полной форме /applicant/vacancy_response? (факт URL)

        #1224: content_script_unreachable на клике кнопки отклика не доказывает
        «клика не было» — навигация полной формы убивает контент-скрипт вместе
        с ответом команды. Разрешает только вкладка: ушла на форму ЭТОЙ
        вакансии (hh.ru-хост + vacancyId в query, см. ниже) — клик был;
        мёртвый канал или канонический URL — False, решает прежний
        отказ (fail-closed: нет факта URL — нет продолжения).

        Бой 2026-09-25 23:40 (та же вакансия, уже с фикс-веткой): первый
        перечитке-вызов упал тем же content_script_unreachable — старый
        контекст умер, контент-скрипт новой страницы ещё не инжектирован,
        а навигация доехала секунду позже. Поэтому перечитка — с бюджетом и
        ретраями: вкладка обязана ОТВЕТИТЬ, прежде чем верить «навигации не
        было»; вкладка, не ответившая за бюджет (мёртвый канал), — False.
        """
        deadline = time.monotonic() + TAB_RECHECK_BUDGET_S
        while True:
            try:
                url = str(channel.get_state().get("url", ""))
            except (ChannelError, PrimitiveError):
                if time.monotonic() >= deadline:
                    return False
                time.sleep(TAB_RECHECK_DELAY_S)
                continue
            parts = urlsplit(url)
            if parts.path.rstrip("/") != "/applicant/vacancy_response" or not _is_hh_ru_host(
                parts.netloc
            ):
                return False
            # Форма обязана быть формой ЭТОЙ вакансии (ревью PR #1225, P1):
            # relayToTab посылает команду в ЛЮБУЮ активную hh.ru-вкладку
            # (background.js:109-121, tabId-привязки в протоколе нет), поэтому
            # перечитка может прочитать чужую вкладку, уже стоящую на форме
            # другого отклика — без сверки vacancyId поток продолжился бы
            # (пикер → письмо → submit) и отправил отклик не туда.
            return parse_qs(parts.query).get("vacancyId") == [vacancy_id]

    # Плейсхолдер resume_url — проверка ПОСЛЕ всех вложенных def (ревью PR
    # #1237): _result зовёт census-хелперы _overlays_best_effort и
    # _overlay_census_suffix, а тело apply_via_live исполняется линейно —
    # вызов _result выше их def падал NameError вместо честного [FAIL].
    if is_resume_url_placeholder(resume.resume_url):
        return _result(False, "плейсхолдер resume_url в конфиге — укажите реальный URL")

    grey_zone = False  # True с момента клика по кнопке отклика (#207)
    # Попап переезда подтверждён кликом (#1135): пометка в reason успеха —
    # зеркало pipeline._relocation_confirmed_suffix (мутация профиля обязана
    # быть видимой в actions.reason).
    relocation_confirmed = False
    try:
        # --- гейты до клика: чтения, мутировать не могут ---------------------
        try:
            url = str(channel.get_state().get("url", ""))
        except (ChannelError, PrimitiveError) as exc:
            refusal = exc
            return _result(False, f"канал/исполнитель: {exc}")
        parts = urlsplit(url)
        if parts.path.rstrip("/") != f"/vacancy/{vacancy_id}" or not _is_hh_ru_host(parts.netloc):
            return _result(
                False,
                f"живая вкладка не на странице вакансии {vacancy_id} ({url or 'URL не прочитан'}); "
                "откройте её в вкладке с расширением hhru-live",
            )
        login = _read(LOGIN_FORM)
        if login.get("found") or login.get("visible"):
            return _result(False, "Сессия недействительна: страница содержит форму входа")
        if _read(already_selector).get("found"):
            return _result(
                False,
                "на странице вакансии маркер «уже откликались»",
                skipped=True,
                skip_reason=SKIP_REASONS.ALREADY_APPLIED,
            )
        if not _wait(VACANCY_APPLY_BUTTON, WAIT_STATE_VISIBLE, FORM_WAIT_TIMEOUT_MS):
            return _result(False, "кнопка отклика не найдена на странице")

        # Гео-диалог ДО клика (#1226): если он уже висит (персистентный сеанс),
        # клик уйдёт в перехват — честный отказ без действия, вакансия
        # остаётся повторопригодной. Селектор кнопок не подтверждён — код
        # диалог не закрывает и не отвечает на него.
        geo = _geo_dialog_detail(_settled_overlays())
        if geo:
            return _result(
                False,
                f"гео-диалог региона перехватит клик отклика ({geo}) — "
                "ответьте на него в живой вкладке вручную",
            )

        if dry_run:
            return _result(
                True,
                "dry-run: план подтверждён, клик не выполнялся (one-click "
                "shape через канал недоказуем — stop-before-click #1099)",
            )

        if before_submit is not None:
            before_submit()

        # Клик кнопки отклика: forwarded-отказ (команда ушла в браузер, ответа
        # нет — полная навигация/обрыв) УЖЕ открывает серую зону: отклик мог
        # уйти одним кликом (#176/#1099). Не-forwarded отказ (policy/цель) —
        # клика не было: общий обработчик ниже вернёт обычный fail.
        try:
            modal_met = _click(
                VACANCY_APPLY_BUTTON,
                {
                    "selector": APPLY_MODAL_FORM,
                    "state": WAIT_STATE_VISIBLE,
                    "timeoutMs": FORM_WAIT_TIMEOUT_MS,
                },
            )
        except _ScenarioInterrupted as exc:
            # Ревью PR #1225 (P1, тред 2): response_lost здесь —
            # документированный исход навигирующего клика (background.js:123-132:
            # «message port closed» = команда ДОШЛА в контент-скрипт, ответ
            # потерян — страница ушла в навигацию посреди ожидания). Прежний код
            # сразу финализировал серой зоной: открытие формы переговоров не
            # создаёт, поэтому verify not_found хоронил живую открытую форму в
            # failed. Разрешает та же перечитка вкладки: форма ЭТОЙ вакансии
            # открыта — клик исполнен, поток продолжается; доказать не удалось
            # (мёртвый канал/канонический URL) — прежний uncertain+acted,
            # решает внешний verify #207 (fail-closed).
            if not _tab_on_response_form():
                refusal = exc.__cause__
                # Ревью PR #1233: клик мог быть съеден гео-диалогом (ответ
                # потерян, вкладка осталась на canonical) — census называет
                # блокер, вердикт тот же (решает verify #207), причина не
                # транспортная догадка.
                geo = _geo_dialog_detail(_settled_overlays())
                if geo:
                    return _grey_zone(
                        f"гео-диалог региона перехватил клик отклика ({geo})",
                        acted=True,
                        uncertain=True,
                    )
                return _grey_zone(str(exc), acted=True, uncertain=True)
            modal_met = False
        except _RefusedBeforeAction:
            # #1224 (бой 2026-09-25, BIV 137734840, дважды):
            # content_script_unreachable здесь НЕ доказывает «клика не было» —
            # если hh.ru не перехватил клик JS (редкий shape полной формы),
            # синхронная навигация на /applicant/vacancy_response убивает
            # контент-скрипт вместе с ответом команды, и код совпадает с
            # недоставленной командой. Разрешает факт вкладки: ушла на полную
            # форму — клик исполнен, серая зона #207, поток продолжается
            # (модалки нет → ждём textarea полной страницы ниже); осталась на
            # canonical (policy/цель/мёртвый канал) — прежний отказ.
            if not _tab_on_response_form():
                raise
            modal_met = False

        # --- серая зона #207: клик исполнен, fail-исходы финализирует verify -
        grey_zone = True

        if not modal_met:
            # Модалки нет: либо страница /applicant/vacancy_response (второй
            # shape), либо one-click уже отправил отклик / relocation-попап /
            # терминальный блокер hh.ru. Различает их только внешний источник.
            # Маркер формы — КОМПОЗИТ (#1224, бой 00:07 на 137734840): форма
            # может быть открыта при свёрнутом письме (textarea в DOM нет
            # вовсе, census: resume-title виден, task-body×2, textarea=0) —
            # ожидание одной textarea никогда не заканчивалось бы успехом.
            # One-click не рендерит ни один из маркеров (relocation-попап
            # адресуется отдельной веткой ниже) — прежняя серая зона сохранена.
            page_form_marker = ", ".join(
                (
                    APPLY_COVER_LETTER_TEXTAREA,
                    APPLY_COVER_LETTER_TEXTAREA_FORM,
                    APPLY_RESUME_SELECT,
                    APPLY_QUESTION_BODY,
                )
            )
            if not _wait(page_form_marker, WAIT_STATE_VISIBLE, PAGE_FORM_WAIT_TIMEOUT_MS):
                # Гео-диалог ПОСЛЕ клика (#1226): перехват вместо формы —
                # прежний вердикт назывался догадкой «возможен one-click»,
                # хотя реальный блокер назван в overlay census. Действие
                # исполнено (клик ушёл) — серая зона, решает внешний verify.
                # Один снимок census на обе проверки блокеров (#1250) —
                # settled-механизм #1231 поднял снимок до устойчивого без
                # изменения потребителей: вердикт по нему — не вердикт по
                # домонтировочному DOM, модалка, смонтировавшаяся в окне
                # 1,5–8 с (#1135) после первого чтения, видна во втором
                # проходе.
                census = _settled_overlays()
                geo = _geo_dialog_detail(census)
                if geo:
                    return _grey_zone(
                        f"гео-диалог региона перехватил клик отклика ({geo})",
                        acted=True,
                        uncertain=True,
                    )
                # Попап переезда ПОСЛЕ клика (#1251, симметрия CLI-пути #1135):
                # монтируется вместо формы, canonical URL не меняет. С флагом
                # (и не в dry-run — та точка в dry-run недостижима, останов
                # выше; гейт зеркалит pipeline._run) кликаем подтверждение —
                # МУТАЦИЯ профиля, решение владельца #1132 — и даём форме
                # второй бюджет; без флага — честный skip с census, вакансия
                # детерминированно блокирована для аккаунта (как CLI-путь,
                # SKIP_REASONS.RELOCATION_NOT_ALLOWED), финализация — внешняя
                # сверка #207, как у post_navigation-блокера CLI-пути.
                relocation = _relocation_detail(census)
                if not relocation:
                    return _grey_zone(
                        "форма отклика не отрисовалась после клика (возможен one-click отклик)",
                        acted=True,
                        uncertain=True,
                    )
                if not (allow_relocation and not dry_run):
                    return _grey_zone(
                        f"{RELOCATION_MODAL.reason} ({relocation})",
                        acted=True,
                        uncertain=True,
                        skip_reason=SKIP_REASONS.RELOCATION_NOT_ALLOWED,
                    )
                clicked, met = _click_relocation_confirm(
                    {
                        "selector": page_form_marker,
                        "state": WAIT_STATE_VISIBLE,
                        "timeoutMs": PAGE_FORM_WAIT_TIMEOUT_MS,
                    },
                )
                # Мутация профиля — сам доставленный клик: пометка #1135
                # вешается ДО любых последующих проверок и доходит до reason
                # любого исхода, включая found-реконсиляцию серой зоны
                # (инвариант видимости срабатываний, CLI: обе success-точки).
                relocation_confirmed = clicked
                if not met:
                    # Подтверждение — клик со своим ре-рендером: строгие
                    # проверки по неотстоявшемуся DOM не продолжаются
                    # (CLAUDE.md п.4, тот же комментарий в CLI-блокере) —
                    # серая зона, решает внешний verify.
                    return _grey_zone(
                        "форма отклика не отрисовалась после подтверждения попапа переезда",
                        acted=True,
                        uncertain=True,
                    )

        # --- форма открыта: анкеты → skip в очередь (#482), канал не отвечает -
        questions = _read(str(APPLY_QUESTION_BODY))
        if questions.get("found") or (questions.get("matchCount") or 0) > 0:
            # Осознанное ограничение: check_element отдаёт census ОДНОГО
            # элемента — в очередь идёт текст первого вопроса; полный список
            # допишет боевой extract_questions на живом прогоне.
            texts: list[str] = []
            question = _read(str(APPLY_QUESTION_TEXT))
            if question.get("text"):
                texts.append(str(question["text"]))
            return _result(
                False,
                f"форма содержит анкету ({questions.get('matchCount')} вопросов) — "
                "вопросы в очередь, канал не отвечает на анкеты сам",
                skipped=True,
                skip_reason=SKIP_REASONS.HAS_QUESTIONS,
                question_texts=texts,
            )

        # --- выбор резюме: пикер обязателен на мульти-резюме (#1144) ---------
        panel_still_open = False
        if require_resume_select:
            trigger = str(APPLY_RESUME_SELECT)
            panel = str(APPLY_RESUME_DROPDOWN)
            option = str(APPLY_RESUME_OPTION).format(resume_id=resume_id)
            # Факт ВЫБОРА — aria-selected="true" на опции (документирован
            # apply_form.APPLY_RESUME_DROPDOWN): атрибутный матчинг превращает
            # его в обычное чтение через check_element. Видимость опции и
            # закрытие панели выбор не доказывают — клик мог потеряться в
            # окне гидрации (#858), а submit тогда приложил бы дефолтное
            # резюме (11/11 боевых фактов #1144).
            selected = f"{option}[aria-selected='true']"
            if not _read(trigger).get("found"):
                if blocked := _visibility_skip_if_warned():
                    return blocked
                # Dismiss мог убрать модалку видимости, за которой не было
                # пикера — триггер перечитывается до серой зоны (#1218).
                if not _read(trigger).get("found"):
                    return _grey_zone(
                        "пикер резюме не найден: подтверждённо приложить нужное резюме "
                        "невозможно — отправка запрещена",
                        acted=False,
                        uncertain=False,
                    )
            panel_open = {
                "selector": panel,
                "state": WAIT_STATE_VISIBLE,
                "timeoutMs": PANEL_WAIT_TIMEOUT_MS,
            }
            if not _click(trigger, panel_open):
                return _grey_zone("панель выбора резюме не открылась", acted=False, uncertain=False)
            if not _read(option).get("found"):
                if blocked := _visibility_skip_if_warned():
                    return blocked
                # Dismiss мог вернуть опцию в панель — перечитывается (#1218).
                if not _read(option).get("found"):
                    return _grey_zone(
                        f"резюме {resume_id} нет в пикере формы — отправка запрещена",
                        acted=False,
                        uncertain=False,
                    )
            if not _click(
                option,
                {
                    "selector": option,
                    "state": WAIT_STATE_VISIBLE,
                    "timeoutMs": PANEL_WAIT_TIMEOUT_MS,
                },
            ):
                return _grey_zone(
                    "клик по опции резюме не подтвердился", acted=False, uncertain=False
                )
            # Факт выбора читается при ОТКРЫТОЙ панели (бой 2026-09-25, вак.
            # 137632978: Magritte размонтирует drop-панель при закрытии —
            # опций в DOM нет вовсе, и позднее чтение давало ложный «нет
            # aria-selected» при СОСТОЯВШЕМСЯ выборе; триггер уже показывал
            # выбранное резюме). Документированный shape #207: aria-selected
            # ставится кликом, пока панель открыта.
            if not _read(selected).get("found"):
                return _grey_zone(
                    f"выбор резюме {resume_id} не подтверждён (нет aria-selected) — "
                    "отправка запрещена",
                    acted=False,
                    uncertain=False,
                )
            # Панель НЕ закрывается сама (#207-форма) и в live-канале не
            # закрывается ВООБЩЕ: бои 2026-10-09 (#1249) — не закрыли её ни
            # кликом по внутреннему узлу, ни по карточке-контейнеру, ни полной
            # pointer-последовательностью (Magritte Drop слушает TRUSTED
            # pointerdown; синтетика isTrusted не получает — этим live-канал
            # отличается от CLI-пути с Playwright). Но требование «закрыть
            # перед submit» выросло из hit-testing'а РЕАЛЬНОГО клика (CLI:
            # «subtree intercepts pointer events», 30с ретраев) — click_element
            # бьёт в цель НАПРЯМУЮ, минуя hit-testing, и открытая панель ему
            # не помеха. Закрытие остаётся best-effort (перечитка drop-base
            # до клика: hh.ru мог схлопнуть панель сам — клик тогда РЕОТКРЫЛ
            # бы её); неудача закрытия — не отказ: при подтверждённом выборе
            # (aria-selected выше) идём на submit с открытой панелью и
            # помечаем это в reason. Финальный арбитр прежний — внешний
            # verify (#207): отклик не ушёл → not_found → вердикт сайта.
            panel_still_open = False
            if _read(panel).get("visible"):
                try:
                    closed = _click(
                        RESUME_TOGGLE_CARD_SELECTOR,
                        {
                            "selector": panel,
                            "state": WAIT_STATE_HIDDEN,
                            "timeoutMs": PANEL_WAIT_TIMEOUT_MS,
                        },
                    )
                except _RefusedBeforeAction:
                    # Ревью PR #1250: отказ исполнителя на самом close-клике —
                    # тот же best-effort, а не терминальный отказ вакансии:
                    # element_not_found на не-div контейнере (селектор выше
                    # захардкодил div, CLI APPLY_RESUME_TOGGLE тего-агностичен),
                    # ambiguous_target на вложенных div[role=button] (:has()
                    # мульти-матч). Выбор подтверждён выше, click_element
                    # минует hit-testing, арбитр — внешний verify (#207).
                    closed = False
                if not closed:
                    panel_still_open = True

        # --- письмо: отсутствие textarea = fail-closed отказ ДО submit --------
        if not _wait(textarea_selector, WAIT_STATE_VISIBLE, LETTER_WAIT_TIMEOUT_MS):
            # Оба варианта тоггла МОГУТ сосуществовать в DOM (дампы 2026-08-20,
            # apply_form.py) — OR-селектор дал бы ambiguous_target, поэтому
            # кликаем по одному: первый отсутствующий/невидимый откатывает ко
            # второму. Тоггла может не быть вовсе, когда hh.ru отрендерил
            # textarea уже развёрнутой — его отсутствие не отказ: решает
            # повторная проверка textarea.
            expanded = False
            for toggle in (str(APPLY_COVER_LETTER_TOGGLE_POPUP), str(APPLY_COVER_LETTER_TOGGLE)):
                try:
                    if _click(
                        toggle,
                        {
                            "selector": textarea_selector,
                            "state": WAIT_STATE_VISIBLE,
                            "timeoutMs": LETTER_WAIT_TIMEOUT_MS,
                        },
                    ):
                        expanded = True
                        break
                except _RefusedBeforeAction:
                    continue
            if not expanded and not _wait(
                textarea_selector, WAIT_STATE_VISIBLE, LETTER_WAIT_TIMEOUT_MS
            ):
                return _grey_zone(
                    "textarea письма не найдена в обоих shape — отклик без письма "
                    "не отправляем (fail-closed до submit)",
                    acted=False,
                    uncertain=False,
                )
        fill = _fill(textarea_selector, letter)
        if not fill.get("filled", False):
            return _grey_zone(
                "письмо не подтвердилось в поле (read-back не совпал) — не отправляем",
                acted=False,
                uncertain=False,
            )

        # --- submit: отказ канала здесь = uncertain+acted (#176) --------------
        submitted = _click(
            APPLY_SUBMIT_BUTTON,
            {
                "selector": ", ".join(success_markers),
                "state": WAIT_STATE_VISIBLE,
                "timeoutMs": SUBMIT_WAIT_TIMEOUT_MS,
            },
        )
    except _ScenarioInterrupted as exc:
        refusal = exc.__cause__
        # Forwarded/канальный отказ: после submit-клика нельзя знать, дошёл
        # ли отклик (#176) — решает только внешний источник серой зоны.
        # Warning здесь не читается и в skip не переводит: policy_refused
        # структурно не-forwarded и приходит в _RefusedBeforeAction (ревью
        # PR #1216), а warning-узел бывает свёрнутым и при применимой
        # вакансии (#1215) — призрачный skip замаскировал бы ушедший отклик.
        if not grey_zone:
            # Чтение/клик не состоялись ДО кнопки отклика — на hh.ru следа нет.
            return _result(False, str(exc))
        return _grey_zone(str(exc), acted=True, uncertain=True)
    except _RefusedBeforeAction as exc:
        refusal = exc.__cause__
        # Бой 2026-09-23 (#1214): не-forwarded policy_refused на шаге в
        # модалке видимости приходит СЮДА — «действия не было», warning
        # честно объясняет отказ. Probe best-effort (ревью PR #1216):
        # отказ чтения warning'а (мёртвый канал) не должен выйти из
        # apply_via_live исключением — исключение из except-блока соседними
        # ветками не ловится; решает прежний вердикт.
        try:
            blocked = _visibility_skip_if_warned()
        except (_ScenarioInterrupted, _RefusedBeforeAction):
            blocked = None
        if blocked:
            return blocked
        if not grey_zone:
            return _result(False, f"клик по кнопке отклика не выполнен: {exc}")
        # Отказ исполнителя до конкретного клика: мутации не было (как у
        # PlaywrightError заполнения в боевом пути) — флаги чистые; вердикт
        # всё равно финализирует внешний источник. Census достроит общая
        # точка _result (#1228).
        return _grey_zone(
            f"шаг формы не выполнен: {exc}",
            acted=False,
            uncertain=False,
        )

    if submitted:
        reason = "success: маркер отправки подтверждён в живой вкладке"
        if panel_still_open:
            reason += (
                "; панель пикера осталась открытой (синтетический клик минует hit-testing — #1249)"
            )
        if relocation_confirmed:
            reason += "; попап переезда подтверждён кликом (#1135)"
        return _result(True, reason, acted=True)
    grey_reason = "маркер успешной отправки не подтвердился за бюджет"
    if panel_still_open:
        # Ревью PR #1250 (мелкое DX): серая зона тоже должна нести факт
        # открытой панели — иначе боевой разбор не отличит «submit упёрся в
        # панель» от «маркер не отрисовался».
        grey_reason += (
            "; панель пикера оставалась открытой (синтетический клик минует hit-testing — #1249)"
        )
    return _grey_zone(
        grey_reason,
        acted=True,
        uncertain=True,
    )


class _ScenarioInterrupted(Exception):
    """Команда ушла в браузер/канал потерян — исход действия неизвестен."""


class _RefusedBeforeAction(Exception):
    """Исполнитель отказал ДО действия (policy/цель) — мутации не было."""


class _LiveError(Exception):
    """Отличаем явный null (снимок не взят) от старого ответа без поля."""

    def __init__(
        self,
        message: str,
        *,
        overlay_census: list[dict] | None = None,
        census_reported: bool = False,
    ) -> None:
        super().__init__(message)
        self.overlay_census = overlay_census
        self.census_reported = census_reported or overlay_census is not None


class ChannelError(_LiveError):
    """Канал недоступен (нет клиента, сервер не поднялся) — сценарий не начат."""


def bump_via_live(channel, resume, dry_run: bool):
    """Поднятие резюме через живую вкладку (#1161): зеркало боевого bump_resume.

    Каждый шаг боевого пути (bump.py) превращён в примитив канала; порядок и
    вердикты совпадают. Транспортные отказы до клика — обычный failed
    (acted=False); после клика — acted=True и честный uncertain (fail-closed
    #176: действие могло дойти до hh.ru). Возвращает ``bump.BumpResult`` —
    та же структура, что у боевого пути, команде неважно, каким транспортом
    получен исход.
    """
    from ..browser import LOGIN_FORM
    from ..bump import (
        BUMP_HINT_TIMEOUT_MS,
        BUMP_TIMEOUT_MS,
        RESUMES_LIST_URL,
        BumpResult,
    )
    from ..config import is_resume_url_placeholder
    from ..selector_groups.resume_list import RESUME_LIST_CARD_LINK_PREFIX
    from ..selector_groups.resume_page import (
        RESUME_BUMP_BUTTON,
        RESUME_BUMP_DISABLED_HINT,
        RESUME_BUMP_RENEWAL_TEXT,
        RESUME_CARD_LINK_TEMPLATE,
    )

    if is_resume_url_placeholder(resume.resume_url):
        return BumpResult(
            resume.id,
            False,
            "В конфиге указан плейсхолдер resume_url; укажите реальный URL "
            "(получить можно через list-resumes)",
        )

    try:
        url = str(channel.get_state().get("url", ""))
        parts = urlsplit(url)
        # hh.ru мигрировал «Мои резюме»: список открывается и на классическом
        # /applicant/resumes, и на новом /applicant/profile/me (живой факт
        # прогона #1162, 2026-09-20: редирект на profile/me, карточки
        # resume-card-link-* на месте). Селекторы карточек общие.
        if parts.path.rstrip("/") not in (
            "/applicant/resumes",
            "/applicant/profile/me",
        ) or not _is_hh_ru_host(parts.netloc):
            return BumpResult(
                resume.id,
                False,
                f"живая вкладка не на списке резюме ({url or 'URL не прочитан'}); "
                f"откройте {RESUMES_LIST_URL} (или /applicant/profile/me) "
                "в вкладке с расширением hhru-live",
            )
        login = channel.check(LOGIN_FORM)
        if login.get("found") or login.get("visible"):
            return BumpResult(
                resume.id,
                False,
                "Сессия недействительна: страница содержит форму входа. Выполните login.",
            )

        card_link = RESUME_CARD_LINK_TEMPLATE.format(resume_id=resume.resume_id)
        scope = RESUME_CARD_SCOPE_TEMPLATE.format(resume_id=resume.resume_id)
        in_scope_button = f"{scope} {RESUME_BUMP_BUTTON}"
        in_scope_hint = f"{scope} {RESUME_BUMP_DISABLED_HINT}"
        # #1205: кулдаун hh.ru рендерится renewal-текстом «Поднять в HH:MM»
        # (hint-элемента в кулдауне нет, census 2026-09-21). Примитив wait
        # берёт один селектор — or-список CSS-запятой: cooldown-состояние =
        # hint ИЛИ renewal-текст, различение отдельным check после.
        in_scope_renewal = f"{scope} {RESUME_BUMP_RENEWAL_TEXT}"
        in_scope_cooldown = f"{in_scope_hint}, {in_scope_renewal}"

        if not channel.wait(RESUME_LIST_CARD_LINK_PREFIX, WAIT_STATE_VISIBLE, BUMP_TIMEOUT_MS):
            return BumpResult(
                resume.id,
                False,
                f"список резюме не отрисовался за {BUMP_TIMEOUT_MS // 1000} с "
                "(гидрация/медленная загрузка) — наличие резюме не подтверждено; "
                "повторите запуск позже",
            )
        if not channel.wait(card_link, WAIT_STATE_VISIBLE, BUMP_TIMEOUT_MS):
            return BumpResult(
                resume.id,
                False,
                "резюме не найдено в списке /applicant/resumes (удалено или недоступно)",
            )
        if channel.wait(in_scope_cooldown, WAIT_STATE_VISIBLE, BUMP_HINT_TIMEOUT_MS):
            renewal = channel.check(in_scope_renewal)
            if renewal.get("found") or renewal.get("visible"):
                return BumpResult(
                    resume.id,
                    False,
                    "hh.ru: поднимать ещё рано — карточка в серверном кулдауне "
                    "(текст «Поднять в HH:MM»; локальный кулдаун и серверное "
                    "окно hh.ru расходятся, #1205)",
                    skipped=True,
                )
            return BumpResult(
                resume.id, False, "hh.ru сообщает, что поднимать ещё рано", skipped=True
            )
        if not channel.wait(in_scope_button, WAIT_STATE_VISIBLE, BUMP_TIMEOUT_MS):
            return BumpResult(resume.id, False, "кнопка поднятия резюме не найдена на странице")
    except (ChannelError, PrimitiveError) as exc:
        # Чтения до клика мутировать не могут — обычный отказ, повтор возможен.
        return BumpResult(
            resume.id, False, f"канал/исполнитель: {exc}", overlay_census=exc.overlay_census
        )

    if dry_run:
        return BumpResult(resume.id, True, "dry-run")

    try:
        channel.click(
            in_scope_button,
            # Объявленное post-click условие обязательно (#1160: wait_required
            # отказ до клика): hh.ru после поднятия снимает кнопку и переходит
            # в кулдаун-состояние — оно и есть условие (#1205: фактически это
            # renewal-текст, hint не рендерится; or-список покрывает обе формы).
            # Тот же маркер проверяется ниже как позитивный исход; здесь он
            # нужен исполнителю ДО клика.
            wait_for={
                "selector": in_scope_cooldown,
                "state": WAIT_STATE_VISIBLE,
                "timeoutMs": MARKER_TIMEOUT_MS,
            },
        )
    except PrimitiveError as exc:
        if exc.forwarded:
            # Команда ушла в браузер, ответа/исхода нет — как PlaywrightError
            # в момент клика у боевого пути: acted+uncertain (#176).
            return BumpResult(
                resume.id,
                False,
                f"клик поднятия отправлен, исход неопределён ({exc})",
                overlay_census=exc.overlay_census,
                acted=True,
                uncertain=True,
            )
        return BumpResult(
            resume.id, False, f"клик не выполнен: {exc}", overlay_census=exc.overlay_census
        )

    # Позитивный маркер успеха (#1161): кулдаун-состояние появилось (hh.ru снял
    # кнопку; #1205 — фактически renewal-текст «Поднять в HH:MM») или хотя бы
    # кнопка исчезла из карточки. Ни один не подтверждён — выдуманный успех
    # запрещён: acted+uncertain. Исчезновение кнопки ждём через state=hidden,
    # а не «not wait(visible)»: wait(visible) возвращается на первом же срезе
    # DOM, где кнопку после клика ещё видно, и снятие осталось бы незамеченным.
    try:
        if channel.wait(in_scope_cooldown, WAIT_STATE_VISIBLE, MARKER_TIMEOUT_MS):
            # Гонка кулдауна #1184: хинт может смонтироваться в окне между
            # pre-check и кликом (кулдаун наступил ровно сейчас) — hh.ru
            # оставляет кнопку в карточке disabled, клик ничего не поднимает,
            # а «хинт виден» метится мгновенно. Успех — только когда кнопка
            # действительно снята; хинт при оставшейся кнопке не различает
            # «клик в disabled» от «поднялось, рендер запаздывает» —
            # fail-closed: acted+uncertain (лимиты/кулдаун его видят, #176).
            if not channel.wait(in_scope_button, WAIT_STATE_HIDDEN, MARKER_GONE_TIMEOUT_MS):
                return BumpResult(
                    resume.id,
                    False,
                    "клик выполнен, кулдаун-хинт появился, но кнопка поднятия "
                    "не снята — поднятие могло не дойти до hh.ru (гонка "
                    "кулдауна #1184)",
                    acted=True,
                    uncertain=True,
                )
            return BumpResult(resume.id, True, "success", acted=True)
        if channel.wait(in_scope_button, WAIT_STATE_HIDDEN, MARKER_GONE_TIMEOUT_MS):
            return BumpResult(resume.id, True, "success: кнопка поднятия исчезла", acted=True)
        return BumpResult(
            resume.id,
            False,
            "клик выполнен, маркеры успеха не подтвердились за бюджет — исход неопределён",
            acted=True,
            uncertain=True,
        )
    except (ChannelError, PrimitiveError) as exc:
        return BumpResult(
            resume.id,
            False,
            f"клик выполнен, подтверждение не прочитано ({exc})",
            overlay_census=exc.overlay_census,
            acted=True,
            uncertain=True,
        )


class PrimitiveError(_LiveError):
    """Действие вернуло status=error (код транспорта или самого расширения)."""

    def __init__(
        self,
        code: str,
        detail: str,
        forwarded: bool,
        *,
        overlay_census: list[dict] | None = None,
        census_reported: bool = False,
    ) -> None:
        super().__init__(
            f"{code}: {detail}" if detail else code,
            overlay_census=overlay_census,
            census_reported=census_reported,
        )
        self.code = code
        self.detail = detail
        # True — команда была переслана в браузер, исход неизвестен.
        self.forwarded = forwarded


def _policy_detail(policy: object) -> str:
    """Короткая расшифровка вердикта policy-ядра для отказа policy_refused.

    Боевой урок #1181: без расшифровки [FAIL] показывает только
    «policy_refused» — какой шаг, чем именно отказал и в каком оверлее,
    остаётся невыясненным до живой диагностики канала. Текст цели режем:
    census-строка 120 символов достаточна для опознания шага.

    #1214: текст оверлея оператор не видел («overlay=modal/None» — ЧТО
    блокирует, неизвестно), хотя исполнитель кладёт его в payload всегда
    (classify() возвращает text ≤500) — печатаем в той же норме 120.
    """
    if not isinstance(policy, dict):
        return ""
    parts = [str(policy.get("reason") or policy.get("verdict") or "")]
    overlay = policy.get("overlay")
    if isinstance(overlay, dict):
        parts.append(f"overlay={overlay.get('type')}/{overlay.get('disposition')}")
        overlay_text = str(overlay.get("text") or "").strip()
        if overlay_text:
            parts.append(f"текст={overlay_text[:120]}")
    target = policy.get("targetText")
    if isinstance(target, str) and target:
        parts.append(f"цель={target[:120]}")
    return "; ".join(part for part in parts if part)


class _Collector:
    """TextIO-приёмник stdout сервера: строка-ответ -> ожидание в call()."""

    def __init__(self, events: dict[str | int, threading.Event]) -> None:
        self._buf = ""
        self._lock = threading.Lock()
        self._events = events
        self.responses: dict[str | int, dict] = {}

    def write(self, text: str) -> int:
        with self._lock:
            self._buf += text
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                self._handle(line)
        return len(text)

    def flush(self) -> None:
        pass

    def _handle(self, line: str) -> None:
        if not line or line.startswith("[INFO]"):
            if line:
                print(line)
            return
        try:
            obj = json.loads(line)
        except ValueError:
            print(line)
            return
        if isinstance(obj, dict) and "id" in obj:
            self.responses[obj["id"]] = obj
            event = self._events.get(obj["id"])
            if event is not None:
                event.set()


class LiveChannel:
    """Клиент сценария поверх сервера #1159: команда -> ответ, по одной.

    Сервер живёт в потоке процесса (foreground-инвариант #1159 не нарушен:
    поток гасится закрытием stdin-канала и вместе с процессом, фонового
    демона нет). Команды подаются в select-цикл сервера через pipe — код
    сервера не дублируется и не правится (файл — владение S1).
    """

    def __init__(self, port: int = 0, client_timeout: float = 120.0) -> None:
        self.port = port
        self.client_timeout = client_timeout
        self._server = None  # LiveServeServer, создаётся в start()
        self._sink_fd: int | None = None
        self._source_fd: int | None = None
        self._collector: _Collector | None = None
        self._events: dict[str | int, threading.Event] = {}
        self._thread: threading.Thread | None = None
        self._counter = 0

    def start(self) -> str:
        """Поднять сервер; вернуть ws://URL для расширения."""
        from .server import LiveServeServer

        server = LiveServeServer(port=self.port)
        try:
            server.bind()
        except OSError as exc:
            raise ChannelError(f"не удалось занять порт {self.port}: {exc}") from exc
        self._server = server
        self._source_fd, self._sink_fd = os.pipe()
        self._collector = _Collector(self._events)
        self._thread = threading.Thread(
            target=server.serve, args=(self._source_fd, self._collector), daemon=True
        )
        self._thread.start()
        return server.url

    def wait_client(self) -> None:
        """Дождаться подключения расширения; ChannelError по таймауту."""
        assert self._server is not None and self._thread is not None
        deadline = time.monotonic() + self.client_timeout
        while time.monotonic() < deadline:
            if self._server.connections_seen:
                return
            if not self._thread.is_alive():
                raise ChannelError("сервер канала остановился до подключения клиента")
            time.sleep(0.2)
        raise ChannelError(
            f"расширение hhru-live не подключилось за {self.client_timeout:.0f} с "
            "(нужна вкладка hh.ru в Chrome с включённым расширением)"
        )

    # -- примитивы (маппинг на действия #1160) --------------------------------

    def get_state(self) -> dict:
        """{url, title, readyState} вкладки; расширение заворачивает их в 'page'."""
        result = self._call(ACTION_GET_STATE, {})
        return result.get("page", result)

    def check(self, selector: str) -> dict:
        result = self._call(ACTION_CHECK, {"selector": selector})
        return result.get("element", result)

    def click(self, selector: str, wait_for: dict | None = None, allow_apply: bool = False) -> dict:
        """Клик по селектору. wait_for — ОБЯЗАТЕЛЬНОЕ post-click условие
        протокола исполнителя ({selector|dataQa|label, state, timeoutMs}):
        без него расширение отказывает (wait_required) ДО клика.
        allow_apply — явная авторизация apply-шага сценария отклика (#1162):
        policy-ядро иначе отказывает apply-цели (apply_step) без клика.
        """
        payload: dict = {"selector": selector}
        if wait_for is not None:
            payload["waitFor"] = wait_for
        if allow_apply:
            payload["allowApply"] = True
        return self._executor_result(self._call(ACTION_CLICK, payload))

    def click_wait_met(self, selector: str, wait_for: dict, allow_apply: bool = False) -> bool:
        """Клик + факт исполнения объявленного post-click условия (wait.met)."""
        result = self.click(selector, wait_for=wait_for, allow_apply=allow_apply)
        return bool((result.get("wait") or {}).get("met", False))

    def fill(self, selector: str, text: str) -> dict:
        """Записать текст в поле (native setter + input/change; read-back в ответе)."""
        return self._executor_result(self._call(ACTION_FILL, {"selector": selector, "text": text}))

    def wait(self, selector: str, state: str, timeout_ms: int) -> bool:
        """Дождаться состояния селектора; False — бюджет истёк без события."""
        result = self._executor_result(
            self._call(ACTION_WAIT, {"selector": selector, "state": state, "timeoutMs": timeout_ms})
        )
        # Ключ ответа — часть контракта S2: исполнитель кладёт факт в wait.met.
        return bool((result.get("wait") or result).get("met", result.get("conditionMet", False)))

    # -- overlay-примитивы S1 (#1218) ------------------------------------------

    def list_overlays(self) -> list[dict]:
        """Видимые overlay: {id, type, disposition, closeControls, text}.
        Stage-1 ответ (как get_state/check) — один уровень, обёртка 'result'
        не снимается."""
        result = self._call(ACTION_LIST_OVERLAYS, {})
        return list(result.get("overlays") or [])

    def dismiss_overlay(self, overlay_id: str) -> dict:
        """Закрыть safe-overlay кликом по его close-контролу (content.js
        dismissOverlay): disposition пере-классифицируется в момент клика,
        отказ (overlay_not_found/overlay_not_safe/no_close_control) —
        PrimitiveError без forwarded. Ответ executor-стиля — двойная
        вложенность 'result'."""
        return self._executor_result(self._call(ACTION_DISMISS_OVERLAY, {"id": overlay_id}))

    @staticmethod
    def _executor_result(result: dict) -> dict:
        """Снять обёртку 'result' ответов исполнителя (#1160): content.js кладёт
        структурированный итог в {result: {...}}, мост удаляет только флаг ok —
        клиент получает ДВОЙНОЙ уровень вложенности, stage-1 ответы (page/
        element) — одноуровневые."""
        return result.get("result", result)

    def close(self) -> None:
        """EOF в stdin сервера — цикл завершается (foreground-семантика #1159).

        Source-fd закрываем только при чистом завершении потока: если сервер
        ещё висит на in-flight команде (join(5) истёк), select на закрытом fd
        уронил бы фоновый поток с OSError — daemon и так умрёт с процессом,
        один fd до выхода не стоит рваного завершения.
        """
        if self._sink_fd is not None:
            os.close(self._sink_fd)
            self._sink_fd = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            finished = not self._thread.is_alive()
            self._thread = None
        else:
            finished = True
        if self._source_fd is not None and finished:
            os.close(self._source_fd)
            self._source_fd = None

    # -- транспорт ------------------------------------------------------------

    def _call(self, action: str, payload: dict) -> dict:
        from .protocol import PROTOCOL_VERSION, serialize

        assert self._server is not None and self._sink_fd is not None
        assert self._collector is not None
        self._counter += 1
        command_id = f"c{self._counter}"
        done = threading.Event()
        self._events[command_id] = done
        envelope = serialize(
            {"v": PROTOCOL_VERSION, "id": command_id, "action": action, "payload": payload}
        )
        os.write(self._sink_fd, (envelope + "\n").encode("utf-8"))
        # Сервер сам отвечает TIMEOUT-ошибкой по своему response_timeout;
        # клиентский бюджет — с запасом на планировщик, не вместо него.
        if not done.wait(self._server.response_timeout + 10):
            self._events.pop(command_id, None)
            self._collector.responses.pop(command_id, None)
            raise PrimitiveError("timeout", "ответ канала не получен", forwarded=True)
        self._events.pop(command_id, None)
        response = self._collector.responses.pop(command_id)
        if response.get("status") != "ok":
            result = response.get("result") or {}
            # Транспортные ошибки кладут имя в 'code', ошибки расширения —
            # в 'error' ({ok:false, error:...}); читаем оба.
            code = str(result.get("code") or result.get("error") or "unknown")
            detail = str(result.get("detail", ""))
            if not detail:
                detail = _policy_detail(result.get("policy"))
            census = result.get("overlayCensus")
            if not isinstance(census, list) or not all(isinstance(o, dict) for o in census):
                census = None
            raise PrimitiveError(
                code,
                detail,
                forwarded=code in FORWARD_UNKNOWN_CODES,
                overlay_census=census,
                census_reported="overlayCensus" in result,
            )
        return response.get("result") or {}
