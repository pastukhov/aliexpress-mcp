"""Profile ownership and lifecycle without a browser or a real profile."""
import stat
import sys
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from aliexpress_ru_mcp import account


@pytest.fixture
def browser(tmp_path, monkeypatch):
    state = SimpleNamespace(
        path=tmp_path / "aliexpress-ru-mcp" / "chrome",
        page=Mock(), launches=[], closed=threading.Event(), owners=set(),
    )
    state.page.url = "about:blank"
    state.page.is_closed.return_value = False

    @contextmanager
    def open_browser(path, headless):
        assert path == state.path
        state.owners.add(threading.get_ident())
        state.launches.append(headless)
        try:
            yield state.page
        finally:
            state.closed.set()

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(account, "_browser", open_browser)
    monkeypatch.setattr(account, "login_complete", lambda page: False)
    monkeypatch.setattr(account, "status", lambda page: "logged_out")
    monkeypatch.setattr(account, "_INTERVAL", 0.01)
    return state


@pytest.fixture
def profile(browser):
    instance = account.Profile()
    yield instance
    instance.close()


def test_busy(profile, browser):
    assert profile.run("login") == {"status": "login_pending"}
    other = account.Profile()
    try:
        assert other.run("auth_status") == {"status": "profile_busy"}
        assert other.run("login") == {"status": "profile_busy"}
        assert browser.launches == [False]
        profile.close()
        assert other.run("auth_status") == {"status": "logged_out"}
    finally:
        other.close()


def test_login(profile, browser, monkeypatch):
    assert profile.run("login") == {"status": "login_pending"}
    assert profile.run("login") == {"status": "login_pending"}
    assert profile.run("get_cart") == {"status": "login_pending"}
    assert profile.run("auth_status") == {"status": "login_pending"}
    assert stat.S_IMODE(browser.path.stat().st_mode) == 0o700
    monkeypatch.setattr(account, "login_complete", lambda page: True)
    monkeypatch.setattr(account, "status", lambda page: "authenticated")
    assert browser.closed.wait(2)
    assert profile.run("auth_status") == {"status": "authenticated"}
    assert browser.launches == [False, True]
    assert len(browser.owners) == 1
    assert threading.get_ident() not in browser.owners


def test_timeout(profile, browser, monkeypatch):
    now = Mock(return_value=100)
    monkeypatch.setattr(account, "monotonic", now)
    assert profile.run("login") == {"status": "login_pending"}
    now.return_value = 699
    assert not browser.closed.wait(0.06)
    now.return_value = 700
    assert browser.closed.wait(2)


def test_user_closed(profile, browser):
    profile.run("login")
    browser.page.is_closed.return_value = True
    assert browser.closed.wait(2)


def test_unknown(profile, browser, monkeypatch, caplog):
    def broken(page):
        raise RuntimeError("private account details")

    monkeypatch.setattr(account, "status", broken)
    assert profile.run("auth_status") == {"status": "unknown"}
    assert browser.closed.is_set()
    assert "private account details" not in caplog.text


def test_cart_and_logout(profile, browser, monkeypatch):
    execute = Mock(return_value={"status": "ok"})
    storefront = Mock()
    monkeypatch.setattr(account, "monotonic", lambda: 10)
    monkeypatch.setitem(sys.modules, "aliexpress_ru_mcp.cart", SimpleNamespace(execute=execute))
    monkeypatch.setitem(sys.modules, "aliexpress_ru_mcp.storefront", SimpleNamespace(Storefront=storefront))
    logout = Mock(return_value="logged_out")
    monkeypatch.setattr(account, "logout", logout)
    assert profile.run("set_cart_quantity", quantity=2) == {"status": "ok"}
    storefront.assert_called_once_with(browser.page, deadline=100)
    execute.assert_called_once_with(storefront.return_value, "set_cart_quantity", quantity=2)
    assert profile.run("logout") == {"status": "logged_out"}
    logout.assert_called_once_with(browser.page)
    assert browser.launches == [True, True]
    assert browser.path.is_dir()


def test_refuse_symlink(profile, browser, tmp_path):
    browser.path.parent.mkdir()
    browser.path.symlink_to(tmp_path, target_is_directory=True)
    assert profile.run("auth_status") == {"status": "unknown"}
    assert browser.launches == []


def test_persistent_chrome_offline(monkeypatch, tmp_path):
    import shutil
    from playwright.sync_api import BrowserType

    if not shutil.which("google-chrome"):
        pytest.skip("persistent profile test requires Chrome")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    launch = BrowserType.launch_persistent_context

    def offline(self, path, **kwargs):
        assert kwargs["headless"] is False
        assert "--ozone-platform=headless" in kwargs["args"]
        context = launch(self, path, offline=True, service_workers="block", **kwargs)
        context.route("**/*", lambda route: route.fulfill(
            content_type="text/html", body='<meta charset="utf-8"><button>Войти</button>'))
        return context

    monkeypatch.setattr(BrowserType, "launch_persistent_context", offline)
    instance = account.Profile()
    try:
        assert instance.run("auth_status") == {"status": "logged_out"}
        assert instance.run("auth_status") == {"status": "logged_out"}
        path = tmp_path / "aliexpress-ru-mcp" / "chrome"
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
    finally:
        instance.close()


def test_cleanup_failure_keeps_confirmed_reply_only_for_that_call(profile, browser, monkeypatch):
    @contextmanager
    def failing_cleanup(path, headless):
        yield browser.page
        raise RuntimeError("closing Chrome failed")

    confirmed = {"status": "ok", "revision": "confirmed"}
    execute = Mock(side_effect=[confirmed, RuntimeError("next operation failed")])
    monkeypatch.setattr(account, "_browser", failing_cleanup)
    monkeypatch.setitem(sys.modules, "aliexpress_ru_mcp.cart", SimpleNamespace(execute=execute))
    monkeypatch.setitem(sys.modules, "aliexpress_ru_mcp.storefront", SimpleNamespace(Storefront=Mock()))
    assert profile.run("set_cart_quantity", quantity=2) == confirmed
    assert profile.run("get_cart") == {"status": "unknown"}
    assert execute.call_count == 2


def test_stalled_login_allows_status_and_close(monkeypatch, tmp_path):
    import shutil
    from concurrent.futures import ThreadPoolExecutor
    from playwright.sync_api import BrowserType

    if not shutil.which("google-chrome"):
        pytest.skip("persistent profile test requires Chrome")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    launch = BrowserType.launch_persistent_context
    stalled = threading.Event()

    def offline(self, path, **kwargs):
        assert kwargs["headless"] is False
        assert "--ozone-platform=headless" not in kwargs["args"]
        kwargs["headless"] = True
        context = launch(self, path, offline=True, service_workers="block", **kwargs)
        context.set_default_navigation_timeout(3000)
        context.route(account.ACCOUNT, lambda route: stalled.set())
        return context

    monkeypatch.setattr(BrowserType, "launch_persistent_context", offline)
    instance = account.Profile()
    try:
        assert instance.run("login") == {"status": "login_pending"}
        assert stalled.wait(2)
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(instance.run, "auth_status").result(1) == {"status": "login_pending"}
            pool.submit(instance.close).result(2)
    finally:
        instance.close()


def test_queued_write_expires_before_launch(profile, browser, monkeypatch):
    sender = threading.get_ident()
    monkeypatch.setattr(account, "monotonic", lambda: 10 if threading.get_ident() == sender else 101)
    assert profile.run("set_cart_quantity", quantity=2) == {"status": "deadline_exceeded"}
    assert not browser.launches


def test_slow_browser_cleanup_does_not_block_reply_forever(profile, browser, monkeypatch):
    stall = threading.Event()

    @contextmanager
    def stalling_browser(path, headless):
        yield browser.page
        stall.wait(1)

    monkeypatch.setattr(account, "_browser", stalling_browser)
    monkeypatch.setattr(account, "_REPLY_WINDOW", 0.05)
    execute = Mock(return_value={"status": "ok"})
    monkeypatch.setitem(sys.modules, "aliexpress_ru_mcp.cart", SimpleNamespace(execute=execute))
    monkeypatch.setitem(sys.modules, "aliexpress_ru_mcp.storefront", SimpleNamespace(Storefront=Mock()))
    try:
        assert profile.run("remove_from_cart") == {"status": "outcome_unknown", "next": "get_cart"}
    finally:
        stall.set()
