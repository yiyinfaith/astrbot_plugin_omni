"""手动压缩上下文：用 AstrBot 自带的摘要压缩器处理当前对话，并原地写回。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any

from .rewind import CONFLICT_MESSAGE, _is_conflict_error, load_history

# 正在回复时先等这一轮结束再压缩，超过这个时间就请用户稍后再试
LOCK_WAIT_SECONDS = 15


@asynccontextmanager
async def _session_lock(umo: str):
    """占用会话锁：压缩期间新消息会排队，避免和正在进行的对话互相覆盖。"""
    from astrbot.core.utils.session_lock import session_lock_manager

    lock = session_lock_manager.acquire_lock(umo)
    await asyncio.wait_for(lock.__aenter__(), LOCK_WAIT_SECONDS)
    try:
        yield
    finally:
        await lock.__aexit__(None, None, None)


async def _pick_provider(context: Any, umo: str, provider_id: str) -> Any:
    """优先用 AstrBot 里设置的压缩模型，没设置或不可用时用当前会话的对话模型。"""
    from astrbot.core.provider import Provider

    provider = context.get_provider_by_id(provider_id) if provider_id else None
    if isinstance(provider, Provider):
        return provider
    try:
        return await context.get_using_provider_async(umo=umo)
    except ValueError:
        return None


def build_report(cid: str, tokens: tuple[int, int], messages: tuple[int, int], request: dict) -> str:
    before, after = tokens
    lines = [
        f"✅ 上下文压缩成功（ID: {cid[:8]}...）",
        f"上下文 Token（估算）: {before:,} → {after:,}（减少 {(before - after) / before:.1%}）",
        f"消息数: {messages[0]:,} → {messages[1]:,}",
        f"压缩模型: {request.get('model') or request.get('provider_id') or '未知'}",
    ]
    usage = request.get("usage")
    if usage:
        total, cached = usage.get("input_tokens") or 0, usage.get("cached_input_tokens") or 0
        lines += [
            f"压缩消耗 输入（缓存）: {cached:,}",
            f"压缩消耗 输入（其他）: {total - cached:,}",
            f"压缩消耗 输出: {usage.get('output_tokens') or 0:,}",
        ]
    return "\n".join(lines)


async def compact(context: Any, conv_mgr: Any, umo: str) -> tuple[bool, str]:
    """压缩当前对话，返回（是否已写回，给用户的回复）。没有写回时对话保持原样。"""
    try:
        async with _session_lock(umo):
            return await _compact_locked(context, conv_mgr, umo)
    except TimeoutError:
        return False, CONFLICT_MESSAGE
    except Exception as exc:
        if _is_conflict_error(exc):
            return False, CONFLICT_MESSAGE
        raise


async def _compact_locked(context: Any, conv_mgr: Any, umo: str) -> tuple[bool, str]:
    from astrbot.core.agent.context.compressor import LLMSummaryCompressor
    from astrbot.core.agent.context.token_counter import EstimateTokenCounter
    from astrbot.core.agent.message import dump_messages, load_messages
    from astrbot.core.config.agent_runner import resolve_context_compression_config

    agent = context.get_config(umo=umo).get("agent") or {}
    if agent.get("runtime", "astrbot") != "astrbot":
        return False, "当前使用第三方 Agent，对话不由 AstrBot 保存，无法压缩 ❌"
    cid = await conv_mgr.get_curr_conversation_id(umo)
    conversation = await conv_mgr.get_conversation(umo, cid) if cid else None
    if not conversation:
        return False, "当前没有对话 ❌"
    try:
        messages = load_messages(load_history(conversation.history))
    except (ValueError, TypeError):
        return False, "对话历史格式异常，无法压缩 ❌"
    counter = EstimateTokenCounter()
    before = counter.count_tokens(messages)
    if not before:
        return False, "当前对话没有内容，无需压缩"

    settings = resolve_context_compression_config((agent.get("config") or {}).get("compression") or {})
    provider = await _pick_provider(context, umo, settings["llm_compress_provider_id"])
    if provider is None:
        return False, "未配置对话模型，无法压缩 ❌"

    request: dict = {}

    async def record_request(response: Any) -> None:
        request.update(response.data)

    compressed = await LLMSummaryCompressor(
        provider=provider,
        keep_recent_ratio=settings["llm_compress_keep_recent_ratio"],
        instruction_text=settings["llm_compress_instruction"],
        token_counter=counter,
        request_event_emitter=record_request,
    )(list(messages))

    if compressed == messages:
        if request:
            return False, "压缩失败：模型没有返回摘要，对话没有改动 ❌"
        return False, "当前对话没有可压缩的内容"
    after = counter.count_tokens(compressed)
    if after >= before:
        return False, f"当前对话只有约 {before:,} Token，已经很短，无需压缩"

    # /reset、/new 和其他插件的写入不经过会话锁，写回前确认对话没有变化
    latest = await conv_mgr.get_conversation(umo, cid)
    if latest is None or latest.history != conversation.history or await conv_mgr.get_curr_conversation_id(umo) != cid:
        return False, "压缩期间对话发生了变化，这次压缩没有生效，请重试 ❌"
    # token_usage 清零，否则下一轮会按压缩前的用量再触发一次自动压缩
    await conv_mgr.update_conversation(
        umo, cid, history=dump_messages(compressed, include_temporary=True), token_usage=0
    )
    return True, build_report(cid, (before, after), (len(messages), len(compressed)), request)
