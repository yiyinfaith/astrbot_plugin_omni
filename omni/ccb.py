"""CCB：群友互动小游戏。数据按群隔离，存成 {群号: [{id, num, vol, ccb_by}]}。"""

from __future__ import annotations

import asyncio
import io
import json
import math
import os
import random
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from astrbot.api import logger

from .common import PLUGIN_DIR, fetch

MIN_VOLUME, MAX_VOLUME = 1.0, 100.0  # 单次容量（毫升），暴击翻倍
MAX_RANK_SIZE = 50
INFO_SOURCES = 5  # 个人信息里最多列出几个互动来源


# ---------------------------------------------------------------- 配置

def _number(value: Any, default: float, low: float, high: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return min(max(number, low), high) if math.isfinite(number) else default


@dataclass(frozen=True)
class Settings:
    """默认值与 _conf_schema.json 的 ccb 分组一致。"""

    window: int = 60
    threshold: int = 5
    ban_duration: int = 900
    misfire_probability: float = 0.1
    crit_probability: float = 0.2
    white_list: tuple[str, ...] = ()
    allow_self: bool = False
    rank_size: int = 20

    @classmethod
    def load(cls, cfg: dict) -> Settings:
        return cls(
            window=int(_number(cfg.get("window"), cls.window, 1, 86400)),
            threshold=int(_number(cfg.get("threshold"), cls.threshold, 1, 10000)),
            ban_duration=int(_number(cfg.get("ban_duration"), cls.ban_duration, 0, 30 * 86400)),
            misfire_probability=_number(cfg.get("misfire_probability"), cls.misfire_probability, 0, 1),
            crit_probability=_number(cfg.get("crit_probability"), cls.crit_probability, 0, 1),
            white_list=tuple(str(item).strip() for item in cfg.get("white_list") or []),
            allow_self=bool(cfg.get("allow_self", cls.allow_self)),
            rank_size=int(_number(cfg.get("rank_size"), cls.rank_size, 1, MAX_RANK_SIZE)),
        )


# ---------------------------------------------------------------- 冷却

class Cooldown:
    """滑动窗口限流和“养胃”冷却，只记在内存里，插件重载后清零。"""

    def __init__(self):
        self._times: dict[str, deque[float]] = {}
        self._banned: dict[str, float] = {}

    def remaining(self, user: str) -> int:
        left = self._banned.get(user, 0) - time.monotonic()
        if left <= 0:
            self._banned.pop(user, None)
            return 0
        return math.ceil(left)

    def ban(self, user: str, seconds: int) -> None:
        self._banned[user] = time.monotonic() + seconds
        self._times.pop(user, None)

    def hit(self, user: str, settings: Settings) -> bool:
        """记一次操作；窗口内次数超过阈值时开始冷却并返回 True。"""
        now = time.monotonic()
        for key in [k for k, times in self._times.items() if now - times[-1] > settings.window]:
            del self._times[key]
        times = self._times.setdefault(user, deque())
        times.append(now)
        while now - times[0] > settings.window:
            times.popleft()
        if len(times) <= settings.threshold or not settings.ban_duration:
            return False
        self.ban(user, settings.ban_duration)
        return True


def duration_text(seconds: int) -> str:
    minutes, rest = divmod(int(seconds), 60)
    return f"{minutes}分{rest}秒"


# ---------------------------------------------------------------- 数据

class StoreError(RuntimeError):
    """数据文件读不出来或写不进去，文件内容保持原样。"""


def _num(record: dict, key: str) -> float:
    return _number(record.get(key), 0, 0, 1e15)


def _sources(record: dict) -> dict[str, dict]:
    by = record.get("ccb_by")
    return {str(uid): info for uid, info in by.items() if isinstance(info, dict)} if isinstance(by, dict) else {}


class Store:
    """内存里保留一份数据，每次改动都整体写回；写文件用临时文件加替换，中途断电也不会写坏。"""

    def __init__(self, path: Path, legacy_path: Path):
        self.path = Path(path)
        self.legacy_path = Path(legacy_path)
        self._lock = asyncio.Lock()
        self._data: dict[str, list[dict]] | None = None

    @staticmethod
    def _read(path: Path) -> dict[str, list[dict]]:
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise StoreError(f"{path} 读取失败: {exc}") from exc
        if not isinstance(data, dict) or not all(
            isinstance(group, list) and all(isinstance(item, dict) and "id" in item for item in group)
            for group in data.values()
        ):
            raise StoreError(f"{path} 的内容格式不对")
        return data

    def _write(self, data: dict[str, list[dict]]) -> None:
        temp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(temp, "w", encoding="utf-8") as file:
                json.dump(data, file, ensure_ascii=False, separators=(",", ":"))
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp, self.path)
        except OSError as exc:
            temp.unlink(missing_ok=True)
            raise StoreError(f"{self.path} 写入失败: {exc}") from exc

    def _open(self) -> dict[str, list[dict]]:
        if self.path.exists():
            return self._read(self.path)
        if not self.legacy_path.exists():
            return {}
        data = self._read(self.legacy_path)
        self._write(data)
        logger.info(f"[CCB] 已导入旧数据：{len(data)} 个群，{sum(map(len, data.values()))} 条记录")
        return data

    async def _loaded(self) -> dict[str, list[dict]]:
        if self._data is None:
            self._data = await asyncio.to_thread(self._open)
        return self._data

    async def group(self, group_id: str) -> list[dict]:
        async with self._lock:
            return (await self._loaded()).get(group_id, [])

    async def add(
        self, group_id: str, target: str, sender: str, volume: float, names: dict[str, str] | None = None
    ) -> int:
        """记一次互动，返回对方在本群的累计次数。调用方被取消时也会写完，不会留下只改了一半的状态。"""
        return await asyncio.shield(asyncio.ensure_future(self._add(group_id, target, sender, volume, names or {})))

    async def _add(self, group_id: str, target: str, sender: str, volume: float, names: dict[str, str]) -> int:
        async with self._lock:
            data = await self._loaded()
            group = data.setdefault(group_id, [])
            record = next((item for item in group if str(item["id"]) == target), None)
            if record is None:
                record = {"id": target, "num": 0, "vol": 0, "ccb_by": {}}
                group.append(record)
            record["num"] = int(_num(record, "num")) + 1
            record["vol"] = round(_num(record, "vol") + volume, 2)
            by = record["ccb_by"] = _sources(record)
            source = by.setdefault(sender, {"count": 0, "first": not by})
            source["count"] = int(_num(source, "count")) + 1
            # 查不到昵称的平台把见过的昵称一起存下，排行榜才有名字可显示
            if names.get(target):
                record["name"] = names[target]
            if names.get(sender):
                source["name"] = names[sender]
            try:
                await asyncio.to_thread(self._write, data)
            except StoreError:
                self._data = None  # 没写进去的改动作废，下次从文件重新读
                raise
            return record["num"]

    async def close(self) -> None:
        """等正在写的数据写完。"""
        async with self._lock:
            pass


# ---------------------------------------------------------------- 昵称

def clean_name(name: Any) -> str:
    return " ".join(str(name or "").split())


class NameCache:
    """QQ 昵称缓存，避免每次出榜单都向协议端查几十个人。"""

    def __init__(self, ttl: float = 6 * 3600, retry_after: float = 600, max_size: int = 5000):
        self.ttl = ttl
        self.retry_after = retry_after
        self.max_size = max_size
        self._names: dict[str, tuple[float, str]] = {}  # 用户 -> (过期时间, 昵称)；昵称为空表示刚查失败过
        self._limit = asyncio.Semaphore(5)

    async def get(self, bot: Any, user: str, fallback: str = "") -> str:
        """bot 为 None（非 OneBot 平台）或查询失败时用 fallback，再没有就显示用户 ID。"""
        name = ""
        if bot is not None and user.isdigit():
            expires, name = self._names.get(user, (0, ""))
            if time.monotonic() >= expires:
                name = await self._query(bot, user) or name  # 查不到时先用过期的昵称
                if len(self._names) >= self.max_size:
                    self._names.clear()
                self._names[user] = (time.monotonic() + (self.ttl if name else self.retry_after), name)
        return name or clean_name(fallback) or user

    async def _query(self, bot: Any, user: str) -> str:
        try:
            async with self._limit:
                info = await asyncio.wait_for(bot.call_action("get_stranger_info", user_id=int(user)), 3)
            return clean_name(info.get("nickname") or info.get("nick"))
        except Exception as exc:
            logger.debug(f"[CCB] 查询昵称失败: {type(exc).__name__}: {exc}")
            return ""

    async def get_many(self, bot: Any, users: dict[str, str]) -> dict[str, str]:
        """users: {用户 ID: 备用昵称}"""
        names = await asyncio.gather(*(self.get(bot, user, fallback) for user, fallback in users.items()))
        return dict(zip(users, names))


# ---------------------------------------------------------------- 统计与文案

@dataclass(frozen=True)
class Roll:
    minutes: float
    volume: float
    crit: bool


def roll(settings: Settings) -> Roll:
    crit = random.random() < settings.crit_probability
    volume = random.uniform(MIN_VOLUME, MAX_VOLUME) * (2 if crit else 1)
    return Roll(round(random.uniform(1, 60), 2), round(volume, 2), crit)


def result_text(name: str, result: Roll, count: int) -> tuple[str, str]:
    """互动结果的前后两段，中间放对方的头像。"""
    crit = "💥 暴击！" if result.crit else ""
    times = "这是ta的初体验。" if count == 1 else f"这是ta的第{count}次。"
    return f"你和{name}发生了{result.minutes}min长的ccb行为，向ta注入了{crit}{result.volume:.2f}ml的生命因子。", times


def ranking(records: Iterable[dict]) -> list[dict]:
    """全群排名：先比次数，再比容量。actions 是主动 CCB 别人的次数。"""
    records = list(records)
    actions: dict[str, int] = {}
    for record in records:
        for uid, info in _sources(record).items():
            actions[uid] = actions.get(uid, 0) + int(_num(info, "count"))
    rows = [
        {
            "id": str(record["id"]), "num": int(_num(record, "num")), "vol": _num(record, "vol"),
            "actions": actions.get(str(record["id"]), 0), "name": record.get("name") or "",
        }
        for record in records
    ]
    rows.sort(key=lambda row: (-row["num"], -row["vol"], row["id"]))
    return [{"rank": index, **row} for index, row in enumerate(rows, 1)]


def rank_text(rows: list[dict]) -> str:
    return "\n".join(
        ["CCB 排行榜"]
        + [f"{r['rank']}. {r['name']}：{r['num']} 次，{r['vol']:.2f} ml，主动 {r['actions']} 次" for r in rows]
    )


async def info_text(
    records: list[dict], user: str, name: str, left: int, names: NameCache, bot: Any, private: bool
) -> str:
    """自己的 CCB 信息。私聊共用一份数据，所以私聊里不显示名次。"""
    record = next((item for item in records if str(item["id"]) == user), None)
    active = sum(int(_num(_sources(item).get(user, {}), "count")) for item in records)
    lines = [f"【{name}】的 CCB 信息"]
    if record is None:
        lines.append("• 还没有被 CCB 过")
    else:
        row = next(row for row in ranking(records) if row["id"] == user)
        place = "" if private else f"（本群第 {row['rank']} 名）"
        lines += [f"• 被 CCB：{row['num']} 次{place}", f"• 累计容量：{row['vol']:.2f} ml"]
    lines.append(f"• 主动 CCB：{active} 次")
    if record is not None and (by := _sources(record)):
        known = {str(item["id"]): item.get("name") for item in records}
        ordered = sorted(by, key=lambda uid: -_num(by[uid], "count"))
        first = next((uid for uid in ordered if by[uid].get("first")), ordered[0])
        shown = ordered[:INFO_SOURCES]
        found = await names.get_many(bot, {u: by[u].get("name") or known.get(u) or "" for u in {first, *shown}})
        more = f" 等 {len(by)} 人" if len(by) > len(shown) else ""
        lines.append(f"• 第一次：{found[first]}")
        lines.append("• 互动来源：" + "、".join(f"{found[u]} ×{int(_num(by[u], 'count'))}" for u in shown) + more)
    lines.append(f"• 状态：{f'养胃中，还剩 {duration_text(left)}' if left else '正常'}")
    return "\n".join(lines)


# ---------------------------------------------------------------- 排行榜卡片

BACK, WHITE, EDGE, RULE = (236, 241, 247), (255, 255, 255), (221, 229, 239), (234, 239, 245)
TEXT, MUTED, BLUE, TINT = (33, 41, 54), (110, 121, 138), (38, 118, 188), (231, 241, 251)
HEAD_LEFT, HEAD_RIGHT = (33, 104, 176), (92, 170, 226)
MEDALS = ((233, 173, 38), (152, 165, 182), (203, 131, 82))
CARD_WIDTH, HEAD, GAP, LABELS, ROW = 640, 104, 20, 34, 42


async def fetch_avatars(users: Iterable[str], size: int = 100) -> dict[str, bytes]:
    """取 QQ 头像，size 可用 100 或 640；取不到的不在结果里。"""

    async def one(user: str) -> tuple[str, bytes]:
        try:
            status, ctype, data = await fetch("https://q4.qlogo.cn/headimg_dl", params={"dst_uin": user, "spec": str(size)}, seconds=4)
            return user, data if status == 200 and ctype.lower().startswith("image/") else b""
        except Exception as exc:
            logger.debug(f"[CCB] 获取头像失败: {type(exc).__name__}: {exc}")
            return user, b""

    return {user: data for user, data in await asyncio.gather(*map(one, users)) if data}


def rank_card(rows: list[dict], *, people: int, total: int, avatars: dict[str, bytes] | None = None) -> bytes:
    """画排行榜，返回 PNG。rows 里要有 rank、id、name、num、vol、actions。"""
    from PIL import Image

    from .canvas import Canvas, blend, drawable

    bottom = HEAD + 18 + LABELS + ROW * len(rows)
    canvas = Canvas(CARD_WIDTH, bottom + 24, BACK)

    # 页眉：左边图标和标题，右边用半透明圆点点缀
    canvas.gradient(0, 0, CARD_WIDTH, HEAD, HEAD_LEFT, HEAD_RIGHT)
    for x, y, radius, strength in ((500, 84, 34, 0.10), (566, 30, 46, 0.14), (612, 82, 26, 0.20), (470, 26, 14, 0.16)):
        color = blend(blend(HEAD_LEFT, HEAD_RIGHT, x / CARD_WIDTH), WHITE, strength)
        canvas.box(x - radius, max(0, y - radius), x + radius, min(HEAD - 1, y + radius), color, radius=radius)
    canvas.picture(52, 52, 60, Image.open(PLUGIN_DIR / "logo.png"))
    shown = f"，显示前 {len(rows)} 名" if len(rows) < people else ""
    canvas.text(98, 41, "CCB 排行榜", 27, WHITE)
    canvas.text(98, 71, f"本群共 {people} 人上榜，累计 {total} 次{shown}", 15, (222, 237, 251))

    # 带柔和阴影的白色面板
    left, right, y = GAP, CARD_WIDTH - GAP, HEAD + 18
    for spread in range(7, 0, -1):
        color = blend(BACK, (196, 208, 224), (1 - spread / 8) * 0.55)
        canvas.box(
            left - spread * 0.7, y - spread * 0.5 + 2, right + spread * 0.7, bottom + spread * 0.9 + 1,
            color, radius=14 + spread * 0.6,
        )
    canvas.box(left, y, right, bottom, WHITE, EDGE, radius=14)
    canvas.box(left + 1, y + 1, right - 1, y + LABELS, TINT, radius=13, corners=(True, True, False, False))
    columns = (left + 29, left + 58, 400, 490, 578)
    for x, label in zip(columns, ("名次", "昵称", "被 CCB", "容量（ml）", "主动")):
        canvas.text(x, y + 17.5, label, 14, MUTED, "left" if label == "昵称" else "center")
    y += LABELS

    for index, row in enumerate(rows):
        middle = y + ROW / 2
        if index:
            canvas.line(left + 14, y, right - 14, y, RULE)
        if row["rank"] <= 3:
            color = MEDALS[row["rank"] - 1]
            canvas.circle(columns[0], middle + 1, 12.5, blend(color, (60, 50, 40), 0.25))
            canvas.circle(columns[0], middle, 12.5, color, blend(color, WHITE, 0.45), 1.5)
            canvas.text(columns[0], middle, str(row["rank"]), 15, WHITE, "center")
        else:
            canvas.text(columns[0], middle, str(row["rank"]), 16, MUTED, "center")
        name = drawable(row["name"]) or row["id"]
        center = columns[1] + 14
        try:
            canvas.picture(center, middle, 28, Image.open(io.BytesIO((avatars or {})[row["id"]])), round_mask=True)
        except (KeyError, OSError, SyntaxError, ValueError, Image.DecompressionBombError):
            canvas.circle(center, middle, 14, TINT)
            canvas.text(center, middle, name[0].upper(), 14, BLUE, "center")
        canvas.text(columns[1] + 38, middle, canvas.fit(name, 17, 350 - columns[1] - 38), 17, TEXT)
        canvas.text(columns[2], middle, str(row["num"]), 18, BLUE, "center")
        canvas.text(columns[3], middle, f"{row['vol']:.2f}", 15, TEXT, "center")
        canvas.text(columns[4], middle, str(row["actions"]), 16, TEXT, "center")
        y += ROW
    return canvas.png()
