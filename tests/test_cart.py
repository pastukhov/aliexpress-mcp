"""Offline account cart tests. No browser, profile or live storefront."""
import json

import pytest

from aliexpress_ru_mcp.cart import CartError, execute, snapshot


def item(sku="101", **fields):
    return dict(item_id=20, source_id=0, sku_id=sku, quantity=1, selected=False,
                available=True, name="Lamp", seller="Shop", options="Black",
                price_rub=200, delivery_rub=None, discount_rub=0) | fields


def test_snapshot_is_order_independent_and_account_scoped():
    rows = [item(), item("102"), item(source_id=1)]
    data = {"items": rows, "totals": {"total_rub": 100}}
    cart = snapshot("private", "regular", data)
    assert len({i["line_id"] for i in cart["items"]}) == 3
    assert cart["items"][0]["delivery_rub"] is None
    for account, kind in [("other", "regular"), ("private", "combo")]:
        other = snapshot(account, kind, data)
        assert cart["revision"] != other["revision"]
        assert cart["items"][0]["line_id"] != other["items"][0]["line_id"]
    rows.reverse()
    rows[0].update(date="private", countdown=100, address="private")
    data["totals"]["address"] = "private"
    read = snapshot("private", "regular", data)
    assert read["revision"] == cart["revision"]
    assert "private" not in json.dumps(read)
    data["totals"]["total_rub"] = 101
    assert snapshot("private", "regular", data)["revision"] != cart["revision"]


@pytest.mark.parametrize("change", [
    {"quantity": 2}, {"selected": True}, {"available": False}, {"price_rub": 100},
    {"discount_rub": 25}, {"delivery_rub": 0},
])
def test_revision_binds_commercial_terms_and_state(change):
    cart = snapshot("me", "regular", {"items": [item()]})
    other = snapshot("me", "regular", {"items": [item(**change)]})
    assert other["revision"] != cart["revision"]
    assert other["items"][0]["line_id"] == cart["items"][0]["line_id"]


def test_duplicate_and_incomplete_rows_are_not_addressable():
    data = {"items": [item(), item(), item(None), item(source_id=None), item(quantity=None)]}
    cart = snapshot("me", "regular", data)
    assert len(cart["items"]) == 5
    assert all(not row["writable"] and row["line_id"] is None for row in cart["items"])


class Store:
    def __init__(self, *items):
        self.rows = {"regular": list(items), "combo": []}
        self.account = "private"
        self.status = "authenticated"
        self.clicks = []

    def identity(self):
        return self.status, self.account

    def read(self, kind):
        if kind not in self.rows:
            raise CartError("cart_unavailable")
        return {"items": self.rows[kind]}


def test_empty_and_unavailable_carts_are_distinct():
    store = Store()
    del store.rows["combo"]
    result = execute(store, "get_cart")
    assert result["status"] == result["regular"]["status"] == "ok"
    assert result["regular"]["items"] == []
    assert result["combo"]["status"] == "cart_unavailable"
    assert "revision" not in result["combo"]


@pytest.mark.parametrize("status", ["logged_out", "challenge", "unknown"])
def test_unverified_identity_never_returns_items(status):
    store = Store(item())
    store.status = status
    assert execute(store, "get_cart") == {"status": status}


def test_account_switch_while_reading_discards_cart():
    store = Store(item())

    def change(kind):
        store.account = "different"
        return {"items": [item()]}

    store.read = change
    assert execute(store, "get_cart") == {"status": "account_changed"}


def test_browser_errors_are_not_exposed():
    store = Store()

    def fail(kind):
        raise RuntimeError("private")

    store.read = fail
    result = execute(store, "get_cart")
    assert "private" not in json.dumps(result)
    assert "private" not in str(CartError("private"))


class InteractiveStore(Store):
    def act(self, kind, operation, row):
        self.clicks.append((kind, operation, row["sku_id"]))
        rows = self.rows[kind]
        if operation == "add":
            rows.append(item(row["sku_id"], quantity=row["quantity"]))
            return
        current = next(r for r in rows if r["sku_id"] == row["sku_id"])
        if operation == "remove":
            rows.remove(current)
        elif operation == "select":
            current["selected"] = not current["selected"]
        else:
            current["quantity"] += {"increment": 1, "decrement": -1}[operation]
            current["price_rub"] -= 1


def add(store, cart, quantity):
    return execute(store, "add_to_cart", cart_type=cart["cart_type"], item_id=20,
                       sku_id="101", revision=cart["revision"], quantity=quantity)


def test_add_absolute_quantity_and_stale_retry():
    store = InteractiveStore(item("102"))
    original = execute(store, "get_cart")["regular"]
    result = add(store, original, 3)
    assert result["status"] == "updated"
    assert [r["quantity"] for r in result["cart"]["items"]] == [1, 3]
    assert add(store, original, 3)["status"] == "revision_conflict"
    retry = add(store, result["cart"], 2)
    assert retry["status"] == "unchanged"
    assert retry["cart"]["items"][1]["quantity"] == 3
    assert [op for _, op, _ in store.clicks] == ["add", "increment", "increment"]


@pytest.mark.parametrize("quantity", [0, -1, 100, True, 1.5])
def test_bad_quantity_never_clicks(quantity):
    store = InteractiveStore(item())
    cart = execute(store, "get_cart")["regular"]
    assert add(store, cart, quantity)["status"] == "invalid_argument"
    result = execute(store, "set_cart_quantity", line_id=cart["items"][0]["line_id"],
                         quantity=quantity, revision=cart["revision"])
    assert result["status"] == "invalid_argument"
    assert not store.clicks


def test_combo_set_and_remove_leave_sibling_sku_and_regular_untouched():
    store = InteractiveStore(item())
    store.rows["combo"] = [item("102"), item(quantity=2)]
    cart = execute(store, "get_cart")["combo"]
    line = cart["items"][1]["line_id"]
    result = execute(store, "set_cart_quantity", line_id=line, quantity=1, revision=cart["revision"])
    assert result["status"] == "updated"
    assert result["cart"]["items"][1]["quantity"] == 1
    assert result["cart"]["items"][1]["price_rub"] == 199
    removed = execute(store, "remove_from_cart", line_id=line, revision=result["cart"]["revision"])
    assert removed["status"] == "updated"
    assert [r["sku_id"] for r in removed["cart"]["items"]] == ["102"]
    assert store.clicks == [("combo", "decrement", "101"), ("combo", "remove", "101")]


@pytest.mark.parametrize("change", ["account", "price", "identity"])
def test_writes_check_account_and_terms_before_unchanged(change):
    store = InteractiveStore(item())
    cart = execute(store, "get_cart")["regular"]
    if change == "price":
        store.rows["regular"][0]["price_rub"] += 1
    elif change == "identity":
        store.status = "logged_out"
    else:
        store.account = "other"
    assert add(store, cart, 1)["status"] == ("logged_out" if change == "identity" else "revision_conflict")
    assert not store.clicks


@pytest.mark.parametrize("rows,expected", [
    ([item(), item()], "ambiguous_cart"),
    ([item(None)], "ambiguous_cart"),
    ([item(available=False)], "item_unavailable"),
])
def test_add_rejects_ambiguous_or_unavailable_rows(rows, expected):
    store = InteractiveStore(*rows)
    cart = execute(store, "get_cart")["regular"]
    assert add(store, cart, 2)["status"] == expected
    assert not store.clicks


def test_unconfirmed_sku_prevents_add():
    store = InteractiveStore()
    cart = execute(store, "get_cart")["regular"]

    def reject(*args):
        raise CartError("sku_unconfirmed")

    store.act = reject
    assert add(store, cart, 1)["status"] == "sku_unconfirmed"


@pytest.mark.parametrize("applied", [True, False])
def test_lost_response_verified_without_duplicate_click(applied):
    class Lost(InteractiveStore):
        def act(self, *args):
            super().act(*args)
            if not applied:
                self.rows["regular"].clear()
            raise TimeoutError("private")
    store = Lost()
    cart = execute(store, "get_cart")["regular"]
    result = add(store, cart, 1)
    assert result["status"] == ("updated" if applied else "outcome_unknown")
    assert "private" not in json.dumps(result)
    assert len(store.clicks) == 1


def test_changed_account_after_action_stops_without_exposing_other_cart():
    class Switched(InteractiveStore):
        def act(self, *args):
            super().act(*args)
            self.account = "other"
    store = Switched(item())
    cart = execute(store, "get_cart")["regular"]
    result = add(store, cart, 3)
    assert result["status"] == "outcome_unknown"
    assert result["reason"] == "account_changed"
    assert "cart" not in result
    assert len(store.clicks) == 1


def test_stock_limit_reports_reached_quantity():
    class Limited(InteractiveStore):
        def act(self, *args):
            if self.clicks:
                raise CartError("item_unavailable")
            super().act(*args)
    store = Limited(item())
    cart = execute(store, "get_cart")["regular"]
    result = add(store, cart, 99)
    assert result["status"] == "partial"
    assert result["reason"] == "item_unavailable"
    assert result["cart"]["items"][0]["quantity"] == 2


def select(store, cart, changes):
    return execute(store, "select_cart_items", cart_type="regular", revision=cart["revision"],
                       changes=[{"line_id": line, "selected": selected} for line, selected in changes])


def test_select_validates_whole_batch_before_clicking():
    store = InteractiveStore(item(), item("102"))
    cart = execute(store, "get_cart")["regular"]
    line = cart["items"][0]["line_id"]
    assert select(store, cart, [])["status"] == "invalid_argument"
    assert select(store, cart, [(line, True), (line, False)])["status"] == "invalid_argument"
    assert select(store, cart, [(line, True), ("missing", True)])["status"] == "item_not_found"
    assert not store.clicks


def test_select_preflight_reports_all_rejected_and_skipped_lines_in_request_order():
    store = InteractiveStore(item(), item("102", available=False), item("103"))
    cart = execute(store, "get_cart")["regular"]
    a, b, c = [r["line_id"] for r in cart["items"]]
    missing = "regular." + "0" * 64
    result = select(store, cart, [(c, True), (b, True), (missing, True), (a, False)])
    assert result["status"] == "item_unavailable"
    assert result["results"] == [
        {"line_id": c, "status": "skipped"},
        {"line_id": b, "status": "item_unavailable"},
        {"line_id": missing, "status": "item_not_found"},
        {"line_id": a, "status": "skipped"},
    ]
    assert not store.clicks


def test_select_only_requested_changes():
    store = InteractiveStore(item(), item("102"), item("103"))
    cart = execute(store, "get_cart")["regular"]
    a, b, _ = [r["line_id"] for r in cart["items"]]
    result = select(store, cart, [(a, False), (b, True)])
    assert result["status"] == "updated"
    assert [r["status"] for r in result["results"]] == ["unchanged", "updated"]
    assert [r["selected"] for r in result["cart"]["items"]] == [False, True, False]
    assert store.clicks == [("regular", "select", "102")]


def test_auto_selection_reports_unexpected_line_and_stops():
    class Grouped(InteractiveStore):
        def act(self, *args):
            super().act(*args)
            self.rows["regular"][2]["selected"] = True
    store = Grouped(item(), item("102"), item("103"))
    cart = execute(store, "get_cart")["regular"]
    a, b, c = [r["line_id"] for r in cart["items"]]
    result = select(store, cart, [(a, True), (b, True)])
    assert result["status"] == "partial"
    assert [r["status"] for r in result["results"]] == ["updated", "skipped"]
    assert [d["line_id"] for d in result["differences"]] == [c]
    assert result["differences"][0]["actual"]["selected"] is True
    assert len(store.clicks) == 1


def test_selection_fails_mid_batch():
    class Changed(InteractiveStore):
        def act(self, *args):
            if self.clicks:
                raise CartError("interface_changed")
            super().act(*args)
    store = Changed(item(), item("102"), item("103"))
    cart = execute(store, "get_cart")["regular"]
    result = select(store, cart, [(r["line_id"], True) for r in cart["items"]])
    assert result["status"] == "partial"
    assert [r["status"] for r in result["results"]] == ["updated", "interface_changed", "skipped"]
    assert [r["selected"] for r in result["cart"]["items"]] == [True, False, False]


def test_unbounded_page_quantity_is_never_used_as_a_click_count():
    store = InteractiveStore(item(quantity=100))
    cart = execute(store, "get_cart")["regular"]
    assert cart["items"][0]["writable"] is False


def test_pre_click_account_change_does_not_return_stale_data():
    class Switched(InteractiveStore):
        def act(self, *args):
            raise CartError("account_changed")
    store = Switched(item())
    cart = execute(store, "get_cart")["regular"]
    result = add(store, cart, 2)
    assert result == {"status": "account_changed"}


def test_incomplete_readback_cannot_confirm_removed_line():
    class Incomplete(InteractiveStore):
        def act(self, *args):
            self.rows["regular"][0]["sku_id"] = None
    store = Incomplete(item())
    cart = execute(store, "get_cart")["regular"]
    result = execute(store, "remove_from_cart", line_id=cart["items"][0]["line_id"],
                         revision=cart["revision"])
    assert result["status"] == "outcome_unknown"
    assert result["next"] == "get_cart"


def test_failed_combo_load_preserves_a_verified_regular_cart():
    class BrokenCombo(Store):
        def read(self, kind):
            if kind == "combo":
                raise TimeoutError("private")
            return super().read(kind)
    result = execute(BrokenCombo(item()), "get_cart")
    assert result["regular"]["items"][0]["sku_id"] == "101"
    assert result["combo"]["status"] == "unknown"
    assert "private" not in json.dumps(result)


def test_remove_reduces_quantity_until_single_item_remove_is_visible():
    store = InteractiveStore(item(quantity=3))
    cart = execute(store, "get_cart")["regular"]
    result = execute(store, "remove_from_cart", line_id=cart["items"][0]["line_id"],
                     revision=cart["revision"])
    assert result["status"] == "updated"
    assert result["cart"]["items"] == []
    assert [op for _, op, _ in store.clicks] == ["decrement", "decrement", "remove"]


@pytest.mark.parametrize("cutoff", [0, 3])
def test_deadline_preserves_confirmed_changes_without_further_writes(monkeypatch, cutoff):
    from aliexpress_ru_mcp import cart as api

    store = InteractiveStore(item())
    cart = execute(store, "get_cart")["regular"]
    store.deadline = 30
    monkeypatch.setattr(api, "monotonic", lambda: 30 if len(store.clicks) >= cutoff else 29,
                        raising=False)
    result = add(store, cart, 99)
    assert len(store.clicks) == cutoff
    if cutoff:
        assert result["status"] == "partial"
        assert result["reason"] == "deadline_exceeded"
        assert result["cart"]["items"][0]["quantity"] == 4
    else:
        assert result["status"] == "deadline_exceeded"


@pytest.mark.parametrize("persistent", [False, True])
def test_preflight_rechecks_transient_revision_before_first_click(persistent):
    class Loading(InteractiveStore):
        reads = 0

        def read(self, kind):
            data = super().read(kind)
            self.reads += 1
            if self.reads == 1 or persistent:
                data["totals"] = {"items_rub": 100}
            return data

    store = Loading(item())
    cart = snapshot(store.account, "regular", {"items": store.rows["regular"]})
    result = execute(store, "remove_from_cart", line_id=cart["items"][0]["line_id"],
                     revision=cart["revision"])
    assert result["status"] == ("revision_conflict" if persistent else "updated")
    assert store.reads == (2 if persistent else 3)
    assert store.clicks == ([] if persistent else [("regular", "remove", "101")])


def test_preflight_refuses_changed_lines_even_if_second_revision_matches():
    class Changing(InteractiveStore):
        reads = 0

        def read(self, kind):
            self.reads += 1
            if self.reads == 1:
                return {"items": [item(quantity=2)]}
            return super().read(kind)

    store = Changing(item())
    cart = snapshot(store.account, "regular", {"items": store.rows["regular"]})
    result = execute(store, "remove_from_cart", line_id=cart["items"][0]["line_id"],
                     revision=cart["revision"])
    assert result["status"] == "revision_conflict"
    assert not store.clicks


def test_get_cart_brackets_both_reads_with_fresh_account_checks():
    store = Store(item())
    events = []
    read = store.read
    store.identity = lambda: events.append("identity") or ("authenticated", store.account)
    store.read = lambda kind: events.append(kind) or read(kind)
    for _ in range(2):
        result = execute(store, "get_cart")
        assert result["regular"]["status"] == result["combo"]["status"] == "ok"
    assert events == ["identity", "regular", "combo", "identity"] * 2


@pytest.mark.parametrize("status", ["logged_out", "challenge", "unknown", "authenticated"])
def test_failed_second_cart_still_rechecks_identity(status):
    store = Store(item())
    read = store.read

    def switch(kind):
        if kind == "combo":
            store.status = status
            store.account = "other"
            raise CartError("cart_unavailable")
        return read(kind)

    store.read = switch
    expected = "account_changed" if status == "authenticated" else status
    assert execute(store, "get_cart") == {"status": expected}


@pytest.mark.parametrize("kind", ["regular", "combo"])
@pytest.mark.parametrize("outcome", ["delayed", "unchanged", "switched"])
def test_selection_rechecks_stale_readback_without_second_click(kind, outcome):
    class Lagging(InteractiveStore):
        confirmations = 0

        def read(self, cart_type):
            if self.clicks:
                self.confirmations += 1
                if self.confirmations == 1 or outcome == "unchanged":
                    return {"items": [item()]}
                if outcome == "switched":
                    self.account = "other"
            return super().read(cart_type)

    store = Lagging()
    store.rows[kind] = [item()]
    before = execute(store, "get_cart")[kind]
    result = execute(store, "select_cart_items", cart_type=kind, revision=before["revision"],
                     changes=[{"line_id": before["items"][0]["line_id"], "selected": True}])
    assert store.clicks == [(kind, "select", "101")]
    assert store.confirmations == 2
    assert result["status"] == ("updated" if outcome == "delayed" else "outcome_unknown")
    if outcome == "switched":
        assert result["reason"] == "account_changed"
        assert "cart" not in result


@pytest.mark.parametrize("source", ["card", "productData", "catalog", "private details"])
def test_add_reports_only_known_throttle_sources(source):
    class Limited(InteractiveStore):
        def act(self, *args):
            raise CartError("rate_limited", rate_limit_source=source)

    store = Limited()
    cart = execute(store, "get_cart")["regular"]
    result = add(store, cart, 1)
    assert result["status"] == "rate_limited"
    assert result.get("rate_limit_source") == (None if source == "private details" else source)
    assert "private details" not in json.dumps(result)
    assert not store.clicks
