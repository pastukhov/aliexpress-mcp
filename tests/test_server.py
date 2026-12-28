import json
from unittest.mock import Mock

import anyio
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from aliexpress_ru_mcp import server

READ_ONLY = {"search_products", "get_product", "get_reviews", "compare_products", "auth_status", "get_cart"}
MUTATING = {"login", "logout", "add_to_cart", "set_cart_quantity", "select_cart_items", "remove_from_cart"}
REV = "a" * 64
LINE = "regular." + "b" * 64
ADD = dict(item_id=42, sku_id="0009", quantity=2, cart_type="regular", revision=REV)
CHANGE = dict(line_id=LINE, selected=True)
SELECT = dict(cart_type="regular", changes=[CHANGE], revision=REV)


def tools():
    return {t.name: t for t in anyio.run(server.mcp.list_tools)}


def test_tool_permissions():
    registered = tools()
    assert set(registered) == READ_ONLY | MUTATING
    for tool in registered.values():
        assert tool.annotations.read_only_hint is (tool.name in READ_ONLY)
        assert tool.annotations.destructive_hint is (tool.name == "remove_from_cart")
        assert tool.description


def test_enumerations():
    registered = tools()
    sort = registered["search_products"].input_schema["properties"]["sort"]
    assert set(sort["enum"]) == {"relevance", "orders", "price_asc", "price_desc", "newest"}
    review_sort = registered["get_reviews"].input_schema["properties"]["sort"]
    assert set(review_sort["enum"]) == {"helpful", "newest", "lowest", "highest"}


def test_product_takes_source_id_sku_quantity_and_city():
    props = tools()["get_product"].input_schema["properties"]
    assert {"item_id", "source_id", "sku_id", "quantity", "city", "include_description"} <= set(props)


def test_error_reason_reaches_the_agent(monkeypatch):
    from aliexpress_ru_mcp.client import RateLimited

    def throttled(*args, **kwargs):
        raise RateLimited("aliexpress.ru is rate limiting this IP; wait a few minutes")

    monkeypatch.setattr(server, "client", lambda: type("C", (), {"__getattr__": lambda self, name: throttled})())
    with pytest.raises(ToolError, match="rate limiting"):
        server.search_products("фонарь")


def test_cart_instructions():
    description = tools()["search_products"].description
    assert "variant_url" in description
    assert "get_cart" in server.INSTRUCTIONS
    assert "connected Chrome" not in description + server.INSTRUCTIONS


@pytest.fixture
def profile(monkeypatch):
    profile = Mock()
    monkeypatch.setattr(server, "_profile", profile, raising=False)
    return profile


@pytest.mark.parametrize("name, args", [
    ("login", {}), ("logout", {}), ("auth_status", {}), ("get_cart", {}),
    ("add_to_cart", ADD), ("add_to_cart", ADD | {"source_id": 1}),
    ("set_cart_quantity", dict(line_id=LINE, quantity=99, revision=REV)),
    ("remove_from_cart", dict(line_id="combo." + REV, revision=REV)),
    ("select_cart_items", SELECT),
])
def test_account_requests(profile, name, args):
    profile.run.return_value = {"status": "profile_busy"}
    response = anyio.run(server.mcp.call_tool, name, args)
    assert response.structured_content == json.loads(response.content[0].text) == {"status": "profile_busy"}
    expected = ({"source_id": 0} | args) if name == "add_to_cart" else args
    profile.run.assert_called_once_with(name, **expected)


@pytest.mark.parametrize("name, args", [
    ("login", {"password": "private-value"}),
    ("get_cart", {"url": "private-value"}),
    ("set_cart_quantity", dict(line_id=LINE, quantity=0, revision=REV)),
    ("remove_from_cart", dict(line_id="combo." + "F" * 64, revision=REV)),
    *(("add_to_cart", ADD | diff) for diff in [
        {"item_id": False}, {"source_id": True}, {"source_id": 10}, {"sku_id": 9}, {"sku_id": "private-value"},
        {"quantity": 0}, {"quantity": "2"}, {"quantity": True}, {"quantity": 100},
        {"cart_type": "bulk"}, {"revision": "bad"}, {"selector": "private-value"},
    ]),
    *(("select_cart_items", SELECT | {"changes": changes}) for changes in [
        [], [CHANGE, CHANGE | {"selected": False}], [CHANGE | {"selected": 1}],
        [CHANGE | {"line_id": "combo." + REV}], [CHANGE | {"script": "private-value"}],
        json.dumps([CHANGE]),
    ]),
])
def test_invalid_arguments_never_launch_profile(profile, name, args):
    with pytest.raises(ToolError) as error:
        anyio.run(server.mcp.call_tool, name, args)
    assert "Unknown tool" not in str(error.value)
    assert "private-value" not in str(error.value)
    profile.run.assert_not_called()


def test_browser_exception_stays_private(profile, caplog):
    profile.run.side_effect = RuntimeError("private-value")
    response = anyio.run(server.mcp.call_tool, "auth_status", {})
    assert response.structured_content == {"status": "unknown"}
    assert "private-value" not in str(response) + caplog.text


def test_shutdown_closes_profile(profile, monkeypatch):
    monkeypatch.setattr(server.mcp, "run", Mock(side_effect=KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        server.main()
    profile.close.assert_called_once_with()


def test_public_search_and_sku_checks_share_client(tmp_path, monkeypatch):
    from aliexpress_ru_mcp import client

    monkeypatch.setenv("AE_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(client, "_public", None)
    assert server.client() is client.public_client()
