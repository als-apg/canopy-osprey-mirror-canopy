"""The screenshot tool and the shared Chromium it renders in.

The browser is optional and lazy: the first tests pin that a server without
``playwright`` or without a Chromium still starts, that nothing is launched at
startup, and that ``screenshot`` then answers "unavailable".

The browser tests need a Chromium from ``playwright install chromium``; without
one they fail (a skip would hide a broken gate). They serve a stub viewer build
through the real app on a real port, because Chromium has to fetch the page
over HTTP. The stub stands in for the viewer: it exposes
``window.__canopy.pvStatus`` and a screen root, and takes the status it
settles on from the ``STATUS`` macro so each test can pick it. With the
``RECORD`` macro it also publishes ``window.__canopy.screenRecord``.
"""

import sys
import json
import time
import socket
import threading
import subprocess
from typing import Any
from pathlib import Path
from collections.abc import Iterator

import pytest
import uvicorn
from mcp.types import TextContent, ImageContent
from fastmcp.exceptions import ToolError
from starlette.testclient import TestClient

from canopy_mcp.app import create_app
from canopy_mcp.png import PNG_SIGNATURE, png_size
from canopy_mcp.tools import screenshot as screenshot_module
from canopy_mcp.config import Settings
from canopy_mcp.browser import Browser, BrowserNotStarted, get_browser, browser_hook
from canopy_mcp.captures import CAPTURE_ID_RE
from canopy_mcp.screen_record import record_errors
from tests.canopy_mcp.test_png import decode_png, encode_png
from canopy_mcp.tools.screenshot import (
    STRIP_ROWS,
    RECORD_MAX_BYTES,
    SETTLE_TIMEOUT_S,
    STRIP_MIN_PIXELS,
    NOT_RENDERED_NOTE,
    INLINE_RECORD_BYTES,
    NAVIGATION_TIMEOUT_MS,
    _shoot,
    capture,
    pv_state,
    embed_url,
    viewport_for,
    rendered_state,
    settle_and_read,
)

ROOT_W, ROOT_H = 240, 120
# When the stub page's screen status leaves ``loading``: after its PV status settled (150 ms).
SCREEN_DRAWN_MS = 500

# A page with no ``window.__canopy`` and no screen root.
PLAIN_INDEX = """<!doctype html>
<html lang="en">
  <head><meta charset="UTF-8" /><title>plain page</title></head>
  <body style="margin:0"><div id="root"></div></body>
</html>
"""

# The record texts the stub page answers with, in the compact form the viewer writes: a
# non-ASCII unit and a value JSON.stringify writes as 5e-7 (Python would write 5e-07), so only
# text passed on unchanged compares equal. ``__ORIGIN__`` becomes the origin the page is asked for.
DRAWN_RECORD = (
    '{"format":"canopy-screen-record","version":1,"origin":"__ORIGIN__","status":"drawn",'
    '"valueSource":"mock","target":null,"screen":{"category":"drafts","id":"area/view","rev":null,'
    '"title":"Area","macros":{"STATUS":"mock"},"source":null},"openedAt":"2026-12-21T10:00:00.000Z",'
    '"capturedAt":"2026-12-21T10:00:01.000Z","view":{"tabs":{}},"widgets":[{"key":"#gauge",'
    '"nodeId":"gauge","type":"text-update","parent":null,"channels":[{"prop":"pv",'
    '"name":"SR:BEAM:CURRENT","local":false,"write":null,"connected":true,"kind":"scalar",'
    '"raw":5e-7,"display":"5e-7 \u00b5A","opened":5e-7,"units":"\u00b5A"}]}],"writes":[],'
    '"truncated":null}'
)
UNFINISHED_RECORD = (
    '{"format":"canopy-screen-record","version":1,"origin":"__ORIGIN__","status":"unfinished",'
    '"valueSource":"mock","target":null,"screen":{"category":"drafts","id":"area/view","rev":null,'
    '"title":"Area \u00b0C","macros":{"STATUS":"mock"},"source":null},'
    '"openedAt":"2026-12-21T10:00:00.000Z","capturedAt":"2026-12-21T10:00:01.000Z",'
    '"view":{"tabs":{}},"widgets":[],"writes":[],"truncated":null}'
)
BIG_WIDGETS = 400

# RECORD: yes (DRAWN_RECORD, or UNFINISHED_RECORD while the screen is loading), big (a record of
# BIG_WIDGETS widgets, its inline copy cut by dropping widgets from the end and marked), throw.
# Without RECORD the page publishes no screenRecord, as an older viewer build.
RECORD_SCRIPT = (
    """
      const recordMode = query.get('RECORD');
      const DRAWN = """
    + json.dumps(DRAWN_RECORD)
    + """;
      const UNFINISHED = """
    + json.dumps(UNFINISHED_RECORD)
    + """;
      const bytes = (text) => new TextEncoder().encode(text).length;
      const bigRecord = (origin) => {
        const widgets = [];
        for (let i = 0; i < """
    + str(BIG_WIDGETS)
    + """; i += 1) {
          widgets.push({ key: '#w' + i, nodeId: 'w' + i, type: 'text-update', parent: null, channels: [
            { prop: 'pv', name: 'SR:BPM' + i + ':X', local: false, write: null, connected: true,
              kind: 'scalar', raw: 5e-7 * i, display: (5e-7 * i) + ' \u00b5m', opened: 5e-7 * i, units: '\u00b5m' }] });
        }
        return { format: 'canopy-screen-record', version: 1, origin, status: 'drawn', valueSource: 'mock',
          target: null, screen: { category: 'drafts', id: 'area/view', rev: null, title: 'Area', macros: {},
          source: null }, openedAt: '2026-12-21T10:00:00.000Z', capturedAt: '2026-12-21T10:00:01.000Z',
          view: { tabs: {} }, widgets, writes: [], truncated: null };
      };
      const cut = (record, maxBytes) => {
        const out = JSON.parse(JSON.stringify(record));
        let dropped = 0;
        while (bytes(JSON.stringify(out)) > maxBytes && out.widgets.length) {
          out.widgets.pop();
          dropped += 1;
          out.truncated = { maxBytes, stages: [6], droppedWidgets: dropped, droppedWrites: 0 };
        }
        return JSON.stringify(out);
      };
      if (recordMode) {
        window.__canopy.screenRecord = (options = {}) => {
          if (recordMode === 'throw') throw new Error('no record');
          const origin = options.origin || 'window';
          if (recordMode === 'big') {
            const record = bigRecord(origin);
            const out = { full: cut(record, options.maxBytes || 1048576) };
            if (options.inlineBytes) out.inline = cut(record, options.inlineBytes);
            return out;
          }
          const text = (window.__canopy.screenStatus === 'loading' ? UNFINISHED : DRAWN).replace('__ORIGIN__', origin);
          return options.inlineBytes ? { full: text, inline: text } : { full: text };
        };
      }
"""
)

STUB_INDEX = f"""<!doctype html>
<html lang="en">
  <head><meta charset="UTF-8" /><title>stub viewer</title></head>
  <body style="margin:0">
    <div id="root"><div data-testid="screen-root" style="width:{ROOT_W}px;height:{ROOT_H}px;background:#08c"></div></div>
    <script>
      window.__canopy = {{ pvStatus: 'idle' }};
      const query = new URLSearchParams(location.search);
      const target = query.get('STATUS');
      setTimeout(() => {{ window.__canopy.pvStatus = 'connecting'; }}, 20);
      if (target) setTimeout(() => {{ window.__canopy.pvStatus = target; }}, 150);
      // SCREEN: a viewer that publishes screenStatus. It starts at loading and
      // reaches the named status well after the PV status settled ('never'
      // stays at loading). Without SCREEN the page publishes none.
      const screen = query.get('SCREEN');
      if (screen) window.__canopy.screenStatus = 'loading';
      if (screen && screen !== 'never') {{
        setTimeout(() => {{
          document.querySelector('[data-testid="screen-root"]').dataset.drawn = 'true';
          window.__canopy.screenStatus = screen;
        }}, {SCREEN_DRAWN_MS});
      }}
{RECORD_SCRIPT}
    </script>
  </body>
</html>
"""

# The viewer's own layout: the screen root sits behind a padding inside a scroller that fills
# the window, so a root as large as the window starts out with its far edges out of view.
PAD = 16
PADDED_INDEX = f"""<!doctype html>
<html lang="en">
  <head><meta charset="UTF-8" /><title>padded stub viewer</title></head>
  <body style="margin:0">
    <main style="width:100vw;height:100vh;overflow:auto">
      <div style="padding:{PAD}px;width:max-content">
        <div data-testid="screen-root"
             style="width:{ROOT_W}px;height:{ROOT_H}px;background:linear-gradient(135deg,#f00,#0f0,#00f)"></div>
      </div>
    </main>
    <script>window.__canopy = {{ pvStatus: 'mock' }};</script>
  </body>
</html>
"""


# --- Pure helpers -------------------------------------------------------------


def test_embed_url_carries_macros_as_query() -> None:
    assert embed_url("http://h:1/", "area/view") == "http://h:1/embed/drafts/area/view?_canopyZoom=100&_canopyChrome=0"
    assert embed_url("http://h:1", "a", {"P": "SR:C01", "N": "a b&c"}) == (
        "http://h:1/embed/drafts/a?P=SR%3AC01&N=a+b%26c&_canopyZoom=100&_canopyChrome=0"
    )


def test_embed_url_turns_chrome_off_exactly_once() -> None:
    """A macro cannot turn the workspace chrome back on: the flag appears once, as ``0``."""
    from urllib.parse import parse_qs, urlsplit

    url = embed_url("http://h:1", "a", {"_canopyChrome": "1", "P": "x"})
    assert urlsplit(url).path == "/embed/drafts/a"
    query = parse_qs(urlsplit(url).query)
    assert query["_canopyChrome"] == ["0"]
    assert url.count("_canopyChrome=") == 1
    assert query["P"] == ["x"]
    assert query["_canopyZoom"] == ["100"]


def test_embed_url_has_no_theme_by_default() -> None:
    """Without a theme the URL is unchanged, so the viewer keeps its own default."""
    assert "theme=" not in embed_url("http://h:1", "a")
    assert "theme=" not in embed_url("http://h:1", "a", {"P": "x"}, theme=None)


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_embed_url_adds_theme_once_after_macros(theme: str) -> None:
    from urllib.parse import parse_qs, urlsplit

    url = embed_url("http://h:1", "a", {"P": "x"}, theme=theme)
    query = parse_qs(urlsplit(url).query)
    assert query["theme"] == [theme]
    assert url.count("theme=") == 1
    assert query["P"] == ["x"]
    assert query["_canopyZoom"] == ["100"]
    assert query["_canopyChrome"] == ["0"]
    assert url == f"http://h:1/embed/drafts/a?P=x&_canopyZoom=100&_canopyChrome=0&theme={theme}"


def test_a_macro_named_canopy_zoom_cannot_override_the_zoom() -> None:
    from urllib.parse import parse_qs, urlsplit

    url = embed_url("http://h:1", "a", {"_canopyZoom": "250", "P": "x"})
    assert parse_qs(urlsplit(url).query)["_canopyZoom"] == ["100"]
    assert url.count("_canopyZoom=") == 1


def test_macro_named_theme_cannot_override_the_theme() -> None:
    from urllib.parse import parse_qs, urlsplit

    url = embed_url("http://h:1", "a", {"theme": "dark", "P": "x"}, theme="light")
    query = parse_qs(urlsplit(url).query)
    assert query["theme"] == ["light"]
    assert url.count("theme=") == 1
    assert query["P"] == ["x"]


@pytest.mark.parametrize("bad", ["", "blue", "Light"])
def test_embed_url_rejects_unknown_theme(bad: str) -> None:
    with pytest.raises(ValueError, match="theme"):
        embed_url("http://h:1", "a", theme=bad)


async def test_tool_rejects_unknown_theme_as_tool_error() -> None:
    from canopy_mcp.tools.screenshot import screenshot

    with pytest.raises(ToolError, match="theme"):
        await screenshot("area/view", theme="blue")


@pytest.mark.parametrize("bad", ["", "../x", "a/../b", "a?b", "/abs", "a//b"])
def test_embed_url_rejects_invalid_ids(bad: str) -> None:
    with pytest.raises(ValueError):
        embed_url("http://h:1", bad)


@pytest.mark.parametrize(
    ("status", "pv"),
    [
        ("connected", "connected"),
        ("disconnected", "disconnected"),
        ("mock", "disconnected"),
        ("connecting", "disconnected"),
        ("idle", "disconnected"),
        (None, "disconnected"),
    ],
)
def test_pv_state(status: str | None, pv: str) -> None:
    assert pv_state(status) == pv


@pytest.mark.parametrize(
    ("status", "rendered"),
    [("drawn", True), ("failed", True), ("loading", False), (None, None)],
)
def test_rendered_state(status: str | None, rendered: bool | None) -> None:
    assert rendered_state(status) is rendered


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        (None, {"width": 1280, "height": 800}),
        ({"width": 640, "height": 400}, {"width": 1280, "height": 800}),
        ({"width": 2410, "height": 900}, {"width": 2410, "height": 900}),
        ({"width": 2410}, {"width": 2410, "height": 800}),
        ({"width": 99999, "height": True}, {"width": 4096, "height": 800}),
        ({"width": "wide", "height": 1000.0}, {"width": 1280, "height": 1000}),
    ],
)
def test_viewport_for_fits_the_screen(size, expected) -> None:
    assert viewport_for(size, {"width": 1280, "height": 800}) == expected


def test_get_browser_before_start_raises() -> None:
    with pytest.raises(BrowserNotStarted):
        get_browser()


async def test_tool_without_browser_answers_unavailable() -> None:
    from canopy_mcp.tools.screenshot import screenshot

    with pytest.raises(ToolError, match="unavailable"):
        await screenshot("area/view")


# --- No browser on the host -----------------------------------------------------


@pytest.fixture
def no_playwright(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every ``import playwright...`` fail, as on a host without the package."""
    for name in [name for name in sys.modules if name == "playwright" or name.startswith("playwright.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(sys.modules, "playwright", None)


def test_the_modules_import_without_playwright() -> None:
    """Registering the tools and building the app must not import playwright."""
    code = (
        "import sys\n"
        "sys.modules['playwright'] = None\n"
        "import canopy_mcp.browser, canopy_mcp.tools.screenshot\n"
        "from canopy_mcp.app import create_app\n"
        "from canopy_mcp.config import Settings\n"
        "create_app(Settings(), startup_hooks=[])\n"
        "assert not [n for n in sys.modules if n.startswith('playwright.')]\n"
        "print('ok')\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().endswith("ok")


async def test_browser_start_without_playwright_is_unavailable(no_playwright: None) -> None:
    browser = Browser("http://127.0.0.1:1")
    with pytest.raises(BrowserNotStarted, match="unavailable") as info:
        await browser.start()
    assert isinstance(info.value.__cause__, ImportError)
    assert not browser.running


def test_server_without_playwright_starts_and_screenshot_is_unavailable(
    no_playwright: None, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The default hook installs a browser that cannot launch: the server starts anyway."""
    from fastmcp import Client

    from canopy_mcp.app import chromium_hook
    from canopy_mcp.server import mcp

    app = create_app(Settings(drafts_dir=tmp_path / "drafts"), startup_hooks=[chromium_hook])
    with caplog.at_level("WARNING", logger="canopy_mcp.browser"), TestClient(app) as client:
        assert client.get("/health").status_code == 200
        browser = app.state.browser
        assert isinstance(browser, Browser) and not browser.running
        assert get_browser() is browser
        assert caplog.text == ""  # nothing was tried at startup

        async def call() -> None:
            async with Client(mcp) as mcp_client:
                await mcp_client.call_tool("screenshot", {"id": "area/view"})

        with pytest.raises(ToolError, match="unavailable"):
            client.portal.call(call)
        assert not browser.running
    assert "screenshots are unavailable" in caplog.text
    with pytest.raises(BrowserNotStarted):
        get_browser()


async def test_hook_with_a_chromium_that_fails_to_launch_yields_an_unavailable_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from canopy_mcp import browser as browser_mod

    async def no_chromium(playwright, *, sandbox: bool) -> None:
        raise RuntimeError("Executable doesn't exist")

    monkeypatch.setattr(browser_mod, "_launch_chromium", no_chromium)
    app = SimpleNamespace(state=SimpleNamespace())
    async with browser_hook("http://127.0.0.1:1")(app) as browser:
        assert isinstance(browser, Browser) and app.state.browser is browser
        assert get_browser() is browser and not browser.running
        with pytest.raises(BrowserNotStarted, match="unavailable"):
            await capture(browser, "area/view")
        assert not browser.running and not browser.lock.locked()
    with pytest.raises(BrowserNotStarted, match="unavailable"):
        get_browser()


# --- Live Chromium --------------------------------------------------------------


def _chromium_installed() -> bool:
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            return Path(p.chromium.executable_path).exists()
    except Exception:
        return False


@pytest.fixture(scope="module")
def chromium() -> None:
    if not _chromium_installed():
        pytest.fail("chromium not installed for this interpreter: run `python -m playwright install chromium`")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _dist(root: Path, index: str | None) -> Path:
    """A viewer build holding ``index`` as its page, or :data:`PLAIN_INDEX` when ``None``."""
    dist = root / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text(PLAIN_INDEX if index is None else index, encoding="utf-8")
    return dist


class _Server:
    """The app on a real port in a background thread."""

    def __init__(self, settings: Settings, hooks: list) -> None:
        self.port = _free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.app = create_app(settings, startup_hooks=hooks(self.base_url) if callable(hooks) else hooks)
        config = uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_level="warning", lifespan="on")
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> "_Server":
        self.thread.start()
        deadline = time.monotonic() + 30
        while not self.server.started:
            if not self.thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("test server did not start")
            time.sleep(0.02)
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=30)


def _settings(tmp: Path, index: str | None) -> Settings:
    drafts = tmp / "drafts"
    (drafts / "screens" / "area").mkdir(parents=True)
    (drafts / "screens" / "area" / "view.screen.json").write_text(
        '{"metadata": {"title": "Area"}, "root": {"id": "root", "type": "absolute-canvas", "children": []}}'
    )
    return Settings(drafts_dir=drafts, viewer_dist=_dist(tmp, index), pv_mode="mock")


def screenshot_info(result: Any) -> dict[str, Any]:
    """The info of a screenshot result: its first text block, a JSON object."""
    return json.loads(next(block.text for block in result.content if isinstance(block, TextContent)))


@pytest.fixture(scope="module")
def stub_server(chromium: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Server]:
    with _Server(_settings(tmp_path_factory.mktemp("stub"), STUB_INDEX), []) as server:
        yield server


@pytest.fixture(scope="module")
def fixture_server(chromium: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Server]:
    """A page with no ``window.__canopy`` and no screen root."""
    with _Server(_settings(tmp_path_factory.mktemp("fixture"), None), []) as server:
        yield server


@pytest.fixture
async def stub_browser(stub_server: _Server):
    browser = Browser(stub_server.base_url)
    await browser.start()
    try:
        yield browser
    finally:
        await browser.stop()


async def test_stub_page_returns_png_and_pv_disconnected(stub_browser: Browser) -> None:
    data, info = await capture(stub_browser, "area/view", {"STATUS": "mock"})
    assert data.startswith(PNG_SIGNATURE)
    assert info == {"width": ROOT_W, "height": ROOT_H, "pv": "disconnected"}


async def test_capture_with_theme_returns_png(stub_browser: Browser) -> None:
    data, info = await capture(stub_browser, "area/view", {"STATUS": "mock"}, theme="light")
    assert data.startswith(PNG_SIGNATURE)
    assert info == {"width": ROOT_W, "height": ROOT_H, "pv": "disconnected"}


async def test_connected_status_is_reported(stub_browser: Browser) -> None:
    _, info = await capture(stub_browser, "area/view", {"STATUS": "connected"})
    assert info["pv"] == "connected"


async def test_waits_past_idle_and_connecting(stub_browser: Browser) -> None:
    # The stub sits at idle, then connecting, before settling at 150 ms: a
    # capture that accepted anything but "connecting" would report it early.
    _, info = await capture(stub_browser, "area/view", {"STATUS": "disconnected"})
    assert info["pv"] == "disconnected"
    _, info = await capture(stub_browser, "area/view", {"STATUS": "connected"})
    assert info["pv"] == "connected"


async def test_unsettled_status_wait_is_bounded(stub_browser: Browser) -> None:
    started = time.monotonic()
    data, info = await capture(stub_browser, "area/view", settle_timeout_s=0.5)
    elapsed = time.monotonic() - started
    assert data.startswith(PNG_SIGNATURE)
    assert info["pv"] == "disconnected"  # stuck at "connecting"
    assert elapsed < 0.5 + 3.0


def test_default_wait_fits_the_budget() -> None:
    # The wait alone, and the wait after a navigation that used all of its own
    # time, each leave the call well inside what an MCP client waits for.
    assert SETTLE_TIMEOUT_S <= 6.0
    assert SETTLE_TIMEOUT_S + NAVIGATION_TIMEOUT_MS / 1000 <= 20.0


async def test_waits_for_the_screen_to_be_drawn_after_the_pv_status_settled(stub_browser: Browser) -> None:
    # The PV status settles at 150 ms, the screen is drawn at SCREEN_DRAWN_MS:
    # a capture that stopped at the PV status would report the screen undrawn.
    started = time.monotonic()
    data, info = await capture(stub_browser, "area/view", {"STATUS": "connected", "SCREEN": "drawn"})
    elapsed = time.monotonic() - started
    assert data.startswith(PNG_SIGNATURE)
    assert info == {"width": ROOT_W, "height": ROOT_H, "pv": "connected", "rendered": True}
    assert elapsed >= SCREEN_DRAWN_MS / 1000


async def test_a_failed_screen_is_a_rendered_capture(stub_browser: Browser) -> None:
    # The viewer's error panel is on the page: that is what there is to see.
    _, info = await capture(stub_browser, "area/view", {"STATUS": "mock", "SCREEN": "failed"})
    assert info == {"width": ROOT_W, "height": ROOT_H, "pv": "disconnected", "rendered": True}


async def test_a_screen_still_loading_when_the_wait_runs_out_is_not_rendered(stub_browser: Browser) -> None:
    started = time.monotonic()
    data, info = await capture(stub_browser, "area/view", {"STATUS": "mock", "SCREEN": "never"}, settle_timeout_s=0.5)
    elapsed = time.monotonic() - started
    assert data.startswith(PNG_SIGNATURE)  # the image is still returned
    assert info == {"width": ROOT_W, "height": ROOT_H, "pv": "disconnected", "rendered": False}
    assert 0.5 <= elapsed < 0.5 + 3.0


async def test_a_wait_shorter_than_the_draw_is_not_rendered(stub_browser: Browser) -> None:
    _, info = await capture(
        stub_browser, "area/view", {"STATUS": "mock", "SCREEN": "drawn"}, settle_timeout_s=SCREEN_DRAWN_MS / 2000
    )
    assert info["rendered"] is False


async def test_a_viewer_without_a_screen_status_is_not_waited_for(stub_browser: Browser) -> None:
    # An older viewer build: captured once its PV status settled, and no claim either way.
    started = time.monotonic()
    _, info = await capture(stub_browser, "area/view", {"STATUS": "mock"})
    elapsed = time.monotonic() - started
    assert "rendered" not in info
    assert elapsed < SETTLE_TIMEOUT_S / 2


@pytest.mark.parametrize(
    ("info", "noted"),
    [
        ({"width": 1, "height": 1, "pv": "connected", "rendered": False}, True),
        ({"width": 1, "height": 1, "pv": "connected", "rendered": True}, False),
        ({"width": 1, "height": 1, "pv": "connected"}, False),
    ],
)
async def test_the_tool_says_in_words_when_the_screen_was_not_drawn(
    info: dict, noted: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_capture(browser, draft_id, macros=None, **kwargs):
        return PNG_SIGNATURE, dict(info)

    monkeypatch.setattr(screenshot_module, "get_settings", lambda: _settings(tmp_path, None))
    monkeypatch.setattr(screenshot_module, "get_browser", lambda: object())
    monkeypatch.setattr(screenshot_module, "capture", fake_capture)

    result = await screenshot_module.screenshot("area/view")

    assert screenshot_info(result) == info
    texts = [block.text for block in result.content if isinstance(block, TextContent)]
    assert (NOT_RENDERED_NOTE in texts) is noted
    assert len(texts) == (2 if noted else 1)
    assert "call screenshot again" in NOT_RENDERED_NOTE


# --- The screen record -----------------------------------------------------------


def _expected(template: str) -> str:
    return template.replace("__ORIGIN__", "headless")


async def test_capture_returns_the_page_record_byte_equal(stub_browser: Browser) -> None:
    _, info = await capture(stub_browser, "area/view", {"STATUS": "mock", "SCREEN": "drawn", "RECORD": "yes"})
    record = info.pop("record")
    text = _expected(DRAWN_RECORD)
    assert record == {"full": text, "inline": text}
    assert "5e-7" in record["full"] and "\u00b5A" in record["full"]
    assert info == {
        "width": ROOT_W,
        "height": ROOT_H,
        "pv": "disconnected",
        "rendered": True,
        "recordBytes": len(text.encode("utf-8")),
    }
    assert info["recordBytes"] > len(text)  # counted in bytes, not characters
    parsed = json.loads(record["full"])
    assert record_errors(parsed) == []
    assert parsed["origin"] == "headless"


async def test_a_page_without_a_record_function_gives_no_record(stub_browser: Browser) -> None:
    _, info = await capture(stub_browser, "area/view", {"STATUS": "mock", "SCREEN": "drawn"})
    assert info == {"width": ROOT_W, "height": ROOT_H, "pv": "disconnected", "rendered": True}


async def test_a_record_read_that_throws_gives_no_record_and_no_error(stub_browser: Browser) -> None:
    data, info = await capture(stub_browser, "area/view", {"STATUS": "mock", "SCREEN": "drawn", "RECORD": "throw"})
    assert data.startswith(PNG_SIGNATURE)
    assert info == {"width": ROOT_W, "height": ROOT_H, "pv": "disconnected", "rendered": True}


async def test_an_unfinished_screen_returns_an_unfinished_record(stub_browser: Browser) -> None:
    _, info = await capture(
        stub_browser, "area/view", {"STATUS": "mock", "SCREEN": "never", "RECORD": "yes"}, settle_timeout_s=0.5
    )
    assert info["rendered"] is False
    record = info["record"]
    assert record["inline"] == _expected(UNFINISHED_RECORD)
    parsed = json.loads(record["inline"])
    assert parsed["status"] == "unfinished" and parsed["widgets"] == []
    assert record_errors(parsed) == []


async def test_a_record_above_the_inline_bound_arrives_cut_and_marked(stub_browser: Browser) -> None:
    _, info = await capture(stub_browser, "area/view", {"STATUS": "mock", "SCREEN": "drawn", "RECORD": "big"})
    record = info["record"]
    full, inline = json.loads(record["full"]), json.loads(record["inline"])
    assert info["recordBytes"] == len(record["full"].encode("utf-8")) > INLINE_RECORD_BYTES
    assert info["recordBytes"] <= RECORD_MAX_BYTES
    assert full["truncated"] is None and len(full["widgets"]) == BIG_WIDGETS
    assert len(record["inline"].encode("utf-8")) <= INLINE_RECORD_BYTES
    assert inline["truncated"]["maxBytes"] == INLINE_RECORD_BYTES
    assert inline["truncated"]["droppedWidgets"] == BIG_WIDGETS - len(inline["widgets"]) > 0
    assert record_errors(full) == [] and record_errors(inline) == []


async def test_the_record_switch_off_reads_no_record(stub_browser: Browser) -> None:
    _, info = await capture(
        stub_browser, "area/view", {"STATUS": "mock", "SCREEN": "drawn", "RECORD": "yes"}, read_record=False
    )
    assert info == {"width": ROOT_W, "height": ROOT_H, "pv": "disconnected", "rendered": True}


class _CountingPage:
    """A page that answers every evaluation and records the scripts it was given."""

    def __init__(self, answer: dict) -> None:
        self.answer, self.calls = answer, []

    async def evaluate(self, script: str, arg: object = None) -> object:
        self.calls.append((script, arg))
        return self.answer if len(self.calls) > 1 else None


async def test_one_settle_wait_and_one_read_per_capture() -> None:
    answer = {"pv": "mock", "screen": "drawn", "record": {"full": "{}", "inline": "{}"}}
    page = _CountingPage(answer)
    assert await settle_and_read(page, settle_timeout_s=0.25) == answer
    assert len(page.calls) == 2
    (settle, settle_arg), (_, read_arg) = page.calls
    assert "deadline" in settle and settle_arg["timeoutMs"] == 250
    assert read_arg == {
        "record": {"maxBytes": RECORD_MAX_BYTES, "inlineBytes": INLINE_RECORD_BYTES, "origin": "headless"}
    }

    page = _CountingPage(answer)
    await settle_and_read(page, read_record=False)
    assert len(page.calls) == 2 and page.calls[1][1] == {"record": None}


async def test_capture_settles_once(stub_browser: Browser, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    real = screenshot_module.settle_and_read

    async def counting(page, **kwargs):
        calls.append(kwargs)
        return await real(page, **kwargs)

    monkeypatch.setattr(screenshot_module, "settle_and_read", counting)
    _, info = await capture(stub_browser, "area/view", {"STATUS": "mock", "SCREEN": "drawn", "RECORD": "yes"})
    assert len(calls) == 1 and "record" in info


@pytest.mark.parametrize("rendered", [True, False])
async def test_the_tool_returns_the_inline_record_as_its_own_block(
    rendered: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    template = DRAWN_RECORD if rendered else UNFINISHED_RECORD
    full = _expected(template)
    inline = full

    async def fake_capture(browser, draft_id, macros=None, **kwargs):
        info = {"width": 1, "height": 1, "pv": "disconnected", "rendered": rendered}
        info["recordBytes"] = len(full.encode("utf-8"))
        info["record"] = {"full": full, "inline": inline}
        return PNG_SIGNATURE, info

    monkeypatch.setattr(screenshot_module, "get_settings", lambda: _settings(tmp_path, None))
    monkeypatch.setattr(screenshot_module, "get_browser", lambda: object())
    monkeypatch.setattr(screenshot_module, "capture", fake_capture)

    result = await screenshot_module.screenshot("area/view")

    info = screenshot_info(result)
    # Without a captures directory the record is held in memory: an id, no paths.
    held = info.pop("capture")
    assert set(held) == {"id"}
    assert CAPTURE_ID_RE.fullmatch(held["id"])
    assert info == {
        "width": 1,
        "height": 1,
        "pv": "disconnected",
        "rendered": rendered,
        "recordBytes": len(full.encode("utf-8")),
    }
    texts = [block.text for block in result.content if isinstance(block, TextContent)]
    assert inline in texts  # unchanged, as its own block
    assert texts.count(inline) == 1  # the record never rides in the info as well
    assert (NOT_RENDERED_NOTE in texts) is (not rendered)
    assert len(texts) == (3 if not rendered else 2)


async def test_the_screenshot_answers_over_mcp_without_structured_content_so_its_record_and_note_reach_the_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastmcp import Client

    from canopy_mcp.server import mcp

    inline = _expected(UNFINISHED_RECORD)

    async def fake_capture(browser, draft_id, macros=None, **kwargs):
        info = {"width": 1, "height": 1, "pv": "disconnected", "rendered": False}
        info["recordBytes"] = len(inline.encode("utf-8"))
        info["record"] = {"full": inline, "inline": inline}
        return PNG_SIGNATURE, info

    monkeypatch.setattr(screenshot_module, "get_settings", lambda: _settings(tmp_path, None))
    monkeypatch.setattr(screenshot_module, "get_browser", lambda: object())
    monkeypatch.setattr(screenshot_module, "capture", fake_capture)

    async with Client(mcp) as client:
        result = await client.call_tool("screenshot", {"id": "area/view"})

    assert result.structured_content is None
    assert [type(block) for block in result.content] == [ImageContent, TextContent, TextContent, TextContent]
    info, record, note = (block.text for block in result.content[1:])
    assert json.loads(info)["rendered"] is False
    assert record == inline
    assert note == NOT_RENDERED_NOTE


async def test_page_without_canopy_hook_falls_back_to_full_page(fixture_server: _Server) -> None:
    browser = Browser(fixture_server.base_url, viewport={"width": 640, "height": 360})
    await browser.start()
    try:
        data, info = await capture(browser, "area/view", settle_timeout_s=0.3)
    finally:
        await browser.stop()
    assert data.startswith(PNG_SIGNATURE)
    assert info == {"width": 640, "height": 360, "pv": "disconnected"}


async def test_browser_start_stop_is_idempotent(stub_server: _Server) -> None:
    browser = Browser(stub_server.base_url)
    await browser.start()
    first = browser._browser
    await browser.start()
    assert browser._browser is first and browser.running
    await browser.stop()
    assert not browser.running
    await browser.stop()
    # Lazy: a capture after a stop launches a fresh Chromium rather than failing.
    async with browser.context():
        assert browser.running and browser._browser is not first
    await browser.stop()
    assert not browser.running


async def test_screenshot_tool_over_mcp_with_lifespan_browser(
    chromium: None, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Nothing launches at startup; the first tool call launches Chromium and answers over MCP with an image."""
    from fastmcp import Client

    settings = _settings(tmp_path_factory.mktemp("mcp"), STUB_INDEX)
    with _Server(settings, lambda base: [browser_hook(base)]) as server:
        browser = server.app.state.browser
        assert not browser.running  # nothing launched at startup
        drafts = settings.drafts_dir
        before = sorted(p.relative_to(drafts) for p in drafts.rglob("*"))
        async with Client(f"{server.base_url}/mcp") as client:
            result = await client.call_tool("screenshot", {"id": "area/view", "macros": {"STATUS": "mock"}})
            drawn = await client.call_tool(
                "screenshot", {"id": "area/view", "macros": {"STATUS": "mock", "SCREEN": "drawn"}}
            )
            themed = await client.call_tool(
                "screenshot", {"id": "area/view", "macros": {"STATUS": "mock"}, "theme": "dark"}
            )
            with pytest.raises(ToolError):
                await client.call_tool("screenshot", {"id": "area/view", "theme": "blue"})
        assert browser.running  # launched by the first call, kept for the next
        assert screenshot_info(themed) == {"width": ROOT_W, "height": ROOT_H, "pv": "disconnected"}
        assert screenshot_info(drawn) == {"width": ROOT_W, "height": ROOT_H, "pv": "disconnected", "rendered": True}
        images = [block for block in result.content if isinstance(block, ImageContent)]
        assert len(images) == 1 and images[0].mimeType == "image/png"
        assert screenshot_info(result) == {"width": ROOT_W, "height": ROOT_H, "pv": "disconnected"}
        assert result.structured_content is None
    assert not browser.running  # the lifespan exit stopped it
    assert sorted(p.relative_to(drafts) for p in drafts.rglob("*")) == before  # no file written
    with pytest.raises(BrowserNotStarted):
        get_browser()


# --- Large screens: captured in strips ---------------------------------------


class _FakeRoot:
    """A root at ``box``; scrolling it into view moves it to ``scrolled`` (``box`` when not given)."""

    def __init__(self, box: dict[str, float] | None, scrolled: dict[str, float] | None = None) -> None:
        self.box, self.scrolled, self.shots, self.scrolls = box, scrolled, 0, 0

    async def evaluate(self, _script: str) -> None:
        self.scrolls += 1
        if self.scrolled is not None:
            self.box = self.scrolled

    async def bounding_box(self) -> dict[str, float] | None:
        return self.box

    async def screenshot(self, **_kwargs: object) -> bytes:
        self.shots += 1
        return b"element"


class _FakePage:
    """A page that, like the browser, cuts a clip down to what the viewport shows."""

    def __init__(self, viewport: dict[str, int] | None = None) -> None:
        self.viewport_size = {"width": 4096, "height": 4096} if viewport is None else viewport
        self.clips: list[dict[str, int] | None] = []

    async def screenshot(self, *, type: str, clip: dict[str, int] | None = None) -> bytes:  # noqa: A002
        self.clips.append(clip)
        if clip is None:
            return b"page"
        width = min(clip["x"] + clip["width"], self.viewport_size["width"]) - clip["x"]
        height = min(clip["y"] + clip["height"], self.viewport_size["height"]) - clip["y"]
        rows = [bytes([clip["y"] % 256]) * (width * 3)] * height
        return encode_png(rows, width, 2, [1] * height)


async def test_a_default_sized_screen_is_one_element_screenshot() -> None:
    page, root = _FakePage(), _FakeRoot({"x": 0, "y": 0, "width": 1280, "height": 800})
    assert await _shoot(page, root) == b"element"
    assert page.clips == [] and root.shots == 1
    assert await _shoot(page, None) == b"page"
    assert await _shoot(page, _FakeRoot(None)) == b"element"


async def test_a_large_screen_is_captured_in_strips_that_cover_it_once() -> None:
    page, root = _FakePage(), _FakeRoot({"x": 8, "y": 16, "width": 2500, "height": 1000})
    data = await _shoot(page, root)
    assert root.shots == 0
    assert png_size(data) == (2500, 1000)
    assert all(clip is not None and clip["x"] == 8 and clip["width"] == 2500 for clip in page.clips)
    tops = [clip["y"] for clip in page.clips if clip]
    heights = [clip["height"] for clip in page.clips if clip]
    assert tops[0] == 16 and sum(heights) == 1000 and max(heights) <= STRIP_ROWS
    assert all(top + height == nxt for top, height, nxt in zip(tops, heights, tops[1:], strict=False))
    assert 2500 * 1000 > STRIP_MIN_PIXELS >= 1280 * 800


async def test_a_screen_as_large_as_the_viewport_is_scrolled_into_view_and_comes_back_whole() -> None:
    """The viewer pads the root by 16 px inside a scroller: unscrolled, 16 px of each axis are out of view."""
    page = _FakePage({"width": 4096, "height": 4096})
    root = _FakeRoot(
        {"x": 16, "y": 16, "width": 4096, "height": 4096}, scrolled={"x": 0, "y": 0, "width": 4096, "height": 4096}
    )
    data = await _shoot(page, root)
    assert png_size(data) == (4096, 4096)
    assert root.scrolls == 1 and root.shots == 0
    assert len(page.clips) == 4096 // STRIP_ROWS
    assert all(clip is not None and clip["x"] == 0 and clip["width"] == 4096 for clip in page.clips)
    assert [clip["y"] for clip in page.clips if clip] == list(range(0, 4096, STRIP_ROWS))


@pytest.mark.parametrize(
    "box",
    [
        {"x": 16, "y": 0, "width": 4096, "height": 4096},  # past the right edge
        {"x": 0, "y": 16, "width": 4096, "height": 4096},  # past the bottom edge
        {"x": -16, "y": 0, "width": 4096, "height": 4096},  # past the left edge
        {"x": 0, "y": -16, "width": 4096, "height": 4096},  # past the top edge
        {"x": 0, "y": 0, "width": 5000, "height": 3000},  # wider than the viewport can be
    ],
)
async def test_a_large_screen_the_viewport_cannot_show_whole_is_one_element_screenshot(box: dict[str, float]) -> None:
    """Strips would lose what is out of view; the element screenshot reaches it."""
    page, root = _FakePage({"width": 4096, "height": 4096}), _FakeRoot(box)
    assert await _shoot(page, root) == b"element"
    assert page.clips == [] and root.shots == 1


async def test_a_large_screen_on_a_page_without_a_viewport_is_one_element_screenshot() -> None:
    page, root = _FakePage(), _FakeRoot({"x": 0, "y": 0, "width": 2500, "height": 1000})
    page.viewport_size = None  # type: ignore[assignment]
    assert await _shoot(page, root) == b"element"
    assert page.clips == [] and root.shots == 1


async def test_strips_of_a_padded_root_as_large_as_the_viewport_give_the_whole_picture(
    chromium: None, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real Chromium on the viewer's layout: a root that fills the viewport, 16 px in from the scroller's corner."""
    settings = _settings(tmp_path_factory.mktemp("padded"), PADDED_INDEX)
    with _Server(settings, []) as server:
        browser = Browser(server.base_url, viewport={"width": ROOT_W, "height": ROOT_H})
        await browser.start()
        try:
            whole, info = await capture(browser, "area/view")
            monkeypatch.setattr(screenshot_module, "STRIP_MIN_PIXELS", 0)
            monkeypatch.setattr(screenshot_module, "STRIP_ROWS", 50)
            striped, striped_info = await capture(browser, "area/view")
        finally:
            await browser.stop()
    assert info == {"width": ROOT_W, "height": ROOT_H, "pv": "disconnected"}
    assert striped_info == info
    rows = decode_png(striped)
    assert rows == decode_png(whole)
    assert len({bytes(row) for row in rows}) > 1  # a gradient, so a shifted or cut frame would differ


async def test_strips_and_one_shot_give_the_same_picture(
    stub_browser: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    whole, info = await capture(stub_browser, "area/view", {"STATUS": "mock"})
    monkeypatch.setattr(screenshot_module, "STRIP_MIN_PIXELS", 0)
    monkeypatch.setattr(screenshot_module, "STRIP_ROWS", 50)
    striped, striped_info = await capture(stub_browser, "area/view", {"STATUS": "mock"})
    assert striped_info == info
    assert decode_png(striped) == decode_png(whole)
