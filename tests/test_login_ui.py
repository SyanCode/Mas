"""The sign-in page in a real browser: recovery codes can be typed, and "next" never leaves the site.

Skipped unless the dashboard is built (``cd web && npm run build``) and Playwright + Chromium are there.
"""

from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import pyotp
import pytest
import server
import uvicorn

from mas import auth, browser_audit
from mas.api import create_app
from mas.config import Config
from mas.db import Database
from mas.host import FixtureHost

OUT = Path(__file__).resolve().parent.parent / "web" / "out"
pytestmark = pytest.mark.skipif(not (OUT / "login" / "index.html").is_file() or browser_audit.find_chromium() is None,
                                reason="needs the built dashboard and Chromium")
PASSWORD = "correct horse battery"


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    from playwright.sync_api import sync_playwright
    tmp = tmp_path_factory.mktemp("login")
    db = Database(tmp / "mas.db")
    uid = db.create_user("admin", auth.hash_password(PASSWORD))
    db.update_user(uid, totp_secret=auth.new_totp_secret())
    codes = auth.store_recovery_codes(db, uid)
    app = create_app(FixtureHost(server.build(tmp / "srv")), Config(cookie_secure=False), db, background=False,
                     web_dir=OUT)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server_ = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server_.run, daemon=True).start()
    for _ in range(100):
        if server_.started:
            break
        time.sleep(0.1)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=browser_audit.find_chromium(), args=["--no-sandbox"])
        yield browser, f"http://127.0.0.1:{port}", db, codes
        browser.close()
    server_.should_exit = True


def sign_in(browser, base, next_value, code):
    ctx = browser.new_context(locale="en-US")
    ctx.add_init_script("localStorage.setItem('mas-lang', 'en')")
    page = ctx.new_page()
    page.goto(f"{base}/login/?next={next_value}")
    page.get_by_placeholder("Username").fill("admin")
    page.get_by_placeholder("Password").fill(PASSWORD)
    page.keyboard.press("Enter")
    field = page.locator("input[autocomplete='one-time-code']")
    field.wait_for()
    field.fill(code)
    typed = field.input_value()
    page.keyboard.press("Enter")
    return ctx, page, typed


@pytest.mark.parametrize("next_value", ["/%5Cevil.example/", "/%09/evil.example/", "//evil.example/",
                                        "https://evil.example/"])
def test_signing_in_never_leads_to_another_site(live, next_value):
    browser, base, db, codes = live
    code = codes.pop()  # one recovery code per sign-in: each works once
    ctx, page, typed = sign_in(browser, base, next_value, code)
    assert typed == code  # the letters and the dash of a recovery code are kept
    page.wait_for_url(lambda url: "/login" not in url, timeout=15000)
    assert page.url.startswith(base + "/"), page.url
    ctx.close()


def test_a_path_of_the_site_is_kept(live):
    browser, base, db, codes = live
    secret = db.get_user("admin")["totp_secret"]
    ctx, page, typed = sign_in(browser, base, "/settings/%3Ftab%3Dx", pyotp.TOTP(secret).now())
    page.wait_for_url(lambda url: "/login" not in url, timeout=15000)
    assert page.url.startswith(base + "/settings"), page.url
    ctx.close()
