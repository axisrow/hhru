"""One-process login by an hh.ru email or SMS code."""

from __future__ import annotations

import logging
import re
import select
import sys
import time
from pathlib import Path

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from .account_profile import read_account_profile
from .apply.antibot import detect_antibot_on_page
from .browser import (
    HH_BASE_URL,
    goto_hh,
    has_auth_cookie,
    has_login_form,
    launch_context,
    require_authenticated_page,
)
from .config import AppConfig
from .cookie_import import write_storage_state
from .selectors import (
    LOGIN_CODE_INPUT,
    LOGIN_CODE_REQUEST_BUTTON,
    LOGIN_EMAIL_INPUT,
    LOGIN_EMAIL_TYPE,
    LOGIN_PHONE_INPUT,
)
from .session_security import secure_storage_state_parent

logger = logging.getLogger("hhru_bot.auth_code")

_LOGIN_URL = f"{HH_BASE_URL}/account/login"
CODE_TIMEOUT_SECONDS = 300
CODE_FORM_TIMEOUT_MS = 15_000
CODE_FILE_POLL_SECONDS = 0.1


def mask_login(value: str) -> str:
    """Return a log-safe representation of an email address or phone number."""
    value = value.strip()
    if "@" in value:
        local, domain = value.split("@", 1)
        return f"{local[:1]}***@{domain}"
    digits = re.sub(r"\D", "", value)
    if len(digits) >= 7:
        return f"+{digits[:2]}***{digits[-4:]}"
    return "***"


def _read_code(code_file: Path | None, timeout_seconds: int) -> str:
    if code_file is not None:
        deadline = time.monotonic() + timeout_seconds
        while True:
            try:
                code = code_file.read_text(encoding="utf-8").strip()
            except OSError:
                code = ""
            if code:
                return code
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(
                    f"--code-file не появился или остался пустым через {timeout_seconds} секунд"
                )
            time.sleep(min(CODE_FILE_POLL_SECONDS, remaining))
    else:
        ready, _, _ = select.select([sys.stdin], [], [], timeout_seconds)
        if not ready:
            raise RuntimeError(f"Ввод кода истёк через {timeout_seconds} секунд")
        code = sys.stdin.readline().strip()
    if not code:
        raise ValueError("Код не должен быть пустым")
    return code


def _raise_for_captcha_or_timeout(page) -> None:
    # (#1006) Капча подтверждается только узкими маркерами #344 (видимый
    # [data-qa='captcha'] / account-captcha-* / vendor-виджеты, URL-сегмент),
    # а не подстрокой в inner_text всего body: слово «капча» в любом
    # нерелевантном блоке страницы давало ложный отказ входа.
    try:
        detection = detect_antibot_on_page(page)
    except (PlaywrightError, PlaywrightTimeoutError) as exc:
        raise RuntimeError("Не удалось дождаться ответа hh.ru; вход отменён") from exc
    if detection is not None:
        raise RuntimeError("hh.ru требует капчу; сессия не сохранена")


def _wait_for_one_visible(locator, name: str) -> None:
    """Wait for SPA hydration, then require one unambiguous control."""
    try:
        locator.first.wait_for(state="visible", timeout=CODE_FORM_TIMEOUT_MS)
    except (PlaywrightError, PlaywrightTimeoutError) as exc:
        raise RuntimeError(f"{name} не отрисовался") from exc
    if locator.count() != 1:
        raise RuntimeError(f"{name} не подтверждён")


def _wait_for_authenticated_page(page, timeout_seconds: int) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            if has_auth_cookie(page) and not has_login_form(page):
                require_authenticated_page(page)
                return
            page.wait_for_timeout(250)
        except (PlaywrightError, PlaywrightTimeoutError) as exc:
            raise RuntimeError("Ошибка проверки входа; сессия не сохранена") from exc
    raise RuntimeError("hh.ru не подтвердил вход по коду; сессия не сохранена")


def login_with_code(
    config: AppConfig,
    login: str,
    *,
    code_file: Path | None = None,
    timeout_seconds: int = CODE_TIMEOUT_SECONDS,
    history_path: str | Path = Path("data/history.db"),
    account_dir: str | Path | None = None,
) -> None:
    """Complete login in one browser process and save only confirmed state.

    After the session is safely stored, optionally enriches the account
    profile from ``/profile/me`` (#285) through the same fail-open reader as
    ``auth.login`` — a broken profile page must never fail the login itself.
    """
    if not login.strip():
        raise ValueError("Логин не должен быть пустым")
    if timeout_seconds <= 0:
        raise ValueError("Таймаут должен быть положительным")
    secure_storage_state_parent(config.storage_state_file, account_dir=account_dir)
    temporary_state = config.storage_state_file.with_name(
        config.storage_state_file.name + ".login-code.tmp.json"
    )
    try:
        with launch_context(
            temporary_state, headless=True, user_agent=config.user_agent
        ) as context:
            page = context.new_page()
            goto_hh(page, _LOGIN_URL)
            continue_button = page.locator(LOGIN_CODE_REQUEST_BUTTON)
            _wait_for_one_visible(continue_button, "кнопка продолжения login")
            continue_button.click()
            if "@" in login:
                email_type = page.locator(LOGIN_EMAIL_TYPE)
                _wait_for_one_visible(email_type, "переключатель email")
                email_type.check(force=True)
                field = page.locator(LOGIN_EMAIL_INPUT)
            else:
                field = page.locator(LOGIN_PHONE_INPUT)
            _wait_for_one_visible(field, "поле логина")
            field.fill(login)
            submit_button = page.locator(LOGIN_CODE_REQUEST_BUTTON)
            _wait_for_one_visible(submit_button, "кнопка отправки кода")
            submit_button.click()
            _raise_for_captcha_or_timeout(page)
            code_field = page.locator(LOGIN_CODE_INPUT)
            _wait_for_one_visible(code_field, "поле одноразового кода")
            print(
                f"[WAIT] Код отправлен на {mask_login(login)}. "
                f"Введите код (таймаут {timeout_seconds} сек):",
                flush=True,
            )
            code = _read_code(code_file, timeout_seconds)
            code_field.fill(code)
            _wait_for_authenticated_page(page, timeout_seconds)
            write_storage_state(
                context.storage_state(), config.storage_state_file, account_dir=account_dir
            )
            # Опциональное обогащение профиля (#285) — после сохранения сессии,
            # пока page ещё жив внутри контекста. read_account_profile сам
            # fail-open (все DOM/навигационные сбои -> [WARN]); guard ниже
            # только не даёт узкому except по PlaywrightError перезаписать
            # реальную ошибку на «сессия не сохранена» — сессия уже сохранена.
            try:
                read_account_profile(page, history_path)
            except PlaywrightError as exc:
                logger.warning("Чтение профиля после входа не удалось: %s", exc)
    except (PlaywrightError, PlaywrightTimeoutError) as exc:
        raise RuntimeError("Ошибка браузера при входе; сессия не сохранена") from exc
    finally:
        try:
            temporary_state.unlink()
        except FileNotFoundError:
            pass
    logger.info("Вход по одноразовому коду подтверждён; сессия сохранена")
