"""Markdown 转图片和 AICU 共用的 Playwright 浏览器，首次使用时启动，插件卸载时关闭。"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import sys
from urllib.parse import urljoin, urlsplit

from astrbot.api import logger

_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_MAX_REDIRECTS = 5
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


async def block_private_requests(target) -> None:
    """给 Playwright 的 page 或 context 加上请求过滤，渲染的内容来自用户或 LLM，不能让它访问内网。"""

    async def handle(route):
        url = route.request.url
        if not is_public_url(url):
            await route.abort()
            return
        try:
            scheme = urlsplit(url).scheme
        except ValueError:
            await route.abort()
            return
        if scheme in ("data", "blob", "about"):
            await route.continue_()
            return
        if not await is_public_host_resolved(url):
            await route.abort()
            return
        # 支持 route.fetch 时逐跳校验重定向，封堵公网 3xx 跳转到内网的 SSRF
        if hasattr(route, "fetch") and hasattr(route, "fulfill"):
            current_url = url
            method = getattr(route.request, "method", "GET") or "GET"
            try:
                for _ in range(_MAX_REDIRECTS + 1):
                    fetch_kwargs = {"url": current_url, "max_redirects": 0}
                    if current_url != url:
                        fetch_kwargs["method"] = method
                    resp = await route.fetch(**fetch_kwargs)
                    if resp.status not in _REDIRECT_STATUSES:
                        await route.fulfill(response=resp)
                        return
                    location = (resp.headers or {}).get("location") or (resp.headers or {}).get("Location")
                    if not location:
                        await route.fulfill(response=resp)
                        return
                    next_url = urljoin(current_url, location)
                    if not await is_public_host_resolved(next_url):
                        await route.abort()
                        return
                    if resp.status in (301, 302, 303):
                        method = "GET"
                    current_url = next_url
                await route.abort()
                return
            except Exception:
                await route.abort()
                return
        await route.continue_()

    await target.route("**/*", handle)


class SharedBrowser:
    def __init__(self):
        self._playwright = None
        self._browser = None
        self._lock = asyncio.Lock()
        self._install_tried = False

    async def _launch(self):
        from playwright.async_api import async_playwright

        self._playwright = await async_playwright().start()
        try:
            try:
                self._browser = await self._playwright.chromium.launch(headless=True)
            except Exception:
                self._browser = await self._playwright.chromium.launch(headless=True, args=["--no-sandbox"])
        except BaseException:
            if self._browser is not None:
                try:
                    await self._browser.close()
                except Exception:
                    pass
                self._browser = None
            await self._playwright.stop()
            self._playwright = None
            raise

    async def _install_chromium(self) -> None:
        self._install_tried = True
        logger.info("[综合插件] 未找到 Chromium，正在执行 playwright install chromium ...")
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "playwright", "install", "chromium",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, err = await proc.communicate()
        except BaseException:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            raise
        if proc.returncode != 0:
            logger.error(f"[综合插件] 安装 Chromium 失败：{err.decode('utf-8', errors='ignore')[-500:]}")

    async def get(self):
        async with self._lock:
            if self._browser is not None and self._browser.is_connected():
                return self._browser
            await self.close_unlocked()
            try:
                await self._launch()
            except Exception as exc:
                if self._install_tried or "Executable doesn't exist" not in str(exc):
                    raise
                await self._install_chromium()
                await self._launch()
            return self._browser

    async def close_unlocked(self) -> None:
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:
                pass
            self._playwright = None

    async def close(self) -> None:
        async with self._lock:
            await self.close_unlocked()
