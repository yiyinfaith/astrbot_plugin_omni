"""综合插件：把零散的娱乐与工具小功能集中到一个插件，每个功能独立开关。

AstrBot 按处理函数所在模块绑定插件，所以带装饰器的函数都留在本文件，具体实现放在 omni/ 下。
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from functools import partial
from pathlib import Path

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageEventResult, filter
from astrbot.api.star import Context, Star, StarTools
from astrbot.api.provider import ProviderRequest
from astrbot.core.agent.message import TextPart

from .omni import (
    ccb,
    fun,
    ipquery,
    markdown2img,
    plot_tools,
    qrcode_tool,
    restart,
    simple,
    status,
    tagger,
    tarot,
    translation,
    weather,
    zanwo,
)
from .omni.common import (
    PLUGIN_DIR,
    PLUGIN_NAME,
    SKIP_SHIKI,
    ImageWaiter,
    TempFiles,
    command_rest,
    fetch,
    image_bytes,
    image_suffix,
    load_history,
    message_images,
    section,
    sender_key,
    today,
)
from .omni.gengtu import Gengtu
from .omni.safebooru import Safebooru
from .omni.sensoji import EXPLAIN_PROMPT, Sensoji, remove_escaped_emojis
from .omni.compat.command_query import CommandQueryCore
from .omni.compat.llm_executor import LLMExecutorCore
from .omni.compat.modules.auto_cache_cleanup import AutoCacheCleanupModule
from .omni.compat.modules.group_identity_tools import GROUP_IDENTITY_TOOL_NAMES, GroupIdentityToolsModule

# 关闭某个功能时，从 LLM 请求里移除它的函数工具
FEATURE_TOOLS = {
    "calculate": ("calculate",),
    "math_plotter": ("plot_math",),
    "sensoji": ("explain_fortune",),
    "weather": ("get_weather",),
    "llm_tools": (
        "execute_command",
        "query_commands",
    ),
}
# 处理函数 -> 所属功能。功能关闭时把这些指令设为禁用，不再被匹配，也不会出现在指令列表里
HANDLER_FEATURES = {
    "left_brain": "left_brain", "history_today": "history_today", "dot_matrix": "dot_matrix",
    "look_leg": "look_leg", "emoji_mix": "emoji_mix", "emoji_mix_compact": "emoji_mix", "jrrp": "jrrp", "sensoji_draw": "sensoji", "sensoji_change": "sensoji",
    "sensoji_explain": "sensoji", "tarot_reading": "tarot", "gengtu_question": "gengtu",
    "gengtu_answer": "gengtu", "random_image": "safebooru", "tag": "tagger", "qrcode": "qrcode",
    "weather_cmd": "weather", "translate_cmd": "translation", "ip_query": "ipquery", "whois_query": "ipquery",
    "like_me": "zanwo", "like_text": "zanwo", "subscribe_like": "zanwo",
    "restart_system": "restart", "ccb_cmd": "ccb", "ccb_rank": "ccb",
}
# 渲染服务打开页面的时限（毫秒），以及单次渲染请求的总时限（秒）
RENDER_PAGE_TIMEOUT_MS = 20000
RENDER_TIMEOUT = 90


class OmniPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        # The command executor and command catalog share one configuration
        # section so they appear together in the WebUI.
        llm_tools_config = self._cfg("llm_tools")
        self._llm_executor = LLMExecutorCore(context, llm_tools_config)
        self._command_query = CommandQueryCore(context, llm_tools_config)
        self._group_identity_tools = GroupIdentityToolsModule(context=context, logger=logger)
        self._cache_cleanup = AutoCacheCleanupModule(
            logger=logger,
            config_getter=lambda: context.get_config() if hasattr(context, "get_config") else {},
        )
        self.data_dir = Path(StarTools.get_data_dir(PLUGIN_NAME))
        self.temp = TempFiles(self.data_dir / "tmp", max_age=3600)
        self.gengtu = Gengtu()
        self.safebooru = Safebooru(self.data_dir)
        self.sensoji = Sensoji(self.data_dir, PLUGIN_DIR / "fonts")
        # 旧数据在 AstrBot 的 data 目录下，插件数据目录是 data/plugin_data/<插件名>
        self.ccb_store = ccb.Store(self.data_dir / "ccb.json", self.data_dir.parent.parent / "ccb.json")
        self.ccb_cooldown = ccb.Cooldown()
        self.ccb_names = ccb.NameCache()
        self._card_lock = asyncio.Lock()  # 卡片放大绘制较占内存，一次只画一张
        self.tag_waiter = ImageWaiter()
        self.qr_waiter = ImageWaiter()
        self.restart_state = restart.RestartStateStore(self.data_dir / "restart_state.json")
        self.dashboard_client = restart.DashboardClient(context)
        self.restart_scheduler = restart.RestartScheduler(context, self.dashboard_client.restart)
        self._math = None
        self._plot_lock = asyncio.Lock()  # pyplot 不是线程安全的，一次只画一张
        self._background: set[asyncio.Task] = set()

    async def initialize(self):
        self._apply_feature_switches()
        try:
            await self._llm_executor._initialize()
        except Exception as exc:
            logger.warning(f"[综合插件] 初始化 LLM 指令执行器失败: {exc}")
        context_config = self._cfg("context_optimization")
        if context_config.get("provide_group_identity_tools", True):
            self._group_identity_tools.install()
        self._cache_cleanup.configure(enabled=context_config.get("auto_cleanup_astrbot_cache", True))
        self._cache_cleanup.start()
        if self._on("ccb"):
            try:
                await self.ccb_store.group("")  # 提前读入数据，首次启用时在这里导入旧数据
            except ccb.StoreError as exc:
                logger.error(f"[CCB] {exc}")
        if self._on("restart"):
            await self.dashboard_client.initialize()
            restart_cfg = self._cfg("restart")
            if restart_cfg.get("timed_restart", False):
                await self.restart_scheduler.start(str(restart_cfg.get("restart_cron") or restart.DEFAULT_CRON))

    def _apply_feature_switches(self) -> None:
        """只改内存里的指令启用状态，不写数据库；修改配置后插件重载时重新生效。"""
        from astrbot.core.star.star_handler import star_handlers_registry

        for handler in star_handlers_registry.get_handlers_by_module_name(type(self).__module__):
            feature = HANDLER_FEATURES.get(handler.handler_name)
            if feature and not self._on(feature):
                handler.enabled = False

    async def terminate(self):
        self._group_identity_tools.terminate()
        self._cache_cleanup.terminate()
        await self.restart_scheduler.shutdown()
        await self.dashboard_client.terminate()
        try:
            await self._llm_executor.terminate()
        except Exception:
            pass
        pending = list(self._background)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        await self.ccb_store.close()

    # ------------------------------------------------------------ 公共

    def _command_takes(self, event: AstrMessageEvent, handler_name: str) -> bool:
        """同名指令已经匹配到这条消息，或在面板里被停用时，关键词匹配不再处理。"""
        from astrbot.core.star.star_handler import star_handlers_registry

        activated = event.get_extra("activated_handlers") or []
        return any(
            not handler.enabled or handler in activated
            for handler in star_handlers_registry.get_handlers_by_module_name(type(self).__module__)
            if handler.handler_name == handler_name
        )

    def _on(self, feature: str) -> bool:
        cfg = section(self.config, feature)
        return bool(cfg.get("enabled", cfg.get("enable", True)))  # llm_tools 和 ccb 的开关键是 enabled

    def _cfg(self, feature: str) -> dict:
        return section(self.config, feature)

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _llm_text(self, event: AstrMessageEvent, prompt: str, system_prompt: str, **kwargs) -> str:
        umo = event.unified_msg_origin
        provider_id = await self.context.get_current_chat_provider_id(umo)
        if not provider_id:
            raise RuntimeError("未配置对话模型")
        try:
            resp = await self.context.llm_generate(
                chat_provider_id=provider_id, prompt=prompt, system_prompt=system_prompt, **kwargs
            )
        except TypeError:
            resp = await self.context.llm_generate(
                chat_provider_id=provider_id, prompt=prompt, system_prompt=system_prompt
            )
        return (resp.completion_text or "").strip()

    def _image_file(self, data: bytes, prefix: str = "omni") -> str:
        return self.temp.write(data, image_suffix(data), prefix)

    async def _render_html(
        self,
        tmpl: str,
        data: dict,
        *,
        options: dict | None = None,
        return_url: bool = False,
        umo: str | None = None,
        prefix: str = "render",
    ) -> str:
        """用 AstrBot 的渲染服务把 HTML 模板转成图片，默认返回插件临时目录里的图片路径。

        渲染服务的 Jinja2 不自动转义，所以在这里统一开启；要原样输出的内容在模板里写 `| safe`。
        """
        if "AstrBotT2IShiki" not in tmpl:
            tmpl += SKIP_SHIKI
        tmpl = f"{{% autoescape true %}}{tmpl}{{% endautoescape %}}"
        options = {"timeout": RENDER_PAGE_TIMEOUT_MS, **(options or {})}
        error = "渲染服务没有返回图片"
        for _ in range(2):
            result = await asyncio.wait_for(
                self.html_render(tmpl, data, return_url=return_url, options=options, umo=umo), RENDER_TIMEOUT
            )
            if return_url:
                return result
            # 服务端出错时，AstrBot 会把错误内容也存成图片文件，要看文件头才知道成没成功
            source = Path(result)
            content = await asyncio.to_thread(source.read_bytes)
            source.unlink(missing_ok=True)
            if content.startswith((b"\x89PNG", b"\xff\xd8")):
                return self._image_file(content, prefix)
            error = f"渲染服务没有返回图片: {content[:200].decode('utf-8', errors='replace')}"
        raise RuntimeError(error)

    def _renderer(self, event: AstrMessageEvent, prefix: str):
        """绑定当前会话的渲染函数，按会话所用的配置文件选择渲染服务。"""
        return partial(self._render_html, umo=event.unified_msg_origin, prefix=prefix)

    def _nycnm(self) -> tuple[str, float]:
        cfg = self._cfg("nycnm")
        return str(cfg.get("api_key") or ""), float(cfg.get("timeout") or 10)

    # ------------------------------------------------------------ LLM 请求钩子

    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest):
        """关闭的功能不把函数工具交给 LLM；开启 Markdown 转图片时注入使用说明。"""
        context_config = self._cfg("context_optimization")
        if context_config.get("auto_cleanup_astrbot_cache", True):
            self._cache_cleanup.begin_request_activity()
        tool_set = getattr(req, "func_tool", None)
        if tool_set is not None:
            for feature, names in FEATURE_TOOLS.items():
                if not self._on(feature):
                    for name in names:
                        tool_set.remove_tool(name)
            # 群身份只有 QQ 群聊能查
            if event.get_platform_name() != "aiocqhttp" or not event.get_group_id():
                for name in GROUP_IDENTITY_TOOL_NAMES:
                    tool_set.remove_tool(name)
        if self._on("markdown2img"):
            # 不改系统提示词，以免影响前缀缓存；临时内容只随本轮请求发送，不写进对话历史
            guide = f"<markdown_image_guide>\n{markdown2img.INSTRUCTION.strip()}\n</markdown_image_guide>"
            req.extra_user_content_parts.append(TextPart(text=guide).mark_as_temp())

    @filter.on_decorating_result()
    async def on_decorating_result(self, event: AstrMessageEvent):
        """把回复里 <md>...</md> 包裹的内容渲染成图片。"""
        if self._cfg("context_optimization").get("auto_cleanup_astrbot_cache", True):
            self._cache_cleanup.begin_send_activity()
        if not self._on("markdown2img"):
            return
        result = event.get_result()
        chain = getattr(result, "chain", None)
        if not chain or not any(isinstance(c, Comp.Plain) and "<md>" in (c.text or "") for c in chain):
            return
        new_chain = []
        for item in chain:
            if not (isinstance(item, Comp.Plain) and "<md>" in (item.text or "")):
                new_chain.append(item)
                continue
            for kind, content in markdown2img.split_markdown(item.text):
                if kind == "text":
                    new_chain.append(Comp.Plain(content))
                    continue
                try:
                    path = await markdown2img.render(self._renderer(event, "md"), content)
                    new_chain.append(Comp.Image.fromFileSystem(path))
                except Exception as exc:
                    logger.error(f"[Markdown 转图片] 渲染失败: {exc}")
                    new_chain.append(Comp.Plain(f"--- Markdown 渲染异常 ---\n{content}"))
        result.chain = new_chain

    @filter.on_llm_response(priority=1000)
    async def on_llm_response(self, event: AstrMessageEvent, response):
        if self._cfg("context_optimization").get("auto_cleanup_astrbot_cache", True):
            self._cache_cleanup.end_request_activity()

    @filter.on_agent_begin(priority=1000)
    async def on_agent_begin(self, event: AstrMessageEvent, run_context):
        if self._cfg("context_optimization").get("auto_cleanup_astrbot_cache", True):
            self._cache_cleanup.begin_activity()

    @filter.on_agent_done(priority=1000)
    async def on_agent_done(self, event: AstrMessageEvent, run_context, response):
        if self._cfg("context_optimization").get("auto_cleanup_astrbot_cache", True):
            self._cache_cleanup.end_activity()

    @filter.after_message_sent(priority=1000)
    async def on_after_message_sent(self, event: AstrMessageEvent):
        if self._cfg("context_optimization").get("auto_cleanup_astrbot_cache", True):
            self._cache_cleanup.end_send_activity()

    @filter.on_astrbot_loaded(priority=1000)
    async def on_astrbot_loaded(self):
        if self._cfg("context_optimization").get("auto_cleanup_astrbot_cache", True):
            self._cache_cleanup.start()
        self._notify_restart_done()  # WebChat 不触发平台加载钩子，在这里补发

    @filter.on_platform_loaded()
    async def on_platform_loaded(self):
        self._notify_restart_done()

    def _notify_restart_done(self) -> None:
        """发起重启的平台加载后发送完成通知。等待连接放到后台，不拖慢其他平台启动。"""
        if not self._on("restart"):
            return
        state = self.restart_state.load()
        if state is None:
            return
        platform = self.context.get_platform_inst(state.platform_id)
        if platform is None:
            return
        self.restart_state.clear()  # 先清除，避免后续平台加载时重复通知
        self._spawn(self._send_restart_done(platform, state))

    async def _send_restart_done(self, platform, state: restart.RestartState) -> None:
        cfg = self._cfg("restart")
        raw_wait = cfg.get("restart_wait_seconds", 10)
        try:
            wait_seconds = max(0, int(10 if raw_wait is None or raw_wait == "" else raw_wait))
        except (TypeError, ValueError):
            wait_seconds = 10
        try:
            ready = await restart.wait_platform_ready(platform, state, wait_seconds)
            if not ready:
                return
            msg = restart.format_restart_message(
                str(cfg.get("restart_message") or restart.DEFAULT_DONE_MESSAGE),
                time.time() - state.start_ts,
            )
            from astrbot.api.event import MessageChain

            await self.context.send_message(session=state.umo, message_chain=MessageChain().message(msg))
        except Exception as exc:
            logger.warning(f"[重启] 发送重启完成通知失败: {exc}")

    # ------------------------------------------------------------ 任意消息：等待发图

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_any_message(self, event: AstrMessageEvent):
        if self._cfg("context_optimization").get("auto_cleanup_astrbot_cache", True):
            self._cache_cleanup.mark_activity()
        # 这条消息本身就是识图、二维码指令时由指令处理。指令名可能在面板里改过，所以看实际触发了哪个指令
        running = {
            handler.handler_name for handler in event.get_extra("activated_handlers") or []
            if handler.handler_module_path == __name__
        }
        if "tag" not in running:
            async for result in self._tag_waiting(event):
                yield result
        if "qrcode" not in running:
            async for result in self._qr_waiting(event):
                yield result

    # ------------------------------------------------------------ 娱乐小功能

    @filter.command("左右脑互搏")
    async def left_brain(self, event: AstrMessageEvent, rounds: int = 3):
        """[回合数]，让 AI 的左右脑互相攻击，默认 3 回合"""
        if not self._on("left_brain"):
            return
        try:
            max_rounds = max(1, int(self._cfg("left_brain").get("max_rounds", 10) or 10))
        except (TypeError, ValueError):
            max_rounds = 10
        try:
            rounds = max(1, min(int(rounds), max_rounds))
        except (TypeError, ValueError):
            rounds = min(3, max_rounds)
        try:
            for i in range(rounds):
                name, prompt = fun.battle_prompt(i)
                text = await self._llm_text(event, "发动攻击：", prompt, temperature=1.5, max_tokens=50)
                yield event.plain_result(f"【{name}】\n{text}\n" + "═" * 20)
                await asyncio.sleep(1)
        except Exception as exc:
            yield event.plain_result(f"💥 战场崩溃：{exc}")
            return
        end_text, end_img = random.choice(fun.ENDINGS)
        chain = []
        try:
            status, _, data = await fetch(end_img, seconds=10)
            if status == 200 and data:
                chain.append(Comp.Image.fromFileSystem(self._image_file(data, "battle")))
        except Exception:
            pass
        chain.append(Comp.Plain(("" if chain else "🎲") + f"\n🏁 最终结果：{end_text}"))
        yield event.chain_result(chain)

    @filter.command("历史上的今天")
    async def history_today(self, event: AstrMessageEvent):
        """查看历史上的今天发生的事件"""
        if not self._on("history_today"):
            return
        key, seconds = self._nycnm()
        try:
            kind, payload = await fun.history_today(
                key, str(self._cfg("history_today").get("format") or "image"), seconds
            )
        except Exception as exc:
            logger.warning(f"[历史上的今天] 获取失败: {exc}")
            yield event.plain_result("抱歉，暂时无法获取历史上的今天，请稍后再试。")
            return
        if kind == "image":
            yield event.image_result(self._image_file(payload, "history"))
        else:
            yield event.plain_result(payload)

    @filter.command("点阵字")
    async def dot_matrix(self, event: AstrMessageEvent):
        """<内容> <填充字>，用填充字拼出点阵字"""
        if not self._on("dot_matrix"):
            return
        parsed = fun.parse_dot_matrix(event.message_str or "")
        if not parsed:
            yield event.plain_result(fun.DOT_USAGE)
            return
        content, fill = parsed
        try:
            art = await asyncio.to_thread(fun.dot_matrix, content, fill)
        except Exception as exc:
            logger.error(f"[点阵字] 生成失败: {exc}")
            yield event.plain_result("抱歉，生成点阵字失败，请稍后再试。")
            return
        yield event.plain_result(f".\n{art}")

    @filter.command("看看腿")
    async def look_leg(self, event: AstrMessageEvent):
        """随机看看腿"""
        if not self._on("look_leg"):
            return
        try:
            data = await fun.look_leg(str(self._cfg("look_leg").get("api") or ""))
        except Exception as exc:
            logger.warning(f"[看看腿] 获取失败: {exc}")
            yield event.plain_result("抱歉，暂时无法获取图片，请稍后再试。")
            return
        yield event.image_result(self._image_file(data, "leg"))

    @filter.command("合成")
    async def emoji_mix(self, event: AstrMessageEvent):
        """<两个 Emoji>，把两个表情合成一张图，如 😀😭"""
        async for result in self._emoji_mix(event):
            yield result

    @filter.regex(r"^合成\S")
    async def emoji_mix_compact(self, event: AstrMessageEvent):
        """指令名后不加空格的写法：/合成😀😭"""
        # 正则不像指令那样要求唤醒，这里补上：必须带前缀、@机器人或在私聊中
        if not event.is_at_or_wake_command or self._command_takes(event, "emoji_mix"):
            return
        async for result in self._emoji_mix(event):
            yield result

    async def _emoji_mix(self, event: AstrMessageEvent):
        if not self._on("emoji_mix"):
            return
        emojis = fun.parse_emoji_mix((event.message_str or "").strip())
        if emojis is None:
            return
        if len(emojis) != 2:
            yield event.plain_result(fun.EMOJI_USAGE)
            return
        try:
            url = await fun.emoji_mix(emojis[0], emojis[1])
        except Exception as exc:
            yield event.plain_result(str(exc) if "合成失败" in str(exc) else "Emoji 合成请求失败，请稍后再试")
            return
        try:
            status, _, data = await fetch(url, seconds=15)
            if status == 200 and data:
                yield event.image_result(self._image_file(data, "emoji"))
                return
        except Exception:
            pass
        yield event.plain_result(f"🎨 Emoji合成结果：\n{emojis[0]} + {emojis[1]} =\n查看合成图片：{url}")

    # ------------------------------------------------------------ LLM 指令执行与查询

    @filter.llm_tool(name="execute_command")
    async def execute_command(self, event: AstrMessageEvent, **kwargs):
        """让 LLM 按当前会话权限执行 AstrBot 指令。不确定指令名时先用 query_commands 搜索。

        Args:
            command(string): 要执行的指令名，不含前缀。
            args(string): 指令参数，可留空。
            at_user_id_list(array[string]): 需要 @ 的用户 ID，可留空。
            at_qq_list(array[string]): at_user_id_list 的兼容参数名。
            reply_image_url(string): 需要引用的图片 URL，可留空。
            as_bot(boolean): 是否以 Bot 身份执行，默认 false。
        """
        if not self._on("llm_tools"):
            return json.dumps({"success": False, "error": "LLM 指令工具已关闭"}, ensure_ascii=False)
        return await self._llm_executor.execute_command(event, **kwargs)

    @filter.llm_tool(name="query_commands")
    async def query_commands(
        self, event: AstrMessageEvent, action: str = "search", keyword: str = "", enabled_only: bool = False
    ) -> str:
        """查询当前 Bot 配置里的指令和插件。回答有哪些插件、某插件是否启用、有什么功能（包括你自己的插件功能）之前，先用 plugins 查询实时状态，列当前启用的插件时传 enabled_only=true。以查询结果为准，不要凭目录、README 或旧对话判断；搜索不到指令不代表插件不存在或未启用。结果只适用于当前 Bot 与配置，不可套用到其他 Bot。

        Args:
            action(string): search 按关键词搜索指令（结果已含描述和别名，通常够用），detail 查询一条指令的详细用法，executable 列出 execute_command 能执行的指令，plugins 查询插件的安装与启用状态，plugin_commands 列出插件提供的指令
            keyword(string): search 为功能词、插件名、指令名或别名（必填）；detail 为指令名（必填）；executable、plugins、plugin_commands 为插件名，留空表示全部
            enabled_only(boolean): 只用于 plugins，true 时只列出当前配置启用的插件
        """
        if not self._on("llm_tools"):
            return json.dumps({"success": False, "message": "指令查询工具已关闭"}, ensure_ascii=False)
        action, keyword = str(action or "").strip().lower() or "search", str(keyword or "").strip()
        query = self._command_query
        if action == "search":
            return await query.search_command(event, keyword=keyword)
        if action == "detail":
            return await query.get_command_detail(event, command_name=keyword)
        if action == "executable":
            return await self._llm_executor.list_executable_commands(event, category=keyword)
        if action == "plugins":
            # 模型偶尔把布尔值写成字符串
            only = enabled_only if isinstance(enabled_only, bool) else str(enabled_only).strip().lower() == "true"
            return await query.get_plugin_status(event, keyword, only)
        if action == "plugin_commands":
            return await query.list_plugin_commands(event, plugin_name=keyword)
        return json.dumps(
            {"success": False, "message": "action 只能是 search / detail / executable / plugins / plugin_commands"},
            ensure_ascii=False,
        )

    # ------------------------------------------------------------ 今日人品

    @filter.command("今日人品")
    async def jrrp(self, event: AstrMessageEvent):
        """查看今日人品（1～100），每人每天固定"""
        if not self._on("jrrp"):
            return
        yield event.plain_result(simple.jrrp(str(event.get_sender_id()), event.get_sender_name()))

    # ------------------------------------------------------------ CCB

    @filter.command("ccb")
    async def ccb_cmd(self, event: AstrMessageEvent):
        """[@群友]，和对方 CCB 一次；不 @ 人时查看自己的 CCB 信息"""
        if not self._on("ccb"):
            return
        settings = ccb.Settings.load(self._cfg("ccb"))
        group_id = str(event.get_group_id() or "")
        telegram = event.get_platform_name() == "telegram"
        sender = self._ccb_user(event)
        bot = self._onebot(event)
        # QQ 官方机器人的消息里，@ 机器人自己写成 qq_official，和它的 self_id 不一样
        ignored = {str(event.get_self_id()), "qq_official", "all", ""}
        mention = next(
            (seg for seg in event.get_messages() if isinstance(seg, Comp.At) and str(seg.qq) not in ignored), None
        )
        left = self.ccb_cooldown.remaining(sender)
        try:
            if mention is None:
                name = await self.ccb_names.get(bot, sender, event.get_sender_name())
                records = await self.ccb_store.group(group_id)
                yield event.plain_result(
                    await ccb.info_text(records, sender, name, left, self.ccb_names, bot, private=not group_id)
                )
                return
            if left:
                yield event.plain_result(f"嘻嘻，你已经一滴不剩了，养胃还剩 {ccb.duration_text(left)}")
                return
            if self.ccb_cooldown.hit(sender, settings):
                yield event.plain_result("冲得出来吗你就冲，再冲就给你折了")
                return
            target = str(mention.qq).lower() if telegram else str(mention.qq)
            if target == sender and not settings.allow_self:
                yield event.plain_result("兄啊金箔怎么还能捅到自己的啊（恼）")
                return
            fallback = event.get_sender_name() if target == sender else getattr(mention, "name", "")
            name = await self.ccb_names.get(bot, target, fallback)
            protected = settings.white_list
            if telegram:
                protected = [item.removeprefix("@").lower() for item in protected]
            if target in protected:
                yield event.plain_result(f"{name} 的后门被后户之神霸占了，不能ccb（悲")
                return
            result = ccb.roll(settings)
            # QQ 昵称随时能查；其他平台查不到，把这次见到的存下来
            seen = {} if bot else {target: ccb.clean_name(fallback), sender: ccb.clean_name(event.get_sender_name())}
            count, avatars = await asyncio.gather(
                self.ccb_store.add(group_id, target, sender, result.volume, seen),
                ccb.fetch_avatars([target] if bot else [], 640),
            )
        except ccb.StoreError as exc:
            logger.error(f"[CCB] {exc}")
            yield event.plain_result("CCB 数据读写失败，这次没有记上，请让管理员查看日志。")
            return
        text, ending = ccb.result_text(name, result, count)
        if settings.ban_duration and random.random() < settings.misfire_probability:
            self.ccb_cooldown.ban(sender, settings.ban_duration)
            ending += "\n💥你的牛牛炸膛了！满身疮痍，再起不能（悲）"
        if target not in avatars:  # 非 QQ 平台，或头像没取到
            yield event.plain_result(f"{text}\n{ending}")
            return
        image = Comp.Image.fromFileSystem(self._image_file(avatars[target], "ccb"))
        yield event.chain_result([Comp.Plain(text), image, Comp.Plain(ending)])

    @filter.command("ccb排行", alias={"ccb排行榜"})
    async def ccb_rank(self, event: AstrMessageEvent):
        """查看本群的 CCB 排行榜"""
        if not self._on("ccb"):
            return
        group_id = str(event.get_group_id() or "")
        if not group_id:
            yield event.plain_result("排行榜只能在群聊里查看。")
            return
        try:
            everyone = ccb.ranking(await self.ccb_store.group(group_id))
        except ccb.StoreError as exc:
            logger.error(f"[CCB] {exc}")
            yield event.plain_result("CCB 数据读取失败，请让管理员查看日志。")
            return
        if not everyone:
            yield event.plain_result("本群还没有 CCB 记录。")
            return
        rows = everyone[:ccb.Settings.load(self._cfg("ccb")).rank_size]
        bot = self._onebot(event)
        names = await self.ccb_names.get_many(bot, {row["id"]: row["name"] for row in rows})
        rows = [{**row, "name": names[row["id"]]} for row in rows]
        try:
            avatars = await ccb.fetch_avatars(row["id"] for row in rows) if bot else {}
            async with self._card_lock:
                image = await asyncio.to_thread(
                    ccb.rank_card, rows, people=len(everyone), total=sum(row["num"] for row in everyone), avatars=avatars
                )
            path = self._image_file(image, "ccb")
        except Exception as exc:
            logger.warning(f"[CCB] 排行榜图片渲染失败，改发文字: {exc}")
            yield event.plain_result(ccb.rank_text(rows))
            return
        yield event.image_result(path)

    @staticmethod
    def _ccb_user(event: AstrMessageEvent) -> str:
        """发送者在 CCB 数据里的 ID。Telegram 的 @ 只带用户名，所以有用户名的人统一按用户名记，否则同一个人会算成两个。"""
        if event.get_platform_name() == "telegram":
            user = getattr(getattr(event.message_obj, "raw_message", None), "effective_user", None)
            username = getattr(user, "username", None)
            if isinstance(username, str) and username:
                return username.lower()
        return str(event.get_sender_id())

    @staticmethod
    def _onebot(event: AstrMessageEvent):
        """能查询 QQ 昵称的协议端客户端，其他平台返回 None。"""
        return getattr(event, "bot", None) if event.get_platform_name() == "aiocqhttp" else None

    # ------------------------------------------------------------ 精确计算

    @filter.llm_tool(name="calculate")
    async def calculate_tool(self, event: AstrMessageEvent, expression: str) -> str:
        """精确计算算式。用户问加减乘除、乘方、比较大小等算术问题时调用，不要自己心算。

        Args:
            expression(string): 算式，如 "123.4*5.6-7"、"2**10"、"3/7>0.4"；支持 + - * / // % **、括号、比较运算，以及 sqrt abs round log exp sin cos tan min max pi e
        """
        if not self._on("calculate"):
            return "精确计算工具已关闭"
        return simple.calculate(expression)

    # ------------------------------------------------------------ 浅草寺抽签

    def _sensoji_render(self, title: str, message: str) -> str:
        keep = int(self._cfg("sensoji").get("daily_cleanup", 1))
        return self.sensoji.render(title, message, keep)

    @filter.command("抽签")
    async def sensoji_draw(self, event: AstrMessageEvent):
        """浅草寺抽签，每天一签"""
        if not self._on("sensoji"):
            return
        result = self.sensoji.draw(event.get_sender_id())
        yield event.image_result(await asyncio.to_thread(self._sensoji_render, "抽签结果", result))

    @filter.command("转运")
    async def sensoji_change(self, event: AstrMessageEvent):
        """重新抽签，每日次数有限"""
        if not self._on("sensoji"):
            return
        cfg = self._cfg("sensoji")
        if not cfg.get("enable_change_fortune", True):
            path = await asyncio.to_thread(self._sensoji_render, "功能不可用", "当前管理员已禁用转运功能")
            yield event.image_result(path)
            return
        max_times = int(cfg.get("max_change_fortune_times", 3))
        status, result, _ = self.sensoji.change(event.get_sender_id(), max_times)
        if status == "limit":
            path = await asyncio.to_thread(self._sensoji_render, "转运失败", f"今日转运次数已达上限（{max_times}次）")
        else:
            path = await asyncio.to_thread(self._sensoji_render, "转运结果", result)
        yield event.image_result(path)

    async def _persona_prompt(self, umo: str) -> str:
        manager = getattr(self.context, "persona_manager", None)
        if not manager:
            return ""
        resolver = getattr(manager, "resolve_selected_persona", None)
        if callable(resolver):
            platform_name = ""
            try:
                pid = str(umo).split(":", 1)[0]
                platform = self.context.get_platform_inst(pid)
                platform_name = platform.meta().name if platform else ""
            except Exception:
                pass
            try:
                resolved = await resolver(umo=umo, platform_name=platform_name)
                if isinstance(resolved, tuple) and len(resolved) >= 2:
                    return str((resolved[1] or {}).get("prompt", "") or "")
            except TypeError:
                pass
            except Exception:
                return ""
        try:
            persona = await manager.get_default_persona_v3(umo)
            return str((persona or {}).get("prompt", "") or "")
        except Exception:
            return ""

    async def _sensoji_explain(self, event: AstrMessageEvent):
        umo = event.unified_msg_origin
        message = self.sensoji.today_result(event.get_sender_id()) or "今日尚未抽签"
        provider_id = ""
        get_pid = getattr(self.context, "get_current_chat_provider_id", None)
        llm_generate = getattr(self.context, "llm_generate", None)
        if callable(get_pid) and callable(llm_generate):
            try:
                provider_id = str(await get_pid(umo) or "").strip()
            except Exception:
                provider_id = ""
        provider = self.context.get_using_provider(umo) if not provider_id else None
        if not provider_id and provider is None:
            yield event.plain_result("解签需要先配置对话模型")
            return
        contexts = []
        try:
            manager = getattr(self.context, "conversations", None) or self.context.conversation_manager
            cid = await manager.get_curr_conversation_id(umo)
            if cid:
                conversation = await manager.get_conversation(umo, cid)
                history = getattr(conversation, "history", None)
                contexts = load_history(history) if history else []
        except Exception as exc:
            logger.debug(f"[抽签] 读取对话上下文失败: {exc}")
        try:
            system_prompt = await self._persona_prompt(umo)
            prompt_text = EXPLAIN_PROMPT.format(message=message)
            if provider_id and callable(llm_generate):
                resp = await llm_generate(
                    chat_provider_id=provider_id,
                    prompt=prompt_text,
                    contexts=contexts,
                    system_prompt=system_prompt,
                )
            else:
                resp = await provider.text_chat(
                    prompt=prompt_text,
                    contexts=contexts,
                    system_prompt=system_prompt,
                )
        except Exception as exc:
            logger.error(f"[抽签] 解签失败: {exc}")
            yield event.plain_result("解签失败，请稍后再试")
            return
        text = remove_escaped_emojis(resp.completion_text)
        yield event.image_result(await asyncio.to_thread(self._sensoji_render, "解签结果", text))

    @filter.command("解签")
    async def sensoji_explain(self, event: AstrMessageEvent):
        """解读今天抽到的签"""
        if not self._on("sensoji"):
            return
        async for result in self._sensoji_explain(event):
            yield result

    @filter.llm_tool("explain_fortune")
    async def explain_fortune_tool(self, event: AstrMessageEvent):
        """Explain the result of a fortune from Sensoji Temple.应当在`解签``解释一下抽的签`时被调用。"""
        if not self._on("sensoji"):
            return
        async for result in self._sensoji_explain(event):
            yield result

    # ------------------------------------------------------------ 塔罗牌

    @filter.command("塔罗牌")
    async def tarot_reading(self, event: AstrMessageEvent):
        """[单张] [问题]，抽牌并解读，默认抽三张看过去、现在、未来"""
        if not self._on("tarot"):
            return
        spread, question = tarot.parse(command_rest(event))
        drawn = tarot.draw(spread)
        path = await asyncio.to_thread(tarot.render, drawn, self.temp.new_path(".jpg", "tarot"))
        yield event.image_result(path)
        prompt, system = tarot.prompts(question, drawn, str(self._cfg("tarot").get("interpretation_depth", "详细")))
        yield event.request_llm(prompt=prompt, system_prompt=system)

    # ------------------------------------------------------------ 梗图猜词

    def _gengtu_args(self) -> tuple[str, str, float]:
        key, seconds = self._nycnm()
        return str(self._cfg("gengtu").get("api_url") or ""), key, seconds

    @filter.command("梗图")
    async def gengtu_question(self, event: AstrMessageEvent):
        """获取一道梗图猜词题"""
        if not self._on("gengtu"):
            return
        url, key, seconds = self._gengtu_args()
        if not key:
            yield event.plain_result("❌ 梗图猜词需要柠柚 API Key，请管理员在插件配置「柠柚 API」中填写")
            return
        try:
            question = await self.gengtu.fetch_question(url, key, seconds)
        except Exception as exc:
            logger.error(f"[梗图] 获取题目失败: {exc}")
            question = None
        if not question:
            yield event.plain_result("❌ 获取题目失败，请稍后重试")
            return
        qid, image_url = question
        self.gengtu.set_pending(sender_key(event), qid)
        data = await self.gengtu.download_image(image_url, seconds)
        image = Comp.Image.fromFileSystem(self._image_file(data, "gengtu")) if data else Comp.Image.fromURL(image_url)
        yield event.chain_result([image, Comp.Plain("📝 发送 /答案 你的答案 作答\n💡 猜不出来就只发 /答案 查看答案")])

    @filter.command("答案")
    async def gengtu_answer(self, event: AstrMessageEvent):
        """[内容]，回答梗图题目，不填查看答案"""
        if not self._on("gengtu"):
            return
        key = sender_key(event)
        qid = self.gengtu.get_pending(key)
        if qid is None:
            yield event.plain_result("ℹ️ 当前没有待作答的题目，请先发送 /梗图 获取题目")
            return
        url, api_key, seconds = self._gengtu_args()
        answer = command_rest(event)
        if not answer:
            try:
                correct_answer = await self.gengtu.hint(url, api_key, qid, seconds)
            except Exception as exc:
                logger.error(f"[梗图] 获取答案失败: {exc}")
                correct_answer = None
            if correct_answer:
                self.gengtu.pop_pending(key)
                yield event.plain_result(f"💡 正确答案：{correct_answer}\n再来一题：/梗图")
            else:
                yield event.plain_result("❌ 无法获取正确答案，请稍后重试")
            return
        try:
            message, correct, correct_answer = await self.gengtu.verify(url, api_key, qid, answer, seconds)
        except Exception as exc:
            logger.error(f"[梗图] 校验答案失败: {exc}")
            yield event.plain_result("❌ 校验失败，请稍后重试")
            return
        if correct is None:
            yield event.plain_result(message)
        elif correct:
            self.gengtu.pop_pending(key)
            yield event.plain_result("✅ 回答正确！" + (f"\n📘 正确答案：{correct_answer}" if correct_answer else ""))
        else:
            yield event.plain_result("❌ 回答不正确！再想想，或只发 /答案 查看答案")

    # ------------------------------------------------------------ 随机图片（Safebooru）

    @filter.command("随机图片")
    async def random_image(self, event: AstrMessageEvent):
        """[标签]，发送随机图片，标签支持中文"""
        if not self._on("safebooru"):
            return
        tag = command_rest(event)
        cfg = self._cfg("safebooru")
        try:
            if tag:
                post = await self.safebooru.pick(tag, int(cfg.get("limit", 100)))
                url, tags = post["file_url"], str(post.get("tags", ""))
            else:
                url, tags = await self.safebooru.random_image()
            status, _, data = await fetch(url, seconds=60)
            if status != 200 or not data:
                raise RuntimeError("下载图片失败，请稍后重试。")
        except Exception as exc:
            yield event.plain_result(str(exc) or "获取图片失败，请稍后重试。")
            return
        if cfg.get("display_tags", False):
            yield event.plain_result("Tags: " + tags)
        yield event.image_result(self._image_file(data, "safebooru"))

    # ------------------------------------------------------------ 图片标签识别

    async def _run_tagger(self, event: AstrMessageEvent, image):
        cfg = self._cfg("tagger")
        try:
            data = await image_bytes(image)
            text = await tagger.analyze(
                data,
                api_url=str(cfg.get("api_url") or tagger.DEFAULT_API_URL),
                model=str(cfg.get("model") or tagger.DEFAULT_MODEL),
                general_threshold=float(cfg.get("general_threshold", 0.35)),
                character_threshold=float(cfg.get("character_threshold", 0.85)),
            )
        except Exception as exc:
            text = f"❌ 处理过程中出现错误\n错误信息：{exc}"
        yield event.plain_result(text)

    @filter.command("tag")
    async def tag(self, event: AstrMessageEvent):
        """识别图片标签；带图或引用图片发送，也可先发指令再发图"""
        if not self._on("tagger"):
            return
        images = message_images(event)
        if images:
            self.tag_waiter.cancel(event)
            yield event.plain_result("✅ 已收到图片\n正在分析中...")
            async for result in self._run_tagger(event, images[0]):
                yield result
            return
        seconds = int(self._cfg("tagger").get("wait_seconds", 60))
        self.tag_waiter.start(event, seconds)
        yield event.plain_result(f"{event.get_sender_name()}，请在{seconds}秒内发送一张图片，我将识别图像标签喵~")

    async def _tag_waiting(self, event: AstrMessageEvent):
        images = message_images(event)
        if not images:
            return
        state = self.tag_waiter.state(event)  # 会清掉过期状态，所以先确认有图
        if state == "none" or not self._on("tagger"):
            return
        if state == "expired":
            yield event.plain_result("❌ 超时了，请重新发送 /tag")
            return
        self.tag_waiter.cancel(event)
        yield event.plain_result("✅ 已收到图片\n正在分析中...")
        async for result in self._run_tagger(event, images[0]):
            yield result

    # ------------------------------------------------------------ 二维码

    async def _decode_and_reply(self, event: AstrMessageEvent, image):
        try:
            data = await image_bytes(image)
            results = await asyncio.to_thread(qrcode_tool.decode_qr, data)
        except Exception as exc:
            logger.error(f"[二维码] 解析失败: {exc}")
            yield event.plain_result("❌ 解析过程中发生错误")
            return
        yield event.plain_result(qrcode_tool.format_results(results))

    @filter.command("二维码", alias={"扫码"})
    async def qrcode(self, event: AstrMessageEvent):
        """[内容]，生成二维码；带图或引用图片时识别图中的二维码"""
        if not self._on("qrcode"):
            return
        images = message_images(event)
        if images:
            self.qr_waiter.cancel(event)
            async for result in self._decode_and_reply(event, images[0]):
                yield result
            return
        text = command_rest(event)
        if text:
            try:
                data = await asyncio.to_thread(qrcode_tool.make_qr, text)
            except Exception as exc:
                logger.error(f"[二维码] 生成失败: {exc}")
                yield event.plain_result("❌ 二维码生成失败，请检查内容")
                return
            yield event.image_result(self._image_file(data, "qr"))
            return
        seconds = int(self._cfg("qrcode").get("wait_seconds", 60))
        self.qr_waiter.start(event, seconds)
        yield event.plain_result(qrcode_tool.WAIT_TEXT.format(seconds=seconds))

    async def _qr_waiting(self, event: AstrMessageEvent):
        images = message_images(event)
        if not images:
            return
        state = self.qr_waiter.state(event)
        if state == "none" or not self._on("qrcode"):
            return
        if state == "expired":
            yield event.plain_result("❌ 超时了，请重新发送 /二维码")
            return
        self.qr_waiter.cancel(event)
        async for result in self._decode_and_reply(event, images[0]):
            yield result

    # ------------------------------------------------------------ 天气

    @property
    def api_key(self) -> str:
        """供 decision 等插件读取的心知天气 Key；天气功能关闭时视为未配置。"""
        if not self._on("weather"):
            return ""
        return str(self._cfg("weather").get("seniverse_api_key") or "")

    @property
    def default_city(self) -> str:
        return str(self._cfg("weather").get("default_city") or "上海")

    async def get_current_weather_by_city(self, city: str):
        return await weather.current(self.api_key, city)

    async def get_forecast_weather_by_city(self, city: str):
        return await weather.forecast(self.api_key, city)

    async def _weather(self, event: AstrMessageEvent, city: str | None):
        city = (city or "").strip() or self.default_city
        if not self.api_key:
            yield event.plain_result(weather.NO_KEY)
            return
        now, days, tips = await asyncio.gather(
            weather.current(self.api_key, city),
            weather.forecast(self.api_key, city),
            weather.suggestions(self.api_key, city),
        )
        if now is None and not days:
            yield event.plain_result(f"查询 [{city}] 的天气失败，请检查城市名或稍后再试。")
            return
        chain = []
        if self._cfg("weather").get("send_mode", "text") == "image":
            render = self._renderer(event, "weather")
            try:
                if now:
                    chain.append(Comp.Image.fromFileSystem(await weather.render_current(render, now)))
                if days:
                    chain.append(Comp.Image.fromFileSystem(await weather.render_forecast(render, city, days, tips)))
            except Exception as exc:  # 文转图服务不可用时改发文字
                logger.warning(f"[天气] 渲染图片失败，改用文字: {exc}")
                chain = []
        if chain:
            yield event.chain_result(chain)
        else:
            parts = []
            if now:
                parts.append(weather.current_text(now))
            if days:
                parts.append(weather.forecast_text(city, days, tips))
            yield event.plain_result("\n\n".join(parts).strip())

    @filter.command("天气")
    async def weather_cmd(self, event: AstrMessageEvent):
        """[城市]，查看实况、未来 3 天预报和生活指数，不填用默认城市"""
        if not self._on("weather"):
            return
        async for result in self._weather(event, command_rest(event)):
            yield result

    @filter.llm_tool(name="get_weather")
    async def get_weather_tool(self, event: AstrMessageEvent, city: str) -> MessageEventResult:
        """查询城市天气（实况、未来 3 天预报和生活指数），用户问某地天气或要不要带伞等时调用。

        Args:
            city(string): 地点，例如：杭州，或者浙江杭州
        """
        if not self._on("weather"):
            return
        async for result in self._weather(event, city):
            yield result

    # ------------------------------------------------------------ 百度翻译

    @filter.command("翻译")
    async def translate_cmd(self, event: AstrMessageEvent):
        """<目标语种> <内容>，翻译文字"""
        if not self._on("translation"):
            return
        parts = command_rest(event).split(maxsplit=1)
        if len(parts) < 2:
            yield event.plain_result(translation.help_text())
            return
        cfg = self._cfg("translation")
        try:
            text = await translation.translate(
                str(cfg.get("appid") or ""), str(cfg.get("secret_key") or ""), parts[0], parts[1].strip()
            )
        except Exception as exc:
            text = f"调用翻译 API 时出错: {exc}"
        yield event.plain_result(text)

    # ------------------------------------------------------------ IP / 域名查询

    @filter.command("查IP", alias={"查ip"})
    async def ip_query(self, event: AstrMessageEvent):
        """<IP|域名>，查询归属地和运营商"""
        if not self._on("ipquery"):
            return
        target = command_rest(event).split(maxsplit=1)
        yield event.plain_result(await ipquery.fetch_ip_info(target[0]) if target else ipquery.IP_USAGE)

    @filter.command("查域名")
    async def whois_query(self, event: AstrMessageEvent):
        """<域名>，查询 Whois 注册信息"""
        if not self._on("ipquery"):
            return
        target = command_rest(event).split(maxsplit=1)
        yield event.plain_result(await ipquery.fetch_whois_info(target[0]) if target else ipquery.WHOIS_USAGE)

    # ------------------------------------------------------------ 数学绘图（仅函数工具）

    def _math_core(self):
        if self._math is None:
            from .omni.math_plotter import MathPlotterCore

            plots_dir = str(self.data_dir / "plots")
            self._math = MathPlotterCore(lambda key: self._cfg("math_plotter").get(key), plots_dir)
        return self._math

    def _cleanup_plots(self, max_age_days: int = 3) -> None:
        plots = self.data_dir / "plots"
        deadline = time.time() - max_age_days * 86400
        for file in plots.glob("*.png") if plots.exists() else []:
            try:
                if file.stat().st_mtime < deadline:
                    file.unlink()
            except OSError:
                pass

    def _math_ready(self):
        if not self._on("math_plotter"):
            return None
        self._cleanup_plots()
        return self._math_core()

    async def _plot(self, event: AstrMessageEvent, func, *args) -> str:
        """在后台线程绘图，避免计算和出图期间整个机器人卡住；图片回到主线程再发送。"""
        core = self._math_ready()
        if core is None:
            return "数学绘图功能已关闭"
        async with self._plot_lock:
            text, chains = await asyncio.to_thread(plot_tools.run_in_thread, func, core, *args)
        for chain in chains:
            await event.send(chain)
        return text

    @filter.llm_tool(name="plot_math")
    async def plot_math(
        self, event: AstrMessageEvent, type: str, expression: str, x_range: str = "", y_range: str = "",
        z_range: str = "", t_range: str = "", phi_range: str = "", scalar: float = 2.0, title: str = "",
        xlabel: str = "", ylabel: str = "", zlabel: str = "",
    ) -> str:
        """绘制数学图像并直接发给用户。讲解函数、方程、曲线、曲面、向量时调用。

        Args:
            type(string): 图像类型。二维：function（y=f(x)）、implicit（F(x,y)=0）、polar（r=f(theta)）、parametric（参数方程）、vector_field（矢量场）；三维：surface（z=f(x,y)）、implicit_3d（F(x,y,z)=0）、spherical（r=f(theta,phi)）、parametric_3d（空间曲线）；向量：vector_2d、vector_3d、vector_addition（加法）、vector_scaling（数乘）、basis（基变换）
            expression(string): 表达式，多个用分号分隔，支持 sin cos tan exp log sqrt abs pi。function、surface 可写多条对比，如 "sin(x);x**2"；implicit 如 "x**2+y**2=1"；polar、spherical 如 "1+cos(theta)"；parametric 如 "cos(t);sin(t)"；parametric_3d 如 "cos(t);sin(t);t/5"；vector_field 为 "Fx;Fy" 如 "-y;x"。vector_2d、vector_3d 每个向量写 "x,y" 或 "起点->终点"，可加 ":颜色:标签"，如 "3,4:red:a;0,0->2,3:blue:b"；vector_addition 如 "1,2;3,1"；vector_scaling 如 "1,3"；basis 如 "(1,1),(1,-1)"
            x_range(string): x 范围 "最小,最大"，如 "-10,10"，可留空
            y_range(string): y 范围，可留空
            z_range(string): z 范围，implicit_3d 使用，可留空
            t_range(string): t 范围，或 polar、spherical 的 theta 范围，可留空
            phi_range(string): spherical 的 phi 范围，可留空
            scalar(number): vector_scaling 的系数，默认 2
            title(string): 标题，可留空
            xlabel(string): x 轴标签，可留空
            ylabel(string): y 轴标签，可留空
            zlabel(string): z 轴标签，三维图使用，可留空
        """
        return await self._plot(
            event, plot_tools.plot_math, type, expression,
            {
                "x_range": x_range, "y_range": y_range, "z_range": z_range, "t_range": t_range,
                "phi_range": phi_range, "scalar": scalar,
                "title": title, "xlabel": xlabel, "ylabel": ylabel, "zlabel": zlabel,
            },
        )

    # ------------------------------------------------------------ 点赞（仅 aiocqhttp）

    def _zanwo_cfg(self) -> dict:
        cfg = self.config.get("zanwo")
        if not isinstance(cfg, dict):
            cfg = {}
            self.config["zanwo"] = cfg
        cfg.setdefault("white_list_groups", [])
        cfg.setdefault("subscribed_users", [])
        return cfg

    async def _auto_like_subscribed(self, client) -> None:
        cfg = self._zanwo_cfg()
        day = str(today())
        users = [str(u) for u in cfg.get("subscribed_users") or []]
        if not users or cfg.get("zanwo_date") == day:
            return
        cfg["zanwo_date"] = day
        self.config.save_config()
        try:
            await zanwo.like_users(client, users)
        except Exception as exc:
            logger.warning(f"[点赞] 自动点赞订阅用户失败: {exc}")

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.command("赞我")
    async def like_me(self, event: AstrMessageEvent):
        """给自己点赞；给别人点赞请发送 赞@某人"""
        async for result in self._like(event, [str(event.get_sender_id())]):
            yield result

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.regex(r"^赞.*")
    async def like_text(self, event: AstrMessageEvent):
        """不带前缀的“赞我”，以及“赞@某人”"""
        if self._command_takes(event, "like_me"):
            return
        targets = []  # “赞同@某人的看法”之类的话不点赞
        if (event.message_str or "").strip() == "赞我":
            targets = [str(event.get_sender_id())]
        elif zanwo.LIKE_OTHERS.fullmatch(zanwo.plain_text_without_at(event)):
            self_id = str(event.get_self_id())
            targets = list(
                dict.fromkeys(
                    str(seg.qq)
                    for seg in event.get_messages()
                    if isinstance(seg, Comp.At) and str(seg.qq) not in (self_id, "all")
                )
            )
        async for result in self._like(event, targets):
            yield result

    async def _like(self, event: AstrMessageEvent, targets: list[str]):
        if not targets or not self._on("zanwo"):
            return
        cfg = self._zanwo_cfg()
        group_id = str(event.get_group_id() or "")
        allowed = {str(g) for g in cfg.get("white_list_groups") or []}
        if group_id and allowed and group_id not in allowed:
            return
        client = event.bot
        yield event.plain_result(await zanwo.like_users(client, targets))
        self._spawn(self._auto_like_subscribed(client))

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.command("订阅点赞")
    async def subscribe_like(self, event: AstrMessageEvent):
        """订阅每日自动点赞，已订阅时再发一次取消"""
        if not self._on("zanwo"):
            return
        cfg = self._zanwo_cfg()
        sender = str(event.get_sender_id())
        users = [str(u) for u in cfg.get("subscribed_users") or []]
        if sender in users:
            cfg["subscribed_users"] = [u for u in users if u != sender]
            self.config.save_config()
            yield event.plain_result("已取消订阅，我将不再自动给你点赞。想恢复就再发一次 /订阅点赞")
            return
        cfg["subscribed_users"] = users + [sender]
        self.config.save_config()
        yield event.plain_result("订阅成功！我将每天自动为你点赞。再发一次 /订阅点赞 可以取消")

    # ------------------------------------------------------------ 重启 AstrBot

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("重启")
    async def restart_system(self, event: AstrMessageEvent):
        """重启 AstrBot（仅管理员）"""
        if not self._on("restart"):
            return
        cfg = self._cfg("restart")
        start_msg = str(cfg.get("restart_start_message") or restart.DEFAULT_START_MESSAGE)
        await event.send(event.plain_result(start_msg))
        self.restart_state.save(
            restart.RestartState(
                platform_id=str(event.get_platform_id() or ""),
                umo=str(event.unified_msg_origin or ""),
                start_ts=time.time(),
                scene=restart.detect_qq_official_scene(event),
            )
        )
        try:
            await self.dashboard_client.restart()
        except Exception as exc:
            self.restart_state.clear()
            logger.error(f"[重启] 触发核心重启失败: {exc}")
            await event.send(event.plain_result(f"❌ 重启失败：{exc}"))

    # ------------------------------------------------------------ 系统状态

    @filter.command("系统状态", alias={"status"})
    async def status_cmd(self, event: AstrMessageEvent):
        """查看系统运行状态图：CPU、内存、磁盘、网络、插件数量与运行时长"""
        stars = self.context.get_all_stars()
        try:
            output_path = await status.render_status_image(
                self._renderer(event, "status"),
                self._cfg("status"),
                platform_name=event.get_platform_name(),
                avatar_url=status.resolve_avatar_url(event),
                plugins=(len(stars), sum(1 for star in stars if star.activated)),
                data_dir=self.data_dir,
            )
        except Exception as exc:
            logger.error(f"[系统状态] 生成状态图片失败: {exc}")
            yield event.plain_result("生成状态图片失败，请检查配置或运行环境。")
            return
        yield event.image_result(output_path)
