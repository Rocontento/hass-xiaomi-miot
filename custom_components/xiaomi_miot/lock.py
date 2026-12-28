"""Support lock entity for Xiaomi Miot."""
import asyncio
import logging
import time

from homeassistant.components.lock import (
    DOMAIN as ENTITY_DOMAIN,
    LockEntity as BaseEntity,
    LockEntityFeature,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later

from . import (
    DOMAIN,
    XIAOMI_CONFIG_SCHEMA as PLATFORM_SCHEMA,  # noqa: F401
    HassEntry,
    XEntity,
    async_setup_config_entry,
    bind_services_to_entries,
)
from .core.device import LOCK_COMMAND_DURATION, LOCK_COMMAND_TRANSPORT, LOCK_LOCAL_FIRST
from .core.miot_spec import MiotAction, MiotProperty
from .core.templates import template

_LOGGER = logging.getLogger(__name__)
DATA_KEY = f'{ENTITY_DOMAIN}.{DOMAIN}'

SERVICE_TO_METHOD = {}

# Action names searched in the whole device spec, in priority order.
DEFAULT_LOCK_ACTIONS = ['remote_lock', 'lock', 'ble_lock']
DEFAULT_UNLOCK_ACTIONS = ['remote_unlock_e', 'remote_unlock', 'unlock', 'ble_unlock']
DEFAULT_OPEN_ACTIONS = ['unlatch', 'open_door', 'open']

# Descriptions of the lock state property, they are matched case insensitively
# and also with the spaces removed, see `MiotProperty.list_search`.
DEFAULT_LOCKED_VALUES = ['Lock', 'Locked', 'LockTongueProtruding']
DEFAULT_UNLOCKED_VALUES = ['Unlock', 'Unlocked', 'Open', 'Opened']
DEFAULT_JAMMED_VALUES = ['Abnormal', 'Jammed', 'LockStalled']

# Output properties telling whether the lock accepted the action, and the values
# that mean it did not. The miot call itself still returns a success code then.
REJECTION_PROPERTIES = ['res', 'result', 'status']
REJECTION_VALUES = ['fail', 'failed', 'failure']

# Locks that take a secret as the action input hand that secret out themselves,
# it has to be read right before every command. Actions asked for it, in priority
# order, and the output properties carrying the secret they answer with.
DEFAULT_SECRET_ACTIONS = ['get_lockmsg', 'get_lock_msg', 'get_secret']
SECRET_PROPERTIES = ['secret', 'token', 'key']
# Seconds the first transport gets to answer with the secret before the other one
# is asked as well. A cloud that reaches the lock answers well within this, and one
# that does not takes about 6s to say so.
SECRET_HEAD_START = 2

# Seconds a momentary lock shows itself unlocked before going back to locked.
DEFAULT_MOMENTARY_SECONDS = 5


async def async_setup_entry(hass, config_entry, async_add_entities):
    HassEntry.init(hass, config_entry).new_adder(ENTITY_DOMAIN, async_add_entities)
    await async_setup_config_entry(hass, config_entry, async_setup_platform, async_add_entities, ENTITY_DOMAIN)


async def async_setup_platform(hass, config, async_add_entities, discovery_info=None):
    hass.data.setdefault(DATA_KEY, {})
    hass.data[DOMAIN]['add_entities'][ENTITY_DOMAIN] = async_add_entities
    config['hass'] = hass
    bind_services_to_entries(hass, SERVICE_TO_METHOD)


class LockEntity(XEntity, BaseEntity):
    _attr_is_locked = None
    _attr_is_jammed = False
    _attr_supported_features = LockEntityFeature(0)
    _conv_state = None
    _conv_door = None
    _act_lock: MiotAction = None
    _act_unlock: MiotAction = None
    _act_open: MiotAction = None
    _act_secret: MiotAction = None
    _locked_values = None
    _unlocked_values = None
    _jammed_values = None
    _transport = None
    _preferred = None
    _secret_failure = None
    _overlapped = False

    def on_init(self):
        self._attr_available = self.device.available
        # A lock is the main feature of its device, name it after the device itself
        # instead of after the miot service it happens to be built from.
        self._attr_name = None
        self._attr_translation_key = None
        self.entity_id = self.device.spec.generate_entity_id(self, domain=ENTITY_DOMAIN)

        self._conv_state = self.find_state_converter()
        if prop := getattr(self._conv_state, 'prop', None):
            self._locked_values = self.custom_config_list('locked_values') or prop.list_search(
                *(self.custom_config_list('locked_states') or DEFAULT_LOCKED_VALUES)
            )
            self._unlocked_values = self.custom_config_list('unlocked_values') or prop.list_search(
                *(self.custom_config_list('unlocked_states') or DEFAULT_UNLOCKED_VALUES)
            )
            self._jammed_values = prop.list_search(*DEFAULT_JAMMED_VALUES)
            self._attr_extra_state_attributes['state_property'] = prop.full_name
        self._locked_values = self.int_values(self._locked_values)
        self._unlocked_values = self.int_values(self._unlocked_values)
        self._jammed_values = self.int_values(self._jammed_values)

        for attr in self.conv.attrs:
            conv = self.device.find_converter(attr)
            prop = getattr(conv, 'prop', None)
            if isinstance(prop, MiotProperty) and prop.in_list(['*.door_state']):
                self._conv_door = conv
                break

        self._act_lock = self.find_action(self.custom_config_list('lock_action') or DEFAULT_LOCK_ACTIONS)
        self._act_unlock = self.find_action(self.custom_config_list('unlock_action') or DEFAULT_UNLOCK_ACTIONS)
        self._act_open = self.find_action(self.custom_config_list('open_action') or DEFAULT_OPEN_ACTIONS)
        self._act_secret = self.find_action(self.custom_config_list('secret_action') or DEFAULT_SECRET_ACTIONS)
        if self._act_open:
            self._attr_supported_features |= LockEntityFeature.OPEN
        if fmt := self.custom_config('code_format'):
            self._attr_code_format = fmt

        self._attr_extra_state_attributes.update({
            'lock_action': self._act_lock.full_name if self._act_lock else None,
            'unlock_action': self._act_unlock.full_name if self._act_unlock else None,
            'open_action': self._act_open.full_name if self._act_open else None,
            'secret_action': self._act_secret.full_name if self._act_secret else None,
        })

    @property
    def available(self):
        # A failed poll greys the whole device out, and Home Assistant skips the
        # unavailable entities a service is called on. The state may well come from
        # the cloud while the door opens over the LAN, so a lock that still has a
        # LAN connection keeps taking commands with the cloud down.
        return self._attr_available or bool(self.device.local)

    def find_state_converter(self):
        """The lock state property is not always in the service the entity is built from."""
        names = self.custom_config_list('lock_state_property') or ['lock_state', 'state']
        for attr in [self.attr, *self.conv.attrs]:
            conv = self.device.find_converter(attr)
            prop = getattr(conv, 'prop', None)
            if not isinstance(prop, MiotProperty) or not prop.value_list:
                continue
            if prop.in_list(names):
                return conv
        return None

    def find_action(self, names):
        if not self.device.spec:
            return None
        for name in names:
            for srv in self.device.spec.services.values():
                if action := srv.get_action(name):
                    return action
        return None

    def set_state(self, data: dict):
        if self._conv_state:
            val = self.int_value(self._conv_state.value_from_dict(data))
            if val is not None:
                self._attr_is_locking = False
                self._attr_is_unlocking = False
                self._attr_is_jammed = val in self._jammed_values
                if val in self._locked_values:
                    self._attr_is_locked = True
                elif val in self._unlocked_values:
                    self._attr_is_locked = False
                else:
                    self._attr_is_locked = None
        if self._conv_door:
            val = self._conv_door.value_from_dict(data)
            if val is not None:
                self._attr_extra_state_attributes['door_state'] = self._conv_door.prop.list_description(val)

    async def async_lock(self, **kwargs):
        return await self.async_run_action(self._act_lock, 'lock', **kwargs)

    async def async_unlock(self, **kwargs):
        return await self.async_run_action(self._act_unlock, 'unlock', **kwargs)

    async def async_open(self, **kwargs):
        return await self.async_run_action(self._act_open, 'open', **kwargs)

    async def async_run_action(self, action: MiotAction, key, **kwargs):
        if not action:
            raise HomeAssistantError(f'No miot action found to {key} {self.entity_id}')
        # Each command is a sequence of calls sharing one short lived secret, so
        # the transport is chosen once and the rest of the sequence follows it.
        self._transport = None
        self._overlapped = False
        # Where the command is tried first. It still moves to the other transport
        # if it cannot get through, this only decides which one gets the first go.
        self._preferred = (
            'local'
            if key in self.local_first_commands() and self.device.local
            # Turned off from the device page, the routing decides as for any command.
            and self.device.props.get(LOCK_LOCAL_FIRST) is not False
            else None
        )
        started = time.monotonic()
        # A command can take a moment to reach the lock, show the transition.
        self._attr_is_locking = key == 'lock'
        self._attr_is_unlocking = key != 'lock'
        self._async_write_ha_state()

        code = kwargs.get('code')
        if code is None and self.needs_secret(action, key):
            code = await self.async_read_secret()
            if code is None:
                # Without the secret the lock refuses the command, so sending it
                # anyway only costs another round trip -- a whole timeout when the
                # lock is not answering, during which the next tap is turned away.
                self._attr_is_locking = False
                self._attr_is_unlocking = False
                self._attr_extra_state_attributes[f'{key}_result'] = self._secret_failure
                self.report_command(key, self._transport, started, False)
                self._async_write_ha_state()
                return False
        params = self.action_params(action, key, code)
        result = await self.async_lock_action(action, params)
        outs, rejected = self.action_result(action, result)
        if rejected and self._overlapped and (code := await self.async_read_secret()) is not None:
            # A secret is void as soon as the lock hands out another, and it was
            # asked for two. The lock said no, so nothing moved: once more, with a
            # secret of its own, over the transport that is answering.
            result = await self.async_lock_action(action, self.action_params(action, key, code))
            outs, rejected = self.action_result(action, result)
        # The miot call can succeed while the lock itself refuses the action,
        # eg. when it does not accept the secret sent as the action input.
        success = bool(result) and result.is_success and not rejected
        self._attr_extra_state_attributes[f'{key}_result'] = outs if outs else str(result)
        # Which way the command went. The routing has several opinions and none of
        # them show, so a command failing on one transport and working on the other
        # is otherwise only visible by turning on debug logging.
        self.report_command(key, result.updater if result else None, started, success)
        if success and action.out and not outs:
            # The action is declared to answer with a result and did not. The call
            # was accepted, but nothing says the lock acted on it, so do not let
            # that pass in silence.
            self.log.warning(
                '%s: Lock action %s over the %s was accepted but answered nothing '
                'readable: %s', self.entity_id, action.full_name, result.updater, result,
            )
        if not success:
            self.log.warning(
                '%s: Lock action %s over the %s failed: %s',
                self.entity_id, action.full_name, result.updater if result else None,
                outs or result,
            )
            self._attr_is_locking = False
            self._attr_is_unlocking = False
        self._async_write_ha_state()

        if success:
            # The door is open already, and the read can hang on a slow cloud. Nobody
            # waits for it, or the next tap would still find this command running.
            self.device.hass.async_create_background_task(
                self.device.update_main_status(), f'{self.entity_id} status after {key}',
            )
        return success

    def report_command(self, key, transport, started, success):
        """Publish which way the command went and how long the tap took to land,
        so one transport can be weighed against the other without a debug log."""
        duration = round(time.monotonic() - started, 2)
        self._attr_extra_state_attributes['last_transport'] = transport
        self._attr_extra_state_attributes['last_duration'] = duration
        self.log.info(
            '%s: %s over the %s took %.2fs, %s', self.entity_id, key, transport,
            duration, 'ok' if success else 'failed',
        )
        if self.device.find_converter(f'sensor.{LOCK_COMMAND_DURATION}'):
            props = {LOCK_COMMAND_DURATION: duration, LOCK_COMMAND_TRANSPORT: transport}
            self.device.props.update(props)
            self.device.dispatch({f'sensor.{k}': v for k, v in props.items()}, log=False)

    def local_first_commands(self):
        """The commands tried over the LAN before the cloud, eg. `unlock,open`."""
        return self.custom_config_list('local_first_commands') or []

    def local_first_tries(self):
        """How many times the LAN is tried before a local first command moves on."""
        tries = self.custom_config_integer('local_first_tries')
        return max(1, tries) if tries else None

    def needs_secret(self, action: MiotAction, key):
        """Whether the lock expects a secret of its own as the action input."""
        if not self._act_secret or self._act_secret == action:
            return False
        if self.custom_config_list(f'{key}_action_params') is not None:
            return False
        return any(
            prop and prop.format == 'string' and prop.in_list(SECRET_PROPERTIES)
            for prop in action.in_properties()
        )

    async def async_read_secret(self):
        """Ask the lock for the secret that authorises the next command.

        The value is a short lived credential, it is deliberately never logged
        nor published as an entity attribute.
        """
        result = await self.async_lock_action(self._act_secret, [])
        outs, rejected = self.action_result(self._act_secret, result)
        if not result or not result.is_success or rejected or not outs:
            self.log.warning(
                '%s: Reading the lock secret with %s failed: %s',
                self.entity_id, self._act_secret.full_name, outs or result,
            )
            # Kept for the command's result attribute, minus anything that could
            # be the secret itself.
            self._secret_failure = (
                {k: v for k, v in outs.items() if k not in SECRET_PROPERTIES} if outs else str(result)
            )
            return None
        for name in SECRET_PROPERTIES:
            value = outs.get(name)
            if isinstance(value, dict):
                # A miot answer that reached here still wrapped. Never format one
                # of these into the command: it sends the lock its own envelope
                # back where the secret should be, and the lock rightly says no.
                value = value.get('value')
            if value not in (None, ''):
                return f'{value}'
        return None

    async def async_lock_action(self, action: MiotAction, params):
        """Run the action, keeping the whole command on one transport.

        The lock hands out a secret and expects it back. Reading it one way and
        spending it the other is asking the lock to honour a credential from a
        conversation it was not part of, and the routing in
        `Device.async_call_action` is free to change its mind between two calls
        a fraction of a second apart. So the first call of a command picks the
        transport and the rest of the command is pinned to it.

        The exception is a transport failure on the first call, which means the
        lock never heard it: nothing it already did can be repeated, so the other
        transport is tried and the whole command carries on from there. Whichever
        one answered is then the one the command is spent on.

        Reading the secret is retried on any failure, not only a transport one.
        It changes nothing on the lock, so asking twice is harmless, and the cloud
        reports a lock it cannot reach as the lock's own error (-704083036, an
        operation timeout, then -704002000 for a while after), which would
        otherwise leave the LAN untried while the door stays shut. For the same
        reason a slow answer is not waited out, see `async_call_secret`.
        """
        if self._transport is not None:
            return await self.async_call_action(action, params, **self.transport_kwargs())
        kwargs = self.transport_kwargs(self._preferred)
        if self._preferred == 'local' and (tries := self.local_first_tries()):
            # Each try waits up to 3s for an answer. With the cloud still to fall
            # back on, a LAN that is not answering is better given up on early.
            kwargs['tries'] = tries
        if action == self._act_secret and (other := self.overlap_transport()):
            result = await self.async_call_secret(params, kwargs, other)
            self._transport = result.updater if result else None
            return result
        result = await self.async_call_action(action, params, **kwargs)
        failed = self.transport_failed(result) or (
            action == self._act_secret and not (result and result.is_success)
        )
        if failed and (other := self.other_transport(result)):
            self.log.info(
                '%s: %s did not get through over the %s (%s), trying the %s',
                self.entity_id, action.full_name, result.updater if result else None,
                (result.error or result.spec_error) if result else None, other,
            )
            self._transport = other
            result = await self.async_call_action(action, params, **self.transport_kwargs())
        else:
            self._transport = result.updater if result else None
        return result

    async def async_call_secret(self, params, kwargs, other):
        """Read the secret, asking the `other` transport too if the first is slow.

        Only the secret read may be on both transports at once: it moves nothing on
        the lock, at worst it voids the secret handed out before. The command is then sent once, over the one that answered. The
        head start keeps the lock's wifi radio asleep whenever the cloud is quick.
        """
        first = asyncio.ensure_future(self.async_call_action(self._act_secret, params, **kwargs))
        calls = [first]
        try:
            await asyncio.wait(calls, timeout=SECRET_HEAD_START)
            if first.done() and (result := first.result()) and result.is_success:
                return result
            self.log.info(
                '%s: No secret over the first transport yet, asking over the %s',
                self.entity_id, other,
            )
            self._overlapped = True
            calls.append(asyncio.ensure_future(
                self.async_call_action(self._act_secret, params, **self.transport_kwargs(other))
            ))
            for call in asyncio.as_completed(calls):
                result = await call
                if result and result.is_success:
                    break
            return result
        finally:
            for call in calls:
                call.cancel()

    def overlap_transport(self):
        """The transport to ask as well, when it is known which one goes first."""
        if self._preferred == 'local':
            return 'cloud' if self.device.cloud else None
        if self.custom_config_bool('miot_cloud_action') and self.device.cloud and self.device.local:
            return 'local'
        return None

    def other_transport(self, result):
        """The way to the lock that this command has not tried yet."""
        tried = result.updater if result else None
        if tried != 'cloud' and self.device.cloud:
            return 'cloud'
        if tried != 'local' and self.device.local:
            return 'local'
        return None

    def transport_kwargs(self, transport=None):
        """Pin the call to the transport the command started on, if any."""
        transport = transport or self._transport
        if transport == 'cloud':
            return {'cloud': True}
        if transport == 'local':
            return {'local': True}
        return {}

    @staticmethod
    def transport_failed(result):
        """The command never reached the lock, as opposed to being refused."""
        return bool(result) and result.code == -1 and bool(result.error)

    def action_result(self, action: MiotAction, result):
        """Locks answer with a result code and a message, decode them for the attributes."""
        out = result.get('out') if result else None
        if not isinstance(out, list) or len(out) != len(action.out):
            return None, False
        decoded = {}
        rejected = False
        for piid, value in zip(action.out, out):
            prop = action.service.properties.get(piid)
            if not prop:
                continue
            if prop.value_list and value is not None:
                value = prop.list_description(value)
                if prop.in_list(REJECTION_PROPERTIES) and f'{value}'.lower() in REJECTION_VALUES:
                    rejected = True
            decoded[prop.name] = value
        return decoded, rejected

    def action_params(self, action: MiotAction, key, code=None):
        """Some locks require a verification secret as the action input."""
        params = self.custom_config_list(f'{key}_action_params')
        if params is None:
            params = [self.empty_param(prop) for prop in action.in_properties()]
        else:
            variables = {'attrs': self.device.props}
            params = [
                v if not isinstance(v, str) else template(v, self.hass).async_render(variables)
                for v in params
            ]
        if code is not None:
            for index, prop in enumerate(action.in_properties()):
                if index < len(params) and prop and prop.format == 'string':
                    params[index] = code
                    break
        return params

    @staticmethod
    def int_values(values):
        return list(dict.fromkeys(int(v) for v in values or []))

    @staticmethod
    def int_value(value):
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def empty_param(prop: MiotProperty):
        if not prop:
            return None
        if prop.format == 'string':
            return ''
        if prop.is_bool:
            return False
        return 0


class MomentaryLockEntity(LockEntity):
    """A lock entity that only ever runs one action, then locks itself again.

    Built from `lock_actions`, for an unlatch that has no state of its own: the
    door springs shut behind you, so there is nothing to read back. Home apps
    speaking through a bridge only offer lock and unlock, and this gives them a
    single meaningful tap.
    """
    _unlisten = None
    _opening = None
    _tapped_again = False

    def on_init(self):
        self._attr_available = True
        # The action is the whole entity, name it after what it does.
        self._attr_name = 'Unlatch'
        self._attr_translation_key = None
        self._attr_is_locked = True
        self._attr_supported_features = LockEntityFeature(0)
        self._act_lock = None
        self._act_unlock = self._miot_action
        self._act_open = self._miot_action
        self._act_secret = self.find_action(self.custom_config_list('secret_action') or DEFAULT_SECRET_ACTIONS)
        if fmt := self.custom_config('code_format'):
            self._attr_code_format = fmt
        self._attr_extra_state_attributes.update({
            'unlock_action': self._miot_action.full_name,
            'momentary_seconds': self.momentary_seconds,
        })

    @property
    def momentary_seconds(self):
        try:
            return max(1, int(self.custom_config('momentary_seconds', DEFAULT_MOMENTARY_SECONDS)))
        except (TypeError, ValueError):
            return DEFAULT_MOMENTARY_SECONDS

    def set_state(self, data: dict):
        """The state is ours alone, no property of the device reflects it."""

    async def async_lock(self, **kwargs):
        self.relock()
        self._async_write_ha_state()
        return True

    async def async_open(self, **kwargs):
        return await self.async_unlock(**kwargs)

    async def async_unlock(self, **kwargs):
        """Taps made while the door is being opened share that opening. If it fails
        they get it tried once more, rather than being lost or opening twice."""
        if self._opening and not self._opening.done():
            self._tapped_again = True
        else:
            self._tapped_again = False
            self._opening = asyncio.ensure_future(self.async_unlatch(**kwargs))
        return await asyncio.shield(self._opening)

    async def async_unlatch(self, **kwargs):
        self.cancel_relock()
        success = await self.async_run_action(self._act_unlock, 'unlock', **kwargs)
        if not success and self._tapped_again:
            success = await self.async_run_action(self._act_unlock, 'unlock', **kwargs)
        if not success:
            self.relock()
        else:
            self._attr_is_locked = False
            self._unlisten = async_call_later(self.hass, self.momentary_seconds, self.async_relock)
        self._async_write_ha_state()
        return success

    async def async_relock(self, _now=None):
        self._unlisten = None
        self.relock()
        self._async_write_ha_state()

    def relock(self):
        self.cancel_relock()
        self._attr_is_locked = True
        self._attr_is_locking = False
        self._attr_is_unlocking = False

    def cancel_relock(self):
        if self._unlisten:
            self._unlisten()
            self._unlisten = None

    async def async_will_remove_from_hass(self):
        self.cancel_relock()
        await super().async_will_remove_from_hass()


XEntity.CLS[ENTITY_DOMAIN] = LockEntity
XEntity.CLS['lock_action'] = MomentaryLockEntity
