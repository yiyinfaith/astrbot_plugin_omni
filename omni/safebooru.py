"""Safebooru 图片。"""

from __future__ import annotations

import difflib
import json
from functools import lru_cache
from pathlib import Path
from urllib.parse import urljoin

from .common import ASSET_DIR, fetch

POSTS_URL = "https://safebooru.org/index.php"
RANDOM_URL = "https://safebooru.org/index.php?page=post&s=random"
RANDOM_XPATH = "/html/body/div[5]/div/div[2]/div[1]/div[2]/div[1]/img"


@lru_cache(maxsize=1)
def tag_mapping() -> dict[str, str]:
    """中文标签 -> safebooru 标签。"""
    data = json.loads((ASSET_DIR / "safebooru_tags.json").read_text(encoding="utf-8"))
    data.pop("right_tag_cn", None)
    return data


def resolve_tag(tag: str) -> str:
    """英文标签原样使用；中文按映射表匹配，匹配不到就原样使用。"""
    cleaned = (tag or "").strip()
    if not cleaned:
        return cleaned
    mapping = tag_mapping()
    if cleaned in mapping.values():
        return cleaned
    if cleaned in mapping:
        return mapping[cleaned]
    # 纯 ASCII（如未收录英文标签或组合标签）原样透传，不做误匹配
    if cleaned.isascii():
        return cleaned
    cn_keys = [k for k in mapping if not k.isascii()]
    matches = difflib.get_close_matches(cleaned, cn_keys, n=1, cutoff=0.6)
    return mapping[matches[0]] if matches else cleaned


class Safebooru:
    def __init__(self, data_dir: Path):
        self.usage_file = Path(data_dir) / "safebooru_usage.json"
        try:
            loaded = json.loads(self.usage_file.read_text(encoding="utf-8"))
            self.usage = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            self.usage = {}

    def _save(self) -> None:
        try:
            self.usage_file.parent.mkdir(parents=True, exist_ok=True)
            self.usage_file.write_text(json.dumps(self.usage, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    async def pick(self, tag: str, limit: int) -> dict:
        """按使用次数轮换同一标签下的图片，返回 post 字典。"""
        query = resolve_tag(tag)
        params = {"page": "dapi", "s": "post", "q": "index", "tags": query, "limit": int(limit or 100), "json": 1}
        status, _, body = await fetch(POSTS_URL, params=params, seconds=20)
        if status != 200:
            raise RuntimeError("无法获取图片数据，请稍后重试。")
        try:
            posts = json.loads(body.decode("utf-8", errors="ignore") or "[]")
        except ValueError:
            posts = []
        if not isinstance(posts, list):
            posts = []
        valid_posts = [p for p in posts if isinstance(p, dict) and p.get("file_url")]
        if not valid_posts:
            raise RuntimeError("未找到相关图片。")
        count = int(self.usage.get(query, 0))
        post = valid_posts[count % len(valid_posts)]
        self.usage[query] = count + 1
        self._save()
        return post

    @staticmethod
    async def random_image() -> tuple[str, str]:
        """返回 (图片链接, 标签)。"""
        import lxml.html

        status, _, body = await fetch(RANDOM_URL, seconds=20)
        if status != 200:
            raise RuntimeError("请求随机图片失败，请稍后重试。")
        text = body.decode("utf-8", errors="ignore").strip()
        if not text:
            raise RuntimeError("随机图片页面返回空内容。")
        try:
            doc = lxml.html.fromstring(text)
        except Exception as exc:
            raise RuntimeError("解析随机图片页面失败。") from exc
        elements = doc.xpath(RANDOM_XPATH) or doc.xpath('//img[@id="image"]')
        if not elements:
            raise RuntimeError("未能找到随机图片。")
        img = elements[0]
        raw_src = (img.get("src") or "").strip()
        src = urljoin(RANDOM_URL, raw_src) if raw_src else ""
        if not src.startswith(("http://", "https://")):
            raise RuntimeError("未能获取有效的随机图片链接。")
        return src, img.get("alt") or "未知标签"
