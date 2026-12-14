"""QQ 资料卡片：遵循 OneBot v11 协议获取 QQ 用户公开主页资料并渲染成卡片图片。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import random
import re
import time
import textwrap
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, ClassVar

from PIL import Image, ImageDraw, ImageFont

from astrbot.api import logger

from .common import NOTO_FONT_DIR, command_rest, fetch, font_file

try:
    import emoji as _emoji
except Exception:  # pragma: no cover
    _emoji = None

try:
    from zhdate import ZhDate as _ZhDate
except Exception:  # pragma: no cover
    _ZhDate = None

TOOL_NAME = "get_qq_profile"
AVATAR_URL = "https://q4.qlogo.cn/headimg_dl?dst_uin={user_id}&spec=640"
CACHE_MAX_AGE = 86400
CACHE_MAX_FILES = 200

ALL_DISPLAY_OPTIONS: list[str] = [
    "QQ号", "UID", "QID", "昵称", "备注", "群昵称", "群头衔", "群身份",
    "性别", "生日", "星座", "生肖", "年龄", "血型", "电话", "邮箱",
    "家乡", "现居", "地区", "学校", "职位", "职业", "个性标签",
    "风险账号", "机器人账号", "隐藏QQ等级", "特权图标", "屏蔽用户",
    "免打扰", "特别关心", "空间特别关心", "自定义状态", "企点企业",
    "QQVIP", "年VIP", "VIP等级", "群等级", "QQ等级",
    "加群时间", "最后发言", "注册时间", "登录天数", "签名",
]
DEFAULT_DISPLAY_OPTIONS: list[str] = [opt for opt in ALL_DISPLAY_OPTIONS if opt not in {"UID", "地区"}]


def supports_box(event: Any) -> bool:
    """仅 QQ（aiocqhttp / OneBot v11）平台支持查询 QQ 资料。"""
    return getattr(event, "get_platform_name", lambda: "")() == "aiocqhttp" and hasattr(event, "bot")


def _to_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None


def _is_emoji_char(char: str) -> bool:
    if _emoji is not None:
        checker = getattr(_emoji, "is_emoji", None)
        if callable(checker):
            return bool(checker(char))
        emoji_data = getattr(_emoji, "EMOJI_DATA", None)
        if emoji_data is not None:
            return char in emoji_data
    code = ord(char)
    return 0x1F300 <= code <= 0x1FAFF or 0x2600 <= code <= 0x27BF


def _mask_phone(number: str) -> str:
    match = re.search(r"(\d{11})", number)
    if not match:
        return number
    digits = match.group(1)
    masked = f"{digits[:3]}****{digits[-4:]}"
    return f"{number[: match.start(1)]}{masked}{number[match.end(1) :]}"


@dataclass(slots=True)
class BoxUserProfile:
    """QQ 用户公开主页资料。"""

    FIELD_LABELS: ClassVar[dict[str, str]] = {
        "user_id": "QQ号",
        "uid": "UID",
        "qid": "QID",
        "nickname": "昵称",
        "remark": "备注",
        "card": "群昵称",
        "title": "群头衔",
        "role": "群身份",
        "sex": "性别",
        "birthday": "生日",
        "constellation": "星座",
        "zodiac": "生肖",
        "age": "年龄",
        "kBloodType": "血型",
        "phoneNum": "电话",
        "eMail": "邮箱",
        "homeTown": "家乡",
        "address": "现居",
        "area": "地区",
        "college": "学校",
        "pos": "职位",
        "makeFriendCareer": "职业",
        "labels": "个性标签",
        "unfriendly": "风险账号",
        "is_robot": "机器人账号",
        "isHideQQLevel": "隐藏QQ等级",
        "isHidePrivilegeIcon": "特权图标",
        "isBlock": "屏蔽用户",
        "isMsgDisturb": "免打扰",
        "isSpecialCareOpen": "特别关心",
        "isSpecialCareZone": "空间特别关心",
        "customStatusDescInfo": "自定义状态",
        "qidian_enterprise_name": "企点企业",
        "is_vip": "QQVIP",
        "is_years_vip": "年VIP",
        "vip_level": "VIP等级",
        "level": "群等级",
        "qqLevel": "QQ等级",
        "join_time": "加群时间",
        "last_sent_time": "最后发言",
        "reg_time": "注册时间",
        "login_days": "登录天数",
        "long_nick": "签名",
    }

    user_id: str = ""
    uid: str = ""
    qid: str = ""
    nickname: str = ""
    remark: str = ""
    card: str = ""
    title: str = ""
    role: str = ""
    sex: str = ""
    birthday_year: Any = None
    birthday_month: Any = None
    birthday_day: Any = None
    age: Any = None
    blood_type: Any = None
    phone_number: str = ""
    email: str = ""
    home_town: str = ""
    area: str = ""
    country: str = ""
    province: str = ""
    city: str = ""
    college: str = ""
    pos: str = ""
    career: Any = None
    labels: Any = None
    unfriendly: bool = False
    is_robot: bool = False
    is_vip: bool = False
    is_years_vip: bool = False
    vip_level: Any = None
    group_level: Any = None
    join_time: Any = None
    last_sent_time: Any = None
    qq_level: Any = None
    reg_time: Any = None
    login_days: Any = None
    hide_qq_level: bool = False
    hide_privilege_icon: bool = False
    is_block: bool = False
    is_msg_disturb: bool = False
    is_special_care_open: bool = False
    is_special_care_zone: bool = False
    long_nick: str = ""
    custom_status_desc: str = ""
    qidian_enterprise_name: str = ""

    @classmethod
    def from_sources(
        cls,
        stranger_info: dict[str, Any] | None,
        member_info: dict[str, Any] | None = None,
        target_id: str = "",
    ) -> BoxUserProfile:
        stranger = stranger_info if isinstance(stranger_info, dict) else {}
        member = member_info if isinstance(member_info, dict) else {}

        qq_level = stranger.get("qqLevel")
        if qq_level is None:
            qq_level = stranger.get("level")
        if qq_level is None:
            qq_level = member.get("qq_level")

        user_id = str(stranger.get("user_id") or member.get("user_id") or target_id or "")
        nickname = str(stranger.get("nickname") or member.get("nickname") or "")
        sex = str(stranger.get("sex") or member.get("sex") or "")
        age = stranger.get("age") if stranger.get("age") is not None else member.get("age")

        return cls(
            user_id=user_id,
            uid=str(stranger.get("uid") or ""),
            qid=str(stranger.get("qid") or ""),
            nickname=nickname,
            remark=str(stranger.get("remark") or ""),
            card=str(member.get("card") or ""),
            title=str(member.get("title") or ""),
            role=str(member.get("role") or ""),
            sex=sex,
            birthday_year=stranger.get("birthday_year"),
            birthday_month=stranger.get("birthday_month"),
            birthday_day=stranger.get("birthday_day"),
            age=age,
            blood_type=stranger.get("kBloodType"),
            phone_number=str(stranger.get("phoneNum") or stranger.get("phone_num") or ""),
            email=str(stranger.get("eMail") or stranger.get("email") or ""),
            home_town=str(stranger.get("homeTown") or ""),
            area=str(member.get("area") or ""),
            country=str(stranger.get("country") or ""),
            province=str(stranger.get("province") or ""),
            city=str(stranger.get("city") or ""),
            college=str(stranger.get("college") or ""),
            pos=str(stranger.get("pos") or ""),
            career=stranger.get("makeFriendCareer"),
            labels=stranger.get("labels"),
            unfriendly=bool(member.get("unfriendly")),
            is_robot=bool(member.get("is_robot")),
            is_vip=bool(stranger.get("is_vip")),
            is_years_vip=bool(stranger.get("is_years_vip")),
            vip_level=stranger.get("vip_level"),
            group_level=member.get("level"),
            join_time=member.get("join_time"),
            last_sent_time=member.get("last_sent_time"),
            qq_level=qq_level,
            reg_time=stranger.get("reg_time"),
            login_days=stranger.get("login_days"),
            hide_qq_level=bool(stranger.get("isHideQQLevel")),
            hide_privilege_icon=bool(stranger.get("isHidePrivilegeIcon")),
            is_block=bool(stranger.get("isBlock")),
            is_msg_disturb=bool(stranger.get("isMsgDisturb")),
            is_special_care_open=bool(stranger.get("isSpecialCareOpen")),
            is_special_care_zone=bool(stranger.get("isSpecialCareZone")),
            long_nick=str(stranger.get("long_nick") or ""),
            custom_status_desc=str(stranger.get("customStatusDescInfo") or ""),
            qidian_enterprise_name=str(stranger.get("qidian_enterprise_name") or ""),
        )

    @property
    def birthday(self) -> date | None:
        year = _to_int(self.birthday_year)
        month = _to_int(self.birthday_month)
        day = _to_int(self.birthday_day)
        if not (year and month and day):
            return None
        try:
            return date(year, month, day)
        except ValueError:
            return None

    def to_display_lines(self, display_options: list[str] | None, desensitize: bool = True) -> list[str]:
        enabled = set(display_options if display_options is not None else DEFAULT_DISPLAY_OPTIONS)
        lines: list[str] = []
        for key, label in self.FIELD_LABELS.items():
            if key not in enabled and label not in enabled:
                continue
            lines.extend(self._format_field(key, label, desensitize))
        return lines

    def _format_field(self, key: str, label: str, desensitize: bool) -> list[str]:
        birthday = self.birthday
        match key:
            case "user_id":
                return [f"{label}：{self.user_id}"] if self.user_id else []
            case "uid":
                return [f"{label}：{self.uid}"] if self.uid else []
            case "qid":
                return [f"{label}：{self.qid}"] if self.qid else []
            case "nickname":
                return [f"{label}：{self.nickname}"] if self.nickname else []
            case "remark":
                return [f"{label}：{self.remark}"] if self.remark else []
            case "card":
                return [f"{label}：{self.card}"] if self.card else []
            case "title":
                return [f"{label}：{self.title}"] if self.title else []
            case "role":
                return [f"{label}：{self._format_role(self.role)}"] if self.role else []
            case "sex":
                text = {"male": "男", "female": "女"}.get(self.sex)
                return [f"{label}：{text}"] if text else []
            case "birthday":
                return [f"{label}：{birthday:%Y-%m-%d}"] if birthday else []
            case "constellation":
                return [f"{label}：{self._get_constellation(birthday.month, birthday.day)}"] if birthday else []
            case "zodiac":
                if birthday:
                    return [f"{label}：{self._get_zodiac(birthday.year, birthday.month, birthday.day)}"]
                return []
            case "age":
                age = _to_int(self.age)
                return [f"{label}：{age}岁"] if age and age > 0 else []
            case "kBloodType":
                bt = _to_int(self.blood_type)
                return [f"{label}：{self._get_blood_type(bt)}"] if bt else []
            case "phoneNum":
                if self.phone_number and self.phone_number != "-":
                    val = _mask_phone(self.phone_number) if desensitize else self.phone_number
                    return [f"{label}：{val}"]
                return []
            case "eMail":
                if self.email and self.email != "-":
                    return [f"{label}：{self.email}"]
                return []
            case "homeTown":
                if self.home_town and self.home_town != "0-0-0":
                    parsed = self._parse_home_town(self.home_town)
                    return [f"{label}：{parsed}"] if parsed else []
                return []
            case "address":
                if self.country == "中国" and (self.province or self.city):
                    return [f"{label}：{self.province or ''}-{self.city or ''}"]
                return [f"{label}：{self.country}"] if self.country else []
            case "area":
                return [f"{label}：{self.area}"] if self.area else []
            case "college":
                return [f"{label}：{self.college}"] if self.college else []
            case "pos":
                return [f"{label}：{self.pos}"] if self.pos else []
            case "makeFriendCareer":
                career = _to_int(self.career)
                return [f"{label}：{self._get_career(career)}"] if career else []
            case "labels":
                labels = self.labels if isinstance(self.labels, (list, tuple)) else [self.labels]
                text = "、".join(str(item) for item in labels if item)
                return [f"{label}：{text}"] if text else []
            case "unfriendly":
                return [f"{label}：有"] if self.unfriendly else []
            case "is_robot":
                return [f"{label}：是"] if self.is_robot else []
            case "is_vip":
                return [f"{label}：已开"] if self.is_vip else []
            case "is_years_vip":
                return [f"{label}：已开"] if self.is_years_vip else []
            case "vip_level":
                vip = _to_int(self.vip_level)
                return [f"{label}：{vip}"] if vip else []
            case "level":
                lvl = _to_int(self.group_level)
                return [f"{label}：{lvl}级"] if lvl else []
            case "join_time":
                ts = _to_int(self.join_time)
                if not ts:
                    return []
                formatted = self._format_ts(ts, "%Y-%m-%d")
                return [f"{label}：{formatted}"] if formatted else []
            case "last_sent_time":
                ts = _to_int(self.last_sent_time)
                if not ts:
                    return []
                formatted = self._format_ts(ts, "%Y-%m-%d %H:%M")
                return [f"{label}：{formatted}"] if formatted else []
            case "qqLevel":
                if self.hide_qq_level:
                    return [f"{label}：隐藏"]
                ql = _to_int(self.qq_level)
                return [f"{label}：{self._format_qq_level(ql)}"] if ql else []
            case "reg_time":
                ts = _to_int(self.reg_time)
                if not ts:
                    return []
                formatted = self._format_ts(ts, "%Y年")
                return [f"{label}：{formatted}"] if formatted else []
            case "login_days":
                days = _to_int(self.login_days)
                return [f"{label}：{days}天"] if days else []
            case "isHidePrivilegeIcon":
                return [f"{label}：隐藏"] if self.hide_privilege_icon else []
            case "isBlock":
                return [f"{label}：是"] if self.is_block else []
            case "isMsgDisturb":
                return [f"{label}：是"] if self.is_msg_disturb else []
            case "isSpecialCareOpen":
                return [f"{label}：是"] if self.is_special_care_open else []
            case "isSpecialCareZone":
                return [f"{label}：是"] if self.is_special_care_zone else []
            case "long_nick":
                return textwrap.wrap(f"{label}：{self.long_nick}", width=15) if self.long_nick else []
            case "customStatusDescInfo":
                return [f"{label}：{self.custom_status_desc}"] if self.custom_status_desc else []
            case "qidian_enterprise_name":
                return [f"{label}：{self.qidian_enterprise_name}"] if self.qidian_enterprise_name else []
            case _:
                return []

    @staticmethod
    def _format_ts(timestamp: int, fmt: str) -> str:
        try:
            return datetime.fromtimestamp(timestamp).strftime(fmt)
        except (OSError, OverflowError, ValueError):
            return ""

    @staticmethod
    def _format_role(role: str) -> str:
        return {"owner": "群主", "admin": "管理员", "member": "成员"}.get(role, role)

    @staticmethod
    def _format_qq_level(level: int) -> str:
        original = level
        result = ""
        for icon, unit in (("👑", 64), ("🌞", 16), ("🌙", 4), ("⭐", 1)):
            count, level = divmod(max(0, level), unit)
            result += icon * count
        return f"{result}({original})"

    @staticmethod
    def _get_constellation(month: int, day: int) -> str:
        constellations = (
            ("摩羯座", (1, 1), (1, 19)),
            ("水瓶座", (1, 20), (2, 18)),
            ("双鱼座", (2, 19), (3, 20)),
            ("白羊座", (3, 21), (4, 19)),
            ("金牛座", (4, 20), (5, 20)),
            ("双子座", (5, 21), (6, 20)),
            ("巨蟹座", (6, 21), (7, 22)),
            ("狮子座", (7, 23), (8, 22)),
            ("处女座", (8, 23), (9, 22)),
            ("天秤座", (9, 23), (10, 22)),
            ("天蝎座", (10, 23), (11, 21)),
            ("射手座", (11, 22), (12, 21)),
            ("摩羯座", (12, 22), (12, 31)),
        )
        for name, start, end in constellations:
            if start <= (month, day) <= end:
                return name
        return f"星座{month}-{day}"

    @staticmethod
    def _get_zodiac(year: int, month: int, day: int) -> str:
        zodiacs = (
            "鼠🐀", "牛🐂", "虎🐅", "兔🐇", "龙🐉", "蛇🐍",
            "马🐎", "羊🐏", "猴🐒", "鸡🐔", "狗🐕", "猪🐖",
        )
        current = date(year, month, day)
        zodiac_year = year
        if _ZhDate is not None:
            try:
                spring = _ZhDate(year, 1, 1).to_datetime().date()
                zodiac_year = year if current >= spring else year - 1
            except Exception:
                zodiac_year = year
        return zodiacs[(zodiac_year - 2020) % 12]

    @staticmethod
    def _get_career(num: int) -> str:
        careers = {
            1: "计算机/互联网/通信",
            2: "生产/工艺/制造",
            3: "医疗/护理/制药",
            4: "金融/银行/投资/保险",
            5: "商业/服务业/个体经营",
            6: "文化/广告/传媒",
            7: "娱乐/艺术/表演",
            8: "律师/法务",
            9: "教育/培训",
            10: "公务员/行政/事业单位",
            11: "模特",
            12: "空姐",
            13: "学生",
            14: "其他职业",
        }
        return careers.get(num, f"职业{num}")

    @staticmethod
    def _get_blood_type(num: int) -> str:
        return {1: "A型", 2: "B型", 3: "O型", 4: "AB型", 5: "其他血型"}.get(num, f"血型{num}")

    @staticmethod
    def _parse_home_town(home_town_code: str) -> str:
        parts = home_town_code.split("-")
        if len(parts) < 2:
            return home_town_code
        country_code, province_code = parts[0], parts[1]
        country_map = {"49": "中国", "250": "俄罗斯", "222": "特里尔", "217": "法国"}
        province_map = {
            "98": "北京",
            "99": "天津/辽宁",
            "100": "冀/沪/吉",
            "101": "苏/豫/晋/黑/渝",
            "102": "浙/鄂/蒙/川",
            "103": "皖/湘/黔/陕",
            "104": "闽/粤/滇/甘/台",
            "105": "赣/桂/藏/青/港",
            "106": "鲁/琼/陕/宁/澳",
            "107": "新疆",
        }
        country = country_map.get(country_code, f"外国{country_code}")
        if country_code != "49" or province_code == "0":
            return country
        return province_map.get(province_code, f"{province_code}省")


@dataclass(slots=True)
class BoxResult:
    """单次 QQ 资料查询结果。"""

    target_id: str = ""
    group_id: str = ""
    ok: bool = True
    error: str = ""
    display: list[str] = field(default_factory=list)
    image: bytes | None = None

    @classmethod
    def fail(cls, msg: str, target_id: str = "", group_id: str = "") -> BoxResult:
        return cls(ok=False, error=msg, target_id=target_id, group_id=group_id)

    def is_fail(self) -> bool:
        return not self.ok

    def to_plain(self) -> str:
        return "\n".join(self.display) if self.display else self.error


@dataclass(slots=True)
class CardTheme:
    """资料卡片渲染样式。"""

    font_size: int = 35
    text_padding: int = 10
    line_height: int = 40
    emoji_y_offset: int = 10
    corner_radius: int = 30
    border_thickness: int = 10
    border_color_range: tuple[int, int] = (64, 255)
    text_color_range: tuple[int, int] = (0, 128)
    text_alpha_range: tuple[int, int] = (240, 255)
    background_color: tuple[int, int, int, int] = (255, 255, 255, 255)


class CardMaker:
    """把头像与资料行渲染为圆角头像 + 彩色边框卡片 PNG。"""

    def __init__(self, fonts_dir: Path, theme: CardTheme | None = None, fallback_dir: Path | None = None):
        self.fonts_dir = Path(fonts_dir)
        self.fallback_dir = fallback_dir
        self.theme = theme or CardTheme()
        self._cute_font: ImageFont.FreeTypeFont | None = None
        self._emoji_font: ImageFont.FreeTypeFont | None = None
        self._fallback_font: ImageFont.FreeTypeFont | None = None

    def _load_fonts(self) -> None:
        if self._cute_font is None:
            self._cute_font = ImageFont.truetype(str(self.fonts_dir / "box.ttf"), self.theme.font_size)
        if self._emoji_font is None:
            self._emoji_font = ImageFont.truetype(str(self.fonts_dir / "NotoColorEmoji.ttf"), self.theme.font_size)
        if self._fallback_font is None and self.fallback_dir and (path := font_file(self.fallback_dir, "Regular")):
            self._fallback_font = ImageFont.truetype(str(path), self.theme.font_size)

    def _font_for(self, char: str) -> ImageFont.FreeTypeFont:
        """按字符选字体；主字体缺字（繁体、生僻字等）会画成空白，改用已下载的思源黑体。"""
        if _is_emoji_char(char):
            return self._emoji_font
        if self._fallback_font is None or char.isspace() or self._cute_font.getmask(char).getbbox():
            return self._cute_font
        return self._fallback_font if self._fallback_font.getmask(char).getbbox() else self._cute_font

    @staticmethod
    def _char_advance(font: ImageFont.FreeTypeFont, char: str) -> float:
        getlength = getattr(font, "getlength", None)
        if callable(getlength):
            width = float(getlength(char))
            if width > 0:
                return width
        bbox = font.getbbox(char)
        return float(bbox[2] - bbox[0]) if bbox else 0.0

    def _measure_line_width(self, line: str) -> int:
        width = sum(self._char_advance(self._font_for(char), char) for char in line)
        return max(1, int(width) + 2)

    def create(self, avatar: bytes, lines: list[str]) -> bytes:
        self._load_fonts()
        text_lines = [" ".join(line.split()) for line in lines] or ["暂无可显示的资料"]
        text_width = max(self._measure_line_width(line) for line in text_lines)
        text_height = max(len(text_lines) * self.theme.line_height, 160)

        img_height = text_height + self.theme.text_padding * 2
        avatar_size = max(120, text_height)

        try:
            avatar_img = Image.open(io.BytesIO(avatar)).convert("RGBA").resize((avatar_size, avatar_size))
        except Exception:  # 头像接口偶尔返回的不是图片
            avatar_img = Image.new("RGBA", (avatar_size, avatar_size), "white")
        img_width = avatar_img.width + text_width + self.theme.text_padding * 2
        img = Image.new("RGBA", (img_width, img_height), self.theme.background_color)

        mask = Image.new("L", (avatar_size, avatar_size), 0)
        ImageDraw.Draw(mask).rounded_rectangle(
            [(0, 0), (avatar_size, avatar_size)],
            min(self.theme.corner_radius, avatar_size // 2),
            fill=255,
        )
        avatar_img.putalpha(mask)
        img.paste(avatar_img, (0, (img_height - avatar_size) // 2), mask)

        draw = ImageDraw.Draw(img)
        current_y = self.theme.text_padding
        for line in text_lines:
            line_color = (
                random.randint(*self.theme.text_color_range),
                random.randint(*self.theme.text_color_range),
                random.randint(*self.theme.text_color_range),
                random.randint(*self.theme.text_alpha_range),
            )
            current_x = float(avatar_img.width + self.theme.text_padding)
            for char in line:
                font = self._font_for(char)
                offset = self.theme.emoji_y_offset if font is self._emoji_font else 0
                draw.text((int(current_x), current_y + offset), char, font=font, fill=line_color)
                current_x += self._char_advance(font, char)
            current_y += self.theme.line_height

        border_color = tuple(random.randint(*self.theme.border_color_range) for _ in range(3)) + (255,)
        thickness = self.theme.border_thickness
        border_img = Image.new("RGBA", (img_width + thickness * 2, img_height + thickness * 2), border_color)
        border_img.paste(img, (thickness, thickness))

        out = io.BytesIO()
        border_img.save(out, format="PNG")
        return out.getvalue()


class BoxService:
    """查询 QQ 资料并渲染带磁盘缓存的资料卡片。"""

    def __init__(self, data_dir: Path, fonts_dir: Path):
        self.cache_dir = Path(data_dir) / "box_cards"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.renderer = CardMaker(fonts_dir, fallback_dir=Path(data_dir) / NOTO_FONT_DIR)
        self._render_lock = asyncio.Lock()

    async def get_box_info(
        self,
        bot: Any,
        target_id: str,
        group_id: str,
        display_options: list[str] | None,
        desensitize: bool = True,
    ) -> BoxResult:
        stranger_info: dict[str, Any] = {}
        member_info: dict[str, Any] = {}
        uid_int = _to_int(target_id)
        if uid_int is None:
            return BoxResult.fail("目标 QQ 号必须为纯数字", target_id=target_id, group_id=group_id)

        try:
            res = await bot.get_stranger_info(user_id=uid_int, no_cache=True)
            if isinstance(res, dict):
                stranger_info = res
        except Exception as exc:
            logger.debug(f"[QQ资料卡片] get_stranger_info 失败({target_id}): {exc}")

        gid_int = _to_int(group_id)
        if gid_int:
            try:
                res = await bot.get_group_member_info(user_id=uid_int, group_id=gid_int)
                if isinstance(res, dict):
                    member_info = res
            except Exception as exc:
                logger.debug(f"[QQ资料卡片] get_group_member_info 失败({target_id}, {group_id}): {exc}")

        if not stranger_info and not member_info:
            return BoxResult.fail("未能获取到该用户的 QQ 资料", target_id=target_id, group_id=group_id)

        profile = BoxUserProfile.from_sources(stranger_info, member_info, target_id=target_id)
        display = profile.to_display_lines(display_options, desensitize=desensitize)
        if not display:
            return BoxResult.fail("没有可显示的资料字段，请检查信息显示选项", target_id=target_id, group_id=group_id)
        return BoxResult(target_id=target_id, group_id=group_id, display=display)

    async def render_box_image(self, result: BoxResult) -> bytes:
        avatar = await self._get_avatar(result.target_id)
        if not avatar:
            buf = io.BytesIO()
            Image.new("RGB", (640, 640), (255, 255, 255)).save(buf, format="PNG")
            avatar = buf.getvalue()

        digest = self._render_digest(result.display, avatar)
        cache_path = self.cache_dir / f"{result.target_id}_{digest}.png"
        self._cleanup_cache()

        if cache_path.exists():
            image = await asyncio.to_thread(cache_path.read_bytes)
        else:
            async with self._render_lock:
                if cache_path.exists():
                    image = await asyncio.to_thread(cache_path.read_bytes)
                else:
                    image = await asyncio.to_thread(self.renderer.create, avatar, result.display)
                    try:
                        await asyncio.to_thread(cache_path.write_bytes, image)
                    except OSError as exc:
                        logger.debug(f"[QQ资料卡片] 写入缓存失败: {exc}")

        result.image = image
        return image

    async def _get_avatar(self, user_id: str) -> bytes | None:
        try:
            status, _, data = await fetch(AVATAR_URL.format(user_id=user_id), seconds=10)
            return data if status == 200 and data else None
        except Exception as exc:
            logger.warning(f"[QQ资料卡片] 下载头像失败({user_id}): {exc}")
            return None

    def _cleanup_cache(self) -> None:
        if not self.cache_dir.exists():
            return
        now = time.time()
        files: list[tuple[float, Path]] = []
        for item in self.cache_dir.glob("*.png"):
            try:
                mtime = item.stat().st_mtime
                if now - mtime > CACHE_MAX_AGE:
                    item.unlink()
                else:
                    files.append((mtime, item))
            except OSError:
                pass
        if len(files) > CACHE_MAX_FILES:
            files.sort(key=lambda pair: pair[0])
            for _, item in files[: len(files) - CACHE_MAX_FILES]:
                try:
                    item.unlink()
                except OSError:
                    pass

    @staticmethod
    def _render_digest(display: list[str], avatar: bytes) -> str:
        payload = {"display": display, "avatar": hashlib.md5(avatar).hexdigest()}
        return hashlib.md5(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def extract_targets(event: Any) -> tuple[bool, list[str]]:
    """提取指令显式指定的目标 QQ 列表。返回 (是否显式指定了目标, 目标 QQ 列表)。

    写了参数但认不出 QQ 号时也算显式指定（目标为空），避免误查发送者自己。
    """
    import astrbot.api.message_components as Comp

    self_id = str(event.get_self_id() or "")
    has_explicit = False
    targets: list[str] = []
    seen: set[str] = set()

    def _add(uid: str) -> None:
        nonlocal has_explicit
        uid = uid.strip()
        if not uid or not uid.isdigit():
            return
        has_explicit = True
        if uid == self_id or uid in seen:
            return
        seen.add(uid)
        targets.append(uid)

    rest = " ".join(command_rest(event).split())
    for seg in event.get_messages() or []:
        if isinstance(seg, Comp.At):
            qq = str(getattr(seg, "qq", "") or "")
            # AstrBot 会把 @ 以“@昵称(QQ号)”写进文本；昵称里可能带数字，先去掉以免误当成 QQ 号
            mention = " ".join(f"@{getattr(seg, 'name', '') or ''}({qq})".split())
            rest = rest.replace(mention, " ")
            if qq and qq != "all" and qq != self_id:
                _add(qq)

    has_explicit = has_explicit or bool(rest.strip())
    for token in rest.split():
        if token.startswith("@") and token[1:].isdigit():
            _add(token[1:])
        elif token.isdigit():
            _add(token)

    return has_explicit, targets


def protected_set(cfg: dict, context: Any, umo: str | None = None) -> set[str]:
    """合并配置里的保护列表与当前会话所用配置的 Bot 管理员 ID（仅内存合并，不修改用户配置）。"""
    protected = {str(x).strip() for x in (cfg.get("protect_ids") or []) if str(x).strip()}
    try:
        admins = context.get_config(umo=umo).get("admins_id", []) if context else []
        protected.update(str(x).strip() for x in (admins or []) if str(x).strip())
    except Exception:
        pass
    return protected


def filter_targets(
    event: Any,
    has_explicit: bool,
    targets: list[str],
    *,
    only_admin: bool,
    protected_ids: set[str],
) -> list[str]:
    """根据管理员限制和信息保护名单筛选最终可查询的目标列表。"""
    sender_id = str(event.get_sender_id() or "")
    self_id = str(event.get_self_id() or "")
    is_admin = bool(event.is_admin())

    if not has_explicit:
        return [sender_id] if sender_id and sender_id.isdigit() and sender_id != self_id else []

    allowed: list[str] = []
    for tid in targets:
        if tid == self_id:
            continue
        if only_admin and not is_admin and tid != sender_id:
            continue
        if tid in protected_ids and tid != sender_id:
            continue
        allowed.append(tid)
    return allowed


async def _recall_later(client: Any, message_id: int, delay: int) -> None:
    await asyncio.sleep(delay)
    try:
        await client.delete_msg(message_id=message_id)
    except Exception as exc:
        logger.warning(f"[QQ资料卡片] 撤回消息失败(message_id={message_id}): {exc}")


async def send_card(
    event: Any,
    image: bytes,
    recall_time: int,
    spawn_fn: Callable[[Any], None],
) -> None:
    """发送资料卡片图片；设置撤回时间时直接通过 OneBot v11 接口发送并在到期后撤回。"""
    import astrbot.api.message_components as Comp

    delay = max(0, int(recall_time or 0))
    if delay <= 0:
        await event.send(event.chain_result([Comp.Image.fromBytes(image)]))
        return

    client = event.bot
    b64 = base64.b64encode(image).decode("ascii")
    obmsg = [{"type": "image", "data": {"file": f"base64://{b64}"}}]

    sent = None
    group_id = _to_int(event.get_group_id())
    sender_id = _to_int(event.get_sender_id())
    if group_id:
        sent = await client.send_group_msg(group_id=group_id, message=obmsg)
    elif sender_id:
        sent = await client.send_private_msg(user_id=sender_id, message=obmsg)
    else:
        await event.send(event.chain_result([Comp.Image.fromBytes(image)]))
        return

    message_id = _to_int(sent.get("message_id") if isinstance(sent, dict) else None)
    if message_id:
        spawn_fn(_recall_later(client, message_id, delay))
