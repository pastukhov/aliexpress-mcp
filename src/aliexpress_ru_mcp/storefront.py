"""Small, account-only Playwright adapter for the Russian storefront."""
from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from time import monotonic
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Error, Page, TimeoutError

from . import client, parse
from .cart import CartError, check_deadline, snapshot
from .identity import identity

_TIMEOUT = 6_000

# Capture all fields together: a React update between independent locator reads
# could otherwise associate the price or checked state with a different SKU.
_CART = r"""kind => {
    let root = document.body;
    if (kind === 'combo') {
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


_PATH = {"regular": "/cart", "combo": "/top"}
_CONTROLS = {"increment": "productIncrementButton", "decrement": "productDecrementButton",
             "select": "productSelect", "remove": "productRemoveButton"}


def _label(text: str) -> str:
    return " ".join(text.split())


def _catalog_options(item_id, source_id, sku_id):
    """Only public identifiers cross into the anonymous catalog client."""
    catalog = client.public_client()
    city, _ = catalog.city(None)
    pd, used_source = catalog.product_data(item_id, source_id, city, sku_id)
    if (str(pd.get("id")) != str(item_id) or used_source != source_id
            or str(pd.get("sourceId")) != str(source_id)):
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
def _watch_writes(page):
    # The checkbox changes before persistence starts. A page may have reached
    # networkidle before the click, so watch only new requests, never bodies.
    pending = set()
    last_finished = 0.0

    def started(request):
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            pending.add(request)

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
        while pending or monotonic() < max(start + 0.6, last_finished + 0.15):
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
        self._account = None
        self._before = None

    def identity(self):
        status, account = identity(self.page)
        if self._account is None and status == "authenticated":
            self._account = account
        return status, account

    def _guard(self):
        status, account = self.identity()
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

    def _open(self, url: str) -> None:
        self.page.goto(url, wait_until="domcontentloaded", timeout=20_000)
        self._check(urlsplit(url).path)

    def _combo(self) -> dict | None:
        # The storefront can render either a modal button or a separate Choice cart.
        header = self.page.locator("[class*=ComboHeader_ComboHeader__cart]")
        button = header.get_by_role("button", name="Комбо-корзина", exact=True)
        link = header.locator('a[href*="/minicart"]:visible')
        button.or_(link).wait_for(timeout=_TIMEOUT)
        self._check("/top")
        if not link.count():
            button.click(timeout=_TIMEOUT)
            return None

        # Use a fixed destination, never an arbitrary URL supplied by the page.
        url = parse.BASE + "/minicart?cart_type=1"
        if link.evaluate("a => a.href", timeout=_TIMEOUT) != url:
            raise CartError("cart_unavailable")
        self._open(url)
        empty = self.page.locator(
            "[class*=ChoiceCartStates_EmptyCart__containerCombo__] "
            "[class*=ChoiceCartStates_EmptyCart__text__]:visible"
        ).and_(self.page.get_by_text("В комбо-корзине нет ни одного товара", exact=True))
        empty.wait_for(timeout=_TIMEOUT)
        self._check("/minicart")
        if self.page.url != url or self.page.get_by_test_id("productContainer").count():
            raise CartError("cart_unavailable")
        # No verified row controls on this layout. Do not arm _target for writes.
        return _decode({"rows": [], "totals": []})

    def read(self, kind: str) -> dict:
        self._before = None
        try:
            self._open(parse.BASE + _PATH[kind])
            if kind == "combo":
                standalone = self._combo()
                if standalone is not None:
                    return standalone
            handle = self.page.wait_for_function(_CART, arg=kind, polling=100, timeout=_TIMEOUT)
            self._check(_PATH[kind])
            data = _decode(handle.get_property("data").json_value())
        except TimeoutError:
            raise CartError("interface_changed" if kind == "regular" else "cart_unavailable") from None
        except Error:
            raise CartError("cart_unavailable") from None
        self._before = snapshot("", kind, data)["revision"]
        return data

    def _target(self, kind, row, adding=False):
        self._check(_PATH[kind])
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
        self.page.goto(url, wait_until="load", timeout=20_000)
        self._check(urlsplit(url).path, "sku_unconfirmed")
        check_deadline(self.deadline)
        # Minting a public session may start another synchronous Playwright
        # instance, so keep it off the account browser's thread.
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                expected = pool.submit(_catalog_options, row["item_id"], row["source_id"],
                                       row["sku_id"]).result()
            self.page.get_by_test_id("HazeProductPrice").first.wait_for(timeout=_TIMEOUT)
        except CartError:
            raise
        except Exception:
            raise CartError("sku_unconfirmed") from None
        # The site can replace the requested sku_id while hydrating the card.
        self.page.wait_for_timeout(350)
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
        if not quantities or set(quantities) != {"1"}:
            raise CartError("interface_changed")
        label = "В корзину" if kind == "regular" else "В комбо-корзину"
        pattern = re.compile(r"^" + label + r"(?:\s+\d[\d\s.,]*₽)?$")
        wrap = box.locator("[class*=HazeProductButtons_HazeProductButtons__wrap__]:visible")
        buttons = wrap.get_by_role("button", name=pattern)
        if kind == "regular":
            buttons = buttons.and_(wrap.get_by_test_id("toCartBtn"))
        if wrap.count() != 1 or buttons.count() != 1 or not buttons.is_enabled():
            raise CartError("interface_changed")
        button = buttons.element_handle(timeout=_TIMEOUT)
        if not pattern.fullmatch(_label(button.inner_text())):
            raise CartError("interface_changed")
        return button

    def _control(self, kind, operation, row):
        if operation == "remove":
            if row["quantity"] != 1:
                raise CartError("revision_conflict")
            if self._dialogs().count() != (1 if kind == "combo" else 0):
                raise CartError("interface_changed")
        if operation == "add":
            if self._target(kind, row, adding=True) is not None:
                raise CartError("revision_conflict")
            return None, self._product(kind, row)
        self._guard()
        target = self._target(kind, row)
        controls = target.query_selector_all(f'[data-testid="{_CONTROLS[operation]}"]')
        if len(controls) != 1 or not controls[0].is_visible():
            raise CartError("interface_changed")
        if not controls[0].is_enabled():
            raise CartError("item_unavailable")
        self._check(_PATH[kind])
        return target, controls[0]

    def _dialogs(self):
        return self.page.locator('dialog[open]:visible, [role=dialog]:visible')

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
                or self._dialogs().count() != (2 if kind == "combo" else 1)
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
        with _watch_writes(self.page):
            self._click(kind, operation, row, target, control)

    def _click(self, kind, operation, row, target, control):
        check_deadline(self.deadline)
        control.click(timeout=_TIMEOUT)
        if operation == "add":
            self.page.get_by_text("В корзине", exact=False).first.wait_for(timeout=_TIMEOUT)
            return
        if operation == "remove":
            self._confirm(kind, row, target)
        self.page.wait_for_function("""([node, operation, quantity, checked]) => {
            if (!node.isConnected) return true;
            if (operation === "remove") return false;
            if (operation === "select")
                return node.querySelector('[data-testid=productSelect] input')?.checked !== checked;
            const counter = node.querySelector('[class*=ProductNumAction__quantity__]');
            return Number(counter?.value ?? counter?.innerText) !== quantity;
        }""", arg=[target, operation, row["quantity"], row["selected"]], timeout=_TIMEOUT)
