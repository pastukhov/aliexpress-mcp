"""Read-only check of the listing to Chrome handoff over MCP."""
import json
import sys

import anyio
import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


async def check_variant():
    params = StdioServerParameters(command=sys.executable, args=["-m", "aliexpress_ru_mcp"])
    async with stdio_client(params) as streams:
        async with ClientSession(*streams) as session:
            await session.initialize()

            async def call(name, **args):
                result = await session.call_tool(name, args)
                assert not result.is_error, result.content
                return result.structured_content or json.loads(result.content[0].text)

            search = await call("search_products", query="налобный фонарь", limit=3)
            item = next(i for i in search["items"] if i.get("listing_sku_id"))
            product = await call("get_product", item_id=item["item_id"],
                                 source_id=item.get("source_id", 0), sku_id=item["listing_sku_id"])
            assert product["selected_variant"]["sku_id"] == item["listing_sku_id"]
            assert product["variant_url"] == item["variant_url"]
            print(product["variant_url"], product["selected_variant"]["price_rub"])


@pytest.mark.live
def test_variant_live():
    anyio.run(check_variant)
