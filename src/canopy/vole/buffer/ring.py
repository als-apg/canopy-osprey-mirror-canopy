from __future__ import annotations

import sys
import bisect
from typing import Literal, NamedTuple

from canopy.contracts.sample import AlarmSeverity


class StoredSample(NamedTuple):
    ts_ns: int
    value: float | int | bool | str | bytes | None
    severity: AlarmSeverity
    source: Literal["live", "archive"]
    # Server receive time of the Hare flush that carried the sample; 0 for archive-seeded samples.
    recv_ns: int = 0
    # True for the first sample after a (re)connect: an ``initial`` frame, the first
    # sample after a disconnected entry, or a PV's first sample at all.
    after_connect: bool = False


def measure_sample_bytes() -> int:
    """The footprint of one stored sample: the six-field tuple plus its per-sample objects.

    The severity enum member, the source literal and the bool are shared singletons;
    the timestamp, a float value and the receive time are allocated per sample.
    """
    ts = 1_700_000_000_000_000_000
    sample = StoredSample(ts, 1.5, AlarmSeverity.NO_ALARM, "live", ts, False)
    return (
        sys.getsizeof(sample)
        + sys.getsizeof(sample.ts_ns)
        + sys.getsizeof(sample.value)
        + sys.getsizeof(sample.recv_ns)
    )


# Measured, not assumed: str/bytes payloads are still under-counted.
BYTES_PER_SAMPLE = measure_sample_bytes()

Outage = tuple[int, int | None]

Period = tuple[int, int]

#: Most closed outage intervals a ring keeps; older ones are dropped first.
MAX_CLOSED_OUTAGES = 256


class LoadedPeriod(NamedTuple):
    """The period for which a ring holds every sample the archive has, both ends inclusive.

    ``to_ns`` leaves out what the archive may not have received yet when it was
    read. ``joins_live`` is True when the read reached the present: the ring's
    live feed has the newer samples.
    """

    from_ns: int
    to_ns: int
    joins_live: bool


class PerPVRing:
    """Bounded, time-ordered, append-only ring for one PV.

    Backed by a sorted list with bisect for O(log N) lookups.
    FIFO eviction enforced on every mutation when ceilings are exceeded.

    Archive samples always precede the live ones, and from its first live sample
    on the ring is complete.

    Also carries the per-PV state that lives and dies with the ring: whether it
    has been provisioned (and when a failed attempt may be retried), the period
    its archive history was loaded for, and the outage intervals ingest recorded
    on the receive clock.
    """

    def __init__(self, *, max_points: int) -> None:
        self._samples: list[StoredSample] = []
        self._max_points = max_points
        self._last_access_ns: int = 0
        self._dropped_out_of_order: int = 0
        self.provisioned: bool = False
        self.provision_retry_after_ns: int = 0
        self._loaded: LoadedPeriod | None = None
        self.history_id: object = object()
        self._outages: list[tuple[int, int]] = []
        self._open_outage_since_ns: int | None = None

    @property
    def max_points(self) -> int:
        return self._max_points

    @property
    def count(self) -> int:
        return len(self._samples)

    @property
    def byte_estimate(self) -> int:
        return len(self._samples) * BYTES_PER_SAMPLE

    @property
    def latest(self) -> StoredSample | None:
        return self._samples[-1] if self._samples else None

    @property
    def earliest(self) -> StoredSample | None:
        return self._samples[0] if self._samples else None

    @property
    def last_access_ns(self) -> int:
        return self._last_access_ns

    @property
    def dropped_out_of_order(self) -> int:
        return self._dropped_out_of_order

    def touch(self, now_ns: int) -> None:
        self._last_access_ns = now_ns

    def append(self, sample: StoredSample, now_ns: int) -> bool:
        """Append one sample. Returns False if out-of-order (dropped)."""
        if self._samples and sample.ts_ns <= self._samples[-1].ts_ns:
            self._dropped_out_of_order += 1
            return False
        self._samples.append(sample)
        self._last_access_ns = now_ns
        self._enforce_retention()
        return True

    def seed(self, samples: list[StoredSample], now_ns: int) -> int:
        """Bulk insert sorted archive samples. Returns count actually stored.

        Samples whose ts_ns overlaps existing live data are discarded (live wins).
        """
        if not samples:
            return 0

        earliest_live_ts = None
        for s in self._samples:
            if s.source == "live":
                earliest_live_ts = s.ts_ns
                break

        to_insert: list[StoredSample] = []
        for s in samples:
            if earliest_live_ts is not None and s.ts_ns >= earliest_live_ts:
                continue
            to_insert.append(s)

        if not to_insert:
            return 0

        merged = sorted(self._samples + to_insert, key=lambda s: s.ts_ns)
        # Deduplicate: keep last occurrence at each timestamp (live wins over archive)
        deduped: list[StoredSample] = []
        seen_ts: set[int] = set()
        for s in reversed(merged):
            if s.ts_ns not in seen_ts:
                seen_ts.add(s.ts_ns)
                deduped.append(s)
        deduped.reverse()
        self._samples = deduped

        self._last_access_ns = now_ns
        self._enforce_retention()
        return len(to_insert)

    def slice(self, t0_ns: int, t1_ns: int) -> list[StoredSample]:
        """Return samples in [t0_ns, t1_ns] inclusive."""
        if not self._samples:
            return []
        lo = bisect.bisect_left(self._samples, t0_ns, key=lambda s: s.ts_ns)
        hi = bisect.bisect_right(self._samples, t1_ns, key=lambda s: s.ts_ns)
        return self._samples[lo:hi]

    def slice_from(self, ts_from_ns: int) -> list[StoredSample]:
        """One O(k) copy of the samples with ``ts_ns >= ts_from_ns``."""
        if not self._samples:
            return []
        lo = bisect.bisect_left(self._samples, ts_from_ns, key=lambda s: s.ts_ns)
        return self._samples[lo:]

    def sample_before(self, ts_ns: int) -> StoredSample | None:
        """Return the last sample with ts_ns < given ts."""
        if not self._samples:
            return None
        idx = bisect.bisect_left(self._samples, ts_ns, key=lambda s: s.ts_ns)
        if idx == 0:
            return None
        return self._samples[idx - 1]

    def last_at_or_before(self, ts_ns: int) -> StoredSample | None:
        """Return the last sample with ts_ns <= given ts."""
        if not self._samples:
            return None
        idx = bisect.bisect_right(self._samples, ts_ns, key=lambda s: s.ts_ns)
        if idx == 0:
            return None
        return self._samples[idx - 1]

    def samples_since(self, recv_after_ns: int) -> list[StoredSample]:
        """Every live sample received after ``recv_after_ns``, oldest first.

        Scans back from the newest sample and stops at the first one received at
        or before the argument -- archive-seeded samples carry 0, so the scan is
        O(new samples) and never walks the seeded history.
        """
        out: list[StoredSample] = []
        for s in reversed(self._samples):
            if s.recv_ns <= recv_after_ns:
                break
            out.append(s)
        out.reverse()
        return out

    # --- loaded history ------------------------------------------------------ #

    @property
    def loaded(self) -> LoadedPeriod | None:
        """The period loaded from the archive, less what retention has trimmed since."""
        return self._loaded

    def set_loaded(self, loaded: LoadedPeriod) -> None:
        self._loaded = loaded
        if len(self._samples) >= self._max_points:
            self._clip_loaded()

    def forget_loaded(self) -> None:
        """Drop the archive samples of the loaded period."""
        if self._loaded is not None:
            end = bisect.bisect_right(self._samples, self._loaded.to_ns, key=lambda s: s.ts_ns)
            del self._samples[: min(end, self._first_live())]
            self._loaded = None

    def missing_history(self, t0_ns: int, t1_ns: int, *, to_present: bool, capacity: int | None = None) -> list[Period]:
        """The parts of ``[t0_ns, t1_ns]`` the archive has to answer because this ring cannot, oldest first.

        ``to_present`` says that the period ends now: its end is then the live
        feed's, once a read has reached the present. With ``capacity`` nothing is
        missing once the ring keeps that many samples up to now, because it could
        not keep older ones.
        """
        live = self._first_live()
        end = min(t1_ns, self._samples[live].ts_ns - 1) if live < len(self._samples) else t1_ns
        if t0_ns > end:
            return []
        loaded = self._loaded
        joined = to_present and loaded is not None and loaded.joins_live
        if capacity is not None:
            oldest = bisect.bisect_left(self._samples, loaded.from_ns, key=lambda s: s.ts_ns) if joined else live
            if len(self._samples) - oldest >= capacity:
                return []
        if loaded is None:
            return [(t0_ns, end)]
        parts: list[Period] = []
        if t0_ns < loaded.from_ns:
            parts.append((t0_ns, min(end, loaded.from_ns - 1)))
        if not joined and loaded.to_ns < end:
            parts.append((max(t0_ns, loaded.to_ns + 1), end))
        return parts

    def _first_live(self) -> int:
        """Index of the first live sample; the number of samples when there is none."""
        return bisect.bisect_left(self._samples, True, key=lambda s: s.source == "live")

    def _clip_loaded(self) -> None:
        """Shorten the loaded period to the samples retention left."""
        if self._loaded is None:
            return
        oldest = self._samples[0]
        if oldest.source == "live":
            self._loaded = None
        elif oldest.ts_ns > self._loaded.from_ns:
            to_ns = max(self._loaded.to_ns, oldest.ts_ns - 1)
            self._loaded = self._loaded._replace(from_ns=oldest.ts_ns, to_ns=to_ns)

    # --- outages (receive clock) ------------------------------------------ #

    @property
    def outages(self) -> list[Outage]:
        """Closed intervals ``(start_ns, end_ns)`` plus the open one as ``(start_ns, None)``."""
        intervals: list[Outage] = list(self._outages)
        if self._open_outage_since_ns is not None:
            intervals.append((self._open_outage_since_ns, None))
        return intervals

    @property
    def outage_open(self) -> bool:
        """True while an outage is open (the PV's connection is down now)."""
        return self._open_outage_since_ns is not None

    def open_outage(self, now_ns: int) -> None:
        if self._open_outage_since_ns is None:
            self._open_outage_since_ns = now_ns

    def close_outage(self, now_ns: int) -> None:
        if self._open_outage_since_ns is not None:
            self._outages.append((self._open_outage_since_ns, max(now_ns, self._open_outage_since_ns)))
            self._open_outage_since_ns = None
            self._prune_outages()

    def in_outage(self, ts_ns: int) -> bool:
        if self._open_outage_since_ns is not None and ts_ns >= self._open_outage_since_ns:
            return True
        return any(start <= ts_ns <= end for start, end in self._outages)

    # --- capacity ----------------------------------------------------------- #

    def clear(self) -> None:
        self._samples.clear()
        self._loaded = None
        self.history_id = object()

    def update_ceilings(self, *, max_points: int | None = None) -> None:
        if max_points is not None:
            self._max_points = max_points

    def ensure_capacity(self, max_points: int) -> None:
        """Grow-only: never lowers an existing ceiling."""
        if max_points > self._max_points:
            self._max_points = max_points

    def shrink_to(self, max_points: int) -> int:
        """Lower the ceiling, trim to the newest ``max_points`` and forget the provisioned history.

        Returns the number of samples trimmed. Used only under memory pressure.
        """
        before = len(self._samples)
        self._max_points = max_points
        self._enforce_retention()
        self.provisioned = False
        self._loaded = None
        self.history_id = object()
        return before - len(self._samples)

    def _enforce_retention(self) -> None:
        if len(self._samples) > self._max_points:
            excess = len(self._samples) - self._max_points
            del self._samples[:excess]
            self._clip_loaded()
        if self._outages:
            self._prune_outages()

    def _prune_outages(self) -> None:
        """Drop closed outages older than the ring's samples, and keep at most `MAX_CLOSED_OUTAGES`.

        An outage that ended before the oldest stored live sample was received
        can mark nothing the ring still holds. Archive-seeded samples carry no
        receive time, so a ring whose oldest sample is seeded keeps its
        intervals until the count cap applies.
        """
        oldest_recv = self._samples[0].recv_ns if self._samples else 0
        if oldest_recv:
            keep = bisect.bisect_left(self._outages, oldest_recv, key=lambda o: o[1])
            if keep:
                del self._outages[:keep]
        if len(self._outages) > MAX_CLOSED_OUTAGES:
            del self._outages[: len(self._outages) - MAX_CLOSED_OUTAGES]
