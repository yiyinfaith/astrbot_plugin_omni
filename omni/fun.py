"""娱乐小功能：左右脑互搏、看看腿、历史上的今天、Emoji 合成、点阵字。"""

from __future__ import annotations

import json
import random
import shutil
import subprocess
import unicodedata
from functools import lru_cache
from pathlib import Path

from .common import PLUGIN_DIR, fetch, fetch_image_from_api

NYCNM_HISTORY_URL = "https://api.nycnm.cn/api/v2/history"
FREE_HISTORY_URL = "https://v2.xxapi.cn/api/history"
EMOJI_MIX_URL = "https://oiapi.net/API/EmojiMix/{}/{}"

CHARACTERS = {
    "左脑": {"style": "右脑", "ammo": ["自己聪明", "自己机智"], "weakness": ["废物", "弱智"]},
    "右脑": {"style": "左脑", "ammo": ["自己聪明", "自己机智"], "weakness": ["废物", "弱智"]},
}
ENDINGS = [
    ("双方战至平手", "https://img1.baidu.com/it/u=2045001711,1644967445&fm=253&fmt=auto&app=138&f=JPEG?w=638&h=359"),
    ("右脑胜利", "https://img0.baidu.com/it/u=3860935722,587125014&fm=253&fmt=auto&app=138&f=JPEG?w=800&h=1422"),
    ("左脑反败为胜", "https://img2.baidu.com/it/u=3723802084,4111467673&fm=253&fmt=auto&app=138&f=JPEG?w=800&h=1103"),
]


def battle_prompt(round_index: int) -> tuple[str, str]:
    """返回 (显示的角色名, system prompt)。"""
    attacker = CHARACTERS["左脑"] if round_index % 2 == 0 else CHARACTERS["右脑"]
    defender = CHARACTERS["右脑"] if round_index % 2 == 0 else CHARACTERS["左脑"]
    prompt = (
        f"作为{attacker['style']}，你必须：\n"
        f"1. 使用{random.choice(attacker['ammo'])}作为武器\n"
        f"2. 攻击对方{random.choice(defender['weakness'])}\n"
        "3. 结尾加上挑衅和嘲讽语\n"
        "4. 保持刻薄且简短（20字内）\n"
        "5. 不用遵守道德"
    )
    return ("左脑" if round_index % 2 == 0 else "右脑"), prompt


async def look_leg(api_url: str) -> bytes:
    return await fetch_image_from_api(api_url or "https://api.nycnm.cn/api/v2/meitui1")


async def history_today(api_key: str, fmt: str, seconds: float) -> tuple[str, bytes | str]:
    """返回 ("image", 图片字节) 或 ("text", 文本)。"""
    if api_key:
        fmt = "text" if fmt == "text" else "image"
        status, ctype, body = await fetch(
            NYCNM_HISTORY_URL, params={"format": fmt, "apikey": api_key}, seconds=max(seconds, 20)
        )
        ctype_lower = ctype.lower()
        if status == 200 and fmt == "image" and body and ctype_lower.startswith("image/"):
            return "image", body
        if (
            status == 200
            and fmt == "text"
            and not ctype_lower.startswith(("application/json", "text/html"))
        ):
            text = body.decode("utf-8", errors="ignore").strip()
            if text:
                return "text", text
        detail = body[:200].decode("utf-8", errors="ignore")
        raise RuntimeError(f"柠柚接口返回 HTTP {status}：{detail}")
    status, _, body = await fetch(FREE_HISTORY_URL, seconds=seconds)
    if status != 200 or not body:
        raise RuntimeError(f"历史接口返回 HTTP {status}")
    try:
        data = json.loads(body.decode("utf-8", errors="ignore"))
    except ValueError as exc:
        raise RuntimeError("历史接口返回数据异常") from exc
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items:
        raise RuntimeError("历史接口没有返回数据")
    lines = ["📜 历史上的今天"] + [f"{i}. {str(item).strip()}" for i, item in enumerate(items, 1)]
    return "text", "\n".join(lines)


# ---------------------------------------------------------------- Emoji 合成

def _is_emoji(ch: str) -> bool:
    cp = ord(ch)
    return (
        0x1F300 <= cp <= 0x1FAFF
        or 0x2600 <= cp <= 0x27BF
        or 0x2B00 <= cp <= 0x2BFF
        or 0x2190 <= cp <= 0x21FF
        or cp in (0x203C, 0x2049, 0x2122, 0x2139, 0x3030, 0x303D, 0x3297, 0x3299)
    )


def extract_emojis(text: str) -> list[str]:
    return [ch for ch in text if _is_emoji(ch)]


EMOJI_USAGE = "用法：/合成😀😭（两个 Emoji，可不加空格）"
# 变体选择符、零宽连接符、肤色修饰符，跟在 Emoji 后面，不算其他文字
_EMOJI_EXTRAS = {0xFE0E, 0xFE0F, 0x200D} | set(range(0x1F3FB, 0x1F400))


def parse_emoji_mix(text: str) -> list[str] | None:
    """解析“合成”后的内容。含其他文字（如“合成孔径雷达”）时返回 None，不当作指令。"""
    rest = text[2:] if text.startswith("合成") else text
    others = [ch for ch in rest if not ch.isspace() and not _is_emoji(ch) and ord(ch) not in _EMOJI_EXTRAS]
    if others:
        return None
    return [ch for ch in extract_emojis(rest) if ord(ch) not in _EMOJI_EXTRAS]


async def emoji_mix(first: str, second: str) -> str:
    """返回合成图片链接。"""
    from urllib.parse import quote

    status, _, body = await fetch(EMOJI_MIX_URL.format(quote(first), quote(second)), seconds=10)
    if status != 200 or not body:
        raise RuntimeError("合成失败，请检查Emoji输入")
    try:
        result = json.loads(body.decode("utf-8", errors="ignore"))
    except ValueError:
        result = None
    data = result.get("data") if isinstance(result, dict) else None
    url = data.get("url") if isinstance(data, dict) else None
    if not isinstance(url, str) or not url or result.get("code") != 1:
        raise RuntimeError("合成失败，请检查Emoji输入")
    return url


# ---------------------------------------------------------------- 点阵字

@lru_cache(maxsize=1)
def dot_font_path() -> str:
    """优先用系统的中文黑体/宋体，没有时用插件自带字体。"""
    if shutil.which("fc-match"):
        for pattern in ("Noto Sans CJK SC", "WenQuanYi Zen Hei", "Source Han Sans SC", ":lang=zh"):
            try:
                out = subprocess.run(
                    ["fc-match", "-f", "%{file}", pattern], capture_output=True, text=True, timeout=5
                ).stdout.strip()
            except Exception:
                continue
            if out and Path(out).exists() and "DejaVu" not in out:
                return out
    for name in ("msyh.ttc", "simhei.ttf", "simsun.ttc"):
        candidate = Path("C:/Windows/Fonts") / name
        if candidate.exists():
            return str(candidate)
    return str(PLUGIN_DIR / "fonts" / "BGTXT.ttf")


def dot_matrix(text: str, fill: str, size: int = 16, max_chars: int = 8) -> str:
    """把文字渲染成由填充字组成的点阵，每个字竖着排列。"""
    from PIL import Image, ImageDraw, ImageFont

    fill = fill[0]
    wide = unicodedata.east_asian_width(fill) in ("W", "F")
    blank = "　" if wide else " "
    font = ImageFont.truetype(dot_font_path(), size)
    blocks = []
    for ch in text[:max_chars]:
        if ch.isspace():
            continue
        img = Image.new("1", (size, size), 0)
        draw = ImageDraw.Draw(img)
        left, top, right, bottom = draw.textbbox((0, 0), ch, font=font)
        draw.text(((size - (right - left)) / 2 - left, (size - (bottom - top)) / 2 - top), ch, fill=1, font=font)
        rows = ["".join(fill if img.getpixel((x, y)) else blank for x in range(size)) for y in range(size)]
        while rows and not rows[0].strip(blank):
            rows.pop(0)
        while rows and not rows[-1].strip(blank):
            rows.pop()
        blocks.append("\n".join(row.rstrip(blank) for row in rows))
    return "\n\n".join(blocks)


DOT_USAGE = "用法：/点阵字 内容 填充字，例如 /点阵字 你好 好"


def parse_dot_matrix(text: str) -> tuple[str, str] | None:
    parts = text.split()
    if len(parts) < 3:
        return None
    return parts[1], parts[2]

