"""net_utils.py - 公网 URL 安全校验（SSRF 防护）。

供 finder / paint / probe 等需要访问外部链接的模块复用。
只做地址层面的校验，不替代业务白名单。
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit

_BLOCKED_HOST_SUFFIXES = (
    ".local",
    ".internal",
    ".localhost",
    ".home.arpa",
)


def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """判断 IP 是否为可路由的公网地址。"""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def is_public_url(url: str) -> bool:
    """只允许 http/https 且拒绝明显的本地/内网字面地址。"""
    if not isinstance(url, str):
        return False
    try:
        parsed = urlsplit(url.strip())
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return False

    host = parsed.hostname.lower().rstrip(".")
    if not host or host in {"localhost", "localhost.localdomain"}:
        return False
    if host.endswith(_BLOCKED_HOST_SUFFIXES):
        return False

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True
    return _is_public_ip(ip)


def _resolve_public_host(host: str) -> bool:
    """解析域名并确保所有解析结果都是公网地址。"""
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        address = info[4][0]
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return False
        if not _is_public_ip(ip):
            return False
    return True


def is_safe_public_url(url: str) -> bool:
    """语法 + DNS 解析校验，防止域名解析到内网/回环地址。"""
    if not is_public_url(url):
        return False
    host = urlsplit(url.strip()).hostname or ""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return _resolve_public_host(host)
    return True


async def is_safe_public_url_async(url: str) -> bool:
    """异步版本：DNS 解析放到线程中执行。"""
    if not is_public_url(url):
        return False
    host = urlsplit(url.strip()).hostname or ""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return await asyncio.to_thread(_resolve_public_host, host)
    return True
