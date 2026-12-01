"""
LinkedIn messaging tools.

Provides inbox listing, conversation reading, message search, and sending.
"""

import logging
from typing import Annotated, Any

from fastmcp import Context, FastMCP
from pydantic import Field

from linkedin_mcp_server.config.schema import DEFAULT_TOOL_TIMEOUT_SECONDS
from linkedin_mcp_server.core.exceptions import (
    AuthenticationError,
    LinkedInScraperException,
)
from linkedin_mcp_server.dependencies import get_ready_extractor, handle_auth_error
from linkedin_mcp_server.error_handler import raise_tool_error
from linkedin_mcp_server.scraping.contracts import (
    SEND_INTERRUPTED_WARNING,
    refuse_an_invalid_message,
    refuse_an_invalid_job_message,
    refuse_an_invalid_thread_reply,
)

logger = logging.getLogger(__name__)


def register_messaging_tools(
    mcp: FastMCP, *, tool_timeout: float = DEFAULT_TOOL_TIMEOUT_SECONDS
) -> None:
    """Register all messaging-related tools with the MCP server."""

    @mcp.tool(
        timeout=tool_timeout,
        title="Get Inbox",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        tags={"messaging", "scraping"},
        exclude_args=["extractor"],
    )
    async def get_inbox(
        ctx: Context,
        limit: Annotated[int, Field(ge=1, le=10)] = 8,
        extractor: Any | None = None,
    ) -> dict[str, Any]:
        """
        List recent conversations from the LinkedIn messaging inbox.

        Args:
            ctx: FastMCP context for progress reporting
            limit: Maximum number of conversations to load (1-10, default 8). Each
                one is opened to learn its thread id: a paced, counted page load
                of about half a minute.

        Returns:
            Dict with url, sections (inbox -> raw text), and optional references.
        """
        try:
            extractor = extractor or await get_ready_extractor(
                ctx, tool_name="get_inbox"
            )
            logger.info("Fetching inbox (limit=%d)", limit)

            await ctx.report_progress(
                progress=0, total=100, message="Loading messaging inbox"
            )

            result = await extractor.get_inbox(limit=limit)

            await ctx.report_progress(progress=100, total=100, message="Complete")

            return result

        except AuthenticationError as e:
            try:
                await handle_auth_error(e, ctx)
            except Exception as relogin_exc:
                raise_tool_error(relogin_exc, "get_inbox")
        except Exception as e:
            raise_tool_error(e, "get_inbox")  # NoReturn

    @mcp.tool(
        timeout=tool_timeout,
        title="Get Conversation",
        # Not read-only, though it reads: resolving a username enumerates the
        # inbox by click-visiting rows, and LinkedIn marks a visited row as read.
        # The docstring below has always said so. An unread message the user has
        # not seen is state, and losing it is not something a reader should do.
        annotations={"openWorldHint": True},
        tags={"messaging", "scraping"},
        exclude_args=["extractor"],
    )
    async def get_conversation(
        ctx: Context,
        linkedin_username: str | None = None,
        thread_id: str | None = None,
        index: Annotated[int, Field(ge=0)] = 0,
        extractor: Any | None = None,
    ) -> dict[str, Any]:
        """
        Read a specific messaging conversation.

        Provide either linkedin_username or thread_id to identify the conversation.

        When looked up by linkedin_username, resolution searches the messaging
        inbox for the participant's display name and click-visits every
        matching row to capture its thread ID — LinkedIn's sidebar has no
        anchor hrefs or thread-id attributes, so this is the only available
        path. Each visit selects the row in the LinkedIn UI and may mark it
        as read. Pass thread_id directly to skip this enumeration.

        Args:
            ctx: FastMCP context for progress reporting
            linkedin_username: LinkedIn username of the conversation participant; a full profile URL is accepted too
            thread_id: LinkedIn messaging thread ID
            index: 0-based selector for which thread to open when the
                participant has multiple threads (e.g. an organic 1-on-1 plus
                an InMail). Ignored when thread_id is provided. To enumerate
                thread IDs first, call search_conversations.

        Returns:
            Dict with url, sections (conversation -> raw text), and optional references.
        """
        if not linkedin_username and not thread_id:
            raise_tool_error(
                LinkedInScraperException(
                    "Provide at least one of linkedin_username or thread_id"
                ),
                "get_conversation",
            )

        try:
            extractor = extractor or await get_ready_extractor(
                ctx, tool_name="get_conversation"
            )
            logger.info(
                "Fetching conversation: username=%s, thread_id=%s, index=%d",
                linkedin_username,
                thread_id,
                index,
            )

            await ctx.report_progress(
                progress=0, total=100, message="Loading conversation"
            )

            result = await extractor.get_conversation(
                linkedin_username=linkedin_username,
                thread_id=thread_id,
                index=index,
            )

            await ctx.report_progress(progress=100, total=100, message="Complete")

            return result

        except AuthenticationError as e:
            try:
                await handle_auth_error(e, ctx)
            except Exception as relogin_exc:
                raise_tool_error(relogin_exc, "get_conversation")
        except Exception as e:
            raise_tool_error(e, "get_conversation")  # NoReturn

    @mcp.tool(
        timeout=tool_timeout,
        title="Search Conversations",
        # Same reason as `get_conversation`: enumerating result rows selects them
        # in LinkedIn's UI, which can mark them read. Its own `limit` argument is
        # documented in those terms.
        annotations={"openWorldHint": True},
        tags={"messaging", "search"},
        exclude_args=["extractor"],
    )
    async def search_conversations(
        keywords: str,
        ctx: Context,
        limit: Annotated[int, Field(ge=1, le=10)] = 8,
        extractor: Any | None = None,
    ) -> dict[str, Any]:
        """
        Search messages by keyword.

        Args:
            keywords: Search keywords to filter conversations
            ctx: FastMCP context for progress reporting
            limit: Maximum number of search-result rows to enumerate as
                conversation references (1-10, default 8). Each enumeration
                selects the row in LinkedIn's UI, may mark it as read, and is a
                paced, counted page load of about half a minute.

        Returns:
            Dict with url, sections (search_results -> raw text), and optional references.
        """
        try:
            extractor = extractor or await get_ready_extractor(
                ctx, tool_name="search_conversations"
            )
            logger.info(
                "Searching conversations: keywords='%s', limit=%d", keywords, limit
            )

            await ctx.report_progress(
                progress=0, total=100, message="Searching messages"
            )

            result = await extractor.search_conversations(keywords, limit=limit)

            await ctx.report_progress(progress=100, total=100, message="Complete")

            return result

        except AuthenticationError as e:
            try:
                await handle_auth_error(e, ctx)
            except Exception as relogin_exc:
                raise_tool_error(relogin_exc, "search_conversations")
        except Exception as e:
            raise_tool_error(e, "search_conversations")  # NoReturn

    @mcp.tool(
        timeout=tool_timeout,
        title="Send Message",
        annotations={"destructiveHint": True, "openWorldHint": True},
        tags={"messaging", "actions"},
        exclude_args=["extractor"],
    )
    async def send_message(
        linkedin_username: str,
        message: str,
        confirm_send: bool,
        ctx: Context,
        profile_urn: str | None = None,
        preview: bool = False,
        extractor: Any | None = None,
    ) -> dict[str, Any]:
        """
        Compose and send a new message to a LinkedIn user.

        Profile-based targeting opens LinkedIn's compose flow. It is not a safe
        reply path for an existing recruiter/InMail or messaging thread: it may
        create a separate DM even after you inspect that thread with
        get_conversation or search_conversations. Those tools only read an
        existing thread; they do not send a reply. Until a thread-targeted send
        path is available, do not treat profile-based send_message as a reply.

        The recipient must be directly messageable from the profile page. If
        LinkedIn does not expose a normal Message action, use connect_with_person
        first, then retry send_message only after the connection request is
        accepted. Recipient authorization comes from validating one
        recipient-specific Message action carrying the target URN, then following
        its browser navigation and pinning the exact final route. Visible profile
        links or recipient URNs in the composer are optional corroboration; any
        contradiction fails closed. No Voyager or other private API is used. This
        is a write operation when confirm_send is True.

        Args:
            linkedin_username: LinkedIn username of the recipient; a full profile URL is accepted too
            message: Message text to send. Line breaks are allowed and are
                typed as paragraph breaks (what Shift+Enter does), so a
                multi-paragraph message arrives as one. Other C0 control
                characters and DEL are rejected.
            confirm_send: Must be True to send the message
            ctx: FastMCP context for progress reporting
            profile_urn: Optional profile URN (e.g. ACoAAB...) to verify against
                the URN exposed by the loaded profile before opening its Message
                action. It never bypasses recipient verification. Obtain via
                get_person_profile. Note: inbox may not always show all messages;
                use search_conversations as a fallback.
            preview: With confirm_send False, also type the message into the
                verified composer, return the editor text as ``preview`` and
                clear it again. Nothing is submitted.

        Returns:
            Dict with url, status, message, recipient_selected, sent, and
            retry_safe. ``sent`` is true only once the conversation, reloaded
            after the send, shows the message (status ``not_sent`` when it does
            not); this does not claim read status. It is false both where nothing
            was submitted and where the outcome is unknown. ``retry_safe`` separates the two: it
            is false from the moment a submission is attempted, and calling
            again while it is
            false can deliver the message twice.
        """
        try:
            # Answered before a session is acquired. Caller-owned message
            # validation needs no browser, and acquiring one can spend a login
            # attempt and come back as an authentication error instead of the
            # refusal the caller can act on. Inside the `try` because building
            # the refusal normalizes the recipient, and an unusable one raises
            # `InvalidReferenceError`; outside, that error would skip
            # `raise_tool_error` and reach the caller masked by
            # `mask_error_details` instead of naming the correction.
            refusal = refuse_an_invalid_message(linkedin_username, message)
            if refusal is not None:
                return refusal
            extractor = extractor or await get_ready_extractor(
                ctx, tool_name="send_message"
            )
            logger.info(
                "Sending message to %s (confirm_send=%s)",
                linkedin_username,
                confirm_send,
            )

            await ctx.report_progress(progress=0, total=100, message="Sending message")

            result = await extractor.send_message(
                linkedin_username,
                message,
                confirm_send=confirm_send,
                profile_urn=profile_urn,
                preview=preview,
            )

            try:
                await ctx.report_progress(progress=100, total=100, message="Complete")
            except BaseException:
                # The send has already answered, and this notification is the
                # last await inside FastMCP's `anyio.fail_after()`. A deadline
                # landing here discards a result that may say the send was
                # confirmed, and nothing can hand it back afterwards, so the
                # log line is all that is left. Quiet where the result says a
                # retry is safe, because then there is nothing to warn about.
                if result.get("retry_safe") is False:
                    logger.warning(SEND_INTERRUPTED_WARNING)
                raise

            return result

        except AuthenticationError as e:
            try:
                await handle_auth_error(e, ctx)
            except Exception as relogin_exc:
                raise_tool_error(relogin_exc, "send_message")
        except Exception as e:
            raise_tool_error(e, "send_message")  # NoReturn

    @mcp.tool(
        timeout=tool_timeout,
        title="Reply In Thread",
        annotations={"destructiveHint": True, "openWorldHint": True},
        tags={"messaging", "actions"},
        exclude_args=["extractor"],
    )
    async def reply_in_thread(
        thread_id: str,
        message: str,
        confirm_send: bool,
        ctx: Context,
        preview: bool = False,
        attachments: list[str] | None = None,
        extractor: Any | None = None,
    ) -> dict[str, Any]:
        """
        Reply inside an existing LinkedIn messaging thread.

        This is the reply path for a conversation you already have, including
        recruiter InMail threads, where profile-based send_message would open a
        separate DM. The thread ID comes from get_inbox, search_conversations
        or get_conversation (the ``/messaging/thread/<id>/`` reference).

        The page must open at exactly that thread route and stay there through
        text entry and submission. The single participant profile the page
        links to is returned as ``recipient_profile_path`` (and
        ``recipient_name`` when shown) so you can cross-check who receives the
        reply; a group conversation fails closed. This is a write operation
        when confirm_send is True.

        Args:
            thread_id: LinkedIn messaging thread ID
            message: Message text to send. Line breaks are allowed and are
                typed as paragraph breaks (what Shift+Enter does). Other C0
                control characters and DEL are rejected.
            confirm_send: Must be True to send the message
            ctx: FastMCP context for progress reporting
            preview: With confirm_send False, also type the message into the
                verified composer, return the editor text as ``preview`` and
                clear it again. Nothing is submitted.
            attachments: Absolute paths of files to attach, at most 5 and 10 MB
                in total, with a .pdf, .doc, .docx, .png, .jpg, .jpeg, .txt or
                .csv extension. The files go on the file input inside the same
                verified composer as the text, and the reply is sent only once
                the composer shows a chip for every one of them; otherwise the
                call returns ``attachment_failed`` and sends nothing.

        Returns:
            Dict with url, status, message, recipient_selected, sent,
            retry_safe, and the recipient fields above. ``sent`` and
            ``retry_safe`` mean the same as for send_message.
        """
        try:
            refusal = refuse_an_invalid_thread_reply(thread_id, message)
            if refusal is not None:
                return refusal
            extractor = extractor or await get_ready_extractor(
                ctx, tool_name="reply_in_thread"
            )
            logger.info(
                "Replying in thread %s (confirm_send=%s)", thread_id, confirm_send
            )

            await ctx.report_progress(progress=0, total=100, message="Replying")

            result = await extractor.reply_in_thread(
                thread_id,
                message,
                confirm_send=confirm_send,
                preview=preview,
                attachments=attachments,
            )

            try:
                await ctx.report_progress(progress=100, total=100, message="Complete")
            except BaseException:
                if result.get("retry_safe") is False:
                    logger.warning(SEND_INTERRUPTED_WARNING)
                raise

            return result

        except AuthenticationError as e:
            try:
                await handle_auth_error(e, ctx)
            except Exception as relogin_exc:
                raise_tool_error(relogin_exc, "reply_in_thread")
        except Exception as e:
            raise_tool_error(e, "reply_in_thread")  # NoReturn

    @mcp.tool(
        timeout=tool_timeout,
        title="Message Job Poster",
        annotations={"destructiveHint": True, "openWorldHint": True},
        tags={"messaging", "actions"},
        exclude_args=["extractor"],
    )
    async def message_job_poster(
        job_id: str,
        message: str,
        confirm_send: bool,
        ctx: Context,
        preview: bool = False,
        extractor: Any | None = None,
    ) -> dict[str, Any]:
        """
        Message the poster of a job through the listing's hiring-team card.

        The free route to a job poster who is not a connection: their profile
        page offers no plain Message action, but the job page's "Meet the
        hiring team" card links a recipient-specific compose URL. From that
        link on, the verified compose flow of send_message applies: the URN
        in the link is the recipient boundary and the compose route is pinned.
        The poster's profile is returned as ``recipient_profile_path`` (and
        ``recipient_name``) for cross-checking; a job with no card, or with
        more than one poster, fails closed. This is a write operation when
        confirm_send is True.

        Args:
            job_id: LinkedIn job ID (e.g., "4464311934")
            message: Message text to send. Line breaks are allowed and are
                typed as paragraph breaks (what Shift+Enter does). Other C0
                control characters and DEL are rejected.
            confirm_send: Must be True to send the message
            ctx: FastMCP context for progress reporting
            preview: With confirm_send False, also type the message into the
                verified composer, return the editor text as ``preview`` and
                clear it again. Nothing is submitted.

        Returns:
            Dict with url, status, message, recipient_selected, sent,
            retry_safe, and the recipient fields above. ``sent`` and
            ``retry_safe`` mean the same as for send_message.
        """
        try:
            refusal = refuse_an_invalid_job_message(job_id, message)
            if refusal is not None:
                return refusal
            extractor = extractor or await get_ready_extractor(
                ctx, tool_name="message_job_poster"
            )
            logger.info(
                "Messaging the poster of job %s (confirm_send=%s)", job_id, confirm_send
            )

            await ctx.report_progress(progress=0, total=100, message="Messaging")

            result = await extractor.message_job_poster(
                job_id,
                message,
                confirm_send=confirm_send,
                preview=preview,
            )

            try:
                await ctx.report_progress(progress=100, total=100, message="Complete")
            except BaseException:
                if result.get("retry_safe") is False:
                    logger.warning(SEND_INTERRUPTED_WARNING)
                raise

            return result

        except AuthenticationError as e:
            try:
                await handle_auth_error(e, ctx)
            except Exception as relogin_exc:
                raise_tool_error(relogin_exc, "message_job_poster")
        except Exception as e:
            raise_tool_error(e, "message_job_poster")  # NoReturn
