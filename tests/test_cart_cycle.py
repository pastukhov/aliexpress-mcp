"""Run the same scenario without a Chrome profile or network."""
from contextlib import asynccontextmanager

import anyio
import pytest

import cart_cycle as cycle
from aliexpress_ru_mcp.cart import execute
from test_cart import InteractiveStore, item


class Shop(InteractiveStore):
    def __init__(self):
        super().__init__(item("700", selected=True))
        self.rows["combo"] = [item("701")]
        self.sessions = 0
        self.calls = []
        self.failure = None

    def act(self, kind, operation, row):
        super().act(kind, operation, row)
        if operation == "add":
            self.rows[kind][-1].update(item_id=row["item_id"], selected=True)

    @asynccontextmanager
    async def connect(self):
        self.sessions += 1
        yield self.call

    async def call(self, name, **args):
        self.calls.append((name, args))
        if name == "auth_status":
            return {"status": self.status}
        result = execute(self, name, **args)
        if self.failure:
            return self.failure(self, name, result)
        return result


def test_cycle_restarts_and_verifies_every_change():
    shop = Shop()
    initial = execute(shop, "get_cart")
    anyio.run(cycle.run, shop.connect)
    assert shop.sessions >= 2
    assert execute(shop, "get_cart") == initial
    writes = [(i, args) for i, (_, args) in enumerate(shop.calls) if "revision" in args]
    assert len(writes) == 15
    assert sum(len(args.get("changes", [])) == 2 for _, args in writes) == 2
    assert all(shop.calls[i+1][0] == "get_cart" for i, _ in writes)


@pytest.mark.parametrize("reason", ["logged_out", "collision"])
def test_preflight_does_not_write(reason):
    shop = Shop()
    if reason == "logged_out":
        shop.status = reason
    else:
        shop.rows["regular"].append(item(**cycle.COMBO_B))
    with pytest.raises(cycle.Failure):
        anyio.run(cycle.run, shop.connect)
    assert not shop.clicks


def test_lost_batch_reply_fails_and_cleans_up_without_replay():
    shop = Shop()
    initial = execute(shop, "get_cart")

    def fail(store, name, result):
        if name == "select_cart_items" and len(result["results"]) == 2:
            return {"status": "outcome_unknown"}
        return result

    shop.failure = fail
    with pytest.raises(cycle.Failure):
        anyio.run(cycle.run, shop.connect)
    assert execute(shop, "get_cart") == initial
    assert sum(len(args.get("changes", [])) == 2 for _, args in shop.calls) == 1


def test_changed_account_never_removes_matching_sku():
    shop = Shop()

    def switch(store, name, result):
        if name == "add_to_cart":
            store.account = "another"
        return result

    shop.failure = switch
    with pytest.raises(cycle.Failure):
        anyio.run(cycle.run, shop.connect)
    assert len(shop.clicks) == 1


def test_stdio_preserves_failure_message(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))

    async def fail():
        async with cycle.connect():
            raise cycle.Failure("combo: cart_unavailable")

    with pytest.raises(cycle.Failure, match="combo: cart_unavailable"):
        anyio.run(fail)


@pytest.mark.parametrize("drift", ["temporary", "persistent", "selection", "price"])
def test_verify_readback_without_replaying_clicks(drift, capsys):
    shop = Shop()
    initial = execute(shop, "get_cart")
    reads = []

    def perturb(store, name, result):
        if name != "get_cart" or len(store.clicks) != 3:
            return result
        reads.append(name)
        if len(reads) > (2 if drift == "persistent" else 1):
            return result
        cart = result["regular"]
        cart["revision"] = "private-revision"
        if drift == "selection":
            cart["items"][-1]["selected"] = True
        elif drift == "price":
            cart["items"][-1]["price_rub"] += 1
        else:
            cart["totals"]["items_rub"] = 123456
        return result

    shop.failure = perturb
    if drift == "temporary":
        anyio.run(cycle.run, shop.connect)
        assert len(reads) == 2
        assert sum(name == "select_cart_items" for name, _ in shop.calls) == 5
        assert "items_rub" in capsys.readouterr().out
    else:
        field = {"selection": "selected", "persistent": "items_rub", "price": "price_rub"}[drift]
        with pytest.raises(cycle.Failure, match=field) as failure:
            anyio.run(cycle.run, shop.connect)
        assert "private-revision" not in str(failure.value)
        assert "123456" not in str(failure.value)
        # One additional read before cleanup only for totals.
        assert len(reads) == (3 if drift == "persistent" else 2)
    shop.failure = None
    assert execute(shop, "get_cart") == initial


@pytest.mark.parametrize("failure", ["unknown", "cart_unavailable", "challenge"])
def test_cleanup_after_interrupted_batch(failure, monkeypatch):
    shop = Shop()
    initial = execute(shop, "get_cart")
    reads = []

    async def no_wait(_):
        pass

    monkeypatch.setattr(cycle, "sleep", no_wait, raising=False)

    def disrupt(store, name, result):
        if name == "select_cart_items" and len(result["results"]) == 2:
            return {"status": "cart_unavailable"}
        if store.sessions == 3 and name == "get_cart":
            reads.append(name)
            if len(reads) == 1:
                if failure == "cart_unavailable":
                    result["combo"] = {"status": failure}
                else:
                    return {"status": failure}
        return result

    shop.failure = disrupt
    with pytest.raises(cycle.Failure, match="challenge" if failure == "challenge" else "select_cart_items"):
        anyio.run(cycle.run, shop.connect)
    if failure == "challenge":
        assert len(reads) == 1
        assert shop.rows["combo"] != [item("701")]
    else:
        assert execute(shop, "get_cart") == initial
        assert sum(name == "remove_from_cart" for name, _ in shop.calls) == 3


@pytest.mark.parametrize("error", ["cart_unavailable", "outcome_unknown", "revision_conflict"])
def test_cleanup_retries_only_preclick_unavailability(error, capsys):
    class Interrupted(Shop):
        attempts = 0

        async def call(self, name, **args):
            if name == "set_cart_quantity":
                return {"status": "challenge"}
            if name == "remove_from_cart":
                self.attempts += 1
                if self.attempts == 1:
                    return {"status": error}
            return await super().call(name, **args)

    shop = Interrupted()
    with pytest.raises(cycle.Failure):
        anyio.run(cycle.run, shop.connect)
    assert shop.attempts == (2 if error == "cart_unavailable" else 1)
    assert "set_cart_quantity: challenge" in capsys.readouterr().out


def test_series_spaces_sku_checks_across_restarts(monkeypatch):
    now = 0
    additions = []

    async def advance(seconds):
        nonlocal now
        now += seconds

    class TimedShop(Shop):
        async def call(self, name, **args):
            if name == "add_to_cart":
                additions.append(now)
                await advance(10)
            return await super().call(name, **args)

    monkeypatch.setattr(cycle, "monotonic", lambda: now)
    monkeypatch.setattr(cycle, "sleep", advance)
    anyio.run(cycle.series, 2, TimedShop().connect)
    assert additions == [0, 60, 120, 180, 240, 300]


def test_series_stops_on_throttle_without_replaying_add():
    class Limited(Shop):
        async def call(self, name, **args):
            if name == "add_to_cart":
                self.calls.append((name, args))
                return {"status": "rate_limited", "rate_limit_source": "productData"}
            return await super().call(name, **args)

    shop = Limited()
    with pytest.raises(cycle.Failure, match="rate_limited.*productData"):
        anyio.run(cycle.series, 3, shop.connect)
    assert sum(name == "add_to_cart" for name, _ in shop.calls) == 1
