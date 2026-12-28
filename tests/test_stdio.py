"""Offline check using a real stdio server with its isolated profile locked."""
import os
import sys

import anyio
import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


async def check_stdio(tmp_path):
    params = StdioServerParameters(command=sys.executable, args=["-m", "aliexpress_ru_mcp"],
                                   env={"XDG_STATE_HOME": str(tmp_path)})
    with (tmp_path / "stderr").open("w") as log:
        async with stdio_client(params, errlog=log) as streams:
            async with ClientSession(*streams) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                assert len(tools) == 12
                assert sum(t.annotations.read_only_hint for t in tools) == 6
                result = await session.call_tool("get_cart", {})
                assert result.structured_content == {"status": "profile_busy"}
                change = {"line_id": "regular." + "a" * 64, "selected": True}
                for name, args in [
                    ("login", {"password": "private-value"}),
                    ("add_to_cart", {"item_id": 42, "sku_id": "private-value", "quantity": 1,
                                     "cart_type": "regular", "revision": "b" * 64}),
                    ("select_cart_items", {"changes": [change | {"private-value": 0}],
                                           "cart_type": "regular", "revision": "b" * 64}),
                    ("set_cart_quantity", {"line_id": change["line_id"], "quantity": 0, "revision": "b" * 64}),
                    ("select_cart_items", {"changes": [change, change], "cart_type": "regular", "revision": "b" * 64}),
                ]:
                    result = await session.call_tool(name, args)
                    assert result.is_error and "private-value" not in str(result)


def test_offline_stdio(tmp_path):
    fcntl = pytest.importorskip("fcntl")
    profile = tmp_path / "aliexpress-ru-mcp" / "chrome"
    profile.mkdir(parents=True, mode=0o700)
    fd = os.open(profile, os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        anyio.run(check_stdio, tmp_path)
    finally:
        os.close(fd)
    assert "private-value" not in (tmp_path / "stderr").read_text()
