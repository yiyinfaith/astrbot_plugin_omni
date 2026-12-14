"""重启与插件重载（原 astrbot_plugin_restart）：手动/定时重启 AstrBot 核心与热重载插件。"""

from __future__ import annotations

import asyncio
import datetime
import json
import os
import time
import zoneinfo
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

import aiohttp

from astrbot.api import logger

STATE_TTL_SECONDS = 300
DEFAULT_CRON = "0 5 * * *"
DEFAULT_START_MESSAGE = "正在重启 AstrBot…"
DEFAULT_DONE_MESSAGE = "重启完成（耗时{elapsed}秒）\n内存：{memory}"


def cron_to_human(cron: str) -> str:
    """将 5 段 Cron（分 时 日 月 周）转换为易读中文描述。"""
    parts = (cron or "").strip().split()
    if len(parts) != 5:
        raise ValueError("Cron 表达式必须是 5 段（分 时 日 月 周）")

    minute, hour, day, month, week = parts
    week_names = {
        "0": "周日",
        "1": "周一",
        "2": "周二",
        "3": "周三",
        "4": "周四",
        "5": "周五",
        "6": "周六",
        "7": "周日",
        "sun": "周日",
        "mon": "周一",
        "tue": "周二",
        "wed": "周三",
        "thu": "周四",
        "fri": "周五",
        "sat": "周六",
    }

    def _label(token: str, unit: str, names: dict[str, str] | None) -> str:
        if names:
            return names.get(token.lower(), f"{token}{unit}")
        return f"{token}{unit}"

    def parse_field(val: str, unit: str, names: dict[str, str] | None = None) -> str:
        if val == "*":
            return f"每{unit}"
        if val.startswith("*/"):
            return f"每{val[2:]}{unit}"
        if "," in val:
            return "、".join(_label(item, unit, names) for item in val.split(","))
        if "-" in val:
            start, end = val.split("-", 1)
            if names:
                return f"{_label(start, unit, names)}至{_label(end, unit, names)}"
            return f"{start}到{end}{unit}"
        return _label(val, unit, names)

    desc: list[str] = []
    if week != "*":
        desc.append(parse_field(week, "", week_names))
    if month != "*":
        desc.append(parse_field(month, "月"))
    if day != "*":
        desc.append(parse_field(day, "日"))
    elif week == "*":
        desc.append("每天")

    if hour == "*" and minute == "*":
        desc.append("每分钟")
    else:
        time_desc: list[str] = []
        if hour != "*":
            time_desc.append(parse_field(hour, "点"))
        if minute != "*":
            time_desc.append(parse_field(minute, "分"))
        desc.append(" ".join(time_desc))

    return " ".join(desc)


def get_memory_info(decimal_places: int = 1) -> str:
    """获取当前设备内存占用，例如 '8.5GB/16.0GB(53.2%)'。"""
    try:
        import psutil
    except Exception:
        return "未知"
    memory = psutil.virtual_memory()
    total_gb = memory.total / (1024**3)
    used_gb = (memory.total - memory.available) / (1024**3)
    usage_percent = ((memory.total - memory.available) / memory.total * 100) if memory.total else 0.0
    return f"{used_gb:.{decimal_places}f}GB/{total_gb:.{decimal_places}f}GB({usage_percent:.1f}%)"


def format_restart_message(template: str, elapsed: float) -> str:
    """渲染重启完成消息模板：支持 {elapsed} 与 {memory}，并兼容字面 \\n。"""
    text = (template or DEFAULT_DONE_MESSAGE).replace("\\n", "\n")
    text = text.replace("{elapsed}", f"{max(0.0, float(elapsed)):.2f}")
    if "{memory}" in text:
        text = text.replace("{memory}", get_memory_info())
    return text


@dataclass(slots=True)
class RestartState:
    """跨重启保存的通知目标状态。"""

    platform_id: str = ""
    umo: str = ""
    start_ts: float = 0.0
    scene: str = ""

    def is_valid(self, now: float | None = None) -> bool:
        if not (self.platform_id and self.umo and self.start_ts > 0):
            return False
        current = time.time() if now is None else now
        return 0 <= current - self.start_ts <= STATE_TTL_SECONDS


class RestartStateStore:
    """在插件数据目录持久化重启通知状态，避免改写用户配置文件。"""

    def __init__(self, path: Path):
        self.path = Path(path)

    def save(self, state: RestartState) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(asdict(state), ensure_ascii=False), encoding="utf-8")

    def load(self) -> RestartState | None:
        if not self.path.exists():
            return None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                self.clear()
                return None
            state = RestartState(
                platform_id=str(data.get("platform_id") or ""),
                umo=str(data.get("umo") or ""),
                start_ts=float(data.get("start_ts") or 0.0),
                scene=str(data.get("scene") or ""),
            )
        except Exception as exc:
            logger.debug(f"[重启] 读取重启状态文件失败，已清理: {exc}")
            self.clear()
            return None
        if not state.is_valid():
            self.clear()
            return None
        return state

    def clear(self) -> None:
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass


def detect_qq_official_scene(event: Any) -> str:
    """识别 QQ 官方平台消息场景（group / channel / friend）。"""
    if getattr(event, "get_platform_name", lambda: "")() not in {"qq_official", "qq_official_webhook"}:
        return ""
    raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
    if getattr(raw, "group_openid", None):
        return "group"
    if getattr(raw, "channel_id", None):
        return "channel"
    return "friend"


async def wait_platform_ready(platform: Any, state: RestartState, wait_seconds: int) -> bool:
    """等待平台连接就绪以便发送重启完成通知；返回 True 表示可继续发送。"""
    timeout_sec = max(0, int(wait_seconds or 0))
    platform_name = ""
    try:
        platform_name = str(platform.meta().name or "").lower()
    except Exception:
        platform_name = ""

    if platform_name == "aiocqhttp":
        client = platform.get_client() if hasattr(platform, "get_client") else None
        if not client:
            return False
        on_ws = getattr(client, "on_websocket_connection", None)
        if callable(on_ws) and timeout_sec > 0:
            ws_connected = asyncio.Event()

            @on_ws
            def _(_ws):
                ws_connected.set()

            try:
                await asyncio.wait_for(ws_connected.wait(), timeout=timeout_sec)
            except asyncio.TimeoutError:
                logger.warning("[重启] WebSocket 连接等待超时，将尝试直接发送通知")
        return True

    if platform_name in {"qq_official", "qq_official_webhook"}:
        try:
            from astrbot.core.platform.astr_message_event import MessageSesion
            from astrbot.core.platform.message_type import MessageType

            session = MessageSesion.from_str(state.umo)
            scene = state.scene or ("group" if session.message_type == MessageType.GROUP_MESSAGE else "friend")
            if hasattr(platform, "remember_session_scene"):
                platform.remember_session_scene(session.session_id, scene)
        except Exception as exc:
            logger.debug(f"[重启] 恢复 QQ 官方平台会话场景失败: {exc}")

        client = platform.get_client() if hasattr(platform, "get_client") else None
        if client is None:
            return True
        deadline = time.monotonic() + timeout_sec
        while True:
            if getattr(client, "_connection", None):
                return True
            is_closed = getattr(client, "is_closed", None)
            if callable(is_closed) and is_closed():
                return False
            if time.monotonic() >= deadline:
                logger.warning("[重启] QQ 官方机器人连接等待超时")
                return False
            await asyncio.sleep(0.1)

    deadline = time.monotonic() + timeout_sec
    while True:
        status = getattr(platform, "status", None)
        status_name = getattr(status, "name", str(status or "")).upper()
        if status is None or status_name == "RUNNING":
            return True
        if time.monotonic() >= deadline:
            logger.warning(f"[重启] 平台 {state.platform_id} 尚未就绪，尝试直接发送通知")
            return True
        await asyncio.sleep(0.1)


class DashboardClient:
    """调用本地 AstrBot Dashboard 重启接口（使用本地签发 HS256 JWT）。"""

    def __init__(self, context: Any):
        self.context = context
        self._session: aiohttp.ClientSession | None = None

    def _dashboard_config(self) -> dict[str, Any]:
        cfg = self.context.get_config() if hasattr(self.context, "get_config") else {}
        dbc = cfg.get("dashboard") if isinstance(cfg, dict) else {}
        return dbc if isinstance(dbc, dict) else {}

    def restart_url(self) -> str:
        dbc = self._dashboard_config()
        host = str(dbc.get("host") or "127.0.0.1").strip()
        if host in {"", "0.0.0.0", "::"}:
            host = "127.0.0.1"
        port_raw = os.environ.get("DASHBOARD_PORT") or dbc.get("port") or 6185
        return f"http://{host}:{int(port_raw)}/api/stat/restart-core"

    def _generate_jwt(self) -> str:
        import jwt

        dbc = self._dashboard_config()
        username = str(dbc.get("username") or "").strip()
        jwt_secret = str(dbc.get("jwt_secret") or "").strip()
        if not username or not jwt_secret:
            raise RuntimeError("Dashboard 用户名或 jwt_secret 未配置，无法签发重启鉴权令牌")
        payload = {
            "username": username,
            "exp": datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=5),
        }
        token = jwt.encode(payload, jwt_secret, algorithm="HS256")
        return token.decode("utf-8") if isinstance(token, bytes) else str(token)

    async def initialize(self) -> None:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))

    async def terminate(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
        self._session = None

    async def restart(self) -> None:
        await self.initialize()
        assert self._session is not None
        headers = {"Authorization": f"Bearer {self._generate_jwt()}"}
        try:
            async with self._session.post(self.restart_url(), headers=headers) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"请求失败 [{resp.status}]: {await resp.text()}")
                body = await resp.json(content_type=None)
                if isinstance(body, dict) and body.get("status") != "ok":
                    raise RuntimeError(f"业务错误: {body.get('message') or body.get('msg')}")
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            # 重启核心时服务端会立即断开连接，属于正常现象
            logger.debug(f"[重启] 触发重启时连接断开（正常现象）: {exc}")


class RestartScheduler:
    """基于 APScheduler 的 Cron 定时重启调度器。"""

    JOB_ID = "omni_restart_cron_job"

    def __init__(self, context: Any, restart_cb: Callable[[], Awaitable[None]]):
        self.context = context
        self._restart_cb = restart_cb
        self._scheduler: Any = None

    def _timezone(self):
        try:
            cfg = self.context.get_config() if hasattr(self.context, "get_config") else {}
            tz_name = cfg.get("timezone") if isinstance(cfg, dict) else None
            return zoneinfo.ZoneInfo(tz_name) if tz_name else None
        except Exception:
            logger.warning("[重启] 时区配置无效，使用系统默认时区")
            return None

    async def start(self, cron_expr: str) -> bool:
        await self.shutdown()
        cron_expr = (cron_expr or "").strip()
        if not cron_expr:
            logger.debug("[重启] 未配置 restart_cron，定时重启未启动")
            return False
        try:
            from apscheduler.schedulers.asyncio import AsyncIOScheduler
            from apscheduler.triggers.cron import CronTrigger

            trigger = CronTrigger.from_crontab(cron_expr)
        except Exception as exc:
            logger.error(f"[重启] Cron 表达式错误：{cron_expr} ({exc})")
            return False

        scheduler = AsyncIOScheduler(timezone=self._timezone())
        scheduler.add_job(self._restart_cb, trigger=trigger, id=self.JOB_ID)
        scheduler.start()
        self._scheduler = scheduler
        logger.debug(f"[重启] 已注册定时重启：{cron_expr}")
        return True

    async def shutdown(self) -> None:
        if self._scheduler is not None:
            try:
                self._scheduler.shutdown(wait=False)
            except Exception:
                pass
            self._scheduler = None


def visible_plugins(stars: list[Any]) -> list[Any]:
    return [meta for meta in stars if not getattr(meta, "reserved", False)]


def format_plugin_list(stars: list[Any]) -> str:
    visible = visible_plugins(stars)
    if not visible:
        return "暂无插件"
    lines = ["需指定插件序号（或插件名 / all）："]
    for idx, meta in enumerate(visible, start=1):
        show = getattr(meta, "display_name", None) or getattr(meta, "name", "")
        lines.append(f"{idx}. {show}")
    return "\n".join(lines)


def resolve_reload_target(stars: list[Any], target: str) -> tuple[bool, str | None, str]:
    """解析 /重载 参数。返回 (是否成功, plugin_key(None表示全部), 失败提示或展示名)。"""
    visible = visible_plugins(stars)
    if not visible:
        return False, None, "暂无插件"

    raw = (target or "").strip()
    if raw.lower() == "all":
        return True, None, "所有插件"

    if raw.isdigit():
        idx = int(raw) - 1
        if 0 <= idx < len(visible):
            meta = visible[idx]
            name = str(getattr(meta, "name", "") or "")
            show = str(getattr(meta, "display_name", None) or name).removeprefix("astrbot_plugin_")
            return True, name, show
        return False, None, "序号超出范围"

    # 先精确匹配内部名或展示名，再子串匹配
    lowered = raw.lower()
    matched = None
    for meta in visible:
        name = str(getattr(meta, "name", "") or "")
        display = str(getattr(meta, "display_name", "") or "")
        if lowered in {name.lower(), display.lower()}:
            matched = meta
            break
    if matched is None:
        for meta in visible:
            name = str(getattr(meta, "name", "") or "")
            display = str(getattr(meta, "display_name", "") or "")
            if lowered in display.lower() or lowered in name.lower():
                matched = meta
                break
    if matched is None:
        return False, None, "未找到该插件"

    plugin_key = str(getattr(matched, "name", "") or "")
    show = str(getattr(matched, "display_name", None) or plugin_key).removeprefix("astrbot_plugin_")
    return True, plugin_key, show
