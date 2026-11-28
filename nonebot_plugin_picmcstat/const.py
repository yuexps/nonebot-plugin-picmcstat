import re
from typing import Literal, TypeAlias

from mcstatus.motd.components import (
    AnyFormatting,
    BedrockFormatting,
    BedrockMinecraftColor,
    JavaFormatting,
    JavaMinecraftColor,
)

ServerTypeRaw: TypeAlias = Literal["je", "be", "tr", "tmod"]
ServerType: TypeAlias = Literal[ServerTypeRaw, "auto"]

CODE_COLOR = {
    "0": "#000000",
    "1": "#0000AA",
    "2": "#00AA00",
    "3": "#00AAAA",
    "4": "#AA0000",
    "5": "#AA00AA",
    "6": "#FFAA00",
    "7": "#AAAAAA",
    "8": "#555555",
    "9": "#5555FF",
    "a": "#55FF55",
    "b": "#55FFFF",
    "c": "#FF5555",
    "d": "#FF55FF",
    "e": "#FFFF55",
    "f": "#FFFFFF",
}
STROKE_COLOR = {
    "0": "#000000",
    "1": "#00002A",
    "2": "#002A00",
    "3": "#002A2A",
    "4": "#2A0000",
    "5": "#2A002A",
    "6": "#2A2A00",
    "7": "#2A2A2A",
    "8": "#151515",
    "9": "#15153F",
    "a": "#153F15",
    "b": "#153F3F",
    "c": "#3F1515",
    "d": "#3F153F",
    "e": "#3F3F15",
    "f": "#3F3F3F",
}
CODE_COLOR_BEDROCK = {
    **CODE_COLOR,
    "7": "#C6C6C6",
    "g": "#DDD605",
    "h": "#E3D4D1",
    "i": "#CECACA",
    "j": "#443A3B",
    "m": "#971607",
    "n": "#B4684D",
    "p": "#DEB12D",
    "q": "#119F36",
    "s": "#2CBAA8",
    "t": "#21497B",
    "u": "#9A5CC6",
    "v": "#EB7214",
}
STROKE_COLOR_BEDROCK = {
    **STROKE_COLOR,
    "7": "#313131",
    "g": "#373501",
    "h": "#383534",
    "i": "#333232",
    "j": "#110E0E",
    "m": "#250501",
    "n": "#2D1A13",
    "p": "#372C0B",
    "q": "#04280D",
    "s": "#0B2E2A",
    "t": "#08121E",
    "u": "#261731",
    "v": "#3B1D05",
}
STYLE_BBCODE = {
    "l": ["[b]", "[/b]"],
    "m": ["[del]", "[/del]"],
    "n": ["[u]", "[/u]"],
    "o": ["[i]", "[/i]"],
    "k": ["[obfuscated]", "[/obfuscated]"],  # placeholder
}
OBFUSCATED_PLACEHOLDER_REGEX = re.compile(
    r"\[obfuscated\](?P<inner>.*?)\[/obfuscated\]",
)

ENUM_CODE_COLOR = {JavaMinecraftColor(k): v for k, v in CODE_COLOR.items()}
ENUM_STROKE_COLOR = {JavaMinecraftColor(k): v for k, v in STROKE_COLOR.items()}
ENUM_CODE_COLOR_BEDROCK = {
    BedrockMinecraftColor(k): v for k, v in CODE_COLOR_BEDROCK.items()
}
ENUM_STROKE_COLOR_BEDROCK = {
    BedrockMinecraftColor(k): v for k, v in STROKE_COLOR_BEDROCK.items()
}
ENUM_STYLE_BBCODE: dict[AnyFormatting, list[str]] = {
    **{JavaFormatting(k): v for k, v in STYLE_BBCODE.items()},
    **{
        BedrockFormatting(k): v
        for k, v in STYLE_BBCODE.items()
        if k in {m.value for m in BedrockFormatting}
    },
}

GAME_MODE_MAP = {"Survival": "生存", "Creative": "创造", "Adventure": "冒险"}
FORMAT_CODE_REGEX = r"§[0-9a-jl-v]"
