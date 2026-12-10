"""The forward of the CANOPY API: two WebSocket relays, the Mole reads, two Formula Engine POSTs, the Vole backfill, the e-log and the opt-in PV write.

The served viewer reads live values over ``WS /hare/v1/ws/pvs`` and
``WS /formula-engine/v1/ws/formulas``. Both are relayed to ``CANOPY_BASE_URL`` with the
server's own ``X-API-Key`` (``CANOPY_API_KEY``) on the upstream handshake. The
upstream handshake is built from scratch -- no client header is copied and any
``api_key`` query parameter is dropped -- so a browser can neither see the key
nor substitute its own. An upstream that is not accepting connections yet is
retried for ``CANOPY_RELAY_CONNECT_RETRY_S`` seconds (default 0: one attempt)
before the browser's handshake is refused with close code 1011. A handshake from
another site (:func:`canopy_mcp.http.is_cross_site_handshake`: a cross-site
``Sec-Fetch-Site``, or an ``Origin`` other than the origins of
``CANOPY_SELF_URL`` / ``CANOPY_PUBLIC_URL`` or, on a loopback ``Host``, the
request's own origin) is refused with close code 1008 before anything goes
upstream. The ``Host`` of every request, relays included, is checked before
routing by the app's ``HostGuard``.

``GET /mole/v1/{path}`` (the Trace tab's archiver reads) is forwarded the same
way over HTTP: only ``Accept`` and the server key go upstream, ``api_key`` is
dropped, and a path that would leave ``/mole/v1/`` once decoded is a 404.

``POST /formula-engine/v1/validate`` and ``POST /formula-engine/v1/evaluate`` (read access on the Formula Engine,
used by Trace's formula curves) are forwarded under the same rules: only
``Content-Type``, ``Accept`` and the server key go upstream, ``api_key`` is
dropped, and the upstream path is the route's own fixed path, so nothing a
client encodes into it can leave ``/formula-engine/v1/``. A cross-site request
(:func:`canopy_mcp.http.is_cross_site`) is refused 403, a body over
:data:`FORMULA_ENGINE_BODY_MAX_BYTES` 413, an upstream that does not answer within
:data:`FORMULA_ENGINE_TIMEOUT` seconds is 504 ``formula_eval_timeout`` and one that cannot
be reached 502, all as ``{code, detail}``. Upstream's status, body and content
type are returned verbatim.

``GET /vole/v1/pvs/{pv}`` and ``POST /vole/v1/pvs/subscribe`` (read access on
Vole, the buffer of recent live values) carry Trace's backfill: the samples a
live plot missed between the archive's last sample and the first live update,
or during a socket outage, and the request to buffer a PV Vole does not hold
yet. The GET is forwarded as the Mole reads are (a path that would leave
``/vole/v1/pvs/`` is 404), the POST as the Formula Engine POSTs are, with a body
of at most :data:`VOLE_BODY_MAX_BYTES`. An upstream that does not answer within
:data:`VOLE_TIMEOUT` seconds is 504 ``buffer_service_timeout`` and one that
cannot be reached 502 ``buffer_service_unavailable``.

With ``CANOPY_PUT_RELAY`` on, ``PUT /hare/v1/pvs/{pv}`` -- and nothing else --
is relayed exactly: the raw path (no query string) after the same containment
check under ``/hare/v1/pvs/`` with a non-empty PV, only ``Content-Type`` and the
write key (``CANOPY_WRITE_API_KEY_FILE``) as headers, a body of at most
:data:`PUT_BODY_MAX_BYTES`, and upstream's status, body and content type
returned verbatim. The replies the relay makes itself are the PV-write replies of
``canopy/contracts/write_outcome_vectors.json``: a cross-site request 403, an escaping or
empty PV path 404 and an oversized body 413 are the server's own refusals
(``pv_write_refused``, nothing was sent); an upstream that does not answer within
``CANOPY_PUT_RELAY_TIMEOUT_S`` is 504 and one that cannot be reached 502, both
``pv_write_unknown``, since the write may or may not have happened.

The e-log (``/elog/...``) keeps canopy's own contract whichever way DATA is set
up. FRONT cannot see which modules DATA mounts, so ``CANOPY_ELOG_RELAY`` says
it. On, and only behind the access credential (like the PUT relay, it does not
start without ``CANOPY_ACCESS_TOKEN_FILE``), ``GET /elog/v1/{path}`` is relayed
as the Mole reads are, with the server's read key, and exactly the two e-log
writes, ``POST /elog/v1/apps/{app}/entries`` and ``.../attachments``, with the
e-log write key (``CANOPY_ELOG_WRITE_API_KEY_FILE``), never the read key. Only
``Content-Type``, ``Accept`` and the key go upstream and ``api_key`` is dropped;
a GET path that would leave ``/elog/v1/`` is 404, a malformed ``{app}`` on a
POST 400 ``invalid_app_name``, a cross-site POST 403 and a body over
:data:`ELOG_BODY_MAX_BYTES` 413, and every other method or path under
``/elog`` 405. An upstream that does not answer within :data:`ELOG_TIMEOUT` seconds is
504 ``elog_upstream_timeout`` and one that cannot be reached 502
``elog_upstream_error``. Off, FRONT answers the e-log itself as a disabled module
does: ``GET /elog/v1/apps/{app}/config`` is 200 with ``enabled: false`` and a
reason (the shape of the e-log module's ``ElogConfigDTO``), a malformed ``{app}``
is 400 ``invalid_app_name`` and every other e-log path 503
``elog_not_configured``. A client such as Trace then hides its "Post to e-log"
button instead of asking again on every open.

Every other method and path under the backend's service prefixes answers 405,
in particular ``PUT /hare/v1/pvs/*`` with the relay off,
``POST /squirrel/*/restore``, every Formula Engine path but the two POSTs above and
every Vole path but the two above (its ``_debug`` routes included). WebSocket connections to any other path fall
through to Starlette's default, which refuses the handshake.
"""

import time
import posixpath
from typing import Any
from urllib.parse import quote, unquote, urlsplit, urlencode, urlunsplit, unquote_plus
from collections.abc import Callable, Iterable, Awaitable

import anyio
import httpx
from websockets import ConnectionClosed, InvalidHandshake
from starlette.routing import Route, BaseRoute, WebSocketRoute
from starlette.requests import Request
from starlette.responses import Response, JSONResponse, PlainTextResponse
from starlette.websockets import WebSocket, WebSocketState
from websockets.asyncio.client import ClientConnection, connect

from canopy_mcp.http import (
    is_cross_site,
    read_capped_body,
    configured_origins,
    code_detail_response,
    is_cross_site_handshake,
)
from canopy_mcp.text import fully_unquoted
from canopy.contracts import load_write_outcome_vectors
from canopy_mcp.client import API_KEY_HEADER, auth_headers
from canopy_mcp.config import Settings
from canopy.core.errors import ErrorCode
from canopy.core.app_names import APP_NAME_RULE, is_app

RELAYED_PATHS = ("/hare/v1/ws/pvs", "/formula-engine/v1/ws/formulas")
SERVICE_PREFIXES = ("hare", "formula-engine", "squirrel", "raccoon", "mole", "vole")
MOLE_PREFIX = "/mole/v1/"
MOLE_TIMEOUT = 15.0
# The Formula Engine HTTP endpoints relayed (POST only), both read access upstream.
FORMULA_ENGINE_POST_PATHS = ("/formula-engine/v1/validate", "/formula-engine/v1/evaluate")
# Largest formula request body the relay accepts (a JSON spec, plus a window for evaluate).
FORMULA_ENGINE_BODY_MAX_BYTES = 256 * 1024
# Evaluate may read an archive window before computing, so it gets longer than a Mole read.
FORMULA_ENGINE_TIMEOUT = 30.0
FORMULA_ENGINE_UNAVAILABLE = "formula_service_unavailable"
# Vole, read access upstream: a PV's buffered samples (GET) and the request to buffer PVs (POST).
VOLE_PVS_PREFIX = "/vole/v1/pvs/"
VOLE_SUBSCRIBE_PATH = "/vole/v1/pvs/subscribe"
VOLE_TIMEOUT = 15.0
# Largest subscribe body the relay accepts (a JSON list of PV names).
VOLE_BODY_MAX_BYTES = 64 * 1024
VOLE_TIMED_OUT = "buffer_service_timeout"
VOLE_UNAVAILABLE = "buffer_service_unavailable"
ELOG_PREFIX = "/elog/v1/"
ELOG_CONFIG_PATH = "/elog/v1/apps/{app}/config"
# The e-log's only write routes (canopy.elog.api.v1.apps), relayed with the e-log write key.
ELOG_WRITE_SUFFIXES = ("entries", "attachments")
# Above the e-log module's default attachment limit (20 MiB) plus multipart framing;
# DATA enforces its own limit on what gets through.
ELOG_BODY_MAX_BYTES = 24 * 1024 * 1024
# The e-log module waits 15 s for its provider; an upload may take longer on the way.
ELOG_TIMEOUT = 30.0
# A function endpoint without ``methods`` answers GET only; these answer every method.
ANY_METHOD = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
ELOG_NOT_RELAYED = "E-log is not relayed by this server (CANOPY_ELOG_RELAY is off)"
PVS_PREFIX = "/hare/v1/pvs/"
# Largest PV write body the relay accepts (a JSON ``{"value": ...}``).
PUT_BODY_MAX_BYTES = 64 * 1024
API_KEY_QUERY = "api_key"
OPEN_TIMEOUT = 10.0
# Pause between connect attempts inside the retry window.
CONNECT_RETRY_INTERVAL = 0.1

# Close codes that describe a closure but may not be sent in a close frame.
_UNSENDABLE_CLOSE_CODES = {1005, 1006, 1015}


def upstream_ws_url(base_url: str, path: str, query: Iterable[tuple[str, str]]) -> str:
    """The upstream WebSocket URL for ``path``, without any ``api_key`` parameter."""
    base = urlsplit(base_url)
    scheme = {"http": "ws", "https": "wss"}.get(base.scheme, base.scheme)
    kept = [(name, value) for name, value in query if name.lower() != API_KEY_QUERY]
    return urlunsplit((scheme, base.netloc, base.path.rstrip("/") + path, urlencode(kept), ""))


def _sendable(code: int | None, default: int) -> int:
    return default if code is None or code in _UNSENDABLE_CLOSE_CODES else code


async def _pipe(websocket: WebSocket, upstream: ClientConnection) -> None:
    """Relay frames both ways until either side closes, then close the other."""

    async with anyio.create_task_group() as tg:

        async def client_to_upstream() -> None:
            while True:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    await upstream.close(_sendable(message.get("code"), 1000))
                    break
                if message.get("text") is not None:
                    await upstream.send(message["text"])
                elif message.get("bytes") is not None:
                    await upstream.send(message["bytes"])
            tg.cancel_scope.cancel()

        async def upstream_to_client() -> None:
            try:
                async for frame in upstream:
                    if isinstance(frame, str):
                        await websocket.send_text(frame)
                    else:
                        await websocket.send_bytes(frame)
            except ConnectionClosed:
                pass
            if websocket.application_state is WebSocketState.CONNECTED:
                code = _sendable(upstream.close_code, 1011 if upstream.close_code == 1006 else 1000)
                await websocket.close(code=code, reason=upstream.close_reason or "")
            tg.cancel_scope.cancel()

        tg.start_soon(client_to_upstream)
        tg.start_soon(upstream_to_client)


async def _connect_upstream(url: str, headers: dict[str, str], retry_s: float) -> ClientConnection:
    """Open the upstream connection, retrying a failed connect for ``retry_s`` seconds.

    Only a connection that could not be made (refused, unreachable) is
    retried: that is a backend still coming up. A connect that timed out or an
    upstream that answered and rejected the handshake is final. The last
    failure propagates once the window is over.
    """
    deadline = time.monotonic() + retry_s
    while True:
        try:
            # compression=None: the in-cluster hop never negotiates permessage-deflate.
            return await connect(
                url,
                additional_headers=headers,
                open_timeout=OPEN_TIMEOUT,
                max_size=None,
                user_agent_header=None,
                compression=None,
            )
        except TimeoutError:
            raise
        except OSError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            await anyio.sleep(min(CONNECT_RETRY_INTERVAL, remaining))


def make_relay(settings: Settings, path: str) -> Callable[[WebSocket], Awaitable[None]]:
    """The WebSocket endpoint relaying ``path`` to the backend."""
    headers = auth_headers(settings)
    origins = configured_origins(settings.self_url, settings.public_url)

    async def relay(websocket: WebSocket) -> None:
        if is_cross_site_handshake(websocket, origins):
            # Refused before anything goes upstream; closing before accept refuses the handshake.
            await websocket.close(code=1008)
            return
        url = upstream_ws_url(settings.base_url, path, websocket.query_params.multi_items())
        try:
            upstream = await _connect_upstream(url, headers, settings.relay_connect_retry_s)
        except (OSError, TimeoutError, InvalidHandshake):
            # Closing before accept refuses the client's handshake.
            await websocket.close(code=1011)
            return
        async with upstream:
            await websocket.accept()
            await _pipe(websocket, upstream)

    return relay


def contained_upstream_path(scope_path: str, raw_path: bytes | None, prefix: str = MOLE_PREFIX) -> str | None:
    """The upstream path for a request under ``prefix``, or ``None`` when it escapes it.

    ``prefix`` ends in ``/`` (``/mole/v1/`` by default, ``/hare/v1/pvs/`` for the
    PUT relay); a path naming nothing below it is ``None`` too. The containment
    check runs on the fully decoded, normalized form (a path that does not settle
    under :func:`~canopy_mcp.text.fully_unquoted` is refused); the path sent
    upstream is the request's raw path verbatim (so ``%2F`` inside a segment and
    the ``//`` of a ``ca://`` PV survive), falling back to the re-quoted decoded
    path when the raw path is missing or does not describe the same path.
    """
    raw = raw_path.decode("latin-1") if raw_path else None
    if raw is None or unquote(raw) != scope_path:
        raw = quote(scope_path, safe="/:@")
    for candidate in (scope_path, raw):
        decoded = fully_unquoted(candidate)
        if decoded is None or "\\" in decoded or "\x00" in decoded:
            return None
        normalized = posixpath.normpath(decoded)
        if not normalized.startswith(prefix) or normalized == prefix.rstrip("/"):
            return None
    return raw


def _query_without_api_key(query: bytes) -> bytes:
    """The raw query string with every ``api_key`` parameter (any case) removed."""
    kept = [
        part
        for part in query.split(b"&")
        if part and unquote_plus(part.split(b"=", 1)[0].decode("latin-1")).lower() != API_KEY_QUERY
    ]
    return b"&".join(kept)


def _error_response(code: ErrorCode | str, detail: str, status_code: int) -> Response:
    return code_detail_response(status_code, str(code), detail)


def _upstream_base(settings: Settings) -> tuple[httpx.URL, bytes]:
    """The backend URL and its path without a trailing slash, the front of every upstream target."""
    base = httpx.URL(settings.base_url)
    return base, base.raw_path.split(b"?", 1)[0].rstrip(b"/")


async def _relay_http(
    request: Request,
    method: str,
    url: httpx.URL,
    headers: dict[str, str],
    body: bytes | None,
    timeout: httpx.Timeout,
    on_timeout: Callable[[], Response],
    on_unreachable: Callable[[httpx.TransportError], Response],
) -> Response:
    """Send one request upstream on the shared client and relay its status, body and content type.

    ``on_timeout`` answers an upstream that did not answer in time, ``on_unreachable``
    one that could not be reached; nothing else of the upstream reply is passed on.
    """
    client: httpx.AsyncClient = request.app.state.http
    try:
        upstream = await client.request(method, url, content=body, headers=headers, timeout=timeout)
    except httpx.TimeoutException:
        return on_timeout()
    except httpx.TransportError as exc:
        return on_unreachable(exc)
    relayed = {}
    if "content-type" in upstream.headers:
        relayed["content-type"] = upstream.headers["content-type"]
    return Response(upstream.content, status_code=upstream.status_code, headers=relayed)


def _make_get_forward(
    settings: Settings,
    prefix: str,
    timeout_s: float,
    on_timeout: Callable[[], Response],
    on_unreachable: Callable[[httpx.TransportError], Response],
) -> Callable[[Request], Awaitable[Response]]:
    """A ``GET`` endpoint forwarding reads under ``prefix`` to the backend with the server's read key.

    Only ``Accept`` and the key go upstream, ``api_key`` is dropped, and a path
    that would leave ``prefix`` once decoded is a 404.
    """
    base, base_path = _upstream_base(settings)
    headers = auth_headers(settings)
    timeout = httpx.Timeout(timeout_s)

    async def forward(request: Request) -> Response:
        path = contained_upstream_path(request.scope["path"], request.scope.get("raw_path"), prefix)
        if path is None:
            return _error_response(ErrorCode.NOT_FOUND, f"path is not under {prefix}", 404)
        query = _query_without_api_key(request.scope.get("query_string", b""))
        url = base.copy_with(raw_path=base_path + path.encode("ascii") + (b"?" + query if query else b""))
        upstream_headers = {"Accept": request.headers.get("accept", "*/*"), **headers}
        return await _relay_http(request, "GET", url, upstream_headers, None, timeout, on_timeout, on_unreachable)

    return forward


def _make_post_forward(
    settings: Settings,
    path: str,
    body_max_bytes: int,
    timeout_s: float,
    on_timeout: Callable[[], Response],
    on_unreachable: Callable[[httpx.TransportError], Response],
) -> Callable[[Request], Awaitable[Response]]:
    """A ``POST`` endpoint forwarding exactly ``path`` to the backend with the server's read key.

    Only ``Content-Type``, ``Accept`` and the key go upstream, ``api_key`` is
    dropped, the upstream path is ``path`` itself, a cross-site request is 403
    and a body over ``body_max_bytes`` 413.
    """
    base, base_path = _upstream_base(settings)
    headers = auth_headers(settings)
    timeout = httpx.Timeout(timeout_s)

    async def forward(request: Request) -> Response:
        if is_cross_site(request):
            return _error_response(ErrorCode.BAD_REQUEST, "cross-site requests are not relayed", 403)
        # The route matched ``path`` exactly; the fixed path is what goes upstream.
        if request.scope["path"] != path:
            return _error_response(ErrorCode.NOT_FOUND, f"path is not {path}", 404)
        body = await read_capped_body(request, body_max_bytes)
        if body is None:
            return _error_response(ErrorCode.BAD_REQUEST, f"the request body exceeds {body_max_bytes} bytes", 413)
        query = _query_without_api_key(request.scope.get("query_string", b""))
        url = base.copy_with(raw_path=base_path + path.encode("ascii") + (b"?" + query if query else b""))
        return await _relay_http(
            request, "POST", url, _relay_headers(request, headers), body, timeout, on_timeout, on_unreachable
        )

    return forward


def make_mole_forward(settings: Settings) -> Callable[[Request], Awaitable[Response]]:
    """The ``GET /mole/v1/{path}`` endpoint forwarding archiver reads to the backend."""

    def timed_out() -> Response:
        return _error_response(
            ErrorCode.ARCHIVER_TIMEOUT, f"the archiver did not answer within {MOLE_TIMEOUT:g} s", 504
        )

    def unreachable(exc: httpx.TransportError) -> Response:
        return _error_response(ErrorCode.ARCHIVER_UNAVAILABLE, f"the CANOPY API is unreachable: {exc}", 502)

    return _make_get_forward(settings, MOLE_PREFIX, MOLE_TIMEOUT, timed_out, unreachable)


def make_formula_engine_post(settings: Settings, path: str) -> Callable[[Request], Awaitable[Response]]:
    """The ``POST`` endpoint for one of :data:`FORMULA_ENGINE_POST_PATHS`, forwarding it to the backend."""

    def timed_out() -> Response:
        return _error_response(
            ErrorCode.FORMULA_EVAL_TIMEOUT,
            f"the formula service did not answer within {FORMULA_ENGINE_TIMEOUT:g} s",
            504,
        )

    def unreachable(exc: httpx.TransportError) -> Response:
        return _error_response(FORMULA_ENGINE_UNAVAILABLE, f"the CANOPY API is unreachable: {exc}", 502)

    return _make_post_forward(
        settings, path, FORMULA_ENGINE_BODY_MAX_BYTES, FORMULA_ENGINE_TIMEOUT, timed_out, unreachable
    )


def _vole_timed_out() -> Response:
    return _error_response(VOLE_TIMED_OUT, f"the buffer service did not answer within {VOLE_TIMEOUT:g} s", 504)


def _vole_unreachable(exc: httpx.TransportError) -> Response:
    return _error_response(VOLE_UNAVAILABLE, f"the CANOPY API is unreachable: {exc}", 502)


def make_vole_get(settings: Settings) -> Callable[[Request], Awaitable[Response]]:
    """The ``GET /vole/v1/pvs/{pv}`` endpoint forwarding one PV's buffered samples (Trace's backfill)."""
    return _make_get_forward(settings, VOLE_PVS_PREFIX, VOLE_TIMEOUT, _vole_timed_out, _vole_unreachable)


def make_vole_subscribe(settings: Settings) -> Callable[[Request], Awaitable[Response]]:
    """The ``POST /vole/v1/pvs/subscribe`` endpoint forwarding a request to buffer PVs."""
    return _make_post_forward(
        settings, VOLE_SUBSCRIBE_PATH, VOLE_BODY_MAX_BYTES, VOLE_TIMEOUT, _vole_timed_out, _vole_unreachable
    )


def _relay_headers(request: Request, headers: dict[str, str]) -> dict[str, str]:
    """Built from scratch: no client header but ``Content-Type`` and ``Accept``, and the server key."""
    upstream_headers = {"Accept": request.headers.get("accept", "*/*")}
    if "content-type" in request.headers:
        upstream_headers["Content-Type"] = request.headers["content-type"]
    upstream_headers.update(headers)
    return upstream_headers


def _elog_timed_out() -> Response:
    return _error_response(ErrorCode.ELOG_UPSTREAM_TIMEOUT, f"the e-log did not answer within {ELOG_TIMEOUT:g} s", 504)


def _elog_unreachable(exc: httpx.TransportError) -> Response:
    return _error_response(ErrorCode.ELOG_UPSTREAM_ERROR, f"the CANOPY API is unreachable: {exc}", 502)


def make_elog_get(settings: Settings) -> Callable[[Request], Awaitable[Response]]:
    """The ``GET /elog/v1/{path}`` endpoint forwarding e-log reads to the backend with the read key."""
    return _make_get_forward(settings, ELOG_PREFIX, ELOG_TIMEOUT, _elog_timed_out, _elog_unreachable)


def make_elog_post(settings: Settings, suffix: str) -> Callable[[Request], Awaitable[Response]]:
    """The ``POST /elog/v1/apps/{app}/<suffix>`` endpoint relaying one e-log write with the e-log write key."""
    base, base_path = _upstream_base(settings)
    headers = {API_KEY_HEADER: settings.elog_write_api_key}
    timeout = httpx.Timeout(ELOG_TIMEOUT)

    async def forward(request: Request) -> Response:
        if is_cross_site(request):
            return _error_response(ErrorCode.BAD_REQUEST, "cross-site requests are not relayed", 403)
        app = request.path_params["app"]
        if not is_app(app):
            return _invalid_app_name(app)
        body = await read_capped_body(request, ELOG_BODY_MAX_BYTES)
        if body is None:
            return _error_response(ErrorCode.BAD_REQUEST, f"the request body exceeds {ELOG_BODY_MAX_BYTES} bytes", 413)
        # Built from the validated app name and the route's fixed suffix, never the client's path.
        path = f"{ELOG_PREFIX}apps/{app}/{suffix}".encode("ascii")
        query = _query_without_api_key(request.scope.get("query_string", b""))
        url = base.copy_with(raw_path=base_path + path + (b"?" + query if query else b""))
        return await _relay_http(
            request, "POST", url, _relay_headers(request, headers), body, timeout, _elog_timed_out, _elog_unreachable
        )

    return forward


def elog_disabled_config(reason: str) -> dict[str, Any]:
    """The e-log module's ``ElogConfigDTO`` of a disabled module, as it goes on the wire."""
    return {"enabled": False, "provider": None, "defaultLogbookIds": [], "reason": reason}


def _invalid_app_name(app: str) -> Response:
    return _error_response(ErrorCode.INVALID_APP_NAME, f"Invalid app name '{app}' ({APP_NAME_RULE})", 400)


async def elog_config_not_relayed(request: Request) -> Response:
    """``GET /elog/v1/apps/{app}/config`` with the relay off: 200, the e-log disabled."""
    app = request.path_params["app"]
    if not is_app(app):
        return _invalid_app_name(app)
    return JSONResponse(elog_disabled_config(ELOG_NOT_RELAYED))


async def elog_not_relayed(request: Request) -> Response:
    """Every other e-log path with the relay off: 503, as a disabled e-log module answers."""
    app = request.path_params.get("app")
    if app is not None and not is_app(app):
        return _invalid_app_name(app)
    return _error_response(ErrorCode.ELOG_NOT_CONFIGURED, ELOG_NOT_RELAYED, 503)


def build_elog_routes(settings: Settings) -> list[BaseRoute]:
    """The e-log forward with ``CANOPY_ELOG_RELAY`` on, else FRONT's own disabled-module answers."""
    if settings.elog_relay:
        return [
            *(
                Route(f"{ELOG_PREFIX}apps/{{app}}/{suffix}", make_elog_post(settings, suffix), methods=["POST"])
                for suffix in ELOG_WRITE_SUFFIXES
            ),
            Route(ELOG_PREFIX + "{path:path}", make_elog_get(settings), methods=["GET"]),
        ]
    return [
        Route(ELOG_CONFIG_PATH, elog_config_not_relayed, methods=["GET"]),
        Route("/elog/v1/apps/{app}/{path:path}", elog_not_relayed, methods=ANY_METHOD),
        Route("/elog", elog_not_relayed, methods=ANY_METHOD),
        Route("/elog/{path:path}", elog_not_relayed, methods=ANY_METHOD),
    ]


def _vector_reply(rows: dict[str, Any], row: str, status_code: int | None = None) -> Callable[[], JSONResponse]:
    """A factory of the ``{code, detail}`` reply of vector ``row``, at its status unless one is given."""
    vector = rows[row]
    body = {"code": vector["code"], "detail": vector["detail"]}
    status = vector["status"] if status_code is None else status_code
    return lambda: JSONResponse(body, status_code=status)


def make_put_relay(settings: Settings) -> Callable[[Request], Awaitable[Response]]:
    """The ``PUT /hare/v1/pvs/{pv}`` endpoint relaying one PV write to the backend."""
    base, base_path = _upstream_base(settings)
    write_key = settings.write_api_key
    timeout = httpx.Timeout(settings.put_relay_timeout_s)
    rows = load_write_outcome_vectors()["rows"]
    # The relay's own refusals, made before anything is sent upstream.
    cross_site, escaping, oversized = (_vector_reply(rows, f"front-refused-{status}") for status in (403, 404, 413))
    # The write went out and no answer came back, so its outcome is unknown.
    timed_out, unknown = _vector_reply(rows, "connector-unknown", 504), _vector_reply(rows, "connector-unknown", 502)

    async def relay(request: Request) -> Response:
        if is_cross_site(request):
            return cross_site()
        path = contained_upstream_path(request.scope["path"], request.scope.get("raw_path"), PVS_PREFIX)
        if path is None:
            return escaping()
        body = await read_capped_body(request, PUT_BODY_MAX_BYTES)
        if body is None:
            return oversized()
        # Built from scratch: no client header but Content-Type, never the read key.
        upstream_headers = {API_KEY_HEADER: write_key}
        if "content-type" in request.headers:
            upstream_headers["Content-Type"] = request.headers["content-type"]
        url = base.copy_with(raw_path=base_path + path.encode("ascii"))
        return await _relay_http(
            request, "PUT", url, upstream_headers, body, timeout, timed_out, lambda _exc: unknown()
        )

    return relay


def make_not_allowed(settings: Settings) -> Callable[[Request], Awaitable[PlainTextResponse]]:
    """The 405 for every other path under a service prefix; its text names what is relayed."""
    relayed = (
        "the PV and formula WebSockets, GET /mole/v1/, POST /formula-engine/v1/validate and /formula-engine/v1/evaluate,"
        f" GET {VOLE_PVS_PREFIX}<pv> and POST {VOLE_SUBSCRIBE_PATH}"
    )
    if settings.elog_relay:
        relayed += f", GET {ELOG_PREFIX} and POST {ELOG_PREFIX}apps/<app>/entries and /attachments"
    if settings.put_relay:
        text = f"canopy_mcp relays only {relayed} and PUT {PVS_PREFIX}<pv>"
    else:
        text = f"canopy_mcp forwards the CANOPY API read-only: only {relayed} are relayed"

    async def not_allowed(request: Request) -> PlainTextResponse:
        return PlainTextResponse(text, status_code=405, headers={"Allow": ""})

    return not_allowed


def build_forward_routes(settings: Settings) -> list[BaseRoute]:
    """The two relays, the Mole GET, the Formula Engine POSTs, the Vole GET and POST, the e-log and (relay on) the PV PUT, then a 405 for everything else."""
    routes: list[BaseRoute] = [WebSocketRoute(path, make_relay(settings, path)) for path in RELAYED_PATHS]
    routes.append(Route(MOLE_PREFIX + "{path:path}", make_mole_forward(settings), methods=["GET"]))
    routes.extend(
        Route(path, make_formula_engine_post(settings, path), methods=["POST"]) for path in FORMULA_ENGINE_POST_PATHS
    )
    routes.append(Route(VOLE_SUBSCRIBE_PATH, make_vole_subscribe(settings), methods=["POST"]))
    routes.append(Route(VOLE_PVS_PREFIX + "{pv:path}", make_vole_get(settings), methods=["GET"]))
    if settings.put_relay:
        routes.append(Route(PVS_PREFIX + "{pv:path}", make_put_relay(settings), methods=["PUT"]))
    routes.extend(build_elog_routes(settings))
    not_allowed = make_not_allowed(settings)
    for service in SERVICE_PREFIXES + (("elog",) if settings.elog_relay else ()):
        routes.append(Route(f"/{service}", not_allowed, methods=None))
        routes.append(Route(f"/{service}/{{path:path}}", not_allowed, methods=None))
    return routes
