"""One owner thread for the dedicated AliExpress.ru Chrome profile."""
from __future__ import annotations

import os
from concurrent.futures import Future, TimeoutError
from contextlib import contextmanager
from queue import Empty, Queue
from threading import Lock, Thread
from time import monotonic

from .identity import ACCOUNT, begin_login, login_complete, logout, state_dir, status

_INTERVAL = 0.5
_CART_WRITES = {"add_to_cart", "set_cart_quantity", "remove_from_cart", "select_cart_items"}
# Leave the rest of the 180 s MCP window for readback, Chrome cleanup and reply.
_WRITE_WINDOW = 90
_REPLY_WINDOW = 165


class _Busy(Exception):
    pass


@contextmanager
def _locked_profile():
    import fcntl

    parent = state_dir()
    parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    if parent.is_symlink() or parent.stat().st_uid != os.getuid():
        raise PermissionError
    path = parent / "chrome"
    path.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if os.fstat(fd).st_uid != os.getuid():
            raise PermissionError
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise _Busy from None
        os.fchmod(fd, 0o700)
        yield path
    finally:
        os.close(fd)


@contextmanager
def _browser(path, headless):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        context = pw.chromium.launch_persistent_context(
            # Keep the same Chrome mode as manual login. On Linux the Ozone
            # backend renders offscreen without a desktop or a second profile.
            path, channel="chrome", headless=False, locale="ru-RU",
            args=["--ozone-platform=headless"] if headless else [],
            accept_downloads=False,
        )
        try:
            yield context.pages[0] if context.pages else context.new_page()
        finally:
            context.close()


class Profile:
    def __init__(self):
        self._mutex = Lock()
        self._queue = Queue()
        self._worker = None
        self._closed = False

    def run(self, action: str, **kwargs) -> dict:
        deadline = monotonic() + _WRITE_WINDOW if action in _CART_WRITES else None
        result = Future()
        with self._mutex:
            if self._closed:
                return {"status": "unknown"}
            if self._worker is None:
                self._worker = Thread(target=self._serve, daemon=True)
                self._worker.start()
            self._queue.put((action, kwargs, result, deadline))
        try:
            return result.result(timeout=_REPLY_WINDOW if deadline is not None else None)
        except TimeoutError:
            return {"status": "outcome_unknown", "next": "get_cart"}

    def close(self) -> None:
        with self._mutex:
            if not self._closed:
                self._closed = True
                self._queue.put(None)
        if self._worker:
            self._worker.join()

    def _serve(self):
        while request := self._queue.get():
            action, kwargs, result, deadline = request
            if deadline is not None and monotonic() >= deadline:
                result.set_result({"status": "deadline_exceeded"})
                continue
            reply = {"status": "unknown"}
            try:
                with _locked_profile() as path, _browser(path, headless=action != "login") as page:
                    if action == "login":
                        self._login(page, result)
                        continue
                    if action == "auth_status":
                        reply = {"status": status(page)}
                    elif action == "logout":
                        reply = {"status": logout(page)}
                    else:
                        from .cart import execute
                        from .storefront import Storefront

                        reply = execute(Storefront(page, deadline=deadline), action, **kwargs)
            except _Busy:
                reply = {"status": "profile_busy"}
            except Exception:
                # Never expose browser diagnostics. Cleanup failures must not
                # replace a confirmed cart result and prompt a second mutation.
                pass
            if not result.done():
                result.set_result(reply)

    def _login(self, page, result):
        begin_login()
        if page.url != "about:blank":
            page = page.context.new_page()
        # Schedule the fixed destination on a blank tab. Waiting for the first
        # response here would block the owner thread during a network outage.
        page.evaluate("url => setTimeout(() => location.replace(url), 0)", ACCOUNT)
        deadline = monotonic() + 600
        result.set_result({"status": "login_pending"})
        while monotonic() < deadline:
            # Pump Playwright events even while the user is at an external login.
            page.wait_for_timeout(1)
            if page.is_closed() or login_complete(page):
                return
            try:
                request = self._queue.get(timeout=_INTERVAL)
            except Empty:
                continue
            if request is None:
                self._queue.put(None)
                return
            request[2].set_result({"status": "login_pending"})
