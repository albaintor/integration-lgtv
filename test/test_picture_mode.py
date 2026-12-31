"""Regression tests for older webOS picture-mode selection."""

import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from aiowebostv import endpoints as ep  # noqa: E402
from aiowebostv.exceptions import WebOsTvResponseTypeError  # noqa: E402
from ucapi import StatusCodes  # noqa: E402

import config  # noqa: E402
import lg  # noqa: E402


class PictureModeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.device = lg.LGDevice(
            config.LGConfigDevice(
                id="tv-id",
                name="LG C9",
                address="192.0.2.10",
                key="client-key",
                mac_address=None,
                mac_address2=None,
            )
        )
        self.device._available = True
        self.device._picture_modes = {"Cinema": "cinema", "Standard": "normal"}
        self.device.set_system_settings = AsyncMock()
        self.device.luna_command = AsyncMock(return_value={"returnValue": True})
        self.device.get_picture_mode = AsyncMock(return_value="cinema")

    async def asyncTearDown(self):
        await self.device._cancel_background_tasks()

    async def test_c9_rejected_key_falls_back_and_remembers(self):
        self.device.set_system_settings.side_effect = WebOsTvResponseTypeError(
            {
                "type": "error",
                "id": 16,
                "error": "500 Application error",
                "payload": {
                    "returnValue": False,
                    "errorCode": -1000,
                    "errorText": "category, picture doesn't support the key(s): undefined",
                },
            }
        )
        self.assertEqual(await self.device.set_picture_mode("Cinema"), StatusCodes.OK)
        self.device.luna_command.assert_awaited_once_with(
            ep.LUNA_SET_SYSTEM_SETTINGS,
            {"category": "picture", "settings": {"pictureMode": "cinema"}},
        )
        self.assertFalse(self.device._picture_mode_direct_write_supported)
        self.assertEqual(await self.device.set_picture_mode("Standard"), StatusCodes.OK)
        self.device.set_system_settings.assert_awaited_once()
        self.assertEqual(self.device.luna_command.await_count, 2)

    async def test_direct_write_stays_preferred_if_supported(self):
        self.device.set_system_settings.return_value = {"returnValue": True}
        self.assertEqual(await self.device.set_picture_mode("Cinema"), StatusCodes.OK)
        self.device.luna_command.assert_not_awaited()
        self.assertTrue(self.device._picture_mode_direct_write_supported)

    async def test_invalid_mode_returns_bad_request(self):
        self.assertEqual(
            await self.device.set_picture_mode("INVALID"), StatusCodes.BAD_REQUEST
        )
        self.device.set_system_settings.assert_not_awaited()
        self.device.luna_command.assert_not_awaited()

    async def test_rejected_luna_write_is_not_reported_as_success(self):
        self.device._picture_mode_direct_write_supported = False
        self.device.luna_command.return_value = {"returnValue": False}
        self.assertEqual(
            await self.device.set_picture_mode("Cinema"), StatusCodes.BAD_REQUEST
        )
