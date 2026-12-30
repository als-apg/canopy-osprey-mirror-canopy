from __future__ import annotations

import sys
import bisect
from typing import Literal, NamedTuple

from canopy.core.errors import ErrorCode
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


#: 1991-01-01. EPICS counts time from 1990 on: a stamp from before 1991 is that of a
#: record nobody processed since its IOC started, or of a clock that was never set.
CLOCK_SET_FROM_NS = 662_688_000 * 1_000_000_000


def _between(samples: list[StoredSample], t0_ns: int, t1_ns: int) -> list[StoredSample]:
    lo = bisect.bisect_left(samples, t0_ns, key=lambda s: s.ts_ns)
    hi = bisect.bisect_right(samples, t1_ns, key=lambda s: s.ts_ns)
    return samples[lo:hi]


Outage = tuple[int, int | None]

Period = tuple[int, int]

#: Most closed outage intervals a ring keeps; older ones are dropped first.
MAX_CLOSED_OUTAGES = 256

#: Most gaps in the live feed a ring keeps; the two oldest become one.
MAX_GAPS = 256

#: How long the archive may take to have a sample. A period that ends closer to
#: now than this reaches the present: the newest samples come from the live feed.
ARCHIVE_LAG_NS = 60 * 1_000_000_000


class LoadedPeriod(NamedTuple):
    """The period for which a ring holds every sample the archive has, both ends inclusive.

    ``to_ns`` leaves out what the archive may not have received yet when it was
    read. ``joins_live`` is True when the read reached the present: the ring's
    live feed has the newer samples. ``present_ns`` is when a read last reached
    the present; None when only periods in the past were read.
    """

    from_ns: int
    to_ns: int
    joins_live: bool
    present_ns: int | None


class Gap(NamedTuple):
    """A stretch between two live samples that the live feed did not deliver, both ends inclusive.

    The archive was read from ``read_from_ns`` to the end (not at all when that is
    past ``to_ns``). After ``sure_to_ns`` it may have received more samples since.
    """

    from_ns: int
    to_ns: int
    read_from_ns: int
    sure_to_ns: int

    @classmethod
    def unread(cls, from_ns: int, to_ns: int) -> Gap:
        return cls(from_ns, to_ns, read_from_ns=to_ns + 1, sure_to_ns=to_ns)

    @property
    def held(self) -> bool:
        return self.read_from_ns == self.from_ns and self.sure_to_ns == self.to_ns

    def missing(self, *, to_present: bool) -> list[Period]:
        """The parts to read. A formula that follows now asks for each part once, whatever arrives late."""
        parts: list[Period] = []
        if self.from_ns < self.read_from_ns:
            parts.append((self.from_ns, self.read_from_ns - 1))
        if not to_present and self.sure_to_ns < self.to_ns:
            parts.append((max(self.sure_to_ns + 1, self.read_from_ns), self.to_ns))
        return parts


class Deferral(NamedTuple):
    """Why, and until when, the archive is not asked for a PV again.

    ``no_room``: the ring was cut, and a live request gets what it keeps.
    ``evicted``: the ring was dropped. A new one has none of its history, so a
    live request is an error.
    """

    until_ns: int
    reason: Literal["failed", "refused", "not_archived", "no_room", "evicted"]
    detail: str = ""
    #: Of a refused read: the status and code of the refusal, and how long the period was.
    refusal: tuple[int, ErrorCode] | None = None
    span_ns: int = 0


class PerPVRing:
    """Bounded, time-ordered, append-only ring for one PV.

    Backed by a sorted list with bisect for O(log N) lookups.
    FIFO eviction enforced on every mutation when ceilings are exceeded.

    Archive samples always precede the live ones. From its first live sample on
    the ring is complete, except for its gaps: while the PV's connection was down
    the live feed delivered nothing. What the archive has for a gap is kept beside
    the samples. Only reads of a period (``slice``, ``sample_before``) see it: the
    other reads are about what arrived live. It counts towards every limit.

    A live sample whose clock was not set is stored at the time it was received: its
    value may be new, and it says nothing about the time before.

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
        self.deferral: Deferral | None = None
        self._loaded: LoadedPeriod | None = None
        self.history_id: object = object()
        self._gaps: list[Gap] = []
        self._gap_samples: list[StoredSample] = []
        # Start of the gap that is still open: set when the connection is lost,
        # None again once a live sample shows where the feed goes on.
        self._gap_from_ns: int | None = None
        self._gaps_read_at_ns: int = 0
        # How far back the samples, and those for gaps, still reach when retention
        # trimmed some since `expect_history`: `mark_read` claims nothing older.
        self._trimmed_to_ns: int | None = None
        self._gaps_trimmed_to_ns: int | None = None
        # The time of the first of the newest samples whose clock was not set.
        self._no_clock_from_ns: int | None = None
        # How often a real time stamp has taken the place of such samples.
        self.replaced_no_clock: int = 0
        self._outages: list[tuple[int, int]] = []
        self._open_outage_since_ns: int | None = None

    @property
    def max_points(self) -> int:
        return self._max_points

    @property
    def count(self) -> int:
        return len(self._samples) + len(self._gap_samples)

    @property
    def byte_estimate(self) -> int:
        return self.count * BYTES_PER_SAMPLE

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
        if sample.ts_ns < CLOCK_SET_FROM_NS <= sample.recv_ns:
            # The newest one may be stamped by a clock that is ahead: this one is newer all the same.
            newest_ns = self._samples[-1].ts_ns if self._samples else 0
            sample = sample._replace(ts_ns=max(sample.recv_ns, newest_ns + 1))
            if self._no_clock_from_ns is None:
                self._no_clock_from_ns = sample.ts_ns
        elif self._no_clock_from_ns is not None:
            self._replace_without_clock(sample.ts_ns)
        if self._samples and sample.ts_ns <= self._samples[-1].ts_ns:
            self._dropped_out_of_order += 1
            if sample.after_connect:
                self._gap_from_ns = None  # the connection is back and has nothing newer
            return False
        self._close_gap(sample)
        self._samples.append(sample)
        self._last_access_ns = now_ns
        self._enforce_retention()
        return True

    def _replace_without_clock(self, ts_ns: int) -> None:
        """Make way for a sample stamped ``ts_ns`` when the newest samples had no clock.

        The clock is set now. When it is behind Vole's, the stamp can be older than
        the time those samples were received at, but they came before it.
        """
        assert self._no_clock_from_ns is not None
        idx = bisect.bisect_left(self._samples, max(ts_ns, self._no_clock_from_ns), key=lambda s: s.ts_ns)
        if idx and self._samples[idx - 1].ts_ns >= ts_ns:
            return  # older than a sample that had a clock
        self._no_clock_from_ns = None
        if idx == len(self._samples):
            return
        del self._samples[idx:]
        self.replaced_no_clock += 1
        while self._gaps and self._gaps[-1].to_ns >= ts_ns:
            gap = self._gaps.pop()
            if gap.from_ns < ts_ns:
                read_from_ns, sure_to_ns = min(gap.read_from_ns, ts_ns), min(gap.sure_to_ns, ts_ns - 1)
                self._gaps.append(Gap(gap.from_ns, ts_ns - 1, read_from_ns, sure_to_ns))
        del self._gap_samples[bisect.bisect_left(self._gap_samples, ts_ns, key=lambda s: s.ts_ns) :]

    def seed(self, samples: list[StoredSample], now_ns: int) -> int:
        """Bulk insert sorted archive samples. Returns count actually stored.

        Samples whose ts_ns overlaps existing live data are discarded (live wins),
        except those in a gap of the live feed.
        """
        if not samples:
            return 0

        earliest_live_ts = None
        for s in self._samples:
            if s.source == "live":
                earliest_live_ts = s.ts_ns
                break

        to_insert: list[StoredSample] = []
        in_gaps: list[StoredSample] = []
        for s in samples:
            if earliest_live_ts is None or s.ts_ns < earliest_live_ts:
                to_insert.append(s)
            elif self._in_gap(s.ts_ns):
                in_gaps.append(s)

        if in_gaps:
            by_time = {s.ts_ns: s for s in (*self._gap_samples, *in_gaps)}
            for s in self.slice_from(in_gaps[0].ts_ns):
                by_time.pop(s.ts_ns, None)
            self._gap_samples = [by_time[ts] for ts in sorted(by_time)]

        if not to_insert:
            self._last_access_ns = now_ns
            self._enforce_retention()
            return len(in_gaps)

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
        return len(to_insert) + len(in_gaps)

    def slice(self, t0_ns: int, t1_ns: int) -> list[StoredSample]:
        """Return samples in [t0_ns, t1_ns] inclusive, with what the archive has for gaps."""
        samples = _between(self._samples, t0_ns, t1_ns)
        in_gaps = _between(self._gap_samples, t0_ns, t1_ns)
        if not in_gaps:
            return samples
        by_time = {s.ts_ns: s for s in (*in_gaps, *samples)}
        return [by_time[ts] for ts in sorted(by_time)]

    def slice_from(self, ts_from_ns: int) -> list[StoredSample]:
        """One O(k) copy of the samples with ``ts_ns >= ts_from_ns``."""
        if not self._samples:
            return []
        lo = bisect.bisect_left(self._samples, ts_from_ns, key=lambda s: s.ts_ns)
        return self._samples[lo:]

    def sample_before(self, ts_ns: int) -> StoredSample | None:
        """Return the last sample with ts_ns < given ts, with what the archive has for gaps."""
        before = self.last_at_or_before(ts_ns - 1)
        idx = bisect.bisect_left(self._gap_samples, ts_ns, key=lambda s: s.ts_ns)
        if idx and (before is None or self._gap_samples[idx - 1].ts_ns > before.ts_ns):
            return self._gap_samples[idx - 1]
        return before

    def value_before(self, ts_ns: int) -> StoredSample | None:
        """The sample whose value holds at ``ts_ns``; None when that is not known.

        In a gap that was not read, the last live value is known until the
        connection was lost, and nothing after that.
        """
        before = self.sample_before(ts_ns)
        if before is None:
            return None
        unread = [(g.from_ns, g.to_ns) for g in self._gaps if g.read_from_ns > max(g.from_ns, before.ts_ns + 1)]
        if self._gap_from_ns is not None:
            unread.append((self._gap_from_ns, sys.maxsize))
        if not unread or unread[0][0] >= ts_ns:
            return before
        lost_ns = [start for start, _ in self.outages if before.recv_ns <= start <= unread[0][1]]
        return before if before.source == "live" and lost_ns and ts_ns <= lost_ns[0] else None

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

    def expect_history(self) -> None:
        """The archive is read now and stored next. `mark_read` then claims nothing trimmed from now on."""
        self._trimmed_to_ns = self._gaps_trimmed_to_ns = None

    def not_trimmed(self, parts: list[Period]) -> list[Period]:
        """What of ``parts`` is not older than the samples retention left since `expect_history`."""
        since_ns = self._trimmed_to_ns
        if since_ns is None:
            return parts
        return [(max(from_ns, since_ns), to_ns) for from_ns, to_ns in parts if to_ns >= since_ns]

    def forget_apart(self, parts: list[Period]) -> None:
        """Drop the archive samples of the loaded period when ``parts``, about to be stored, do not touch it.

        One ring holds one period: a hole between two would read as a value that
        never changed.
        """
        if self._loaded is not None and parts[0][0] > self._loaded.to_ns + 1:
            first_live = self._first_live()
            if first_live < len(self._samples) and parts[0][0] >= self._samples[first_live].ts_ns:
                return  # only gaps are read
            end = bisect.bisect_right(self._samples, self._loaded.to_ns, key=lambda s: s.ts_ns)
            del self._samples[: min(end, first_live)]
            self._loaded = None

    def missing_history(self, t0_ns: int, t1_ns: int, *, now_ns: int, capacity: int | None = None) -> list[Period]:
        """The parts of ``[t0_ns, t1_ns]`` the archive has to answer because this ring cannot, oldest first.

        A period that ends less than ``ARCHIVE_LAG_NS`` before ``now_ns`` reaches
        the present. Its end is then the live feed's, once a read has reached the
        present. ``capacity`` is given for a formula that is evaluated on every
        update: a part is left out when the ring keeps that many newer samples,
        because it could not keep the part, and new gaps are read at most once per
        ``ARCHIVE_LAG_NS``, however often the connection is lost.
        """
        to_present = t1_ns >= now_ns - ARCHIVE_LAG_NS
        first_live = self._first_live()
        fed = first_live < len(self._samples)
        end = min(t1_ns, self._samples[first_live].ts_ns - 1) if fed else t1_ns
        loaded = self._loaded
        joined = to_present and loaded is not None and loaded.joins_live
        parts: list[Period] = []
        if loaded is None:
            parts.append((t0_ns, end))
        else:
            parts.append((t0_ns, min(end, loaded.from_ns - 1)))
            # The time between a load up to the present and a feed that began after it is read a minute after the
            # load. A formula that follows now waits for that: the archive may not have all of it yet, and it asks
            # once only. After a load of a past period nothing up to the present was read, so it does not wait.
            loaded_now = loaded.present_ns is not None and now_ns < loaded.present_ns + ARCHIVE_LAG_NS
            too_soon = capacity is not None and fed and loaded_now
            if not joined and not too_soon:
                parts.append((max(t0_ns, loaded.to_ns + 1), end))
        rested = capacity is None or now_ns - self._gaps_read_at_ns >= ARCHIVE_LAG_NS
        parts += self._missing_in_gaps(t0_ns, t1_ns, to_present=to_present, newest_too=rested)
        if self._gap_from_ns is not None and (fed or joined):
            # What the archive may not have yet is not worth a read, so a formula that
            # follows now reads once a minute while the connection stays down.
            if not to_present or now_ns - self._gap_from_ns >= 2 * ARCHIVE_LAG_NS:
                parts.append((max(t0_ns, self._gap_from_ns), t1_ns))
        parts = [(from_ns, to_ns) for from_ns, to_ns in parts if from_ns <= to_ns]
        if capacity is None:
            return parts
        kept: list[Period] = []
        for from_ns, to_ns in parts:
            in_gap = fed and from_ns >= self._samples[first_live].ts_ns
            room = capacity - in_gap  # a gap has a live sample before it, which takes a place as well
            if self._count_after(to_ns) < room:
                kept.append((from_ns, to_ns))
        return kept

    def mark_read(self, parts: list[Period], *, now_ns: int, to_present: bool) -> None:
        """Record that the archive's samples of ``parts``, read at ``now_ns``, are stored."""
        sure_to_ns = now_ns - ARCHIVE_LAG_NS
        first_live = self._first_live()
        live_ts = self._samples[first_live].ts_ns if first_live < len(self._samples) else None
        self.provisioned = True
        for from_ns, to_ns in parts:
            if live_ts is None or from_ns < live_ts:
                loaded_from_ns = from_ns if self._trimmed_to_ns is None else max(from_ns, self._trimmed_to_ns)
                end = to_ns if live_ts is None else min(to_ns, live_ts - 1)
                if loaded_from_ns <= end:  # else retention trimmed all of it straight back out
                    # The part has to reach the live samples, but for the little a feed needs to begin.
                    reached = to_ns >= sure_to_ns if live_ts is None else live_ts <= to_ns + ARCHIVE_LAG_NS
                    joins_live = to_present and reached
                    present_ns = now_ns if to_ns >= sure_to_ns else None
                    self._mark_loaded(
                        loaded_from_ns, min(end, sure_to_ns), joins_live=joins_live, present_ns=present_ns
                    )
            # A part read for a gap begins at the archive's last sample before it: that can be before the live ones.
            if live_ts is not None and to_ns > live_ts:
                if self._gaps_trimmed_to_ns is not None:
                    from_ns = max(from_ns, self._gaps_trimmed_to_ns)
                self._mark_gaps(from_ns, to_ns, sure_to_ns)
                self._gaps_read_at_ns = now_ns
        if live_ts is None and self._loaded is not None and (self.outage_open or self._gap_from_ns is not None):
            self._gap_from_ns = self._loaded.to_ns + 1

    def _mark_loaded(self, from_ns: int, to_ns: int, *, joins_live: bool, present_ns: int | None) -> None:
        to_ns = max(to_ns, from_ns - 1)
        if self._loaded is not None:
            from_ns = min(from_ns, self._loaded.from_ns)
            to_ns = max(to_ns, self._loaded.to_ns)
            joins_live = joins_live or self._loaded.joins_live
            present_ns = present_ns or self._loaded.present_ns
        self._loaded = LoadedPeriod(from_ns, to_ns, joins_live, present_ns)

    def _mark_gaps(self, from_ns: int, to_ns: int, sure_to_ns: int) -> None:
        for i, gap in enumerate(self._gaps):
            if from_ns <= gap.to_ns and to_ns >= max(gap.from_ns, gap.read_from_ns - 1):
                self._gaps[i] = gap._replace(
                    read_from_ns=min(gap.read_from_ns, max(from_ns, gap.from_ns)),
                    sure_to_ns=min(gap.sure_to_ns, max(sure_to_ns, gap.from_ns - 1)),
                )
        end = min(to_ns, sure_to_ns)
        if self._gap_from_ns is not None and end >= self._gap_from_ns:
            # The open gap goes on after what the archive is sure to have.
            read_from_ns = min(max(from_ns, self._gap_from_ns), end + 1)
            self._add_gap(Gap(self._gap_from_ns, end, read_from_ns, end))
            self._gap_from_ns = end + 1

    def _close_gap(self, sample: StoredSample) -> None:
        """Before ``sample`` is stored: note what the live feed did not deliver before it."""
        from_ns, self._gap_from_ns = self._gap_from_ns, None
        if not self._samples or self._samples[-1].source != "live":
            loaded = self._loaded
            # A feed that begins after the archive was read did not deliver what is between the two.
            late = loaded is not None and sample.after_connect and sample.ts_ns > loaded.to_ns + ARCHIVE_LAG_NS
            if loaded is not None and (from_ns is not None or late):
                self._loaded = loaded._replace(joins_live=False)
            return
        if from_ns is None and sample.after_connect:
            from_ns = self._samples[-1].ts_ns + 1
        if from_ns is not None and from_ns < sample.ts_ns:
            self._add_gap(Gap.unread(from_ns, sample.ts_ns - 1))

    def _add_gap(self, gap: Gap) -> None:
        last = self._gaps[-1] if self._gaps else None
        if last is not None and last.held and last.to_ns + 1 == gap.from_ns == gap.read_from_ns:
            self._gaps[-1] = Gap(last.from_ns, gap.to_ns, last.from_ns, gap.sure_to_ns)
            return
        self._gaps.append(gap)
        if len(self._gaps) > MAX_GAPS:
            first, second = self._gaps[:2]
            both = Gap.unread(first.from_ns, second.to_ns)
            if first.held and second.held:
                both = Gap(first.from_ns, second.to_ns, first.from_ns, second.to_ns)
            self._gaps[:2] = [both]

    def _in_gap(self, ts_ns: int) -> bool:
        if self._gap_from_ns is not None and ts_ns >= self._gap_from_ns:
            return True
        idx = bisect.bisect_right(self._gaps, ts_ns, key=lambda g: g.from_ns)
        return idx > 0 and ts_ns <= self._gaps[idx - 1].to_ns

    def _missing_in_gaps(self, t0_ns: int, t1_ns: int, *, to_present: bool, newest_too: bool) -> list[Period]:
        """The parts of closed gaps to read. Those close to each other are read as one.

        Without ``newest_too`` the gaps since gaps were last read are left out.
        """
        parts: list[Period] = []
        for gap in self._gaps:
            if not newest_too and gap.to_ns >= self._gaps_read_at_ns:
                break
            for from_ns, to_ns in gap.missing(to_present=to_present):
                from_ns, to_ns = max(t0_ns, from_ns), min(t1_ns, to_ns)
                if from_ns > to_ns:
                    continue
                if parts and from_ns - parts[-1][1] <= ARCHIVE_LAG_NS:
                    parts[-1] = (parts[-1][0], to_ns)
                else:
                    parts.append((from_ns, to_ns))
        return parts

    def _count_after(self, ts_ns: int) -> int:
        return sum(
            len(samples) - bisect.bisect_right(samples, ts_ns, key=lambda s: s.ts_ns)
            for samples in (self._samples, self._gap_samples)
        )

    def _first_live(self) -> int:
        """Index of the first live sample; the number of samples when there is none."""
        return bisect.bisect_left(self._samples, True, key=lambda s: s.source == "live")

    def _clip_loaded(self) -> None:
        """Shorten the loaded period to the samples retention left."""
        oldest = self._samples[0]
        self._trimmed_to_ns = oldest.ts_ns
        if self._loaded is None:
            return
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
            if self._gap_from_ns is None:
                # On the sample clock: nothing after the last sample is known to be complete.
                if self._samples and self._samples[-1].source == "live":
                    self._gap_from_ns = self._samples[-1].ts_ns + 1
                elif self._loaded is not None:
                    self._gap_from_ns = self._loaded.to_ns + 1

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
        self._forget_gap_samples()
        self._gaps.clear()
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
        before = self.count
        self._max_points = max_points
        self._forget_gap_samples()
        self._enforce_retention()
        self.provisioned = False
        self._loaded = None
        self.history_id = object()
        return before - self.count

    def _forget_gap_samples(self) -> None:
        self._gap_samples.clear()
        self._unread_before(sys.maxsize)
        self._gaps_read_at_ns = 0

    def _enforce_retention(self) -> None:
        trimmed = False
        while (excess := self.count - self._max_points) > 0 and self.count > 1:
            # Oldest first: up to the first gap only the samples before it are.
            older = len(self._samples)
            if self._gap_samples:
                older = bisect.bisect_left(self._samples, self._gap_samples[0].ts_ns, key=lambda s: s.ts_ns)
            # The newest sample stays in any case: it is the PV's latest value.
            older = min(excess, older, len(self._samples) - 1)
            del self._samples[:older]
            self._drop_passed_gaps()
            if not older:
                del self._gap_samples[:excess]
                self._unread_before(self._gap_samples[0].ts_ns if self._gap_samples else sys.maxsize)
            trimmed = True
        if trimmed:
            self._clip_loaded()
        if self._outages:
            self._prune_outages()

    def _drop_passed_gaps(self) -> None:
        """Drop the gaps no live sample is left before: the ring no longer reaches back to them."""
        first_live = self._first_live()
        if first_live == len(self._samples):
            self._gaps.clear()
            self._gap_samples.clear()
            return
        ts_ns = self._samples[first_live].ts_ns
        self._gaps = [
            gap
            if gap.from_ns > ts_ns
            else gap._replace(from_ns=ts_ns + 1, read_from_ns=max(gap.read_from_ns, ts_ns + 1))
            for gap in self._gaps
            if gap.to_ns > ts_ns
        ]
        del self._gap_samples[: bisect.bisect_left(self._gap_samples, ts_ns, key=lambda s: s.ts_ns)]

    def _unread_before(self, ts_ns: int) -> None:
        """The samples gaps had before ``ts_ns`` are gone: those parts are no longer held."""
        self._gaps_trimmed_to_ns = ts_ns
        for i, gap in enumerate(self._gaps):
            if gap.to_ns < ts_ns:
                self._gaps[i] = Gap.unread(gap.from_ns, gap.to_ns)
            elif gap.read_from_ns < ts_ns:
                self._gaps[i] = gap._replace(read_from_ns=ts_ns)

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
