"""The workspace hub's HTTP surface: what a CANOPY window says to the hub.

Served only when ``CANOPY_WORKSPACE`` is on (off by default); off, no route below
exists, so every path under ``/workspace`` is the router's 404 and ``config.json``
advertises nothing. A server that is shared between operators, or that runs more
than one worker process, must never turn it on: the hub is one in-memory object per
process serving one operator.

Paths are relative to :data:`WORKSPACE_PATH`, the path ``config.json`` advertises as
``{"workspace": {"path": "workspace", "protocol": 1}}``:

- ``POST claim[?if_vacant=1]`` ``{windowId, seq, shown, state, truncated?}``:
  :meth:`~canopy_mcp.workspace.Hub.claim`, ``200 {active, previous, epoch}``.
- ``PUT active`` ``{windowId, seq, shown, state, truncated?}``: the slot holder's
  report (:meth:`~canopy_mcp.workspace.Hub.report`), ``204``.
- ``DELETE active?window=<id>``: goodbye, no body, ``204`` whoever sends it.
- ``GET events?window=<id>``: the active window's event stream (server-sent events
  ``hello``, ``batch``, ``read_record``, ``inactive`` and a ``: ping`` comment every
  :data:`PING_S` seconds); ``204`` for any other window, so its EventSource stops.
  One stream per window: a new one ends the old. ``hello`` also carries
  ``capabilities``, the names of what this server does beyond protocol 1 (a
  server that does none of it sends no such key). Two of them are further events
  on this stream, which a client that does not know them ignores:
  ``manifest-events`` is ``manifest`` ``{"etag": <the ETag of /drafts/manifest.json>}``
  whenever that manifest has changed, and ``collections-events`` is
  ``collections`` ``{}`` after a write to a collection or to the collections
  state. Both say "ask again" and nothing more: a window that hears them need
  not ask at an interval, and one without a stream hears nothing.
- ``POST active/{windowId}/result`` ``{batch, seq, state, results, truncated?}``:
  the one result of a batch the window holds
  (:meth:`~canopy_mcp.workspace.Hub.post_result`), ``204``.
- ``POST active/{windowId}/record?id=<read id>``: the answer to a ``read_record``
  event (capability ``record``; :meth:`~canopy_mcp.workspace.Hub.answer_record`),
  ``204``. The body is the record text, ``application/json`` of at most
  :data:`~canopy_mcp.workspace.MAX_RECORD_BYTES` bytes, handed on as received and
  never parsed here; or ``multipart/form-data`` with exactly the parts ``record``
  (that text) and ``image`` (a PNG of at most
  :data:`~canopy_mcp.workspace.MAX_IMAGE_BYTES` bytes), each once. With
  ``&reject=not_a_screen``, ``&reject=screen_failed`` or ``&reject=capture_failed``
  the window answers that it has no record, and sends no body. ``409 not_asked`` for
  an answer the hub did not ask that window for under that id (a second one, a late
  one, another window's), ``413 too_large`` for a record or picture over its limit,
  ``422 invalid_answer`` for an empty body, a picture that is not a PNG, a form of
  other parts, a body beside a rejection or an unknown rejection. After any of these
  refusals of the body the read is still open: a window whose picture is refused
  answers again with the record alone.

There is no route that accepts commands: a batch reaches the hub only from the
``set_workspace`` MCP tool, in process.

Every route, the event stream included, first refuses a ``Sec-Fetch-Site`` that is
present and neither ``same-origin`` nor ``none`` with ``403 cross_site``, before it
reads the body or touches the hub (the rule the views and collections writes apply;
it is what protects the hub when no access token is configured). A body is JSON of
at most :data:`MAX_BODY_BYTES` (the record answer: its own bound; ``413 too_large``, ``415`` for another media type,
``400 invalid_json``); a hub refusal is its :class:`~canopy_mcp.workspace.WorkspaceError`
code and status. Errors are ``{code, detail}`` with ``Cache-Control: no-cache``.

The hub is resolved per request (:func:`~canopy_mcp.workspace.get_hub`), so the
lifespan's reset swaps in a fresh one. Shutdown: open streams end on the server's exit
signal (sse-starlette watches it; uvicorn drains connections before the lifespan
shutdown runs), and :func:`exit_watch` closes the hub on the same signal so a pending
``set_workspace`` wait returns at once instead of holding the drain. The lifespan's
reset after that only wakes what is left.
"""

from __future__ import annotations

import json
import asyncio
import logging
from typing import Any
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator

from sse_starlette.sse import AppStatus, EventSourceResponse
from starlette.routing import Route
from starlette.requests import Request
from starlette.responses import Response
from python_multipart.multipart import MultipartParser, parse_options_header
from python_multipart.exceptions import FormParserError

from canopy_mcp.http import (
    NO_CACHE,
    ALL_METHODS,
    json_response,
    is_json_request,
    read_capped_body,
    refuse_cross_site,
    code_detail_response,
)
from canopy_mcp.workspace import (
    MAX_IMAGE_BYTES,
    MAX_RECORD_BYTES,
    Hub,
    Stream,
    StreamEnded,
    WorkspaceError,
    get_hub,
)

# The path config.json advertises for these routes.
WORKSPACE_PATH = "workspace"

MAX_BODY_BYTES = 128 * 1024
# The parts of a record answer with a picture, and the most bytes each may have.
ANSWER_PARTS = {"record": MAX_RECORD_BYTES, "image": MAX_IMAGE_BYTES}
# The whole of such a body: both parts, and room for the boundaries and part headers.
MAX_ANSWER_BYTES = sum(ANSWER_PARTS.values()) + 16 * 1024
PING_S = 15.0
WORKSPACE_CACHE_CONTROL = NO_CACHE
# How long one wait on a stream lasts before the loop looks again (the hub settles its timers then).
_NEXT_S = 1.0
# How often exit_watch looks for the server's exit signal.
_EXIT_POLL_S = 0.25

logger = logging.getLogger(__name__)


def _no_content() -> Response:
    return Response(status_code=204, headers={"Cache-Control": WORKSPACE_CACHE_CONTROL})


def _not_allowed(allow: str) -> Response:
    return code_detail_response(405, "method_not_allowed", f"allowed: {allow}", {"Allow": allow})


def _cross_site(request: Request) -> Response | None:
    return refuse_cross_site(
        request, lambda: code_detail_response(403, "cross_site", "cross-site requests are refused")
    )


def _refused(exc: WorkspaceError) -> Response:
    return json_response(exc.body(), exc.status)


async def _json_object(request: Request) -> tuple[dict[str, Any], Response | None]:
    """The JSON object body, or an error response (415, 413 over the cap, 400, 422 not an object)."""
    if not is_json_request(request):
        return {}, code_detail_response(415, "unsupported_media_type", "Content-Type must be application/json")
    raw = await read_capped_body(request, MAX_BODY_BYTES)
    if raw is None:
        return {}, code_detail_response(413, "too_large", f"the body exceeds {MAX_BODY_BYTES} bytes")
    try:
        body = json.loads(raw)
    except ValueError:
        return {}, code_detail_response(400, "invalid_json", "the body is not valid JSON")
    if not isinstance(body, dict):
        return {}, code_detail_response(422, "invalid_state", "the body must be a JSON object")
    return body, None


class _PartTooLarge(Exception):
    """A part of a record answer is over its limit."""


class _AnswerForm:
    """Takes the parts of a record answer with a picture out of its multipart body, byte for byte.

    Starlette's form parser is no use here: it holds only parts without a file name to a
    limit, and gives those back as text.
    """

    def __init__(self) -> None:
        self.parts: dict[str, bytearray] = {}
        self._name = ""
        self._header = b""
        self._value = b""
        self._disposition = b""
        self._ended = False

    def read(self, body: bytes, boundary: bytes) -> dict[str, bytes]:
        """The parts by name, every one of :data:`ANSWER_PARTS`.

        ``_PartTooLarge`` for a part over its limit; ``ValueError`` for anything but one
        complete form of exactly those parts.
        """
        parser = MultipartParser(
            boundary,
            {
                "on_part_begin": self._part_begin,
                "on_header_field": self._header_field,
                "on_header_value": self._header_value,
                "on_header_end": self._header_end,
                "on_headers_finished": self._headers_finished,
                "on_part_data": self._part_data,
                "on_end": self._end,
            },
        )
        parser.write(body)
        parser.finalize()
        if not self._ended:
            raise ValueError("the form is cut off")
        if missing := ANSWER_PARTS.keys() - self.parts.keys():
            raise ValueError(f"the form has no part {' or '.join(sorted(missing))}")
        return {name: bytes(data) for name, data in self.parts.items()}

    def _part_begin(self) -> None:
        self._disposition = b""

    def _header_field(self, data: bytes, start: int, end: int) -> None:
        self._header += data[start:end]

    def _header_value(self, data: bytes, start: int, end: int) -> None:
        self._value += data[start:end]

    def _header_end(self) -> None:
        if self._header.lower() == b"content-disposition":
            self._disposition = self._value
        self._header = self._value = b""

    def _headers_finished(self) -> None:
        _, options = parse_options_header(self._disposition)
        self._name = options.get(b"name", b"").decode("latin-1")
        if self._name not in ANSWER_PARTS or self._name in self.parts:
            raise ValueError(f"a form has the parts {' and '.join(ANSWER_PARTS)}, each once")
        self.parts[self._name] = bytearray()

    def _part_data(self, data: bytes, start: int, end: int) -> None:
        part, limit = self.parts[self._name], ANSWER_PARTS[self._name]
        if len(part) + end - start > limit:
            raise _PartTooLarge(f"the {self._name} exceeds {limit} bytes")
        part += data[start:end]

    def _end(self) -> None:
        self._ended = True


async def _answer_parts(request: Request) -> tuple[dict[str, bytes], Response | None]:
    """A record answer's ``record``, and ``image`` when it is a form; or an error response (415, 413, 422).

    The body is read to its end before a part is refused, so the window gets to read the
    refusal and can answer again.
    """
    media, options = parse_options_header(request.headers.get("content-type"))
    form = media.lower() == b"multipart/form-data"
    if not form and not is_json_request(request):
        return {}, code_detail_response(
            415, "unsupported_media_type", "Content-Type must be application/json or multipart/form-data"
        )
    cap = MAX_ANSWER_BYTES if form else MAX_RECORD_BYTES
    body = await read_capped_body(request, cap)
    if body is None:
        return {}, code_detail_response(413, "too_large", f"the body exceeds {cap} bytes")
    if not form:
        return {"record": body}, None
    try:
        return _AnswerForm().read(body, options.get(b"boundary", b"")), None
    except _PartTooLarge as exc:
        return {}, code_detail_response(413, "too_large", str(exc))
    except FormParserError:
        return {}, _refused(WorkspaceError("invalid_answer", "the body is not a multipart form"))
    except ValueError as exc:
        return {}, _refused(WorkspaceError("invalid_answer", str(exc)))


async def _events(stream: Stream, capabilities: tuple[str, ...] = ()) -> AsyncIterator[dict[str, str]]:
    """The stream's events as server-sent events; the window's stream is let go at the end.

    ``hello`` gains ``capabilities`` when there are any: what the server offers is the
    routes' to say, not the hub's.
    """
    try:
        while True:
            try:
                event = await stream.next(_NEXT_S)
            except StreamEnded:
                return
            if event is not None:
                data = event["data"]
                if capabilities and event["event"] == "hello":
                    data = {**data, "capabilities": list(capabilities)}
                yield {"event": event["event"], "data": json.dumps(data, separators=(",", ":"))}
    finally:
        stream.hub.disconnect(stream)


def build_workspace_routes(capabilities: tuple[str, ...] = ()) -> list[Route]:
    """The workspace routes under ``/workspace``; mounted only with ``CANOPY_WORKSPACE`` on.

    ``capabilities`` are the names the stream's ``hello`` advertises.
    """

    async def claim(request: Request) -> Response:
        if (refused := _cross_site(request)) is not None:
            return refused
        if request.method != "POST":
            return _not_allowed("POST")
        body, problem = await _json_object(request)
        if problem is not None:
            return problem
        try:
            answer = get_hub().claim(
                body.get("windowId"),
                body.get("seq"),
                body.get("shown"),
                body.get("state"),
                truncated=body.get("truncated", False),
                if_vacant=request.query_params.get("if_vacant") == "1",
            )
        except WorkspaceError as exc:
            return _refused(exc)
        return json_response(answer)

    async def active(request: Request) -> Response:
        if (refused := _cross_site(request)) is not None:
            return refused
        if request.method == "DELETE":
            window = request.query_params.get("window")
            if window is not None:
                get_hub().goodbye(window)
            return _no_content()
        if request.method != "PUT":
            return _not_allowed("PUT, DELETE")
        body, problem = await _json_object(request)
        if problem is not None:
            return problem
        try:
            get_hub().report(
                body.get("windowId"),
                body.get("seq"),
                body.get("shown"),
                body.get("state"),
                truncated=body.get("truncated", False),
            )
        except WorkspaceError as exc:
            return _refused(exc)
        return _no_content()

    async def events(request: Request) -> Response:
        if (refused := _cross_site(request)) is not None:
            return refused
        if request.method != "GET":
            return _not_allowed("GET")
        window = request.query_params.get("window")
        stream = get_hub().connect(window) if window is not None else None
        if stream is None:
            return _no_content()
        return EventSourceResponse(
            _events(stream, capabilities), ping=PING_S, headers={"Cache-Control": WORKSPACE_CACHE_CONTROL}
        )

    async def result(request: Request) -> Response:
        if (refused := _cross_site(request)) is not None:
            return refused
        if request.method != "POST":
            return _not_allowed("POST")
        body, problem = await _json_object(request)
        if problem is not None:
            return problem
        try:
            get_hub().post_result(
                request.path_params["window_id"],
                body.get("batch"),
                body.get("seq"),
                body.get("state"),
                body.get("results"),
                truncated=body.get("truncated", False),
            )
        except WorkspaceError as exc:
            return _refused(exc)
        return _no_content()

    async def record(request: Request) -> Response:
        if (refused := _cross_site(request)) is not None:
            return refused
        if request.method != "POST":
            return _not_allowed("POST")
        rejection = request.query_params.get("reject")
        parts: dict[str, bytes] = {}
        if rejection is None:
            parts, problem = await _answer_parts(request)
            if problem is not None:
                return problem
        elif await read_capped_body(request, 0) != b"":
            return _refused(WorkspaceError("invalid_answer", "a rejection carries no body"))
        try:
            get_hub().answer_record(
                request.path_params["window_id"],
                request.query_params.get("id"),
                parts.get("record"),
                rejection,
                parts.get("image"),
            )
        except WorkspaceError as exc:
            return _refused(exc)
        return _no_content()

    base = f"/{WORKSPACE_PATH}"
    return [
        Route(f"{base}/claim", claim, methods=ALL_METHODS),
        Route(f"{base}/active", active, methods=ALL_METHODS),
        Route(f"{base}/events", events, methods=ALL_METHODS),
        Route(f"{base}/active/{{window_id}}/result", result, methods=ALL_METHODS),
        Route(f"{base}/active/{{window_id}}/record", record, methods=ALL_METHODS),
    ]


def _server_exiting() -> bool:
    """The server's exit signal."""
    # sse-starlette sets this flag from uvicorn's exit handler; it is the signal that ends the event streams.
    return AppStatus.should_exit


@asynccontextmanager
async def exit_watch(hub_of: Any = get_hub) -> AsyncIterator[None]:
    """While entered, close the hub as soon as the server's exit signal is seen.

    Uvicorn waits for open requests before the lifespan shutdown runs; a ``set_workspace``
    call waiting on its batch is one of them, so it is woken here on the signal (it
    returns ``pending``) rather than by the lifespan's reset after the drain.
    """

    async def watch() -> None:
        while not _server_exiting():
            await asyncio.sleep(_EXIT_POLL_S)
        hub: Hub = hub_of()
        logger.info("workspace: exit signal, closing the hub")
        hub.close()

    task = asyncio.create_task(watch())
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
