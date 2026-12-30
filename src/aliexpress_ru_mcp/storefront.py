"""Small, account-only Playwright adapter for the Russian storefront."""
from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from time import monotonic
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Error, Page, TimeoutError

from . import client, parse
from .cart import CartError, check_deadline, snapshot
from .identity import identity
from .navigation import read_once

_TIMEOUT = 6_000
_SELECT_WAIT = 3.0
# A post-read check is usable only during synchronous planning for this click.
_MAX_GUARD_AGE = 0.25

# Capture all fields together: a React update between independent locator reads
# could otherwise associate the price or checked state with a different SKU.
_CART = r"""kind => {
    let root = document.body;
    if (kind === 'combo' && location.pathname === '/minicart') {
        if (location.search !== '?cart_type=1') return null;
        const empty = document.querySelectorAll(
            '[class*=ChoiceCartStates_EmptyCart__containerCombo__] [class*=ChoiceCartStates_EmptyCart__text__]');
        const nodes = [...document.querySelectorAll('[class*=ChoiceCartProductList_ProductCard__container__]')];
        if (!nodes.length && empty.length === 1 && empty[0].getClientRects().length &&
            getComputedStyle(empty[0]).visibility === 'visible' &&
            empty[0].innerText.trim() === 'В комбо-корзине нет ни одного товара' &&
            !document.querySelector('[data-testid=productContainer]'))
            return {data: {rows: [], totals: []}, nodes: []};
        if (!nodes.length || empty.length || document.querySelector('[data-testid=productContainer]'))
            return null;
        const summary = document.querySelectorAll('[class*=ChoiceCartProductListTopSelect__itemsCount__]');
        const count = summary.length === 1 && summary[0].innerText.trim().match(/^Выбрано\s+(\d+)\s+из\s+(\d+)/);
        if (!count || +count[2] !== nodes.length) return null;
        const rows = [];
        for (const node of nodes) {
            const find = part => node.querySelectorAll('[class*="ChoiceCartProductList_' + part + '__"]');
            const text = part => {
                const els = find(part);
                return els.length === 1 ? els[0].innerText.trim() : null;
            };
            const pictures = find('ProductCard__pictureWrap');
            const links = find('ProductCard__textContainer');
            const boxes = node.querySelectorAll('input[type=checkbox]');
            const quantity = text('ProductNumAction__count');
            if (links.length !== 1 || pictures.length !== 1 || boxes.length !== 1 ||
                !links[0].href || pictures[0].href !== links[0].href ||
                !/^[1-9]\d*$/.test(quantity)) return null;
            // Choice may leave every transparent native input checked after
            // reload. The painted checkbox and the selected count must agree.
            const marks = node.querySelectorAll(
                'label[class*=choice-checkbox_ChoiceCheckbox__root__] > span[class*=ChoiceCheckbox__checkbox__]');
            const visible = el => el.getClientRects().length &&
                getComputedStyle(el).visibility === 'visible' && getComputedStyle(el).opacity !== '0';
            let selected = boxes[0].checked;
            if (marks.length) {
                if (marks.length !== 1 || !visible(marks[0])) return null;
                selected = marks[0].matches('[class*=ChoiceCheckbox__checked__]');
                if (selected !== !!marks[0].querySelector('svg[class*=ChoiceCheckbox__icon__]')) return null;
            } else if (!visible(boxes[0])) return null;
            const titles = [...find('ProductCard__productTitle')].map(n => n.innerText.trim());
            rows.push({href: links[0].href, seller: null, name: titles[0] || null,
                options: titles.slice(1).join(', ') || null, quantity,
                selected, available: !boxes[0].closest(':disabled,[aria-disabled=true]'),
                price: text('ProductCardActions__price'), original: text('ProductCardActions__secondPrice'),
                delivery: null});
        }
        if (+count[1] !== rows.filter(row => row.selected).length) return null;
        const totals = Array.from(document.querySelectorAll('[class*=ComboHeaderCart_OrderInfo__row__]'),
                                  n => n.innerText.trim());
        if (+count[1] > 0 && !totals.some(t => /^\d+\s+товар/.test(t) && t.includes("₽"))) return null;
        return {data: {rows, totals}, nodes};
    } else if (kind === 'combo') {
        const panels = Array.from(document.querySelectorAll('dialog[open],[role=dialog]'))
            .filter(panel => panel.getClientRects().length &&
                panel.querySelector('h1,h2,h3,[role=heading]')?.innerText.trim() === 'Комбо-корзина');
        if (panels.length !== 1) return null;
        root = panels[0];
    }
    const rows = [], nodes = [];
    let seller = null;
    for (const node of root.querySelectorAll(
            'a[data-testid=storeLink], [data-testid=productContainer]')) {
        if (node.matches('a[data-testid=storeLink]')) {
            seller = node.innerText.trim();
            continue;
        }
        const one = selector => {
            const matches = node.querySelectorAll(selector);
            return matches.length === 1 ? matches[0] : null;
        };
        const text = selector => one(selector)?.innerText.trim() || null;
        const box = one('[data-testid=productSelect] input[type=checkbox]');
        const quantity = one('[class*=ProductNumAction__quantity__]');
        nodes.push(node);
        rows.push({
            href: one('a[data-testid=productImageLink]')?.href,
            seller,
            name: text('[class*=ProductDescription__title__]'),
            options: text('[data-testid=productSku]'),
            selected: box?.checked,
            available: box && !box.closest(':disabled,[aria-disabled=true]'),
            quantity: quantity?.value ?? quantity?.innerText.trim(),
            price: text('[class*=ProductPrice__formattedPrice]'),
            original: text('[class*=ProductPrice__originalPrice]'),
            delivery: text('[class*=ProductShippingInfo__delivery__]'),
        });
    }
    const totals = Array.from(root.querySelectorAll('[class*=OrderInfo__row__]'),
                              node => node.innerText.trim());
    if (!rows.length) {
        const empty = Array.from(root.querySelectorAll('h1,h2,h3,[role=heading]'))
            .some(node => node.getClientRects().length &&
                /^Корзина пуста[.!]?$/i.test(node.innerText.trim()));
        return empty ? {data: {rows, totals}, nodes} : null;
    }
    const count = root.innerText.match(/Выбрано\s+(\d+)\s+из\s+(\d+)/i);
    if (!count || +count[2] !== rows.length ||
        +count[1] !== rows.filter(row => row.selected).length ||
        rows.some(row => row.selected === undefined || !/^[1-9]\d*$/.test(row.quantity)))
        return null;
    return {data: {rows, totals}, nodes};
}"""


def _rub(text: str | None):
    if not text:
        return None
    if "бесплатно" in text.lower():
        return 0
    values = re.findall(r"\d+(?:[ \xa0\u202f]\d{3})*(?:[.,]\d{1,2})?\s*₽", text)
    return parse.rub(values[0]) if len(values) == 1 else None


def _item(raw: dict) -> dict:
    url = urlsplit(raw.get("href") or "")
    item = re.fullmatch(r"/item/(?:(\d+)_)?(\d+)\.html", url.path)
    if url.scheme != "https" or url.netloc != "aliexpress.ru":
        item = None
    sku = parse_qs(url.query, keep_blank_values=True).get("sku_id", [])
    price, original = _rub(raw["price"]), _rub(raw["original"])
    discount = (parse.num(original - price) if original is not None
                and price is not None and original >= price else None)
    return {
        "source_id": int(item[1] or 0) if item else None,
        "item_id": int(item[2]) if item else None,
        "sku_id": sku[0] if len(sku) == 1 else None,
        "name": raw["name"], "options": raw["options"], "seller": raw["seller"],
        "quantity": int(raw["quantity"]), "selected": raw["selected"],
        "available": raw["available"], "price_rub": price,
        "discount_rub": discount, "delivery_rub": _rub(raw["delivery"]),
    }


def _totals(lines: list[str]) -> dict:
    result = {}
    for key, pattern in (("items", r"\d+\s+товар"), ("delivery", "Доставка"),
                         ("discount", "Скидк"), ("total", "К оформлению")):
        matches = [line for line in lines if re.match(pattern, line)]
        result[f"{key}_rub"] = _rub(matches[0]) if len(matches) == 1 else None
    return result


def _decode(data):
    return {"items": [_item(raw) for raw in data["rows"]],
            "totals": _totals(data["totals"])}


_MINICART = parse.BASE + "/minicart?cart_type=1"
_TOP = parse.BASE + "/top"
_CONTROLS = {"increment": "productIncrementButton", "decrement": "productDecrementButton",
             "select": "productSelect", "remove": "productRemoveButton"}


def _label(text: str) -> str:
    return " ".join(text.split())


def _catalog_options(item_id, source_id, sku_id):
    """Only public identifiers cross into the anonymous catalog client."""
    catalog = client.public_client()
    city, _ = catalog.city(None)
    pd, used_source = catalog.product_data(item_id, source_id, city, sku_id)
    if used_source != source_id:
        raise CartError("sku_unconfirmed")
    return _verified_options(pd, item_id, source_id, sku_id)


def _card_options(requests, responses, item_id, source_id, sku_id):
    if len(requests) != 1:
        raise CartError("sku_unconfirmed")
    request = requests[0]
    query = parse_qs(urlsplit(request.url).query, keep_blank_values=True)
    if (query.get("productId") != [str(item_id)] or query.get("sourceId") != [str(source_id)]
            or query.get("sku_id") != [sku_id]):
        raise CartError("sku_unconfirmed")
    response = responses.get(request)
    if response and response.status == 429:
        raise CartError("rate_limited", rate_limit_source="productData")
    if not response or response.status != 200:
        raise CartError("sku_unconfirmed")
    body = response.text()
    if any(marker in body[:3000] for marker in client.THROTTLE_MARKERS):
        raise CartError("rate_limited", rate_limit_source="productData")
    return _verified_options(json.loads(body)["data"], item_id, source_id, sku_id)


def _verified_options(pd, item_id, source_id, sku_id):
    if str(pd.get("id")) != str(item_id) or str(pd.get("sourceId")) != str(source_id):
        raise CartError("sku_unconfirmed")
    offers = parse.sku_list(pd)
    axes = pd["skuInfo"]["propertyList"]
    matches = [sku for sku in offers if str(sku.get("skuId")) == sku_id]
    if len(matches) != 1:
        raise CartError("sku_unconfirmed")
    stock = matches[0].get("availQuantity")
    if type(stock) is not int:
        raise CartError("sku_unconfirmed")
    if stock < 1:
        raise CartError("item_unavailable")
    variants = []
    for sku in offers:
        options = {_label(k): _label(v) for k, v in parse.sku_options(pd, sku).items()}
        ids = str(sku.get("skuPropIds") or "").split(",") if sku.get("skuPropIds") else []
        if (len(options) != len(axes) or len(ids) != len(axes)
                or any(x in ("", "?") for pair in options.items() for x in pair)):
            raise CartError("sku_unconfirmed")
        variants.append(options)
    wanted = variants[offers.index(matches[0])]
    if variants.count(wanted) != 1:
        raise CartError("sku_unconfirmed")
    return wanted


def _rendered_options(page, item_id):
    article = page.locator("[class*=HazeProductWebLikeShare__article]:visible")
    if article.count() != 1 or _label(article.inner_text()) != f"Артикул {item_id}":
        raise CartError("sku_unconfirmed")
    buttons = page.get_by_test_id("skuProp")
    if not buttons.count():
        return {}
    groups = page.locator("[class*=SkuPropertyItem__skuProp__]:visible")
    labels = groups.evaluate_all("""groups => groups.map(group => {
        const active = group.querySelectorAll('[data-testid=skuProp][class*=optionActive]');
        if (active.length !== 1 || !active[0].getClientRects().length) return [];
        const names = Array.from(group.querySelectorAll('[class*=SkuPropertyItem__propName__]'),
                                 el => el.innerText);
        const button = active[0];
        return [...names, [button.innerText, button.getAttribute('aria-label'),
            ...Array.from(button.querySelectorAll('img'), img => img.alt)]];
    })""")
    if not labels or any(len(group) != 3 for group in labels):
        raise CartError("sku_unconfirmed")
    selected = {_label(k).removesuffix(":").strip(): _label(v) for k, v, hints in labels
                if all(_label(hint) == _label(v) for hint in hints if hint and hint.strip())}
    if (len(selected) != len(labels)
            or page.locator("[data-testid=skuProp][class*=optionActive]").count() != len(labels)):
        raise CartError("sku_unconfirmed")
    return selected


@contextmanager
def _watch_writes(page, *, selection=False):
    # The checkbox changes before persistence starts. A page may have reached
    # networkidle before the click, so watch only new requests, never bodies.
    pending = set()
    last_finished = 0.0
    selection_started = False

    def started(request):
        nonlocal selection_started
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            pending.add(request)
            if selection and urlsplit(request.url).path.rstrip("/").endswith("/cart/select"):
                selection_started = True

    def finished(request):
        nonlocal last_finished
        if request in pending:
            pending.remove(request)
            last_finished = monotonic()

    listeners = (("request", started), ("requestfinished", finished), ("requestfailed", finished))
    for event, callback in listeners:
        page.on(event, callback)
    try:
        yield
        start = monotonic()
        # AliExpress can debounce cart selection for about two seconds.
        # Early analytics requests must not release the wait for the real save.
        while (pending or monotonic() < max(start + 0.6, last_finished + 0.15)
               or (selection and not selection_started and monotonic() < start + _SELECT_WAIT)):
            if monotonic() - start >= _TIMEOUT / 1000:
                raise TimeoutError("cart write not settled")
            page.wait_for_timeout(50)
    finally:
        for event, callback in listeners:
            page.remove_listener(event, callback)


class Storefront:
    def __init__(self, page: Page, *, deadline: float | None = None):
        self.page = page
        self.deadline = deadline
        self._cart_path = ""
        self._account = None
        self._verified_at = None
        self._document = None
        self._before = None

    def identity(self):
        self._verified_at = None
        status, account = identity(self.page)
        if status == "authenticated" and account:
            if self._account is None:
                self._account = account
            elif self._account == account and self._before is not None:
                # _read verifies the account immediately after each snapshot.
                # Only the very next control on that snapshot can use it.
                self._verified_at = monotonic()
        return status, account

    def _guard(self):
        self._verified_at = None
        status, account = identity(self.page)
        if status != "authenticated":
            raise CartError(status)
        if not account or account != self._account:
            raise CartError("account_changed")

    def _check(self, path: str, code: str = "cart_unavailable") -> None:
        url = urlsplit(self.page.url)
        if url.scheme == "https" and url.netloc == "aliexpress.ru":
            if "_____tmd_____" in url.path or "punish" in url.path:
                raise CartError("challenge")
            if url.path == path:
                return
        raise CartError(code)

    def _open_cart(self, url: str):
        response = read_once(self.page, url)
        if response is not None:
            return response
        # A stalled navigation can abort the next goto in the same tab.
        old = self.page
        self.page = old.context.new_page()
        old.close()
        self.page.wait_for_timeout(250)
        response = read_once(self.page, url)
        if response is None:
            raise CartError("cart_unavailable")
        return response

    def _open_combo(self) -> str:
        response = self._open_cart(_MINICART)
        # Older storefronts expose a modal on /top instead of a standalone cart.
        if self.page.url == _MINICART and response and response.status == 404:
            response = self.page.goto(_TOP, wait_until="domcontentloaded", timeout=20_000)
        if self.page.url == _TOP and response and response.ok:
            header = self.page.locator("[class*=ComboHeader_ComboHeader__cart]")
            button = header.get_by_role("button", name="Комбо-корзина", exact=True)
            button.wait_for(timeout=_TIMEOUT)
            self._check("/top")
            button.click(timeout=_TIMEOUT)
            return "/top"

        self._check("/minicart")
        if self.page.url != _MINICART or not response or not response.ok:
            raise CartError("cart_unavailable")
        return "/minicart"

    def read(self, kind: str) -> dict:
        self._verified_at = None
        self._document = None
        self._before = None
        try:
            if kind == "combo":
                self._cart_path = self._open_combo()
            elif kind == "regular":
                self._cart_path = "/cart"
                response = self._open_cart(parse.BASE + "/cart")
                self._check(self._cart_path)
                if not response or not response.ok:
                    raise CartError("cart_unavailable")
            else:
                raise CartError("invalid_argument")
            # Selection and monetary totals arrive independently of the rows.
            # Keep the same document while it settles, including after a write.
            timeout = 2 * _TIMEOUT if kind == "combo" else _TIMEOUT
            handle = self.page.wait_for_function(_CART, arg=kind, polling=100, timeout=timeout)
            self._check(self._cart_path)
            data = _decode(handle.get_property("data").json_value())
            self._document = handle.evaluate_handle("() => document")
        except TimeoutError:
            raise CartError("interface_changed" if kind == "regular" else "cart_unavailable") from None
        except Error:
            raise CartError("cart_unavailable") from None
        self._before = snapshot("", kind, data)["revision"]
        return data

    def _target(self, kind, row, adding=False):
        self._check(self._cart_path)
        handle = self.page.evaluate_handle(_CART, kind)
        if not handle.evaluate("snapshot => !!snapshot"):
            raise CartError("revision_conflict")
        data = _decode(handle.get_property("data").json_value())
        if self._before != snapshot("", kind, data)["revision"]:
            raise CartError("revision_conflict")
        keys = ("item_id", "source_id", "sku_id")
        indexes = [i for i, current in enumerate(data["items"])
                   if all(current[key] == row[key] for key in keys)]
        if adding and not indexes and row["quantity"] == 1:
            return None
        if len(indexes) != 1:
            raise CartError("ambiguous_cart")
        index = indexes[0]
        if any(data["items"][index][key] != row[key] for key in ("quantity", "selected")):
            raise CartError("revision_conflict")
        return handle.get_property("nodes").get_property(str(index)).as_element()

    def _product(self, kind, row):
        url = parse.variant_url(row["item_id"], row["source_id"], row["sku_id"])
        if not url:
            raise CartError("sku_unconfirmed")
        # Observe only this navigation. Never share signed-in responses with
        # the anonymous catalog client or cache them across cart operations.
        requests = []
        responses = {}

        def observe(request):
            if (request.url.partition("?")[0] == client.PRODUCT_URL
                    and request.method == "GET" and request.frame == self.page.main_frame):
                requests.append(request)

        def received(response):
            if response.request in requests:
                responses[response.request] = response

        self.page.on("request", observe)
        self.page.on("response", received)
        try:
            response = self.page.goto(url, wait_until="domcontentloaded", timeout=20_000)
            if response and response.status == 429:
                raise CartError("rate_limited", rate_limit_source="card")
            self._check(urlsplit(url).path, "sku_unconfirmed")
            ids = row["item_id"], row["source_id"], row["sku_id"]
            try:
                self.page.get_by_test_id("HazeProductPrice").first.wait_for(timeout=_TIMEOUT)
            except TimeoutError:
                # A throttled card may never render the price.
                if requests:
                    _card_options(requests, responses, *ids)
                raise
            # The site can replace the requested SKU during hydration.
            self.page.wait_for_timeout(350)
            check_deadline(self.deadline)
            if requests:
                expected = _card_options(requests, responses, *ids)
            else:
                # A server-rendered card may not fetch productData. Minting a
                # public session can require Playwright on its own thread.
                with ThreadPoolExecutor(max_workers=1) as pool:
                    expected = pool.submit(_catalog_options, *ids).result()
        except client.RateLimited:
            raise CartError("rate_limited", rate_limit_source="catalog") from None
        except CartError:
            raise
        except Exception:
            raise CartError("sku_unconfirmed") from None
        finally:
            self.page.remove_listener("request", observe)
            self.page.remove_listener("response", received)
        check_deadline(self.deadline)
        self._guard()
        button = self._purchase_button(kind)
        button.click(trial=True, timeout=_TIMEOUT)
        if not self._purchase_button(kind).evaluate("(b, prev) => b === prev", button):
            raise CartError("interface_changed")
        current = urlsplit(self.page.url)
        if (self.page.url.split("?", 1)[0] != url.split("?", 1)[0]
                or _rendered_options(self.page, row["item_id"]) != expected
                or parse_qs(current.query, keep_blank_values=True).get("sku_id") != [row["sku_id"]]):
            raise CartError("sku_unconfirmed")
        return button

    def _purchase_button(self, kind):
        # Keep counter, stock and action together. Sticky controls and
        # recommended products elsewhere can have the same accessible name.
        box = self.page.locator("[class*=HazeRoundedBox_HazeRoundedBox__box__]:visible").filter(
            has=self.page.get_by_test_id("HazeProductPrice"))
        if box.count() != 1:
            raise CartError("interface_changed")
        card = box.get_by_test_id("HazeProductPrice")
        stock = re.compile(r"Осталось\s+([0-9]+)\+?\s+шт")
        counts = [stock.search(text) for text in card.all_inner_texts()]
        if not counts or not all(match and int(match[1]) > 0 for match in counts):
            raise CartError("item_unavailable")
        quantities = box.get_by_test_id("incrementBtn").evaluate_all(
            "nodes => nodes.map(n => n.parentElement.innerText.trim())")
        if not quantities:
            unit = card.get_by_text("Цена за 1 штуку", exact=True)
            # Some single-unit listings have no picker. A renamed counter
            # with a numeric value next to a button is still a picker.
            counter = box.locator("button").evaluate_all(
                r"nodes => nodes.some(n => /^[-+−]?\s*\d+\s*[-+−]?$/.test(n.parentElement.innerText.trim()))")
            if (counter or unit.count() != 1 or not unit.is_visible()
                    or box.locator('input[type=number], [role=spinbutton], [data-testid=decrementBtn]').count()):
                raise CartError("interface_changed")
        elif quantities != ["1"]:
            raise CartError("interface_changed")
        label = "В корзину" if kind == "regular" else "В комбо-корзину"
        pattern = re.compile(r"^" + label + r"(?:\s+\d[\d\s.,]*₽)?$")
        wrap = box.locator("[class*=HazeProductButtons_HazeProductButtons__wrap__]:visible")
        buttons = wrap.get_by_role("button", name=pattern)
        buttons = buttons.and_(wrap.get_by_test_id("toCartBtn"))
        if wrap.count() != 1 or buttons.count() != 1 or not buttons.is_enabled():
            raise CartError("interface_changed")
        button = buttons.element_handle(timeout=_TIMEOUT)
        if not pattern.fullmatch(_label(button.inner_text())):
            raise CartError("interface_changed")
        return button

    def _dismiss_city_hint(self):
        # Only the blank backdrop. Never accept a city or click through a modal.
        overlay = self.page.locator("div[class*=OnboardingContextWidget_Overlay__overlay__]:visible")
        if not overlay.count():
            return
        hint = self.page.locator("[class*=ShipToHeaderItem_Tooltip__tooltipContent__]:visible").filter(
            has_text=re.compile(r"^\s*Вы находитесь в\s"))
        if overlay.count() != 1 or hint.count() != 1 or self._dialogs().count():
            raise CartError("interface_changed")
        backdrop = overlay.element_handle(timeout=_TIMEOUT)
        if not backdrop.evaluate("n => !n.children.length && !n.innerText.trim()"):
            raise CartError("interface_changed")
        check_deadline(self.deadline)
        backdrop.click(position={"x": 10, "y": 10}, timeout=_TIMEOUT)
        overlay.wait_for(state="hidden", timeout=_TIMEOUT)
        self._guard()

    def _cart_dialogs(self, kind):
        return int(kind == "combo" and self._cart_path == "/top")

    def _control(self, kind, operation, row):
        verified_at, self._verified_at = self._verified_at, None
        if operation == "remove":
            if row["quantity"] != 1:
                raise CartError("revision_conflict")
            if self._dialogs().count() != self._cart_dialogs(kind):
                raise CartError("interface_changed")
        if operation == "add":
            if self._target(kind, row, adding=True) is not None:
                raise CartError("revision_conflict")
            return None, self._product(kind, row)
        if verified_at is None or monotonic() - verified_at > _MAX_GUARD_AGE:
            self._guard()
        else:
            try:
                same_document = self.page.evaluate("doc => doc === document", self._document)
            except Error:
                same_document = False
            if not same_document:
                self._guard()
        if kind == "regular":
            self._dismiss_city_hint()
        target = self._target(kind, row)
        if self._cart_path == "/minicart" and operation == "select":
            # The input may be visually hidden. Only click its own row label,
            # never a select-all control or a label linked to another input.
            controls = target.query_selector_all("label[class*=choice-checkbox_ChoiceCheckbox__root__]")
            if len(controls) != 1 or not controls[0].evaluate("""label => {
                const input = label.querySelector('input[type=checkbox]');
                return input && label.control === input &&
                    !input.closest(':disabled,[aria-disabled=true]');
            }"""):
                raise CartError("interface_changed")
        elif kind == "combo" and self._cart_path == "/minicart":
            group = '[class*=ChoiceCartProductList_ProductNumAction__container__]'
            # The two unlabelled buttons share a class. Require both the
            # expected position and the icon; minus becomes trash at one unit.
            selector = {
                "increment": 'button:last-child:has(svg path[d^="M17 3a1 1 0 10-2 0v12H3"])',
                "decrement": 'button:first-child:has(svg path[d^="M4 16a1 1 0 011-1h26"])',
                "remove": 'button:first-child:has(svg[class*=TrashBin])',
            }.get(operation)
            if not selector:
                raise CartError("interface_changed")
            controls = target.query_selector_all(f"{group} > {selector}")
        else:
            controls = target.query_selector_all(f'[data-testid="{_CONTROLS[operation]}"]')
        if len(controls) != 1 or not controls[0].is_visible():
            raise CartError("interface_changed")
        if not controls[0].is_enabled():
            raise CartError("item_unavailable")
        self._check(self._cart_path)
        return target, controls[0]

    def _dialogs(self):
        dialogs = self.page.locator('dialog[open]:visible, [role=dialog]:visible')
        return dialogs.or_(self.page.locator('[class*=red-ali-kit_Modal__content__]:visible'))

    def _confirm(self, kind, row, target):
        dialog = self._dialogs().filter(has=self.page.get_by_text("Удалить 1 товар", exact=True))
        confirm = dialog.get_by_role("button", name="Удалить", exact=True)
        confirm.wait_for(timeout=_TIMEOUT)
        button = confirm.element_handle(timeout=_TIMEOUT)
        try:
            self._guard()
            current = self._target(kind, row)
        except CartError:
            raise RuntimeError("cart changed during confirmation") from None
        if (not current.evaluate("(node, before) => node === before", target)
                or self._dialogs().count() != 1 + self._cart_dialogs(kind)
                or not confirm.evaluate("(node, before) => node === before", button, timeout=_TIMEOUT)):
            raise RuntimeError("ambiguous confirmation")
        check_deadline(self.deadline)
        button.click(timeout=_TIMEOUT)

    def act(self, kind: str, operation: str, row: dict) -> None:
        try:
            target, control = self._control(kind, operation, row)
        except Error:
            raise CartError("interface_changed") from None
        # Once the click starts, propagate unexpected failures for readback.
        with _watch_writes(self.page, selection=operation == "select"):
            self._click(kind, operation, row, target, control)

    def _click(self, kind, operation, row, target, control):
        check_deadline(self.deadline)
        control.click(timeout=_TIMEOUT)
        if operation == "add":
            self.page.get_by_text(re.compile(r"В (?:комбо-)?корзине")).first.wait_for(timeout=_TIMEOUT)
            return
        if operation == "remove":
            if self._cart_path == "/minicart":
                self.page.wait_for_function(
                    "node => !node.isConnected || !!document.querySelector('dialog[open],[role=dialog],[class*=red-ali-kit_Modal__content__]')",
                    arg=target, timeout=_TIMEOUT)
                if not target.evaluate("node => node.isConnected"):
                    return
            self._confirm(kind, row, target)
        self.page.wait_for_function("""([node, operation, quantity, checked]) => {
            if (!node.isConnected) return true;
            if (operation === "remove") return false;
            if (operation === "select") {
                const mark = node.querySelector(
                    'label[class*=choice-checkbox_ChoiceCheckbox__root__] > span[class*=ChoiceCheckbox__checkbox__]');
                if (mark) return mark.matches('[class*=ChoiceCheckbox__checked__]') !== checked;
                const box = node.querySelector(
                    '[data-testid=productSelect] input, label[class*=choice-checkbox_ChoiceCheckbox__root__] input[type=checkbox]');
                return box && box.checked !== checked;
            }
            const counter = node.querySelector(
                '[class*=ProductNumAction__quantity__], [class*=ChoiceCartProductList_ProductNumAction__count__]');
            return Number(counter?.value ?? counter?.innerText) !== quantity;
        }""", arg=[target, operation, row["quantity"], row["selected"]], timeout=_TIMEOUT)
