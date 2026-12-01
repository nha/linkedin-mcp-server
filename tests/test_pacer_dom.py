"""The pacer's listeners against a real browser: what it hears is the claim.

Every address is served here (``page.route``), so nothing reaches LinkedIn.
Skipped when chromium is not installed.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from patchright.async_api import async_playwright

from linkedin_mcp_server.core import gate, pacer

pytestmark = [
    pytest.mark.browser_dom,
    pytest.mark.xdist_group("browser_runtime"),
]

FEED = "https://www.linkedin.com/feed/"


@pytest.fixture
async def watched():
    """A watched page on a served ``/feed/``, in an isolated world as shipped."""
    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch(channel="chromium", headless=True)
        except Exception as exc:  # browser binary missing
            pytest.skip(f"chromium unavailable: {exc}")
        try:
            context = await browser.new_context()
            pacer.watch(context)

            async def serve(route: Any) -> None:
                status = 429 if "limited" in route.request.url else 200
                await route.fulfill(
                    status=status,
                    content_type="text/html",
                    body="<main>feed</main>",
                )

            await context.route("**/*", serve)
            page = await context.new_page()
            await page.goto(FEED)
            yield page
        finally:
            await browser.close()


async def _until(condition: Any) -> None:
    for _ in range(100):
        if condition():
            break
        await asyncio.sleep(0.05)
    await asyncio.gather(*gate._reports)
    assert condition()


@pytest.fixture
def hold_file(isolate_profile_dir: Path) -> Path:
    return isolate_profile_dir.resolve().parent / pacer.HOLD_FILE


async def test_an_ordinary_page_holds_nothing(watched, hold_file):
    await watched.evaluate("() => history.pushState({}, '', '/in/someone/')")
    await asyncio.sleep(0.3)

    assert pacer.refusal() is None and not hold_file.exists()


@pytest.mark.parametrize(
    "script",
    [
        "() => history.pushState({}, '', '/checkpoint/challenge/x')",
        "() => fetch('/checkpoint/challenge/x').then(() => 1)",
        "() => { location.href = '/authwall' }",
        "() => { const f = document.createElement('iframe');"
        " f.src = '/checkpoint/challengeIframe/x'; document.body.append(f) }",
    ],
    ids=["route change", "in-page fetch", "redirect", "challenge frame"],
)
async def test_a_check_seen_anywhere_holds(watched, hold_file, script):
    await watched.evaluate(script)

    await _until(hold_file.exists)


async def test_a_429_on_an_in_page_fetch_cools_down(watched, hold_file):
    await watched.evaluate("() => fetch('/voyager/limited').then(() => 1)")

    await _until(lambda: pacer.refusal() is not None)
    assert not hold_file.exists()
