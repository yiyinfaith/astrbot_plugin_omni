# AstrBot 综合插件

<p align="center"><img src="https://raw.githubusercontent.com/yiyinfaith/astrbot_plugin_omni/main/logo.png" alt="综合插件 Logo" width="160" height="160" /></p>

把零散的娱乐与工具小功能集中到一个插件里。每个功能在配置页有自己的分组，开关和设置放在一起；关掉的功能不响应指令，对应的函数工具也不会交给 LLM。

## 指令

| 功能 | 用法 | 说明 |
| --- | --- | --- |
| 左右脑互搏 | `/左右脑互搏 [回合数]` | 默认 3 回合，需要已配置对话模型 |
| 看看腿 | `/看看腿` | 随机图片，默认关闭 |
| 历史上的今天 | `/历史上的今天` | 图片或文字，可在配置中切换 |
| Emoji 合成 | `/合成😀😭` | 合成两个 Emoji，可不加空格 |
| 点阵字 | `/点阵字 <内容> <填充字>` | 如 `/点阵字 你好 好` |
| 今日人品 | `/今日人品` | 每人每天固定 |
| CCB 互动 | `/ccb @群友`、`/ccb`、`/ccb排行`（或 `/ccb排行榜`） | 群友互动小游戏，默认关闭；不 @ 人时查看自己的信息，排行榜以图片发送。玩笑尺度较大，开启前请考虑群里的氛围 |
| 浅草寺抽签 | `/抽签`、`/转运`、`/解签` | 每天一签，转运次数可配置；解签需要对话模型 |
| 塔罗牌 | `/塔罗牌 [问题]`、`/塔罗牌 单张 [问题]` | 默认抽三张，看过去、现在、未来；先发牌面图，再由对话模型结合问题解读。不写问题时看近期运势 |
| 梗图猜词 | `/梗图`、`/答案 <答案>` | 只发 `/答案` 查看正确答案；需要柠柚 API Key |
| 随机图片 | `/随机图片 [标签]` | 来自 Safebooru；不带标签完全随机，标签支持中文 |
| 图片标签识别 | `/tag` | 带图、引用图片，或发指令后再发图 |
| 二维码 | `/二维码 <内容>`、`/二维码`（或 `/扫码`）+ 图片 | 带内容生成，带图或引用图片识别成链接 |
| 天气 | `/天气 [城市]` | 实况、未来 3 天预报和生活指数 |
| 翻译 | `/翻译 <目标语种> <内容>` | 百度翻译，28 种语言；只发 `/翻译` 查看语种 |
| IP / 域名 | `/查IP <IP或域名>`、`/查域名 <域名>` | 归属地与运营商、Whois 注册信息 |
| 点赞 | `赞我`、`赞@某人`、`/订阅点赞` | 仅 QQ（aiocqhttp）；订阅后每天首次有人点赞时自动给你点赞，再发一次 `/订阅点赞` 取消 |
| 重启 AstrBot | `/重启` | 仅 Bot 管理员可用；重启完成后通知耗时与内存，可在配置页开启 Cron 定时重启 |
| 系统状态 | `/系统状态`、`/status` | 渲染 CPU、内存、Swap、磁盘、网速、运行时间，以及已安装和已启用的插件数量，支持自定义背景图、配色与字体；没有单独的开关，可在 AstrBot 的指令管理里停用 |

QQ 资料卡片（`/盒`）、上传群相册和「@ 工具」已移到[社交管理](https://github.com/yiyinfaith/astrbot_plugin_social_manager)插件；对话回退、上下文查看和压缩已移到[对话管理](https://github.com/yiyinfaith/astrbot_plugin_chat_manager)插件。

## 函数工具

| 工具 | 说明 |
| --- | --- |
| `calculate` | 精确计算算式（加减乘除、乘方、比较大小等），避免 LLM 心算出错 |
| `get_weather` | 查询城市天气 |
| `explain_fortune` | 解读用户今天抽到的签 |
| `plot_math` | 绘制数学图像。二维：函数（可多条对比）、隐式方程、极坐标、参数方程、矢量场；三维：曲面（可多个对比）、隐式曲面、球坐标、空间参数曲线；向量：二维/三维向量、加法、数乘、基变换 |
| `execute_command` | 按当前会话权限执行 AstrBot 指令 |
| `query_commands` | 搜索指令、查看指令用法、列出可由 LLM 执行的指令、查询插件状态和插件提供的指令，只包含当前 Bot 配置中生效的内容 |
| `query_group_identity` | 查询当前 QQ 群的成员身份、群主和管理员、成员生日和近期生日 |

开启「Markdown 转图片」后，LLM 会把表格、代码块等复杂格式和普通文字打不出来的数学公式写进 `<md></md>`，发送时自动渲染成图片（公式由 KaTeX 排版）。

「上下文与群聊优化」默认开启：在 QQ 群聊里向 LLM 提供群身份查询工具，并在每天零点后的空闲时段自动清理 AstrBot 的临时缓存。

## 配置

在 **AstrBot WebUI → 插件 → 综合插件 → 配置** 中操作。需要 Key 的功能：

**心知天气（天气）**
1. 打开 [心知天气](https://www.seniverse.com) 注册并登录。
2. 进入「控制台 → 产品管理」，开通 **免费版**（天气实况、3 天预报、生活指数）。
3. 在免费版的密钥信息中复制 **私钥**，填入「天气 → 心知天气 API 私钥」。

**百度翻译**
1. 打开 [百度翻译开放平台](https://fanyi-api.baidu.com)，登录后开通 **通用文本翻译**（有免费额度）。
2. 进入「管理控制台 → 开发者信息」，复制 **APP ID** 和 **密钥**。
3. 分别填入「百度翻译 → APP ID / 密钥」。

**柠柚 API（梗图猜词、历史上的今天）**：在 [柠柚 API](https://api.nycnm.cn) 注册，于用户中心获取 API Key，填入「柠柚 API → 柠柚 API Key」。未填时历史上的今天改用免费文字接口。

其余可选项：图片标签识别的 Gradio 地址与模型（默认 `smilingwolf-wd-tagger.hf.space`，可换成自建的同款 Space）。

**CCB 互动**：默认关闭，在「CCB 互动」中开启。数据按群分开保存；AstrBot 数据目录（`data`）下已有的 `ccb.json` 会在首次启用时自动导入，原文件不改动。

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| 养胃检测窗口、窗口内次数阈值 | 60 秒、5 次 | 窗口内超过该次数就进入养胃 |
| 养胃冷却时长 | 900 秒 | 养胃期间不能互动，0 表示不养胃 |
| 随机养胃概率、暴击概率 | 0.1、0.2 | 填 0～1；暴击时容量翻倍 |
| 免打扰白名单 | 空 | 名单里的用户 ID（Telegram 填用户名）不会被别人 CCB |
| 允许对自己使用 | 关 | 开启后可以 @ 自己 |
| 排行榜显示人数 | 20 | 1～50 |

**系统状态自定义字体**：本插件不内置状态图字体，留空默认使用文转图服务的字体。如需自定义样式，可在「插件配置 → 系统状态」中分别上传「标题与页脚字体」和「数据与信息字体」（支持 `.ttf` / `.otf` / `.woff` / `.woff2`，单个不超过 15 MB）。

## 运行依赖

- Markdown 转图片、系统状态和天气图片由 AstrBot 的文转图服务生成，本机不用装浏览器。服务地址在 AstrBot 的「文本转图像服务 API 地址」里设置，留空用官方公共服务；图上的内容会发给该服务，介意的话可以自建。
- Markdown 里的公式需要文转图服务能访问 jsDelivr，访问不了时公式按原文显示。
- 二维码识别优先用 pyzbar（Linux 需 `apt install libzbar0`），不可用时自动改用 OpenCV（如已安装）。
- 数学图像里有中文时需要系统中文字体，如 `apt install fonts-noto-cjk`。

## 交流与反馈

使用问题、Bug 反馈和功能建议欢迎加群交流：

| 吟枢苑✨吟窝（插件反馈群） |
| :---: |
| 群号：1059351824 |
| <img src="https://raw.githubusercontent.com/yiyinfaith/astrbot_plugin_omni/main/assets/qq-group-chat.jpg" alt="插件反馈群二维码" width="240" /> |

## 参考与许可

项目：[yiyinfaith/astrbot_plugin_omni](https://github.com/yiyinfaith/astrbot_plugin_omni)

各功能参考以下插件的思路，感谢原作者：
[meanig](https://github.com/ttq7/meanig)、
[primermath](https://github.com/tenno1174/astrbot_plugin_primermath)、
[gengtu](https://github.com/ningyou8023/astrbot_plugin_gengtu)、
[ipquery](https://github.com/TianLang-Hacker/astrbot_plugin_ipquery)、
[markdown2img](https://github.com/t0saki/astrbot_plugin_markdown2img)、
[math_plotter](https://github.com/D1ff1culTT/astrbot_plugin_math_plotter)、
[qrcode](https://github.com/Soffd/astrbot_plugin_qrcode)、
[sensoji_pro](https://github.com/xiamuceer-j/astrbot_plugin_sensoji_pro)、
[tagger](https://github.com/yudengghost/astrbot_plugin_tagger)、
[weather](https://github.com/Last-emo-boy/astrbot_plugin_weather)、
[jrrp](https://github.com/exusiaiwei/jrrp)、
[safebooru](https://github.com/Last-emo-boy/astrbot_plugin_safebooru)、
[Translation](https://github.com/zengweis/astrbot_plugin_Translation)、
[zanwo](https://github.com/Futureppo/astrbot_plugin_zanwo)、
[llm_executor](https://github.com/TenmaGabriel0721/astrbot_plugin_llm_executor)、
[command_query](https://github.com/TenmaGabriel0721/astrbot_plugin_command_query)、
[AstrNa](https://github.com/Sisyphbaous-DT-Project/astrbot_plugin_AstrNa)、
[AtTool](https://github.com/nuomicici/astrbot_plugin_AtTool)、
[restart](https://github.com/Zhalstar/astrbot_plugin_restart)、
[status-pro](https://github.com/tinkerbellqwq/astrbot_plugin_status-pro)

CCB 互动参考自 [Koikokokokoro/astrbot_plugin_ccb_plus](https://github.com/Koikokokokoro/astrbot_plugin_ccb_plus)，该插件基于原作者 [灵煞 / ccb](https://github.com/tenno1174/astrbot_plugin_ccb)。

CCB 排行榜使用抖音美好体和 Noto Emoji 字体，均以 [SIL Open Font License 1.1](https://openfontlicense.org) 发布。

塔罗牌图来自维基共享资源的 [1909 年韦特塔罗原版扫描](https://commons.wikimedia.org/wiki/Category:Rider-Waite_tarot_deck_(Roses_%26_Lilies))，已进入公有领域。

遵守本仓库许可证及各上游服务的使用要求。
