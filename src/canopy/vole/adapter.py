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
from canopy.contracts.sample import SEVERITY_ORDINAL, Sample, BinnedPoint, AlarmSeverity
from canopy.vole.buffer.ring import Period, LoadedPeriod, StoredSample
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

#: How long the archive may take to have a sample. A period that ends closer to
#: now than this reaches the present: the newest samples come from the live feed.
ARCHIVE_LAG_NS = 60 * 1_000_000_000

FetchWindowFn = Callable[..., Awaitable[list[Sample]]]
FetchBinnedFn = Callable[..., Awaitable[list[BinnedPoint]]]
SubscribeLiveFn = Callable[..., Awaitable[None]]


def _never(name: str) -> bool:
    return False


class VoleDataSource:
    """Implements the Formula Engine's ``DataSource`` protocol and the sample-record port over ``BufferService``.

    * ``read_aligned`` (history) reads from the archive whatever part of the
      period a PV's ring does not hold; see `_load_history`.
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
            to_subscribe: list[str] = []
            archived = self._held_before_reading(canonical, t0_ns, t1_ns, live=live)
            for pv in dict.fromkeys(pvs):
                samples = await self._load_history(pv, t0_ns, t1_ns, live=live, to_subscribe=to_subscribe)
                if samples is not None:
                    archived[strip_protocol_prefix(pv)] = samples
            await self._subscribe(to_subscribe)
        result = await self._buffer.read_aligned(
            canonical, t0_ns, t1_ns, align=vole_align, index=vole_index, grid_dt_ns=grid_dt_ns, archived=archived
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
            if self._buffer.is_provisioned(canonical) or now < self._buffer.provision_retry_after_ns(canonical):
                return
            samples = await self._fetch(pv, [(0, now)], now)
            stored = samples is None or await self._store(pv, samples, now)
            if samples is not None and stored:
                self._buffer.mark_provisioned(canonical)
        if stored:
            await self._subscribe([pv])

    def _held_before_reading(
        self, pvs: list[str], t0_ns: int, t1_ns: int, *, live: bool
    ) -> dict[str, list[StoredSample]]:
        """The samples of the PVs whose rings hold the whole period, when another PV has to be read first.

        Another request can replace the history in a ring while this one waits
        for the archive, so what the ring holds now is copied before the wait.
        """
        to_present = t1_ns >= self._now_ns() - ARCHIVE_LAG_NS
        whole = [
            pv
            for pv in dict.fromkeys(pvs)
            if not self._buffer.missing_history(pv, t0_ns, t1_ns, to_present=to_present, live=live)
        ]
        if len(whole) == len(set(pvs)):
            return {}
        copies: dict[str, list[StoredSample]] = {}
        for pv in whole:
            before = self._buffer.last_at_or_before(pv, t0_ns - 1)
            held = self._buffer.held_samples(pv, t0_ns, t1_ns)
            copies[pv] = held if before is None else [before, *held]
        return copies

    async def _load_history(
        self, pv: str, t0_ns: int, t1_ns: int, *, live: bool, to_subscribe: list[str]
    ) -> list[StoredSample] | None:
        """Read from Mole the parts of a period ``pv``'s ring lacks, and return the period's samples.

        None means that the ring answers alone: it lacks nothing, or the archive
        could not be read (tried again after ``provision_retry_s``).

        The ring keeps what was read when it has no loaded history yet or when the
        period reaches the present, so that a formula that follows now reads the
        archive once and not on every update. Any other period, and what the ring
        has no room for, is read for this request only: the ring, its memory and
        the samples its other readers rely on stay as they are.
        """
        canonical = strip_protocol_prefix(pv)
        buffer = self._buffer
        to_present = t1_ns >= self._now_ns() - ARCHIVE_LAG_NS
        if not buffer.missing_history(canonical, t0_ns, t1_ns, to_present=to_present, live=live):
            return None

        async with self._lock_for(canonical):
            now = self._now_ns()
            end_ns = now if to_present else t1_ns
            parts = buffer.missing_history(canonical, t0_ns, end_ns, to_present=to_present, live=live)
            if not parts or now < buffer.provision_retry_after_ns(canonical):
                return None

            history_id = buffer.history_id(canonical)
            keep = (to_present or buffer.loaded_period(canonical) is None) and bool(
                # What a full ring would trim straight back out is not worth seeding.
                buffer.missing_history(canonical, t0_ns, end_ns, to_present=to_present, live=True)
            )
            if keep and not buffer.is_provisioned(canonical):
                to_subscribe.append(pv)

            # Copied before the read: the ring may be trimmed meanwhile. A sample
            # before the period counts only when nothing between the two is missing.
            held = buffer.held_samples(canonical, t0_ns, end_ns)
            before = buffer.last_at_or_before(canonical, t0_ns - 1) if parts[0][0] > t0_ns else None
            if before is not None:
                held.insert(0, before)

            samples = await self._fetch(pv, parts, now)
            if samples is None:
                return None

            # The ring's history can only have been trimmed during the read, or lost
            # with the ring. Trimmed is fine: the loaded period is taken as it is now.
            if keep and history_id in (None, buffer.history_id(canonical)):
                loaded = buffer.loaded_period(canonical)
                if loaded is not None and t0_ns > loaded.to_ns + 1 and not loaded.joins_live:
                    # The new period does not touch the loaded one. One ring holds one
                    # period: a hole between two would read as a value that never changed.
                    buffer.forget_loaded(canonical)
                    loaded = None
                if not await self._store(pv, samples, now, grow=True):
                    if buffer.ring_max_points(canonical) is None and pv in to_subscribe:
                        # Eviction dropped the ring and released its live ingest: do not
                        # subscribe it straight back, which would rebuild the ring it just
                        # dropped. The deferred retry provisions it once there is room.
                        to_subscribe.remove(pv)
                    return None
                from_ns = t0_ns if loaded is None else min(t0_ns, loaded.from_ns)
                to_ns = max(min(end_ns, now - ARCHIVE_LAG_NS), from_ns - 1)
                if loaded is not None and parts[-1][1] <= loaded.to_ns:
                    to_ns = loaded.to_ns  # only earlier samples were read
                buffer.mark_provisioned(canonical, LoadedPeriod(from_ns, to_ns, joins_live=to_present))
            return sorted([*held, *buffer.archive_samples(samples)], key=lambda s: s.ts_ns)

    async def _fetch(self, pv: str, parts: list[Period], now_ns: int) -> list[Sample] | None:
        """Read periods of ``pv`` from Mole; None, and no new try before ``provision_retry_s``, when that fails."""
        assert self._fetch_window is not None
        samples: list[Sample] = []
        try:
            for from_ns, to_ns in parts:
                samples += await self._fetch_window(pv, from_ns, to_ns, max_points=self._buffer.max_points)
        except Exception:
            self._buffer.defer_provision(strip_protocol_prefix(pv), now_ns + self._buffer.provision_retry_ns)
            logger.info("PV %s could not be read from the archiver, using its buffered samples only", pv)
            return None
        return samples

    async def _store(self, pv: str, samples: list[Sample], now_ns: int, *, grow: bool = False) -> bool:
        """Seed ``pv``'s ring; False when memory pressure cut or dropped it.

        ``grow`` (history reads) first grows the ring to ``max_points``: seeding into
        a size-1 (``subscribe_latest``) or settle-depth (table) ring would let
        retention trim the history straight back out.
        """
        canonical = strip_protocol_prefix(pv)
        max_points = self._buffer.max_points if grow else None
        if grow:
            self._buffer.ensure_capacity(canonical, max_points)
        stored = await self._buffer.seed(canonical, samples, max_points=max_points)
        size = self._buffer.ring_max_points(canonical)
        if size is None or (grow and size < self._buffer.max_points):
            # The seed itself tipped Vole over its memory ceiling and the ring was
            # dropped, or (pinned) shrunk to its settle depth: the history it holds
            # is cut. Leave it unprovisioned (marking would also recreate a dropped
            # ring) and retry after provision_retry_s, when there may be room.
            self._buffer.defer_provision(canonical, now_ns + self._buffer.provision_retry_ns)
            logger.info("PV %s: seeded history was trimmed under memory pressure; retrying later", pv)
            return False
        logger.info("PV %s: seeded %d/%d samples from Mole", pv, stored, len(samples))
        return True

    async def _subscribe(self, pvs: list[str]) -> None:
        assert self._subscribe_live is not None
        if pvs:
            await self._subscribe_live(pvs)
