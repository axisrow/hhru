"""Интеграционные тесты команды responses (#12): responses.run целиком.

Проверяем саму функцию run() в режиме без браузера (--since-hours 0: обход hh.ru
пропускается, выводится история ответов). Через захват stdout, с seeded SQLite-
историей responses (account-scope: upsert по vacancy_id без resume_id).

Браузерный путь (fetch_responses) покрывается через monkeypatch: проверяем, что
истёкшая сессия (NotAuthenticated) НЕ затирает историю и НЕ выдаёт пустой
результат за «нет новых событий», а `--resume` игнорируется с warning.
"""

from __future__ import annotations

import argparse
import textwrap

import pytest

from hhru_bot.commands import responses as responses_cmd
from hhru_bot.history import History

pytestmark = pytest.mark.integration


def _write_config(tmp_path, body: str):
    path = tmp_path / "config.yaml"
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return path


def _minimal_config() -> str:
    return """
        account:
          storage_state_file: data/storage_state/hh_session.json
        resumes:
          - id: python
            resume_url: "https://hh.ru/resume/12345"
            search:
              text: "python developer"
    """


def _args(config_path, history_path, **overrides) -> argparse.Namespace:
    base = {
        "config": str(config_path),
        "history": str(history_path),
        "resume": None,
        "max_pages": 5,
        "since_hours": 0.0,
        "headless": False,
        "detect_external_tests": False,
    }
    base.update(overrides)
    return argparse.Namespace(**base)


def test_calendar_hint_prints_placeholder_not_response_date(capsys, tmp_path):
    """#711: --calendar-hint печатает готовую команду calendar event.

    Контракт (docs/calendar.py:3-5): время — ВСЕГДА плейсхолдер. Тест обязан
    падать, если кто-то попытается подставить дату из responses (response_date/
    status_changed_at) вместо плейсхолдера.
    """
    config = _write_config(tmp_path, _minimal_config())
    h = History(tmp_path / "h.db")
    h.upsert_response(
        "v1",
        "ACME Corp",
        "invitation",
        "/c1",
        response_date="27 июля, 14:05",
    )

    responses_cmd.run(_args(config, tmp_path / "h.db", calendar_hint=True))
    out = capsys.readouterr().out

    assert "hhru calendar event" in out
    calendar_line = next(line for line in out.splitlines() if "hhru calendar event" in line)
    import shlex

    tokens = shlex.split(calendar_line)
    assert tokens[tokens.index("--summary") + 1] == "ACME Corp - v1"
    # Плейсхолдер присутствует (в кавычках — символы `<`/`>` иначе читаются
    # оболочкой как redirection)...
    assert tokens[tokens.index("--start") + 1] == "<YYYY-MM-DDTHH:MM:SS+TZ>"
    assert tokens[tokens.index("--end") + 1] == "<YYYY-MM-DDTHH:MM:SS+TZ>"
    # ...а фактическая дата ответа с hh.ru в calendar-строку НЕ попадает
    # (ASCII-таблица выше её печатает — контракт только про саму calendar-строку).
    assert "27 июля" not in calendar_line


def test_calendar_hint_skips_non_invitation_statuses(capsys, tmp_path):
    """Calendar hint печатается только для приглашений, не для отказов/ответов."""
    config = _write_config(tmp_path, _minimal_config())
    h = History(tmp_path / "h.db")
    h.upsert_response("v1", "Beta LLC", "discard", "/c1")

    responses_cmd.run(_args(config, tmp_path / "h.db", calendar_hint=True))
    out = capsys.readouterr().out

    assert "hhru calendar event" not in out


def test_calendar_hint_escapes_quotes_in_employer(capsys, tmp_path):
    """Работодатель с кавычками (ООО "Ромашка") не должен ломать copy-paste."""
    config = _write_config(tmp_path, _minimal_config())
    h = History(tmp_path / "h.db")
    h.upsert_response('ООО "Ромашка"', 'ООО "Ромашка"', "invitation", "/c1")

    responses_cmd.run(_args(config, tmp_path / "h.db", calendar_hint=True))
    out = capsys.readouterr().out
    calendar_line = next(line for line in out.splitlines() if "hhru calendar event" in line)

    import shlex

    tokens = shlex.split(calendar_line)
    summary = tokens[tokens.index("--summary") + 1]
    assert summary == 'ООО "Ромашка" - ООО "Ромашка"'


def test_calendar_hint_collapses_newlines_in_employer(capsys, tmp_path):
    """Работодатель с переводом строки не должен разбивать hint на две строки.

    ``shlex.quote`` экранирует ``\\n`` для shell (кавычки безопасны), но не
    убирает сам символ новой строки из вывода — при печати через один
    ``print()`` строка физически разъезжается на две, и copy-paste в терминале
    подхватывает только первую половину с незакрытой кавычкой (зависший shell
    в ожидании продолжения). ``employer`` — недоверенный текст с hh.ru, поэтому
    перевод строки в нём должен схлопываться в пробел до экранирования.
    """
    config = _write_config(tmp_path, _minimal_config())
    h = History(tmp_path / "h.db")
    h.upsert_response("v1", "ACME\nCorp", "invitation", "/c1")

    responses_cmd.run(_args(config, tmp_path / "h.db", calendar_hint=True))
    out = capsys.readouterr().out

    lines = [line for line in out.splitlines() if "hhru calendar event" in line]
    assert len(lines) == 1, (
        f"calendar-hint строка разъехалась на несколько физических строк: {out!r}"
    )
    import shlex

    tokens = shlex.split(lines[0])
    assert tokens[tokens.index("--summary") + 1] == "ACME Corp - v1"


def test_calendar_hint_rejects_alert_new_combination(capsys, tmp_path):
    """--calendar-hint + --alert-new: явная ошибка, а не молчаливый no-op.

    --alert-new возвращается из run() раньше точки, где печатается calendar-hint
    (после _print_responses_table) — без явной проверки комбинация была бы тихим
    no-op с exit 0 и без диагностики, тем же классом ловушки, что уже закрыт для
    --sync-applied/--remindable/--detect-external-tests выше по функции.
    """
    config = _write_config(tmp_path, _minimal_config())

    with pytest.raises(SystemExit) as exc_info:
        responses_cmd.run(_args(config, tmp_path / "h.db", calendar_hint=True, alert_new=True))
    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    assert "--calendar-hint" in err and "--alert-new" in err


def test_calendar_hint_off_by_default(capsys, tmp_path):
    """Без флага --calendar-hint вывод не содержит подсказку календаря."""
    config = _write_config(tmp_path, _minimal_config())
    h = History(tmp_path / "h.db")
    h.upsert_response("v1", "ACME Corp", "invitation", "/c1")

    responses_cmd.run(_args(config, tmp_path / "h.db"))
    out = capsys.readouterr().out

    assert "hhru calendar event" not in out


def test_responses_run_history_only_prints_ascii_table(capsys, tmp_path):
    """--since-hours 0: нет обхода hh.ru, выводится ASCII-таблица из истории."""
    config = _write_config(tmp_path, _minimal_config())
    h = History(tmp_path / "h.db")
    h.upsert_response("v1", "ACME Corp", "invitation", "/c1")
    h.upsert_response("v2", "Beta LLC", "discard", "/c2")

    responses_cmd.run(_args(config, tmp_path / "h.db"))
    out = capsys.readouterr().out

    # Заголовок секции и таблица с колонками. «События», а не «ответы»: сюда
    # попадают и нейтральные записи (Прочитано), где работодатель ничего не писал.
    assert "События по откликам" in out
    assert "Вакансия" in out
    assert "Работодатель" in out
    assert "Статус" in out
    assert "Дата" in out  # дата ответа с hh.ru (response_date)
    # Статус-ключи → человекочитаемые метки (не ключи storage).
    assert "Приглашение" in out
    assert "Отказ" in out
    # Данные.
    assert "v1" in out
    assert "ACME Corp" in out
    # Рамка ASCII-таблицы (+---+).
    assert "+" in out


def test_responses_run_history_only_skips_browser(capsys, tmp_path):
    """В режиме --since-hours 0 браузер не поднимается — есть явная метка пропуска."""
    config = _write_config(tmp_path, _minimal_config())
    responses_cmd.run(_args(config, tmp_path / "h.db"))
    out = capsys.readouterr().out
    assert "обход hh.ru пропущен" in out


def test_responses_alert_new_reports_invitation_and_returns_signal(capsys, tmp_path, monkeypatch):
    """--alert-new prints only new invitations and returns its scheduler code."""
    import contextlib

    from hhru_bot.exit_codes import CommandExitCode
    from hhru_bot.responses import ResponseItem, ResponseStatus

    config = _write_config(tmp_path, _minimal_config())

    class _FakeContext:
        def new_page(self):
            return object()

    @contextlib.contextmanager
    def _fake_launch_context(*_args, **_kwargs):
        yield _FakeContext()

    card = ResponseItem(
        vacancy_id="v-invitation", employer="ACME", status=ResponseStatus.INVITATION
    )
    fetch_kwargs = []
    monkeypatch.setattr("hhru_bot.browser.launch_context", _fake_launch_context)
    monkeypatch.setattr(
        "hhru_bot.responses.fetch_responses",
        lambda *a, **k: fetch_kwargs.append(k) or [card],
    )

    result = responses_cmd.run(_args(config, tmp_path / "h.db", alert_new=True))

    assert result is CommandExitCode.NEW_INVITATIONS
    # --alert-new — strict-путь: скоупированный ранний стоп запрещён
    # (stop_before=None; checkpoint обязан доказывать полноту полного списка).
    assert fetch_kwargs == [
        {"max_pages": 5, "strict_empty": False, "strict_scrape": True, "stop_before": None}
    ]
    out = capsys.readouterr().out
    assert out == ("[INFO] Новых приглашений: 1\nВакансия: v-invitation | Работодатель: ACME\n")
    history = History(tmp_path / "h.db")
    row = history.new_responses_since(__import__("datetime").datetime.min)[0]
    assert __import__("datetime").datetime.fromisoformat(row["status_changed_at"]) <= (
        history.responses_alert_checkpoint()
    )


def test_responses_alert_new_is_idempotent(capsys, tmp_path, monkeypatch):
    """A successful second poll with unchanged statuses is silent and exits 0."""
    import contextlib

    from hhru_bot.responses import ResponseItem, ResponseStatus

    config = _write_config(tmp_path, _minimal_config())

    class _FakeContext:
        def new_page(self):
            return object()

    @contextlib.contextmanager
    def _fake_launch_context(*_args, **_kwargs):
        yield _FakeContext()

    card = ResponseItem(
        vacancy_id="v-invitation", employer="ACME", status=ResponseStatus.INVITATION
    )
    monkeypatch.setattr("hhru_bot.browser.launch_context", _fake_launch_context)
    monkeypatch.setattr("hhru_bot.responses.fetch_responses", lambda *a, **k: [card])

    responses_cmd.run(_args(config, tmp_path / "h.db", alert_new=True))
    capsys.readouterr()
    result = responses_cmd.run(_args(config, tmp_path / "h.db", alert_new=True))

    assert result is None
    assert capsys.readouterr().out == ""


def test_responses_alert_new_ignores_other_statuses(capsys, tmp_path, monkeypatch):
    """A newly seen response is not an invitation alert."""
    import contextlib

    from hhru_bot.responses import ResponseItem, ResponseStatus

    config = _write_config(tmp_path, _minimal_config())

    class _FakeContext:
        def new_page(self):
            return object()

    @contextlib.contextmanager
    def _fake_launch_context(*_args, **_kwargs):
        yield _FakeContext()

    card = ResponseItem(vacancy_id="v-response", status=ResponseStatus.RESPONSE)
    monkeypatch.setattr("hhru_bot.browser.launch_context", _fake_launch_context)
    monkeypatch.setattr("hhru_bot.responses.fetch_responses", lambda *a, **k: [card])

    assert responses_cmd.run(_args(config, tmp_path / "h.db", alert_new=True)) is None
    assert capsys.readouterr().out == ""


def test_responses_alert_new_reports_invitation_after_later_transitions(
    capsys, tmp_path, monkeypatch
):
    """Later status changes must not hide an invitation since the checkpoint."""
    import contextlib
    from datetime import datetime, timedelta

    from hhru_bot.exit_codes import CommandExitCode
    from hhru_bot.responses import ResponseItem, ResponseStatus

    config = _write_config(tmp_path, _minimal_config())
    history_path = tmp_path / "h.db"
    history = History(history_path)
    history.upsert_response("v-transition", "ACME", ResponseStatus.READ, "/c1")
    history.mark_responses_alert_success(datetime.now() - timedelta(seconds=1))
    history.upsert_response("v-transition", "ACME", ResponseStatus.INVITATION, "/c1")
    history.upsert_response("v-transition", "ACME", ResponseStatus.RESPONSE, "/c1")
    history.upsert_response("v-transition", "ACME", ResponseStatus.READ, "/c1")

    class _FakeContext:
        def new_page(self):
            return object()

    @contextlib.contextmanager
    def _fake_launch_context(*_args, **_kwargs):
        yield _FakeContext()

    monkeypatch.setattr("hhru_bot.browser.launch_context", _fake_launch_context)
    monkeypatch.setattr(
        "hhru_bot.responses.fetch_responses",
        lambda *a, **k: [
            ResponseItem(vacancy_id="v-transition", employer="ACME", status=ResponseStatus.READ)
        ],
    )

    assert (
        responses_cmd.run(_args(config, history_path, alert_new=True))
        is CommandExitCode.NEW_INVITATIONS
    )
    assert "v-transition" in capsys.readouterr().out


def test_responses_alert_new_does_not_checkpoint_ambiguous_invitation(
    capsys, tmp_path, monkeypatch
):
    """An invitation without a safe topic mapping fails closed and remains retryable."""
    import contextlib

    from hhru_bot.responses import ResponseItem, ResponseStatus

    config = _write_config(tmp_path, _minimal_config())

    class _FakeContext:
        def new_page(self):
            return object()

    @contextlib.contextmanager
    def _fake_launch_context(*_args, **_kwargs):
        yield _FakeContext()

    card = ResponseItem(
        vacancy_id="v-ambiguous",
        status=ResponseStatus.INVITATION,
        topic_ambiguous=True,
    )
    monkeypatch.setattr("hhru_bot.browser.launch_context", _fake_launch_context)
    monkeypatch.setattr("hhru_bot.responses.fetch_responses", lambda *a, **k: [card])

    with pytest.raises(SystemExit) as exc:
        responses_cmd.run(_args(config, tmp_path / "h.db", alert_new=True))

    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "checkpoint не обновлён" in captured.err
    assert History(tmp_path / "h.db").responses_alert_checkpoint() is None


def test_responses_alert_new_valid_invitation_is_retryable_after_ambiguity(
    capsys, tmp_path, monkeypatch
):
    """An ambiguous card cannot consume an unambiguous invitation in the same poll."""
    import contextlib

    from hhru_bot.exit_codes import CommandExitCode
    from hhru_bot.responses import ResponseItem, ResponseStatus

    config = _write_config(tmp_path, _minimal_config())

    class _FakeContext:
        def new_page(self):
            return object()

    @contextlib.contextmanager
    def _fake_launch_context(*_args, **_kwargs):
        yield _FakeContext()

    invitation = ResponseItem(
        vacancy_id="v-valid", employer="ACME", status=ResponseStatus.INVITATION, topic="t1"
    )
    ambiguous = ResponseItem(
        vacancy_id="v-ambiguous", status=ResponseStatus.INVITATION, topic_ambiguous=True
    )
    cards = [invitation, ambiguous]
    monkeypatch.setattr("hhru_bot.browser.launch_context", _fake_launch_context)
    monkeypatch.setattr("hhru_bot.responses.fetch_responses", lambda *a, **k: cards)

    with pytest.raises(SystemExit) as exc:
        responses_cmd.run(_args(config, tmp_path / "h.db", alert_new=True))
    assert exc.value.code == 1
    capsys.readouterr()
    assert History(tmp_path / "h.db").new_responses_since(__import__("datetime").datetime.min) == []

    monkeypatch.setattr("hhru_bot.responses.fetch_responses", lambda *a, **k: [invitation])
    assert (
        responses_cmd.run(_args(config, tmp_path / "h.db", alert_new=True))
        is CommandExitCode.NEW_INVITATIONS
    )
    assert "v-valid" in capsys.readouterr().out


def test_responses_alert_new_keeps_baseline_after_partial_upsert(capsys, tmp_path, monkeypatch):
    """A first-poll write failure leaves already-upserted invitations retryable."""
    import contextlib

    from hhru_bot.exit_codes import CommandExitCode
    from hhru_bot.responses import ResponseItem, ResponseStatus

    config = _write_config(tmp_path, _minimal_config())

    class _FakeContext:
        def new_page(self):
            return object()

    @contextlib.contextmanager
    def _fake_launch_context(*_args, **_kwargs):
        yield _FakeContext()

    cards = [
        ResponseItem(vacancy_id="v-first", status=ResponseStatus.INVITATION),
        ResponseItem(vacancy_id="v-second", status=ResponseStatus.INVITATION),
    ]
    original_upsert = History.upsert_response
    calls = 0

    def _upsert_then_fail(self, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("write failed")
        return original_upsert(self, *args, **kwargs)

    monkeypatch.setattr("hhru_bot.browser.launch_context", _fake_launch_context)
    monkeypatch.setattr("hhru_bot.responses.fetch_responses", lambda *a, **k: cards)
    monkeypatch.setattr(History, "upsert_response", _upsert_then_fail)

    with pytest.raises(RuntimeError, match="write failed"):
        responses_cmd.run(_args(config, tmp_path / "h.db", alert_new=True))
    capsys.readouterr()
    history = History(tmp_path / "h.db")
    assert history.responses_alert_checkpoint() is not None
    assert {
        row["vacancy_id"]
        for row in history.new_responses_since(__import__("datetime").datetime.min)
    } == {"v-first"}

    monkeypatch.setattr(History, "upsert_response", original_upsert)
    assert (
        responses_cmd.run(_args(config, tmp_path / "h.db", alert_new=True))
        is CommandExitCode.NEW_INVITATIONS
    )
    assert "Новых приглашений: 2" in capsys.readouterr().out


def test_sync_applied_with_zero_since_hours_still_uses_browser(capsys, tmp_path, monkeypatch):
    """Zero is a valid sync window, not a request for history-only mode."""
    import contextlib

    from hhru_bot.responses import ResponseItem, ResponseStatus

    config = _write_config(tmp_path, _minimal_config())
    seen = []

    class _FakeContext:
        def new_page(self):
            return object()

    @contextlib.contextmanager
    def _fake_launch_context(*_args, **_kwargs):
        yield _FakeContext()

    card = ResponseItem(vacancy_id="v1", status=ResponseStatus.READ, topic="t1", resume_id="r1")
    monkeypatch.setattr("hhru_bot.browser.launch_context", _fake_launch_context)
    monkeypatch.setattr(
        "hhru_bot.commands.responses.fetch_responses",
        lambda *args, **kwargs: seen.append(kwargs) or [card],
        raising=False,
    )
    monkeypatch.setattr(
        "hhru_bot.responses.fetch_responses",
        lambda *args, **kwargs: seen.append(kwargs) or [card],
    )
    responses_cmd.run(_args(config, tmp_path / "h.db", since_hours=0.0, sync_applied=True))
    # --sync-applied — strict-путь: скоупированный ранний стоп запрещён
    # (stop_before=None; ledger обязан доказывать полноту полного списка).
    assert seen == [
        {"max_pages": 5, "strict_empty": True, "strict_scrape": False, "stop_before": None}
    ]
    assert "добавлено 1" in capsys.readouterr().out


def test_effective_max_pages_explicit_wins_none_is_adaptive():
    """#1148: None (адаптивный дефолт) резолвится в backstop; явное значение — как есть."""
    from hhru_bot.commands.responses import (
        RESPONSES_ADAPTIVE_MAX_PAGES,
        _effective_max_pages,
    )

    assert _effective_max_pages(None) == RESPONSES_ADAPTIVE_MAX_PAGES
    assert _effective_max_pages(3) == 3


def test_plain_view_passes_aware_stop_before_and_adaptive_default(capsys, tmp_path, monkeypatch):
    """#1148: обычный просмотр передаёт aware-отсечку окна запроса; --max-pages
    None резолвится в адаптивный backstop; sync-путь отсечки не получает."""
    import contextlib
    from datetime import datetime, timedelta

    from hhru_bot.commands.responses import RESPONSES_ADAPTIVE_MAX_PAGES
    from hhru_bot.responses import ResponseItem, ResponseStatus

    config = _write_config(tmp_path, _minimal_config())
    seen = []

    class _FakeContext:
        def new_page(self):
            return object()

    @contextlib.contextmanager
    def _fake_launch_context(*_args, **_kwargs):
        yield _FakeContext()

    card = ResponseItem(vacancy_id="v1", status=ResponseStatus.READ, topic="t1", resume_id="r1")
    monkeypatch.setattr("hhru_bot.browser.launch_context", _fake_launch_context)
    monkeypatch.setattr(
        "hhru_bot.responses.fetch_responses", lambda *a, **k: seen.append(k) or [card]
    )

    started = datetime.now().astimezone()
    responses_cmd.run(_args(config, tmp_path / "h.db", since_hours=24.0, max_pages=None))
    kwargs = seen[0]
    assert kwargs["max_pages"] == RESPONSES_ADAPTIVE_MAX_PAGES
    assert kwargs["strict_empty"] is False
    assert kwargs["strict_scrape"] is False
    stop_before = kwargs["stop_before"]
    assert stop_before is not None and stop_before.tzinfo is not None
    expected = started - timedelta(hours=24)
    # Отсечка строится из момента старта команды; допуск — минуты тестового прогона.
    assert abs((stop_before - expected).total_seconds()) < 120
    capsys.readouterr()

    # Явный --max-pages всегда выигрывает.
    seen.clear()
    responses_cmd.run(_args(config, tmp_path / "h.db", since_hours=24.0, max_pages=5))
    assert seen[0]["max_pages"] == 5
    capsys.readouterr()

    # sync с окном свежести: stop_before=None (иначе strict-путь отказал бы).
    seen.clear()
    responses_cmd.run(_args(config, tmp_path / "h.db", since_hours=24.0, sync_applied=True))
    assert seen[0]["stop_before"] is None
    assert "добавлено 1" in capsys.readouterr().out


def test_responses_run_empty_history_does_not_crash(capsys, tmp_path):
    config = _write_config(tmp_path, _minimal_config())
    responses_cmd.run(_args(config, tmp_path / "h.db"))
    out = capsys.readouterr().out
    assert "нет новых событий" in out


def test_responses_run_resume_arg_is_ignored_with_warning(capsys, tmp_path):
    """--resume игнорируется: ответы аккаунт-уровневые, атрибуция к резюме недоступна."""
    config = _write_config(tmp_path, _minimal_config())
    h = History(tmp_path / "h.db")
    h.upsert_response("v1", "Acme", "invitation", "/c1")

    responses_cmd.run(_args(config, tmp_path / "h.db", resume="python"))
    out = capsys.readouterr().out
    assert "--resume игнорируется" in out
    # история всё равно показывается (без фильтра по резюме).
    assert "v1" in out


@pytest.mark.parametrize("late_login", [True, False], ids=["late-login", "signed-in-empty"])
def test_responses_run_empty_after_render(capsys, tmp_path, monkeypatch, late_login):
    """#1292: форма входа может появиться за время ожидания карточек."""
    from unittest.mock import MagicMock

    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    from hhru_bot import browser, responses

    config = _write_config(tmp_path, _minimal_config())
    args = _args(config, tmp_path / "h.db", since_hours=24.0)
    launch = MagicMock()
    page = launch.return_value.__enter__.return_value.new_page.return_value
    page.context.cookies.return_value = [{"name": "hhtoken", "value": "synthetic"}]
    cards, login = MagicMock(), MagicMock()
    cards.count.return_value = login.count.return_value = 0
    page.locator.side_effect = {
        responses.ns.NEGOTIATION_ITEM: cards,
        browser.LOGIN_FORM: login,
    }.__getitem__

    def timeout(**kwargs):
        login.count.return_value = int(late_login)
        raise PlaywrightTimeoutError("empty")

    cards.first.wait_for.side_effect = timeout
    monkeypatch.setattr(browser, "launch_context", launch)
    monkeypatch.setattr(responses, "goto_hh", MagicMock())
    upsert = MagicMock()
    monkeypatch.setattr(History, "upsert_response", upsert)

    if late_login:
        with pytest.raises(SystemExit) as exc:
            responses_cmd.run(args)
        assert exc.value.code == 1
        output = capsys.readouterr()
        assert "форму входа" in output.err
        assert "нет новых событий" not in output.out
    else:
        responses_cmd.run(args)
        assert "нет новых событий" in capsys.readouterr().out
    upsert.assert_not_called()


def test_responses_run_expired_session_does_not_corrupt_history(capsys, tmp_path, monkeypatch):
    """Истёкшая сессия (NotAuthenticated): exit nonzero, история НЕ затёрта, нет «пусто».

    Регрессия Codex-critical: пустой результат выгруженной сессии не должен
    маскироваться за «нет новых событий» — иначе приглашения скрываются молча.

    Браузер НЕ поднимается: launch_context замокан (CI не имеет Chromium), а
    fetch_responses поднимает NotAuthenticated сразу при входе в контекст.
    """
    import contextlib

    from hhru_bot.responses import NotAuthenticated

    config = _write_config(tmp_path, _minimal_config())
    h = History(tmp_path / "h.db")
    h.upsert_response("v1", "Acme", "invitation", "/c1")  # было ДО обхода

    class _FakeContext:
        def new_page(self):
            return object()  # page не используется — fetch падает раньше

    @contextlib.contextmanager
    def _fake_launch_context(*_args, **_kwargs):
        yield _FakeContext()

    def _raise(*_args, **_kwargs):
        raise NotAuthenticated("session expired")

    # НЕ запускаем реальный Chromium: патчим launch_context по источнику импорта.
    monkeypatch.setattr("hhru_bot.browser.launch_context", _fake_launch_context)
    monkeypatch.setattr("hhru_bot.commands.responses.fetch_responses", _raise, raising=False)
    # ленивый импорт внутри run кэшируется в sys.modules — патчим по источнику.
    monkeypatch.setattr("hhru_bot.responses.fetch_responses", _raise, raising=False)

    with pytest.raises(SystemExit) as exc:
        responses_cmd.run(_args(config, tmp_path / "h.db", since_hours=24.0))
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "сессия истекла" in err or "session expired" in err
    # история цела — строка не затёрта и не добавлен «пустой» обход.
    assert h.new_responses_since(__import__("datetime").datetime.min)


def test_responses_run_indeterminate_state_is_fail_not_traceback(capsys, tmp_path, monkeypatch):
    """#141: timeout рендера не маскируется пустым inbox и не даёт traceback."""
    import contextlib

    from hhru_bot.responses import ResponsesIndeterminate

    config = _write_config(tmp_path, _minimal_config())

    class _FakeContext:
        def new_page(self):
            return object()

    @contextlib.contextmanager
    def _fake_launch_context(*_args, **_kwargs):
        yield _FakeContext()

    def _raise(*_args, **_kwargs):
        raise ResponsesIndeterminate("список не подтверждён")

    monkeypatch.setattr("hhru_bot.browser.launch_context", _fake_launch_context)
    monkeypatch.setattr("hhru_bot.responses.fetch_responses", _raise)

    with pytest.raises(SystemExit) as exc:
        responses_cmd.run(_args(config, tmp_path / "h.db", since_hours=24.0))
    assert exc.value.code == 1
    assert "список не подтверждён" in capsys.readouterr().err


def test_responses_run_skips_upsert_for_ambiguous_topic_cards(capsys, tmp_path, monkeypatch):
    """Регрессия #186 (round 3): карточка с topic_ambiguous=True (несколько SSR-topic
    кандидатов на одну вакансию, round-2 guard) НЕ должна персиститься через
    upsert_response — history матчит существующую строку по (vacancy_id,
    topic IS NULL), и запись такой карточки наравне с легитимными без-чата
    ответами слила бы разные переписки одной вакансии в одну строку истории.

    Проверяем: неоднозначная карточка пропущена (не в БД), обычная — записана,
    и печатается предупреждение с количеством пропущенных.
    """
    import contextlib

    from hhru_bot.responses import ResponseItem, ResponseStatus

    config = _write_config(tmp_path, _minimal_config())

    class _FakeContext:
        def new_page(self):
            return object()

    @contextlib.contextmanager
    def _fake_launch_context(*_args, **_kwargs):
        yield _FakeContext()

    cards = [
        ResponseItem(vacancy_id="v_ok", status=ResponseStatus.READ, topic="1"),
        ResponseItem(
            vacancy_id="v_ambiguous",
            status=ResponseStatus.READ,
            topic=None,
            topic_ambiguous=True,
        ),
    ]

    monkeypatch.setattr("hhru_bot.browser.launch_context", _fake_launch_context)
    monkeypatch.setattr(
        "hhru_bot.commands.responses.fetch_responses", lambda *a, **k: cards, raising=False
    )
    monkeypatch.setattr("hhru_bot.responses.fetch_responses", lambda *a, **k: cards, raising=False)

    responses_cmd.run(_args(config, tmp_path / "h.db", since_hours=24.0))
    out = capsys.readouterr().out

    h = History(tmp_path / "h.db")
    rows = h.new_responses_since(__import__("datetime").datetime.min)
    vacancy_ids = {r["vacancy_id"] for r in rows}
    assert "v_ok" in vacancy_ids
    assert "v_ambiguous" not in vacancy_ids
    assert "Пропущено записей с неоднозначным topic: 1" in out
