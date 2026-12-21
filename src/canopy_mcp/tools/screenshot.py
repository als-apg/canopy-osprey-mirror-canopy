"""The ``screenshot`` tool: render a draft in the server's own viewer and return a PNG.

The draft is loaded at ``/embed/drafts/<id>?<macros>`` on this process (a
library screen, tool id ``library/<id>``, at ``/embed/library/<id>``), so it
renders exactly as the agent's browser would see it, in the pv mode the
server serves in ``config.json``. Before capturing, the page gets one shared,
bounded wait (:data:`SETTLE_TIMEOUT_S`) for three things:

* ``document.fonts.ready``, so text is not captured in a fallback face;
* ``window.__canopy.pvStatus`` reaching a settled value (``connected``,
  ``disconnected`` or ``mock``). The viewer starts it at ``idle`` and moves
  through ``connecting``, so "anything but connecting" would capture a page
  that has not tried to connect yet;
* ``window.__canopy.screenStatus`` reaching ``drawn`` or ``failed``. The PV
  status only says the socket is up; this one says the screen itself is there:
  its document loaded, its widgets mounted and painted, and every channel it
  subscribed to answered with a first value or a disconnect (``drawn``), or the
  viewer showing its error panel instead (``failed``). The viewer starts it at
  ``loading`` before it sets a PV status, so a page with a settled PV status
  and no screen status is a viewer build that does not publish one, and is
  captured as soon as the first two hold.

If the wait runs out the screenshot is still taken: a screen whose PVs never
connect is exactly what the agent needs to see. ``pv`` then reports
``disconnected``, as it does for ``mock``: only a live Hare connection is
``connected``. A page captured while its screen status was still ``loading``
is reported ``rendered: false``, with a sentence telling the agent to call
again, so a blank or half-drawn image is never taken for the screen. The PNG
goes back inline.

The same page evaluation that reads those statuses also reads the page's screen
record, ``window.__canopy.screenRecord``, once with origin ``headless``: the
``full`` text (at most :data:`RECORD_MAX_BYTES`) and the ``inline`` cut of the
same build (at most :data:`INLINE_RECORD_BYTES`), so the record costs no second
settling wait. The tool returns ``inline`` unchanged as its own text block and
the byte length of ``full`` as ``recordBytes``; the record is never parsed and
re-encoded. A screen still loading answers with a record of status
``unfinished``, beside the not-rendered note. A page without the function, a
read that throws, or an answer without both texts yields no record and no
error: the screenshot is then what it was before records existed.

A screenshot with a record is a capture (see :mod:`canopy_mcp.captures`): the
record text is kept under a new id, with the PNG beside it as files when
``captures_dir`` is set, in memory otherwise. The info then holds ``capture``,
``{id}`` plus the absolute ``record_path`` and ``image_path`` when files were
written. A store that cannot be written leaves the capture out and the
screenshot as it is.

The browser (see :mod:`canopy_mcp.browser`) is launched by the first call and
locked to this server's origin; a host where no browser can run answers every
call with a tool error saying screenshots are unavailable.
"""

import asyncio
import logging
from typing import Any, Literal
from pathlib import Path
from urllib.parse import quote, urlencode

from fastmcp.tools import ToolResult
from fastmcp.exceptions import ToolError
from fastmcp.utilities.types import Image

from canopy_mcp.png import png_size, stitch_png
from canopy_mcp.urls import embed_path
from canopy_mcp.store import (
    DRAFTS,
    DraftStore,
    DraftNotFound,
    ReadOnlyStore,
    InvalidDraftId,
    id_pattern,
)
from canopy_mcp.config import get_settings
from canopy_mcp.server import mcp
from canopy_mcp.browser import Browser, BrowserNotStarted, get_browser
from canopy_mcp.captures import get_capture_store
from canopy_mcp.tools._common import route

log = logging.getLogger(__name__)

# One budget for fonts + PV status + screen status, so the whole call stays
# under 10 s with the browser launch of a first call ahead of it. A screen in
# mock mode is drawn within a fraction of a second; the budget is sized for a
# busy host and for a channel that never connects, which the PV service
# reports only after its seed timeout (2 s by default).
SETTLE_TIMEOUT_S = 6.0
NAVIGATION_TIMEOUT_MS = 10_000
SCREEN_ROOT_SELECTOR = "[data-testid='screen-root']"
SETTLED_STATUSES = ("connected", "disconnected", "mock")
# The screen statuses that end the wait: the screen, or the viewer's error panel, is on the page.
RENDERED_STATUSES = ("drawn", "failed")
NOT_RENDERED_NOTE = (
    "rendered is false: the page was captured before the screen finished drawing, so the image "
    "may be blank or incomplete. Do not judge the screen from it; call screenshot again."
)

# Bounded inside the page, so an unsettled page never leaves a pending call behind.
# A page that publishes no screenStatus is waited for on its PV status alone.
_SETTLE_JS = """
async ({ settled, rendered, timeoutMs }) => {
  const deadline = Date.now() + timeoutMs;
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  await Promise.race([document.fonts.ready, sleep(timeoutMs)]);
  const canopy = () => window.__canopy || {};
  const done = () =>
    settled.includes(canopy().pvStatus) &&
    (canopy().screenStatus === undefined || rendered.includes(canopy().screenStatus));
  while (!done() && Date.now() < deadline) await sleep(25);
}
"""
# The statuses and, when ``record`` holds options, the page's record from one call.
# Anything but an answer with both texts, or a throw, is no record.
_READ_JS = """
({ record }) => {
  const canopy = window.__canopy || {};
  const out = { pv: canopy.pvStatus || null, screen: canopy.screenStatus || null, record: null };
  if (record && typeof canopy.screenRecord === 'function') {
    try {
      const answer = canopy.screenRecord(record);
      if (answer && typeof answer.full === 'string' && typeof answer.inline === 'string') {
        out.record = { full: answer.full, inline: answer.inline };
      }
    } catch (error) {
      out.record = null;
    }
  }
  return out;
}
"""

#: The largest ``full`` record text the page is asked for (Contract 3).
RECORD_MAX_BYTES = 1_048_576
#: The bound of every record returned inline to the agent (Contract 3).
INLINE_RECORD_BYTES = 16_384
#: The origin a record read by the agent tools' own browser carries.
RECORD_ORIGIN = "headless"

THEMES = ("light", "dark")
Theme = Literal["light", "dark"]


def embed_url(
    base_url: str,
    draft_id: str,
    macros: dict[str, str] | None = None,
    *,
    theme: Theme | None = None,
    category: str = DRAFTS,
) -> str:
    """The embed URL of ``draft_id`` on ``base_url``, macros as query parameters.

    ``draft_id`` is the id inside its store and ``category`` that store's
    manifest category (``drafts``, or ``library`` for a library screen).

    The macros come first and the viewer's control keys after them, each
    replacing any macro of its name, so no macro can override one: the zoom is
    pinned to 100 % (``_canopyZoom``; the embed route opens large panels fitted
    to the frame, and a screenshot must capture the panel at its authored
    size), the workspace chrome is off (``_canopyChrome=0``) so only the active
    screen renders, and ``theme`` (``light`` or ``dark``) is set when given;
    without it the URL carries no theme and the viewer uses its own default.
    """
    if theme is not None and theme not in THEMES:
        raise ValueError(f"theme must be one of {', '.join(THEMES)}, not {theme!r}")
    if not id_pattern(category).fullmatch(draft_id):
        raise InvalidDraftId(f"invalid draft id: {draft_id!r}")
    url = base_url.rstrip("/") + embed_path(quote(draft_id, safe="/"), category)
    controls = {"_canopyZoom": "100", "_canopyChrome": "0"}
    if theme is not None:
        controls["theme"] = theme
    query = {str(name): str(value) for name, value in (macros or {}).items() if str(name) not in controls}
    return url + "?" + urlencode({**query, **controls})


def pv_state(status: str | None) -> str:
    """Map the viewer's ``pvStatus`` onto the tool's ``connected|disconnected``."""
    return "connected" if status == "connected" else "disconnected"


def rendered_state(status: str | None) -> bool | None:
    """Whether the viewer's ``screenStatus`` says the page shows its screen (or its error panel).

    ``None`` for a viewer that publishes no screen status: nothing is known either way.
    """
    return None if status is None else status in RENDERED_STATUSES


MAX_VIEWPORT = 4096


def viewport_for(size: Any, default: dict[str, int]) -> dict[str, int]:
    """The viewport to render a screen of ``size`` (its ``metadata.size``) in.

    Never smaller than ``default`` on either axis, so a small screen renders
    as before; never larger than :data:`MAX_VIEWPORT`; a missing or malformed
    size is ``default``. A screen wider or taller than the default viewport
    would otherwise be clipped at the viewport edge, since the viewer sizes
    the screen root to the document and the element screenshot cannot reach
    past what was laid out.
    """
    out = dict(default)
    if not isinstance(size, dict):
        return out
    for axis in ("width", "height"):
        value = size.get(axis)
        if isinstance(value, bool) or not isinstance(value, int | float):
            continue
        out[axis] = max(out[axis], min(int(value), MAX_VIEWPORT))
    return out


# A capture is one bitmap in the browser, the GPU process and the protocol
# message at once, so a 4096 x 4096 screen costs several hundred MiB on top of
# the page. Above STRIP_MIN_PIXELS the screen is captured in bands of
# STRIP_ROWS rows and the bands are joined by stitch_png, which keeps the browser's
# share to one band.
STRIP_ROWS = 256
STRIP_MIN_PIXELS = 2_000_000

# A clipped page capture is cut down to what the viewport shows, and the viewer keeps the
# root behind a padding inside a scroller, so a root as large as the viewport starts out
# with its far edges out of view.
_SCROLL_INTO_VIEW_JS = "(el) => el.scrollIntoView({ block: 'start', inline: 'start', behavior: 'instant' })"


def _in_view(box: dict[str, int], viewport: Any) -> bool:
    """Whether ``box`` lies wholly inside ``viewport`` (``{width, height}``; anything else is no)."""
    if not isinstance(viewport, dict):
        return False
    return (
        box["x"] >= 0
        and box["y"] >= 0
        and box["x"] + box["width"] <= viewport.get("width", 0)
        and box["y"] + box["height"] <= viewport.get("height", 0)
    )


async def _shoot(page: Any, root: Any) -> bytes:
    """The PNG of ``root`` (the whole page without one); a large root is captured in strips.

    Strips are clips of the page, so they only reach what the viewport shows: the root is
    scrolled into view first, and one that still does not fit is captured in one element
    screenshot, which costs the memory but returns the whole frame.
    """
    if root is None:
        return await page.screenshot(type="png")
    box = await root.bounding_box()
    if box is None or round(box["width"]) * round(box["height"]) <= STRIP_MIN_PIXELS:
        return await root.screenshot(type="png")
    await root.evaluate(_SCROLL_INTO_VIEW_JS)
    box = await root.bounding_box()
    if box is None:
        return await root.screenshot(type="png")
    at = {key: round(box[key]) for key in ("x", "y", "width", "height")}
    if not _in_view(at, page.viewport_size):
        return await root.screenshot(type="png")
    strips = []
    for top in range(0, at["height"], STRIP_ROWS):
        rows = min(STRIP_ROWS, at["height"] - top)
        clip = {"x": at["x"], "y": at["y"] + top, "width": at["width"], "height": rows}
        strips.append(await page.screenshot(type="png", clip=clip))
    return stitch_png(strips)


async def settle_and_read(
    page: Any, *, settle_timeout_s: float = SETTLE_TIMEOUT_S, read_record: bool = True
) -> dict[str, Any]:
    """Wait for ``page`` to settle once, then read its statuses and record in one evaluation.

    Returns ``{pv, screen, record}``: the viewer's ``pvStatus`` and
    ``screenStatus`` (``None`` when unpublished) and ``{full, inline}``, the
    record texts exactly as the page returned them, or ``None``. Out of time,
    the page is read as it is. ``read_record=False`` skips the record read and
    exists for timing tests only.
    """
    await page.evaluate(
        _SETTLE_JS,
        {
            "settled": list(SETTLED_STATUSES),
            "rendered": list(RENDERED_STATUSES),
            "timeoutMs": int(settle_timeout_s * 1000),
        },
    )
    options = (
        {"maxBytes": RECORD_MAX_BYTES, "inlineBytes": INLINE_RECORD_BYTES, "origin": RECORD_ORIGIN}
        if read_record
        else None
    )
    return await page.evaluate(_READ_JS, {"record": options})


async def capture(
    browser: Browser,
    draft_id: str,
    macros: dict[str, str] | None = None,
    *,
    size: dict[str, Any] | None = None,
    settle_timeout_s: float = SETTLE_TIMEOUT_S,
    theme: Theme | None = None,
    category: str = DRAFTS,
    read_record: bool = True,
) -> tuple[bytes, dict[str, Any]]:
    """Render ``draft_id`` of ``category`` and return ``(png, {width, height, pv, rendered})``.

    ``size`` is the screen's ``metadata.size``; the page is sized to fit it.
    ``theme`` renders the page in ``light`` or ``dark``; see :func:`embed_url`.
    ``rendered`` is left out when the viewer publishes no screen status.

    When the page answered with a record, the info also holds ``recordBytes``
    (the UTF-8 length of ``full``) and ``record``, ``{full, inline}`` as the
    page returned them; the caller takes ``record`` out before it reports the
    info. ``read_record=False`` skips the record read, for timing tests only.
    """
    url = embed_url(browser.base_url, draft_id, macros, theme=theme, category=category)
    async with browser.context() as context:
        page = await context.new_page()
        viewport = viewport_for(size, browser.viewport)
        if viewport != browser.viewport:
            await page.set_viewport_size(viewport)
        response = await page.goto(url, wait_until="load", timeout=NAVIGATION_TIMEOUT_MS)
        if response is not None and not response.ok:
            raise ToolError(f"viewer answered HTTP {response.status} for {url}")
        # Out of time: capture what is there; pv and rendered report the unsettled statuses.
        status = await settle_and_read(page, settle_timeout_s=settle_timeout_s, read_record=read_record)
        root = await page.query_selector(SCREEN_ROOT_SELECTOR)
        data = await _shoot(page, root)
    width, height = png_size(data)
    info: dict[str, Any] = {"width": width, "height": height, "pv": pv_state(status["pv"])}
    rendered = rendered_state(status["screen"])
    if rendered is not None:
        info["rendered"] = rendered
    record = status.get("record")
    if record is not None:
        info["recordBytes"] = len(record["full"].encode("utf-8"))
        info["record"] = {"full": record["full"], "inline": record["inline"]}
    return data, info


def _draft_size(store: DraftStore, draft_id: str) -> dict[str, Any] | None:
    """``metadata.size`` of ``draft_id`` in ``store``, or ``None`` when it has none or does not exist."""
    try:
        doc, _ = store.read(draft_id)
    except (DraftNotFound, InvalidDraftId, OSError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    meta = doc.get("metadata")
    size = meta.get("size") if isinstance(meta, dict) else None
    return size if isinstance(size, dict) else None


def _playwright_errors() -> tuple[type[BaseException], ...]:
    """Playwright's error class, or nothing to catch when it is not installed."""
    try:
        from playwright.async_api import Error
    except ImportError:
        return ()
    return (Error,)


async def _keep(captures_dir: Path | None, record: str, image: bytes) -> dict[str, Any] | None:
    """Store ``record`` and ``image`` as a capture; ``None`` when the store refused the write."""
    store = get_capture_store(captures_dir)
    try:
        return await asyncio.to_thread(store.put, record, image)
    except (OSError, ReadOnlyStore) as exc:
        log.warning("screenshot capture not kept: %s", exc)
        return None


@mcp.tool
async def screenshot(id: str, macros: dict[str, str] | None = None, theme: Theme | None = None) -> ToolResult:
    """Render draft ``id`` (or ``library/<id>``, a shared library screen) in the viewer and return it as a PNG image.

    ``macros`` are passed to the screen as ``$(NAME)`` values. Also returns
    ``{width, height, pv, rendered}``; ``pv`` is ``connected`` only when the
    viewer reached live PVs, otherwise ``disconnected`` (including mock mode),
    so blank values in the image may just mean no PV data. Read ``rendered``
    before the image: ``true`` means the screen (or the viewer's error panel
    for it) was fully drawn when captured; ``false`` means the page was
    captured before the screen finished drawing, so the image may be blank or
    incomplete and you should call ``screenshot`` again instead of judging the
    screen from it. ``rendered`` is absent when the viewer cannot say. Use the
    tool after each edit to check layout. ``theme``
    (``light`` or ``dark``) renders the screen in that color scheme; leave it
    out for the viewer's default.

    When the viewer publishes one, the screen record comes as its own text
    block: JSON naming every mounted widget with its channels and values. Read
    it before the pixels. It is held to 16384 bytes; a cut copy has a non-null
    ``truncated``. ``recordBytes`` is the size of the whole record. A record
    of status ``unfinished`` was read before the screen finished drawing.

    A screenshot with a record is kept as a capture: the whole record (and the
    image) under ``capture.id``, which the record tool pages through. When the
    server has a captures directory, ``capture.record_path`` and
    ``capture.image_path`` are the files holding the record and the PNG; without
    one only the record is held, in memory. Only the newest captures are kept.
    """
    if theme is not None and theme not in THEMES:
        raise ToolError(f"theme must be one of {', '.join(THEMES)}, not {theme!r}")
    settings = get_settings()
    store, local_id = route(id, settings)
    try:
        browser = get_browser()
        data, info = await capture(
            browser, local_id, macros, size=_draft_size(store, local_id), theme=theme, category=store.category
        )
    except (InvalidDraftId, BrowserNotStarted) as exc:
        raise ToolError(str(exc)) from exc
    except _playwright_errors() as exc:
        raise ToolError(f"screenshot failed: {exc}") from exc
    record = info.pop("record", None)
    if record is not None:
        held = await _keep(settings.captures_dir, record["full"], data)
        if held is not None:
            info["capture"] = held
    content: list[Any] = [Image(data=data, format="png"), info]
    if record is not None:
        content.append(record["inline"])
    if info.get("rendered") is False:
        content.append(NOT_RENDERED_NOTE)
    return ToolResult(content=content, structured_content=info)
