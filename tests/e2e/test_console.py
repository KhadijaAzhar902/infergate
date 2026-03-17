"""Real-browser checks of the InferGate console (headless Chromium via Playwright)."""

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import ADMIN

pytestmark = pytest.mark.e2e


def connect(page, server, key=ADMIN):
    page.goto(server)
    page.get_by_test_id("admin-key").fill(key)
    page.get_by_test_id("connect").click()


def chaos(page, server, headers, provider, rate, latency=0):
    r = page.request.post(
        f"{server}/admin/providers/{provider}/chaos",
        data={"failure_rate": rate, "latency_ms": latency},
        headers=headers,
    )
    assert r.ok


def reset_chaos(page, server, headers):
    for name, lat in (("mock-fast", 40), ("mock-slow", 220), ("mock-budget", 120)):
        chaos(page, server, headers, name, 0, lat)


def test_admin_key_gate(page, server):
    page.goto(server)
    expect(page.get_by_text("Enter your admin key")).to_be_visible()
    connect(page, server, key="wrong-key")
    expect(page.get_by_test_id("conn-state")).to_have_text("Invalid admin key")
    page.get_by_test_id("admin-key").fill(ADMIN)
    page.get_by_test_id("connect").click()
    expect(page.get_by_test_id("conn-state")).to_have_text("Connected")
    assert page.problems == []


def test_simulated_traffic_populates_dashboard(page, server, admin_headers):
    reset_chaos(page, server, admin_headers)
    connect(page, server)
    page.get_by_test_id("simulate").click()
    expect(page.locator("#toast")).to_contain_text("Sent 20 requests: 20 ok", timeout=30000)
    expect(page.get_by_test_id("traffic-chart")).to_be_visible()
    assert page.locator("[data-testid=traffic-chart] rect").count() > 0
    expect(page.get_by_test_id("models-table")).to_contain_text("smart")
    expect(page.get_by_test_id("provider-mock-fast")).to_be_visible()
    page.get_by_test_id("window").select_option("1440")
    expect(page.get_by_test_id("models-table")).to_be_visible()
    assert page.problems == []


def test_playground_non_streaming_and_streaming(page, server, admin_headers):
    reset_chaos(page, server, admin_headers)
    connect(page, server)
    page.get_by_test_id("nav-playground").click()
    page.get_by_test_id("pg-prompt").fill("ping the gateway")
    page.get_by_test_id("pg-model").select_option("cheap")
    page.get_by_test_id("pg-send").click()
    expect(page.get_by_test_id("pg-output")).to_contain_text("ping the gateway")
    expect(page.get_by_test_id("pg-meta")).to_contain_text("provider mock-budget")
    page.get_by_test_id("pg-stream").check()
    page.get_by_test_id("pg-send").click()
    expect(page.get_by_test_id("pg-meta")).to_contain_text("streamed")
    expect(page.get_by_test_id("pg-output")).to_contain_text("ping the gateway")
    page.get_by_test_id("pg-temp").select_option("0")
    page.get_by_test_id("pg-stream").uncheck()
    page.get_by_test_id("pg-send").click()
    expect(page.get_by_test_id("pg-meta")).to_contain_text("cache miss")
    page.get_by_test_id("pg-send").click()
    expect(page.get_by_test_id("pg-meta")).to_contain_text("cache hit")
    assert page.problems == []


def test_chaos_causes_failover_and_opens_the_circuit(page, server, admin_headers):
    reset_chaos(page, server, admin_headers)
    connect(page, server)
    page.get_by_test_id("nav-providers").click()
    card = page.get_by_test_id("provider-mock-fast")
    card.get_by_test_id("chaos-rate-mock-fast").fill("100")
    card.get_by_test_id("chaos-apply-mock-fast").click()
    expect(page.locator("#toast")).to_contain_text("mock-fast: 100% failures")
    page.get_by_test_id("nav-playground").click()
    page.get_by_test_id("pg-model").select_option("smart")
    for i in range(4):
        page.get_by_test_id("pg-prompt").fill(f"failover probe {i}")
        page.get_by_test_id("pg-send").click()
        expect(page.get_by_test_id("pg-output")).to_contain_text(f"failover probe {i}")
    expect(page.get_by_test_id("pg-meta")).to_contain_text("provider mock-slow")
    page.get_by_test_id("nav-providers").click()
    expect(page.get_by_test_id("provider-mock-fast")).to_contain_text("open")
    page.get_by_test_id("nav-routes").click()
    expect(page.get_by_test_id("route-smart")).to_contain_text("open")
    reset_chaos(page, server, admin_headers)
    assert page.problems == []


def test_request_log_filters_and_errors(page, server, admin_headers):
    reset_chaos(page, server, admin_headers)
    for p in ("mock-fast", "mock-slow"):
        chaos(page, server, admin_headers, p, 1.0)
    connect(page, server)
    page.get_by_test_id("nav-playground").click()
    page.get_by_test_id("pg-model").select_option("smart")
    page.get_by_test_id("pg-prompt").fill("this must fail")
    page.get_by_test_id("pg-send").click()
    expect(page.get_by_test_id("pg-output")).to_contain_text("Error:")
    reset_chaos(page, server, admin_headers)
    page.get_by_test_id("nav-requests").click()
    page.get_by_test_id("filter-status").select_option("error")
    expect(page.get_by_test_id("requests-table")).to_contain_text("502")
    rows = page.locator("[data-testid=requests-table] tbody tr")
    assert all("502" in t or "5" in t for t in rows.locator("td:nth-child(3)").all_inner_texts())
    page.get_by_test_id("filter-status").select_option("ok")
    expect(page.get_by_test_id("requests-table")).not_to_contain_text("all providers failed")
    assert page.problems == []


def test_api_key_lifecycle(page, server):
    connect(page, server)
    page.get_by_test_id("nav-keys").click()
    page.get_by_test_id("key-name").fill("browser-test")
    page.get_by_test_id("key-rpm").fill("5")
    page.get_by_test_id("key-models").select_option("cheap")
    page.get_by_test_id("key-create").click()
    secret = page.get_by_test_id("secret").inner_text()
    assert secret.startswith("ig_")
    expect(page.get_by_test_id("keys-table")).to_contain_text("browser-test")
    assert secret not in page.get_by_test_id("keys-table").inner_text()
    hdr = {"Authorization": f"Bearer {secret}", "Content-Type": "application/json"}
    ok = page.request.post(
        f"{server}/v1/chat/completions",
        data={"model": "cheap", "messages": [{"role": "user", "content": "hi"}]},
        headers=hdr,
    )
    assert ok.ok
    scoped = page.request.post(
        f"{server}/v1/chat/completions",
        data={"model": "smart", "messages": [{"role": "user", "content": "hi"}]},
        headers=hdr,
    )
    assert scoped.status == 403
    page.on("dialog", lambda d: d.accept())
    row = page.locator("[data-testid=keys-table] tbody tr", has_text="browser-test")
    row.get_by_role("button", name="Revoke").click()
    expect(row).to_contain_text("revoked")
    gone = page.request.post(
        f"{server}/v1/chat/completions",
        data={"model": "cheap", "messages": [{"role": "user", "content": "hi"}]},
        headers=hdr,
    )
    assert gone.status == 401
    assert page.problems == []


def test_hostile_content_is_inert(page, server, admin_headers):
    reset_chaos(page, server, admin_headers)
    connect(page, server)
    page.get_by_test_id("nav-playground").click()
    payload = "<img src=x onerror=window.__pwned=1><script>window.__pwned=1</script>"
    page.get_by_test_id("pg-prompt").fill(payload)
    page.get_by_test_id("pg-send").click()
    expect(page.get_by_test_id("pg-output")).to_contain_text("<img src=x onerror")
    page.get_by_test_id("nav-requests").click()
    page.wait_for_timeout(300)
    assert page.evaluate("window.__pwned") is None
    assert page.locator("[data-testid=pg-output] img, #view script").count() == 0
    assert page.problems == []


def test_mobile_layout(browser, server):
    ctx = browser.new_context(viewport={"width": 390, "height": 800})
    pg = ctx.new_page()
    pg.goto(server)
    expect(pg.get_by_text("Enter your admin key")).to_be_visible()
    assert pg.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
    pg.locator("#menu").click()
    expect(pg.get_by_test_id("admin-key")).to_be_in_viewport()
    ctx.close()
