from canopy.core.errors import ErrorCode, CanopyError


class VoleError(CanopyError):
    """Base for all Vole buffer errors."""


class PVNotBuffered(VoleError):
    status_code = 404
    error_code = ErrorCode.PV_NOT_BUFFERED

    def __init__(self, detail: str = "", *, pvs: list[str] | None = None) -> None:
        super().__init__(detail)
        self.pvs: list[str] = pvs or []


class HistoryUnavailable(VoleError):
    """The archive holds a part of a period and could not be read.

    Raised in place of an answer that would lack that part. It has the code of an
    archiver that is down, so a client and a live formula try again. When the
    archive refused the request, as for a period with too many samples, it has the
    status and code of that ``refusal``: the same request would be refused again.
    """

    status_code = 503
    error_code = ErrorCode.ARCHIVER_UNAVAILABLE

    def __init__(self, detail: str = "", *, refusal: tuple[int, ErrorCode] | None = None) -> None:
        super().__init__(detail)
        if refusal is not None:
            self.status_code, self.error_code = refusal


class BufferAtCapacity(VoleError):
    status_code = 503
    error_code = ErrorCode.BUFFER_AT_CAPACITY


class WindowTooLarge(VoleError):
    status_code = 422
    error_code = ErrorCode.WINDOW_TOO_LARGE


class IngestUnavailable(VoleError):
    """Live ingestion is not wired up, so Vole cannot subscribe to PVs.

    A 503 rather than a 500: in Mole-only mode (Hare absent) subscribing is
    legitimately unavailable rather than broken, and reads still work.
    """

    status_code = 503
    error_code = ErrorCode.INGEST_UNAVAILABLE
