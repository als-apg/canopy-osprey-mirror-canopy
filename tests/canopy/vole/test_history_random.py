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


async def check_random_order(seed: int) -> None:
    """Up to five requests at once, with outages, failed and cancelled reads, readouts and a ring that shrinks."""
    rng = random.Random(seed)
    rig = Rig(max_points=rng.choice([60, 300, 100_000]), lag_ns=rng.choice([0, 20]) * S)
    names = ["A", "B", "SP"]
    changes = rig.archive.changes["SP"] = [NOW - 60 * HOUR]
    if rng.random() < 0.5:
        for pv in rng.sample(names, 2):
            await rig.buffer.seed(pv, [], max_points=1)
    if rng.random() < 0.3:
        rig.buffer.pin(["A"], holder="table")
    if rng.random() < 0.7:
        stamp = rng.choice([changes[0], changes[0], BOOT])
        await rig.send("SP", stamp, frame="initial", value=value_at(changes[0]))
    fetch = rig.archive.fetch_window

    async def slow(pv, *args, **kwargs):
        for _ in range(rng.randrange(6)):
            await asyncio.sleep(0)
        rig.archive.fails = rng.random() < 0.05
        try:
            return await fetch(pv, *args, **kwargs)
        finally:
            rig.archive.fails = False

    rig.source._fetch_window = slow
    checked = 0

    def held(pv, ts):
        return value_at(max(change for change in changes if change <= ts) if pv == "SP" else ts)

    async def one():
        nonlocal checked
        for _ in range(rng.randrange(5)):
            await asyncio.sleep(0)
        pvs = rng.sample(names, rng.randint(1, 3))
        now = rig.clock.now_ns()
        t0 = now - rng.randint(3, 400) * MIN + rng.choice([0, 0, 3 * S])
        follows = rng.random() < 0.5
        live = follows and rng.random() < 0.5
        t1 = now if follows else rng.randint(t0, now - 2 * MIN)
        try:
            window = await rig.source.read_aligned(pvs, t0, t1, align="last", index="union", live=live)
        except (HistoryUnavailable, PVNotBuffered):
            return
        # A formula that follows now may lack what a lost connection has not delivered yet.
        end = now - 4 * MIN if follows else t1
        small = live and (rig.buffer.max_points < 1000 or ("A" in pvs and rig.buffer.is_pinned("A")))
        if small or (follows and rig.archive.lag_ns) or end < t0:
            return
        ts = [t for t in window.ts_ns.tolist() if t <= end]
        want = {t0}
        for pv in pvs:
            want |= {t for t in changes if t0 <= t <= end} if pv == "SP" else set(expected(t0, end))
        # A sample of SP whose clock was not set counts from its receipt on.
        assert set(ts) - {NOW} == want - {NOW} and ts == sorted(ts), (pvs, now - t0, now - t1, live)
        for pv in pvs:
            assert window.arrays[pv].tolist()[: len(ts)] == [held(pv, t) for t in ts], (pv, now - t0, now - t1, live)
        checked += 1

    down: set[str] = set()
    for _ in range(100):
        requests = [asyncio.create_task(one()) for _ in range(rng.randint(1, 5))]
        if rng.random() < 0.1:
            await asyncio.sleep(0)
            requests[0].cancel()
        for outcome in await asyncio.gather(*requests, return_exceptions=True):
            if isinstance(outcome, BaseException) and not isinstance(outcome, asyncio.CancelledError):
                raise outcome
        ring = rig.buffer._store.get("A")
        if ring is not None and rng.random() < 0.03:
            ring.shrink_to(10)
            ring.update_ceilings(max_points=rig.buffer.max_points)
        for pv in names:
            if pv not in down and rng.random() < 0.06:
                down.add(pv)
                await rig.disconnect(pv)
        up = [pv for pv in names if pv not in down or rng.random() < 0.2]
        back = down & set(up)
        down -= set(up)
        if rng.random() < 0.15:
            changes.append(rig.clock.now_ns())
            if "SP" in up:
                back.add("SP")
        if "SP" in back:
            await rig.send("SP", changes[-1])
        if others := [pv for pv in up if pv != "SP"]:
            await rig.live(*others, seconds=rng.choice([10, 30, 300]))
        else:
            rig.clock.advance(MIN)
    assert checked > 20


@pytest.mark.parametrize("seeds", [range(start, start + 50) for start in range(0, 200, 50)], ids=str)
async def test_a_live_formula_does_not_read_the_archive_on_every_update(seeds):
    for seed in seeds:
        try:
            await count_reads_of_live_updates(seed)
        except AssertionError as exc:
            raise AssertionError(f"seed {seed}: {exc}") from exc


@pytest.mark.parametrize("seed", range(5))
async def test_every_curve_is_whole_or_an_error(seed):
    await check_random_order(seed)
