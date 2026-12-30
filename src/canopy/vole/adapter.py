"""DataSource adapter: bridges Vole's BufferService to the Formula Engine's DataSource protocol.

The Formula Engine imports this class; it is constructed in formula_engine_lifespan() and injected
into FormulaService. The Formula Engine never imports canopy.vole.gateway directly.

When a PV is not yet buffered, the adapter auto-provisions it: fetches
historical data from Mole and subscribes to live updates via Hare.
"""

from __future__ import annotations

import time
import asyncio
import logging
from collections.abc import Callable, Awaitable

import numpy as np

from canopy.core.clock import Clock
from canopy.core.errors import ErrorCode, CanopyError
from canopy.vole.errors import PVNotBuffered, HistoryUnavailable
from canopy.contracts.sample import SEVERITY_ORDINAL, Sample, BinnedPoint, AlarmSeverity
from canopy.vole.buffer.ring import ARCHIVE_LAG_NS, Period, Deferral, StoredSample
from canopy.contracts.formula import IndexMode, AlignmentMode
from canopy.epics.pv_protocol import strip_protocol_prefix
from canopy.formula_engine.ports import RingSlice, SampleRecord, AlignedWindow
from canopy.vole.services.buffer_service import BufferService

logger = logging.getLogger(__name__)

_ALIGN_MAP: dict[AlignmentMode, str] = {
    "last": "last",
    "interpolate": "linear",
}

_INDEX_MAP: dict[IndexMode, str] = {
    "union": "union",
    "intersection": "intersection",
    "grid": "grid",
    "first_input": "first_input",
}

#: Errors that say there is no archive of a PV. Its samples are then the live ones
#: only. Any other error leaves open what the archive has.
_NOT_ARCHIVED = frozenset(
    {ErrorCode.PV_NOT_FOUND_IN_ARCHIVER, ErrorCode.ARCHIVER_NOT_CONFIGURED, ErrorCode.MODULE_UNAVAILABLE}
)

FetchWindowFn = Callable[..., Awaitable[list[Sample]]]
FetchBinnedFn = Callable[..., Awaitable[list[BinnedPoint]]]
SubscribeLiveFn = Callable[..., Awaitable[None]]


def _never(name: str) -> bool:
    return False


class VoleDataSource:
    """Implements the Formula Engine's ``DataSource`` protocol and the sample-record port over ``BufferService``.

    * ``read_aligned`` (history) reads from the archive whatever part of the
      period a PV's ring does not hold; see `_load_history`. It raises
      ``HistoryUnavailable`` when that fails, never a curve that lacks the part.
    * ``read_latest`` of a live-fed name (``is_live_fed``) reads the ring as it
      is and never provisions: an archived value is never served as live.
    * ``last_at_or_before``, ``samples_since`` and ``ring_slice`` are the
      synchronous reads the Formula Engine's table store makes; tables never provision.
    """

    def __init__(
        self,
        buffer_service: BufferService,
        fetch_window: FetchWindowFn | None = None,
        fetch_binned: FetchBinnedFn | None = None,
        subscribe_live: SubscribeLiveFn | None = None,
        clock: Clock | None = None,
        is_live_fed: Callable[[str], bool] | None = None,
        enum_choices: Callable[[str], Awaitable[list[str] | None]] | None = None,
    ) -> None:
        self._buffer = buffer_service
        self._fetch_window = fetch_window
        self._fetch_binned = fetch_binned
        self._subscribe_live = subscribe_live
        self._clock = clock
        self._is_live_fed = is_live_fed or _never
        self._enum_choices = enum_choices
        self._provisioning_locks: dict[str, asyncio.Lock] = {}

    # --- sample-record port ------------------------------------------------ #

    def _record(self, stored: StoredSample, in_outage: bool) -> SampleRecord:
        return SampleRecord(
            value=stored.value,
            severity=stored.severity,
            in_outage=in_outage,
            ts_ns=stored.ts_ns,
            recv_ns=stored.recv_ns,
            after_connect=stored.after_connect,
        )

    def last_at_or_before(self, pv: str, ts_ns: int) -> SampleRecord | None:
        canonical = strip_protocol_prefix(pv)
        stored = self._buffer.last_at_or_before(canonical, ts_ns)
        if stored is None:
            return None
        return self._record(stored, self._buffer.in_outage(canonical, ts_ns))

    def samples_since(self, pv: str, recv_after_ns: int) -> list[SampleRecord]:
        canonical = strip_protocol_prefix(pv)
        return [self._record(s, False) for s in self._buffer.samples_since(canonical, recv_after_ns)]

    def ring_slice(self, pv: str, ts_from_ns: int) -> RingSlice:
        samples, outages = self._buffer.ring_slice(strip_protocol_prefix(pv), ts_from_ns)
        values = np.empty(len(samples), dtype=object)
        for i, s in enumerate(samples):
            values[i] = s.value
        return RingSlice(
            ts_ns=np.fromiter((s.ts_ns for s in samples), dtype=np.int64, count=len(samples)),
            values=values,
            severities=np.fromiter((SEVERITY_ORDINAL[s.severity] for s in samples), dtype=np.int8, count=len(samples)),
            outages=list(outages),
        )

    async def read_aligned(
        self,
        pvs: list[str],
        t0_ns: int,
        t1_ns: int,
        *,
        align: AlignmentMode,
        index: IndexMode,
        grid_dt_ns: int | None = None,
        live: bool = False,
    ) -> AlignedWindow:
        vole_align = _ALIGN_MAP[align]
        vole_index = _INDEX_MAP[index]
        canonical = [strip_protocol_prefix(pv) for pv in pvs]

        canon_to_orig = dict(zip(canonical, pvs))

        archived: dict[str, list[StoredSample]] = {}
        if self._can_provision():
            replaced = {pv: self._buffer.replaced_no_clock(pv) for pv in canonical}
            held = self._held_before_reading(canonical, t0_ns, t1_ns, live=live)
            reading = held is not None
            archived = held or {}
            for pv in dict.fromkeys(pvs):
                samples = await self._load_history(pv, t0_ns, t1_ns, live=live)
                name = strip_protocol_prefix(pv)
                if samples is not None:
                    archived[name] = samples
                elif reading and name not in archived:
                    # Another request loaded it meanwhile, and the next one can replace that.
                    archived[name] = self._held(name, t0_ns, t1_ns)
            for name, samples in archived.items():
                if self._buffer.replaced_no_clock(name) != replaced[name]:
                    archived[name] = self._without_replaced(name, samples, t0_ns, t1_ns)
        result = await self._buffer.read_aligned(
            canonical,
            t0_ns,
            t1_ns,
            align=vole_align,
            index=vole_index,
            grid_dt_ns=grid_dt_ns,
            archived=archived,
            from_start=True,
        )

        # Re-key arrays from canonical names back to the original PV names the Formula Engine expects
        arrays = {canon_to_orig.get(k, k): v for k, v in result.arrays.items()}
        severities = {canon_to_orig.get(k, k): v for k, v in result.severities.items()}

        return AlignedWindow(
            ts_ns=result.ts_ns,
            arrays=arrays,
            severities=severities,
        )

    async def read_binned(
        self,
        pvs: list[str],
        t0_ns: int,
        t1_ns: int,
        *,
        target_buckets: int | None = None,
    ) -> AlignedWindow:
        if self._fetch_binned is None:
            from canopy.formula_engine.errors import FormulaInputMissing

            raise FormulaInputMissing("Binned data source not available")

        per_pv: dict[str, list[BinnedPoint]] = {}
        for pv in pvs:
            points = await self._fetch_binned(pv, t0_ns, t1_ns, binning="auto", target_buckets=target_buckets)
            per_pv[pv] = points

        all_ts: set[int] = set()
        for points in per_pv.values():
            all_ts.update(p.ts_ns for p in points)
        ts_sorted = sorted(all_ts)

        if not ts_sorted:
            ts_ns = np.array([], dtype=np.int64)
            arrays = {pv: np.array([], dtype=np.float64) for pv in pvs}
            severities = {pv: np.array([], dtype=np.int64) for pv in pvs}
            return AlignedWindow(ts_ns=ts_ns, arrays=arrays, severities=severities)

        ts_ns = np.array(ts_sorted, dtype=np.int64)
        arrays: dict[str, np.ndarray] = {}
        severities: dict[str, np.ndarray] = {}

        for pv in pvs:
            points = per_pv[pv]
            pv_ts = np.array([p.ts_ns for p in points], dtype=np.int64)
            pv_vals = np.array([p.mean for p in points], dtype=np.float64)
            sev_order = list(AlarmSeverity)
            pv_sevs = np.array([sev_order.index(p.severity) for p in points], dtype=np.int64)

            if np.array_equal(pv_ts, ts_ns):
                arrays[pv] = pv_vals
                severities[pv] = pv_sevs
            else:
                aligned_vals = np.full(len(ts_ns), np.nan, dtype=np.float64)
                aligned_sevs = np.zeros(len(ts_ns), dtype=np.int64)
                indices = np.searchsorted(ts_ns, pv_ts)
                for i, idx in enumerate(indices):
                    if idx < len(ts_ns) and ts_ns[idx] == pv_ts[i]:
                        aligned_vals[idx] = pv_vals[i]
                        aligned_sevs[idx] = pv_sevs[i]
                # Forward-fill NaNs
                for i in range(1, len(aligned_vals)):
                    if np.isnan(aligned_vals[i]):
                        aligned_vals[i] = aligned_vals[i - 1]
                        aligned_sevs[i] = aligned_sevs[i - 1]
                arrays[pv] = aligned_vals
                severities[pv] = aligned_sevs

        return AlignedWindow(ts_ns=ts_ns, arrays=arrays, severities=severities)

    def in_open_outage(self, name: str) -> bool:
        """True while ``name``'s Hare connection is down, whether or not it has a ring yet."""
        return self._buffer.in_open_outage(strip_protocol_prefix(name))

    async def read_latest_live(self, pv: str) -> Sample | None:
        """The ring's latest sample as it is; a name without a ring is never provisioned from the archive."""
        return await self._buffer.read_latest(strip_protocol_prefix(pv))

    async def enum_labels(self, pv: str) -> list[str] | None:
        """The enum strings of ``pv`` from the live side; None when it has none or no live side is wired."""
        if self._enum_choices is None:
            return None
        return await self._enum_choices(pv)

    async def read_latest(self, pv: str) -> Sample | None:
        # Latest-value reads (scalar/waveform inputs on subscribe_latest's size-1
        # rings) provision only a missing or empty ring, and never grow it: a
        # history read is read_aligned's job, not a latest-value one. A live-fed
        # name is never provisioned here: its value comes from the broker, and an
        # empty ring means "not yet" (FormulaInputMissing), not "ask the archive".
        canonical = strip_protocol_prefix(pv)
        sample = await self._buffer.read_latest(canonical)
        if (
            sample is None
            and not self._is_live_fed(canonical)
            and not self._buffer.is_provisioned(canonical)
            and self._can_provision()
        ):
            await self._provision_latest(pv)
            sample = await self._buffer.read_latest(canonical)
        return sample

    def _now_ns(self) -> int:
        if self._clock is not None:
            return self._clock.now_ns()
        return time.time_ns()

    def _can_provision(self) -> bool:
        return self._fetch_window is not None and self._subscribe_live is not None

    def _lock_for(self, pv: str) -> asyncio.Lock:
        if pv not in self._provisioning_locks:
            self._provisioning_locks[pv] = asyncio.Lock()
        return self._provisioning_locks[pv]

    async def _provision_latest(self, pv: str) -> None:
        """Seed the newest archived value of ``pv`` and subscribe it to Hare.

        Nothing is grown: a size-1 ring (``subscribe_latest``) keeps its size and
        the seed is trimmed to it. The ring is then provisioned, but holds no
        loaded history.
        """
        canonical = strip_protocol_prefix(pv)
        async with self._lock_for(canonical):
            now = self._now_ns()
            if self._buffer.is_provisioned(canonical) or self._buffer.deferral(canonical, now) is not None:
                return
            try:
                read = await self._fetch(pv, [(0, now)], now, span_ns=now)
            except HistoryUnavailable:
                read = None
            stored = read is None or await self._store(pv, read[0], now)
            if read is not None and stored:
                self._buffer.mark_provisioned(canonical)
        if stored:
            await self._subscribe([pv])

    def _held_before_reading(
        self, pvs: list[str], t0_ns: int, t1_ns: int, *, live: bool
    ) -> dict[str, list[StoredSample]] | None:
        """The samples of the PVs whose rings hold the whole period; None when all do and nothing is read.

        Another request can replace the history in a ring while this one waits
        for the archive, so what the ring holds now is copied before the wait.
        """
        now = self._now_ns()
        whole = [
            pv for pv in dict.fromkeys(pvs) if not self._buffer.missing_history(pv, t0_ns, t1_ns, now_ns=now, live=live)
        ]
        if len(whole) == len(set(pvs)):
            return None
        return {pv: self._held(pv, t0_ns, t1_ns) for pv in whole}

    def _held(self, pv: str, t0_ns: int, t1_ns: int) -> list[StoredSample]:
        """What ``pv``'s ring holds for a period, from the value that holds at its start on."""
        before = self._buffer.value_before(pv, t0_ns)
        held = self._buffer.held_samples(pv, t0_ns, t1_ns)
        return held if before is None else [before, *held]

    def _without_replaced(self, pv: str, samples: list[StoredSample], t0_ns: int, t1_ns: int) -> list[StoredSample]:
        """``samples``, copied before a read, less the live ones that ``pv``'s ring has replaced meanwhile.

        Their clock was not set, and a sample with a real, older time stamp took their place.
        """
        held = self._held(pv, t0_ns, t1_ns)
        if not held:
            return samples
        times = {s.ts_ns for s in held}
        # What is older than the ring's part was not replaced but trimmed.
        kept = [s for s in samples if s.source != "live" or s.ts_ns < held[0].ts_ns or s.ts_ns in times]
        by_time = {s.ts_ns: s for s in (*kept, *held)}
        return [by_time[ts] for ts in sorted(by_time)]

    async def _load_history(self, pv: str, t0_ns: int, t1_ns: int, *, live: bool) -> list[StoredSample] | None:
        """Read from Mole the parts of a period ``pv``'s ring lacks, and return the period's samples.

        The samples begin with the value that held at ``t0_ns``, when there is
        one. None means that the ring answers alone: it lacks nothing, or the PV
        is not archived. ``HistoryUnavailable`` means that the archive could not
        be read. A period in the past is then read again whenever it is asked for,
        a period that ends now after ``provision_retry_s``.

        The ring keeps what was read when it has no loaded history yet or when the
        period reaches the present, so that a formula that follows now reads the
        archive once and not on every update. Any other period, and what the ring
        has no room for, is read for this request only: the ring, its memory and
        the samples its other readers rely on stay as they are.
        """
        canonical = strip_protocol_prefix(pv)
        buffer = self._buffer
        if not buffer.missing_history(canonical, t0_ns, t1_ns, now_ns=self._now_ns(), live=live):
            return None

        async with self._lock_for(canonical):
            now = self._now_ns()
            to_present = live or t1_ns >= now - ARCHIVE_LAG_NS
            end_ns = now if to_present else t1_ns
            parts = buffer.missing_history(canonical, t0_ns, end_ns, now_ns=now, live=live)
            if not parts:
                return None
            deferral = buffer.deferral(canonical, now)
            history_id = buffer.history_id(canonical)
            evicted = deferral is not None and deferral.reason == "evicted"
            no_room = evicted or (deferral is not None and deferral.reason == "no_room")
            if deferral is not None:
                # Another try with a shorter period may not be refused. The length of a period
                # that ends now varies a little from one update to the next.
                refused = deferral.reason == "refused" and end_ns - t0_ns >= deferral.span_ns - ARCHIVE_LAG_NS
                if to_present and (deferral.reason == "failed" or refused):
                    raise HistoryUnavailable(deferral.detail, refusal=deferral.refusal)
                if no_room and (history_id is None or (live and (evicted or not buffer.ring_count(canonical)))):
                    # Not left to the join: a new ring would pass there for the whole curve.
                    raise PVNotBuffered(f"No room to buffer {pv}", pvs=[canonical])
                if deferral.reason == "not_archived":
                    self._require_a_sample(canonical)
                    return None
                if no_room and live:
                    return None

            keep = (
                not no_room
                and (to_present or buffer.loaded_period(canonical) is None)
                # What a full ring would trim straight back out is not worth seeding.
                and bool(buffer.missing_history(canonical, t0_ns, end_ns, now_ns=now, live=True))
            )
            # Copied before the read: the ring may be trimmed meanwhile.
            held = buffer.held_samples(canonical, t0_ns, end_ns)
            before = buffer.sample_before(canonical, t0_ns)
            holds = before is not None and (
                (parts[0][0] > t0_ns or before.source == "live") and buffer.value_before(canonical, t0_ns) is not None
            )

            if keep:
                # The ring and its live feed come before the read: the ring then has what arrives while the
                # archive answers. Shielded: a ring that a cancelled request leaves behind counts on the feed.
                # A size-1 (``subscribe_latest``) or settle-depth (table) ring is grown, or retention would trim
                # the history straight back out.
                buffer.ensure_capacity(canonical, buffer.max_points)
                buffer.touch(canonical, now)
                buffer.expect_history(canonical, now_ns=now if to_present else None)
                history_id = buffer.history_id(canonical)
                if not buffer.is_provisioned(canonical):
                    await asyncio.shield(self._subscribe([pv]))
                    if parts[-1][1] == now:
                        now = end_ns = self._now_ns()
                        parts[-1] = (parts[-1][0], now)
            read = await self._fetch(pv, parts, now, start_ns=t0_ns, span_ns=end_ns - t0_ns if to_present else None)
            if read is None:
                self._require_a_sample(canonical)
                return None
            samples, parts = read
            # A sample before the period counts only when nothing between the two is missing.
            if before is not None and (holds or parts[0][0] <= before.ts_ns):
                held.append(before)

            # During the read the ring can have been dropped, and its live feed with it: nothing is stored
            # then. Or it was trimmed: what is older than its oldest sample would not join on.
            kept = buffer.not_trimmed(canonical, parts)
            if keep and kept and history_id == buffer.history_id(canonical):
                buffer.forget_apart(canonical, kept)
                stored = await self._store(pv, [s for s in samples if s.ts_ns >= kept[0][0]], now, grow=True)
                # Storing can evict this very ring, and a live value that arrives meanwhile makes a new, empty one.
                if stored and history_id == buffer.history_id(canonical):
                    buffer.mark_read(canonical, kept, now_ns=now, to_present=to_present)
            return sorted([*held, *buffer.archive_samples(samples)], key=lambda s: s.ts_ns)

    def _require_a_sample(self, pv: str) -> None:
        """A PV that is not archived is answered from its ring alone: an error while that is empty."""
        if not self._buffer.ring_count(pv):
            raise PVNotBuffered(f"{pv} is not archived, and no live sample has arrived yet", pvs=[pv])

    async def _fetch(
        self, pv: str, parts: list[Period], now_ns: int, *, start_ns: int | None = None, span_ns: int | None = None
    ) -> tuple[list[Sample], list[Period]] | None:
        """Read periods of ``pv`` from Mole: the samples, and the periods they answer for.

        A part that begins at ``start_ns`` also gets the last sample before it. The
        archive has nothing between the two, so the part then begins at that sample.
        None when ``pv`` is not archived. ``HistoryUnavailable`` when the archive
        could not be read. Both are remembered for ``provision_retry_s``, a refusal
        only when ``span_ns`` says how long the period up to now is.
        """
        assert self._fetch_window is not None
        canonical = strip_protocol_prefix(pv)
        retry_ns = now_ns + self._buffer.provision_retry_ns
        samples: list[Sample] = []
        answered: list[Period] = []
        try:
            for from_ns, to_ns in parts:
                part = await self._fetch_part(pv, from_ns, to_ns, with_last_before=from_ns == start_ns)
                answered.append((min(from_ns, part[0].ts_ns) if part else from_ns, to_ns))
                samples += part
        except Exception as exc:
            if isinstance(exc, CanopyError) and exc.error_code in _NOT_ARCHIVED:
                self._buffer.defer_provision(canonical, Deferral(retry_ns, "not_archived"))
                logger.info("PV %s is not archived, using its buffered samples only", pv)
                return None
            reason = exc.detail if isinstance(exc, CanopyError) else type(exc).__name__
            detail = f"The archived samples of {pv} could not be read: {reason}"
            logger.warning("%s", detail, exc_info=not isinstance(exc, CanopyError))
            if isinstance(exc, CanopyError) and 400 <= exc.status_code < 500:
                refusal = (exc.status_code, exc.error_code)
                if span_ns is not None:
                    self._buffer.defer_provision(canonical, Deferral(retry_ns, "refused", detail, refusal, span_ns))
                raise HistoryUnavailable(detail, refusal=refusal) from exc
            self._buffer.defer_provision(canonical, Deferral(retry_ns, "failed", detail))
            raise HistoryUnavailable(detail) from exc
        deferral = self._buffer.deferral(canonical, now_ns)
        if deferral is not None and deferral.reason in ("failed", "refused"):
            self._buffer.end_deferral(canonical)  # the archive answers again
        return samples, answered

    async def _fetch_part(self, pv: str, from_ns: int, to_ns: int, *, with_last_before: bool) -> list[Sample]:
        assert self._fetch_window is not None
        max_points = self._buffer.max_points
        if with_last_before:
            try:
                return await self._fetch_window(pv, from_ns, to_ns, max_points=max_points, include_last_before=True)
            except CanopyError as exc:
                if exc.error_code != ErrorCode.LAST_BEFORE_NOT_SUPPORTED:
                    raise
        return await self._fetch_window(pv, from_ns, to_ns, max_points=max_points)

    async def _store(self, pv: str, samples: list[Sample], now_ns: int, *, grow: bool = False) -> bool:
        """Seed ``pv``'s ring; False when memory pressure cut or dropped it.

        ``grow`` (history reads): the ring was grown to ``max_points`` before the read.
        """
        canonical = strip_protocol_prefix(pv)
        max_points = self._buffer.max_points if grow else None
        ring_id = self._buffer.ring_id(canonical)
        stored = await self._buffer.seed(canonical, samples, max_points=max_points)
        size = self._buffer.ring_max_points(canonical)
        if size is None or (grow and size < self._buffer.max_points):
            # The seed itself tipped Vole over its memory ceiling and the ring was
            # dropped, or (pinned) shrunk to its settle depth: the history it holds
            # is cut. Leave it unprovisioned (marking would also recreate a dropped
            # ring) and retry after provision_retry_s, when there may be room.
            # A small ring can also be a new one, made after the old one was dropped.
            retry_ns = now_ns + self._buffer.provision_retry_ns
            reason = "no_room" if size is not None and ring_id is self._buffer.ring_id(canonical) else "evicted"
            self._buffer.defer_provision(canonical, Deferral(retry_ns, reason))
            logger.info("PV %s: seeded history was trimmed under memory pressure; retrying later", pv)
            return False
        logger.info("PV %s: seeded %d/%d samples from Mole", pv, stored, len(samples))
        return True

    async def _subscribe(self, pvs: list[str]) -> None:
        assert self._subscribe_live is not None
        if pvs:
            await self._subscribe_live(pvs)
