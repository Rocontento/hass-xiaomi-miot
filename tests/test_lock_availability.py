"""Losing the cloud must not take the lock away.

A failed poll greys the entities of a device out, and Home Assistant skips the
unavailable ones when a service is called. The lock is read from the cloud but
can be opened over the LAN, so greying it out with the internet down would lose
the tap exactly when the LAN fallback is there to carry it.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.xiaomi_miot import lock, sensor  # noqa: F401
from custom_components.xiaomi_miot.core.converters import MiotActionConv, MiotLockConv
from custom_components.xiaomi_miot.core.xiaomi_cloud import MiCloudException
from custom_components.xiaomi_miot.lock import LockEntity, MomentaryLockEntity
from custom_components.xiaomi_miot.sensor import SensorEntity


async def lock_after_an_outage(make_device, load_miot_spec, local):
    device = make_device(
        load_miot_spec("xiaomi.lock.d100e.json"), model="xiaomi.lock.d100e", customizes=None,
    )
    config = {"username": "tester", "conn_mode": "auto"}
    device.entry.get_config = lambda key=None, default=None: config.get(key, default)
    device.local = local
    device.cloud = SimpleNamespace(
        user_id="tester",
        async_get_properties_for_mapping=AsyncMock(side_effect=MiCloudException("no internet")),
    )
    convs = device.converters
    main = LockEntity(device, next(c for c in convs if isinstance(c, MiotLockConv)))
    unlatch = MomentaryLockEntity(
        device, next(c for c in convs if c.domain == "lock" and isinstance(c, MiotActionConv)),
    )
    battery = SensorEntity(device, device.find_converter("sensor.battery.lock_mah"))
    battery._attr_available = True
    for _ in range(5):
        await device.update_miot_status()
    assert device.available is False
    assert battery.available is False
    return main, unlatch


@pytest.mark.asyncio
async def test_the_lock_stays_available_while_the_lan_can_carry_commands(make_device, load_miot_spec):
    local = SimpleNamespace(async_get_properties_for_mapping=AsyncMock(), async_info=AsyncMock())
    main, unlatch = await lock_after_an_outage(make_device, load_miot_spec, local)

    assert main.available is True
    assert unlatch.available is True
    # And the outage did not start polling the lock over its battery powered radio.
    local.async_get_properties_for_mapping.assert_not_awaited()
    local.async_info.assert_not_awaited()


@pytest.mark.asyncio
async def test_without_a_lan_connection_the_lock_goes_with_the_cloud(make_device, load_miot_spec):
    main, unlatch = await lock_after_an_outage(make_device, load_miot_spec, None)

    assert main.available is False
    assert unlatch.available is False
