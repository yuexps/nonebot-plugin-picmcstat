import asyncio
import http.client
import json
import socket
import ssl
from dataclasses import dataclass
from time import perf_counter
from urllib.parse import urljoin, urlparse

from mcstatus.motd import Motd
from mcstatus.responses import (
    BedrockStatusPlayers,
    BedrockStatusResponse,
    BedrockStatusVersion,
)
from nonebot import logger

from .config import config
from .util import resolve_host

NETHERNET_PATH = "/v1/join"
NETHERNET_TIMEOUT = 3.0
MAX_REDIRECTS = 5
MAX_RESPONSE_SIZE = 64 * 1024
REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
GAMEMODE_MAP = {0: "Survival", 1: "Creative", 2: "Adventure"}
REQUEST_HEADERS = {"User-Agent": "mcstatus", "Accept": "application/json"}


class _ResolvedHTTPConnection(http.client.HTTPConnection):
    """使用预解析 IP 建连，同时保留原始 Host 请求头。"""

    def __init__(
        self,
        host: str,
        port: int,
        resolved_ip: str,
        timeout: float,
    ) -> None:
        super().__init__(host, port, timeout=timeout)
        self._resolved_ip = resolved_ip

    def connect(self) -> None:
        self.sock = socket.create_connection((self._resolved_ip, self.port), self.timeout)


class _ResolvedHTTPSConnection(http.client.HTTPSConnection):
    """使用预解析 IP 建连，同时以原始域名作为 TLS SNI 与 Host 头。"""

    def __init__(
        self,
        host: str,
        port: int,
        resolved_ip: str,
        timeout: float,
    ) -> None:
        super().__init__(
            host,
            port,
            timeout=timeout,
            context=ssl.create_default_context(),
        )
        self._resolved_ip = resolved_ip

    def connect(self) -> None:
        raw_sock = socket.create_connection((self._resolved_ip, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)
        except Exception:
            raw_sock.close()
            raise


@dataclass(frozen=True)
class NetherNetStatusResponse(BedrockStatusResponse):
    """携带最终落地节点信息的基岩版 NetherNet 状态响应。"""

    final_endpoint: str | None = None


def _format_endpoint(host: str, port: int) -> str:
    """格式化最终节点地址（仅保留 host:port，剥离路径与 query）。"""
    host_part = f"[{host}]" if ":" in host else host
    return f"{host_part}:{port}"


def _parse_nethernet_response(
    body: bytes,
    latency: float,
    final_endpoint: str | None = None,
) -> NetherNetStatusResponse:
    """解析 NetherNet /v1/join 返回的 JSON 负载为 NetherNetStatusResponse。"""
    try:
        raw = json.loads(body)
    except ValueError as e:
        raise OSError(f"Invalid NetherNet status payload: {body[:128]!r}") from e

    if not isinstance(raw, dict):
        raise OSError(f"Expected JSON object in NetherNet response, got {type(raw).__name__}")

    def require_int(key: str) -> int:
        val = raw.get(key)
        if isinstance(val, bool) or not isinstance(val, int):
            raise OSError(f"NetherNet field {key!r} must be int, got {val!r}")
        return val

    def require_str(key: str) -> str:
        val = raw.get(key)
        if not isinstance(val, str):
            raise OSError(f"NetherNet field {key!r} must be str, got {val!r}")
        return val

    map_name = require_str("level") if "level" in raw else None
    gamemode: str | None = None
    if "gameType" in raw:
        game_type = raw["gameType"]
        if isinstance(game_type, int) and not isinstance(game_type, bool):
            gamemode = GAMEMODE_MAP.get(game_type)
        elif isinstance(game_type, str):
            gamemode = game_type

    return NetherNetStatusResponse(
        players=BedrockStatusPlayers(
            online=require_int("players"),
            max=require_int("maxPlayers"),
        ),
        version=BedrockStatusVersion(
            name=require_str("version"),
            protocol=require_int("protocol"),
            brand=None,
        ),
        motd=Motd.parse(require_str("name"), bedrock=True),
        latency=latency,
        map_name=map_name,
        gamemode=gamemode,
        final_endpoint=final_endpoint,
    )


def _build_connection(
    scheme: str,
    host: str,
    port: int,
    resolved_ip: str,
    timeout: float,
) -> http.client.HTTPConnection:
    return (
        _ResolvedHTTPSConnection(host, port, resolved_ip, timeout)
        if scheme == "https"
        else _ResolvedHTTPConnection(host, port, resolved_ip, timeout)
    )


def _perform_timed_get(
    conn: http.client.HTTPConnection,
    target_path: str,
) -> tuple[http.client.HTTPResponse, bytes, float]:
    """在已建立的连接上发送 GET 请求并仅统计应用层往返耗时。"""
    start = perf_counter()
    conn.request("GET", target_path, headers=REQUEST_HEADERS)
    resp = conn.getresponse()
    body = resp.read(MAX_RESPONSE_SIZE + 1)
    latency = (perf_counter() - start) * 1000
    return resp, body, latency


def _send_request_sync(
    scheme: str,
    host: str,
    port: int,
    target_path: str,
    resolved_ip: str,
    timeout: float,
    measure_twice: bool = False,
) -> tuple[int, str | None, bytes, float]:
    """同步发送单次 HTTP/HTTPS 请求（计时剥离 TCP/TLS 握手），可选复用连接二次测速。"""
    conn = _build_connection(scheme, host, port, resolved_ip, timeout)
    try:
        conn.connect()
        resp, body, latency = _perform_timed_get(conn, target_path)
        status = resp.status
        location = resp.getheader("Location")

        if measure_twice and status == 200 and len(body) <= MAX_RESPONSE_SIZE:
            try:
                if resp.will_close:
                    conn.close()
                    conn = _build_connection(scheme, host, port, resolved_ip, timeout)
                    conn.connect()
                resp2, body2, latency2 = _perform_timed_get(conn, target_path)
                if resp2.status == 200 and len(body2) <= MAX_RESPONSE_SIZE:
                    return resp2.status, resp2.getheader("Location"), body2, latency2
            except Exception:
                # 二次测速偶发失败时安全回退到第一次成功结果
                pass

        return status, location, body, latency
    finally:
        conn.close()


def _format_url(scheme: str, host: str, port: int, path: str) -> str:
    host_part = f"[{host}]" if ":" in host else host
    return f"{scheme}://{host_part}:{port}{path}"


async def query_nethernet_http(
    host: str,
    port: int,
    *,
    prefer_https: bool = True,
    resolve_dns_ipv6: bool | None = None,
    timeout: float = NETHERNET_TIMEOUT,
    measure_twice: bool = False,
) -> NetherNetStatusResponse:
    """通过 HTTP/HTTPS（支持 301/302 等跳转）查询基岩版 NetherNet 状态。"""
    current_url = _format_url("https" if prefer_https else "http", host, port, NETHERNET_PATH)
    tried_https = prefer_https

    for _ in range(MAX_REDIRECTS + 1):
        parsed = urlparse(current_url)
        scheme = parsed.scheme.lower()
        if scheme not in {"http", "https"} or not parsed.hostname:
            raise OSError(f"Unsupported NetherNet redirect URL: {current_url}")

        target_host = parsed.hostname
        target_port = parsed.port or (443 if scheme == "https" else 80)
        target_path = parsed.path or "/"
        if parsed.query:
            target_path = f"{target_path}?{parsed.query}"

        resolved_ip = (
            await resolve_host(target_host, resolve_dns_ipv6=resolve_dns_ipv6)
            if config.resolve_dns
            else None
        ) or target_host

        status, location, body, latency = await asyncio.to_thread(
            _send_request_sync,
            scheme,
            target_host,
            target_port,
            target_path,
            resolved_ip,
            timeout,
            measure_twice,
        )

        if status in REDIRECT_STATUS_CODES and location:
            current_url = urljoin(current_url, location)
            logger.debug(f"NetherNet redirect {status} -> {current_url}")
            if urlparse(current_url).scheme.lower() == "https":
                tried_https = True
            continue

        if status == 400 and scheme == "http" and not tried_https:
            current_url = _format_url("https", target_host, target_port, target_path)
            tried_https = True
            continue

        if status != 200:
            raise OSError(f"Server returned HTTP {status}")
        if len(body) > MAX_RESPONSE_SIZE:
            raise OSError(f"NetherNet response exceeded {MAX_RESPONSE_SIZE} bytes")

        return _parse_nethernet_response(
            body,
            latency,
            final_endpoint=_format_endpoint(target_host, target_port),
        )

    raise OSError(f"Too many NetherNet redirects (>{MAX_REDIRECTS})")
