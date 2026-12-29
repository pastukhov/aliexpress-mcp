"""Read only visible account controls, never browser credentials or forms."""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic
from urllib.parse import urlsplit

from playwright.sync_api import Error, TimeoutError

from .navigation import read_once

ACCOUNT = "https://aliexpress.ru/account"
_SETTINGS = "https://aliexpress.ru/settings"
_CARD = "a[href='/settings'][class*='RedUserInfo_RedUserInfo__nameCard']:visible"
_NAME = "[class*='RedUserInfo_Card__text__']:not([class*='RedUserInfo_Card__subText__']):visible"
_EXIT = "[class*='UserSettingsMenu_MenuItem__text']:visible"
_WAIT = 6.0


def state_dir() -> Path:
    state = Path(os.environ.get("XDG_STATE_HOME", ""))
    if not state.is_absolute():
        state = Path.home() / ".local" / "state"
    return state / "aliexpress-ru-mcp"


def begin_login() -> None:
    # A display name alone cannot distinguish logins with the same name.
    with NamedTemporaryFile(dir=state_dir(), delete=False) as temp:
        temp.write(os.urandom(32))
    os.replace(temp.name, state_dir() / "login-generation")


def _path(page) -> str:
    url = urlsplit(page.url)
    if url.scheme == "https" and url.netloc == "aliexpress.ru":
        return url.path.rstrip("/")
    return ""


def _exit_control(page):
    return page.locator(_EXIT).filter(has_text=re.compile(r"^\s*Выйти из аккаунта\s*$"))


def _account_name(page) -> str:
    # The card shell and the display name can render in separate updates.
    card = page.locator(_CARD)
    if card.count() != 1:
        return ""
    labels = card.locator(_NAME).all_inner_texts()
    return labels[0].strip() if len(labels) == 1 and _path(page) == "/account" else ""


def login_complete(page) -> bool:
    """Passively observe the visible window. Never follow external login redirects."""
    try:
        path = _path(page)
        if path == "/account":
            return bool(_account_name(page))
        if path == "/settings":
            return _exit_control(page).count() == 1 and _path(page) == path
    except Error:
        pass  # The user may be navigating.
    return False


def _inspect(page) -> tuple[str, str | None]:
    deadline = monotonic() + _WAIT
    while True:
        current = urlsplit(page.url)
        if current.scheme == "https" and current.netloc in {"aliexpress.ru", "login.aliexpress.ru"}:
            if "_____tmd_____" in current.path or "punish" in current.path:
                return "challenge", None
            if current.netloc == "login.aliexpress.ru" and current.path == "/":
                return "logged_out", None
        path = _path(page)
        if path in {"/account", "/settings"}:
            if path == "/account":
                label = _account_name(page)
                if label:
                    return "authenticated", label
            elif login_complete(page):
                return "authenticated", None
            if page.get_by_text("Войти", exact=True).first.is_visible():
                return "logged_out", None
        if monotonic() >= deadline:
            return "unknown", None
        page.wait_for_timeout(100)


def status(page) -> str:
    try:
        return _probe_account(page)[0]
    except Error:
        return "unknown"


def _probe_account(page) -> tuple[str, str | None]:
    for attempt in range(2):
        probe = page.context.new_page()
        try:
            response = read_once(probe, ACCOUNT)
            if response is not None:
                if not response.ok:
                    return "unknown", None
                return _inspect(probe)
        finally:
            probe.close()
        if not attempt:
            page.wait_for_timeout(250)
    return "unknown", None


def identity(page) -> tuple[str, str | None]:
    """Re-check the shared session without disturbing the current product/cart tab."""
    try:
        result, label = _probe_account(page)
        if result != "authenticated":
            return result, None
        if not label:
            return "unknown", None
        nonce = (state_dir() / "login-generation").read_bytes()
        if len(nonce) != 32:
            return "unknown", None
        return result, hashlib.sha256(nonce + label.encode()).hexdigest()
    except (Error, OSError):
        return "unknown", None


def logout(page) -> str:
    page.goto(_SETTINGS, wait_until="domcontentloaded")
    result, _ = _inspect(page)
    if result != "authenticated":
        return result
    control = _exit_control(page)
    global_scope = re.compile(r"все[хм]?\s+(?:други[хем]?\s+)?(?:устройств|сесси|сеанс)", re.I)
    if any(item.is_visible() for item in page.get_by_text(global_scope).all()):
        return "unknown"
    if control.count() != 1 or _path(page) != "/settings":
        return "unknown"
    control.click(timeout=3000)
    try:
        control.wait_for(state="hidden", timeout=5000)
    except TimeoutError:
        return "unknown"
    verified = status(page)
    return verified if verified in {"logged_out", "challenge"} else "unknown"
