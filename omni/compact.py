"""查看和手动压缩上下文。压缩用 AstrBot 自带的摘要压缩器，并原地写回。

报告里的上下文 Token 指模型接口实际收到的输入，包含人格、工具说明和历史：
压缩前取这个对话最近一次请求的实际用量；压缩后带上同样的人格和工具发一次极短的请求来实测。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from astrbot.api import logger

from .rewind import CONFLICT_MESSAGE, _is_conflict_error, load_history

# 正在回复时先等这一轮结束再压缩，超过这个时间就请用户稍后再试
LOCK_WAIT_SECONDS = 15
MEASURE_TIMEOUT_SECONDS = 60
MEASURE_PROMPT = "只回复数字 1"
MAX_PROMPTS = 200
THIRD_PARTY_MESSAGE = "当前使用第三方 Agent，上下文不由 AstrBot 保存，无法查看或压缩 ❌"


class PromptCache:
    """记住各对话最近一轮用的人格、工具和附在消息上的临时提示，压缩后实测上下文时原样带上。

    只放内存，重启后重新积累。临时提示由 AstrBot 和其他插件逐条附加，不存进历史，但接口每次都会收到。
    """

    def __init__(self) -> None:
        self._items: dict[str, tuple[Any, Any, list]] = {}

    def remember(self, run_context: Any) -> None:
        session = getattr(getattr(run_context, "context", None), "agent_session", None)
        cid = getattr(session, "session_id", None)
        if not cid:
            return
        messages = getattr(run_context, "messages", None) or []
        system = messages[0] if messages and messages[0].role == "system" else None
        user = next((m for m in reversed(messages) if m.role == "user" and not m._turn_continuation), None)
        content = user.content if user is not None and isinstance(user.content, list) else []
        extras = [part for part in content if getattr(part, "_no_save", False)]
        self._items.pop(cid, None)
        self._items[cid] = (system, getattr(run_context, "tools", None), extras)
        if len(self._items) > MAX_PROMPTS:
            del self._items[next(iter(self._items))]

    def get(self, cid: str) -> tuple[Any, Any, list] | None:
        return self._items.get(cid)


@dataclass
class _Compacted:
    cid: str
    messages: list
    old_count: int
    old_usage: int
    estimate: tuple[int, int]
    request: dict
    agent_config: dict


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
    change = f"（减少 {(before - after) / before:.1%}）" if after < before else ""
    lines = [
        f"✅ 上下文压缩成功（ID: {cid[:8]}...）",
        f"上下文 Token变化: {before:,} → {after:,}{change}",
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


async def _last_request(context: Any, cid: str) -> Any:
    """这个对话最近一次有用量记录的模型请求。"""
    from sqlmodel import col, select

    from astrbot.core.db.po import ChatRequestStat

    async with context.get_db().get_db() as session:
        return await session.scalar(
            select(ChatRequestStat)
            .where(ChatRequestStat.conversation_id == cid, col(ChatRequestStat.token_input_other).is_not(None))
            .order_by(col(ChatRequestStat.id).desc())
            .limit(1)
        )


async def _actual_input(context: Any, cid: str, recorded: int) -> tuple[Any, int | None]:
    """最近一次请求的记录，以及模型接口当前实际收到的上下文 Token；没有可用记录时后者为 None。"""
    last = await _last_request(context, cid)
    if last is None or not recorded:
        return last, None
    # 上次请求之后又压缩过时，那次请求的用量已经过时，对话里记下的值会更小，以它为准
    return last, min((last.token_input_other or 0) + (last.token_input_cached or 0), recorded)


def _context_limit(provider: Any, model: str, agent_config: dict) -> int:
    """模型的上下文上限，取值顺序和 AstrBot 自动压缩一致。"""
    from astrbot.core.config.agent_runner import resolve_context_compression_config
    from astrbot.core.utils.llm_metadata import LLM_METADATAS

    limit = provider.provider_config.get("max_context_tokens", 0) if provider else 0
    if limit > 0:
        return limit
    if model in LLM_METADATAS:
        return LLM_METADATAS[model]["limit"]["context"]
    return resolve_context_compression_config(agent_config.get("compression") or {})["fallback_max_context_tokens"]


async def describe(context: Any, conv_mgr: Any, umo: str) -> str:
    """当前上下文有多长：模型接口最近一次实际收到的全部输入，不是历次请求的累计。"""
    agent = context.get_config(umo=umo).get("agent") or {}
    if agent.get("runtime", "astrbot") != "astrbot":
        return THIRD_PARTY_MESSAGE
    cid = await conv_mgr.get_curr_conversation_id(umo)
    conversation = await conv_mgr.get_conversation(umo, cid) if cid else None
    if not conversation:
        return "当前没有对话 ❌"
    messages = load_history(conversation.history)
    if not messages:
        return "当前对话是空的，还没有上下文"
    last, tokens = await _actual_input(context, cid, conversation.token_usage or 0)
    if not tokens:
        return "这个对话还没有请求记录（刚新建或刚回退），聊一句后再查看"
    provider = context.get_provider_by_id(last.provider_id)
    limit = _context_limit(provider, last.provider_model, agent.get("config") or {})
    # 有的模型元数据里上限是 0，表示不知道
    usage = f"{tokens:,} / {limit:,}（{tokens / limit:.1%}）" if limit > 0 else f"{tokens:,}（未知模型上限）"
    return "\n".join([
        f"📊 当前上下文（ID: {cid[:8]}...）",
        f"上下文 Token: {usage}",
        f"历史消息数: {len(messages):,}",
        f"模型: {last.provider_model}",
        "包含人格、工具说明、临时提示和全部历史",
    ])


async def _measure(context: Any, umo: str, done: _Compacted, prompt: tuple[Any, Any, list], last: Any) -> int | None:
    """用压缩后的上下文发一次极短的请求，返回模型接口报告的输入 Token。"""
    from astrbot.core.provider.modalities import sanitize_contexts_by_modalities

    provider = await _pick_provider(context, umo, last.provider_id if last else "")
    if provider is None:
        return None
    system, tools, extras = prompt
    if tools is not None and (done.agent_config.get("misc") or {}).get("tool_schema_mode") == "skills_like":
        tools = tools.get_light_tool_set()
    contexts, _ = sanitize_contexts_by_modalities(
        [*([system] if system else []), *done.messages], provider.provider_config.get("modalities")
    )
    same_provider = last is not None and provider.provider_config.get("id") == last.provider_id
    response = await asyncio.wait_for(
        provider.text_chat(
            prompt=MEASURE_PROMPT,
            extra_user_content_parts=extras or None,
            contexts=contexts,
            func_tool=tools,
            model=last.provider_model if same_provider else None,
            request_max_retries=1,
        ),
        MEASURE_TIMEOUT_SECONDS,
    )
    return (response.usage.input or None) if response.usage else None


async def _context_tokens(context: Any, umo: str, done: _Compacted, prompts: PromptCache) -> tuple[int, int]:
    """压缩前后模型接口收到的上下文 Token。某一侧拿不到实际值时，用历史的估算差值从另一侧推出。"""
    before = after = last = None
    try:
        last, before = await _actual_input(context, done.cid, done.old_usage)
    except Exception as exc:
        logger.warning(f"[上下文压缩] 读取请求用量失败: {exc}")
    prompt = prompts.get(done.cid)
    if prompt is not None:
        try:
            after = await _measure(context, umo, done, prompt, last)
        except Exception as exc:
            logger.warning(f"[上下文压缩] 实测压缩后的上下文失败: {type(exc).__name__}: {exc}")
    old, new = done.estimate
    if before and after:
        return before, after
    if after:
        return after + old - new, after
    if before:
        return before, max(before - old + new, new)
    return old, new


async def compact(context: Any, conv_mgr: Any, umo: str, prompts: PromptCache) -> tuple[bool, str]:
    """压缩当前对话，返回（是否已写回，给用户的回复）。没有写回时对话保持原样。"""
    try:
        async with _session_lock(umo):
            done = await _compact_locked(context, conv_mgr, umo)
    except TimeoutError:
        return False, CONFLICT_MESSAGE
    except Exception as exc:
        if _is_conflict_error(exc):
            return False, CONFLICT_MESSAGE
        raise
    if isinstance(done, str):
        return False, done
    # 对话已经写回，实测不再占用会话锁，不耽误用户继续聊天
    tokens = await _context_tokens(context, umo, done, prompts)
    try:
        latest = await conv_mgr.get_conversation(umo, done.cid)
        if latest is not None and not latest.token_usage:
            await conv_mgr.update_conversation(umo, done.cid, token_usage=tokens[1])
    except Exception as exc:
        logger.warning(f"[上下文压缩] 保存上下文用量失败: {exc}")
    return True, build_report(done.cid, tokens, (done.old_count, len(done.messages)), done.request)


async def _compact_locked(context: Any, conv_mgr: Any, umo: str) -> _Compacted | str:
    """压缩并写回；没有写回时返回原因。"""
    from astrbot.core.agent.context.compressor import LLMSummaryCompressor
    from astrbot.core.agent.context.token_counter import EstimateTokenCounter
    from astrbot.core.agent.message import dump_messages, load_messages
    from astrbot.core.config.agent_runner import resolve_context_compression_config

    agent = context.get_config(umo=umo).get("agent") or {}
    if agent.get("runtime", "astrbot") != "astrbot":
        return THIRD_PARTY_MESSAGE
    cid = await conv_mgr.get_curr_conversation_id(umo)
    conversation = await conv_mgr.get_conversation(umo, cid) if cid else None
    if not conversation:
        return "当前没有对话 ❌"
    try:
        messages = load_messages(load_history(conversation.history))
    except (ValueError, TypeError):
        return "对话历史格式异常，无法压缩 ❌"
    counter = EstimateTokenCounter()
    before = counter.count_tokens(messages)
    if not before:
        return "当前对话没有内容，无需压缩"

    settings = resolve_context_compression_config((agent.get("config") or {}).get("compression") or {})
    provider = await _pick_provider(context, umo, settings["llm_compress_provider_id"])
    if provider is None:
        return "未配置对话模型，无法压缩 ❌"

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
            return "压缩失败：模型没有返回摘要，对话没有改动 ❌"
        return "当前对话没有可压缩的内容"
    after = counter.count_tokens(compressed)
    if after >= before:
        return f"当前对话只有约 {before:,} Token，已经很短，无需压缩"

    # /reset、/new 和其他插件的写入不经过会话锁，写回前确认对话没有变化
    latest = await conv_mgr.get_conversation(umo, cid)
    if latest is None or latest.history != conversation.history or await conv_mgr.get_curr_conversation_id(umo) != cid:
        return "压缩期间对话发生了变化，这次压缩没有生效，请重试 ❌"
    # token_usage 先清零，否则下一轮会按压缩前的用量再触发一次自动压缩
    await conv_mgr.update_conversation(
        umo, cid, history=dump_messages(compressed, include_temporary=True), token_usage=0
    )
    return _Compacted(
        cid=cid,
        messages=compressed,
        old_count=len(messages),
        old_usage=conversation.token_usage or 0,
        estimate=(before, after),
        request=request,
        agent_config=agent.get("config") or {},
    )
