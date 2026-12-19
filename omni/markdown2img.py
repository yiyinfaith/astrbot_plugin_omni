"""Markdown 转图片：LLM 用 <md></md> 包裹的内容渲染成图片。"""

from __future__ import annotations

import asyncio
import html
import re
import uuid
from typing import Awaitable, Callable

from astrbot.api import logger

from .common import SKIP_SHIKI
from .url_guard import inline_image

# 回复被截断或模型漏写 </md> 时，单独占一行的 <md> 一直算到结尾
MD_PATTERN = re.compile(r"(<md>.*?</md>|^[ \t]*<md>[ \t]*\n(?!.*</md>).+\Z)", re.DOTALL | re.MULTILINE)
# 公式先原样保护起来，避免 Markdown 把 * 当成斜体、把 \\ 和 \{ 里的反斜杠吃掉
# 美元金额不能当成公式：转义的 \$ 不算；「$5，共$10」这种以数字开头的，中间不能有中文，后面不能紧跟数字；
# 「$ x^2 $」这种带空格的写法，要含有公式符号才算
_MATH = (
    r"(?<!\\)\$\$.+?\$\$|\\\[.+?\\\]|\\\(.+?\\\)"
    r"|(?<!\\)\$(?![\s$\d])(?:\\[^\n]|[^\n$\\])+?(?<!\s)\$"
    r"|(?<!\\)\$(?=\d)(?:\\text\{[^{}$\n]*\}|\\(?!text\{)[^\n]|[^\n$\\\u3000-\u303f\u4e00-\u9fff\uff00-\uffef])+?(?<!\s)\$(?!\d)"
    r"|(?<!\\)\$ +(?=[^\n$]*[\\^_=])[^\n$]+? +\$"
)
MATH_PATTERN = re.compile(_MATH, re.DOTALL)
# 优先匹配围栏代码块与行内代码，避免跨反引号把代码里的 $ 误识别为公式
_CODE_OR_MATH_PATTERN = re.compile(
    r"(?P<code>```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]+`)"
    rf"|(?P<math>{_MATH})",
    re.DOTALL,
)

_IMG_PATTERN = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_SRC_PATTERN = re.compile(r'\bsrc="([^"]*)"', re.IGNORECASE)
_ALT_PATTERN = re.compile(r'\balt="([^"]*)"', re.IGNORECASE)
MAX_IMAGES = 10
MATH_CLASS = "omni-math"
Render = Callable[..., Awaitable[str]]

INSTRUCTION = """
当你需要发送包含复杂格式（如代码块、表格、嵌套列表等）的内容时，为了获得更好的显示效果，你可以将这部分内容渲染成一张图片。

使用规则：
1. 将你需要转换为图片的 Markdown 全文内容包裹在 `<md>` 和 `</md>` 标签之间。
2. LLM应自行判断何时使用该功能，通常用于格式复杂、纯文本难以阅读的场景。
3. 标签内的内容应为完整的、格式正确的 Markdown 文本。
4. 【重要】凡是用普通键盘文字打不出来、或纯文本显示不清楚的内容，必须放进 `<md></md>` 渲染成图片，尤其是数学表达式：分数、根号、上下标、求和、积分、极限、矩阵、方程组、希腊字母等。不要在纯文本里用 LaTeX 代码或 x^2、sqrt(x) 这类近似写法凑合。
5. 数学公式用 LaTeX 写：行内公式用 `$...$`，独立成行的公式用 `$$...$$`。

例如：
<md>
# 这是一个标题

这是一个列表:
- 列表项 1
- 列表项 2

一元二次方程 $ax^2+bx+c=0$ 的求根公式：

$$x=\\frac{-b\\pm\\sqrt{b^2-4ac}}{2a}$$

这是一个代码块:
```python
def hello_world():
    print("Hello, World!")
```
</md>
"""

# Jinja2 模板：正文只通过 data 传入，内容里的 {{ }} 不会再被解析一次
HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width={{ width }}, height=20">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline' https://cdn.jsdelivr.net; script-src 'unsafe-inline' https://cdn.jsdelivr.net; font-src https://cdn.jsdelivr.net">
    <title>Markdown Render</title>
    {% if math %}
    <link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/katex@0.16.10/dist/katex.min.css" integrity="sha384-wcIxkf4k558AjM3Yz3BBFQUbk/zgIYC2R0QpeeYb+TwlBVMrlgLqwRjRtGZiK7ww" crossorigin="anonymous">
    {% endif %}
    <style>
        html { background: #fff; }
        body {
            {{ width_style }}
            margin: 0 auto;
            padding: 25px;
            background: #fff;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, "Noto Sans CJK SC", "Microsoft YaHei", sans-serif, "Apple Color Emoji", "Segoe UI Emoji";
            font-size: 16px;
            overflow-wrap: break-word;
            -webkit-font-smoothing: antialiased;
            -moz-osx-font-smoothing: grayscale;
            text-rendering: optimizeLegibility;
        }
        main > :first-child { margin-top: 0; }
        main > :last-child { margin-bottom: 0; }
        pre, pre.shiki {
            background-color: #f6f8fa !important;
            border-radius: 6px;
            padding: 16px;
            overflow: auto;
            font-size: 85%;
            line-height: 1.45;
            white-space: pre-wrap;
            word-break: break-all;
        }
        code {
            font-family: "SFMono-Regular", Consolas, "Liberation Mono", Menlo, monospace;
        }
        pre code { white-space: inherit; }
        table { border-collapse: collapse; max-width: 100%; }
        th, td { border: 1px solid #d0d7de; padding: 6px 13px; }
        .short { white-space: nowrap; }
        table.wide td { overflow-wrap: anywhere; }
        table.tight .short { white-space: normal; }
        img { max-width: 100%; }
        .katex-display { max-width: 100%; overflow-x: auto; overflow-y: hidden; }
    </style>
</head>
<body>
    <main>{{ content | safe }}</main>
    {% if math %}
    <script src="https://cdn.jsdelivr.net/npm/katex@0.16.10/dist/katex.min.js" integrity="sha384-hIoBPJpTUs74ddyc4bFZSM1TVlQDA60VBbJS0oA934VSz82sBx1X7kSx2ATBDIyd" crossorigin="anonymous"></script>
    <script src="https://cdn.jsdelivr.net/npm/katex@0.16.10/dist/contrib/auto-render.min.js" integrity="sha384-43gviWU0YVjaDtb/GhzOouOXtZMP/7XUzwPTstBeZFe/+rCMvRwr4yROQP43s0Xk" crossorigin="anonymous"></script>
    {% endif %}
    <script>
        if (window.AstrBotT2IShiki) {
            try {
                window.AstrBotT2IShiki.highlightAllCodeBlocks(document.body, "github-light");
            } catch (e) {}
        }
        // 短内容的单元格不换行，否则中文短列会被挤成一字一行；表格撑破页面时先让长单元格断行，还不够再放开
        document.querySelectorAll("th, td").forEach(function (el) {
            if (el.textContent.trim().length <= 6) el.classList.add("short");
        });
        window.addEventListener("load", function () {
            document.querySelectorAll("table").forEach(function (el) {
                for (const level of ["wide", "tight"]) {
                    if (el.offsetWidth > el.parentElement.clientWidth) el.classList.add(level);
                }
            });
        }, { once: true });
        if (window.renderMathInElement) {
            const options = {
                delimiters: [
                    { left: "$$", right: "$$", display: true },
                    { left: "\\[", right: "\\]", display: true },
                    { left: "\\(", right: "\\)", display: false },
                    { left: "$", right: "$", display: false }
                ],
                throwOnError: false
            };
            document.querySelectorAll(".omni-math").forEach((el) => window.renderMathInElement(el, options));
            // 公式比页面宽时等比缩小，避免被裁掉
            window.addEventListener("load", function () {
                document.querySelectorAll(".katex-display").forEach(function (el) {
                    if (el.clientWidth > 0 && el.scrollWidth > el.clientWidth) {
                        const size = parseFloat(window.getComputedStyle(el).fontSize);
                        el.style.fontSize = `${size * (el.clientWidth / el.scrollWidth) * 0.98}px`;
                    }
                });
            }, { once: true });
        }
    </script>
</body>
</html>
"""


def split_markdown(text: str) -> list[tuple[str, str]]:
    """把文本拆成 [("text", ...), ("md", ...)]，没有 <md> 标签时原样返回一个文本段。"""
    parts = []
    for part in MD_PATTERN.split(text):
        if MD_PATTERN.fullmatch(part):
            content = part.strip().removeprefix("<md>").removesuffix("</md>").strip()
            if content:
                parts.append(("md", content))
        elif part.strip():
            parts.append(("text", part.strip()))
    return parts


def to_html(md_text: str) -> str:
    """Markdown 转 HTML。原始 HTML 一律转义（内容来自 LLM，可能被诱导写进 <script>）；公式原样保留给 KaTeX。"""
    import mistune

    nonce = uuid.uuid4().hex
    formulas: list[str] = []

    def keep(match: re.Match) -> str:
        if match.group("code") is not None:
            return match.group("code")
        formulas.append(match.group("math"))
        return f"OMNIMATH{nonce}IDX{len(formulas) - 1}END"

    protected = _CODE_OR_MATH_PATTERN.sub(keep, md_text)
    markdown = mistune.create_markdown(escape=True, plugins=["strikethrough", "footnotes", "table"])
    body = markdown(protected)
    if not formulas:
        return body
    token_re = re.compile(rf"OMNIMATH{nonce}IDX(\d+)END")

    def restore(match: re.Match) -> str:
        if match.group("tag"):  # 落在标签属性里（如图片说明）的公式只还原成文字
            return token_re.sub(lambda m: html.escape(formulas[int(m.group(1))], quote=True), match.group("tag"))
        return f'<span class="{MATH_CLASS}">{html.escape(formulas[int(match.group(1))], quote=True)}</span>'

    return re.sub(rf"OMNIMATH{nonce}IDX(\d+)END|(?P<tag><[^>]*>)", restore, body)


async def inline_images(body: str) -> str:
    """正文里的图片换成内嵌数据，非公网地址和下载失败的图片改成文字说明。"""
    tags = list(_IMG_PATTERN.finditer(body))
    sources = []
    for tag in tags:
        src = _SRC_PATTERN.search(tag.group(0))
        sources.append(html.unescape(src.group(1)) if src else "")
    unique = list(dict.fromkeys(filter(None, sources)))[:MAX_IMAGES]
    inlined = dict(zip(unique, await asyncio.gather(*(inline_image(url) for url in unique))))
    pieces, last = [], 0
    for tag, source in zip(tags, sources):
        pieces.append(body[last:tag.start()])
        alt = _ALT_PATTERN.search(tag.group(0))
        alt_text = alt.group(1) if alt else ""
        data_uri = inlined.get(source)
        if data_uri:
            pieces.append(f'<img src="{html.escape(data_uri, quote=True)}" alt="{alt_text}" />')
        else:
            pieces.append(f"[图片{'：' + alt_text if alt_text else ''}]")
        last = tag.end()
    pieces.append(body[last:])
    return "".join(pieces)


async def render(render_html: Render, md_text: str, width: int = 600) -> str:
    """渲染成图片并返回本地路径。"""
    body = await asyncio.to_thread(to_html, md_text)
    math = f'class="{MATH_CLASS}"' in body
    data = {
        "content": await inline_images(body),
        "width": width,
        "width_style": f"width: {width}px; box-sizing: border-box;",
        "math": math,
    }
    # 视口高度取小值，让截图高度由内容决定
    options = {
        "full_page": True, "type": "png", "device_scale_factor_level": "ultra",
        "viewport_width": width, "viewport_height": 20,
    }
    template = HTML_TEMPLATE if "<pre" in body else HTML_TEMPLATE + SKIP_SHIKI
    try:
        return await render_html(template, data, options=options)
    except Exception as exc:
        if not math:
            raise
        # 公式库的 CDN 不通时页面加载不完，去掉它至少能出图
        logger.warning(f"[Markdown 转图片] 带公式渲染失败，改为不排版公式重试: {exc}")
        return await render_html(template, {**data, "math": False}, options=options)
