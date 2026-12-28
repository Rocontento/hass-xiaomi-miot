"""Tests for refreshing stale Xiaomi local addresses."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.xiaomi_miot.core.device import Device, DeviceInfo, MiotDevice
from custom_components.xiaomi_miot.core.utils import DeviceException


def make_device(hass, cloud_info):
    entry = SimpleNamespace(
        id="test-entry",
        hass=hass,
        cloud=SimpleNamespace(user_id="test-user"),
        get_config=lambda key=None, default=None: default,
        get_cloud_device=AsyncMock(return_value=cloud_info),
    )
    info = DeviceInfo({
        "did": "123456",
        "mac": "aa:bb:cc:dd:ee:ff",
        "name": "Test Air Conditioner",
        "model": "xiaomi.aircondition.test",
        "pid": 0,
        "localip": "192.0.2.1",
        "token": "0" * 32,
    })
    device = Device(info, entry)
    device.local = MiotDevice.from_device(device)
    return device, entry


async def test_refresh_local_device_rebuilds_client_after_ip_change(hass):
    device, entry = make_device(hass, {
        "did": "123456",
        "mac": "aa:bb:cc:dd:ee:ff",
        "localip": "192.0.2.2",
        "token": "0" * 32,
    })
    old_local = device.local
    device._local_fails = 3
    device._local_state = False

    assert await device.async_refresh_local_device() is True
    assert device.info.host == "192.0.2.2"
    assert device.local.host == "192.0.2.2"
    assert device.local is not old_local
    assert device._local_fails == 0
    assert device._local_state is None
    entry.get_cloud_device.assert_awaited_once_with(did="123456", renew=True)


async def test_refresh_local_device_keeps_client_when_address_is_unchanged(hass):
    device, entry = make_device(hass, {
        "did": "123456",
        "mac": "aa:bb:cc:dd:ee:ff",
        "localip": "192.0.2.1",
        "token": "0" * 32,
    })
    old_local = device.local

    assert await device.async_refresh_local_device() is False
    assert device.local is old_local
    entry.get_cloud_device.assert_awaited_once_with(did="123456", renew=True)


async def test_refresh_local_device_keeps_old_client_when_new_info_is_invalid(hass):
    device, _ = make_device(hass, {
        "did": "123456",
        "mac": "aa:bb:cc:dd:ee:ff",
        "localip": "0.0.0.0",
        "token": "0" * 32,
    })
    old_info = device.info
    old_local = device.local

    assert await device.async_refresh_local_device() is False
    assert device.info is old_info
    assert device.local is old_local


async def test_third_local_failure_refreshes_address_and_retries(hass):
    device, entry = make_device(hass, {})
    config = {"username": "test-user", "conn_mode": "auto"}
    entry.get_config = lambda key=None, default=None: config.get(key, default)
    device._local_fails = 2
    device.async_refresh_local_device = AsyncMock(return_value=True)
    device.local = SimpleNamespace(
        get_max_properties=lambda mapping: 1,
        async_get_properties_for_mapping=AsyncMock(side_effect=[
            DeviceException("offline"),
            [{"did": "123456", "siid": 2, "piid": 1, "code": 0, "value": True}],
        ]),
    )
    mapping = {"switch.on": {"siid": 2, "piid": 1}}

    result = await device.update_miot_status(
        mapping=mapping,
        use_local=True,
        use_cloud=False,
        auto_cloud=False,
        max_properties=1,
    )

    assert result.is_valid
    device.async_refresh_local_device.assert_awaited_once_with()
    assert device.local.async_get_properties_for_mapping.await_count == 2
    assert device.available is True
    assert device._local_fails == 0


def use_auto_mode(device, entry):
    """An account device, polled through the cloud unless something says otherwise."""
    config = {"username": "test-user", "conn_mode": "auto"}
    entry.get_config = lambda key=None, default=None: config.get(key, default)
    assert device.use_local is False


async def test_a_cloud_polled_device_follows_its_address(hass):
    """No local poll ever fails for it, so nothing else would notice."""
    device, entry = make_device(hass, {
        "did": "123456",
        "mac": "aa:bb:cc:dd:ee:ff",
        "localip": "192.0.2.2",
        "token": "0" * 32,
    })
    use_auto_mode(device, entry)
    device.get_spec = AsyncMock(return_value=None)
    device.init_coordinators = AsyncMock()

    await device.async_init()
    assert device.local.host == "192.0.2.1"
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=12, minutes=1))
    await hass.async_block_till_done()
    assert device.local.host == "192.0.2.2"

    await device.async_unload()
    entry.get_cloud_device.reset_mock()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=25))
    await hass.async_block_till_done()
    entry.get_cloud_device.assert_not_awaited()


async def test_the_address_check_survives_a_cloud_failure(hass):
    device, entry = make_device(hass, {})
    use_auto_mode(device, entry)
    old_local = device.local
    entry.get_cloud_device.side_effect = OSError("offline")

    await device.async_check_address(None)
    entry.get_cloud_device.assert_awaited_once()
    assert device.local is old_local


async def test_the_address_check_leaves_local_polling_alone(hass):
    device, entry = make_device(hass, {})
    use_auto_mode(device, entry)
    device.miio2miot = object()
    assert device.use_local is True

    await device.async_check_address(None)
    entry.get_cloud_device.assert_not_awaited()
