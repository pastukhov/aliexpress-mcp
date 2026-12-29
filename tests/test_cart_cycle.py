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
