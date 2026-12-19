"""公网地址校验，以及把公网图片安全地下载成 data URI。"""

from __future__ import annotations

import asyncio
import base64
import io
import ipaddress
import re
import socket
from urllib.parse import urljoin, urlsplit

import aiohttp
from astrbot.api import logger

from .common import UA

_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_MAX_REDIRECTS = 5
_MAX_IMAGE_BYTES = 20 * 1024 * 1024
_SHRINK_ABOVE_BYTES = 300 * 1024
_IMAGE_MIME_RE = re.compile(r"^image/[a-z0-9.+-]+$")
# 代理软件的 fake-ip 模式会把所有公网域名解析到这个保留网段，内网服务不会使用它
_FAKE_IP_NETWORK = ipaddress.ip_network("198.18.0.0/15")


def _is_global_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped.is_global
    return ip.is_global


def _parse_ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    # 拦截非标准 IPv4 字面量（如 2130706433、0x7f000001、0177.0.0.1、127.1）
    try:
        packed = socket.inet_aton(host)
        return ipaddress.IPv4Address(packed)
    except OSError:
        return None


def is_public_url(url: str) -> bool:
    """只允许访问公网 http(s) 资源和内嵌数据，挡住 localhost、内网地址和本地文件。"""
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return False
    if parts.scheme in ("data", "blob", "about"):
        return True
    if parts.scheme not in ("http", "https"):
        return False
    host = (parts.hostname or "").strip("[]").rstrip(".").lower()
    if not host or host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return False
    ip = _parse_ip_literal(host)
    if ip is not None:
        return _is_global_ip(ip)
    return True


async def is_public_host_resolved(url: str, timeout: float = 5.0) -> bool:
    """结合 DNS 解析校验目标主机对应的全部 IP 均为公网地址。"""
    if not is_public_url(url):
        return False
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return False
    if parts.scheme in ("data", "blob", "about"):
        return True
    host = (parts.hostname or "").strip("[]").rstrip(".").lower()
    ip = _parse_ip_literal(host)
    if ip is not None:
        return _is_global_ip(ip)
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, None, type=socket.SOCK_STREAM),
            timeout=timeout,
        )
    except Exception:
        return False
    if not infos:
        return False
    for info in infos:
        addr = info[4][0]
        try:
            resolved = ipaddress.ip_address(addr.split("%", 1)[0])
        except ValueError:
            return False
        if resolved.version == 4 and resolved in _FAKE_IP_NETWORK:
            continue
        if not _is_global_ip(resolved):
            return False
    return True


async def _download(session: aiohttp.ClientSession, url: str, max_bytes: int) -> tuple[str, bytes] | None:
    """逐跳校验重定向，封堵公网地址 3xx 跳转到内网。"""
    for _ in range(_MAX_REDIRECTS + 1):
        if not await is_public_host_resolved(url):
            return None
        async with session.get(url, allow_redirects=False) as resp:
            if resp.status in _REDIRECT_STATUSES:
                location = resp.headers.get("Location")
                if not location:
                    return None
                url = urljoin(url, location)
                continue
            mime = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
            if resp.status != 200 or not _IMAGE_MIME_RE.match(mime):
                return None
            body = bytearray()
            async for chunk in resp.content.iter_chunked(65536):
                body += chunk
                if len(body) > max_bytes:
                    return None
            return mime, bytes(body)
    return None


def _shrink(mime: str, data: bytes, max_width: int) -> tuple[str, bytes]:
    """大图缩到页面用得上的宽度，减小发给渲染服务的数据量；处理不了就用原图。"""
    if len(data) <= _SHRINK_ABOVE_BYTES or mime == "image/svg+xml":
        return mime, data
    from PIL import Image, ImageOps

    try:
        with Image.open(io.BytesIO(data)) as source:
            # 手机照片靠 EXIF 记录方向，重新保存会丢掉，先把画面转正
            img = ImageOps.exif_transpose(source)
            if img.width > max_width:
                img.thumbnail((max_width, max(1, round(img.height * max_width / img.width))))
            alpha = img.mode in ("RGBA", "LA", "P")
            out = io.BytesIO()
            if alpha:
                img.convert("RGBA").save(out, "PNG")
            else:
                img.convert("RGB").save(out, "JPEG", quality=90)
    except Exception:
        return mime, data
    if out.tell() >= len(data):
        return mime, data
    return ("image/png" if alpha else "image/jpeg"), out.getvalue()


async def inline_image(url: str, *, max_width: int = 1080, seconds: float = 10) -> str:
    """把公网图片下载成 data URI 再交给渲染服务，返回空字符串表示不可用。

    渲染在远程服务上进行，插件拦不住它的请求；由插件先取好图片，既不会借它访问内网，也不会被某张慢图拖到超时。
    """
    url = str(url or "").strip()
    if url.startswith("data:image/"):
        return url
    if not url.lower().startswith(("http://", "https://")):
        return ""
    try:
        timeout = aiohttp.ClientTimeout(total=seconds)
        async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": UA}, trust_env=True) as session:
            result = await _download(session, url, _MAX_IMAGE_BYTES)
        if result is None:
            logger.warning(f"[综合插件] 图片不可用或不是公网地址，已跳过：{url[:200]}")
            return ""
        mime, data = await asyncio.to_thread(_shrink, *result, max_width)
        return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
    except Exception as exc:
        logger.warning(f"[综合插件] 图片下载失败，已跳过：{url[:200]}（{type(exc).__name__}: {exc}）")
        return ""
