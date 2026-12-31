"""Regression tests: the TV power state takes precedence over the media state."""

# pylint: disable=protected-access,wrong-import-position

import asyncio
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

import aiowebostv.endpoints as ep  # noqa: E402
from aiowebostv.exceptions import WebOsTvCommandError  # noqa: E402
from ucapi.media_player import Attributes as MediaAttr  # noqa: E402
from ucapi.media_player import States  # noqa: E402

import config  # noqa: E402
import lg  # noqa: E402

PLAYING = [{"appId": "de.telekom.magentatv", "playState": "playing"}]
PAUSED = [{"appId": "de.telekom.magentatv", "playState": "paused"}]


class PowerStatePriorityTest(unittest.IsolatedAsyncioTestCase):
    """Replay TV power-off sequences through the real aiowebostv client."""

    async def asyncSetUp(self) -> None:
        """Create a device connected to a simulated TV which is switched on."""
        self.device = lg.LGDevice(
            config.LGConfigDevice(
                id="tv-id",
                name="Living room",
                address="192.0.2.10",
                key="client-key",
                mac_address=None,
                mac_address2=None,
            )
        )
        self.power_state = "Active"
        self.tv = self.device._tv
        self.tv.connection = Mock(closed=False)
        self.tv.command = AsyncMock()
        self.tv.request = AsyncMock(side_effect=self._request)
        self.tv.subscribe = AsyncMock()
        self.tv.do_state_update = True

        # State known by the Remote: only what the device publishes
        self.remote_state: States | None = None
        self.published: list[States] = []
        self.device.events.on(lg.Events.UPDATE, self._on_update)

        self.tv.tv_state.power_state = {"returnValue": True, "state": "Active"}
        await self.device.register_websocket_events()

    async def asyncTearDown(self) -> None:
        """Cancel remaining background tasks."""
        await self.device._cancel_background_tasks()

    async def _request(self, uri: str, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        if uri == ep.GET_POWER_STATE and self.tv.connection is not None:
            return {"returnValue": True, "state": self.power_state}
        raise WebOsTvCommandError("Not available")

    def _on_update(self, _device_id: str, update: dict[str, Any]) -> None:
        if MediaAttr.STATE in update:
            self.remote_state = update[MediaAttr.STATE]
            self.published.append(update[MediaAttr.STATE])

    async def _push_power(self, state: str) -> None:
        self.power_state = state
        await self.tv.set_power_state({"returnValue": True, "state": state})
        await asyncio.sleep(0)

    async def _push_media(self, media: list[dict[str, Any]]) -> None:
        await self.tv.set_media_state(media)
        await asyncio.sleep(0)

    async def _close_connection(self) -> None:
        """Run the library teardown, as when the TV closes the WebSocket."""
        await self.tv._closeout_tasks(None, None)
        await asyncio.sleep(0)

    async def test_power_off_while_app_is_playing(self) -> None:
        """Standby must be published although the app is still reported playing."""
        await self._push_media(PLAYING)
        self.assertEqual(self.remote_state, States.PLAYING)

        await self.device.power_off()
        await self._push_power("Active")  # Transitional update while powering off
        await self._push_power("Active Standby")
        self.assertEqual(self.remote_state, States.OFF)

        await self._close_connection()
        self.assertEqual(self.remote_state, States.OFF)
        self.assertEqual(self.device.state, States.OFF)

    async def test_connection_closed_while_app_is_playing(self) -> None:
        """A closed connection must be published as OFF, without any standby update."""
        await self._push_media(PLAYING)
        await self.device.power_off()
        await self._push_power("Active")
        await self._close_connection()
        self.assertEqual(self.remote_state, States.OFF)
        self.assertIsNone(self.device.media_state)

    async def test_power_off_without_transitional_update(self) -> None:
        """OFF set locally by power_off must still reach the Remote."""
        for media in ([], PLAYING, PAUSED):
            with self.subTest(media=media):
                await self._push_power("Active")
                await self._push_media(media)
                await self.device.power_off()
                await self._push_power("Suspend")
                self.assertEqual(self.remote_state, States.OFF)

    async def test_standby_update_does_not_restore_playing(self) -> None:
        """Updates received in network standby must not switch the state back."""
        await self._push_media(PLAYING)
        await self._push_power("Active Standby")
        self.published.clear()
        await self._push_media(PLAYING)
        await self.tv.set_volume_state(12)
        await asyncio.sleep(0)
        self.assertEqual(self.published, [])
        self.assertEqual(self.device.state, States.OFF)

    async def test_media_state_is_cleared_when_app_stops(self) -> None:
        """Leaving the app (e.g. for an HDMI input) must not keep PLAYING."""
        await self._push_media(PLAYING)
        await self._push_media([])
        self.assertEqual(self.remote_state, States.ON)

    async def test_media_state_is_kept_with_screen_off(self) -> None:
        """Music with the screen turned off is still playing."""
        await self._push_media(PLAYING)
        await self._push_power("Screen Off")
        self.assertEqual(self.remote_state, States.PLAYING)

    async def test_play_and_pause_while_powered_on(self) -> None:
        """Media states are unchanged while the TV is on."""
        await self._push_media(PLAYING)
        await self._push_media(PAUSED)
        await self._push_media(PLAYING)
        self.assertEqual(
            self.published,
            [States.ON, States.PLAYING, States.PAUSED, States.PLAYING],
        )

    async def test_failed_power_query_uses_active_subscription(self) -> None:
        await self._push_media(PLAYING)
        self.tv.request = AsyncMock(side_effect=WebOsTvCommandError("timeout"))
        await self._push_media([])
        self.assertEqual(self.remote_state, States.ON)

    async def test_unknown_power_preserves_last_state_on_open_socket(self) -> None:
        await self._push_media(PLAYING)
        self.tv.tv_state.power_state = {}
        self.power_state = "Unknown"
        await self.device._update_states(self.tv)
        self.assertEqual(self.remote_state, States.PLAYING)
        self.assertEqual(self.device.state, States.PLAYING)

    async def test_failed_query_uses_standby_subscription(self) -> None:
        await self._push_media(PLAYING)
        self.tv.request = AsyncMock(side_effect=WebOsTvCommandError("timeout"))
        await self._push_power("Active Standby")
        self.assertEqual(self.remote_state, States.OFF)

    async def test_screen_off_without_media_is_still_on(self) -> None:
        await self._push_power("Screen Off")
        self.assertEqual(self.remote_state, States.ON)


if __name__ == "__main__":
    unittest.main()
