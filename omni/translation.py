"""百度翻译。"""

from __future__ import annotations

import hashlib
import json
import random

from .common import fetch

API_URL = "https://fanyi-api.baidu.com/api/trans/vip/translate"

LANGUAGE_CODE_MAP = {
    "中文": "zh", "英语": "en", "粤语": "yue", "文言文": "wyw", "日语": "jp",
    "韩语": "kor", "法语": "fra", "西班牙语": "spa", "泰语": "th", "阿拉伯语": "ara",
    "俄语": "ru", "葡萄牙语": "pt", "德语": "de", "意大利语": "it", "希腊语": "el",
    "荷兰语": "nl", "波兰语": "pl", "保加利亚语": "bul", "爱沙尼亚语": "est", "丹麦语": "dan",
    "芬兰语": "fin", "捷克语": "cs", "罗马尼亚语": "rom", "斯洛文尼亚语": "slo", "瑞典语": "swe",
    "匈牙利语": "hu", "繁体中文": "cht", "越南语": "vie",
}


def help_text() -> str:
    names = list(LANGUAGE_CODE_MAP)
    lines = ["用法：/翻译 <目标语种> <内容>", "例如：/翻译 英语 你好世界", "", "支持的语种："]
    for i in range(0, len(names), 3):
        lines.append("  ".join(names[i:i + 3]))
    return "\n".join(lines)


async def translate(appid: str, secret: str, target_name: str, text: str) -> str:
    if not appid or not secret:
        return "❌ 翻译功能未配置！请管理员在插件配置「百度翻译」中填写 APP ID 和密钥。"
    target = LANGUAGE_CODE_MAP.get(target_name)
    if not target:
        return f"不支持的目标语种: {target_name}"
    salt = str(random.randint(10000, 99999))
    sign = hashlib.md5(f"{appid}{text}{salt}{secret}".encode()).hexdigest()
    params = {"q": text, "from": "auto", "to": target, "appid": appid, "salt": salt, "sign": sign}
    status, _, body = await fetch(API_URL, params=params, seconds=15)
    try:
        result = json.loads(body.decode("utf-8", errors="ignore"))
    except ValueError:
        return f"翻译失败: HTTP {status}"
    if not isinstance(result, dict):
        return f"翻译失败: 接口返回异常（HTTP {status}）"
    trans_result = result.get("trans_result")
    if isinstance(trans_result, list):
        lines = [str(item.get("dst", "")) for item in trans_result if isinstance(item, dict)]
        return "翻译结果: " + "\n".join(lines)
    code = str(result.get("error_code", ""))
    hint = ERROR_HINTS.get(code)
    return f"翻译失败: {hint}（{code}）" if hint else f"翻译失败: {result.get('error_msg', '未知错误')}"


# 百度翻译常见错误码，见 https://fanyi-api.baidu.com/doc/21
ERROR_HINTS = {
    "52001": "请求超时，请重试",
    "52002": "百度翻译系统错误，请重试",
    "52003": "APP ID 不正确或服务未开通",
    "54000": "缺少必填参数",
    "54001": "签名错误，请检查密钥是否填对",
    "54003": "访问频率受限，请稍后再试",
    "54004": "账户余额不足",
    "54005": "长文本请求过于频繁，请稍后再试",
    "58000": "服务器 IP 不在白名单：请在百度翻译开放平台「开发者信息」里添加本机 IP 或清空白名单",
    "58001": "不支持该目标语种",
    "58002": "服务已关闭，请到控制台开启",
    "90107": "认证未通过或未生效",
}
