"""No call that can make LinkedIn traffic exists outside ``core/pacer.py``.

The pacer is what spaces every action and reads the hold before it, so a call
made anywhere else is a burst nobody paced and a step nothing can stop. This
reads the package's source: browser calls that act, scripts handed to the
browser that act, and HTTP clients.

A new entry in an allow-list below says why that call cannot reach LinkedIn.
"""

from __future__ import annotations

import ast
import importlib
import re
from collections.abc import Callable
from pathlib import Path

from linkedin_mcp_server.core import pacer

PACKAGE = Path(pacer.__file__).resolve().parents[1]
PACED = "core/pacer.py"

#: Page, frame, locator, element and context methods that act on a page.
ACTIONS = {
    "add_init_script",
    "add_script_tag",
    "check",
    "click",
    "dblclick",
    "dispatch_event",
    "drag_and_drop",
    "drag_to",
    "eval_on_selector",
    "eval_on_selector_all",
    "evaluate_all",
    "expose_binding",
    "expose_function",
    "fetch",
    "fill",
    "focus",
    "go_back",
    "go_forward",
    "goto",
    "hover",
    "new_browser_cdp_session",
    "new_cdp_session",
    "press",
    "press_sequentially",
    "reload",
    "route",
    "scroll_into_view_if_needed",
    "select_option",
    "select_text",
    "set_viewport_size",
    "insert_text",
    "set_checked",
    "set_content",
    "set_input_files",
    "tap",
    "type",
    "uncheck",
}
#: Anything called on ``.mouse``, ``.keyboard`` or ``.touchscreen``, and a verb
#: on ``.request`` (the context's own HTTP client).
DEVICES = {"mouse", "keyboard", "touchscreen"}
HTTP_VERBS = {"delete", "fetch", "get", "head", "patch", "post", "put"}
#: Names a page or context goes by, whose ``.request`` is an HTTP client.
CLIENT_OWNERS = {"page", "_page", "context", "_context", "browser", "_browser"}

ALLOWED_ACTIONS = {
    # The type of a Windows ACL entry, not Playwright's typing.
    ("windows_acl.py", "type"),
    # Creates the hidden window on ``about:blank`` over the DevTools protocol.
    ("hidden_target.py", "new_browser_cdp_session"),
}

HTTP_MODULES = (
    "aiohttp",
    "curl_cffi",
    "http.client",
    "httpx",
    "requests",
    "socket",
    "urllib.request",
    "websockets",
)
ALLOWED_HTTP = {
    "core/gate.py": "asks the local gate service",
    "daemon_descriptor.py": "reads the host name for the local daemon",
    "daemon_owner.py": "serves the local daemon on loopback",
    "daemon_proxy.py": "talks to the local daemon on loopback",
    "error_diagnostics.py": "searches GitHub issues",
    "login_viewer.py": "serves the login viewer on loopback",
    "process_control.py": "local process control channel",
    "session_state.py": "reads the host name",
    "update_check.py": "asks PyPI for the latest version",
}

#: What a script does when it makes a page act.
ACTING_SCRIPT = re.compile(
    r"\.click\s*\(|\.submit\s*\(|requestSubmit|\bfetch\s*\(|XMLHttpRequest"
    r"|sendBeacon|WebSocket|EventSource|scrollTo\b|scrollBy|scrollIntoView|\.scroll\s*\("
    r"|\[\s*['\"](click|submit|focus|fetch|scroll\w*)['\"]\s*\]"
    r"|scroll(Top|Left)\s*[-+]?=(?!=)|execCommand|dispatchEvent|\.focus\s*\("
    r"|window\.open|\blocation\s*=(?!=)|location\.(href\s*=(?!=)|assign|replace|reload)"
    r"|history\.(push|replace)State|\.src\s*=(?!=)"
)
SCRIPT_CALLS = {"evaluate", "evaluate_handle", "wait_for_function"}
#: Scripts built at run time, which cannot be read here: each is a wait.
ALLOWED_BUILT_SCRIPTS = {
    # Waits for a "Show more" detail section to render (``scraping/text.py``).
    ("scraping/capture.py", "self._detail_text.readiness_expression()"),
}


def _text(node: ast.expr, constant: Callable[[str], object]) -> str | None:
    """The script *node* holds, or None when the source does not say."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        value = constant(node.id)
        return value if isinstance(value, str) else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _text(node.left, constant), _text(node.right, constant)
        return None if left is None or right is None else left + right
    return None


def _paced(node: ast.Attribute) -> bool:
    return isinstance(node.value, ast.Name) and node.value.id == "pacer"


def offenders(
    source: str, path: str, constant: Callable[[str], object] = lambda _: None
) -> list[str]:
    """The calls in *source* (the file at *path*) that go around the pacer."""
    found = []
    tree = ast.parse(source, path)
    # What is handed to the pacer (``pacer.press(page.keyboard, ...)``) or called
    # is not an alias: the rest is, and an alias hides which call acts.
    handed = {
        id(arg)
        for call in ast.walk(tree)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and _paced(call.func)
        for arg in call.args
    }
    called = {id(call.func) for call in ast.walk(tree) if isinstance(call, ast.Call)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and not _paced(node):
            owner = node.value.attr if isinstance(node.value, ast.Attribute) else None
            if isinstance(node.value, ast.Name):
                owner = node.value.id
            acts = (
                node.attr in ACTIONS
                or owner in DEVICES
                or (owner == "request" and node.attr in HTTP_VERBS)
                # ``mouse = page.mouse``, ``api = context.request``
                or (node.attr in DEVICES and id(node) not in handed)
                or (node.attr == "request" and owner in CLIENT_OWNERS)
                # ``run = page.evaluate``
                or (node.attr in SCRIPT_CALLS and id(node) not in called)
            )
            if acts and (path, node.attr) not in ALLOWED_ACTIONS:
                found.append(f"{path}:{node.lineno} .{node.attr}")
        # ``getattr(locator, "click")``
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) > 1
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value in ACTIONS | SCRIPT_CALLS | DEVICES
        ):
            found.append(f"{path}:{node.lineno} getattr {node.args[1].value!r}")
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in SCRIPT_CALLS
            and not _paced(node.func)
        ):
            script = node.args[0] if node.args else node.keywords[0].value
            text = _text(script, constant)
            if text is None:
                if (path, ast.unparse(script)) not in ALLOWED_BUILT_SCRIPTS:
                    found.append(f"{path}:{node.lineno} unreadable script")
            elif acting := ACTING_SCRIPT.search(text):
                found.append(f"{path}:{node.lineno} script runs {acting.group()!r}")
        # A full-page screenshot resizes the page, which loads all of it.
        if isinstance(node, ast.keyword) and node.arg == "full_page":
            if not (isinstance(node.value, ast.Constant) and node.value.value is False):
                found.append(f"{path}:{node.value.lineno} full-page screenshot")
        if isinstance(node, ast.Import | ast.ImportFrom):
            names = (
                [alias.name for alias in node.names]
                if isinstance(node, ast.Import)
                else [f"{node.module}.{alias.name}" for alias in node.names]
            )
            for name in names:
                if path not in ALLOWED_HTTP and any(
                    name == m or name.startswith(f"{m}.") for m in HTTP_MODULES
                ):
                    found.append(f"{path}:{node.lineno} imports {name}")
    return found


def test_nothing_acts_on_linkedin_outside_the_pacer():
    found = []
    for file in sorted(PACKAGE.rglob("*.py")):
        path = file.relative_to(PACKAGE).as_posix()
        if path == PACED:
            continue
        parts = (
            "linkedin_mcp_server",
            *file.relative_to(PACKAGE).with_suffix("").parts,
        )

        def constant(name: str, module: str = ".".join(parts)) -> object:
            return getattr(importlib.import_module(module), name, None)

        found += offenders(file.read_text(encoding="utf-8"), path, constant)
    assert found == []


def test_inside_the_pacer_every_action_waits_its_turn():
    tree = ast.parse((PACKAGE / PACED).read_text(encoding="utf-8"))
    in_a_turn = {
        id(inner)
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncWith)
        and any(
            isinstance(item.context_expr, ast.Call)
            and getattr(item.context_expr.func, "id", None) == "turn"
            for item in node.items
        )
        for inner in ast.walk(node)
    }
    bare = [
        f"{PACED}:{node.lineno} .{node.func.attr}"
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ACTIONS | SCRIPT_CALLS | {"move", "wheel"}
        and id(node) not in in_a_turn
    ]
    assert bare == []


def test_the_scan_finds_what_it_looks_for():
    """A scan that cannot fail proves nothing."""
    source = """
import httpx
from urllib.request import urlopen
SCRIPT = "() => fetch('/voyager')"

async def go(page, locator, built):
    await locator.click()
    await page.mouse.wheel(0, 1)
    await page.context.request.get("https://www.linkedin.com/")
    await page.evaluate(SCRIPT)
    await page.evaluate("() => { row.scrollTop = 0 }")
    await page.wait_for_function(built())
    await page.evaluate("() => location.href")
    await page.screenshot(full_page=True)
    await pacer.click(locator)
    await pacer.press(page.keyboard, "Enter")
    kb = page.keyboard
    api = page.context.request
    run = page.evaluate
    await getattr(locator, "click")()
    await page.evaluate("() => { row.scroll({top: 0}) }")
    await page.evaluate("() => el['click']()")
"""
    found = offenders(source, "x.py", {"SCRIPT": "() => fetch('/voyager')"}.get)

    assert sorted(line.split(" ", 1)[1] for line in found) == sorted(
        [
            "imports httpx",
            "imports urllib.request.urlopen",
            ".click",
            ".mouse",
            ".wheel",
            ".request",
            ".get",
            ".keyboard",
            ".request",
            ".evaluate",
            "getattr 'click'",
            "script runs 'fetch('",
            "script runs 'scrollTop ='",
            "script runs '.scroll('",
            "script runs \"['click']\"",
            "unreadable script",
            "full-page screenshot",
        ]
    )
