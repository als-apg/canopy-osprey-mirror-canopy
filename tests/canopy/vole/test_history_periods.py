"""Every history read answers for its whole period, whatever period the ring was loaded for before.

The archive holds one sample every ten seconds, so a complete answer is known
exactly. Each test also counts the archive reads: a period in the past is read
for that request only, and a live formula does not read again on every update.
A channel whose live feed began after its load is read once more, a minute later.
"""

from __future__ import annotations

import random
import asyncio

import pytest

from canopy.vole.errors import PVNotBuffered
from canopy.core.decimation import uniform_time_decimate
from canopy.vole.buffer.ring import BYTES_PER_SAMPLE
from canopy.contracts.formula import FormulaSpec
from canopy.formula_engine.config import FormulaEngineConfig
from tests.canopy.vole.history_rig import (
    MIN,
    NOW,
    HOUR,
    STEP,
    S,
    Rig,
    expected,
    value_at,
)
from canopy.formula_engine.services.parser import Parser
from canopy.formula_engine.services.formula_service import FormulaService


@pytest.fixture
def rig():
    return Rig()


# A period in the past, as a fixed time range asks for it.
FIRST = (NOW - 5 * HOUR, NOW - 4 * HOUR)

# Read a minute after a load at NOW: from what the archive was sure to have then to the first live sample.
LAST_MINUTE = ("P", NOW - MIN + 1, NOW + STEP - 1)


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
        assert await rig.read(*FIRST) == expected(*FIRST)
        assert await rig.read(*second) == expected(*second)
        assert await rig.read(*FIRST) == expected(*FIRST)

    async def test_with_live_samples_between_the_two_requests(self, rig):
        await rig.read(*FIRST)
        await rig.live(seconds=600)
        second = (NOW - HOUR, NOW + 5 * MIN)  # ends between live samples
        assert await rig.read(*second) == expected(*second)

    async def test_in_the_past_reads_only_what_the_ring_lacks_and_stores_nothing(self, rig):
        await rig.read(*FIRST)
        stored = rig.buffer.ring_count("P")
        rig.archive.reads.clear()

        await rig.read(NOW - 6 * HOUR, NOW - 3 * HOUR)
        assert rig.archive.reads == [
            ("P", NOW - 6 * HOUR, FIRST[0] - STEP - 1),  # the ring also has the sample before the first period
            ("P", FIRST[1] + 1, NOW - 3 * HOUR),
        ]
        assert rig.buffer.ring_count("P") == stored

    async def test_inside_the_first_reads_nothing(self, rig):
        await rig.read(*FIRST)
        rig.archive.reads.clear()
        inside = (FIRST[0] + 10 * MIN, FIRST[1] - 10 * MIN)
        assert await rig.read(*inside) == expected(*inside)
        assert rig.archive.reads == []

    async def test_two_at_once(self, rig):
        await rig.read(*FIRST)
        later, earlier = (NOW - 3 * HOUR, NOW - 2 * HOUR), (NOW - 8 * HOUR, NOW - 7 * HOUR)
        answers = await asyncio.gather(rig.read(*later), rig.read(*earlier), rig.read_to_now(NOW - 6 * HOUR))
        assert answers == [expected(*later), expected(*earlier), expected(NOW - 6 * HOUR, NOW)]

    async def test_two_first_requests_at_once(self, rig):
        later = (NOW - 3 * HOUR, NOW - 2 * HOUR)
        answers = await asyncio.gather(rig.read(*FIRST), rig.read(*later))
        assert answers == [expected(*FIRST), expected(*later)]

    async def test_of_a_formula_with_two_channels(self, rig):
        """Each channel is read for the part its own ring lacks."""
        second = (NOW - 270 * MIN, NOW - 210 * MIN)
        await rig.read(*FIRST, "A")
        await rig.read(*second, "B")
        service = FormulaService(rig.source, Parser(), FormulaEngineConfig())
        spec = FormulaSpec(kind="timeseries", expression="{a} + {b}", bindings={"a": "A", "b": "B"})
        for period in (FIRST, second):
            result = await service.evaluate(spec, t0_ns=period[0], t1_ns=period[1])
            assert result.timeseries.ts_ns == expected(*period)
            assert result.timeseries.values == [2 * value_at(ts) for ts in expected(*period)]

    async def test_carries_no_value_over_a_period_nobody_read(self, rig):
        """The last sample of the first period is not the value just before a later one: that one is read."""
        await rig.read(*FIRST)
        grid = await rig.source.read_aligned(
            ["P"], NOW - 3 * HOUR + S, NOW - 3 * HOUR + 11 * S, align="last", index="grid", grid_dt_ns=5 * S
        )
        first, *_, last = grid.arrays["P"].tolist()
        assert first == value_at(NOW - 3 * HOUR)
        assert last == value_at(NOW - 3 * HOUR + 10 * S)

    async def test_gets_what_the_archive_received_late(self):
        """The archive lags: the end of a read up to now is not taken for archived."""
        rig = Rig(lag_ns=20 * S)
        await rig.read_to_now(NOW - HOUR)
        await rig.live(seconds=600)
        period = (NOW - 30 * MIN, NOW + MIN)
        assert await rig.read(*period) == expected(*period)

    async def test_after_a_running_live_formula_was_widened(self):
        """The widening reads the earlier samples only; the seam to the live feed is still not known to be archived."""
        rig = Rig(lag_ns=20 * S)
        await rig.read_to_now(NOW - HOUR)
        await rig.live(seconds=600)
        await rig.read_to_now(NOW - 3 * HOUR)
        period = (NOW - 30 * MIN, NOW + MIN)
        assert await rig.read(*period) == expected(*period)

    async def test_after_a_widening_while_the_channel_sent_nothing(self, rig):
        await rig.read_to_now(NOW - HOUR)
        rig.clock.advance(HOUR)
        await rig.read_to_now(NOW - 3 * HOUR)
        period = (NOW + 10 * MIN, NOW + 40 * MIN)
        assert await rig.read(*period) == expected(*period)

    async def test_after_a_latest_value_read(self, rig):
        """A scalar's one archived value is not a loaded history."""
        await rig.buffer.seed("P", [], max_points=1)  # what subscribe_latest creates
        assert (await rig.source.read_latest("P")).value == value_at(NOW)
        assert rig.buffer.ring_count("P") == 1
        assert await rig.read(*FIRST) == expected(*FIRST)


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
            assert window.arrays[pv].tolist() == [value_at(ts) for ts in expected(*FIRST)]

    async def test_a_ring_loaded_meanwhile_and_replaced_again(self, rig):
        """Nothing holds A when the formula begins, another request loads it, and a live formula drops it."""
        go_on = {"A": asyncio.Event(), "B": asyncio.Event()}
        fetch = rig.archive.fetch_window

        async def slow(pv, t0_ns, t1_ns, **kwargs):
            samples = await fetch(pv, t0_ns, t1_ns, **kwargs)
            if t1_ns <= FIRST[1]:
                await go_on[pv].wait()
            return samples

        rig.source._fetch_window = slow
        alone = asyncio.create_task(rig.read(*FIRST, "A"))
        await asyncio.sleep(0.01)
        both = asyncio.create_task(rig.source.read_aligned(["A", "B"], *FIRST, align="last", index="union"))
        await asyncio.sleep(0.01)
        go_on["A"].set()
        assert await alone == expected(*FIRST)
        await asyncio.sleep(0.01)  # `both` found A loaded and reads B
        await rig.read_to_now(NOW - HOUR, "A")
        go_on["B"].set()
        window = await both
        for pv in ("A", "B"):
            assert window.arrays[pv].tolist() == [value_at(ts) for ts in expected(*FIRST)]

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
        assert await rig.read_to_now(NOW - HOUR) == expected(NOW - HOUR, rig.clock.now_ns())

    async def test_a_request_that_is_cancelled_leaves_its_rings_subscribed(self, rig):
        """A was loaded up to now, and B was being read when the request ended."""
        fetch = rig.archive.fetch_window

        async def b_never(pv, *args, **kwargs):
            if pv == "B":
                await asyncio.Event().wait()
            return await fetch(pv, *args, **kwargs)

        rig.source._fetch_window = b_never
        both = asyncio.create_task(
            rig.source.read_aligned(["A", "B"], NOW - HOUR, NOW, align="last", index="union", live=True)
        )
        await asyncio.sleep(0.01)
        both.cancel()
        with pytest.raises(asyncio.CancelledError):
            await both
        assert rig.subscribed == ["A", "B"]

    async def test_random_requests_are_all_whole(self):
        """Live formulas, widened ones and fixed periods on three channels, many at once, with live samples between."""
        rng = random.Random(7)
        rig = Rig(lag_ns=20 * S)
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
                assert window.arrays[pv].tolist() == [value_at(ts) for ts in expected(t0, t1)], (pv, now - t0, now - t1)

        for _ in range(60):
            await asyncio.gather(*(one() for _ in range(rng.randint(1, 5))))
            await rig.live(*(pv for pv in names if rig.buffer.ring_count(pv)), seconds=rng.choice([10, 30, 300]))


class TestLiveUpdates:
    async def _updates(self, rig: Rig, t0_ns: int, reads: list | None = None) -> None:
        """Twenty updates of a live formula: each one whole, and no archive reads but ``reads``."""
        rig.archive.reads.clear()
        for _ in range(20):
            await rig.live()
            assert await rig.read_to_now(t0_ns) == expected(t0_ns, rig.clock.now_ns())
        assert rig.archive.reads == (reads or [])

    async def test_read_the_archive_once_and_the_last_minute_again(self, rig):
        """The feed begins after the archive was read. A minute later the time between the two is read, once."""
        assert await rig.read_to_now(NOW - HOUR) == expected(NOW - HOUR, NOW)
        await self._updates(rig, NOW - HOUR, [LAST_MINUTE])
        await self._updates(rig, NOW - HOUR)

    @pytest.mark.parametrize("connects_after_s, lag_s", [(0, 0), (0, 15), (10, 15), (30, 0), (30, 15), (50, 0)])
    async def test_lack_nothing_from_before_the_feed_began(self, connects_after_s, lag_s):
        """A slow connection, an archive that is behind, or both. The samples between the two are there a minute later."""
        rig = Rig(lag_ns=lag_s * S)
        t0 = NOW - HOUR
        await rig.read_to_now(t0)
        rig.clock.advance(connects_after_s * S)
        first = rig.clock.now_ns() + STEP
        reads = []
        for _ in range(60):
            await rig.live()
            now = rig.clock.now_ns()
            curve = await rig.read_to_now(t0)
            reads.append(rig.reads())
            if now >= NOW + MIN:
                assert curve == expected(t0, now)
            else:
                assert curve == [ts for ts in expected(t0, now) if ts <= NOW - lag_s * S or ts >= first]
        assert sum(reads) == 2  # the load, and one more however many updates follow
        assert await rig.read(t0, now) == expected(t0, now)
        assert rig.reads() == 0

    async def test_of_a_channel_that_was_fed_before_the_load_read_once(self, rig):
        await rig.live(seconds=120)
        await rig.read_to_now(NOW - HOUR)
        await self._updates(rig, NOW - HOUR)

    @pytest.mark.parametrize("hours", [2, 4.5, 6], ids=["after it", "from inside it", "from before it"])
    async def test_after_a_period_in_the_past(self, rig, hours):
        await rig.read(*FIRST)
        await rig.live(seconds=600)
        t0 = NOW - int(hours * HOUR)
        assert await rig.read_to_now(t0) == expected(t0, rig.clock.now_ns())
        await self._updates(rig, t0)

    @pytest.mark.parametrize("ago_s", [61, 90, 119])
    async def test_right_after_a_period_that_ended_a_minute_or_two_ago(self, rig, ago_s):
        """That load did not reach the present, so there is nothing to wait for."""
        t0 = NOW - HOUR
        await rig.read(t0, NOW - ago_s * S)
        rig.archive.reads.clear()
        for _ in range(20):
            await rig.live()
            assert await rig.read_to_now(t0) == expected(t0, rig.clock.now_ns())
        assert len(rig.archive.reads) == 1

    async def test_that_begin_earlier_than_a_running_one(self, rig):
        await rig.read_to_now(NOW - HOUR)
        await rig.live(seconds=600)
        rig.archive.reads.clear()
        assert await rig.read_to_now(NOW - 3 * HOUR) == expected(NOW - 3 * HOUR, rig.clock.now_ns())
        assert rig.archive.reads == [("P", NOW - 3 * HOUR, NOW - HOUR - STEP - 1), LAST_MINUTE]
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
            assert await rig.read(*FIRST) == expected(*FIRST)
            rig.archive.reads.clear()
            assert await rig.read_to_now(t0) == expected(t0, rig.clock.now_ns())
            assert rig.archive.reads == []


class TestMemory:
    async def test_a_full_ring_answers_an_old_period_from_the_archive(self):
        rig = Rig(max_points=100)
        await rig.read_to_now(NOW - 15 * MIN)  # 91 samples
        await rig.live(seconds=300)  # and 30 more: the oldest 21 are trimmed
        assert rig.buffer.ring_count("P") == 100
        period = (NOW - 14 * MIN, NOW - 5 * MIN)
        assert await rig.read(*period) == expected(*period)
        assert rig.buffer.ring_count("P") == 100

    async def test_a_full_ring_answers_a_period_up_to_now_whole(self):
        """Asked for by a single request, again and again: the ring never cuts it."""
        rig = Rig(max_points=100)
        t0 = NOW - HOUR
        for _ in range(3):
            assert await rig.read(t0, rig.clock.now_ns()) == expected(t0, rig.clock.now_ns())
            assert rig.buffer.ring_count("P") == 100
            await rig.live()

    async def test_a_live_formula_on_a_full_ring_does_not_read_on_every_update(self):
        """But for the second read a minute after the load, because the feed began later."""
        rig = Rig(max_points=100)
        await rig.read_to_now(NOW - 15 * MIN)
        rig.archive.reads.clear()
        for _ in range(40):
            await rig.live()
            ts = await rig.read_to_now(NOW - 15 * MIN)
            assert ts == expected(NOW - 15 * MIN, rig.clock.now_ns())[-100:]
        assert rig.archive.reads == [LAST_MINUTE]

    async def test_a_live_formula_that_begins_too_early_for_the_ring_reads_once(self):
        rig = Rig(max_points=100)
        await rig.read_to_now(NOW - 5 * MIN)
        t0 = NOW - HOUR  # 361 samples
        await rig.read_to_now(t0)
        assert rig.buffer.ring_count("P") == 100
        rig.archive.reads.clear()
        for _ in range(20):
            await rig.live()
            assert len(await rig.read_to_now(t0)) == 100
        assert rig.archive.reads == [LAST_MINUTE]  # the feed began after the load

    async def test_a_live_formula_on_a_ring_filled_by_a_period_in_the_past(self, monkeypatch):
        """Mole thins to ``max_points``, so one long period fills the ring; a live sample lands during each read."""
        rig = Rig(max_points=1000)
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
            assert live.timeseries.ts_ns == expected(t0, now)
        assert len(rig.archive.reads) == 1

    async def test_the_engine_tells_a_live_formula_from_a_single_request(self, monkeypatch):
        """Only an open end (``t1Ns=0``) is live: any other request is whole, however full the ring."""
        rig = Rig(max_points=100)
        monkeypatch.setattr("canopy.formula_engine.services.formula_service.time.time_ns", rig.clock.now_ns)
        service = FormulaService(rig.source, Parser(), FormulaEngineConfig())
        spec = FormulaSpec(kind="timeseries", expression="{x}", bindings={"x": "P"})
        t0 = NOW - HOUR
        await service.evaluate(spec, t0_ns=t0, t1_ns=0)
        rig.archive.reads.clear()
        for _ in range(5):
            await rig.live()
            live = await service.evaluate(spec, t0_ns=t0, t1_ns=0)
            assert live.timeseries.ts_ns == expected(t0, rig.clock.now_ns())[-100:]
        assert rig.archive.reads == []
        single = await service.evaluate(spec, t0_ns=t0, t1_ns=rig.clock.now_ns())
        assert single.timeseries.ts_ns == expected(t0, rig.clock.now_ns())

    async def test_a_period_in_the_past_evicts_and_shrinks_nobody(self):
        rig = Rig(global_bytes_max=BYTES_PER_SAMPLE * 500)
        await rig.read(*FIRST)  # 361 samples and the one before them
        rig.buffer.pin(["T"], holder="table")
        await rig.live("T", seconds=1000)  # 100 samples
        await rig.read(NOW - 20 * HOUR, NOW - 10 * HOUR)
        assert rig.buffer.ring_count("P") == 362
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
