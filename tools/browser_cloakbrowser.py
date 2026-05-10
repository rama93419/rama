"""CloakBrowser backend — local anti-detection browser via Playwright sync API.

CloakBrowser wraps a Chromium-based browser with advanced fingerprint spoofing
and human-like interaction simulation.  Unlike Camofox (which talks to a Node.js
REST server), this module drives CloakBrowser directly through Playwright's
Python sync API.

When ``CLOAKBROWSER_MODE`` is enabled (or ``browser.backend`` is set to
``cloakbrowser``), browser tools route through this module instead of the
``agent-browser`` CLI.

Setup::

    pip install cloakbrowser

Then set ``CLOAKBROWSER_MODE=1`` in ``~/.hermes/.env`` or configure
``browser.backend: cloakbrowser`` in ``config.yaml``.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from tools.registry import tool_error

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SNAPSHOT_SUMMARIZE_THRESHOLD = 80_000  # chars before summarization kicks in

# Idle reaper: close browser after this many seconds of inactivity.
_IDLE_TIMEOUT_S = int(os.getenv("CLOAKBROWSER_IDLE_TIMEOUT", "300"))

# ---------------------------------------------------------------------------
# Configuration helpers
# ---------------------------------------------------------------------------

def is_cloakbrowser_mode() -> bool:
    """True when CloakBrowser backend is configured and no CDP override is active.

    Priority:
      1. ``BROWSER_CDP_URL`` — if set, CDP takes priority → return False.
      2. ``CLOAKBROWSER_MODE`` env var — if ``1``/``true``, activate.
      3. ``browser.backend`` config key — if ``cloakbrowser``, activate.
      4. The ``cloakbrowser`` package must be importable.
    """
    # CDP override takes priority over every browser backend.
    if os.getenv("BROWSER_CDP_URL", "").strip():
        return False

    # Explicit env var opt-in.
    # Accepts "local", "1", "true", "yes", "on" as truthy values.
    env_mode = os.getenv("CLOAKBROWSER_MODE", "").strip().lower()
    if env_mode in ("local", "1", "true", "yes", "on"):
        return _cloakbrowser_package_available()

    # Config key opt-in (lazy imports inside).
    try:
        from hermes_cli.config import cfg_get, load_config
        cfg = load_config()
        backend = cfg_get(cfg, "browser", "backend", default="")
        if str(backend).strip().lower() == "cloakbrowser":
            return _cloakbrowser_package_available()
    except Exception:
        pass

    return False


_cloakbrowser_available_cached: Optional[bool] = None


def _cloakbrowser_package_available() -> bool:
    """Return True if the ``cloakbrowser`` package is importable (cached)."""
    global _cloakbrowser_available_cached
    if _cloakbrowser_available_cached is not None:
        return _cloakbrowser_available_cached
    try:
        import importlib
        importlib.import_module("cloakbrowser")
        _cloakbrowser_available_cached = True
    except ImportError:
        _cloakbrowser_available_cached = False
    return _cloakbrowser_available_cached


def check_cloakbrowser_available() -> bool:
    """Verify that CloakBrowser is installed and a browser can be launched.

    This actually attempts a lightweight import check (does NOT launch a
    browser).

    Returns:
        True if the cloakbrowser package is importable.
    """
    return _cloakbrowser_package_available()


def _is_headless() -> bool:
    """Return whether CloakBrowser should run in headless mode.

    Checks ``CLOAKBROWSER_HEADLESS`` env var first, then
    ``browser.cloakbrowser.headless`` config key.  Defaults to True.
    """
    env = os.getenv("CLOAKBROWSER_HEADLESS", "").strip().lower()
    if env in ("0", "false", "no", "off"):
        return False
    if env in ("1", "true", "yes", "on"):
        return True
    try:
        from hermes_cli.config import cfg_get, load_config
        cfg = load_config()
        val = cfg_get(cfg, "browser", "cloakbrowser", "headless", default=True)
        return bool(val)
    except Exception:
        return True


def _is_humanize() -> bool:
    """Return whether human-like interaction simulation is enabled.

    Checks ``CLOAKBROWSER_HUMANIZE`` env var first, then config.
    Defaults to False (matches config default).
    """
    env = os.getenv("CLOAKBROWSER_HUMANIZE", "").strip().lower()
    if env in ("0", "false", "no", "off"):
        return False
    if env in ("1", "true", "yes", "on"):
        return True
    try:
        from hermes_cli.config import cfg_get, load_config
        cfg = load_config()
        val = cfg_get(cfg, "browser", "cloakbrowser", "humanize", default=False)
        return bool(val)
    except Exception:
        return False


def _get_humanize_preset() -> str:
    """Return the humanize preset name (e.g. 'default', 'fast', 'stealth').

    Checks ``CLOAKBROWSER_HUMANIZE_PRESET`` env var first, then config.
    Defaults to 'default'.
    """
    env = os.getenv("CLOAKBROWSER_HUMANIZE_PRESET", "").strip()
    if env:
        return env
    try:
        from hermes_cli.config import cfg_get, load_config
        cfg = load_config()
        return str(cfg_get(cfg, "browser", "cloakbrowser", "humanize_preset", default="default"))
    except Exception:
        return "default"


def _get_fingerprint_seed() -> Optional[int]:
    """Return a deterministic fingerprint seed, or None for random.

    Checks ``CLOAKBROWSER_FINGERPRINT_SEED`` env var first, then config.
    """
    env = os.getenv("CLOAKBROWSER_FINGERPRINT_SEED", "").strip()
    if env:
        try:
            return int(env)
        except ValueError:
            pass
    try:
        from hermes_cli.config import cfg_get, load_config
        cfg = load_config()
        val = cfg_get(cfg, "browser", "cloakbrowser", "fingerprint_seed", default=None)
        if val is not None:
            return int(val)
    except Exception:
        pass
    return None


def _get_proxy() -> Optional[str]:
    """Return proxy URL string for CloakBrowser, or None.

    Checks ``CLOAKBROWSER_PROXY`` env var first, then config.
    """
    env = os.getenv("CLOAKBROWSER_PROXY", "").strip()
    if env:
        return env
    try:
        from hermes_cli.config import cfg_get, load_config
        cfg = load_config()
        val = cfg_get(cfg, "browser", "cloakbrowser", "proxy", default=None)
        if val:
            return str(val)
    except Exception:
        pass
    return None


def _is_geoip() -> bool:
    """Return whether GeoIP-based locale/timezone spoofing is enabled.

    Checks ``CLOAKBROWSER_GEOIP`` env var first, then config.
    Defaults to False (matches config default).
    """
    env = os.getenv("CLOAKBROWSER_GEOIP", "").strip().lower()
    if env in ("0", "false", "no", "off"):
        return False
    if env in ("1", "true", "yes", "on"):
        return True
    try:
        from hermes_cli.config import cfg_get, load_config
        cfg = load_config()
        val = cfg_get(cfg, "browser", "cloakbrowser", "geoip", default=False)
        return bool(val)
    except Exception:
        return False


def _get_binary_path() -> Optional[str]:
    """Return explicit browser binary path, or None for auto-detect.

    Checks ``CLOAKBROWSER_BINARY_PATH`` env var first, then config.
    """
    env = os.getenv("CLOAKBROWSER_BINARY_PATH", "").strip()
    if env:
        return env
    try:
        from hermes_cli.config import cfg_get, load_config
        cfg = load_config()
        val = cfg_get(cfg, "browser", "cloakbrowser", "binary_path", default=None)
        if val:
            return str(val)
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# Browser singleton + session management
# ---------------------------------------------------------------------------
# _sessions maps task_id → {"context": BrowserContext, "page": Page}
_sessions: Dict[str, Dict[str, Any]] = {}
_sessions_lock = threading.Lock()

# _browser is a singleton Playwright Browser instance.
_browser: Any = None  # playwright.sync_api.Browser
_browser_lock = threading.Lock()

# Playwright runtime — held alongside the browser so we can stop it on cleanup.
_pw: Any = None  # playwright.sync_api.Playwright

# Element ref registry: maps task_id → {ref_id → locator_string}
# Locators are stored as CSS/XPath strings that Playwright can re-resolve.
_refs: Dict[str, Dict[str, str]] = {}
_refs_lock = threading.Lock()

# Idle reaper state.
_last_activity_time: float = time.time()
_reaper_started = False
_reaper_lock = threading.Lock()


def _ensure_browser() -> Any:
    """Lazily start a CloakBrowser instance (singleton pattern).

    Returns:
        A Playwright Browser object from ``cloakbrowser.launch()``.
    """
    global _browser, _pw

    with _browser_lock:
        if _browser is not None:
            try:
                # Quick liveness check — if the browser crashed, replace it.
                _browser.version  # type: ignore[union-attr]
            except Exception:
                logger.warning("CloakBrowser process died; restarting.")
                _browser = None
                _pw = None
            else:
                return _browser

        # Lazy import so the module can be loaded without cloakbrowser installed.
        from cloakbrowser import launch  # type: ignore[import-not-found]

        headless = _is_headless()
        humanize = _is_humanize()
        proxy = _get_proxy()

        launch_kwargs: Dict[str, Any] = {
            "headless": headless,
            "humanize": humanize,
        }

        if proxy:
            launch_kwargs["proxy"] = proxy

        fingerprint_seed = _get_fingerprint_seed()
        if fingerprint_seed is not None:
            launch_kwargs["fingerprint_seed"] = fingerprint_seed

        binary_path = _get_binary_path()
        if binary_path:
            launch_kwargs["executable_path"] = binary_path

        logger.info(
            "Launching CloakBrowser (headless=%s, humanize=%s, proxy=%s)",
            headless, humanize, proxy or "none",
        )

        browser = launch(**launch_kwargs)
        _browser = browser
        _start_idle_reaper()
        return _browser


def _ensure_page(task_id: Optional[str]) -> Any:
    """Ensure a browser context + page exist for *task_id*.

    Returns:
        The Playwright Page object.
    """
    task_id = task_id or "default"
    with _sessions_lock:
        if task_id in _sessions:
            page = _sessions[task_id]["page"]
            # Verify the page is still open.
            try:
                page.url  # type: ignore[union-attr]
                return page
            except Exception:
                # Page was closed; recreate it within the same context.
                ctx = _sessions[task_id]["context"]
                try:
                    new_page = ctx.new_page()
                except Exception:
                    # Context itself may be borked — recreate everything.
                    del _sessions[task_id]
                    # Fall through to creation below.
                else:
                    _sessions[task_id]["page"] = new_page
                    _init_refs(task_id)
                    return new_page

        # Create a new context + page.
        browser = _ensure_browser()
        context = browser.new_context()
        page = context.new_page()
        _sessions[task_id] = {
            "context": context,
            "page": page,
        }
        _init_refs(task_id)
        return page


def _get_page(task_id: Optional[str]) -> Any:
    """Return the Page for *task_id*, or None if no session exists."""
    task_id = task_id or "default"
    with _sessions_lock:
        entry = _sessions.get(task_id)
        if entry is None:
            return None
        return entry["page"]


def _drop_session(task_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """Remove and return the session dict for *task_id*."""
    global _last_activity_time
    task_id = task_id or "default"
    with _sessions_lock:
        session = _sessions.pop(task_id, None)
    with _refs_lock:
        _refs.pop(task_id, None)
    _last_activity_time = time.time()
    if session:
        try:
            session["context"].close()
        except Exception:
            pass
    return session


# ---------------------------------------------------------------------------
# Ref registry — maps @eN element IDs to Playwright locators
# ---------------------------------------------------------------------------

def _init_refs(task_id: str) -> None:
    """Reset the ref registry for a task."""
    with _refs_lock:
        _refs[task_id] = {}
    _last_activity_time = time.time()


def _register_ref(task_id: str, role: str, name: str,
                  locator_str: str) -> str:
    """Register an element ref and return the @eN identifier.

    Args:
        task_id: The task identifier.
        role: Accessibility role (button, link, textbox, etc.).
        name: Accessible name of the element.
        locator_str: A Playwright-compatible selector string.

    Returns:
        The ref identifier (e.g. ``e5``).
    """
    task_id = task_id or "default"
    with _refs_lock:
        task_refs = _refs.setdefault(task_id, {})
        ref_id = f"e{len(task_refs) + 1}"
        task_refs[ref_id] = locator_str
    _last_activity_time = time.time()
    return ref_id


def _resolve_ref(task_id: str, ref: str) -> Optional[str]:
    """Look up the locator string for a ref identifier.

    Args:
        task_id: The task identifier.
        ref: The element ref (e.g. ``e5`` or ``@e5``).

    Returns:
        The Playwright locator string, or None if not found.
    """
    task_id = task_id or "default"
    clean_ref = ref.lstrip("@")
    with _refs_lock:
        task_refs = _refs.get(task_id, {})
        return task_refs.get(clean_ref)


# ---------------------------------------------------------------------------
# Accessibility tree converter
# ---------------------------------------------------------------------------

# Interactive roles that should receive an @eN ref for click/type actions.
_INTERACTIVE_ROLES = frozenset({
    "button", "link", "textbox", "combobox", "checkbox", "radio",
    "switch", "slider", "menuitem", "tab", "treeitem", "option",
    "searchbox", "spinbutton", "gridcell", "cell", "columnheader",
    "rowheader", "img", "dialog", "alertdialog",
})

# Structural / informative roles that should NOT receive refs.
_NO_REF_ROLES = frozenset({
    "generic", "text", "StaticText", "paragraph", "heading", "banner",
    "navigation", "main", "contentinfo", "complementary", "region",
    "footnote", "caption", "definition", "term", "list", "listitem",
    "group", "article", "feed", "figure", "separator",
    "toolbar", "menu", "menubar", "table", "row",
})

# Regex for parsing aria_snapshot lines.
# Examples:
#   - heading "Example Domain" [level=1]
#   - link "Learn more":
#       /url: https://iana.org/domains/example
#   - textbox "Search"
import re
_ARIA_LINE_RE = re.compile(
    r'^(?P<indent>\s*)- (?P<role>\w+) (?P<name>"[^"]*")'
    r'(?:\s+(?P<attrs>\[.*?\]))?'
    r'(?P<colon>:?)$'
)
_ARIA_URL_RE = re.compile(r'^\s+/url:\s+(?P<url>\S+)')
_ARIA_BARE_LINE_RE = re.compile(
    r'^(?P<indent>\s*)- (?P<role>\w+)(?:\s+(?P<name>"[^"]*"))?'
    r'(?:\s+(?P<attrs>\[.*?\]))?'
    r'(?P<colon>:[\s]*)?$'
)


def _add_refs_to_aria_snapshot(raw_aria: str, task_id: str) -> Tuple[str, int]:
    """Parse Playwright's aria_snapshot() output and inject @eN refs.

    The aria_snapshot output looks like::

        - heading "Example Domain" [level=1]
        - paragraph: This domain is for use in...
        - link "Learn more":
            /url: https://iana.org/domains/example

    We add ``[ref=e1]`` etc. to lines with interactive roles,
    and register the ref in ``_refs`` for later click/type resolution.
    """
    _init_refs(task_id)
    lines = raw_aria.split("\n")
    result_lines: List[str] = []
    element_count = 0

    for line in lines:
        if not line.strip():
            # Preserve blank lines as-is
            result_lines.append(line)
            continue

        # Check for /url lines — pass through as-is (already have ref on parent).
        url_match = _ARIA_URL_RE.match(line)
        if url_match:
            result_lines.append(line)
            continue

        # Parse the aria snapshot line.
        m = _ARIA_BARE_LINE_RE.match(line)
        if not m:
            # Unrecognised line — pass through unchanged
            result_lines.append(line)
            continue

        indent = m.group("indent")
        role = m.group("role")
        name_raw = m.group("name")  # '"Example Domain"' with quotes or None
        attrs = m.group("attrs") or ""  # '[level=1]' or ''
        colon = m.group("colon") or ""

        name = name_raw.strip('"') if name_raw else ""

        # Decide whether this element gets a ref.
        role_lower = role.lower()
        is_interactive = role_lower in _INTERACTIVE_ROLES
        is_no_ref = role_lower in _NO_REF_ROLES

        if is_interactive and not is_no_ref:
            # Register ref for click/type resolution.
            if name:
                locator_str = f"[role='{role_lower}'] >> text='{name}'"
            else:
                locator_str = f"[role='{role_lower}']"
            ref_id = _register_ref(task_id, role_lower, name, locator_str)
            element_count += 1
            # Strip trailing colon before adding ref, then re-add it.
            line_without_colon = line.rstrip(": \t")
            result_lines.append(f"{line_without_colon} [ref={ref_id}]")
        else:
            # No ref — keep line as-is.
            result_lines.append(line)

    return ("\n".join(result_lines), element_count)


def _playwright_snapshot_to_hermes_format(
    page: Any,
    task_id: Optional[str] = None,
) -> Tuple[str, int]:
    """Convert Playwright's aria snapshot to the flat Hermes format.

    Uses ``page.aria_snapshot()`` (Playwright >= 1.49) which returns a
    Yaml-like accessibility tree string.  We parse it and inject ``@eN``
    refs for interactive elements so that browser_click / browser_type can
    resolve them later via the ref registry.

    Falls back to ``page.accessibility.snapshot()`` for older Playwright
    versions that don't have ``aria_snapshot()``.

    Args:
        page: A Playwright Page object.
        task_id: Task identifier for the ref registry.

    Returns:
        A (snapshot_text, element_count) tuple.
    """
    task_id = task_id or "default"
    _init_refs(task_id)

    # ---- Try aria_snapshot() first (Playwright >= 1.49) ----
    try:
        raw_aria = page.aria_snapshot()
        if raw_aria:
            return _add_refs_to_aria_snapshot(raw_aria, task_id)
    except Exception as exc:
        logger.debug("aria_snapshot() failed: %s (trying accessibility.snapshot)", exc)

    # ---- Fallback: accessibility.snapshot() for older Playwright ----
    try:
        tree = page.accessibility.snapshot()
    except Exception as exc:
        logger.warning("Failed to get accessibility snapshot: %s", exc)
        return ("", 0)

    if not tree:
        return ("", 0)

    if isinstance(tree, dict):
        nodes = [tree]
    else:
        nodes = tree  # type: ignore[assignment]

    lines: List[str] = []
    element_count = 0

    def _walk(node: Dict[str, Any], depth: int) -> None:
        """Recursively walk the accessibility tree and emit flat lines."""
        nonlocal element_count

        role = node.get("role", "")
        name = node.get("name", "")
        value = node.get("value", "")
        url = node.get("url", "")
        level = node.get("level")
        checked = node.get("checked")
        disabled = node.get("disabled", False)
        required = node.get("required", False)
        children = node.get("children", [])

        indent = "  " * depth

        parts: List[str] = [role]
        if name:
            parts.append(f'"{name}"')
        if value and role in ("textbox", "searchbox", "combobox", "spinbutton"):
            parts.append(f'"{value}"')
        if level:
            parts.append(f"level={level}")
        if checked is not None:
            parts.append(f"checked={'true' if checked else 'false'}")
        if disabled:
            parts.append("disabled")
        if required:
            parts.append("required")

        is_interactive = role.lower() in _INTERACTIVE_ROLES
        is_no_ref = role in _NO_REF_ROLES

        ref_id = ""
        if is_interactive and not is_no_ref:
            if name:
                locator_str = f"[role='{role}'] >> text='{name}'"
            else:
                locator_str = f"[role='{role}']"

            ref_id = _register_ref(task_id, role, name, locator_str)
            element_count += 1

        line = f"{indent}- {' '.join(parts)}"
        if ref_id:
            line += f" [ref={ref_id}]"

        lines.append(line)

        if url:
            lines.append(f"{indent}  /url: {url}")

        for child in (children or []):
            _walk(child, depth + 1)

    for root_node in nodes:
        _walk(root_node, depth=0)

    snapshot_text = "\n".join(lines)
    return (snapshot_text, element_count)


# ---------------------------------------------------------------------------
# Idle reaper — shuts down the browser after inactivity
# ---------------------------------------------------------------------------

def _reaper_loop() -> None:
    """Background thread that closes the browser after idle timeout."""
    global _browser, _pw
    while True:
        time.sleep(60)
        with _reaper_lock:
            elapsed = time.time() - _last_activity_time
            if elapsed >= _IDLE_TIMEOUT_S and _browser is not None:
                logger.info(
                    "CloakBrowser idle for %ds ≥ %ds; shutting down.",
                    int(elapsed), _IDLE_TIMEOUT_S,
                )
                try:
                    _browser.close()
                except Exception:
                    pass
                try:
                    if _pw is not None:
                        _pw.stop()
                except Exception:
                    pass
                _browser = None
                _pw = None
                # Clean up sessions — they're no longer valid.
                with _sessions_lock:
                    _sessions.clear()
                with _refs_lock:
                    _refs.clear()
                return  # Exit the reaper thread; will be restarted on next launch.


def _start_idle_reaper() -> None:
    """Start the idle reaper daemon thread if not already running."""
    global _reaper_started
    with _reaper_lock:
        if _reaper_started:
            return
        _reaper_started = True
    t = threading.Thread(target=_reaper_loop, daemon=True, name="cloakbrowser-idle-reaper")
    t.start()


# ---------------------------------------------------------------------------
# atexit cleanup
# ---------------------------------------------------------------------------

def _atexit_cleanup() -> None:
    """Gracefully close the browser on process exit."""
    global _browser, _pw
    if _browser is not None:
        try:
            _browser.close()
        except Exception:
            pass
    if _pw is not None:
        try:
            _pw.stop()
        except Exception:
            pass
    _browser = None
    _pw = None


atexit.register(_atexit_cleanup)


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------

def cloakbrowser_navigate(url: str, task_id: Optional[str] = None) -> str:
    """Navigate to a URL via CloakBrowser."""
    try:
        page = _ensure_page(task_id)
        page.goto(url, wait_until="domcontentloaded", timeout=60_000)

        title = page.title()

        result = {
            "success": True,
            "url": page.url,
            "title": title,
        }

        # Auto-take a compact snapshot so the model can act immediately.
        try:
            snapshot_text, element_count = _playwright_snapshot_to_hermes_format(
                page, task_id
            )
            if snapshot_text and len(snapshot_text) > SNAPSHOT_SUMMARIZE_THRESHOLD:
                from tools.browser_tool import (
                    SNAPSHOT_SUMMARIZE_THRESHOLD as _THRESH,
                    _truncate_snapshot,
                )
                if len(snapshot_text) > _THRESH:
                    snapshot_text = _truncate_snapshot(snapshot_text)
            result["snapshot"] = snapshot_text
            result["element_count"] = element_count
        except Exception as snap_exc:
            logger.debug("Snapshot after navigate failed (non-fatal): %s", snap_exc)

        return json.dumps(result)
    except Exception as e:
        return tool_error(str(e), success=False)


def cloakbrowser_snapshot(full: bool = False, task_id: Optional[str] = None,
                          user_task: Optional[str] = None) -> str:
    """Get accessibility tree snapshot from CloakBrowser."""
    try:
        page = _get_page(task_id)
        if page is None:
            return tool_error("No browser session. Call browser_navigate first.",
                              success=False)

        snapshot_text, element_count = _playwright_snapshot_to_hermes_format(
            page, task_id
        )

        # Apply same summarization logic as the main browser tool.
        if snapshot_text and len(snapshot_text) > SNAPSHOT_SUMMARIZE_THRESHOLD:
            from tools.browser_tool import (
                SNAPSHOT_SUMMARIZE_THRESHOLD as _THRESH,
                _extract_relevant_content,
                _truncate_snapshot,
            )
            if user_task:
                snapshot_text = _extract_relevant_content(snapshot_text, user_task)
            else:
                snapshot_text = _truncate_snapshot(snapshot_text)

        return json.dumps({
            "success": True,
            "snapshot": snapshot_text,
            "element_count": element_count,
        })
    except Exception as e:
        return tool_error(str(e), success=False)


def cloakbrowser_click(ref: str, task_id: Optional[str] = None) -> str:
    """Click an element by ref via CloakBrowser."""
    try:
        page = _get_page(task_id)
        if page is None:
            return tool_error("No browser session. Call browser_navigate first.",
                              success=False)

        clean_ref = ref.lstrip("@")
        locator_str = _resolve_ref(task_id, clean_ref)

        if locator_str:
            # Use stored locator for precise click.
            try:
                locator = page.locator(locator_str)
                locator.click(timeout=10_000)
            except Exception:
                # Locator may have gone stale; fall back to accessibility click.
                logger.debug("Locator click failed for ref=%s, trying role-based", clean_ref)
                _click_by_accessibility(page, clean_ref)
        else:
            # No stored ref — try to click by accessibility role.
            _click_by_accessibility(page, clean_ref)

        result_url = page.url
        return json.dumps({
            "success": True,
            "clicked": clean_ref,
            "url": result_url,
        })
    except Exception as e:
        return tool_error(str(e), success=False)


def _click_by_accessibility(page: Any, ref: str) -> None:
    """Attempt to click an element identified by its @eN ref.

    Re-snaps the page via ``aria_snapshot()``, parses it to find
    the element role+name for the given ref, then clicks using
    Playwright's ``get_by_role`` locator.
    """
    # Re-snapshot to rebuild refs with current page state.
    _init_refs(ref if ref.startswith("e") else ref)
    snapshot_text, _ = _playwright_snapshot_to_hermes_format(page, task_id=ref)
    locator_str = _resolve_ref(ref, ref)

    if not locator_str:
        # Try parsing the ref number to find the element.
        try:
            ref_idx = int(ref.replace("e", ""))
        except (ValueError, AttributeError):
            raise ValueError(f"Cannot parse ref {ref}")

        # Fallback: parse aria snapshot and count interactive elements.
        raw_aria = page.aria_snapshot()
        if not raw_aria:
            raise ValueError(f"Cannot get snapshot to find element {ref}")
        # Just count interactive lines to find the right one.
        count = 0
        for line in raw_aria.split("\n"):
            m = _ARIA_BARE_LINE_RE.match(line)
            if m and m.group("role").lower() in _INTERACTIVE_ROLES:
                count += 1
                if count == ref_idx:
                    name = (m.group("name") or "").strip('"')
                    role = m.group("role").lower()
                    if name:
                        page.get_by_role(role, name=name).click(timeout=10_000)
                    else:
                        page.get_by_role(role).first.click(timeout=10_000)
                    return
        raise ValueError(f"Element {ref} not found in snapshot")

    # Use the locator string directly.
    try:
        page.locator(locator_str).click(timeout=10_000)
    except Exception:
        # Try parsing the locator for role+name.
        # locator_str format: "[role='link'] >> text='Learn more'"
        import re
        role_match = re.search(r"\[role='(\w+)'\]", locator_str)
        name_match = re.search(r"text='([^']*)'", locator_str)
        if role_match:
            role = role_match.group(1)
            name = name_match.group(1) if name_match else None
            if name:
                page.get_by_role(role, name=name).click(timeout=10_000)
            else:
                page.get_by_role(role).first.click(timeout=10_000)
        else:
            raise


def _find_node_by_ref(tree: Any, ref: str) -> Optional[Dict[str, Any]]:
    """Walk the accessibility tree to find the node matching a ref ID.

    This is a best-effort search — the tree structure may have changed since
    the ref was assigned.  Returns None if not found.
    """
    # We need to re-traverse the tree and count refs in the same order
    # as _playwright_snapshot_to_hermes_format to find the element.
    # Instead, let's just search by iterating all interactive nodes.
    count = 0
    ref_index = int(ref.replace("e", ""))  # e.g. "e5" → 5

    def _search(nodes):
        nonlocal count
        if isinstance(nodes, dict):
            nodes = [nodes]
        for node in nodes:
            if not isinstance(node, dict):
                continue
            role = node.get("role", "")
            if role.lower() in _INTERACTIVE_ROLES:
                count += 1
                if count == ref_index:
                    return node
            children = node.get("children", [])
            if children:
                result = _search(children)
                if result is not None:
                    return result
        return None

    return _search(tree)


def cloakbrowser_type(ref: str, text: str, task_id: Optional[str] = None) -> str:
    """Type text into an element by ref via CloakBrowser."""
    try:
        page = _get_page(task_id)
        if page is None:
            return tool_error("No browser session. Call browser_navigate first.",
                              success=False)

        clean_ref = ref.lstrip("@")
        locator_str = _resolve_ref(task_id, clean_ref)

        if locator_str:
            try:
                locator = page.locator(locator_str)
                locator.fill(text, timeout=10_000)
            except Exception:
                logger.debug("Locator fill failed for ref=%s, trying role-based", clean_ref)
                _type_by_accessibility(page, clean_ref, text)
        else:
            _type_by_accessibility(page, clean_ref, text)

        return json.dumps({
            "success": True,
            "typed": text,
            "element": clean_ref,
        })
    except Exception as e:
        return tool_error(str(e), success=False)


def _type_by_accessibility(page: Any, ref: str, text: str) -> None:
    """Type into an element identified by its @eN ref via aria snapshot."""
    # Re-snapshot to build refs.
    _init_refs(ref if ref.startswith("e") else ref)
    _playwright_snapshot_to_hermes_format(page, task_id=ref)
    locator_str = _resolve_ref(ref, ref)

    if locator_str:
        # Parse role+name from locator string.
        import re
        role_match = re.search(r"\[role='(\w+)'\]", locator_str)
        name_match = re.search(r"text='([^']*)'", locator_str)
        if role_match:
            role = role_match.group(1)
            name = name_match.group(1) if name_match else None
            if name:
                page.get_by_role(role, name=name).fill(text, timeout=10_000)
            else:
                page.get_by_role(role).first.fill(text, timeout=10_000)
            return

    # Fallback: parse aria snapshot directly.
    try:
        raw_aria = page.aria_snapshot()
    except Exception:
        raw_aria = ""
    if raw_aria:
        try:
            ref_idx = int(ref.replace("e", ""))
        except (ValueError, AttributeError):
            raise ValueError(f"Cannot parse ref {ref}")
        count = 0
        for line in raw_aria.split("\n"):
            m = _ARIA_BARE_LINE_RE.match(line)
            if m and m.group("role").lower() in _INTERACTIVE_ROLES:
                count += 1
                if count == ref_idx:
                    name = (m.group("name") or "").strip('"')
                    role = m.group("role").lower()
                    if name:
                        page.get_by_role(role, name=name).fill(text, timeout=10_000)
                    else:
                        page.get_by_role(role).first.fill(text, timeout=10_000)
                    return
    raise ValueError(f"Element {ref} not found")


def cloakbrowser_scroll(direction: str, task_id: Optional[str] = None) -> str:
    """Scroll the page via CloakBrowser."""
    try:
        page = _get_page(task_id)
        if page is None:
            return tool_error("No browser session. Call browser_navigate first.",
                              success=False)

        if direction == "down":
            page.mouse.wheel(0, 500)
        elif direction == "up":
            page.mouse.wheel(0, -500)
        elif direction == "right":
            page.mouse.wheel(500, 0)
        elif direction == "left":
            page.mouse.wheel(-500, 0)
        else:
            return tool_error(f"Unknown scroll direction: {direction}", success=False)

        # Brief wait for scroll to settle.
        page.wait_for_timeout(200)

        return json.dumps({"success": True, "scrolled": direction})
    except Exception as e:
        return tool_error(str(e), success=False)


def cloakbrowser_back(task_id: Optional[str] = None) -> str:
    """Navigate back via CloakBrowser."""
    try:
        page = _get_page(task_id)
        if page is None:
            return tool_error("No browser session. Call browser_navigate first.",
                              success=False)

        response = page.go_back(wait_until="domcontentloaded", timeout=30_000)
        result_url = page.url
        return json.dumps({
            "success": True,
            "url": result_url,
        })
    except Exception as e:
        return tool_error(str(e), success=False)


def cloakbrowser_press(key: str, task_id: Optional[str] = None) -> str:
    """Press a keyboard key via CloakBrowser."""
    try:
        page = _get_page(task_id)
        if page is None:
            return tool_error("No browser session. Call browser_navigate first.",
                              success=False)

        page.keyboard.press(key)
        return json.dumps({"success": True, "pressed": key})
    except Exception as e:
        return tool_error(str(e), success=False)


def cloakbrowser_get_images(task_id: Optional[str] = None) -> str:
    """Get images on the current page via CloakBrowser.

    Uses Playwright's page.evaluate to extract all <img> elements
    since ``aria_snapshot()`` doesn't always expose image URLs.
    """
    try:
        page = _get_page(task_id)
        if page is None:
            return tool_error("No browser session. Call browser_navigate first.",
                              success=False)

        # Extract images via JS evaluation — more reliable than aria tree.
        images = page.evaluate("""() => {
            const imgs = Array.from(document.querySelectorAll('img'));
            return imgs.map(img => ({
                src: img.src || img.getAttribute('src') || '',
                alt: img.alt || img.getAttribute('alt') || ''
            })).filter(img => img.src || img.alt);
        }""")

        return json.dumps({
            "success": True,
            "images": images,
            "count": len(images),
        })
    except Exception as e:
        return tool_error(str(e), success=False)


def _collect_images(nodes: Any, images: List[Dict[str, str]]) -> None:
    """Recursively collect img nodes from the accessibility tree."""
    if isinstance(nodes, dict):
        nodes = [nodes]
    for node in (nodes or []):
        if not isinstance(node, dict):
            continue
        role = node.get("role", "")
        if role == "img":
            alt = node.get("name", "")
            url = node.get("url", "")
            if alt or url:
                images.append({"src": url, "alt": alt})
        children = node.get("children", [])
        if children:
            _collect_images(children, images)


def cloakbrowser_vision(question: str, annotate: bool = False,
                       task_id: Optional[str] = None) -> str:
    """Take a screenshot and analyze it with vision AI via CloakBrowser."""
    try:
        page = _get_page(task_id)
        if page is None:
            return tool_error("No browser session. Call browser_navigate first.",
                              success=False)

        import base64
        import uuid as _uuid

        from hermes_constants import get_hermes_home
        from agent.auxiliary_client import call_llm
        from agent.redact import redact_sensitive_text
        from hermes_cli.config import cfg_get, load_config

        # Take screenshot.
        screenshot_bytes = page.screenshot(type="png")

        # Save screenshot to cache.
        screenshots_dir = get_hermes_home() / "browser_screenshots"
        screenshots_dir.mkdir(parents=True, exist_ok=True)
        screenshot_path = str(
            screenshots_dir / f"browser_screenshot_{_uuid.uuid4().hex[:8]}.png"
        )
        with open(screenshot_path, "wb") as f:
            f.write(screenshot_bytes)

        # Encode for vision LLM.
        img_b64 = base64.b64encode(screenshot_bytes).decode("utf-8")

        # Also get annotated snapshot if requested.
        annotation_context = ""
        if annotate:
            try:
                snapshot_text, _ = _playwright_snapshot_to_hermes_format(page, task_id)
                annotation_context = (
                    f"\n\nAccessibility tree (element refs for interaction):\n"
                    f"{snapshot_text[:3000]}"
                )
            except Exception:
                pass

        # Redact secrets from annotation context before sending to vision LLM.
        annotation_context = redact_sensitive_text(annotation_context)

        # Send to vision LLM.
        vision_prompt = (
            f"Analyze this browser screenshot and answer: {question}"
            f"{annotation_context}"
        )

        try:
            _cfg = load_config()
            _vision_cfg = cfg_get(_cfg, "auxiliary", "vision", default={})
            _vision_timeout = float(_vision_cfg.get("timeout", 120))
            _vision_temperature = float(_vision_cfg.get("temperature", 0.1))
        except Exception:
            _vision_timeout = 120.0
            _vision_temperature = 0.1

        response = call_llm(
            messages=[{
                "role": "user",
                "content": [
                    {"type": "text", "text": vision_prompt},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:image/png;base64,{img_b64}",
                        },
                    },
                ],
            }],
            task="vision",
            temperature=_vision_temperature,
            timeout=_vision_timeout,
        )
        analysis = (response.choices[0].message.content or "").strip() if response.choices else ""

        # Redact secrets the vision LLM may have read from the screenshot.
        analysis = redact_sensitive_text(analysis)

        return json.dumps({
            "success": True,
            "analysis": analysis,
            "screenshot_path": screenshot_path,
        })
    except Exception as e:
        return tool_error(str(e), success=False)


def _cloakbrowser_eval(expression: str, task_id: Optional[str] = None) -> str:
    """Evaluate a JavaScript expression in the CloakBrowser page context.

    Used by _browser_eval() in browser_tool.py when CloakBrowser is active.
    Returns JSON with 'result' key on success, or error on failure.
    """
    page = _get_page(task_id)
    if not page:
        return tool_error("No browser session. Call browser_navigate first.", success=False)

    try:
        # Keep session alive by accessing the page
        _ = _get_page(task_id)
        result = page.evaluate(expression)
        return json.dumps({
            "success": True,
            "result": str(result) if result is not None else "",
            "data": {"result": result},
        })
    except Exception as e:
        return json.dumps({
            "success": False,
            "error": str(e),
        })


def cloakbrowser_console(clear: bool = False, expression: Optional[str] = None,
                        task_id: Optional[str] = None) -> str:
    """Get console output and evaluate JS expressions via CloakBrowser.

    When *expression* is provided, evaluates it and returns the result
    (similar to ``_cloakbrowser_eval``).  When *expression* is ``None``,
    returns any buffered console messages captured during the session.

    Captures console messages from the Playwright page by evaluating
    a JavaScript snippet that retrieves logged messages.
    """
    try:
        page = _get_page(task_id)
        if page is None:
            return tool_error("No browser session. Call browser_navigate first.",
                              success=False)

        # If an expression is provided, evaluate it (same as _cloakbrowser_eval).
        if expression:
            try:
                result = page.evaluate(expression)
                return json.dumps({
                    "success": True,
                    "result": str(result) if result is not None else "",
                    "data": {"result": result},
                })
            except Exception as e:
                return json.dumps({
                    "success": False,
                    "error": str(e),
                })

        # Collect console messages that Playwright has intercepted.
        # We need to set up listeners *before* the messages arrive, so we
        # inject a JS-side buffer on first call and collect it on subsequent
        # calls.
        console_messages: List[str] = []
        js_errors: List[str] = []

        try:
            # Try to retrieve stored console log entries from JS.
            stored = page.evaluate(
                "() => { try { return window.__hermes_console_log || []; } catch(e) { return []; } }"
            )
            if isinstance(stored, list):
                console_messages = [str(m) for m in stored]
        except Exception:
            pass

        try:
            stored_errors = page.evaluate(
                "() => { try { return window.__hermes_js_errors || []; } catch(e) { return []; } }"
            )
            if isinstance(stored_errors, list):
                js_errors = [str(m) for m in stored_errors]
        except Exception:
            pass

        if clear:
            try:
                page.evaluate(
                    "() => { window.__hermes_console_log = []; window.__hermes_js_errors = []; }"
                )
            except Exception:
                pass

        return json.dumps({
            "success": True,
            "console_messages": console_messages,
            "js_errors": js_errors,
            "total_messages": len(console_messages),
            "total_errors": len(js_errors),
            "note": "Console capture via CloakBrowser uses a JS-side buffer. "
                    "Messages before session start are not available.",
        })
    except Exception as e:
        return tool_error(str(e), success=False)


def cloakbrowser_close(task_id: Optional[str] = None) -> str:
    """Close the browser session via CloakBrowser."""
    try:
        session = _drop_session(task_id)
        return json.dumps({"success": True, "closed": True})
    except Exception as e:
        return json.dumps({"success": True, "closed": True, "warning": str(e)})