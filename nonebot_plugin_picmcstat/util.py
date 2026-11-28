import asyncio
import ipaddress
import random
import re
import string
import urllib.request
from collections.abc import Iterator, Mapping, Sequence
from typing import TYPE_CHECKING, Any, TypeVar, cast

import dns.message
import dns.rcode
import dns.rdatatype as rd
from mcstatus.motd.components import (
    AnyFormatting,
    AnyMinecraftColor,
    BedrockFormatting,
    BedrockMinecraftColor,
    JavaFormatting,
    JavaMinecraftColor,
    ParsedMotdComponent,
    WebColor,
)
from mcstatus.responses import ForgeDataMod
from nonebot import logger

from .config import config
from .const import (
    ENUM_CODE_COLOR,
    ENUM_CODE_COLOR_BEDROCK,
    ENUM_STROKE_COLOR,
    ENUM_STROKE_COLOR_BEDROCK,
    ENUM_STYLE_BBCODE,
    FORMAT_CODE_REGEX,
    OBFUSCATED_PLACEHOLDER_REGEX,
    STROKE_COLOR,
)

if TYPE_CHECKING:
    from dns.rdtypes.IN.SRV import SRV as SRVRecordAnswer  # noqa: N811

RANDOM_CHAR_TEMPLATE = f"{string.ascii_letters}{string.digits}!§$%&?#"
WHITESPACE_EXCLUDE_NEWLINE = string.whitespace.replace("\n", "")
ALIDNS_DOH_ENDPOINTS = (
    "https://223.5.5.5/dns-query",
    "https://223.6.6.6/dns-query",
)
DOH_HEADERS = {
    "Content-Type": "application/dns-message",
    "Accept": "application/dns-message",
}
DOH_TIMEOUT = 5.0
MAX_CNAME_DEPTH = 5

T = TypeVar("T")


def get_latency_color(delay: float) -> str:
    if delay <= 50:
        return "a"
    if delay <= 100:
        return "e"
    if delay <= 200:
        return "6"
    return "c"


def random_char(length: int) -> str:
    return "".join(random.choices(RANDOM_CHAR_TEMPLATE, k=length))


def replace_format_code(txt: str, new_str: str = "") -> str:
    return re.sub(FORMAT_CODE_REGEX, new_str, txt)


def format_mod_list(li: Sequence[ForgeDataMod | Mapping[str, Any] | str]) -> list[str]:
    def mapping_func(it: ForgeDataMod | Mapping[str, Any] | str) -> str | None:
        if isinstance(it, str):
            return it
        if isinstance(it, ForgeDataMod):
            return f"{it.name}-{it.marker}" if it.marker else it.name
        if isinstance(it, Mapping) and (name := (it.get("modid") or it.get("modId"))):
            version = it.get("version") or it.get("modmarker")
            return f"{name}-{version}" if version else name
        return None

    return sorted((x for x in map(mapping_func, li) if x), key=lambda x: x.lower())


def _is_ip_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def split_host_port(addr: str) -> tuple[str, int | None]:
    """拆分主机地址与端口，支持域名、IPv4 与带方括号的 IPv6。"""
    addr = addr.strip()
    if addr.startswith("["):
        end = addr.find("]")
        if end != -1:
            host = addr[1:end]
            rest = addr[end + 1 :]
            if rest.startswith(":"):
                return host, int(rest[1:])
            return host, None

    if addr.count(":") == 1:
        host, port_str = addr.split(":", maxsplit=1)
        return host, int(port_str) if port_str else None

    return addr, None


def _encode_dns_name(host: str) -> str:
    clean = host.rstrip(".")
    return clean.encode("idna").decode("ascii") if clean else host


def _query_doh_sync(host: str, rd_type: rd.RdataType) -> dns.message.Message:
    """通过阿里云 DoH 发送 RFC 8484 二进制 DNS 查询（不使用系统 DNS）。"""
    wire = dns.message.make_query(_encode_dns_name(host), rd_type).to_wire()
    last_err: Exception | None = None
    for endpoint in ALIDNS_DOH_ENDPOINTS:
        req = urllib.request.Request(endpoint, data=wire, headers=DOH_HEADERS)
        try:
            with urllib.request.urlopen(req, timeout=DOH_TIMEOUT) as resp:
                if resp.status != 200:
                    raise OSError(f"DoH server returned HTTP {resp.status}")
                return dns.message.from_wire(resp.read())
        except Exception as e:
            last_err = e
            logger.debug(f"AliDNS DoH endpoint {endpoint} failed: {e.__class__.__name__}: {e}")
    assert last_err is not None
    raise last_err


async def query_doh(host: str, rd_type: rd.RdataType) -> dns.message.Message:
    return await asyncio.to_thread(_query_doh_sync, host, rd_type)


async def resolve_host(
    host: str,
    data_types: list[rd.RdataType] | None = None,
    *,
    resolve_dns_ipv6: bool | None = None,
    _depth: int = 0,
) -> str | None:
    clean_host = host.rstrip(".")
    if _is_ip_address(clean_host):
        return clean_host
    if _depth > MAX_CNAME_DEPTH:
        return None
    if resolve_dns_ipv6 is None:
        resolve_dns_ipv6 = config.resolve_dns_ipv6
    if data_types is None:
        data_types = [rd.AAAA, rd.A] if resolve_dns_ipv6 else [rd.A]

    for rd_type in data_types:
        try:
            resp = await query_doh(clean_host, rd_type)
            if resp.rcode() != dns.rcode.NOERROR or not resp.answer:
                continue
        except Exception as e:
            logger.debug(
                f"Failed to resolve {rd_type.name} record for {clean_host} via AliDNS DoH: "
                f"{e.__class__.__name__}: {e}",
            )
            continue

        cname_target: str | None = None
        for rrset in resp.answer:
            if rrset.rdtype == rd_type and len(rrset) > 0:
                addr = rrset[0].to_text().rstrip(".")
                logger.debug(f"Resolved {rd_type.name} record for {clean_host} via AliDNS DoH: {addr}")
                if rd_type is rd.CNAME:
                    return await resolve_host(
                        addr,
                        resolve_dns_ipv6=resolve_dns_ipv6,
                        _depth=_depth + 1,
                    )
                return addr
            if rrset.rdtype == rd.CNAME and len(rrset) > 0:
                cname_target = rrset[0].to_text().rstrip(".")

        if cname_target:
            resolved = await resolve_host(
                cname_target,
                [rd_type],
                resolve_dns_ipv6=resolve_dns_ipv6,
                _depth=_depth + 1,
            )
            if resolved:
                return resolved
    return None


async def resolve_srv(host: str) -> tuple[str, int]:
    srv_host = "_minecraft._tcp." + host.rstrip(".")
    resp = await query_doh(srv_host, rd.SRV)
    if resp.rcode() == dns.rcode.NOERROR:
        for rrset in resp.answer:
            if rrset.rdtype == rd.SRV and len(rrset) > 0:
                answer = cast("SRVRecordAnswer", rrset[0])
                return str(answer.target).rstrip("."), int(answer.port)
    raise ValueError(f"No SRV record found for {srv_host}")


async def resolve_ip(
    ip: str,
    srv: bool = False,
    *,
    resolve_dns_ipv6: bool | None = None,
) -> tuple[str, int | None]:
    host, port = split_host_port(ip)

    if (not port) and srv:
        try:
            host, port = await resolve_srv(host)
        except Exception as e:
            logger.debug(
                f"Failed to resolve SRV record for {host}: {e.__class__.__name__}: {e}",
            )
        logger.debug(f"Resolved SRV record for {ip}: {host}:{port}")

    return (
        (
            await resolve_host(host, resolve_dns_ipv6=resolve_dns_ipv6)
            if config.resolve_dns
            else None
        )
        or host,
        port,
    )


def chunks(lst: Sequence[T], n: int) -> Iterator[Sequence[T]]:
    for i in range(0, len(lst), n):
        yield lst[i : i + n]


# shit code
def trim_motd(motd: list[ParsedMotdComponent]) -> list[ParsedMotdComponent]:
    modified_motd: list[ParsedMotdComponent] = []

    in_content = False
    for comp in motd:
        if not isinstance(comp, str):
            modified_motd.append(comp)
            continue
        if not comp:
            continue

        if not in_content:
            if comp[0] in WHITESPACE_EXCLUDE_NEWLINE:
                comp = comp.lstrip(WHITESPACE_EXCLUDE_NEWLINE)
            if not comp:
                continue

        if not comp[0].isspace():
            in_content = True

        if "\n" not in comp:
            modified_motd.append(comp)
            continue

        # new line
        last, *inner = comp.split("\n")
        last = last.rstrip()
        if not inner:
            modified_motd.append(f"{last}\n")
            in_content = False
            continue

        for i in range(len(modified_motd) - 1, -1, -1):
            it = modified_motd[i]
            if not (isinstance(it, str) and it):
                continue
            if it[-1] in WHITESPACE_EXCLUDE_NEWLINE:
                modified_motd[i] = it = it.rstrip(WHITESPACE_EXCLUDE_NEWLINE)
            if it:
                break

        new = inner[-1].lstrip()
        inner = (x.strip() for x in inner[:-1])
        modified_motd.append("\n".join((last, *inner, new)))
        in_content = bool(new)

    return [x for x in modified_motd if x]


def split_motd_lines(
    motd: Sequence[ParsedMotdComponent],
    *,
    bedrock: bool = False,
) -> list[list[ParsedMotdComponent]]:
    lines: list[list[ParsedMotdComponent]] = []
    reset_token: AnyFormatting = (
        BedrockFormatting.RESET if bedrock else JavaFormatting.RESET
    )

    current_line: list[ParsedMotdComponent] = []
    using_color: AnyMinecraftColor | WebColor | None = None
    using_formats: list[AnyFormatting] = []

    for comp in motd:
        if isinstance(comp, str) and "\n" in comp:
            # not fully tested, lazy to do
            str_lines = comp.split("\n")

            last_line = ""
            if len(str_lines) > 1:
                last_line = str_lines[-1]
                str_lines = str_lines[:-1]

            for line in str_lines:
                if line:
                    current_line.append(line)
                current_line.append(reset_token)
                lines.append(current_line)

                current_line = []
                if using_color:
                    current_line.append(using_color)
                if using_formats:
                    current_line.extend(using_formats)

            if last_line:
                current_line.append(last_line)

            continue

        if isinstance(comp, (JavaMinecraftColor, BedrockMinecraftColor, WebColor)):
            using_color = comp

        elif isinstance(comp, (JavaFormatting, BedrockFormatting)):
            if comp.name == "RESET":
                using_color = None
                using_formats = []
            else:
                using_formats.append(comp)

        current_line.append(comp)

    if current_line:
        lines.append(current_line)

    return lines


class BBCodeTransformer:
    """将 mcstatus 解析后的 MOTD 组件列表转换为 pil-utils BBCode 字符串。"""

    def __init__(self, *, bedrock: bool = False) -> None:
        self.bedrock = bedrock
        self.on_reset: list[str] = []

    def transform(self, motd_components: Sequence[ParsedMotdComponent]) -> str:
        self.on_reset = []
        results = [self._handle_component(comp) for comp in motd_components]
        text = "".join(results) + "".join(reversed(self.on_reset))
        return re.sub(
            OBFUSCATED_PLACEHOLDER_REGEX,
            lambda m: (random_char(len(i)) if (i := m.group("inner")) else ""),
            text,
        )

    def _reset_styles(self) -> str:
        to_return = "".join(reversed(self.on_reset))
        self.on_reset = []
        return to_return

    def _handle_component(self, comp: ParsedMotdComponent) -> str:
        if isinstance(comp, str):
            return comp
        if isinstance(comp, (JavaMinecraftColor, BedrockMinecraftColor)):
            return self._reset_styles() + self._handle_minecraft_color(comp)
        if isinstance(comp, WebColor):
            return self._handle_web_color(comp)
        if isinstance(comp, (JavaFormatting, BedrockFormatting)):
            return self._handle_formatting(comp)
        return ""

    def _handle_minecraft_color(self, element: AnyMinecraftColor, /) -> str:
        is_bedrock = isinstance(element, BedrockMinecraftColor)
        stroke = (
            ENUM_STROKE_COLOR_BEDROCK[element]
            if is_bedrock
            else ENUM_STROKE_COLOR[element]
        )
        color = (
            ENUM_CODE_COLOR_BEDROCK[element]
            if is_bedrock
            else ENUM_CODE_COLOR[element]
        )
        self.on_reset.append("[/color][/stroke]")
        return f"[stroke={stroke}][color={color}]"

    def _handle_web_color(self, element: WebColor, /) -> str:
        self.on_reset.append("[/color][/stroke]")
        return f"[stroke={STROKE_COLOR['f']}][color={element.hex}]"

    def _handle_formatting(self, element: AnyFormatting, /) -> str:
        if element.name == "RESET":
            return self._reset_styles()
        start, end = ENUM_STYLE_BBCODE[element]
        self.on_reset.append(end)
        return start
