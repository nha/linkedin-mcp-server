"""The one pacer: every action that makes LinkedIn traffic, and what stops them all.

An account LinkedIn restricts is gone for good, and two things get it there: a
server that carries on after a security check, and bursts.

**Pacing.** A navigation, a click, a key press, typing, a scroll, a hover, an
upload: each is made here and nowhere else (``tests/test_pacer_scan.py`` fails
on any other). One action at a time across every process on this account (a file
lock beside the profile), at least :data:`GAPS` since the last one of its kind
and :data:`FLOOR_SECONDS` since the last one of any kind, plus a random delay.
Page loads also ask the gate (``core/gate.py``). The requests a page makes by
itself are not intercepted: routing them would change how the browser behaves.

**The hold.** A security check seen anywhere (a checkpoint, challenge, captcha,
authwall or restriction page) writes :data:`HOLD_FILE` beside the profile. Every
later action in every process refuses, naming it, until the owner deletes it.
Nothing here or elsewhere removes or rewrites it.

**The cooldown.** An HTTP 429 or 999 that is not on a security check's address
writes :data:`COOLDOWN_FILE`: every action refuses for a day.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import random
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from linkedin_mcp_server.core.exceptions import HeldError

logger = logging.getLogger(__name__)

#: Kind of action -> (seconds at least since the last of that kind, random
#: seconds added on top). Every pace this server keeps is named here.
GAPS: dict[str, tuple[float, float]] = {
    "load": (20.0, 8.0),  # a page load, by ``goto`` or by a click the gate counts
    "write": (60.0, 8.0),  # a send, an invitation, an accept, an application
    "click": (5.0, 3.0),
    "key": (3.0, 2.0),  # typing, a key press, focus
    "scroll": (4.0, 3.0),  # a scroll, a wheel turn, a hover
}
#: Between any two actions, whatever their kinds.
FLOOR_SECONDS = 3.0
COOLDOWN_SECONDS = 24 * 3600

#: HTTP statuses LinkedIn answers a client it is limiting with (999 is its own).
LIMIT_STATUSES = (429, 999)

HOLD_FILE = "linkedin-hold"
#: How every refusal a hold causes starts. Part of the contract with clients.
HOLD_PREFIX = "LinkedIn hold: "
COOLDOWN_FILE = "linkedin-cooldown.json"
_STATE_FILE = "pacer.json"
_LOCK_FILE = "pacer.lock"

#: What :func:`goto` returns when the gate answered that no load is needed.
SKIPPED = object()

# Replaced by tests, which must be instant.
sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep
jitter: Callable[[float, float], float] = random.uniform
clock: Callable[[], float] = time.time

#: A hold this process could not write to disk. It still holds this process.
_unwritten_hold: str | None = None


def _root() -> Path:
    """The directory beside the profile, shared by every process on the account."""
    # At call time: ``session_state`` imports the config, which imports ``core``.
    from linkedin_mcp_server.session_state import (
        auth_root_dir,
        get_source_profile_dir,
    )

    return auth_root_dir(get_source_profile_dir())


def _present(path: Path) -> bool:
    # ``Path.exists`` answers False for some errors; only "no such file" may.
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


# --------------------------------------------------------------------------- #
# Security checks, holds and cooldowns
# --------------------------------------------------------------------------- #

_LINKEDIN_HOST_RE = re.compile(r"(^|\.)(linkedin\.com|licdn\.com|lnkd\.in)$")
#: The captcha vendor LinkedIn's checks frame.
_CAPTCHA_HOST_RE = re.compile(r"(^|\.)(arkoselabs\.com|funcaptcha\.com)$")
_CHECK_PATHS = (
    "/checkpoint",
    "/challenge",
    "/captcha",
    "/authwall",
    "/uas/captcha",
    "/uas/challenge",
    "/uas/consumer-email-challenge",
)
#: The password form posts to and returns through these: signing in, no check.
#: ``core/auth.py`` still treats them as a signed-out page.
_SIGN_IN_PATHS = ("/checkpoint/lg", "/checkpoint/rm")


def _linkedin_path(url: object) -> str | None:
    """The path of a LinkedIn address, without the ``flagship-web`` prefix."""
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
    except ValueError:
        return None
    if not _LINKEDIN_HOST_RE.search(host):
        return None
    segments = [segment for segment in parts.path.split("/") if segment]
    if segments[:1] == ["flagship-web"]:
        segments = segments[1:]
    return "/" + "/".join(segments)


def _under(path: str, prefixes: tuple[str, ...]) -> bool:
    return any(path == p or path.startswith(f"{p}/") for p in prefixes)


def is_restriction(url: object) -> bool:
    """LinkedIn's account-restriction route, by path alone: the page is localized."""
    path = _linkedin_path(url)
    return path is not None and path.endswith("/login/login-restriction")


def is_security_check(url: object) -> bool:
    """Whether *url* is a checkpoint, challenge, captcha, authwall or restriction."""
    if not isinstance(url, str):
        return False
    if is_restriction(url):
        return True
    path = _linkedin_path(url)
    if path is None:
        return False
    return _under(path, _CHECK_PATHS) and not _under(path, _SIGN_IN_PATHS)


def _bare(url: str) -> str:
    """*url* without its query, which can carry session tokens."""
    return url.split("?", 1)[0].split("#", 1)[0]


def _when(stamp: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(stamp))


def hold(why: str) -> bool:
    """Write the hold. True when this call created it; an existing one is kept."""
    global _unwritten_hold
    path = _root() / HOLD_FILE
    logger.warning("LinkedIn hold: %s (%s)", why, path)
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as file:
            file.write(f"{_when(clock())}: {why}\n")
    except FileExistsError:
        return False
    except OSError:
        logger.error("Could not write the hold file %s", path, exc_info=True)
        _unwritten_hold = why
    return True


def _cooldown() -> tuple[float, str] | None:
    """The running cooldown as ``(until, why)``, or None."""
    path = _root() / COOLDOWN_FILE
    if not _present(path):
        return None
    try:
        data = json.loads(path.read_text())
        until, why = float(data["until"]), str(data["why"])
    except (ValueError, KeyError, TypeError):
        # Unreadable is not over: only the owner can say, by deleting it.
        return float("inf"), "the cooldown file is unreadable"
    return (until, why) if until > clock() else None


def cool_down(why: str) -> bool:
    """Refuse every action for a day from now. True when none was running."""
    from linkedin_mcp_server.common_utils import secure_write_text

    running = _cooldown()
    until = clock() + COOLDOWN_SECONDS
    if running is None or running[0] < until:
        secure_write_text(
            _root() / COOLDOWN_FILE, json.dumps({"until": until, "why": why})
        )
    return running is None


def hold_refusal() -> HeldError | None:
    """The refusal the hold causes, or None when there is no hold.

    A client matches this message to stop until the owner has cleared the hold:
    it starts with :data:`HOLD_PREFIX`, says "security check or restriction" and
    names the file, whatever the file holds. A cooldown's message does neither.
    """
    path = _root() / HOLD_FILE
    try:
        if _present(path):
            why = path.read_text().strip()
        elif _unwritten_hold is not None:
            why = f"{_unwritten_hold}; the file could not be written"
        else:
            return None
    except (OSError, UnicodeError) as exc:
        # Not knowing is held.
        why = f"the hold file cannot be read: {type(exc).__name__}"
    return HeldError(
        f"{HOLD_PREFIX}a security check or restriction holds this account ({why}). "
        "Every LinkedIn action is refused until the owner has resolved it in their "
        f"own browser and deleted {path} themselves. Do not delete it, retry or "
        "sign in again on their behalf."
    )


def refusal() -> HeldError | None:
    """Why no action may happen now (a hold, else a cooldown), or None."""
    if held := hold_refusal():
        return held
    if running := _cooldown():
        until, why = running
        end = "the owner deletes it" if until == float("inf") else _when(until)
        return HeldError(
            f"LinkedIn cooldown until {end}: {why}. Every LinkedIn action is "
            f"refused ({_root() / COOLDOWN_FILE})."
        )
    return None


def refuse_if_held() -> None:
    if error := refusal():
        raise error


def see(url: object, status: int | None = None) -> str | None:
    """Record what an address or a response says about the account.

    Returns the reason when it is news, for the caller to report to the gate.
    """
    if not isinstance(url, str):
        return None
    if is_security_check(url):
        why = f"security check at {_bare(url)}"
        return why if hold(why) else None
    if status in LIMIT_STATUSES and _linkedin_path(url) is not None:
        why = f"HTTP {status} at {_bare(url)}"
        return why if cool_down(why) else None
    return None


def _noticed(url: object, status: int | None = None) -> None:
    """:func:`see` from a browser event, which has nobody to raise to."""
    if why := see(url, status):
        from linkedin_mcp_server.core import gate

        gate.report_soon(why)


def _on_frame(frame: Any) -> None:
    url = frame.url
    if isinstance(url, str) and _CAPTCHA_HOST_RE.search(urlsplit(url).hostname or ""):
        if hold(why := f"captcha frame from {urlsplit(url).hostname}"):
            from linkedin_mcp_server.core import gate

            gate.report_soon(why)
        return
    _noticed(url)


def _on_response(response: Any) -> None:
    status = response.status
    if status in LIMIT_STATUSES or response.request.resource_type in (
        "document",
        "fetch",
        "xhr",
    ):
        _noticed(response.url, status)


def watch(context: Any) -> None:
    """Listen to everything *context* does: responses, in-page fetches, and every
    frame's address, route changes inside a page included."""

    def on_page(page: Any) -> None:
        page.on("framenavigated", _on_frame)

    context.on("response", _on_response)
    context.on("page", on_page)
    for page in context.pages:
        on_page(page)


# --------------------------------------------------------------------------- #
# Pacing
# --------------------------------------------------------------------------- #


@contextlib.asynccontextmanager
async def _one_at_a_time() -> AsyncIterator[None]:
    """The lock every action holds, across processes (and tasks: each opens its
    own descriptor). The kernel frees it if its holder dies."""
    from linkedin_mcp_server.profile_lease import acquire_locked_fd

    path = _root() / _LOCK_FILE
    while (fd := acquire_locked_fd(path, exclusive=True)) is None:
        await asyncio.sleep(0.05)
    try:
        yield
    finally:
        os.close(fd)


def _last_actions() -> dict[str, float]:
    """When the last action of each kind was, and of any kind (``"any"``)."""
    try:
        data = json.loads((_root() / _STATE_FILE).read_text())
        return {str(kind): float(stamp) for kind, stamp in data.items()}
    except FileNotFoundError:
        return {}
    except (ValueError, TypeError, AttributeError):
        # Unreadable: assume an action just happened, and wait the full gap.
        return dict.fromkeys((*GAPS, "any"), clock())


def _mark(kind: str) -> None:
    from linkedin_mcp_server.common_utils import secure_write_text

    now = clock()
    secure_write_text(
        _root() / _STATE_FILE,
        json.dumps({**_last_actions(), kind: now, "any": now}),
    )


@contextlib.asynccontextmanager
async def turn(
    kind: str, permit: Callable[[], Awaitable[bool]] | None = None
) -> AsyncIterator[bool]:
    """Wait for this process's turn to make one action of *kind*.

    *permit* asks the gate once the gap has passed; False means the action is not
    needed, and the block is told so by the value it receives. The hold is read
    again immediately before the block, so an operation already running stops at
    its next step.
    """
    gap, spread = GAPS[kind]
    refuse_if_held()
    async with _one_at_a_time():
        refuse_if_held()
        last = _last_actions()
        now = clock()
        # ``min``: a clock set back must not turn a stamp into a long wait.
        ready = max(
            min(last.get(kind, 0.0), now) + gap,
            min(last.get("any", 0.0), now) + FLOOR_SECONDS,
        )
        if ready > now:
            await sleep(ready - now)
        if permit is not None and not await permit():
            yield False
            return
        # After the gate's answer, so the pace is never regular.
        await sleep(jitter(0.0, spread))
        refuse_if_held()
        # Marked before as well, so an action that kills the process counts.
        _mark(kind)
        try:
            yield True
        finally:
            _mark(kind)


# --------------------------------------------------------------------------- #
# The actions. Each is one browser call inside one turn.
# --------------------------------------------------------------------------- #

_NO_ARG: Any = object()


async def goto(
    page: Any,
    url: str,
    *,
    permit: Callable[[], Awaitable[bool]],
    **kwargs: Any,
) -> Any:
    """Only ``core/gate.py`` calls this: every page load asks the gate."""
    async with turn("load", permit) as go:
        return await page.goto(url, **kwargs) if go else SKIPPED


async def click(
    target: Any,
    *,
    kind: str = "click",
    permit: Callable[[], Awaitable[bool]] | None = None,
    **kwargs: Any,
) -> None:
    async with turn(kind, permit) as go:
        if go:
            await target.click(**kwargs)


async def evaluate(
    target: Any,
    script: str,
    arg: Any = _NO_ARG,
    *,
    kind: str,
    permit: Callable[[], Awaitable[bool]] | None = None,
) -> Any:
    """Run a script that clicks, types or scrolls. None when the gate skipped it."""
    async with turn(kind, permit) as go:
        if not go:
            return None
        if arg is _NO_ARG:
            return await target.evaluate(script)
        return await target.evaluate(script, arg)


async def fill(target: Any, value: str, **kwargs: Any) -> None:
    async with turn("key"):
        await target.fill(value, **kwargs)


async def press(keyboard: Any, key: str, *, kind: str = "key") -> None:
    async with turn(kind):
        await keyboard.press(key)


async def focus(target: Any) -> None:
    async with turn("key"):
        await target.focus()


async def set_input_files(target: Any, files: Any) -> None:
    async with turn("click"):
        await target.set_input_files(files)


async def scroll_into_view(target: Any, **kwargs: Any) -> None:
    async with turn("scroll"):
        await target.scroll_into_view_if_needed(**kwargs)


async def mouse_move(mouse: Any, x: float, y: float) -> None:
    async with turn("scroll"):
        await mouse.move(x, y)


async def mouse_wheel(mouse: Any, delta_x: float, delta_y: float) -> None:
    async with turn("scroll"):
        await mouse.wheel(delta_x, delta_y)
