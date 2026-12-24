#!/usr/bin/env python3
"""
Try to reproduce the LG webOS reconnect-blocking state.

Scenario:
  1. Establish a normal aiowebostv MAIN + INPUT connection.
  2. KEEP both WebSockets open.
  3. Abruptly remove network connectivity (manual, or macOS --auto-wifi).
     No WebSocket CLOSE frame is intentionally sent before the outage.
  4. Keep the network down for N seconds.
  5. Restore network.
  6. Retry new LG connections quickly and log exactly what happens.

The goal is not to be a production reconnect strategy. It is a controlled
reproducer for the "same client cannot reconnect while another client can"
condition.

Examples (manual Wi-Fi):
    python test_lg_reproduce_block.py 192.168.1.118 \
        --client-key "YOUR_KEY" \
        --outage 60 \
        --attempts 20 \
        --retry-delay 2

macOS automatic Wi-Fi toggle:
    sudo python test_lg_reproduce_block.py 192.168.1.118 \
        --client-key "YOUR_KEY" \
        --auto-wifi \
        --outage 60 \
        --attempts 20 \
        --retry-delay 2

Notes:
- --auto-wifi is macOS-only and uses /usr/sbin/networksetup.
- The script logs the local source IP before/after the outage.
- Each reconnect attempt uses a fresh ClientSession and fresh source port.
- No retry attempt is made while the Wi-Fi is intentionally down.
- If the TV replaces the supplied client key during the initial registration,
  the returned key is kept in memory and reused for every reconnect attempt.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import platform
import re
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import ClientSession, ClientWebSocketResponse, TraceConfig
from aiowebostv import WebOsClient

LOG = logging.getLogger("lg_repro")
MAIN_WS_MAX_MSG_SIZE = 8 * 1024 * 1024


def elapsed(start: float) -> str:
    return f"{time.monotonic() - start:.3f}s"


def redacted_key(key: str | None) -> str:
    if not key:
        return "<none>"
    if len(key) <= 6:
        return "<set>"
    return f"{key[:3]}…{key[-3:]}"


def route_source_ip(host: str) -> tuple[str | None, str | None]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # UDP connect performs route selection locally; no packet is sent.
        sock.connect((host, 9))
        local = sock.getsockname()
        return str(local[0]), None
    except OSError as exc:
        return None, f"{type(exc).__name__}: {exc}"
    finally:
        sock.close()


def ws_details(ws: ClientWebSocketResponse | None) -> str:
    if ws is None:
        return "none"
    try:
        return (
            f"closed={ws.closed} close_code={ws.close_code} "
            f"peer={ws.get_extra_info('peername')!r} "
            f"sock={ws.get_extra_info('sockname')!r} "
            f"ssl={'yes' if ws.get_extra_info('ssl_object') is not None else 'no'} "
            f"exception={ws.exception()!r}"
        )
    except Exception as exc:
        return f"<state error {exc!r}>"


class TraceLogger:
    def __init__(self, label: str) -> None:
        self.label = label
        self._request_seq = 0
        self._request_started: dict[int, float] = {}
        self._conn_started: list[float] = []

    def config(self) -> TraceConfig:
        trace = TraceConfig()
        trace.on_request_start.append(self.on_request_start)
        trace.on_request_headers_sent.append(self.on_request_headers_sent)
        trace.on_request_end.append(self.on_request_end)
        trace.on_request_exception.append(self.on_request_exception)
        trace.on_connection_create_start.append(self.on_connection_create_start)
        trace.on_connection_create_end.append(self.on_connection_create_end)
        return trace

    async def on_request_start(self, session: ClientSession, ctx: Any, params: Any) -> None:
        del session
        self._request_seq += 1
        ctx.req_id = self._request_seq
        self._request_started[ctx.req_id] = time.monotonic()
        LOG.info(
            "%s | HTTP START   | #%s | %s %s",
            self.label,
            ctx.req_id,
            getattr(params, "method", "?"),
            getattr(params, "url", "?"),
        )

    async def on_request_headers_sent(
        self, session: ClientSession, ctx: Any, params: Any
    ) -> None:
        del session
        req_id = getattr(ctx, "req_id", "?")
        started = self._request_started.get(req_id)
        headers = getattr(params, "headers", {}) or {}
        safe: dict[str, str] = {}
        for key, value in headers.items():
            k = str(key)
            v = str(value)
            if k.lower() == "sec-websocket-key":
                v = "<random>"
            safe[k] = v
        LOG.info(
            "%s | HTTP HEADERS | #%s | %s | %r",
            self.label,
            req_id,
            elapsed(started) if started is not None else "?",
            safe,
        )

    async def on_request_end(self, session: ClientSession, ctx: Any, params: Any) -> None:
        del session
        req_id = getattr(ctx, "req_id", "?")
        started = self._request_started.get(req_id)
        response = getattr(params, "response", None)
        LOG.info(
            "%s | HTTP END     | #%s | status=%s | %s",
            self.label,
            req_id,
            getattr(response, "status", "?"),
            elapsed(started) if started is not None else "?",
        )

    async def on_request_exception(
        self, session: ClientSession, ctx: Any, params: Any
    ) -> None:
        del session
        req_id = getattr(ctx, "req_id", "?")
        started = self._request_started.get(req_id)
        exc = getattr(params, "exception", None)
        LOG.error(
            "%s | HTTP EXCEPT  | #%s | %s: %r | %s",
            self.label,
            req_id,
            type(exc).__name__ if exc is not None else "?",
            exc,
            elapsed(started) if started is not None else "?",
        )

    async def on_connection_create_start(
        self, session: ClientSession, ctx: Any, params: Any
    ) -> None:
        del session, ctx, params
        started = time.monotonic()
        self._conn_started.append(started)
        LOG.info("%s | NET CONNECT  | started", self.label)

    async def on_connection_create_end(
        self, session: ClientSession, ctx: Any, params: Any
    ) -> None:
        del session, ctx, params
        started = self._conn_started.pop() if self._conn_started else None
        LOG.info(
            "%s | NET READY    | TCP/TLS established | %s",
            self.label,
            elapsed(started) if started is not None else "?",
        )


class ReproWebOsClient(WebOsClient):
    def __init__(self, *args: Any, label: str, direct_wss: bool = False, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.label = label
        self.direct_wss = direct_wss

    async def _ws_connect(
        self, uri: str, max_msg_size: int
    ) -> ClientWebSocketResponse:
        started = time.monotonic()
        LOG.info("%s | WS START     | %s", self.label, uri)
        try:
            ws = await super()._ws_connect(uri, max_msg_size)
        except BaseException as exc:
            LOG.error(
                "%s | WS FAIL      | %s | %s | %s: %r",
                self.label,
                uri,
                elapsed(started),
                type(exc).__name__,
                exc,
            )
            raise

        LOG.info(
            "%s | WS OK        | %s | %s | %s",
            self.label,
            uri,
            elapsed(started),
            ws_details(ws),
        )
        return ws

    async def _create_main_ws(self) -> ClientWebSocketResponse:
        if not self.direct_wss:
            return await super()._create_main_ws()

        # Test variable: bypass ws://:3000 and go straight to the modern
        # secure webOS endpoint.
        uri = f"wss://{self.host}:3001"
        return await self._ws_connect(uri, MAIN_WS_MAX_MSG_SIZE)


def find_macos_wifi_device() -> str:
    if platform.system() != "Darwin":
        raise RuntimeError("--auto-wifi is only supported on macOS")

    proc = subprocess.run(
        ["/usr/sbin/networksetup", "-listallhardwareports"],
        text=True,
        capture_output=True,
        check=True,
    )
    lines = proc.stdout.splitlines()
    for i, line in enumerate(lines):
        if line.strip() in ("Hardware Port: Wi-Fi", "Hardware Port: AirPort"):
            if i + 1 < len(lines):
                match = re.match(r"Device:\s*(\S+)", lines[i + 1].strip())
                if match:
                    return match.group(1)

    raise RuntimeError("Unable to determine the macOS Wi-Fi device")


def set_macos_wifi(device: str, enabled: bool) -> None:
    state = "on" if enabled else "off"
    LOG.info("macOS Wi-Fi      | %s -> %s", device, state)
    proc = subprocess.run(
        ["/usr/sbin/networksetup", "-setairportpower", device, state],
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"networksetup failed ({proc.returncode}): "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )


async def wait_for_route(host: str, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        source, error = route_source_ip(host)
        if source and not error:
            LOG.info("ROUTE RESTORED  | source=%s", source)
            return True
        LOG.info("ROUTE WAIT      | %s", error or "not available")
        await asyncio.sleep(0.25)
    return False


async def create_client(
    host: str,
    client_key: str | None,
    timeout: float,
    label: str,
    direct_wss: bool,
) -> tuple[ReproWebOsClient, ClientSession]:
    tracer = TraceLogger(label)
    connector = aiohttp.TCPConnector(
        ssl=False,
        force_close=False,
        enable_cleanup_closed=True,
    )
    session = aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=None),
        connector=connector,
        trace_configs=[tracer.config()],
    )
    client = ReproWebOsClient(
        host=host,
        client_key=client_key,
        connect_timeout=timeout,
        client_session=session,
        label=label,
        direct_wss=direct_wss,
    )
    return client, session


async def one_attempt(
    host: str,
    client_key: str | None,
    timeout: float,
    number: int,
    direct_wss: bool,
) -> bool:
    label = f"ATTEMPT {number:02d}"
    source, route_error = route_source_ip(host)
    LOG.info(
        "%s | ROUTE        | source=%r error=%r",
        label,
        source,
        route_error,
    )

    client, session = await create_client(
        host, client_key, timeout, label, direct_wss
    )
    started = time.monotonic()
    ok = False

    try:
        result = await client.connect()
        ok = bool(result and client.connection and not client.connection.closed)
        LOG.info(
            "%s | RESULT       | %s | result=%r | total=%s",
            label,
            "SUCCESS" if ok else "NOT CONNECTED",
            result,
            elapsed(started),
        )
        if ok:
            LOG.info("%s | MAIN         | %s", label, ws_details(client.connection))
            LOG.info("%s | INPUT        | %s", label, ws_details(client.input_connection))
            try:
                power = await asyncio.wait_for(client.get_power_state(), timeout=5.0)
                LOG.info("%s | HEALTH       | %r", label, power)
            except BaseException as exc:
                LOG.error(
                    "%s | HEALTH FAIL  | %s: %r",
                    label,
                    type(exc).__name__,
                    exc,
                )
    except BaseException as exc:
        LOG.error(
            "%s | RESULT       | FAILED | total=%s | %s: %r",
            label,
            elapsed(started),
            type(exc).__name__,
            exc,
        )
    finally:
        # For fresh retry attempts we clean up locally. The deliberately dirty
        # part of the experiment is the INITIAL connection, which loses network
        # while still active.
        try:
            await client.disconnect()
        except BaseException:
            pass
        await session.close()

    return ok


async def run(args: argparse.Namespace) -> int:
    LOG.info("=" * 96)
    LOG.info("LG reconnect-block reproducer")
    LOG.info("Target TV          : %s", args.host)
    LOG.info("Client key         : %s", redacted_key(args.client_key))
    LOG.info("Outage             : %.1fs", args.outage)
    LOG.info("Reconnect attempts : %d", args.attempts)
    LOG.info("Retry delay        : %.2fs", args.retry_delay)
    LOG.info("Direct WSS retries : %s", args.direct_wss)
    LOG.info("Auto Wi-Fi         : %s", args.auto_wifi)
    LOG.info("Platform           : %s", platform.platform())

    source, error = route_source_ip(args.host)
    LOG.info("Initial route      : source=%r error=%r", source, error)

    # Phase 1: establish and intentionally leave the connection alive.
    client, session = await create_client(
        args.host,
        args.client_key,
        args.connect_timeout,
        "INITIAL",
        False,
    )

    try:
        started = time.monotonic()
        result = await client.connect()
        if not result or client.connection is None or client.connection.closed:
            LOG.error("INITIAL | Could not establish a healthy initial connection")
            return 2

        effective_client_key = client.client_key
        LOG.info(
            "INITIAL | CONNECTED | total=%s | MAIN=%s | INPUT=%s",
            elapsed(started),
            ws_details(client.connection),
            ws_details(client.input_connection),
        )
        LOG.info(
            "INITIAL | CLIENT KEY | supplied=%s effective=%s changed=%s",
            redacted_key(args.client_key),
            redacted_key(effective_client_key),
            effective_client_key != args.client_key,
        )

        if effective_client_key != args.client_key:
            LOG.warning(
                "INITIAL | CLIENT KEY UPDATED | The TV did not keep the supplied "
                "key. All reconnect attempts will use the NEW key returned by "
                "the TV during this run."
            )

        LOG.warning(
            "IMPORTANT: the INITIAL MAIN/INPUT sockets will remain open. "
            "Do NOT call disconnect before the network outage."
        )

        wifi_device: str | None = None
        if args.auto_wifi:
            wifi_device = find_macos_wifi_device()
            LOG.info("Detected Wi-Fi     : %s", wifi_device)
            await asyncio.to_thread(
                input,
                "\nPress ENTER to abruptly disable Wi-Fi while MAIN/INPUT are OPEN: ",
            )
            set_macos_wifi(wifi_device, False)
        else:
            await asyncio.to_thread(
                input,
                "\nTurn Wi-Fi OFF now while MAIN/INPUT remain OPEN, then press ENTER: ",
            )

        LOG.warning(
            "OUTAGE START     | intentionally no WebSocket CLOSE was sent"
        )
        down_started = time.monotonic()

        # Observe what happens to the existing websocket objects during outage.
        while time.monotonic() - down_started < args.outage:
            remaining = args.outage - (time.monotonic() - down_started)
            LOG.info(
                "OUTAGE           | %.1fs remaining | MAIN=%s | INPUT=%s",
                max(0.0, remaining),
                ws_details(client.connection),
                ws_details(client.input_connection),
            )
            await asyncio.sleep(min(5.0, max(0.1, remaining)))

        if args.auto_wifi:
            assert wifi_device is not None
            set_macos_wifi(wifi_device, True)
            LOG.info("Wi-Fi restore requested")
        else:
            await asyncio.to_thread(
                input,
                "\nTurn Wi-Fi ON again, then press ENTER immediately: ",
            )

        restored = await wait_for_route(args.host, args.route_timeout)
        if not restored:
            LOG.error(
                "Route did not become available within %.1fs",
                args.route_timeout,
            )
            return 3

        if args.post_restore_delay > 0:
            LOG.info(
                "POST-RESTORE     | waiting %.3fs before first new connection",
                args.post_restore_delay,
            )
            await asyncio.sleep(args.post_restore_delay)

        LOG.warning(
            "RECONNECT PHASE  | starting fresh connections while INITIAL "
            "connection object may still exist locally"
        )

        any_success = False
        first_success: int | None = None

        for number in range(1, args.attempts + 1):
            ok = await one_attempt(
                args.host,
                effective_client_key,
                args.connect_timeout,
                number,
                args.direct_wss,
            )
            if ok:
                any_success = True
                first_success = number
                if not args.keep_after_success:
                    break
            if number < args.attempts:
                await asyncio.sleep(args.retry_delay)

        if any_success:
            LOG.info(
                "FINAL RESULT     | reconnect succeeded on attempt %s",
                first_success,
            )
            return 0

        LOG.error(
            "FINAL RESULT     | all %d reconnect attempts failed",
            args.attempts,
        )
        return 10

    finally:
        # Only clean the intentionally stale original connection at the end.
        LOG.info("FINAL CLEANUP    | cleaning INITIAL connection")
        try:
            await client.disconnect()
        except BaseException as exc:
            LOG.info(
                "FINAL CLEANUP    | disconnect ended with %s: %r",
                type(exc).__name__,
                exc,
            )
        await session.close()


def configure_logging(path: Path, verbose: bool) -> None:
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)

    formatter = logging.Formatter(
        "%(asctime)s.%(msecs)03d | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    console.setFormatter(formatter)
    root.addHandler(console)

    file_handler = logging.FileHandler(path, encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)

    logging.getLogger("aiowebostv").setLevel(logging.DEBUG)
    logging.getLogger("aiohttp").setLevel(logging.DEBUG)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Try to reproduce LG webOS reconnect blocking after an abrupt network loss."
    )
    parser.add_argument("host", help="TV IPv4 address, e.g. 192.168.1.118")
    parser.add_argument("--client-key", default=None)
    parser.add_argument(
        "--outage",
        type=float,
        default=60.0,
        help="Seconds to keep network unavailable (default: 60)",
    )
    parser.add_argument(
        "--attempts",
        type=int,
        default=20,
        help="Number of fresh reconnect attempts after network restoration (default: 20)",
    )
    parser.add_argument(
        "--retry-delay",
        type=float,
        default=2.0,
        help="Seconds between reconnect attempts (default: 2)",
    )
    parser.add_argument(
        "--connect-timeout",
        type=float,
        default=2.0,
        help="Per-WebSocket connect timeout used by aiowebostv (default: 2)",
    )
    parser.add_argument(
        "--route-timeout",
        type=float,
        default=15.0,
        help="Wait for local route to return after Wi-Fi restore (default: 15)",
    )
    parser.add_argument(
        "--post-restore-delay",
        type=float,
        default=0.0,
        help="Extra delay before first reconnect attempt (default: 0)",
    )
    parser.add_argument(
        "--auto-wifi",
        action="store_true",
        help="macOS only: toggle Wi-Fi with networksetup (normally run with sudo)",
    )
    parser.add_argument(
        "--direct-wss",
        action="store_true",
        help="Reconnect attempts go directly to wss://TV:3001, bypassing ws://:3000",
    )
    parser.add_argument(
        "--keep-after-success",
        action="store_true",
        help="Continue all attempts even after a successful reconnect",
    )
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = Path.cwd() / f"lg_reproduce_block_{stamp}.log"
    configure_logging(log_path, args.verbose)
    LOG.info("Log file           : %s", log_path)

    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        LOG.warning("Interrupted by user")
        return 130
    except BaseException:
        LOG.exception("Fatal reproducer error")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
