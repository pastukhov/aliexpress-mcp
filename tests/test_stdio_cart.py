"""Real stdio, profile worker and browser against intercepted synthetic pages."""
import shutil
import sys
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import anyio
import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from playwright.sync_api import sync_playwright


def chrome():
    return shutil.which("google-chrome") or shutil.which("chromium")


# The fake store, like the real one, owns the quantity across Chrome launches.
# Its lifetime is the isolated stdio subprocess for one test.
_store = {"units": 1}


@contextmanager
def offline_browser(path, headless):
    from test_identity import CARD
    from test_storefront import CART, MINICART, choice_row

    # Persist only the first SKU's actual DOM updates across reads and launches.
    pages = {
        "https://aliexpress.ru/account": CARD.replace("Example", "private-account-name"),
        MINICART: choice_row(),
        "https://aliexpress.ru/cart": CART + """<script>
            const qty = document.querySelector('[class*=ProductNumAction__quantity__]');
            qty.textContent = "__UNITS__";
            new MutationObserver(() => fetch("/save-quantity", {
                method: "POST", body: qty.textContent
            }))
                .observe(qty, {childList: true});
        </script>""",
    }

    account_reads = 0
    # Drop the first GET after saving. Only the read should be repeated.
    failed_readback = False

    def intercept(route):
        nonlocal account_reads, failed_readback
        if (route.request.url == "https://aliexpress.ru/cart" and _store["units"] == 2
                and not failed_readback):
            failed_readback = True
            return route.abort("connectionreset")
        if route.request.url == "https://aliexpress.ru/save-quantity" and route.request.method == "POST":
            _store["units"] = int(route.request.post_data)
            return route.fulfill(status=204)
        html = pages.get(route.request.url)
        if html is None:
            route.abort()
        else:
            if route.request.url == "https://aliexpress.ru/account":
                account_reads += 1
                # The second account check must still wait for the name.
                if account_reads == 2:
                    html = CARD.replace("Example", "&nbsp;") + """
                        <script>setTimeout(() => document.querySelector("span").textContent =
                            "private-account-name", 150)</script>"""
            html = html.replace("__UNITS__", str(_store["units"]))
            route.fulfill(content_type="text/html", body='<meta charset="utf-8">' + html)

    with sync_playwright() as pw:
        with pw.chromium.launch_persistent_context(
            path, executable_path=chrome(), headless=headless, offline=True, service_workers="block",
        ) as context:
            context.route("**/*", intercept)
            yield context.new_page()
            print(f"account_reads={account_reads}", file=sys.stderr, flush=True)


async def check_cart(log):
    params = StdioServerParameters(command=sys.executable, args=[str(Path(__file__).resolve())])
    async with stdio_client(params, errlog=log) as streams:
        async with ClientSession(*streams) as session:
            await session.initialize()

            async def call(name, **args):
                result = await session.call_tool(name, args)
                assert not result.is_error, result.content
                assert "private-account-name" not in str(result)
                return result.structured_content

            initial = await call("get_cart")
            assert initial["status"] == "ok"
            assert initial["combo"]["status"] == "ok"
            cart = initial["regular"]
            first, second = cart["items"]
            assert (first["sku_id"], first["quantity"]) == ("101", 1)
            assert (second["sku_id"], second["quantity"]) == ("102", 2)
            target = dict(line_id=first["line_id"], revision=cart["revision"])

            changed = await call("set_cart_quantity", quantity=2, **target)
            assert changed["status"] == "updated"
            assert changed["cart"]["revision"] != cart["revision"]
            assert changed["cart"]["items"] == [first | {"quantity": 2}, second]

            stale = await call("set_cart_quantity", quantity=3, **target)
            assert stale["status"] == "revision_conflict"
            final = await call("get_cart")
            assert final["regular"] == changed["cart"]
            assert final["combo"] == initial["combo"]


def test_stdio_cart_revision_and_readback(tmp_path):
    pytest.importorskip("fcntl")
    if not chrome():
        pytest.skip("offline stdio cart test requires Chrome or Chromium")
    with (tmp_path / "stderr").open("w") as log:
        anyio.run(check_cart, log)
    messages = (tmp_path / "stderr").read_text()
    assert "private-account-name" not in messages
    # get_cart, quantity change, stale revision with recheck, get_cart
    assert [line for line in messages.splitlines() if line.startswith("account_reads=")] == [
        "account_reads=2", "account_reads=3", "account_reads=3", "account_reads=2",
    ]


if __name__ == "__main__":
    from aliexpress_ru_mcp import account, identity, server

    with TemporaryDirectory() as state, pytest.MonkeyPatch.context() as patch:
        patch.setenv("XDG_STATE_HOME", state)
        patch.setattr(account, "_browser", offline_browser)
        identity.state_dir().mkdir(mode=0o700)
        identity.begin_login()
        server.main()
