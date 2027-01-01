"""用 Pillow 画卡片：按原始尺寸写坐标，内部放大绘制再缩小，边缘更平滑。"""

from __future__ import annotations

import io
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from .common import PLUGIN_DIR

Color = tuple[int, int, int]
FONTS = PLUGIN_DIR / "fonts"
# 按顺序找有这个字的字体，昵称里的繁体、日文和表情也能画出来
FONT_FILES = (
    FONTS / "DouyinSansBold.otf",
    FONTS / "NotoEmoji.ttf",
    FONTS / "SYST.otf",
    Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"),
    Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
    Path("C:/Windows/Fonts/msyh.ttc"),
    Path("C:/Windows/Fonts/malgun.ttf"),
)


# ---------------------------------------------------------------- 文字

@lru_cache(maxsize=32)
def _fonts(size: int) -> tuple[ImageFont.FreeTypeFont, ...]:
    """正文字体打不开时直接报错，由调用方改发文字，不发一张全是方块的图。"""
    fonts = [ImageFont.truetype(str(FONT_FILES[0]), size)]
    for path in FONT_FILES[1:]:
        try:
            fonts.append(ImageFont.truetype(str(path), size))
        except OSError:
            continue
    return tuple(fonts)


@lru_cache(maxsize=4096)
def _font_index(char: str) -> int | None:
    """哪个字体有这个字，都没有时返回 None。缺字时画出来的和一个肯定不存在的码位一样。"""
    if char == " ":
        return 0
    for index, font in enumerate(_fonts(24)):
        mask, missing = font.getmask(char), font.getmask("\U0010fffe")
        if mask.getbbox() and (mask.size != missing.size or bytes(mask) != bytes(missing)):
            return index
    return None


def drawable(text: str) -> str:
    """去掉画不出来的字；附加符号和变体选择符单独画会变成方块，也去掉。"""
    return "".join(
        char for char in text
        if unicodedata.category(char) not in ("Mn", "Me", "Cf") and _font_index(char) is not None
    ).strip()


def _runs(text: str, size: int) -> list[tuple[str, ImageFont.FreeTypeFont]]:
    fonts = _fonts(size)
    runs: list[tuple[str, int]] = []
    for char in text:
        index = _font_index(char)
        if index is None:
            continue
        if runs and runs[-1][1] == index:
            runs[-1] = (runs[-1][0] + char, index)
        else:
            runs.append((char, index))
    return [(part, fonts[index]) for part, index in runs]


def blend(first: Color, second: Color, ratio: float) -> Color:
    """从 first 向 second 过渡，ratio 为 0 到 1。"""
    return tuple(round(a + (b - a) * ratio) for a, b in zip(first, second))  # type: ignore[return-value]


# ---------------------------------------------------------------- 画布

class Canvas:
    def __init__(self, width: float, height: float, back: Color, *, scale: int = 3, output: float = 1.5):
        """scale 是绘制时放大的倍数，output 是最后图片相对原始尺寸的倍数。"""
        self.width, self.height = round(width), round(height)
        self.scale, self.output = scale, output
        self.image = Image.new("RGB", (self.width * scale, self.height * scale), back)
        self.draw = ImageDraw.Draw(self.image)

    def box(self, x0: float, y0: float, x1: float, y1: float, fill: Any = None, outline: Any = None, radius: float = 0, corners=None):
        area = [round(value * self.scale) for value in (x0, y0, x1, y1)]
        self.draw.rounded_rectangle(area, round(radius * self.scale), fill, outline, self.scale if outline else 0, corners=corners)

    def line(self, x0: float, y0: float, x1: float, y1: float, fill: Color):
        self.draw.line([round(value * self.scale) for value in (x0, y0, x1, y1)], fill, self.scale)

    def circle(self, x: float, y: float, radius: float, fill: Any = None, outline: Any = None, width: float = 1):
        area = [(x - radius) * self.scale, (y - radius) * self.scale, (x + radius) * self.scale, (y + radius) * self.scale]
        self.draw.ellipse(area, fill, outline, round(width * self.scale) if outline else 0)

    def measure(self, text: str, size: float) -> float:
        return sum(font.getlength(part) for part, font in _runs(text, round(size * self.scale))) / self.scale

    def text(self, x: float, y: float, text: str, size: float, fill: Color, align: str = "left"):
        """y 是文字的垂直中线，不同字体按基线对齐。"""
        x = (x - {"left": 0, "center": 0.5, "right": 1}[align] * self.measure(text, size)) * self.scale
        for part, font in _runs(text, round(size * self.scale)):
            self.draw.text((x, (y + size * 0.36) * self.scale), part, font=font, fill=fill, anchor="ls")
            x += font.getlength(part)

    def fit(self, text: str, size: float, room: float) -> str:
        """太长时从末尾截短，加省略号。"""
        if self.measure(text, size) <= room:
            return text
        while text and self.measure(text + "…", size) > room:
            text = text[:-1]
        return text + "…"

    def gradient(self, x0: float, y0: float, x1: float, y1: float, left: Color, right: Color):
        """从左到右渐变的色块。"""
        start, top, end, bottom = (round(value * self.scale) for value in (x0, y0, x1, y1))
        for x in range(start, end):
            self.draw.line([x, top, x, bottom - 1], blend(left, right, (x - start) / max(1, end - start - 1)))

    def picture(self, x: float, y: float, size: float, image: Image.Image, *, round_mask: bool = False):
        """把图片缩成边长 size 的方形贴在以 (x, y) 为中心的位置；round_mask 为 True 时裁成圆形。"""
        side = round(size * self.scale)
        image = image.convert("RGBA").resize((side, side), Image.Resampling.LANCZOS)
        corner = (round((x - size / 2) * self.scale), round((y - size / 2) * self.scale))
        if round_mask:
            circle = Image.new("L", (side, side))
            ImageDraw.Draw(circle).ellipse([0, 0, side - 1, side - 1], 255)
            image = Image.composite(image, Image.new("RGBA", image.size), circle)
        self.image.paste(image, corner, image)

    def png(self) -> bytes:
        output = io.BytesIO()
        size = round(self.width * self.output), round(self.height * self.output)
        self.image.resize(size, Image.Resampling.LANCZOS).save(output, "PNG")
        return output.getvalue()
