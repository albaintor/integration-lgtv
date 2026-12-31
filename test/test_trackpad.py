"""Tests for the trackpad page and its web view entity."""

# pylint: disable=protected-access,wrong-import-position

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from aiohttp import ClientSession  # noqa: E402
from aiowebostv import WebOsTvCommandError  # noqa: E402
from ucapi import EntityTypes  # noqa: E402

import trackpad  # noqa: E402
from config import LGConfigDevice  # noqa: E402
from lg import LGDevice  # noqa: E402

# With characters that have to be encoded in an address
TV_ID = "AA:BB 1"


class PointerStepsTest(unittest.TestCase):
    """Check the distances sent to the TV."""

    def test_steps_add_up(self) -> None:
        """A long movement is split, and nothing of it is lost."""
        steps = trackpad.pointer_steps(400, -130)
        self.assertEqual(len(steps), 4)
        self.assertTrue(all(abs(x) <= 127 and abs(y) <= 127 for x, y in steps))
        self.assertEqual(
            (sum(x for x, _ in steps), sum(y for _, y in steps)), (400, -130)
        )

    def test_invalid_distances(self) -> None:
        """Anything but a number is no movement, and a huge one is limited."""
        for value in (None, "5", True, float("nan"), float("inf"), [], {}):
            with self.subTest(value=value):
                self.assertEqual(trackpad.pointer_steps(value, value), [])
        self.assertEqual(sum(x for x, _ in trackpad.pointer_steps(1e9, 0)), 3000)


class ServerHostTest(unittest.TestCase):
    """Check where the page is served."""

    def test_host(self) -> None:
        """Only the Remote itself, unless the integration runs elsewhere."""
        for external, interface, host in (
            ("", "192.0.2.1", "127.0.0.1"),
            ("false", "192.0.2.1", "127.0.0.1"),
            ("true", "192.0.2.1", "192.0.2.1"),
            ("true", "0.0.0.0", None),
            ("true", "", None),
        ):
            environment = {
                "UC_EXTERNAL": external,
                "UC_INTEGRATION_INTERFACE": interface,
            }
            with self.subTest(environment), patch.dict(os.environ, environment):
                self.assertEqual(trackpad.server_host(), host)


class PointerClientTest(unittest.TestCase):
    """Check when the pointer of a device can be used."""

    def test_pointer_client(self) -> None:
        """The TV has to be on, and both connections open."""
        for available, connection, pointer, is_on, ready in (
            (True, True, True, True, True),
            (False, True, True, True, False),
            (True, None, True, True, False),
            (True, True, None, True, False),
            (True, True, True, False, False),
        ):
            with self.subTest((available, connection, pointer, is_on)):
                device = object.__new__(LGDevice)
                device._available = available
                client: Any = SimpleNamespace(
                    connection=connection,
                    input_connection=pointer,
                    tv_state=SimpleNamespace(is_on=is_on),
                )
                device._tv = client
                self.assertIs(device.pointer_client, client if ready else None)


class TrackpadServerTest(unittest.IsolatedAsyncioTestCase):
    """Talk to the server as the web view of the Remote does."""

    async def asyncSetUp(self) -> None:
        """Serve the page of a connected TV."""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        self.client: Any = SimpleNamespace(
            host="tv",
            client_key="key",
            signed_manifest=False,
            command_count=0,
            callback_queues={},
            command=AsyncMock(),
            request=AsyncMock(),
            move=AsyncMock(),
            click=AsyncMock(),
            scroll=AsyncMock(),
            tv_state=SimpleNamespace(current_app_id="browser"),
        )
        self.device: Any = SimpleNamespace(
            pointer_client=self.client,
            is_connected=True,
            connecting=False,
            apps={"netflix": "Netflix"},
            inputs={"HDMI_1": "Player"},
            button=AsyncMock(),
            select_source=AsyncMock(),
            store_client_key=Mock(),
        )
        # By default there is no other pointer connection than the main one
        self.pointers: list[Any] = []
        self.pointer_error: Exception | None = WebOsTvCommandError("no connection")
        patcher = patch.object(trackpad, "PointerClient", self._create_pointer)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.server = await self._start_server()
        self.session = ClientSession()
        self.addAsyncCleanup(self.session.close)

    def _create_pointer(self, host: str, client_key: str) -> Any:
        """Create an additional pointer connection."""
        self.assertEqual((host, client_key), ("tv", "key"))
        pointer: Any = SimpleNamespace(
            client_key="key",
            input_connection=True,
            connect=AsyncMock(side_effect=self.pointer_error),
            move=AsyncMock(),
            click=AsyncMock(),
        )

        async def disconnect() -> None:
            pointer.input_connection = None

        pointer.disconnect = AsyncMock(side_effect=disconnect)
        self.pointers.append(pointer)
        return pointer

    async def _start_server(self) -> trackpad.TrackpadServer:
        """Start a server with the settings in the test folder."""
        server = trackpad.TrackpadServer(self.folder, {TV_ID: self.device}.get)
        with patch.dict(os.environ, {"UC_EXTERNAL": ""}):
            self.assertTrue(await server.start(port=0))
        self.addAsyncCleanup(server.stop)
        return server

    def _request(self) -> tuple[str, dict[str, str]]:
        """Return address and headers from the options of the entity."""
        options: Any = self.server.webview_options(TV_ID)
        cookie = options["cookies"][0]
        return options["url"], {"Cookie": f"{cookie['name']}={cookie['value']}"}

    async def _open(self) -> Any:
        """Open the connection of the page."""
        url, headers = self._request()
        page = await self.session.ws_connect(url + "ws", headers=headers)
        self.addAsyncCleanup(page.close)
        return page

    async def _receive(self, page: Any, kind: str) -> dict[str, Any]:
        """Return the next message of a type."""
        async with asyncio.timeout(3):
            while (message := await page.receive_json())["t"] != kind:
                pass
            return message

    async def _settle(self, page: Any) -> None:
        """Wait until everything sent before is handled."""
        await page.send_json({"t": "ping"})
        await self._receive(page, "pong")
        await asyncio.sleep(0.05)

    async def test_files_need_the_cookie(self) -> None:
        """The page is only for the web view, and nothing but the page is served."""
        url, headers = self._request()
        for name, sent, status in (
            ("", headers, 200),
            ("style.css", headers, 200),
            ("app.js", headers, 200),
            ("themes/miami.jpg", headers, 200),
            ("", {}, 403),
            ("", {"Cookie": f"{trackpad.COOKIE}=wrong"}, 403),
            ("ws", {}, 403),
            ("README.md", headers, 404),
            ("%2e%2e/trackpad.py", headers, 404),
        ):
            with self.subTest(name=name, headers=bool(sent)):
                async with self.session.get(url + name, headers=sent) as response:
                    self.assertEqual(response.status, status)
        other = url.replace(url.split("/")[3], "other")
        async with self.session.get(other, headers=headers) as response:
            self.assertEqual(response.status, 404)

    async def test_page_uses_relative_paths(self) -> None:
        """Every TV has its own path, absolute ones would miss it."""
        page = trackpad.load_page()
        self.assertNotIn(b'="/', page[""][1])
        self.assertNotIn(b"url(/", page["style.css"][1])
        self.assertNotIn(b'location.host + "/ws"', page["app.js"][1])

    async def test_page_gets_the_state(self) -> None:
        """The page is told all it shows when it opens."""
        page = await self._open()
        options = await self._receive(page, "options")
        self.assertEqual(set(options["v"]), set(trackpad.OPTIONS))
        self.assertEqual((await self._receive(page, "status"))["s"], "connected")
        lists = await self._receive(page, "tv")
        self.assertEqual(lists["apps"], [{"id": "netflix", "name": "Netflix"}])
        self.assertEqual(lists["inputs"], [{"id": "HDMI_1", "name": "Player"}])

    async def test_pointer(self) -> None:
        """Movements, clicks and scrolling reach the pointer socket in order."""
        page = await self._open()
        await page.send_json({"t": "m", "dx": 10, "dy": -4})
        await page.send_json({"t": "c"})
        await page.send_json({"t": "s", "dy": 30})
        await self._settle(page)
        self.client.move.assert_awaited_once_with(10, -4)
        self.client.click.assert_awaited_once_with()
        self.client.scroll.assert_awaited_once_with(0, 30)

    async def test_pointer_without_connection(self) -> None:
        """Without the TV a movement is lost, and not sent later."""
        page = await self._open()
        self.device.pointer_client = None
        await page.send_json({"t": "m", "dx": 10, "dy": 0})
        await page.send_json({"t": "c"})
        await self._settle(page)
        self.device.pointer_client = self.client
        await self._settle(page)
        self.client.move.assert_not_awaited()
        self.client.click.assert_not_awaited()

    async def test_own_pointer_connections(self) -> None:
        """The newest connection is used, and a spare one stays open."""
        self.pointer_error = None
        page = await self._open()
        await self._settle(page)
        self.assertEqual(len(self.pointers), 2)
        self.assertFalse(self.pointers[0].signed_manifest)
        await page.send_json({"t": "m", "dx": 3, "dy": 0})
        await self._settle(page)
        self.pointers[1].move.assert_awaited_once_with(3, 0)

        await page.send_json({"t": "renew"})
        await self._settle(page)
        await page.send_json({"t": "m", "dx": 4, "dy": 0})
        await self._settle(page)
        self.pointers[2].move.assert_awaited_once_with(4, 0)
        self.assertEqual(
            [pointer.input_connection for pointer in self.pointers], [None, True, True]
        )
        self.client.move.assert_not_awaited()

        await page.close()
        await asyncio.sleep(0.1)
        self.assertEqual([p.input_connection for p in self.pointers], [None] * 3)

    async def test_pointer_connection_fails(self) -> None:
        """Then the connection that is there is used, and nothing is left open."""
        page = await self._open()
        await self._settle(page)
        await page.send_json({"t": "m", "dx": 3, "dy": 0})
        await self._settle(page)
        self.client.move.assert_awaited_once_with(3, 0)
        self.assertEqual(len(self.pointers), 1)
        self.pointers[0].disconnect.assert_awaited_once_with()

    async def test_pointer_follows_the_main_connection(self) -> None:
        """When the TV or the Remote goes to standby, no connection stays open."""
        self.pointer_error = None
        with patch.object(trackpad, "MONITOR_INTERVAL", 0.02):
            page = await self._open()
            await self._settle(page)
            self.device.pointer_client = None
            await asyncio.sleep(0.1)
            self.assertEqual([p.input_connection for p in self.pointers], [None] * 2)
            self.device.pointer_client = self.client
            await asyncio.sleep(0.1)
            self.assertEqual(len(self.pointers), 4)

    async def test_reconnects_without_turning_on(self) -> None:
        """Using the page connects to the TV again, at most once in a while."""
        device = Mock(spec=trackpad.connection_recovery.LGDevice)
        device.configure_mock(
            pointer_client=None,
            is_connected=False,
            connecting=False,
            apps={},
            inputs={},
        )
        with patch.object(self.server, "get_device", return_value=device):
            page = await self._open()
            for _ in range(20):
                await page.send_json({"t": "m", "dx": 5, "dy": 5})
            await self._settle(page)
        device.request_reconnect.assert_called_once_with("trackpad")

    async def test_commands(self) -> None:
        """Buttons, apps and inputs go through the device, unknown ones nowhere."""
        page = await self._open()
        for message in (
            {"t": "b", "n": "FAST_FORWARD"},
            {"t": "b", "n": "POWER"},
            {"t": "launch", "id": "netflix"},
            {"t": "launch", "id": "unknown"},
            {"t": "input", "id": "HDMI_1"},
            {"t": "input", "id": ["HDMI_1"]},
        ):
            await page.send_json(message)
        await self._settle(page)
        self.device.button.assert_awaited_once_with("FASTFORWARD")
        self.assertEqual(
            [call.args for call in self.device.select_source.await_args_list],
            [("Netflix",), ("HDMI_1",)],
        )

    async def test_answers_while_the_tv_is_busy(self) -> None:
        """A slow command must not stop the pointer, and old buttons are dropped."""
        busy = asyncio.Event()

        async def button(_button: str) -> None:
            await busy.wait()

        self.device.button.side_effect = button
        page = await self._open()
        await page.send_json({"t": "b", "n": "UP"})
        await self._settle(page)
        await page.send_json({"t": "b", "n": "DOWN"})
        await page.send_json({"t": "m", "dx": 1, "dy": 1})
        await self._settle(page)
        self.client.move.assert_awaited_once_with(1, 1)
        with patch.object(trackpad, "BUTTON_LIFETIME", 0):
            busy.set()
            await self._settle(page)
        self.device.button.assert_awaited_once_with("UP")

    async def test_typing(self) -> None:
        """Letters typed while the TV is busy go together, in order."""
        first = asyncio.Event()

        async def request(*_args: Any) -> None:
            await first.wait()

        self.client.request.side_effect = request
        page = await self._open()
        await page.send_json({"t": "type", "s": "a"})
        await self._settle(page)
        for message in (
            {"t": "type", "s": "b"},
            {"t": "type", "s": "c"},
            {"t": "del", "n": 1},
            {"t": "enter"},
        ):
            await page.send_json(message)
        await self._settle(page)
        first.set()
        await self._settle(page)
        self.assertEqual(
            [call.args[1] for call in self.client.request.await_args_list],
            [
                {"text": "a", "replace": False},
                {"text": "bc", "replace": False},
                {"count": 1},
                {},
            ],
        )

    async def test_refused_typing(self) -> None:
        """The page is told, and what was typed isn't logged."""
        self.client.request.side_effect = WebOsTvCommandError("secret")
        page = await self._open()
        with self.assertLogs("trackpad", "DEBUG") as logs:
            await page.send_json({"t": "type", "s": "secret"})
            await self._receive(page, "nofield")
        self.assertNotIn("secret", "".join(logs.output))

    async def test_text_field(self) -> None:
        """The page follows the text fields, and the subscription ends with it."""
        page = await self._open()
        await self._settle(page)
        ((uid, messages),) = self.client.callback_queues.items()
        messages.put_nowait(
            {"payload": {"currentWidget": {"focus": True, "hiddenText": True}}}
        )
        while not (field := await self._receive(page, "text"))["known"]:
            pass
        self.assertTrue(field["on"] and field["hidden"])
        messages.put_nowait({"type": "error", "error": "500 Application error"})
        self.assertFalse((await self._receive(page, "text"))["known"])

        page = await self._open()
        await self._settle(page)
        uid = max(self.client.callback_queues)
        await page.close()
        await asyncio.sleep(0.1)
        self.client.command.assert_awaited_with(
            "unsubscribe", trackpad.TEXT_FIELD_URI, uid=uid
        )
        self.assertNotIn(uid, self.client.callback_queues)

    async def test_settings(self) -> None:
        """A valid setting is told to every page of the TV and kept."""
        pages = [await self._open(), await self._open()]
        for page in pages:
            await self._receive(page, "options")
        for name, value in (
            ("theme", "unknown"),
            ("unknown", "fire"),
            (["theme"], "fire"),
            ("theme", ["fire"]),
            ("theme", "fire"),
        ):
            await pages[0].send_json({"t": "set", "k": name, "v": value})
        for page in pages:
            self.assertEqual(
                (await self._receive(page, "options"))["v"]["theme"], "fire"
            )
        cookie = self._request()[1]
        self.server = await self._start_server()
        self.assertEqual(self.server.options(TV_ID)["theme"], "fire")
        self.assertEqual(self._request()[1], cookie)

    async def test_damaged_settings(self) -> None:
        """Unreadable settings are replaced, and invalid ones ignored."""
        path = Path(self.folder) / "trackpad.json"
        for content in ("{", "[]", "{}", '{"token": "", "options": []}'):
            with self.subTest(content):
                path.write_text(content, encoding="utf-8")
                server = await self._start_server()
                self.assertEqual(server.options(TV_ID)["theme"], "classic")
                self.assertTrue(json.loads(path.read_text(encoding="utf-8"))["token"])

    async def test_malformed_messages(self) -> None:
        """They are ignored and the page stays open."""
        page = await self._open()
        for data in (
            "",
            "{",
            "[]",
            "1",
            "{}",
            '{"t": []}',
            '{"t": "m"}',
            '{"t": "m", "dx": 0, "dy": 0}',
            '{"t": "b", "n": {}}',
            '{"t": "type", "s": 1}',
            '{"t": "launch", "id": {}}',
        ):
            await page.send_str(data)
        await self._settle(page)
        self.assertFalse(page.closed)

    async def test_port_in_use(self) -> None:
        """Then there is no page, and the driver goes on without it."""
        port = int(self._request()[0].split(":")[2].split("/")[0])
        server = trackpad.TrackpadServer(self.folder, {}.get)
        with (
            patch.dict(os.environ, {"UC_EXTERNAL": ""}),
            self.assertLogs("trackpad", "ERROR"),
        ):
            self.assertFalse(await server.start(port=port))
        self.assertFalse(server.running)

    async def test_entity(self) -> None:
        """The entity belongs to the TV and shows its page."""
        device = LGConfigDevice(
            id=TV_ID,
            name="Living room",
            address="192.0.2.10",
            key="client-key",
            mac_address=None,
            mac_address2=None,
        )
        options = self.server.webview_options(TV_ID)
        entity = trackpad.LGTrackpad(device, options)
        self.assertEqual(entity.entity_type, EntityTypes.WEBVIEW)
        self.assertEqual(entity.deviceid, TV_ID)
        self.assertEqual(entity.id, f"webview.{TV_ID}")
        self.assertTrue(options["url"].endswith("/AA%3ABB%201/"))


if __name__ == "__main__":
    unittest.main()
