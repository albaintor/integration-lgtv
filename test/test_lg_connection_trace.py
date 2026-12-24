#!/usr/bin/env python3
"""
LG webOS connection-stage diagnostic.

This script is intentionally diagnostic only:
- no automatic retry loop
- one full connection attempt per invocation
- no extra TCP/TLS probe before the WebSocket attempt
- detailed aiohttp transport/request tracing on the SAME connection used by ws_connect()

It distinguishes:
  1. route/source address selection
  2. TCP/TLS connection creation
  3. HTTP WebSocket upgrade request sent
  4. WebSocket upgrade response received (or timeout)
  5. webOS HELLO
  6. pre-registration system info
  7. SSAP REGISTER
  8. INPUT WebSocket creation
  9. initial subscriptions

Optional --post-failure-probe runs simple TCP probes on ports 3000/3001 only
AFTER a failed WebSocket attempt, so the probes cannot cause the failure being
diagnosed.

Examples:
    python test_lg_connection_trace.py 192.168.1.118 --client-key "YOUR_KEY"

    python test_lg_connection_trace.py 192.168.1.118 --client-key "YOUR_KEY" \
        --wait --post-failure-probe --verbose\n\n    # LG ConnectSDK / ThinQ-style handshake:\n    python test_lg_connection_trace.py 192.168.1.118 --client-key "YOUR_KEY" \
        --mode thinq --wait --post-failure-probe --verbose

Use --wait if you want to start the script before waking/reconnecting a device
and press ENTER exactly when you want the single diagnostic attempt to begin.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import socket
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, TypeVar

import aiohttp
from aiohttp import ClientSession, ClientWebSocketResponse, TraceConfig
from aiowebostv import WebOsClient

LOG = logging.getLogger("lg_conn_trace")
T = TypeVar("T")

MODE_AIOWEBOSTV = "aiowebostv"
MODE_THINQ = "thinq"
MAIN_WS_MAX_MSG_SIZE = 8 * 1024 * 1024


def elapsed(start: float) -> str:
    return f"{time.monotonic() - start:.3f}s"


def redacted_key(key: str | None) -> str:
    if not key:
        return "<none>"
    if len(key) <= 6:
        return "<set>"
    return f"{key[:3]}…{key[-3:]}"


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


async def stage(name: str, call: Callable[[], Awaitable[T]]) -> T:
    started = time.monotonic()
    LOG.info("STAGE START | %s", name)
    try:
        result = await call()
    except BaseException as exc:
        LOG.error(
            "STAGE FAIL  | %-32s | %s | %s: %r",
            name,
            elapsed(started),
            type(exc).__name__,
            exc,
        )
        raise
    LOG.info("STAGE OK    | %-32s | %s", name, elapsed(started))
    return result


def route_source_ip(host: str) -> tuple[str | None, str | None]:
    """
    Ask the kernel which source address it would use.

    UDP connect() does not send a packet here; it only performs local routing
    selection. This therefore does not contact the TV.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect((host, 9))
        local = sock.getsockname()
        return str(local[0]), None
    except OSError as exc:
        return None, f"{type(exc).__name__}: {exc}"
    finally:
        sock.close()


class TraceLogger:
    def __init__(self) -> None:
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
        trace.on_connection_reuseconn.append(self.on_connection_reuseconn)
        return trace

    async def on_request_start(self, session: ClientSession, ctx: Any, params: Any) -> None:
        del session
        self._request_seq += 1
        req_id = self._request_seq
        ctx.req_id = req_id
        self._request_started[req_id] = time.monotonic()
        LOG.info(
            "HTTP START   | #%s | %s %s",
            req_id,
            getattr(params, "method", "?"),
            getattr(params, "url", "?"),
        )

    async def on_request_headers_sent(
        self, session: ClientSession, ctx: Any, params: Any
    ) -> None:
        del session
        req_id = getattr(ctx, "req_id", "?")
        started = self._request_started.get(req_id)
        suffix = f" | {elapsed(started)}" if started is not None else ""

        raw_headers = getattr(params, "headers", {}) or {}
        safe_headers: dict[str, str] = {}
        for key, value in raw_headers.items():
            key_s = str(key)
            value_s = str(value)
            if key_s.lower() == "sec-websocket-key":
                value_s = "<random-per-connection>"
            safe_headers[key_s] = value_s

        LOG.info(
            "HTTP HEADERS | #%s | request headers sent%s | %r",
            req_id,
            suffix,
            safe_headers,
        )

    async def on_request_end(self, session: ClientSession, ctx: Any, params: Any) -> None:
        del session
        req_id = getattr(ctx, "req_id", "?")
        started = self._request_started.get(req_id)
        response = getattr(params, "response", None)
        status = getattr(response, "status", "?")
        suffix = f" | {elapsed(started)}" if started is not None else ""
        LOG.info("HTTP END     | #%s | status=%s%s", req_id, status, suffix)

    async def on_request_exception(
        self, session: ClientSession, ctx: Any, params: Any
    ) -> None:
        del session
        req_id = getattr(ctx, "req_id", "?")
        started = self._request_started.get(req_id)
        exc = getattr(params, "exception", None)
        suffix = f" | {elapsed(started)}" if started is not None else ""
        LOG.error(
            "HTTP EXCEPT  | #%s | %s: %r%s",
            req_id,
            type(exc).__name__ if exc is not None else "?",
            exc,
            suffix,
        )

    async def on_connection_create_start(
        self, session: ClientSession, ctx: Any, params: Any
    ) -> None:
        del session, ctx, params
        started = time.monotonic()
        self._conn_started.append(started)
        LOG.info("NET CONNECT  | connection/TLS establishment started")

    async def on_connection_create_end(
        self, session: ClientSession, ctx: Any, params: Any
    ) -> None:
        del session, ctx, params
        started = self._conn_started.pop() if self._conn_started else None
        suffix = f" | {elapsed(started)}" if started is not None else ""
        LOG.info(
            "NET READY    | TCP connection established; TLS handshake also complete for wss%s",
            suffix,
        )

    async def on_connection_reuseconn(
        self, session: ClientSession, ctx: Any, params: Any
    ) -> None:
        del session, ctx, params
        LOG.info("NET REUSE    | existing aiohttp connection reused")


class DiagnosticWebOsClient(WebOsClient):
    def __init__(
        self,
        *args: Any,
        diagnostic_mode: str = MODE_AIOWEBOSTV,
        origin_override: str | None = None,
        user_agent_override: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.diagnostic_mode = diagnostic_mode
        self.origin_override = origin_override
        self.user_agent_override = user_agent_override

    async def _ws_connect(
        self, uri: str, max_msg_size: int
    ) -> ClientWebSocketResponse:
        started = time.monotonic()
        LOG.info(
            "WS START     | %s | max_msg_size=%s | mode=%s",
            uri,
            max_msg_size,
            self.diagnostic_mode,
        )
        try:
            if self.diagnostic_mode == MODE_THINQ:
                # ConnectSDK's WebOSTVServiceSocketClient extends Java-WebSocket's
                # WebSocketClient and connects directly to wss://TV:3001. Its
                # constructor supplies no custom HTTP headers. Java-WebSocket
                # therefore sends the RFC6455 minimum: Host, Upgrade,
                # Connection, Sec-WebSocket-Key, Sec-WebSocket-Version.
                #
                # aiohttp still creates the RFC6455 mandatory headers itself.
                # The ClientSession used in ThinQ mode suppresses its automatic
                # User-Agent header to get closer to Java-WebSocket.
                if self.client_session is None:
                    raise RuntimeError("ClientSession is not initialized")

                ws = await asyncio.wait_for(
                    self.client_session.ws_connect(
                        uri,
                        heartbeat=None,
                        ssl=False,
                        max_msg_size=max_msg_size,
                        origin=self.origin_override,
                        headers=(
                            {"User-Agent": self.user_agent_override}
                            if self.user_agent_override is not None
                            else None
                        ),
                        compress=0,
                    ),
                    timeout=self.timeout_connect,
                )
            else:
                ws = await super()._ws_connect(uri, max_msg_size)
        except BaseException as exc:
            LOG.error(
                "WS FAIL      | %s | %s | %s: %r",
                uri,
                elapsed(started),
                type(exc).__name__,
                exc,
            )
            raise

        LOG.info(
            "WS OK        | %s | %s | %s",
            uri,
            elapsed(started),
            ws_details(ws),
        )
        return ws

    async def _create_main_ws(self) -> ClientWebSocketResponse:
        if self.diagnostic_mode == MODE_THINQ:
            async def direct_wss() -> ClientWebSocketResponse:
                uri = f"wss://{self.host}:3001"
                return await self._ws_connect(uri, MAIN_WS_MAX_MSG_SIZE)

            return await stage("MAIN websocket creation [ThinQ direct WSS]", direct_wss)

        return await stage("MAIN websocket creation", super()._create_main_ws)

    async def _get_hello_info(self, ws: ClientWebSocketResponse) -> None:
        return await stage(
            "MAIN HELLO",
            lambda: super(DiagnosticWebOsClient, self)._get_hello_info(ws),
        )

    async def _get_pre_reg_system_info(
        self, ws: ClientWebSocketResponse
    ) -> None:
        return await stage(
            "pre-registration system info",
            lambda: super(DiagnosticWebOsClient, self)._get_pre_reg_system_info(ws),
        )

    async def _check_registration(self, ws: ClientWebSocketResponse) -> None:
        return await stage(
            "SSAP registration",
            lambda: super(DiagnosticWebOsClient, self)._check_registration(ws),
        )

    async def _create_input_ws(self) -> ClientWebSocketResponse:
        return await stage("INPUT websocket creation", super()._create_input_ws)

    async def _get_states_and_subscribe_state_updates(self) -> None:
        return await stage(
            "initial state/subscriptions",
            super()._get_states_and_subscribe_state_updates,
        )

    @staticmethod
    async def _finish_cleanup(awaitable: Awaitable[Any]) -> Any:
        """Finish cleanup even while connect_handler itself is cancelled."""
        task = asyncio.ensure_future(awaitable)
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        return task.result()

    async def _closeout_tasks(
        self,
        main_ws: ClientWebSocketResponse | None,
        input_ws: ClientWebSocketResponse | None,
    ) -> None:
        """
        Diagnostic-safe graceful shutdown.

        Keep RX tasks alive until INPUT and MAIN have completed their WebSocket
        closing handshakes. This prevents the script itself from turning a
        successful diagnostic connection into an aiohttp 1006 abnormal close.
        """
        LOG.info(
            "CLOSEOUT     | before | MAIN=%s | INPUT=%s",
            ws_details(main_ws),
            ws_details(input_ws),
        )
        started = time.monotonic()

        if input_ws is not None and not input_ws.closed:
            await self._finish_cleanup(input_ws.close())
            LOG.info("CLOSE INPUT  | %s", ws_details(input_ws))

        if main_ws is not None and not main_ws.closed:
            await self._finish_cleanup(main_ws.close())
            LOG.info("CLOSE MAIN   | %s", ws_details(main_ws))

        # Only now stop aiohttp readers/callbacks and close the ClientSession
        # if WebOsClient owns it. Here the script supplies the session, so the
        # outer async-with closes it afterwards.
        closeout: set[asyncio.Task[Any]] = set()
        self._cancel_tasks()

        if callback_tasks := set(self.callback_tasks.values()):
            closeout.update(callback_tasks)
        closeout.update(self._rx_tasks)

        if self.created_client_session:
            closeout.add(asyncio.create_task(self.close_client_session()))

        self.connection = None
        self.input_connection = None
        self.do_state_update = False
        self.tv_state.clear()

        for callback in self.state_update_callbacks:
            closeout.add(asyncio.create_task(callback(self.tv_state)))

        if closeout:
            closeout_task = asyncio.create_task(asyncio.wait(closeout))
            while not closeout_task.done():
                try:
                    await asyncio.shield(closeout_task)
                except asyncio.CancelledError:
                    continue

        LOG.info(
            "CLOSEOUT     | after %s | MAIN=%s | INPUT=%s",
            elapsed(started),
            ws_details(main_ws),
            ws_details(input_ws),
        )


async def tcp_probe(host: str, port: int, timeout: float = 2.0) -> None:
    started = time.monotonic()
    writer = None
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=timeout,
        )
        sock = writer.get_extra_info("sockname")
        peer = writer.get_extra_info("peername")
        LOG.info(
            "POST TCP OK  | %s:%d | %s | sock=%r peer=%r",
            host,
            port,
            elapsed(started),
            sock,
            peer,
        )
    except BaseException as exc:
        LOG.error(
            "POST TCP FAIL| %s:%d | %s | %s: %r",
            host,
            port,
            elapsed(started),
            type(exc).__name__,
            exc,
        )
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


async def run(args: argparse.Namespace) -> int:
    LOG.info("=" * 88)
    LOG.info("LG webOS connection-stage diagnostic")
    LOG.info("Target TV          : %s", args.host)
    LOG.info("Client key         : %s", redacted_key(args.client_key))
    LOG.info("Mode               : %s", args.mode)
    LOG.info("Origin override    : %r", args.origin)
    LOG.info("User-Agent override: %r", args.user_agent)
    LOG.info("Connect timeout    : %.3fs", args.connect_timeout)
    LOG.info("Python             : %s", sys.version.replace("\n", " "))
    LOG.info("aiohttp            : %s", aiohttp.__version__)

    try:
        import aiowebostv
        LOG.info(
            "aiowebostv module  : %s",
            getattr(aiowebostv, "__file__", "<unknown>"),
        )
    except Exception:
        pass

    source_ip, route_error = route_source_ip(args.host)
    if route_error:
        LOG.error("ROUTE SOURCE       : unavailable | %s", route_error)
    else:
        LOG.info("ROUTE SOURCE       : %s", source_ip)

    if args.wait:
        await asyncio.to_thread(
            input,
            "\nPress ENTER to perform the ONE diagnostic connection attempt: ",
        )
        source_ip, route_error = route_source_ip(args.host)
        if route_error:
            LOG.error("ROUTE AT ATTEMPT   : unavailable | %s", route_error)
        else:
            LOG.info("ROUTE AT ATTEMPT   : source=%s", source_ip)

    tracer = TraceLogger()
    timeout = aiohttp.ClientTimeout(total=None)
    connector = aiohttp.TCPConnector(
        ssl=False,
        force_close=False,
        enable_cleanup_closed=True,
    )

    session_kwargs: dict[str, Any] = {
        "timeout": timeout,
        "connector": connector,
        "trace_configs": [tracer.config()],
    }
    if args.mode == MODE_THINQ and args.user_agent is None:
        # Java-WebSocket does not add a User-Agent by default.
        session_kwargs["skip_auto_headers"] = {"User-Agent"}

    async with aiohttp.ClientSession(**session_kwargs) as session:
        client = DiagnosticWebOsClient(
            host=args.host,
            client_key=args.client_key,
            connect_timeout=args.connect_timeout,
            client_session=session,
            diagnostic_mode=args.mode,
            origin_override=args.origin,
            user_agent_override=args.user_agent,
        )

        overall = time.monotonic()
        try:
            result = await client.connect()
            LOG.info(
                "RESULT       | CONNECT SUCCESS | result=%r | total=%s",
                result,
                elapsed(overall),
            )
            LOG.info("MAIN STATE   | %s", ws_details(client.connection))
            LOG.info("INPUT STATE  | %s", ws_details(client.input_connection))

            try:
                power = await asyncio.wait_for(
                    client.get_power_state(),
                    timeout=args.request_timeout,
                )
                LOG.info("HEALTH OK    | get_power_state=%r", power)
            except BaseException as exc:
                LOG.error(
                    "HEALTH FAIL  | %s: %r",
                    type(exc).__name__,
                    exc,
                )

            # Disconnect so the diagnostic itself does not intentionally leave
            # an established session behind.
            try:
                await client.disconnect()
            except BaseException as exc:
                LOG.error(
                    "DISCONNECT   | %s: %r",
                    type(exc).__name__,
                    exc,
                )
            return 0

        except BaseException as exc:
            LOG.error(
                "RESULT       | CONNECT FAILED | total=%s | %s: %r",
                elapsed(overall),
                type(exc).__name__,
                exc,
            )

            LOG.info(
                "CLIENT STATE  | MAIN=%s | INPUT=%s",
                ws_details(client.connection),
                ws_details(client.input_connection),
            )

            # Give aiowebostv's connect_handler/finally a brief chance to finish
            # its cleanup before closing the shared session.
            try:
                await asyncio.sleep(0.10)
                await client.disconnect()
            except BaseException:
                pass

            if args.post_failure_probe:
                LOG.info(
                    "POST-FAILURE TCP probes begin now. "
                    "These occur AFTER the failed WebSocket attempt."
                )
                await tcp_probe(args.host, 3000, args.probe_timeout)
                await tcp_probe(args.host, 3001, args.probe_timeout)

            return 10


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
        description="Trace exactly where an LG webOS connection attempt fails."
    )
    parser.add_argument("host", help="TV IPv4 address, e.g. 192.168.1.118")
    parser.add_argument(
        "--mode",
        choices=(MODE_AIOWEBOSTV, MODE_THINQ),
        default=MODE_AIOWEBOSTV,
        help=(
            "Handshake profile: aiowebostv = current library behavior "
            "(ws:3000 then fallback to wss:3001); thinq = LG ConnectSDK-style "
            "direct wss:3001 with no automatic User-Agent (default: aiowebostv)"
        ),
    )
    parser.add_argument(
        "--origin",
        default=None,
        help=(
            "Optional WebSocket Origin override, e.g. --origin null. "
            "Omit it to send no Origin header, matching ConnectSDK."
        ),
    )
    parser.add_argument(
        "--user-agent",
        default=None,
        help=(
            "Optional User-Agent override. In --mode thinq, omitting this "
            "suppresses the aiohttp User-Agent to approximate Java-WebSocket."
        ),
    )
    parser.add_argument(
        "--client-key",
        default=None,
        help="Existing LG client key. The log only prints a redacted form.",
    )
    parser.add_argument(
        "--connect-timeout",
        type=float,
        default=2.0,
        help="aiowebostv WebSocket connect timeout (default: 2.0 s)",
    )
    parser.add_argument(
        "--request-timeout",
        type=float,
        default=8.0,
        help="Final get_power_state timeout after successful connect (default: 8 s)",
    )
    parser.add_argument(
        "--wait",
        action="store_true",
        help="Wait for ENTER before making the single connection attempt",
    )
    parser.add_argument(
        "--post-failure-probe",
        action="store_true",
        help="After a failed attempt, probe TCP 3000 and 3001 once each",
    )
    parser.add_argument(
        "--probe-timeout",
        type=float,
        default=2.0,
        help="Timeout for optional post-failure TCP probes (default: 2 s)",
    )
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = Path.cwd() / f"lg_connection_trace_{stamp}.log"
    configure_logging(log_path, args.verbose)
    LOG.info("Log file           : %s", log_path)

    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        LOG.warning("Interrupted by user")
        return 130
    except BaseException:
        LOG.exception("Fatal diagnostic error")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
