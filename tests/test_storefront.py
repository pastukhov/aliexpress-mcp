"""Offline DOM tests. Every page is served by Playwright, including redirects."""
from __future__ import annotations

import json
import shutil

import pytest
from playwright.sync_api import TimeoutError, sync_playwright

from aliexpress_ru_mcp import storefront
from aliexpress_ru_mcp.storefront import CartError, Storefront

MINICART = "https://aliexpress.ru/minicart?cart_type=1"


@pytest.fixture(scope="module")
def browser():
    exe = shutil.which("google-chrome") or shutil.which("chromium")
    if not exe:
        pytest.skip("offline storefront tests require Chrome or Chromium")
    with sync_playwright() as pw:
        with pw.chromium.launch(executable_path=exe) as browser:
            yield browser


@pytest.fixture
def page(browser, monkeypatch):
    monkeypatch.setattr(storefront, "_TIMEOUT", 800)
    monkeypatch.setattr(storefront, "_SELECT_WAIT", 0.6)
    context = browser.new_context(offline=True, service_workers="block")
    try:
        yield context.new_page()
    finally:
        context.close()


def row(sku, qty, checked=""):
    return f"""
    <section data-testid="productContainer">
        <a data-testid="productImageLink" href="/item/2_111.html?sku_id={sku}">image</a>
        <div data-testid="product"><a class="ProductDescription__title__x">Кружка</a></div>
        <div data-testid="productSku">Цвет {sku}</div>
        <label data-testid="productSelect"><input type="checkbox" {checked}
            onchange="document.querySelector('h1').innerText='Выбрано 0 из 2'"></label>
        <span class="ProductPrice__formattedPrice__x">1 234,50 ₽</span>
        <span class="ProductPrice__originalPrice__x">1 500 ₽</span>
        <span class="ProductPrice__discountPercent__x">−18%</span>
        <span class="ProductShippingInfo__delivery__x">до 11 янв, 56 ₽</span>
        <button data-testid="productDecrementButton" onclick="this.nextElementSibling.textContent--">-</button>
        <span class="ProductNumAction__quantity__x">{qty}</span>
        <button data-testid="productIncrementButton" onclick="
            const node=this.previousElementSibling;
            setTimeout(() => node.textContent++, 200)">+</button>
        <button data-testid="productRemoveButton" onclick="
            window.removing=this.parentNode; document.getElementById('confirm').showModal()">x</button>
    </section>
    """


CART = f"""
<h1>Выбрано 1 из 2</h1>
<a data-testid="storeLink">Лавка</a>
{row("101", 1)}
{row("102", 2, "checked")}
<div class="OrderInfo__row__x">1 товар, 2 шт.<span>2 469 ₽</span></div>
<div class="OrderInfo__row__x">Доставка до 11 янв, пн<br>56 ₽</div>
<div class="OrderInfo__row__x">К оформлению<br>2 525 ₽</div>
<dialog id="confirm">
  <h2>Удалить 1 товар</h2>
  <button onclick="removing.remove(); this.parentNode.close()">Удалить</button>
</dialog>
"""


def serve(page, html):
    page.route("**/*", lambda route: route.fulfill(
        body='<meta charset="utf-8">' + html, content_type="text/html"))


def test_regular_cart_two_skus(page):
    serve(page, CART)
    data = Storefront(page).read("regular")
    first, second = data["items"]
    assert first["sku_id"] == "101" and first["selected"] is False
    assert second == {
        "item_id": 111, "source_id": 2, "sku_id": "102", "quantity": 2,
        "available": True, "selected": True, "seller": "Лавка", "name": "Кружка",
        "options": "Цвет 102", "price_rub": 1234.5, "discount_rub": 265.5,
        "delivery_rub": 56,
    }
    assert data["totals"] == {
        "items_rub": 2469, "delivery_rub": 56, "discount_rub": None,
        "total_rub": 2525,
    }


def test_waits_until_all_rows_loaded(page):
    html = CART.replace(row("101", 1), "")
    serve(page, html + "<script>setTimeout(() => document.body.insertAdjacentHTML("
          f"'beforeend', {json.dumps(row('101', 1))}), 200)</script>")
    data = Storefront(page).read("regular")
    assert len(data["items"]) == 2


@pytest.mark.parametrize("html", [
    "<main>Загрузка…</main>",
    CART.replace("из 2", "из 3"),
    CART.replace("productSelect", "unknown"),
])
def test_unknown_or_partial_is_not_empty(page, html):
    serve(page, html)
    with pytest.raises(CartError):
        Storefront(page).read("regular")


def test_no_combo_does_not_read_regular_cart(page):
    serve(page, CART + '<div class="ComboHeader_ComboHeader__cart">'
          '<span class="ComboHeaderCart_Loader__spinner"></span></div>')
    with pytest.raises(CartError, match="cart_unavailable"):
        Storefront(page).read("combo")


def test_empty_requires_explicit_site_message(page):
    serve(page, "<h2>Корзина пуста</h2>")
    assert Storefront(page).read("regular")["items"] == []


def test_foreign_redirect_and_links_are_untrusted(page):
    serve(page, CART.replace('href="/item/', 'href="https://other.invalid/item/'))
    ui = Storefront(page)
    assert all(item["item_id"] is None for item in ui.read("regular")["items"])

    page.route("https://aliexpress.ru/cart", lambda route: route.fulfill(
        status=302, headers={"Location": "http://aliexpress.ru/cart"}))
    with pytest.raises(CartError):
        ui.read("regular")


def legacy_modal_only(page):
    page.route(MINICART, lambda route: route.fulfill(status=404, body="Not found"))


def combo(html):
    return f"""
    <div class="ComboHeader_ComboHeader__cart">
        <button onclick="cart.showModal()">Комбо-корзина</button>
    </div>
    <dialog id="cart"><h2>Комбо-корзина</h2>{html}</dialog>
    {row('777', 3)}
    """


@pytest.fixture
def catalog(monkeypatch):
    data = {"id": "111", "sourceId": 2, "skuInfo": {
        "priceList": [
            {"skuId": "103", "skuPropIds": "81", "availQuantity": 3},
            {"skuId": "104", "skuPropIds": "82", "availQuantity": 1},
        ],
        "propertyList": [{"name": "Цвет", "values": [
            {"id": "81", "displayName": "Синий"}, {"id": "82", "displayName": "Красный"},
        ]}],
    }}

    class Catalog:
        def city(self, name):
            return "city", "default"

        def product_data(self, item_id, source_id, city, sku_id):
            assert (item_id, source_id, city, sku_id) == (111, 2, "city", "103")
            return data, 2

    monkeypatch.setattr("aliexpress_ru_mcp.client.public_client", Catalog, raising=False)
    return data


@pytest.fixture
def ui(page, monkeypatch, catalog):
    monkeypatch.setattr(storefront, "identity", lambda page: ("authenticated", "A"))
    return Storefront(page)


@pytest.mark.parametrize("kind", ["regular", "combo"])
@pytest.mark.parametrize("operation", ["increment", "decrement", "select", "remove"])
def test_targets_exact_sku_and_waits_for_change(ui, page, kind, operation):
    cart_html = CART
    if operation == "remove":
        cart_html = CART.replace(row("102", 2, "checked"), row("102", 1, "checked"))
    serve(page, cart_html if kind == "regular" else combo(cart_html))
    if kind == "combo":
        legacy_modal_only(page)
    assert ui.identity() == ("authenticated", "A")
    first, second = ui.read(kind)["items"]
    ui.act(kind, operation, second)
    cart = page if kind == "regular" else page.locator("#cart")
    assert cart.locator("[class*=ProductNumAction__quantity__]").all_inner_texts() == {
        "increment": ["1", "3"], "decrement": ["1", "1"],
        "select": ["1", "2"], "remove": ["1"],
    }[operation]
    boxes = cart.locator("input")
    assert not boxes.first.is_checked()
    if operation != "remove":
        assert boxes.last.is_checked() == (operation != "select")
    assert first["sku_id"] == "101" and second["sku_id"] == "102"


@pytest.mark.parametrize("change", ["account", "heading", "duplicate", "price", "external"])
def test_stale_dom_or_changed_account_stops_click(ui, page, monkeypatch, change):
    serve(page, CART)
    ui.identity()
    second = ui.read("regular")["items"][1]
    if change == "account":
        monkeypatch.setattr(storefront, "identity", lambda page: ("authenticated", "B"))
    elif change == "heading":
        page.locator("h1").evaluate("e => e.textContent='Выбрано 1 из 45'")
    elif change == "duplicate":
        page.get_by_test_id("productImageLink").first.evaluate(
            "e => e.href='/item/2_111.html?sku_id=102'")
    elif change == "price":
        page.locator("[class*=formattedPrice]").first.evaluate("e => e.textContent='3 ₽'")
    else:
        page.goto("https://other.invalid/cart")
    page.evaluate("document.addEventListener('click', () => window.clicked=true)")
    with pytest.raises(CartError):
        ui.act("regular", "select", second)
    assert not page.evaluate("window.clicked")


def test_reorder_does_not_target_stale_index(ui, page):
    serve(page, CART)
    ui.identity()
    second = ui.read("regular")["items"][1]
    page.get_by_test_id("productContainer").first.evaluate(
        "node => node.parentElement.append(node)")
    ui.act("regular", "increment", second)
    assert page.locator("[class*=ProductNumAction__quantity__]").all_inner_texts() == ["3", "1"]


def axis(name, value, active=True):
    return f"""
    <div class="SnowSku_SkuPropertyItem__skuProp__x">
        <span class="SnowSku_SkuPropertyItem__propName__x">{name}:</span>
        <span class="SnowSku_SkuPropertyItem__propName__x">{value}</span>
        <button data-testid="skuProp" class="SnowSku_SkuPropertyItem__option{
            'Active' if active else ''}__x">{value}</button>
    </div>
    """


def product(kind="regular", qty=1, stock=10, script="", active=True):
    label = "В корзину" if kind == "regular" else "В комбо-корзину<br>325 ₽"
    return f"""
    <section class="HazeRoundedBox_HazeRoundedBox__box__x">
    <section data-testid="HazeProductPrice">
        <p>Осталось {stock} шт.</p>
        <span class="HazeProductPrice__availQuantityText">Цена за 1 штуку</span>
    </section>
    <div class="HazeProductWebLikeShare__article__x">Артикул 111</div>
    {axis("Цвет", "Синий", active)}
    <div>{qty}<button data-testid="incrementBtn"></button></div>
    <div class="HazeProductButtons_HazeProductButtons__wrap__x">
        <button onclick="window.clicked='payment'">Купить сейчас</button>
        <button data-testid="toCartBtn" onclick="window.clicked='add';this.innerText='В корзине'">{label}</button>
    </div>
    </section>
    <script>{script}</script>
    """


NEW = {"item_id": 111, "source_id": 2, "sku_id": "103", "quantity": 1, "selected": False}


def prepare_add(page, ui, html, kind="regular"):
    serve(page, CART if kind == "regular" else combo(CART))
    if kind == "combo":
        legacy_modal_only(page)
    page.route("https://aliexpress.ru/item/**", lambda route: route.fulfill(
        body='<meta charset="utf-8">' + html, content_type="text/html"))
    ui.identity()
    ui.read(kind)


@pytest.mark.parametrize("kind", ["regular", "combo"])
def test_add_exact_variant_only(ui, page, kind):
    prepare_add(page, ui, product(kind), kind)
    ui.act(kind, "add", NEW)
    assert page.url == "https://aliexpress.ru/item/2_111.html?sku_id=103"
    assert page.evaluate("window.clicked") == "add"


@pytest.mark.parametrize("html,code", [
    (product(script="setTimeout(() => history.replaceState(null,'','?sku_id=109'),150)"),
     "sku_unconfirmed"),
    (product(script="history.replaceState(null,'','/item/111.html?sku_id=103')"), "sku_unconfirmed"),
    (product(active=False), "sku_unconfirmed"),
    (product(qty=2), "interface_changed"),
    (product().replace('data-testid="incrementBtn"', ''), "interface_changed"),
    (product(stock=0), "item_unavailable"),
    (product("combo"), "interface_changed"),
    (product().replace('Купить сейчас', 'В корзину').replace(
        '<button onclick=', '<button data-testid="toCartBtn" onclick='), "interface_changed"),
])
def test_add_does_not_trust_requested_url_or_ambiguous_button(ui, page, html, code):
    prepare_add(page, ui, html)
    with pytest.raises(CartError, match=code):
        ui.act("regular", "add", NEW)
    assert not page.evaluate("window.clicked")


def test_disabled_select_control_and_unknown_money(page):
    html = CART.replace('<label data-testid="productSelect">',
                        '<button disabled data-testid="productSelect">', 1).replace(
                            '</label>', '</button>', 1)
    html = html.replace("до 11 янв, 56 ₽", "до 11 янв")
    serve(page, html)
    item = Storefront(page).read("regular")["items"][0]
    assert item["available"] is False
    assert item["delivery_rub"] is None


def test_hidden_empty_state_is_not_empty(page):
    serve(page, '<h2 hidden>Корзина пуста</h2>')
    with pytest.raises(CartError):
        Storefront(page).read("regular")


def test_challenge_redirect(page):
    serve(page, "<script>history.replaceState(null,'','/_____tmd_____/punish')</script>")
    with pytest.raises(CartError, match="challenge"):
        Storefront(page).read("regular")


def test_wrong_remove_dialog_is_not_confirmed(ui, page):
    serve(page, CART.replace("Удалить 1 товар", "Удалить 2 товара"))
    ui.identity()
    first = ui.read("regular")["items"][0]

    with pytest.raises(TimeoutError):
        ui.act("regular", "remove", first)
    assert page.get_by_test_id("productContainer").count() == 2


@pytest.mark.parametrize("problem", [
    "wrong_label", "duplicate_labels", "unknown_sku", "unknown_axis", "source", "item",
    "wrong_button", "unknown_stock",
])
def test_url_with_requested_sku_is_insufficient(ui, page, catalog, problem):
    html = product()
    info = catalog["skuInfo"]
    if problem == "wrong_label":
        html = html.replace("Синий", "Красный")
    elif problem == "duplicate_labels":
        info["propertyList"][0]["values"][1]["displayName"] = "Синий"
    elif problem == "unknown_sku":
        info["priceList"][0]["skuId"] = "123"
    elif problem == "unknown_axis":
        info["priceList"][0]["skuPropIds"] += ",85"
    elif problem == "source":
        catalog["sourceId"] = 0
    elif problem == "item":
        catalog["id"] = "112"
    elif problem == "wrong_button":
        html = html.replace("Синий</button>", "Красный</button>")
    elif problem == "unknown_stock":
        del info["priceList"][0]["availQuantity"]
    prepare_add(page, ui, html)
    with pytest.raises(CartError, match="sku_unconfirmed"):
        ui.act("regular", "add", NEW)
    assert not page.evaluate("window.clicked")


@pytest.mark.parametrize("valid", [False, True])
def test_match_every_active_axis(ui, page, catalog, valid):
    info = catalog["skuInfo"]
    info["propertyList"].append({"name": "Размер", "values": [{"id": "91", "name": "XL"}]})
    for sku in info["priceList"]:
        sku["skuPropIds"] += ",91"
    prepare_add(page, ui, product() + axis("Размер", "XL" if valid else "XS"))
    if valid:
        ui.act("regular", "add", NEW)
        assert page.evaluate("window.clicked") == "add"
    else:
        with pytest.raises(CartError, match="sku_unconfirmed"):
            ui.act("regular", "add", NEW)
        assert not page.evaluate("window.clicked")


@pytest.mark.parametrize("state", ["valid", "other_article", "other_button", "out_of_stock"])
def test_single_sku_needs_matching_article_and_no_options(ui, page, catalog, state):
    catalog["skuInfo"] = {"propertyList": [], "priceList": [
        {"skuId": "103", "availQuantity": 0 if state == "out_of_stock" else 3},
    ]}
    html = product().replace(axis("Цвет", "Синий"), "")
    if state == "other_article":
        html = html.replace("Артикул 111", "Артикул 1110")
    elif state == "other_button":
        html += axis("Размер", "XL", active=False)
    prepare_add(page, ui, html)
    if state == "valid":
        ui.act("regular", "add", NEW)
        assert page.evaluate("window.clicked") == "add"
    else:
        with pytest.raises(CartError, match="item_unavailable|sku_unconfirmed"):
            ui.act("regular", "add", NEW)
        assert not page.evaluate("window.clicked")


@pytest.mark.parametrize("changed", ["account", "sku", "preexisting", "node", "swapped_dialog"])
def test_untrusted_remove_confirmation_is_never_clicked(ui, page, monkeypatch, changed):
    serve(page, CART)
    ui.identity()
    first = ui.read("regular")["items"][0]
    if changed == "account":
        monkeypatch.setattr(storefront, "identity", lambda page: (
            "authenticated", "B" if page.locator("dialog[open]").count() else "A"))
    elif changed == "swapped_dialog":
        def swap(page):
            if page.locator("dialog[open]").count():
                page.evaluate("""() => {
                    const modal = document.querySelector("dialog");
                    const copy = modal.cloneNode(true);
                    copy.querySelector("button").onclick = () => window.clicked=true;
                    modal.replaceWith(copy);
                }""")
            return "authenticated", "A"
        monkeypatch.setattr(storefront, "identity", swap)
    elif changed == "preexisting":
        page.evaluate("document.getElementById('confirm').show()")
    else:
        replacement = ("node.querySelector('a').href='/item/2_111.html?sku_id=905'"
                       if changed == "sku" else "node.replaceWith(node.cloneNode(true))")
        page.get_by_test_id("productRemoveButton").first.evaluate(
            "b => b.addEventListener('click', () => {const node=b.parentNode;" + replacement + "})")
    page.evaluate("() => {document.querySelector('dialog button').onclick=() => window.clicked=true}")
    with pytest.raises((RuntimeError, CartError, TimeoutError)):
        ui.act("regular", "remove", first)
    assert not page.evaluate("window.clicked")


def test_debounced_selection_survives_navigation(ui, page):
    serve(page, CART + """<script>
        const box = document.querySelectorAll('input')[1];
        box.addEventListener('change', () => setTimeout(() => localStorage.saved='yes',350));
        if (localStorage.saved) {
            box.checked=false;
            document.querySelector('h1').innerText='Выбрано 0 из 2';
        }
    </script>""")
    ui.identity()
    second = ui.read("regular")["items"][1]
    ui.act("regular", "select", second)
    assert ui.read("regular")["items"][1]["selected"] is False


def test_public_client_is_shared_and_uses_no_account_browser(monkeypatch):
    from aliexpress_ru_mcp import client

    monkeypatch.setattr(client, "_public", None, raising=False)
    monkeypatch.setattr(client, "AliexpressClient", object)
    assert client.public_client() is client.public_client()


@pytest.mark.parametrize("inner,aria,allowed", [
    ('<img alt="">', "", True),
    ('<img alt="Красный">', "", False),
    ('Синий<img alt="Красный">', "Синий", False),
    ('<img alt="Синий">', "Красный", False),
])
def test_active_button_image_and_accessible_name(ui, page, inner, aria, allowed):
    html = product().replace("Синий</button>", inner + "</button>").replace(
        'data-testid="skuProp"', f'data-testid="skuProp" aria-label="{aria}"')
    prepare_add(page, ui, html)
    if allowed:
        ui.act("regular", "add", NEW)
        assert page.evaluate("window.clicked") == "add"
    else:
        with pytest.raises(CartError, match="sku_unconfirmed"):
            ui.act("regular", "add", NEW)
        assert not page.evaluate("window.clicked")


@pytest.mark.parametrize("result", ["saved", "failed", "pending"])
def test_awaits_post_click_write_after_preexisting_network_idle(ui, page, monkeypatch, result):
    if result != "pending":
        monkeypatch.setattr(storefront, "_TIMEOUT", 2500)
    serve(page, CART + """<script>
        document.querySelectorAll('input')[1].addEventListener('change', () => {
            setTimeout(() => fetch('/save', {method: 'POST'})
                .then(() => window.saved=true, () => window.saved=false), 350);
            setTimeout(() => fetch('/release'), 1000);
        });
    </script>""")
    requests = []
    page.route("**/save", lambda route: requests.append(route))

    def release(route):
        if result == "saved":
            requests[0].fulfill(body="ok")
        elif result == "failed":
            requests[0].abort()
        route.fulfill(body="ok")

    page.route("**/release", release)
    ui.identity()
    second = ui.read("regular")["items"][1]
    page.wait_for_load_state("networkidle")
    if result != "pending":
        ui.act("regular", "select", second)
        assert page.evaluate("window.saved") is (result == "saved")
    else:
        with pytest.raises(TimeoutError):
            ui.act("regular", "select", second)
        requests[0].abort()
    assert len(requests) == 1


@pytest.mark.parametrize("operation", ["increment", "remove", "add"])
def test_deadline_rechecked_after_page_or_dialog_load(ui, page, monkeypatch, operation):
    from aliexpress_ru_mcp import cart as api

    if operation == "add":
        prepare_add(page, ui, product())
        item = NEW
    else:
        serve(page, CART)
        ui.identity()
        item = ui.read("regular")["items"][0]
    ui.deadline = 42

    def now():
        if operation == "remove" and not page.locator("dialog[open]").count():
            return 41
        if operation == "add" and "/item/" not in page.url:
            return 41
        return 42

    monkeypatch.setattr(api, "monotonic", now, raising=False)
    with pytest.raises(CartError, match="deadline_exceeded"):
        ui.act("regular", operation, item)
    if operation == "add":
        assert not page.evaluate("window.clicked")
    else:
        assert page.locator("[class*=ProductNumAction__quantity__]").all_inner_texts() == ["1", "2"]


def test_recommendation_is_never_an_add_target(ui, page):
    html = product("combo") + '<aside><button onclick="window.clicked=true">В корзину</button></aside>'
    prepare_add(page, ui, html)
    with pytest.raises(CartError, match="interface_changed"):
        ui.act("regular", "add", NEW)
    assert not page.evaluate("window.clicked")


@pytest.mark.parametrize("change", ["label", "aria", "quantity", "ownership"])
def test_recheck_purchase_section_after_trial_click(ui, page, monkeypatch, change):
    from playwright.sync_api import ElementHandle

    click = ElementHandle.click

    def mutate(button, **kwargs):
        result = click(button, **kwargs)
        if kwargs.get("trial"):
            button.evaluate({
                "label": "b => b.innerText='Купить сейчас'",
                "aria": "b => {b.setAttribute('aria-label','В корзину'); b.innerText='Купить сейчас'}",
                "quantity": """b => document.querySelector(
                    '[data-testid=incrementBtn]').parentElement.firstChild.data='2'""",
                "ownership": "b => document.body.append(b)",
            }[change])
        return result

    monkeypatch.setattr(ElementHandle, "click", mutate)
    prepare_add(page, ui, product())
    with pytest.raises(CartError, match="interface_changed"):
        ui.act("regular", "add", NEW)
    assert not page.evaluate("window.clicked")


EMPTY_COMBO = """
<div class="ChoiceCartStates_EmptyCart__containerCombo__abc">
  <span class="ChoiceCartStates_EmptyCart__text__abc">В комбо-корзине нет ни одного товара</span>
</div>
<a href="/cart">Ещё 2 товара в основной корзине</a>
"""


def serve_minicart(page, html, href=MINICART):
    serve(page, CART + f'<div class="ComboHeader_ComboHeader__cart__x">'
          f'<a href="{href}">Собери комбо из товаров на 1 000 ₽</a></div>')
    page.route(MINICART, lambda route: route.fulfill(
        body='<meta charset="utf-8">' + html, content_type="text/html"))


def test_explicit_empty_state_at_fixed_minicart(page):
    serve_minicart(page, EMPTY_COMBO)
    ui = Storefront(page)
    data = ui.read("combo")
    assert page.url == MINICART
    assert data["items"] == []
    assert all(value is None for value in data["totals"].values())
    page.locator("span").first.evaluate("n => n.remove()")
    with pytest.raises(CartError, match="revision_conflict"):
        ui.act("combo", "add", NEW)
    assert page.url == MINICART


@pytest.mark.parametrize("html", [
    CART, "<h2>Корзина пуста</h2>", EMPTY_COMBO.replace("<span ", "<span hidden "),
    EMPTY_COMBO + CART, EMPTY_COMBO.replace("нет ни одного товара", "ошибка"),
])
def test_unconfirmed_minicart_never_reports_empty(page, html):
    serve_minicart(page, html)
    with pytest.raises(CartError, match="cart_unavailable"):
        Storefront(page).read("combo")


@pytest.mark.parametrize("href", ["https://other.invalid/minicart?cart_type=1",
                                  "/minicart?cart_type=0", "/minicart?cart_type=1&cart_type=0"])
def test_legacy_modal_ignores_untrusted_links(page, href):
    serve_minicart(page, EMPTY_COMBO, href)
    legacy_modal_only(page)
    with pytest.raises(CartError, match="cart_unavailable"):
        Storefront(page).read("combo")
    assert page.url == "https://aliexpress.ru/top"


def choice_product():
    return product("combo").replace('<div>1<button data-testid="incrementBtn"></button></div>', '')


def test_add_one_to_verified_empty_minicart(page, ui):
    serve_minicart(page, EMPTY_COMBO)
    page.route("https://aliexpress.ru/item/**", lambda route: route.fulfill(
        body='<meta charset="utf-8">' + choice_product(), content_type="text/html"))
    ui.identity()
    ui.read("combo")
    ui.act("combo", "add", NEW)
    assert page.evaluate("window.clicked") == "add"


@pytest.mark.parametrize("html", [
    choice_product().replace("Цена за 1 штуку", "Цена за 2 штуки"),
    choice_product().replace("Цена за 1 штуку", '<input type="number" value="2">Цена за 1 штуку'),
])
def test_require_single_unit_choice_product(ui, page, html):
    prepare_add(page, ui, html, "combo")
    with pytest.raises(CartError):
        ui.act("combo", "add", NEW)
    assert not page.evaluate("window.clicked")


def test_add_does_not_wait_for_unrelated_assets(ui, page, monkeypatch):
    from playwright.sync_api import Page
    goto = Page.goto

    def navigate(self, url, **kwargs):
        if "/item/" in url:
            kwargs["timeout"] = 1500
        return goto(self, url, **kwargs)

    monkeypatch.setattr(Page, "goto", navigate)
    prepare_add(page, ui, choice_product() + '<img src="/slow.png">', "combo")
    page.route("**/slow.png", lambda route: None)
    ui.act("combo", "add", NEW)
    assert page.evaluate("window.clicked") == "add"


def choice_row(qty=1):
    href = "/item/111.html?sku_id=101"
    return f"""
    <span class="ChoiceCartProductListTopSelect__itemsCount__a">Выбрано 1 из 1</span>
    <div class="ComboHeaderCart_OrderInfo__row__x">1 товар<br>150 ₽</div>
    <div class="ChoiceCartProductList_ChoiceCartProductList__container__x">
      <div class="ChoiceCartProductList_ProductCard__container__x">
        <label class="choice-checkbox_ChoiceCheckbox__root__x"><input type=checkbox checked></label>
        <a class="ChoiceCartProductList_ProductCard__pictureWrap__x" href="{href}"></a>
        <a class="ChoiceCartProductList_ProductCard__textContainer__x" href="{href}">
          <span class="ChoiceCartProductList_ProductCard__productTitle__x">Наклейки</span>
          <span class="ChoiceCartProductList_ProductCard__productTitle__x">Red</span>
        </a>
        <div class="ChoiceCartProductList_ProductCardActions__price__x">150 ₽</div>
        <s class="ChoiceCartProductList_ProductCardActions__secondPrice__x">200 ₽</s>
        <div class="ChoiceCartProductList_ProductNumAction__container__x">
          <button onclick="window.clicked='left'"><svg class="TrashBin__icon"></svg></button>
          <span class="ChoiceCartProductList_ProductNumAction__count__x">{qty}</span>
          <button onclick="this.previousElementSibling.innerText='2'"><svg><path d="M17 3a1 1 0 10-2 0v12H3a1 1 0 100 2h12v12a1 1 0 102 0V17h12a1 1 0 100-2H17V3z"/></svg></button>
        </div>
      </div>
    </div>"""


def test_choice_increment_exact_sku(ui, page):
    serve_minicart(page, choice_row())
    ui.identity()
    data = ui.read("combo")
    item, = data["items"]
    assert item["sku_id"] == "101" and item["item_id"] == 111
    assert (item["selected"], item["quantity"], item["options"]) == (True, 1, "Red")
    assert item["price_rub"] == 150 and data["totals"]["items_rub"] == 150
    ui.act("combo", "increment", item)
    assert page.locator('[class*=ProductNumAction__count__]').inner_text() == "2"
    assert not page.evaluate("window.clicked")


@pytest.mark.parametrize("html", [choice_row().replace("из 1", "из 2"),
                                   choice_row().replace("sku_id=101", "sku_id=102", 1),
                                   choice_row() + EMPTY_COMBO])
def test_choice_reject_partial_rows(ui, page, html):
    serve_minicart(page, html)
    with pytest.raises(CartError):
        ui.read("combo")


def test_wait_for_choice_totals(ui, page):
    html = choice_row().replace("ComboHeaderCart_OrderInfo__row__x", "pending")
    serve_minicart(page, html + """<script>setTimeout(() => {
        document.querySelector('.pending').className='ComboHeaderCart_OrderInfo__row__x'
    }, 250)</script>""")
    assert ui.read("combo")["totals"]["items_rub"] == 150


def test_choice_decrement(ui, page):
    html = choice_row(2).replace('class="TrashBin__icon"></svg>',
        '><path d="M4 16a1 1 0 011-1h26"/></svg>').replace(
        "window.clicked='left'", "this.nextElementSibling.innerText='1'")
    serve_minicart(page, html)
    ui.identity()
    item, = ui.read("combo")["items"]
    ui.act("combo", "decrement", item)
    assert page.locator('[class*=ProductNumAction__count__]').inner_text() == "1"


def test_choice_trash_and_minus_are_not_interchangeable(ui, page):
    serve_minicart(page, choice_row(2))
    ui.identity()
    item, = ui.read("combo")["items"]
    with pytest.raises(CartError):
        ui.act("combo", "decrement", item)
    assert not page.evaluate("window.clicked")


def test_choice_remove_direct(ui, page):
    html = choice_row().replace("window.clicked='left'", "this.closest('[class*=ProductCard__container__]').remove()")
    serve_minicart(page, html)
    ui.identity()
    item, = ui.read("combo")["items"]
    ui.act("combo", "remove", item)
    assert not page.locator('[class*=ProductNumAction__count__]').count()


def test_choice_remove_modal(ui, page):
    html = choice_row().replace("window.clicked='left'", "document.getElementById('ask').hidden=false")
    serve_minicart(page, html + """
        <div class="red-ali-kit_Modal__content__x" id="ask" hidden>
          <h3>Удалить 1&nbsp;товар</h3>
          <button>Оставить</button>
          <button onclick="document.querySelector('[class*=ProductCard__container__]').remove()">Удалить</button>
        </div>""")
    ui.identity()
    item, = ui.read("combo")["items"]
    ui.act("combo", "remove", item)
    assert not page.locator('[class*=ProductNumAction__count__]').count()


def test_regular_single_unit_offer_without_quantity_picker(ui, page):
    html = product().replace('<div>1<button data-testid="incrementBtn"></button></div>', '')
    prepare_add(page, ui, html)
    ui.act("regular", "add", NEW)
    assert page.evaluate("window.clicked") == "add"


@pytest.mark.parametrize("replacement", [
    '<input type="number" value="2">', '<div role="spinbutton">2</div>',
    '<div>2<button>+</button></div>', '<button data-testid="decrementBtn">-</button>',
])
def test_regular_unknown_quantity_controls_block_add(ui, page, replacement):
    html = product().replace('<div>1<button data-testid="incrementBtn"></button></div>', replacement)
    prepare_add(page, ui, html)
    with pytest.raises(CartError, match="interface_changed"):
        ui.act("regular", "add", NEW)
    assert not page.evaluate("window.clicked")


def test_wait_for_debounced_regular_selection(ui, page, monkeypatch):
    monkeypatch.setattr(storefront, "_TIMEOUT", 4500)
    monkeypatch.setattr(storefront, "_SELECT_WAIT", 3.0)
    serve(page, CART + """<script>
        document.querySelectorAll('input')[1].addEventListener('change', () => {
            fetch('/metrics', {method: 'POST'});
            setTimeout(() => fetch('/api/cart/select', {method: 'POST'})
                .then(() => window.persisted = true), 1900);
        });
    </script>""")
    ui.identity()
    second = ui.read("regular")["items"][1]
    ui.act("regular", "select", second)
    assert page.evaluate("window.persisted") is True


def test_regular_remove_kit_dialog(ui, page):
    html = CART.replace('<dialog id="confirm">', '<div id="confirm" class="red-ali-kit_Modal__content__x" hidden>')
    html = html.replace("</dialog>", "</div>").replace(".showModal()", ".hidden=false")
    html = html.replace("this.parentNode.close()", "this.parentNode.hidden=true")
    serve(page, html)
    ui.identity()
    first = ui.read("regular")["items"][0]
    ui.act("regular", "remove", first)
    assert page.get_by_test_id("productContainer").count() == 1


def test_cart_onboarding_backdrop_dismissed_before_rechecking_target(ui, page):
    serve(page, CART + """
        <div class="ShipToHeaderItem_Tooltip__tooltipContent__x">Вы находитесь в городе?</div>
        <div class="OnboardingContextWidget_Overlay__overlay__x"
             style="position:fixed;inset:0" onclick="this.remove()"></div>""")
    ui.identity()
    first = ui.read("regular")["items"][0]
    assert page.locator("[class*=OnboardingContextWidget]").count() == 1
    ui.act("regular", "increment", first)
    assert page.locator("[class*=ProductNumAction__quantity__]").all_inner_texts() == ["2", "2"]


def test_cart_never_clicks_unrecognized_overlay(ui, page):
    serve(page, CART + """
        <div class="OnboardingContextWidget_Overlay__overlay__x"
             style="position:fixed;inset:0" onclick="window.clicked=true"></div>""")
    ui.identity()
    first = ui.read("regular")["items"][0]
    with pytest.raises(CartError, match="interface_changed"):
        ui.act("regular", "increment", first)
    assert not page.evaluate("window.clicked")


def choice_pair():
    marker = '<div class="ChoiceCartProductList_ChoiceCartProductList__container__x">'
    header, row_html = choice_row().split(marker)
    other = row_html.replace('sku_id=101', 'sku_id=102').replace('Red', 'Black')
    return (header.replace('1 из 1', '2 из 2').replace('1 товар<br>150', '2 товара<br>300')
            + '<label><input id="all" type="checkbox" checked></label>'
            + marker + row_html + marker + other)


def test_minicart_select_exact_sku_and_wait_for_save(ui, page, monkeypatch):
    monkeypatch.setattr(storefront, "_TIMEOUT", 3000)
    monkeypatch.setattr(storefront, "_SELECT_WAIT", 2)
    serve_minicart(page, choice_pair() + """<script>
        document.addEventListener('change', () => setTimeout(() => {
            fetch('/cart/select', {method: 'POST'}).then(() => window.saved = true)
        }, 950))
    </script>""")
    ui.identity()
    first, second = ui.read("combo")["items"]
    assert first["item_id"] == second["item_id"] and second["sku_id"] == "102"
    ui.act("combo", "select", second)
    assert page.evaluate("window.saved") is True
    assert page.locator("input").evaluate_all("els => els.map(e => e.checked)") == [True, True, False]


@pytest.mark.parametrize("change", ['for="all"', 'hidden', 'aria-disabled="true"'])
def test_minicart_reject_unsafe_selection(ui, page, change):
    html = choice_pair().replace('<label class="choice-checkbox', f'<label {change} class="choice-checkbox')
    serve_minicart(page, html)
    ui.identity()
    with pytest.raises(CartError):
        first, _ = ui.read("combo")["items"]
        ui.act("combo", "select", first)
    assert page.locator("input").evaluate_all("els => els.every(e => e.checked)")


def test_choice_visual_selection_overrides_stale_hidden_input(ui, page):
    checked = '<span class="choice-checkbox_ChoiceCheckbox__checkbox__x choice-checkbox_ChoiceCheckbox__checked__x"><svg class="choice-checkbox_ChoiceCheckbox__icon__x"></svg></span>'
    unchecked = '<span class="choice-checkbox_ChoiceCheckbox__checkbox__x"></span>'
    html = choice_pair().replace('2 из 2', '1 из 2').replace('2 товара<br>300', '1 товар<br>150')
    html = html.replace('type=checkbox checked>', 'type=checkbox checked style="opacity:0">' + checked, 1)
    html = html.replace('type=checkbox checked>', 'type=checkbox checked style="opacity:0">' + unchecked)
    serve_minicart(page, html)
    ui.identity()
    first, second = ui.read("combo")["items"]
    assert first["selected"] is True and second["selected"] is False


@pytest.mark.parametrize("markup", [
    '<input type=checkbox checked hidden>',
    '<input type=checkbox checked style="opacity:0">',
    '<input type=checkbox checked><span class="choice-checkbox_ChoiceCheckbox__checkbox__x choice-checkbox_ChoiceCheckbox__checked__x">?</span>',
])
def test_choice_cannot_infer_selection_from_hidden_or_inconsistent_controls(ui, page, markup):
    serve_minicart(page, choice_row().replace('<input type=checkbox checked>', markup))
    with pytest.raises(CartError, match="cart_unavailable"):
        ui.read("combo")


def test_choice_reselect_when_native_input_is_already_checked(ui, page):
    html = choice_row().replace('1 из 1', '0 из 1').replace('type=checkbox checked>', """
        type=checkbox checked style="opacity:0">
        <span class="choice-checkbox_ChoiceCheckbox__checkbox__x">○</span>""")
    serve_minicart(page, html + """<script>
        document.querySelector("label").onclick = event => {
            event.preventDefault()
            const mark = document.querySelector("label span")
            mark.classList.add("choice-checkbox_ChoiceCheckbox__checked__x")
            mark.innerHTML = '<svg class="choice-checkbox_ChoiceCheckbox__icon__x"></svg>'
        }
    </script>""")
    ui.identity()
    item, = ui.read("combo")["items"]
    assert item["selected"] is False
    ui.act("combo", "select", item)
    assert page.locator("label svg").count() == 1


def test_choice_does_not_depend_on_top_catalog(page):
    visits = []

    def respond(route):
        visits.append(route.request.url)
        html = choice_row() if route.request.url == MINICART else '<div class="ComboHeaderCart_Loader"></div>'
        route.fulfill(content_type="text/html", body='<meta charset="utf-8">' + html)

    page.route("**/*", respond)
    item, = Storefront(page).read("combo")["items"]
    assert item["sku_id"] == "101"
    assert visits == [MINICART]


@pytest.mark.parametrize("error", ["reset", "bad_gateway"])
def test_choice_recovers_one_transient_get(page, error):
    calls = []

    def respond(route):
        calls.append(route.request.method)
        if len(calls) == 1:
            if error == "reset":
                return route.abort("connectionreset")
            return route.fulfill(status=502, body="Bad gateway")
        route.fulfill(content_type="text/html", body='<meta charset="utf-8">' + choice_row())

    page.context.route(MINICART, respond)
    assert Storefront(page).read("combo")["items"][0]["sku_id"] == "101"
    assert calls == ["GET", "GET"]


def test_choice_waits_for_late_totals_without_reloading(page):
    serve_minicart(page, choice_row().replace("ComboHeaderCart_OrderInfo__row__x", "pending")
                   + """<script>setTimeout(() => {
        document.querySelector('.pending').className='ComboHeaderCart_OrderInfo__row__x'
    }, 1050)</script>""")
    requests = []
    page.on("request", lambda r: requests.append(r.url))
    assert Storefront(page).read("combo")["totals"]["items_rub"] == 150
    assert requests.count(MINICART) == 1


@pytest.mark.parametrize("status,expected", [(503, 2), (429, 1), (403, 1)])
def test_choice_does_not_trust_error_document(page, status, expected):
    calls = []

    def respond(route):
        calls.append(route.request.method)
        route.fulfill(status=status, content_type="text/html", body='<meta charset="utf-8">' + EMPTY_COMBO)

    page.context.route(MINICART, respond)
    with pytest.raises(CartError, match="cart_unavailable"):
        Storefront(page).read("combo")
    assert len(calls) == expected


@pytest.mark.parametrize("kind", ["regular", "combo"])
@pytest.mark.parametrize("failure", ["timeout", "closed", "gateway", "network_changed"])
def test_cart_transient_read_recovers(page, monkeypatch, kind, failure):
    url = MINICART if kind == "combo" else "https://aliexpress.ru/cart"
    calls = []
    goto = type(page).goto

    def navigate(tab, destination, **kwargs):
        calls.append((tab, destination))
        if len(calls) == 1 and failure == "network_changed":
            raise storefront.Error("net::ERR_NETWORK_CHANGED")
        if len(calls) == 1 and failure == "timeout":
            raise TimeoutError("stalled request")
        return goto(tab, destination, **kwargs)

    def respond(route):
        if len(calls) == 1:
            if failure == "closed":
                return route.abort("connectionclosed")
            return route.fulfill(status=504, body="Gateway timeout")
        html = choice_row() if kind == "combo" else CART
        route.fulfill(content_type="text/html", body='<meta charset="utf-8">' + html)

    page.context.route(url, respond)
    monkeypatch.setattr(type(page), "goto", navigate)
    ui = Storefront(page)
    assert ui.read(kind)["items"][0]["sku_id"] == "101"
    assert [dest for _, dest in calls] == [url, url]
    if failure == "timeout":
        assert ui.page is not page and page.is_closed()


def test_cart_distinguishes_catalog_throttling_before_click(ui, page, monkeypatch):
    def throttled(*args):
        raise storefront.client.RateLimited("private details")

    monkeypatch.setattr(storefront, "_catalog_options", throttled)
    prepare_add(page, ui, product())
    with pytest.raises(CartError, match="^rate_limited$") as error:
        ui.act("regular", "add", NEW)
    assert error.value.rate_limit_source == "catalog"
    assert not page.evaluate("window.clicked")


@pytest.mark.parametrize("kind", ["regular", "combo"])
@pytest.mark.parametrize("case", [
    "ok", "wrong_item", "wrong_sku", "sold_out", "rate_limit", "wrong_dom",
    "throttled", "no_price", "duplicate_query",
])
def test_verify_card_response_without_second_catalog_request(page, ui, catalog, monkeypatch, kind, case):
    url = storefront.client.PRODUCT_URL + "?sourceId=2&sku_id=103&productId=111"
    if case == "duplicate_query":
        url += "&sku_id=104"
    html = product(kind, script=f"fetch('{url}')", active=case != "wrong_dom")
    if case == "no_price":
        html = html.replace("HazeProductPrice", "missing")
    prepare_add(page, ui, html, kind)
    if case == "wrong_item":
        catalog["id"] = "112"
    if case == "wrong_sku":
        catalog["skuInfo"]["priceList"][0]["skuId"] = "105"
    if case == "sold_out":
        catalog["skuInfo"]["priceList"][0]["availQuantity"] = 0
    calls = []

    def respond(route):
        calls.append("card")
        payload = {"error": "RGV587_ERROR::SM"} if case == "throttled" else {"data": catalog}
        route.fulfill(status=429 if case in ("rate_limit", "no_price") else 200, json=payload)

    def extra(*args):
        calls.append("extra")
        return {"Цвет": "Синий"}

    page.route(url, respond)
    monkeypatch.setattr(storefront, "_catalog_options", extra)
    if case == "ok":
        ui.act(kind, "add", NEW)
        assert page.evaluate("window.clicked") == "add"
    else:
        code = "item_unavailable" if case == "sold_out" else "sku_unconfirmed"
        if case in ("throttled", "rate_limit", "no_price"):
            code = "rate_limited"
        with pytest.raises(CartError, match=code) as error:
            ui.act(kind, "add", NEW)
        if code == "rate_limited":
            assert error.value.rate_limit_source == "productData"
        assert not page.evaluate("window.clicked")
    assert calls == ["card"]


@pytest.mark.parametrize("kind", ["regular", "combo"])
def test_one_account_check_between_snapshot_and_cart_click(ui, page, monkeypatch, kind):
    serve(page, CART if kind == "regular" else combo(CART))
    if kind == "combo":
        legacy_modal_only(page)
    probes = []
    monkeypatch.setattr(storefront, "identity", lambda p: probes.append(p) or ("authenticated", "A"))
    ui.identity()
    second = ui.read(kind)["items"][1]
    ui.identity()
    ui.act(kind, "decrement", second)
    assert len(probes) == 2
    # Another click cannot reuse a previous verification.
    monkeypatch.setattr(storefront, "identity", lambda p: ("authenticated", "B"))
    with pytest.raises(CartError, match="account_changed"):
        ui.act(kind, "decrement", second)


def test_late_click_requires_a_new_account_check(ui, page, monkeypatch):
    serve(page, CART)
    ui.identity()
    second = ui.read("regular")["items"][1]
    ui.identity()
    now = storefront.monotonic()
    monkeypatch.setattr(storefront, "monotonic", lambda: now + 1)
    monkeypatch.setattr(storefront, "identity", lambda p: ("authenticated", "B"))
    with pytest.raises(CartError, match="account_changed"):
        ui.act("regular", "decrement", second)
    assert page.locator("[class*=ProductNumAction__quantity__]").last.inner_text() == "2"


def test_reload_of_identical_cart_invalidates_account_check(ui, page, monkeypatch):
    serve(page, CART)
    ui.identity()
    second = ui.read("regular")["items"][1]
    ui.identity()
    page.reload()
    monkeypatch.setattr(storefront, "identity", lambda p: ("authenticated", "B"))
    with pytest.raises(CartError):
        ui.act("regular", "decrement", second)
    assert page.locator("[class*=ProductNumAction__quantity__]").last.inner_text() == "2"


def test_product_page_429_stops_before_catalog(ui, page, monkeypatch):
    prepare_add(page, ui, product())
    page.route("https://aliexpress.ru/item/**", lambda route: route.fulfill(status=429, body="busy"))
    monkeypatch.setattr(storefront, "_catalog_options", lambda *args: pytest.fail("unexpected fallback"))
    with pytest.raises(CartError, match="^rate_limited$") as error:
        ui.act("regular", "add", NEW)
    assert error.value.rate_limit_source == "card"
