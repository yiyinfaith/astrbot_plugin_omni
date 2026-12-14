"""上传群相册（原 astrbot_plugin_qun_album）：引用图片或文字生成 QQ 聊天截图并上传至群相册。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import re
import urllib.request
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError

from PIL import Image, ImageDraw, ImageFont

from astrbot.api import logger

from .common import ASSET_DIR, PLUGIN_DIR, fetch

try:
    import emoji as _emoji
    from emoji import unicode_codes as _unicode_codes

    if not hasattr(_unicode_codes, "get_emoji_unicode_dict"):

        def _get_emoji_unicode_dict(lang):
            return {data[lang]: char for char, data in _emoji.EMOJI_DATA.items() if lang in data}

        _unicode_codes.get_emoji_unicode_dict = _get_emoji_unicode_dict

    if not hasattr(_unicode_codes, "EMOJI_UNICODE"):
        _unicode_codes.EMOJI_UNICODE = {"en": _unicode_codes.get_emoji_unicode_dict("en")}

    if not hasattr(_emoji, "get_emoji_regexp"):
        _cached_emoji_re = None

        def _get_emoji_regexp():
            global _cached_emoji_re
            if _cached_emoji_re is None:
                emojis = sorted(_emoji.EMOJI_DATA.keys(), key=len, reverse=True)
                _cached_emoji_re = re.compile("|".join(re.escape(e) for e in emojis))
            return _cached_emoji_re

        _emoji.get_emoji_regexp = _get_emoji_regexp
except Exception:  # pragma: no cover
    _emoji = None

try:
    from pilmoji import Pilmoji as _Pilmoji
except Exception:  # pragma: no cover
    _Pilmoji = None

CORNERS_DIR = ASSET_DIR / "qun_album"
FONT_MANIFEST_URL = "https://assets.foolsclub.xyz/astrbot/fonts/font_manifest.json"
FONT_MANIFEST_FILENAME = "font_manifest.json"
DOWNLOAD_TIMEOUT = 120
HASH_CHUNK_SIZE = 1024 * 1024
MAX_STITCH_COUNT = 20
AVATAR_URL = "https://q4.qlogo.cn/headimg_dl?dst_uin={user_id}&spec=640"
IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".gif", ".webp")


def parse_upload_args(rest: str) -> tuple[str | None, int | None]:
    """解析 /上传群相册 后面的参数：[相册名] [拼接条数]。

    - 空 -> (None, None)
    - "怪话集" -> ("怪话集", None)
    - "怪话集 3" -> ("怪话集", 3)
    - "我的 怪话集 3" -> ("我的 怪话集", 3)
    - "3" -> ("3", None)（调用方在找不到名为 "3" 的相册时可按条数回退）
    """
    parts = (rest or "").strip().split()
    if not parts:
        return None, None
    if len(parts) >= 2 and parts[-1].isdigit():
        count = int(parts[-1])
        if count > 0:
            return " ".join(parts[:-1]), min(count, MAX_STITCH_COUNT)
    return " ".join(parts), None


def detect_image_ext(data: bytes, fallback: str = "png") -> str:
    try:
        with Image.open(io.BytesIO(data)) as img:
            fmt = (img.format or "").lower()
            return {"jpeg": "jpg", "tiff": "tif"}.get(fmt, fmt) if fmt else fallback
    except Exception:
        return fallback


def _normalize_album_item(item: dict) -> dict:
    if "id" in item and "album_id" not in item:
        item = {**item, "album_id": item["id"]}
    return item


def normalize_album_list_response(payload: Any) -> list[dict]:
    """兼容不同协议端的群相册列表返回结构。"""
    if isinstance(payload, list):
        return [_normalize_album_item(item) for item in payload if isinstance(item, dict)]
    if not isinstance(payload, dict):
        return []

    data = payload.get("data")
    if isinstance(data, list):
        return [_normalize_album_item(item) for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        album_list = data.get("album_list") or data.get("list")
        if isinstance(album_list, list):
            return [_normalize_album_item(item) for item in album_list if isinstance(item, dict)]

    album_list = payload.get("album_list") or payload.get("list")
    if isinstance(album_list, list):
        return [_normalize_album_item(item) for item in album_list if isinstance(item, dict)]
    return []


class FontManager:
    """按需下载并校验 NotoSansSC 字体到插件数据目录。"""

    def __init__(self, font_dir: Path):
        self.font_dir = Path(font_dir)
        self.manifest_path = self.font_dir / FONT_MANIFEST_FILENAME

    def read_local_manifest(self) -> dict | None:
        if not self.manifest_path.exists():
            return None
        try:
            manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            return self.validate_manifest(manifest)
        except Exception as exc:
            logger.warning(f"[群相册] 读取本地字体 manifest 失败: {exc}")
            return None

    def write_manifest(self, manifest: dict) -> None:
        self.font_dir.mkdir(parents=True, exist_ok=True)
        self.manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    @staticmethod
    def validate_manifest(manifest: dict) -> dict:
        if not isinstance(manifest, dict):
            raise ValueError("manifest 必须是 JSON object")
        if manifest.get("schema_version") != 1:
            raise ValueError("manifest schema_version 不受支持")
        fonts = manifest.get("fonts")
        if not isinstance(fonts, list) or not fonts:
            raise ValueError("manifest 缺少 fonts 列表")
        for font in fonts:
            for field in ("name", "version", "url", "sha256"):
                if not isinstance(font.get(field), str) or not font[field].strip():
                    raise ValueError(f"fonts[] 缺少或无效字段: {field}")
            size = font.get("size")
            if not isinstance(size, int) or size <= 0:
                raise ValueError("fonts[].size 无效")
        return manifest

    def fetch_manifest(self) -> dict:
        request = urllib.request.Request(
            FONT_MANIFEST_URL,
            headers={"Accept": "application/json", "User-Agent": "astrbot-plugin-omni/1.0"},
        )
        with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT) as response:
            payload = response.read()
        return self.validate_manifest(json.loads(payload.decode("utf-8")))

    @staticmethod
    def is_update_required(remote_manifest: dict, local_manifest: dict | None) -> bool:
        if not local_manifest:
            return True
        local_fonts = {f["name"]: f for f in local_manifest.get("fonts", [])}
        for remote_font in remote_manifest.get("fonts", []):
            local = local_fonts.get(remote_font["name"])
            if not local:
                return True
            for field in ("version", "sha256", "url"):
                if remote_font.get(field) != local.get(field):
                    return True
        return False

    @staticmethod
    def sha256_file(path: Path) -> str:
        hasher = hashlib.sha256()
        with path.open("rb") as f:
            while chunk := f.read(HASH_CHUNK_SIZE):
                hasher.update(chunk)
        return hasher.hexdigest()

    def download_font(self, url: str, dest: Path, expected_sha256: str, expected_size: int) -> None:
        if dest.exists():
            try:
                if self.sha256_file(dest) == expected_sha256.lower():
                    return
            except Exception:
                pass

        self.font_dir.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".download")
        tmp.unlink(missing_ok=True)
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "astrbot-plugin-omni/1.0"})
            with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT) as resp, tmp.open("wb") as f:
                while chunk := resp.read(HASH_CHUNK_SIZE):
                    f.write(chunk)
            if tmp.stat().st_size != expected_size:
                raise ValueError(f"文件大小不匹配: expected={expected_size}, actual={tmp.stat().st_size}")
            if self.sha256_file(tmp) != expected_sha256.lower():
                raise ValueError("文件 SHA256 校验失败")
            os.replace(tmp, dest)
            logger.info(f"[群相册] 字体下载完成: {dest.name}")
        except Exception:
            tmp.unlink(missing_ok=True)
            raise

    def _download_all_sync(self, manifest: dict) -> None:
        for font in manifest["fonts"]:
            self.download_font(
                font["url"],
                self.font_dir / font["name"],
                font["sha256"],
                font["size"],
            )

    async def ensure_fonts(self) -> bool:
        local_manifest = self.read_local_manifest()
        try:
            remote_manifest = await asyncio.to_thread(self.fetch_manifest)
        except (HTTPError, URLError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
            logger.warning(f"[群相册] 获取字体 manifest 失败: {exc}")
            return local_manifest is not None
        except Exception as exc:
            logger.warning(f"[群相册] 获取字体 manifest 异常: {exc}")
            return local_manifest is not None

        missing_file = any(not (self.font_dir / f["name"]).exists() for f in remote_manifest["fonts"])
        if not missing_file and not self.is_update_required(remote_manifest, local_manifest):
            return True

        try:
            await asyncio.to_thread(self._download_all_sync, remote_manifest)
            self.write_manifest(remote_manifest)
            return True
        except Exception as exc:
            logger.warning(f"[群相册] 自动下载字体失败，将回退使用本地内置字体: {exc}")
            return local_manifest is not None


class MemeRenderer:
    """将群聊文字消息渲染为仿 QQ 聊天气泡截图（含头像、群等级/头衔徽标和垂直拼接）。"""

    def __init__(self, font_dir: Path, fallback_fonts_dir: Path | None = None):
        self.font_dir = Path(font_dir)
        self.fallback_fonts_dir = Path(fallback_fonts_dir) if fallback_fonts_dir else PLUGIN_DIR / "fonts"

    def _find_font(self, bold: bool) -> Path | None:
        preferred = "Bold" if bold else "Regular"
        opposite = "Regular" if bold else "Bold"
        candidates: list[Path] = []
        for weight in (preferred, opposite):
            for ext in (".ttf", ".otf"):
                candidates.append(self.font_dir / f"NotoSansSC-{weight}{ext}")
        # 兜底使用插件自带中文字体，避免无网或 CDN 失效时中文变成方块
        candidates.extend(
            [
                self.fallback_fonts_dir / "box.ttf",
                self.fallback_fonts_dir / "BGTXT.ttf",
            ]
        )
        for path in candidates:
            if path.is_file():
                return path
        return None

    def _load_font(self, size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
        path = self._find_font(bold)
        if path is not None:
            try:
                return ImageFont.truetype(str(path), size)
            except Exception:
                pass
        return ImageFont.load_default()

    @staticmethod
    def _pad_emojis(text: str) -> str:
        if _emoji is None:
            return text
        try:
            replacer = getattr(_emoji, "replace_emoji", None)
            if callable(replacer):
                return replacer(text, replace=lambda chars, _data: f" {chars} ")
            return re.sub(_emoji.get_emoji_regexp(), lambda m: f" {m.group(0)} ", text)
        except Exception:
            return text

    @staticmethod
    def _wrap_text(text: str, font: ImageFont.FreeTypeFont, max_width: int) -> list[str]:
        lines: list[str] = []
        for paragraph in text.replace("\r\n", "\n").split("\n"):
            if not paragraph:
                lines.append("")
                continue
            current = ""
            for ch in paragraph:
                candidate = current + ch
                bbox = font.getbbox(candidate)
                width = (bbox[2] - bbox[0]) if bbox else 0
                if width <= max_width or not current:
                    current = candidate
                else:
                    lines.append(current)
                    current = ch
            if current:
                lines.append(current)
        return lines

    @staticmethod
    def _make_italic(image: Image.Image, skew_factor: float = 0.1) -> Image.Image:
        width, height = image.size
        new_width = width + int(height * abs(skew_factor))
        return image.transform((new_width, height), Image.AFFINE, (1, skew_factor, 0, 0, 1, 0), resample=Image.BICUBIC)

    def _make_dialog_box(self, text: str, name_w: int) -> Image.Image:
        font = self._load_font(55, bold=False)
        lines = self._wrap_text(self._pad_emojis(text), font, 900)
        ascent, descent = font.getmetrics()
        line_height = ascent + descent
        line_spacing = 4

        text_width = 0
        text_height = 0
        for line in lines:
            bbox = font.getbbox(line)
            text_width = max(text_width, (bbox[2] - bbox[0]) if bbox else 0)
            text_height += line_height + line_spacing
        if lines:
            text_height -= line_spacing

        box_w = int(max(text_width, name_w) + 130)
        box_h = int(max(text_height + 103, 150))
        box = Image.new("RGBA", (box_w, box_h), (0, 0, 0, 0))
        fill_draw = ImageDraw.Draw(box)

        try:
            corners = [Image.open(CORNERS_DIR / f"corner{i}.png").convert("RGBA") for i in range(1, 5)]
            box.paste(corners[0], (0, 0))
            box.paste(corners[1], (0, box_h - 75))
            box.paste(corners[2], (box_w - 70, 0))
            box.paste(corners[3], (box_w - 70, box_h - 75))
            fill_draw.rectangle((65, 20, box_w - 65, box_h - 20), fill="white")
            fill_draw.rectangle((26, 75, box_w - 26, box_h - 75), fill="white")
        except FileNotFoundError:
            fill_draw.rounded_rectangle((0, 0, box_w, box_h), radius=20, fill="white")

        text_x = 65
        current_y = 17 + (box_h - 40 - text_height) // 2
        if _Pilmoji:
            emoji_offset_y = max(1, int(descent * 0.9))
            with _Pilmoji(box, emoji_position_offset=(0, emoji_offset_y)) as pilmoji:
                for line in lines:
                    pilmoji.text((text_x, current_y), line, font=font, fill="black")
                    current_y += line_height + line_spacing
        else:
            for line in lines:
                fill_draw.text((text_x, current_y), line, font=font, fill="black")
                current_y += line_height + line_spacing
        return box

    def _build_badge(self, role: str, title: str, level: int) -> Image.Image:
        label_bg_color = "#9db2e0"
        if role == "owner":
            label_bg_color = "#fdd93f"
        elif role == "admin":
            label_bg_color = "#3fe3d8"

        label_font = self._load_font(32, bold=False)
        lv_num_font = self._load_font(32, bold=True)
        lv_prefix_font = self._load_font(28, bold=True)

        lv_prefix, lv_num = "LV", str(level)
        p_bbox = lv_prefix_font.getbbox(lv_prefix)
        n_bbox = lv_num_font.getbbox(lv_num)
        p_w, p_h = p_bbox[2] - p_bbox[0], p_bbox[3] - p_bbox[1]
        n_w, n_h = n_bbox[2] - n_bbox[0], n_bbox[3] - n_bbox[1]

        lv_w, lv_h = p_w + n_w + 4, max(p_h, n_h)
        buf = 40
        lv_img = Image.new("RGBA", (lv_w + buf, lv_h + buf), (0, 0, 0, 0))
        lv_draw = ImageDraw.Draw(lv_img)
        n_top = (lv_h + buf - n_h) // 2
        p_top = n_top + n_h - p_h
        lv_draw.text((buf // 2 - p_bbox[0], p_top - p_bbox[1]), lv_prefix, font=lv_prefix_font, fill="white")
        lv_draw.text((buf // 2 + p_w + 4 - n_bbox[0], n_top - n_bbox[1]), lv_num, font=lv_num_font, fill="white")
        lv_italic = self._make_italic(lv_img, skew_factor=0.1)
        if crop := lv_italic.getbbox():
            lv_italic = lv_italic.crop(crop)

        final_title = title
        has_custom_title = bool(title)
        if not final_title:
            if role == "owner":
                final_title = "群主"
            elif role == "admin":
                final_title = "管理员"
            elif 1 <= level <= 10:
                final_title = "青铜"
            elif 11 <= level <= 20:
                final_title = "白银"
            elif 21 <= level <= 40:
                final_title = "黄金"
            elif 41 <= level <= 60:
                final_title = "铂金"
            elif 61 <= level <= 80:
                final_title = "钻石"
            elif level >= 81:
                final_title = "王者"
        if role == "member" and has_custom_title:
            label_bg_color = "#d38ffe"

        title_img = None
        if final_title:
            t_bbox = label_font.getbbox(final_title)
            t_w, t_h = t_bbox[2] - t_bbox[0], t_bbox[3] - t_bbox[1]
            title_img = Image.new("RGBA", (t_w + 20, t_h + 20), (0, 0, 0, 0))
            if _Pilmoji:
                _, t_descent = label_font.getmetrics()
                with _Pilmoji(title_img, emoji_position_offset=(0, max(1, int(t_descent * 0.6)))) as pilmoji:
                    pilmoji.text((-t_bbox[0] + 10, -t_bbox[1] + 10), final_title, font=label_font, fill="white")
            else:
                ImageDraw.Draw(title_img).text(
                    (-t_bbox[0] + 10, -t_bbox[1] + 10), final_title, font=label_font, fill="white"
                )
            if crop := title_img.getbbox():
                title_img = title_img.crop(crop)

        spacing = int(label_font.getlength(" ") * 1.5)
        content_w = lv_italic.width + (spacing + title_img.width if title_img else 0)
        content_h = max(lv_italic.height, title_img.height if title_img else 0)
        label_w = int(content_w + 28)
        label_h = int(content_h + 20)
        badge = Image.new("RGBA", (label_w, label_h), (0, 0, 0, 0))
        ImageDraw.Draw(badge).rounded_rectangle((0, 0, label_w, label_h), radius=12, fill=label_bg_color)

        cur_x = (label_w - content_w) / 2
        badge.paste(lv_italic, (int(cur_x), int((label_h - lv_italic.height) / 2)), mask=lv_italic)
        cur_x += lv_italic.width
        if title_img:
            cur_x += spacing
            badge.paste(title_img, (int(cur_x), int((label_h - title_img.height) / 2)), mask=title_img)
        return badge

    def render_single(
        self,
        name: str,
        avatar_bytes: bytes | None,
        text: str,
        *,
        role: str = "member",
        title: str = "",
        level: int = 0,
        show_title: bool = True,
    ) -> bytes:
        try:
            avatar = Image.open(io.BytesIO(avatar_bytes)).convert("RGBA") if avatar_bytes else Image.new("RGBA", (135, 135), "gray")
        except Exception:
            avatar = Image.new("RGBA", (135, 135), "gray")

        mask = Image.new("L", (135, 135), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, 135, 135), fill=255)
        avatar = avatar.resize((135, 135))
        avatar.putalpha(mask)

        name_font = self._load_font(35, bold=False)
        name_bbox = name_font.getbbox(name or " ")
        name_w = name_bbox[2] - name_bbox[0]
        name_h = name_bbox[3] - name_bbox[1]

        badge = self._build_badge(role, title, level) if show_title else None
        bubble_x, badge_x = 165, 195
        box_img = self._make_dialog_box(text, 0)
        name_x = badge_x + badge.width + 10 if badge else badge_x

        canvas_w = int(max(name_x + name_w, bubble_x + box_img.width) + 50)
        canvas_h = int(box_img.height + 110)
        canvas = Image.new("RGBA", (canvas_w, canvas_h), "#eaedf4")
        canvas.paste(avatar, (20, 20), mask=avatar)
        canvas.paste(box_img, (bubble_x, 82), mask=box_img)
        if badge:
            canvas.paste(badge, (badge_x, 25), mask=badge)

        name_y = 20 + (35 - name_h) // 2
        if _Pilmoji:
            _, n_descent = name_font.getmetrics()
            with _Pilmoji(canvas, emoji_position_offset=(0, max(1, int(n_descent * 0.6)))) as pilmoji:
                pilmoji.text((name_x, name_y), name, font=name_font, fill="#868894")
        else:
            ImageDraw.Draw(canvas).text((name_x, name_y), name, font=name_font, fill="#868894")

        out = io.BytesIO()
        canvas.convert("RGB").save(out, format="JPEG", quality=90)
        return out.getvalue()

    def stitch(self, images_bytes: list[bytes]) -> bytes | None:
        if not images_bytes:
            return None
        opened = [Image.open(io.BytesIO(raw)) for raw in images_bytes]
        try:
            width = max(img.width for img in opened)
            total_height = sum(img.height for img in opened)
            with Image.new("RGB", (width, total_height), "#eaedf4") as canvas:
                y = 0
                for img in opened:
                    canvas.paste(img, (0, y))
                    y += img.height
                out = io.BytesIO()
                canvas.save(out, format="PNG")
                return out.getvalue()
        finally:
            for img in opened:
                img.close()


async def _download_url_bytes(url: str) -> bytes | None:
    candidates = [url]
    if url.startswith("https://"):
        candidates.append("http://" + url[len("https://") :])
    for candidate in candidates:
        try:
            status, _, data = await fetch(candidate, seconds=15)
            if status == 200 and data:
                return data
        except Exception:
            continue
    return None


async def _load_image_source(src: str) -> bytes | None:
    if not src:
        return None
    if src.startswith("base64://"):
        try:
            return base64.b64decode(src[9:])
        except Exception:
            return None
    if src.startswith(("http://", "https://")):
        return await _download_url_bytes(src)
    if src.startswith("file://"):
        from urllib.parse import unquote, urlparse

        parsed = urlparse(src)
        local = unquote(parsed.path or "")
        if os.name == "nt" and local.startswith("/") and len(local) > 2 and local[2] == ":":
            local = local[1:]
        path = Path(local)
    else:
        path = Path(src)
    if path.is_file():
        return path.read_bytes()
    return None


async def _extract_image_from_chain(chain: list[Any]) -> bytes | None:
    import astrbot.api.message_components as Comp

    for seg in chain or []:
        if isinstance(seg, Comp.Image):
            if getattr(seg, "url", None):
                if data := await _load_image_source(seg.url):
                    return data
            if getattr(seg, "file", None):
                if data := await _load_image_source(seg.file):
                    return data
            converter = getattr(seg, "convert_to_file_path", None)
            if callable(converter):
                try:
                    local_path = await converter()
                    if local_path and Path(local_path).is_file():
                        return Path(local_path).read_bytes()
                except Exception as exc:
                    logger.debug(f"[群相册] 转换图片组件路径失败: {exc}")
        elif isinstance(seg, Comp.File):
            name = str(getattr(seg, "name", "") or "").lower()
            if name.endswith(IMAGE_EXTENSIONS) and hasattr(seg, "get_file"):
                try:
                    local_path = await seg.get_file()
                    if local_path and Path(local_path).is_file():
                        return Path(local_path).read_bytes()
                except Exception as exc:
                    logger.warning(f"[群相册] 读取图片文件组件失败: {exc}")
    return None


async def get_first_image(event: Any) -> bytes | None:
    """优先取引用消息中的图片，再取当前消息中的图片。"""
    import astrbot.api.message_components as Comp

    messages = event.get_messages() or []
    reply_seg = next((s for s in messages if isinstance(s, Comp.Reply)), None)
    if reply_seg and getattr(reply_seg, "chain", None):
        if data := await _extract_image_from_chain(reply_seg.chain):
            return data
    return await _extract_image_from_chain(messages)


def get_reply_segment(event: Any) -> Any:
    import astrbot.api.message_components as Comp

    return next((seg for seg in (event.get_messages() or []) if isinstance(seg, Comp.Reply)), None)


def get_reply_text(reply_seg: Any) -> str:
    import astrbot.api.message_components as Comp

    if not reply_seg or not getattr(reply_seg, "chain", None):
        return ""
    parts: list[str] = []
    for seg in reply_seg.chain:
        if isinstance(seg, Comp.Plain):
            parts.append(seg.text or "")
        elif isinstance(seg, Comp.At):
            name = getattr(seg, "name", "") or getattr(seg, "qq", "")
            parts.append(f"@{name} ")
        elif isinstance(seg, Comp.File):
            parts.append(f"[文件: {getattr(seg, 'name', '')}]")
    return "".join(parts).strip()


async def get_avatar(user_id: str) -> bytes | None:
    if not str(user_id).isdigit():
        return None
    try:
        status, _, data = await fetch(AVATAR_URL.format(user_id=user_id), seconds=10)
        return data if status == 200 and data else None
    except Exception as exc:
        logger.warning(f"[群相册] 下载头像失败({user_id}): {exc}")
        return None


async def get_member_rich_info(client: Any, group_id: int, user_id: int) -> dict[str, Any]:
    try:
        info = await client.get_group_member_info(group_id=group_id, user_id=user_id, no_cache=True)
        if isinstance(info, dict):
            return {
                "role": str(info.get("role") or "member"),
                "level": int(info.get("level") or 0),
                "title": str(info.get("title") or ""),
                "nickname": str(info.get("card") or info.get("nickname") or user_id),
            }
    except Exception as exc:
        logger.warning(f"[群相册] 获取群成员信息失败({user_id}): {exc}")
    return {"role": "member", "level": 0, "title": "", "nickname": str(user_id)}


async def check_group_level_permission(event: Any, level_threshold: int) -> tuple[bool, int]:
    if level_threshold <= 0:
        return True, 0
    try:
        info = await event.bot.get_group_member_info(
            group_id=int(event.get_group_id()),
            user_id=int(event.get_sender_id()),
            no_cache=True,
        )
        level = int((info or {}).get("level") or 0)
        role = str((info or {}).get("role") or "member")
        if role in {"owner", "admin"} or level >= level_threshold:
            return True, level
        return False, level
    except Exception as exc:
        logger.warning(f"[群相册] 获取群成员等级失败，默认放行: {exc}")
        return True, 0


async def _user_display_name(client: Any, group_id: int, user_id: int) -> str:
    if not user_id:
        return "未知"
    try:
        info = await client.get_group_member_info(group_id=group_id, user_id=user_id)
        if isinstance(info, dict) and (info.get("card") or info.get("nickname")):
            return str(info.get("card") or info.get("nickname"))
    except Exception:
        pass
    try:
        info = await client.get_stranger_info(user_id=user_id)
        if isinstance(info, dict) and info.get("nickname"):
            return str(info["nickname"])
    except Exception:
        pass
    return str(user_id)


async def get_message_history(event: Any, count: int) -> list[dict[str, Any]]:
    """获取被引用消息及其之前共 count 条非空文本消息。"""
    reply_seg = get_reply_segment(event)
    if not reply_seg:
        return []
    reply_msg_id = getattr(reply_seg, "id", None) or getattr(reply_seg, "message_id", None)
    if not reply_msg_id:
        return []
    reply_msg_id = str(reply_msg_id)
    group_id = int(event.get_group_id())

    try:
        target_res = await event.bot.get_msg(message_id=reply_msg_id)
        target_time = target_res.get("time") if isinstance(target_res, dict) else None
        if not target_time:
            return []

        for search_count in (100, 1000, 2000, 4000, 8000, 16000, 32000):
            res = await event.bot.get_group_msg_history(
                group_id=group_id, message_seq=0, count=search_count, reverseOrder=False
            )
            messages = res.get("messages", []) if isinstance(res, dict) else res
            if not messages:
                continue
            earliest_time = messages[0].get("time")
            if earliest_time is None or earliest_time > target_time:
                continue

            target_idx = next((i for i, m in enumerate(messages) if str(m.get("message_id")) == reply_msg_id), -1)
            if target_idx == -1:
                continue

            collected: list[dict[str, Any]] = []
            for i in range(target_idx, -1, -1):
                msg = messages[i]
                sender_id = str(msg.get("user_id") or (msg.get("sender") or {}).get("user_id") or "")
                raw_msg = msg.get("message")
                text_parts: list[str] = []
                if isinstance(raw_msg, list):
                    for seg in raw_msg:
                        seg_type = seg.get("type")
                        data = seg.get("data") or {}
                        if seg_type == "text":
                            text_parts.append(str(data.get("text") or ""))
                        elif seg_type == "at":
                            qq = data.get("qq")
                            name = data.get("name")
                            if not name and qq and str(qq).isdigit():
                                name = await _user_display_name(event.bot, group_id, int(qq))
                            if name or qq:
                                text_parts.append(f"@{name or qq} ")
                        elif seg_type == "file":
                            text_parts.append(f"[文件: {data.get('file') or '未知文件'}]")
                elif isinstance(raw_msg, str):
                    text_parts.append(raw_msg)

                text = "".join(text_parts).strip()
                if text:
                    collected.append({"user_id": sender_id, "text": text, "message_id": msg.get("message_id")})
                if len(collected) >= count:
                    break

            collected.reverse()
            return collected
    except Exception as exc:
        logger.error(f"[群相册] 获取历史记录失败: {exc}")
    return []


class QunAlbumService:
    """群相册上传服务：协议端懒探测、默认相册缓存、文字渲染与多模式上传回退。"""

    def __init__(self, data_dir: Path, fonts_dir: Path | None = None):
        self.font_dir = Path(data_dir) / "qun_album_fonts"
        self.font_manager = FontManager(self.font_dir)
        self.renderer = MemeRenderer(self.font_dir, fonts_dir or PLUGIN_DIR / "fonts")
        self._backend: str = "napcat"
        self._backend_client_id: int | None = None
        self._default_album_cache: dict[str, dict[str, str]] = {}

    async def ensure_fonts(self) -> bool:
        return await self.font_manager.ensure_fonts()

    async def detect_backend(self, client: Any) -> str:
        if client is None:
            return self._backend
        cid = id(client)
        if self._backend_client_id == cid:
            return self._backend
        self._backend_client_id = cid
        self._backend = "napcat"
        try:
            version_info = await client.api.call_action("get_version_info")
            app_name = version_info.get("app_name") if isinstance(version_info, dict) else None
            if app_name is None and isinstance(version_info, dict) and isinstance(version_info.get("data"), dict):
                app_name = version_info["data"].get("app_name")
            if app_name == "LLOneBot":
                self._backend = "llbot"
            elif app_name == "SnowLuma":
                self._backend = "snowluma"
            logger.debug(f"[群相册] 探测协议端: app_name={app_name or 'unknown'}, backend={self._backend}")
        except Exception as exc:
            logger.warning(f"[群相册] 探测协议端失败，默认按 NapCat 处理: {exc}")
        return self._backend

    async def get_album_list(self, event: Any) -> list[dict]:
        backend = await self.detect_backend(getattr(event, "bot", None))
        group_id = int(event.get_group_id())
        if backend in {"llbot", "snowluma"}:
            raw = await event.bot.api.call_action("get_group_album_list", group_id=group_id)
        else:
            raw = await event.bot.get_qun_album_list(group_id=group_id)
        return normalize_album_list_response(raw)

    async def find_album(self, event: Any, name: str | None = None) -> dict | None:
        albums = await self.get_album_list(event)
        if not albums:
            return None
        if not name:
            return albums[0]
        for album in albums:
            if (album.get("name") or album.get("album_name")) == name:
                return album
        return None

    async def _upload_with_fallback(
        self,
        event: Any,
        group_id: int,
        album_id: Any,
        album_name: str,
        save_path: Path,
        image_bytes: bytes,
    ) -> None:
        backend = await self.detect_backend(getattr(event, "bot", None))
        file_path = str(save_path.absolute())
        file_uri = f"file://{save_path.absolute()}"
        file_base64 = f"base64://{base64.b64encode(image_bytes).decode('ascii')}"
        last_error: Exception | None = None

        if backend == "llbot":
            for mode, files_value in (
                ("raw_path", [file_path]),
                ("file_uri", [file_uri]),
                ("base64", [file_base64]),
            ):
                try:
                    await event.bot.api.call_action(
                        "upload_group_album",
                        group_id=group_id,
                        album_id=str(album_id),
                        files=files_value,
                    )
                    return
                except Exception as exc:
                    last_error = exc
                    logger.warning(f"[群相册] 上传失败(llbot/{mode}): {exc}")
            raise last_error or RuntimeError("上传群相册失败")

        for mode, file_value in (
            ("raw_path", file_path),
            ("base64", file_base64),
            ("file_uri", file_uri),
        ):
            try:
                if backend == "snowluma":
                    await event.bot.api.call_action(
                        "upload_image_to_qun_album",
                        group_id=group_id,
                        album_id=str(album_id),
                        album_name=str(album_name),
                        file=file_value,
                    )
                else:
                    await event.bot.upload_image_to_qun_album(
                        group_id=group_id,
                        album_id=str(album_id),
                        album_name=str(album_name),
                        file=file_value,
                    )
                return
            except Exception as exc:
                last_error = exc
                logger.warning(f"[群相册] 上传失败({backend}/{mode}): {exc}")
        raise last_error or RuntimeError("上传群相册失败")

    async def render_reply_meme(self, event: Any, show_title: bool) -> bytes | None:
        reply_seg = get_reply_segment(event)
        if not reply_seg:
            return None
        text = get_reply_text(reply_seg)
        sender_id = str(getattr(reply_seg, "sender_id", "") or "")
        if not text or not sender_id:
            return None
        group_id = int(event.get_group_id())
        info = await get_member_rich_info(event.bot, group_id, int(sender_id)) if sender_id.isdigit() else {
            "role": "member", "level": 0, "title": "", "nickname": sender_id
        }
        avatar = await get_avatar(sender_id)
        return await asyncio.to_thread(
            self.renderer.render_single,
            info["nickname"],
            avatar,
            text,
            role=info["role"],
            title=info["title"],
            level=info["level"],
            show_title=show_title,
        )

    async def render_stitched_meme(self, event: Any, messages: list[dict[str, Any]], show_title: bool) -> bytes | None:
        group_id = int(event.get_group_id())
        rendered: list[bytes] = []
        for msg in messages:
            uid = str(msg.get("user_id") or "")
            text = str(msg.get("text") or "").strip()
            if not text:
                continue
            info = await get_member_rich_info(event.bot, group_id, int(uid)) if uid.isdigit() else {
                "role": "member", "level": 0, "title": "", "nickname": uid or "未知"
            }
            avatar = await get_avatar(uid)
            img = await asyncio.to_thread(
                self.renderer.render_single,
                info["nickname"],
                avatar,
                text,
                role=info["role"],
                title=info["title"],
                level=info["level"],
                show_title=show_title,
            )
            if img:
                rendered.append(img)
        if not rendered:
            return None
        return await asyncio.to_thread(self.renderer.stitch, rendered)

    def _config_default_album(self, cfg: dict, group_id: str) -> str:
        for entry in cfg.get("default_albums") or []:
            if isinstance(entry, dict) and str(entry.get("group_id") or "") == group_id:
                return str(entry.get("album_name") or "").strip()
        return ""

    async def upload(self, event: Any, rest: str, cfg: dict, temp_files: Any) -> str | None:
        """执行上传群相册。返回错误提示字符串；上传成功返回 None。"""
        level_threshold = max(0, int(cfg.get("level_threshold", 0) or 0))
        allowed, current_level = await check_group_level_permission(event, level_threshold)
        if not allowed:
            return f"你的群等级({current_level})不足，需要达到 {level_threshold} 级才能使用此指令"

        group_id_str = str(event.get_group_id() or "")
        if not group_id_str.isdigit():
            return "该指令仅支持在 QQ 群聊中使用"
        group_id = int(group_id_str)

        album_arg, stitch_count = parse_upload_args(rest)
        resolved_from_config = False
        if not album_arg:
            album_arg = self._config_default_album(cfg, group_id_str) or None
            resolved_from_config = bool(album_arg)

        # 解析目标相册（支持单数字参数在无同名相册时回退为“默认相册 + 拼接条数”）
        used_cache = False
        album_id: Any = None
        resolved_album_name = ""

        if album_arg:
            cached = self._default_album_cache.get(group_id_str, {})
            if resolved_from_config and cached.get("album_name") == album_arg:
                album_id = cached["album_id"]
                resolved_album_name = album_arg
                used_cache = True
            else:
                album = await self.find_album(event, album_arg)
                if not album and stitch_count is None and album_arg.isdigit() and 1 <= int(album_arg) <= MAX_STITCH_COUNT:
                    stitch_count = int(album_arg)
                    album_arg = self._config_default_album(cfg, group_id_str) or None
                    resolved_from_config = bool(album_arg)
                    album = await self.find_album(event, album_arg)
                if not album:
                    return f"未找到群相册：{album_arg}" if album_arg else "该群暂无可用群相册"
                album_id = album.get("album_id")
                resolved_album_name = str(album.get("name") or album.get("album_name") or album_arg or "")
                if resolved_from_config and album_id:
                    self._default_album_cache[group_id_str] = {
                        "album_name": album_arg,
                        "album_id": str(album_id),
                    }
        else:
            album = await self.find_album(event, None)
            if not album:
                return "该群暂无可用群相册"
            album_id = album.get("album_id")
            resolved_album_name = str(album.get("name") or album.get("album_name") or "")

        show_title = bool(cfg.get("show_title", True))
        if stitch_count:
            messages = await get_message_history(event, stitch_count)
            if not messages:
                return "获取历史消息失败，请确保引用了消息且消息存在"
            image_bytes = await self.render_stitched_meme(event, messages, show_title=show_title)
        else:
            image_bytes = await get_first_image(event) or await self.render_reply_meme(event, show_title=show_title)

        if not image_bytes:
            return "请引用包含图片或文字的消息，或在指令中附带图片"

        ext = detect_image_ext(image_bytes)
        save_path = Path(temp_files.write(image_bytes, f".{ext}", "album"))
        try:
            try:
                await self._upload_with_fallback(event, group_id, album_id, resolved_album_name, save_path, image_bytes)
            except Exception:
                if not used_cache:
                    raise
                self._default_album_cache.pop(group_id_str, None)
                refreshed = await self.find_album(event, album_arg)
                if not refreshed:
                    raise
                album_id = refreshed.get("album_id")
                resolved_album_name = str(refreshed.get("name") or refreshed.get("album_name") or album_arg or "")
                await self._upload_with_fallback(event, group_id, album_id, resolved_album_name, save_path, image_bytes)
        except Exception as exc:
            logger.error(f"[群相册] 上传图片到相册 {resolved_album_name} 失败: {exc}")
            return f"❌ 上传群相册失败：{exc}"
        finally:
            save_path.unlink(missing_ok=True)

        logger.info(f"[群相册] 上传图片到相册 {resolved_album_name} 成功")
        return None
