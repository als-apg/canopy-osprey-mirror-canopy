"""A formula curve is whole or an error: a failed archive read, a lost connection, a channel that rarely changes.

Each test counts the archive reads as well: whatever went wrong, a live formula
does not read the archive on every update.
"""

from __future__ import annotations

import random
import asyncio

import pytest
from fastapi.testclient import TestClient

from canopy.main import app
from tests.conftest import READ_HEADERS
from canopy.core.errors import ErrorCode, BadRequest, ModuleUnavailable
from canopy.vole.errors import PVNotBuffered, HistoryUnavailable
from canopy.contracts.sample import AlarmSeverity
from canopy.vole.buffer.ring import (
    MAX_GAPS,
    BYTES_PER_SAMPLE,
    Deferral,
    PerPVRing,
    StoredSample,
)
from canopy.contracts.formula import FormulaSpec
from canopy.formula_engine.app import app as formula_engine_app
from canopy.formula_engine.app import _fetch_window as fetch_window_of_the_deployment
from canopy.mole.adapters.base import (
    ArchiverTimeout,
    PVNotFoundInArchiver,
    ArchiverNotConfigured,
    LastBeforeNotSupported,
)
from canopy.formula_engine.config import FormulaEngineConfig
from tests.canopy.vole.history_rig import (
    MIN,
    NOW,
    BOOT,
    HOUR,
    STEP,
    S,
    Rig,
    expected,
    value_at,
)
from canopy.formula_engine.dependencies import get_formula_service
from canopy.formula_engine.services.parser import Parser
from canopy.formula_engine.services.formula_service import FormulaService
from canopy.formula_engine.services.subscription_manager import SubscriptionManager

PAST = (NOW - 3 * HOUR, NOW - 2 * HOUR)
EARLIER = (NOW - 9 * HOUR, NOW - 8 * HOUR)


@pytest.fixture
def rig():
    return Rig()


def service_of(rig: Rig) -> FormulaService:
    return FormulaService(rig.source, Parser(), FormulaEngineConfig())


def _cannot_look_back(rig: Rig) -> None:
    fetch = rig.source._fetch_window

    async def window_only(pv, *args, include_last_before=False, **kwargs):
        if include_last_before:
            raise LastBeforeNotSupported("polled")
        return await fetch(pv, *args, **kwargs)

    rig.source._fetch_window = window_only


class TestAFailedRead:
    async def test_of_a_period_in_the_past_is_an_error_and_each_new_try_reads_again(self, rig):
        await rig.read(*PAST)
        period = (NOW - 150 * MIN, NOW - 90 * MIN)  # the ring holds the first half
        rig.archive.fails = True
        for _ in range(3):
            with pytest.raises(HistoryUnavailable, match="P could not be read: archiver down"):
                await rig.read(*period)
        rig.archive.fails = False
        assert await rig.read(*period) == expected(*period)

    async def test_does_not_hold_up_another_period(self, rig):
        await rig.read(*PAST)
        rig.archive.fails = True
        with pytest.raises(HistoryUnavailable):
            await rig.read(*EARLIER)
        assert await rig.read(PAST[0] + MIN, PAST[1]) == expected(PAST[0] + MIN, PAST[1])  # the ring has it
        rig.archive.fails = False
        other = (NOW - 5 * HOUR, NOW - 4 * HOUR)
        assert await rig.read(*other) == expected(*other)

    async def test_of_a_live_formula_is_an_error_and_not_tried_on_every_update(self, rig):
        rig.archive.fails = True
        for _ in range(5):
            with pytest.raises(HistoryUnavailable):
                await rig.read_to_now(NOW - HOUR)
            await rig.live()
        assert rig.reads() == 1

        rig.archive.fails = False
        await rig.live(seconds=30)
        assert await rig.read_to_now(NOW - HOUR) == expected(NOW - HOUR, rig.clock.now_ns())
        assert rig.reads() == 1

    async def test_leaves_a_live_formula_alone_that_lacks_nothing(self, rig):
        await rig.read_to_now(NOW - HOUR)
        rig.archive.fails = True
        with pytest.raises(HistoryUnavailable):
            await rig.read(*EARLIER)
        for _ in range(5):
            await rig.live()
            assert await rig.read_to_now(NOW - HOUR) == expected(NOW - HOUR, rig.clock.now_ns())

    async def test_ends_for_live_formulas_with_the_first_read_that_succeeds(self, rig):
        rig.archive.fails = True
        with pytest.raises(HistoryUnavailable):
            await rig.read_to_now(NOW - HOUR)
        rig.archive.fails = False
        await rig.read(*EARLIER)
        assert await rig.read_to_now(NOW - HOUR) == expected(NOW - HOUR, NOW)

    async def test_of_one_channel_fails_the_formula(self, rig):
        """Its other channel is still subscribed, and so is the one that failed."""
        fetch = rig.archive.fetch_window

        async def b_times_out(pv, *args, **kwargs):
            if pv == "B":
                raise ArchiverTimeout("no answer")
            return await fetch(pv, *args, **kwargs)

        rig.source._fetch_window = b_times_out
        with pytest.raises(HistoryUnavailable, match="B could not be read: no answer"):
            await rig.source.read_aligned(["A", "B"], *PAST, align="last", index="union")
        assert rig.subscribed == ["A", "B"]

    @pytest.mark.parametrize("error", [PVNotFoundInArchiver, ArchiverNotConfigured, ModuleUnavailable])
    async def test_is_not_meant_when_there_is_no_archive_of_the_channel(self, rig, error):
        """Its live samples are all there is, and Mole is asked once a minute."""
        asked = 0

        async def not_archived(pv, *args, **kwargs):
            nonlocal asked
            asked += 1
            raise error("no archive")

        rig.source._fetch_window = not_archived
        await rig.live()
        for _ in range(5):
            await rig.live()
            assert await rig.read_to_now(NOW - HOUR) == expected(NOW + STEP, rig.clock.now_ns())
        assert asked == 1

    async def test_is_not_meant_in_a_deployment_without_the_archiver_module(self, rig, monkeypatch):
        monkeypatch.setattr("canopy.mole.gateway._service", None)
        rig.source._fetch_window = fetch_window_of_the_deployment
        await rig.live(seconds=30)
        assert await rig.read_to_now(NOW - HOUR) == expected(NOW + STEP, rig.clock.now_ns())

    async def test_that_was_refused_has_the_code_of_the_refusal(self, rig):
        """A period with too many samples: the same request would fail again, a shorter one may not."""
        fetch = rig.archive.fetch_window

        async def two_hours_at_most(pv, t0_ns, t1_ns, **kwargs):
            samples = await fetch(pv, t0_ns, t1_ns, **kwargs)
            if t1_ns - t0_ns > 2 * HOUR:
                raise BadRequest("too many samples; narrow the range")
            return samples

        rig.source._fetch_window = two_hours_at_most
        for period in ((NOW - 9 * HOUR, NOW - 6 * HOUR), (NOW - 4 * HOUR, NOW)):
            with pytest.raises(HistoryUnavailable, match="P could not be read: too many samples") as raised:
                await rig.read(*period)
            assert (raised.value.status_code, raised.value.error_code) == (400, ErrorCode.BAD_REQUEST)
        now = rig.clock.now_ns()
        assert await rig.read(now - HOUR, now) == expected(now - HOUR, now)
        rig.reads()
        for _ in range(5):  # a live formula does not ask on every update, also for the part that is missing now
            await rig.live()
            with pytest.raises(HistoryUnavailable) as raised:
                await rig.read_to_now(rig.clock.now_ns() - 5 * HOUR)
            assert raised.value.status_code == 400
        assert rig.reads() == 1
        for late_ns in range(1_000_000, 9_000_000, 1_000_000):  # the engine took its present time earlier
            with pytest.raises(HistoryUnavailable):
                await rig.read_to_now(rig.clock.now_ns() - 5 * HOUR + late_ns)
        assert rig.reads() == 0

    async def test_that_nobody_foresaw_is_an_error_as_well(self, rig):
        async def broken(pv, *args, **kwargs):
            raise RuntimeError("some secret")

        rig.source._fetch_window = broken
        with pytest.raises(HistoryUnavailable) as raised:
            await rig.read(*PAST)
        assert "secret" not in raised.value.detail

    def test_reaches_the_page_as_an_error_it_tries_again(self, rig):
        """503: the Data Browser shows it and asks again by itself."""
        rig.archive.fails = True
        formula_engine_app.dependency_overrides[get_formula_service] = lambda: service_of(rig)
        body = {
            "spec": {"kind": "timeseries", "expression": "{x}", "bindings": {"x": "P"}},
            "t0Ns": PAST[0],
            "t1Ns": PAST[1],
        }
        try:
            with TestClient(app) as client:
                failed = client.post("/formula-engine/v1/evaluate", json=body, headers=READ_HEADERS)
                rig.archive.fails = False
                again = client.post("/formula-engine/v1/evaluate", json=body, headers=READ_HEADERS)
        finally:
            formula_engine_app.dependency_overrides.pop(get_formula_service, None)
        assert failed.status_code == 503
        assert failed.json() == {
            "code": "archiver_unavailable",
            "detail": "The archived samples of P could not be read: archiver down",
        }
        assert again.status_code == 200
        assert again.json()["timeseries"]["tsNs"] == expected(*PAST)

    async def test_reaches_a_live_subscription_as_a_retryable_error(self, rig, monkeypatch):
        monkeypatch.setattr("canopy.formula_engine.services.formula_service.time.time_ns", rig.clock.now_ns)
        rig.archive.fails = True
        frames: list[dict] = []

        async def send(frame):
            frames.append(frame)

        async def subscribe(pvs):
            pass

        async def until(kind):
            for _ in range(300):
                if any(frame["type"] == kind for frame in frames):
                    return
                await asyncio.sleep(0.01)
            raise AssertionError(f"no {kind} frame in {frames}")

        manager = SubscriptionManager(
            formula_service=service_of(rig),
            on_change_fn=rig.notifier.subscribe,
            subscribe_live_fn=subscribe,
            subscribe_latest_fn=subscribe,
            input_wait_notify_s=0,
        )
        spec = FormulaSpec(kind="timeseries", expression="{x}", bindings={"x": "P"})
        try:
            await manager.add_subscription("c", "s", spec, NOW - HOUR, 0, send)
            await until("error")
            assert frames[0]["code"] == ErrorCode.ARCHIVER_UNAVAILABLE.value
            assert frames[0]["retryable"] is True
            assert not [frame for frame in frames if frame["type"] == "result"]
            rig.archive.fails = False
            rig.clock.advance(MIN)
            await until("result")
        finally:
            await manager.shutdown()
        assert frames[-1]["data"]["timeseries"]["tsNs"] == expected(NOW - HOUR, NOW + MIN)
        assert rig.reads() == 2


class TestALostConnection:
    """``live`` after ``disconnect`` is the reconnect: its first sample is stored before the outage closes."""

    async def _outage(self, rig: Rig, minutes: int = 20) -> tuple[int, int]:
        start = rig.clock.now_ns()
        await rig.disconnect()
        rig.clock.advance(minutes * MIN)
        await rig.live()
        return start, rig.clock.now_ns()

    async def test_is_read_by_the_next_fixed_period_over_it(self, rig):
        await rig.read_to_now(NOW - HOUR)
        await rig.live(seconds=100)
        start, end = await self._outage(rig)
        await rig.live(seconds=300)
        for period in [
            (start, end),
            (start - 90 * S, end + 90 * S),
            (start + 5 * MIN, end + MIN),  # begins inside the outage
            (start - MIN, end - 5 * MIN),  # ends inside it
            (start + 5 * MIN, end - 5 * MIN),
            (end + STEP, end + 2 * MIN),  # begins right after it
        ]:
            assert await rig.read(*period) == expected(*period)

    async def test_is_read_once_by_a_live_formula(self, rig):
        await rig.read_to_now(NOW - HOUR)
        await rig.live(seconds=100)
        await rig.read_to_now(NOW - HOUR)  # what the archive may not have had when it was loaded
        await self._outage(rig)
        rig.reads()
        for _ in range(60):
            assert await rig.read_to_now(NOW - HOUR) == expected(NOW - HOUR, rig.clock.now_ns())
            await rig.live()
        assert rig.reads() == 1

    async def test_is_read_once_when_the_page_follows_now_with_a_fixed_end(self, rig):
        await rig.read(NOW - HOUR, NOW)
        await rig.live(seconds=100)
        await rig.read(NOW - HOUR, rig.clock.now_ns())  # what the archive may not have had when it was loaded
        await self._outage(rig)
        rig.reads()
        for _ in range(60):
            now = rig.clock.now_ns()
            assert await rig.read(now - HOUR, now) == expected(now - HOUR, now)
            await rig.live()
        assert rig.reads() == 1

    async def test_that_the_archive_received_late_is_whole_for_a_later_period(self):
        rig = Rig(lag_ns=40 * S)
        await rig.read_to_now(NOW - HOUR)
        await rig.live(seconds=100)
        start, end = await self._outage(rig)
        await rig.read_to_now(NOW - HOUR)  # the archive lacks the last 40 s of the outage
        await rig.live(seconds=300)
        assert await rig.read(start - MIN, end + MIN) == expected(start - MIN, end + MIN)

    async def test_is_read_for_the_part_a_live_formula_shows(self, rig):
        """A formula that begins inside the outage, then one that begins before it."""
        await rig.read_to_now(NOW - HOUR)
        await rig.live(seconds=100)
        start, end = await self._outage(rig)
        for t0 in (start + 10 * MIN, start - MIN):
            rig.reads()
            assert await rig.read(t0, rig.clock.now_ns()) == expected(t0, rig.clock.now_ns())
            assert rig.reads() == 1
            for _ in range(10):
                await rig.live()
                assert await rig.read_to_now(t0) == expected(t0, rig.clock.now_ns())
            assert rig.reads() == 0

    async def test_that_still_lasts_is_read_for_a_fixed_period(self, rig):
        await rig.read_to_now(NOW - HOUR)
        await rig.live(seconds=100)
        await rig.disconnect()
        rig.clock.advance(30 * MIN)
        for period in [(NOW - MIN, NOW + 20 * MIN), (NOW + 10 * MIN, NOW + 25 * MIN)]:
            assert await rig.read(*period) == expected(*period)

    async def test_that_still_lasts_is_read_once_a_minute_by_a_live_formula(self, rig):
        """Another channel of the formula goes on and drives its updates."""
        await rig.read_to_now(NOW - HOUR)
        await rig.live(seconds=100)
        await rig.disconnect()
        rig.reads()
        for _ in range(180):  # half an hour
            await rig.live("OTHER")
            now = rig.clock.now_ns()
            curve = await rig.read_to_now(NOW - HOUR)
            assert curve == expected(NOW - HOUR, now)[: len(curve)]
            assert curve[-1] >= now - 2 * MIN
        assert rig.reads() <= 31

        await rig.live()  # back
        rig.clock.advance(MIN)
        now = rig.clock.now_ns()
        curve = await rig.read_to_now(NOW - HOUR)
        assert curve == expected(NOW - HOUR, now - MIN)
        assert rig.reads() <= 1

    async def test_before_the_first_live_sample(self, rig):
        """The archive was loaded, but the live side reaches the channel only later."""
        await rig.disconnect()
        await rig.read_to_now(NOW - HOUR)
        rig.clock.advance(20 * MIN)
        assert await rig.read_to_now(NOW - HOUR) == expected(NOW - HOUR, rig.clock.now_ns())
        rig.clock.advance(20 * MIN)
        rig.reads()
        for _ in range(10):
            await rig.live()
            assert await rig.read_to_now(NOW - HOUR) == expected(NOW - HOUR, rig.clock.now_ns())
        assert rig.reads() == 1
        period = (NOW - MIN, NOW + 41 * MIN)
        assert await rig.read(*period) == expected(*period)

    async def test_that_nobody_noted_before_the_first_live_sample(self, rig):
        """The subscription delivers nothing for a while, and says nothing about a lost connection."""
        await rig.read_to_now(NOW - HOUR)
        rig.clock.advance(20 * MIN)
        rig.reads()
        for _ in range(60):
            await rig.live()
            assert await rig.read_to_now(NOW - HOUR) == expected(NOW - HOUR, rig.clock.now_ns())
        assert rig.reads() == 1

    async def test_of_a_channel_that_did_not_change_meanwhile_costs_nothing(self, rig):
        """The reconnect reports the value the ring already has, so nothing is missing."""
        change = NOW - 30 * MIN
        rig.archive.changes["P"] = [change]
        await rig.send("P", change, frame="initial")
        await rig.read_to_now(NOW - HOUR)
        rig.reads()
        for _ in range(20):
            await rig.disconnect()
            rig.clock.advance(MIN)
            await rig.send("P", change)
            assert await rig.read_to_now(NOW - HOUR) == [change]
        assert rig.reads() == 0

    async def test_again_and_again_does_not_read_on_every_update(self, rig):
        """Whole for a fixed period; a live formula reads at most once a minute."""
        await rig.read_to_now(NOW - HOUR)
        await rig.live(seconds=100)
        rig.reads()
        for _ in range(60):
            await rig.disconnect()
            rig.clock.advance(2 * STEP)
            await rig.live()  # 30 s per round
            await rig.read_to_now(NOW - HOUR)
        assert rig.reads() <= 31
        period = (NOW - MIN, rig.clock.now_ns() - 2 * MIN)
        assert await rig.read(*period) == expected(*period)

    async def test_more_often_than_the_ring_notes_loses_nothing(self, rig):
        await rig.read_to_now(NOW - HOUR)
        await rig.live()
        for _ in range(MAX_GAPS + 20):
            await rig.disconnect()
            rig.clock.advance(STEP)
            await rig.live()
        rig.clock.advance(2 * MIN)
        assert len(rig.buffer._store.get("P")._gaps) == MAX_GAPS
        period = (NOW, NOW + MAX_GAPS * 2 * STEP)
        assert await rig.read(*period) == expected(*period)

    async def test_on_a_full_ring(self):
        """What is read for the outage pushes out the oldest samples, once and not on every update."""
        rig = Rig(max_points=200)
        await rig.read_to_now(NOW - 20 * MIN)
        await rig.live(seconds=900)
        await self._outage(rig, 10)
        rig.reads()
        for _ in range(250):  # until the outage has left the ring, and longer
            now = rig.clock.now_ns()
            curve = await rig.read_to_now(NOW - 20 * MIN)
            assert curve[-200:] == expected(NOW - 20 * MIN, now)[-200:]
            assert rig.buffer.ring_count("P") <= 200
            await rig.live()
        assert rig.reads() <= 3

    async def test_with_more_samples_than_the_ring_holds(self):
        """The channel's latest live value stays; a live formula begins where the ring does."""
        rig = Rig(max_points=100)
        await rig.read_to_now(NOW - 10 * MIN)
        await rig.live(seconds=100)
        latest = rig.clock.now_ns()
        await rig.disconnect()
        rig.clock.advance(30 * MIN)
        await rig.read_to_now(NOW - 10 * MIN)
        assert (await rig.buffer.read_latest("P")).ts_ns == latest
        assert rig.buffer.ring_count("P") == 100
        rig.reads()
        for _ in range(3):
            await rig.live("OTHER")
            await rig.read_to_now(NOW - 10 * MIN)
        assert rig.reads() == 0
        for period in [(NOW, NOW + 29 * MIN), (NOW + 5 * MIN, NOW + 10 * MIN), (NOW + 25 * MIN, NOW + 28 * MIN)]:
            assert await rig.read(*period) == expected(*period)
        await rig.live(seconds=100)
        assert await rig.read(NOW - MIN, rig.clock.now_ns()) == expected(NOW - MIN, rig.clock.now_ns())

    @pytest.mark.parametrize("skew_ns", [0, 120, -120])
    async def test_of_a_channel_that_last_changed_long_before_is_read_once(self, rig, skew_ns):
        """The archive's last sample before the window is older than the first live one, or a little off it."""
        old = NOW - 50 * HOUR
        rig.archive.changes["SP"] = [old]
        await rig.send("SP", old + skew_ns, frame="initial")
        await rig.live("RB", seconds=60)
        await rig.disconnect("SP")
        rig.clock.advance(2 * MIN)
        restart = rig.clock.now_ns()
        rig.archive.changes["SP"].append(restart)
        await rig.send("SP", restart + skew_ns)
        for _ in range(60):
            await rig.live("RB")
            now = rig.clock.now_ns()
            window = await rig.source.read_aligned(
                ["RB", "SP"], now - HOUR, now, align="last", index="union", live=True
            )
            values = window.arrays["SP"].tolist()
            assert values[0] in (value_at(old), value_at(old + skew_ns))
            assert values[-1] in (value_at(restart), value_at(restart + skew_ns))
        assert [pv for pv, *_ in rig.archive.reads].count("SP") <= 2

    async def test_that_the_window_begins_in_is_read_once(self, rig):
        """The live feed had changes the archive did not store, so its last sample is from before the live ones."""
        rig.archive.changes["P"] = [NOW - 50 * HOUR]
        await rig.live(seconds=30)
        await self._outage(rig, 30)
        rig.reads()
        for _ in range(40):
            await rig.live()
            now = rig.clock.now_ns()
            await rig.source.read_aligned(["P"], now - 20 * MIN, now, align="last", index="union", live=True)
        assert rig.reads() == 1

    async def test_leaves_the_other_readers_of_the_ring_alone(self, rig):
        """A table reads what arrived live, in the order it was received."""
        await rig.read_to_now(NOW - HOUR)
        await rig.live(seconds=100)
        start, end = await self._outage(rig)
        await rig.live(seconds=100)

        def table():
            port = rig.source
            ring = port.ring_slice("P", NOW)
            return (
                ring.ts_ns.tolist(),
                ring.outages,
                port.samples_since("P", NOW),
                port.last_at_or_before("P", start + 10 * MIN),
                port.last_at_or_before("P", end + MIN),
            )

        before = table()
        assert await rig.read_to_now(NOW - HOUR) == expected(NOW - HOUR, rig.clock.now_ns())
        assert table() == before

    async def test_in_a_ring_that_memory_pressure_shrank(self):
        """The ring keeps its newest live samples; what it had read for the outage no longer counts as held."""
        rig = Rig(global_bytes_max=BYTES_PER_SAMPLE * 700)
        rig.buffer.pin(["P", "T"], holder="table")
        await rig.read_to_now(NOW - 30 * MIN)
        await rig.live(seconds=100)
        start, end = await self._outage(rig, 10)
        assert await rig.read_to_now(NOW - 30 * MIN) == expected(NOW - 30 * MIN, rig.clock.now_ns())
        rig.buffer._store.get("P").shrink_to(4)
        assert rig.buffer.ring_count("P") == 4
        await rig.live(seconds=120)
        for period in [(NOW - 30 * MIN, end), (start - MIN, end), (start, end - MIN)]:
            assert await rig.read(*period) == expected(*period)


@pytest.mark.parametrize("looks_back", [True, False])
async def test_an_archive_without_a_sample_is_read_once(monkeypatch, looks_back):
    """A readout and a live curve of one channel on a page: the readout's ring of size 1 was trimmed before."""
    rig = Rig()
    monkeypatch.setattr("canopy.formula_engine.services.formula_service.time.time_ns", rig.clock.now_ns)
    rig.archive.changes["P"] = []
    if not looks_back:
        _cannot_look_back(rig)
    curves = 0

    async def send(frame):
        nonlocal curves
        curves += frame["type"] == "result" and frame["id"] == "curve"

    async def subscribe(pvs):
        pass

    async def subscribe_latest(pvs):
        for pv in pvs:
            await rig.buffer.seed(pv, [], max_points=1)

    manager = SubscriptionManager(
        formula_service=service_of(rig),
        on_change_fn=rig.notifier.subscribe,
        subscribe_live_fn=subscribe,
        subscribe_latest_fn=subscribe_latest,
        input_wait_notify_s=0,
    )
    specs = {kind: FormulaSpec(kind=kind, expression="{x}", bindings={"x": "P"}) for kind in ("scalar", "timeseries")}
    try:
        await manager.add_subscription("c", "readout", specs["scalar"], 0, 0, send)
        await rig.live(seconds=30)
        await manager.add_subscription("c", "curve", specs["timeseries"], -HOUR, 0, send)
        for _ in range(20):
            before = curves
            await rig.live()
            for _ in range(200):
                if curves > before:
                    break
                await asyncio.sleep(0.005)
    finally:
        await manager.shutdown()
    assert curves >= 20
    assert rig.reads() == 1


@pytest.mark.parametrize("seconds", [20, 50, 100])
@pytest.mark.parametrize("readout", [False, True])
async def test_what_arrives_while_the_archive_answers_is_kept(rig, seconds, readout):
    """The archive takes long for the second channel; the broker sends only what is subscribed."""
    subscribed: list[str] = []

    async def subscribe(pvs):
        for pv in pvs:
            if pv not in subscribed:
                subscribed.append(pv)
                await rig.send(pv, rig.clock.now_ns(), frame="initial")

    fetch = rig.archive.fetch_window

    async def slow(pv, *args, **kwargs):
        samples = await fetch(pv, *args, **kwargs)
        if pv == "B":
            await rig.live(*subscribed, seconds=seconds)
        return samples

    rig.source._subscribe_live = subscribe
    rig.source._fetch_window = slow
    if readout:
        await rig.buffer.seed("B", [], max_points=1)
        await subscribe(["B"])
    await rig.source.read_aligned(["A", "B"], NOW - HOUR, NOW, align="last", index="union", live=True)
    await rig.live(*subscribed, seconds=300)
    for pv in ("A", "B"):
        assert await rig.read_to_now(NOW - HOUR, pv) == expected(NOW - HOUR, rig.clock.now_ns())
    assert rig.reads() == 2


class TestAChannelThatRarelyChanges:
    async def test_has_the_value_from_before_the_period(self, rig):
        """Readback minus setpoint, with a setpoint that last changed two days earlier."""
        rig.archive.changes["SP"] = [NOW - 50 * HOUR, PAST[0] + 30 * MIN]
        spec = FormulaSpec(kind="timeseries", expression="{rb} - {sp}", bindings={"rb": "RB", "sp": "SP"})
        result = (await service_of(rig).evaluate(spec, t0_ns=PAST[0], t1_ns=PAST[1])).timeseries
        assert result.ts_ns == expected(*PAST)
        changed = PAST[0] + 30 * MIN
        held = value_at(NOW - 50 * HOUR)
        assert result.values == [value_at(ts) - (held if ts < changed else value_at(changed)) for ts in result.ts_ns]

    @pytest.mark.parametrize("index", ["union", "first_input"])
    async def test_alone_gives_a_curve_from_the_start(self, rig, index):
        rig.archive.changes["SP"] = [NOW - 50 * HOUR]
        window = await rig.source.read_aligned(["SP"], *PAST, align="last", index=index)
        assert window.ts_ns.tolist() == [PAST[0]]
        assert window.arrays["SP"].tolist() == [value_at(NOW - 50 * HOUR)]

    async def test_with_no_earlier_value_begins_at_its_first_sample(self, rig):
        first = PAST[0] + 30 * MIN
        rig.archive.changes["SP"] = [first]
        assert await rig.read(*PAST, "SP") == [first]
        window = await rig.source.read_aligned(["RB", "SP"], *PAST, align="last", index="union")
        assert window.ts_ns.tolist() == expected(*PAST)
        for ts, value in zip(window.ts_ns.tolist(), window.arrays["SP"].tolist()):
            assert value == value_at(first) if ts >= first else value != value

    async def test_that_was_never_archived_gives_no_value(self, rig):
        rig.archive.changes["SP"] = []
        assert await rig.read(*PAST, "SP") == []

    async def test_in_a_live_formula_is_read_once(self, rig):
        """Its value stays the start of the window while the window moves on.

        The other channel is read a second time, a minute after its load: its feed began after that.
        """
        change = NOW - 50 * HOUR
        rig.archive.changes["SP"] = [change]
        for _ in range(60):
            now = rig.clock.now_ns()
            window = await rig.source.read_aligned(
                ["RB", "SP"], now - HOUR, now, align="last", index="union", live=True
            )
            assert window.ts_ns.tolist() == expected(now - HOUR, now)
            assert window.arrays["SP"].tolist() == [value_at(change)] * len(window.ts_ns)
            await rig.live("RB")
        assert sorted(pv for pv, *_ in rig.archive.reads) == ["RB", "RB", "SP"]

    async def test_after_a_period_in_the_past(self, rig):
        """The later period begins with the value the archive has, whichever period was loaded first."""
        rig.archive.changes["SP"] = [NOW - 50 * HOUR, NOW - 150 * MIN, NOW - 45 * MIN]
        periods = {
            PAST: [PAST[0], NOW - 150 * MIN],
            EARLIER: [EARLIER[0]],
            (NOW - 100 * MIN, NOW - 50 * MIN): [NOW - 100 * MIN],
            (NOW - HOUR, NOW): [NOW - HOUR, NOW - 45 * MIN],
        }
        for period in [*periods, *reversed(periods)]:
            window = await rig.source.read_aligned(["SP"], *period, align="last", index="union")
            assert window.ts_ns.tolist() == periods[period]
            held = max(ts for ts in rig.archive.changes["SP"] if ts <= period[0])
            assert window.arrays["SP"][0] == value_at(held)

    async def test_that_changed_during_an_outage(self, rig):
        rig.archive.changes["SP"] = [NOW - 50 * HOUR]
        await rig.send("SP", NOW - 50 * HOUR, frame="initial")
        await rig.disconnect("SP")
        rig.clock.advance(10 * MIN)
        rig.archive.changes["SP"].append(NOW + 5 * MIN)
        rig.clock.advance(10 * MIN)
        rig.archive.changes["SP"].append(NOW + 15 * MIN)
        await rig.send("SP", NOW + 15 * MIN)
        for t0 in (NOW + 10 * MIN, NOW - HOUR):  # the first begins inside the outage
            window = await rig.source.read_aligned(["SP"], t0, rig.clock.now_ns(), align="last", index="union")
            changes = [ts for ts in rig.archive.changes["SP"] if ts > t0]
            assert window.ts_ns.tolist() == [t0, *changes]
            held = max(ts for ts in rig.archive.changes["SP"] if ts <= t0)
            assert window.arrays["SP"].tolist() == [value_at(ts) for ts in (held, *changes)]

    async def test_in_an_archive_that_cannot_look_back(self, rig):
        _cannot_look_back(rig)
        assert await rig.read(*PAST) == expected(*PAST)


class TestTheValueAtTheStart:
    """The value that held at the start of the period, or none: never one from before a gap nobody has read."""

    async def _start(self, rig: Rig, t0: int, *, live: bool = True) -> float | None:
        now = rig.clock.now_ns()
        window = await rig.source.read_aligned(["P"], t0, now, align="last", index="union", live=live)
        return window.arrays["P"][0] if window.ts_ns.tolist()[:1] == [t0] else None

    async def test_in_a_gap_that_a_live_formula_reads_later(self, rig):
        """Two outages within a minute: the second is read when the minute is over."""
        await rig.read_to_now(NOW - HOUR)
        await rig.live(seconds=60)
        await rig.disconnect()
        rig.clock.advance(20 * S)
        await rig.live()
        await rig.read_to_now(NOW - HOUR)
        await rig.disconnect()
        rig.clock.advance(35 * S)
        await rig.live()
        t0 = rig.clock.now_ns() - 15 * S
        rig.reads()
        assert await self._start(rig, t0) is None
        assert rig.reads() == 0
        rig.clock.advance(MIN)
        assert await self._start(rig, t0) == value_at(t0)
        assert rig.reads() == 1

    async def test_in_a_gap_the_archive_knows_less_about_than_the_live_feed(self, rig):
        """The archive stored fewer changes: the last live sample before the gap is newer than its last one."""
        rig.archive.changes["P"] = [NOW - 50 * HOUR]
        await rig.live(seconds=60)
        last = rig.clock.now_ns()
        await rig.disconnect()
        rig.clock.advance(30 * MIN)
        await rig.live()
        for live in (False, True, True):
            assert await self._start(rig, last + 20 * MIN, live=live) == value_at(last)

    @pytest.mark.parametrize("archived", [True, False])
    async def test_without_an_answer_it_is_the_live_one_until_the_connection_was_lost(self, rig, archived):
        """The archive cannot look back, or has nothing of the channel."""
        if archived:
            rig.archive.changes["P"] = []
            _cannot_look_back(rig)
        else:

            async def not_archived(pv, *args, **kwargs):
                raise PVNotFoundInArchiver("no archive")

            rig.source._fetch_window = not_archived
        await rig.live()
        last = rig.clock.now_ns()
        rig.clock.advance(20 * MIN)
        lost = rig.clock.now_ns()
        await rig.disconnect()
        rig.clock.advance(20 * MIN)
        for _ in range(2):  # while it is down, and after
            assert await self._start(rig, lost - MIN) == value_at(last)
            assert await self._start(rig, lost + MIN) is None
            await rig.live()

    async def test_after_a_subscription_that_ended_nothing_says_how_long_it_held(self, rig):
        """No outage was noted: the channel was not subscribed for a while, and lost its connection later."""
        ring = PerPVRing(max_points=100)
        no_alarm = AlarmSeverity.NO_ALARM
        ring.append(StoredSample(NOW, 1.0, no_alarm, "live", NOW, True), NOW)
        ring.append(StoredSample(NOW + HOUR, 2.0, no_alarm, "live", NOW + HOUR, True), NOW + HOUR)
        ring.open_outage(NOW + 2 * HOUR)
        assert ring.value_before(NOW + MIN) is None
        assert ring.value_before(NOW + 90 * MIN).value == 2.0
        assert ring.value_before(NOW + 3 * HOUR) is None


class TestAClockThatWasNotSet:
    """A record nobody processed since its IOC started has a time stamp of 1990; its value may be new.

    It is stored at the time it was received.
    """

    async def _curve(self, rig: Rig, t0: int, t1: int, *, live: bool = False) -> list[tuple[int, float]]:
        window = await rig.source.read_aligned(["SP"], t0, t1, align="last", index="union", live=live)
        return list(zip(window.ts_ns.tolist(), window.arrays["SP"].tolist()))

    async def test_does_not_stand_for_the_past(self, rig):
        """A readout subscribed the channel first, then a formula asks for a period in the past."""
        await rig.send("SP", BOOT, frame="initial")
        await rig.live("RB")
        for period in (PAST, EARLIER, PAST):
            assert await rig.read(*period, "SP") == expected(*period)
            window = await rig.source.read_aligned(["RB", "SP"], *period, align="last", index="union")
            assert window.arrays["SP"].tolist() == [value_at(ts) for ts in expected(*period)]

    async def test_counts_from_its_receipt_on(self, rig):
        old = NOW - 50 * HOUR
        rig.archive.changes["SP"] = [old]
        await rig.send("SP", BOOT, frame="initial")
        for update in range(60):
            now = rig.clock.now_ns()
            received = [(NOW, value_at(BOOT))] if now - 5 * MIN < NOW else []
            start = value_at(old if received else BOOT)
            if now - 5 * MIN != NOW:
                assert await self._curve(rig, now - 5 * MIN, now, live=True) == [(now - 5 * MIN, start), *received]
            await rig.live("OTHER")
        assert rig.reads() == 1
        assert await self._curve(rig, *PAST) == [(PAST[0], value_at(old))]

    async def test_without_an_archived_value_the_curve_begins_with_the_receipt(self, rig):
        rig.archive.changes["SP"] = []
        await rig.send("SP", BOOT, frame="initial")
        rig.clock.advance(MIN)
        assert await self._curve(rig, NOW - HOUR, NOW + MIN) == [(NOW, value_at(BOOT))]
        assert await self._curve(rig, *PAST) == []

    async def test_received_while_the_archive_is_read(self, rig):
        fetch = rig.archive.fetch_window

        async def fetch_and_receive(pv, *args, **kwargs):
            samples = await fetch(pv, *args, **kwargs)
            if not rig.buffer.ring_count(pv):
                rig.clock.advance(S)
                await rig.send(pv, BOOT, frame="initial")
            return samples

        rig.source._fetch_window = fetch_and_receive
        assert await rig.read_to_now(NOW - HOUR, "SP") == expected(NOW - HOUR, NOW)
        for _ in range(10):
            now = rig.clock.now_ns()
            samples = [(ts, value_at(ts)) for ts in expected(NOW - HOUR, NOW)]
            assert await self._curve(rig, NOW - HOUR, now, live=True) == [*samples, (NOW + S, value_at(BOOT))]
            await rig.live("OTHER")
        assert rig.reads() == 1

    async def test_after_an_archive_that_had_nothing(self, rig):
        """The ring knows of an empty period, and then of a value: an earlier period is still read."""
        rig.archive.changes["SP"] = [NOW - 5 * HOUR]
        await rig.source.read_aligned(["SP"], NOW - HOUR, NOW, align="last", index="grid", grid_dt_ns=MIN)
        await rig.buffer.drop("SP")
        rig.archive.changes["SP"] = []
        await rig.read_to_now(NOW - HOUR, "SP")
        rig.archive.changes["SP"] = [NOW - 5 * HOUR]
        await rig.send("SP", BOOT, frame="initial")
        assert await rig.read(NOW - 6 * HOUR, NOW - 4 * HOUR, "SP") == [NOW - 5 * HOUR]

    @pytest.mark.parametrize("skew_ns", [0, -30_000_000])
    async def test_ends_with_the_first_time_stamp(self, rig, skew_ns):
        """The record is processed right after it was connected; the clock of its IOC is a little behind."""
        await rig.send("SP", BOOT, frame="initial")
        processed = NOW + skew_ns
        rig.archive.changes["SP"] = [processed]
        await rig.send("SP", processed)
        await rig.live("OTHER", seconds=300)
        assert (await self._curve(rig, NOW - HOUR, rig.clock.now_ns()))[-1] == (processed, value_at(processed))
        assert await self._curve(rig, NOW + MIN, NOW + 2 * MIN) == [(NOW + MIN, value_at(processed))]

    async def test_and_a_connection_lost_later(self, rig):
        """The outage is a gap from the receipt on, also when the record still has no time stamp after it."""
        await rig.send("P", BOOT, frame="initial")
        await rig.source.read_aligned(["P"], NOW - HOUR, NOW, align="last", index="union", live=True)
        rig.clock.advance(MIN)
        for reconnect in (BOOT, BOOT + S, None):
            await rig.disconnect()
            rig.clock.advance(10 * MIN)
            await rig.send("P", reconnect or rig.clock.now_ns())
            await rig.live("OTHER", seconds=300)
        end = rig.clock.now_ns()
        ring = rig.buffer._store.get("P")
        assert [gap.to_ns for gap in ring._gaps] == sorted(gap.to_ns for gap in ring._gaps)
        window = await rig.source.read_aligned(["P"], NOW - HOUR, end, align="last", index="union")
        curve = dict(zip(window.ts_ns.tolist(), window.arrays["P"].tolist()))
        for start, minutes in ((NOW + 16 * MIN, 10), (NOW + 31 * MIN, 10)):
            for ts in expected(start + S, start + minutes * MIN - S):
                assert curve[ts] == value_at(ts)

    @pytest.mark.parametrize("max_points", [20, 100_000])
    async def test_of_an_ioc_that_goes_on_without_one(self, max_points):
        """Every sample counts from its receipt on, and a full ring does not read on every update."""
        rig = Rig(max_points=max_points)
        received = {}
        for update in range(120):
            ts = BOOT + update * STEP
            received[rig.clock.now_ns()] = value_at(ts)
            await rig.send("SP", ts, frame="diff" if update else "initial")
            curve = await self._curve(rig, NOW - 10 * MIN, rig.clock.now_ns(), live=True)
            assert curve[-min(update + 1, max_points) :] == list(received.items())[-max_points:]
            rig.clock.advance(STEP)
        assert rig.reads() <= 2
        end = rig.clock.now_ns()
        curve = dict(await self._curve(rig, NOW - HOUR, end))
        assert set(expected(NOW - HOUR, NOW - 1)) <= curve.keys()
        assert [curve[ts] for ts in list(received)[-10:]] == list(received.values())[-10:]

    async def test_has_the_time_of_its_receipt_for_every_reader(self, rig):
        rig.archive.changes["SP"] = []
        await rig.send("SP", BOOT, frame="initial")
        await self._curve(rig, NOW - HOUR, NOW)
        assert (await rig.buffer.read_latest("SP")).ts_ns == NOW
        assert rig.source.last_at_or_before("SP", NOW - 1) is None
        assert rig.source.last_at_or_before("SP", NOW).ts_ns == NOW
        assert rig.source.ring_slice("SP", NOW).ts_ns.tolist() == [NOW]
        assert [record.ts_ns for record in rig.source.samples_since("SP", 0)] == [NOW]

    @pytest.mark.parametrize("live", [True, False])
    @pytest.mark.parametrize("readout", [True, False])
    @pytest.mark.parametrize("opened", ["before", "after"])
    async def test_after_a_restart_of_the_ioc_the_curve_goes_on_with_it(self, rig, live, readout, opened):
        """A setpoint is 0 since the restart, and nobody has processed it."""
        old = NOW - 50 * HOUR
        rig.archive.changes["SP"] = [old]
        if readout:
            await rig.buffer.seed("SP", [], max_points=1)
            await rig.send("SP", old, frame="initial")
        if opened == "before":
            await self._curve(rig, NOW - HOUR, NOW, live=True)
            await rig.send("SP", old, frame="initial")
        rig.clock.advance(10 * MIN)
        if opened == "before" or readout:
            await rig.disconnect("SP")
            rig.clock.advance(2 * MIN)
            await rig.send("SP", BOOT, value=0.0)
        else:
            await self._curve(rig, NOW - HOUR, rig.clock.now_ns(), live=True)
            await rig.send("SP", BOOT, frame="initial", value=0.0)
        received = rig.clock.now_ns()
        rig.clock.advance(20 * MIN)
        now = rig.clock.now_ns()
        assert await self._curve(rig, now - HOUR, now, live=live) == [(now - HOUR, value_at(old)), (received, 0.0)]
        latest = await rig.source.read_latest("SP")
        assert (latest.value, latest.ts_ns) == (0.0, received)
        rig.reads()
        for _ in range(60):
            rig.clock.advance(S)
            now = rig.clock.now_ns()
            await self._curve(rig, now - HOUR, now, live=True)
        assert rig.reads() <= 1

    @pytest.mark.parametrize("ends", ["live", "now", "past"])
    async def test_the_outage_before_it_is_read(self, rig, ends):
        await rig.read_to_now(NOW - HOUR)
        await rig.live(seconds=300)
        await rig.disconnect()
        rig.clock.advance(30 * MIN)
        await rig.send("P", BOOT, value=value_at(rig.clock.now_ns()))
        await rig.live(seconds=300)
        now = rig.clock.now_ns()
        t0, t1 = now - 50 * MIN, now - 2 * MIN if ends == "past" else now
        assert await rig.read(t0, t1, live=ends == "live") == expected(t0, t1)

    async def test_a_newest_sample_from_a_clock_that_is_ahead_does_not_hold_it_back(self, rig):
        await rig.send("SP", NOW + 5 * S, frame="initial")
        rig.clock.advance(2 * S)
        await rig.disconnect("SP")
        await rig.send("SP", BOOT, value=0.0)
        assert (await rig.source.read_latest("SP")).value == 0.0
        rig.clock.advance(MIN)
        assert (await self._curve(rig, NOW - HOUR, NOW + MIN))[-1] == (NOW + 5 * S + 1, 0.0)

    async def test_a_time_stamp_older_than_the_receipt_takes_its_place(self, rig):
        """Two such values, a lost connection that is read meanwhile, and then a clock that is behind."""
        await rig.live(seconds=300)
        await rig.disconnect()
        rig.clock.advance(10 * MIN)
        await rig.send("P", BOOT, value=value_at(rig.clock.now_ns()))
        rig.clock.advance(S)
        await rig.send("P", BOOT + 1, value=value_at(rig.clock.now_ns()))
        received = rig.clock.now_ns()
        await rig.disconnect()
        rig.clock.advance(5 * MIN)
        await rig.read_to_now(NOW - HOUR)
        rig.archive.changes["P"] = [*expected(NOW - 2 * HOUR, received), received - 2 * S]
        await rig.send("P", received - 2 * S)
        now = rig.clock.now_ns()
        curve = [*expected(NOW - HOUR, received - 2 * S), received - 2 * S]
        for live in (False, True, False):
            assert await rig.read(NOW - HOUR, now, live=live) == curve
        assert (await rig.source.read_latest("P")).ts_ns == received - 2 * S

    async def test_a_time_stamp_older_than_the_last_one_does_not(self, rig):
        await rig.live()
        await rig.send("P", BOOT, value=0.0)
        await rig.send("P", NOW - HOUR)
        assert (await rig.source.read_latest("P")).value == 0.0

    @pytest.mark.parametrize("stamped_s", [-1, -20 * 60], ids=["in the period", "before it"])
    @pytest.mark.parametrize("reading", ["itself", "another channel"])
    async def test_replaced_during_the_read_it_is_not_in_the_answer(self, rig, reading, stamped_s):
        """A real, older time stamp arrives while the archive is read. The answer has that one only."""
        rig.archive.changes["SP"] = [NOW - 50 * HOUR]
        await rig.send("SP", BOOT, frame="initial", value=1.0)
        t0 = NOW - 10 * MIN
        pvs = ["SP"]
        if reading == "another channel":  # SP's ring holds the period, so its samples are copied and not read
            await self._curve(rig, NOW - HOUR, NOW)
            pvs = ["RB", "SP"]

        async def processed():
            await rig.send("SP", NOW + stamped_s * S, value=2.0)

        _while_read(rig, processed)
        for _ in range(2):  # the second answer comes from the ring as it is by then
            window = await rig.source.read_aligned(pvs, t0, NOW, align="last", index="union")
            curve = dict(zip(window.ts_ns.tolist(), window.arrays["SP"].tolist()))
            assert curve[t0] == (value_at(NOW - 50 * HOUR) if stamped_s == -1 else 2.0)
            assert curve[max(curve)] == 2.0
            assert 1.0 not in curve.values()


async def test_memory_that_runs_out_during_the_read_does_not_cut_a_fixed_period():
    """A live formula gets what the ring keeps, and does not read again on every update."""
    rig = Rig(global_bytes_max=BYTES_PER_SAMPLE * 200)
    rig.buffer.pin(["P"], holder="table")
    await rig.live(seconds=100)
    for _ in range(3):
        assert await rig.read(*PAST) == expected(*PAST)
    rig.reads()
    for _ in range(5):
        await rig.live()
        await rig.read_to_now(PAST[0])
    assert rig.reads() == 0


async def test_a_readout_that_opens_while_history_is_stored_does_not_make_it_count_as_whole():
    """P's ring keeps 60 of the samples read. Storing them evicts Q, and a readout of P opens meanwhile."""
    rig = Rig(max_points=60, global_bytes_max=BYTES_PER_SAMPLE * 100)

    async def open_readout(pvs):
        await rig.buffer.seed("P", [], max_points=1)

    rig.buffer._eviction._on_evict = open_readout
    await rig.live("Q", seconds=500)
    now = rig.clock.now_ns()
    await rig.read_to_now(now - HOUR)
    assert rig.buffer.ring_count("Q") == 0
    assert await rig.read(now - HOUR, now) == expected(now - HOUR, now)


async def test_a_live_sample_that_arrives_while_storing_evicts_its_channel_does_not_make_it_count_as_whole():
    """P's own history is over the memory ceiling, and the ring that the live sample makes has none of it."""
    rig = Rig(global_bytes_max=BYTES_PER_SAMPLE * 100)

    async def arrive(pvs):
        rig.buffer._eviction._on_evict = None
        await rig.send("P", rig.clock.now_ns())

    rig.buffer._eviction._on_evict = arrive
    assert await rig.read(NOW - HOUR, NOW) == expected(NOW - HOUR, NOW)
    assert rig.buffer.ring_count("P") == 1
    for period in ((NOW - HOUR, NOW), PAST, (NOW - 30 * MIN, NOW - 10 * MIN)):
        assert await rig.read(*period) == expected(*period)


@pytest.mark.parametrize("readout", [False, True])
@pytest.mark.parametrize("fetched", [(NOW - HOUR, NOW), PAST])
async def test_a_ring_made_while_storing_evicts_its_channel_is_not_the_answer_to_a_live_request(readout, fetched):
    """The new ring comes from a live sample, or from a readout, which makes a small one."""
    rig = Rig(global_bytes_max=BYTES_PER_SAMPLE * 100)

    async def arrive(pvs):
        rig.buffer._eviction._on_evict = None
        if readout:
            await rig.buffer.seed("P", [], max_points=1)
        await rig.send("P", rig.clock.now_ns())

    rig.buffer._eviction._on_evict = arrive
    assert await rig.read(*fetched) == expected(*fetched)
    assert rig.buffer.ring_count("P") == 1
    with pytest.raises(PVNotBuffered):
        await rig.read_to_now(NOW - HOUR)


async def test_a_ring_that_is_cut_then_dropped_while_storing_does_not_pass_for_the_cut_one():
    """The last subscriber leaves while storing waits, another eviction drops the cut ring, and a readout opens."""
    rig = Rig(global_bytes_max=BYTES_PER_SAMPLE * 100)
    rig.buffer.pin(["P"], holder="formula")
    await rig.live("Q")

    async def leave(pvs):
        rig.buffer._eviction._on_evict = None
        assert rig.buffer.ring_count("P") == 10
        rig.buffer.unpin("formula")
        await rig.buffer.seed("R", await rig.archive.fetch_window("R", NOW - HOUR, NOW))
        assert rig.buffer.ring_count("P") == 0
        await rig.buffer.seed("P", [], max_points=1)
        await rig.send("P", rig.clock.now_ns())

    rig.buffer._eviction._on_evict = leave
    now = rig.clock.now_ns()
    assert await rig.read(now - HOUR, now) == expected(now - HOUR, now)
    assert rig.buffer.ring_count("P") == 1
    with pytest.raises(PVNotBuffered):
        await rig.read_to_now(now - HOUR)


async def _evicted_by_another_channel() -> Rig:
    """Q's history does not fit beside P's, so storing it drops P's ring. Q is then gone, and there is room again."""
    rig = Rig(global_bytes_max=BYTES_PER_SAMPLE * 400)
    await rig.read_to_now(NOW - HOUR)
    await rig.read_to_now(NOW - HOUR, "Q")
    assert rig.buffer.ring_count("P") == 0
    await rig.buffer.drop("Q")
    rig.subscribed.clear()
    rig.reads()
    return rig


async def test_a_ring_that_a_readout_makes_after_an_eviction_is_not_the_answer_to_a_live_request():
    """The history may not be read again within the minute: an error until then, not the live samples alone."""
    rig = await _evicted_by_another_channel()
    await rig.buffer.seed("P", [], max_points=1)
    for _ in range(5):
        await rig.live()
        with pytest.raises(PVNotBuffered):
            await rig.read_to_now(NOW - HOUR)
    assert rig.buffer.ring_count("P") == 1
    assert rig.reads() == 0
    now = rig.clock.now_ns()
    assert await rig.read(now - HOUR, now) == expected(now - HOUR, now)
    rig.clock.advance(MIN)
    rig.reads()
    for _ in range(5):
        await rig.live()
        assert await rig.read_to_now(NOW - HOUR) == expected(NOW - HOUR, rig.clock.now_ns())
    assert rig.reads() <= 2


async def test_a_live_formula_that_starts_after_an_eviction_gets_its_history_without_a_new_value(monkeypatch):
    """The channel does not change again: only the retry of the error brings the curve."""
    rig = await _evicted_by_another_channel()
    rig.archive.changes["P"] = expected(NOW - 2 * HOUR, NOW)
    monkeypatch.setattr("canopy.formula_engine.services.formula_service.time.time_ns", rig.clock.now_ns)
    frames: list[dict] = []

    async def send(frame):
        frames.append(frame)

    async def subscribe(pvs):
        if "P" not in rig.subscribed:
            await rig._subscribe(pvs)
            await rig.send("P", NOW, frame="initial")

    async def until_a_frame():
        for _ in range(300):
            if frames:
                return
            await asyncio.sleep(0.01)
        raise AssertionError("no frame")

    rig.source._subscribe_live = subscribe
    manager = SubscriptionManager(
        formula_service=service_of(rig),
        on_change_fn=rig.notifier.subscribe,
        subscribe_live_fn=subscribe,
        subscribe_latest_fn=subscribe,
        input_wait_notify_s=0,
    )
    spec = FormulaSpec(kind="timeseries", expression="{x}", bindings={"x": "P"})
    try:
        await manager.add_subscription("c", "s", spec, NOW - HOUR, 0, send)
        await until_a_frame()
        assert [(frame["type"], frame.get("code")) for frame in frames] == [("error", ErrorCode.PV_NOT_BUFFERED.value)]
        assert frames[0]["retryable"] is True
        assert rig.reads() == 0
        frames.clear()
        rig.clock.advance(MIN)
        await until_a_frame()
    finally:
        await manager.shutdown()
    assert frames[0]["type"] == "result"
    assert frames[0]["data"]["timeseries"]["tsNs"] == expected(NOW - HOUR, NOW)


async def test_channels_that_do_not_fit_together_are_not_read_on_every_update():
    """Storing the history of one evicts the other: each is read at most once a minute."""
    rig = Rig(global_bytes_max=BYTES_PER_SAMPLE * 100)
    for _ in range(60):
        await rig.live("A", "B")
        now = rig.clock.now_ns()
        try:
            await rig.source.read_aligned(["A", "B"], now - 10 * MIN, now, align="last", index="union", live=True)
        except PVNotBuffered:
            pass
    assert len({t1 for _, _, t1 in rig.archive.reads}) <= 22


def _while_read(rig: Rig, happens) -> None:
    """``happens`` once, while the archive answers the next request."""
    fetch = rig.archive.fetch_window

    async def fetch_window(pv, *args, **kwargs):
        rig.source._fetch_window = fetch
        samples = await fetch(pv, *args, **kwargs)
        await happens()
        return samples

    rig.source._fetch_window = fetch_window


async def test_live_samples_trimmed_during_the_read_leave_no_hole():
    """The ring fills up and loses an outage with all its samples: what is read no longer joins on."""
    rig = Rig(max_points=60)
    await rig.live(seconds=50)
    await rig.disconnect()
    rig.clock.advance(5 * MIN)
    await rig.live(seconds=50)
    await rig.read_to_now(NOW)
    _while_read(rig, lambda: rig.live(seconds=250))
    now = rig.clock.now_ns()
    assert await rig.read(NOW - HOUR, now) == expected(NOW - HOUR, now)
    now = rig.clock.now_ns()
    assert await rig.read(NOW - HOUR, now) == expected(NOW - HOUR, now)


@pytest.mark.parametrize("has_ring", [False, True])
async def test_a_ring_dropped_during_the_read_is_not_filled(rig, has_ring):
    """Its live feed is gone with it: a filled ring would stand still and count as fed."""

    async def drop():
        rig.subscribed.clear()
        await rig.buffer.drop("P")

    if has_ring:
        await rig.live()
    _while_read(rig, drop)
    with pytest.raises(PVNotBuffered):
        await rig.read_to_now(NOW - HOUR)
    assert not rig.buffer.is_provisioned("P")
    await rig.read_to_now(NOW - HOUR)
    assert rig.subscribed == ["P"]


async def test_a_connection_that_comes_back_while_an_earlier_part_is_read(rig):
    """The part read ends long before the outage: the outage is still to be read."""
    await rig.read_to_now(NOW - HOUR)
    await rig.live()
    await rig.buffer.drop("P")
    await rig.disconnect()
    await rig.read(NOW - HOUR, rig.clock.now_ns())
    rig.clock.advance(90 * S)

    async def back():
        rig.clock.advance(90 * S)
        await rig.live()

    _while_read(rig, back)
    await rig.read_to_now(NOW - 2 * HOUR)
    for live in (True, False):
        now = rig.clock.now_ns()
        assert await rig.read(NOW - 2 * HOUR, now, live=live) == expected(NOW - 2 * HOUR, now)
        await rig.live()


async def test_a_live_sample_that_evicts_its_own_channel_is_not_kept():
    """Its subscription is released: a new ring with only this sample would count as fed from then on."""
    rig = Rig(global_bytes_max=BYTES_PER_SAMPLE * 30)
    released: list[str] = []

    async def release(pvs):
        released.extend(pvs)

    rig.buffer._eviction._on_evict = release
    await rig.live(seconds=320)
    assert released == ["P"]
    assert rig.buffer.ring_count("P") == 0
    rig.clock.advance(5 * MIN)
    now = rig.clock.now_ns()
    assert await rig.read(now - 4 * MIN, now) == expected(now - 4 * MIN, now)


@pytest.mark.parametrize("live", [False, True])
async def test_a_channel_without_room_is_an_error_and_no_empty_curve(rig, live):
    """Eviction dropped B's ring; a readout creates it again while the archive is read for A."""
    rig.buffer.defer_provision("B", Deferral(NOW + MIN, "no_room"))
    fetch = rig.archive.fetch_window

    async def fetch_and_create(pv, *args, **kwargs):
        await rig.buffer.seed("B", [], max_points=1)
        return await fetch(pv, *args, **kwargs)

    rig.source._fetch_window = fetch_and_create
    period = (NOW - HOUR, NOW) if live else PAST
    for pvs in (["B", "A"], ["A", "B"]) if live else (["B", "A"],):
        with pytest.raises(PVNotBuffered):
            await rig.source.read_aligned(pvs, *period, align="last", index="union", live=live)


@pytest.mark.parametrize("seed", range(6))
async def test_any_order_of_requests_outages_and_faults(seed):
    """Every curve is whole up to what the archive cannot have yet, or the request is an error."""
    rng = random.Random(seed)
    rig = Rig(max_points=rng.choice([60, 300, 100_000]), lag_ns=rng.choice([0, 20]) * S)
    names = ["A", "B", "C"]
    sp = NOW - 60 * HOUR
    rig.archive.changes["SP"] = [sp]
    down: set[str] = set()
    fetch = rig.archive.fetch_window

    async def slow(pv, *args, **kwargs):
        for _ in range(rng.randrange(4)):
            await asyncio.sleep(0)
        return await fetch(pv, *args, **kwargs)

    rig.source._fetch_window = slow
    fixed = 0

    async def one():
        nonlocal fixed
        pvs = [*rng.sample(names, rng.randint(1, 3)), "SP"]
        now = rig.clock.now_ns()
        t0 = now - rng.randint(3, 400) * MIN
        follows = rng.random() < 0.5
        t1 = now if follows else rng.randint(t0, now - 2 * MIN)
        live = follows and rng.random() < 0.5
        try:
            window = await rig.source.read_aligned(pvs, t0, t1, align="last", index="union", live=live)
        except HistoryUnavailable:
            return
        # A formula that follows now may lack what a lost connection has not delivered yet.
        t1 = now - 4 * MIN if follows else t1
        if (live and rig.buffer.max_points < 1000) or (follows and rig.archive.lag_ns) or t1 < t0:
            return
        ts = [t for t in window.ts_ns.tolist() if t <= t1]
        for pv in pvs:
            values = window.arrays[pv].tolist()[: len(ts)]
            assert values == [value_at(sp if pv == "SP" else t) for t in ts], (pv, now - t0, now - t1, follows, live)
        assert ts == sorted({t0, *expected(t0, t1)}), (now - t0, now - t1, follows, live)
        fixed += 1

    for _ in range(150):
        rig.archive.fails = rng.random() < 0.1
        await asyncio.gather(*(one() for _ in range(rng.randint(1, 4))))
        for pv in names:
            if pv not in down and rng.random() < 0.05:
                down.add(pv)
                await rig.disconnect(pv)
        up = [pv for pv in names if pv not in down or rng.random() < 0.2]
        down -= set(up)
        if up:
            await rig.live(*up, seconds=rng.choice([10, 30, 300]))
        else:
            rig.clock.advance(MIN)
    assert fixed > 50

    # Whatever state that left behind: a live formula settles and reads the archive no more.
    # In a full ring an outage gets older until the ring no longer reaches back to it: one read more.
    rig.archive.fails = False
    await rig.live(*names, seconds=70)
    t0 = rig.clock.now_ns() - 5 * HOUR
    pvs = [*names, "SP"]
    for update in range(40):
        await rig.live(*names)
        if update == 10:
            rig.reads()
        now = rig.clock.now_ns()
        window = await rig.source.read_aligned(pvs, t0, now, align="last", index="union", live=True)
        if rig.buffer.max_points > 1000 and not rig.archive.lag_ns and update >= 10:
            assert window.ts_ns.tolist() == expected(t0, now)
            for pv in names:
                assert window.arrays[pv].tolist() == [value_at(ts) for ts in expected(t0, now)]
    assert rig.reads() <= (0 if rig.buffer.max_points > 1000 else len(names))
