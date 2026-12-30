"""PVBroker keep-warm grace: a PV whose last subscriber left stays monitored for a while.

Within ``monitor_grace_seconds`` the monitor keeps running and the cache stays
current, so a client returning to a screen is answered from cache without a new
monitor or describe. After the grace period the PV is released as before.
"""

import asyncio

import pytest

from tests.conftest import wait_for
from canopy.hare.config import HareConfig
from tests.canopy.hare.conftest import FakeWebSocket, settle, _FakeSub
from canopy.hare.services.broker import PVBroker


def _count_calls(connector, method: str) -> list[str]:
    original = getattr(connector, method)
    calls: list[str] = []

    async def wrapped(pv, *args, **kwargs):
        calls.append(pv)
        return await original(pv, *args, **kwargs)

    setattr(connector, method, wrapped)
    return calls


def _initial_values(ws: FakeWebSocket, pv: str) -> list[dict]:
    return [m["data"][pv] for m in ws.sent if m["type"] == "initial" and pv in m["data"]]


async def test_resubscribe_within_grace_is_served_from_cache(fake_connector):
    broker = PVBroker(fake_connector, HareConfig(monitor_grace_seconds=5.0))
    monitors = _count_calls(fake_connector, "subscribe")
    describes = _count_calls(fake_connector, "describe")
    ws = FakeWebSocket()
    broker.add_client("c1", ws)
    await broker.subscribe("c1", ["LIVE:1"])
    await settle(broker)
    await broker.unsubscribe("c1", ["LIVE:1"])

    assert "LIVE:1" in fake_connector.callbacks
    assert "LIVE:1" in broker._latest
    assert broker.status()["warm_monitors"] == 1

    before = len(ws.sent)
    await broker.subscribe("c1", ["LIVE:1"])
    (initial,) = [m for m in ws.sent[before:] if m["type"] == "initial"]
    assert initial["data"]["LIVE:1"]["connected"] is True
    assert initial["meta"]["LIVE:1"]["units"] == "mm"
    assert monitors == ["LIVE:1"]
    assert describes == ["LIVE:1"]
    assert broker.status()["warm_monitors"] == 0
    await broker.stop()


async def test_monitor_values_keep_flowing_into_the_cache_during_grace(fake_connector):
    broker = PVBroker(fake_connector, HareConfig(monitor_grace_seconds=5.0))
    ws = FakeWebSocket()
    broker.add_client("c1", ws)
    await broker.subscribe("c1", ["LIVE:1"])
    await settle(broker)
    await broker.unsubscribe("c1", ["LIVE:1"])

    fake_connector.emit("LIVE:1", 7.0, ts=50)
    before = len(ws.sent)
    await settle(broker)
    # Nobody is subscribed, so nothing is sent ...
    assert ws.sent[before:] == []
    # ... but a returning subscriber gets the fresh value.
    await broker.subscribe("c1", ["LIVE:1"])
    assert _initial_values(ws, "LIVE:1")[-1]["value"] == 7.0
    await broker.stop()


async def test_a_pv_is_released_once_its_grace_has_passed(fake_connector):
    broker = PVBroker(fake_connector, HareConfig(monitor_grace_seconds=0.1))
    broker.add_client("c1", FakeWebSocket())
    await broker.subscribe("c1", ["LIVE:1"])
    await settle(broker)
    await broker.unsubscribe("c1", ["LIVE:1"])

    assert await wait_for(lambda: "LIVE:1" not in fake_connector.callbacks, timeout=3.0)
    assert "LIVE:1" not in broker._latest
    assert "LIVE:1" not in broker._meta
    assert "LIVE:1" not in broker._seed_locks
    assert broker.status()["active_monitors"] == 0
    assert broker.status()["warm_monitors"] == 0
    await broker.stop()


async def test_a_client_that_disconnects_leaves_its_pvs_warm(fake_connector):
    broker = PVBroker(fake_connector, HareConfig(monitor_grace_seconds=5.0))
    monitors = _count_calls(fake_connector, "subscribe")
    broker.add_client("c1", FakeWebSocket())
    await broker.subscribe("c1", ["LIVE:1"])
    await settle(broker)

    await broker.remove_client("c1")
    assert "LIVE:1" in fake_connector.callbacks

    broker.add_client("c2", FakeWebSocket())
    await broker.subscribe("c2", ["LIVE:1"])
    assert monitors == ["LIVE:1"]
    await broker.stop()


async def test_resubscribe_cancels_the_pending_release(fake_connector):
    broker = PVBroker(fake_connector, HareConfig(monitor_grace_seconds=0.1))
    broker.add_client("c1", FakeWebSocket())
    await broker.subscribe("c1", ["LIVE:1"])
    await settle(broker)
    await broker.unsubscribe("c1", ["LIVE:1"])
    await broker.subscribe("c1", ["LIVE:1"])

    await asyncio.sleep(0.25)
    assert "LIVE:1" in fake_connector.callbacks
    assert "LIVE:1" in broker._latest
    await broker.stop()


async def test_stop_closes_monitors_still_in_grace(fake_connector):
    broker = PVBroker(fake_connector, HareConfig(monitor_grace_seconds=60.0))
    broker.add_client("c1", FakeWebSocket())
    await broker.subscribe("c1", ["LIVE:1"])
    await broker.unsubscribe("c1", ["LIVE:1"])

    await broker.stop()
    assert "LIVE:1" not in fake_connector.callbacks
    assert not broker._grace


async def test_a_release_after_stop_is_not_kept_warm(fake_connector):
    """A client removed after stop() (a WebSocket handler finishing late) leaves no grace task behind."""
    broker = PVBroker(fake_connector, HareConfig(monitor_grace_seconds=60.0))
    broker.add_client("c1", FakeWebSocket())
    await broker.subscribe("c1", ["LIVE:1"])
    await broker.stop()

    await broker.remove_client("c1")
    assert not broker._grace
    assert "LIVE:1" not in broker._seed_locks


async def test_zero_grace_releases_at_once(fake_connector):
    broker = PVBroker(fake_connector, HareConfig(monitor_grace_seconds=0))
    broker.add_client("c1", FakeWebSocket())
    await broker.subscribe("c1", ["LIVE:1"])
    await broker.unsubscribe("c1", ["LIVE:1"])
    assert "LIVE:1" not in fake_connector.callbacks
    assert not broker._grace
    await broker.stop()


@pytest.mark.parametrize("grace", [0, 0.05], ids=["at once", "after the grace period"])
async def test_pvs_subscribed_again_while_their_monitors_close_stay_live(fake_connector, monkeypatch, grace):
    """The release that waits for an old monitor leaves alone what a new subscribe set up."""
    pvs = ["LIVE:1", "LIVE:2"]
    closing, closed = asyncio.Event(), asyncio.Event()

    async def slow_close(self):
        closing.set()
        await closed.wait()

    monkeypatch.setattr(_FakeSub, "close", slow_close)
    broker = PVBroker(fake_connector, HareConfig(monitor_grace_seconds=grace))
    broker.add_client("c1", FakeWebSocket())
    await broker.subscribe("c1", pvs)
    await settle(broker)
    release = asyncio.create_task(broker.unsubscribe("c1", pvs))
    await asyncio.sleep(0)
    releases = [release, *broker._grace.values()]
    async with asyncio.timeout(5):
        await closing.wait()

    ws = FakeWebSocket()
    broker.add_client("c2", ws)
    await broker.subscribe("c2", pvs)
    await settle(broker)
    closed.set()
    await asyncio.gather(*releases)
    ws.sent.clear()

    for pv in pvs:
        fake_connector.emit(pv, 7.0)
    await settle(broker)
    assert set(broker._monitors) == set(pvs)
    assert {pv: d["value"] for m in ws.sent if m["type"] == "diff" for pv, d in m["data"].items()} == dict.fromkeys(
        pvs, 7.0
    )
    await broker.stop()


async def test_a_release_that_is_cancelled_closes_its_other_monitors(fake_connector, monkeypatch):
    """The client that let the PVs go is gone while the first of them closes."""
    close, closing = _FakeSub.close, asyncio.Event()

    async def slow_close(self):
        if self.pv == "LIVE:1":
            closing.set()
            await asyncio.Event().wait()
        await asyncio.sleep(0)
        await close(self)

    monkeypatch.setattr(_FakeSub, "close", slow_close)
    broker = PVBroker(fake_connector, HareConfig(monitor_grace_seconds=0))
    broker.add_client("c1", FakeWebSocket())
    await broker.subscribe("c1", ["LIVE:1", "LIVE:2", "LIVE:3"])
    release = asyncio.create_task(broker.unsubscribe("c1", ["LIVE:1", "LIVE:2", "LIVE:3"]))
    async with asyncio.timeout(5):
        await closing.wait()
        release.cancel()
        with pytest.raises(asyncio.CancelledError):
            await release

    assert set(fake_connector.callbacks) <= {"LIVE:1"}
    await broker.stop()


def test_the_default_keeps_monitors_warm_for_a_minute(monkeypatch):
    monkeypatch.delenv("CANOPY_HARE__MONITOR_GRACE_SECONDS")
    assert HareConfig().monitor_grace_seconds == 60.0
