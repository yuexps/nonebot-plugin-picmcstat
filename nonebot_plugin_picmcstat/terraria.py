import asyncio
import http.client
import json
import socket
import struct
from dataclasses import dataclass, field
from time import perf_counter

from nonebot import logger

from .config import config
from .util import resolve_host, split_host_port

TERRARIA_DEFAULT_PORT = 7777
TSHOCK_REST_DEFAULT_PORT = 7878
A2S_TIMEOUT = 1.5
TCP_TIMEOUT = 3.0
HTTP_TIMEOUT = 3.0
MAX_HTTP_RESPONSE_SIZE = 64 * 1024

A2S_HEADER = b"\xff\xff\xff\xff"
A2S_INFO_REQUEST = A2S_HEADER + b"TSource Engine Query\x00"
A2S_PLAYER_REQUEST = A2S_HEADER + b"\x55"
A2S_CHALLENGE_TYPE = 0x41
A2S_INFO_TYPE = 0x49
A2S_PLAYER_TYPE = 0x44

TERRARIA_CONNECT_VERSION = "Terraria279"
TERRARIA_PACKET_CONNECT = 1
TERRARIA_PACKET_DISCONNECT = 2
TERRARIA_PACKET_CONTINUE = 3
TERRARIA_PACKET_PASSWORD = 37


@dataclass(frozen=True)
class TerrariaStatusResponse:
    """统一的泰拉瑞亚 / tModLoader / TShock 服务器状态响应。"""

    server_name: str
    latency: float
    protocol: str  # "a2s" | "tshock" | "tcp"
    world_name: str | None = None
    version: str | None = None
    players_online: int | None = None
    players_max: int | None = None
    players: list[str] = field(default_factory=list)
    password_protected: bool | None = None
    notice: str | None = None


def _read_cstring(data: bytes, offset: int) -> tuple[str, int]:
    end = data.find(b"\x00", offset)
    if end == -1:
        raise ValueError("Unterminated C-string in A2S packet")
    return data[offset:end].decode("utf-8", errors="replace"), end + 1


def _parse_a2s_info(data: bytes, latency: float) -> TerrariaStatusResponse:
    if len(data) < 6 or not data.startswith(A2S_HEADER) or data[4] != A2S_INFO_TYPE:
        raise ValueError("Invalid A2S_INFO response header")

    offset = 6  # 4-byte header + 1-byte type + 1-byte protocol
    server_name, offset = _read_cstring(data, offset)
    world_name, offset = _read_cstring(data, offset)
    _folder, offset = _read_cstring(data, offset)
    _game, offset = _read_cstring(data, offset)

    if offset + 9 > len(data):
        raise ValueError("Truncated A2S_INFO payload")
    _app_id, players_online, players_max, _bots = struct.unpack_from("<HBBB", data, offset)
    offset += 5
    _server_type, _env, visibility, _vac = struct.unpack_from("<BBBB", data, offset)
    offset += 4

    version = None
    if offset < len(data):
        version, _ = _read_cstring(data, offset)

    return TerrariaStatusResponse(
        server_name=server_name or "Terraria / tModLoader",
        latency=latency,
        protocol="a2s",
        world_name=world_name or None,
        version=version or None,
        players_online=players_online,
        players_max=players_max,
        password_protected=bool(visibility),
    )


def _parse_a2s_players(data: bytes) -> list[str]:
    if len(data) < 6 or not data.startswith(A2S_HEADER) or data[4] != A2S_PLAYER_TYPE:
        return []
    count = data[5]
    offset = 6
    names: list[str] = []
    for _ in range(count):
        if offset >= len(data):
            break
        offset += 1  # player index
        name, offset = _read_cstring(data, offset)
        offset += 8  # int32 score + float32 duration
        if name:
            names.append(name)
    return names


def _query_a2s_sync(host: str, port: int, timeout: float) -> TerrariaStatusResponse:
    """通过 Source Query (A2S_INFO / A2S_PLAYER) 查询服务器状态。"""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        sock.connect((host, port))
        start = perf_counter()
        sock.sendall(A2S_INFO_REQUEST)
        data = sock.recv(4096)
        if len(data) >= 9 and data.startswith(A2S_HEADER) and data[4] == A2S_CHALLENGE_TYPE:
            challenge = data[5:9]
            start = perf_counter()
            sock.sendall(A2S_INFO_REQUEST + challenge)
            data = sock.recv(4096)
        latency = (perf_counter() - start) * 1000
        resp = _parse_a2s_info(data, latency)

        players: list[str] = []
        try:
            sock.sendall(A2S_PLAYER_REQUEST + b"\xff\xff\xff\xff")
            p_data = sock.recv(4096)
            if len(p_data) >= 9 and p_data.startswith(A2S_HEADER) and p_data[4] == A2S_CHALLENGE_TYPE:
                sock.sendall(A2S_PLAYER_REQUEST + p_data[5:9])
                p_data = sock.recv(4096)
            players = _parse_a2s_players(p_data)
        except Exception:
            players = []

        return TerrariaStatusResponse(
            server_name=resp.server_name,
            latency=resp.latency,
            protocol=resp.protocol,
            world_name=resp.world_name,
            version=resp.version,
            players_online=resp.players_online,
            players_max=resp.players_max,
            players=players,
            password_protected=resp.password_protected,
        )
    finally:
        sock.close()


def _read_7bit_string(data: bytes, offset: int) -> tuple[str, int]:
    length = 0
    shift = 0
    while offset < len(data) and shift < 35:
        byte = data[offset]
        offset += 1
        length |= (byte & 0x7F) << shift
        if (byte & 0x80) == 0:
            break
        shift += 7
    if offset + length > len(data):
        raise ValueError("Truncated 7-bit string")
    return data[offset : offset + length].decode("utf-8", errors="replace"), offset + length


def _parse_disconnect_notice(body: bytes) -> str | None:
    if not body:
        return None
    try:
        mode = body[0]
        if mode in {0, 1, 2}:
            text, _ = _read_7bit_string(body, 1)
            return text.strip() or None
        text, _ = _read_7bit_string(body, 0)
        return text.strip() or None
    except Exception:
        return None


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            raise EOFError("Connection closed before packet completed")
        buf.extend(chunk)
    return bytes(buf)


def _query_tcp_sync(host: str, port: int, timeout: float) -> TerrariaStatusResponse:
    """发送 Terraria Packet 1 (Connect Request) 探测原生/tModLoader 服务端在线状态。"""
    version_bytes = TERRARIA_CONNECT_VERSION.encode("utf-8")
    payload = struct.pack("B", len(version_bytes)) + version_bytes
    packet = struct.pack("<HB", 2 + 1 + len(payload), TERRARIA_PACKET_CONNECT) + payload

    sock = socket.create_connection((host, port), timeout=timeout)
    try:
        sock.settimeout(timeout)
        start = perf_counter()
        sock.sendall(packet)
        header = _recv_exact(sock, 3)
        latency = (perf_counter() - start) * 1000
        pkt_len, msg_type = struct.unpack("<HB", header)
        if pkt_len < 3 or pkt_len > 4096:
            raise OSError(f"Invalid Terraria TCP packet length: {pkt_len}")

        body = _recv_exact(sock, pkt_len - 3) if pkt_len > 3 else b""
    finally:
        sock.close()

    password_protected: bool | None = None
    notice: str | None = None
    if msg_type == TERRARIA_PACKET_CONTINUE:
        password_protected = False
    elif msg_type == TERRARIA_PACKET_PASSWORD:
        password_protected = True
    elif msg_type == TERRARIA_PACKET_DISCONNECT:
        notice = _parse_disconnect_notice(body)

    return TerrariaStatusResponse(
        server_name="Terraria / tModLoader",
        latency=latency,
        protocol="tcp",
        password_protected=password_protected,
        notice=notice,
    )


def _query_tshock_sync(
    host: str,
    port: int,
    resolved_ip: str,
    timeout: float,
) -> TerrariaStatusResponse:
    """通过 TShock REST API (/v2/server/status) 查询完整服务器状态。"""
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.sock = socket.create_connection((resolved_ip, port), timeout=timeout)
        start = perf_counter()
        conn.request("GET", "/v2/server/status?players=true", headers={"Accept": "application/json"})
        resp = conn.getresponse()
        body = resp.read(MAX_HTTP_RESPONSE_SIZE + 1)
        latency = (perf_counter() - start) * 1000
    finally:
        conn.close()

    if resp.status != 200 or len(body) > MAX_HTTP_RESPONSE_SIZE:
        raise OSError(f"TShock REST returned HTTP {resp.status}")

    raw = json.loads(body)
    if not isinstance(raw, dict) or str(raw.get("status", "")) != "200":
        raise OSError("Unexpected TShock REST payload")

    raw_players = raw.get("players")
    if isinstance(raw_players, str):
        players = [p.strip() for p in raw_players.split(",") if p.strip()]
    elif isinstance(raw_players, list):
        players = [str(p) for p in raw_players if p]
    else:
        players = []

    version = str(raw["serverversion"]) if raw.get("serverversion") else None
    if raw.get("tshockversion"):
        tshock_ver = f"TShock {raw['tshockversion']}"
        version = f"{version} ({tshock_ver})" if version else tshock_ver

    return TerrariaStatusResponse(
        server_name=str(raw.get("name") or "TShock Server"),
        latency=latency,
        protocol="tshock",
        world_name=str(raw["world"]) if raw.get("world") else None,
        version=version,
        players_online=int(raw["playercount"]) if "playercount" in raw else None,
        players_max=int(raw["maxplayers"]) if "maxplayers" in raw else None,
        players=players,
        password_protected=(
            bool(raw["serverpassword"]) if "serverpassword" in raw else None
        ),
    )


async def query_terraria(
    ip: str,
    *,
    resolve_dns_ipv6: bool | None = None,
) -> TerrariaStatusResponse:
    """查询泰拉瑞亚 / tModLoader / TShock 服务器状态（全部经阿里云 DoH 解析）。"""
    raw_host, raw_port = split_host_port(ip)
    port = raw_port or TERRARIA_DEFAULT_PORT
    resolved_ip = (
        await resolve_host(raw_host, resolve_dns_ipv6=resolve_dns_ipv6)
        if config.resolve_dns
        else None
    ) or raw_host

    if port == TSHOCK_REST_DEFAULT_PORT:
        try:
            return await asyncio.to_thread(
                _query_tshock_sync,
                raw_host,
                port,
                resolved_ip,
                HTTP_TIMEOUT,
            )
        except Exception as e:
            logger.debug(f"TShock REST probe failed for {ip}: {e.__class__.__name__}: {e}")

    a2s_task = asyncio.create_task(
        asyncio.to_thread(_query_a2s_sync, resolved_ip, port, A2S_TIMEOUT),
    )
    tcp_task = asyncio.create_task(
        asyncio.to_thread(_query_tcp_sync, resolved_ip, port, TCP_TIMEOUT),
    )

    try:
        a2s_res = await a2s_task
        tcp_task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        tcp_task.cancel()
        return a2s_res
    except Exception as a2s_err:
        logger.debug(f"A2S probe failed for {ip}: {a2s_err.__class__.__name__}: {a2s_err}")
        try:
            return await tcp_task
        except Exception as tcp_err:
            logger.debug(f"Terraria TCP probe failed for {ip}: {tcp_err.__class__.__name__}: {tcp_err}")
            if port != TSHOCK_REST_DEFAULT_PORT:
                try:
                    return await asyncio.to_thread(
                        _query_tshock_sync,
                        raw_host,
                        port,
                        resolved_ip,
                        HTTP_TIMEOUT,
                    )
                except Exception as tshock_err:
                    logger.debug(
                        f"TShock REST fallback failed for {ip}: "
                        f"{tshock_err.__class__.__name__}: {tshock_err}",
                    )
            raise ExceptionGroup(
                "All Terraria probes failed",
                [a2s_err, tcp_err],
            ) from None
