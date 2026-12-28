"""系统状态图：采集宿主机资源并渲染状态卡片。"""

from __future__ import annotations

import asyncio
import base64
import io
import math
import os
import platform
import random
import re
import time
from functools import lru_cache
from pathlib import Path
from typing import Any, Awaitable, Callable

from astrbot.api import logger

from .common import ASSET_DIR
from .url_guard import inline_image, is_public_url

STATUS_DATA_DIR = ASSET_DIR / "status"
TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "status.html"
DEFAULT_BG_FILES = ("white_saint.txt", "ba.txt")
FALLBACK_AVATAR = "https://avatars.githubusercontent.com/u/197911947?s=96&v=4"
FOOTER_LOGO = "https://avatars.githubusercontent.com/u/197911947?s=96&v=4"
MAX_CUSTOM_FONT_BYTES = 15 * 1024 * 1024
# 字体内嵌进页面发给渲染服务。中文字体常有 10 MB 以上，先裁剪到图上用到的字，裁剪后仍超过这个大小就不用它
MAX_INLINE_FONT_BYTES = 2 * 1024 * 1024
# 宽度与模板里 #app 的设计宽度一致；高度由 full_page 按内容撑开
RENDER_OPTIONS = {"full_page": True, "type": "png", "viewport_width": 1000, "viewport_height": 1872}
Render = Callable[..., Awaitable[str]]
FONT_FORMATS: dict[str, tuple[str, str]] = {
    ".ttf": ("font/ttf", "truetype"),
    ".otf": ("font/otf", "opentype"),
    ".woff": ("font/woff", "woff"),
    ".woff2": ("font/woff2", "woff2"),
}

DEFAULTS = {
    "botNameColor": "rgba(85,70,163,0.8)",
    "Backgroundcolor": "rgba(230, 215, 235, 0.692)",
    "dashboardTextColor1": "rgba(29,131,190,1)",
    "dashboardTextColor2": "rgba(149,40,180,1)",
    "dashboardTextColor3": "rgba(77,166,12,1)",
    "dashboardTextColor4": "rgba(56,91,119,1)",
    "systeminformationTextColor": "rgba(25,99,160,1)",
    "Dashedboxcolor": "rgba(183,168,158,1)",
}

_RGBA_RE = re.compile(
    r"^rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})(?:\s*,\s*(0|1|0?\.\d+|1\.0+))?\s*\)$",
    re.IGNORECASE,
)
_HEX_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")


def safe_css_color(value: Any, fallback: str) -> str:
    """只放行合法 rgb()/rgba()/#hex 颜色字符串，防止 CSS 注入或解析失败。"""
    text = str(value or "").strip()
    if _HEX_RE.match(text):
        return text
    match = _RGBA_RE.match(text)
    if match:
        r, g, b = (int(match.group(i)) for i in (1, 2, 3))
        if all(0 <= c <= 255 for c in (r, g, b)):
            alpha = match.group(4)
            return f"rgba({r},{g},{b},{alpha})" if alpha is not None else f"rgb({r},{g},{b})"
    return fallback


def rgba_to_hex(value: Any, fallback: str = "#5546a3") -> str:
    """将颜色值安全转为 #rrggbb 十六进制颜色。"""
    cleaned = safe_css_color(value, fallback)
    if cleaned.startswith("#"):
        if len(cleaned) == 4:
            return "#" + "".join(c * 2 for c in cleaned[1:])
        return cleaned[:7].lower()
    match = _RGBA_RE.match(cleaned)
    if not match:
        return fallback
    r, g, b = (int(match.group(i)) for i in (1, 2, 3))
    return f"#{r:02x}{g:02x}{b:02x}"


def _clamp_float(value: Any, lo: float, hi: float, default: float) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(num):
        return default
    return max(lo, min(hi, num))


def _clamp_int(value: Any, lo: int, hi: int, default: int) -> int:
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(num):
        return default
    return max(lo, min(hi, int(num)))


def format_bytes_rate(bytes_count: float) -> str:
    count = max(0.0, float(bytes_count))
    if count < 1024:
        return f"{int(count)} B/s"
    if count < 1024**2:
        return f"{count / 1024:.1f} KB/s"
    if count < 1024**3:
        return f"{count / (1024**2):.1f} MB/s"
    return f"{count / (1024**3):.1f} GB/s"


def format_uptime(uptime_seconds: float) -> str:
    seconds = max(0, int(uptime_seconds))
    days = seconds // 86400
    hours = (seconds % 86400) // 3600
    minutes = (seconds % 3600) // 60
    return f"It has been running  {days} days {hours} hours {minutes} minutes"


def _read_cpu_model() -> str:
    proc_cpuinfo = Path("/proc/cpuinfo")
    if proc_cpuinfo.is_file():
        try:
            for line in proc_cpuinfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.lower().startswith("model name") and ":" in line:
                    model = line.split(":", 1)[1].strip()
                    if model:
                        return model
        except OSError:
            pass
    return platform.processor() or platform.machine() or "Unknown CPU"


def resolve_uploaded_font(raw_value: Any, data_dir: Path | None) -> dict[str, str] | None:
    """解析用户在配置页上传的字体文件（位于插件数据目录下），非法或缺失时返回 None 回退系统默认字体。"""
    if data_dir is None or not raw_value:
        return None
    if isinstance(raw_value, str):
        candidates = [raw_value]
    elif isinstance(raw_value, list):
        candidates = [str(item) for item in raw_value if item]
    else:
        return None

    root = Path(data_dir).resolve(strict=False)
    for item in candidates:
        rel = item.strip().replace("\\", "/")
        if not rel or rel.startswith("/") or ".." in Path(rel).parts:
            continue
        target = (root / rel).resolve(strict=False)
        try:
            target.relative_to(root)
        except ValueError:
            continue
        fmt = FONT_FORMATS.get(target.suffix.lower())
        if fmt is None or not target.is_file():
            continue
        try:
            stat = target.stat()
            if stat.st_size <= 0 or stat.st_size > MAX_CUSTOM_FONT_BYTES:
                continue
            return {"path": str(target), "mime": fmt[0], "format": fmt[1]}
        except OSError:
            continue
    return None


@lru_cache(maxsize=4)
def _load_default_bg_urls() -> tuple[str, ...]:
    urls: list[str] = []
    for name in DEFAULT_BG_FILES:
        path = STATUS_DATA_DIR / name
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            url = line.strip()
            if url and is_public_url(url):
                urls.append(url)
    return tuple(urls)


def pick_background_url(cfg: dict, rng: random.Random | None = None) -> str:
    """从配置里的默认背景图库和自定义公网 URL 列表中随机挑一张。"""
    candidates: list[str] = []
    if cfg.get("is_use_default", True):
        candidates.extend(_load_default_bg_urls())
    for raw in cfg.get("background_images") or []:
        url = str(raw or "").strip()
        if url and is_public_url(url):
            candidates.append(url)
    if not candidates:
        return ""
    chooser = rng or random
    return chooser.choice(candidates)


@lru_cache(maxsize=4)
def _subset_font(path: str, mtime: float, chars: str) -> tuple[bytes, str, str]:
    """把字体裁剪到图上用到的字，返回 (字体数据, MIME, CSS format)。mtime 只用于换字体后让缓存失效。"""
    from fontTools import subset

    options = subset.Options()
    options.drop_tables += ["meta"]  # 不认识的表会刷一条警告
    font = subset.load_font(path, options)
    try:
        subsetter = subset.Subsetter(options)
        subsetter.populate(text=chars)
        subsetter.subset(font)
        font.flavor = None
        out = io.BytesIO()
        font.save(out)
        kind = "opentype" if font.sfntVersion == "OTTO" else "truetype"
    finally:
        font.close()
    return out.getvalue(), "font/otf" if kind == "opentype" else "font/ttf", kind


def embed_font(font: dict[str, str] | None, text: str) -> dict[str, str] | None:
    """把上传的字体裁剪后转成 data URI；太大或无法读取时返回 None，改用系统字体。"""
    if font is None:
        return None
    path = Path(font["path"])
    chars = "".join(sorted(set(text) | {chr(i) for i in range(32, 127)}))
    try:
        try:
            data, mime, kind = _subset_font(str(path), path.stat().st_mtime, chars)
        except Exception as exc:
            logger.warning(f"[系统状态] 字体 {path.name} 无法裁剪，尝试使用完整字体: {exc}")
            data, mime, kind = path.read_bytes(), font["mime"], font["format"]
    except OSError as exc:
        logger.warning(f"[系统状态] 字体 {path.name} 读取失败，改用系统字体: {exc}")
        return None
    if len(data) > MAX_INLINE_FONT_BYTES:
        logger.warning(
            f"[系统状态] 字体 {path.name} 有 {len(data) / 1024 / 1024:.1f} MB，"
            f"超过 {MAX_INLINE_FONT_BYTES // 1024 // 1024} MB 上限，改用系统字体"
        )
        return None
    return {"data_uri": f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}", "format": kind}


# 环回镜像、内存盘、光驱、软驱：不是独立硬盘，环回镜像占用的空间已经算在它所在的分区里
_VIRTUAL_DISK_PREFIXES = ("/dev/loop", "/dev/zram", "/dev/ram", "/dev/sr", "/dev/fd")


def _real_disk_device(part: Any) -> str:
    """返回分区所在的真实磁盘设备；不是本机硬盘分区时返回空字符串。"""
    if os.name == "nt":
        # 没有文件系统的是空光驱、空读卡器
        return part.device if part.fstype and "cdrom" not in part.opts.split(",") else ""
    if part.fstype == "zfs":  # ZFS 的设备名是存储池，不在 /dev 下
        return part.device
    device = os.path.realpath(part.device) if part.device.startswith("/dev/") else ""
    return "" if device.startswith(_VIRTUAL_DISK_PREFIXES) else device


def _collect_disk_usage() -> tuple[int, int]:
    """统计本机硬盘分区的总容量和已用容量（字节），同一分区多处挂载只算一次。"""
    import psutil

    mounts: dict[str, str] = {}
    for part in psutil.disk_partitions(all=False):
        if device := _real_disk_device(part):
            mounts.setdefault(device, part.mountpoint)

    total_disk = 0
    used_disk = 0
    for mountpoint in mounts.values() or [os.path.abspath(os.sep)]:  # 有的容器里列不出硬盘分区
        try:
            usage = psutil.disk_usage(mountpoint)
        except OSError:
            continue
        total_disk += usage.total
        used_disk += usage.used
    return total_disk, used_disk


def _sample_static_metrics(
    cpu_percent: float,
    net_start: Any,
    net_end: Any,
    elapsed: float,
    plugins: tuple[int, int],
) -> dict[str, Any]:
    import psutil

    try:
        cpu_freq = psutil.cpu_freq()
    except Exception:
        cpu_freq = None
    freq_text = f"{cpu_freq.current / 1000:.2f}" if cpu_freq and cpu_freq.current else "N/A"
    cpu_usage = max(0.0, min(1.0, float(cpu_percent) / 100.0))

    memory = psutil.virtual_memory()
    swap = psutil.swap_memory()
    gib = 1024**3
    mem_total = memory.total / gib
    mem_used = memory.used / gib
    mem_usage = max(0.0, min(1.0, memory.percent / 100.0))
    swap_total = swap.total / gib
    swap_used = swap.used / gib
    swap_usage = max(0.0, min(1.0, swap.percent / 100.0)) if swap.total > 0 else 0.0

    total_disk, used_disk = _collect_disk_usage()
    disk_total = total_disk / gib
    disk_used = used_disk / gib
    disk_usage = max(0.0, min(1.0, used_disk / total_disk)) if total_disk > 0 else 0.0

    dt = max(0.1, float(elapsed))
    if net_start is not None and net_end is not None:
        sent_rate = max(0.0, (net_end.bytes_sent - net_start.bytes_sent) / dt)
        recv_rate = max(0.0, (net_end.bytes_recv - net_start.bytes_recv) / dt)
    else:
        sent_rate = recv_rate = 0.0

    uptime = max(0.0, time.time() - psutil.boot_time())
    return {
        "dashboard": [
            {"label": "CPU", "progress": round(cpu_usage, 4), "title": f"{cpu_usage * 100:.0f}% - {freq_text}Ghz"},
            {"label": "RAM", "progress": round(mem_usage, 4), "title": f"{mem_used:.2f} / {mem_total:.2f} GB"},
            {"label": "SWAP", "progress": round(swap_usage, 4), "title": f"{swap_used:.2f} / {swap_total:.2f} GB"},
            {"label": "DISK", "progress": round(disk_usage, 4), "title": f"{disk_used:.2f} / {disk_total:.2f} GB"},
        ],
        "cpu_model": _read_cpu_model(),
        "system": platform.platform(),
        "python_version": f"Python {platform.python_version()}",
        "network_text": f"↑ {format_bytes_rate(sent_rate)} ↓ {format_bytes_rate(recv_rate)}",
        "plugins_text": f"Loaded {plugins[0]} plugins, {plugins[1]} enabled",
        "uptime_text": format_uptime(uptime),
    }


def _cpu_times_percent(start_times: Any, end_times: Any) -> float:
    """用局部 cpu_times 前后快照计算 CPU 占比，避免 psutil.cpu_percent 全局状态竞争。"""
    if start_times is None or end_times is None:
        return 0.0
    delta_total = sum(end_times) - sum(start_times)
    if delta_total <= 0:
        return 0.0
    start_idle = float(getattr(start_times, "idle", 0.0)) + float(getattr(start_times, "iowait", 0.0))
    end_idle = float(getattr(end_times, "idle", 0.0)) + float(getattr(end_times, "iowait", 0.0))
    delta_idle = max(0.0, end_idle - start_idle)
    busy = max(0.0, delta_total - delta_idle)
    return max(0.0, min(100.0, (busy / delta_total) * 100.0))


async def collect_metrics(plugins: tuple[int, int], sample_seconds: float = 1.0) -> dict[str, Any]:
    """非阻塞采集 CPU、内存、磁盘与网速：CPU 与网速共用同一采样窗口。plugins 是（已安装，已启用）的插件数。"""
    import psutil

    def _start():
        try:
            cpu_start = psutil.cpu_times()
        except Exception:
            cpu_start = None
        try:
            net_start = psutil.net_io_counters()
        except Exception:
            net_start = None
        return cpu_start, net_start

    def _end(cpu_start, net_start, elapsed):
        try:
            cpu_end = psutil.cpu_times()
        except Exception:
            cpu_end = None
        cpu_pct = _cpu_times_percent(cpu_start, cpu_end)
        try:
            net_end = psutil.net_io_counters()
        except Exception:
            net_end = None
        return _sample_static_metrics(cpu_pct, net_start, net_end, elapsed, plugins)

    cpu_start, net_start = await asyncio.to_thread(_start)
    t0 = time.monotonic()
    if sample_seconds > 0:
        await asyncio.sleep(sample_seconds)
    elapsed = max(0.1, time.monotonic() - t0)
    return await asyncio.to_thread(_end, cpu_start, net_start, elapsed)


def build_context(
    metrics: dict[str, Any],
    cfg: dict,
    *,
    platform_name: str,
    avatar_url: str,
    bot_name: str = "AstrBot",
    background_image: str | None = None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """生成 status.html 的模板数据；转义由渲染入口统一开启。"""
    colors = [
        rgba_to_hex(cfg.get("dashboardTextColor1"), rgba_to_hex(DEFAULTS["dashboardTextColor1"])),
        rgba_to_hex(cfg.get("dashboardTextColor2"), rgba_to_hex(DEFAULTS["dashboardTextColor2"])),
        rgba_to_hex(cfg.get("dashboardTextColor3"), rgba_to_hex(DEFAULTS["dashboardTextColor3"])),
        rgba_to_hex(cfg.get("dashboardTextColor4"), rgba_to_hex(DEFAULTS["dashboardTextColor4"])),
    ]
    dashboard = [
        {**item, "color": colors[idx]}
        for idx, item in enumerate(metrics["dashboard"])
    ]
    information = [
        {"key": "CPU", "value": metrics["cpu_model"]},
        {"key": "System", "value": metrics["system"]},
        {"key": "Version", "value": metrics["python_version"]},
        {"key": "Platform", "value": platform_name or "unknown"},
        {"key": "Network", "value": metrics["network_text"]},
        {"key": "Plugins", "value": metrics["plugins_text"]},
    ]
    bg = background_image if background_image is not None else pick_background_url(cfg)
    if bg and not is_public_url(bg):
        bg = ""
    safe_avatar = avatar_url if (avatar_url and is_public_url(avatar_url)) else FALLBACK_AVATAR

    style = {
        "bot_name_colorful": bool(cfg.get("botNameColorful", False)),
        "bot_name_color": safe_css_color(cfg.get("botNameColor"), DEFAULTS["botNameColor"]),
        "profile_opacity": _clamp_float(cfg.get("botProfileblurs", 0.8), 0.0, 1.0, 0.8),
        "logo_opacity": _clamp_float(cfg.get("logoblurs", 0.5), 0.0, 1.0, 0.5),
        "background_blur": _clamp_int(cfg.get("Backgroundblurs", 15), 0, 100, 15),
        "background_color": safe_css_color(cfg.get("Backgroundcolor"), DEFAULTS["Backgroundcolor"]),
        "info_text_color": rgba_to_hex(
            cfg.get("systeminformationTextColor"), rgba_to_hex(DEFAULTS["systeminformationTextColor"])
        ),
        "dashed_thickness": _clamp_int(cfg.get("DashedboxThickn", 3), 0, 20, 3),
        "dashed_color": rgba_to_hex(cfg.get("Dashedboxcolor"), rgba_to_hex(DEFAULTS["Dashedboxcolor"])),
    }

    data = {
        "bot_name": bot_name,
        "avatar": safe_avatar,
        "footer_logo": FOOTER_LOGO,
        "background_image": bg,
        "style": style,
        "dashboard": dashboard,
        "information": information,
        "uptime_text": metrics["uptime_text"],
    }
    texts = [bot_name, data["uptime_text"], *(v for row in information for v in row.values())]
    texts += [str(item[key]) for item in dashboard for key in ("label", "title")]
    for key in ("title_font", "body_font"):
        data[key] = embed_font(resolve_uploaded_font(cfg.get(key), data_dir), "".join(map(str, texts)))
    return data


def resolve_avatar_url(event: Any) -> str:
    """QQ 平台使用发送者 QQ 头像，其他平台回退默认头像避免裂图。"""
    platform_name = str(getattr(event, "get_platform_name", lambda: "")() or "")
    sender_id = str(getattr(event, "get_sender_id", lambda: "")() or "")
    if platform_name == "aiocqhttp" and sender_id.isdigit():
        return f"https://q4.qlogo.cn/headimg_dl?dst_uin={sender_id}&spec=640"
    return FALLBACK_AVATAR


async def render_status_image(
    render_html: Render,
    cfg: dict,
    *,
    platform_name: str,
    avatar_url: str,
    plugins: tuple[int, int],
    data_dir: Path | None = None,
) -> str:
    metrics = await collect_metrics(plugins)
    # 裁剪大字体要几秒，放到线程里避免卡住主循环
    data = await asyncio.to_thread(
        build_context, metrics, cfg, platform_name=platform_name, avatar_url=avatar_url, data_dir=data_dir
    )
    data["background_image"], data["avatar"], data["footer_logo"] = await asyncio.gather(
        inline_image(data["background_image"], max_width=1000),
        inline_image(data["avatar"], max_width=170),
        inline_image(data["footer_logo"], max_width=170),
    )
    data["avatar"] = data["avatar"] or data["footer_logo"]

    template = TEMPLATE_PATH.read_text(encoding="utf-8")
    try:
        return await render_html(template, data, options=dict(RENDER_OPTIONS))
    except Exception as exc:
        if not data["title_font"] and not data["body_font"]:
            raise
        logger.warning(f"[系统状态] 带自定义字体渲染失败，改用系统字体重试: {exc}")
        data.update(title_font=None, body_font=None)
        return await render_html(template, data, options=dict(RENDER_OPTIONS))
