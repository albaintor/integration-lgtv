"""
This module implements the AVR AVR receiver communication of the Remote Two integration driver.

:copyright: (c) 2025 by Albaintor.
:license: Mozilla Public License Version 2.0, see LICENSE for more details.
"""

# pylint: disable = C0302
import ast
import asyncio
import logging
import os
import re
import socket
import struct
import sys
import time
from asyncio import AbstractEventLoop, CancelledError, Future, Lock, Task, shield
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from functools import wraps
from typing import (
    Any,
    Awaitable,
    Callable,
    TypeVar,
    cast,
)

import aiowebostv.endpoints as ep
import cec
import config
import ucapi
from aiohttp import ClientConnectionResetError, ClientOSError
from aiowebostv import (
    WebOsClient,
    WebOsTvCommandError,
    WebOsTvConnectionError,
    WebOsTvState,
)
from aiowebostv.exceptions import WebOsTvResponseTypeError
from pyee.asyncio import AsyncIOEventEmitter
from ucapi.media_player import Attributes as MediaAttr
from ucapi.media_player import Features
from ucapi.media_player import MediaContentType as MediaType
from ucapi.media_player import States
from ucapi.select import Attributes as SelectAttributes
from ucapi.select import States as SelectStates
from ucapi.ui import UiPage

from aspect_ratios import (
    DEFAULT_ASPECT_RATIO_GENERATION,
    LG_ASPECT_RATIOS_GENERATION,
)
from config import LGConfigDevice
from const import (
    LG_ADDITIONAL_ENDPOINTS,
    LG_FEATURES,
    LG_PLAYSTATE,
    LG_PLAYSTATES,
    LG_POWER_OFF_STATES,
    LG_SOUND_OUTPUTS,
    LIVE_TV_APP_ID,
    WEBOSTV_EXCEPTIONS,
    LGSelects,
    LGSensors,
)
from picture_modes import DEFAULT_PICTURE_MODE, LG_PICTURE_MODES_GENERATION

_LOG = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 5
BUFFER_LIFETIME = 30
# Keep power-off pending through transient pointer WebSocket/TLS stalls, but
# expire it before a much later, unrelated TV session.
POWER_OFF_DEFERRED_LIFETIME = 60
CONNECTION_RETRIES = 20
CONNECT_LOCK_TIMEOUT = 20
# INIT_APPS_LAUNCH_DELAY = 10
ERROR_OS_WAIT = 0.5
MAX_DEFERRED_COMMANDS = 100
VOLUME_SET_INTERVAL = 0.2
VOLUME_TARGET_CONFIRM_TIMEOUT = 2.0
VOLUME_STALE_UPDATE_GRACE = 0.5
PICTURE_MODE_CONFIRM_INTERVAL = 0.25
PICTURE_MODE_CONFIRM_TIMEOUT = 2.0

SOURCE_IS_APP = "isApp"
SOURCE_IS_CEC = "isCec"

LUNA_SYSTEM_COMMAND = "luna"
LUNA_SYSTEM_ENDPOINT = "com.webos.settingsservice/setSystemSettings"
PICTURE_COMMAND = "picture"
CHANNEL_COMMAND = "channel"


class LGState(IntEnum):
    """State of device."""

    OFF = 0
    STANDBY = 1
    ON = 2


class Events(StrEnum):
    """Internal driver events."""

    CONNECTING = "CONNECTING"
    CONNECTED = "CONNECTED"
    DISCONNECTED = "DISCONNECTED"
    ERROR = "ERROR"
    UPDATE = "UPDATE"
    # IP_ADDRESS_CHANGED = 6


_RetryCallable = TypeVar(
    "_RetryCallable",
    bound=Callable[..., Awaitable[ucapi.StatusCodes]],
)


@dataclass(slots=True)
class DeferredCommand:
    """Deferred command executed when the device becomes reachable again."""

    callback: Callable[..., Awaitable[Any]]
    args: tuple[Any, ...] = ()
    kwargs: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.monotonic)
    ttl: float = BUFFER_LIFETIME
    future: Future[Any] | None = None

    def expired(self) -> bool:
        """Return True when the deferred command exceeded its lifetime."""
        return time.monotonic() - self.created_at > self.ttl


async def retry_call_command(
    timeout: float,
    bufferize: bool,
    func: Callable[..., Awaitable[ucapi.StatusCodes]],
    obj: "LGDevice",
    *args: Any,
    deferred_ttl: float = BUFFER_LIFETIME,
    propagate_status: bool = False,
    wake_epoch: int | None = None,
    **kwargs: Any,
) -> ucapi.StatusCodes:
    """Retry call command when failed."""
    # Launch reconnection task if not active
    # pylint: disable = W0212
    obj._reconnect_retry = 0
    connect_task = obj._ensure_connect_task()
    await asyncio.sleep(0)
    # If the command should be bufferized (and retried later) add it to the list and returns OK
    if bufferize:
        if wake_epoch is not None and wake_epoch != obj._wake_off_epoch:
            return ucapi.StatusCodes.OK
        if (
            func.__name__ == "_send_power_off"
            and args
            and args[0] != obj._power_off_generation
        ):
            return ucapi.StatusCodes.OK
        _LOG.debug(
            "[%s] Bufferize command %s %s", obj._device_config.address, func, args
        )
        await obj.defer_command(func, obj, *args, ttl=deferred_ttl, **kwargs)
        return ucapi.StatusCodes.OK
    try:
        # Else (no bufferize) wait (not more than "timeout" seconds) for the connection to complete
        async with asyncio.timeout(max(timeout - 1, 1)):
            await shield(connect_task)
    except asyncio.TimeoutError:
        # (Re)connection failed at least at given time
        if obj.state == States.OFF:
            log_function = _LOG.debug
        else:
            log_function = _LOG.error
        # Try to send the command anyway if connection timed out
        log_function(
            "[%s] Timeout for reconnect, command will probably fail",
            obj._device_config.address,
        )
    _LOG.debug(
        "[%s] Executing command %s on [%s]",
        obj._device_config.address,
        func.__name__,
        obj._name,
    )
    if not obj.is_connected:
        return ucapi.StatusCodes.SERVICE_UNAVAILABLE
    result = await func(obj, *args, **kwargs)
    return result if propagate_status else ucapi.StatusCodes.OK


def retry(
    *,
    timeout: float = 5,
    bufferize=False,
    no_error=False,
    power_on=False,
    deferred_ttl: float = BUFFER_LIFETIME,
    propagate_status: bool = False,
) -> Callable[[_RetryCallable], _RetryCallable]:
    """Retry command."""

    def decorator(func: _RetryCallable) -> _RetryCallable:
        @wraps(func)
        async def wrapper(
            obj: "LGDevice", *args: Any, **kwargs: Any
        ) -> ucapi.StatusCodes:
            """Wrap all command methods."""
            # pylint: disable = W0212
            retry_attempted = False
            wake_epoch = obj._wake_off_epoch if power_on else None
            try:
                if obj.available:
                    result = await func(obj, *args, **kwargs)
                    return result if propagate_status else ucapi.StatusCodes.OK
                _LOG.debug(
                    "[%s] Device is unavailable, connecting before executing command...",
                    obj._device_config.address,
                )
                retry_attempted = True
                if power_on:
                    if wake_epoch != obj._wake_off_epoch:
                        return ucapi.StatusCodes.OK
                    await obj._wake_for_command()
                return await retry_call_command(
                    timeout,
                    bufferize,
                    func,
                    obj,
                    *args,
                    deferred_ttl=deferred_ttl,
                    propagate_status=propagate_status,
                    wake_epoch=wake_epoch,
                    **kwargs,
                )
            # New bug "Received message 8:1008 is not WSMsgType.TEXT" for some commands (power_off at least)
            # pylint: disable = W0718
            except Exception as ex:
                if obj.state == States.OFF:
                    log_function = _LOG.debug
                else:
                    log_function = _LOG.error
                if retry_attempted:
                    log_function(
                        "[%s] Error calling %s on [%s]: %r",
                        obj._device_config.address,
                        func.__name__,
                        obj._name,
                        ex,
                    )
                    if not obj.is_connected:
                        return ucapi.StatusCodes.SERVICE_UNAVAILABLE
                    if no_error:
                        return ucapi.StatusCodes.OK
                    return ucapi.StatusCodes.BAD_REQUEST
                else:
                    log_function(
                        "[%s] Error calling %s on [%s]: %r trying to reconnect",
                        obj._device_config.address,
                        func.__name__,
                        obj._name,
                        ex,
                    )
                try:
                    if power_on:
                        if wake_epoch != obj._wake_off_epoch:
                            return ucapi.StatusCodes.OK
                        await obj._wake_for_command()
                    return await retry_call_command(
                        timeout,
                        bufferize,
                        func,
                        obj,
                        *args,
                        deferred_ttl=deferred_ttl,
                        propagate_status=propagate_status,
                        wake_epoch=wake_epoch,
                        **kwargs,
                    )
                except Exception as wex:
                    log_function(
                        "[%s] Error calling %s on [%s]: %r",
                        obj._device_config.address,
                        func.__name__,
                        obj._name,
                        wex,
                    )
                    if not obj.is_connected:
                        return ucapi.StatusCodes.SERVICE_UNAVAILABLE
                    if no_error:
                        return ucapi.StatusCodes.OK
                    return ucapi.StatusCodes.BAD_REQUEST
            # pylint: disable = W0718
            # except Exception as ex:
            #     _LOG.error("[%s] Unknown error %s %s", obj._device_config.address, func.__name__, ex)
            #     return ucapi.StatusCodes.BAD_REQUEST

        return cast(_RetryCallable, wrapper)

    return decorator


def create_magic_packet(mac_address: str) -> bytes:
    """Create a magic packet to wake on LAN."""
    addr_byte = mac_address.split(":")
    hw_addr = struct.pack(
        "BBBBBB",
        int(addr_byte[0], 16),
        int(addr_byte[1], 16),
        int(addr_byte[2], 16),
        int(addr_byte[3], 16),
        int(addr_byte[4], 16),
        int(addr_byte[5], 16),
    )
    return b"\xff" * 6 + hw_addr * 16


class LGDevice:
    """Representing a LG TV Device."""

    def __init__(
        self,
        device_config: LGConfigDevice,
        loop: AbstractEventLoop | None = None,
    ):
        """Create instance with given IP or hostname of AVR."""
        # identifier from configuration
        self._connecting = False
        self._device_config = device_config  # For reconnection
        self.id: str = device_config.id
        # friendly name from configuration
        self._name: str = device_config.name
        self._model_name = device_config.name
        self._serial_number = ""
        self.event_loop = loop or asyncio.get_running_loop()
        self.events = AsyncIOEventEmitter(self.event_loop)
        self._tv: WebOsClient = WebOsClient(
            host=device_config.address, client_key=device_config.key
        )
        self._available: bool = True
        self._volume = 0
        self._volume_command_lock = Lock()
        self._pending_volume_level: int | None = None
        self._volume_set_task: Task[None] | None = None
        self._volume_set_task_generation: int | None = None
        self._volume_set_generation = 0
        self._volume_target: int | None = None
        self._volume_target_deadline = 0.0
        self._volume_target_confirmed = False
        self._attr_is_volume_muted = False
        self._active_source = None
        self._sources = {}
        self._cec_devices: list[dict[str, Any]] = []
        self._cec_selections: dict[str, cec.CecSelection] = {}
        self._cec_task: Task[Any] | None = None
        self._cec_client: WebOsClient | None = None
        self._cec_signature: tuple[Any, ...] | None = None
        self._cec_generation = 0
        self._unique_id: str | None = None
        self._supported_features = LG_FEATURES
        self._paused = False
        self._media_type = MediaType.VIDEO
        self._media_title = ""
        self._media_image_url = ""
        self._attr_state = States.OFF
        # Last state sent to the Remote: _attr_state can be set to OFF locally
        # (power off command, connection loss) without being published.
        self._published_state: States | None = None
        self._connect_task: Task[None] | None = None
        # Client whose main SSAP socket may already be ready while pointer stalls.
        self._connecting_tv: WebOsClient | None = None
        self._background_tasks: set[Task[Any]] = set()
        self._deferred_commands: asyncio.Queue[DeferredCommand] = asyncio.Queue()
        self._power_off_generation = 0
        self._connect_lock = Lock()
        self._connect_lock_time: float = 0
        self._reconnect_retry = 0
        self._sound_output = None
        self._retry_wakeonlan = False
        self._wake_off_epoch = 0
        self._media_state: list[dict[str, Any]] | None = None
        self._picture_mode = ""
        self._picture_modes: dict[str, str] = {}
        self._picture_mode_direct_write_supported: bool | None = None
        self._picture_mode_update_task: Task[None] | None = None
        self._picture_mode_retries = 3
        self._aspect_ratio = ""
        self._aspect_ratios: dict[str, str] = {}
        self._aspect_ratio_generation: str | None = None
        self._aspect_ratio_direct_write_supported: bool | None = None
        self._aspect_ratio_retries = 3

        _LOG.debug("[%s] LG TV created", device_config.address)

    def update_config(self, device_config: LGConfigDevice):
        """Update existing configuration."""
        self._device_config = device_config
        if not device_config.enable_hdmi_cec:
            self._cec_generation += 1
            if self._cec_task and not self._cec_task.done():
                self._cec_task.cancel()
            self._cec_devices = []
            self._cec_signature = None
            if self.is_connected:
                updated: dict[str, Any] = {}
                self._update_sources(updated)
                if updated:
                    self.events.emit(Events.UPDATE, self.id, updated)
        else:
            self._schedule_cec_refresh(force=True)

    def _track_task(self, task: Task[Any]) -> Task[Any]:
        """Track background tasks to prevent lost exceptions and allow cancellation."""
        self._background_tasks.add(task)

        def _finalize_task(done_task: Task[Any]) -> None:
            self._background_tasks.discard(done_task)
            if done_task.cancelled():
                return
            try:
                if exception := done_task.exception():
                    _LOG.error(
                        "[%s] Background task failed: %s",
                        self._device_config.address,
                        exception,
                    )
            except CancelledError:
                return

        task.add_done_callback(_finalize_task)
        return task

    def _ensure_connect_task(self) -> Task[None]:
        """Return the current connect task, creating it when needed."""
        if self._connect_task is None or self._connect_task.done():
            self._connect_task = self._track_task(
                asyncio.create_task(self._connect_loop())
            )
        return self._connect_task

    @staticmethod
    def _normalize_volume_level(volume: float) -> int:
        """Normalize volume to the range accepted by LG webOS."""
        return max(0, min(100, int(round(float(volume)))))

    @staticmethod
    def _picture_mode_name(picture_mode: str) -> str:
        """Convert a webOS picture-mode identifier to its selector label."""
        return re.sub(r"([A-Z])", r" \1", picture_mode).strip().title()

    def _arm_volume_target(self, volume: int) -> None:
        """Record the optimistic volume target while webOS catches up."""
        self._volume_target = volume
        self._volume_target_deadline = time.monotonic() + VOLUME_TARGET_CONFIRM_TIMEOUT
        self._volume_target_confirmed = False

    def _clear_volume_target(self) -> None:
        """Clear optimistic volume state."""
        self._volume_target = None
        self._volume_target_deadline = 0.0
        self._volume_target_confirmed = False

    def _cancel_pending_volume_level(self) -> None:
        """Cancel a queued absolute volume command."""
        self._volume_set_generation += 1
        self._pending_volume_level = None
        self._clear_volume_target()

    def _should_ignore_volume_update(self, volume: float) -> bool:
        """Return True for stale TV volume updates while an absolute target is pending."""
        if self._volume_target is None:
            return False

        now = time.monotonic()
        if now >= self._volume_target_deadline:
            self._clear_volume_target()
            return False

        if int(round(volume)) == self._volume_target:
            if not self._volume_target_confirmed:
                self._volume_target_confirmed = True
                self._volume_target_deadline = now + VOLUME_STALE_UPDATE_GRACE
            return False

        _LOG.debug(
            "[%s] Ignoring stale volume update %s while target volume is %s",
            self._device_config.address,
            volume,
            self._volume_target,
        )
        return True

    async def _coalesced_set_volume_level(self, generation: int) -> None:
        """Send the latest absolute volume at a controlled rate."""
        next_send_at = time.monotonic() + VOLUME_SET_INTERVAL
        while generation == self._volume_set_generation:
            await asyncio.sleep(max(0.0, next_send_at - time.monotonic()))
            if generation != self._volume_set_generation:
                return

            async with self._volume_command_lock:
                if generation != self._volume_set_generation:
                    return
                target = self._pending_volume_level
                if target is None:
                    return

                self._pending_volume_level = None
                _LOG.debug(
                    "[%s] LG TV setting coalesced volume to %s",
                    self._device_config.address,
                    target,
                )
                next_send_at = time.monotonic() + VOLUME_SET_INTERVAL
                await self._tv.set_volume(target)

            if self._pending_volume_level is None:
                return

    async def defer_command(
        self,
        callback: Callable[..., Awaitable[Any]],
        *args: Any,
        ttl: float = BUFFER_LIFETIME,
        **kwargs: Any,
    ) -> Future[Any]:
        """Schedule a command to run later and expose its completion through a Future."""
        if self._deferred_commands.qsize() >= MAX_DEFERRED_COMMANDS:
            raise RuntimeError(
                f"Deferred command queue is full ({MAX_DEFERRED_COMMANDS})"
            )
        future: Future[Any] = self.event_loop.create_future()

        def _report_deferred_failure(result: Future[Any]) -> None:
            # Callers that buffer commands return OK without awaiting the Future.
            # Consume errors so no unhandled Future exception is emitted.
            if not result.cancelled():
                error = result.exception()
                if error is not None:
                    _LOG.warning(
                        "[%s] Deferred command %s failed: %s",
                        self._device_config.address,
                        getattr(callback, "__name__", callback),
                        error,
                    )

        future.add_done_callback(_report_deferred_failure)
        await self._deferred_commands.put(
            DeferredCommand(
                callback=callback, args=args, kwargs=kwargs, ttl=ttl, future=future
            )
        )
        return future

    def _cancel_deferred_power_off(self) -> None:
        """Discard older OFF intents without disturbing other queued commands."""
        self._power_off_generation += 1
        self._cancel_deferred_intent("_send_power_off")

    def _cancel_deferred_intent(self, callback_name: str) -> None:
        """Discard superseded commands of one kind, preserving FIFO order."""
        queue = self._deferred_commands
        retained: list[DeferredCommand] = []
        # No await: queue filtering is atomic on the driver's event loop.
        for _ in range(queue.qsize()):
            command = queue.get_nowait()
            if getattr(command.callback, "__name__", None) == callback_name:
                if command.future is not None and not command.future.done():
                    command.future.cancel()
                _LOG.debug(
                    "[%s] Cancelled superseded deferred %s", self._name, callback_name
                )
                queue.task_done()
            else:
                retained.append(command)
        for command in retained:
            queue.put_nowait(command)
            queue.task_done()

    async def _drain_deferred_commands(self) -> None:
        """Execute queued deferred commands in FIFO order."""
        if self._deferred_commands.empty():
            return

        _LOG.debug(
            "[%s] Connected, executing deferred commands", self._device_config.address
        )
        while not self._deferred_commands.empty():
            cmd = await self._deferred_commands.get()
            try:
                if cmd.future and cmd.future.cancelled():
                    continue
                if cmd.expired():
                    _LOG.debug(
                        "[%s] Deferred command expired: %s",
                        self._device_config.address,
                        cmd.callback,
                    )
                    if cmd.future and not cmd.future.done():
                        cmd.future.set_exception(
                            asyncio.TimeoutError("Deferred command expired")
                        )
                    continue

                result = await cmd.callback(*cmd.args, **cmd.kwargs)
                if (
                    isinstance(result, ucapi.StatusCodes)
                    and result != ucapi.StatusCodes.OK
                ):
                    _LOG.warning("[%s] Deferred command returned %s", self.id, result)
                if cmd.future and not cmd.future.done():
                    cmd.future.set_result(result)
            except CancelledError:
                _LOG.warning(
                    "[%s] Cancelled deferred command", self._device_config.address
                )
                if cmd.future and not cmd.future.done():
                    cmd.future.cancel()
                raise
            except Exception as ex:  # pylint: disable=W0718
                _LOG.warning(
                    "[%s] Error while calling deferred command %s",
                    self._device_config.address,
                    ex,
                )
                if cmd.future and not cmd.future.done():
                    cmd.future.set_exception(ex)
            finally:
                self._deferred_commands.task_done()

    async def _cancel_background_tasks(self) -> None:
        """Cancel all tracked background tasks except the current one."""
        current_task = asyncio.current_task()
        tasks = [
            task for task in list(self._background_tasks) if task is not current_task
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._background_tasks.clear()
        if current_task is not None:
            self._background_tasks.add(current_task)

    async def _cleanup_tv_client(self, tv: WebOsClient | None, reason: str) -> None:
        """Best-effort cleanup for a webOS client instance."""
        if tv is None:
            return
        try:
            _LOG.debug(
                "[%s] Cleanup TV connection after %s",
                self._device_config.address,
                reason,
            )
            tv.clear_state_update_callbacks()
            await tv.disconnect()
        except CancelledError:
            raise
        except Exception as ex:  # pylint: disable=W0718
            _LOG.debug(
                "[%s] Ignoring error while cleaning TV connection after %s: %s",
                self._device_config.address,
                reason,
                ex,
            )

    async def _wait_until_connected(self, timeout: float = 5.0) -> bool:
        """Wait until the TV websocket is ready."""
        start = time.monotonic()
        while time.monotonic() - start < timeout:
            if self.available and self._tv.connection is not None:
                return True
            await asyncio.sleep(0.1)
        return False

    async def register_websocket_events(self):
        """Activate websocket for listening if wanted. the websocket has to be recreated when the device goes off."""
        _LOG.info("[%s] LG TV Register websocket events", self._device_config.address)

        async def _on_state_changed(state: WebOsTvState):
            """State changed callback."""
            # Also mirror an empty media state (app closed, connection lost),
            # otherwise the last playing app would be remembered forever.
            self._media_state = state.media_state
            if self.media_state:
                self._paused = self.media_state.get(LG_PLAYSTATE, "playing") == "paused"
            await self._update_states(self._tv)

            # _LOG.debug("State changed:")
            # _LOG.debug(f"System info: {self._tv.tv_state.system_info}")
            # _LOG.debug(f"Software info: {self._tv.tv_state.software_info}")
            # _LOG.debug(f"Hello info: {self._tv.tv_state.hello_info}")
            # _LOG.debug(f"Channel info: {self._tv.tv_state.channel_info}")
            # _LOG.debug(f"Apps: {self._tv.tv_state.apps}")
            # _LOG.debug(f"Inputs: {self._tv.tv_state.inputs}")
            # _LOG.debug(f"Powered on: {self._tv.tv_state.power_state}")
            # _LOG.debug(f"App Id: {self._tv.tv_state.current_app_id}")
            # _LOG.debug(f"Channels: {self._tv.tv_state.channels}")
            # _LOG.debug(f"Current channel: {self._tv.tv_state.current_channel}")
            # _LOG.debug(f"Muted: {self._tv.tv_state.muted}")
            # _LOG.debug(f"Volume: {self._tv.tv_state.volume}")
            # _LOG.debug(f"Sound output: {self._tv.tv_state.sound_output}")

        async def _on_sound_output_changed(sound_output: str):
            if sound_output:
                if self._sound_output != sound_output:
                    self._sound_output = sound_output
                    self.events.emit(
                        Events.UPDATE,
                        self.id,
                        {
                            MediaAttr.SOUND_MODE: self.sound_output,
                            LGSelects.SELECT_SOUND_OUTPUT: {
                                SelectAttributes.CURRENT_OPTION: self.sound_output
                            },
                        },
                    )

        async def _on_aspect_ratio_changed(payload: dict[str, Any]):
            settings = payload.get("settings", {}) if payload else {}
            aspect_ratio = settings.get("arcPerApp")
            if not isinstance(aspect_ratio, str):
                return
            attributes = self._aspect_ratio_attributes(aspect_ratio)
            if attributes:
                self.events.emit(
                    Events.UPDATE,
                    self.id,
                    {LGSelects.SELECT_ASPECT_RATIO: attributes},
                )

        await self._tv.register_state_update_callback(_on_state_changed)
        await self._tv.subscribe_sound_output(_on_sound_output_changed)
        try:
            await self._tv.subscribe(
                _on_aspect_ratio_changed,
                ep.GET_SYSTEM_SETTINGS,
                payload={
                    "category": "aspectRatio",
                    "keys": ["arcPerApp"],
                    "current_app": True,
                },
            )
        # Aspect ratio settings are unavailable for some apps and older TVs.
        # pylint: disable=W0718
        except Exception as ex:
            _LOG.debug(
                "[%s] Aspect ratio subscription is unavailable: %s",
                self._device_config.address,
                ex,
            )

    def _schedule_cec_refresh(self, *, force: bool = False) -> Task[Any] | None:
        """Discover CEC outside the connection and state-update critical paths."""
        if not self._device_config.enable_hdmi_cec or not self.is_connected:
            return None
        tv = self._tv
        signature = (
            tv.tv_state.current_app_id,
            tuple(
                sorted(
                    "|".join(str(row.get(key)) for key in ("id", "appId", "label"))
                    for row in tv.tv_state.inputs.values()
                )
            ),
        )
        if self._cec_client is not tv:
            self._cec_client = tv
            self._cec_signature = None
            self._cec_devices = []
            self._cec_generation += 1
            if self._cec_task and not self._cec_task.done():
                self._cec_task.cancel()
        if self._cec_task and not self._cec_task.done():
            if signature == self._cec_signature:
                return self._cec_task
            self._cec_task.cancel()
        if not force and signature == self._cec_signature:
            return None
        self._cec_signature = signature
        self._cec_generation += 1
        generation = self._cec_generation
        self._cec_task = self._track_task(
            asyncio.create_task(self._refresh_cec_devices(tv, generation))
        )
        return self._cec_task

    async def _refresh_cec_devices(self, tv: WebOsClient, generation: int) -> None:
        """Read EIM with a bounded timeout, and publish only current-session data."""
        try:
            async with asyncio.timeout(3):
                response = await tv.request(cec.CEC_EIM_STATUS, payload={})
            devices = response.get("devices")
            if not isinstance(devices, list):
                raise ValueError("Missing EIM devices")
            if (
                self._tv is not tv
                or generation != self._cec_generation
                or not self._device_config.enable_hdmi_cec
                or not self.is_connected
            ):
                return
            self._cec_devices = [row for row in devices if isinstance(row, dict)]
            updated: dict[str, Any] = {}
            self._update_sources(updated)
            if updated:
                self.events.emit(Events.UPDATE, self.id, updated)
        except Exception as ex:
            _LOG.debug("[%s] Optional CEC refresh failed: %s", self.id, ex)

    async def _await_cec_source(self, source: str) -> cec.CecSelection | None:
        """Resolve an activity's source even while initial discovery is pending."""
        task = self._schedule_cec_refresh(force=True)
        if task:
            try:
                async with asyncio.timeout(3):
                    await shield(task)
            except TimeoutError:
                _LOG.debug("[%s] CEC discovery timed out", self.id)
        return self._cec_selections.get(source)

    def _stable_cec_sources(
        self, external_inputs: list[dict[str, Any]]
    ) -> list[tuple[str, cec.CecSelection]]:
        """Reserve published names across refreshes and restarts."""
        names = self._device_config.cec_source_names
        before = dict(names)
        reserved = set(names.values()) | set(self._sources)
        found = []
        for proposed, selection in cec.discover_children(
            external_inputs, self._cec_devices, set(self._sources)
        ):
            key = selection.parent_input_id + "|" + selection.unique_id
            name = names.get(key)
            if not name or name in self._sources:
                name = proposed
                suffix = 2
                while name in reserved:
                    name = f"{proposed} ({suffix})"
                    suffix += 1
                names[key] = name
            reserved.add(name)
            found.append((name, selection))
        if names != before and config.devices is not None:
            stored = config.devices.get(self.id)
            if stored is not None:
                stored.cec_source_names = dict(names)
                config.devices.update(stored)
        return found

    def _update_sources(self, updated_data: dict[str, Any]) -> None:
        """Update list of sources from current source, apps, inputs and CEC children."""
        current_source_list = self._sources
        current_cec_selections = self._cec_selections
        self._sources = {}
        self._cec_selections = {}
        active_source = None
        found_live_tv = False
        for app in self._tv.tv_state.apps.values():
            if app["id"] == LIVE_TV_APP_ID:
                found_live_tv = True
            if app["id"] == self._tv.tv_state.current_app_id:
                active_source = app["title"]
            self._sources[app["title"]] = app
            self._sources[app["title"]][SOURCE_IS_APP] = True

        external_inputs = list(self._tv.tv_state.inputs.values())
        for source in external_inputs:
            if source["appId"] == LIVE_TV_APP_ID:
                found_live_tv = True
            if source["appId"] == self._tv.tv_state.current_app_id:
                active_source = source["id"]
            self._sources[source["id"]] = source
            self._sources[source["id"]][SOURCE_IS_APP] = False

        # An empty TV state can occur during standby/reconnect. Preserve the last
        # known source list and its CEC selection metadata until inputs return.
        if not self._sources and current_source_list:
            self._sources = current_source_list
            self._cec_selections = (
                current_cec_selections if self._device_config.enable_hdmi_cec else {}
            )
            if not self._device_config.enable_hdmi_cec:
                self._sources = {
                    name: row
                    for name, row in self._sources.items()
                    if not row.get(SOURCE_IS_CEC)
                }
        else:
            for source_name, selection in (
                self._stable_cec_sources(external_inputs)
                if self._device_config.enable_hdmi_cec
                else []
            ):
                self._sources[source_name] = {
                    "id": source_name,
                    "label": source_name,
                    SOURCE_IS_APP: False,
                    SOURCE_IS_CEC: True,
                }
                self._cec_selections[source_name] = selection

            # EIM reports the selected child on its HDMI parent. Reflect that
            # child as the active source when the parent HDMI app is foreground.
            current_app_id = self._tv.tv_state.current_app_id
            for parent in self._cec_devices:
                parent_id = cec.row_input_id(parent)
                last_unique_id = cec.scalar(parent.get("lastUniqueId"))
                if not parent_id or not last_unique_id:
                    continue
                active_child = next(
                    (
                        name
                        for name, selection in self._cec_selections.items()
                        if selection.parent_input_id == parent_id
                        and selection.parent_app_id == current_app_id
                        and selection.unique_id == last_unique_id
                    ),
                    None,
                )
                if active_child:
                    active_source = active_child
                    break

        # Special handling of Live TV since it may not appear in the app or input lists.
        if self._sources and not found_live_tv and "Live TV" not in self._sources:
            app = {"id": LIVE_TV_APP_ID, "title": "Live TV"}
            if self._tv.tv_state.current_app_id == LIVE_TV_APP_ID:
                active_source = app["title"]
            self._sources["Live TV"] = app
            self._sources[app["title"]][SOURCE_IS_APP] = True

        # Always update SOURCE_LIST when source names or ordering change.
        if self._sources:
            new_source_list = self.source_list
            old_source_list = sorted(
                name
                for name, source in current_source_list.items()
                if source.get(SOURCE_IS_APP) is False
            ) + sorted(
                name
                for name, source in current_source_list.items()
                if source.get(SOURCE_IS_APP) is True
            )
            if new_source_list != old_source_list:
                _LOG.debug(
                    "[%s] Source list updated: %s",
                    self._device_config.address,
                    new_source_list,
                )
                updated_data[MediaAttr.SOURCE_LIST] = new_source_list
                updated_data[LGSelects.SELECT_INPUT_SOURCE] = {
                    SelectAttributes.OPTIONS: new_source_list
                }

        if active_source != self._active_source:
            _LOG.debug(
                "[%s] Active source %s", self._device_config.address, active_source
            )
            self._active_source = active_source
            updated_data[MediaAttr.SOURCE] = self._active_source
            updated_data[LGSensors.SENSOR_INPUT_SOURCE] = self._active_source
            select_data = updated_data.get(LGSelects.SELECT_INPUT_SOURCE, {})
            select_data[SelectAttributes.CURRENT_OPTION] = self._active_source
            updated_data[LGSelects.SELECT_INPUT_SOURCE] = select_data

    async def _update_states(self, data: WebOsClient | None) -> None:
        """Update entity state attributes."""
        # pylint: disable = R0915,R0914
        self._update_picture_modes()
        self._update_aspect_ratios()
        updated_data = {}
        if not self._sources:
            try:
                sources = await self._tv.get_inputs()
                _LOG.info(
                    "[%s] Empty sources, retrieve them %s",
                    self._device_config.address,
                    sources,
                )
                if sources is not None:
                    await self._tv.set_inputs_state(list(sources.values()))
                apps = await self._tv.get_apps()
                if apps is not None:
                    await self._tv.set_apps_state(apps)
                # pylint: disable = E1101
                await self._tv.set_current_app_state(
                    str(await self._tv.get_current_app())
                )
            # pylint: disable = W0718
            except Exception:
                pass

        if not self._picture_mode and self._picture_mode_retries > 0:
            try:
                picture_mode = await self.get_picture_mode()
                picture_mode_name = self._picture_mode_name(picture_mode)
                if picture_mode_name != self.picture_mode:
                    self._picture_mode = picture_mode_name
                    updated_data[LGSelects.SELECT_PICTURE_MODE] = {
                        SelectAttributes.CURRENT_OPTION: picture_mode_name
                    }
                    if picture_mode not in self._picture_modes.values():
                        _LOG.debug(
                            "[%s] Adding missing picture mode in the list : %s",
                            self._device_config.address,
                            picture_mode,
                        )
                        self._picture_modes[picture_mode_name] = picture_mode
                        updated_data[LGSelects.SELECT_PICTURE_MODE][
                            SelectAttributes.OPTIONS
                        ] = self.picture_modes
            except WEBOSTV_EXCEPTIONS as ex:
                _LOG.debug(
                    "[%s] Failed to extract current picture mode (unsupported?), will retry %s times : %s",
                    self._device_config.address,
                    self._picture_mode_retries,
                    ex,
                )
                self._picture_mode_retries -= 1

        self._schedule_cec_refresh()
        previous_source = self._active_source
        self._update_sources(updated_data)
        source_changed = previous_source != self._active_source
        if source_changed:
            self._aspect_ratio_retries = 3

        if (
            not self._aspect_ratio or source_changed
        ) and self._aspect_ratio_retries > 0:
            try:
                aspect_ratio = await self.get_aspect_ratio()
                updated_data[LGSelects.SELECT_ASPECT_RATIO] = (
                    self._aspect_ratio_attributes(aspect_ratio)
                )
                self._aspect_ratio_retries = 3
            # Aspect ratio settings can be locked by the active application.
            # pylint: disable=W0718
            except Exception as ex:
                _LOG.debug(
                    "[%s] Failed to extract current aspect ratio, will retry %s times: %s",
                    self._device_config.address,
                    self._aspect_ratio_retries,
                    ex,
                )
                self._aspect_ratio_retries -= 1

        if not updated_data.get(LGSelects.SELECT_ASPECT_RATIO):
            updated_data.pop(LGSelects.SELECT_ASPECT_RATIO, None)

        # Bug on LG library where power_state not updated, force it
        power_state: str | None = None
        try:
            power_state = (await self._tv.get_power_state()).get("state")
        # A failed query is not evidence that the TV switched off.
        # pylint: disable = W0718
        except Exception as ex:
            _LOG.debug(
                "[%s] Power state query failed: %s", self._device_config.address, ex
            )
        if power_state in (None, "", "Unknown"):
            cached_power = self._tv.tv_state.power_state
            if cached_power:
                power_state = cached_power.get("state")
        # pylint: disable = W0718
        if data and data.tv_state.sound_output:
            if self._sound_output != data.tv_state.sound_output:
                self._sound_output = data.tv_state.sound_output
                updated_data[MediaAttr.SOUND_MODE] = self.sound_output
                updated_data[LGSelects.SELECT_SOUND_OUTPUT] = {
                    SelectAttributes.CURRENT_OPTION: self.sound_output
                }
        elif self._sound_output is None:
            try:
                self._sound_output = await self._tv.get_sound_output()
                if self._sound_output:
                    updated_data[MediaAttr.SOUND_MODE] = self.sound_output
                    updated_data[LGSelects.SELECT_SOUND_OUTPUT] = {
                        SelectAttributes.CURRENT_OPTION: self.sound_output
                    }
                _LOG.debug(
                    "[%s] Sound output %s",
                    self._device_config.address,
                    self._sound_output,
                )
            except Exception as ex:
                _LOG.warning(
                    "[%s] Error extraction of sound output %s",
                    self._device_config.address,
                    ex,
                )

        # A transient SSAP failure on a live socket must not publish a false OFF.
        # A real standby report or a closed socket still clears stale media state.
        connection = self._tv.connection
        if connection is None or connection.closed:
            state = States.OFF
        elif power_state in ("Active", "Screen Off"):
            state = (
                LG_PLAYSTATES.get(
                    self.media_state.get(LG_PLAYSTATE, "playing"), States.ON
                )
                if self.media_state
                else States.ON
            )
        elif power_state is not None and power_state in LG_POWER_OFF_STATES:
            state = States.OFF
        else:
            state = self.state
        if state != self.state or state != self._published_state:
            self._attr_state = state
            self._published_state = state
            updated_data[MediaAttr.STATE] = self.state

        muted = cast(bool, self._tv.tv_state.muted)
        if muted != self._attr_is_volume_muted:
            self._attr_is_volume_muted = muted
            updated_data[MediaAttr.MUTED] = self._attr_is_volume_muted
            updated_data[LGSensors.SENSOR_MUTED] = (
                "on" if self._attr_is_volume_muted else "off"
            )

        volume = data.tv_state.volume if data and data.tv_state else None
        if volume is None:
            volume = self._tv.tv_state.volume
        if volume is not None:
            volume = float(volume)
            if self._should_ignore_volume_update(volume):
                volume = None
            elif volume != self._volume:
                self._volume = volume
                updated_data[MediaAttr.VOLUME] = self._volume
                updated_data[LGSensors.SENSOR_VOLUME] = (
                    self._volume if self._volume else 0
                )

        media_type = MediaType.VIDEO
        if self._tv.tv_state.current_app_id == LIVE_TV_APP_ID:
            media_type = MediaType.TV_SHOW

        if media_type != self._media_type:
            self._media_type = media_type
            updated_data[MediaAttr.MEDIA_TYPE] = self._media_type

        media_title = ""
        if (
            self._tv.tv_state.current_app_id == LIVE_TV_APP_ID
            and self._tv.tv_state.current_channel is not None
        ):
            media_title = cast(
                str, self._tv.tv_state.current_channel.get("channelName")
            )

        if media_title != self._media_title:
            self._media_title = media_title
            updated_data[MediaAttr.MEDIA_TITLE] = self._media_title

        # TODO playing / paused state to update
        media_image_url = ""
        if self._tv.tv_state.current_app_id in self._tv.tv_state.apps:
            icon: str = self._tv.tv_state.apps[self._tv.tv_state.current_app_id][
                "largeIcon"
            ]
            if not icon.startswith("http"):
                icon = self._tv.tv_state.apps[self._tv.tv_state.current_app_id]["icon"]
            media_image_url = icon
        if media_image_url != self._media_image_url:
            self._media_image_url = media_image_url
            updated_data[MediaAttr.MEDIA_IMAGE_URL] = self._media_image_url

        sound_output = self._tv.tv_state.sound_output
        if sound_output and sound_output != self._sound_output:
            self._sound_output = sound_output
            updated_data[MediaAttr.SOUND_MODE] = self.sound_output
            updated_data[LGSelects.SELECT_SOUND_OUTPUT] = {
                SelectAttributes.CURRENT_OPTION: self.sound_output
            }

        if updated_data:
            _LOG.debug(
                "[%s] Updated data %s", self._device_config.address, updated_data
            )
            self.events.emit(Events.UPDATE, self.id, updated_data)

    async def _run_buffered_commands(self):
        """Backward-compatible wrapper around deferred command execution."""
        try:
            await self._drain_deferred_commands()
        except RuntimeError:
            pass

    def _update_picture_modes(self) -> None:
        if not self._picture_modes and (generation := self.model_version):
            _LOG.debug(
                "[%s] LG model found : %s", self._device_config.address, generation
            )
            modes = LG_PICTURE_MODES_GENERATION.get(generation, None)
            if modes is None:
                modes = LG_PICTURE_MODES_GENERATION[DEFAULT_PICTURE_MODE]
            self._picture_modes = {}
            for mode in modes:
                self._picture_modes[self._picture_mode_name(mode)] = mode
            self.events.emit(
                Events.UPDATE,
                self.id,
                {
                    LGSelects.SELECT_PICTURE_MODE: {
                        SelectAttributes.OPTIONS: self.picture_modes
                    }
                },
            )

    def _update_aspect_ratios(self) -> None:
        """Load candidate aspect ratios for the detected model generation."""
        generation = self.model_version
        if generation is None or generation == self._aspect_ratio_generation:
            return

        ratios = LG_ASPECT_RATIOS_GENERATION.get(
            generation,
            LG_ASPECT_RATIOS_GENERATION[DEFAULT_ASPECT_RATIO_GENERATION],
        )
        current_value = self._aspect_ratios.get(self._aspect_ratio)
        self._aspect_ratios = dict(ratios)
        self._aspect_ratio_generation = generation

        if current_value and current_value not in self._aspect_ratios.values():
            self._aspect_ratios[current_value] = current_value

        _LOG.debug(
            "[%s] Aspect ratios loaded for LG generation %s: %s",
            self._device_config.address,
            generation,
            self.aspect_ratios,
        )
        self.events.emit(
            Events.UPDATE,
            self.id,
            {
                LGSelects.SELECT_ASPECT_RATIO: {
                    SelectAttributes.OPTIONS: self.aspect_ratios
                }
            },
        )

    def _aspect_ratio_attributes(self, value: str) -> dict[str, Any]:
        """Apply a raw webOS aspect ratio and return changed select attributes."""
        attributes: dict[str, Any] = {}
        option = next(
            (label for label, raw in self._aspect_ratios.items() if raw == value),
            None,
        )
        if option is None:
            option = value
            self._aspect_ratios[option] = value
            attributes[SelectAttributes.OPTIONS] = self.aspect_ratios

        if option != self._aspect_ratio:
            self._aspect_ratio = option
            attributes[SelectAttributes.CURRENT_OPTION] = option

        return attributes

    async def _connect_loop(self) -> None:
        """Connect loop.

        After sending magic packet we need to wait for the device to be accessible from network or maybe the
        device has shutdown by itself.
        """
        try:
            while True:
                try:
                    await self.connect()
                    if self._tv.tv_state.is_on:
                        _LOG.debug(
                            "[%s] LG TV connection succeeded",
                            self._device_config.address,
                        )
                        self._update_picture_modes()
                        break
                except CancelledError:
                    _LOG.debug(
                        "[%s] LG TV connect task cancelled", self._device_config.address
                    )
                    break
                # pylint: disable=W0718
                except Exception as ex:
                    _LOG.warning(
                        "[%s] LG TV connection failed %s",
                        self._device_config.address,
                        ex,
                    )
                self._reconnect_retry += 1
                self._attr_state = States.OFF
                if self._reconnect_retry > CONNECTION_RETRIES:
                    _LOG.debug(
                        "[%s] LG not connected abort retries",
                        self._device_config.address,
                    )
                    break
                if self._retry_wakeonlan:
                    self.wakeonlan()
                _LOG.debug(
                    "[%s] LG not connected, retry %s / %s",
                    self._device_config.address,
                    self._reconnect_retry,
                    CONNECTION_RETRIES,
                )
                await asyncio.sleep(DEFAULT_TIMEOUT)
        except CancelledError:
            _LOG.debug("[%s] LG TV connect task cancelled", self._device_config.address)
        self._retry_wakeonlan = False
        self._connect_task = None
        self._reconnect_retry = 0

    async def connect(self):
        """Connect to the device."""
        # pylint: disable = R1702, R0915
        if self._connect_lock.locked():
            _LOG.debug("[%s] Connect already in progress", self._device_config.address)
            return
        try:
            async with self._connect_lock:
                self._connect_lock_time = time.monotonic()
                _LOG.debug("[%s] Connect", self._device_config.address)
                self._connecting = True
                old_tv = self._tv
                tv = WebOsClient(
                    host=self._device_config.address, client_key=self._device_config.key
                )
                self._connecting_tv = tv
                if old_tv.client_key == tv.client_key:
                    tv.signed_manifest = old_tv.signed_manifest
                try:
                    result = await tv.connect()
                except CancelledError:
                    await self._cleanup_tv_client(tv, "cancelled connection")
                    raise
                except WEBOSTV_EXCEPTIONS as ex:
                    cause = (
                        ex.__cause__ if isinstance(ex, WebOsTvConnectionError) else ex
                    )
                    if isinstance(cause, (ClientConnectionResetError, ClientOSError)):
                        _LOG.warning(
                            "[%s] Connection error, waiting %ss and retry connection",
                            self._device_config.address,
                            ERROR_OS_WAIT,
                        )
                        await self._cleanup_tv_client(tv, "connection retry")
                        await asyncio.sleep(ERROR_OS_WAIT)
                        tv = WebOsClient(
                            host=self._device_config.address,
                            client_key=self._device_config.key,
                        )
                        self._connecting_tv = tv
                        if old_tv.client_key == tv.client_key:
                            tv.signed_manifest = old_tv.signed_manifest
                        try:
                            result = await tv.connect()
                        except CancelledError:
                            await self._cleanup_tv_client(
                                tv, "cancelled retry connection"
                            )
                            raise
                        except WEBOSTV_EXCEPTIONS:
                            await self._cleanup_tv_client(tv, "failed retry connection")
                            raise
                    else:
                        await self._cleanup_tv_client(tv, "failed connection")
                        raise

                if not result or tv.connection is None:
                    _LOG.error(
                        "[%s] Connection process done but the connection is not available",
                        self._device_config.address,
                    )
                    await self._cleanup_tv_client(tv, "unavailable connection")
                    raise WebOsTvCommandError(
                        "Connection process done but the connection is not available"
                    )

                _LOG.debug("[%s] Connection succeeded", self._device_config.address)
                self._tv = tv
                self.store_client_key(tv.client_key)
                try:
                    await self._update_states(None)
                    if not self._device_config.mac_address:
                        await self._update_system()
                    await self.register_websocket_events()
                    self._available = True
                    self._schedule_cec_refresh(force=True)
                    await self._run_buffered_commands()
                except CancelledError:
                    self._tv = old_tv
                    await self._cleanup_tv_client(tv, "cancelled connection setup")
                    raise
                except Exception:
                    self._tv = old_tv
                    await self._cleanup_tv_client(tv, "failed connection setup")
                    raise
                if old_tv is not tv:
                    await self._cleanup_tv_client(old_tv, "connection replacement")
        except CancelledError:
            self._available = False
            raise
        except WEBOSTV_EXCEPTIONS as ex:
            self._available = False
            _LOG.error(
                "[%s] Unable to connect : %s (%s)",
                self._device_config.address,
                ex,
                repr(ex),
            )
            self._ensure_connect_task()
        # pylint: disable=W0718
        except Exception as ex:
            self._available = False
            _LOG.error(
                "[%s] Unknown error, unable to connect : %s",
                self._device_config.address,
                ex,
            )
            self._ensure_connect_task()
        finally:
            # Always emit connected event even if the device is unreachable (off)
            self.events.emit(Events.CONNECTED, self.id)
            self._connecting = False
            self._connecting_tv = None
            _LOG.debug("[%s] Connection task ends", self._device_config.address)

    def store_client_key(self, client_key: str | None) -> None:
        """Keep the pairing key if the TV sent a new one."""
        if not client_key or client_key == self._device_config.key:
            return
        self._device_config.key = client_key
        if config.devices is not None:
            stored = config.devices.get(self.id)
            if stored is not None:
                stored.key = client_key
                config.devices.update(stored)

    async def reconnect(self):
        """Occurs when the TV has been turned off and on : the client has to be reset."""
        try:
            await self.connect()
        except WEBOSTV_EXCEPTIONS:
            pass

    async def _update_system(self) -> None:
        info = self._tv.tv_info
        self._model_name = info.system.get("modelName", "LG")
        self._serial_number = info.system.get("serialNumber")
        self._device_config.mac_address = info.software.get("device_id")

    def reset(self):
        """Reset values."""
        self._paused = False
        self._media_state = None

    async def disconnect(self):
        """Disconnect from TV."""
        _LOG.debug("[%s] Disconnect %s", self._device_config.address, self.id)
        try:
            if self._connect_task:
                self._connect_task.cancel()
                await asyncio.gather(self._connect_task, return_exceptions=True)
            await self._cancel_background_tasks()
            await self._cleanup_tv_client(self._tv, "disconnect")
        except CancelledError:
            self._available = False
            raise
        except WEBOSTV_EXCEPTIONS as ex:
            _LOG.error("[%s] Unable to update: %s", self._device_config.address, ex)
            self._available = False
        finally:
            self._connect_task = None
            self._available = False
            self.reset()

    @property
    def unique_id(self) -> str | None:
        """Return the unique ID of the device (serial number or mac address if none)."""
        return self._unique_id

    @property
    def is_connected(self) -> bool:
        """Connected state."""
        return self._available and self._tv.connection is not None

    @property
    def connecting(self) -> bool:
        """Return True during the first connection attempt, False if it is a retry."""
        return self._connecting and self._reconnect_retry == 0

    @property
    def pointer_client(self) -> WebOsClient | None:
        """Return the client if its pointer can be moved: the TV is on and the socket is open."""
        if (
            self.is_connected
            and self._tv.input_connection is not None
            and self._tv.tv_state.is_on
        ):
            return self._tv
        return None

    @property
    def apps(self) -> dict[str, str]:
        """Return the title of the apps by identifier, in the order of the TV."""
        return {
            app["id"]: app["title"]
            for app in self._tv.tv_state.apps.values()
            if app.get("title")
        }

    @property
    def inputs(self) -> dict[str, str]:
        """Return the label of the inputs by source name, HDMI-CEC sources included."""
        return {
            name: source.get("label") or name
            for name, source in self._sources.items()
            if source.get(SOURCE_IS_APP) is False
        }

    @property
    def attributes(self) -> dict[str, Any]:
        """Return the device attributes."""
        updated_data = {
            MediaAttr.STATE: self.state,
            MediaAttr.MUTED: self.is_volume_muted,
            MediaAttr.VOLUME: self.volume_level,
            MediaAttr.MEDIA_TYPE: self._media_type,
            MediaAttr.MEDIA_IMAGE_URL: self.media_image_url,
            MediaAttr.MEDIA_TITLE: self.media_title,
            MediaAttr.SOUND_MODE_LIST: self.sound_outputs,
            LGSensors.SENSOR_INPUT_SOURCE: self._active_source,
            LGSensors.SENSOR_VOLUME: self.volume_level,
            LGSensors.SENSOR_MUTED: "on" if self.is_volume_muted else "off",
            LGSelects.SELECT_INPUT_SOURCE: {
                SelectAttributes.OPTIONS: self.source_list,
                SelectAttributes.CURRENT_OPTION: self.source,
                SelectAttributes.STATE: SelectStates.ON,
            },
            LGSelects.SELECT_PICTURE_MODE: {
                SelectAttributes.OPTIONS: self.picture_modes,
                SelectAttributes.CURRENT_OPTION: self.picture_mode,
                SelectAttributes.STATE: SelectStates.ON,
            },
            LGSelects.SELECT_SOUND_OUTPUT: {
                SelectAttributes.OPTIONS: self.sound_outputs,
                SelectAttributes.CURRENT_OPTION: self.sound_output,
                SelectAttributes.STATE: SelectStates.ON,
            },
        }
        if self.source_list:
            updated_data[MediaAttr.SOURCE_LIST] = self.source_list
        if self.source:
            updated_data[MediaAttr.SOURCE] = self.source
        if self.sound_output:
            updated_data[MediaAttr.SOUND_MODE] = self.sound_output
        return updated_data

    @property
    def client(self) -> WebOsClient:
        """Return WebOs client instance."""
        return self._tv

    @property
    def available(self) -> bool:
        """Return True if device is available."""
        return self._available

    @available.setter
    def available(self, value: bool):
        """Set device availability and emit CONNECTED / DISCONNECTED event on change."""
        if self._available != value:
            self._available = value
            # self.events.emit(Events.CONNECTED if value else Events.DISCONNECTED, self.id)

    @property
    def host(self) -> str:
        """Return the host of the device as string."""
        return self._tv.host

    @property
    def state(self) -> States:
        """Return the cached state of the device."""
        return self._attr_state

    @property
    def supported_features(self) -> list[Features]:
        """Return supported features."""
        return self._supported_features

    @property
    def source_list(self) -> list[str]:
        """Return a list of available input sources."""
        sources_list = sorted(
            [
                source_name
                for (source_name, source) in self._sources.items()
                if source[SOURCE_IS_APP] is False
            ]
        )
        sources_list.extend(
            sorted(
                [
                    source_name
                    for (source_name, source) in self._sources.items()
                    if source[SOURCE_IS_APP] is True
                ]
            )
        )
        return sources_list

    @property
    def source(self) -> str:
        """Return the current input source."""
        return self._active_source if isinstance(self._active_source, str) else ""

    @staticmethod
    def _sanitize_app_name_for_command(app_name: str) -> str:
        """Convert app name to command format (e.g., 'YouTube' -> 'YOUTUBE', 'Disney+' -> 'DISNEY_PLUS')."""
        # Remove special characters and replace spaces/dashes with underscores
        sanitized = re.sub(
            r"[^\w\s-]", "", app_name
        )  # Remove special chars except spaces and dashes
        sanitized = re.sub(
            r"[\s-]+", "_", sanitized
        )  # Replace spaces and dashes with underscore
        return sanitized.upper()

    @property
    def app_buttons(self) -> list[str]:
        """Return list of LAUNCH_* commands for installed apps."""
        commands = []
        for source_name, source in self._sources.items():
            if source.get(SOURCE_IS_APP, False):
                command_name = (
                    f"LAUNCH_{self._sanitize_app_name_for_command(source_name)}"
                )
                commands.append(command_name)
        return sorted(commands)

    @property
    def apps_with_commands(self) -> dict[str, str]:
        """Return mapping of command names to app titles for installed apps."""
        mapping = {}
        for source_name, source in self._sources.items():
            if source.get(SOURCE_IS_APP, False):
                command_name = (
                    f"LAUNCH_{self._sanitize_app_name_for_command(source_name)}"
                )
                mapping[command_name] = source_name
        return mapping

    def generate_apps_ui_page(self) -> UiPage | None:
        """
        Generate dynamic UI page with app launch buttons.

        Creates a 4-column grid with up to 24 apps (6 rows).
        Returns None if no apps are available.
        """
        apps = [
            (name, source)
            for name, source in self._sources.items()
            if source.get(SOURCE_IS_APP, False)
        ]

        if not apps:
            return None

        # Sort apps alphabetically
        apps.sort(key=lambda x: x[0])

        # Limit to 24 apps (4x6 grid)
        apps = apps[:24]

        items = []
        for idx, (app_name, _) in enumerate(apps):
            row = idx // 4
            col = idx % 4
            command_name = f"LAUNCH_{self._sanitize_app_name_for_command(app_name)}"

            items.append(
                {
                    "command": {"cmd_id": command_name},
                    "text": app_name,
                    "location": {"x": col, "y": row},
                    "type": "text",
                }
            )

        return UiPage(
            **{
                "page_id": "LG_apps",
                "name": "Apps",
                "grid": {"width": 4, "height": 6},
                "items": items,
            }
        )

    @property
    def sound_output(self) -> str | None:
        """Return the current sound output."""
        if self._sound_output is None:
            return None
        if not isinstance(self._sound_output, str):
            _LOG.error(
                "[%s] Invalid sound output payload %s",
                self._device_config.address,
                self._sound_output,
            )
            return None
        _sound_output = LG_SOUND_OUTPUTS.get(self._sound_output)
        if _sound_output is None:
            _LOG.error(
                "[%s] Unknown sound output %s, report to developer",
                self._device_config.address,
                self._sound_output,
            )
        return _sound_output

    @property
    def sound_outputs(self) -> list[str]:
        """Return the current sound output."""
        return list(LG_SOUND_OUTPUTS.values())

    @property
    def is_volume_muted(self) -> bool:
        """Return boolean if volume is currently muted."""
        return self._attr_is_volume_muted

    @property
    def volume_level(self) -> float | None:
        """Volume level of the media player (0..100)."""
        return self._volume

    @property
    def media_image_url(self) -> str:
        """Image url of current playing media."""
        return self._media_image_url

    @property
    def media_title(self) -> str:
        """Title of current playing media."""
        return self._media_title

    @property
    def media_type(self) -> MediaType:
        """Current media type."""
        return self._media_type

    @property
    def media_state(self) -> dict[str, Any] | None:
        """Current media state."""
        if self._media_state is None or len(self._media_state) == 0:
            return None
        return self._media_state[0]

    @property
    def picture_modes(self) -> list[str]:
        """Available picture modes."""
        return list(self._picture_modes.keys())

    @property
    def picture_mode(self) -> str:
        """Current picture mode."""
        return self._picture_mode

    @property
    def aspect_ratios(self) -> list[str]:
        """Candidate aspect ratios for the current model generation."""
        return list(self._aspect_ratios.keys())

    @property
    def aspect_ratio(self) -> str:
        """Current aspect ratio."""
        return self._aspect_ratio

    @property
    def model_version(self) -> str | None:
        """Current model version."""
        if (
            self._tv is None
            or self._tv.tv_info is None
            or self._tv.tv_info.system is None
        ):
            return None
        model = self._tv.tv_info.system.get("modelName", None)
        if model is None:
            return None
        m = re.search(r"OLED\d{2,3}([A-Z])([0-9X])", model, re.IGNORECASE)
        if m:
            return f"{m.group(1)}{m.group(2)}".upper()  # ex "G3", "C1", "CX"
        return None

    async def power_toggle(self) -> ucapi.StatusCodes:
        """Toggle power."""
        lg_state = await self.check_connect()
        _LOG.debug(
            "[%s] Power toggle power state : %s", self._device_config.address, lg_state
        )
        if lg_state == LGState.ON:
            await self.power_off()
        else:
            await self.power_on()
        return ucapi.StatusCodes.OK

    def wakeonlan(self) -> None:
        """Send WOL command. to known mac addresses."""
        messages = []
        wol_port = self._device_config.wol_port
        if wol_port is None:
            wol_port = 9
        if self._device_config.mac_address is not None:
            _LOG.debug(
                "[%s] LG TV power on : sending magic packet to %s (wired)",
                self._device_config.address,
                self._device_config.mac_address,
            )
            messages.append(create_magic_packet(self._device_config.mac_address))

        if self._device_config.mac_address2 is not None:
            _LOG.debug(
                "[%s] LG TV power on : sending magic packet to %s (wifi)",
                self._device_config.address,
                self._device_config.mac_address2,
            )
            messages.append(create_magic_packet(self._device_config.mac_address2))

        if len(messages) > 0:
            broadcast = "<broadcast>"
            if (
                self._device_config.broadcast is not None
                and self._device_config.broadcast != "255.255.255.255"
            ):
                broadcast = self._device_config.broadcast
            socket_instance = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            socket_instance.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            if sys.platform == "win32":
                socket_instance.bind((os.getenv("UC_INTEGRATION_INTERFACE"), 0))
            for msg in messages:
                socket_instance.sendto(msg, (broadcast, wol_port))
            socket_instance.close()

    async def _deferred_wakeonlan(self, delay: float, off_epoch: int):
        """Best-effort delayed WakeOnLan while the Remote network comes back."""
        await asyncio.sleep(delay)
        if off_epoch != self._wake_off_epoch:
            _LOG.debug(
                "[%s] Cancelled stale delayed WakeOnLan", self._device_config.address
            )
            return
        if not self._retry_wakeonlan:
            return
        try:
            self.wakeonlan()
        except OSError as ex:
            _LOG.debug(
                "[%s] Deferred WakeOnLan skipped, network not ready: %s",
                self._device_config.address,
                ex,
            )

    async def check_connect(self) -> LGState:
        """Check power and connection state."""
        lg_state: LGState = LGState.ON
        # pylint: disable = W0718
        try:
            async with asyncio.timeout(5):
                state = await self._tv.get_power_state()
                state_value = state.get("state", None)
                if state_value is None or state_value == "Unknown":
                    if self._tv.tv_state.current_app_id in [None, ""]:
                        _LOG.debug(
                            "[%s] TV is already off [%s]",
                            self._device_config.address,
                            state,
                        )
                        lg_state = LGState.OFF
                elif state_value in ["Power Off", "Suspend", "Active Standby"]:
                    _LOG.debug(
                        "[%s] TV is in standby [%s]", self._device_config.address, state
                    )
                    lg_state = LGState.STANDBY
        except Exception as ex:
            _LOG.debug(
                "[%s] Could not get TV state, assuming off %s",
                self._device_config.address,
                ex,
            )
            lg_state = LGState.OFF
        if lg_state == LGState.OFF:
            _LOG.debug(
                "[%s] TV is not connected, calling connect", self._device_config.address
            )
            if not self._connect_task:
                _LOG.warning(
                    "[%s] Unable to update, LG TV probably off, running connect task",
                    self._device_config.address,
                )
                self._ensure_connect_task()
        else:
            _LOG.debug("[%s] TV is connected", self._device_config.address)
        return lg_state

    async def power_on(self) -> ucapi.StatusCodes:
        """Send power-on command to LG TV."""
        self._cancel_deferred_power_off()
        return await self._wake_for_command()

    async def _wake_for_command(self) -> ucapi.StatusCodes:
        """Wake the TV without invalidating a newer explicit OFF intent."""
        # pylint: disable = W0718
        _LOG.debug("[%s] Power on", self._device_config.address)
        try:
            ip_address = self._device_config.broadcast
            if ip_address is None:
                ip_address = "255.255.255.255"
            _LOG.debug(
                "[%s] LG TV power on : sending magic packet to %s on interface %s, port %s, broadcast %s",
                self._device_config.address,
                self._device_config.mac_address,
                self._device_config.interface,
                self._device_config.wol_port,
                ip_address,
            )
            # Arm retries before the first send: EXIT_STANDBY can be delivered
            # while the Remote still has no route, and a failed UDP broadcast must
            # not disable later Wake-on-LAN attempts.
            self._retry_wakeonlan = True
            try:
                self.wakeonlan()
            except OSError as ex:
                _LOG.debug(
                    "[%s] Initial WakeOnLan skipped, network not ready: %s",
                    self._device_config.address,
                    ex,
                )
            # Send another WakeOnLan request after a delay in case the Remote is waking up.
            self._track_task(
                asyncio.create_task(
                    self._deferred_wakeonlan(ERROR_OS_WAIT, self._wake_off_epoch)
                )
            )
            # This method power_on seems to no longer be supported
            self._track_task(asyncio.create_task(self.check_connect()))
            return ucapi.StatusCodes.OK
        except WEBOSTV_EXCEPTIONS as ex:
            _LOG.error("[%s] LG TV error power_on %s", self._device_config.address, ex)
        except Exception as ex:
            _LOG.error("[%s] LG TV error power_on %s", self._device_config.address, ex)
        # return ucapi.StatusCodes.BAD_REQUEST
        return ucapi.StatusCodes.OK

    async def power_off(self) -> ucapi.StatusCodes:
        """Send power off over an available main SSAP socket or buffer it."""
        # Do not send additional Wake-on-LAN packets after a power-off request.
        self._retry_wakeonlan = False
        self._wake_off_epoch += 1
        self._cancel_deferred_intent("_select_source")
        generation = self._power_off_generation
        if not self.is_connected:
            connecting_tv = self._connecting_tv
            # aiowebostv sets connection after SSAP registration, BEFORE opening
            # the optional input/pointer socket. POWER_OFF only needs main SSAP.
            if (
                connecting_tv is not None
                and connecting_tv.connection is not None
                and not connecting_tv.connection.closed
            ):
                try:
                    _LOG.debug(
                        "[%s] Sending POWER_OFF via registered main SSAP socket "
                        "while pointer connection is pending",
                        self._device_config.address,
                    )
                    await connecting_tv.command("request", ep.POWER_OFF)
                    if generation == self._power_off_generation:
                        self._attr_state = States.OFF
                    return ucapi.StatusCodes.OK
                except Exception as ex:  # pylint: disable=broad-exception-caught
                    _LOG.warning(
                        "[%s] Early POWER_OFF on main SSAP failed, buffering: %s",
                        self._device_config.address,
                        ex,
                    )
        if generation != self._power_off_generation:
            return ucapi.StatusCodes.OK
        return await self._send_power_off(generation)

    @retry(bufferize=True, deferred_ttl=POWER_OFF_DEFERRED_LIFETIME)
    async def _send_power_off(self, generation: int) -> ucapi.StatusCodes:
        """Power off via the main SSAP socket (no pointer or state query)."""
        if generation != self._power_off_generation:
            return ucapi.StatusCodes.OK
        _LOG.debug("[%s] Power off", self._device_config.address)
        await self._tv.command("request", ep.POWER_OFF)
        if generation == self._power_off_generation:
            self._attr_state = States.OFF
        return ucapi.StatusCodes.OK

    @retry()
    async def set_volume_level(self, volume: float | None) -> ucapi.StatusCodes:
        """Set volume level, range 0..100."""
        if volume is None:
            return ucapi.StatusCodes.BAD_REQUEST
        try:
            target = self._normalize_volume_level(volume)
        except (OverflowError, TypeError, ValueError):
            return ucapi.StatusCodes.BAD_REQUEST

        _LOG.debug(
            "[%s] LG TV queue volume target %s", self._device_config.address, target
        )
        self._pending_volume_level = target
        self._volume = float(target)
        self._arm_volume_target(target)
        self.events.emit(
            Events.UPDATE,
            self.id,
            {
                MediaAttr.VOLUME: self._volume,
                LGSensors.SENSOR_VOLUME: self._volume if self._volume else 0,
            },
        )
        if (
            self._volume_set_task is None
            or self._volume_set_task.done()
            or self._volume_set_task_generation != self._volume_set_generation
        ):
            self._volume_set_task_generation = self._volume_set_generation
            self._volume_set_task = self._track_task(
                asyncio.create_task(
                    self._coalesced_set_volume_level(self._volume_set_generation)
                )
            )
        return ucapi.StatusCodes.OK

    @retry()
    async def volume_up(self) -> ucapi.StatusCodes:
        """Send volume-up command to LG TV."""
        self._cancel_pending_volume_level()
        async with self._volume_command_lock:
            await self._tv.volume_up()
        return ucapi.StatusCodes.OK

    @retry()
    async def volume_down(self) -> ucapi.StatusCodes:
        """Send volume-down command to LG TV."""
        self._cancel_pending_volume_level()
        async with self._volume_command_lock:
            await self._tv.volume_down()
        return ucapi.StatusCodes.OK

    @retry()
    async def mute(self, muted: bool) -> ucapi.StatusCodes:
        """Send mute command to LG TV."""
        _LOG.debug("[%s] Sending mute: %s", self._device_config.address, muted)
        await self._tv.set_mute(muted)
        return ucapi.StatusCodes.OK

    @retry()
    async def media_play(self) -> ucapi.StatusCodes:
        """Send play command."""
        self._paused = False
        await self._tv.play()
        return ucapi.StatusCodes.OK

    @retry()
    async def media_pause(self) -> ucapi.StatusCodes:
        """Send media pause command to media player."""
        self._paused = True
        await self._tv.pause()
        return ucapi.StatusCodes.OK

    @retry()
    async def play_pause(self) -> ucapi.StatusCodes:
        """Send toggle-play-pause command to LG TV."""
        if self._paused or (
            self.media_state
            and self.media_state.get(LG_PLAYSTATE, "playing") == "paused"
        ):
            await self.media_play()
        else:
            await self.media_pause()
        return ucapi.StatusCodes.OK

    @retry()
    async def stop(self) -> ucapi.StatusCodes:
        """Send toggle-play-pause command to LG TV."""
        await self._tv.stop()
        return ucapi.StatusCodes.OK

    @retry()
    async def next(self) -> ucapi.StatusCodes:
        """Send next-track command to LG TV."""
        if self._tv.tv_state.current_app_id == LIVE_TV_APP_ID:
            await self._tv.channel_up()
        else:
            await self._tv.fast_forward()
        return ucapi.StatusCodes.OK

    @retry()
    async def previous(self) -> ucapi.StatusCodes:
        """Send previous-track command to LG TV."""
        if self._tv.tv_state.current_app_id == LIVE_TV_APP_ID:
            await self._tv.channel_down()
        else:
            await self._tv.rewind()
        return ucapi.StatusCodes.OK

    async def select_source_next(self) -> ucapi.StatusCodes:
        """Switch to next source."""
        if self._tv is None:
            return ucapi.StatusCodes.SERVICE_UNAVAILABLE
        sources: list[dict] = list(self._tv.tv_state.inputs.values())
        current_source = self.source
        if selection := self._cec_selections.get(current_source):
            current_source = selection.parent_input_id
        if not sources or len(sources) == 0:
            _LOG.error(
                "[%s] LG TV next input command : sources list is not feed yet",
                self._device_config.address,
            )
            return ucapi.StatusCodes.SERVICE_UNAVAILABLE
        if not current_source:
            current_source = sources[0]["id"]
        else:
            try:
                source = next(
                    (source for source in sources if source["id"] == current_source),
                    None,
                )
                if source is None:
                    return await self.select_source(sources[0]["id"])
                index = sources.index(source)
                index += 1
                if index >= len(sources):
                    index = 0
                current_source = sources[index]["id"]
            except (ValueError, AttributeError):
                current_source = sources[0]["id"]
        return await self.select_source(current_source)

    async def _select_cec_source(
        self, selection: cec.CecSelection
    ) -> ucapi.StatusCodes:
        """Validate a CEC child, send selection, and refresh asynchronously."""
        try:
            async with asyncio.timeout(3):
                before = await self._tv.request(cec.CEC_EIM_STATUS, payload={})
        except Exception as ex:  # pylint: disable=W0718
            _LOG.warning(
                "[%s] Unable to validate HDMI-CEC source %s: %s",
                self._device_config.address,
                selection.unique_id,
                ex,
            )
            return (
                ucapi.StatusCodes.BAD_REQUEST
                if self.is_connected
                else ucapi.StatusCodes.SERVICE_UNAVAILABLE
            )

        if not cec.contains_unique_id(before, selection):
            _LOG.warning(
                "[%s] HDMI-CEC source %s is no longer present on %s",
                self._device_config.address,
                selection.unique_id,
                selection.parent_input_id,
            )
            return ucapi.StatusCodes.BAD_REQUEST

        try:
            response = await self._tv.request(
                cec.CEC_LAUNCH_ENDPOINT,
                payload={
                    "id": selection.parent_app_id,
                    "params": {"id": "uniqueId", "value": selection.unique_id},
                },
            )
        except TimeoutError:
            self._schedule_cec_refresh(force=True)
            return (
                ucapi.StatusCodes.OK
                if self.is_connected
                else ucapi.StatusCodes.SERVICE_UNAVAILABLE
            )
        except Exception as ex:  # pylint: disable=W0718
            # Do not retry a launch with an uncertain outcome.
            _LOG.warning(
                "[%s] HDMI-CEC launch request failed for %s: %s",
                self._device_config.address,
                selection.unique_id,
                ex,
            )
            return (
                ucapi.StatusCodes.BAD_REQUEST
                if self.is_connected
                else ucapi.StatusCodes.SERVICE_UNAVAILABLE
            )

        if response.get("returnValue") is False:
            return ucapi.StatusCodes.BAD_REQUEST
        self._schedule_cec_refresh(force=True)
        return ucapi.StatusCodes.OK

    async def select_source(self, source: str | None) -> ucapi.StatusCodes:
        """Accept a new source intent before any reconnect or deferred execution."""
        if not source:
            return ucapi.StatusCodes.BAD_REQUEST
        self._cancel_deferred_power_off()
        return await self._select_source(source)

    @retry(bufferize=True, power_on=True, propagate_status=True)
    async def _select_source(self, source: str | None) -> ucapi.StatusCodes:
        """Send input_source command to LG TV."""
        if not source:
            return ucapi.StatusCodes.BAD_REQUEST
        _LOG.debug("[%s] LG TV set input: %s", self._device_config.address, source)
        try:
            if not self._tv.tv_state.is_on:
                raise WebOsTvCommandError
            # If sources is empty, device is not connected so raise error to trigger connection
            if not self._sources:
                raise WebOsTvCommandError
            source_dict = self._sources.get(source)
            if self._device_config.enable_hdmi_cec and (
                source_dict is None or source_dict.get(SOURCE_IS_CEC)
            ):
                selection = await self._await_cec_source(source)
                if selection is not None:
                    return await self._select_cec_source(selection)
                return ucapi.StatusCodes.BAD_REQUEST
            if source_dict is None:
                _LOG.warning(
                    "[%s] Source %s not found for %s",
                    self._device_config.address,
                    source,
                    self._sources,
                )
                return ucapi.StatusCodes.BAD_REQUEST
            if source_dict.get("title"):
                await self._tv.launch_app(source_dict["id"])
            elif source_dict.get("label"):
                await self._tv.set_input(source_dict["id"])
            _LOG.debug(
                "[%s] LG TV set input: %s succeeded",
                self._device_config.address,
                source,
            )
            return ucapi.StatusCodes.OK
        except WEBOSTV_EXCEPTIONS as ex:
            _LOG.error(
                "[%s] LG TV error select_source %s", self._device_config.address, ex
            )
            raise ex
        # pylint: disable = W0718
        except Exception as ex:
            if isinstance(ex, WEBOSTV_EXCEPTIONS):
                raise ex
            _LOG.error(
                "[%s] LG TV unknown error select_source %s",
                self._device_config.address,
                ex,
            )
        return ucapi.StatusCodes.BAD_REQUEST

    async def launch_app_by_name(self, app_name: str) -> ucapi.StatusCodes:
        """
        Launch app by name with fuzzy matching.

        Supports both exact matches and sanitized command format.
        Example: 'YOUTUBE' or 'YouTube' will match 'YouTube' app.
        """
        if not app_name:
            return ucapi.StatusCodes.BAD_REQUEST

        _LOG.debug(
            "[%s] Launching app by name: %s", self._device_config.address, app_name
        )

        # Try exact match first (case-insensitive)
        for source_name, source in self._sources.items():
            if source.get(SOURCE_IS_APP, False):
                if source_name.lower() == app_name.lower():
                    _LOG.debug(
                        "[%s] Found exact app match: %s",
                        self._device_config.address,
                        source_name,
                    )
                    return await self.select_source(source_name)

        # Try sanitized match (convert command format back to potential app name)
        # E.g., "YOUTUBE" or "DISNEY_PLUS" -> match against sanitized app names
        sanitized_search = app_name.upper().replace("_", " ")
        for source_name, source in self._sources.items():
            if source.get(SOURCE_IS_APP, False):
                sanitized_source = self._sanitize_app_name_for_command(source_name)
                if sanitized_source == sanitized_search.upper():
                    _LOG.debug(
                        "[%s] Found sanitized app match: %s",
                        self._device_config.address,
                        source_name,
                    )
                    return await self.select_source(source_name)

        # Try partial match as fallback
        for source_name, source in self._sources.items():
            if source.get(SOURCE_IS_APP, False):
                if app_name.lower() in source_name.lower():
                    _LOG.debug(
                        "[%s] Found partial app match: %s",
                        self._device_config.address,
                        source_name,
                    )
                    return await self.select_source(source_name)

        _LOG.warning("[%s] App not found: %s", self._device_config.address, app_name)
        return ucapi.StatusCodes.NOT_FOUND

    @retry(bufferize=True)
    async def select_sound_output(self, mode: str | None) -> ucapi.StatusCodes:
        """Set sound output."""
        if mode is None:
            return ucapi.StatusCodes.BAD_REQUEST
        _LOG.debug(
            "[%s] LG TV setting sound output to %s", self._device_config.address, mode
        )
        inv_map = {v: k for k, v in LG_SOUND_OUTPUTS.items()}
        sound_output = inv_map.get(mode)
        if sound_output is None:
            _LOG.debug(
                "[%s] LG TV invalid sound output %s from list (%s)",
                self._device_config.address,
                mode,
                inv_map,
            )
            return ucapi.StatusCodes.BAD_REQUEST
        response = await self._tv.change_sound_output(sound_output)
        _LOG.debug(
            "[%s] LG TV sound output response %s",
            self._device_config.address,
            response,
        )

        # Keep the integration state coherent immediately. Some TVs do not
        # publish a sound-output subscription update after a successful change.
        self._sound_output = sound_output
        self._tv.tv_state.sound_output = sound_output
        self.events.emit(
            Events.UPDATE,
            self.id,
            {
                MediaAttr.SOUND_MODE: self.sound_output,
                LGSelects.SELECT_SOUND_OUTPUT: {
                    SelectAttributes.CURRENT_OPTION: self.sound_output
                },
            },
        )
        return ucapi.StatusCodes.OK

    @retry()
    async def button(self, button: str) -> ucapi.StatusCodes:
        """Send a button command."""
        await self._tv.button(button)
        return ucapi.StatusCodes.OK

    @retry(bufferize=True)
    async def button_retry(self, button: str) -> ucapi.StatusCodes:
        """Send a button command and bufferize until connection is resolved."""
        await self._tv.button(button)
        return ucapi.StatusCodes.OK

    @retry()
    async def click(self) -> ucapi.StatusCodes:
        """Click where the TV pointer currently is."""
        await self._tv.click()
        return ucapi.StatusCodes.OK

    @retry()
    async def scroll(self, distance: int) -> ucapi.StatusCodes:
        """Scroll vertically, up with a positive distance and down with a negative one."""
        await self._tv.scroll(0, distance)
        return ucapi.StatusCodes.OK

    @retry(timeout=0.5, no_error=True)
    async def turn_screen_off(self, webos_ver="") -> ucapi.StatusCodes:
        """Turn TV Screen off."""
        epname = f"TURN_OFF_SCREEN_WO{webos_ver}" if webos_ver else "TURN_OFF_SCREEN"
        endpoint = getattr(ep, epname, None)
        if endpoint is None:
            endpoint = LG_ADDITIONAL_ENDPOINTS.get(epname, None)

        if endpoint is None:
            raise ValueError(f"there's no {epname} endpoint")

        await self._tv.request(endpoint, {"standbyMode": "active"})
        return ucapi.StatusCodes.OK

    @retry(timeout=0.5, no_error=True)
    async def turn_screen_on(self, webos_ver="") -> ucapi.StatusCodes:
        """Turn TV Screen on."""
        epname = f"TURN_ON_SCREEN_WO{webos_ver}" if webos_ver else "TURN_ON_SCREEN"
        endpoint = getattr(ep, epname, None)
        if endpoint is None:
            endpoint = LG_ADDITIONAL_ENDPOINTS.get(epname, None)

        if endpoint is None:
            raise ValueError(f"there's no {epname} endpoint")

        await self._tv.request(endpoint, {"standbyMode": "active"})
        return ucapi.StatusCodes.OK

    @retry()
    async def custom_command(self, command: str) -> ucapi.StatusCodes:
        """Call a custom command from string in format : endpoint {optional json parameters}."""
        arguments = command.split(" ", 1)
        if arguments[0] == LUNA_SYSTEM_COMMAND and len(arguments) == 2:
            # luna picture {...params}
            arguments = arguments[1].split(" ", 1)
            category = arguments[0]
            params = {"category": category}
            if len(arguments) == 2:
                params["settings"] = ast.literal_eval(arguments[1])
            endpoint = LUNA_SYSTEM_ENDPOINT
            _LOG.debug(
                "[%s] LG TV luna command %s %s",
                self._device_config.address,
                endpoint,
                params,
            )
            await self.call_luna_command(endpoint, params)
        elif arguments[0] == PICTURE_COMMAND and len(arguments) == 2:
            # picture backlight +10
            # picture contrast 80
            arguments = arguments[1].split(" ", 1)
            if len(arguments) != 2:
                return ucapi.StatusCodes.BAD_REQUEST
            option = arguments[0]
            value = arguments[1]
            relative = False
            if value.startswith("+") or value.startswith("-"):
                relative = True
            try:
                value = int(value)
            except ValueError as ex:
                _LOG.error("[%s] Wrong picture setting value %s", ex, value)
                return ucapi.StatusCodes.BAD_REQUEST
            _LOG.debug(
                "[%s] LG TV set picture setting %s %s %s",
                self._device_config.address,
                option,
                value,
                relative,
            )
            await self.set_picture_setting(option, value, relative)
        elif arguments[0] == CHANNEL_COMMAND and len(arguments) == 2:
            # channel '123'
            # channel 'MTV'
            await self.set_channel(arguments[1])
        else:
            arguments = command.split(" ", 1)
            endpoint = arguments[0]
            params = {}
            if len(arguments) == 2:
                params = ast.literal_eval(arguments[1])
            _LOG.debug(
                "[%s] LG TV custom command %s %s",
                self._device_config.address,
                endpoint,
                params,
            )
            await self._tv.request(endpoint, params)
        return ucapi.StatusCodes.OK

    async def call_luna_command(self, endpoint: str, params: dict) -> ucapi.StatusCodes:
        """Call a Luna command from string in format : endpoint {optional json parameters}.

        This method uses system dialogs to trigger command and dismiss the prompt.
        :param endpoint : Endpoint of the Luna command
        :param params : Dictionnary of optional parameters
        :returns: UC status code
        """
        await self.luna_command(endpoint, params)
        return ucapi.StatusCodes.OK

    async def luna_command(self, endpoint: str, params: dict) -> dict[str, Any]:
        """Call a Luna command from string in format : endpoint {optional json parameters}.

        This method uses system dialogs to trigger command and dismiss the prompt.
        :param endpoint : Endpoint of the Luna command
        :param params : Dictionnary of optional parameters
        :returns: Results dictionary
        """
        _LOG.debug(
            "[%s] LG TV custom command with alerts %s %s",
            self._device_config.address,
            endpoint,
            params,
        )
        if not endpoint.startswith("luna://"):
            endpoint = f"luna://{endpoint}"

        buttons = [{"label": "", "onClick": endpoint, "params": params}]
        payload = {
            "message": " ",
            "buttons": buttons,
            "onclose": {"uri": endpoint, "params": params},
            "onfail": {"uri": endpoint, "params": params},
        }

        ret = await self._tv.request(ep.CREATE_ALERT, payload)
        alertid = ret.get("alertId")
        if alertid is None:
            raise WebOsTvCommandError("Invalid alertId")
        await self._tv.request(ep.CLOSE_ALERT, payload={"alertId": alertid})
        return ret

    async def set_settings(self, category, settings, current_app=None):
        """Set settings for a given category. See available settings docs for details.

        current_app: bool (required by e.g. truMotionMode, aspectRatio setting)
        """
        params = {"category": category, "settings": settings}

        if current_app is not None:
            params["current_app"] = current_app

        return await self.call_luna_command(ep.LUNA_SET_SYSTEM_SETTINGS, params)

    async def get_system_settings(
        self, category: str, keys: list[str], current_app: bool | None = None
    ):
        """Get system settings. See available settings docs for details."""
        payload: dict[str, Any] = {"category": category, "keys": keys}
        if current_app is not None:
            payload["current_app"] = current_app
        return await self._tv.request(ep.GET_SYSTEM_SETTINGS, payload=payload)

    async def set_system_settings(self, category, settings, current_app=None):
        """Set system settings for a given category. See available settings docs for details.

        current_app: bool (required by e.g. truMotionMode, aspectRatio setting)
        """
        params = {"category": category, "settings": settings}
        if current_app is not None:
            params["current_app"] = current_app
        endpoint = LG_ADDITIONAL_ENDPOINTS.get("SET_SYSTEM_SETTINGS")
        if endpoint is None:
            raise ValueError("Missing SET_SYSTEM_SETTINGS endpoint")
        return await self._tv.request(endpoint, params)

    @retry()
    async def set_picture_setting(self, option: str, value: int, relative=False):
        """Set picture settings for a given picture option and given value.

        Value can be relative or absolute.
        @param option: Picture key
        @param value: Value to set
        @param relative: True if relative to current value
        :returns: UC status code
        """
        if relative:
            result = await self.get_system_settings(category="picture", keys=[option])
            current_value: int = int(result["settings"][option])
            value = min(max(current_value + value, 0), 100)
        return await self.call_luna_command(
            ep.LUNA_SET_SYSTEM_SETTINGS,
            {"category": "picture", "settings": {option: value}},
        )

    async def get_aspect_ratio(self) -> str:
        """Retrieve the aspect ratio for the active input or application."""
        result = await self.get_system_settings(
            "aspectRatio", keys=["arcPerApp"], current_app=True
        )
        return result["settings"]["arcPerApp"]

    @retry()
    async def set_aspect_ratio(self, aspect_ratio: str) -> ucapi.StatusCodes:
        """Set the aspect ratio for the active input or application."""
        value = self._aspect_ratios.get(aspect_ratio)
        if value is None:
            return ucapi.StatusCodes.BAD_REQUEST

        settings = {"arcPerApp": value}
        params: dict[str, Any] = {
            "category": "aspectRatio",
            "settings": settings,
            "current_app": True,
        }
        result: dict[str, Any] | None
        if self._aspect_ratio_direct_write_supported is False:
            result = await self.luna_command(ep.LUNA_SET_SYSTEM_SETTINGS, params)
        else:
            try:
                result = await self.set_system_settings(
                    "aspectRatio",
                    settings,
                    current_app=True,
                )
                self._aspect_ratio_direct_write_supported = True
            except WebOsTvResponseTypeError as ex:
                error = str(ex).lower()
                if "401" not in error and "insufficient permissions" not in error:
                    raise
                _LOG.debug(
                    "[%s] Direct aspect ratio selection is not permitted; "
                    "using Luna fallback",
                    self._device_config.address,
                )
                self._aspect_ratio_direct_write_supported = False
                result = await self.luna_command(ep.LUNA_SET_SYSTEM_SETTINGS, params)

        if result and result.get("returnValue") is True:
            attributes = self._aspect_ratio_attributes(value)
            if attributes:
                self.events.emit(
                    Events.UPDATE,
                    self.id,
                    {LGSelects.SELECT_ASPECT_RATIO: attributes},
                )
            return ucapi.StatusCodes.OK
        return ucapi.StatusCodes.BAD_REQUEST

    @retry()
    async def set_channel(self, channel: str) -> ucapi.StatusCodes:
        """Switch to given channel."""
        partial_match_channel_id = None
        perfect_match_channel_id = None
        channel_number = -1
        try:
            channel_number = int(channel)
        except ValueError:
            pass

        for channel_entry in self._tv.tv_state.channels or []:
            if channel == channel_entry["channelNumber"] or (
                channel_number != -1
                and channel_number == channel_entry["channelNumber"]
            ):
                perfect_match_channel_id = channel_entry["channelId"]
                break

            if channel.lower() == channel_entry["channelName"].lower():
                perfect_match_channel_id = channel_entry["channelId"]
                continue

            if channel.lower() in channel_entry["channelName"].lower():
                partial_match_channel_id = channel_entry["channelId"]

        if perfect_match_channel_id is not None:
            _LOG.debug(
                "[%s] Switching to channel %s with perfect match",
                self._device_config.address,
                perfect_match_channel_id,
            )
            await self._tv.set_channel(perfect_match_channel_id)
        elif partial_match_channel_id is not None:
            _LOG.debug(
                "[%s] Switching to channel %s with partial match",
                self._device_config.address,
                partial_match_channel_id,
            )
            await self._tv.set_channel(partial_match_channel_id)
        else:
            _LOG.error(
                "[%s] Switching to channel %s : not found in the list %s",
                self._device_config.address,
                channel,
                self._tv.tv_state.channels,
            )
            return ucapi.StatusCodes.BAD_REQUEST
        return ucapi.StatusCodes.OK

    async def update_picture_mode(self, new_mode: str | None):
        """Update picture mode."""
        expected_mode = self._picture_modes.get(new_mode) if new_mode else None
        deadline = time.monotonic() + PICTURE_MODE_CONFIRM_TIMEOUT

        while True:
            try:
                picture_mode = await self.get_picture_mode()
                if expected_mode is not None and picture_mode != expected_mode:
                    if time.monotonic() >= deadline:
                        _LOG.warning(
                            "[%s] Picture mode %s was not confirmed; TV still reports %s",
                            self._device_config.address,
                            expected_mode,
                            picture_mode,
                        )
                        return
                    _LOG.debug(
                        "[%s] Ignoring stale picture mode %s while waiting for %s",
                        self._device_config.address,
                        picture_mode,
                        expected_mode,
                    )
                    await asyncio.sleep(PICTURE_MODE_CONFIRM_INTERVAL)
                    continue

                picture_mode_name = self._picture_mode_name(picture_mode)
                if picture_mode_name != self.picture_mode:
                    self._picture_mode = picture_mode_name
                    update: dict[str, Any] = {
                        LGSelects.SELECT_PICTURE_MODE: {
                            SelectAttributes.CURRENT_OPTION: picture_mode_name
                        }
                    }
                    if picture_mode not in self._picture_modes.values():
                        _LOG.debug(
                            "[%s] Adding missing picture mode in the list : %s",
                            self._device_config.address,
                            picture_mode,
                        )
                        self._picture_modes[picture_mode_name] = picture_mode
                        update[LGSelects.SELECT_PICTURE_MODE][
                            SelectAttributes.OPTIONS
                        ] = self.picture_modes
                    self.events.emit(Events.UPDATE, self.id, update)
                return
            # pylint: disable = W0718
            except Exception as ex:
                _LOG.exception(
                    "[%s] Failed to retrieve picture mode %s",
                    self._device_config.address,
                    ex,
                )
                return

    async def get_picture_mode(self) -> str:
        """Retrieve current picture mode."""
        result = await self.get_system_settings("picture", keys=["pictureMode"])
        return result["settings"]["pictureMode"]

    @retry(propagate_status=True)
    async def set_picture_mode(self, picture_mode: str) -> ucapi.StatusCodes:
        """Set picture mode."""
        mode = self._picture_modes.get(picture_mode, None)
        if mode is None:
            return ucapi.StatusCodes.BAD_REQUEST
        params = {"category": "picture", "settings": {"pictureMode": mode}}
        results: dict[str, Any] | None
        if self._picture_mode_direct_write_supported is False:
            results = await self.luna_command(ep.LUNA_SET_SYSTEM_SETTINGS, params)
        else:
            try:
                results = await self.set_system_settings(
                    params["category"], params["settings"]
                )
                self._picture_mode_direct_write_supported = True
            except WebOsTvResponseTypeError as ex:
                error = str(ex).lower()
                unsupported_key = (
                    "picture" in error
                    and "doesn't support the key(s)" in error
                    and ("undefined" in error or "picturemode" in error)
                )
                if (
                    "401" not in error
                    and "insufficient permissions" not in error
                    and not unsupported_key
                ):
                    raise
                # Generic registration manifests used by newer webOS versions
                # may not receive WRITE_SETTINGS on older TVs. The alert
                # endpoint only needs WRITE_NOTIFICATION_TOAST and can invoke
                # the same Luna setting command when the alert is closed.
                _LOG.debug(
                    "[%s] Direct picture mode selection rejected by webOS; "
                    "using Luna fallback",
                    self._device_config.address,
                )
                results = await self.luna_command(ep.LUNA_SET_SYSTEM_SETTINGS, params)
                if results and results.get("returnValue") is True:
                    self._picture_mode_direct_write_supported = False
        if results and results.get("returnValue", None) is True:
            # Keep the selector on one of its advertised display values while
            # webOS applies the raw picture-mode identifier.
            self._picture_mode = picture_mode
            self.events.emit(
                Events.UPDATE,
                self.id,
                {
                    LGSelects.SELECT_PICTURE_MODE: {
                        SelectAttributes.CURRENT_OPTION: picture_mode
                    }
                },
            )
            previous_update = getattr(self, "_picture_mode_update_task", None)
            if previous_update is not None and not previous_update.done():
                previous_update.cancel()
            self._picture_mode_update_task = self._track_task(
                asyncio.create_task(self.update_picture_mode(picture_mode))
            )
            return ucapi.StatusCodes.OK
        return ucapi.StatusCodes.BAD_REQUEST

    async def get_configs(self) -> dict[str, Any] | None:
        """Extract device configuration."""
        return await self._tv.request(
            ep.GET_CONFIGS, payload={"configNames": ["tv.model.*"]}
        )
