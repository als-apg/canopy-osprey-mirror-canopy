"""The react-trace routes: exactly ``/trace/``, its assets, favicon and site config, nothing else.

Also what ``config.json`` takes from the build's ``tool-records.json``.
"""

import re
import json
import logging
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from canopy_mcp.app import create_app
from canopy_mcp.config import Settings
from canopy_mcp.static import TOOL_PAGES
from canopy_mcp.validate import TOOL_IDS

TRACE_CSP = (
    "script-src 'self'; object-src 'none'; base-uri 'self'; frame-src 'none'; "
    "worker-src 'none'; form-action 'none'; frame-ancestors 'self'"
)
PREFIX = "/panel/canopy/u-1.a~b"
QUERY = "pv=XFER:DIAG:BPM:01:POSITION:X&range=-1h"
HOST_LINKS = Path(__file__).parent / "fixtures" / "host_links.html"
HOST_PATHS = ["design-system/css/tokens.css", "static/fonts/fonts.css", "design-system/css/canopy-host.css"]
TRACE_PAGES = ["/trace/", "/trace/correlation.html"]
SITE_CONFIG = '{"plot": {"range": "-1h"}}\n'


def _bases(body: str) -> list[str]:
    return re.findall(r'<base href="([^"]*)">', body)


def _make_dist(root: Path, *, index: bool = True, site_config: bool = True) -> Path:
    (root / "assets").mkdir(parents=True)
    if index:
        (root / "index.html").write_text(
            '<!doctype html><html><head><base href="/"><script src="./assets/app.js"></script></head>'
            "<body></body></html>"
        )
    (root / "assets" / "app.js").write_text("console.log('trace')")
    (root / "favicon.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")
    if site_config:
        (root / "config.json").write_text(SITE_CONFIG)
    return root


@pytest.fixture
def secret(tmp_path: Path) -> Path:
    path = tmp_path / "secret.txt"
    path.write_text("do not serve")
    return path


def _client(tmp_path: Path, trace_dist: Path | None, query: str = "", stylesheets: str = "") -> TestClient:
    drafts = tmp_path / "drafts"
    drafts.mkdir(exist_ok=True)
    viewer = tmp_path / "viewer"
    if not viewer.exists():
        (viewer / "assets").mkdir(parents=True)
        (viewer / "index.html").write_text("<html><head></head><body>viewer</body></html>")
    settings = Settings(
        drafts_dir=drafts,
        viewer_dist=viewer,
        trace_dist=trace_dist,
        trace_default_query=query,
        host_stylesheets=stylesheets,
        pv_mode="hare",
        api_key="k",
    )
    return TestClient(create_app(settings, startup_hooks=[]), follow_redirects=False)


@pytest.fixture
def client(tmp_path: Path, secret: Path):
    dist = _make_dist(tmp_path / "trace")
    with _client(tmp_path, dist, QUERY) as c:
        yield c


def test_settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CANOPY_TRACE_DIST", raising=False)
    monkeypatch.delenv("CANOPY_TRACE_DEFAULT_QUERY", raising=False)
    settings = Settings()
    assert settings.trace_dist is None
    assert settings.trace_default_query == ""


def test_settings_from_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CANOPY_TRACE_DIST", str(tmp_path))
    monkeypatch.setenv("CANOPY_TRACE_DEFAULT_QUERY", QUERY)
    settings = Settings()
    assert settings.trace_dist == tmp_path
    assert settings.trace_default_query == QUERY


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_index_injected_base_csp_no_cache(client: TestClient, method: str) -> None:
    r = client.request(method, "/trace/")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert r.headers["content-security-policy"] == TRACE_CSP
    assert r.headers["cache-control"] == "no-cache"
    if method == "GET":
        assert _bases(r.text) == ["/trace/"]
        assert "./assets/app.js" in r.text


def test_index_honours_forwarded_prefix(client: TestClient) -> None:
    r = client.get("/trace/", headers={"x-forwarded-prefix": PREFIX})
    assert r.status_code == 200
    assert _bases(r.text) == [f"{PREFIX}/trace/"]


@pytest.mark.parametrize("prefix", ['/x"><script>', "//evil.example", "/a b", "http://evil"])
def test_index_rejects_unsafe_prefix(client: TestClient, prefix: str) -> None:
    r = client.get("/trace/", headers={"x-forwarded-prefix": prefix})
    assert r.status_code == 200
    assert _bases(r.text) == ["/trace/"]
    assert "<script>" not in r.text


def test_asset_immutable(client: TestClient) -> None:
    r = client.get("/trace/assets/app.js")
    assert r.status_code == 200
    assert r.text == "console.log('trace')"
    assert r.headers["cache-control"] == "public, max-age=31536000, immutable"


def test_favicon(client: TestClient) -> None:
    r = client.get("/trace/favicon.svg")
    assert r.status_code == 200
    assert "<svg" in r.text


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_trace_site_config(client: TestClient, method: str) -> None:
    """Trace's site defaults, next to its page and never cached, as Trace's own nginx serves them."""
    r = client.request(method, "/trace/config.json")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/json")
    assert r.headers["cache-control"] == "no-cache"
    if method == "GET":
        assert r.text == SITE_CONFIG


def test_trace_site_config_absent_404(tmp_path: Path) -> None:
    dist = _make_dist(tmp_path / "trace", site_config=False)
    with _client(tmp_path, dist) as c:
        r = c.get("/trace/config.json")
    assert r.status_code == 404
    assert "location" not in r.headers


@pytest.mark.parametrize(
    "path",
    [
        "/trace",
        "/trace/index.html",
        "/trace/other",
        "/trace/assets/",
        "/trace/assets/missing.js",
        "/trace/favicon.ico",
        "/trace/sub/",
        "/trace/s/x",
        "/trace/assets/sub/../../index.html",
        "/trace/config.json/x",
        "/trace/assets/../config.json/",
    ],
)
def test_other_trace_paths_404(client: TestClient, path: str) -> None:
    r = client.get(path)
    assert r.status_code == 404
    assert "location" not in r.headers


@pytest.mark.parametrize(
    "path",
    [
        "/trace/assets/%2e%2e/index.html",
        "/trace/assets/%2e%2e/%2e%2e/secret.txt",
        "/trace/assets/..%2f..%2fsecret.txt",
        "/trace/assets/%252e%252e/%252e%252e/secret.txt",
        "/trace/assets/..%5c..%5csecret.txt",
        "/trace/assets/%00app.js",
    ],
)
def test_asset_traversal_404(client: TestClient, path: str) -> None:
    r = client.get(path)
    assert r.status_code == 404
    assert "do not serve" not in r.text


def test_asset_traversal_plain(client: TestClient) -> None:
    # httpx would normalise a literal "..", so send the raw path directly.
    for raw in ("/trace/assets/../../secret.txt", "/trace/assets/../index.html"):
        r = client.request("GET", "http://127.0.0.1" + raw)
        assert r.status_code == 404
        assert "do not serve" not in r.text
    from canopy_mcp.static import _file_under

    root = client.app.state.settings.trace_dist / "assets"
    assert _file_under(root, "../../secret.txt") is None
    assert _file_under(root, "../index.html") is None


def test_asset_symlink_escape_404(tmp_path: Path, secret: Path) -> None:
    dist = _make_dist(tmp_path / "trace")
    (dist / "assets" / "link.js").symlink_to(secret)
    with _client(tmp_path, dist) as c:
        assert c.get("/trace/assets/link.js").status_code == 404


def test_config_carries_trace_when_installed(client: TestClient) -> None:
    body = client.get("/config.json").json()
    assert body["trace"] == {"path": "trace/", "query": QUERY}
    assert {"pvMode", "screensPath", "themes"} <= set(body)


def test_config_trace_query_defaults_empty(tmp_path: Path) -> None:
    dist = _make_dist(tmp_path / "trace")
    with _client(tmp_path, dist) as c:
        assert c.get("/config.json").json()["trace"] == {"path": "trace/", "query": ""}


def test_no_trace_dist(tmp_path: Path) -> None:
    with _client(tmp_path, None, QUERY) as c:
        assert "trace" not in c.get("/config.json").json()
        for path in ("/trace/", "/trace/assets/app.js", "/trace/favicon.svg", "/trace/config.json", "/trace"):
            r = c.get(path)
            assert r.status_code == 404, path
            assert "location" not in r.headers


def test_trace_dist_without_index(tmp_path: Path) -> None:
    dist = _make_dist(tmp_path / "trace", index=False)
    with _client(tmp_path, dist, QUERY) as c:
        assert "trace" not in c.get("/config.json").json()
        assert c.get("/trace/").status_code == 404


def test_viewer_routes_unaffected(client: TestClient) -> None:
    r = client.get("/")
    assert r.status_code == 200
    assert _bases(r.text) == ["/"]
    assert "content-security-policy" not in r.headers


# --- tool-records.json: which tools can be logged, and the settings versions each opens ---

V1 = {"settingsVersions": [1]}


def _records_dist(root: Path, content: str | bytes | None, *, without: str = "") -> Path:
    """A build with every tool's page except ``without``, and ``content`` as its ``tool-records.json``."""
    dist = _make_dist(root)
    for page, _ in TOOL_PAGES.values():
        if page != "index.html" and page != without:
            (dist / page).write_text((dist / "index.html").read_text())
    if content is not None:
        (dist / "tool-records.json").write_bytes(content.encode() if isinstance(content, str) else content)
    return dist


def _split_records(config: dict) -> tuple[dict, dict]:
    """``config`` without any tool's ``records``, and those ``records`` by tool."""
    records = {tool: config[tool].pop("records") for tool in TOOL_IDS if "records" in config.get(tool, {})}
    return config, records


@pytest.fixture
def plain_config(tmp_path: Path) -> dict:
    """The configuration of the same build without the file."""
    with _client(tmp_path, _records_dist(tmp_path / "plain", None), QUERY) as c:
        return c.get("/config.json").json()


@pytest.mark.parametrize(
    "records",
    [
        {tool: {"settingsVersions": [1, number + 2]} for number, tool in enumerate(TOOL_IDS)},
        {"waveform": V1},
        {},
    ],
    ids=["all", "one", "none"],
)
def test_config_carries_the_records_entry_of_each_listed_tool(
    tmp_path: Path, plain_config: dict, records: dict, caplog: pytest.LogCaptureFixture
) -> None:
    dist = _records_dist(tmp_path / "trace", json.dumps(records))
    with caplog.at_level(logging.WARNING, logger="canopy_mcp.static"), _client(tmp_path, dist, QUERY) as c:
        rest, found = _split_records(c.get("/config.json").json())
    assert found == records
    assert rest == plain_config
    assert not caplog.records


def test_config_without_a_records_file_has_no_records(
    tmp_path: Path, plain_config: dict, caplog: pytest.LogCaptureFixture
) -> None:
    assert set(TOOL_IDS) <= set(plain_config)
    assert _split_records(plain_config)[1] == {}
    with caplog.at_level(logging.WARNING, logger="canopy_mcp.static"):
        with _client(tmp_path, _records_dist(tmp_path / "trace", None)) as c:
            c.get("/config.json")
    assert not caplog.records


@pytest.mark.parametrize(
    "content",
    [
        "",
        "{",
        b"\xff\xfe",
        pytest.param("[" * 100_000, id="nested too deep"),
        "null",
        "[]",
        '["waveform"]',
        '{"waveform": [1]}',
        '{"waveform": {}}',
        '{"waveform": {"settingsVersions": 1}}',
        '{"waveform": {"settingsVersions": []}}',
        '{"waveform": {"settingsVersions": ["1"]}}',
        '{"waveform": {"settingsVersions": [true]}}',
        '{"waveform": {"settingsVersions": [1.5]}}',
        '{"waveform": {"settingsVersions": [0]}}',
        # One broken entry: the file is of another form, so its good entry does not count either.
        '{"waveform": {"settingsVersions": [1]}, "trace": null}',
    ],
)
def test_a_broken_records_file_is_left_out_and_logged_once(
    tmp_path: Path, plain_config: dict, content: str | bytes, caplog: pytest.LogCaptureFixture
) -> None:
    dist = _records_dist(tmp_path / "trace", content)
    with caplog.at_level(logging.WARNING, logger="canopy_mcp.static"), _client(tmp_path, dist, QUERY) as c:
        for _ in range(3):
            r = c.get("/config.json")
            assert r.status_code == 200
            assert r.json() == plain_config
    assert [str(dist / "tool-records.json") in record.getMessage() for record in caplog.records] == [True]


def test_an_unreadable_records_file_is_left_out_and_logged_once(
    tmp_path: Path, plain_config: dict, caplog: pytest.LogCaptureFixture
) -> None:
    dist = _records_dist(tmp_path / "trace", None)
    (dist / "tool-records.json").mkdir()
    with caplog.at_level(logging.WARNING, logger="canopy_mcp.static"), _client(tmp_path, dist, QUERY) as c:
        assert [c.get("/config.json").json() for _ in range(3)] == [plain_config] * 3
    assert len(caplog.records) == 1


def test_a_records_file_replaced_while_running_counts_at_once(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """The file is read on each request, as the pages are looked up; one broken again is logged again."""
    dist = _records_dist(tmp_path / "trace", "{")
    file = dist / "tool-records.json"
    with caplog.at_level(logging.WARNING, logger="canopy_mcp.static"), _client(tmp_path, dist) as c:
        assert "records" not in c.get("/config.json").json()["waveform"]
        file.write_text(json.dumps({"waveform": V1}))
        assert c.get("/config.json").json()["waveform"]["records"] == V1
        file.write_text("{")
        assert "records" not in c.get("/config.json").json()["waveform"]
    assert len(caplog.records) == 2


def test_a_records_entry_without_its_page_adds_nothing(tmp_path: Path, plain_config: dict) -> None:
    """The page is not installed, or the tool is one this server does not know."""
    listed = json.dumps({"trace": V1, "waveform": V1, "another": V1})
    dist = _records_dist(tmp_path / "trace", listed, without="waveform.html")
    with _client(tmp_path, dist, QUERY) as c:
        rest, found = _split_records(c.get("/config.json").json())
    assert found == {"trace": V1}
    del plain_config["waveform"]
    assert rest == plain_config


def test_only_the_settings_versions_of_an_entry_are_passed_on(tmp_path: Path) -> None:
    listed = '{"waveform": {"settingsVersions": [1], "later": NaN}}'
    with _client(tmp_path, _records_dist(tmp_path / "trace", listed)) as c:
        assert c.get("/config.json").json()["waveform"]["records"] == V1


def test_the_records_file_is_not_served(tmp_path: Path) -> None:
    with _client(tmp_path, _records_dist(tmp_path / "trace", "{}")) as c:
        assert c.get("/trace/tool-records.json").status_code == 404


def _host_client(tmp_path: Path, stylesheets: str) -> TestClient:
    dist = _make_dist(tmp_path / "trace")
    (dist / "correlation.html").write_text((dist / "index.html").read_text())
    return _client(tmp_path, dist, QUERY, stylesheets)


@pytest.fixture
def host_client(tmp_path: Path):
    with _host_client(tmp_path, " ".join(HOST_PATHS)) as c:
        yield c


def _head(body: str) -> str:
    match = re.search(r"<head\b[^>]*>(.*)</head>", body, re.DOTALL)
    assert match is not None
    return match.group(1)


@pytest.mark.parametrize("path", TRACE_PAGES)
def test_trace_pages_link_the_host_sheets_last_in_head(host_client: TestClient, path: str) -> None:
    r = host_client.get(path, headers={"x-forwarded-prefix": PREFIX})
    assert r.status_code == 200
    head = _head(r.text)
    assert head.endswith(HOST_LINKS.read_text(encoding="utf-8").replace("{prefix}", PREFIX))
    # Prefix-absolute, not under the page's deeper <base href>.
    hrefs = re.findall(r'<link rel="stylesheet" data-canopy-host-sheet href="([^"]*)">', r.text)
    assert hrefs == [f"{PREFIX}/{entry}" for entry in HOST_PATHS]
    assert _bases(r.text) == [f"{PREFIX}/trace/"]
    assert head.index("./assets/app.js") < head.index("data-canopy-host-sheet")
    assert re.search(r"<html data-canopy-host[ >]", r.text)


@pytest.mark.parametrize("path", TRACE_PAGES)
def test_trace_host_links_keep_the_csp_and_add_no_script(host_client: TestClient, path: str) -> None:
    plain = host_client.get(path)
    hosted = host_client.get(path, headers={"x-forwarded-prefix": PREFIX})
    assert hosted.headers["content-security-policy"] == plain.headers["content-security-policy"] == TRACE_CSP
    assert "onerror=" not in hosted.text
    assert hosted.text.count("<script") == plain.text.count("<script") == 1
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", hosted.text)


@pytest.mark.parametrize("path", TRACE_PAGES)
def test_trace_empty_setting_emits_nothing(tmp_path: Path, path: str) -> None:
    with _host_client(tmp_path, "") as c:
        r = c.get(path, headers={"x-forwarded-prefix": PREFIX})
    assert r.status_code == 200
    assert "data-canopy-host" not in r.text
    assert _bases(r.text) == [f"{PREFIX}/trace/"]


@pytest.mark.parametrize("prefix", [None, "//evil", '/x"><script>', "http://evil"])
@pytest.mark.parametrize("path", TRACE_PAGES)
def test_trace_absent_or_malformed_prefix_emits_nothing(host_client: TestClient, path: str, prefix: str | None) -> None:
    headers = {} if prefix is None else {"x-forwarded-prefix": prefix}
    r = host_client.get(path, headers=headers)
    assert r.status_code == 200
    assert "data-canopy-host" not in r.text
    assert "evil" not in r.text
    assert _bases(r.text) == ["/trace/"]


def test_every_tool_has_a_page_in_viewer_order() -> None:
    assert tuple(TOOL_PAGES) == TOOL_IDS
