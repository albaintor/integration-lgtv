"""Tests for the pointer click and scroll commands."""

# pylint: disable=protected-access,wrong-import-position

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from aiowebostv import WebOsClient  # noqa: E402
from ucapi import StatusCodes  # noqa: E402
from ucapi.media_player import Options as MediaOptions  # noqa: E402
from ucapi.media_player import States  # noqa: E402
from ucapi.remote import Commands, Options  # noqa: E402

from config import LGConfigDevice  # noqa: E402
from lg import LGDevice  # noqa: E402
from media_player import LGTVMediaPlayer  # noqa: E402
from remote import LGRemote  # noqa: E402

# What the TV has to receive on its pointer socket
MESSAGES = {
    "CLICK": "type:click\n\n",
    "SCROLL_UP": "type:scroll\ndx:0\ndy:120\n\n",
    "SCROLL_DOWN": "type:scroll\ndx:0\ndy:-120\n\n",
}


class PointerCommandsTest(unittest.IsolatedAsyncioTestCase):
    """Follow the commands from the entities to the pointer socket of the TV."""

    async def asyncSetUp(self) -> None:
        """Create a connected device whose pointer socket records the messages."""
        self.config_device = LGConfigDevice(
            id="test-tv",
            name="Test TV",
            address="192.0.2.10",
            key="client-key",
            mac_address=None,
            mac_address2=None,
        )
        self.send = AsyncMock()
        client = WebOsClient("192.0.2.10", "client-key")
        client.input_connection = cast(Any, SimpleNamespace(send_str=self.send))
        self.device = object.__new__(LGDevice)
        self.device._available = True
        self.device._device_config = self.config_device
        self.device._name = "Test TV"
        self.device._attr_state = States.ON
        self.device._tv = client

    def _entity_device(self) -> Any:
        """Return what the entities need, with the pointer methods of the real device."""
        device = Mock()
        device.state = States.ON
        device.app_buttons = []
        device.attributes = {}
        device.generate_apps_ui_page.return_value = None
        device.click = self.device.click
        device.scroll = self.device.scroll
        device.button = AsyncMock(return_value=StatusCodes.OK)
        return device

    async def test_remote_entity(self) -> None:
        """The remote entity offers the commands and sends them to the pointer socket."""
        device = self._entity_device()
        entity = LGRemote(self.config_device, device)
        for command, message in MESSAGES.items():
            with self.subTest(command=command):
                self.send.reset_mock()
                self.assertIn(command, entity.options[Options.SIMPLE_COMMANDS])
                result = await entity.command(
                    Commands.SEND_CMD, {"command": command}, websocket=None
                )
                self.assertEqual(result, StatusCodes.OK)
                self.send.assert_awaited_once_with(message)
        device.button.assert_not_awaited()

    async def test_remote_entity_repeat(self) -> None:
        """A repeated scroll command sends one step per repeat."""
        entity = LGRemote(self.config_device, self._entity_device())
        await entity.command(
            Commands.SEND_CMD,
            {"command": "SCROLL_DOWN", "repeat": 3},
            websocket=None,
        )
        self.assertEqual(self.send.await_count, 3)

    async def test_media_player_entity(self) -> None:
        """The media player entity offers the same commands."""
        device = self._entity_device()
        entity = LGTVMediaPlayer(self.config_device, device)
        for command, message in MESSAGES.items():
            with self.subTest(command=command):
                self.send.reset_mock()
                self.assertIn(command, entity.options[MediaOptions.SIMPLE_COMMANDS])
                result = await entity.command(command, websocket=None)
                self.assertEqual(result, StatusCodes.OK)
                self.send.assert_awaited_once_with(message)
        device.button.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
