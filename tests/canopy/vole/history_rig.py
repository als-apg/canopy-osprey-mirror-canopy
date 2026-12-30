"""A Vole buffer with its live feed and an archive of known content, for tests of history reads.

The archive holds one sample every ten seconds, so a complete answer is known
exactly, and it logs every period read. The live side goes through Vole's ingest,
as the broker's frames do.
"""

from __future__ import annotations

import asyncio

from canopy.core.clock import FakeClock
from canopy.vole.config import VoleConfig
from canopy.vole.adapter import VoleDataSource
from canopy.contracts.sample import Sample, AlarmSeverity
from canopy.vole.buffer.store import PVStore
from canopy.mole.adapters.base import ArchiverUnavailable
from canopy.vole.services.notifier import ChangeNotifier
from canopy.vole.services.hare_ingest import HareIngestService
from canopy.vole.services.buffer_service import BufferService
from canopy.vole.services.eviction_service import EvictionService
from canopy.vole.services.alignment_service import AlignmentService

S = 1_000_000_000
MIN = 60 * S
HOUR = 60 * MIN
NOW = 490_000 * HOUR  # November 2025
STEP = 10 * S
BOOT = 631_152_000 * S  # 1990: the time stamp of a record nobody processed since its IOC started


def value_at(ts_ns: int) -> float:
    return float(ts_ns // STEP)


def expected(t0_ns: int, t1_ns: int) -> list[int]:
    return list(range(-(-t0_ns // STEP) * STEP, t1_ns + 1, STEP))


class Archive:
    """One sample every ``STEP`` up to the clock minus ``lag_ns``, and a log of the periods read."""

    def __init__(self, clock: FakeClock, lag_ns: int = 0) -> None:
        self.clock = clock
        self.lag_ns = lag_ns
        self.reads: list[tuple[str, int, int]] = []
        self.fails = False
        self.starts_ns = NOW - 100 * HOUR
        #: The channels that have a sample only at these times.
        self.changes: dict[str, list[int]] = {}

    async def fetch_window(self, pv, t0_ns, t1_ns, *, max_points=None, include_last_before=False):
        self.reads.append((pv, t0_ns, t1_ns))
        await asyncio.sleep(0)
        if self.fails:
            raise ArchiverUnavailable("archiver down")
        stop = min(t1_ns, self.clock.now_ns() - self.lag_ns)
        if pv in self.changes:
            times = [ts for ts in self.changes[pv] if ts <= stop]
            earlier = [ts for ts in times if ts < t0_ns]
            times = [ts for ts in times if ts >= t0_ns]
        else:
            times = expected(max(t0_ns, self.starts_ns), stop)
            last = (t0_ns - 1) // STEP * STEP
            earlier = [last] if last >= self.starts_ns else []
        if include_last_before:
            times = earlier[-1:] + times
        return [Sample(ts_ns=ts, value=value_at(ts), severity=AlarmSeverity.NO_ALARM, source="archive") for ts in times]


class Rig:
    def __init__(self, *, max_points: int = 100_000, global_bytes_max: int = 1_000_000_000, lag_ns: int = 0) -> None:
        self.clock = FakeClock(start_ns=NOW)
        config = VoleConfig(max_points=max_points, global_bytes_max=global_bytes_max, settle_depth=10)
        store = PVStore(config)
        self.notifier = ChangeNotifier()
        eviction = EvictionService(store, config)
        self.buffer = BufferService(store, AlignmentService(), eviction, self.clock, config, notifier=self.notifier)
        self.ingest = HareIngestService(self.buffer, broker=None)
        self.archive = Archive(self.clock, lag_ns)
        self.subscribed: list[str] = []
        self.source = VoleDataSource(
            self.buffer,
            fetch_window=self.archive.fetch_window,
            subscribe_live=self._subscribe,
            clock=self.clock,
        )

    async def _subscribe(self, pvs: list[str]) -> None:
        self.subscribed.extend(pvs)

    async def live(self, *pvs: str, seconds: int = 10) -> None:
        """Let ``seconds`` pass, with one live sample of each channel (``P``) every ``STEP``."""
        for _ in range(seconds * S // STEP):
            self.clock.advance(STEP)
            for pv in pvs or ("P",):
                await self.send(pv, self.clock.now_ns())

    async def send(self, pv: str, ts_ns: int, *, frame: str = "diff", value: float | None = None) -> None:
        """One live value of ``pv``: a change, or what a reconnect reports as its present value."""
        value = {
            "value": value_at(ts_ns) if value is None else value,
            "tsNs": ts_ns,
            "severity": "NO_ALARM",
            "connected": True,
        }
        await self.ingest._handle_frame({pv: value}, frame)

    async def disconnect(self, *pvs: str) -> None:
        await self.ingest._handle_frame({pv: {"connected": False} for pv in pvs or ("P",)})

    async def change(self, pv: str) -> int:
        """A channel that rarely changes gets a new value now: archived and sent."""
        ts = self.clock.now_ns()
        self.archive.changes[pv].append(ts)
        await self.send(pv, ts)
        return ts

    async def read(self, t0_ns: int, t1_ns: int, pv: str = "P", *, live: bool = False) -> list[int]:
        window = await self.source.read_aligned([pv], t0_ns, t1_ns, align="last", index="union", live=live)
        ts = window.ts_ns.tolist()
        assert window.arrays[pv].tolist() == [value_at(t) for t in ts]
        return ts

    def reads(self) -> int:
        """How many periods were read from the archive since the last call."""
        count = len(self.archive.reads)
        self.archive.reads.clear()
        return count

    async def read_to_now(self, t0_ns: int, pv: str = "P") -> list[int]:
        """What a live formula asks on every update."""
        return await self.read(t0_ns, self.clock.now_ns(), pv, live=True)
