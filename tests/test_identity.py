"""Only synthetic, intercepted pages in fresh offline contexts."""
import shutil

import pytest
from playwright.sync_api import sync_playwright

from aliexpress_ru_mcp import identity


@pytest.fixture(scope="module")
def browser():
    exe = shutil.which("google-chrome") or shutil.which("chromium")
    if not exe:
        pytest.skip("offline identity tests require Chrome or Chromium")
    with sync_playwright() as pw:
        with pw.chromium.launch(executable_path=exe) as browser:
            yield browser


@pytest.fixture
def page(browser, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(identity, "_WAIT", 0.3)
    identity.state_dir().mkdir()
    with browser.new_context(offline=True, service_workers="block") as context:
        yield context.new_page()


CARD = """
<a class="RedUserInfo_RedUserInfo__nameCard__a" href="/settings">
    <span class="RedUserInfo_Card__text__b">Example</span>
    <span class="RedUserInfo_Card__text__b RedUserInfo_Card__subText__x">Details</span>
</a>"""
EXIT = '<div class="UserSettingsMenu_MenuItem__text__b">Выйти из аккаунта</div>'
LOGIN = '<button>Войти</button>'


def serve(page, html):
    page.context.route("**/*", lambda route: route.fulfill(
        body='<meta charset="utf-8">' + html, content_type="text/html"))


def test_binding_and_tab_isolation(page):
    serve(page, CARD)
    page.goto("https://aliexpress.ru/cart")
    assert not identity.login_complete(page)
    identity.begin_login()
    status, key = identity.identity(page)
    assert status == "authenticated" and key and "Example" not in key
    assert identity.identity(page) == (status, key)
    assert page.url == "https://aliexpress.ru/cart" and page.context.pages == [page]
    identity.begin_login()
    assert identity.identity(page)[1] != key
    serve(page, CARD.replace("Example", "Another"))
    other = identity.identity(page)[1]
    serve(page, CARD)
    assert other and identity.identity(page)[1] != other


def test_passive_login_watcher(page):
    serve(page, CARD)
    for url in ["https://example.org/account", "http://aliexpress.ru/account",
                "https://aliexpress.ru.example.org/account", "https://aliexpress.ru/item/1"]:
        page.goto(url)
        assert not identity.login_complete(page)
        assert page.url == url
    page.goto(identity.ACCOUNT)
    assert identity.login_complete(page)


@pytest.mark.parametrize("html,expected", [
    ("<button>Корзина</button>", "unknown"),
    ("<div hidden>" + CARD + "</div>", "unknown"),
    (CARD * 2, "unknown"),
    (LOGIN, "logged_out"),
    ('<script>location.replace("/_____tmd_____/punish")</script>', "challenge"),
])
def test_untrusted_or_missing_identity(page, html, expected):
    def handle(route):
        content = "" if "punish" in route.request.url else html
        route.fulfill(body='<meta charset="utf-8">' + content, content_type="text/html")
    page.context.route("**/*", handle)
    assert identity.identity(page) == (expected, None)


def test_refuse_global_logout(page):
    serve(page, EXIT.replace("аккаунта", "аккаунта на всех устройствах"))
    assert identity.logout(page) == "unknown"


def test_verify_logout(page):
    def handle(route):
        html = (EXIT.replace("<div ", """<div onclick="location='/account'" """)
                if route.request.url.endswith("/settings") else LOGIN)
        route.fulfill(body='<meta charset="utf-8">' + html, content_type="text/html")
    page.context.route("**/*", handle)
    assert identity.logout(page) == "logged_out"


def test_skip_logout_if_global_scope_is_in_separate_warning(page):
    clicks = []
    page.on("console", lambda msg: clicks.append(msg.text))
    serve(page, '<p>Завершить сеансы на всех устройствах</p>' +
          EXIT.replace('<div ', '<div onclick="console.log(123); this.remove()" '))
    assert identity.logout(page) == "unknown"
    assert "123" not in clicks


def test_no_binding_if_login_generation_missing(page):
    serve(page, CARD)
    assert identity.identity(page) == ("unknown", None)


@pytest.mark.parametrize("redirect,expected", [
    ("https://login.aliexpress.ru/?return=account", "logged_out"),
    ("https://login.aliexpress.ru/_____tmd_____/punish", "challenge"),
    ("https://login.aliexpress.ru.invalid/", "unknown"),
])
def test_login_redirect(page, redirect, expected):
    def handle(route):
        if route.request.url == identity.ACCOUNT:
            route.fulfill(content_type="text/html", body=f"<script>location.replace('{redirect}')</script>")
        else:
            route.fulfill(content_type="text/html", body=CARD)

    page.context.route("**/*", handle)
    assert identity.status(page) == expected
    assert not identity.login_complete(page)


@pytest.mark.parametrize("initial", ["", "&nbsp;"])
def test_account_name_arrives_after_visible_card(page, initial):
    identity.begin_login()
    serve(page, CARD)
    expected = identity.identity(page)
    assert expected[0] == "authenticated"
    serve(page, CARD.replace("Example", initial) + """
        <script>setTimeout(() => document.querySelector("span").textContent = "Example", 120)</script>""")
    assert identity.identity(page) == expected


@pytest.mark.parametrize("failure,expected,attempts", [
    ("connectionreset", "authenticated", 2),
    ("connectionclosed", "authenticated", 2),
    ("blockedbyclient", "unknown", 1),
    ("persistent", "unknown", 2),
])
def test_account_navigation_retry_is_bounded(page, failure, expected, attempts):
    identity.begin_login()
    calls = []

    def respond(route):
        calls.append(route.request.url)
        if failure == "persistent":
            return route.abort("connectionreset")
        if len(calls) == 1:
            return route.abort(failure)
        route.fulfill(content_type="text/html", body=CARD)

    page.context.route("**/*", respond)
    assert identity.identity(page)[0] == expected
    assert calls == [identity.ACCOUNT] * attempts
    assert page.context.pages == [page]


def test_duplicate_name_is_not_a_valid_identity(page):
    identity.begin_login()
    serve(page, CARD.replace("Example", 'A</span><span class="RedUserInfo_Card__text__b">B'))
    assert identity.identity(page) == ("unknown", None)


@pytest.mark.parametrize("persistent", [False, True])
@pytest.mark.parametrize("operation", ["status", "identity"])
def test_account_navigation_timeout_retries_once(page, monkeypatch, persistent, operation):
    identity.begin_login()
    calls = []
    goto = type(page).goto

    def short_navigation(probe, url, **kwargs):
        calls.append((probe, url, kwargs.get("timeout", 30_000)))
        if persistent or len(calls) == 1:
            kwargs["timeout"] = 200
        return goto(probe, url, **kwargs)

    def respond(route):
        if not persistent and len(calls) == 2:
            route.fulfill(content_type="text/html", body=CARD)

    monkeypatch.setattr(type(page), "goto", short_navigation)
    page.context.route("**/*", respond)
    result = identity.status(page) if operation == "status" else identity.identity(page)[0]
    assert result == ("unknown" if persistent else "authenticated")
    assert [url for _, url, _ in calls] == [identity.ACCOUNT] * 2
    assert calls[0][0] is not calls[1][0]
    assert sum(timeout for _, _, timeout in calls) < 30_000
    assert page.context.pages == [page]


@pytest.mark.parametrize("code,expected", [(503, "authenticated"), (403, "unknown"), (429, "unknown")])
def test_account_rejects_error_documents(page, code, expected):
    calls = []

    def respond(route):
        calls.append(route.request.method)
        route.fulfill(status=code if len(calls) == 1 else 200, content_type="text/html", body=CARD)

    page.context.route(identity.ACCOUNT, respond)
    assert identity.status(page) == expected
    assert calls == ["GET"] * (2 if code == 503 else 1)


@pytest.mark.parametrize("operation", ["status", "identity"])
def test_account_recovers_network_change(page, monkeypatch, operation):
    identity.begin_login()
    serve(page, CARD)
    calls = []
    goto = type(page).goto

    def navigate(tab, url, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            raise identity.Error("net::ERR_NETWORK_CHANGED")
        return goto(tab, url, **kwargs)

    monkeypatch.setattr(type(page), "goto", navigate)
    result = identity.status(page) if operation == "status" else identity.identity(page)[0]
    assert result == "authenticated"
    assert calls == [identity.ACCOUNT] * 2
