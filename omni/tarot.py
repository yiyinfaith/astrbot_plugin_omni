"""塔罗牌占卜：抽牌、拼成一张图，再写出交给对话模型解读的提示词。"""

from __future__ import annotations

import random
from typing import NamedTuple

from .common import ASSET_DIR, PLUGIN_DIR

CARD_SIZE = (300, 520)
MAJOR = (
    "愚者", "魔术师", "女祭司", "皇后", "皇帝", "教皇", "恋人", "战车", "力量", "隐士", "命运之轮",
    "正义", "倒吊人", "死神", "节制", "恶魔", "高塔", "星星", "月亮", "太阳", "审判", "世界",
)
SUITS = ("权杖", "圣杯", "宝剑", "星币")
RANKS = ("王牌", "二", "三", "四", "五", "六", "七", "八", "九", "十", "侍从", "骑士", "王后", "国王")
# 下标与 data/tarot/ 里的图片编号一致
CARDS = MAJOR + tuple(suit + rank for suit in SUITS for rank in RANKS)
SPREADS = {"单张": ("指引",), "三张": ("过去", "现在", "未来")}
DEFAULT_QUESTION = "我近期的整体运势如何？"
DEPTHS = {
    "简洁": "用一两百字说清重点。",
    "详细": "先逐张解读，再给出整体结论和具体建议。",
    "深度": "逐张解读牌面画面的象征和它在这个位置上的含义，分析牌与牌之间的联系，再给出整体结论和具体建议。",
}
SYSTEM = (
    "你是一位经验丰富的塔罗占卜师，熟悉韦特塔罗。请只根据用户抽到的牌和正逆位，紧扣用户的问题来解读，"
    "语言自然易懂，不故弄玄虚，也不要编造没抽到的牌。牌面图片已经发给用户，不用再描述抽牌过程。"
)


class Drawn(NamedTuple):
    position: str
    index: int
    reversed: bool

    @property
    def label(self) -> str:
        return f"{CARDS[self.index]} {'逆位' if self.reversed else '正位'}"


def parse(text: str) -> tuple[str, str]:
    """把指令后的内容拆成 (牌阵, 问题)。不写牌阵时抽三张，不写问题时看近期运势。"""
    first, *rest = text.split(maxsplit=1) or [""]
    if first in SPREADS:
        return first, "".join(rest).strip() or DEFAULT_QUESTION
    return "三张", text.strip() or DEFAULT_QUESTION


def draw(spread: str, rng=random) -> list[Drawn]:
    positions = SPREADS[spread]
    cards = rng.sample(range(len(CARDS)), len(positions))
    return [Drawn(position, card, rng.random() < 0.5) for position, card in zip(positions, cards)]


def prompts(question: str, drawn: list[Drawn], depth: str) -> tuple[str, str]:
    """返回 (提示词, system prompt)。"""
    cards = "\n".join(f"- {d.position}：{d.label}" for d in drawn)
    return f"我的问题：{question}\n\n我抽到的塔罗牌：\n{cards}\n\n请为我解读。{DEPTHS.get(depth, DEPTHS['详细'])}", SYSTEM


def render(drawn: list[Drawn], path: str) -> str:
    """把抽到的牌并排画成一张图，逆位的牌倒着放。"""
    from PIL import Image, ImageDraw, ImageFont

    width, height = CARD_SIZE
    gap, top, bottom = 40, 90, 80
    font_file = str(PLUGIN_DIR / "fonts" / "SYST.otf")
    position_font, name_font = ImageFont.truetype(font_file, 34), ImageFont.truetype(font_file, 30)
    mask = Image.new("L", CARD_SIZE, 0)
    ImageDraw.Draw(mask).rounded_rectangle((2, 2, width - 3, height - 3), radius=16, fill=255)
    canvas = Image.new("RGB", (gap + (width + gap) * len(drawn), top + height + bottom), "#241a3a")
    pen = ImageDraw.Draw(canvas)
    for number, item in enumerate(drawn):
        left = gap + (width + gap) * number
        with Image.open(ASSET_DIR / "tarot" / f"{item.index:02d}.webp") as source:
            card = source.convert("RGB")
        if item.reversed:
            card = card.rotate(180)
        canvas.paste(card, (left, top), mask)
        center = left + width / 2
        pen.text((center, top / 2), item.position, font=position_font, fill="#e8c872", anchor="mm")
        pen.text((center, top + height + bottom / 2), item.label, font=name_font, fill="#f5eedc", anchor="mm")
    canvas.save(path, quality=90)
    return path
