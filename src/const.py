"""Constants used for LG webOS Smart TV."""

import asyncio
from enum import Enum
from typing import Any, Type
from xmlrpc.client import ProtocolError

from aiohttp import (
    ClientConnectorError,
    ServerDisconnectedError,
    ServerTimeoutError,
    WSMessageTypeError,
)
from aiowebostv import WebOsTvCommandError
from aiowebostv.exceptions import WebOsTvError
from httpx import TransportError
from ucapi.media_player import Features, States
from ucapi.ui import Buttons, DeviceButtonMapping, UiPage


class LGSensors(str, Enum):
    """LG sensor values."""

    SENSOR_INPUT_SOURCE = "sensor_input_source"
    SENSOR_VOLUME = "sensor_volume"
    SENSOR_MUTED = "sensor_muted"
    SENSOR_SOUND_OUTPUT = "sensor_sound_output"


class LGSelects(str, Enum):
    """LG select values."""

    SELECT_INPUT_SOURCE = "select_input_source"
    SELECT_PICTURE_MODE = "select_picture_mode"
    SELECT_ASPECT_RATIO = "select_aspect_ratio"
    SELECT_SOUND_OUTPUT = "select_sound_output"


LIVE_TV_APP_ID = "com.webos.app.livetv"

LG_ADDITIONAL_ENDPOINTS = {
    "TAKE_SCREENSHOT": "tv/executeOneShot",
    "TURN_OFF_SCREEN_WO4": "com.webos.service.tv.power/turnOffScreen",
    "TURN_ON_SCREEN_WO4": "com.webos.service.tv.power/turnOnScreen",
    "LIST_DEVICES": "com.webos.service.attachedstoragemanager/listDevices",
    "LUNA_REBOOT_TV": "com.webos.service.tvpower/power/reboot",
    "LUNA_REBOOT_TV_WO4": "com.webos.service.tv.power/reboot",
    "LUNA_SET_DEVICE_INFO": "com.webos.service.eim/setDeviceInfo",
    "LUNA_EJECT_DEVICE": "com.webos.service.attachedstoragemanager/ejectDevice",
    "LUNA_SET_TPC": "com.webos.service.oledepl/setTemporalPeakControl",
    "LUNA_SET_GSR": "com.webos.service.oledepl/setGlobalStressReduction",
    "LUNA_SET_WHITE_BALANCE": "com.webos.service.pqcontroller/setWhiteBalance",
    "SET_SYSTEM_SETTINGS": "settings/setSystemSettings",
    "REQUEST_REBOOT": "com.webos.service.devicereset/requestReboot",
}

LG_FEATURES = [
    Features.ON_OFF,
    Features.TOGGLE,
    Features.VOLUME,
    Features.VOLUME_UP_DOWN,
    Features.MUTE_TOGGLE,
    Features.MUTE,
    Features.UNMUTE,
    Features.PLAY_PAUSE,
    Features.STOP,
    Features.NEXT,
    Features.PREVIOUS,
    Features.FAST_FORWARD,
    Features.REWIND,
    Features.MEDIA_TITLE,
    Features.MEDIA_IMAGE_URL,
    Features.MEDIA_TYPE,
    Features.DPAD,
    Features.NUMPAD,
    Features.HOME,
    Features.MENU,
    Features.CONTEXT_MENU,
    Features.GUIDE,
    Features.INFO,
    Features.COLOR_BUTTONS,
    Features.CHANNEL_SWITCHER,
    Features.SELECT_SOURCE,
    Features.AUDIO_TRACK,
    Features.SUBTITLE,
    Features.RECORD,
    Features.SETTINGS,
    Features.SELECT_SOUND_MODE,
]

WEBOSTV_EXCEPTIONS = (
    OSError,
    ConnectionRefusedError,
    WebOsTvCommandError,
    WebOsTvError,
    TimeoutError,
    ClientConnectorError,
    ServerDisconnectedError,
    WSMessageTypeError,
    asyncio.CancelledError,
    TransportError,
    ProtocolError,
    ServerTimeoutError,
    ConnectionResetError,
    WebOsTvCommandError,
    asyncio.TimeoutError,
)

LG_SOUND_OUTPUTS: dict[str, str] = {
    "tv_speaker": "Internal TV speaker",
    "external_optical": "Optical",
    "external_arc": "HDMI Arc",
    "lineout": "Line out",
    "headphone": "Headphones",
    "external_speaker": "Audio out (optical/hdmi arc)",
    "tv_external_speaker": "TV speaker and optical",
    "tv_speaker_headphone": "TV speaker and headphones",
    "bt_soundbar": "Bluetooth soundbar and bluetooth devices",
    "soundbar": "Soundbar optical",
}

# Power states reported while the TV is off, powering off or in network standby
LG_POWER_OFF_STATES = (None, "Power Off", "Suspend", "Active Standby")

LG_PLAYSTATE = "playState"
LG_PLAYSTATES: dict[str, States] = {
    "paused": States.PAUSED,
    "playing": States.PLAYING,
}

# Custom commands to be handled specifically
LG_SIMPLE_COMMANDS_CUSTOM = [
    "INPUT_SOURCE",  # Next input source
    "TURN_SCREEN_ON",  # Turn screen On
    "TURN_SCREEN_OFF",  # Turn screen Off
    "TURN_SCREEN_ON4",  # Turn screen On WebOS4
    "TURN_SCREEN_OFF4",  # Turn screen Off WebOS4
    "CLICK",  # Click where the TV pointer is
    "SCROLL_UP",  # Scroll up one step
    "SCROLL_DOWN",  # Scroll down one step
]

# Distance of one SCROLL_UP / SCROLL_DOWN step, a positive value scrolls up
LG_SCROLL_STEP = 120

# Simple commands for both media and remote entities
LG_SIMPLE_COMMANDS = [
    "ASTERISK",
    "3D_MODE",
    "AD",  # Audio Description toggle
    "AMAZON",
    "ASPECT_RATIO",  # Quick Settings Menu - Aspect Ratio
    "CC",  # Closed Captions
    "DASH",  # Live TV
    "EXIT",
    "GUIDE",
    "INPUT_HUB",  # Home Dashboard
    "LIST",  # Live TV
    "LIVE_ZOOM",  # Live Zoom
    "MAGNIFIER_ZOOM",  # Focus Zoom
    "MYAPPS",  # Home Dashboard
    "NETFLIX",
    "PAUSE",
    "PLAY",
    "POWER",  # Power button
    "PROGRAM",  # TV Guide
    "RECENT",  # Home Dashboard - Recent Apps
    "SAP",  # Multi Audio Setting
    "SCREEN_REMOTE",  # Screen Remote
    "TELETEXT",
    "TEXTOPTION",
    *LG_SIMPLE_COMMANDS_CUSTOM,
]

# Note: Dynamic app launch commands (LAUNCH_*) are added at runtime based on
# installed apps discovered from the TV. Examples: LAUNCH_YOUTUBE, LAUNCH_DISNEY_PLUS, etc.

LG_REMOTE_BUTTONS_MAPPING: list[DeviceButtonMapping] = [
    DeviceButtonMapping(
        **{
            "button": Buttons.POWER,
            "short_press": {"cmd_id": "remote.toggle"},
        }
    ),
    DeviceButtonMapping(**{"button": Buttons.BACK, "short_press": {"cmd_id": "BACK"}}),
    DeviceButtonMapping(**{"button": Buttons.HOME, "short_press": {"cmd_id": "HOME"}}),
    DeviceButtonMapping(
        **{"button": Buttons.CHANNEL_DOWN, "short_press": {"cmd_id": "CHANNELDOWN"}}
    ),
    DeviceButtonMapping(
        **{"button": Buttons.CHANNEL_UP, "short_press": {"cmd_id": "CHANNELUP"}}
    ),
    DeviceButtonMapping(**{"button": Buttons.DPAD_UP, "short_press": {"cmd_id": "UP"}}),
    DeviceButtonMapping(
        **{"button": Buttons.DPAD_DOWN, "short_press": {"cmd_id": "DOWN"}}
    ),
    DeviceButtonMapping(
        **{"button": Buttons.DPAD_LEFT, "short_press": {"cmd_id": "LEFT"}}
    ),
    DeviceButtonMapping(
        **{"button": Buttons.DPAD_RIGHT, "short_press": {"cmd_id": "RIGHT"}}
    ),
    DeviceButtonMapping(
        **{"button": Buttons.DPAD_MIDDLE, "short_press": {"cmd_id": "ENTER"}}
    ),
    DeviceButtonMapping(**{"button": Buttons.PLAY, "short_press": {"cmd_id": "PAUSE"}}),
    DeviceButtonMapping(
        **{"button": Buttons.PREV, "short_press": {"cmd_id": "REWIND"}}
    ),
    DeviceButtonMapping(
        **{"button": Buttons.NEXT, "short_press": {"cmd_id": "FASTFORWARD"}}
    ),
    DeviceButtonMapping(
        **{"button": Buttons.VOLUME_UP, "short_press": {"cmd_id": "VOLUMEUP"}}
    ),
    DeviceButtonMapping(
        **{"button": Buttons.VOLUME_DOWN, "short_press": {"cmd_id": "VOLUMEDOWN"}}
    ),
    DeviceButtonMapping(**{"button": Buttons.MUTE, "short_press": {"cmd_id": "MUTE"}}),
]

LG_REMOTE_UI_PAGES: list[UiPage] = [
    UiPage(
        **{
            "page_id": "LG commands",
            "name": "LG commands",
            "grid": {"width": 4, "height": 6},
            "items": [
                {
                    "command": {"cmd_id": "remote.toggle"},
                    "icon": "uc:power-on",
                    "location": {"x": 0, "y": 0},
                    "type": "icon",
                },
                {
                    "command": {"cmd_id": "INFO"},
                    "icon": "uc:info",
                    "location": {"x": 1, "y": 0},
                    "type": "icon",
                },
                {
                    "command": {"cmd_id": "AD"},
                    "icon": "uc:language",
                    "location": {"x": 2, "y": 0},
                    "type": "icon",
                },
                {
                    "command": {"cmd_id": "CC"},
                    "icon": "uc:cc",
                    "location": {"x": 3, "y": 0},
                    "type": "icon",
                },
                {
                    "command": {"cmd_id": "MYAPPS"},
                    "icon": "uc:home",
                    "location": {"x": 0, "y": 1},
                    "type": "icon",
                },
                {
                    "command": {"cmd_id": "MENU"},
                    "text": "Settings",
                    "location": {"x": 1, "y": 1},
                    "type": "text",
                },
                {
                    "command": {"cmd_id": "INPUT_SOURCE"},
                    "text": "Input",
                    "location": {"x": 2, "y": 1},
                    "type": "text",
                },
                {
                    "command": {"cmd_id": "3D_MODE"},
                    "text": "3D",
                    "location": {"x": 3, "y": 1},
                    "type": "text",
                },
                {
                    "command": {"cmd_id": "REWIND"},
                    "icon": "uc:bw",
                    "location": {"x": 0, "y": 2},
                    "type": "icon",
                },
                {
                    "command": {"cmd_id": "PLAY"},
                    "icon": "uc:play",
                    "location": {"x": 1, "y": 2},
                    "size": {"height": 1, "width": 2},
                    "type": "icon",
                },
                {
                    "command": {"cmd_id": "FASTFORWARD"},
                    "icon": "uc:ff",
                    "location": {"x": 3, "y": 2},
                    "type": "icon",
                },
                {
                    "command": {"cmd_id": "STOP"},
                    "icon": "uc:stop",
                    "location": {"x": 0, "y": 3},
                    "type": "icon",
                },
                {
                    "command": {"cmd_id": "PAUSE"},
                    "icon": "uc:pause",
                    "location": {"x": 1, "y": 3},
                    "size": {"height": 1, "width": 2},
                    "type": "icon",
                },
                {
                    "command": {"cmd_id": "CHANNELUP"},
                    "icon": "uc:up-arrow",
                    "location": {"x": 3, "y": 3},
                    "type": "icon",
                },
                {
                    "command": {"cmd_id": "CHANNELDOWN"},
                    "icon": "uc:down-arrow",
                    "location": {"x": 3, "y": 4},
                    "type": "icon",
                },
                {
                    "command": {"cmd_id": "ASPECT_RATIO"},
                    "icon": "uc:arrows-maximize",
                    "location": {"x": 0, "y": 4},
                    "type": "icon",
                },
                {
                    "command": {"cmd_id": "MUTE"},
                    "icon": "uc:mute",
                    "location": {"x": 0, "y": 5},
                    "type": "icon",
                },
                {
                    "command": {"cmd_id": "VOLUMEDOWN"},
                    "icon": "uc:minus",
                    "location": {"x": 1, "y": 5},
                    "type": "icon",
                },
                {
                    "command": {"cmd_id": "VOLUMEUP"},
                    "icon": "uc:plus",
                    "location": {"x": 2, "y": 5},
                    "type": "icon",
                },
            ],
        }
    ),
    UiPage(
        **{
            "page_id": "LG numbers",
            "name": "LG numbers",
            "grid": {"height": 4, "width": 3},
            "items": [
                {
                    "command": {"cmd_id": "1"},
                    "location": {"x": 0, "y": 0},
                    "text": "1",
                    "type": "text",
                },
                {
                    "command": {"cmd_id": "2"},
                    "location": {"x": 1, "y": 0},
                    "text": "2",
                    "type": "text",
                },
                {
                    "command": {"cmd_id": "3"},
                    "location": {"x": 2, "y": 0},
                    "text": "3",
                    "type": "text",
                },
                {
                    "command": {"cmd_id": "4"},
                    "location": {"x": 0, "y": 1},
                    "text": "4",
                    "type": "text",
                },
                {
                    "command": {"cmd_id": "5"},
                    "location": {"x": 1, "y": 1},
                    "text": "5",
                    "type": "text",
                },
                {
                    "command": {"cmd_id": "6"},
                    "location": {"x": 2, "y": 1},
                    "text": "6",
                    "type": "text",
                },
                {
                    "command": {"cmd_id": "7"},
                    "location": {"x": 0, "y": 2},
                    "text": "7",
                    "type": "text",
                },
                {
                    "command": {"cmd_id": "8"},
                    "location": {"x": 1, "y": 2},
                    "text": "8",
                    "type": "text",
                },
                {
                    "command": {"cmd_id": "9"},
                    "location": {"x": 2, "y": 2},
                    "text": "9",
                    "type": "text",
                },
                {
                    "command": {"cmd_id": "0"},
                    "location": {"x": 1, "y": 3},
                    "text": "0",
                    "type": "text",
                },
            ],
        }
    ),
    UiPage(
        **{
            "page_id": "LG direction pad",
            "name": "LG direction pad",
            "grid": {"height": 3, "width": 3},
            "items": [
                {
                    "command": {"cmd_id": "BACK"},
                    "location": {"x": 0, "y": 0},
                    "icon": "uc:back",
                    "type": "icon",
                },
                {
                    "command": {"cmd_id": "UP"},
                    "location": {"x": 1, "y": 0},
                    "icon": "uc:up-arrow",
                    "type": "icon",
                },
                {
                    "command": {"cmd_id": "HOME"},
                    "location": {"x": 2, "y": 0},
                    "icon": "uc:home",
                    "type": "icon",
                },
                {
                    "command": {"cmd_id": "LEFT"},
                    "location": {"x": 0, "y": 1},
                    "icon": "uc:left-arrow",
                    "type": "icon",
                },
                {
                    "command": {"cmd_id": "ENTER"},
                    "location": {"x": 1, "y": 1},
                    "text": "OK",
                    "type": "text",
                },
                {
                    "command": {"cmd_id": "RIGHT"},
                    "location": {"x": 2, "y": 1},
                    "icon": "uc:right-arrow",
                    "type": "icon",
                },
                {
                    "command": {"cmd_id": "DOWN"},
                    "location": {"x": 1, "y": 2},
                    "icon": "uc:down-arrow",
                    "type": "icon",
                },
                {
                    "command": {"cmd_id": "EXIT"},
                    "location": {"x": 2, "y": 2},
                    "text": "Exit",
                    "type": "text",
                },
            ],
        }
    ),
]


def filter_attributes(attributes, attribute_type: Type[Enum]) -> dict[str, Any]:
    """Filter attributes based on an Enum class."""
    valid_keys = {e.value for e in attribute_type}
    return {k: v for k, v in attributes.items() if k in valid_keys}
