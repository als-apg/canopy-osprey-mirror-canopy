"""History reads from many random starting states and in many random orders, always the same ones for a seed.

Two promises: a live formula does not read the archive on every update, whatever
state its rings are in, and a curve is whole or an error.
"""

from __future__ import annotations

import random
import asyncio

import pytest

from canopy.vole.errors import PVNotBuffered, HistoryUnavailable
from canopy.vole.buffer.ring import BYTES_PER_SAMPLE
from canopy.mole.adapters.base import LastBeforeNotSupported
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

UPDATES = 60


async def count_reads_of_live_updates(seed: int) -> None:
    """Whatever came before, about one update a minute reads a channel's archive at most."""
    rng = random.Random(seed)
    rig = Rig(
        max_points=rng.choice([60, 300, 100_000, 100_000]),
        lag_ns=rng.choice([0, 20]) * S,
        global_bytes_max=rng.choice([1_000_000_000] * 3 + [BYTES_PER_SAMPLE * 900]),
    )
    # Channel Access stamps come through a float of seconds, so a live one can be a little off the archived one.
    skew = rng.choice([0, 120, -120])
    # P always; Q goes on in any case, so that a formula of both is evaluated while P is down.
    pvs = ["P"] if rng.random() < 0.5 else ["P", "Q"]
    archive = rng.choice(["complete", "empty", "one old value", "few values"])
    rare = archive == "one old value"
    if archive != "complete":
        few = [NOW - k * 70 * MIN for k in range(40, 0, -1)]
        rig.archive.changes["P"] = {"empty": [], "one old value": [NOW - 50 * HOUR], "few values": few}[archive]
    looks_back = rng.random() < 0.75
    fetch = rig.archive.fetch_window

    read_at: list[tuple[str, int]] = []

    async def fetch_window(pv, *args, include_last_before=False, **kwargs):
        read_at.append((pv, rig.clock.now_ns()))
        if include_last_before and not looks_back:
            raise LastBeforeNotSupported("polled")
        return await fetch(pv, *args, include_last_before=include_last_before, **kwargs)

    rig.source._fetch_window = fetch_window
    if rng.random() < 0.4:
        await rig.buffer.seed("P", [], max_points=1)  # a readout
    if rng.random() < 0.4:
        rig.buffer.pin(["P"], holder="table")
    # The clock of P's IOC: set, not set until P is processed for the first time, or never set.
    clock = rng.choice(["set", "set", "set", "late", "never"])
    if clock != "set":
        await rig.send("P", BOOT, frame="initial")
    elif rare:
        await rig.send("P", NOW - 50 * HOUR + skew, frame="initial")

    def stamp() -> int:
        return BOOT + rig.clock.now_ns() - NOW if clock == "never" else rig.clock.now_ns() + skew

    down = False

    async def sample():
        rig.clock.advance(STEP)
        if not rare and not down:
            await rig.send("P", stamp())
        await rig.send("Q", rig.clock.now_ns())

    async def read(t0_ns, t1_ns, live):
        try:
            await rig.source.read_aligned(pvs, t0_ns, t1_ns, align="last", index="union", live=live)
        except (HistoryUnavailable, PVNotBuffered):
            pass

    trace = []
    for _ in range(rng.randint(0, 12)):
        now = rig.clock.now_ns()
        step = rng.choice(["past", "live", "samples", "samples", "outage", "stays down", "failed read", "at once"])
        trace.append(step)
        past = now - rng.randint(10, 600) * MIN
        if step == "past":
            await read(past, rng.randint(past, now - 2 * MIN), False)
        elif step == "live":
            await read(now - rng.choice([5, 60, 300]) * MIN, now, True)
        elif step == "failed read":
            rig.archive.fails = True
            await read(past, now, rng.random() < 0.5)
            rig.archive.fails = False
        elif step == "at once":
            await asyncio.gather(read(past, now, True), read(past, past + 5 * MIN, False), read(now - HOUR, now, True))
        elif step == "samples":
            for _ in range(rng.choice([1, 10, 70])):
                await sample()
        else:
            await rig.disconnect("P")
            rig.clock.advance(rng.choice([1, 20, 90]) * MIN)
            down = step == "stays down"
            if not down:
                if rare:
                    rig.archive.changes["P"].append(rig.clock.now_ns())
                await rig.send("P", stamp())
    if rng.random() < 0.5:
        down = False
    windows = [rng.choice([5, 60, 300]) * MIN for _ in range(rng.choice([1, 1, 2]))]
    begins = rig.clock.now_ns() if rng.random() < 0.3 else None  # a fixed start, else the window moves on
    read_at.clear()
    for _ in range(UPDATES):
        await sample()
        now = rig.clock.now_ns()
        for window in windows:
            await read((begins or now) - window, now, True)
    for pv in pvs:
        updates = len({ts for name, ts in read_at if name == pv})
        # A ring that memory pressure drops is loaded again each minute, once per window.
        assert updates <= 11 * len(windows), (
            pv,
            updates,
            archive,
            clock,
            skew,
            looks_back,
            rig.buffer.max_points,
            trace,
            windows,
        )


class World:
    """Three channels, their IOCs and the broker: A and B change every ``STEP``, SP seldom.

    It goes on while requests wait for the archive. The broker sends only what is
    subscribed. A restart of an IOC makes the time stamp 1990 until the next change.
    """

    def __init__(self, rng: random.Random) -> None:
        self.rng = rng
        self.tight = rng.random() < 0.4
        memory = BYTES_PER_SAMPLE * rng.choice([400, 1500, 4000]) if self.tight else 1_000_000_000
        self.rig = Rig(
            max_points=rng.choice([60, 300, 100_000]), global_bytes_max=memory, lag_ns=rng.choice([0, 0, 20]) * S
        )
        self.changes = self.rig.archive.changes["SP"] = [NOW - 60 * HOUR]
        self.delay_ns = rng.choice([0, 0, 2]) * S  # how far the clocks of the IOCs are behind
        self.last = {"A": NOW, "B": NOW, "SP": self.changes[0]}
        self.sent: dict[str, float] = {}
        self.subscribed: set[str] = set()
        self.down: set[str] = set()
        self.restarted = {pv for pv in self.last if rng.random() < 0.2}
        self.fetch = self.rig.archive.fetch_window
        self.rig.source._fetch_window = self.fetch_slowly
        self.rig.source._subscribe_live = self.subscribe
        self.rig.buffer._eviction._on_evict = self.release

    async def pause(self, most: int) -> None:
        for _ in range(self.rng.randrange(most)):
            await asyncio.sleep(0)

    async def fetch_slowly(self, pv, *args, **kwargs):
        await self.pause(12)
        self.rig.archive.fails = self.rng.random() < 0.05
        try:
            samples = await self.fetch(pv, *args, **kwargs)
        finally:
            self.rig.archive.fails = False
        await self.pause(12)
        return samples

    async def send(self, pv: str, frame: str = "diff") -> None:
        if pv not in self.subscribed or pv in self.down:
            return
        self.sent[pv] = value_at(self.last[pv])
        await self.rig.send(pv, BOOT if pv in self.restarted else self.last[pv], frame=frame, value=self.sent[pv])

    async def subscribe(self, pvs) -> None:
        for pv in pvs:
            if pv not in self.subscribed:
                self.subscribed.add(pv)
                if pv in self.down:
                    await self.rig.disconnect(pv)
                await self.send(pv, "initial")

    async def release(self, pvs) -> None:
        for pv in pvs:
            self.subscribed.discard(pv)
            self.sent.pop(pv, None)
            self.rig.ingest._seen.discard(pv)
            self.rig.ingest._disconnected.discard(pv)
        await asyncio.sleep(0)

    async def readout(self, pv: str) -> None:
        await self.rig.buffer.seed(pv, [], max_points=1)
        await self.subscribe([pv])

    async def change(self, *pvs: str) -> None:
        """The channels change now, and their samples arrive ``delay_ns`` later."""
        for pv in pvs:
            self.last[pv] = self.rig.clock.now_ns()
        if "SP" in pvs:
            self.changes.append(self.last["SP"])
        self.rig.clock.advance(self.delay_ns)
        for pv in pvs:
            if pv not in self.down:
                self.restarted.discard(pv)
                await self.send(pv)

    async def step(self) -> None:
        rng, clock = self.rng, self.rig.clock
        if rng.random() < 0.05:
            await self.readout(rng.choice(list(self.last)))
        if rng.random() < 0.04:  # nobody watched it any more
            pv = rng.choice(list(self.last))
            await self.rig.buffer.drop(pv)
            await self.release([pv])
        for pv in self.last:
            if pv not in self.down and rng.random() < 0.06:
                self.down.add(pv)
                if pv in self.subscribed:
                    await self.rig.disconnect(pv)
        clock.advance(4 * S)
        for pv in sorted(self.down):
            if rng.random() < 0.25:
                self.down.discard(pv)
                if rng.random() < 0.3:
                    self.restarted.add(pv)
                await self.send(pv)
        if rng.random() < 0.15:
            clock.advance(S)
            await self.change("SP")
        for _ in range(rng.choice([1, 3, 30])):
            await self.pause(2)
            clock.advance(STEP - clock.now_ns() % STEP)
            await self.change("A", "B")

    def held(self, pv: str, ts: int) -> float:
        return value_at(max(change for change in self.changes if change <= ts) if pv == "SP" else ts)

    async def request(self) -> bool:
        """One curve; True when it was compared with what it has to be."""
        rng, rig = self.rng, self.rig
        await self.pause(5)
        pvs = rng.sample(list(self.last), rng.randint(1, 3))
        now = rig.clock.now_ns()
        t0 = now - rng.randint(3, 400) * MIN + rng.choice([0, 0, 3 * S])
        follows = rng.random() < 0.6
        live = follows and rng.random() < 0.5
        t1 = now if follows else rng.randint(t0, now - 2 * MIN)
        try:
            window = await rig.source.read_aligned(pvs, t0, t1, align="last", index="union", live=live)
        except (HistoryUnavailable, PVNotBuffered):
            return False
        # A formula that follows now may lack what a lost connection has not delivered yet, or the archive not received.
        end = now - 4 * MIN if follows else t1
        short = live and (self.tight or rig.buffer.max_points < 1000)
        if short or (follows and rig.archive.lag_ns) or end < t0:
            return False
        ts = [t for t in window.ts_ns.tolist() if t <= end]
        what = (pvs, (now - t0) / MIN, (now - t1) / MIN, "live" if live else "fixed")
        want = {t0}
        for pv in pvs:
            want |= {t for t in self.changes if t0 <= t <= end} if pv == "SP" else set(expected(t0, end))
        # There can be more: a value without a time stamp is one at its receipt.
        lost = [(now - t) / MIN for t in sorted(want - set(ts))]
        assert not lost and ts == sorted(ts), (what, "lost", len(lost), lost[:3])
        for pv in pvs:
            values = window.arrays[pv].tolist()
            wrong = [((now - t) / MIN, v, self.held(pv, t)) for t, v in zip(ts, values) if v != self.held(pv, t)]
            assert not wrong, (what, "wrong", pv, len(wrong), wrong[:3])
        return True


async def check_random_order(seed: int) -> None:
    """Up to five requests at once, some cancelled, while the world goes on. Fixed periods are whole in any memory."""
    rng = random.Random(seed)
    world = World(rng)
    rig = world.rig
    if rng.random() < 0.5:
        await world.readout(rng.choice(["A", "B", "SP"]))
    if rng.random() < 0.3:
        rig.buffer.pin([rng.choice(["A", "B", "SP"])], holder="table")
    checked = 0
    for _ in range(100):
        requests = [asyncio.create_task(world.request()) for _ in range(rng.randint(1, 5))]
        meanwhile = [asyncio.create_task(world.step())] if rng.random() < 0.5 else []
        if rng.random() < 0.1:
            await asyncio.sleep(0)
            requests[0].cancel()
        for outcome in await asyncio.gather(*requests, *meanwhile, return_exceptions=True):
            if isinstance(outcome, BaseException) and not isinstance(outcome, asyncio.CancelledError):
                raise outcome
            checked += outcome is True
        await world.step()
        for pv, value in world.sent.items():
            latest = rig.buffer.read_latest_sync(pv)
            if latest is not None and latest.source == "live":
                assert latest.value == value, ("latest", pv, latest, value)
    assert checked > 5

    # Whatever state that left behind: a live formula does not read the archive on every update.
    world.down.clear()
    read_at: dict[str, set[int]] = {pv: set() for pv in world.last}
    t0 = rig.clock.now_ns() - rng.choice([5, 60, 300]) * MIN

    async def fetch(pv, *args, **kwargs):
        read_at[pv].add(rig.clock.now_ns())
        return await world.fetch(pv, *args, **kwargs)

    rig.source._fetch_window = fetch
    for _ in range(UPDATES):
        rig.clock.advance(STEP)
        await world.change("A", "B")
        try:
            await rig.source.read_aligned(
                ["A", "B", "SP"], t0, rig.clock.now_ns(), align="last", index="union", live=True
            )
        except (HistoryUnavailable, PVNotBuffered):
            pass
    assert max(map(len, read_at.values())) <= 13, {pv: len(times) for pv, times in read_at.items()}


@pytest.mark.parametrize("seeds", [range(start, start + 50) for start in range(0, 200, 50)], ids=str)
async def test_a_live_formula_does_not_read_the_archive_on_every_update(seeds):
    for seed in seeds:
        try:
            await count_reads_of_live_updates(seed)
        except AssertionError as exc:
            raise AssertionError(f"seed {seed}: {exc}") from exc


@pytest.mark.parametrize("seed", range(12))
async def test_every_curve_is_whole_or_an_error(seed):
    await check_random_order(seed)
