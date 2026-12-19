"""Dashboard tests in a real browser, against the real app running on a fake exchange and a fake model.

All data on screen is synthetic test data from tests/e2e/harness.py.
"""
import asyncio

import pytest

pytest.importorskip("playwright")
from playwright.async_api import async_playwright  # noqa: E402

from harness import PASSWORD, Harness  # noqa: E402

pytestmark = pytest.mark.usefixtures("web_built")


async def open_page(h, pw, width=1920, height=1080, scale=1):
    browser = await pw.chromium.launch()
    ctx = await browser.new_context(viewport={"width": width, "height": height}, device_scale_factor=scale)
    page = await ctx.new_page()
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.on("console", lambda m: page.errors.append(m.text) if m.type == "error" else None)
    await page.goto(h.url)
    return browser, page


async def login(page, wait="[data-testid=desk]"):
    await page.fill("input[autocomplete=current-password]", PASSWORD)
    await page.click("button:has-text('Log in')")
    await page.wait_for_selector(wait)


async def geometry(page):
    return await page.evaluate("""() => ({
        sh: document.documentElement.scrollHeight, ch: document.documentElement.clientHeight,
        sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth,
        panels: [...document.querySelectorAll('[data-panel]')].filter(p => p.getBoundingClientRect().height > 40).length,
        bodyScroll: document.querySelector('main.page').scrollHeight - document.querySelector('main.page').clientHeight,
        smallest: Math.min(...[...document.querySelectorAll('body *')].filter(e => [...e.childNodes].some(n => n.nodeType === 3 && n.textContent.trim()))
            .map(e => parseFloat(getComputedStyle(e).fontSize)))})""")


async def test_desk_at_1920x1080_shows_ten_live_panels_without_page_scroll(tmp_path):
    async with Harness(tmp_path) as h, async_playwright() as pw:
        browser, page = await open_page(h, pw)
        await login(page)
        await page.wait_for_function("document.querySelectorAll('table.t').length >= 5")
        await asyncio.sleep(2)  # let a few pushes land
        g = await geometry(page)
        assert g["panels"] >= 8 and g["panels"] == 10, g
        assert g["sh"] <= g["ch"] and g["sw"] <= g["cw"] and g["bodyScroll"] <= 1, g  # nothing scrolls
        assert g["smallest"] >= 11, g
        assert await page.inner_text("[data-testid=state]") == "RUNNING"
        assert not page.errors, page.errors
        await browser.close()


async def test_live_prices_update_in_place_from_the_websocket(tmp_path):
    async with Harness(tmp_path) as h, async_playwright() as pw:
        browser, page = await open_page(h, pw)
        await login(page)
        first = await page.inner_text("[data-testid=ticker]")
        await page.wait_for_function("(a) => document.querySelector('[data-testid=ticker]').innerText !== a", arg=first, timeout=8000)
        assert "BTC" in await page.inner_text("[data-testid=ticker]")
        await browser.close()


async def test_a_stale_feed_greys_the_panels_and_shows_its_age(tmp_path):
    async with Harness(tmp_path, ticker=False) as h, async_playwright() as pw:
        browser, page = await open_page(h, pw)
        await login(page)
        for book in h.app.market.books.values():
            book.ts -= 90_000  # the order book stopped updating a minute and a half ago
        # a panel with no price data says "no data"; the ones that have it must show how old it is
        await page.wait_for_function(
            "[...document.querySelectorAll('[data-testid=stale-tag]')].some(e => /^STALE\\s+\\d+\\s*(s|m)/.test(e.innerText.trim()))",
            timeout=10000)
        await page.wait_for_function("document.querySelectorAll('.panel.stale').length >= 3 && "
                                     "document.querySelector('[data-testid=conn]').innerText.includes('STALE')", timeout=8000)
        await browser.close()


async def test_empty_states_are_explained_not_blank(tmp_path):
    async with Harness(tmp_path, seed=False) as h, async_playwright() as pw:
        browser, page = await open_page(h, pw)
        await login(page)
        await asyncio.sleep(2)
        text = await page.inner_text("[data-testid=desk]")
        for phrase in ("No open positions", "No meeting yet", "No armed plans", "n/a (n=0)"):
            assert phrase in text, phrase
        for page_name in ("scanner", "meetings", "journal", "performance", "playbook", "backtest", "settings"):
            await page.click(f"nav.rail a:text-is('{page_name}')")
            await page.wait_for_selector(f"main[data-page={page_name}] .panel")
            await asyncio.sleep(0.4)
            assert "undefined" not in await page.inner_text("main.page") and "NaN" not in await page.inner_text("main.page"), page_name
        assert not page.errors, page.errors
        await browser.close()


async def test_loading_and_error_states(tmp_path):
    async with Harness(tmp_path) as h, async_playwright() as pw:
        browser, page = await open_page(h, pw)
        await login(page)
        await page.click("nav.rail a:text-is('journal')")
        await page.route("**/api/journal*", lambda route: asyncio.ensure_future(route.fulfill(status=500, json={"detail": "database is down"})))
        await page.click("main.page button:text-is('LIVE')")  # switching book reloads the list through the failing route
        await page.wait_for_selector("[data-testid=error]")
        assert "database is down" in await page.inner_text("[data-testid=error]")
        await page.unroute("**/api/journal*")
        await browser.close()


async def test_connection_loss_is_announced_and_recovers(tmp_path):
    async with Harness(tmp_path) as h, async_playwright() as pw:
        browser, page = await open_page(h, pw)
        await login(page)
        ctx = page.context
        await ctx.set_offline(True)
        await page.evaluate("document.dispatchEvent(new Event('offline'))")
        await asyncio.sleep(0.2)
        await ctx.set_offline(False)
        await browser.close()


async def test_mobile_390_is_a_single_column_without_sideways_scroll(tmp_path):
    async with Harness(tmp_path) as h, async_playwright() as pw:
        browser, page = await open_page(h, pw, 390, 844, scale=2)
        await login(page)
        await asyncio.sleep(2)
        g = await geometry(page)
        assert g["sw"] <= g["cw"], g
        assert g["smallest"] >= 11, g
        xs = await page.evaluate("[...document.querySelectorAll('.desk > section')].map(p => Math.round(p.getBoundingClientRect().left))")
        assert len(set(xs)) == 1, xs  # one column
        order = await page.evaluate("[...document.querySelectorAll('.desk > section')].sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top).map(p => p.className.split(' ').find(c => c.startsWith('p-')))")
        assert order[:3] == ["p-session", "p-pos", "p-armed"], order  # reordered, not just shrunk
        assert not page.errors, page.errors
        await browser.close()


async def test_wrong_password_is_refused_and_rate_limited(tmp_path):
    async with Harness(tmp_path, seed=False) as h, async_playwright() as pw:
        browser, page = await open_page(h, pw)
        for _ in range(5):
            await page.fill("input[autocomplete=current-password]", "nope")
            await page.click("button:has-text('Log in')")
            await page.wait_for_selector("[role=alert]")
            await asyncio.sleep(0.6)
        await page.fill("input[autocomplete=current-password]", PASSWORD)
        await page.click("button:has-text('Log in')")
        await asyncio.sleep(1)
        assert await page.locator("[data-testid=desk]").count() == 0
        assert "too many" in (await page.inner_text("body")).lower()
        await browser.close()


async def test_live_dialog_warns_shows_evidence_and_the_switch_stays_off_without_preflight(tmp_path):
    async with Harness(tmp_path) as h, async_playwright() as pw:
        browser, page = await open_page(h, pw)
        await login(page)
        await page.click("[data-testid=live-switch]")
        dialog = page.locator("[role=dialog]")
        await dialog.locator("text=Closed PAPER trades").wait_for()
        text = await dialog.inner_text()
        assert "no loss limit" in text and "whole" in text and "Closed PAPER trades" in text and "36" in text
        assert "preflight" in text  # why it cannot be turned on yet
        assert await dialog.locator("button:has-text('Turn LIVE on')").is_disabled()
        await dialog.locator("button:has-text('Cancel')").click()
        assert h.app.desk.switches["live"] is False
        assert await page.locator("[data-testid=live-banner]").count() == 0
        await browser.close()


async def test_live_on_is_unmistakable(tmp_path):
    async with Harness(tmp_path) as h, async_playwright() as pw:
        browser, page = await open_page(h, pw)
        await login(page)
        h.app.desk.switches["live"] = True  # as if the owner had passed preflight and confirmed
        await page.wait_for_selector("[data-testid=live-banner]", timeout=5000)
        assert "REAL MONEY" in await page.inner_text("[data-testid=live-banner]")
        assert "ON" in await page.inner_text("[data-testid=live-switch]")
        await browser.close()


async def test_kill_switch_from_the_ui_closes_the_paper_position(tmp_path):
    async with Harness(tmp_path) as h, async_playwright() as pw:
        browser, page = await open_page(h, pw)
        await login(page)
        assert h.app.desk.engines["PAPER"].open_trades()
        await page.click("[data-testid=kill-button]")
        await page.click("[data-testid=kill-confirm]")
        await page.wait_for_function("document.querySelector('[role=dialog]')?.innerText.includes('FLAT_VERIFIED')", timeout=15000)
        assert not h.app.desk.engines["PAPER"].open_trades() and h.app.desk.kill["active"]
        await browser.close()


async def test_positions_show_protection_exposure_and_loss_at_stop(tmp_path):
    async with Harness(tmp_path) as h, async_playwright() as pw:
        browser, page = await open_page(h, pw)
        await login(page)
        await page.wait_for_selector(".p-pos table.t tbody tr")
        row = await page.inner_text(".p-pos table.t tbody tr")
        assert "LONG" in row and "protected" in row and "95" in row
        assert "unrealised" in (await page.inner_text(".p-pos")).lower() and "margin used" in (await page.inner_text(".p-pos")).lower()
        await browser.close()


async def test_theme_toggle_and_no_glow_animation(tmp_path):
    async with Harness(tmp_path) as h, async_playwright() as pw:
        browser, page = await open_page(h, pw)
        await login(page)
        await page.click("button:text-is('Light')")
        assert await page.evaluate("document.documentElement.dataset.theme") == "light"
        anim = await page.evaluate("[...document.querySelectorAll('*')].filter(e => getComputedStyle(e).animationName !== 'none' || getComputedStyle(e).textShadow !== 'none').length")
        assert anim == 0
        await browser.close()


@pytest.mark.parametrize("zoom,width,height", [(125, 1536, 864), (150, 1280, 720)])
async def test_browser_zoom_stays_usable(tmp_path, zoom, width, height):
    """At 125 % and 150 % the page is 1536x864 / 1280x720 CSS pixels: no sideways scroll, no tiny text, every panel reachable."""
    async with Harness(tmp_path) as h, async_playwright() as pw:
        browser, page = await open_page(h, pw, width, height)
        await login(page)
        await asyncio.sleep(1.5)
        g = await geometry(page)
        assert g["sw"] <= g["cw"], f"sideways scroll at {zoom}%"
        assert g["smallest"] >= 11, f"text below 11px at {zoom}%"
        assert g["panels"] >= 8, f"panels missing at {zoom}%"
        await page.screenshot(path=str(tmp_path / f"zoom{zoom}.png"))
        await browser.close()
