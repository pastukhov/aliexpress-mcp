"""Navigation for fixed, read-only account and cart pages."""
from __future__ import annotations

import re

from playwright.sync_api import Error, Page, Response, TimeoutError

_TRANSIENT = re.compile(
    r"net::ERR_(?:NETWORK_CHANGED|CONNECTION_RESET|CONNECTION_CLOSED|EMPTY_RESPONSE|TIMED_OUT)\b"
)


def read_once(page: Page, url: str) -> Response | None:
    """Return None only for a transient failure eligible for a fresh-tab retry."""
    previous = page.url
    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=10_000)
    except Error as exc:
        if page.url not in (previous, url, "chrome-error://chromewebdata/"):
            raise
        if isinstance(exc, TimeoutError) or _TRANSIENT.search(exc.message):
            return None
        raise
    if response is None:
        raise Error("Missing navigation response")
    if page.url == url and response.status in (502, 503, 504):
        return None
    return response
