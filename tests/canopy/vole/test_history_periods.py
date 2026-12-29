"""Every history read answers for its whole period, whatever period the ring was loaded for before.

The archive holds one sample every ten seconds, so a complete answer is known
exactly. Each test also counts the archive reads: a period in the past is read
for that request only, and a live formula does not read again on every update.
"""

from __future__ import annotations

import random
import asyncio

import pytest

from canopy.core.clock import FakeClock
from canopy.vole.config import VoleConfig
from canopy.vole.errors import PVNotBuffered
from canopy.vole.adapter import VoleDataSource
from canopy.core.decimation import uniform_time_decimate
from canopy.contracts.sample import Sample, AlarmSeverity
from canopy.vole.buffer.ring import BYTES_PER_SAMPLE
from canopy.contracts.formula import FormulaSpec
from canopy.vole.buffer.store import PVStore
from canopy.formula_engine.config import FormulaEngineConfig
from canopy.vole.services.buffer_service import BufferService
from canopy.formula_engine.services.parser import Parser
from canopy.vole.services.eviction_service import EvictionService
from canopy.vole.services.alignment_service import AlignmentService
from canopy.formula_engine.services.formula_service import FormulaService

S = 1_000_000_000
MIN = 60 * S
HOUR = 60 * MIN
NOW = 100 * HOUR
STEP = 10 * S


def _value(ts_ns: int) -> float:
    return float(ts_ns // STEP)


def _expected(t0_ns: int, t1_ns: int) -> list[int]:
    return list(range(-(-t0_ns // STEP) * STEP, t1_ns + 1, STEP))


class _Archive:
    """One sample every ``STEP`` up to the clock minus ``lag_ns``, and a log of the periods read."""

    def __init__(self, clock: FakeClock, lag_ns: int = 0) -> None:
        self.clock = clock
        self.lag_ns = lag_ns
        self.reads: list[tuple[str, int, int]] = []
        self.fails = False
        self.starts_ns = 0

    async def fetch_window(self, pv, t0_ns, t1_ns, *, max_points=None):
        self.reads.append((pv, t0_ns, t1_ns))
        await asyncio.sleep(0)
        if self.fails:
            raise RuntimeError("archiver down")
        stop = min(t1_ns, self.clock.now_ns() - self.lag_ns)
        return [
            Sample(ts_ns=ts, value=_value(ts), severity=AlarmSeverity.NO_ALARM, source="archive")
            for ts in _expected(max(t0_ns, self.starts_ns), stop)
        ]


class _Rig:
    def __init__(self, *, max_points: int = 100_000, global_bytes_max: int = 1_000_000_000, lag_ns: int = 0) -> None:
        self.clock = FakeClock(start_ns=NOW)
        config = VoleConfig(max_points=max_points, global_bytes_max=global_bytes_max, settle_depth=10)
        store = PVStore(config)
        self.buffer = BufferService(store, AlignmentService(), EvictionService(store, config), self.clock, config)
        self.archive = _Archive(self.clock, lag_ns)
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
            ts = self.clock.now_ns()
            sample = Sample(ts_ns=ts, value=_value(ts), severity=AlarmSeverity.NO_ALARM, source="live")
            for pv in pvs or ("P",):
                await self.buffer.append(pv, sample, recv_ns=ts)

    async def read(self, t0_ns: int, t1_ns: int, pv: str = "P", *, live: bool = False) -> list[int]:
        window = await self.source.read_aligned([pv], t0_ns, t1_ns, align="last", index="union", live=live)
        ts = window.ts_ns.tolist()
        assert window.arrays[pv].tolist() == [_value(t) for t in ts]
        return ts

    async def read_to_now(self, t0_ns: int, pv: str = "P") -> list[int]:
        """What a live formula asks on every update."""
        return await self.read(t0_ns, self.clock.now_ns(), pv, live=True)


@pytest.fixture
def rig():
    return _Rig()


# A period in the past, as a fixed time range asks for it.
FIRST = (NOW - 5 * HOUR, NOW - 4 * HOUR)


class TestASecondPeriod:
    @pytest.mark.parametrize(
        "second",
        [
            pytest.param((NOW - 3 * HOUR, NOW - 2 * HOUR), id="later"),
            pytest.param((NOW - 8 * HOUR, NOW - 7 * HOUR), id="earlier"),
            pytest.param((NOW - 270 * MIN, NOW - 210 * MIN), id="overlaps the end"),
            pytest.param((NOW - 330 * MIN, NOW - 270 * MIN), id="overlaps the start"),
            pytest.param((NOW - 6 * HOUR, NOW - 3 * HOUR), id="wider on both sides"),
            pytest.param((NOW - 2 * HOUR, NOW), id="up to now"),
        ],
    )
    async def test_is_answered_whole(self, rig, second):
        assert await rig.read(*FIRST) == _expected(*FIRST)
        assert await rig.read(*second) == _expected(*second)
        assert await rig.read(*FIRST) == _expected(*FIRST)

    async def test_with_live_samples_between_the_two_requests(self, rig):
        await rig.read(*FIRST)
        await rig.live(seconds=600)
        second = (NOW - HOUR, NOW + 5 * MIN)  # ends between live samples
        assert await rig.read(*second) == _expected(*second)

    async def test_in_the_past_reads_only_what_the_ring_lacks_and_stores_nothing(self, rig):
        await rig.read(*FIRST)
        stored = rig.buffer.ring_count("P")
        rig.archive.reads.clear()

        await rig.read(NOW - 6 * HOUR, NOW - 3 * HOUR)
        assert rig.archive.reads == [
            ("P", NOW - 6 * HOUR, FIRST[0] - 1),
            ("P", FIRST[1] + 1, NOW - 3 * HOUR),
        ]
        assert rig.buffer.ring_count("P") == stored

    async def test_inside_the_first_reads_nothing(self, rig):
        await rig.read(*FIRST)
        rig.archive.reads.clear()
        inside = (FIRST[0] + 10 * MIN, FIRST[1] - 10 * MIN)
        assert await rig.read(*inside) == _expected(*inside)
        assert rig.archive.reads == []

    async def test_two_at_once(self, rig):
        await rig.read(*FIRST)
        later, earlier = (NOW - 3 * HOUR, NOW - 2 * HOUR), (NOW - 8 * HOUR, NOW - 7 * HOUR)
        answers = await asyncio.gather(rig.read(*later), rig.read(*earlier), rig.read_to_now(NOW - 6 * HOUR))
        assert answers == [_expected(*later), _expected(*earlier), _expected(NOW - 6 * HOUR, NOW)]

    async def test_two_first_requests_at_once(self, rig):
        later = (NOW - 3 * HOUR, NOW - 2 * HOUR)
        answers = await asyncio.gather(rig.read(*FIRST), rig.read(*later))
        assert answers == [_expected(*FIRST), _expected(*later)]

    async def test_of_a_formula_with_two_channels(self, rig):
        """Each channel is read for the part its own ring lacks."""
        second = (NOW - 270 * MIN, NOW - 210 * MIN)
        await rig.read(*FIRST, "A")
        await rig.read(*second, "B")
        service = FormulaService(rig.source, Parser(), FormulaEngineConfig())
        spec = FormulaSpec(kind="timeseries", expression="{a} + {b}", bindings={"a": "A", "b": "B"})
        for period in (FIRST, second):
            result = await service.evaluate(spec, t0_ns=period[0], t1_ns=period[1])
            assert result.timeseries.ts_ns == _expected(*period)
            assert result.timeseries.values == [2 * _value(ts) for ts in _expected(*period)]

    async def test_carries_no_value_over_a_period_nobody_read(self, rig):
        """The last sample of the first period is not the value just before a later one."""
        rig.archive.starts_ns = NOW - 5 * HOUR
        await rig.read(*FIRST)
        grid = await rig.source.read_aligned(
            ["P"], NOW - 3 * HOUR + S, NOW - 3 * HOUR + 11 * S, align="last", index="grid", grid_dt_ns=5 * S
        )
        first, *_, last = grid.arrays["P"].tolist()
        assert first != first  # no sample is known at or before it
        assert last == _value(NOW - 3 * HOUR + 10 * S)

    async def test_gets_what_the_archive_received_late(self):
        """The archive lags: the end of a read up to now is not taken for archived."""
        rig = _Rig(lag_ns=20 * S)
        await rig.read_to_now(NOW - HOUR)
        await rig.live(seconds=600)
        period = (NOW - 30 * MIN, NOW + MIN)
        assert await rig.read(*period) == _expected(*period)

    async def test_after_a_running_live_formula_was_widened(self):
        """The widening reads the earlier samples only; the seam to the live feed is still not known to be archived."""
        rig = _Rig(lag_ns=20 * S)
        await rig.read_to_now(NOW - HOUR)
        await rig.live(seconds=600)
        await rig.read_to_now(NOW - 3 * HOUR)
        period = (NOW - 30 * MIN, NOW + MIN)
        assert await rig.read(*period) == _expected(*period)

    async def test_after_a_widening_while_the_channel_sent_nothing(self, rig):
        await rig.read_to_now(NOW - HOUR)
        rig.clock.advance(HOUR)
        await rig.read_to_now(NOW - 3 * HOUR)
        period = (NOW + 10 * MIN, NOW + 40 * MIN)
        assert await rig.read(*period) == _expected(*period)

    async def test_waits_after_a_refused_read(self, rig):
        await rig.read(*FIRST)
        second = (NOW - 270 * MIN, NOW - 210 * MIN)
        rig.archive.fails = True
        rig.archive.reads.clear()
        for _ in range(5):
            assert await rig.read(*second) == _expected(second[0], FIRST[1])
        assert len(rig.archive.reads) == 1

        rig.archive.fails = False
        rig.clock.advance(61 * S)
        assert await rig.read(*second) == _expected(*second)

    async def test_after_a_latest_value_read(self, rig):
        """A scalar's one archived value is not a loaded history."""
        await rig.buffer.seed("P", [], max_points=1)  # what subscribe_latest creates
        assert (await rig.source.read_latest("P")).value == _value(NOW)
        assert rig.buffer.ring_count("P") == 1
        assert await rig.read(*FIRST) == _expected(*FIRST)


class TestRequestsAtTheSameTime:
    """A formula of several channels waits for each of them while other requests change the rings."""

    @pytest.mark.parametrize("order", [["A", "B"], ["B", "A"]])
    async def test_a_ring_replaced_during_another_channels_read(self, rig, order):
        """A live formula drops A's period in the past while the first request still reads B."""
        await rig.read(*FIRST, "A")
        reading, go_on = asyncio.Event(), asyncio.Event()
        fetch = rig.archive.fetch_window

        async def slow_b(pv, *args, **kwargs):
            if pv == "B":
                reading.set()
                await go_on.wait()
            return await fetch(pv, *args, **kwargs)

        rig.source._fetch_window = slow_b
        both = asyncio.create_task(rig.source.read_aligned(order, *FIRST, align="last", index="union"))
        await reading.wait()
        await rig.read_to_now(NOW - HOUR, "A")
        go_on.set()
        window = await both
        for pv in order:
            assert window.arrays[pv].tolist() == [_value(ts) for ts in _expected(*FIRST)]

    async def test_a_ring_dropped_during_a_first_read_is_not_said_to_hold_it(self, rig):
        """The ring that replaces it is loaded by the next request."""
        await rig.live(seconds=600)
        fetch = rig.archive.fetch_window

        async def fetch_then_drop(pv, *args, **kwargs):
            samples = await fetch(pv, *args, **kwargs)
            await rig.buffer.drop(pv)
            await rig.live(pv)
            return samples

        rig.source._fetch_window = fetch_then_drop
        await rig.read_to_now(NOW - HOUR)
        rig.source._fetch_window = fetch
        assert await rig.read_to_now(NOW - HOUR) == _expected(NOW - HOUR, rig.clock.now_ns())

    async def test_random_requests_are_all_whole(self):
        """Live formulas, widened ones and fixed periods on three channels, many at once, with live samples between."""
        rng = random.Random(7)
        rig = _Rig(lag_ns=20 * S)
        fetch = rig.archive.fetch_window

        async def slow(pv, *args, **kwargs):
            for _ in range(rng.randrange(4)):
                await asyncio.sleep(0)
            return await fetch(pv, *args, **kwargs)

        rig.source._fetch_window = slow
        names = ["A", "B", "C"]

        async def one():
            pvs = rng.sample(names, rng.randint(1, 3))
            now = rig.clock.now_ns()
            t0 = now - rng.randint(1, 600) * MIN
            # A period that ends less than the archive's lag ago has its newest samples from the live feed only.
            live = rng.random() < 0.4
            t1 = now if live else rng.randint(t0, max(t0, now - 2 * MIN))
            window = await rig.source.read_aligned(pvs, t0, t1, align="last", index="union", live=live)
            if live:
                return
            for pv in pvs:
                assert window.arrays[pv].tolist() == [_value(ts) for ts in _expected(t0, t1)], (pv, now - t0, now - t1)

        for _ in range(60):
            await asyncio.gather(*(one() for _ in range(rng.randint(1, 5))))
            await rig.live(*(pv for pv in names if rig.buffer.ring_count(pv)), seconds=rng.choice([10, 30, 300]))


class TestLiveUpdates:
    async def _updates(self, rig: _Rig, t0_ns: int) -> None:
        """Twenty updates of a live formula: each one whole, none of them an archive read."""
        rig.archive.reads.clear()
        for _ in range(20):
            await rig.live()
            assert await rig.read_to_now(t0_ns) == _expected(t0_ns, rig.clock.now_ns())
        assert rig.archive.reads == []

    async def test_read_the_archive_once(self, rig):
        assert await rig.read_to_now(NOW - HOUR) == _expected(NOW - HOUR, NOW)
        await self._updates(rig, NOW - HOUR)

    @pytest.mark.parametrize("hours", [2, 4.5, 6], ids=["after it", "from inside it", "from before it"])
    async def test_after_a_period_in_the_past(self, rig, hours):
        await rig.read(*FIRST)
        await rig.live(seconds=600)
        t0 = NOW - int(hours * HOUR)
        assert await rig.read_to_now(t0) == _expected(t0, rig.clock.now_ns())
        await self._updates(rig, t0)

    async def test_that_begin_earlier_than_a_running_one(self, rig):
        await rig.read_to_now(NOW - HOUR)
        await rig.live(seconds=600)
        rig.archive.reads.clear()
        assert await rig.read_to_now(NOW - 3 * HOUR) == _expected(NOW - 3 * HOUR, rig.clock.now_ns())
        assert rig.archive.reads == [("P", NOW - 3 * HOUR, NOW - HOUR - 1)]
        await self._updates(rig, NOW - 3 * HOUR)
        await self._updates(rig, NOW - HOUR)

    async def test_of_a_channel_that_sends_nothing(self, rig):
        await rig.read(*FIRST)
        t0 = NOW - HOUR
        await rig.read_to_now(t0)
        rig.archive.reads.clear()
        for _ in range(20):
            rig.clock.advance(STEP)
            await rig.read_to_now(t0)
        assert rig.archive.reads == []

    async def test_with_periods_in_the_past_between_them(self, rig):
        """A fixed time range on the same channel leaves the live formula's ring alone."""
        t0 = NOW - HOUR
        await rig.read_to_now(t0)
        for _ in range(5):
            await rig.live()
            assert await rig.read(*FIRST) == _expected(*FIRST)
            rig.archive.reads.clear()
            assert await rig.read_to_now(t0) == _expected(t0, rig.clock.now_ns())
            assert rig.archive.reads == []


class TestMemory:
    async def test_a_full_ring_answers_an_old_period_from_the_archive(self):
        rig = _Rig(max_points=100)
        await rig.read_to_now(NOW - 15 * MIN)  # 91 samples
        await rig.live(seconds=300)  # and 30 more: the oldest 21 are trimmed
        assert rig.buffer.ring_count("P") == 100
        period = (NOW - 14 * MIN, NOW - 5 * MIN)
        assert await rig.read(*period) == _expected(*period)
        assert rig.buffer.ring_count("P") == 100

    async def test_a_full_ring_answers_a_period_up_to_now_whole(self):
        """Asked for by a single request, again and again: the ring never cuts it."""
        rig = _Rig(max_points=100)
        t0 = NOW - HOUR
        for _ in range(3):
            assert await rig.read(t0, rig.clock.now_ns()) == _expected(t0, rig.clock.now_ns())
            assert rig.buffer.ring_count("P") == 100
            await rig.live()

    async def test_a_live_formula_on_a_full_ring_does_not_read_on_every_update(self):
        rig = _Rig(max_points=100)
        await rig.read_to_now(NOW - 15 * MIN)
        rig.archive.reads.clear()
        for _ in range(40):
            await rig.live()
            ts = await rig.read_to_now(NOW - 15 * MIN)
            assert ts == _expected(NOW - 15 * MIN, rig.clock.now_ns())[-100:]
        assert rig.archive.reads == []

    async def test_a_live_formula_that_begins_too_early_for_the_ring_reads_once(self):
        rig = _Rig(max_points=100)
        await rig.read_to_now(NOW - 5 * MIN)
        t0 = NOW - HOUR  # 361 samples
        await rig.read_to_now(t0)
        assert rig.buffer.ring_count("P") == 100
        rig.archive.reads.clear()
        for _ in range(20):
            await rig.live()
            assert len(await rig.read_to_now(t0)) == 100
        assert rig.archive.reads == []

    async def test_a_live_formula_on_a_ring_filled_by_a_period_in_the_past(self, monkeypatch):
        """Mole thins to ``max_points``, so one long period fills the ring; a live sample lands during each read."""
        rig = _Rig(max_points=1000)
        monkeypatch.setattr("canopy.formula_engine.services.formula_service.time.time_ns", rig.clock.now_ns)
        fetch = rig.archive.fetch_window

        async def thinned(pv, t0_ns, t1_ns, *, max_points=None, **kwargs):
            samples = await fetch(pv, t0_ns, t1_ns, **kwargs)
            await rig.live()
            return uniform_time_decimate(samples, max_points) if len(samples) > max_points else samples

        rig.source._fetch_window = thinned
        service = FormulaService(rig.source, Parser(), FormulaEngineConfig())
        spec = FormulaSpec(kind="timeseries", expression="{x}", bindings={"x": "P"})
        await service.evaluate(spec, t0_ns=NOW - 30 * HOUR, t1_ns=NOW - 6 * HOUR)
        rig.archive.reads.clear()
        t0 = NOW - HOUR
        for _ in range(60):
            await rig.live()
            now = rig.clock.now_ns()
            live = await service.evaluate(spec, t0_ns=t0, t1_ns=0)
            assert live.timeseries.ts_ns == _expected(t0, now)
        assert len(rig.archive.reads) == 1

    async def test_the_engine_tells_a_live_formula_from_a_single_request(self, monkeypatch):
        """Only an open end (``t1Ns=0``) is live: any other request is whole, however full the ring."""
        rig = _Rig(max_points=100)
        monkeypatch.setattr("canopy.formula_engine.services.formula_service.time.time_ns", rig.clock.now_ns)
        service = FormulaService(rig.source, Parser(), FormulaEngineConfig())
        spec = FormulaSpec(kind="timeseries", expression="{x}", bindings={"x": "P"})
        t0 = NOW - HOUR
        await service.evaluate(spec, t0_ns=t0, t1_ns=0)
        rig.archive.reads.clear()
        for _ in range(5):
            await rig.live()
            live = await service.evaluate(spec, t0_ns=t0, t1_ns=0)
            assert live.timeseries.ts_ns == _expected(t0, rig.clock.now_ns())[-100:]
        assert rig.archive.reads == []
        single = await service.evaluate(spec, t0_ns=t0, t1_ns=rig.clock.now_ns())
        assert single.timeseries.ts_ns == _expected(t0, rig.clock.now_ns())

    async def test_a_period_in_the_past_evicts_and_shrinks_nobody(self):
        rig = _Rig(global_bytes_max=BYTES_PER_SAMPLE * 500)
        await rig.read(*FIRST)  # 361 samples
        rig.buffer.pin(["T"], holder="table")
        await rig.live("T", seconds=1000)  # 100 samples
        await rig.read(NOW - 20 * HOUR, NOW - 10 * HOUR)
        assert rig.buffer.ring_count("P") == 361
        assert rig.buffer.ring_count("T") == 100

    async def test_a_ring_dropped_while_its_period_is_read_is_not_answered_in_part(self, rig):
        await rig.read(*FIRST)
        fetch = rig.archive.fetch_window

        async def fetch_then_drop(pv, *args, **kwargs):
            samples = await fetch(pv, *args, **kwargs)
            await rig.buffer.drop(pv)
            return samples

        rig.source._fetch_window = fetch_then_drop
        with pytest.raises(PVNotBuffered):
            await rig.read(NOW - 270 * MIN, NOW - 210 * MIN)
