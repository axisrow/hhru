"""Маппинг сценария apply-live на примитивы S2/S4 (#1162).

Сценарий гоняется с FakeChannel — stateful-моделью страницы вакансии и формы
отклика (click мутирует флаги: модалка/панель/textarea/marкеры submit, как
реальный DOM после кликов). Вердикты серой зоны #207 проверяются по контракту
apply.verify: found/not_found/indeterminate — словарь не расширяется.
"""

from __future__ import annotations

import pytest

from hhru_bot.config import ResumeConfig, SearchFilters
from hhru_bot.history import SKIP_REASONS
from hhru_bot.live.modal_registry import (
    ACTION_CONTINUE,
    ACTION_DISMISS,
    ACTION_SKIP,
    ACTION_UNKNOWN,
    GEO_REGION_MODAL,
    HH_PRO_PROMO_MODAL,
    MUTATION_EXTERNAL,
    MUTATION_NONE,
    MUTATION_PROFILE,
    VISIBILITY_MODAL,
    ModalRecord,
)
from hhru_bot.live.scenarios import (
    ACTION_CHECK,
    ACTION_CLICK,
    ACTION_DISMISS_OVERLAY,
    ACTION_FILL,
    ACTION_GET_STATE,
    ACTION_LIST_OVERLAYS,
    ACTION_WAIT,
    FORM_WAIT_TIMEOUT_MS,
    PAGE_FORM_WAIT_TIMEOUT_MS,
    SUBMIT_WAIT_TIMEOUT_MS,
    VERDICT_REFUSE,
    ApplyLiveResult,
    PrimitiveError,
    apply_via_live,
    resolve_overlay_action,
)
from hhru_bot.search import VacancyCard

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _fast_overlay_settle(monkeypatch):
    """Settle-гонок монтажа (#1231) поллит канал реальными паузами; в
    юнит-контуре окно стабильности сжимается — устойчивость доказывается
    числом чтений фейка, а не wall-clock (боевые окна живут в константах
    модуля overlay_settle и покрываются его собственными тестами)."""
    from hhru_bot.live import overlay_settle as _settle

    monkeypatch.setattr(_settle, "OVERLAY_SETTLE_STABLE_MS", 20)
    monkeypatch.setattr(_settle, "OVERLAY_SETTLE_POLL_MS", 5)


VACANCY_ID = "136789544"
VACANCY_URL = f"https://hh.ru/vacancy/{VACANCY_ID}"
# Полная форма отклика (второй shape, #1224): сюда уходит вкладка, когда
# hh.ru не перехватил клик по кнопке отклика.
FORM_URL = f"https://hh.ru/applicant/vacancy_response?vacancyId={VACANCY_ID}&hhtmFrom=vacancy"
RESUME_ID = "0123abcd"
TEXTAREA = "vacancy-response-popup-form-letter-input"
SUBMIT_MARKER = "responded-success-attach-cover-letter"
# Census модалки видимости (#1218, боевой census 2026-09-23): outer-узел safe
# с 2 close-контролами; inner-узел той же модалки — ambiguous (не тестируем
# dismiss'ом, см. test_visibility_overlay_unsafe...).
VISIBILITY_OVERLAY = {
    "id": "overlay-1",
    "type": "modal",
    "disposition": "safe",
    "closeControls": 2,
    "text": (
        "Чтобы откликнуться на эту вакансию, поменяйте видимость резюме "
        "на «Видно всем работодателям»"
    ),
}
# Гео-диалог региона (#1226, боевой census 2026-09-27): alertdialog,
# ambiguous, close-контроля нет — перехватывает клик кнопки отклика.
GEO_OVERLAY = {
    "id": "overlay-9",
    "type": "modal",
    "disposition": "ambiguous",
    "closeControls": 0,
    "text": "Ваш регион — Москва? Да, верно Нет, другой",
}
# Попап подтверждения переезда (#1251, боевой census live-канала 2026-10-09,
# дамп apply_live_138135538_20261009_144745.overlay-census.json, узел
# overlay-13): alertdialog/ambiguous/close=0, монтируется ПОСЛЕ клика по
# кнопке отклика вместо формы; текст дословно из боевого census.
RELOCATION_OVERLAY = {
    "id": "overlay-13",
    "type": "modal",
    "disposition": "ambiguous",
    "closeControls": 0,
    "text": (
        "Вы откликаетесь на вакансию в другой стране Если это не удалённая "
        "работа и вы не указали, что хотите переехать, скорее всего, будет "
        "отказ Все равно откликнуться Отменить"
    ),
}
# Промо-модалка hh PRO (#1242, боевой census 2026-10-09, дамп
# overlay_census_20261009_023322.json, узел overlay-12): apply_step, близко
# к цели клика отклика, close-контроля нет.
HH_PRO_OVERLAY = {
    "id": "overlay-12",
    "type": "modal",
    "disposition": "apply_step",
    "closeControls": 0,
    "text": (
        "Хотите быстрее получить приглашение? С hh PRO: ... Подключить hh PRO "
        "Нажимая, вы соглашаетесь с офертой и регулярными платежами"
    ),
}


class Verdict:
    """Форма вердикта apply.verify (found/not_found/indeterminate)."""

    def __init__(self, status: str, detail: str = "d") -> None:
        self.status = status
        self.detail = detail

    @property
    def found(self) -> bool:
        return self.status == "found"

    @property
    def indeterminate(self) -> bool:
        return self.status == "indeterminate"


class FakeFormChannel:
    """Модель страницы вакансии + формы отклика глазами примитивов канала."""

    def __init__(
        self,
        *,
        url: str = VACANCY_URL,
        login_found: bool = False,
        already: bool = False,
        button_present: bool = True,
        modal_after_click: bool = True,
        page_form: bool = False,
        question_count: int = 0,
        question_text: str = "Ваш опыт с LLM?",
        hidden_warning: bool = False,
        picker_present: bool = True,
        option_present: bool = True,
        option_click_lost: bool = False,
        panel_closes: bool = True,
        # #1249: hh.ru схлопнул панель сам сразу после выбора — повторный
        # клик по триггеру в этом состоянии РЕОТКРЫВАЕТ её.
        panel_auto_closes_after_select: bool = False,
        # Ревью PR #1250: отказ исполнителя на close-клике по карточке-контейнеру
        # (element_not_found не-div контейнера / ambiguous_target мульти-матча).
        close_click_error: PrimitiveError | None = None,
        toggle_present: bool = True,
        textarea_after_click: bool = True,
        fill_ok: bool = True,
        submit_markers: bool = True,
        apply_click_error: PrimitiveError | None = None,
        # #1224: навигирующий клик кнопки — вкладка уходит на полную форму ДО
        # потери ответа; None = навигации не было (вкладка осталась на месте).
        nav_form_url: str | None = None,
        # #1224 (раунд 2): инъекция контент-скрипта новой страницы отстаёт от
        # коммита навигации — первый get_state после клика падает тем же
        # content_script_unreachable, второй уже отвечает. None = вкладка
        # после клика не отвечает вовсе (мёртвая вкладка).
        nav_state_settles: bool = True,
        state_error_after_click: PrimitiveError | None = None,
        # #1224 (раунд 3): полная форма с анкетой при свёрнутом письме —
        # textarea в DOM нет вовсе; маркер формы не может быть одной textarea.
        letter_collapsed_on_page_form: bool = False,
        # #1226: гео-диалог региона появляется ПЕРЕХВАТОМ клика (в census
        # только после кнопки отклика).
        geo_overlay_after_click: bool = False,
        # #1251: попап переезда монтируется вместо формы (в census только
        # после кнопки отклика); confirm-клик открывает форму отклика.
        relocation_overlay_after_click: bool = False,
        relocation_click_error: PrimitiveError | None = None,
        submit_click_error: PrimitiveError | None = None,
        fill_error: PrimitiveError | None = None,
        warning_check_error: PrimitiveError | None = None,
        warning_needs_form: bool = True,
        overlays: list[dict] | None = None,
        # Гонка монтажа #1231: ПЕРВЫЙ снимок census пуст (модалка ещё не в
        # DOM), все следующие — с этим набором. Несовместимо с overlays.
        overlays_late: list[dict] | None = None,
        dismiss_error: PrimitiveError | None = None,
        dismiss_lost_effect: bool = False,
        overlays_error: PrimitiveError | None = None,
    ) -> None:
        self.url = url
        self.login_found = login_found
        self.already = already
        self.button_present = button_present
        self.modal_after_click = modal_after_click
        self.page_form = page_form
        self.question_count = question_count
        self.question_text = question_text
        self.hidden_warning = hidden_warning
        self.picker_present = picker_present
        self.option_present = option_present
        self.panel_closes = panel_closes
        self.close_click_error = close_click_error
        self.toggle_present = toggle_present
        self.textarea_after_click = textarea_after_click
        self.fill_ok = fill_ok
        self.submit_markers = submit_markers
        self.apply_click_error = apply_click_error
        self.nav_form_url = nav_form_url
        self.nav_state_settles = nav_state_settles
        self.state_error_after_click = state_error_after_click
        self.letter_collapsed_on_page_form = letter_collapsed_on_page_form
        self.geo_overlay_after_click = geo_overlay_after_click
        self.relocation_overlay_after_click = relocation_overlay_after_click
        self.relocation_click_error = relocation_click_error
        self._nav_pending = False
        self._nav_recheck_answered = False
        self.submit_click_error = submit_click_error
        self.fill_error = fill_error
        self.warning_check_error = warning_check_error
        # False = warning-узел в DOM и до открытия формы (#1215: свёрнутый
        # узел бывает и при применимой вакансии).
        self.warning_needs_form = warning_needs_form
        self.overlays = list(overlays or [])
        self.overlays_late = list(overlays_late) if overlays_late is not None else None
        self._census_reads = 0
        self.dismiss_error = dismiss_error
        # response_lost (#176): ответ потерян, но close-клик мог уйти —
        # dismiss_lost_effect моделирует «дошёл», False — «не дошёл».
        self.dismiss_lost_effect = dismiss_lost_effect
        # Отказ чтения census (#1220 DX): list_overlays рядом с отказом —
        # best-effort, мёртвый канал не меняет вердикт.
        self.overlays_error = overlays_error
        self.dismissed_ids: list[str] = []
        self.apply_clicked = False
        self.relocation_confirm_clicked = False
        self.toggle_clicked = False
        self.option_clicked = False
        # Выбор не подтверждён, пока click по опции его не выставил; клик может
        # потеряться в окне гидрации (#858) — option_click_lost это моделирует.
        self.option_selected = False
        self.option_click_lost = option_click_lost
        self.panel_auto_closes_after_select = panel_auto_closes_after_select
        self.panel_open = False
        self.submitted = False
        self.filled_text: str | None = None
        self.calls: list[tuple[str, dict]] = []
        self.verdicts: list[str] = []

    # -- примитивы ------------------------------------------------------------

    def get_state(self) -> dict:
        # Контракт LiveChannel.get_state(): уже развёрнутый {url, ...} (обёртку
        # 'page' транспорта снимает сам канал, как 'element' у check).
        self.calls.append((ACTION_GET_STATE, {}))
        if self.apply_clicked and self.state_error_after_click is not None:
            raise self.state_error_after_click
        if self._nav_pending:
            if not self._nav_recheck_answered:
                # Навигация в разгаре: старый контекст умер, контент-скрипт
                # новой страницы ещё не инжектирован — тот же код отказа.
                self._nav_recheck_answered = True
                if not self.nav_state_settles:
                    self._nav_pending = False
                raise PrimitiveError(
                    "content_script_unreachable",
                    "Receiving end does not exist",
                    forwarded=False,
                )
            self._nav_pending = False
            self.url = self.nav_form_url
        return {"url": self.url, "title": "Вакансия", "readyState": "complete"}

    def check(self, selector: str) -> dict:
        self.calls.append((ACTION_CHECK, {"selector": selector}))
        # Отказ чтения warning'а видимости (ревью #1216): probe в обработчике
        # отказов обязан быть best-effort — моделируем на самом чтении.
        if self.warning_check_error is not None and "hidden-resume-warning" in selector:
            raise self.warning_check_error
        found, text, count = self._present(selector)
        return {"found": found, "visible": found, "matchCount": count, "text": text}

    def click(self, selector: str, wait_for: dict | None = None, allow_apply: bool = False) -> dict:
        self.calls.append(
            (ACTION_CLICK, {"selector": selector, "waitFor": wait_for, "allowApply": allow_apply})
        )
        if "vacancy-response-link-top" in selector and "again" not in selector:
            if self.apply_click_error is not None:
                # #1224: навигирующий клик исполняется — вкладка уходит на
                # полную форму (факт видит только get_state()), ответ гибнет;
                # URL переключается перечиткой, не здесь (инъекция отстаёт).
                if self.nav_form_url is not None:
                    self.apply_clicked = True
                    self._nav_pending = True
                    self._nav_recheck_answered = False
                if self.geo_overlay_after_click:
                    # Ревью PR #1233: перехват гео-диалогом с потерянным
                    # ответом — клик ИСПОЛНЕН (съеден диалогом), census
                    # видит диалог только после кнопки отклика.
                    self.apply_clicked = True
                raise self.apply_click_error
            self.apply_clicked = True
            if self.modal_after_click:
                self.panel_open = False
        elif "relocation-warning-confirm" in selector:
            # #1251: подтверждение попапа переезда — МУТАЦИЯ профиля (#1132),
            # после клика hh.ru рендерит форму отклика (модалка).
            if self.relocation_click_error is not None:
                raise self.relocation_click_error
            self.relocation_confirm_clicked = True
            self.modal_after_click = True
        elif "resume-title" in selector:
            # Триггер пикера: открыть/закрыть панель. Close-клик (#1249) идёт
            # по карточке-контейнеру с :has(), не по триггеру.
            if ":has(" in selector:
                if self.close_click_error is not None:
                    raise self.close_click_error
                if self.panel_open and self.panel_closes:
                    self.panel_open = False
            elif self.panel_open and self.panel_closes:
                self.panel_open = False
            elif not self.panel_open:
                self.panel_open = True
        elif "magritte-select-option-" in selector:
            self.option_clicked = True
            if not self.option_click_lost:
                self.option_selected = True
        elif "add-cover-letter" in selector or "letter-toggle" in selector:
            if self.toggle_present:
                self.toggle_clicked = True
        elif "vacancy-response-submit" in selector:
            if self.submit_click_error is not None:
                raise self.submit_click_error
            self.submitted = True
        return {"clicked": True, "wait": {"met": self._wait_met(wait_for)}}

    def click_wait_met(self, selector: str, wait_for: dict, allow_apply: bool = False) -> bool:
        # Зеркало LiveChannel.click_wait_met: факт исполнения post-click условия.
        result = self.click(selector, wait_for=wait_for, allow_apply=allow_apply)
        return bool((result.get("wait") or {}).get("met", False))

    def _any_present(self, selector: str) -> bool:
        # CSS-композит («a, b») — OR по частям; _present матчит подстроки
        # одиночных селекторов и на составной строке выбирает первую ветку.
        return any(self._present(part.strip())[0] for part in selector.split(","))

    def wait(self, selector: str, state: str, timeout_ms: int) -> bool:
        self.calls.append(
            (ACTION_WAIT, {"selector": selector, "state": state, "timeoutMs": timeout_ms})
        )
        present = self._any_present(selector)
        return present if state == "visible" else not present

    def fill(self, selector: str, text: str) -> dict:
        self.calls.append((ACTION_FILL, {"selector": selector, "text": text}))
        if self.fill_error is not None:
            raise self.fill_error
        self.filled_text = text if self.fill_ok else None
        return {"filled": self.fill_ok, "length": len(text) if self.fill_ok else 0}

    def list_overlays(self) -> list[dict]:
        # Контракт LiveChannel.list_overlays(): развёрнутый список overlay-
        # словарей census (stage-1 ответ — один уровень, без обёрток).
        self.calls.append((ACTION_LIST_OVERLAYS, {}))
        if self.overlays_error is not None:
            raise self.overlays_error
        if self.overlays_late is not None:
            # Гонка монтажа #1231: первый снимок — домонтировочный (пустой),
            # последующие — с модалкой.
            self._census_reads += 1
            if self._census_reads == 1:
                return []
            return [dict(overlay) for overlay in self.overlays_late]
        result = [dict(overlay) for overlay in self.overlays]
        if self.geo_overlay_after_click and self.apply_clicked:
            # Гео-диалог монтируется ПЕРЕХВАТОМ клика (#1226) — в census
            # появляется только после кнопки отклика.
            result.append(dict(GEO_OVERLAY))
        if self.relocation_overlay_after_click and self.apply_clicked:
            # Попап переезда монтируется вместо формы (#1251) — в census
            # появляется только после кнопки отклика.
            result.append(dict(RELOCATION_OVERLAY))
        return result

    def dismiss_overlay(self, overlay_id: str) -> dict:
        if self.dismiss_error is not None:
            if self.dismiss_error.forwarded and self.dismiss_lost_effect:
                # response_lost с улетевшим кликом: эффект случился, ответ
                # потерян — канал отвечает ошибкой ПОСЛЕ применения эффекта.
                self._apply_dismiss(overlay_id)
            # Отказ исполнителя ДО клика (overlay_not_found/overlay_not_safe):
            # как у реального канала — PrimitiveError, состояние не меняется.
            raise self.dismiss_error
        self._apply_dismiss(overlay_id)
        return {
            "overlayId": overlay_id,
            "type": "modal",
            "disposition": "safe",
            "action": "clicked close control",
            "overlayGone": True,
            "elements": {"closeControls": 2},
        }

    def _apply_dismiss(self, overlay_id: str) -> None:
        self.dismissed_ids.append(overlay_id)
        # Модель боевого dismiss (#1218): модалка ушла, warning исчез,
        # перекрытые ею пикер/опция снова читаются.
        self.overlays = []
        self.hidden_warning = False
        self.option_present = True
        self.picker_present = True

    # -- модель DOM -----------------------------------------------------------

    def _present(self, selector: str) -> tuple[bool, str, int]:
        if "vacancy-response-link-top-again" in selector or "view-topic" in selector:
            return self.already, "", 1 if self.already else 0
        if "vacancy-response-link-top" in selector:
            return self.button_present, "", 1
        if "account-login-form" in selector:
            return self.login_found, "", 1 if self.login_found else 0
        if "task-body" in selector:
            return self.question_count > 0 and self._form_open(), "", self.question_count
        if "task-question" in selector:
            return (
                bool(self.question_count) and self._form_open(),
                self.question_text,
                self.question_count,
            )
        if "hidden-resume-warning" in selector:
            # #1214: collapsible внутри формы отклика; census-текст — требование
            # hh.ru поменять видимость (как в боевых дампах 2026-09-09).
            return (
                self.hidden_warning and (self._form_open() or not self.warning_needs_form),
                "поменяйте видимость резюме на «Видно всем работодателям»",
                1 if self.hidden_warning else 0,
            )
        if "resume-title" in selector:
            return self.picker_present and self._form_open(), "", 1
        if "aria-selected" in selector:
            # Факт выбора опции: aria-selected="true" через атрибутный матчинг.
            # Бой 2026-09-25: Magritte размонтирует drop-панель при закрытии —
            # опции (и их aria-selected) есть в DOM только при ОТКРЫТОЙ панели;
            # чтение после закрытия давало ложный «нет aria-selected».
            result = self.option_selected and self.panel_open
            if result and self.panel_auto_closes_after_select:
                # #1249: между подтверждением выбора и шагом закрытия hh.ru
                # сам схлопнул панель — чтение выбора было последним при
                # открытой панели.
                self.panel_open = False
            return result, "", 1
        if "magritte-select-option-" in selector:
            return self.option_present and self.panel_open, "", 1
        if "drop-base" in selector:
            return self.panel_open, "", 1
        if TEXTAREA in selector or "vacancy-response-form-letter-input" in selector:
            return self._textarea_visible(), "", 1
        if "add-cover-letter" in selector or "letter-toggle" in selector:
            return self.toggle_present and self._form_open() and not self._textarea_visible(), "", 1
        if "RESPONSE_MODAL_FORM_ID" in selector:
            # Модалка существует только в modal-shape: page-shape её не рендерит.
            return self.modal_after_click and self.apply_clicked, "", 1
        if "vacancy-response-submit" in selector:
            return self._form_open() and not self.submitted, "", 1
        if (
            SUBMIT_MARKER in selector
            or "vacancy-response-sent" in selector
            or "response-success" in selector
        ):
            return self.submitted and self.submit_markers, "", 1
        return False, "", 0

    def _form_open(self) -> bool:
        return (self.modal_after_click or self.page_form) and self.apply_clicked

    def _textarea_visible(self) -> bool:
        if not self._form_open():
            return False
        if self.page_form:
            # #1224 раунд 3: письмо свёрнуто — textarea в DOM нет, появляется
            # только после клика по letter-toggle.
            return not self.letter_collapsed_on_page_form or self.toggle_clicked
        if self.modal_after_click:
            return self.textarea_after_click or self.toggle_clicked
        return False

    def _wait_met(self, wait_for: dict | None) -> bool:
        if not wait_for:
            return True
        present = self._any_present(str(wait_for.get("selector", "")))
        return present if wait_for.get("state") == "visible" else not present


def _resume() -> ResumeConfig:
    return ResumeConfig(
        id="resume",
        resume_url=f"https://hh.ru/resume/{RESUME_ID}",
        search=SearchFilters(text="python"),
    )


def _vacancy() -> VacancyCard:
    return VacancyCard(vacancy_id=VACANCY_ID, title="Инженер", company="YADRO", url=VACANCY_URL)


def _run(channel: FakeFormChannel, *, dry_run: bool = False, verify=None, **kwargs):
    return apply_via_live(
        channel, _resume(), _vacancy(), "Здравствуйте!", dry_run, verify=verify, **kwargs
    )


def _verify_of(status: str):
    def verify(vacancy_id: str, resume_id: str):
        assert vacancy_id == VACANCY_ID and resume_id == RESUME_ID
        return Verdict(status)

    return verify


def _actions(channel: FakeFormChannel) -> list[str]:
    return [action for action, _payload in channel.calls]


def test_action_names_and_budgets_guard() -> None:
    # Страж контракта: таблица ACTION_* = ровно allowlist расширения
    # (content.js ACTION_ALLOWLIST / background.js RELAY_ACTIONS); бюджеты
    # умещаются в response_timeout сервера (30 с), иначе ответ канала
    # сгорает по таймауту.
    assert {
        ACTION_GET_STATE,
        ACTION_CHECK,
        ACTION_CLICK,
        ACTION_WAIT,
        ACTION_FILL,
        ACTION_LIST_OVERLAYS,
        ACTION_DISMISS_OVERLAY,
    } == {
        "get_page_state",
        "check_element",
        "click_element",
        "wait_element",
        "fill_element",
        "list_overlays",
        "dismiss_overlay",
    }
    assert max(FORM_WAIT_TIMEOUT_MS, PAGE_FORM_WAIT_TIMEOUT_MS, SUBMIT_WAIT_TIMEOUT_MS) < 30_000


def test_success_modal_path_maps_to_primitives() -> None:
    channel = FakeFormChannel()
    result = _run(channel, require_resume_select=False)

    assert (result.success, result.acted, result.uncertain, result.skipped) == (
        True,
        True,
        False,
        False,
    )
    assert "подтверждён" in result.reason
    # Клик кнопки отклика и submit идут с явной авторизацией apply-шага.
    clicks = [payload for action, payload in channel.calls if action == ACTION_CLICK]
    assert all(payload["allowApply"] for payload in clicks)
    assert channel.apply_clicked and channel.submitted
    assert channel.filled_text == "Здравствуйте!"
    # waitFor submit-клика — композит success-маркеров (только позитивные).
    submit_wait = clicks[-1]["waitFor"]
    assert SUBMIT_MARKER in submit_wait["selector"]
    assert "vacancy-response-link-top" not in submit_wait["selector"]
    assert submit_wait["timeoutMs"] == SUBMIT_WAIT_TIMEOUT_MS
    # Один клик на шаг: кнопка отклика, submit (пикер выключен — sole-resume).
    assert len(clicks) == 2


def test_dry_run_stops_before_any_click() -> None:
    channel = FakeFormChannel()
    result = _run(channel, dry_run=True, require_resume_select=True)

    assert (result.success, result.acted, result.skipped) == (True, False, False)
    assert "dry-run" in result.reason
    assert ACTION_CLICK not in _actions(channel)
    assert ACTION_FILL not in _actions(channel)


def test_wrong_url_and_login_fail_before_click() -> None:
    channel = FakeFormChannel(url="https://hh.ru/applicant/resumes")
    result = _run(channel)
    assert (result.success, result.acted) == (False, False)
    assert "не на странице вакансии" in result.reason

    channel = FakeFormChannel(login_found=True)
    result = _run(channel)
    assert (result.success, result.acted) == (False, False)
    assert "Сессия недействительна" in result.reason
    assert ACTION_CLICK not in _actions(channel)


def test_already_responded_marker_is_skip_not_fail() -> None:
    channel = FakeFormChannel(already=True)
    result = _run(channel)

    assert (result.success, result.skipped, result.acted) == (False, True, False)
    assert result.skip_reason == SKIP_REASONS.ALREADY_APPLIED
    assert ACTION_CLICK not in _actions(channel)


def test_missing_apply_button_fails_plain() -> None:
    channel = FakeFormChannel(button_present=False)
    result = _run(channel)

    assert (result.success, result.acted, result.uncertain) == (False, False, False)
    assert "кнопка отклика не найдена" in result.reason


def test_lookalike_host_fails_url_gate() -> None:
    # endswith("hh.ru") пропускал бы evil-hh.ru — гейт хоста строгий
    # (ровно hh.ru или поддомен), похожий домен не проходит до клика.
    channel = FakeFormChannel(url=f"https://evil-hh.ru/vacancy/{VACANCY_ID}")
    result = _run(channel)

    assert (result.success, result.acted) == (False, False)
    assert "не на странице вакансии" in result.reason


def test_page_shape_reached_when_modal_absent() -> None:
    # Модалки нет — hh.ru открыл полную страницу /applicant/vacancy_response.
    channel = FakeFormChannel(modal_after_click=False, page_form=True)
    result = _run(channel, require_resume_select=False)

    assert (result.success, result.acted) == (True, True)
    waits = [payload for action, payload in channel.calls if action == ACTION_WAIT]
    assert any(
        payload["timeoutMs"] == PAGE_FORM_WAIT_TIMEOUT_MS and "letter-input" in payload["selector"]
        for payload in waits
    )


def test_nav_click_race_continues_page_form_flow() -> None:
    # #1224 (бой 2026-09-25, BIV 137734840): клик кнопки отклика исполнился,
    # но синхронная навигация на полную форму убила контент-скрипт вместе с
    # ответом — исполнитель отдал content_script_unreachable (не-forwarded).
    # Перечитка вкладки видит форму — клик был, поток продолжается: textarea →
    # пикер → письмо → submit. Вакансия не сгорает в failed.
    channel = FakeFormChannel(
        modal_after_click=False,
        page_form=True,
        apply_click_error=PrimitiveError(
            "content_script_unreachable",
            "Receiving end does not exist",
            forwarded=False,
        ),
        nav_form_url=FORM_URL,
    )
    result = _run(channel, verify=_verify_of("found"), require_resume_select=True)

    assert result.success
    assert channel.apply_clicked and channel.submitted
    assert channel.option_selected
    states = [payload for action, payload in channel.calls if action == ACTION_GET_STATE]
    # Гейт вкладки + перечитка: первый вызов падает (инъекция отстаёт от
    # коммита навигации, бой 23:40), второй отвечает URL формы.
    assert len(states) == 3


def test_page_form_with_questions_and_collapsed_letter_is_has_questions_skip() -> None:
    # #1224 раунд 3 (бой 00:07, 137734840): полная форма с анкетой при
    # свёрнутом письме — textarea в DOM нет вовсе, ожидание одной textarea
    # никогда не распознало бы открытую форму. Композитный маркер (textarea,
    # пикер, task-body) открывает форму, и анкета уходит в легальный skip.
    channel = FakeFormChannel(
        modal_after_click=False,
        page_form=True,
        question_count=2,
        letter_collapsed_on_page_form=True,
    )
    result = _run(channel, verify=_verify_of("not_found"), require_resume_select=True)

    # Зеркало test_questions_skip_and_queue_channel_never_answers: сабмита
    # не было — acted чистый, мутации hh.ru нет.
    assert (result.success, result.acted, result.uncertain) == (False, False, False)
    assert result.skipped
    assert result.skip_reason == SKIP_REASONS.HAS_QUESTIONS
    assert channel.question_text in result.question_texts
    assert not channel.submitted


def test_nav_click_dead_tab_within_budget_still_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Регрессия fail-closed (#1224 раунд 2): вкладка, не ответившая за бюджет
    # перечитки (мёртвый канал, не навигация), — прежний отказ; ретраи не
    # превращают «нет факта» в продолжение. Бюджет ужат, чтобы тест не спал.
    from hhru_bot.live import scenarios as scenarios_module

    monkeypatch.setattr(scenarios_module, "TAB_RECHECK_BUDGET_S", 0.2)
    monkeypatch.setattr(scenarios_module, "TAB_RECHECK_DELAY_S", 0.05)
    channel = FakeFormChannel(
        apply_click_error=PrimitiveError(
            "content_script_unreachable",
            "Receiving end does not exist",
            forwarded=False,
        ),
        state_error_after_click=PrimitiveError(
            "content_script_unreachable",
            "Receiving end does not exist",
            forwarded=False,
        ),
    )
    result = _run(channel, verify=_verify_of("not_found"))

    assert (result.success, result.acted, result.uncertain) == (False, False, False)
    assert "клик по кнопке отклика не выполнен" in result.reason
    assert not channel.submitted


def test_button_click_unreachable_without_navigation_still_fails() -> None:
    # Регрессия классификации: тот же код при вкладке, оставшейся на
    # canonical (policy/цель/мёртвый канал), — прежний отказ «клик не
    # выполнен», acted=False; навигацию подменять нечему.
    channel = FakeFormChannel(
        apply_click_error=PrimitiveError(
            "content_script_unreachable",
            "Receiving end does not exist",
            forwarded=False,
        ),
    )
    result = _run(channel, verify=_verify_of("not_found"))

    assert (result.success, result.acted, result.uncertain) == (False, False, False)
    assert "клик по кнопке отклика не выполнен" in result.reason
    assert "content_script_unreachable" in result.reason
    assert not channel.submitted


def test_nav_click_response_lost_continues_page_form_flow() -> None:
    # Ревью PR #1225 (P1, тред 2): response_lost — документированный исход
    # навигирующего клика (background.js:123-132: команда дошла, ответ потерян —
    # страница ушла в навигацию). Прежний обработчик _ScenarioInterrupted сразу
    # финализировал серой зоной: verify not_found (открытие формы переговоров
    # не создаёт) хоронил живую открытую форму в failed. Перечитка вкладки
    # видит форму этой вакансии — клик исполнен, поток продолжается до success.
    channel = FakeFormChannel(
        modal_after_click=False,
        page_form=True,
        apply_click_error=PrimitiveError(
            "response_lost",
            "message port closed before a response was received",
            forwarded=True,
        ),
        nav_form_url=FORM_URL,
    )
    result = _run(channel, verify=_verify_of("found"), require_resume_select=True)

    assert result.success
    assert channel.apply_clicked and channel.submitted
    assert channel.option_selected


def test_response_lost_dead_tab_stays_uncertain(monkeypatch: pytest.MonkeyPatch) -> None:
    # Регрессия fail-closed: response_lost при непрочитаемой вкладке — прежний
    # исход серой зоны (acted=True, решает внешний verify #207); ретраи не
    # продолжают поток без факта формы. Бюджет ужат, чтобы тест не спал.
    from hhru_bot.live import scenarios as scenarios_module

    monkeypatch.setattr(scenarios_module, "TAB_RECHECK_BUDGET_S", 0.2)
    monkeypatch.setattr(scenarios_module, "TAB_RECHECK_DELAY_S", 0.05)
    channel = FakeFormChannel(
        apply_click_error=PrimitiveError(
            "response_lost",
            "message port closed before a response was received",
            forwarded=True,
        ),
        state_error_after_click=PrimitiveError(
            "content_script_unreachable",
            "Receiving end does not exist",
            forwarded=False,
        ),
    )
    result = _run(channel, verify=_verify_of("not_found"))

    # not_found: вердикт сайта снимает неопределённость, acted остаётся
    # (зеркало test_grey_zone_no_form_not_found_is_failed_not_uncertain).
    assert (result.success, result.acted, result.uncertain) == (False, True, False)
    assert "внешняя проверка: отклика в /applicant/negotiations нет" in result.reason
    assert not channel.submitted


def test_nav_click_to_other_vacancy_form_still_fails() -> None:
    # Ревью PR #1225 (P1): relayToTab посылает команду в ЛЮБУЮ активную
    # hh.ru-вкладку (background.js:109-121, tabId-привязки в протоколе нет) —
    # перечитка может прочитать чужую вкладку, уже стоящую на форме ДРУГОГО
    # отклика. vacancyId в query, не совпавший с целевой вакансией, не
    # доказывает исполнение нашего клика — прежний отказ, продолжения
    # (пикер → письмо → submit не туда) нет.
    channel = FakeFormChannel(
        apply_click_error=PrimitiveError(
            "content_script_unreachable",
            "Receiving end does not exist",
            forwarded=False,
        ),
        nav_form_url="https://hh.ru/applicant/vacancy_response?vacancyId=999999&hhtmFrom=vacancy",
    )
    result = _run(channel, verify=_verify_of("not_found"), require_resume_select=True)

    assert (result.success, result.acted, result.uncertain) == (False, False, False)
    assert "клик по кнопке отклика не выполнен" in result.reason
    assert not channel.submitted


def _grey_case(modal: bool, page: bool, verify, *, expect):
    channel = FakeFormChannel(modal_after_click=modal, page_form=page)
    result = _run(channel, verify=verify, require_resume_select=False)
    assert (result.success, result.acted, result.uncertain) == expect
    assert not channel.submitted
    return result, channel


def test_grey_zone_no_form_not_found_is_failed_not_uncertain() -> None:
    # one-click не ушёл (not_found): вердикт сайта снимает неопределённость,
    # acted остаётся (кнопка кликнута — пауза троттла заслужена).
    result, channel = _grey_case(False, False, _verify_of("not_found"), expect=(False, True, False))
    assert "отклика в /applicant/negotiations нет" in result.reason
    assert channel.verdicts == []


def test_grey_zone_no_form_found_reconciles_success() -> None:
    # one-click реально отправил отклик: внешний источник подтверждает success.
    result, _channel = _grey_case(False, False, _verify_of("found"), expect=(True, True, False))
    assert "подтвердила отклик" in result.reason


def test_grey_zone_no_form_indeterminate_is_uncertain() -> None:
    result, _channel = _grey_case(
        False, False, _verify_of("indeterminate"), expect=(False, True, True)
    )
    assert "исход неопределён" in result.reason


def test_grey_zone_without_verifier_is_uncertain_acting() -> None:
    result, _channel = _grey_case(False, False, None, expect=(False, True, True))


def test_questions_skip_and_queue_channel_never_answers() -> None:
    channel = FakeFormChannel(question_count=2)
    result = _run(channel, require_resume_select=False)

    assert (result.success, result.skipped, result.acted) == (False, True, False)
    assert result.skip_reason == SKIP_REASONS.HAS_QUESTIONS
    assert result.question_texts == ["Ваш опыт с LLM?"]
    assert channel.filled_text is None and not channel.submitted
    assert "вопросы в очередь" in result.reason


def test_geo_dialog_intercept_names_blocker_not_oneclick_guess() -> None:
    # #1226 (бои 10:04/11:15 2026-09-27): hh.ru перехватил клик гео-диалогом
    # «Ваш регион — Москва?» — прежний вердикт гадал «возможен one-click».
    # Перехват назван в overlay census; клик исполнен — серая зона, решает
    # внешний verify (not_found → failed+acted, вакансия повторопригодна).
    channel = FakeFormChannel(
        modal_after_click=False,
        page_form=False,
        geo_overlay_after_click=True,
    )
    result = _run(channel, verify=_verify_of("not_found"))

    assert (result.success, result.acted, result.uncertain) == (False, True, False)
    assert "гео-диалог региона перехватил клик" in result.reason
    assert "Ваш регион" in result.reason
    assert "one-click" not in result.reason
    assert not channel.submitted


def test_geo_dialog_persistent_before_click_fails_without_action() -> None:
    # #1226: диалог уже висит на странице (персистентный сеанс) — клик уйдёт
    # в перехват, честный отказ ДО действия: acted=False, повторопригодно.
    channel = FakeFormChannel(overlays=[dict(GEO_OVERLAY)])
    result = _run(channel)

    assert (result.success, result.acted, result.uncertain) == (False, False, False)
    assert "гео-диалог региона перехватит клик" in result.reason
    assert not channel.apply_clicked


def test_geo_dialog_mounting_late_refuses_before_click() -> None:
    # Гонка монтажа #1231 (relocation-класс #1135): модалка появляется
    # ПОСЛЕ первого чтения census — pre-click гейт выносит вердикт по
    # устаканившемуся снимку (второй проход её видит), а не по устаревшему
    # пустому: отказ ДО клика, вакансия не сгорает в серой зоне #207.
    channel = FakeFormChannel(overlays_late=[dict(GEO_OVERLAY)])
    result = _run(channel)

    assert (result.success, result.acted, result.uncertain) == (False, False, False)
    assert "гео-диалог региона перехватит клик" in result.reason
    assert not channel.apply_clicked


def test_geo_dialog_gate_precedes_dry_run_return() -> None:
    # Ревью PR #1233: порядок «гео-гейт ДО dry-run» ничем не закреплён —
    # перенос if dry_run: выше гейта молча вернул бы «план подтверждён» при
    # висящем диалоге (fail + exit 1 — намеренный fail-closed, #1149).
    channel = FakeFormChannel(overlays=[dict(GEO_OVERLAY)])
    result = _run(channel, dry_run=True)

    assert (result.success, result.acted) == (False, False)
    assert "гео-диалог региона перехватит клик" in result.reason
    assert "dry-run" not in result.reason


def test_geo_marker_ignores_non_modal_overlay() -> None:
    # Ревью PR #1233: маркер — plain substring census-текста; без гейта
    # type == modal тост/уведомление с «Ваш регион» отказывал бы каждый
    # apply до ручной чистки вкладки (прецедент #998 — 8 ложных «Городов»).
    toast = dict(GEO_OVERLAY, id="overlay-toast", type="toast")
    channel = FakeFormChannel(overlays=[toast])
    result = _run(channel, dry_run=True)

    assert (result.success, result.acted) == (True, False)
    assert "dry-run" in result.reason


def test_malformed_census_entry_does_not_crash_scenario() -> None:
    # Ревью PR #1233: битая запись census (расширение несовпадающей версии)
    # — не-dict в списке. Любой сбой census — прежний вердикт: AttributeError
    # не выбрасывается из apply_via_live, скан читает соседние dict.
    channel = FakeFormChannel(overlays=[dict(GEO_OVERLAY)])
    channel.list_overlays = lambda: ["мусор", dict(GEO_OVERLAY)]  # type: ignore[method-assign]
    result = _run(channel)

    assert (result.success, result.acted) == (False, False)
    assert "гео-диалог региона перехватит клик" in result.reason


def test_geo_dialog_named_when_click_interrupted_and_tab_stays() -> None:
    # Ревью PR #1233: forwarded-отказ клика + перечитка видит canonical URL —
    # _ScenarioInterrupted-ветка финализировала серой зоной без geo-атрибуции:
    # оператор искал «гео-диалог» в логах и не находил. Вердикт тот же
    # (решает verify #207), причина — названный блокер, не транспортная
    # догадка.
    channel = FakeFormChannel(
        modal_after_click=False,
        page_form=False,
        geo_overlay_after_click=True,
        apply_click_error=PrimitiveError("response_lost", "message port closed", forwarded=True),
    )
    result = _run(channel, verify=_verify_of("not_found"))

    assert (result.success, result.acted, result.uncertain) == (False, True, False)
    assert "гео-диалог региона перехватил клик" in result.reason
    assert "Ваш регион" in result.reason


def test_relocation_popup_without_flag_is_skip_with_census() -> None:
    # #1251 (бой 2026-10-09): попап переезда смонтировался вместо формы —
    # прежний вердикт гадал «возможен one-click». Без allow_relocation —
    # честный skip RELOCATION_NOT_ALLOWED (вакансия детерминированно
    # блокирована для аккаунта, симметрия CLI-пути #1135), финализированный
    # внешней сверкой #207 как post_navigation-блокер CLI-пути: not_found →
    # skip с census-строкой попапа, confirm НЕ кликается.
    channel = FakeFormChannel(
        modal_after_click=False,
        page_form=False,
        relocation_overlay_after_click=True,
    )
    result = _run(channel, verify=_verify_of("not_found"))

    assert result.skipped and result.skip_reason == SKIP_REASONS.RELOCATION_NOT_ALLOWED
    assert (result.success, result.acted, result.uncertain) == (False, False, False)
    assert "переезда" in result.reason
    assert "Вы откликаетесь на вакансию в другой стране" in result.reason
    assert "[relocation_confirm->unknown]" in result.reason
    assert not channel.relocation_confirm_clicked
    assert not channel.submitted


def test_relocation_skip_verify_found_reconciles_success() -> None:
    # #207: hh.ru мог принять отклик несмотря на попап (класс #207/YADRO) —
    # внешний источник главнее локального вердикта: success+acted.
    channel = FakeFormChannel(
        modal_after_click=False,
        page_form=False,
        relocation_overlay_after_click=True,
    )
    result = _run(channel, verify=_verify_of("found"))

    assert (result.success, result.acted, result.uncertain) == (True, True, False)
    assert not result.skipped
    assert not channel.relocation_confirm_clicked


def test_relocation_skip_verify_unreadable_is_uncertain_acting() -> None:
    # Внешняя проверка недоступна — fail-closed #176: uncertain+acted,
    # не skip (skip зарезервирован подтверждённым «отклика нет»).
    channel = FakeFormChannel(
        modal_after_click=False,
        page_form=False,
        relocation_overlay_after_click=True,
    )
    result = _run(channel, verify=_verify_of("indeterminate"))

    assert (result.success, result.acted, result.uncertain) == (False, True, True)
    assert not result.skipped


def test_relocation_skip_without_verifier_is_terminal_skip() -> None:
    # CLI-прецедент (_finalize_blocker): верификатора нет — skip-вердикт
    # блокера самостоятелен (census попапа доказывает перехват).
    channel = FakeFormChannel(
        modal_after_click=False,
        page_form=False,
        relocation_overlay_after_click=True,
    )
    result = _run(channel)

    assert result.skipped and result.skip_reason == SKIP_REASONS.RELOCATION_NOT_ALLOWED
    assert (result.acted, result.uncertain) == (False, False)


def test_relocation_confirm_click_with_flag_continues_to_submit() -> None:
    # #1251/#1132: allow_relocation → клик «Все равно откликнуться» (мутация
    # профиля, гейтится конфигом), форме даётся второй бюджет — флоу доходит
    # до submit, success несёт пометку о подтверждённом попапе (зеркало
    # pipeline._relocation_confirmed_suffix).
    channel = FakeFormChannel(
        modal_after_click=False,
        page_form=False,
        relocation_overlay_after_click=True,
    )
    result = _run(channel, verify=_verify_of("not_found"), allow_relocation=True)

    assert (result.success, result.acted, result.uncertain) == (True, True, False)
    assert channel.relocation_confirm_clicked
    assert channel.submitted and channel.filled_text == "Здравствуйте!"
    assert "попап переезда подтверждён кликом (#1135)" in result.reason


def test_relocation_confirm_click_without_form_after_is_grey_zone() -> None:
    # Форма не отрисовалась и после подтверждения — серая зона #207: мутация
    # была (клик confirm ушёл), решает внешний verify (not_found → failed
    # c acted, uncertain снят).
    channel = FakeFormChannel(
        modal_after_click=False,
        page_form=False,
        relocation_overlay_after_click=True,
        picker_present=False,
        toggle_present=False,
        textarea_after_click=False,
    )
    result = _run(channel, verify=_verify_of("not_found"), allow_relocation=True)

    assert channel.relocation_confirm_clicked
    assert (result.success, result.acted, result.uncertain) == (False, True, False)
    assert "не отрисовалась после подтверждения попапа переезда" in result.reason


def test_relocation_confirm_found_verify_carries_suffix() -> None:
    # Инвариант #1135 на found-реконсиляции (CLI: суффикс на ОБЕХ
    # success-точках, _finalize_blocker и _finalize_post_click_failure):
    # confirm кликнут, форма после него не отрисовалась, внешний verify
    # нашёл отклик — success-reason обязан нести пометку о подтверждённом
    # попапе, иначе срабатывание при включённом флаге невидимо в аудите.
    channel = FakeFormChannel(
        modal_after_click=False,
        page_form=False,
        relocation_overlay_after_click=True,
        picker_present=False,
        toggle_present=False,
        textarea_after_click=False,
    )
    result = _run(channel, verify=_verify_of("found"), allow_relocation=True)

    assert channel.relocation_confirm_clicked
    assert (result.success, result.acted, result.uncertain) == (True, True, False)
    assert "внешняя сверка подтвердила отклик" in result.reason
    assert "попап переезда подтверждён кликом (#1135)" in result.reason


def test_relocation_confirm_policy_refusal_keeps_site_verdict() -> None:
    # Старое расширение без #1251-даунгрейда: policy_refused на confirm —
    # «действия не было» (не-forwarded отказ), мутации профиля нет; вердикт
    # финализирует внешний verify.
    channel = FakeFormChannel(
        modal_after_click=False,
        page_form=False,
        relocation_overlay_after_click=True,
        relocation_click_error=PrimitiveError("policy_refused", "ambiguous", forwarded=False),
    )
    result = _run(channel, verify=_verify_of("not_found"), allow_relocation=True)

    assert not channel.relocation_confirm_clicked
    assert (result.success, result.acted, result.uncertain) == (False, False, False)
    assert "шаг формы не выполнен" in result.reason


def test_hidden_resume_warning_is_skip_with_human_reason() -> None:
    # Боевой случай #1214 (testing, 2026-09-23): скрытое резюме недоступно
    # в пикере формы, warning видимости в DOM. Вердикт — skip (vacancy не
    # «сгорает»), флаги чистые; клик по переключателю видимости — мутация,
    # не выполняется никогда.
    channel = FakeFormChannel(hidden_warning=True, option_present=False)
    result = _run(channel, verify=_verify_of("not_found"))

    assert (result.success, result.skipped, result.acted, result.uncertain) == (
        False,
        True,
        False,
        False,
    )
    assert result.skip_reason == SKIP_REASONS.RESUME_VISIBILITY
    assert "видимость" in result.reason and "вручную" in result.reason
    assert "поменяйте видимость резюме" in result.reason
    # Только клик кнопки отклика и триггера пикера: дальше формы не идём.
    clicks = [payload for action, payload in channel.calls if action == ACTION_CLICK]
    assert len(clicks) == 2
    assert channel.filled_text is None and not channel.submitted


def test_warning_absent_at_failed_selection_keeps_site_verdict() -> None:
    # Опции нет, но и warning нет: вердикт сайта ("нет в пикере"), не skip.
    channel = FakeFormChannel(option_present=False)
    result = _run(channel, verify=_verify_of("not_found"))

    assert (result.success, result.skipped, result.uncertain) == (False, False, False)
    assert "нет в пикере" in result.reason


def test_warning_present_but_selectable_resume_continues() -> None:
    # Ревью PR #1215 (P1): warning-узел бывает в DOM и при применимой вакансии
    # (зеркало apply/steps.py) — сам по себе он НЕ терминален. Пока выбор
    # резюме удаётся, flow продолжается до submit, warning даже не читается.
    channel = FakeFormChannel(hidden_warning=True)
    result = _run(channel, verify=_verify_of("found"))

    assert result.success
    assert channel.submitted  # flow дошёл до отправки, warning не помешал
    assert all(
        "hidden-resume-warning" not in payload["selector"]
        for action, payload in channel.calls
        if action == ACTION_CHECK
    )


def test_warning_present_without_picker_is_skip() -> None:
    # Вторая точка провала выбора: триггера пикера нет вовсе, warning есть —
    # тот же человеческий skip видимости.
    channel = FakeFormChannel(picker_present=False, hidden_warning=True)
    result = _run(channel, verify=_verify_of("not_found"))

    assert (result.skipped, result.acted, result.uncertain) == (True, False, False)
    assert result.skip_reason == SKIP_REASONS.RESUME_VISIBILITY


def test_visibility_modal_dismissed_flow_reaches_submit() -> None:
    # Боевой случай #1214/#1218: модалка «поменяйте видимость» поверх формы,
    # опция резюме недоступна. safe-overlay закрывается close-контролом —
    # warning исчезает, штатный флоу доходит до submit (пикер выбирает
    # публичное резюме). Переключатель видимости не кликается никем:
    # в calls только известные клики флоу.
    channel = FakeFormChannel(
        hidden_warning=True,
        option_present=False,
        overlays=[dict(VISIBILITY_OVERLAY)],
    )
    result = _run(channel, verify=_verify_of("found"))

    assert (result.success, result.acted, result.skipped) == (True, True, False)
    assert result.skip_reason == ""
    assert channel.dismissed_ids == ["overlay-1"]
    assert channel.submitted and channel.filled_text == "Здравствуйте!"
    clicks = [payload for action, payload in channel.calls if action == ACTION_CLICK]
    # Кнопка отклика → триггер(открыть) → опция → триггер(закрыть) → submit.
    assert len(clicks) == 5
    assert "vacancy-response-link-top" in clicks[0]["selector"]
    assert "vacancy-response-submit" in clicks[4]["selector"]


def test_visibility_modal_dismiss_returns_picker_trigger() -> None:
    # Вторая точка провала (#1218): триггера пикера нет, пока открыта модалка
    # видимости; dismiss возвращает форму — флоу продолжается до submit.
    channel = FakeFormChannel(
        picker_present=False,
        hidden_warning=True,
        overlays=[dict(VISIBILITY_OVERLAY)],
    )
    result = _run(channel, verify=_verify_of("found"))

    assert result.success and channel.submitted
    assert channel.dismissed_ids == ["overlay-1"]


def test_joint_dismissable_census_dismisses_visibility_not_foreign_modal() -> None:
    # Ревью PR #1239: совместный census [stale_contacts safe+close, видимость
    # safe+close] — владелец dismiss'а по приоритету записи (10 < 20):
    # закрывается видимость, warning перечитывается, штатный флоу до submit —
    # как на main, где dismiss матчил строго видимость. Чужая dismissable
    # модалка попытку не съедает.
    stale_overlay = {
        "id": "overlay-2",
        "type": "modal",
        "disposition": "safe",
        "closeControls": 1,
        "text": "Контакты в резюме могли устареть. Заменить на новые из профиля?",
    }
    channel = FakeFormChannel(
        hidden_warning=True,
        option_present=False,
        overlays=[stale_overlay, dict(VISIBILITY_OVERLAY)],
    )
    result = _run(channel, verify=_verify_of("found"))

    assert (result.success, result.acted, result.skipped) == (True, True, False)
    assert channel.dismissed_ids == ["overlay-1"]
    assert channel.submitted and channel.filled_text == "Здравствуйте!"


def test_visibility_modal_not_listed_is_skip_like_1216() -> None:
    # Overlay с текстом модалки не перечислен: dismiss не выполняется —
    # честный skip #1216 без изменений.
    channel = FakeFormChannel(
        hidden_warning=True,
        option_present=False,
        overlays=[],
    )
    result = _run(channel, verify=_verify_of("not_found"))

    assert (result.skipped, result.acted, result.uncertain) == (True, False, False)
    assert result.skip_reason == SKIP_REASONS.RESUME_VISIBILITY
    assert channel.dismissed_ids == []
    assert channel.filled_text is None and not channel.submitted


@pytest.mark.parametrize(
    "overlay_patch",
    [{"disposition": "ambiguous"}, {"closeControls": 0}],
    ids=["unsafe", "no-close-control"],
)
def test_visibility_overlay_unsafe_or_controlless_is_never_dismissed(
    overlay_patch: dict,
) -> None:
    # inner-узел модалки — ambiguous (боевой census 2026-09-23), узел без
    # close-контролов закрывать нечем: dismiss'у не подлежат. Сценарий даже
    # не пытается (жёсткий гейт у исполнителя, но попыток быть не должно
    # вовсе) — skip #1216.
    channel = FakeFormChannel(
        hidden_warning=True,
        option_present=False,
        overlays=[{**VISIBILITY_OVERLAY, **overlay_patch}],
    )
    result = _run(channel, verify=_verify_of("not_found"))

    assert (result.skipped, result.acted) == (True, False)
    assert result.skip_reason == SKIP_REASONS.RESUME_VISIBILITY
    assert channel.dismissed_ids == []


@pytest.mark.parametrize("forwarded", [False, True], ids=["refused", "response-lost"])
def test_visibility_dismiss_failure_is_skip_not_fail(forwarded: bool) -> None:
    # Отказ dismiss'а (executor/канал) — НЕ ошибка сценария: после ЛЮБОЙ
    # сделанной попытки warning перечитывается; здесь моделируется «эффекта
    # не было» — warning остался, решает прежний skip #1216, флаги чистые.
    channel = FakeFormChannel(
        hidden_warning=True,
        option_present=False,
        overlays=[dict(VISIBILITY_OVERLAY)],
        dismiss_error=PrimitiveError("overlay_not_found", "", forwarded=forwarded),
    )
    result = _run(channel, verify=_verify_of("not_found"))

    assert (result.skipped, result.acted, result.uncertain) == (True, False, False)
    assert result.skip_reason == SKIP_REASONS.RESUME_VISIBILITY
    assert not channel.submitted


def test_visibility_dismiss_response_lost_but_modal_gone_continues() -> None:
    # Ревью #1219 (#176-семантика): response_lost — ответ dismiss'а потерян,
    # но close-клик мог уйти и модалка закрылась. Перечитка warning'а после
    # ЛЮБОЙ сделанной попытки dismiss это ловит: флоу продолжается до submit,
    # vacancy не уходит в лишний skip с «поменяйте видимость вручную».
    channel = FakeFormChannel(
        hidden_warning=True,
        option_present=False,
        overlays=[dict(VISIBILITY_OVERLAY)],
        dismiss_error=PrimitiveError("response_lost", "", forwarded=True),
        dismiss_lost_effect=True,
    )
    result = _run(channel, verify=_verify_of("not_found"))

    assert (result.success, result.acted, result.skipped) == (True, True, False)
    assert result.skip_reason == ""
    assert channel.dismissed_ids == ["overlay-1"]
    assert channel.submitted and channel.filled_text == "Здравствуйте!"


def test_policy_refusal_inside_visibility_modal_is_skip() -> None:
    # Бой 2026-09-23 (#1214): policy_refused на шаге ВНУТРИ модалки видимости
    # приходит раньше чекпоинтов пикера — warning на форме переводит отказ
    # в честный skip (переключатель видимости — мутация, не кликается).
    channel = FakeFormChannel(
        hidden_warning=True,
        fill_error=PrimitiveError(
            "policy_refused", "ambiguous; overlay=modal/None", forwarded=False
        ),
    )
    result = _run(channel, require_resume_select=False, verify=_verify_of("not_found"))

    assert (result.skipped, result.acted, result.uncertain) == (True, False, False)
    assert result.skip_reason == SKIP_REASONS.RESUME_VISIBILITY
    assert "видимость" in result.reason and "вручную" in result.reason
    assert channel.filled_text is None and not channel.submitted


def test_forwarded_interruption_keeps_grey_zone_despite_warning() -> None:
    # Ревью PR #1216: forwarded-исход (включая response_lost submit-клика)
    # не превращается в acted=False skip даже при warning на форме — отклик
    # мог дойти до hh.ru (#176/#207), решает внешний источник серой зоны.
    # Warning при этом не читается вовсе.
    channel = FakeFormChannel(
        hidden_warning=True,
        fill_error=PrimitiveError("response_lost", "ответ потерян", forwarded=True),
    )
    result = _run(channel, require_resume_select=False, verify=_verify_of("not_found"))

    assert (result.success, result.skipped, result.acted, result.uncertain) == (
        False,
        False,
        True,
        False,
    )
    assert result.skip_reason == ""
    assert "внешняя проверка" in result.reason
    assert all(
        "hidden-resume-warning" not in payload["selector"]
        for action, payload in channel.calls
        if action == ACTION_CHECK
    )


@pytest.mark.parametrize(
    "probe_error",
    [
        PrimitiveError("timeout", "нет ответа", forwarded=True),
        PrimitiveError("policy_refused", "ambiguous", forwarded=False),
    ],
    ids=["forwarded-timeout", "refused-read"],
)
def test_warning_probe_failure_degrades_to_site_verdict(probe_error: PrimitiveError) -> None:
    # Ревью PR #1216: probe warning'а в обработчике отказов best-effort —
    # отказ чтения не выходит из apply_via_live исключением (исключение из
    # except-блока соседними ветками не ловится), решает прежний вердикт.
    channel = FakeFormChannel(
        hidden_warning=True,
        fill_error=PrimitiveError("policy_refused", "ambiguous", forwarded=False),
        warning_check_error=probe_error,
    )
    result = _run(channel, require_resume_select=False, verify=_verify_of("not_found"))

    assert (result.success, result.skipped, result.acted, result.uncertain) == (
        False,
        False,
        False,
        False,
    )
    assert "шаг формы не выполнен" in result.reason
    assert not channel.submitted


def test_warning_before_form_open_gets_honest_skip_not_crash() -> None:
    # Ревью PR #1216 round 2: warning-узел бывает в DOM и ДО открытия формы
    # (#1215 — свёрнутый узел при применимой вакансии). Не-forwarded отказ
    # клика кнопки отклика при таком узле не должен поднимать NameError из
    # ещё не исполненного def dismiss-хелпера — probe best-effort находит
    # warning и возвращает честный skip, флаги чистые.
    channel = FakeFormChannel(
        hidden_warning=True,
        warning_needs_form=False,
        apply_click_error=PrimitiveError("policy_refused", "dangerous", forwarded=False),
    )
    result = _run(channel, verify=_verify_of("not_found"))

    assert (result.success, result.skipped, result.acted, result.uncertain) == (
        False,
        True,
        False,
        False,
    )
    assert result.skip_reason == SKIP_REASONS.RESUME_VISIBILITY
    assert channel.dismissed_ids == []


def test_placeholder_resume_url_verdict_goes_through_result() -> None:
    # Ревью PR #1237: _result зовёт census-хелперы, чьи def стояли ниже
    # плейсхолдерной ветки — вызов до их def ронял ветку NameError вместо
    # честного [FAIL]-вердикта. Гард: плейсхолдер проходит через _result
    # (census в payload, если канал жив), а не traceback.
    resume = ResumeConfig(
        id="resume",
        resume_url="https://hh.ru/resume/XXXXXXXX",
        search=SearchFilters(text="python"),
    )
    result = apply_via_live(FakeFormChannel(), resume, _vacancy(), "Здравствуйте!", False)

    assert result.success is False
    assert "плейсхолдер resume_url" in result.reason
    # Канал жив — census подтверждённо пуст, вердикт всё равно отказной.
    assert result.overlay_census == []


def test_refusal_attaches_overlay_census() -> None:
    # Бой 2026-09-24 (#1220): policy_refused называет только ВЕРХНИЙ overlay
    # клика, соседние остаются неназванными, а состояние модалки «пассивно
    # невоспроизводимо». Обработчик отказов достраивает census list_overlays
    # (id/type/disposition/closeControls/текст) — следующий бой сам назовёт
    # каждый overlay, без отдельного census-скрипта.
    channel = FakeFormChannel(
        fill_error=PrimitiveError("policy_refused", "ambiguous", forwarded=False),
        overlays=[
            {
                "id": "overlay-3",
                "type": "modal",
                "disposition": "ambiguous",
                "closeControls": 0,
                "text": "Тестировщик 180 000 ₽",
            },
            {
                "id": "overlay-4",
                "type": "notification",
                "disposition": "safe",
                "closeControls": 1,
                "text": "Рекомендуете ли вы своего работодателя?",
            },
        ],
    )
    result = _run(channel, require_resume_select=False, verify=_verify_of("not_found"))

    assert (
        "оверлеи: overlay-3 modal/ambiguous close=0: Тестировщик 180 000 ₽ | "
        "overlay-4 notification/safe close=1: Рекомендуете ли вы своего работодателя?"
    ) in result.reason
    assert (result.acted, result.uncertain) == (False, False)


def test_refusal_census_annotates_known_modals_from_registry() -> None:
    # #1229: матчинг реестра при отказах — census-строка известной модалки
    # помечается [name->action] (запись каталога и её действие), незнакомый
    # overlay остаётся без пометки. Матч по census сам действий не выполняет:
    # dismiss/skip решает data-qa-якорь warning'а, здесь hidden_warning=False.
    channel = FakeFormChannel(
        fill_error=PrimitiveError("policy_refused", "ambiguous", forwarded=False),
        overlays=[
            dict(VISIBILITY_OVERLAY),
            dict(GEO_OVERLAY),
            {
                "id": "overlay-5",
                "type": "modal",
                "disposition": "safe",
                "closeControls": 1,
                "text": "Контакты в резюме могли устареть. Заменить на новые из профиля?",
            },
            {
                "id": "overlay-6",
                "type": "modal",
                "disposition": "ambiguous",
                "closeControls": 0,
                "text": "Тестировщик 180 000 ₽",
            },
        ],
    )
    result = _run(channel, require_resume_select=False, verify=_verify_of("not_found"))

    assert "[resume_visibility->skip]" in result.reason
    assert "[geo_region->unknown]" in result.reason
    assert "[stale_contacts->dismiss]" in result.reason
    # overlay-6 в census последний: строка без пометки завершает и reason.
    assert result.reason.endswith("overlay-6 modal/ambiguous close=0: Тестировщик 180 000 ₽")
    # Матч по census не триггерит действий: dismiss не звался, verdict прежний.
    assert channel.dismissed_ids == []
    assert (result.skipped, result.acted, result.uncertain) == (False, False, False)


def test_refusal_census_without_overlays_and_dead_channel() -> None:
    # Пустой реестр и мёртвый канал — суффикс деградирует, вердикт прежний
    # (best-effort, ревью PR #1216: отказ probe не выходит из обработчика).
    channel = FakeFormChannel(
        fill_error=PrimitiveError("policy_refused", "ambiguous", forwarded=False)
    )
    result = _run(channel, require_resume_select=False, verify=_verify_of("not_found"))
    # Сборка в _result (#1228): census-суффикс замыкает reason ПОСЛЕ текста
    # внешней проверки — инвариант «census в конце каждого отказа».
    assert result.reason.endswith("; оверлеи: нет")
    # Пустой реестр — это ПОДТВЕРЖДЁННО пустой census в payload (#1228),
    # не отсутствие census.
    assert result.overlay_census == []

    dead = FakeFormChannel(
        fill_error=PrimitiveError("policy_refused", "ambiguous", forwarded=False),
        overlays_error=PrimitiveError("client_disconnected", "обрыв", forwarded=False),
    )
    result = _run(dead, require_resume_select=False, verify=_verify_of("not_found"))
    assert "шаг формы не выполнен" in result.reason
    assert "оверлеи" not in result.reason
    assert result.overlay_census is None
    assert (result.acted, result.uncertain) == (False, False)


def test_every_refusal_verdict_carries_census_in_payload() -> None:
    # #1228: census — инвариант КАЖДОГО отказного вердикта live-канала
    # (policy_refused/refused, response_lost, fail), собирается единой точкой
    # _result, а не достройкой в отдельных обработчиках. Гард: отказной
    # вердикт при живом census без overlay_census в payload роняет сюиту —
    # новый отказной выход мимо общей точки ловится здесь.
    refusal_cases = [
        (
            "policy_refused исполнителя",
            FakeFormChannel(
                fill_error=PrimitiveError("policy_refused", "ambiguous", forwarded=False)
            ),
        ),
        (
            "response_lost клика кнопки отклика",
            FakeFormChannel(
                apply_click_error=PrimitiveError("response_lost", "port closed", forwarded=True)
            ),
        ),
        (
            "fail: форма не отрисовалась после клика",
            FakeFormChannel(modal_after_click=False),
        ),
        (
            "response_lost submit-клика",
            FakeFormChannel(
                submit_click_error=PrimitiveError("response_lost", "port closed", forwarded=True)
            ),
        ),
    ]
    for name, channel in refusal_cases:
        result = _run(channel, require_resume_select=False, verify=_verify_of("not_found"))
        assert not result.success, name
        assert result.overlay_census is not None, f"{name}: отказной вердикт без census в payload"


# --- Единая точка решения overlay-policy (#1230): resolve_overlay_action. ----


def test_resolve_refuses_named_unknown_modal_dominating_dismiss() -> None:
    # Честный refuse не деградирует (#1230): unknown-запись на modal-узле
    # (гео-диалог) отказывает, даже когда рядом в census есть dismissable
    # safe-overlay — опасный оверлей не маскируется соседним.
    verdict = resolve_overlay_action([dict(VISIBILITY_OVERLAY), dict(GEO_OVERLAY)])

    assert verdict.action == VERDICT_REFUSE
    assert verdict.record is GEO_REGION_MODAL
    assert verdict.overlay is not None and verdict.overlay["id"] == "overlay-9"


def test_resolve_unknown_marker_off_modal_is_continue() -> None:
    # Гейт type == modal (ревью PR #1233) живёт в общем механизме: тост с
    # маркером гео-диалога refuse не даёт — прецедент #998 (8 ложных
    # «Городов»).
    toast = dict(GEO_OVERLAY, id="overlay-toast", type="toast")
    verdict = resolve_overlay_action([toast])

    assert verdict.action == ACTION_CONTINUE
    assert verdict.record is None and verdict.overlay is None


def test_resolve_refuses_hh_pro_promo_modal() -> None:
    # #1242: промо-модалка hh PRO опознана реестром, но действий у записи нет
    # (кнопка подписки — финансовая мутация, крестик не подтверждён) — узел
    # apply_step из боевого дампа даёт честный refuse с именованной записью,
    # не continue незнакомца и не выдуманный dismiss.
    verdict = resolve_overlay_action([dict(HH_PRO_OVERLAY)])

    assert verdict.action == VERDICT_REFUSE
    assert verdict.record is HH_PRO_PROMO_MODAL
    assert verdict.overlay is not None and verdict.overlay["id"] == "overlay-12"


def test_resolve_unmatched_census_is_continue() -> None:
    # Записи нет — действия нет (#1229): незнакомый оверлей не отказ и не
    # dismiss; клик-семантика остаётся исполнителю (allowApply #1221, верхний
    # matching-предок #1215 в CLI не дублируются).
    stranger = {
        "id": "overlay-6",
        "type": "modal",
        "disposition": "ambiguous",
        "closeControls": 0,
        "text": "Тестировщик 180 000 ₽",
    }
    for census in ([stranger], [], None):
        verdict = resolve_overlay_action(census)
        assert verdict.action == ACTION_CONTINUE
        assert verdict.record is None and verdict.overlay is None


def test_resolve_visibility_dismiss_then_skip_by_gates() -> None:
    # #1218/#1216: dismissable узел (safe+close) — вердикт dismiss (сценарий
    # закроет и перепроверит warning data-qa); ambiguous/без close-контролов —
    # терминальный skip записи.
    verdict = resolve_overlay_action([dict(VISIBILITY_OVERLAY)])
    assert verdict.action == ACTION_DISMISS
    assert verdict.record is VISIBILITY_MODAL
    assert verdict.overlay is not None and verdict.overlay["id"] == "overlay-1"

    for patch in ({"disposition": "ambiguous"}, {"closeControls": 0}):
        verdict = resolve_overlay_action([{**VISIBILITY_OVERLAY, **patch}])
        assert verdict.action == ACTION_SKIP
        assert verdict.record is VISIBILITY_MODAL


def test_resolve_picks_safe_ancestor_over_ambiguous_inner() -> None:
    # #1215: семейство модалки в census идёт узлами (outer safe / inner
    # ambiguous) — dismiss-вердикт берёт safe-предка, ambiguous-inner
    # не подлежит закрытию в любом порядке census.
    inner = dict(VISIBILITY_OVERLAY, id="overlay-1-inner", disposition="ambiguous", closeControls=0)
    for census in ([inner, dict(VISIBILITY_OVERLAY)], [dict(VISIBILITY_OVERLAY), inner]):
        verdict = resolve_overlay_action(census)
        assert verdict.action == ACTION_DISMISS
        assert verdict.overlay is not None and verdict.overlay["id"] == "overlay-1"


def test_resolve_dismiss_owner_is_min_priority_record() -> None:
    # Ревью PR #1239: владелец dismiss'а при совместном dismissable-census —
    # запись с минимальным priority (равные — первый в census), а не первый
    # узел census: видимость (10) бьёт stale_contacts (20) в любом порядке.
    stale_overlay = {
        "id": "overlay-2",
        "type": "modal",
        "disposition": "safe",
        "closeControls": 1,
        "text": "Контакты в резюме могли устареть. Заменить на новые из профиля?",
    }
    for census in (
        [stale_overlay, dict(VISIBILITY_OVERLAY)],
        [dict(VISIBILITY_OVERLAY), stale_overlay],
    ):
        verdict = resolve_overlay_action(census)
        assert verdict.action == ACTION_DISMISS
        assert verdict.record is VISIBILITY_MODAL
        assert verdict.overlay is not None and verdict.overlay["id"] == "overlay-1"


def test_resolve_apply_overlays_stay_executor_side() -> None:
    # allowApply (#1221) и вердикт клика (#1215) — исполнительная семантика
    # расширения: apply-оверлеи (форма отклика, пикер-панель) в реестре не
    # значатся, общий механизм их не интерпретирует и клик-разрешений
    # не выдаёт — даже safe-узел без записи не становится dismiss.
    apply_modal = {
        "id": "overlay-a",
        "type": "modal",
        "disposition": "safe",
        "closeControls": 2,
        "text": "QA Engineer Тестировщик ПО 180 000 ₽",
    }
    picker = dict(
        GEO_OVERLAY,
        id="overlay-p",
        text="QA Engineer Тестировщик ПО (Python, автотесты) 180 000 ₽",
        disposition="ambiguous",
    )
    verdict = resolve_overlay_action([apply_modal, picker])

    assert verdict.action == ACTION_CONTINUE


def test_resolve_honors_custom_registry_actions() -> None:
    # Функция читает переданный реестр (#1230 — сигнатура с registry):
    # skip/dismiss/unknown-записи дают свои вердикты — страж будущих записей,
    # а не только текущего кортежа.
    dismiss_record = ModalRecord(
        name="banner",
        mutation=MUTATION_NONE,
        action=ACTION_DISMISS,
        priority=1,
        text_marker="закройте баннер",
    )
    skip_record = ModalRecord(
        name="wall",
        mutation=MUTATION_PROFILE,
        action=ACTION_SKIP,
        priority=2,
        text_marker="аккаунт заблокирован",
        skip_reason="account_blocked",
    )
    unknown_record = ModalRecord(
        name="odd",
        mutation=MUTATION_EXTERNAL,
        action=ACTION_UNKNOWN,
        priority=3,
        text_marker="странная модалка",
    )
    registry = (dismiss_record, skip_record, unknown_record)

    banner = {
        "id": "b",
        "type": "modal",
        "disposition": "safe",
        "closeControls": 1,
        "text": "закройте баннер, пожалуйста",
    }
    verdict = resolve_overlay_action([banner], registry)
    assert verdict.action == ACTION_DISMISS and verdict.record is dismiss_record

    # skip-запись на dismissable узле — тоже dismiss (закрыть и перепроверить
    # якорь потребителя, как у видимости #1218); без гейта — терминальный skip.
    wall = {
        "id": "w",
        "type": "modal",
        "disposition": "safe",
        "closeControls": 1,
        "text": "аккаунт заблокирован навсегда",
    }
    verdict = resolve_overlay_action([wall], registry)
    assert verdict.action == ACTION_DISMISS and verdict.record is skip_record
    verdict = resolve_overlay_action([dict(wall, disposition="ambiguous")], registry)
    assert verdict.action == ACTION_SKIP and verdict.record is skip_record

    odd = {
        "id": "o",
        "type": "modal",
        "disposition": "ambiguous",
        "closeControls": 0,
        "text": "странная модалка без выхода",
    }
    verdict = resolve_overlay_action([odd], registry)
    assert verdict.action == VERDICT_REFUSE and verdict.record is unknown_record


def test_resolve_ignores_malformed_census_entries() -> None:
    # Битая запись census (не-dict) не роняет скан — соседний dict решает
    # (прецедент ревью PR #1233); защита прямым вызовам resolve, канал
    # фильтрует раньше (_overlays_best_effort).
    verdict = resolve_overlay_action(["мусор", dict(GEO_OVERLAY)])  # type: ignore[list-item]

    assert verdict.action == VERDICT_REFUSE


def test_policy_detail_prints_overlay_text() -> None:
    # #1214 DX: текст оверлея уже приходит в policy-payload (classify кладёт
    # text ≤500), но печатался только type/disposition — оператор не видел
    # ЧТО его блокирует.
    from hhru_bot.live.scenarios import _policy_detail

    detail = _policy_detail(
        {
            "reason": "ambiguous",
            "overlay": {
                "type": "modal",
                "disposition": None,
                "text": "Чтобы откликнуться на эту вакансию, поменяйте видимость резюме на «Видно всем работодателям»",
            },
        }
    )
    assert "ambiguous" in detail and "overlay=modal/None" in detail
    assert "поменяйте видимость резюме" in detail


def test_picker_option_missing_blocks_submit() -> None:
    channel = FakeFormChannel(option_present=False)
    result = _run(channel, verify=_verify_of("not_found"))

    assert (result.success, result.uncertain) == (False, False)
    assert "нет в пикере" in result.reason
    assert not channel.submitted


def test_panel_unclosable_still_submits_with_marked_reason() -> None:
    # #1249 (4 боя 2026-10-09): панель не закрывается синтетическим кликом ни
    # по какому узлу (Magritte Drop ждёт trusted pointerdown). Требование
    # «закрыть перед submit» выросло из hit-testing'а РЕАЛЬНОГО клика —
    # click_element бьёт в цель напрямую, поэтому незакрываемая панель не
    # отказ: submit идёт, факт помечается в reason. Арбитр — внешний verify.
    channel = FakeFormChannel(panel_closes=False)
    result = _run(channel, verify=_verify_of("found"))

    assert result.success and channel.submitted
    assert "панель пикера осталась открытой" in result.reason


def test_panel_open_grey_zone_reason_mentions_panel() -> None:
    # Ревью PR #1250 (мелкое DX): серая зона после submit-клика тоже несёт
    # факт открытой панели — боевой разбор не путает «submit упёрся в панель»
    # и «маркер не отрисовался».
    channel = FakeFormChannel(panel_closes=False, submit_markers=False)
    result = _run(channel, verify=_verify_of("indeterminate"))

    assert result.uncertain and result.acted
    assert "панель пикера оставалась открытой" in result.reason


def test_panel_auto_closed_after_select_skips_reclick() -> None:
    # #1249 (бой 2026-10-09, вак. 137661057): hh.ru схлопнул панель сам после
    # выбора — слепой клик-закрытие РЕОТКРЫЛ её, submit остался перекрыт.
    # Закрытие только по факту открытой панели: перечитка сказала «нет» —
    # клика по триггеру нет вовсе, submit доступен.
    channel = FakeFormChannel(panel_auto_closes_after_select=True)
    result = _run(channel, verify=_verify_of("found"))

    assert result.success
    trigger_clicks = [
        payload
        for action, payload in channel.calls
        if action == ACTION_CLICK and "resume-title" in payload["selector"]
    ]
    # Единственный клик по триггеру — открытие панели перед выбором.
    assert len(trigger_clicks) == 1
    assert trigger_clicks[0]["waitFor"]["state"] == "visible"
    assert channel.submitted


def test_panel_open_after_select_still_reclicked_closed() -> None:
    # Панель осталась открытой (задокументированный #207-shape) — закрытие
    # повторным кликом работает как раньше; перечитка не отменяет его.
    channel = FakeFormChannel()
    result = _run(channel, verify=_verify_of("found"))

    assert result.success
    trigger_clicks = [
        payload
        for action, payload in channel.calls
        if action == ACTION_CLICK and "resume-title" in payload["selector"]
    ]
    assert len(trigger_clicks) == 2
    assert channel.submitted


def test_panel_close_click_executor_error_still_submits() -> None:
    # Ревью PR #1250: отказ исполнителя на самом close-клике (не-forwarded
    # PrimitiveError — element_not_found на не-div контейнере второго shape /
    # ambiguous_target мульти-матча :has()) — тот же best-effort, а не
    # терминальный отказ вакансии: выбор подтверждён, submit идёт, факт в
    # reason. Арбитр — внешний verify.
    channel = FakeFormChannel(
        close_click_error=PrimitiveError(
            "element_not_found",
            "div[role='button']:has([data-qa='resume-title'])",
            forwarded=False,
        )
    )
    result = _run(channel, verify=_verify_of("found"))

    assert result.success and channel.submitted
    assert "панель пикера осталась открытой" in result.reason


def test_picker_flow_clicks_option_and_closes_panel() -> None:
    channel = FakeFormChannel()
    result = _run(channel, verify=_verify_of("found"))

    assert result.success
    clicks = [payload for action, payload in channel.calls if action == ACTION_CLICK]
    # Кнопка отклика → триггер(открыть) → опция → триггер(закрыть) → submit.
    assert "vacancy-response-link-top" in clicks[0]["selector"]
    assert "resume-title" in clicks[1]["selector"]
    assert f"magritte-select-option-{RESUME_ID}" in clicks[2]["selector"]
    assert "resume-title" in clicks[3]["selector"]
    close_wait = clicks[3]["waitFor"]
    assert close_wait["state"] == "hidden" and "drop-base" in close_wait["selector"]


def test_sole_resume_account_skips_picker() -> None:
    channel = FakeFormChannel(picker_present=False)
    result = _run(channel, require_resume_select=False)
    assert result.success
    assert not any(
        "resume-title" in payload["selector"] for a, payload in channel.calls if a == ACTION_CHECK
    )


def test_letter_toggle_expanded_when_textarea_absent() -> None:
    channel = FakeFormChannel(textarea_after_click=False)
    result = _run(channel, require_resume_select=False)

    assert (result.success, channel.filled_text) == (True, "Здравствуйте!")
    assert channel.toggle_clicked


def test_no_textarea_anywhere_is_fail_closed_before_submit() -> None:
    # Ни textarea, ни тоггла: отклик без письма не отправляем — fail-closed
    # ДО submit, финализирует внешний источник.
    channel = FakeFormChannel(textarea_after_click=False, toggle_present=False)
    result = _run(channel, verify=_verify_of("not_found"))

    assert (result.success, result.uncertain) == (False, False)
    assert "fail-closed" in result.reason
    assert not channel.submitted and channel.filled_text is None


def test_fill_read_back_mismatch_blocks_submit() -> None:
    channel = FakeFormChannel(fill_ok=False)
    result = _run(channel, verify=_verify_of("not_found"))

    assert (result.success, result.uncertain) == (False, False)
    assert "read-back" in result.reason
    assert not channel.submitted


def test_fill_refusal_keeps_flags_clean() -> None:
    # Не-forwarded отказ записи (оба textarea в DOM → ambiguous): hh.ru ничего
    # не получил — флаги чистые, решает вердикт сайта, а не acted+uncertain.
    channel = FakeFormChannel(
        fill_error=PrimitiveError("ambiguous_target", "2 совпадения", forwarded=False)
    )
    result = _run(channel, verify=_verify_of("not_found"))

    assert (result.success, result.acted, result.uncertain) == (False, False, False)
    assert not channel.submitted and channel.filled_text is None


def test_unconfirmed_resume_selection_blocks_submit() -> None:
    # Клик по опции потерялся (окно гидрации #858): aria-selected не появится —
    # submit запрещён, решает внешний источник (иначе hh.ru приложил бы
    # дефолтное резюме, 11/11 боевых фактов #1144).
    channel = FakeFormChannel(option_click_lost=True)
    result = _run(channel, verify=_verify_of("not_found"))

    assert (result.success, result.acted) == (False, False)
    assert "не подтверждён" in result.reason
    assert not channel.submitted


def test_selection_confirmed_by_aria_selected_read() -> None:
    # Факт выбора читается атрибутным селектором до submit — клик по опции и
    # скрытие панели выбор не доказывают.
    channel = FakeFormChannel()
    result = _run(channel, verify=_verify_of("found"))

    assert result.success
    checks = [
        str(payload.get("selector", ""))
        for action, payload in channel.calls
        if action == ACTION_CHECK
    ]
    # Факт выбора читается атрибутным матчингом aria-selected на опции.
    assert f"[data-qa='magritte-select-option-{RESUME_ID}'][aria-selected='true']" in checks


def test_submit_channel_death_is_uncertain_acting() -> None:
    # Отказ канала при submit (#176): команда ушла в браузер — acted+uncertain;
    # внешний not_found снимает неопределённость, но acted остаётся.
    channel = FakeFormChannel(
        submit_click_error=PrimitiveError("timeout", "нет ответа", forwarded=True)
    )
    result = _run(channel, verify=_verify_of("not_found"))
    assert (result.success, result.acted, result.uncertain) == (False, True, False)

    channel = FakeFormChannel(
        submit_click_error=PrimitiveError("timeout", "нет ответа", forwarded=True)
    )
    result = _run(channel, verify=None)
    assert (result.acted, result.uncertain) == (True, True)
    assert "исход неопределён" in result.reason


def test_apply_click_channel_death_goes_to_grey_zone() -> None:
    channel = FakeFormChannel(
        apply_click_error=PrimitiveError("client_disconnected", "обрыв", forwarded=True)
    )
    result = _run(channel, verify=_verify_of("found"))

    assert (result.success, result.acted) == (True, True)


def test_apply_click_policy_refusal_is_plain_fail_without_verify() -> None:
    # Отказ исполнителя ДО клика: отклик физически невозможен — обычный fail,
    # внешний источник не нужен.
    calls: list[str] = []

    def verify(vacancy_id: str, resume_id: str):
        calls.append(vacancy_id)
        return Verdict("found")

    channel = FakeFormChannel(
        apply_click_error=PrimitiveError("policy_refused", "dangerous", forwarded=False)
    )
    result = _run(channel, verify=verify)

    assert (result.success, result.acted, result.uncertain) == (False, False, False)
    assert "не выполнен" in result.reason
    assert calls == []


def test_grey_zone_verifier_crash_is_uncertain() -> None:
    def verify(vacancy_id: str, resume_id: str):
        raise RuntimeError("negotiations не прочитаны")

    channel = FakeFormChannel(modal_after_click=False, page_form=False)
    result = _run(channel, verify=verify, require_resume_select=False)

    assert (result.success, result.acted, result.uncertain) == (False, True, True)
    assert "внешняя проверка упала" in result.reason


def test_result_is_progress_compatible() -> None:
    # ApplyProgress.finish() классифицирует по структурным флагам.
    from hhru_bot.commands.supervision import ApplyProgress

    cases = [
        (ApplyLiveResult(RESUME_ID, VACANCY_ID, True, "ok", acted=True), "success"),
        (
            ApplyLiveResult(RESUME_ID, VACANCY_ID, False, "x", acted=True, uncertain=True),
            "uncertain",
        ),
        (
            ApplyLiveResult(
                RESUME_ID,
                VACANCY_ID,
                False,
                "x",
                skipped=True,
                skip_reason=SKIP_REASONS.HAS_QUESTIONS,
            ),
            "skipped",
        ),
    ]
    progress = ApplyProgress()
    for result, expected in cases:
        progress.begin_attempt()
        assert progress.finish(result) == expected
    assert (progress.applied_count, progress.uncertain_count, progress.skipped_count) == (1, 1, 1)


@pytest.mark.parametrize(
    "snapshot", [None, [], [{"id": "gone", "type": "modal", "disposition": "dangerous"}]]
)
def test_refusal_retains_executor_snapshot_after_dom_changes(snapshot, monkeypatch):
    from types import SimpleNamespace

    from hhru_bot.live.scenarios import ChannelError, LiveChannel, _Collector

    assert ChannelError("offline").overlay_census is None
    assert PrimitiveError("timeout", "", True).overlay_census is None
    live = LiveChannel()
    live._server = SimpleNamespace(response_timeout=1)
    live._sink_fd = 123
    live._collector = _Collector(live._events)

    def reply(fd, data):
        import json

        result = {"error": "policy_refused", "overlayCensus": snapshot}
        live._collector.write(
            json.dumps({"id": json.loads(data)["id"], "status": "error", "result": result}) + "\n"
        )

    with monkeypatch.context() as patch:
        patch.setattr("hhru_bot.live.scenarios.os.write", reply)
        with pytest.raises(PrimitiveError) as caught:
            live._call(ACTION_FILL, {})
    assert caught.value.overlay_census == snapshot
    channel = FakeFormChannel(fill_error=caught.value, overlays=[{"id": "later"}])
    result = _run(channel, require_resume_select=False, verify=_verify_of("not_found"))
    assert result.overlay_census == snapshot
    assert "later" not in result.reason
    assert not result.acted and not result.uncertain
