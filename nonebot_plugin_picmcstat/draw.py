import asyncio
import base64
import errno
import socket
from collections.abc import Sequence
from functools import partial
from io import BytesIO
from time import monotonic
from typing import TYPE_CHECKING, Any, Optional, TypeAlias, Union, cast

from mcstatus import BedrockServer, JavaServer
from mcstatus.motd import Motd
from mcstatus.responses import BedrockStatusResponse, JavaStatusResponse
from mcstatus.server import BedrockTransport
from nonebot import get_driver
from nonebot.log import logger
from PIL.Image import Resampling
from pil_utils import BuildImage, Text2Image

from .config import config
from .const import CODE_COLOR, GAME_MODE_MAP, STROKE_COLOR, ServerType, ServerTypeRaw
from .nethernet import query_nethernet_http
from .res import DEFAULT_ICON_RES, DIRT_RES, GRASS_RES
from .terraria import (
    TERRARIA_DEFAULT_PORT,
    TSHOCK_REST_DEFAULT_PORT,
    TerrariaStatusResponse,
    query_terraria,
)
from .util import (
    BBCodeTransformer,
    chunks,
    format_mod_list,
    get_latency_color,
    resolve_ip,
    split_host_port,
    split_motd_lines,
    trim_motd,
)

if TYPE_CHECKING:
    from pil_utils.typing import ColorType

MARGIN = 32
MIN_WIDTH = 512
TITLE_FONT_SIZE = 8 * 5
EXTRA_FONT_SIZE = 8 * 4
EXTRA_STROKE_WIDTH = 2
STROKE_RATIO = 0.0625
SPACING = 12
LIST_GAP = 12

JE_HEADER = "[MCJE服务器信息]"
BE_HEADER = "[MCBE服务器信息]"
TR_HEADER = "[泰拉瑞亚服务器信息]"
AUTO_HEADER = "[MC服务器信息]"
SUCCESS_TITLE = "请求成功"
DEFAULT_ERR_TITLE = "出错了！"

ImageType: TypeAlias = Union[BuildImage, Text2Image, "ImageGrid"]


def ex_default_style(text: str, color_code: str = "", **kwargs) -> Text2Image:
    default_kwargs = {
        "font_size": EXTRA_FONT_SIZE,
        "fill": CODE_COLOR[color_code or "f"],
        "font_families": config.font,
        "stroke_ratio": STROKE_RATIO,
        "stroke_fill": STROKE_COLOR[color_code or "f"],
        # "spacing": EXTRA_SPACING,
    }
    default_kwargs.update(kwargs)
    return Text2Image.from_bbcode_text(text, **default_kwargs)


def calc_offset(*pos: tuple[float, float]) -> tuple[float, float]:
    return (sum(x[0] for x in pos), sum(x[1] for x in pos))


def draw_image_type_on(bg: BuildImage, it: ImageType, pos: tuple[float, float]):
    if isinstance(it, ImageGrid):
        it.draw_on(bg, pos)
    elif isinstance(it, Text2Image):
        it.draw_on_image(bg.image, pos)
    else:
        bg.paste(
            it,
            tuple(round(x) for x in pos),  # type: ignore
            alpha=True,
        )


def width(obj: ImageType) -> float:
    if isinstance(obj, Text2Image):
        return obj.longest_line
    return obj.width


class ImageLine:
    def __init__(
        self,
        left: ImageType | str,
        right: ImageType | str | None = None,
        gap: int = LIST_GAP,
    ):
        self.left = ex_default_style(left) if isinstance(left, str) else left
        self.right = (
            (ex_default_style(right) if isinstance(right, str) else right)
            if right
            else None
        )
        self.gap = gap

    @property
    def width(self) -> float:
        rw = width(self.right) if self.right else 0
        return width(self.left) + self.gap + rw

    @property
    def height(self) -> float:
        return max(self.left.height, (self.right.height if self.right else 0))

    @property
    def size(self) -> tuple[float, float]:
        return self.width, self.height


class ImageGrid(list[ImageLine]):
    def __init__(
        self,
        *lines: ImageLine,
        spacing: int = SPACING,
        gap: int | None = None,
        align_items: bool = True,
    ):
        if gap is not None:
            lines = tuple(ImageLine(x.left, x.right, gap=gap) for x in lines)
        super().__init__(lines)
        self.spacing = spacing
        self.align_items = align_items

    @classmethod
    def from_list(cls, li: Sequence[ImageType | str], **kwargs) -> "ImageGrid":
        return cls(
            *(ImageLine(*cast("tuple[Any, Any]", x)) for x in chunks(li, 2)),
            **kwargs,
        )

    @property
    def width(self) -> float:
        return max(x.width for x in self)

    @property
    def height(self) -> float:
        return sum(x.height for x in self) + self.spacing * (len(self) - 1)

    @property
    def size(self) -> tuple[float, float]:
        return self.width, self.height

    def append_line(self, *args, **kwargs):
        self.append(ImageLine(*args, **kwargs))

    def draw_on(self, bg: BuildImage, offset_pos: tuple[float, float]) -> None:
        max_lw = max(width(x.left) for x in self) if self.align_items else None
        y_offset = 0
        for line in self:
            line_height = line.height
            draw_image_type_on(
                bg,
                line.left,
                calc_offset(
                    offset_pos,
                    (0, y_offset),
                    # (0, (line_height - line.left.height)),
                ),
            )
            if line.right:
                draw_image_type_on(
                    bg,
                    line.right,
                    calc_offset(
                        offset_pos,
                        ((max_lw or width(line.left)) + line.gap, y_offset),
                        # (0, (line_height - line.right.height)),
                    ),
                )
            y_offset += line_height + self.spacing

    def to_image(
        self,
        background: Optional["ColorType"] = None,
        padding: int = 2,
    ) -> BuildImage:
        size = calc_offset(self.size, (padding * 2, padding * 2))
        bg = BuildImage.new(
            "RGBA",
            tuple(round(x) for x in size),  # type: ignore
            background or (0, 0, 0, 0),
        )
        self.draw_on(bg, (padding, padding))
        return bg


def get_header_by_svr_type(svr_type: ServerType) -> str:
    if svr_type == "je":
        return JE_HEADER
    if svr_type == "be":
        return BE_HEADER
    if svr_type in {"tr", "tmod"}:
        return TR_HEADER
    return AUTO_HEADER


def draw_bg(width: int, height: int) -> BuildImage:
    size = DIRT_RES.width
    bg = BuildImage.new("RGBA", (width, height))

    for hi in range(0, height, size):
        for wi in range(0, width, size):
            bg.paste(DIRT_RES if hi else GRASS_RES, (wi, hi))

    return bg


def build_img(
    header1: str,
    header2: str,
    icon: BuildImage | None = None,
    extra: ImageType | str | None = None,
) -> BytesIO:
    if not icon:
        icon = DEFAULT_ICON_RES
    if isinstance(extra, str):
        extra = ex_default_style(extra)

    header_text_color = CODE_COLOR["f"]
    header_stroke_color = STROKE_COLOR["f"]

    header_height = 128
    half_header_height = int(header_height / 2)

    bg_width = width(extra) + MARGIN * 2 if extra else MIN_WIDTH
    bg_height = header_height + MARGIN * 2
    bg_width = max(bg_width, MIN_WIDTH)
    if extra:
        bg_height += extra.height + int(MARGIN / 2)
    bg = draw_bg(round(bg_width), round(bg_height))

    if icon.size != (header_height, header_height):
        icon = icon.resize_height(
            header_height,
            inside=False,
            resample=Resampling.NEAREST,
        )
    bg.paste(icon, (MARGIN, MARGIN), alpha=True)

    bg.draw_text(
        (
            header_height + MARGIN + MARGIN / 2,
            MARGIN - 4,
            bg_width - MARGIN,
            half_header_height + MARGIN + 4,
        ),
        header1,
        halign="left",
        fill=header_text_color,
        max_fontsize=TITLE_FONT_SIZE,
        font_families=config.font,
        stroke_ratio=STROKE_RATIO,
        stroke_fill=header_stroke_color,
    )
    bg.draw_text(
        (
            header_height + MARGIN + MARGIN / 2,
            half_header_height + MARGIN - 4,
            bg_width - MARGIN,
            header_height + MARGIN + 4,
        ),
        header2,
        halign="left",
        fill=header_text_color,
        max_fontsize=TITLE_FONT_SIZE,
        font_families=config.font,
        stroke_ratio=STROKE_RATIO,
        stroke_fill=header_stroke_color,
    )

    if extra:
        draw_image_type_on(
            bg,
            extra,
            (MARGIN, int(header_height + MARGIN + MARGIN / 2)),
        )

    return bg.convert("RGB").save("jpeg")


def draw_help(svr_type: ServerType) -> BytesIO:
    cmd_prefix_li = list(get_driver().config.command_start)
    prefix = cmd_prefix_li[0] if cmd_prefix_li else ""

    extra_txt = [
        f"查询Java版服务器: {prefix}motdje <服务器IP>",
        f"查询基岩版服务器: {prefix}motdpe <服务器IP>",
        f"查询泰拉瑞亚服务器: {prefix}motdtr <服务器IP>",
    ]
    if config.enable_auto_detect:
        extra_txt.append(f"自动检测服务器类型: {prefix}motd <服务器IP>")
    extra = ImageGrid()
    for x in extra_txt:
        extra.append_line(x)
    return build_img(get_header_by_svr_type(svr_type), "使用帮助", extra=extra)


def draw_java(res: JavaStatusResponse, addr: str) -> BytesIO:
    transformer = BBCodeTransformer(bedrock=res.motd.bedrock)
    # there're no line spacing in Text2Image since pil-utils 0.2.0
    # so we split lines there then manually add the space
    motd = [
        transformer.transform(x)
        for x in split_motd_lines(trim_motd(res.motd.parsed), bedrock=res.motd.bedrock)
    ]
    online_percent = (
        f"{res.players.online / res.players.max * 100:.2f}"
        if res.players.max
        else "?.??"
    )

    mod_svr_type: str | None = None
    mod_list: list[str] | None = None
    if mod_info := res.raw.get("modinfo"):
        if isinstance(mod_info, dict) and isinstance(
            tmp := mod_info.get("type"),
            str,
        ):
            mod_svr_type = tmp
    if res.forge_data and res.forge_data.mods:
        mod_list = format_mod_list(res.forge_data.mods)
    elif mod_info and (tmp := (mod_info.get("mods") or mod_info.get("modList"))):
        mod_list = format_mod_list(tmp)

    l_style = partial(ex_default_style, color_code="7")
    grid = ImageGrid(align_items=False)
    for line in motd:
        grid.append_line(line)
    if config.show_addr:
        grid.append_line(l_style("测试地址: "), addr)
    grid.append_line(l_style("服务端名: "), res.version.name)
    if mod_svr_type:
        grid.append_line(l_style("Mod 端类型: "), mod_svr_type)
    grid.append_line(l_style("协议版本: "), str(res.version.protocol))
    grid.append_line(
        l_style("当前人数: "),
        f"{res.players.online}/{res.players.max} ({online_percent}%)",
    )
    if mod_list:
        grid.append_line(l_style("Mod 总数: "), str(len(mod_list)))
    grid.append_line(
        l_style("聊天签名: "),
        "必需" if res.enforces_secure_chat else "无需",
    )
    if config.show_delay:
        grid.append_line(
            l_style("测试延迟: "),
            ex_default_style(f"{res.latency:.2f}ms", get_latency_color(res.latency)),
        )
    if mod_list and config.show_mods:
        grid.append_line(
            l_style("Mod 列表: "),
            ImageGrid.from_list(mod_list),
        )
    if res.players.sample:
        grid.append_line(
            l_style("玩家列表: "),
            ImageGrid.from_list(
                [
                    transformer.transform(Motd.parse(x.name).parsed)
                    for x in res.players.sample
                ],
            ),
        )

    icon = (
        BuildImage.open(BytesIO(base64.b64decode(res.icon.split(",")[-1])))
        if res.icon
        else None
    )
    return build_img(JE_HEADER, SUCCESS_TITLE, icon=icon, extra=grid)


def draw_bedrock(res: BedrockStatusResponse, addr: str) -> BytesIO:
    transformer = BBCodeTransformer(bedrock=res.motd.bedrock)
    motd = (
        transformer.transform(x)
        for x in split_motd_lines(trim_motd(res.motd.parsed), bedrock=res.motd.bedrock)
    )
    online_percent = (
        f"{int(res.players.online) / int(res.players.max) * 100:.2f}"
        if res.players.max
        else "?.??"
    )

    l_style = partial(ex_default_style, color_code="7")
    grid = ImageGrid(align_items=False)
    for line in motd:
        grid.append_line(line)
    if config.show_addr:
        grid.append_line(l_style("测试地址: "), addr)
    grid.append_line(l_style("协议版本: "), str(res.version.protocol))
    grid.append_line(l_style("游戏版本: "), res.version.name)
    grid.append_line(
        l_style("当前人数: "),
        f"{res.players.online}/{res.players.max} ({online_percent}%)",
    )
    if res.map_name:
        grid.append_line(l_style("存档名称: "), res.map_name)
    if res.gamemode:
        grid.append_line(
            l_style("游戏模式: "),
            GAME_MODE_MAP.get(res.gamemode, res.gamemode),
        )
    if config.show_delay:
        grid.append_line(
            l_style("测试延迟: "),
            ex_default_style(f"{res.latency:.2f}ms", get_latency_color(res.latency)),
        )

    return build_img(BE_HEADER, SUCCESS_TITLE, extra=grid)


def draw_terraria(res: TerrariaStatusResponse, addr: str) -> BytesIO:
    """绘制泰拉瑞亚 / tModLoader / TShock 服务器状态图片。"""
    l_style = partial(ex_default_style, color_code="7")
    grid = ImageGrid(align_items=False)
    grid.append_line(ex_default_style(res.server_name))
    if config.show_addr:
        grid.append_line(l_style("测试地址: "), addr)

    if res.protocol == "tcp":
        status_text = (
            "在线 (需要密码)"
            if res.password_protected is True
            else "在线 (无需密码)"
            if res.password_protected is False
            else "在线 (TCP响应)"
        )
        grid.append_line(l_style("服务状态: "), ex_default_style(status_text, "a"))
        if res.notice:
            grid.append_line(
                l_style("服务提示: "),
                ex_default_style(res.notice).wrap((MIN_WIDTH * 1.5) - MARGIN * 2),
            )
    else:
        if res.world_name:
            grid.append_line(l_style("世界名称: "), res.world_name)
        if res.version:
            grid.append_line(l_style("游戏版本: "), res.version)
        if res.players_online is not None and res.players_max is not None:
            online_percent = (
                f"{res.players_online / res.players_max * 100:.2f}"
                if res.players_max
                else "?.??"
            )
            grid.append_line(
                l_style("当前人数: "),
                f"{res.players_online}/{res.players_max} ({online_percent}%)",
            )
        if res.password_protected is not None:
            grid.append_line(
                l_style("密码保护: "),
                "需要" if res.password_protected else "无需",
            )

    if config.show_delay:
        grid.append_line(
            l_style("测试延迟: "),
            ex_default_style(f"{res.latency:.2f}ms", get_latency_color(res.latency)),
        )
    if res.players:
        grid.append_line(
            l_style("玩家列表: "),
            ImageGrid.from_list([ex_default_style(x) for x in res.players]),
        )

    return build_img(TR_HEADER, SUCCESS_TITLE, extra=grid)


def _flatten_exceptions(e: BaseException) -> list[BaseException]:
    if isinstance(e, BaseExceptionGroup):
        return [sub for child in e.exceptions for sub in _flatten_exceptions(child)]
    return [e]


def parse_error(e: BaseException) -> tuple[str, str]:
    if isinstance(e, BaseExceptionGroup):
        subs = _flatten_exceptions(e)
        if subs and all(isinstance(sub, TimeoutError) for sub in subs):
            return "请求超时", ""
        details = list(dict.fromkeys(join_strings(*parse_error(sub)) for sub in subs))
        return DEFAULT_ERR_TITLE, "; ".join(details)
    if isinstance(e, TimeoutError):
        return "请求超时", ""
    if isinstance(e, socket.gaierror):
        return "域名解析失败", str(e)
    return DEFAULT_ERR_TITLE, f"{e.__class__.__name__}: {e}"


def join_strings(*s: str, sp: str = "：") -> str:
    return sp.join(x for x in s if x)


def draw_error(
    svr_type: ServerType,
    *e: Exception | tuple[str, Exception],
    title: str | None = None,
) -> BytesIO:
    if len(e) == 1 and (not title):
        title, extra = (
            (x[0], join_strings(*parse_error(x[1])))
            if isinstance((x := e[0]), tuple)
            else parse_error(x)
        )
        extras = [extra] if extra else None
    else:
        extras = [
            (
                join_strings(x[0], *parse_error(x[1]))
                if isinstance(x, tuple)
                else join_strings(*parse_error(x))
            )
            for x in e
        ]
    if not title:
        title = DEFAULT_ERR_TITLE
    if extras:
        lines = [
            ImageLine(ex_default_style(x).wrap((MIN_WIDTH * 1.5) - MARGIN * 2))
            for x in extras
        ]
        extra_img = ImageGrid(*lines)
    else:
        extra_img = None
    return build_img(get_header_by_svr_type(svr_type), title, extra=extra_img)


def draw_resp(
    resp: JavaStatusResponse | BedrockStatusResponse | TerrariaStatusResponse,
    addr: str,
) -> BytesIO:
    if isinstance(resp, JavaStatusResponse):
        return draw_java(resp, addr)
    if isinstance(resp, TerrariaStatusResponse):
        return draw_terraria(resp, addr)
    return draw_bedrock(resp, addr)


def is_ipv6_unreachable_error(e: BaseException) -> bool:
    """Check if exception is due to IPv6 network being unreachable."""
    if isinstance(e, BaseExceptionGroup):
        return any(is_ipv6_unreachable_error(sub) for sub in e.exceptions)
    if isinstance(e, OSError) and e.errno in (
        errno.ENETUNREACH,
        errno.EHOSTUNREACH,
        errno.EADDRNOTAVAIL,
    ):
        return True
    if e.__cause__:
        return is_ipv6_unreachable_error(e.__cause__)
    return False


StatusResponse: TypeAlias = (
    JavaStatusResponse | BedrockStatusResponse | TerrariaStatusResponse
)


def is_timeout_error(e: BaseException) -> bool:
    """递归判断异常（含 ExceptionGroup 与 __cause__）是否包含超时错误。"""
    if isinstance(e, TimeoutError):
        return True
    if isinstance(e, BaseExceptionGroup):
        return any(is_timeout_error(sub) for sub in e.exceptions)
    if e.__cause__:
        return is_timeout_error(e.__cause__)
    return False


def _consume_task_exception(task: asyncio.Task[Any]) -> None:
    """消费已取消或被放弃任务的异常，避免事件循环打印未检索异常警告。"""
    if not task.cancelled():
        task.exception()


def _cancel_remaining_tasks(tasks: Sequence[tuple[str, asyncio.Task[Any]]]) -> None:
    for _, task in tasks:
        if not task.done():
            task.add_done_callback(_consume_task_exception)
            task.cancel()
        else:
            _consume_task_exception(task)


async def _query_java(
    ip: str,
    *,
    resolve_dns_ipv6: bool | None = None,
    tries: int = 3,
) -> JavaStatusResponse:
    """查询 Java 版服务器状态。"""
    host, port = await resolve_ip(ip, True, resolve_dns_ipv6=resolve_dns_ipv6)
    svr = JavaServer(host, port)
    kw = {"version": config.java_protocol_version}
    resp = await svr.async_status(tries=tries, **kw)
    if config.query_twice:
        try:
            resp = await svr.async_status(tries=1, **kw)
        except Exception:
            pass
    return resp


async def _query_bedrock(
    ip: str,
    *,
    resolve_dns_ipv6: bool | None = None,
    tries: int = 3,
) -> BedrockStatusResponse:
    """查询基岩版服务器状态，兼容 RakNet、NetherNet 以及 HTTPS/重定向反代。"""
    raw_host, raw_port = split_host_port(ip)
    effective_port = raw_port or BedrockServer.DEFAULT_PORT

    async def _query_standard() -> BedrockStatusResponse:
        host, port = await resolve_ip(ip, False, resolve_dns_ipv6=resolve_dns_ipv6)
        svr = BedrockServer(host, port, transport=BedrockTransport.RAKNET)
        resp = await svr.async_status(tries=tries)
        if config.query_twice:
            try:
                resp = await svr.async_status(tries=1)
            except Exception:
                pass
        return resp

    async def _query_nethernet(*, prefer_https: bool) -> BedrockStatusResponse:
        return await query_nethernet_http(
            raw_host,
            effective_port,
            prefer_https=prefer_https,
            resolve_dns_ipv6=resolve_dns_ipv6,
            measure_twice=config.query_twice,
        )

    if effective_port == 443:
        try:
            return await _query_nethernet(prefer_https=True)
        except Exception as https_err:
            if (
                is_ipv6_unreachable_error(https_err)
                or is_timeout_error(https_err)
                or "Server returned HTTP" in str(https_err)
            ):
                raise
            logger.debug(
                f"HTTPS NetherNet query failed for {ip}: "
                f"{https_err.__class__.__name__}: {https_err}",
            )
            try:
                return await _query_standard()
            except Exception as std_err:
                logger.debug(
                    f"Standard Bedrock fallback failed for {ip}: "
                    f"{std_err.__class__.__name__}: {std_err}",
                )
                raise https_err from None

    try:
        return await _query_standard()
    except Exception as std_err:
        if is_ipv6_unreachable_error(std_err):
            raise
        logger.debug(
            f"Standard Bedrock query failed for {ip}, trying HTTP/HTTPS NetherNet: "
            f"{std_err.__class__.__name__}: {std_err}",
        )
        try:
            return await _query_nethernet(prefer_https=False)
        except Exception as fallback_err:
            logger.debug(
                f"HTTP/HTTPS NetherNet fallback failed for {ip}: "
                f"{fallback_err.__class__.__name__}: {fallback_err}",
            )
            raise std_err from None


async def _query_by_type(
    ip: str,
    svr_type: ServerTypeRaw,
    *,
    resolve_dns_ipv6: bool | None = None,
    tries: int = 3,
) -> StatusResponse:
    if svr_type == "je":
        return await _query_java(ip, resolve_dns_ipv6=resolve_dns_ipv6, tries=tries)
    if svr_type in {"tr", "tmod"}:
        return await query_terraria(ip, resolve_dns_ipv6=resolve_dns_ipv6)
    return await _query_bedrock(ip, resolve_dns_ipv6=resolve_dns_ipv6, tries=tries)


async def _can_fallback_ipv4(ip: str, svr_type: ServerTypeRaw) -> bool:
    """检查当前解析是否实际命中 IPv6 且存在可回退的 IPv4 地址（命中缓存零额外请求）。"""
    if not config.resolve_dns:
        return False
    raw_host, _ = split_host_port(ip)
    if ":" in raw_host:
        return False
    v6_host, _ = await resolve_ip(ip, srv=(svr_type == "je"), resolve_dns_ipv6=True)
    if ":" not in v6_host:
        return False
    v4_host, _ = await resolve_ip(ip, srv=(svr_type == "je"), resolve_dns_ipv6=False)
    return v4_host != v6_host and ":" not in v4_host


async def _query_with_fallback(
    ip: str,
    svr_type: ServerTypeRaw,
    *,
    tries: int = 3,
) -> StatusResponse:
    if not config.resolve_dns_ipv6:
        return await _query_by_type(ip, svr_type, resolve_dns_ipv6=False, tries=tries)

    try:
        return await _query_by_type(ip, svr_type, resolve_dns_ipv6=True, tries=tries)
    except Exception as e:
        should_fallback = (
            is_ipv6_unreachable_error(e) or is_timeout_error(e)
        ) and await _can_fallback_ipv4(ip, svr_type)
        if should_fallback:
            logger.debug(
                f"IPv6 connection failed with {e.__class__.__name__}, "
                "falling back to IPv4",
            )
            return await _query_by_type(ip, svr_type, resolve_dns_ipv6=False, tries=tries)
        raise


BEDROCK_PREFERRED_PORTS = frozenset({19132, 19133, 443})
TERRARIA_PREFERRED_PORTS = frozenset({TERRARIA_DEFAULT_PORT, TSHOCK_REST_DEFAULT_PORT})
AUTO_PRIORITY_GRACE_SECONDS = 0.4


def _get_auto_order(ip: str) -> list[tuple[str, ServerTypeRaw]]:
    """根据显式端口决定自动探测优先级（443/19132/19133 优先 BE，7777/7878 优先 TR）。"""
    _, raw_port = split_host_port(ip)
    if raw_port in TERRARIA_PREFERRED_PORTS:
        return [("TR", "tr"), ("JE", "je"), ("BE", "be")]
    extra_tr: list[tuple[str, ServerTypeRaw]] = (
        [("TR", "tr")] if config.enable_terraria_auto_detect else []
    )
    if raw_port in BEDROCK_PREFERRED_PORTS:
        return [("BE", "be"), ("JE", "je"), *extra_tr]
    return [("JE", "je"), ("BE", "be"), *extra_tr]


async def _query_auto_concurrent(
    ip: str,
    auto_order: Sequence[tuple[str, ServerTypeRaw]],
    *,
    grace_seconds: float = AUTO_PRIORITY_GRACE_SECONDS,
) -> tuple[StatusResponse | None, list[tuple[str, Exception]]]:
    """并发探测所有候选协议；低优先级先成功时仅等待高优先级短宽限期，兼顾速度与互通服稳定性。"""
    tasks = [
        (label, asyncio.create_task(_query_with_fallback(ip, candidate, tries=1)))
        for label, candidate in auto_order
    ]
    idx_by_task = {task: idx for idx, (_, task) in enumerate(tasks)}
    pending: set[asyncio.Task[StatusResponse]] = set(idx_by_task)
    results: dict[int, StatusResponse] = {}
    errors: dict[int, Exception] = {}
    grace_deadline: float | None = None

    try:
        while pending:
            timeout: float | None = None
            if results:
                best_ok = min(results)
                if not any(idx_by_task[t] < best_ok for t in pending):
                    return results[best_ok], []
                if grace_deadline is None:
                    grace_deadline = monotonic() + grace_seconds
                timeout = grace_deadline - monotonic()
                if timeout <= 0:
                    return results[best_ok], []

            done, pending = await asyncio.wait(
                pending,
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in done:
                idx = idx_by_task[task]
                label = tasks[idx][0]
                exc = task.exception()
                if exc is None:
                    results[idx] = task.result()
                elif isinstance(exc, Exception):
                    logger.debug(f"自动探测{label}服务器状态失败: {exc.__class__.__name__}: {exc}")
                    errors[idx] = exc
    finally:
        _cancel_remaining_tasks([(tasks[idx_by_task[t]][0], t) for t in pending])

    if results:
        return results[min(results)], []
    ordered_errors = [(label, errors[i]) for i, (label, _) in enumerate(tasks) if i in errors]
    return None, ordered_errors


async def draw(ip: str, svr_type: ServerType) -> BytesIO:
    try:
        if not ip:
            return await asyncio.to_thread(draw_help, svr_type)

        if svr_type != "auto":
            resp = await _query_with_fallback(ip, svr_type)
            return await asyncio.to_thread(draw_resp, resp, ip)

        auto_order = _get_auto_order(ip)
        resp, errors = await _query_auto_concurrent(ip, auto_order)
        if resp is not None:
            return await asyncio.to_thread(draw_resp, resp, ip)

        summary = "; ".join(f"{label}: {e.__class__.__name__}: {e}" for label, e in errors)
        logger.warning(f"自动探测服务器状态全部失败 ({ip}): {summary}")
        return await asyncio.to_thread(draw_error, svr_type, *errors, title="所有尝试皆出错")

    except Exception as e:
        logger.exception("获取服务器状态/画服务器状态图出错")
        try:
            return await asyncio.to_thread(draw_error, svr_type, e)
        except Exception:
            logger.exception("画异常状态图失败")
            raise
