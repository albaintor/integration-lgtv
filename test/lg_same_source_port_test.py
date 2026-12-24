#!/usr/bin/env python3
"""
LG webOS reconnect-block reproducer for macOS.

Goal
----
Reproduce the Unfolded Circle failure pattern as closely as possible while
removing two variables from previous tests:

  * DIRECT WSS only: wss://TV:3001 (never ws://TV:3000)
  * no raw TCP probes between reconnect attempts

Each cycle opens a real LG webOS session:
  MAIN WSS/3001 -> HELLO -> system/getSystemInfo -> REGISTER(client-key)
  -> getPointerInputSocket -> INPUT WSS/3001

Then Wi-Fi is interrupted and the same session is re-created, repeatedly,
until a reconnect block appears or the configured cycle count is reached.

By default the sockets are abandoned locally *after* Wi-Fi is confirmed down,
so no orderly WebSocket CLOSE/FIN can reach the TV. Use --disconnect-mode
graceful to test the current integration-lgtv standby behaviour instead.

No third-party Python package is required.

Example:
    python3 lg_same_source_port_test.py 192.168.1.118 \
        --client-key YOUR_CLIENT_KEY --cycles 15 --outage 60

Useful variants:
    # Closer to current integration-lgtv ENTER_STANDBY (clean close first)
    python3 lg_same_source_port_test.py 192.168.1.118 \
        --client-key YOUR_CLIENT_KEY --disconnect-mode graceful --cycles 15

Run tcpdump in another terminal if possible; the script prints the command.
"""

from __future__ import annotations

import argparse
import base64
import errno
import json
import logging
import os
import re
import socket
import ssl
import struct
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

PORT = 3001
DEFAULT_TIMEOUT = 6.0
MAX_HTTP_HEADER = 65536
MAX_WS_MESSAGE = 2 * 1024 * 1024

PAIRING_PERMISSIONS = [
    "APP_TO_APP", "CLOSE", "CONTROL_AUDIO", "CONTROL_DISPLAY",
    "CONTROL_INPUT_JOYSTICK", "CONTROL_INPUT_MEDIA_PLAYBACK",
    "CONTROL_INPUT_MEDIA_RECORDING", "CONTROL_INPUT_TEXT", "CONTROL_INPUT_TV",
    "CONTROL_MOUSE_AND_KEYBOARD", "CONTROL_POWER", "CONTROL_TV_SCREEN",
    "LAUNCH", "LAUNCH_WEBAPP", "READ_APP_STATUS", "READ_COUNTRY_INFO",
    "READ_CURRENT_CHANNEL", "READ_INPUT_DEVICE_LIST", "READ_INSTALLED_APPS",
    "READ_LGE_SDX", "READ_LGE_TV_INPUT_EVENTS", "READ_NETWORK_STATE",
    "READ_NOTIFICATIONS", "READ_POWER_STATE", "READ_RUNNING_APPS",
    "READ_SETTINGS", "READ_TV_CHANNEL_LIST", "READ_TV_CURRENT_TIME",
    "READ_UPDATE_INFO", "SEARCH", "TEST_OPEN", "TEST_PROTECTED", "TEST_SECURE",
    "UPDATE_FROM_REMOTE_APP", "WRITE_NOTIFICATION_ALERT",
    "WRITE_NOTIFICATION_TOAST", "WRITE_SETTINGS",
]

LOG = logging.getLogger("lg_repro")


@dataclass
class RouteInfo:
    source_ip: str
    interface: str


@dataclass
class ConnectResult:
    ok: bool
    source_port: Optional[int]
    stage: str
    elapsed: float
    error: Optional[BaseException] = None
    detail: str = ""
    sock: Optional[socket.socket] = None


@dataclass
class Session:
    main: ConnectResult
    input: ConnectResult


# --------------------------------------------------------------------------------------
# Logging / route helpers
# --------------------------------------------------------------------------------------

def setup_logging() -> Path:
    stamp = time.strftime("%Y%m%d_%H%M%S")
    path = Path.cwd() / f"lg_direct_wss_repro_{stamp}.log"
    LOG.setLevel(logging.INFO)
    formatter = logging.Formatter(
        "%(asctime)s.%(msecs)03d | %(levelname)-7s | lg_repro | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(formatter)
    fh = logging.FileHandler(path, encoding="utf-8")
    fh.setFormatter(formatter)
    LOG.handlers.clear()
    LOG.addHandler(sh)
    LOG.addHandler(fh)
    return path


def route_info_macos(target: str) -> Optional[RouteInfo]:
    try:
        cp = subprocess.run(
            ["route", "-n", "get", target],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:
        return None
    if cp.returncode != 0:
        return None
    source = re.search(r"^\s*source:\s*(\S+)", cp.stdout, re.MULTILINE)
    iface = re.search(r"^\s*interface:\s*(\S+)", cp.stdout, re.MULTILINE)
    if not source or not iface:
        return None
    return RouteInfo(source.group(1), iface.group(1))


def route_info_generic(target: str) -> RouteInfo:
    # UDP connect sends no packet. It only asks the kernel which source address
    # and route would be used.
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((target, PORT))
        source_ip = s.getsockname()[0]
    finally:
        s.close()
    return RouteInfo(source_ip, "<unknown>")


def discover_route(target: str) -> RouteInfo:
    info = route_info_macos(target)
    if info is not None:
        return info
    return route_info_generic(target)


def wait_route_down(tv_ip: str, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            discover_route(tv_ip)
        except OSError as ex:
            LOG.info("ROUTE DOWN       | %s: %s", type(ex).__name__, ex)
            return True
        time.sleep(0.25)
    LOG.warning("ROUTE DOWN       | route still appears available after %.1fs", timeout)
    return False


def wait_route_up(tv_ip: str, expected_ip: str, timeout: float = 30.0) -> RouteInfo:
    deadline = time.monotonic() + timeout
    last_error: Optional[BaseException] = None
    while time.monotonic() < deadline:
        try:
            route = discover_route(tv_ip)
            if route.source_ip != expected_ip:
                LOG.warning(
                    "ROUTE RESTORED   | source=%s (EXPECTED %s)",
                    route.source_ip,
                    expected_ip,
                )
            else:
                LOG.info("ROUTE RESTORED   | source=%s", route.source_ip)
            return route
        except OSError as ex:
            last_error = ex
            LOG.info("ROUTE WAIT       | %s: %s", type(ex).__name__, ex)
            time.sleep(0.25)
    raise TimeoutError(f"route not restored after {timeout:.1f}s: {last_error}")


# --------------------------------------------------------------------------------------
# Minimal WebSocket / SSAP implementation
# --------------------------------------------------------------------------------------

def recv_exact(sock: socket.socket, count: int) -> bytes:
    data = bytearray()
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            raise ConnectionError("socket closed while receiving data")
        data.extend(chunk)
    return bytes(data)


def websocket_upgrade(sock: ssl.SSLSocket, host: str, timeout: float, path: str = "/") -> str:
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    if not path.startswith("/"):
        path = "/" + path
    request = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}:{PORT}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n"
        "\r\n"
    ).encode("ascii")
    sock.settimeout(timeout)
    sock.sendall(request)
    data = bytearray()
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError("LG closed socket during WebSocket upgrade")
        data.extend(chunk)
        if len(data) > MAX_HTTP_HEADER:
            raise ConnectionError("WebSocket response header too large")
    header = bytes(data).split(b"\r\n\r\n", 1)[0].decode("iso-8859-1", "replace")
    first = header.splitlines()[0] if header else ""
    if " 101 " not in first:
        raise ConnectionError(f"WebSocket upgrade rejected: {first!r}")
    return first


def ws_send_frame(sock: socket.socket, opcode: int, payload: bytes) -> None:
    first = 0x80 | (opcode & 0x0F)
    length = len(payload)
    if length < 126:
        header = bytes([first, 0x80 | length])
    elif length <= 0xFFFF:
        header = bytes([first, 0x80 | 126]) + struct.pack("!H", length)
    else:
        header = bytes([first, 0x80 | 127]) + struct.pack("!Q", length)
    mask = os.urandom(4)
    masked = bytes(v ^ mask[i % 4] for i, v in enumerate(payload))
    sock.sendall(header + mask + masked)


def ws_send_json(sock: socket.socket, value: object) -> None:
    ws_send_frame(sock, 0x1, json.dumps(value, separators=(",", ":")).encode("utf-8"))


def ws_recv_message(sock: socket.socket, timeout: float) -> tuple[int, bytes]:
    sock.settimeout(timeout)
    fragments = bytearray()
    message_opcode: Optional[int] = None
    while True:
        first, second = recv_exact(sock, 2)
        fin = bool(first & 0x80)
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        if length == 126:
            length = struct.unpack("!H", recv_exact(sock, 2))[0]
        elif length == 127:
            length = struct.unpack("!Q", recv_exact(sock, 8))[0]
        if length > MAX_WS_MESSAGE:
            raise ConnectionError(f"WebSocket frame too large: {length}")
        mask = recv_exact(sock, 4) if masked else b""
        payload = recv_exact(sock, length) if length else b""
        if masked:
            payload = bytes(v ^ mask[i % 4] for i, v in enumerate(payload))
        if opcode == 0x8:
            raise ConnectionError("LG sent WebSocket CLOSE")
        if opcode == 0x9:
            ws_send_frame(sock, 0xA, payload)
            continue
        if opcode == 0xA:
            continue
        if opcode in (0x1, 0x2):
            message_opcode = opcode
            fragments = bytearray(payload)
        elif opcode == 0x0 and message_opcode is not None:
            fragments.extend(payload)
        else:
            continue
        if fin:
            return message_opcode or opcode, bytes(fragments)


def ws_recv_json(sock: socket.socket, timeout: float) -> dict:
    opcode, payload = ws_recv_message(sock, timeout)
    if opcode != 0x1:
        raise ConnectionError(f"expected text WebSocket frame, got opcode={opcode}")
    value = json.loads(payload.decode("utf-8"))
    if not isinstance(value, dict):
        raise ConnectionError("expected JSON object")
    return value


def ssap_request(sock: socket.socket, request_id: str, uri: str, timeout: float, payload: Optional[dict] = None) -> dict:
    ws_send_json(sock, {
        "id": request_id,
        "type": "request",
        "uri": uri,
        "payload": payload or {},
    })
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"SSAP request timeout: {uri}")
        response = ws_recv_json(sock, remaining)
        if response.get("id") != request_id:
            continue
        if response.get("type") == "error":
            raise ConnectionError(f"SSAP error for {uri}: {response}")
        return response


def ssap_register(sock: socket.socket, client_key: str, timeout: float) -> None:
    ws_send_json(sock, {"id": "hello", "type": "hello", "payload": {}})
    hello = ws_recv_json(sock, timeout)
    if hello.get("type") != "hello":
        raise ConnectionError(f"unexpected HELLO response: {hello}")

    # Same pre-registration request used by current aiowebostv.
    try:
        ssap_request(sock, "get_sys_info", "ssap://system/getSystemInfo", timeout)
    except Exception:
        pass

    ws_send_json(sock, {
        "type": "register",
        "id": "register_0",
        "payload": {
            "client-key": client_key,
            "forcePairing": False,
            "pairingType": "PROMPT",
            "manifest": {
                "appVersion": "1.1",
                "manifestVersion": 1,
                "permissions": PAIRING_PERMISSIONS,
            },
        },
    })
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("SSAP registration timeout")
        response = ws_recv_json(sock, remaining)
        rtype = response.get("type")
        if rtype == "error":
            raise ConnectionError(f"SSAP registration rejected: {response}")
        if rtype == "registered":
            return
        if rtype == "response":
            continue


# --------------------------------------------------------------------------------------
# Connection/session lifecycle
# --------------------------------------------------------------------------------------

def open_wss(tv_ip: str, source_ip: str, timeout: float, path: str = "/") -> ConnectResult:
    started = time.monotonic()
    raw: Optional[socket.socket] = None
    wrapped: Optional[ssl.SSLSocket] = None
    stage = "socket"
    source_port: Optional[int] = None
    try:
        raw = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        raw.settimeout(timeout)
        stage = "bind"
        raw.bind((source_ip, 0))
        source_port = raw.getsockname()[1]
        stage = "tcp-connect"
        raw.connect((tv_ip, PORT))
        source_port = raw.getsockname()[1]
        tcp_elapsed = time.monotonic() - started

        stage = "tls-handshake"
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        wrapped = ctx.wrap_socket(raw, server_hostname=tv_ip)
        raw = None

        stage = "websocket-upgrade"
        status = websocket_upgrade(wrapped, tv_ip, timeout, path)
        detail = (
            f"TCP={tcp_elapsed:.3f}s TLS={wrapped.version()} {status} "
            f"sock={source_ip}:{source_port} peer={tv_ip}:{PORT} path={path}"
        )
        return ConnectResult(True, source_port, "wss-ready", time.monotonic() - started, detail=detail, sock=wrapped)
    except BaseException as ex:
        if wrapped is not None:
            try:
                wrapped.close()
            except OSError:
                pass
        elif raw is not None:
            try:
                raw.close()
            except OSError:
                pass
        return ConnectResult(False, source_port, stage, time.monotonic() - started, error=ex)


def open_registered_session(tv_ip: str, source_ip: str, client_key: str, timeout: float) -> Session:
    started = time.monotonic()
    LOG.info("SESSION START     | direct WSS only | wss://%s:%d", tv_ip, PORT)

    main = open_wss(tv_ip, source_ip, timeout, "/")
    if not main.ok or main.sock is None:
        raise RuntimeError(format_failure("MAIN", main))
    LOG.info("MAIN WSS OK      | %.3fs | source_port=%s | %s", main.elapsed, main.source_port, main.detail)

    try:
        ssap_register(main.sock, client_key, timeout)
        pointer = ssap_request(
            main.sock,
            "pointer_socket",
            "ssap://com.webos.service.networkinput/getPointerInputSocket",
            timeout,
        )
        socket_path = pointer.get("payload", {}).get("socketPath")
        if not isinstance(socket_path, str) or not socket_path:
            raise ConnectionError(f"no pointer socket path: {pointer}")
        parsed = urlsplit(socket_path)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query

        input_ws = open_wss(tv_ip, source_ip, timeout, path)
        if not input_ws.ok or input_ws.sock is None:
            raise RuntimeError(format_failure("INPUT", input_ws))
        LOG.info("INPUT WSS OK     | %.3fs | source_port=%s | %s", input_ws.elapsed, input_ws.source_port, input_ws.detail)
        LOG.info(
            "SESSION READY     | total=%.3fs | MAIN=%s INPUT=%s",
            time.monotonic() - started,
            main.source_port,
            input_ws.source_port,
        )
        return Session(main=main, input=input_ws)
    except Exception:
        abort_close(main.sock)
        main.sock = None
        raise


def format_failure(label: str, result: ConnectResult) -> str:
    ex = result.error
    if isinstance(ex, OSError):
        if ex.errno == errno.ENETUNREACH:
            reason = "ENETUNREACH"
        elif ex.errno == errno.EHOSTUNREACH:
            reason = "EHOSTUNREACH"
        elif ex.errno == errno.ECONNREFUSED:
            reason = "ECONNREFUSED"
        elif ex.errno == errno.ETIMEDOUT:
            reason = "ETIMEDOUT"
        else:
            reason = f"OSError({ex.errno})"
    elif isinstance(ex, (TimeoutError, socket.timeout)):
        reason = "TIMEOUT"
    else:
        reason = type(ex).__name__ if ex else "unknown"
    return f"{label} failed stage={result.stage} elapsed={result.elapsed:.3f}s reason={reason} error={ex!r}"


def abort_close(sock: Optional[socket.socket]) -> None:
    if sock is None:
        return
    try:
        # Abortive local close. When the interface is already down, the RST
        # cannot reach the TV, but macOS immediately releases the local TCB.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


def graceful_close(sock: Optional[socket.socket], timeout: float) -> None:
    if sock is None:
        return
    try:
        sock.settimeout(min(timeout, 1.5))
        # Normal closure status 1000.
        ws_send_frame(sock, 0x8, struct.pack("!H", 1000))
        try:
            while True:
                first, second = recv_exact(sock, 2)
                opcode = first & 0x0F
                length = second & 0x7F
                if length == 126:
                    length = struct.unpack("!H", recv_exact(sock, 2))[0]
                elif length == 127:
                    length = struct.unpack("!Q", recv_exact(sock, 8))[0]
                masked = bool(second & 0x80)
                mask = recv_exact(sock, 4) if masked else b""
                payload = recv_exact(sock, length) if length else b""
                if mask:
                    payload = bytes(v ^ mask[i % 4] for i, v in enumerate(payload))
                if opcode == 0x8:
                    break
        except (OSError, TimeoutError, socket.timeout, ConnectionError):
            pass
    finally:
        try:
            sock.close()
        except OSError:
            pass


def close_session(session: Session, mode: str, timeout: float) -> None:
    if mode == "graceful":
        # INPUT first, then MAIN: same order as integration-lgtv.
        graceful_close(session.input.sock, timeout)
        session.input.sock = None
        graceful_close(session.main.sock, timeout)
        session.main.sock = None
        LOG.info("SESSION CLOSED    | graceful INPUT -> MAIN")
    else:
        abort_close(session.input.sock)
        session.input.sock = None
        abort_close(session.main.sock)
        session.main.sock = None
        LOG.info("SESSION ABANDONED | local abort while network is down")


def reconnect_until_success(
    tv_ip: str,
    source_ip: str,
    client_key: str,
    timeout: float,
    attempts: int,
    retry_delay: float,
) -> tuple[Optional[Session], int]:
    """Only real DIRECT WSS session attempts. No 3000 and no TCP probe."""
    for attempt in range(1, attempts + 1):
        LOG.info("RECONNECT %02d     | direct WSS 3001 session attempt", attempt)
        started = time.monotonic()
        try:
            session = open_registered_session(tv_ip, source_ip, client_key, timeout)
            LOG.info("RECONNECT %02d OK  | total=%.3fs", attempt, time.monotonic() - started)
            return session, attempt
        except Exception as ex:
            LOG.error("RECONNECT %02d KO  | %s", attempt, ex)
            if attempt < attempts:
                time.sleep(retry_delay)
    return None, attempts


# --------------------------------------------------------------------------------------
# Main experiment
# --------------------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="LG webOS direct-WSS multi-cycle reconnect-block reproducer"
    )
    p.add_argument("tv_ip", help="IP de la TV LG, ex. 192.168.1.118")
    p.add_argument("--client-key", required=True, help="client-key webOS déjà appairée")
    p.add_argument("--source-ip", help="IP locale ; par défaut déduite de la route macOS")
    p.add_argument("--cycles", type=int, default=15, help="nombre de cycles (défaut 15)")
    p.add_argument("--outage", type=float, default=60.0, help="durée Wi-Fi OFF en secondes (défaut 60)")
    p.add_argument("--attempts", type=int, default=20, help="reconnexions WSS par cycle (défaut 20)")
    p.add_argument("--retry-delay", type=float, default=2.0, help="délai entre reconnexions (défaut 2s)")
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="timeout TCP/TLS/WS par tentative (défaut 6s)")
    p.add_argument(
        "--disconnect-mode",
        choices=("abrupt", "graceful"),
        default="abrupt",
        help=(
            "abrupt: Wi-Fi OFF puis abandon local des sockets ; "
            "graceful: fermeture INPUT+MAIN avant Wi-Fi OFF (plus proche ENTER_STANDBY)"
        ),
    )
    return p.parse_args()


def main() -> int:
    args = parse_args()
    log_path = setup_logging()

    try:
        initial_route = discover_route(args.tv_ip)
    except OSError as ex:
        if not args.source_ip:
            LOG.error("Cannot determine source IP: %s", ex)
            return 2
        initial_route = RouteInfo(args.source_ip, "<unknown>")

    source_ip = args.source_ip or initial_route.source_ip
    masked_key = args.client_key[:3] + "…" + args.client_key[-3:] if len(args.client_key) >= 8 else "***"

    LOG.info("Log file           : %s", log_path)
    LOG.info("Target TV          : %s", args.tv_ip)
    LOG.info("Source IP          : %s", source_ip)
    LOG.info("Interface          : %s", initial_route.interface)
    LOG.info("Client key         : %s", masked_key)
    LOG.info("Cycles             : %d", args.cycles)
    LOG.info("Outage             : %.1fs", args.outage)
    LOG.info("Reconnect attempts : %d", args.attempts)
    LOG.info("Retry delay        : %.2fs", args.retry_delay)
    LOG.info("Timeout            : %.1fs", args.timeout)
    LOG.info("Direct WSS only    : True")
    LOG.info("Port 3000          : NEVER USED")
    LOG.info("Raw TCP probes     : DISABLED")
    LOG.info("Disconnect mode    : %s", args.disconnect_mode)

    if initial_route.interface != "<unknown>":
        LOG.info(
            "tcpdump command    : sudo tcpdump -n -tttt -i %s 'host %s and tcp port %d'",
            initial_route.interface,
            args.tv_ip,
            PORT,
        )

    # Initial real session.
    try:
        session = open_registered_session(args.tv_ip, source_ip, args.client_key, args.timeout)
    except Exception as ex:
        LOG.error("INITIAL CONNECT KO | %s", ex)
        return 2

    for cycle in range(1, args.cycles + 1):
        LOG.info("=" * 88)
        LOG.info(
            "CYCLE %02d/%02d     | current MAIN=%s INPUT=%s",
            cycle,
            args.cycles,
            session.main.source_port,
            session.input.source_port,
        )

        if args.disconnect_mode == "graceful":
            input(
                f"\nCycle {cycle}: session ouverte. Appuie sur Entrée pour effectuer le CLOSE propre INPUT+MAIN... "
            )
            close_session(session, "graceful", args.timeout)
            input("Coupe maintenant le Wi-Fi du Mac, puis appuie sur Entrée... ")
            wait_route_down(args.tv_ip)
        else:
            input(
                f"\nCycle {cycle}: coupe maintenant le Wi-Fi pendant que MAIN+INPUT sont OUVERTES, puis appuie sur Entrée... "
            )
            wait_route_down(args.tv_ip)
            # Important: abandon only after route is gone.
            close_session(session, "abrupt", args.timeout)

        LOG.info("OUTAGE START       | %.1fs", args.outage)
        deadline = time.monotonic() + args.outage
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if remaining <= 10 or int(remaining) % 10 == 0:
                LOG.info("OUTAGE             | %.1fs remaining", remaining)
            time.sleep(min(1.0, remaining))

        input("Réactive maintenant le Wi-Fi, puis appuie sur Entrée immédiatement... ")
        try:
            route = wait_route_up(args.tv_ip, source_ip)
        except Exception as ex:
            LOG.error("ROUTE RECOVERY KO  | %s", ex)
            return 3
        if route.source_ip != source_ip:
            LOG.error("SOURCE IP CHANGED  | expected=%s actual=%s | test invalid", source_ip, route.source_ip)
            return 4

        session, used_attempt = reconnect_until_success(
            args.tv_ip,
            source_ip,
            args.client_key,
            args.timeout,
            args.attempts,
            args.retry_delay,
        )

        if session is None:
            LOG.error("=" * 88)
            LOG.error(
                "BLOCK REPRODUCED?  | cycle=%d | %d direct WSS attempts failed",
                cycle,
                args.attempts,
            )
            LOG.error("STOP HERE          | do not reboot TV yet if you want to test another source IP")
            return 10

        LOG.info(
            "CYCLE %02d SUCCESS  | reconnect attempt=%d | MAIN=%s INPUT=%s",
            cycle,
            used_attempt,
            session.main.source_port,
            session.input.source_port,
        )

    LOG.info("=" * 88)
    LOG.info("FINAL RESULT       | no block after %d cycles", args.cycles)
    LOG.info("FINAL CLEANUP      | graceful close")
    close_session(session, "graceful", args.timeout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
