"""Opt-in live cart regression via a fresh MCP stdio server. No checkout."""
from __future__ import annotations

import argparse
import os
import sys
from contextlib import asynccontextmanager
from time import monotonic

import anyio
from anyio import sleep
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

REGULAR = dict(item_id=1005009392086049, source_id=0, sku_id="12000048958402252")
COMBO_A = dict(item_id=1005009086698948, source_id=0, sku_id="12000047860512884")
COMBO_B = dict(item_id=1005009124658649, source_id=0, sku_id="12000048000962266")
KINDS = ("regular", "combo")


class Failure(Exception):
    pass


def require(ok, message):
    if not ok:
        raise Failure(message)


@asynccontextmanager
async def connect():
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "aliexpress_ru_mcp"],
        env={k: os.environ[k] for k in ("XDG_RUNTIME_DIR", "XDG_STATE_HOME",
                                        "DBUS_SESSION_BUS_ADDRESS", "LANG") if k in os.environ})
    failure = None
    with open(os.devnull, "w") as log:
        async with stdio_client(params, errlog=log) as streams, ClientSession(*streams) as session:
            await session.initialize()

            async def call(name, **args):
                start = monotonic()
                reply = await session.call_tool(name, args)
                require(not reply.is_error and reply.structured_content, f"{name} failed")
                data = reply.structured_content
                print(name, data.get("status"), f"{monotonic()-start:.1f}s", flush=True)
                return data

            # AnyIO groups exceptions raised inside the stdio context.
            try:
                yield call
            except Failure as exc:
                failure = exc
    if failure:
        raise failure


def revisions(data):
    return tuple(data[k]["revision"] for k in KINDS)


def rows(data):
    return {row["line_id"]: row for k in KINDS for row in data[k]["items"]}


async def read(call, *, cleanup=False):
    data = await call("get_cart")
    if cleanup:
        # Keep the failing step visible. Only retry reads needed for cleanup.
        for delay in (1, 3):
            statuses = {data["status"]}
            if data["status"] == "ok":
                statuses.update(data[k]["status"] for k in KINDS)
            if statuses == {"ok"} or statuses - {"ok", "unknown", "cart_unavailable"}:
                break
            await sleep(delay)
            data = await call("get_cart")
    require(data["status"] == "ok", f"get_cart: {data['status']}")
    for kind in KINDS:
        cart = data[kind]
        require(cart["status"] == "ok", f"{kind}: {cart['status']}")
        require(all(r["writable"] and r["line_id"] for r in cart["items"]), "Ambiguous cart")
    return data


def mismatch(expected, actual):
    """Report only field names, never account data, revisions or values."""
    left, right = ({r["line_id"]: r for r in c["items"]} for c in (expected, actual))
    if left.keys() != right.keys():
        return "lines", False
    fields = {key for line in left for key in left[line]
              if left[line][key] != right[line].get(key)}
    if fields:
        return ", ".join(sorted(fields)), False
    totals = [key for key, value in expected["totals"].items()
              if actual["totals"].get(key) != value]
    return ", ".join(sorted(totals)) or "revision", bool(totals)


async def series(runs, open_session=connect):
    last_add = None

    async def pace():
        nonlocal last_add
        if last_add is not None:
            delay = 60 - (monotonic() - last_add)
            if delay > 0:
                print(f"Waiting {delay:.1f}s before next SKU check", flush=True)
                await sleep(delay)
        last_add = monotonic()

    for index in range(1, runs + 1):
        print(f"Cycle {index}/{runs}", flush=True)
        await run(open_session, pace)
        print("PASS: both carts restored", flush=True)


async def run(open_session=connect, before_add=None):
    owned = {}
    async with open_session() as call:
        require((await call("auth_status"))["status"] == "authenticated", "Sign in first")
        initial = current = await read(call)
    original = rows(initial)
    products = {p["item_id"] for p in (REGULAR, COMBO_A, COMBO_B)}
    require(not any(r["item_id"] in products for r in original.values()), "Test product already present")

    async def change(kind, name, **args):
        nonlocal current
        before = current
        result = await call(name, revision=before[kind]["revision"], **args)
        if name == "add_to_cart" and result["status"] == "rate_limited":
            raise Failure(f"{name}: rate_limited ({result.get('rate_limit_source', 'unknown')})")
        if name == "add_to_cart" and result["status"] == "updated":
            matches = [r for r in result["cart"]["items"] if all(
                r[k] == args[k] for k in ("item_id", "source_id", "sku_id"))]
            require(len(matches) == 1 and matches[0]["line_id"], "Unconfirmed test line")
            owned[matches[0]["line_id"]] = kind
        current = await read(call)
        require(result["status"] == "updated", f"{name}: {result['status']}")
        expected = result["cart"]
        other = "combo" if kind == "regular" else "regular"
        require(current[other]["revision"] == before[other]["revision"], "Other cart changed")
        if expected["revision"] != current[kind]["revision"]:
            fields, totals_only = mismatch(expected, current[kind])
            detail = f"{kind} {name}: readback mismatch ({fields})"
            require(totals_only, detail)
            print(f"{detail}. Checking totals once more.", flush=True)
            current = await read(call)
            require(current[other]["revision"] == before[other]["revision"], "Other cart changed")
            require(current[kind]["revision"] == expected["revision"], detail)
        actual = rows(current)
        if name == "remove_from_cart":
            del owned[args["line_id"]]
        require(actual.keys() == original.keys() | owned.keys(), "Unexpected cart lines")
        require(all(actual[line] == row for line, row in original.items()), "Original line changed")
        if name == "select_cart_items":
            require([r["status"] for r in result["results"]] == ["updated"] * len(args["changes"]),
                    "Incomplete selection")
        for line in owned:
            old = rows(before).get(line, {"quantity": 1, "selected": True})
            qty = args["quantity"] if args.get("line_id") == line else old["quantity"]
            selected = next((c["selected"] for c in args.get("changes", [])
                             if c["line_id"] == line), old["selected"])
            require((actual[line]["quantity"], actual[line]["selected"]) == (qty, selected),
                    "Unexpected quantity or selection")

    async def add(kind, product):
        if before_add:
            await before_add()
        await change(kind, "add_to_cart", cart_type=kind, quantity=1, **product)
        return next(reversed(owned))

    async def select(kind, *pairs):
        await change(kind, "select_cart_items", cart_type=kind,
                     changes=[dict(line_id=line, selected=value) for line, value in pairs])

    try:
        async with open_session() as call:
            print("Regular cart", flush=True)
            line = await add("regular", REGULAR)
            await change("regular", "set_cart_quantity", line_id=line, quantity=2)
            await select("regular", (line, False))
            await select("regular", (line, True))
            await change("regular", "set_cart_quantity", line_id=line, quantity=1)
            await change("regular", "remove_from_cart", line_id=line)
            require(revisions(current) == revisions(initial), "Regular cart not restored")

            print("Choice cart", flush=True)
            a = await add("combo", COMBO_A)
            b = await add("combo", COMBO_B)
            await change("combo", "set_cart_quantity", line_id=a, quantity=2)
            await select("combo", (b, False))
            await select("combo", (b, True), (a, False))
            await select("combo", (a, True), (b, False))
            await change("combo", "set_cart_quantity", line_id=a, quantity=1)
            require(revisions(await read(call)) == revisions(current), "Unstable cart")

        print("Restart MCP", flush=True)
        async with open_session() as call:
            require((await call("auth_status"))["status"] == "authenticated", "Session lost")
            require(revisions(await read(call)) == revisions(current), "State lost after restart")
            await change("combo", "remove_from_cart", line_id=b)
            await change("combo", "remove_from_cart", line_id=a)
            require(revisions(await read(call)) == revisions(initial), "Cart not restored")
    except BaseException as exc:
        reason = str(exc) if isinstance(exc, Failure) else type(exc).__name__
        print(f"Checking cleanup after {reason}", flush=True)
        with anyio.CancelScope(shield=True):
            async with open_session() as call:
                for line, kind in reversed(owned.items()):
                    state = await read(call, cleanup=True)
                    if line in rows(state):
                        revision = state[kind]["revision"]
                        result = await call("remove_from_cart", revision=revision, line_id=line)
                        checked = await read(call, cleanup=True)
                        # cart_unavailable is a pre-click refusal. Never retry
                        # ambiguous results or substitute a changed revision.
                        if (result["status"] == "cart_unavailable" and line in rows(checked)
                                and revisions(checked) == revisions(state)):
                            await call("remove_from_cart", revision=revision, line_id=line)
                            await read(call, cleanup=True)
                require(revisions(await read(call, cleanup=True)) == revisions(initial),
                        "Cleanup unconfirmed. Inspect both carts.")
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--live", action="store_true", required=True,
                        help="Temporarily add, change and remove real test products")
    parser.add_argument("--runs", type=int, default=1, help="Consecutive cycles, stop on failure")
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be positive")
    try:
        anyio.run(series, args.runs)
    except Failure as exc:
        sys.exit(f"FAIL: {exc}")
    except (Exception, KeyboardInterrupt) as exc:
        sys.exit(f"FAIL: {type(exc).__name__}. Check both carts.")
