"""The Vole relay: ``GET /vole/v1/pvs/{pv}`` and ``POST /vole/v1/pvs/subscribe``.

Trace's live plot asks Vole for the samples it missed (``GET``) and, when a PV
is not buffered yet, asks Vole to buffer it (``POST``). Both are read access on
Vole. The GET is forwarded as the Mole reads are, the POST as the Formula Engine
POSTs are; every other Vole method and path answers 405.

The app's shared ``app.state.http`` client is swapped, after the lifespan has
started, for one built by ``make_client`` over an ``httpx.MockTransport`` whose
handler records every upstream request. Nothing reaches a network.
"""

import json
from pathlib import Path
from collections.abc import Callable, Iterator

import httpx
import pytest
from starlette.testclient import TestClient

from canopy_mcp.app import create_app
from canopy_mcp.client import make_client
from canopy_mcp.config import Settings
from canopy_mcp.forward import VOLE_TIMEOUT, VOLE_BODY_MAX_BYTES, VOLE_SUBSCRIBE_PATH

KEY = "server-side-key"
CLIENT_KEY = "client-supplied-key"
BASE = "http://canopy-api:8000"
SUBSCRIBE = json.dumps({"pvs": ["SR:X"]}).encode()

Handler = Callable[[httpx.Request], httpx.Response]


class Upstream:
    """Records upstream requests (and their bodies) and answers them with ``self.respond``."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.bodies: list[bytes] = []
        self.respond: Handler = lambda request: httpx.Response(
            200, json={"ok": True}, headers={"content-type": "application/json"}
        )

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.bodies.append(request.read())
        return self.respond(request)


def _client(tmp_path: Path, upstream: Upstream, base_url: str = BASE) -> Iterator[TestClient]:
    drafts = tmp_path / "drafts"
    drafts.mkdir(exist_ok=True)
    settings = Settings(base_url=base_url, api_key=KEY, drafts_dir=drafts)
    app = create_app(settings, startup_hooks=[])
    with TestClient(app) as c:
        app.state.http = make_client(settings, transport=httpx.MockTransport(upstream))
        yield c


@pytest.fixture
def upstream() -> Upstream:
    return Upstream()


@pytest.fixture
def client(tmp_path: Path, upstream: Upstream) -> Iterator[TestClient]:
    yield from _client(tmp_path, upstream)


# --- GET /vole/v1/pvs/{pv} -------------------------------------------------------


def test_backfill_read_reaches_upstream_with_the_server_key_only(client: TestClient, upstream: Upstream) -> None:
    r = client.get(
        "/vole/v1/pvs/SR:X?from=1&align=last&maxPoints=10000&api_key=leak",
        headers={
            "Accept": "application/json",
            "X-API-Key": CLIENT_KEY,
            "Cookie": "session=abc",
            "X-Forwarded-Prefix": "/u/x/panel/canopy",
        },
    )
    assert r.status_code == 200
    [request] = upstream.requests
    assert request.method == "GET"
    assert request.url.raw_path == b"/vole/v1/pvs/SR:X?from=1&align=last&maxPoints=10000"
    assert request.url.host == "canopy-api"
    assert request.headers.get_list("x-api-key") == [KEY]
    assert request.headers["accept"] == "application/json"
    assert "cookie" not in request.headers
    assert not [name for name in request.headers if name.lower().startswith("x-forwarded")]


def test_encoded_pv_survives(client: TestClient, upstream: Upstream) -> None:
    assert client.get("/vole/v1/pvs/ca%3A%2F%2FSR%3AX?from=1").status_code == 200
    [request] = upstream.requests
    assert request.url.raw_path == b"/vole/v1/pvs/ca%3A%2F%2FSR%3AX?from=1"


def test_base_url_path_is_prefixed_once(tmp_path: Path, upstream: Upstream) -> None:
    for c in _client(tmp_path, upstream, base_url="http://canopy-api:8000/api/"):
        assert c.get("/vole/v1/pvs/SR:X?from=1").status_code == 200
    [request] = upstream.requests
    assert request.url.raw_path == b"/api/vole/v1/pvs/SR:X?from=1"


def test_not_buffered_is_relayed_verbatim(client: TestClient, upstream: Upstream) -> None:
    body = b'{"code": "pv_not_buffered", "detail": "SR:X"}'
    upstream.respond = lambda request: httpx.Response(
        404, content=body, headers={"content-type": "application/json", "x-upstream": "secret"}
    )
    r = client.get("/vole/v1/pvs/SR:X?from=1")
    assert r.status_code == 404
    assert r.content == body
    assert r.headers["content-type"] == "application/json"
    assert "x-upstream" not in r.headers


@pytest.mark.parametrize(
    "path",
    [
        "/vole/v1/pvs/%2e%2e/_debug/x",
        "/vole/v1/pvs/%2e%2e/%2e%2e/%2e%2e/hare/v1/pvs/X",
        "/vole/v1/pvs/SR:X/..%2F..%2F_debug",
        "/vole/v1/pvs/%252e%252e/%252e%252e/hare",
    ],
)
def test_paths_escaping_the_pvs_route_are_404_without_upstream_request(
    client: TestClient, upstream: Upstream, path: str
) -> None:
    r = client.get(path)
    assert r.status_code == 404
    assert upstream.requests == []


def test_read_timeout_is_504_in_the_envelope(client: TestClient, upstream: Upstream) -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    upstream.respond = slow
    r = client.get("/vole/v1/pvs/SR:X?from=1")
    assert r.status_code == 504
    assert set(r.json()) == {"code", "detail"}
    [request] = upstream.requests
    assert request.extensions["timeout"]["read"] == VOLE_TIMEOUT


def test_unreachable_read_is_502_in_the_envelope(client: TestClient, upstream: Upstream) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    upstream.respond = down
    r = client.get("/vole/v1/pvs/SR:X?from=1")
    assert r.status_code == 502
    assert set(r.json()) == {"code", "detail"}


# --- POST /vole/v1/pvs/subscribe -------------------------------------------------


def test_subscribe_forwards_the_body_with_the_server_key(client: TestClient, upstream: Upstream) -> None:
    upstream.respond = lambda request: httpx.Response(
        200, json={"subscribed": ["SR:X"]}, headers={"content-type": "application/json"}
    )
    r = client.post(
        "/vole/v1/pvs/subscribe?api_key=leak",
        content=SUBSCRIBE,
        headers={"Content-Type": "application/json", "X-API-Key": CLIENT_KEY, "Cookie": "session=abc"},
    )
    assert r.status_code == 200
    assert r.json() == {"subscribed": ["SR:X"]}
    [request] = upstream.requests
    assert request.method == "POST"
    assert request.url.raw_path == VOLE_SUBSCRIBE_PATH.encode()
    assert upstream.bodies == [SUBSCRIBE]
    assert request.headers.get_list("x-api-key") == [KEY]
    assert request.headers["content-type"] == "application/json"
    assert "cookie" not in request.headers


@pytest.mark.parametrize("site", ["cross-site", "same-site"])
def test_cross_site_subscribe_is_403_without_upstream_request(
    client: TestClient, upstream: Upstream, site: str
) -> None:
    r = client.post(VOLE_SUBSCRIBE_PATH, content=SUBSCRIBE, headers={"Sec-Fetch-Site": site})
    assert r.status_code == 403
    assert set(r.json()) == {"code", "detail"}
    assert upstream.requests == []


def test_oversized_subscribe_is_413_without_upstream_request(client: TestClient, upstream: Upstream) -> None:
    r = client.post(VOLE_SUBSCRIBE_PATH, content=b"x" * (VOLE_BODY_MAX_BYTES + 1))
    assert r.status_code == 413
    assert set(r.json()) == {"code", "detail"}
    assert upstream.requests == []


def test_subscribe_timeout_is_504_in_the_envelope(client: TestClient, upstream: Upstream) -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    upstream.respond = slow
    r = client.post(VOLE_SUBSCRIBE_PATH, content=SUBSCRIBE)
    assert r.status_code == 504
    assert set(r.json()) == {"code", "detail"}


# --- everything else under /vole is 405 ------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/vole/v1/_debug/clear"),
        ("GET", "/vole/v1/_debug/stats"),
        ("DELETE", "/vole/v1/pvs/x"),
        ("PUT", "/vole/v1/pvs/x"),
        ("POST", "/vole/v1/pvs/x"),
        ("POST", "/vole/v1/pvs/subscribe/SR:X"),
        ("GET", "/vole/v1/health"),
        ("GET", "/vole/v2/pvs/x"),
        ("GET", "/vole"),
    ],
)
def test_other_vole_methods_and_paths_are_405(client: TestClient, upstream: Upstream, method: str, path: str) -> None:
    r = client.request(method, path, content=SUBSCRIBE, headers={"X-API-Key": CLIENT_KEY})
    assert r.status_code == 405
    assert upstream.requests == []
