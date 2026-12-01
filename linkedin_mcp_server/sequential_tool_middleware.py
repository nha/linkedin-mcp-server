"""Middleware that serializes MCP tool execution across server processes."""

from __future__ import annotations

import asyncio
import logging
import time

import mcp.types as mt

from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import ToolResult

from linkedin_mcp_server.config import get_config
from linkedin_mcp_server.core import gate, pacer
from linkedin_mcp_server.exceptions import BrowserBusyError
from linkedin_mcp_server.profile_lease import get_profile_lease

logger = logging.getLogger(__name__)


class SequentialToolExecutionMiddleware(Middleware):
    """Ensure only one tool call at a time drives the shared LinkedIn browser.

    Two layers, because one is not enough:

    * an ``asyncio.Lock`` serializes calls inside this process, where several MCP
      sessions can share one server;
    * the profile lease serializes calls across processes, where each MCP client
      instance spawns its own server against the same Chromium profile.

    Without the second layer two processes open that profile simultaneously and
    the last one to close silently overwrites the other's cookies.
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()

    async def _report_progress(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        *,
        message: str,
    ) -> None:
        fastmcp_context = context.fastmcp_context
        if fastmcp_context is None or fastmcp_context.request_context is None:
            return

        await fastmcp_context.report_progress(
            progress=0,
            total=100,
            message=message,
        )

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        tool_name = context.message.name
        arguments = context.message.arguments
        # A held account refuses every call, cached reads included, so the owner
        # hears of it.
        self._answer_with_the_hold(tool_name)
        # A write forgets before it queues too: a read cached now would show the
        # thread without the send still waiting for the lock (/code-review of #8).
        await gate.forget(tool_name)
        # A read the gate still holds loads no page (task linkedin-rate-guard:
        # a repeated read was a repeated page load).
        if (hit := await gate.cached(tool_name, arguments)) is not None:
            logger.info("Tool '%s' answered from the gate's cache", tool_name)
            return ToolResult(structured_content=hit)
        # Every page this call loads is counted to it by the gate.
        token = gate.current_tool.set(tool_name)
        try:
            result = await self._run_serialized(context, call_next, tool_name)
        except Exception as exc:
            # A check seen during this call is the cause, whatever the failure
            # turned into on its way here (a missing element, a signed-out page,
            # a rate limit): the answer has to say hold.
            self._answer_with_the_hold(tool_name, exc)
            raise
        finally:
            gate.current_tool.reset(token)
            # Whether the write landed or failed halfway, the cached copy is suspect.
            await gate.forget(tool_name)
        if result.is_error:
            self._answer_with_the_hold(tool_name)
        # What a read saw while a check appeared may be the check's own page.
        elif result.structured_content is not None and pacer.hold_refusal() is None:
            await gate.keep(tool_name, arguments, result.structured_content)
        return result

    @staticmethod
    def _answer_with_the_hold(
        tool_name: str, cause: BaseException | None = None
    ) -> None:
        """Raise the hold's refusal as the call's error, while there is a hold.
        close_session is exempt: it only lets the browser go."""
        if tool_name != "close_session" and (held := pacer.hold_refusal()):
            raise ToolError(f"{held} Do not retry.") from cause

    async def _run_serialized(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
        tool_name: str,
    ) -> ToolResult:
        wait_started = time.perf_counter()
        logger.debug("Waiting for scraper lock for tool '%s'", tool_name)
        await self._report_progress(
            context,
            message="Queued waiting for scraper lock",
        )

        async with self._lock:
            wait_seconds = time.perf_counter() - wait_started
            logger.debug(
                "Acquired scraper lock for tool '%s' after %.3fs",
                tool_name,
                wait_seconds,
            )
            await self._report_progress(
                context,
                message="Scraper lock acquired, starting tool",
            )
            return await self._run_owning_the_profile(context, call_next, tool_name)

    async def _run_owning_the_profile(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
        tool_name: str,
    ) -> ToolResult:
        """Run the tool while this process owns the browser profile."""
        # Imported here so the module stays importable without the driver.
        from linkedin_mcp_server.drivers.browser import (
            note_activity,
            note_call_started,
            release_profile_if_idle_or_requested,
        )

        # Imported here like the driver above: bootstrap pulls in the browser stack.
        from linkedin_mcp_server.bootstrap import login_required_error, sign_in_or_error

        # close_session only releases the browser, so it works without a session.
        if tool_name != "close_session" and (error := await sign_in_or_error()):
            raise ToolError(str(error))

        lease = get_profile_lease()
        acquired = lease.try_acquire()
        if not acquired:
            await self._report_progress(
                context,
                message=(
                    "Another LinkedIn MCP client is using the browser; "
                    "waiting for it to hand over"
                ),
            )
            config = get_config().browser
            deadline = time.monotonic() + config.browser_wait_seconds
            # With LOGIN_COMMAND, in slices, so a holder that finds the session
            # dead and retires it sends this call the same answer at once rather
            # than "busy" later. Otherwise one wait, as before: each slice drops
            # the handoff announcement for a moment.
            step = 1.0 if config.login_command else config.browser_wait_seconds
            while not acquired and (left := deadline - time.monotonic()) > 0:
                acquired = await lease.acquire(timeout=min(left, step))
                if not acquired and tool_name != "close_session":
                    if error := login_required_error():
                        raise ToolError(str(error))

        if not acquired:
            # Raised as a ToolError here, not via error_handler: an exception
            # thrown in middleware does not pass through raise_tool_error, and
            # mask_error_details would otherwise hide the explanation.
            logger.info("Tool '%s' gave up waiting for the shared browser", tool_name)
            raise ToolError(str(BrowserBusyError()))

        hold_started = time.perf_counter()
        try:
            # Marks the browser as in use so the background handoff poll cannot
            # close it out from under this call. Inside the try so the finally
            # always balances it, including if the call is cancelled.
            note_call_started()
            return await call_next(context)
        finally:
            hold_seconds = time.perf_counter() - hold_started
            logger.debug(
                "Released scraper lock for tool '%s' after %.3fs",
                tool_name,
                hold_seconds,
            )
            note_activity()
            lease.release()
            # Hand the browser over now if someone is waiting, rather than
            # holding it for the rest of this process's lifetime.
            try:
                await release_profile_if_idle_or_requested()
            except Exception:
                logger.debug("Profile handoff check failed", exc_info=True)
