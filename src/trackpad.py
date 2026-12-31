"""
Trackpad for the pointer of the TV, shown by a web view entity on the Remote.

The page comes from LG TV Trackpad (https://github.com/andysub/Unfolded-LG-trackpad), see
``trackpad_page/README.md``. This module serves it to the web view of the Remote and sends what
the finger does over the pointer socket that the integration already has open.

:copyright: (c) 2026 by Albaintor.
:license: Mozilla Public License Version 2.0, see LICENSE for more details.
"""

import asyncio
import hmac
import json
import logging
import math
import os
import secrets
import time
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

from aiohttp import ClientError, WSMsgType, web
from aiowebostv import WebOsClient, WebOsTvCommandError, WebOsTvError
from aiowebostv import endpoints as ep
from ucapi import EntityTypes, Webview
from ucapi.webview import Attributes, States, WebviewEntityOptions

import connection_recovery
import lg
from config import LGConfigDevice, LGEntity, create_entity_id

_LOG = logging.getLogger(__name__)

PAGE_DIR = Path(__file__).parent / "trackpad_page"
# Version of LG TV Trackpad the page was taken from, shown in its settings
PAGE_VERSION = "1.5.4"

# 10777 is the port of LG TV Trackpad itself, both can be installed
PORT = 10787
LOCALHOST = "127.0.0.1"
# Cookies are shared between all ports of a host, so the name must differ from LG TV Trackpad too
COOKIE = "lgtv_trackpad"
_SETTINGS_FILENAME = "trackpad.json"

# The page sends a ping every second while it is shown
PAGE_TIMEOUT = 30
MONITOR_INTERVAL = 1.0
# At most one reconnection request in this time, a moving finger sends 60 messages per second
RECONNECT_INTERVAL = 2.0
# A button pressed while the TV is being reconnected is dropped after this time
BUTTON_LIFETIME = 2.5
TEXT_TIMEOUT = 5
TEXT_FIELD_RETRY_DELAY = 5
TEXT_FIELD_RETRIES = 3
# Movements are sent in steps of at most this distance, the pointer stops short with longer ones
POINTER_STEP = 127
POINTER_MAX = 3000

# Pointer connections of a page, the one in use and a spare one
POINTER_CONNECTIONS = 2
POINTER_CONNECT_TIMEOUT = 10

TEXT_FIELD_URI = "com.webos.service.ime/registerRemoteKeyboard"
_TV_ERRORS = (WebOsTvError, OSError, TimeoutError)

# Settings of the page and their possible values, the first one is the default
OPTIONS: dict[str, tuple[str, ...]] = {
    "theme": ("classic", "fire", "miami", "terminal"),
    "effects": ("on", "off"),
    "start": ("last", "pointer", "swipe", "circle"),
    "speed": ("3", "1", "2", "4", "5"),
    "aim": ("off", "light", "normal"),
    "scroll": ("normal", "reversed"),
    "scrollspeed": ("3", "1", "2", "4", "5"),
    "glide": ("off", "on"),
    "strip": ("right", "left", "off"),
    "kbpop": ("off", "on"),
    "letters": ("us", "de", "ch", "fr", "es", "it", "se", "no", "dk"),
    "kbflip": ("no", "yes"),
}

# Buttons of the page and the name the TV has for them
BUTTONS: dict[str, str] = {
    "UP": "UP",
    "DOWN": "DOWN",
    "LEFT": "LEFT",
    "RIGHT": "RIGHT",
    "ENTER": "ENTER",
    "BACK": "BACK",
    "HOME": "HOME",
    "EXIT": "EXIT",
    "MENU": "MENU",
    "INFO": "INFO",
    "GUIDE": "GUIDE",
    "LIST": "LIST",
    "SUBTITLES": "CC",
    "RED": "RED",
    "GREEN": "GREEN",
    "YELLOW": "YELLOW",
    "BLUE": "BLUE",
    "PLAY": "PLAY",
    "PAUSE": "PAUSE",
    "STOP": "STOP",
    "REWIND": "REWIND",
    "FAST_FORWARD": "FASTFORWARD",
    "VOLUME_UP": "VOLUMEUP",
    "VOLUME_DOWN": "VOLUMEDOWN",
    "MUTE": "MUTE",
    "CHANNEL_UP": "CHANNELUP",
    "CHANNEL_DOWN": "CHANNELDOWN",
}

# What the buttons of the Remote do while the web view is shown in full screen. BACK and HOME keep
# their default and close it.
WEBVIEW_BUTTONS: dict[str, dict[str, str]] = {
    "DPAD_UP": {"action": "key", "key": "ArrowUp"},
    "DPAD_DOWN": {"action": "key", "key": "ArrowDown"},
    "DPAD_LEFT": {"action": "key", "key": "ArrowLeft"},
    "DPAD_RIGHT": {"action": "key", "key": "ArrowRight"},
    "DPAD_MIDDLE": {"action": "key", "key": "Enter"},
    # hold and slide to scroll
    "CHANNEL_UP": {"action": "key", "key": "ChannelUp"},
    "CHANNEL_DOWN": {"action": "key", "key": "ChannelDown"},
    # they zoom the page by default
    "VOLUME_UP": {"action": "pass"},
    "VOLUME_DOWN": {"action": "pass"},
    "MUTE": {"action": "pass"},
}


def load_page() -> dict[str, tuple[str, bytes]]:
    """
    Read the files of the page.

    :return: content type and content by name
    :raises OSError: if a file is missing
    """
    scripts = sorted((PAGE_DIR / "app").glob("*.js"))
    if not scripts:
        raise FileNotFoundError(f"No scripts in {PAGE_DIR / 'app'}")
    # The scripts are written to share one scope
    script = "\n".join(path.read_text(encoding="utf-8") for path in scripts)
    script = f'"use strict";\n(() => {{\n{script}\n}})();\n'
    return {
        "": ("text/html", (PAGE_DIR / "index.html").read_bytes()),
        "style.css": ("text/css", (PAGE_DIR / "style.css").read_bytes()),
        "app.js": ("text/javascript", script.encode()),
        "themes/fire.jpg": (
            "image/jpeg",
            (PAGE_DIR / "themes" / "fire.jpg").read_bytes(),
        ),
        "themes/miami.jpg": (
            "image/jpeg",
            (PAGE_DIR / "themes" / "miami.jpg").read_bytes(),
        ),
    }


def server_host() -> str | None:
    """
    Return the address to serve the page on, None if the Remote can't reach any.

    On the Remote the web view is on the same host. If the integration runs elsewhere, the page is
    served on the interface that is set for the integration.
    """
    if os.getenv("UC_EXTERNAL", "").lower() not in ("1", "true", "yes"):
        return LOCALHOST
    interface = os.getenv("UC_INTEGRATION_INTERFACE", "")
    return None if interface in ("", "0.0.0.0", "::") else interface


def pointer_steps(d_x: Any, d_y: Any) -> list[tuple[int, int]]:
    """Split a movement in steps the TV accepts."""
    x, y = _whole(d_x), _whole(d_y)
    count = math.ceil(max(abs(x), abs(y)) / POINTER_STEP)
    if not count:
        return []
    points = [(round(x * i / count), round(y * i / count)) for i in range(count + 1)]
    return [(b[0] - a[0], b[1] - a[1]) for a, b in zip(points, points[1:])]


def _whole(value: Any) -> int:
    """Return a distance as a limited whole number, 0 if it isn't a number."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0
    if not math.isfinite(value):
        return 0
    return max(-POINTER_MAX, min(POINTER_MAX, round(value)))


class PointerClient(connection_recovery.GracefulWebOsClient):
    """Additional connection to a TV, only for its pointer."""

    async def _get_states_and_subscribe_state_updates(self) -> None:
        """Do without the state of the TV, the main connection follows it."""

    async def input_command(self, message: str) -> None:
        """Send without logging: a moving finger would fill the log of the Remote."""
        if self.input_connection is None:
            raise WebOsTvCommandError("Pointer not connected")
        try:
            await self.input_connection.send_str(message)
        except (ClientError, ConnectionError) as ex:
            raise WebOsTvCommandError(f"Pointer connection lost: {ex}") from ex


class PointerConnections:
    """
    The pointer connections of an open page.

    Some versions of webOS seem to let only the newest pointer connection reach the whole screen,
    the pointer of an older one is held in a small area. The main connection is soon an older one:
    the LG app, Home Assistant or another Remote may connect after it. So the page opens its own.

    It also takes at least three open connections, as found in
    https://github.com/michalowskil/lovelace-touchpad-card/issues/7: the main one, a spare one and
    the one in use. A new one is opened before the oldest is closed.
    """

    def __init__(self, main: WebOsClient) -> None:
        """Start with the main connection of the TV."""
        self.main = main
        self._clients: deque[PointerClient] = deque()

    @property
    def client(self) -> WebOsClient:
        """Return the newest connection, the main one if there is no other."""
        for client in reversed(self._clients):
            if client.input_connection is not None:
                return client
        return self.main

    async def open(self) -> WebOsClient:
        """Open a new connection and use it from now on."""
        client = PointerClient(self.main.host, self.main.client_key)
        client.signed_manifest = self.main.signed_manifest
        try:
            async with asyncio.timeout(POINTER_CONNECT_TIMEOUT):
                await client.connect()
        except BaseException:
            await self._disconnect(client)
            raise
        self._clients.append(client)
        while len(self._clients) > POINTER_CONNECTIONS:
            await self._disconnect(self._clients.popleft())
        return client

    async def close(self) -> None:
        """Close all but the main connection."""
        clients = list(self._clients)
        self._clients.clear()
        await asyncio.gather(*(self._disconnect(client) for client in clients))

    @staticmethod
    async def _disconnect(client: PointerClient) -> None:
        """Close a connection, that it is broken doesn't matter any more."""
        with suppress(*_TV_ERRORS):
            await client.disconnect()


class LGTrackpad(LGEntity, Webview):
    """Web view entity showing the trackpad of a TV."""

    def __init__(
        self, config_device: LGConfigDevice, options: WebviewEntityOptions
    ) -> None:
        """Initialize the class."""
        self._config_device = config_device
        super().__init__(
            create_entity_id(config_device.id, EntityTypes.WEBVIEW),
            {
                "en": f"{config_device.get_device_part()}Trackpad",
                "fr": f"{config_device.get_device_part()}Pavé tactile",
            },
            options,
            attributes={Attributes.STATE: States.ON},
            icon="uc:mouse",
        )

    @property
    def deviceid(self) -> str:
        """Return the device identifier."""
        return self._config_device.id


class TrackpadServer:
    """Serves the page of every TV to the web view of the Remote."""

    def __init__(
        self, data_path: str, get_device: Callable[[str], lg.LGDevice | None]
    ) -> None:
        """
        Create the server.

        :param data_path: folder for the settings of the page
        :param get_device: returns the TV with the given identifier
        """
        self._settings_path = Path(data_path) / _SETTINGS_FILENAME
        self.get_device = get_device
        self._token = ""
        self._options: dict[str, dict[str, str]] = {}
        self._files: dict[str, tuple[str, bytes]] = {}
        self._pages: set[_Page] = set()
        self._runner: web.AppRunner | None = None
        self._host = LOCALHOST
        self._port = PORT

    @property
    def running(self) -> bool:
        """Return whether the page can be shown."""
        return self._runner is not None

    async def start(self, port: int = PORT) -> bool:
        """
        Start to serve the page.

        :return: False if it can't be served, then there must be no web view entity
        """
        host = server_host()
        if host is None:
            _LOG.info(
                "No trackpad: set UC_INTEGRATION_INTERFACE to the address the Remote can reach"
            )
            return False
        self._load_settings()
        app = web.Application(middlewares=[self._authorize])
        app.router.add_get("/{device_id}/ws", self._handle_ws)
        app.router.add_get("/{device_id}/{name:.*}", self._handle_file)
        runner = web.AppRunner(app, access_log=None)
        try:
            self._files = load_page()
            await runner.setup()
            site = web.TCPSite(runner, host, port)
            await site.start()
        except OSError as ex:
            _LOG.error("No trackpad, the page can't be served: %s", ex)
            await runner.cleanup()
            return False
        self._runner = runner
        self._host = host
        self._port = runner.addresses[0][1]
        _LOG.info("Trackpad page served on %s:%s", self._host, self._port)
        return True

    async def stop(self) -> None:
        """Close the pages and stop serving them."""
        for page in list(self._pages):
            await page.close()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    def webview_options(self, device_id: str) -> WebviewEntityOptions:
        """Return the options of the web view entity of a TV."""
        return {
            "url": f"http://{self._host}:{self._port}/{quote(device_id, safe='')}/",
            "cookies": [
                {"name": COOKIE, "value": self._token, "path": "/", "http_only": True}
            ],
            "background_color": "#0B0D12",
            "zoom": 100,
            "show_navigation": False,
            "buttons": WEBVIEW_BUTTONS,  # type: ignore[typeddict-item]
        }

    def options(self, device_id: str) -> dict[str, str]:
        """Return the settings of the page of a TV, complete and valid."""
        saved = self._options.get(device_id, {})
        return {
            name: saved[name] if saved.get(name) in values else values[0]
            for name, values in OPTIONS.items()
        }

    async def set_option(self, device_id: str, name: Any, value: Any) -> None:
        """Change a setting and tell it to every page of the TV."""
        if not isinstance(name, str) or value not in OPTIONS.get(name, ()):
            return
        self._options[device_id] = {**self.options(device_id), name: value}
        self._save_settings()
        for page in list(self._pages):
            if page.device_id == device_id:
                await page.send_options()

    def _load_settings(self) -> None:
        """Load the settings, the first time create the secret of the page."""
        try:
            settings = json.loads(self._settings_path.read_text(encoding="utf-8"))
            self._token = str(settings["token"])
            options = settings.get("options", {})
            self._options = {
                device_id: values
                for device_id, values in options.items()
                if isinstance(values, dict)
            }
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as ex:
            _LOG.error("Trackpad settings not readable, using the defaults: %s", ex)
        if not self._token:
            self._token = secrets.token_hex(24)
            self._save_settings()

    def _save_settings(self) -> None:
        """Save the settings, replacing the file at once so it is never incomplete."""
        temporary = self._settings_path.with_suffix(".tmp")
        try:
            temporary.write_text(
                json.dumps({"token": self._token, "options": self._options}),
                encoding="utf-8",
            )
            temporary.replace(self._settings_path)
        except OSError as ex:
            _LOG.error("Trackpad settings not saved: %s", ex)

    @web.middleware
    async def _authorize(
        self,
        request: web.Request,
        handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    ) -> web.StreamResponse:
        """Only answer the web view of the Remote: it has the cookie of the entity."""
        cookie = request.cookies.get(COOKIE, "")
        if not hmac.compare_digest(cookie.encode(), self._token.encode()):
            raise web.HTTPForbidden()
        if self.get_device(request.match_info.get("device_id", "")) is None:
            raise web.HTTPNotFound()
        return await handler(request)

    async def _handle_file(self, request: web.Request) -> web.StreamResponse:
        """Send a file of the page."""
        content = self._files.get(request.match_info["name"])
        if content is None:
            raise web.HTTPNotFound()
        return web.Response(
            body=content[1],
            content_type=content[0],
            charset="utf-8" if content[0].startswith("text/") else None,
            headers={"Cache-Control": "no-store"},
        )

    async def _handle_ws(self, request: web.Request) -> web.StreamResponse:
        """Talk to a page until it is closed."""
        socket = web.WebSocketResponse(max_msg_size=8192)
        await socket.prepare(request)
        page = _Page(self, request.match_info["device_id"], socket)
        self._pages.add(page)
        try:
            await page.run()
        finally:
            self._pages.discard(page)
        return socket


@dataclass
class _Command:
    """Something for the TV that takes time, unlike a movement."""

    kind: str
    value: Any = None
    created: float = field(default_factory=time.monotonic)


class _Page:
    """A page that is open on the Remote."""

    def __init__(
        self, server: TrackpadServer, device_id: str, socket: web.WebSocketResponse
    ) -> None:
        """Create the page of a TV with its connection."""
        self.device_id = device_id
        self._server = server
        self._socket = socket
        self._commands: deque[_Command] = deque()
        self._command_added = asyncio.Event()
        self._sent: dict[str, Any] = {}
        self._reconnect_time = 0.0
        self._pointer: PointerConnections | None = None
        self._pointer_task: asyncio.Task[None] | None = None
        # Movements since the last time they were logged: count, horizontal and vertical distance
        self._moved = [0, 0, 0]

    @property
    def _device(self) -> lg.LGDevice | None:
        """Return the TV, None if it was removed meanwhile."""
        return self._server.get_device(self.device_id)

    @property
    def _client(self) -> WebOsClient | None:
        """Return the client of the TV, None if its pointer can't be moved now."""
        device = self._device
        return device.pointer_client if device else None

    async def run(self) -> None:
        """Handle the messages of the page until it is closed."""
        _LOG.debug("[%s] Trackpad opened", self.device_id)
        tasks = [
            asyncio.create_task(self._monitor()),
            asyncio.create_task(self._run_commands()),
        ]
        try:
            await self.send_options()
            self._reconnect()
            while True:
                try:
                    message = await self._socket.receive(timeout=PAGE_TIMEOUT)
                except TimeoutError:
                    break
                if message.type is not WSMsgType.TEXT:
                    break
                await self._handle_message(message.data)
        finally:
            for task in tasks:
                task.cancel()
            for result in await asyncio.gather(*tasks, return_exceptions=True):
                if isinstance(result, Exception):
                    _LOG.error("[%s] Trackpad failed: %r", self.device_id, result)
            await self.close()
            _LOG.debug("[%s] Trackpad closed", self.device_id)

    async def close(self) -> None:
        """Close the connection to the page."""
        with suppress(ConnectionError, RuntimeError):
            await self._socket.close()

    # --- to the page

    async def _send(self, message: dict[str, Any]) -> None:
        """Send a message, a page that is gone meanwhile is no error."""
        with suppress(ConnectionError, RuntimeError):
            await self._socket.send_json(message)

    async def _send_changed(self, message: dict[str, Any]) -> None:
        """Send a message if it isn't the same as the last one of its type."""
        if self._sent.get(message["t"]) != message:
            self._sent[message["t"]] = message
            await self._send(message)

    async def send_options(self) -> None:
        """Send the settings."""
        await self._send(
            {
                "t": "options",
                "v": self._server.options(self.device_id),
                "version": PAGE_VERSION,
            }
        )

    async def _send_text_field(
        self, *, known: bool, shown: bool = False, hidden: bool = False
    ) -> None:
        """
        Send whether a text field has the focus on the TV.

        :param known: False if the TV doesn't say it
        :param shown: a text field has the focus
        :param hidden: it is a password
        """
        await self._send_changed(
            {"t": "text", "known": known, "on": shown, "hidden": hidden}
        )

    def _status(self) -> str:
        """Return the state of the connection as the page expects it."""
        device = self._device
        if device is None:
            return "error: removed"
        if device.pointer_client is not None:
            return "connected"
        if device.is_connected:
            return "error: the TV is off"
        if device.connecting:
            return "connecting"
        return "error: not connected"

    async def _monitor(self) -> None:
        """Keep the page up to date, and follow the text fields of the current connection."""
        client: WebOsClient | None = None
        text_task: asyncio.Task[None] | None = None
        try:
            while True:
                await self._send_changed({"t": "status", "s": self._status()})
                device = self._device
                if device is not None:
                    await self._send_changed(
                        {
                            "t": "tv",
                            "apps": [
                                {"id": app_id, "name": title[:40]}
                                for app_id, title in device.apps.items()
                            ],
                            "inputs": [
                                {"id": source, "name": label[:40]}
                                for source, label in device.inputs.items()
                            ],
                        }
                    )
                if self._client is not client:
                    client = self._client
                    if text_task is not None:
                        text_task.cancel()
                        await asyncio.gather(text_task, return_exceptions=True)
                    text_task = None
                    await self._stop_pointer()
                    await self._send_text_field(known=False)
                    if client is not None:
                        self._pointer = PointerConnections(client)
                        self._renew_pointer(POINTER_CONNECTIONS)
                        text_task = asyncio.create_task(self._follow_text_field(client))
                moved = self._moved[0]
                await asyncio.sleep(MONITOR_INTERVAL)
                if moved and moved == self._moved[0]:
                    _LOG.debug(
                        "[%s] Pointer moved %s times, by %s,%s",
                        self.device_id,
                        *self._moved,
                    )
                    self._moved = [0, 0, 0]
        finally:
            await self._stop_pointer()
            if text_task is not None:
                text_task.cancel()
                await asyncio.gather(text_task, return_exceptions=True)

    def _renew_pointer(self, count: int = 1) -> None:
        """Open new pointer connections, unless this is already going on."""
        if self._pointer is None or (
            self._pointer_task is not None and not self._pointer_task.done()
        ):
            return
        self._pointer_task = asyncio.create_task(
            self._open_pointer(self._pointer, count)
        )

    async def _open_pointer(self, pointer: PointerConnections, count: int) -> None:
        """Open pointer connections, go on with those there are if it fails."""
        try:
            for _ in range(count):
                client = await pointer.open()
                _LOG.debug("[%s] New pointer connection", self.device_id)
                if device := self._device:
                    device.store_client_key(client.client_key)
        except _TV_ERRORS as ex:
            _LOG.warning("[%s] No new pointer connection: %r", self.device_id, ex)

    async def _stop_pointer(self) -> None:
        """Close the pointer connections of the page."""
        if self._pointer_task is not None:
            self._pointer_task.cancel()
            await asyncio.gather(self._pointer_task, return_exceptions=True)
            self._pointer_task = None
        if self._pointer is not None:
            pointer, self._pointer = self._pointer, None
            await pointer.close()

    async def _follow_text_field(self, client: WebOsClient) -> None:
        """
        Tell the page when a text field gets or loses the focus on the TV.

        ``WebOsClient.subscribe`` can't be used: it gives up if the first answer is late, and doesn't
        tell about the errors that end the subscription, for example when the input is changed.
        """
        failures = 0
        while failures < TEXT_FIELD_RETRIES:
            uid = client.command_count
            client.command_count += 1
            messages: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            client.callback_queues[uid] = messages
            try:
                await client.command(
                    "subscribe", TEXT_FIELD_URI, {"subscribe": True}, uid
                )
                while (message := await messages.get()).get("type") != "error":
                    failures = 0
                    payload = message.get("payload") or {}
                    widget = payload.get("currentWidget")
                    if isinstance(widget, dict):
                        await self._send_text_field(
                            known=True,
                            shown=bool(widget.get("focus")),
                            hidden=widget.get("hiddenText") is True,
                        )
                    elif not self._sent["text"]["known"]:
                        await self._send_text_field(known=True)
                _LOG.debug(
                    "[%s] Text fields unknown: %s", client.host, message.get("error")
                )
            except _TV_ERRORS as ex:
                _LOG.debug("[%s] Text fields unknown: %s", client.host, ex)
                return
            except asyncio.CancelledError:
                with suppress(*_TV_ERRORS):
                    await client.command("unsubscribe", TEXT_FIELD_URI, uid=uid)
                raise
            finally:
                client.callback_queues.pop(uid, None)
            failures += 1
            await self._send_text_field(known=False)
            await asyncio.sleep(TEXT_FIELD_RETRY_DELAY)

    # --- from the page

    async def _handle_message(self, data: str) -> None:
        """Handle a message of the page, ignore it if it is unknown or malformed."""
        try:
            message = json.loads(data)
        except ValueError:
            return
        if not isinstance(message, dict):
            return
        match message.get("t"):
            case "ping":
                await self._send({"t": "pong"})
            case "m":
                steps = pointer_steps(message.get("dx"), message.get("dy"))
                await self._point(lambda client, x, y: client.move(x, y), steps)
                self._moved[0] += len(steps)
                self._moved[1] += sum(x for x, _ in steps)
                self._moved[2] += sum(y for _, y in steps)
            case "renew":
                self._renew_pointer()
            case "s":
                await self._point(
                    lambda client, x, y: client.scroll(x, y),
                    pointer_steps(message.get("dx"), message.get("dy")),
                )
            case "c":
                await self._point(lambda client, _x, _y: client.click(), [(0, 0)])
            case "b":
                if button := BUTTONS.get(str(message.get("n"))):
                    self._add_command("button", button)
            case "launch" | "input" as kind:
                self._add_command(kind, str(message.get("id")))
            case "type":
                if isinstance(text := message.get("s"), str) and text:
                    self._add_command("type", text[:200])
            case "del":
                self._add_command("del", max(1, min(200, _whole(message.get("n")))))
            case "enter":
                self._add_command("enter")
            case "set":
                await self._server.set_option(
                    self.device_id, message.get("k"), message.get("v")
                )
            case "log":
                _LOG.debug(
                    "[%s] Trackpad: %r", self.device_id, str(message.get("s"))[:200]
                )

    def _reconnect(self) -> None:
        """Connect to the TV if needed. This doesn't turn it on."""
        device = self._device
        if (
            not isinstance(device, connection_recovery.LGDevice)
            or device.is_connected
            or time.monotonic() - self._reconnect_time < RECONNECT_INTERVAL
        ):
            return
        self._reconnect_time = time.monotonic()
        device.request_reconnect("trackpad")

    async def _point(
        self,
        send: Callable[[WebOsClient, int, int], Awaitable[None]],
        steps: list[tuple[int, int]],
    ) -> None:
        """
        Use the pointer, now or not at all.

        This doesn't go through the commands of the device: they wait for a lost connection and are
        sent again, but a movement or a click is only right at the moment it is made.
        """
        client = self._client
        if client is None:
            self._reconnect()
            return
        if self._pointer is not None and self._pointer.main is client:
            client = self._pointer.client
        try:
            for d_x, d_y in steps:
                await send(client, d_x, d_y)
        except _TV_ERRORS as ex:
            _LOG.debug("[%s] Pointer not available: %s", client.host, ex)

    def _add_command(self, kind: str, value: Any = None) -> None:
        """Queue a command, so that the page is still answered while the TV is busy."""
        if kind == "type" and self._commands and self._commands[-1].kind == "type":
            # letters typed while the TV was busy go together
            self._commands[-1].value += value
            return
        self._commands.append(_Command(kind, value))
        self._command_added.set()

    async def _run_commands(self) -> None:
        """Send the queued commands to the TV, one at a time."""
        while True:
            while not self._commands:
                self._command_added.clear()
                await self._command_added.wait()
            command = self._commands.popleft()
            try:
                await self._run_command(command)
            except _TV_ERRORS as ex:
                _LOG.debug(
                    "[%s] Trackpad command %s failed: %s",
                    self.device_id,
                    command.kind,
                    ex,
                )
            except Exception:  # pylint: disable=W0718
                _LOG.exception(
                    "[%s] Trackpad command %s failed", self.device_id, command.kind
                )

    async def _run_command(self, command: _Command) -> None:
        """Send a command to the TV."""
        device = self._device
        if device is None:
            return
        match command.kind:
            case "button":
                if time.monotonic() - command.created < BUTTON_LIFETIME:
                    await device.button(command.value)
            case "launch":
                if self._client and (title := device.apps.get(command.value)):
                    await device.select_source(title)
            case "input":
                if self._client and command.value in device.inputs:
                    await device.select_source(command.value)
            case "type":
                # "replace" has to be a boolean, some TVs never answer to a number
                await self._send_text(
                    ep.INSERT_TEXT, {"text": command.value, "replace": False}
                )
            case "del":
                await self._send_text(ep.SEND_DELETE, {"count": command.value})
            case "enter":
                await self._send_text(ep.SEND_ENTER, {})

    async def _send_text(self, uri: str, payload: dict[str, Any]) -> None:
        """Type in the text field of the TV, tell the page if the TV doesn't take it."""
        client = self._client
        if client is not None:
            try:
                async with asyncio.timeout(TEXT_TIMEOUT):
                    await client.request(uri, payload)
                return
            except _TV_ERRORS as ex:
                # What was typed must not be logged
                _LOG.debug(
                    "[%s] Typing refused in %s: %s",
                    client.host,
                    client.tv_state.current_app_id,
                    type(ex).__name__,
                )
        # What was typed after it would be refused too
        self._commands = deque(
            command
            for command in self._commands
            if command.kind not in ("type", "del", "enter")
        )
        await self._send({"t": "nofield"})
