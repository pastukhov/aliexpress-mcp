"""Account-scoped snapshots and verified, single-click cart changes."""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from time import monotonic

_KINDS = ("regular", "combo")
_KEY = ("source_id", "item_id", "sku_id")
_STATE = ("quantity", "selected", "available")
_MONEY = ("price_rub", "delivery_rub", "discount_rub")
_TOTALS = ("items_rub", "delivery_rub", "discount_rub", "total_rub")


def _digest(*values) -> str:
    payload = json.dumps(values, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def _key(row: dict) -> tuple | None:
    source, item, sku = (row.get(k) for k in _KEY)
    if (type(source) is int and 0 <= source <= 9 and type(item) is int and item > 0
            and isinstance(sku, str) and sku.isascii() and sku.isdigit()):
        return source, item, sku
    return None


def _line_id(account: str, kind: str, key: tuple) -> str:
    return kind + "." + _digest(account, kind, key)


def snapshot(account: str, kind: str, data: dict) -> dict:
    """Expose only cart fields. Keep display text and row order out of the revision."""
    items = []
    terms = []
    counts = Counter(_key(row) for row in data["items"])
    for row in data["items"]:
        key = _key(row)
        writable = (key is not None and counts[key] == 1
                    and type(row.get("quantity")) is int and 1 <= row["quantity"] <= 99
                    and type(row.get("selected")) is bool and type(row.get("available")) is bool)
        line = {k: row.get(k) for k in _KEY + _STATE + _MONEY + ("name", "seller", "options")}
        line["line_id"] = _line_id(account, kind, key) if writable else None
        line["writable"] = writable
        items.append(line)
        terms.append(_digest(*(line[k] for k in _KEY + _STATE + _MONEY)))
    totals = {k: data.get("totals", {}).get(k) for k in _TOTALS}
    return {"status": "ok", "cart_type": kind, "items": items, "totals": totals,
            "revision": _digest(account, kind, sorted(terms), totals)}


class CartError(Exception):
    """Known failure before a click. Never expose browser diagnostics."""

    def __init__(self, code: str, *, rate_limit_source=None):
        self.code = code if code in {
            "logged_out", "challenge", "unknown", "account_changed",
            "cart_unavailable", "interface_changed", "revision_conflict",
            "rate_limited", "sku_unconfirmed", "item_unavailable", "item_not_found",
            "ambiguous_cart", "invalid_argument", "deadline_exceeded",
        } else "unknown"
        self.rate_limit_source = rate_limit_source if rate_limit_source in (
            "card", "productData", "catalog") else None
        super().__init__(self.code)


def check_deadline(deadline: float | None) -> None:
    if deadline is not None and monotonic() >= deadline:
        raise CartError("deadline_exceeded")


def _identity(ui) -> str:
    status, account = ui.identity()
    if status != "authenticated":
        raise CartError(status)
    if not account:
        raise CartError("unknown")
    return account


def _read(ui, account: str, kind: str) -> dict:
    data = ui.read(kind)
    if _identity(ui) != account:
        raise CartError("account_changed")
    return snapshot(account, kind, data)


def _plan(account: str, cart: dict, action: str, params: dict) -> list[tuple[str, str]]:
    """Validate all requested lines before the first click."""
    rows = {r["line_id"]: r for r in cart["items"]}
    if None in rows:
        raise CartError("ambiguous_cart")

    if action == "select_cart_items":
        changes = params.get("changes")
        if not isinstance(changes, list) or not changes:
            raise CartError("invalid_argument")
        steps = {}
        for change in changes:
            line, selected = change.get("line_id"), change.get("selected")
            if not isinstance(line, str) or line in steps or type(selected) is not bool:
                raise CartError("invalid_argument")
            if line not in rows:
                steps[line] = "item_not_found"
            elif not rows[line]["available"]:
                steps[line] = "item_unavailable"
            else:
                steps[line] = "unchanged" if selected == rows[line]["selected"] else "select"
        return list(steps.items())

    line = params.get("line_id")
    if action == "add_to_cart":
        params.setdefault("source_id", 0)
        key = _key(params)
        if key is None:
            raise CartError("invalid_argument")
        line = _line_id(account, cart["cart_type"], key)
    elif line not in rows:
        raise CartError("item_not_found")
    if action == "remove_from_cart":
        # The storefront replaces minus with the remove button at one unit.
        return [(line, "decrement")] * (rows[line]["quantity"] - 1) + [(line, "remove")]

    target = params.get("quantity")
    if type(target) is not int or not 1 <= target <= 99:
        raise CartError("invalid_argument")
    if line not in rows:
        return [(line, "add")] + [(line, "increment")] * (target - 1)
    if not rows[line]["available"]:
        raise CartError("item_unavailable")
    delta = target - rows[line]["quantity"]
    if action == "add_to_cart" and delta < 0:
        return []
    return [(line, "increment" if delta > 0 else "decrement")] * abs(delta)


def _differences(before: dict, after: dict, line: str, op: str) -> list[dict]:
    """Compare every row. The site can recalculate money after each click."""
    def states(cart):
        return {r["line_id"]: {k: r[k] for k in _STATE} for r in cart["items"]}

    expected = states(before)
    actual = states(after)
    if op == "remove":
        del expected[line]
    elif op == "add":
        # The site sets the initial checkbox state for a new line.
        expected[line] = {"quantity": 1, "available": True,
                          "selected": actual.get(line, {}).get("selected")}
    elif op == "select":
        expected[line]["selected"] = not expected[line]["selected"]
    else:
        expected[line]["quantity"] += 1 if op == "increment" else -1
    return [{"line_id": key, "expected": expected.get(key), "actual": actual.get(key)}
            for key in {**expected, **actual} if expected.get(key) != actual.get(key)]


def _write(ui, account: str, action: str, params: dict) -> dict:
    if action in ("add_to_cart", "select_cart_items"):
        kind = params.get("cart_type")
    elif action in ("set_cart_quantity", "remove_from_cart"):
        kind = params.get("line_id", "").partition(".")[0]
    else:
        raise CartError("invalid_argument")
    if kind not in _KINDS:
        raise CartError("invalid_argument")
    cart = _read(ui, account, kind)
    if params.get("revision") != cart["revision"]:
        # Totals can settle after the rows. Recheck before any action, never
        # substitute a newer revision or proceed if the lines changed.
        check_deadline(getattr(ui, "deadline", None))
        verified = _read(ui, account, kind)
        if params.get("revision") != verified["revision"] or cart["items"] != verified["items"]:
            raise CartError("revision_conflict")
        cart = verified
    steps = _plan(account, cart, action, params)
    result = {"status": "unchanged", "cart": cart}
    if action == "select_cart_items":
        errors = {line: op for line, op in steps if op not in ("select", "unchanged")}
        result["results"] = [{"line_id": line, "status": errors.get(line, "skipped")} for line, _ in steps]
        if errors:
            return result | {"status": next(iter(errors.values()))}

    for index, (line, op) in enumerate(steps):
        progress = result["results"][index] if "results" in result else {}
        if op == "unchanged":
            progress["status"] = "unchanged"
            continue
        if op == "add":
            row = {k: params[k] for k in _KEY} | {"quantity": 1, "selected": False}
        else:
            row = next(r for r in cart["items"] if r["line_id"] == line)
        try:
            check_deadline(getattr(ui, "deadline", None))
            ui.act(kind, op, row.copy())
        except CartError as exc:
            progress["status"] = exc.code
            if exc.code in ("account_changed", "logged_out", "challenge", "unknown", "revision_conflict"):
                del result["cart"]
            if result["status"] == "updated":
                return result | {"status": "partial", "reason": exc.code}
            if exc.code == "rate_limited" and exc.rate_limit_source:
                result["rate_limit_source"] = exc.rate_limit_source
            return result | {"status": exc.code}
        except Exception:
            # The click may have succeeded. Only the readback can confirm it.
            pass

        progress["status"] = "outcome_unknown"
        try:
            after = _read(ui, account, kind)
            if op == "select" and after["revision"] == cart["revision"]:
                # Selection persistence can lag the first readback. Confirm
                # once more with a fresh identity, never repeat the click.
                check_deadline(getattr(ui, "deadline", None))
                after = _read(ui, account, kind)
        except Exception as exc:
            del result["cart"]
            return result | {"status": "outcome_unknown", "next": "get_cart",
                             "reason": exc.code if isinstance(exc, CartError) else "unknown"}
        result["cart"] = after
        if after["revision"] == cart["revision"] or any(not r["writable"] for r in after["items"]):
            return result | {"status": "outcome_unknown", "next": "get_cart"}
        differences = _differences(cart, after, line, op)
        progress["status"] = "mismatch" if any(d["line_id"] == line for d in differences) else "updated"
        if differences:
            return result | {"status": "partial", "differences": differences}
        result["status"] = "updated"
        cart = after
    return result


def execute(ui, action: str, **params) -> dict:
    try:
        check_deadline(getattr(ui, "deadline", None))
        account = _identity(ui)
        if action == "get_cart":
            result = {"status": "ok"}
            for kind in _KINDS:
                try:
                    # Both reads run under one exclusive profile lock. Hold
                    # the snapshots until the final account check succeeds.
                    result[kind] = snapshot(account, kind, ui.read(kind))
                except CartError as exc:
                    if exc.code not in ("cart_unavailable", "interface_changed"):
                        raise
                    result[kind] = {"status": exc.code, "cart_type": kind}
                except Exception:
                    result[kind] = {"status": "unknown", "cart_type": kind}
            if _identity(ui) != account:
                raise CartError("account_changed")
            return result
        return _write(ui, account, action, params)
    except CartError as exc:
        return {"status": exc.code}
    except Exception:
        return {"status": "unknown"}
