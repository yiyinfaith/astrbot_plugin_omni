"""对话回退：通过合规会话接口创建回退分支并可在下一次对话前切回原对话。"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

try:
    from astrbot.core.conversation_mgr import ConversationConflictError
except Exception:  # pragma: no cover

    class ConversationConflictError(Exception):
        pass


CONFLICT_MESSAGE = "当前会话正在处理中，请稍后再试 ❌"


def _is_conflict_error(exc: Exception) -> bool:
    return isinstance(exc, ConversationConflictError) or type(exc).__name__ == "ConversationConflictError"


MAX_ROUNDS = 10
EXPIRE_SECONDS = 30 * 60
USAGE = "用法：/回退 [轮数]（1-10，默认 1）；/取消回退 恢复刚才删掉的对话"
_SYSTEM_MARKERS = ("<RAG", "Memory>", "history_knowledge")
_REMINDER = re.compile(r"<system_reminder>.*?(</system_reminder>|$)", re.S)


@dataclass
class Backup:
    conversation_id: str
    messages: list[dict]
    rounds: int
    created: float = field(default_factory=time.time)
    expected_history: list[dict] | None = None
    original_cid: str = ""


def parse_rounds(text: str) -> int | None:
    """解析回退轮数，空白默认 1，非法返回 None。"""
    text = (text or "").strip()
    if not text:
        return 1
    try:
        rounds = int(text)
    except ValueError:
        return None
    return rounds if 1 <= rounds <= MAX_ROUNDS else None


def load_history(raw) -> list[dict]:
    """解析会话历史，兼容被双重序列化的旧数据。"""
    if not raw:
        return []
    data = raw
    for _ in range(2):
        if isinstance(data, str):
            data = json.loads(data)
    if not isinstance(data, list):
        raise ValueError("对话历史不是消息列表")
    return data


def split_rounds(history: list[dict], rounds: int) -> tuple[list[dict], list[dict]] | None:
    """以每条 user 消息为一轮的起点切出最近 rounds 轮；被中断、没有回复的提问也算一轮。"""
    if rounds <= 0:
        return None
    starts = [i for i, msg in enumerate(history) if isinstance(msg, dict) and msg.get("role") == "user"]
    if len(starts) < rounds:
        return None
    cut = starts[-rounds]
    return history[:cut], history[cut:]


def _has_assistant_content(content: Any) -> bool:
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        return len(content) > 0
    return content is not None


def _clean_user_message(msg: dict) -> dict:
    content = msg.get("content")
    if not isinstance(content, (str, list)):
        content = "" if content is None else str(content)
    return {"role": "user", "content": content}


def _clean_assistant_message(msg: dict) -> dict:
    content = msg.get("content")
    if not isinstance(content, (str, list)):
        content = "" if content is None else str(content)
    return {"role": "assistant", "content": content}


def extract_replay_turns(messages: list[dict]) -> list[tuple[dict, dict | None]]:
    """把历史消息整理为合规的 (user_msg, assistant_msg | None) 轮次列表。

    带工具调用的中间消息会收敛为该轮最终 assistant 回复，避免缺失 tool_call_id 触发上游接口报错。
    """
    turns: list[list[dict | None]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "user":
            turns.append([_clean_user_message(msg), None])
        elif role == "assistant" and turns:
            content = msg.get("content")
            if not _has_assistant_content(content) and msg.get("tool_calls"):
                continue
            if _has_assistant_content(content):
                turns[-1][1] = _clean_assistant_message(msg)
    return [(u, a) for u, a in turns if u is not None]


async def _replay_turns(conv_mgr, cid: str, turns: list[tuple[dict, dict | None]]) -> None:
    """仅使用合规的 add_message_pair / append_message 接口逐轮写入保留的历史。"""
    for user_msg, assistant_msg in turns:
        if assistant_msg is not None:
            await conv_mgr.add_message_pair(
                cid=cid,
                user_message=user_msg,
                assistant_message=assistant_msg,
            )
        else:
            content = user_msg.get("content", "")
            if not isinstance(content, (str, list)):
                content = str(content or "")
            await conv_mgr.append_message(content, cid=cid)


async def _safe_delete_conversation(conv_mgr, umo: str, cid: str) -> None:
    if not cid:
        return
    delete_fn = getattr(conv_mgr, "delete_conversation", None)
    if not callable(delete_fn):
        return
    try:
        await delete_fn(umo, cid)
    except Exception:
        pass


def _plain(content) -> str:
    """提取消息里用户能看到的文字，去掉 AstrBot 注入的 system_reminder、知识库等内容。"""
    if isinstance(content, list):
        parts = [
            str(item.get("text") or "")
            for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        ]
        text = "".join(p for p in parts if not any(m in p for m in _SYSTEM_MARKERS))
    else:
        text = content if isinstance(content, str) else str(content or "")
    return _REMINDER.sub("", text).strip()


def _short(text: str, limit: int = 50) -> str:
    text = text.replace("\n", " ")
    return text[:limit] + ("..." if len(text) > limit else "")


def preview(messages: list[dict]) -> str:
    rounds: list[list[str]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "user":
            rounds.append([_plain(msg.get("content")), ""])
        elif role == "assistant" and rounds:
            text = _plain(msg.get("content"))
            if not text and msg.get("tool_calls"):
                text = "[工具调用]"
            if text:
                rounds[-1][1] = text
    lines = []
    for i, (user, bot) in enumerate(rounds, 1):
        lines.append(f"第 {i} 轮:\n👤: {_short(user) or '[空内容]'}\n🤖: {_short(bot) or '[未完成/已停止]'}")
    return "\n\n".join(lines)


class Rewinder:
    """按会话保存回退前原对话引用。会话里发起新的对话后备份作废，30 分钟后也会过期。"""

    def __init__(self) -> None:
        self.backups: dict[str, Backup] = {}
        self._gen: dict[str, int] = {}
        self.lock = asyncio.Lock()

    def _prune(self) -> None:
        now = time.time()
        for key in [k for k, b in self.backups.items() if now - b.created > EXPIRE_SECONDS]:
            del self.backups[key]

    def drop(self, umo: str) -> None:
        self._gen[umo] = self._gen.get(umo, 0) + 1
        self.backups.pop(umo, None)

    async def drop_and_cleanup(self, conv_mgr, umo: str) -> None:
        """作废回退备份；若用户已在回退分支继续对话，顺手清理不再需要的原对话副本。"""
        self._gen[umo] = self._gen.get(umo, 0) + 1
        backup = self.backups.pop(umo, None)
        if backup is None or not backup.original_cid or backup.original_cid == backup.conversation_id:
            return
        try:
            curr_cid = await conv_mgr.get_curr_conversation_id(umo)
        except Exception:
            return
        if curr_cid == backup.conversation_id:
            await _safe_delete_conversation(conv_mgr, umo, backup.original_cid)

    async def rewind(self, conv_mgr, umo: str, rounds: int) -> str:
        async with self.lock:
            self._prune()
            gen_before = self._gen.get(umo, 0)
            old_cid = await conv_mgr.get_curr_conversation_id(umo)
            conversation = await conv_mgr.get_conversation(umo, old_cid) if old_cid else None
            if not conversation:
                return "当前没有对话 ❌"
            try:
                history = load_history(conversation.history)
            except (ValueError, TypeError):
                return "对话历史格式异常，无法回退 ❌"
            parts = split_rounds(history, rounds)
            if parts is None:
                count = sum(1 for m in history if isinstance(m, dict) and m.get("role") == "user")
                return f"只有 {count} 轮对话，无法回退 {rounds} 轮 ❌"
            kept, removed = parts
            turns = extract_replay_turns(kept)
            try:
                new_cid = await conv_mgr.new_conversation(
                    umo,
                    platform_id=getattr(conversation, "platform_id", None) or None,
                    title=getattr(conversation, "title", None),
                    persona_id=getattr(conversation, "persona_id", None),
                )
            except Exception as exc:
                if _is_conflict_error(exc):
                    return CONFLICT_MESSAGE
                raise

            try:
                await _replay_turns(conv_mgr, new_cid, turns)
            except Exception as exc:
                try:
                    await conv_mgr.switch_conversation(umo, old_cid)
                except Exception:
                    pass
                await _safe_delete_conversation(conv_mgr, umo, new_cid)
                if _is_conflict_error(exc):
                    return CONFLICT_MESSAGE
                raise

            try:
                new_conv = await conv_mgr.get_conversation(umo, new_cid)
                expected_history = load_history(getattr(new_conv, "history", None)) if new_conv else []
            except (ValueError, TypeError):
                expected_history = None

            # 若 await 期间有新对话打断并调用了 drop(umo)，不再写回已作废的备份
            if self._gen.get(umo, 0) == gen_before:
                old = self.backups.get(umo)
                if old and old.conversation_id == old_cid and old.original_cid:
                    # 连续回退：清理上一次产生的中间分支，原对话始终指向最初分支
                    await _safe_delete_conversation(conv_mgr, umo, old_cid)
                    self.backups[umo] = Backup(
                        conversation_id=new_cid,
                        messages=removed + old.messages,
                        rounds=rounds + old.rounds,
                        expected_history=expected_history,
                        original_cid=old.original_cid,
                    )
                else:
                    self.backups[umo] = Backup(
                        conversation_id=new_cid,
                        messages=removed,
                        rounds=rounds,
                        expected_history=expected_history,
                        original_cid=old_cid,
                    )
        return f"🗑️ 已回退 {rounds} 轮对话:\n\n{preview(removed)}\n\n💡 下一次对话前发送 /取消回退 可以恢复"

    async def restore(self, conv_mgr, umo: str) -> str:
        async with self.lock:
            self._prune()
            backup = self.backups.get(umo)
            if backup is None:
                return "没有可恢复的对话 ❌"
            curr_cid = await conv_mgr.get_curr_conversation_id(umo)
            if curr_cid != backup.conversation_id:
                self.drop(umo)
                return "当前已切换到其他对话，原回退备份已失效 ❌"
            rewound_conv = await conv_mgr.get_conversation(umo, backup.conversation_id)
            if rewound_conv is None:
                self.drop(umo)
                return "当前对话已不存在，无法恢复 ❌"
            try:
                current_history = load_history(rewound_conv.history)
            except (ValueError, TypeError):
                return "对话历史格式异常，无法恢复 ❌"
            if backup.expected_history is not None and current_history != backup.expected_history:
                self.drop(umo)
                return "对话内容已发生变化，无法恢复 ❌"

            target_cid = backup.original_cid or backup.conversation_id
            original_conv = await conv_mgr.get_conversation(umo, target_cid)
            if original_conv is None:
                self.drop(umo)
                return "原对话已不存在，无法恢复 ❌"
            try:
                await conv_mgr.switch_conversation(umo, target_cid)
            except Exception as exc:
                if _is_conflict_error(exc):
                    return CONFLICT_MESSAGE
                raise
            if target_cid != backup.conversation_id:
                await _safe_delete_conversation(conv_mgr, umo, backup.conversation_id)
            self.drop(umo)
        return f"✅ 已恢复 {backup.rounds} 轮对话"
