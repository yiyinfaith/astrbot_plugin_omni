"""梗图抽象猜词，使用柠柚 API。"""

from __future__ import annotations

import json
import time

from astrbot.api import logger

from .common import fetch

DEFAULT_URL = "https://api.nycnm.cn/api/v2/gengtu"
PENDING_TTL_SECONDS = 30 * 60
PENDING_MAX_SIZE = 500
IMAGE_HEADERS = {
    "Referer": "https://www.xiaohongshu.com/",
    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
}


class Gengtu:
    def __init__(self):
        self.pending: dict[str, int] = {}
        self._pending_ts: dict[str, float] = {}

    def _prune_pending(self) -> None:
        now = time.monotonic()
        expired = [k for k, ts in self._pending_ts.items() if now - ts > PENDING_TTL_SECONDS]
        for k in expired:
            self._pending_ts.pop(k, None)
            self.pending.pop(k, None)
        while len(self.pending) > PENDING_MAX_SIZE:
            oldest = next(iter(self.pending))
            self.pending.pop(oldest, None)
            self._pending_ts.pop(oldest, None)

    def set_pending(self, session_key: str, qid: int) -> None:
        self._prune_pending()
        self.pending.pop(session_key, None)
        self.pending[session_key] = qid
        self._pending_ts[session_key] = time.monotonic()

    def get_pending(self, session_key: str) -> int | None:
        self._prune_pending()
        return self.pending.get(session_key)

    def pop_pending(self, session_key: str) -> int | None:
        self._pending_ts.pop(session_key, None)
        return self.pending.pop(session_key, None)

    async def _call(self, url: str, params: dict, seconds: float) -> dict | None:
        status, _, body = await fetch(url or DEFAULT_URL, params=params, seconds=seconds)
        if status != 200:
            logger.error(f"[梗图] 接口返回 HTTP {status}")
            return None
        try:
            data = json.loads(body.decode("utf-8", errors="ignore"))
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    async def fetch_question(self, url: str, key: str, seconds: float) -> tuple[int, str] | None:
        data = await self._call(url, {"apikey": key}, seconds)
        pdata = data.get("data") if isinstance(data, dict) else None
        question = pdata.get("question") if isinstance(pdata, dict) else None
        if not isinstance(question, dict):
            return None
        qid, image = question.get("id"), question.get("image")
        if isinstance(qid, int) and not isinstance(qid, bool) and isinstance(image, str) and image:
            return qid, image
        return None

    async def download_image(self, image_url: str, seconds: float) -> bytes | None:
        try:
            status, ctype, body = await fetch(image_url, headers=IMAGE_HEADERS, seconds=seconds)
        except Exception as exc:
            logger.error(f"[梗图] 图片下载失败: {exc}")
            return None
        if status != 200 or not body:
            return None
        if (
            ctype.lower().startswith("image/")
            or body[:4] in (b"\x89PNG", b"RIFF", b"GIF8")
            or body[:2] == b"\xff\xd8"
        ):
            return body
        return None

    async def verify(self, url: str, key: str, qid: int, answer: str, seconds: float):
        """返回 (提示消息, 是否正确 or None, 正确答案 or None)。"""
        data = await self._call(url, {"check": qid, "answer": answer, "apikey": key}, seconds)
        if data is None:
            return "❌ 校验失败，请稍后重试", None, None
        message = str(data.get("message", "") or "")
        pdata = data.get("data") if isinstance(data.get("data"), dict) else {}
        correct = pdata.get("correct") if isinstance(pdata.get("correct"), bool) else None
        answer_text = pdata.get("correct_answer") if isinstance(pdata.get("correct_answer"), str) else None
        if not message:
            if correct is True:
                message = "✅ 回答正确！"
            elif correct is False:
                message = "❌ 回答不正确！"
            else:
                message = "❌ 校验返回异常，请稍后重试"
        return message, correct, answer_text

    async def hint(self, url: str, key: str, qid: int, seconds: float) -> str | None:
        data = await self._call(url, {"check": qid, "answer": "", "apikey": key}, seconds)
        pdata = (data or {}).get("data")
        answer = pdata.get("correct_answer") if isinstance(pdata, dict) else None
        return answer if isinstance(answer, str) and answer else None
