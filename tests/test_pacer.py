"""The pacer: one action at a time, spaced, and nothing after a security check.

No browser, no LinkedIn, no gate: targets are stand-ins, and the hold, cooldown
and lock files sit under the test's own profile root. The second processes are
real ones, started on that same root.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from linkedin_mcp_server.bootstrap import invalidate_auth_and_trigger_relogin
from linkedin_mcp_server.core import gate, pacer
from linkedin_mcp_server.core.auth import wait_for_manual_login
from linkedin_mcp_server.core.exceptions import (
    AuthenticationError,
    ElementNotFoundError,
    HeldError,
    RateLimitError,
)
from linkedin_mcp_server.error_handler import raise_tool_error
from linkedin_mcp_server.scraping.conversations import ConversationReader
from linkedin_mcp_server.scraping.session import ScrapingSession
from linkedin_mcp_server.sequential_tool_middleware import (
    SequentialToolExecutionMiddleware,
)
from linkedin_mcp_server.session_state import clear_auth_state

CHECK = "https://www.linkedin.com/checkpoint/challenge/AgE?token=secret"
FEED = "https://www.linkedin.com/feed/"


class _Target:
    def __init__(self) -> None:
        self.clicks = 0

    async def click(self, **_: Any) -> None:
        self.clicks += 1


class _Page:
    """A page whose navigation lands on *lands* and answers *status*."""

    def __init__(self, lands: str | None = None, status: int = 200) -> None:
        self.url = "about:blank"
        self.lands, self.status = lands, status
        self.visits: list[str] = []

    async def goto(self, url: str, **_: Any) -> Any:
        self.visits.append(url)
        self.url = self.lands or url
        return SimpleNamespace(status=self.status)


@pytest.fixture
def hold_file(isolate_profile_dir: Path) -> Path:
    return isolate_profile_dir.resolve().parent / pacer.HOLD_FILE


@pytest.fixture
def reported(monkeypatch) -> list[tuple[str, dict]]:
    """An allowing gate that records what it is asked."""
    asked: list[tuple[str, dict]] = []

    def answer(op, body, timeout=5.0):
        asked.append((op, body))
        return {"allow": True, "ok": True}

    monkeypatch.setattr(gate, "_ask", answer)
    return asked


async def _reports() -> None:
    await asyncio.gather(*gate._reports)


def _second_process(code: str) -> subprocess.Popen[str]:
    """Python on this test's profile root, with the closed gate port."""
    assert os.environ["USER_DATA_DIR"].endswith("profile")
    assert ":9/" in os.environ["LINKEDIN_GATE_URL"]
    prelude = (
        "import asyncio, time\n"
        "from linkedin_mcp_server.core import pacer\n"
        "class Target:\n"
        "    async def click(self, **kw):\n"
        "        print('clicked', time.time(), flush=True)\n"
    )
    return subprocess.Popen(
        [sys.executable, "-c", prelude + code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


@pytest.mark.parametrize(
    "url",
    [
        CHECK,
        "https://www.linkedin.com/checkpoint/challengesV2/x",
        "https://www.linkedin.com/challenge/",
        "https://www.linkedin.com/authwall?trk=x",
        "https://www.linkedin.com/uas/consumer-email-challenge",
        "https://www.linkedin.com/uas/captcha",
        "https://www.linkedin.com/flagship-web/login/login-restriction/",
        "https://www.linkedin.com/login/login-restriction/?x=1",
        "https://de.linkedin.com/checkpoint/challenge/",
    ],
)
def test_these_are_security_checks(url: str):
    assert pacer.is_security_check(url)


@pytest.mark.parametrize(
    "url",
    [
        FEED,
        "https://www.linkedin.com/login",
        "https://www.linkedin.com/uas/login?session_redirect=%2Ffeed",
        "https://www.linkedin.com/checkpoint/lg/login-submit",
        "https://www.linkedin.com/checkpoint/rm/sign-in-another-account",
        "https://www.linkedin.com/in/checkpoint/",
        "https://www.linkedin.com/company/authwall-labs/",
        "https://www.linkedin.com/feed/?next=/checkpoint/challenge",
        "https://example.com/checkpoint/challenge",
        "about:blank",
        None,
    ],
)
def test_these_are_not(url: object):
    assert not pacer.is_security_check(url)


async def test_a_check_blocks_the_next_action_in_a_second_process(hold_file):
    assert pacer.see(CHECK)

    child = _second_process("asyncio.run(pacer.click(Target()))\n")
    out, err = child.communicate(timeout=60)

    assert child.returncode != 0
    assert "clicked" not in out
    assert "HeldError" in err and str(hold_file) in err
    assert "token=secret" not in hold_file.read_text()


async def test_a_limit_cools_every_process_down_for_a_day(hold_file):
    assert pacer.see(FEED, 429)
    assert not hold_file.exists(), "a 429 on an ordinary page is no security check"

    child = _second_process("asyncio.run(pacer.click(Target()))\n")
    out, err = child.communicate(timeout=60)

    assert "clicked" not in out
    assert "cooldown" in err and pacer.COOLDOWN_FILE in err


async def test_the_cooldown_ends_and_a_hold_does_not(monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(pacer, "clock", lambda: now[0])
    pacer.see(FEED, 999)
    with pytest.raises(HeldError, match="cooldown"):
        await pacer.click(_Target())
    now[0] += pacer.COOLDOWN_SECONDS + 1
    await pacer.click(_Target())

    pacer.see(CHECK)
    now[0] += 365 * 86_400
    with pytest.raises(HeldError, match="LinkedIn hold"):
        await pacer.click(_Target())


def test_nothing_rewrites_or_removes_the_hold(hold_file, isolate_profile_dir):
    pacer.see(CHECK)
    first = hold_file.read_text()

    assert pacer.see("https://www.linkedin.com/authwall") is None
    pacer.see(FEED, 429)
    isolate_profile_dir.mkdir(parents=True, exist_ok=True)
    assert clear_auth_state(isolate_profile_dir)

    assert hold_file.read_text() == first


async def test_an_unreadable_cooldown_still_refuses(hold_file):
    (hold_file.parent / pacer.COOLDOWN_FILE).write_text("{")
    with pytest.raises(HeldError, match="unreadable"):
        await pacer.click(_Target())


@pytest.mark.real_pacer
async def test_two_concurrent_actions_are_spaced(monkeypatch):
    monkeypatch.setitem(pacer.GAPS, "click", (0.3, 0.0))
    monkeypatch.setattr(pacer, "FLOOR_SECONDS", 0.3)
    at: list[float] = []
    running = [0, 0]

    class Slow:
        async def click(self, **_: Any) -> None:
            running[0] += 1
            running[1] = max(running)
            at.append(asyncio.get_running_loop().time())
            await asyncio.sleep(0.05)
            running[0] -= 1

    await asyncio.gather(pacer.click(Slow()), pacer.click(Slow()))

    assert running[1] == 1, "two actions ran at once"
    # The gap runs from the end of one action to the start of the next.
    assert at[1] - at[0] >= 0.3


@pytest.mark.real_pacer
def test_two_processes_are_spaced():
    code = (
        "pacer.GAPS['click'] = (1.0, 0.0)\n"
        "pacer.FLOOR_SECONDS = 1.0\n"
        "async def main():\n"
        "    for _ in range(2):\n"
        "        await pacer.click(Target())\n"
        "asyncio.run(main())\n"
    )
    children = [_second_process(code), _second_process(code)]
    stamps: list[float] = []
    for child in children:
        out, err = child.communicate(timeout=60)
        assert child.returncode == 0, err
        stamps += [float(line.split()[1]) for line in out.splitlines()]

    stamps.sort()
    assert len(stamps) == 4
    assert min(b - a for a, b in zip(stamps, stamps[1:])) >= 0.99


async def test_each_kind_waits_its_gap_and_a_random_delay(monkeypatch):
    now = [1_000_000.0]
    slept: list[float] = []
    spreads: list[tuple[float, float]] = []

    async def sleep(seconds: float) -> None:
        slept.append(round(seconds, 3))
        now[0] += seconds

    def jitter(low: float, high: float) -> float:
        spreads.append((low, high))
        return 1.0

    monkeypatch.setattr(pacer, "clock", lambda: now[0])
    monkeypatch.setattr(pacer, "sleep", sleep)
    monkeypatch.setattr(pacer, "jitter", jitter)

    for kind in ("load", "load", "click", "write", "write", "scroll", "scroll"):
        await pacer.click(_Target(), kind=kind)

    # The jitter every time, after the wait for the gap (none for the first):
    # 20 s between loads, the 3 s floor between kinds, 60 s between writes.
    gaps = [20.0, 3.0, 3.0, 60.0, 3.0, 4.0]
    assert slept == [1.0, *(s for gap in gaps for s in (gap, 1.0))]
    assert spreads[0] == (0.0, 8.0)


async def test_a_load_waits_the_gate_then_the_jitter_then_reads_the_hold(
    monkeypatch, reported, hold_file
):
    """A check seen while the load was waiting stops it."""

    async def sleep(seconds: float) -> None:
        hold_file.write_text("seen by another process\n")

    monkeypatch.setattr(pacer, "sleep", sleep)
    page = _Page()

    with pytest.raises(HeldError):
        await gate.load(page, FEED, source="tool:get_feed")

    assert [op for op, _ in reported] == ["load"]
    assert page.visits == []


@pytest.mark.parametrize(
    "lands", [CHECK, "https://www.linkedin.com/flagship-web/login/login-restriction/"]
)
async def test_a_load_landing_on_a_check_reports_holds_and_loads_nothing_more(
    reported, hold_file, lands
):
    page = _Page(lands=lands)

    with pytest.raises(HeldError):
        await gate.load(page, FEED, source="tool:get_feed")
    with pytest.raises(HeldError):
        await gate.load(page, FEED, source="tool:get_feed")

    assert page.visits == [FEED]
    assert [op for op, _ in reported] == ["load", "limited"]
    assert hold_file.exists()


async def test_a_page_a_click_left_on_a_check_is_held_before_the_next_load(
    reported, hold_file
):
    page = _Page()
    page.url = CHECK

    with pytest.raises(HeldError):
        await gate.load(page, FEED, source="tool:get_feed")

    assert page.visits == [] and hold_file.exists()
    assert [op for op, _ in reported] == ["limited"]


async def test_a_limit_status_stops_clicks_too(reported):
    with pytest.raises(RateLimitError):
        await gate.load(_Page(status=429), FEED, source="tool:get_feed")

    target = _Target()
    with pytest.raises(HeldError, match="cooldown"):
        await pacer.click(target)
    assert target.clicks == 0


async def test_a_manual_login_may_meet_a_check_and_still_holds(reported, hold_file):
    """The owner is at the window to answer it; nothing else may act."""
    await gate.load(
        _Page(lands=CHECK), "https://www.linkedin.com/login", source="login"
    )

    assert hold_file.exists()
    with pytest.raises(HeldError):
        await pacer.click(_Target())


async def test_a_manual_login_stops_on_a_restriction(reported, hold_file):
    lands = "https://www.linkedin.com/flagship-web/login/login-restriction/"
    with pytest.raises(HeldError):
        await gate.load(_Page(lands=lands), FEED, source="login")


async def test_the_login_wait_clicks_nothing_on_a_held_account(monkeypatch):
    pacer.see(CHECK)
    prompt = AsyncMock()
    monkeypatch.setattr(
        "linkedin_mcp_server.core.auth.resolve_remember_me_prompt", prompt
    )
    page = MagicMock()
    page.is_closed.return_value = False
    page.context.pages = []
    page.context.cookies = AsyncMock(
        side_effect=[[], [{"name": "li_at", "value": "x"}]]
    )

    await wait_for_manual_login(page, timeout=10_000)

    prompt.assert_not_awaited()


class _Context:
    def __init__(self) -> None:
        self.pages: list[Any] = []
        self.handlers: dict[str, Any] = {}

    def on(self, event: str, handler: Any) -> None:
        self.handlers[event] = handler


def _response(url: str, status: int = 200, kind: str = "fetch") -> Any:
    request = SimpleNamespace(resource_type=kind)
    return SimpleNamespace(url=url, status=status, request=request)


@pytest.mark.parametrize(
    "seen",
    [
        _response(CHECK),
        _response(CHECK, kind="document"),
        _response("https://www.linkedin.com/authwall", kind="xhr"),
    ],
    ids=["fetch", "document", "xhr"],
)
async def test_a_response_on_a_check_holds(reported, hold_file, seen):
    context = _Context()
    pacer.watch(context)

    context.handlers["response"](seen)
    await _reports()

    assert hold_file.exists()
    assert [op for op, _ in reported] == ["limited"]


@pytest.mark.parametrize("status", [429, 999])
async def test_a_limited_subrequest_cools_down(reported, hold_file, status):
    context = _Context()
    pacer.watch(context)

    context.handlers["response"](_response(FEED, status, kind="ping"))
    context.handlers["response"](_response("https://example.com/", status))
    await _reports()

    assert not hold_file.exists()
    assert len(reported) == 1
    with pytest.raises(HeldError, match=f"HTTP {status}"):
        pacer.refuse_if_held()


@pytest.mark.parametrize(
    "url",
    [CHECK, "https://client-api.arkoselabs.com/fc/gc/"],
    ids=["route change", "captcha frame"],
)
async def test_a_frame_on_a_check_holds_in_pages_opened_later(reported, hold_file, url):
    context = _Context()
    pacer.watch(context)
    handlers: dict[str, Any] = {}
    context.handlers["page"](SimpleNamespace(on=handlers.__setitem__))

    handlers["framenavigated"](SimpleNamespace(url=url))
    await _reports()

    assert hold_file.exists()


async def test_a_held_account_answers_no_tool_but_close_session(hold_file):
    pacer.see(CHECK)
    mcp = FastMCP("test")
    mcp.add_middleware(SequentialToolExecutionMiddleware())
    ran: list[str] = []

    @mcp.tool
    async def get_inbox() -> dict[str, Any]:
        ran.append("get_inbox")
        return {}

    with pytest.raises(ToolError, match=pacer.HOLD_FILE):
        await mcp.call_tool("get_inbox", {})
    assert ran == []


def _tool_server(body: Any) -> FastMCP:
    """One tool that fails the way a real one does, behind the real middleware."""
    mcp = FastMCP("test", mask_error_details=True)
    mcp.add_middleware(SequentialToolExecutionMiddleware())

    @mcp.tool
    async def get_feed() -> dict[str, Any]:
        try:
            return await body()
        except Exception as exc:
            raise_tool_error(exc, "get_feed")

    return mcp


async def _error(mcp: FastMCP, tool: str = "get_feed") -> str:
    with pytest.raises(ToolError) as raised:
        await mcp.call_tool(tool, {})
    return str(raised.value)


def _assert_says_hold(message: str, hold_file: Path) -> None:
    """The contract a client matches to stop until the owner clears the hold."""
    assert message.startswith("LinkedIn hold: "), message
    assert "security check" in message or "restriction" in message
    assert str(hold_file) in message
    assert "Rate limit detected" not in message


@pytest.mark.parametrize(
    "lands",
    [
        CHECK,
        "https://www.linkedin.com/authwall",
        "https://www.linkedin.com/flagship-web/login/login-restriction/",
    ],
    ids=["checkpoint", "authwall", "restriction"],
)
async def test_the_tool_error_says_hold_at_first_and_ever_after(
    reported, hold_file, lands
):
    async def load() -> dict[str, Any]:
        await gate.load(_Page(lands=lands), FEED)
        return {}

    mcp = _tool_server(load)

    first = await _error(mcp)
    later = await _error(mcp)

    _assert_says_hold(first, hold_file)
    _assert_says_hold(later, hold_file)


@pytest.mark.parametrize(
    "failure",
    [
        RateLimitError("Rate limit detected", suggested_wait_time=30),
        AuthenticationError("signed out"),
        ElementNotFoundError("no main"),
        RuntimeError("target closed"),
    ],
    ids=lambda failure: type(failure).__name__,
)
async def test_whatever_fails_after_a_check_was_seen_says_hold(
    reported, hold_file, failure
):
    """A listener saw it mid-call and the tool then failed on something else."""

    async def body() -> dict[str, Any]:
        pacer.see(CHECK)
        raise failure

    _assert_says_hold(await _error(_tool_server(body)), hold_file)


async def test_a_captcha_or_a_hand_written_hold_says_hold_too(hold_file):
    hold_file.write_text("\xff")

    async def body() -> dict[str, Any]:
        return {}

    _assert_says_hold(await _error(_tool_server(body)), hold_file)

    hold_file.write_bytes(b"\xff\xfe")
    _assert_says_hold(await _error(_tool_server(body)), hold_file)


@pytest.mark.parametrize("status", [429, 999])
async def test_a_limit_never_says_hold(reported, status):
    async def load() -> dict[str, Any]:
        await gate.load(_Page(status=status), FEED)
        return {}

    mcp = _tool_server(load)

    first = await _error(mcp)
    later = await _error(mcp)
    await _reports()

    assert "Rate limit" in first
    assert "cooldown" in later
    for message in (first, later):
        assert "LinkedIn hold" not in message
        assert "security check" not in message and "restriction" not in message


async def test_a_held_account_is_not_signed_in_again(monkeypatch):
    pacer.see(CHECK)
    retired = MagicMock()
    monkeypatch.setattr(
        "linkedin_mcp_server.bootstrap._force_move_auth_state_aside", retired
    )

    with pytest.raises(HeldError):
        await invalidate_auth_and_trigger_relogin()

    retired.assert_not_called()


async def test_every_inbox_row_is_counted_before_it_is_clicked(monkeypatch, mock_page):
    events: list[str] = []

    def answer(op, body, timeout=5.0):
        events.append(f"{op} {body.get('source')}")
        return {"allow": True}

    async def evaluate(script: str, arg: Any = None) -> Any:
        if "click()" not in script:
            return [{"index": i, "ariaLabel": f"row {i}"} for i in range(3)]
        events.append(f"click {arg['index']}")
        return f"2-{arg['index']}"

    monkeypatch.setattr(gate, "_ask", answer)
    mock_page.evaluate = evaluate
    reader = ConversationReader(
        ScrapingSession(mock_page), MagicMock(), MagicMock(), MagicMock()
    )

    refs = await reader._extract_conversation_thread_refs(limit=3, context="inbox")

    assert len(refs) == 3
    assert events == [e for i in range(3) for e in ("load direct", f"click {i}")]


async def test_a_check_stops_a_running_loop_at_its_next_step(reported, mock_page):
    clicked: list[int] = []

    async def evaluate(script: str, arg: Any = None) -> Any:
        if "click()" not in script:
            return [{"index": i, "ariaLabel": f"row {i}"} for i in range(5)]
        clicked.append(arg["index"])
        pacer.see(CHECK)
        return "2-x"

    mock_page.evaluate = evaluate
    reader = ConversationReader(
        ScrapingSession(mock_page), MagicMock(), MagicMock(), MagicMock()
    )

    with pytest.raises(HeldError):
        await reader._extract_conversation_thread_refs(limit=5, context="inbox")

    assert clicked == [0]


def test_the_state_file_is_shared(hold_file):
    asyncio.run(pacer.click(_Target(), kind="write"))
    state = json.loads((hold_file.parent / "pacer.json").read_text())
    assert state["write"] == state["any"]
