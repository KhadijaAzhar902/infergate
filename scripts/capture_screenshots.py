"""Capture console screenshots from the real running gateway (needs the e2e extra)."""

import socket
import tempfile
import threading
import time
from pathlib import Path

import uvicorn
from playwright.sync_api import expect, sync_playwright

from infergate.app import create_app
from infergate.config import Env, load_config

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "screenshots"
ADMIN = "screenshot-admin-key"


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp())
    cfg = load_config(ROOT / "infergate.example.toml")
    cfg.gateway.retry_backoff_ms = 0
    env = Env(database_url=f"sqlite:///{tmp / 's.db'}", admin_key=ADMIN, _env_file=None)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(create_app(cfg, env), port=port, log_level="warning"))
    threading.Thread(target=srv.run, daemon=True).start()
    while not srv.started:
        time.sleep(0.05)
    base = f"http://127.0.0.1:{port}"
    hdr = {"X-Admin-Key": ADMIN}

    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.goto(base)
        page.screenshot(path=OUT / "00-locked.png")
        page.get_by_test_id("admin-key").fill(ADMIN)
        page.get_by_test_id("connect").click()
        page.get_by_test_id("simulate").click()
        expect(page.locator("#toast")).to_contain_text("Sent 20 requests", timeout=30000)
        # degrade the primary provider so failovers, errors and an open circuit appear
        page.request.post(
            f"{base}/admin/providers/mock-fast/chaos",
            data={"failure_rate": 0.7, "latency_ms": 60},
            headers=hdr,
        )
        for _ in range(2):
            page.get_by_test_id("simulate").click()
            expect(page.locator("#toast")).to_contain_text("Sent 20 requests", timeout=30000)
            page.wait_for_timeout(1200)
        page.request.post(
            f"{base}/admin/providers/mock-fast/chaos",
            data={"failure_rate": 1.0, "latency_ms": 60},
            headers=hdr,
        )
        page.get_by_test_id("simulate").click()
        expect(page.locator("#toast")).to_contain_text("Sent 20 requests", timeout=30000)
        page.evaluate("document.querySelector('#toast').hidden = true")
        page.wait_for_timeout(300)
        page.screenshot(path=OUT / "01-overview.png", full_page=True)
        for view, name in (
            ("providers", "02-providers"),
            ("routes", "03-routes"),
            ("requests", "04-requests"),
            ("keys", "06-keys"),
        ):
            page.get_by_test_id(f"nav-{view}").click()
            page.wait_for_timeout(500)
            page.screenshot(path=OUT / f"{name}.png", full_page=True)
        page.get_by_test_id("nav-playground").click()
        page.get_by_test_id("pg-model").select_option("smart")
        page.get_by_test_id("pg-prompt").fill(
            "Email me at jane@example.com. Why use a multi-LLM gateway?"
        )
        page.get_by_test_id("pg-stream").check()
        page.get_by_test_id("pg-send").click()
        expect(page.get_by_test_id("pg-meta")).to_contain_text("streamed")
        page.screenshot(path=OUT / "05-playground.png", full_page=True)
        mobile = browser.new_page(viewport={"width": 390, "height": 844})
        mobile.goto(base)
        mobile.get_by_test_id("admin-key").fill(ADMIN)
        mobile.evaluate("document.querySelector('#side').classList.add('open')")
        mobile.get_by_test_id("connect").click()
        mobile.evaluate("document.querySelector('#side').classList.remove('open')")
        mobile.wait_for_timeout(600)
        mobile.screenshot(path=OUT / "07-mobile.png")
        browser.close()
    srv.should_exit = True


if __name__ == "__main__":
    main()
