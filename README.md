# aliexpress-ru-mcp

Based on [SZhukovWork/aliexpress-ru-mcp](https://github.com/SZhukovWork/aliexpress-ru-mcp) (MIT). This version adds a dedicated Chrome profile and cart tools.

**English** · [Русский](README.ru.md)

> Browse aliexpress.ru anonymously. Sign in separately to manage your cart.

An [MCP](https://modelcontextprotocol.io) server that gives LLM agents live,
honestly-labelled data from [aliexpress.ru](https://aliexpress.ru), the Russian
AliExpress storefront: ruble prices per variant, coupons with the order total
they really need, delivery dates and costs to a Russian city, sellers, and
buyer reviews with real pagination.

## Why another AliExpress server

Most AliExpress scrapers either work with aliexpress.com (dollars, no Russian
delivery, no ruble coupons) or return numbers that are not what a buyer pays.
This one is built around not doing that:

| Pitfall | What this server does |
|---|---|
| "Price" taken from the card's min–max range over all variants — lower than what the card shows | Price of the variant the card pre-selects (or the one you ask for), plus every variant with its options, price and stock |
| A search listing shows the price of another variant than the card (observed: the 2-pack for 499 ₽ while the card opens on 1 piece for 299 ₽) | Every hit says which variant its price is for (`listing_sku_id`); `get_product` prices exactly that variant on request |
| A coupon subtracted from one item although it needs an order of 908 ₽ or more | Every coupon with its minimum order; only what the ordered quantity unlocks is applied (one store coupon + one order-total tier), plus the next threshold |
| Empty delivery: the ship-from country guessed as "RU", the API answers "no methods" | The delivery quote is requested exactly as the product page does; an empty answer is reported as "unknown", never as free |
| Delivery quoted for a different city than asked (the region lives in a cookie) | The region is set on every request, and the city the site echoes back is checked |
| A lot of 100 pieces compared with a single piece (the payload's `lot` flag stays false on lot cards) | Lot size read from the card's own unit text ("Цена за 1 лот (100 штук)") |
| `/item/1_XXXX.html` items fail with the bare id | `source_id` is corrected automatically for public product lookups |
| "Sellers leave characteristics empty" — they are loaded by an async widget | Characteristics (and optionally the description) come from the same widget endpoint the page uses |
| Only the first page of review texts | Real review pagination, sort by lowest rating first, star / photo / "from Russia" filters |
| Deep search pages repeat earlier items | Pages are chained with the site's own continuation token |
| Anti-bot captcha, blocked sessions | Headless Chromium mints a session once; a blocked session is re-minted automatically; otherwise a clear error |

Every public storefront response carries `fetched_at`. Price and delivery
answers also say which city they are for.

## Public storefront tools

| Tool | What it returns |
|---|---|
| `search_products(query, page, sort, price_min, price_max, limit, city)` | 20 items per page; sort `relevance` / `orders` / `price_asc` / `price_desc` / `newest`; `total_found`, `has_more`. Per item: listing price and pre-discount price with the variant they belong to (`listing_sku_id`), the listing's "with coupon" price, rating, orders, listing delivery estimate, number of variants, Choice and sponsored flags, seller, `item_id`, `source_id`, URL |
| `get_product(item_id, source_id, sku_id, quantity, city, include_description)` | Selected variant (price, pre-discount price, stock, options); all variants; all coupons with thresholds; what coupons give at `quantity` and the next threshold; Choice combo terms; delivery methods with dates and cost to the city; rating with star split; orders; seller (positive feedback %, followers, badges, orders shipped, store age); characteristics; buyer protection and returns |
| `get_reviews(item_id, source_id, sort, stars, with_photos, from_russia, with_follow_up, page, limit, include_aspects)` | Reviews with date, stars, text and original text, bought variant, photos, helpful votes, buyer country, seller reply, follow-up; the star split; AliExpress's aspect tags ("Яркий свет" — 16 mentions, 100 % positive) |
| `compare_products(items, city)` | Up to 10 items side by side: price, variant, price range, price after coupons for one unit, cheapest and fastest delivery, rating, reviews, orders, flags |

## Account and cart tools

Use this checkout on Linux with Google Chrome installed and a graphical session
for sign-in. Keep the local stdio server running during login. Only connect
trusted clients, as they can read and change the signed-in cart.

1. Call `login()` and complete sign-in in the Chrome window within ten minutes.
   Enter passwords, SMS codes and captchas only on the site. If redirected
   to the home page, open the profile in the same tab.
2. Call `auth_status()`. Wait for `authenticated` if you see `login_pending`.
   If another process owns the profile, `profile_busy` means you need to wait
   for it to finish. Sign in again if the site ends the session.
3. Call `get_cart()`. Check the status of `regular` and `combo` separately.
   Only `ok` with an empty `items` list confirms an empty cart. Missing amounts
   are unknown. Use the site's totals for the selection, counting delivery once.

The server opens the Choice cart directly. For account and cart reads it
allows 10 seconds per navigation. After a network change, dropped connection,
timeout or HTTP 502–504, it retries the read once in a new tab. It never
replays a cart action. If a change returns `outcome_unknown`, check
`get_cart()` before deciding whether another change is needed.

After login, Chrome uses the same profile with the offscreen Ozone backend.
Only manual sign-in needs a desktop. On the standalone `/minicart?cart_type=1`
page the server supports reading, adding, selecting, changing quantities and
removing items. Pass `combo`, a fresh `revision` and the desired `line_id` and
`selected` pairs to `select_cart_items`. The server checks visible selection
marks against the selected item count before returning a snapshot.
An unrecognized state returns `cart_unavailable`.

| Tool | Effect |
|---|---|
| `add_to_cart(item_id, sku_id, quantity, cart_type, revision, source_id=0)` | Raise this variant to the target total. If the quantity already meets the target, return `unchanged`. Pass `sku_id` as a string and use `source_id=1` for `/item/1_<id>.html`. |
| `set_cart_quantity(line_id, quantity, revision)` | Set a line to an absolute quantity. Both quantity tools accept 1–99 within site limits. |
| `remove_from_cart(line_id, revision)` | Remove only the specified line. For multiple units, the server first reduces the quantity to one. |
| `select_cart_items(cart_type, changes, revision)` | Pass a nonempty array such as `[{"line_id":"…","selected":true}]`, with each line from that cart appearing once. |
| `logout()` | Sign out of this dedicated profile and keep its files. |

Use the latest `revision` of the requested cart and copy `line_id` from its
`items`. A `variant_url` can open a different SKU. Check the requested options
and seller. If the variant is uncertain, stop. After a successful change,
use the returned `cart.revision`. On `revision_conflict`, `partial` or
`outcome_unknown`, call `get_cart()` and review the current state before
taking any further action. Partially completed operations can leave changes in place.
Check the per-line `results` and any `differences`.

Within one locked profile, `get_cart` checks the account before reading
both carts and again before returning any data, even if one cart failed.
For a cart control, the account check immediately after reading that cart
can cover one action on the same document within 250 ms. Navigation,
delays, the product page and removal confirmation require fresh checks.
No account result is shared across tool calls. If the first read after a
selection shows the old revision, the server verifies it once more without
repeating the click.

The server stops starting new cart actions after 90 seconds, including queue
time. For `deadline_exceeded`, `partial` or `outcome_unknown`, read the cart
again before requesting any remaining changes.

The server keeps one private Chrome profile per OS user under
`$XDG_STATE_HOME/aliexpress-ru-mcp/chrome` (default
`~/.local/state/aliexpress-ru-mcp/chrome`, mode 0700). It persists across
server restarts. The account browser runs in the background after sign-in
and uses neither your everyday Chrome profile nor `AE_PROXY`. When adding a new
item, MCP checks the item, source, SKU, stock and visible options against
the product page's own `productData` response. Only pages that make no
such request need a separate public catalog lookup. Ambiguous responses,
variant mismatches and rate limits block the action. Card responses are
never cached across operations.

Use `login` when switching accounts and read the cart again. Session checks
combine a random login key with the display name. Switching accounts outside
`login` may go undetected if the display names match.

## Public storefront requirements

| | |
|---|---|
| Python | ≥ 3.10, with [uv](https://docs.astral.sh/uv/) (or pip) |
| Browser | Chromium via Playwright, downloaded automatically on first run (≈300 MB download, ≈650 MB on disk in `~/.cache/ms-playwright`, shared by all Playwright tools). Warms up the aliexpress.ru session for a few seconds on first use and again if the anti-bot blocks it; all data requests are plain HTTP |
| Docker | Not needed: Chromium runs as a child process of the server on the host |
| System libraries | Already present on desktop Linux, macOS and Windows. On a minimal Debian/Ubuntu server install them once (root): `uvx --from playwright playwright install --with-deps chromium` |
| Network | aliexpress.ru answered from a foreign IP in our tests; delivery quotes are always for the Russian city in `AE_CITY` |
| Memory | The browser takes ≈1 GB while it runs — ≈10 s of warm-up (measured on a cold start), then it is closed |
| Display | Not needed (`AE_HEADLESS=0` shows the window to solve a captcha by hand) |
| Tested on | Linux (CachyOS; Playwright uses its Ubuntu build there). macOS and Windows are supported by Playwright but untested |

## Install

To use the account tools from this checkout, run `uv venv && uv pip install -e .`
in the project directory. Set your MCP client's command to the absolute path
of `.venv/bin/aliexpress-ru-mcp` and use an empty argument list.

The following examples install upstream from GitHub. They only provide tools
published there.

Claude Code:

```bash
claude mcp add aliexpress -e AE_CITY=Москва -- uvx --from git+https://github.com/pastukhov/aliexpress-mcp aliexpress-ru-mcp
```

Any MCP client (`claude_desktop_config.json`, `.mcp.json`, …):

```json
{
  "mcpServers": {
    "aliexpress": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/pastukhov/aliexpress-mcp", "aliexpress-ru-mcp"],
      "env": {"AE_CITY": "Москва"}
    }
  }
}
```

## Public storefront configuration (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `AE_CITY` | `Москва` | City for prices and delivery quotes, as named on the site. Add the region for namesakes, e.g. `Кировск, Мурманская`. Search, product and comparison tools also take a `city` argument |
| `AE_PROXY` | — | Proxy URL for both HTTP and the browser, e.g. `http://user:pass@host:3128` |
| `AE_MIN_INTERVAL` | `1.0` | Seconds between requests to aliexpress.ru. The site throttles bursts |
| `AE_CACHE_DIR` | `~/.cache/aliexpress-ru-mcp` | Anti-bot session (file mode 0600) and resolved cities |
| `AE_HEADLESS` | `1` | `0` opens a visible browser window when a session is minted — use it once if the site shows a captcha; solve it and the session is reused |

## What the numbers mean on the public storefront

- **`price_rub`** is the variant's price for an anonymous buyer right now
  ("цена сейчас" on the card); `price_before_discount_rub` is the crossed-out one.
  A card's variants can differ a lot in price — the answer always names the
  variant (`sku_id`, `options`).
- **Coupons** gate on the whole order subtotal. `with_coupons` applies only the
  coupons the given `quantity` unlocks; `next_threshold` tells how much more to
  order for a bigger one. Store coupons have to be claimed on the card (free,
  one click): `needs_claim`. `site_card_coupon_price_rub` is the card's own
  "X ₽ with coupon" figure; if it disagrees with the thresholds, the answer says
  so. `multi_piece` discounts (−2 % from 3 pieces…) are listed but not added to
  totals: how they stack with coupons is not verified.
- **Search prices** belong to the variant the listing shows (`listing_sku_id`);
  the card may pre-select a cheaper or dearer one — pass `listing_sku_id` as
  `sku_id` to `get_product` to price the same variant. The price window filters
  on AliExpress's own price field, so a shown price can fall outside it.
  **`listing_coupon_price_rub`** is what the listing advertises "с купоном";
  the coupon may need a bigger order.
- **Choice combo items** (`combo`): the card price and free delivery are
  advertised for combo-cart orders from a threshold (usually 1 000 ₽). Below it
  the answer warns that the order may cost more and gives the API's "buy now"
  price for the variant alone — not verified at checkout.
- **`delivery`** is the real quote for the city: methods, date range, cost,
  whether a passport is needed. No methods means "unknown", not "free".
  **`delivery_estimate`** in search results is the listing's summary
  (`cost_rub_from` = cheapest method, `days` = the listing's range).
- **Rating** covers the whole item (all variants). **`orders`** is the "купили"
  counter — purchases, not reviews.
- **Seller**: `positive_feedback_percent` is the seller rating shown on the card;
  `badges`: `brand` (certified brand representative), `official` (the seller's own
  brand), `top` (top store); `orders_shipped` with `orders_shipped_period` is the
  closest thing to the store's age the site shows.
- **`lot`** / **`lot_pieces`**: the card sells lots ("Цена за 1 лот (100 штук)"),
  so every price on it is per lot. `price_unit` repeats the card's unit text.
- **`stock`** is the exact number the API reports (the card caps it at "99+").
- **`fulfilment`**: `own_warehouse` — shipped from an AliExpress warehouse
  (Choice); `dropshipping` — shipped by the seller (observed values).
- Review texts written in another language are machine-translated by
  AliExpress; `original_text` holds the original.

## Limitations

- Unofficial: relies on the storefront's internal endpoints, which can change
  at any time. Parsers are isolated in `parse.py` and covered by tests on
  recorded responses.
- Public tools remain anonymous after sign-in. A buyer may see personal prices and coupons
  (new-user coupons, loyalty). Checkout is the final authority on totals.
- Tested from a Russian IP. After many fresh sessions from one IP the anti-bot
  can show a captcha even to the browser: wait, or run once with `AE_HEADLESS=0`.
- Search price sorting and the price window use AliExpress's own price field;
  a shown price can fall outside the window (see "What the numbers mean on the public storefront").
- Reviews come 10 per request; the star filter takes one star value at a time.
- Cart tools depend on the site's interface. A missing combo cart or ambiguous
  controls can make a cart unavailable. Logout has offline
  test coverage only. No checkout, payment, coupon redemption, address changes,
  messages or order history.

## Development

```bash
uv venv && uv pip install -e '.[dev]'
.venv/bin/pytest            # offline tests on recorded responses
.venv/bin/pytest -m live    # end-to-end over MCP stdio against live aliexpress.ru (Russian IP)
```

### Live cart regression

Sign in with `login()` using the dedicated Chrome profile. From the repository
root with the editable install above, run

```bash
.venv/bin/python tests/cart_cycle.py --live
```

This temporarily changes **real carts**. Avoid concurrent edits. The script
starts MCP over stdio, adds one regular and two Choice products, checks
quantities (1 → 2 → 1), selection and batch switching, and reads both carts
after each write. It restarts MCP with a populated Choice cart and compares
both final revisions with the originals. It never checks out.

If only the totals differ, the script reads both carts once more and
requires the exact revision reported by the write. Before a first click,
the server can recheck a revision conflict once. It requires the caller's
original revision and identical rows across both reads. It never retries
a click to resolve a mismatch.

For three consecutive cycles, add `--runs 3`. The script spaces the starts
of `add_to_cart` calls at least 60 seconds apart, including across cycles.
This is a test precaution, not a published quota. It adds no delay to
interactive MCP calls.

If SKU verification is throttled, `add_to_cart` returns `rate_limited`
before clicking. The `rate_limit_source` field identifies the page (`card`),
its SKU request (`productData`) or the fallback client (`catalog`).
The series stops on the first failure. Wait several minutes after a rate
limit before starting a new series.

Success prints `PASS: both carts restored` and exits with code 0. On failure,
cleanup attempts to remove only confirmed test lines. Cleanup retries failed reads up to twice for
`unknown` or `cart_unavailable`. If removal was refused before a click
with `cart_unavailable`, cleanup can request it once more after confirming
both revisions are unchanged. The original run still fails. Inspect both carts
after a transport failure, an unconfirmed addition or an interrupted run.
A pre-existing test product stops the run before writes. Replace unavailable
variants in `REGULAR`, `COMBO_A` and `COMBO_B` in the script. Neither pytest
(including `pytest -m live`) nor CI invokes this command.

## Disclaimer

Not affiliated with AliExpress or Alibaba Group. Intended for personal price
research and cart management. Respect aliexpress.ru's terms of use and keep request rates low.

License: MIT.
