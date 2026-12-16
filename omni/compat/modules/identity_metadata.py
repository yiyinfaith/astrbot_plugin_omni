from __future__ import annotations

from typing import Any


METADATA_VALUE_MAX_LENGTH = 128
METADATA_CONTROL_CHARS = dict.fromkeys(range(32), " ")
METADATA_CONTROL_CHARS[127] = " "
METADATA_CONTROL_CHARS.update(dict.fromkeys(range(128, 160), " "))
METADATA_ZERO_WIDTH_CHARS = "\u200b\u200c\u200d\u2060\ufeff"
BIRTHDAY_MONTH_MAX_DAYS = {
    1: 31,
    2: 29,
    3: 31,
    4: 30,
    5: 31,
    6: 30,
    7: 31,
    8: 31,
    9: 30,
    10: 31,
    11: 30,
    12: 31,
}


ROLE_NAME_MAP = {
    "owner": "群主",
    "admin": "管理员",
    "member": "群成员",
}


def get_event_platform_name(event: Any) -> str:
    get_platform_name = getattr(event, "get_platform_name", None)
    if callable(get_platform_name):
        try:
            return str(get_platform_name())
        except Exception:
            return ""
    platform_meta = getattr(event, "platform_meta", None)
    return str(getattr(platform_meta, "name", "") or "")


async def fetch_user_birthday(
    event: Any,
    *,
    user_id: Any | None = None,
    self_id: Any | None = None,
    logger: Any | None = None,
) -> dict[str, str] | None:
    """查询当前平台可提供的 QQ 生日月日，供身份元数据和后续工具复用。"""
    platform_name = get_event_platform_name(event)
    if platform_name != "aiocqhttp":
        return None

    message_obj = getattr(event, "message_obj", None)
    sender = getattr(message_obj, "sender", None)
    user_id = user_id if user_id is not None else getattr(sender, "user_id", None)
    if not user_id:
        return None

    bot = getattr(event, "bot", None)
    call_action = getattr(bot, "call_action", None)
    if not callable(call_action):
        return None

    params: dict[str, Any] = {
        "user_id": user_id,
        "no_cache": False,
    }
    self_id = self_id if self_id is not None else getattr(message_obj, "self_id", None)
    if self_id:
        params["self_id"] = self_id

    try:
        user_info = await call_action("get_stranger_info", **params)
    except Exception as exc:
        if logger is not None:
            logger.debug(
                "综合插件 查询生日信息失败: user_id=%s, error=%s",
                user_id,
                exc,
            )
        return None

    return normalize_user_birthday(user_info)


def normalize_user_birthday(user_info: Any) -> dict[str, str] | None:
    if not isinstance(user_info, dict):
        return None

    month_number = normalize_birthday_number(user_info.get("birthday_month"), 1, 12)
    day_number = normalize_birthday_number(user_info.get("birthday_day"), 1, 31)
    if month_number is None or day_number is None:
        return None
    if day_number > BIRTHDAY_MONTH_MAX_DAYS[month_number]:
        return None
    month = str(month_number)
    day = str(day_number)
    return {"month": month, "day": day}


def normalize_birthday_number(value: Any, minimum: int, maximum: int) -> int | None:
    if isinstance(value, bool):
        return None
    sanitized = sanitize_optional_metadata_value(value)
    if sanitized is None:
        return None
    try:
        number = int(sanitized)
    except ValueError:
        return None
    if not minimum <= number <= maximum:
        return None
    return number


def put_required(target: dict[str, str], key: str, value: Any) -> None:
    target[key] = sanitize_metadata_value(value)


def put_optional(target: dict[str, str], key: str, value: Any) -> None:
    sanitized = sanitize_optional_metadata_value(value)
    if sanitized is not None:
        target[key] = sanitized


def sanitize_metadata_value(value: Any) -> str:
    text = "" if value is None else str(value)
    text = text.translate(METADATA_CONTROL_CHARS)
    for char in METADATA_ZERO_WIDTH_CHARS:
        text = text.replace(char, "")
    text = text.replace("<", "＜").replace(">", "＞")
    text = " ".join(text.split())
    return text[:METADATA_VALUE_MAX_LENGTH]


def sanitize_optional_metadata_value(value: Any) -> str | None:
    sanitized = sanitize_metadata_value(value)
    return sanitized or None
