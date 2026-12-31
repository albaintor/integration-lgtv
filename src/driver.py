#!/usr/bin/env python3
"""
This module implements a Remote Two integration driver for LG TV receivers.

:copyright: (c) 2025 by Albaintor.
:license: Mozilla Public License Version 2.0, see LICENSE for more details.
"""

import asyncio
import logging
import os
import sys
from typing import Any

import ucapi
from ucapi.media_player import Attributes as MediaAttr

import config
import connection_recovery
import lg
import media_player
import remote
import selector
import sensor
import setup_flow
import trackpad
from config import LGEntity
from const import WEBOSTV_EXCEPTIONS, filter_attributes

_LOG = logging.getLogger("driver")  # avoid having __main__ in log messages
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
_LOOP = asyncio.new_event_loop()
asyncio.set_event_loop(_LOOP)

# Global variables
api = connection_recovery.IntegrationAPI(_LOOP)
# Map of id -> LG instance
_configured_devices: dict[str, lg.LGDevice] = {}
# Devices which had an active connection/reconnect when the Remote lost WiFi.
_wifi_reconnect_devices: set[str] = set()
_trackpad_server = trackpad.TrackpadServer(api.config_dir_path, _configured_devices.get)


def _device_configurations() -> config.Devices:
    """Return the initialized device configuration store."""
    if config.devices is None:
        raise RuntimeError("Device configuration is not initialized")
    return config.devices


def _create_task(awaitable: Any, description: str) -> asyncio.Task[Any]:
    """Create a background task and retrieve/log its exception on completion."""
    task = _LOOP.create_task(awaitable)

    def _finalize_task(done_task: asyncio.Task[Any]) -> None:
        if done_task.cancelled():
            return
        try:
            if exception := done_task.exception():
                _LOG.error("%s failed: %s", description, exception)
        except asyncio.CancelledError:
            return

    task.add_done_callback(_finalize_task)
    return task


@api.listens_to(ucapi.Events.CONNECT)
async def on_connect_cmd() -> None:
    """Connect all configured TVs when the Remote Two sends the connect command."""
    # TODO check if we were in standby and ignore the call? We'll also get an EXIT_STANDBY
    _LOG.debug("Connect command: connecting device(s)")
    for device in _configured_devices.values():
        # start background task
        # TODO ? what is the connect event for (against exit from standby)
        # await _LOOP.create_task(device.power_on())
        try:
            if isinstance(device, connection_recovery.LGDevice):
                device.request_reconnect("connect event")
            else:
                _create_task(device.connect(), f"Connect task for {device.id}")
        except WEBOSTV_EXCEPTIONS as ex:
            _LOG.debug(
                "[%s] Could not connect to device, probably because it is starting with magic packet %s",
                device.host,
                ex,
            )
    await api.set_device_state(ucapi.DeviceStates.CONNECTED)


@api.listens_to(ucapi.Events.DISCONNECT)
async def on_disconnect_cmd():
    """Disconnect all configured TVs when the Remote Two sends the disconnect command."""
    for device in _configured_devices.values():
        # start background task
        await _LOOP.create_task(device.disconnect())


@api.listens_to(ucapi.Events.ENTER_STANDBY)
async def on_enter_standby() -> None:
    """
    Enter standby notification from Remote.

    Disconnect every LG TV instances.
    """
    _LOG.debug("Enter standby event: disconnecting device(s)")
    for configured in _configured_devices.values():
        await configured.disconnect()


async def connect_device(device: lg.LGDevice, *, wake_on_lan: bool = False):
    """Connect device and send state, optionally waking the TV first."""
    try:
        _LOG.debug("[%s] Connecting device %s...", device.host, device.id)
        if isinstance(device, connection_recovery.LGDevice):
            await device.request_reconnect("driver connect", wake_on_lan=wake_on_lan)
        else:
            await device.connect()
        if not device.available:
            _LOG.debug(
                "[%s] Device %s reconnect ended without an active LG connection",
                device.host,
                device.id,
            )
            return
        _LOG.debug(
            "[%s] Device %s connected, sending attributes for subscribed entities",
            device.host,
            device.id,
        )
        state = device.state
        for entity_entry in api.configured_entities.get_all():
            entity_id = entity_entry.get("entity_id", "")
            entity = api.configured_entities.get(entity_id)
            if not isinstance(entity, LGEntity):
                continue
            device_id = entity.deviceid
            if device_id != device.id:
                continue
            if isinstance(entity, media_player.LGTVMediaPlayer):
                _LOG.debug(
                    "[%s] Sending attributes %s : %s",
                    device.host,
                    entity_id,
                    device.attributes,
                )
                api.configured_entities.update_attributes(
                    entity_id,
                    filter_attributes(device.attributes, ucapi.media_player.Attributes),
                )
            elif isinstance(entity, remote.LGRemote):
                api.configured_entities.update_attributes(
                    entity_id,
                    {
                        ucapi.remote.Attributes.STATE: remote.LG_REMOTE_STATE_MAPPING.get(
                            state
                        )
                    },
                )
            elif isinstance(entity, sensor.LGSensor):
                api.configured_entities.update_attributes(
                    entity_id, entity.update_attributes()
                )
            elif isinstance(entity, selector.LGSelect):
                api.configured_entities.update_attributes(
                    entity_id, entity.update_attributes()
                )

    except RuntimeError as ex:
        _LOG.error("[%s] Error while reconnecting to LG device %s", device.host, ex)


@api.listens_to(ucapi.Events.EXIT_STANDBY)
async def on_exit_standby() -> None:
    """
    Exit standby notification from Remote Two.

    Connect all LG TV instances.
    """
    _LOG.debug("Exit standby event: connecting device(s)")
    for configured in _configured_devices.values():
        # start background task
        try:
            await _LOOP.create_task(connect_device(configured))
        except WEBOSTV_EXCEPTIONS as ex:
            _LOG.error(
                "[%s] Error while reconnecting to the LG TV %s", configured.host, ex
            )


@api.listens_to(connection_recovery.WIFI_CHANGE_EVENT)
async def on_wifi_change(
    state: str | None = None, msg_data: dict[str, Any] | None = None
) -> None:
    """Resume only connections which were active before a Remote WiFi outage."""
    raw_state = state or (msg_data or {}).get("state")
    network_state = str(raw_state).upper() if raw_state is not None else ""
    _LOG.debug("WiFi change event: state=%s data=%s", network_state, msg_data)

    if network_state in connection_recovery.WIFI_UNAVAILABLE_STATES:
        _wifi_reconnect_devices.clear()
        for device_id, device in _configured_devices.items():
            reconnect_active = (
                isinstance(device, connection_recovery.LGDevice)
                and device.reconnect_active
            )
            if device.is_connected or reconnect_active:
                _wifi_reconnect_devices.add(device_id)
        _LOG.debug(
            "WiFi unavailable, remember reconnect state for devices: %s",
            sorted(_wifi_reconnect_devices),
        )
        return

    if network_state != connection_recovery.WIFI_CONNECTED:
        return

    reconnect_devices = set(_wifi_reconnect_devices)
    for device_id, device in _configured_devices.items():
        if isinstance(device, connection_recovery.LGDevice) and device.reconnect_active:
            reconnect_devices.add(device_id)
    _wifi_reconnect_devices.clear()

    if not reconnect_devices:
        _LOG.debug("WiFi connected, no LG connection needs to be resumed")
        return

    _LOG.debug(
        "WiFi connected, resume LG connection for devices: %s",
        sorted(reconnect_devices),
    )
    for device_id in reconnect_devices:
        device = _configured_devices.get(device_id)
        if device is None:
            continue
        if isinstance(device, connection_recovery.LGDevice):
            device.request_reconnect("WiFi connected")
        else:
            _create_task(device.connect(), f"WiFi reconnect task for {device.id}")


@api.listens_to(ucapi.Events.SUBSCRIBE_ENTITIES)
async def on_subscribe_entities(entity_ids: list[str]) -> None:
    """
    Subscribe to given entities.

    :param entity_ids: entity identifiers.
    """
    _LOG.debug("Subscribe entities event: %s", entity_ids)
    for entity_id in entity_ids:
        entity = api.configured_entities.get(entity_id)
        if not isinstance(entity, LGEntity):
            _LOG.warning("Subscribed entity %s is not configured", entity_id)
            continue
        device_id = entity.deviceid
        if device_id in _configured_devices:
            device = _configured_devices[device_id]
            state = device.state
            if isinstance(entity, media_player.LGTVMediaPlayer):
                api.configured_entities.update_attributes(
                    entity_id,
                    filter_attributes(device.attributes, ucapi.media_player.Attributes),
                )
            elif isinstance(entity, remote.LGRemote):
                api.configured_entities.update_attributes(
                    entity_id,
                    {
                        ucapi.remote.Attributes.STATE: remote.LG_REMOTE_STATE_MAPPING.get(
                            state
                        )
                    },
                )
            elif isinstance(entity, sensor.LGSensor):
                api.configured_entities.update_attributes(
                    entity_id, entity.update_attributes()
                )
            elif isinstance(entity, selector.LGSelect):
                api.configured_entities.update_attributes(
                    entity_id, entity.update_attributes()
                )
            elif isinstance(entity, trackpad.LGTrackpad):
                api.configured_entities.update_attributes(
                    entity_id,
                    {ucapi.webview.Attributes.STATE: ucapi.webview.States.ON},
                )
            try:
                if not device.available:
                    if isinstance(device, connection_recovery.LGDevice):
                        await device.request_reconnect("entity subscription")
                    else:
                        await _LOOP.create_task(device.connect())
            except WEBOSTV_EXCEPTIONS as ex:
                _LOG.error(
                    "[%s] Error while reconnecting to the LG TV %s", device.host, ex
                )
            continue

        device = _device_configurations().get(device_id)
        if device:
            _configure_new_device(device, connect=True)
        else:
            _LOG.error(
                "[%s] Failed to subscribe entity %s: no LG TV configuration found",
                device_id,
                entity_id,
            )


@api.listens_to(ucapi.Events.UNSUBSCRIBE_ENTITIES)
async def on_unsubscribe_entities(entity_ids: list[str]) -> None:
    """On unsubscribe, we disconnect the objects and remove listeners for events."""
    _LOG.debug("Unsubscribe entities event: %s", entity_ids)
    devices_to_remove = set()
    for entity_id in entity_ids:
        entity = api.configured_entities.get(entity_id)
        if not isinstance(entity, LGEntity):
            continue
        device_id = entity.deviceid
        if device_id is None:
            continue
        devices_to_remove.add(device_id)

    # Keep devices that are used by other configured entities not in this list
    for entity_entry in api.configured_entities.get_all():
        entity_id = entity_entry.get("entity_id", "")
        if entity_id in entity_ids:
            continue
        entity = api.configured_entities.get(entity_id)
        if not isinstance(entity, LGEntity):
            continue
        device_id = entity.deviceid
        if device_id is None:
            continue
        if device_id in devices_to_remove:
            devices_to_remove.remove(device_id)

    for device_id in devices_to_remove:
        if device_id in _configured_devices:
            await _configured_devices[device_id].disconnect()
            _configured_devices[device_id].events.remove_all_listeners()


async def on_device_connected(device_id: str):
    """Handle device connection."""
    _LOG.debug("LG TV connected: %s", device_id)
    await api.set_device_state(ucapi.DeviceStates.CONNECTED)

    if device_id not in _configured_devices:
        _LOG.warning("LG TV %s is not configured", device_id)
        return

    for configured_entity in _get_entities(device_id):
        if configured_entity.entity_type == ucapi.EntityTypes.MEDIA_PLAYER:
            if (
                configured_entity.attributes[ucapi.media_player.Attributes.STATE]
                == ucapi.media_player.States.UNAVAILABLE
            ):
                api.configured_entities.update_attributes(
                    configured_entity.id,
                    {
                        ucapi.media_player.Attributes.STATE: ucapi.media_player.States.STANDBY
                    },
                )
        elif configured_entity.entity_type == ucapi.EntityTypes.REMOTE:
            if (
                configured_entity.attributes[ucapi.remote.Attributes.STATE]
                == ucapi.remote.States.UNAVAILABLE
            ):
                api.configured_entities.update_attributes(
                    configured_entity.id,
                    {ucapi.remote.Attributes.STATE: ucapi.remote.States.OFF},
                )
        elif configured_entity.entity_type == ucapi.EntityTypes.SENSOR:
            api.configured_entities.update_attributes(
                configured_entity.id,
                {ucapi.sensor.Attributes.STATE: ucapi.sensor.States.ON},
            )


async def on_device_disconnected(device_id: str):
    """Handle device disconnection."""
    _LOG.debug("LG TV disconnected: %s", device_id)

    for configured_entity in _get_entities(device_id):
        if configured_entity.entity_type == ucapi.EntityTypes.MEDIA_PLAYER:
            api.configured_entities.update_attributes(
                configured_entity.id,
                {
                    ucapi.media_player.Attributes.STATE: ucapi.media_player.States.UNAVAILABLE
                },
            )
        elif configured_entity.entity_type == ucapi.EntityTypes.REMOTE:
            api.configured_entities.update_attributes(
                configured_entity.id,
                {ucapi.remote.Attributes.STATE: ucapi.remote.States.UNAVAILABLE},
            )
        elif configured_entity.entity_type == ucapi.EntityTypes.SENSOR:
            api.configured_entities.update_attributes(
                configured_entity.id,
                {ucapi.sensor.Attributes.STATE: ucapi.sensor.States.UNAVAILABLE},
            )

    await api.set_device_state(ucapi.DeviceStates.DISCONNECTED)


async def on_device_connection_error(device_id: str, message):
    """Set entities of LG TV to state UNAVAILABLE if device connection error occurred."""
    _LOG.error(message)

    for configured_entity in _get_entities(device_id):
        if configured_entity.entity_type == ucapi.EntityTypes.MEDIA_PLAYER:
            api.configured_entities.update_attributes(
                configured_entity.id,
                {
                    ucapi.media_player.Attributes.STATE: ucapi.media_player.States.UNAVAILABLE
                },
            )
        elif configured_entity.entity_type == ucapi.EntityTypes.REMOTE:
            api.configured_entities.update_attributes(
                configured_entity.id,
                {ucapi.remote.Attributes.STATE: ucapi.remote.States.UNAVAILABLE},
            )
        elif configured_entity.entity_type == ucapi.EntityTypes.SENSOR:
            api.configured_entities.update_attributes(
                configured_entity.id,
                {ucapi.sensor.Attributes.STATE: ucapi.sensor.States.UNAVAILABLE},
            )
    await api.set_device_state(ucapi.DeviceStates.ERROR)


async def handle_device_address_change(device_id: str, address: str) -> None:
    """Update device configuration with changed IP address."""
    # TODO discover
    devices = _device_configurations()
    device = devices.get(device_id)
    if device and device.address != address:
        _LOG.info(
            "[%s] Updating IP address of configured LG TV %s: %s -> %s",
            address,
            device_id,
            device.address,
            address,
        )
        device.address = address
        devices.update(device)


async def on_device_update(device_id: str, update: dict[str, Any] | None) -> None:
    """
    Update attributes of configured media-player entity if device properties changed.

    :param device_id: device identifier
    :param update: dictionary containing the updated properties or None if
    """
    device = _configured_devices.get(device_id, None)
    if update is None:
        if device is None:
            return
        update = device.attributes
    else:
        _LOG.info("[%s] LG TV update: %s", device.host if device else device_id, update)

    attributes = None

    # Re-register entities if SOURCE_LIST changed (apps discovered)
    # This updates simple_commands and UI pages with new app launch commands
    # Only re-register if at least one entity is already configured by the Remote
    if MediaAttr.SOURCE_LIST in update:
        if device:
            device_config = _device_configurations().get(device_id)
            if device_config is None:
                _LOG.warning(
                    "[%s] LG TV %s has no persisted device configuration",
                    device.host,
                    device_id,
                )
                return

            # Re-register and maintain applist if wanted by user configuration
            if device_config.update_apps_list:
                # Check if any entity from this device is configured
                has_configured_entity = len(_get_entities(device_id)) > 0

                if device_config and has_configured_entity:
                    app_commands = device.app_buttons
                    _LOG.info(
                        "[%s] Apps discovered (%d apps), updating available entities with dynamic commands: %s",
                        device.host,
                        len(app_commands),
                        app_commands[:5]
                        if len(app_commands) > 5
                        else app_commands,  # Show first 5
                    )
                    # Re-register available entities with app commands
                    # Note: We don't remove configured entities as that breaks active subscriptions
                    # The Remote will pick up updated commands when it queries available entities
                    _register_available_entities(device_config, device)
                elif device_config and not has_configured_entity:
                    app_commands = device.app_buttons
                    _LOG.info(
                        "[%s] Apps discovered (%d apps), updating available entities with dynamic commands: %s",
                        device.host,
                        len(app_commands),
                        app_commands[:5]
                        if len(app_commands) > 5
                        else app_commands,  # Show first 5
                    )
                    # Re-register available entities with app commands so Remote sees them
                    _register_available_entities(device_config, device)

    # TODO awkward logic: this needs better support from the integration library
    _LOG.info(
        "[%s] Update device %s for configured devices %s",
        device.host if device else device_id,
        device_id,
        api.configured_entities,
    )
    for configured_entity in _get_entities(device_id):
        if isinstance(configured_entity, media_player.LGTVMediaPlayer):
            attributes = filter_attributes(update, ucapi.media_player.Attributes)
        elif isinstance(configured_entity, remote.LGRemote):
            attributes = configured_entity.filter_changed_attributes(update)
        elif isinstance(configured_entity, sensor.LGSensor):
            attributes = configured_entity.update_attributes(update)
        elif isinstance(configured_entity, selector.LGSelect):
            attributes = configured_entity.update_attributes(update)
        elif isinstance(configured_entity, trackpad.LGTrackpad):
            continue  # the page gets the state of the TV by itself

        if attributes:
            api.configured_entities.update_attributes(configured_entity.id, attributes)


def _get_entities(device_id: str, include_all=False) -> list[LGEntity]:
    """
    Return all associated entities of the given AVR.

    :param device_id: the AVR identifier
    :param include_all: include both configured and available entities
    :return: list of entities
    """
    entities = []
    for entity_entry in api.configured_entities.get_all():
        entity = api.configured_entities.get(entity_entry.get("entity_id", ""))
        if not isinstance(entity, LGEntity) or entity.deviceid != device_id:
            continue
        entities.append(entity)
    if not include_all:
        return entities
    for entity_entry in api.available_entities.get_all():
        entity = api.available_entities.get(entity_entry.get("entity_id", ""))
        if not isinstance(entity, LGEntity) or entity.deviceid != device_id:
            continue
        entities.append(entity)
    return entities


def _configure_new_device(
    device_config: config.LGConfigDevice, connect: bool = True
) -> None:
    """
    Create and configure a new device.

    Supported entities of the device are created and registered in the integration library as available entities.

    :param device_config: the receiver configuration.
    :param connect: True: start connection to receiver.
    """
    update_global_settings()
    # the device may be already configured if the user changed settings of existing device
    existing_device = device_config.id in _configured_devices
    if existing_device:
        _LOG.debug(
            "[%s] Existing config device updated, update the running device %s",
            device_config.address,
            device_config,
        )
        device = _configured_devices[device_config.id]
        _create_task(
            _reconfigure_device(device, device_config, connect),
            f"Reconfigure task for {device.id}",
        )
    else:
        device = connection_recovery.LGDevice(device_config, loop=_LOOP)

        _create_task(
            on_device_connected(device.id),
            f"Initial device connected task for {device.id}",
        )
        # device.events.on(lg.Events.CONNECTED, on_device_connected)
        # device.events.on(lg.Events.DISCONNECTED, on_device_disconnected)
        device.events.on(lg.Events.ERROR, on_device_connection_error)
        device.events.on(lg.Events.UPDATE, on_device_update)
        # TODO event change address
        # receiver.events.on(lg.Events.IP_ADDRESS_CHANGED, handle_lg_address_change)
        # receiver.connect()
        _configured_devices[device.id] = device

    if connect and not existing_device:
        # start background connection task
        try:
            if isinstance(device, connection_recovery.LGDevice):
                device.request_reconnect("new device configuration")
            else:
                _create_task(device.connect(), f"Connect task for {device.id}")
        except WEBOSTV_EXCEPTIONS as ex:
            _LOG.debug(
                "[%s] Could not connect to device, probably because it is starting with magic packet %s",
                device.host,
                ex,
            )
    _register_available_entities(device_config, device)


async def _reconfigure_device(
    device: lg.LGDevice,
    device_config: config.LGConfigDevice,
    connect: bool,
) -> None:
    """Apply new settings after the old client is fully disconnected."""
    await device.disconnect()
    device.update_config(device_config)
    if connect:
        if isinstance(device, connection_recovery.LGDevice):
            await device.request_reconnect("device reconfiguration")
        else:
            await device.connect()


async def _suspend_device_for_pairing(device_id: str) -> None:
    """Stop the configured client so setup can open an exclusive pairing connection."""
    if device := _configured_devices.get(device_id):
        _LOG.debug("[%s] Suspend running connection for re-pairing", device.host)
        await device.disconnect()


async def _resume_device_after_pairing_failure(device_id: str) -> None:
    """Restore the configured client when setup could not obtain a new key."""
    if device := _configured_devices.get(device_id):
        _LOG.debug("[%s] Resume connection after failed re-pairing", device.host)
        if isinstance(device, connection_recovery.LGDevice):
            device.request_reconnect("resume after failed re-pairing")
        else:
            _create_task(
                device.connect(), f"Resume after failed re-pairing for {device.id}"
            )


def _register_available_entities(
    device_config: config.LGConfigDevice, device: lg.LGDevice
) -> None:
    """
    Create entities for given receiver device and register them in the integration library as available entities.

    :param device_config: Receiver
    """
    # plain and simple for now: only one media_player per device
    entities = [
        media_player.LGTVMediaPlayer(device_config, device),
        remote.LGRemote(device_config, device),
        selector.LGInputSourceSelect(device_config, device),
        selector.LGPictureModeSelect(device_config, device),
        selector.LGAspectRatioSelect(device_config, device),
        selector.LGSoundOutputSelect(device_config, device),
        sensor.LGSensorInputSource(device_config, device),
        sensor.LGSensorVolume(device_config, device),
        sensor.LGSensorMuted(device_config, device),
        sensor.LGSensorSoundOutput(device_config, device),
    ]
    if _trackpad_server.running:
        entities.append(
            trackpad.LGTrackpad(
                device_config, _trackpad_server.webview_options(device_config.id)
            )
        )
    for entity in entities:
        if api.available_entities.contains(entity.id):
            api.available_entities.remove(entity.id)
        api.available_entities.add(entity)


def update_global_settings():
    """Update global settings."""
    client_log = "INFO"
    for device_config in _device_configurations().all():
        if device_config.log:
            client_log = os.getenv("UC_LOG_LEVEL", "DEBUG").upper()
            break
    _LOG.debug("Enable client logging : %s", client_log)
    logging.getLogger("aiowebostv").setLevel(client_log)


def on_device_added(device: config.LGConfigDevice) -> None:
    """Handle a newly added device in the configuration."""
    _LOG.debug("[%s] New device added: %s", device.address, device)
    _configure_new_device(device, connect=False)


def on_device_updated(device: config.LGConfigDevice) -> None:
    """Handle an updated device in the configuration."""
    _LOG.debug(
        "[%s] Device config updated: %s, reconnect with new configuration",
        device.address,
        device,
    )
    _configure_new_device(device, connect=True)


def on_device_removed(device: config.LGConfigDevice | None) -> None:
    """Handle a removed device in the configuration."""
    if device is None:
        _LOG.debug(
            "Configuration cleared, disconnecting & removing all configured LG TV instances"
        )
        for configured in _configured_devices.values():
            _create_task(_async_remove(configured), f"Remove task for {configured.id}")
        _configured_devices.clear()
        _wifi_reconnect_devices.clear()
        api.configured_entities.clear()
        api.available_entities.clear()
    else:
        _wifi_reconnect_devices.discard(device.id)
        if device.id in _configured_devices:
            _LOG.debug(
                "[%s] Disconnecting from removed LG TV %s", device.address, device.id
            )
            configured = _configured_devices.pop(device.id)
            _create_task(_async_remove(configured), f"Remove task for {configured.id}")
            for entity in _get_entities(configured.id):
                api.configured_entities.remove(entity.id)
                api.available_entities.remove(entity.id)


async def _async_remove(device: lg.LGDevice) -> None:
    """Disconnect from receiver and remove all listeners."""
    await device.disconnect()
    device.events.remove_all_listeners()


async def main():
    """Start the Remote Two integration driver."""
    logging.basicConfig()

    level = os.getenv("UC_LOG_LEVEL", "DEBUG").upper()
    logging.getLogger("lg").setLevel(level)
    # logging.getLogger("discover").setLevel(level)
    logging.getLogger("driver").setLevel(level)
    logging.getLogger("media_player").setLevel(level)
    logging.getLogger("remote").setLevel(level)
    logging.getLogger("select").setLevel(level)
    logging.getLogger("sensor").setLevel(level)
    logging.getLogger("config").setLevel(level)
    logging.getLogger("setup_flow").setLevel(level)
    logging.getLogger("trackpad").setLevel(level)
    logging.getLogger("aiowebostv").setLevel(level)

    devices = config.Devices(
        api.config_dir_path, on_device_added, on_device_removed, on_device_updated
    )
    config.devices = devices
    update_global_settings()
    # Before the entities are created: they need the address of the page
    await _trackpad_server.start()
    for device_config in devices.all():
        _configure_new_device(device_config, connect=False)

    _create_task(devices.handle_address_change(), "Address change handler task")

    await api.init(
        "driver.json",
        setup_flow.SetupFlow(
            api,
            suspend_device=_suspend_device_for_pairing,
            resume_device=_resume_device_after_pairing_failure,
        ).driver_setup_handler,
    )


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        _LOOP.close()
        trackpad.load_page()  # fails if the files of the page are not in the bundle
        print(f"LG TV driver imports OK (Python {sys.version.split()[0]})")
        sys.exit(0)
    _LOOP.run_until_complete(main())
    _LOOP.run_forever()
