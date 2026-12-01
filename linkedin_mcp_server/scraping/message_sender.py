"""Browser-UI message composition and send workflow."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import os
import re
import time
from typing import Any, Literal
from urllib.parse import ParseResult, parse_qs, urljoin, urlparse

import anyio
import anyio.lowlevel
from patchright.async_api import TimeoutError as PlaywrightTimeoutError

from linkedin_mcp_server.core import gate, pacer
from linkedin_mcp_server.core.exceptions import (
    GateRefusedError,
    LinkedInScraperException,
    RateLimitError,
)
import linkedin_mcp_server.scraping.contracts as contracts
from linkedin_mcp_server.scraping.identifiers import (
    normalize_person_identifier,
    person_profile_url,
)
from linkedin_mcp_server.scraping.navigation import PageNavigator
from linkedin_mcp_server.scraping.session import ScrapingSession
from linkedin_mcp_server.scraping.text import (
    CONTACT_DECLINE_BUTTON,
    strip_conversation_chrome,
)

logger = logging.getLogger(__name__)

_MESSAGING_COMPOSE_SELECTOR = '[role="textbox"][contenteditable="true"]'

_PROFILE_MESSAGE_TARGET_JS = r"""() => {
    const visible = element => {
        const visibility = element && getComputedStyle(element).visibility;
        return !!(
            element &&
            visibility !== 'hidden' &&
            visibility !== 'collapse' &&
            (element.offsetWidth || element.offsetHeight || element.getClientRects().length)
        );
    };
    const active = anchor =>
        visible(anchor) &&
        !anchor.hasAttribute('disabled') &&
        (anchor.getAttribute('aria-disabled') || '').toLowerCase() !== 'true';
    const normalize = value => (value || '').replace(/\s+/g, ' ').trim();
    const validComposeHref = value => {
        if (typeof value !== 'string' || /[\\\x00-\x1f\x7f]/.test(value)) {
            return false;
        }
        try {
            const url = new URL(value, window.location.href);
            const hostname = url.hostname.toLowerCase().replace(/\.$/, '');
            if (
                url.protocol !== 'https:' ||
                !/(^|\.)linkedin\.com$/.test(hostname) ||
                url.username ||
                url.password ||
                (url.port && url.port !== '443') ||
                url.hash ||
                url.pathname !== '/messaging/compose/'
            ) {
                return false;
            }
            const values = [
                ...url.searchParams.getAll('recipient'),
                ...url.searchParams.getAll('profileUrn'),
            ];
            const normalized = values.map(item => {
                const text = item.trim();
                const prefix = 'urn:li:fsd_profile:';
                const identifier = text.startsWith(prefix)
                    ? text.slice(prefix.length)
                    : text;
                return /^[A-Za-z0-9_-]+$/.test(identifier) ? identifier : null;
            });
            return normalized.length > 0 &&
                normalized.every(item => item !== null && item === normalized[0]);
        } catch {
            return false;
        }
    };
    const main = document.querySelector('main');
    if (!main) return {status: 'unresolved'};

    // The top card is the one visible section of main with a compose link of
    // its own and a single name heading that opens the page title (« Malik
    // Jamali | LinkedIn »). It was main's first child section; since
    // 2026-10-15 it sits nested in wrapper divs and sections with the name in
    // an h2, the « Explore Premium profiles » sidebar inside main carries its
    // own Message links, and the sticky header outside main another one.
    const ownAnchors = section => Array.from(
        section.querySelectorAll('a[href*="/messaging/compose/"]')
    ).filter(anchor => visible(anchor) && anchor.closest('section') === section);
    const names = section => {
        const h1 = Array.from(section.querySelectorAll('h1')).filter(visible);
        return h1.length > 0
            ? h1
            : Array.from(section.querySelectorAll('h2')).filter(visible);
    };
    const title = normalize(document.title).replace(/^\(\d+\+?\)\s*/, '');
    const titled = section => {
        const heading = names(section);
        const name = heading.length === 1 ? normalize(heading[0].innerText) : '';
        return !!name && (title === name || title.startsWith(name + ' |'));
    };
    const sections = Array.from(main.querySelectorAll('section')).filter(visible);
    const cards = sections.filter(
        element => ownAnchors(element).length > 0 && titled(element)
    );
    if (cards.length > 1) return {status: 'unresolved'};
    const section = cards[0] || sections.find(titled);
    if (!section) return {status: 'unresolved'};
    const named = names(section);
    const visibleComposeAnchors = ownAnchors(section);
    const composeAnchors = visibleComposeAnchors.filter(active);
    if (
        named.length !== 1 ||
        composeAnchors.length > 1 ||
        (composeAnchors.length === 1 && visibleComposeAnchors.length !== 1)
    ) {
        return {status: 'unresolved'};
    }
    if (composeAnchors.length === 0) {
        return visibleComposeAnchors.length === 0
            ? {status: 'unavailable', pageUrl: window.location.href}
            : {status: 'unresolved'};
    }

    const anchor = composeAnchors[0];
    const composeHref = anchor.getAttribute('href') || anchor.href || '';
    if (!validComposeHref(composeHref)) return {status: 'unresolved'};
    return {
        status: 'resolved',
        pageUrl: window.location.href,
        displayName: normalize(
            named[0].innerText || named[0].textContent || ''
        ),
        composeHrefs: [composeHref],
    };
}"""

_PROFILE_MESSAGE_TARGET_READY_JS = (
    f"() => ({_PROFILE_MESSAGE_TARGET_JS})().status === 'resolved'"
)
# The nested top card (2026-10-15) hydrates 2-5 s after `main` appears.
_PROFILE_MESSAGE_TARGET_TIMEOUT_MS = 10_000
_MESSAGE_SUBMIT_READY_TIMEOUT_MS = 1_000
_MESSAGE_CLEANUP_TIMEOUT_SECONDS = 1.0
# Clearing the composer types, so it waits its turn in the pacer first.
_MESSAGE_CLEAR_TIMEOUT_SECONDS = 15.0
# Attachments. LinkedIn caps a message attachment at 20 MB; stay well under it, and keep the
# extension list to what a recruiter thread actually carries.
_ATTACHMENT_MAX_FILES = 5
_ATTACHMENT_MAX_BYTES = 10 * 1024 * 1024
_ATTACHMENT_SUFFIXES = {
    ".pdf",
    ".doc",
    ".docx",
    ".png",
    ".jpg",
    ".jpeg",
    ".txt",
    ".csv",
}
_ATTACHMENT_READY_TIMEOUT_SECONDS = 25.0
# The composer shows one chip per accepted file, carrying the file name. That is the only
# signal that the upload landed, so it is what we wait for before allowing submission.
_ATTACHMENT_CHIPS_JS = """
(node) => {
  const text = node.innerText || "";
  const inputs = Array.from(node.querySelectorAll('input[type=file]'));
  return {
    text,
    staged: inputs.reduce((n, el) => n + ((el.files && el.files.length) || 0), 0),
  };
}
"""

# The viewer's name on their own profile: the heading, waited for first.
_OWN_NAME_HEADING_JS = r"""() => {
    const heading = document.querySelector('main h1');
    return ((heading && (heading.innerText || heading.textContent)) || '')
        .replace(/\s+/g, ' ').trim();
}"""
# Read only once the heading never showed (on 2026-11-08 /in/me/ showed none and
# every reply failed closed): the title LinkedIn serves with a profile,
# "(3) Name | LinkedIn", on a /in/ page. Text is the signal here, so the format
# is assumed: any other (a headline, another segment, another brand order)
# returns "", which the caller refuses.
_OWN_NAME_TITLE_JS = r"""() => {
    if (!/^\/in\/[^/]+\/?$/.test(location.pathname)) return '';
    const title = (document.title || '').replace(/\s+/g, ' ').trim()
        .match(/^(?:\(\d+\+?\) )?([^|]+?) \| LinkedIn$/);
    // A name is letters, apostrophes, dots, hyphens and spaces: a headline
    // after a dash, a middle dot, a comma or a colon is refused.
    const name = title ? title[1] : '';
    return /^[\p{L}\p{M}][\p{L}\p{M}'\u2019. -]*$/u.test(name)
        && !/ - /.test(name) ? name : '';
}"""
# How long the profile may take to show its heading before the title is read.
_OWN_NAME_WAIT_MS = 5000

_JOB_POSTER_TARGET_JS = r"""() => {
    // The hiring-team card on a job page: one compose link whose recipient
    // params name one profile, next to that profile's own link. Anything
    // else (no card, two posters, a link elsewhere on the page) is unresolved.
    const visible = element => {
        const visibility = element && getComputedStyle(element).visibility;
        return !!(
            element &&
            visibility !== 'hidden' &&
            visibility !== 'collapse' &&
            (element.offsetWidth || element.offsetHeight || element.getClientRects().length)
        );
    };
    const normalize = value => (value || '').replace(/\s+/g, ' ').trim();
    const recipientOf = href => {
        try {
            const url = new URL(href, window.location.href);
            const hostname = url.hostname.toLowerCase().replace(/\.$/, '');
            if (
                url.protocol !== 'https:' ||
                !/(^|\.)linkedin\.com$/.test(hostname) ||
                url.username || url.password || (url.port && url.port !== '443') ||
                url.hash || url.pathname !== '/messaging/compose/'
            ) {
                return null;
            }
            const values = [
                ...url.searchParams.getAll('recipient'),
                ...url.searchParams.getAll('profileUrn'),
            ].map(item => {
                const text = item.trim();
                const prefix = 'urn:li:fsd_profile:';
                const id = text.startsWith(prefix) ? text.slice(prefix.length) : text;
                return /^[A-Za-z0-9_-]+$/.test(id) ? id : null;
            });
            return values.length > 0 && values.every(v => v !== null && v === values[0])
                ? values[0]
                : null;
        } catch {
            return null;
        }
    };
    const main = document.querySelector('main');
    if (!main) return {status: 'unresolved'};
    const anchors = Array.from(main.querySelectorAll('a[href*="/messaging/compose/"]'))
        .filter(visible);
    if (anchors.length === 0) return {status: 'unavailable', pageUrl: window.location.href};
    if (anchors.length !== 1) return {status: 'unresolved', count: anchors.length};
    const anchor = anchors[0];
    const href = anchor.getAttribute('href') || anchor.href || '';
    const urn = recipientOf(href);
    if (!urn) return {status: 'unresolved'};
    // The poster's profile link: the closest ancestor of the compose link that
    // also holds exactly one /in/ link.
    let scope = anchor.parentElement;
    let profileLinks = [];
    for (let depth = 0; scope && scope !== main && depth < 8; depth += 1) {
        profileLinks = Array.from(scope.querySelectorAll('a[href*="/in/"]'));
        if (profileLinks.length > 0) break;
        scope = scope.parentElement;
    }
    const paths = new Set();
    let name = '';
    for (const link of profileLinks) {
        try {
            const url = new URL(link.getAttribute('href') || link.href || '', window.location.href);
            const match = /^\/in\/([^/?#]+)(?:\/.*)?$/.exec(url.pathname);
            if (!match) continue;
            paths.add(`/in/${match[1]}/`);
            const first = normalize((link.innerText || '').split('\n')[0]);
            if (first && (!name || first.length < name.length)) name = first;
        } catch {}
    }
    if (paths.size !== 1) return {status: 'unresolved', profiles: Array.from(paths)};
    return {
        status: 'resolved',
        pageUrl: window.location.href,
        composeHref: href,
        profileUrn: urn,
        profilePath: Array.from(paths)[0],
        displayName: name || null,
    };
}"""
_JOB_POSTER_TARGET_READY_JS = (
    "() => {"
    + 'const main = document.querySelector("main");'
    + 'return !!main && main.querySelectorAll(\'a[href*="/messaging/compose/"], a[href*="/in/"]\').length > 0;'
    + "}"
)
_JOB_POSTER_TARGET_TIMEOUT_MS = 10_000


# A ceiling, not a delay: the wait ends on the first participant link, so only a
# slowly hydrating page pays it. 10 s cut off an InMail whose sender link came late.
_THREAD_PARTICIPANT_TIMEOUT_MS = 30_000
# The ready check runs the whole participant scan: poll it, not on every frame.
_THREAD_PARTICIPANT_POLL_MS = 250

_THREAD_PARTICIPANT_JS = r"""(arg) => {
    // Who the open conversation is with. Two sources, in order:
    //  1. a profile linked from the page outside the message history and the
    //     composer (the thread header of a regular conversation);
    //  2. the sender links inside the history, minus the viewer's own, since
    //     an InMail thread links nothing in its header.
    // Several links to one profile are fine; two different profiles are not.
    const normalize = value => (value || '').replace(/\s+/g, ' ').trim();
    const ownName = normalize(arg.ownName).toLowerCase();
    const ownFirst = ownName.split(' ')[0] || '';
    const isOwn = text => {
        // A sender link names its profile by first name ("View Nicolas' profile")
        // or in full. A namesake gets dropped too, which then fails closed as
        // "no profile is linked" rather than picking the wrong one.
        const words = normalize(text).toLowerCase().split(/[^\p{L}\p{N}]+/u);
        return !!ownName && (
            normalize(text).toLowerCase().includes(ownName) || words.includes(ownFirst)
        );
    };
    // Identity links are read, not clicked, so hidden ones count too: the
    // sender link on a message is an accessibility link with no box of its own.
    const root = document.querySelector('main') || document.body;
    const groups = {header: new Map(), history: new Map()};
    let dropped = 0;
    let anchors = 0;
    for (const anchor of root.querySelectorAll('a[href*="/in/"]')) {
        anchors += 1;
        if (anchor.closest('form')) continue;
        let url;
        try {
            url = new URL(anchor.getAttribute('href') || anchor.href || '', window.location.href);
        } catch {
            continue;
        }
        const match = /^\/in\/([^/?#]+)(?:\/.*)?$/.exec(url.pathname);
        if (!match) continue;
        const path = `/in/${match[1]}/`;
        // A header link stacks the headline under the name; the name is line one.
        const text = normalize(
            (anchor.innerText || '').split('\n')[0] || anchor.getAttribute('aria-label') || ''
        );
        const inHistory = !!anchor.closest('[data-view-name="message-list-item"]');
        if (isOwn(text)) { dropped += 1; continue; }
        const group = inHistory ? groups.history : groups.header;
        const current = group.get(path);
        // The shortest text is the bare name; longer ones append a headline.
        if (current === undefined || (text && (!current || text.length < current.length))) {
            group.set(path, text);
        }
    }
    const describe = map => Array.from(map, ([path, name]) => ({path, name: name || null}));
    const header = describe(groups.header);
    const history = describe(groups.history);
    const found = header.length > 0 ? header : history;
    const source = header.length > 0 ? 'header' : 'history';
    if (found.length !== 1) {
        return {
            status: found.length === 0 ? 'none' : 'ambiguous',
            found, source, dropped, anchors,
        };
    }
    return {
        status: 'resolved', path: found[0].path, name: found[0].name,
        found, source, dropped, anchors,
    };
}"""

# Ready once the page links a profile that is not the viewer's own: an early link
# to the viewer alone ended the wait with nobody to reply to (/code-review of #11).
_THREAD_PARTICIPANT_READY_JS = (
    "(arg) => (" + _THREAD_PARTICIPANT_JS + ")(arg).found.length > 0"
)

_MESSAGE_COMPOSER_INSPECT_JS = r"""
    // Text is compared after collapsing whitespace: a message with line breaks
    // renders as separate blocks in the editor and in the sent bubble, so the
    // exact innerText is not stable even though the words are.
    const sameText = (left, right) =>
        (left || '').replace(/\s+/g, ' ').trim() ===
        (right || '').replace(/\s+/g, ' ').trim();
    const visible = element => {
        const visibility = element && getComputedStyle(element).visibility;
        return !!(
            element &&
            visibility !== 'hidden' &&
            visibility !== 'collapse' &&
            (element.offsetWidth || element.offsetHeight || element.getClientRects().length)
        );
    };
    const normalizeUrn = value => {
        const text = (value || '').trim();
        const prefix = 'urn:li:fsd_profile:';
        const identifier = text.startsWith(prefix) ? text.slice(prefix.length) : text;
        return /^[A-Za-z0-9_-]+$/.test(identifier) ? identifier : null;
    };
    const profilePath = value => {
        if (typeof value !== 'string' || /[\\\x00-\x1f\x7f]/.test(value)) {
            return null;
        }
        try {
            const url = new URL(value, window.location.href);
            const hostname = url.hostname.toLowerCase().replace(/\.$/, '');
            if (
                url.protocol !== 'https:' ||
                !/(^|\.)linkedin\.com$/.test(hostname) ||
                url.username ||
                url.password ||
                (url.port && url.port !== '443') ||
                url.hash
            ) {
                return null;
            }
            const match = /^\/in\/([^/?#]+)(?:\/.*)?$/.exec(url.pathname);
            return match ? `/in/${match[1]}/` : null;
        } catch {
            return null;
        }
    };
    const messageRoute = target => {
        try {
            const url = new URL(window.location.href);
            const hostname = url.hostname.toLowerCase().replace(/\.$/, '');
            if (
                url.protocol !== 'https:' ||
                !/(^|\.)linkedin\.com$/.test(hostname) ||
                url.username ||
                url.password ||
                (url.port && url.port !== '443') ||
                url.hash ||
                !(
                    url.pathname === '/messaging/compose/' ||
                    /^\/messaging\/thread\/(?:[A-Za-z0-9_=-]|%3[Dd])+\/$/.test(url.pathname)
                )
            ) {
                return null;
            }
            const values = [
                ...url.searchParams.getAll('recipient'),
                ...url.searchParams.getAll('profileUrn'),
            ];
            return values.every(value =>
                target.profileUrn === null || normalizeUrn(value) === target.profileUrn
            )
                ? url.href
                : null;
        } catch {
            return null;
        }
    };
    const inspect = target => {
        const editors = Array.from(
            document.querySelectorAll('[role="textbox"][contenteditable="true"]')
        ).filter(visible);
        if (editors.length !== 1) return {status: 'ambiguous_editor'};
        const editor = editors[0];
        const semanticAncestors = element => {
            const scopes = [];
            let ancestor = element.parentElement;
            while (ancestor) {
                if (ancestor.matches('form, dialog, [role="dialog"], main')) {
                    scopes.push(ancestor);
                }
                ancestor = ancestor.parentElement;
            }
            return scopes;
        };
        const localScopes = semanticAncestors(editor);
        if (localScopes.length === 0) return {status: 'missing_owner'};

        // The owner scopes the send confirmation, so it must contain the message
        // history as well as the editor: the compose overlay's dialog does; on a
        // conversation page the history sits beside the composer form, inside
        // main. Never wider than the innermost scope that holds both.
        const owner = localScopes.find(scope =>
            scope.matches('dialog, [role="dialog"]')
        ) || localScopes.find(scope =>
            scope.querySelector('[data-view-name="message-list-item"]')
        ) || localScopes[0];
        const outsideDraftAndHistory = element =>
            element !== editor &&
            !editor.contains(element) &&
            !element.closest('[data-view-name="message-list-item"]');
        const identityElements = selector => Array.from(new Set(
            localScopes.flatMap(scope => [
                ...(scope.matches(selector) ? [scope] : []),
                ...scope.querySelectorAll(selector),
            ])
        ));
        const paths = identityElements('a[href*="/in/"]')
            .filter(element => visible(element) && outsideDraftAndHistory(element))
            .map(anchor => profilePath(anchor.getAttribute('href') || anchor.href || ''));
        const urns = identityElements(
            '[data-profile-urn], [data-recipient-urn]'
        ).filter(
            element => visible(element) && outsideDraftAndHistory(element)
        ).flatMap(element =>
            ['data-profile-urn', 'data-recipient-urn']
                .filter(name => element.hasAttribute(name))
                .map(name => normalizeUrn(element.getAttribute(name)))
        );
        if (
            paths.some(path => path !== target.profilePath) ||
            urns.some(urn => target.profileUrn !== null && urn !== target.profileUrn)
        ) {
            return {status: 'recipient_mismatch'};
        }

        const submitButtons = scope => Array.from(
            scope.querySelectorAll(
                'button[type="submit"], button[data-control-name="send"]'
            )
        ).filter(button =>
            visible(button) &&
            !button.closest('[data-view-name="message-list-item"]')
        );
        const localScope = localScopes.find(scope => submitButtons(scope).length > 0)
            || localScopes[0];
        const buttons = submitButtons(localScope);
        return {
            status: 'valid',
            editor,
            ancestorChain: localScopes,
            localScope,
            owner,
            buttons,
            active: document.activeElement === editor,
            empty: !(editor.innerText || '').replace(/\s+/g, ' ').trim(),
            messageRoute: messageRoute(target),
        };
    };
"""

_MESSAGE_COMPOSER_OWNER_JS = (
    "(arg) => {"
    + _MESSAGE_COMPOSER_INSPECT_JS
    + """
        const target = arg.target;
        const state = inspect(target);
        if (
            state.status !== 'valid' ||
            state.messageRoute !== arg.expectedRoute ||
            !state.owner.isConnected ||
            !state.editor.isConnected ||
            !state.owner.contains(state.editor) ||
            state.buttons.length !== 1
        ) {
            return null;
        }
        const button = state.buttons[0];
        if (
            !button.isConnected ||
            !state.localScope.contains(button) ||
            (button.form !== null && !state.ancestorChain.includes(button.form))
        ) {
            return null;
        }
        state.owner.__linkedinMcpComposer = {
            editor: state.editor,
            ancestorChain: state.ancestorChain,
            button,
            localScope: state.localScope,
            profilePath: target.profilePath,
            profileUrn: target.profileUrn,
            route: arg.expectedRoute,
            ownedMessage: null,
        };
        return state.owner;
    }"""
)

# What a read of the thread counts: the page's text, and the editors' to take back out
# (a composer can hold the unsent text, and LinkedIn restores a draft on reload).
_THREAD_TEXT_JS = r"""() => ({
    main: document.querySelector('main')?.innerText || '',
    editors: Array.from(
        document.querySelectorAll('main [contenteditable="true"]')
    ).map(editor => editor.innerText || ''),
})"""
# A click or the dialog's answer can start the send just before the reload, and a load
# behind it loses it: time for it to leave.
_THREAD_SETTLE_SECONDS = 5.0
# A reloaded conversation took up to 13 s to show its messages (trace of 2026-11-05).
_THREAD_READ_SECONDS = 20.0
# The count before a send: the composer renders before the messages, so it waits until
# the page's text has held this long, within the cap.
# ponytail: a history later than this undercounts, and only a repeated text feels it.
_THREAD_STABLE_SECONDS = 3.0
_THREAD_STABLE_CAP_SECONDS = 15.0
# A compose page moves to its thread's route once the message leaves.
_THREAD_ROUTE_SECONDS = 5.0
_CONTACT_DIALOG_TIMEOUT_MS = 3000

_MESSAGE_CONFIRMATION_PREPARE_JS = (
    "(arg) => {"
    + _MESSAGE_COMPOSER_INSPECT_JS
    + r"""
        const composer = inspect(arg);
        const pinned = arg.owner?.__linkedinMcpComposer;
        if (
            composer.status !== 'valid' ||
            composer.messageRoute !== pinned?.route ||
            !pinned ||
            composer.owner !== arg.owner ||
            composer.editor !== pinned.editor ||
            composer.ancestorChain.length !== pinned.ancestorChain.length ||
            composer.ancestorChain.some(
                (scope, index) => scope !== pinned.ancestorChain[index]
            ) ||
            composer.localScope !== pinned.localScope ||
            composer.buttons.length !== 1 ||
            composer.buttons[0] !== pinned.button ||
            pinned.button.disabled ||
            (pinned.button.getAttribute('aria-disabled') || '').toLowerCase()
                === 'true' ||
            !arg.owner.isConnected ||
            !pinned.editor.isConnected ||
            !arg.owner.contains(pinned.editor) ||
            document.activeElement !== pinned.editor ||
            pinned.ownedMessage !== arg.expected ||
            !sameText(pinned.editor.innerText || pinned.editor.textContent, arg.expected)
        ) {
            return null;
        }

        const counter = (arg.owner.__linkedinMcpConfirmationCounter || 0) + 1;
        arg.owner.__linkedinMcpConfirmationCounter = counter;
        const token = String(counter);
        const marker = document.createElement('span');
        marker.hidden = true;
        marker.setAttribute('data-linkedin-mcp-confirmation', token);
        marker.setAttribute('data-linkedin-mcp-invalid', 'false');
        arg.owner.appendChild(marker);
        pinned.editor.setAttribute('data-linkedin-mcp-editor', token);
        const state = {
            owner: arg.owner,
            editor: pinned.editor,
            expected: arg.expected,
            baseline: new Set(),
            candidates: new Map(),
            invalid: false,
        };
        const exactUnit = (node, requireVisible) => {
            if (requireVisible && !visible(node)) return false;
            const elements = [node, ...node.querySelectorAll('*')].filter(
                element => !requireVisible || visible(element)
            );
            const matches = elements.filter(
                element => sameText(element.innerText, state.expected)
            );
            const smallest = matches.filter(
                element => !matches.some(
                    other => other !== element && element.contains(other)
                )
            );
            return smallest.length === 1;
        };
        const remember = node => {
            if (!(node instanceof Element)) return;
            const items = [
                ...(node.matches('[data-view-name="message-list-item"]')
                    ? [node]
                    : []),
                ...node.querySelectorAll('[data-view-name="message-list-item"]'),
            ];
            for (const item of items) {
                if (state.baseline.has(item)) continue;
                if (!state.candidates.has(item)) {
                    item.setAttribute('data-linkedin-mcp-candidate', token);
                    state.candidates.set(item, {
                        transitioned: false,
                        matched: false,
                    });
                }
            }
        };
        const refresh = () => {
            for (const [node, candidate] of state.candidates) {
                if (
                    node.isConnected &&
                    state.owner.contains(node) &&
                    exactUnit(node, true)
                ) {
                    candidate.matched = true;
                    node.setAttribute('data-linkedin-mcp-matched', token);
                }
                if (candidate.matched && !node.isConnected) {
                    state.invalid = true;
                    marker.setAttribute('data-linkedin-mcp-invalid', 'true');
                }
            }
            if (
                Array.from(state.candidates.values()).filter(
                    candidate => candidate.matched
                ).length > 1
            ) {
                state.invalid = true;
                marker.setAttribute('data-linkedin-mcp-invalid', 'true');
            }
        };
        state.observer = new MutationObserver(records => {
            for (const record of records) {
                if (record.type !== 'childList') continue;
                for (const node of record.addedNodes) remember(node);
                for (const removed of record.removedNodes) {
                    if (!(removed instanceof Element)) continue;
                    if (removed === state.editor || removed.contains(state.editor)) {
                        state.invalid = true;
                        marker.setAttribute('data-linkedin-mcp-invalid', 'true');
                    }
                    for (const [candidate] of state.candidates) {
                        if (
                            (removed === candidate || removed.contains(candidate)) &&
                            exactUnit(candidate, false)
                        ) {
                            state.invalid = true;
                            marker.setAttribute(
                                'data-linkedin-mcp-invalid', 'true'
                            );
                        }
                    }
                }
            }
            for (const record of records) {
                if (
                    record.type !== 'attributes' ||
                    !state.candidates.has(record.target)
                ) {
                    continue;
                }
                const before = (record.oldValue || '').trim();
                const after = (
                    record.target.getAttribute('data-event-urn') || ''
                ).trim();
                if (before && after && before !== after) {
                    state.candidates.get(record.target).transitioned = true;
                    record.target.setAttribute(
                        'data-linkedin-mcp-transitioned', token
                    );
                }
            }
            refresh();
        });
        state.baseline = new Set(
            document.querySelectorAll('[data-view-name="message-list-item"]')
        );
        state.observer.observe(state.owner, {
            attributes: true,
            attributeFilter: ['data-event-urn'],
            attributeOldValue: true,
            childList: true,
            subtree: true,
        });
        if (!arg.owner.__linkedinMcpConfirmations) {
            arg.owner.__linkedinMcpConfirmations = new Map();
        }
        arg.owner.__linkedinMcpConfirmations.set(token, state);
        return token;
    }"""
)

_MESSAGE_CONFIRMATION_READY_JS = (
    "(arg) => {"
    + _MESSAGE_COMPOSER_INSPECT_JS
    + r"""
        if (!arg.owner?.isConnected) return false;
        const markers = Array.from(
            arg.owner.querySelectorAll('[data-linkedin-mcp-confirmation]')
        ).filter(
            marker => marker.getAttribute('data-linkedin-mcp-confirmation') === arg.token
        );
        if (
            markers.length !== 1 ||
            markers[0].getAttribute('data-linkedin-mcp-invalid') !== 'false'
        ) {
            return false;
        }
        const composer = inspect(arg);
        if (
            composer.status !== 'valid' ||
            composer.messageRoute === null ||
            composer.owner !== arg.owner ||
            composer.buttons.length !== 1 ||
            composer.editor.getAttribute('data-linkedin-mcp-editor') !== arg.token
        ) {
            return false;
        }
        const exactVisibleUnit = node => {
            if (!visible(node)) return false;
            const elements = [node, ...node.querySelectorAll('*')].filter(visible);
            const matches = elements.filter(
                element => sameText(element.innerText, arg.expected)
            );
            return matches.filter(
                element => !matches.some(
                    other => other !== element && element.contains(other)
                )
            ).length === 1;
        };
        const candidates = Array.from(
            arg.owner.querySelectorAll('[data-linkedin-mcp-candidate]')
        ).filter(node =>
            node.getAttribute('data-linkedin-mcp-candidate') === arg.token &&
            node.getAttribute('data-linkedin-mcp-matched') === arg.token &&
            node.getAttribute('data-linkedin-mcp-transitioned') === arg.token &&
            (node.getAttribute('data-event-urn') || '').trim() &&
            exactVisibleUnit(node)
        );
        return candidates.length === 1;
    }"""
)

_MESSAGE_CONFIRMATION_DISPOSE_JS = r"""arg => {
    const confirmations = arg.owner?.__linkedinMcpConfirmations;
    const state = confirmations?.get(arg.token);
    if (state?.observer) state.observer.disconnect();
    confirmations?.delete(arg.token);
    for (const element of arg.owner?.querySelectorAll(
        '[data-linkedin-mcp-candidate], [data-linkedin-mcp-editor], '
        + '[data-linkedin-mcp-confirmation]'
    ) || []) {
        for (const attribute of [
            'data-linkedin-mcp-candidate',
            'data-linkedin-mcp-matched',
            'data-linkedin-mcp-transitioned',
            'data-linkedin-mcp-editor',
        ]) {
            if (element.getAttribute(attribute) === arg.token) {
                element.removeAttribute(attribute);
            }
        }
        if (element.getAttribute('data-linkedin-mcp-confirmation') === arg.token) {
            element.remove();
        }
    }
}"""

_MESSAGE_COMPOSER_DISPOSE_JS = r"""owner => {
    const confirmations = owner?.__linkedinMcpConfirmations;
    for (const state of confirmations?.values() || []) {
        if (state?.observer) state.observer.disconnect();
    }
    confirmations?.clear();
    if (owner) {
        delete owner.__linkedinMcpConfirmations;
        delete owner.__linkedinMcpComposer;
    }
    for (const element of owner?.querySelectorAll(
        '[data-linkedin-mcp-candidate], [data-linkedin-mcp-editor], '
        + '[data-linkedin-mcp-confirmation]'
    ) || []) {
        element.removeAttribute('data-linkedin-mcp-candidate');
        element.removeAttribute('data-linkedin-mcp-matched');
        element.removeAttribute('data-linkedin-mcp-transitioned');
        element.removeAttribute('data-linkedin-mcp-editor');
        if (element.hasAttribute('data-linkedin-mcp-confirmation')) element.remove();
    }
}"""

_MESSAGE_COMPOSER_STATE_JS = (
    "(target) => {"
    + _MESSAGE_COMPOSER_INSPECT_JS
    + """
        const state = inspect(target);
        return {
            status: state.status,
            active: state.active === true,
            empty: state.empty === true,
            submitCount: state.buttons ? state.buttons.length : 0,
            submitUsable: state.buttons?.length === 1 &&
                !state.buttons[0].disabled &&
                (state.buttons[0].getAttribute('aria-disabled') || '').toLowerCase()
                    !== 'true',
        };
    }"""
)

_MESSAGE_COMPOSER_READY_JS = (
    "(target) => {"
    + _MESSAGE_COMPOSER_INSPECT_JS
    + """
        return inspect(target).status === 'valid';
    }"""
)

_MESSAGE_COMPOSER_FOCUS_JS = (
    "(target) => {"
    + _MESSAGE_COMPOSER_INSPECT_JS
    + """
        const state = inspect(target);
        if (state.status !== 'valid') return false;
        state.editor.focus();
        return state.editor.isConnected && document.activeElement === state.editor;
    }"""
)

_MESSAGE_COMPOSER_PINNED_JS = r"""
    // Text is compared after collapsing whitespace: a message with line breaks
    // renders as separate blocks in the editor and in the sent bubble, so the
    // exact innerText is not stable even though the words are.
    const sameText = (left, right) =>
        (left || '').replace(/\s+/g, ' ').trim() ===
        (right || '').replace(/\s+/g, ' ').trim();
    const visible = element => {
        const visibility = element && getComputedStyle(element).visibility;
        return !!(
            element &&
            visibility !== 'hidden' &&
            visibility !== 'collapse' &&
            (element.offsetWidth || element.offsetHeight || element.getClientRects().length)
        );
    };
    const normalizeUrn = value => {
        const text = (value || '').trim();
        const prefix = 'urn:li:fsd_profile:';
        const identifier = text.startsWith(prefix) ? text.slice(prefix.length) : text;
        return /^[A-Za-z0-9_-]+$/.test(identifier) ? identifier : null;
    };
    const profilePath = value => {
        if (typeof value !== 'string' || /[\\\x00-\x1f\x7f]/.test(value)) {
            return null;
        }
        try {
            const url = new URL(value, window.location.href);
            const hostname = url.hostname.toLowerCase().replace(/\.$/, '');
            if (
                url.protocol !== 'https:' ||
                !/(^|\.)linkedin\.com$/.test(hostname) ||
                url.username ||
                url.password ||
                (url.port && url.port !== '443') ||
                url.hash
            ) {
                return null;
            }
            const match = /^\/in\/([^/?#]+)(?:\/.*)?$/.exec(url.pathname);
            return match ? `/in/${match[1]}/` : null;
        } catch {
            return null;
        }
    };
    const messageRoute = target => {
        try {
            const url = new URL(window.location.href);
            const hostname = url.hostname.toLowerCase().replace(/\.$/, '');
            if (
                url.protocol !== 'https:' ||
                !/(^|\.)linkedin\.com$/.test(hostname) ||
                url.username ||
                url.password ||
                (url.port && url.port !== '443') ||
                url.hash ||
                !(
                    url.pathname === '/messaging/compose/' ||
                    /^\/messaging\/thread\/(?:[A-Za-z0-9_=-]|%3[Dd])+\/$/.test(url.pathname)
                )
            ) {
                return null;
            }
            const values = [
                ...url.searchParams.getAll('recipient'),
                ...url.searchParams.getAll('profileUrn'),
            ];
            return values.every(value =>
                target.profileUrn === null || normalizeUrn(value) === target.profileUrn
            )
                ? url.href
                : null;
        } catch {
            return null;
        }
    };
    const semanticAncestors = element => {
        const scopes = [];
        let ancestor = element?.parentElement;
        while (ancestor) {
            if (ancestor.matches('form, dialog, [role="dialog"], main')) {
                scopes.push(ancestor);
            }
            ancestor = ancestor.parentElement;
        }
        return scopes;
    };
    const identitiesMatch = (scopes, editor, target) => {
        const outsideDraftAndHistory = element =>
            element !== editor &&
            !editor.contains(element) &&
            !element.closest('[data-view-name="message-list-item"]');
        const identityElements = selector => Array.from(new Set(
            scopes.flatMap(scope => [
                ...(scope.matches(selector) ? [scope] : []),
                ...scope.querySelectorAll(selector),
            ])
        ));
        const paths = identityElements('a[href*="/in/"]')
            .filter(element => visible(element) && outsideDraftAndHistory(element))
            .map(anchor => profilePath(anchor.getAttribute('href') || anchor.href || ''));
        const urns = identityElements(
            '[data-profile-urn], [data-recipient-urn]'
        ).filter(
            element => visible(element) && outsideDraftAndHistory(element)
        ).flatMap(element =>
            ['data-profile-urn', 'data-recipient-urn']
                .filter(name => element.hasAttribute(name))
                .map(name => normalizeUrn(element.getAttribute(name)))
        );
        return !(
            paths.some(path => path !== target.profilePath) ||
            urns.some(urn => target.profileUrn !== null && urn !== target.profileUrn)
        );
    };
    const validatePinned = (target, requireEnabled = true) => {
        const pinned = owner?.__linkedinMcpComposer;
        if (
            !pinned ||
            pinned.profilePath !== target.profilePath ||
            pinned.profileUrn !== target.profileUrn ||
            messageRoute(target) !== pinned.route
        ) {
            return null;
        }
        const {editor, ancestorChain, button, localScope} = pinned;
        const currentChain = semanticAncestors(editor);
        if (
            !owner.isConnected ||
            !editor?.isConnected ||
            !button?.isConnected ||
            !localScope?.isConnected ||
            !Array.isArray(ancestorChain) ||
            currentChain.length !== ancestorChain.length ||
            currentChain.some((scope, index) => scope !== ancestorChain[index]) ||
            !currentChain.includes(owner) ||
            !currentChain.includes(localScope) ||
            !owner.contains(editor) ||
            !owner.contains(localScope) ||
            !localScope.contains(button) ||
            (button.form !== null && !currentChain.includes(button.form)) ||
            !visible(editor) ||
            !visible(button) ||
            !editor.matches('[role="textbox"][contenteditable="true"]') ||
            !identitiesMatch(currentChain, editor, target)
        ) {
            return null;
        }
        const buttons = Array.from(localScope.querySelectorAll(
            'button[type="submit"], button[data-control-name="send"]'
        )).filter(candidate =>
            visible(candidate) &&
            !candidate.closest('[data-view-name="message-list-item"]')
        );
        if (
            buttons.length !== 1 ||
            buttons[0] !== button ||
            (requireEnabled && (
                button.disabled ||
                (button.getAttribute('aria-disabled') || '').toLowerCase() === 'true'
            ))
        ) {
            return null;
        }
        return pinned;
    };
"""

_MESSAGE_COMPOSER_WRITE_JS = (
    "(owner, arg) => {"
    + _MESSAGE_COMPOSER_PINNED_JS
    + r"""
        let pinned = validatePinned(arg, false);
        if (!pinned) return 'invalid';
        const {editor} = pinned;
        if ((editor.innerText || '').replace(/\s+/g, ' ').trim()) {
            return 'occupied';
        }
        editor.focus();
        pinned = validatePinned(arg, false);
        if (!pinned || document.activeElement !== editor) return 'invalid';
        if ((editor.innerText || '').replace(/\s+/g, ' ').trim()) {
            return 'occupied';
        }
        if (
            typeof document.queryCommandSupported !== 'function' ||
            !document.queryCommandSupported('insertText') ||
            typeof document.execCommand !== 'function'
        ) {
            return 'unsupported';
        }
        // Line breaks are typed as paragraph breaks, what LinkedIn's composer
        // does on Shift+Enter, so that Enter-to-send never fires and the sent
        // message keeps its lines. execCommand emits input events like typing.
        const lines = arg.message.split('\n');
        let inserted = true;
        lines.forEach((line, index) => {
            if (index > 0 && inserted) {
                inserted = document.execCommand('insertParagraph', false) && inserted;
            }
            if (line && inserted) {
                inserted = document.execCommand('insertText', false, line) && inserted;
            }
        });
        if (sameText(editor.innerText || editor.textContent, arg.message)) {
            pinned.ownedMessage = arg.message;
        }
        if (inserted !== true) return 'unsupported';
        pinned = validatePinned(arg, false);
        if (
            !pinned ||
            document.activeElement !== editor ||
            pinned.ownedMessage !== arg.message ||
            !sameText(editor.innerText || editor.textContent, arg.message)
        ) {
            return 'invalid';
        }
        return 'written';
    }"""
)

_MESSAGE_COMPOSER_PREVIEW_JS = (
    "(owner, arg) => {"
    + _MESSAGE_COMPOSER_PINNED_JS
    + r"""
        const pinned = validatePinned(arg, false);
        if (!pinned || pinned.ownedMessage !== arg.message) return null;
        return pinned.editor.innerText || pinned.editor.textContent || '';
    }"""
)

_MESSAGE_COMPOSER_SUBMIT_READY_JS = (
    "(owner, arg) => {"
    + _MESSAGE_COMPOSER_PINNED_JS
    + r"""
        const pinned = validatePinned(arg, false);
        if (
            !pinned ||
            document.activeElement !== pinned.editor ||
            pinned.ownedMessage !== arg.message ||
            !sameText(pinned.editor.innerText || pinned.editor.textContent, arg.message)
        ) {
            return 'invalid';
        }
        return pinned.button.disabled ||
            (pinned.button.getAttribute('aria-disabled') || '').toLowerCase() === 'true'
            ? 'disabled'
            : 'ready';
    }"""
)

_MESSAGE_COMPOSER_CLEANUP_JS = r"""(owner, arg) => {
    // Text is compared after collapsing whitespace: a message with line breaks
    // renders as separate blocks in the editor and in the sent bubble, so the
    // exact innerText is not stable even though the words are.
    const sameText = (left, right) =>
        (left || '').replace(/\s+/g, ' ').trim() ===
        (right || '').replace(/\s+/g, ' ').trim();
    const pinned = owner?.__linkedinMcpComposer;
    if (!pinned || pinned.ownedMessage !== arg.message) return false;
    const {editor, ancestorChain} = pinned;
    const currentChain = [];
    let ancestor = editor?.parentElement;
    while (ancestor) {
        if (ancestor.matches('form, dialog, [role="dialog"], main')) {
            currentChain.push(ancestor);
        }
        ancestor = ancestor.parentElement;
    }
    if (
        !owner.isConnected ||
        !editor?.isConnected ||
        !Array.isArray(ancestorChain) ||
        currentChain.length !== ancestorChain.length ||
        currentChain.some((scope, index) => scope !== ancestorChain[index]) ||
        !currentChain.includes(owner) ||
        !owner.contains(editor) ||
        !sameText(editor.innerText || editor.textContent, arg.message)
    ) {
        return false;
    }
    pinned.ownedMessage = null;
    editor.replaceChildren();
    editor.dispatchEvent(new InputEvent('input', {
        bubbles: true,
        composed: true,
        data: null,
        inputType: 'deleteContentBackward',
    }));
    return true;
}"""

_MESSAGE_COMPOSER_SUBMIT_JS = (
    "(owner, arg) => {"
    + _MESSAGE_COMPOSER_PINNED_JS
    + r"""
        const pinned = validatePinned(arg);
        if (
            !pinned ||
            document.activeElement !== pinned.editor ||
            pinned.ownedMessage !== arg.message ||
            !sameText(pinned.editor.innerText || pinned.editor.textContent, arg.message)
        ) {
            return 'invalid';
        }
        pinned.button.click();
        return 'clicked';
    }"""
)

_LINKEDIN_MESSAGE_HOST_RE = re.compile(r"^(?:[a-z0-9-]+\.)*linkedin\.com$")
_PROFILE_PATH_RE = re.compile(r"^/in/[^/?#]+/$")
# A thread id is base64url and keeps its padding literally. Measured live:
# /messaging/thread/2-ZDBkMjZiY2Ut...XzEwMA==/ is what LinkedIn redirects an
# existing conversation to, and rejecting it stopped every send to a member
# the account had already written to. Only '=' is added, raw or escaped as
# '%3D' (how a reply opens it, as get_conversation does): any other '%' would
# readmit an encoded slash and let one path pose as another. The two JS copies
# in messageRoute match this pattern. The id identifies nobody on its own, and
# the recipient is proven by the composer rather than this path.
_MESSAGE_THREAD_PATH_RE = re.compile(r"^/messaging/thread/(?:[A-Za-z0-9_=-]|%3[Dd])+/$")
_ESCAPED_PADDING_RE = re.compile(r"%3[Dd]")


def _same_thread_route(left: str, right: str) -> bool:
    """Two thread URLs or paths that differ only in ``=`` against ``%3D``.

    Only that escape: any other one (``%2F``) still makes a different route.
    """
    return _ESCAPED_PADDING_RE.sub("=", left) == _ESCAPED_PADDING_RE.sub("=", right)


_PROFILE_URN_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_PROFILE_URN_PREFIX = "urn:li:fsd_profile:"


def _invalid_attachments_reason(paths: list[str]) -> str | None:
    """Refuse an attachment list before a browser is touched."""
    if not paths:
        return None
    if len(paths) > _ATTACHMENT_MAX_FILES:
        return f"at most {_ATTACHMENT_MAX_FILES} files can be attached at once."
    total = 0
    for path in paths:
        if not isinstance(path, str) or not os.path.isabs(path):
            return "each attachment must be an absolute file path."
        if not os.path.isfile(path):
            return f"no such file: {path}"
        suffix = os.path.splitext(path)[1].lower()
        if suffix not in _ATTACHMENT_SUFFIXES:
            return (
                f"{suffix or 'that file type'} is not an allowed attachment "
                f"({', '.join(sorted(_ATTACHMENT_SUFFIXES))})."
            )
        total += os.path.getsize(path)
    if total > _ATTACHMENT_MAX_BYTES:
        return (
            f"the attachments total {total} bytes, over the "
            f"{_ATTACHMENT_MAX_BYTES} byte limit."
        )
    return None


@dataclass(frozen=True)
class _ProfileMessageTarget:
    profile_path: str
    profile_urn: (
        str | None
    )  # None for a thread reply: the route, not a URN, is the boundary
    compose_url: str
    display_name: str | None


@dataclass(frozen=True)
class _ProfileMessageTargetResolution:
    status: Literal["resolved", "unavailable", "failed"]
    target: _ProfileMessageTarget | None = None


def _safe_linkedin_url(value: str, *, base: str | None = None) -> ParseResult | None:
    """Parse an HTTPS LinkedIn URL without credentials or an ambiguous origin."""
    if (
        not isinstance(value, str)
        or not value.strip()
        or "\\" in value
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        return None
    candidate = urljoin(base, value.strip()) if base else value.strip()
    try:
        parsed = urlparse(candidate)
        port = parsed.port
    except ValueError:
        return None
    hostname = (parsed.hostname or "").lower().removesuffix(".")
    if (
        parsed.scheme != "https"
        or not _LINKEDIN_MESSAGE_HOST_RE.fullmatch(hostname)
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
        or parsed.fragment
    ):
        return None
    return parsed


def _normalize_profile_urn(value: str | None) -> str | None:
    """Return the identifier carried by a profile URN or raw recipient value."""
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if candidate.startswith(_PROFILE_URN_PREFIX):
        candidate = candidate[len(_PROFILE_URN_PREFIX) :]
    return candidate if _PROFILE_URN_RE.fullmatch(candidate) else None


def _profile_path_from_url(value: str) -> str | None:
    parsed = _safe_linkedin_url(value)
    # LinkedIn appends this to every profile it serves since 2026-10-15; any
    # other query still fails closed.
    if parsed is not None and parsed.query == "isSelfProfile=false":
        parsed = parsed._replace(query="")
        value = parsed.geturl()
    if parsed is None or parsed.query or not _PROFILE_PATH_RE.fullmatch(parsed.path):
        return None
    try:
        username = normalize_person_identifier(value)
    except LinkedInScraperException:
        return None
    canonical_path = urlparse(person_profile_url(username, "/")).path
    return parsed.path if parsed.path == canonical_path else None


def _profile_urn_from_compose_url(value: str, *, base: str | None = None) -> str | None:
    parsed = _safe_linkedin_url(value, base=base)
    if parsed is None or parsed.path != "/messaging/compose/":
        return None
    params = parse_qs(parsed.query, keep_blank_values=True)
    identifiers: set[str] = set()
    for key in ("recipient", "profileUrn"):
        values = params.get(key, [])
        normalized = [_normalize_profile_urn(item) for item in values]
        if any(item is None for item in normalized):
            return None
        identifiers.update(item for item in normalized if item is not None)
    if len(identifiers) != 1:
        return None
    return identifiers.pop()


def _message_page_url_is_safe(value: str, profile_urn: str | None) -> bool:
    """Accept only a compose or thread route whose recipient params match the URN.

    A None URN belongs to a thread reply, which pins its exact route instead and
    never calls this; it is refused here rather than treated as "any recipient".
    """
    parsed = _safe_linkedin_url(value)
    if parsed is None or profile_urn is None:
        return False

    params = parse_qs(parsed.query, keep_blank_values=True)
    recipient_values = [
        item for key in ("recipient", "profileUrn") for item in params.get(key, [])
    ]
    if parsed.path != "/messaging/compose/" and not _MESSAGE_THREAD_PATH_RE.fullmatch(
        parsed.path
    ):
        return False
    return all(_normalize_profile_urn(item) == profile_urn for item in recipient_values)


class MessageSender:
    """Compose and send messages through LinkedIn's browser UI."""

    def __init__(self, session: ScrapingSession, navigator: PageNavigator):
        self._session = session
        self._navigator = navigator
        self._page = session.page
        self._own_name: str | None = None

    async def _read_profile_message_target(self) -> _ProfileMessageTargetResolution:
        """Resolve one recipient-specific top-card compose action after settling."""
        try:
            await self._page.wait_for_function(
                _PROFILE_MESSAGE_TARGET_READY_JS,
                timeout=_PROFILE_MESSAGE_TARGET_TIMEOUT_MS,
            )
        except PlaywrightTimeoutError:
            pass
        except Exception:
            logger.debug("Could not wait for the profile Message action", exc_info=True)

        try:
            data = await self._page.evaluate(_PROFILE_MESSAGE_TARGET_JS)
        except Exception:
            logger.debug("Could not inspect the profile Message action", exc_info=True)
            return _ProfileMessageTargetResolution("failed")
        if not isinstance(data, dict):
            return _ProfileMessageTargetResolution("failed")
        if data.get("status") == "unavailable":
            page_url = data.get("pageUrl")
            if (
                not isinstance(page_url, str)
                or _profile_path_from_url(page_url) is None
            ):
                return _ProfileMessageTargetResolution("failed")
            return _ProfileMessageTargetResolution("unavailable")
        if data.get("status") != "resolved":
            return _ProfileMessageTargetResolution("failed")

        page_url = data.get("pageUrl")
        compose_hrefs = data.get("composeHrefs")
        if not isinstance(page_url, str) or not isinstance(compose_hrefs, list):
            return _ProfileMessageTargetResolution("failed")
        profile_path = _profile_path_from_url(page_url)
        if profile_path is None:
            return _ProfileMessageTargetResolution("failed")
        if len(compose_hrefs) != 1 or not isinstance(compose_hrefs[0], str):
            return _ProfileMessageTargetResolution("failed")

        parsed_compose = _safe_linkedin_url(compose_hrefs[0], base=page_url)
        if parsed_compose is None:
            return _ProfileMessageTargetResolution("failed")
        compose_url = parsed_compose.geturl()
        profile_urn = _profile_urn_from_compose_url(compose_url)
        if profile_urn is None:
            return _ProfileMessageTargetResolution("failed")

        display_name = data.get("displayName")
        if not isinstance(display_name, str) or not display_name.strip():
            display_name = None
        else:
            display_name = display_name.strip()
        return _ProfileMessageTargetResolution(
            "resolved",
            _ProfileMessageTarget(
                profile_path=profile_path,
                profile_urn=profile_urn,
                compose_url=compose_url,
                display_name=display_name,
            ),
        )

    async def _resolve_message_compose_href(self) -> str | None:
        """Return an unambiguous recipient-specific top-card compose URL."""
        resolution = await self._read_profile_message_target()
        return resolution.target.compose_url if resolution.target else None

    async def _wait_for_message_surface(
        self, target: _ProfileMessageTarget
    ) -> Literal["composer"] | None:
        """Wait for one editor with no contradictory local recipient identity."""
        if await self._wait_for_message_composer(target):
            return "composer"
        return None

    async def _wait_for_message_composer(self, target: _ProfileMessageTarget) -> bool:
        """Wait for the complete verified LinkedIn composer state to settle."""
        try:
            await self._page.wait_for_function(
                _MESSAGE_COMPOSER_READY_JS,
                arg=self._message_target_argument(target),
            )
        except PlaywrightTimeoutError:
            return False
        except Exception:
            logger.debug("Could not wait for the message editor", exc_info=True)
            return False
        return True

    async def _resolve_message_compose_box(self) -> Any | None:
        """Resolve the editor only when exactly one visible candidate exists."""
        locator = self._page.locator(f"{_MESSAGING_COMPOSE_SELECTOR}:visible")
        try:
            if await locator.count() != 1:
                return None
        except Exception:
            logger.debug("Could not count message editor candidates", exc_info=True)
            return None
        return locator.first

    @staticmethod
    def _message_target_argument(
        target: _ProfileMessageTarget,
    ) -> dict[str, str | bool | None]:
        return {
            "profilePath": target.profile_path,
            "profileUrn": target.profile_urn,
        }

    async def _read_message_composer_state(
        self, target: _ProfileMessageTarget
    ) -> dict[str, Any]:
        """Inspect the unique editor and reject contradictory local identity."""
        state = await self._page.evaluate(
            _MESSAGE_COMPOSER_STATE_JS,
            self._message_target_argument(target),
        )
        return state if isinstance(state, dict) else {"status": "invalid"}

    async def _focus_verified_message_editor(
        self, target: _ProfileMessageTarget
    ) -> bool:
        """Focus the same editor after local contradiction checks."""
        focused = await pacer.evaluate(
            self._page,
            _MESSAGE_COMPOSER_FOCUS_JS,
            self._message_target_argument(target),
            kind="key",
        )
        return focused is True

    async def _write_verified_message(
        self,
        message: str,
        *,
        target: _ProfileMessageTarget,
        owner: Any,
    ) -> str:
        """Insert text synchronously into the pinned local editor."""
        result = await pacer.evaluate(
            owner,
            _MESSAGE_COMPOSER_WRITE_JS,
            {**self._message_target_argument(target), "message": message},
            kind="key",
        )
        return result if result in {"written", "occupied", "unsupported"} else "invalid"

    async def _wait_for_verified_submit(
        self,
        message: str,
        *,
        target: _ProfileMessageTarget,
        owner: Any,
    ) -> bool:
        """Wait briefly for the exact pinned submit button to become active."""
        deadline = time.monotonic() + _MESSAGE_SUBMIT_READY_TIMEOUT_MS / 1_000
        argument = {**self._message_target_argument(target), "message": message}
        while True:
            try:
                state = await owner.evaluate(
                    _MESSAGE_COMPOSER_SUBMIT_READY_JS, argument
                )
                if state == "ready":
                    return True
                if state != "disabled":
                    return False
            except Exception:
                logger.debug(
                    "Could not wait for the pinned submit button", exc_info=True
                )
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(0.05, remaining))

    async def _attach_files_to_composer(
        self,
        paths: list[str],
        *,
        owner: Any,
    ) -> str:
        """Put files on the one file input that belongs to the verified composer.

        The input is resolved inside the pinned owner node, never on the page at large:
        the whole point of the owner is that everything typed or attached lands in the
        conversation whose recipient was verified. A composer exposing no single usable
        input fails closed rather than guessing.
        """
        element = owner.as_element()
        if element is None:
            return "owner_lost"
        try:
            inputs = await element.query_selector_all("input[type=file]")
        except Exception:
            logger.debug("Could not look for a file input", exc_info=True)
            return "failed"
        if not inputs:
            return "no_input"
        described: list[tuple[Any, str]] = []
        for handle in inputs:
            parts = []
            for attribute in ("accept", "id", "name", "class"):
                try:
                    value = await handle.get_attribute(attribute)
                except Exception:
                    value = None
                if value:
                    parts.append(f"{attribute}={value}")
            described.append((handle, " ".join(parts).lower()))

        def pick(predicate: Any) -> list[Any]:
            return [handle for handle, text in described if predicate(text)]

        # The composer carries several file inputs: the paperclip, the photo button, and
        # whatever else LinkedIn hangs off the form. Name the document one, in order of how
        # sure each signal is, and only then give up.
        candidates = pick(lambda text: "pdf" in text or ".doc" in text)
        if not candidates:
            candidates = pick(
                lambda text: (
                    "file" in text
                    and not any(
                        word in text
                        for word in ("image", "photo", "video", "gif", "camera")
                    )
                )
            )
        if not candidates:
            candidates = pick(
                lambda text: "image/" not in text and "video/" not in text
            )
        if len(candidates) != 1:
            if not described:
                return "no_input"
            summary = " | ".join(text or "(no attributes)" for _, text in described)
            return f"ambiguous: {summary}"
        try:
            await pacer.set_input_files(candidates[0], paths)
        except GateRefusedError:
            raise
        except Exception:
            logger.debug("Could not hand the files to the composer", exc_info=True)
            return "failed"
        names = [os.path.basename(path) for path in paths]
        deadline = time.monotonic() + _ATTACHMENT_READY_TIMEOUT_SECONDS
        while True:
            try:
                state = await owner.evaluate(_ATTACHMENT_CHIPS_JS)
            except Exception:
                logger.debug("Could not read the composer attachments", exc_info=True)
                return "failed"
            text = state.get("text") or ""
            if all(name in text for name in names):
                return "attached"
            if time.monotonic() >= deadline:
                logger.debug(
                    "Attachment chips never showed %s (staged=%s)",
                    names,
                    state.get("staged"),
                )
                return "not_ready"
            await asyncio.sleep(0.25)

    async def _submit_verified_message(
        self,
        message: str,
        *,
        target: _ProfileMessageTarget,
        owner: Any,
    ) -> str:
        """Click the one active submit button pinned with the local editor."""
        result = await pacer.evaluate(
            owner,
            _MESSAGE_COMPOSER_SUBMIT_JS,
            {**self._message_target_argument(target), "message": message},
            kind="write",
        )
        return "clicked" if result == "clicked" else "invalid"

    @staticmethod
    async def _cleanup_owned_message(message: str, owner: Any) -> None:
        """Best-effort removal of text proven to belong to this tool call."""
        with anyio.move_on_after(_MESSAGE_CLEAR_TIMEOUT_SECONDS, shield=True) as scope:
            try:
                await pacer.evaluate(
                    owner,
                    _MESSAGE_COMPOSER_CLEANUP_JS,
                    {"message": message},
                    kind="key",
                )
            except Exception:
                logger.debug("Could not clear tool-owned message text", exc_info=True)
        if scope.cancel_called:
            logger.warning("Timed out clearing tool-owned message text")
        await anyio.lowlevel.checkpoint()

    async def _resolve_message_owner(
        self,
        target: _ProfileMessageTarget,
        *,
        expected_route: str,
    ) -> Any | None:
        """Hold the verified owner node across submission and confirmation."""
        owner = await self._page.evaluate_handle(
            _MESSAGE_COMPOSER_OWNER_JS,
            arg={
                "target": self._message_target_argument(target),
                "expectedRoute": expected_route,
            },
        )
        if owner.as_element() is None:
            await self._dispose_message_owner(owner)
            return None
        return owner

    @staticmethod
    async def _dispose_message_owner(owner: Any) -> None:
        """Release all owner-scoped observers, pins, markers and handles."""
        try:
            with anyio.move_on_after(
                _MESSAGE_CLEANUP_TIMEOUT_SECONDS, shield=True
            ) as dom_scope:
                try:
                    await owner.evaluate(_MESSAGE_COMPOSER_DISPOSE_JS)
                except Exception:
                    logger.debug("Could not clear pinned message nodes", exc_info=True)
            if dom_scope.cancel_called:
                logger.warning("Timed out clearing pinned message nodes")
        finally:
            with anyio.move_on_after(
                _MESSAGE_CLEANUP_TIMEOUT_SECONDS, shield=True
            ) as handle_scope:
                try:
                    await owner.dispose()
                except Exception:
                    logger.debug(
                        "Could not release message owner handle", exc_info=True
                    )
            if handle_scope.cancel_called:
                logger.warning("Timed out releasing message owner handle")
        await anyio.lowlevel.checkpoint()

    def _message_confirmation_argument(
        self,
        message: str,
        target: _ProfileMessageTarget,
        owner: Any,
    ) -> dict[str, Any]:
        return {
            **self._message_target_argument(target),
            "expected": message,
            "owner": owner,
        }

    async def _prepare_message_confirmation(
        self,
        message: str,
        *,
        target: _ProfileMessageTarget,
        owner: Any,
    ) -> str | None:
        """Start the owner-scoped DOM observer immediately before submission."""
        token = await self._page.evaluate(
            _MESSAGE_CONFIRMATION_PREPARE_JS,
            self._message_confirmation_argument(message, target, owner),
        )
        return token if isinstance(token, str) and token else None

    async def _message_send_confirmed(
        self,
        message: str,
        *,
        target: _ProfileMessageTarget,
        owner: Any,
        confirmation: str,
    ) -> bool:
        """Wait for one message-list node to gain a different opaque event ID.

        The observer accepts only a node inserted after it was installed whose
        exact visible message unit equals the typed text. That same connected
        node must then change from one non-empty ``data-event-urn`` value to a
        different non-empty value. Every timeout, remount, replacement or
        ambiguity answers "not observed" because submission already happened.
        """
        try:
            await self._page.wait_for_function(
                _MESSAGE_CONFIRMATION_READY_JS,
                arg={
                    **self._message_target_argument(target),
                    "expected": message,
                    "owner": owner,
                    "token": confirmation,
                },
            )
            return True
        except Exception:
            logger.debug("Message send could not be confirmed", exc_info=True)
            return False

    async def _decline_contact_dialog(self) -> None:
        """Answer « Share your contact info? » with no, when it is open.

        A recruiter's InMail opens this dialog on the first reply's Send: the
        composer empties, and the reply leaves only once the dialog is answered, so
        a page load behind it lost the reply (2026-11-03, 2026-11-05). His contact
        details never leave on a send: the answer is always no.
        """
        decline = (
            self._page.locator("button")
            .filter(has_text=re.compile(CONTACT_DECLINE_BUTTON["en"]))
            .first
        )
        try:
            await decline.wait_for(state="visible", timeout=_CONTACT_DIALOG_TIMEOUT_MS)
            await pacer.click(decline)
            await decline.wait_for(state="hidden", timeout=_CONTACT_DIALOG_TIMEOUT_MS)
        except GateRefusedError:
            raise
        except Exception:
            # No dialog, the usual case. One that stayed open reads as not sent.
            logger.debug("No contact info dialog answered", exc_info=True)
            return
        logger.info("Declined LinkedIn's contact info dialog on a send")

    @staticmethod
    def _count_in_text(data: dict[str, Any], message: str) -> int:
        """How many times the page shows ``message`` as whole lines, composer aside.

        Whole lines: "OK" is not in "BOOK", nor a message in a sidebar's "You: ..."
        preview. Whitespace aside, as the page can wrap or collapse a message's lines.
        """

        def squashed_lines(text: str) -> list[str]:
            lines = (re.sub(r"\s+", "", line) for line in text.splitlines())
            return [line for line in lines if line]

        wanted = re.sub(r"\s+", "", message)

        def count(text: str) -> int:
            lines, found = squashed_lines(text), 0
            for start in range(len(lines)):
                run = ""
                for line in lines[start:]:
                    run += line
                    if not wanted.startswith(run):
                        break
                    if run == wanted:
                        found += 1
                        break
            return found

        # ponytail: text, not nodes: no message selector is proven on LinkedIn's
        # page, and the send's own observer stopped matching. An editor stripped
        # with the chrome is still taken back out: an undercount says not sent.
        return count(strip_conversation_chrome(data["main"])) - sum(
            count(editor) for editor in data["editors"]
        )

    async def _settled_count_in_thread(self, message: str) -> int:
        """The count before a send, once the page's text has stopped changing: an
        older copy still loading would read as this send arriving."""
        start = changed = time.monotonic()
        length = -1
        while True:
            data = await self._page.evaluate(_THREAD_TEXT_JS)
            now = time.monotonic()
            if len(data["main"]) != length:
                length, changed = len(data["main"]), now
            if (
                now - changed >= _THREAD_STABLE_SECONDS
                or now - start >= _THREAD_STABLE_CAP_SECONDS
            ):
                return self._count_in_text(data, message)
            await asyncio.sleep(0.25)

    async def _thread_shows_message(self, message: str, before: int) -> bool | None:
        """Reload the conversation and say if the message arrived: LinkedIn's answer,
        not the local bubble. None when the read proves nothing: the page reaches no
        thread's route, lands on another page, or never shows the history counted before.

        Counted as the read it is, not as a second write of the send. A load the
        gate refuses raises, and the send answers ``send_unconfirmed``.

        ponytail: a compose page's count was taken with no history shown, so a text its
        thread already holds counts as arrived. A compose page reaches a thread's route
        only once the message left, so that says little more than the route did.
        """
        deadline = time.monotonic() + _THREAD_ROUTE_SECONDS
        while not _MESSAGE_THREAD_PATH_RE.fullmatch(urlparse(self._page.url).path):
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(0.25)
        await asyncio.sleep(_THREAD_SETTLE_SECONDS)
        route = urlparse(self._page.url).path
        token = gate.current_tool.set("get_conversation")
        try:
            await self._navigator._navigate_to_page(self._page.url)
        finally:
            gate.current_tool.reset(token)
        if not _same_thread_route(urlparse(self._page.url).path, route):
            return None
        deadline = time.monotonic() + _THREAD_READ_SECONDS
        while True:
            data = await self._page.evaluate(_THREAD_TEXT_JS)
            count = self._count_in_text(data, message)
            if count > before:
                return True
            if time.monotonic() >= deadline:
                return None if count < before or not data["main"].strip() else False
            await asyncio.sleep(0.5)

    async def _dispose_message_confirmation(
        self, owner: Any, confirmation: str
    ) -> None:
        """Disconnect a request-local confirmation observer."""
        with anyio.move_on_after(
            _MESSAGE_CLEANUP_TIMEOUT_SECONDS, shield=True
        ) as scope:
            try:
                await self._page.evaluate(
                    _MESSAGE_CONFIRMATION_DISPOSE_JS,
                    {"owner": owner, "token": confirmation},
                )
            except Exception:
                logger.debug("Could not disconnect message observer", exc_info=True)
        if scope.cancel_called:
            logger.warning("Timed out disconnecting message observer")
        await anyio.lowlevel.checkpoint()

    async def send_message(
        self,
        linkedin_username: str,
        message: str,
        *,
        confirm_send: bool,
        profile_urn: str | None = None,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Compose and send a new message with explicit confirmation gating.

        Opens LinkedIn's profile-based compose flow. That may create a separate
        DM instead of replying in an existing recruiter/InMail or messaging
        thread. Recipient authorization comes from the validated top-card action
        carrying the target URN and the browser navigation it initiates. The exact
        resulting route is pinned through every later operation; visible local
        identities are optional corroboration, but any contradiction fails closed.

        Args:
            linkedin_username: LinkedIn username of the recipient.
            message: The message text to send.
            confirm_send: Must be True to actually send (False does a dry run).
            profile_urn: Optional profile URN (e.g. ACoAAB...) to verify against
                the recipient resolved from the loaded profile snapshot.
            preview: With confirm_send False, also type the message into the
                verified composer, report the editor text as ``preview`` and
                clear it again, so line handling can be checked before sending.
        """
        message = contracts.normalize_message_text(message)
        refusal = contracts.refuse_an_invalid_message(linkedin_username, message)
        if refusal is not None:
            return refusal
        linkedin_username = normalize_person_identifier(linkedin_username)
        profile_url = person_profile_url(linkedin_username, "/")

        await self._navigator._navigate_to_page(profile_url)
        await self._session.check_rate_limit()

        try:
            await self._page.wait_for_selector("main")
        except PlaywrightTimeoutError:
            logger.debug("Profile page did not load for %s", linkedin_username)

        resolution = await self._read_profile_message_target()
        if resolution.status == "unavailable":
            return contracts.message_action_result(
                profile_url,
                "message_unavailable",
                "LinkedIn did not expose a normal Message action for this profile. "
                "Use connect_with_person first, then retry only after the connection "
                "request is accepted.",
            )
        target = resolution.target
        if target is None:
            return contracts.message_action_result(
                profile_url,
                "recipient_resolution_failed",
                "LinkedIn did not expose one unambiguous recipient-specific Message "
                "action.",
            )

        supplied_urn = _normalize_profile_urn(profile_urn) if profile_urn else None
        if profile_urn is not None and supplied_urn != target.profile_urn:
            return contracts.message_action_result(
                profile_url,
                "recipient_resolution_failed",
                "The supplied profile URN did not match the loaded profile.",
            )

        # The validated top-card action and its browser navigation are the
        # recipient boundary. LinkedIn may strip the query and expose no local
        # identity, so capture the final route now and fail on any later change or
        # visible contradiction. Do not replace this with a Voyager/private API.
        await self._navigator._navigate_to_page(target.compose_url)
        expected_route = self._page.url
        if not _message_page_url_is_safe(expected_route, target.profile_urn):
            return contracts.message_action_result(
                expected_route,
                "recipient_resolution_failed",
                "LinkedIn opened an unexpected messaging URL.",
            )
        return await self._send_in_composer(
            target,
            message,
            expected_route=expected_route,
            url_is_safe=lambda url: _message_page_url_is_safe(url, target.profile_urn),
            confirm_send=confirm_send,
            preview=preview,
            label=linkedin_username,
        )

    async def reply_in_thread(
        self,
        thread_id: str,
        message: str,
        *,
        confirm_send: bool,
        preview: bool = False,
        attachments: list[str] | None = None,
    ) -> dict[str, Any]:
        """Reply inside an existing messaging thread with confirmation gating.

        The thread route itself is the recipient boundary: the page must open at
        exactly ``/messaging/thread/<thread_id>/`` and stay there through every
        later step. The conversation's single visible participant profile is
        recorded on the result as ``recipient_profile_path`` so the caller can
        cross-check it; a thread that exposes no single participant (a group
        conversation, or markup without a profile link) fails closed.
        """
        message = contracts.normalize_message_text(message)
        refusal = contracts.refuse_an_invalid_thread_reply(thread_id, message)
        if refusal is not None:
            return refusal
        thread_url = contracts.message_thread_url(thread_id)
        paths = list(attachments or [])
        reason = _invalid_attachments_reason(paths)
        if reason is not None:
            return contracts.message_action_result(
                thread_url, "invalid_attachments", reason
            )

        own_name = await self._read_own_name()
        if not own_name:
            # Without it the viewer's own sender link passes as the participant;
            # refused before the thread load, which would spend a gated page.
            return contracts.message_action_result(
                thread_url,
                "recipient_resolution_failed",
                "The viewer's own name could not be read, so their sender links "
                "cannot be told from the participant's.",
            )
        await self._navigator._navigate_to_page(thread_url)
        expected_route = self._page.url
        parsed = _safe_linkedin_url(expected_route)
        # LinkedIn may show the padding as ``==`` or ``%3D%3D``; nothing else.
        if (
            parsed is None
            or not _same_thread_route(parsed.path, urlparse(thread_url).path)
            or parsed.query
        ):
            return contracts.message_action_result(
                expected_route,
                "thread_unavailable",
                "LinkedIn did not open the requested conversation.",
            )

        participant, detail = await self._read_thread_participant(own_name)
        if participant is None:
            return contracts.message_action_result(
                expected_route,
                "recipient_resolution_failed",
                "The conversation did not expose exactly one participant profile "
                f"({detail}).",
            )
        target = _ProfileMessageTarget(
            profile_path=participant["path"],
            profile_urn=None,
            compose_url=expected_route,
            display_name=participant.get("name"),
        )
        result = await self._send_in_composer(
            target,
            message,
            expected_route=expected_route,
            # Exact, as the composer's own route checks are: a route that changes
            # after the pin fails closed with this reason, not a generic one.
            url_is_safe=lambda url: url == expected_route,
            confirm_send=confirm_send,
            preview=preview,
            label=thread_id,
            attachments=paths,
        )
        result["recipient_profile_path"] = target.profile_path
        if target.display_name:
            result["recipient_name"] = target.display_name
        return result

    async def message_job_poster(
        self,
        job_id: str,
        message: str,
        *,
        confirm_send: bool,
        preview: bool = False,
    ) -> dict[str, Any]:
        """Message the poster of a job through the listing's hiring-team card.

        The card's Message link is a recipient-specific compose URL, so the
        same verified compose flow as send_message applies from there on: the
        URN in that link is the recipient boundary and the compose route is
        pinned. This is the free route to a poster who is not a connection,
        where the profile page offers no plain Message action.
        """
        message = contracts.normalize_message_text(message)
        refusal = contracts.refuse_an_invalid_job_message(job_id, message)
        if refusal is not None:
            return refusal
        job_url = contracts.job_url(job_id)

        await self._navigator._navigate_to_page(job_url)
        await self._session.check_rate_limit()
        try:
            await self._page.wait_for_function(
                _JOB_POSTER_TARGET_READY_JS, timeout=_JOB_POSTER_TARGET_TIMEOUT_MS
            )
        except PlaywrightTimeoutError:
            pass
        except Exception:
            logger.debug("Could not wait for the job page to render", exc_info=True)
        try:
            data = await self._page.evaluate(_JOB_POSTER_TARGET_JS)
        except Exception:
            logger.debug("Could not inspect the job's hiring team", exc_info=True)
            data = None
        if not isinstance(data, dict) or data.get("status") == "unresolved":
            return contracts.message_action_result(
                self._page.url,
                "recipient_resolution_failed",
                "The job page did not expose one unambiguous hiring-team Message "
                "link with one poster profile.",
            )
        if data.get("status") == "unavailable":
            return contracts.message_action_result(
                self._page.url,
                "message_unavailable",
                "The job page shows no hiring-team Message link.",
            )
        compose_href = data.get("composeHref")
        parsed_compose = (
            _safe_linkedin_url(compose_href, base=self._page.url)
            if isinstance(compose_href, str)
            else None
        )
        profile_urn = (
            _profile_urn_from_compose_url(parsed_compose.geturl())
            if parsed_compose is not None
            else None
        )
        profile_path = data.get("profilePath")
        if (
            parsed_compose is None
            or profile_urn is None
            or profile_urn != data.get("profileUrn")
            or not isinstance(profile_path, str)
            or not _PROFILE_PATH_RE.fullmatch(profile_path)
        ):
            return contracts.message_action_result(
                self._page.url,
                "recipient_resolution_failed",
                "The hiring-team Message link did not name one recipient.",
            )
        display_name = data.get("displayName")
        target = _ProfileMessageTarget(
            profile_path=profile_path,
            profile_urn=profile_urn,
            compose_url=parsed_compose.geturl(),
            display_name=display_name if isinstance(display_name, str) else None,
        )

        await self._navigator._navigate_to_page(target.compose_url)
        expected_route = self._page.url
        if not _message_page_url_is_safe(expected_route, target.profile_urn):
            return contracts.message_action_result(
                expected_route,
                "recipient_resolution_failed",
                "LinkedIn opened an unexpected messaging URL.",
            )
        result = await self._send_in_composer(
            target,
            message,
            expected_route=expected_route,
            url_is_safe=lambda url: _message_page_url_is_safe(url, target.profile_urn),
            confirm_send=confirm_send,
            preview=preview,
            label=f"job {job_id}",
        )
        result["recipient_profile_path"] = target.profile_path
        if target.display_name:
            result["recipient_name"] = target.display_name
        return result

    async def _read_own_name(self) -> str:
        """Return the viewer's display name, resolved once per session via /in/me/.

        Sender links in a conversation carry the viewer's name, and the name is
        the one locale-independent way to tell those links from the other
        participant's. Unknown resolves to "", which the caller refuses. Only a
        name from the heading is kept; the next reply reads the profile again.
        """
        if self._own_name:
            return self._own_name
        name: object = ""
        try:
            await self._navigator._navigate_to_page("https://www.linkedin.com/in/me/")
            try:
                # The heading renders after load; wait for it, not a snapshot.
                await self._page.wait_for_function(
                    _OWN_NAME_HEADING_JS, timeout=_OWN_NAME_WAIT_MS
                )
                name = await self._page.evaluate(_OWN_NAME_HEADING_JS)
            except PlaywrightTimeoutError:
                pass
            if isinstance(name, str) and name:
                # Only the heading is kept: a title read is tried again next
                # reply, so the heading wins once it renders.
                self._own_name = name
                return name
            name = await self._page.evaluate(_OWN_NAME_TITLE_JS)
            logger.info(
                "The viewer's name came from the profile title at %s"
                if isinstance(name, str) and name
                else "No heading or profile title names the viewer at %s",
                self._page.url,
            )
        except RateLimitError:
            # A gate refusal or a limit stops the reply, never an unknown
            # name that weakens the participant check (/code-review of #8).
            raise
        except Exception:
            logger.warning(
                "Could not read the viewer's own name at %s",
                self._page.url,
                exc_info=True,
            )
            name = ""
        return name if isinstance(name, str) else ""

    async def _read_thread_participant(
        self, own_name: str
    ) -> tuple[dict[str, str] | None, str]:
        """Return the one profile the open conversation is with, if unambiguous.

        The second element says what the page exposed, for the failure message:
        which profiles were linked, or that none were.
        """
        try:
            await self._page.wait_for_function(
                _THREAD_PARTICIPANT_READY_JS,
                arg={"ownName": own_name},
                polling=_THREAD_PARTICIPANT_POLL_MS,
                timeout=_THREAD_PARTICIPANT_TIMEOUT_MS,
            )
        except PlaywrightTimeoutError:
            pass
        except Exception:
            logger.debug("Could not wait for the conversation to render", exc_info=True)
        try:
            data = await self._page.evaluate(
                _THREAD_PARTICIPANT_JS, {"ownName": own_name}
            )
        except Exception:
            logger.debug(
                "Could not inspect the conversation participant", exc_info=True
            )
            return None, "the participant could not be inspected"
        if not isinstance(data, dict):
            return None, "the participant could not be inspected"
        found = data.get("found")
        listing = ", ".join(
            f"{item.get('name') or '?'} ({item.get('path')})"
            for item in (found if isinstance(found, list) else [])
            if isinstance(item, dict)
        )
        detail = (
            f"profiles linked in the {data.get('source')}: {listing}"
            if listing
            else f"no profile is linked ({data.get('anchors', 0)} profile anchors on the page)"
        )
        if data.get("dropped"):
            detail += f"; {data['dropped']} link(s) to the viewer's own profile skipped"
        path = data.get("path")
        if not isinstance(path, str) or not _PROFILE_PATH_RE.fullmatch(path):
            return None, detail
        name = data.get("name")
        return {
            "path": path,
            **({"name": name} if isinstance(name, str) and name.strip() else {}),
        }, detail

    async def _send_in_composer(
        self,
        target: _ProfileMessageTarget,
        message: str,
        *,
        expected_route: str,
        url_is_safe: Any,
        confirm_send: bool,
        preview: bool,
        label: str,
        attachments: list[str] | None = None,
    ) -> dict[str, Any]:
        """Verify the pinned composer on the current page, then type and submit.

        Shared by the profile compose flow and the thread reply flow once each
        has navigated to its route and pinned ``expected_route``.
        """
        await self._session.check_rate_limit()
        if self._page.url != expected_route:
            return contracts.message_action_result(
                self._page.url,
                "recipient_resolution_failed",
                "The messaging URL changed while the composer was loading.",
            )

        try:
            await self._page.wait_for_selector("main")
        except PlaywrightTimeoutError:
            logger.debug("Compose page did not fully load for %s", label)
        if self._page.url != expected_route:
            return contracts.message_action_result(
                self._page.url,
                "recipient_resolution_failed",
                "The messaging URL changed while the composer was loading.",
            )

        message_surface = await self._wait_for_message_surface(target)
        if self._page.url != expected_route:
            return contracts.message_action_result(
                self._page.url,
                "recipient_resolution_failed",
                "The messaging URL changed while the composer was loading.",
            )
        logger.debug("Message surface for %s was %s", label, message_surface)
        if message_surface != "composer":
            return contracts.message_action_result(
                self._page.url,
                "composer_unavailable",
                "LinkedIn did not expose one usable message composer.",
            )

        state = await self._read_message_composer_state(target)
        if self._page.url != expected_route:
            return contracts.message_action_result(
                self._page.url,
                "recipient_resolution_failed",
                "The messaging URL changed during recipient verification.",
            )
        if state.get("status") != "valid":
            logger.debug(
                "Message recipient verification for %s returned %s",
                label,
                state.get("status"),
            )
            return contracts.message_action_result(
                self._page.url,
                "recipient_resolution_failed",
                "The local composer did not identify exactly the requested profile.",
            )
        recipient_selected = True

        if not confirm_send:
            result = contracts.message_action_result(
                self._page.url,
                "confirmation_required",
                "Set confirm_send=true to send the message.",
                recipient_selected=recipient_selected,
            )
            if preview:
                result["preview"] = await self._preview_message(
                    message, target=target, expected_route=expected_route
                )
            return result

        if self._page.url != expected_route:
            return contracts.message_action_result(
                self._page.url,
                "recipient_resolution_failed",
                "The messaging URL changed before text entry.",
                recipient_selected=recipient_selected,
            )
        state = await self._read_message_composer_state(target)
        if self._page.url != expected_route:
            return contracts.message_action_result(
                self._page.url,
                "recipient_resolution_failed",
                "The messaging URL changed before text entry.",
                recipient_selected=recipient_selected,
            )
        if state.get("status") == "valid" and state.get("empty") is not True:
            # Text already in the editor belongs to whoever typed it. Clearing
            # it would trade a recipient leak for destroying their draft.
            return contracts.message_action_result(
                self._page.url,
                "composer_occupied",
                "The composer already holds a draft that would be sent along "
                "with the message. The draft was left untouched.",
                recipient_selected=recipient_selected,
            )
        if state.get("status") != "valid":
            return contracts.message_action_result(
                self._page.url,
                "compose_interact_failed",
                "The verified message composer changed before text entry.",
                recipient_selected=recipient_selected,
            )
        if state.get("submitCount") != 1:
            return contracts.message_action_result(
                self._page.url,
                "send_unavailable",
                "The local submit path was missing or ambiguous.",
                recipient_selected=recipient_selected,
            )

        shown_before = await self._settled_count_in_thread(message)
        may_have_submitted = False
        try:
            owner = await self._resolve_message_owner(
                target, expected_route=expected_route
            )
            if owner is None:
                return contracts.message_action_result(
                    self._page.url,
                    "recipient_resolution_failed",
                    "The verified message composer changed before text entry.",
                    recipient_selected=recipient_selected,
                )

            try:
                write_result = await self._write_verified_message(
                    message,
                    target=target,
                    owner=owner,
                )
                if not url_is_safe(self._page.url):
                    return contracts.message_action_result(
                        self._page.url,
                        "recipient_resolution_failed",
                        "The messaging URL changed during text entry.",
                        recipient_selected=recipient_selected,
                    )
                if write_result == "occupied":
                    return contracts.message_action_result(
                        self._page.url,
                        "composer_occupied",
                        "The composer already holds a draft that would be sent along "
                        "with the message. The draft was left untouched.",
                        recipient_selected=recipient_selected,
                    )
                if write_result != "written":
                    return contracts.message_action_result(
                        self._page.url,
                        "compose_interact_failed",
                        "The verified message editor could not accept the message.",
                        recipient_selected=recipient_selected,
                    )

                if attachments:
                    attach_result = await self._attach_files_to_composer(
                        list(attachments), owner=owner
                    )
                    if not url_is_safe(self._page.url):
                        return contracts.message_action_result(
                            self._page.url,
                            "recipient_resolution_failed",
                            "The messaging URL changed while attaching files.",
                            recipient_selected=recipient_selected,
                        )
                    if attach_result != "attached":
                        return contracts.message_action_result(
                            self._page.url,
                            "attachment_failed",
                            "The files were not attached to the verified composer "
                            f"({attach_result}); nothing was sent.",
                            recipient_selected=recipient_selected,
                        )

                if not await self._wait_for_verified_submit(
                    message,
                    target=target,
                    owner=owner,
                ):
                    return contracts.message_action_result(
                        self._page.url,
                        "send_unavailable",
                        "The pinned submit button did not become available without "
                        "changing the verified composer.",
                        recipient_selected=recipient_selected,
                    )

                confirmation = await self._prepare_message_confirmation(
                    message,
                    target=target,
                    owner=owner,
                )
                if confirmation is None:
                    return contracts.message_action_result(
                        self._page.url,
                        "recipient_resolution_failed",
                        "The verified message composer changed before submission.",
                        recipient_selected=recipient_selected,
                    )

                try:
                    try:
                        # A click can dispatch before the evaluate call reports an
                        # error, so an exception from this round trip is ambiguous.
                        may_have_submitted = True
                        submission = await self._submit_verified_message(
                            message,
                            target=target,
                            owner=owner,
                        )
                    except GateRefusedError:
                        # The pacer refused before the click: nothing left.
                        may_have_submitted = False
                        raise
                    except Exception:
                        logger.debug(
                            "Message submission did not complete", exc_info=True
                        )
                        return contracts.message_action_result(
                            self._page.url,
                            "send_unconfirmed",
                            "The message submission was interrupted and LinkedIn did "
                            "not confirm the send. Check the conversation before "
                            "retrying; retrying may deliver the message twice.",
                            recipient_selected=recipient_selected,
                            retry_safe=False,
                        )

                    if submission != "clicked":
                        may_have_submitted = False
                        return contracts.message_action_result(
                            self._page.url,
                            "send_unavailable",
                            "The local submit path was missing, disabled, or ambiguous.",
                            recipient_selected=recipient_selected,
                        )

                    confirmed = await self._message_send_confirmed(
                        message,
                        target=target,
                        owner=owner,
                        confirmation=confirmation,
                    )
                    if not confirmed:
                        await self._decline_contact_dialog()
                    shown = await self._thread_shows_message(message, shown_before)
                    if shown is False and not confirmed:
                        return contracts.message_action_result(
                            self._page.url,
                            "not_sent",
                            "The message was submitted but the reloaded conversation "
                            "does not show it. Read the conversation again before "
                            "retrying.",
                            recipient_selected=recipient_selected,
                            retry_safe=False,
                        )
                    # ponytail: a read that proves nothing keeps the observer's answer;
                    # the two disagreeing is an unknown, never a sent
                    if shown is not True and (shown is False or not confirmed):
                        return contracts.message_action_result(
                            self._page.url,
                            "send_unconfirmed",
                            "The message was submitted but LinkedIn did not confirm "
                            "it in time. Check the conversation before retrying; "
                            "retrying may deliver the message twice.",
                            recipient_selected=recipient_selected,
                            retry_safe=False,
                        )

                    return contracts.message_action_result(
                        self._page.url,
                        "sent",
                        "Message submitted and seen in the conversation.",
                        recipient_selected=recipient_selected,
                        sent=True,
                        retry_safe=False,
                    )
                finally:
                    await self._dispose_message_confirmation(owner, confirmation)
            finally:
                try:
                    if not may_have_submitted:
                        await self._cleanup_owned_message(message, owner)
                finally:
                    await self._dispose_message_owner(owner)
        except Exception:
            if not may_have_submitted:
                # Nothing can have been submitted yet, so the error itself is
                # the useful answer and the caller can retry on it.
                raise
            logger.debug(
                "Message send failed after a possible submission", exc_info=True
            )
            return contracts.message_action_result(
                self._page.url,
                "send_unconfirmed",
                "The message may already have been submitted when the send "
                "failed, and LinkedIn did not confirm the outcome. Check the "
                "conversation before retrying; retrying may deliver the "
                "message twice.",
                recipient_selected=recipient_selected,
                retry_safe=False,
            )
        except BaseException:
            # Cancellation only. FastMCP runs the tool inside
            # `anyio.fail_after()` and a cancelled scope discards whatever it
            # returns, so the answer the branch above gives cannot be given
            # here and the log line is all that is left.
            #
            # Silent before explicit submission: nothing can have left yet,
            # and a warning about duplicate delivery would be false.
            if may_have_submitted:
                logger.warning(contracts.SEND_INTERRUPTED_WARNING)
            raise

    async def _preview_message(
        self,
        message: str,
        *,
        target: _ProfileMessageTarget,
        expected_route: str,
    ) -> str | None:
        """Type the message, read the editor text back, and clear it again.

        Nothing is submitted. None means the composer would not take the text
        (occupied, changed, or unsupported); the caller should not send blind.
        """
        owner = await self._resolve_message_owner(target, expected_route=expected_route)
        if owner is None:
            return None
        try:
            written = await self._write_verified_message(
                message, target=target, owner=owner
            )
            if written != "written":
                return None
            text = await owner.evaluate(
                _MESSAGE_COMPOSER_PREVIEW_JS,
                {**self._message_target_argument(target), "message": message},
            )
            return text if isinstance(text, str) else None
        finally:
            try:
                await self._cleanup_owned_message(message, owner)
            finally:
                await self._dispose_message_owner(owner)
