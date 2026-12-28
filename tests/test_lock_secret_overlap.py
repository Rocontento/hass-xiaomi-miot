"""Opening the door when one of the two ways to the lock is slow, or gone."""
import asyncio
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest

from custom_components.xiaomi_miot import lock as lock_module
from custom_components.xiaomi_miot.lock import MomentaryLockEntity
from custom_components.xiaomi_miot.core.converters import MiotActionConv
from custom_components.xiaomi_miot.core.device import LOCK_LOCAL_FIRST, MiotDevice
from custom_components.xiaomi_miot.core.miot_spec import MiotResult

GET_LOCKMSG = 10
UNLOCK = 1
NEVER = 60


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(lock_module, "SECRET_HEAD_START", 0.02)
    with (
        patch.object(MomentaryLockEntity, "_async_write_ha_state"),
        patch.object(lock_module, "async_call_later", return_value=lambda: None),
    ):
        yield


@pytest.fixture
def door(make_device, load_miot_spec):
    device = make_device(load_miot_spec("xiaomi.lock.d100e.json"), model="xiaomi.lock.d100e")
    device.cloud = object()
    device.local = object()
    device.update_main_status = AsyncMock()
    conv = next(
        c for c in device.converters if c.domain == "lock" and isinstance(c, MiotActionConv)
    )
    entity = MomentaryLockEntity(device, conv)
    # As it is set up at home: the cloud goes first.
    device.props[LOCK_LOCAL_FIRST] = False
    return entity


def answers(entity, *, cloud=(0, True), local=(0, True)):
    """Each transport is (seconds until it answers a secret read, whether it works)."""
    calls, cancelled = [], []

    async def call_action(siid, aiid, params=None, **kwargs):
        via = "local" if kwargs.get("local") else "cloud"
        calls.append((aiid, via, *(params or [])))
        delay, works = cloud if via == "cloud" else local
        try:
            await asyncio.sleep(delay if aiid == GET_LOCKMSG else 0)
        except asyncio.CancelledError:
            cancelled.append(via)
            raise
        if not works:
            return MiotResult({"code": -704083036}, updater=via)
        out = [f"{via}-secret", 1, "ok"] if aiid == GET_LOCKMSG else [1, "ok"]
        return MiotResult({"code": 0, "out": out}, updater=via)

    entity.device.async_call_action = call_action
    return calls, cancelled


async def test_a_quick_cloud_never_wakes_the_lan(door):
    calls, _ = answers(door)
    assert await door.async_unlock() is True
    assert calls == [(GET_LOCKMSG, "cloud"), (UNLOCK, "cloud", "cloud-secret")]


async def test_a_slow_cloud_is_overtaken_by_the_lan(door):
    calls, cancelled = answers(door, cloud=(NEVER, True))
    assert await asyncio.wait_for(door.async_unlock(), 1) is True
    # One command only, over the LAN and with the secret the LAN handed out.
    assert calls == [
        (GET_LOCKMSG, "cloud"),
        (GET_LOCKMSG, "local"),
        (UNLOCK, "local", "local-secret"),
    ]
    assert cancelled == ["cloud"]


async def test_a_slow_cloud_still_wins_over_a_dead_lan(door):
    calls, _ = answers(door, cloud=(0.05, True), local=(0, False))
    assert await door.async_unlock() is True
    assert calls[-1] == (UNLOCK, "cloud", "cloud-secret")
    assert [c[0] for c in calls].count(UNLOCK) == 1


async def test_a_slow_lan_is_overtaken_by_the_cloud(door):
    door.device.props[LOCK_LOCAL_FIRST] = True
    calls, cancelled = answers(door, local=(NEVER, True))
    assert await asyncio.wait_for(door.async_unlock(), 1) is True
    assert calls == [
        (GET_LOCKMSG, "local"),
        (GET_LOCKMSG, "cloud"),
        (UNLOCK, "cloud", "cloud-secret"),
    ]
    assert cancelled == ["local"]


def lock_that_voids_older_secrets(entity, *, cloud_delay):
    """As the d100e does: only the last secret it handed out is accepted."""
    calls, issued = [], []

    async def call_action(siid, aiid, params=None, **kwargs):
        via = "local" if kwargs.get("local") else "cloud"
        calls.append((aiid, via))
        if aiid == GET_LOCKMSG:
            issued.append(f"secret-{len(issued)}")
            secret = issued[-1]
            if len(issued) == 1:
                await asyncio.sleep(cloud_delay)
            elif len(issued) == 2:
                await asyncio.sleep(NEVER)
            return MiotResult({"code": 0, "out": [secret, 1, "ok"]}, updater=via)
        accepted = params == [issued[-1]]
        return MiotResult({"code": 0, "out": [int(accepted), "msg"]}, updater=via)

    entity.device.async_call_action = call_action
    return calls


async def test_a_secret_voided_by_the_second_read_is_read_again(door):
    calls = lock_that_voids_older_secrets(door, cloud_delay=0.05)
    assert await asyncio.wait_for(door.async_unlock(), 1) is True
    assert calls == [
        (GET_LOCKMSG, "cloud"),
        (GET_LOCKMSG, "local"),
        (UNLOCK, "cloud"),  # refused, the lan read voided its secret
        (GET_LOCKMSG, "cloud"),
        (UNLOCK, "cloud"),
    ]


async def test_a_refusal_without_a_second_read_is_final(door):
    calls = []

    async def call_action(siid, aiid, params=None, **kwargs):
        calls.append(aiid)
        out = ["s3cret", 1, "ok"] if aiid == GET_LOCKMSG else [0, "err"]
        return MiotResult({"code": 0, "out": out}, updater="cloud")

    door.device.async_call_action = call_action
    assert await door.async_unlock() is False
    assert calls == [GET_LOCKMSG, UNLOCK]


async def test_nothing_is_sent_when_neither_answers(door):
    calls, _ = answers(door, cloud=(0.05, False), local=(0.05, False))
    assert await door.async_unlock() is False
    assert calls == [(GET_LOCKMSG, "cloud"), (GET_LOCKMSG, "local")]
    assert door.is_locked is True


async def test_taps_during_an_opening_that_works_do_not_open_twice(door):
    calls, _ = answers(door, cloud=(0.01, True))
    assert await asyncio.gather(*[door.async_unlock() for _ in range(3)]) == [True] * 3
    assert [c[0] for c in calls].count(UNLOCK) == 1


async def test_taps_during_an_opening_that_fails_get_one_more_try(door):
    calls, _ = answers(door, cloud=(0, False), local=(0, False))
    assert await asyncio.gather(*[door.async_unlock() for _ in range(3)]) == [False] * 3
    assert len(calls) == 4  # two reads, one per transport, twice


async def test_a_single_tap_that_fails_is_not_repeated(door):
    calls, _ = answers(door, cloud=(0, False), local=(0, False))
    assert await door.async_unlock() is False
    assert len(calls) == 2


async def test_a_tap_after_the_door_opened_opens_it_again(door):
    """The status read that follows can hang, and must not swallow the next tap."""
    hang = asyncio.Event()
    door.device.update_main_status = hang.wait
    calls, _ = answers(door)
    assert await asyncio.wait_for(door.async_unlock(), 1) is True
    assert await asyncio.wait_for(door.async_unlock(), 1) is True
    assert [c[0] for c in calls].count(UNLOCK) == 2
    hang.set()


@pytest.mark.parametrize(
    "error", [aiohttp.ClientConnectionError("no internet"), OSError("unreachable")]
)
async def test_without_internet_the_door_opens_over_the_lan(hass, door, error):
    """Through the real `Device.async_call_action`, with only the wire faked."""
    sent = []

    class Cloud:
        async def async_do_action(self, pms):
            raise error

    class Miio:
        addr = ("192.0.2.1", 54321)

        async def send(self, method, params=None, **kwargs):
            sent.append(params["aiid"])
            out = [{"piid": p, "value": v} for p, v in zip(
                door._act_secret.out if params["aiid"] == GET_LOCKMSG else door._act_unlock.out,
                ["s3cret", 1, "ok"] if params["aiid"] == GET_LOCKMSG else [1, "ok"],
            )]
            return {"id": 1, "result": {"code": 0, "out": out}}

    door.device.cloud = Cloud()
    door.device.local = MiotDevice(hass, Miio())
    assert await door.async_unlock() is True
    assert sent == [GET_LOCKMSG, UNLOCK]
