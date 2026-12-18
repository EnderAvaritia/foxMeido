"""
service.py - AI 生图服务

调用 OpenAI-compatible /images/generations 接口，兼容 b64_json 与 url 两种返回。
同时提供按用户维度的冷却/并发限制（命令与 AI 工具共用），并对返回图片做
SSRF、重定向、Content-Type 与大小校验。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import threading
import time
from typing import Any

import httpx
from nonebot.log import logger

from plugins.env_utils import get_httpx_proxy
from plugins.net_utils import is_public_url, is_safe_public_url_async

from .config import PaintConfig, normalize_size


class PaintError(RuntimeError):
    """面向用户展示的生图错误（不包含密钥或上游响应正文等敏感信息）。"""


class PaintRateLimiter:
    """按用户维度的冷却时间与并发限制器（进程内内存）。"""

    def __init__(self) -> None:
        self._next_allowed: dict[str, float] = {}
        self._in_flight: set[str] = set()
        self._lock = threading.Lock()

    def _prune_locked(self, current: float) -> None:
        if len(self._next_allowed) > 4096:
            self._next_allowed = {
                k: v for k, v in self._next_allowed.items() if v > current
            }

    def check(self, key: str, cooldown_seconds: float, *, now: float | None = None) -> float:
        """返回剩余等待秒数；0 表示放行并记录本次请求。"""
        if cooldown_seconds <= 0:
            return 0.0
        current = time.monotonic() if now is None else now
        with self._lock:
            next_allowed = self._next_allowed.get(key, 0.0)
            if current < next_allowed:
                return next_allowed - current
            self._next_allowed[key] = current + cooldown_seconds
            self._prune_locked(current)
            return 0.0

    def acquire(
        self, key: str, cooldown_seconds: float, *, now: float | None = None
    ) -> float:
        """尝试占用一次请求。

        Returns:
            0.0 表示成功占用；>0 表示冷却剩余秒数；-1.0 表示该用户已有请求在进行中。
        """
        current = time.monotonic() if now is None else now
        with self._lock:
            if key in self._in_flight:
                return -1.0
            if cooldown_seconds > 0:
                next_allowed = self._next_allowed.get(key, 0.0)
                if current < next_allowed:
                    return next_allowed - current
                self._next_allowed[key] = current + cooldown_seconds
                self._prune_locked(current)
            self._in_flight.add(key)
            return 0.0

    def release(self, key: str) -> None:
        """释放进行中的请求占用。"""
        with self._lock:
            self._in_flight.discard(key)


paint_rate_limiter = PaintRateLimiter()


def validate_prompt(config: PaintConfig, prompt: str) -> str:
    """清理并校验提示词。"""
    cleaned = (prompt or "").strip()
    if not cleaned:
        raise PaintError("提示词不能为空")
    if len(cleaned) > config.max_prompt_length:
        raise PaintError(f"提示词过长，最多 {config.max_prompt_length} 个字符")
    return cleaned


def _validate_size(config: PaintConfig, size: str | None) -> str:
    """校验请求尺寸，未提供则使用默认值。"""
    if size is None or not size.strip():
        return config.size
    normalized = normalize_size(size)
    if normalized is None:
        raise PaintError("图片尺寸格式应为 宽x高，例如 1024x1024")
    return normalized


def _decode_b64(raw: str, max_bytes: int) -> bytes:
    value = raw.strip()
    if value.startswith("data:") and "," in value:
        value = value.split(",", 1)[1]
    value = "".join(value.split())
    if len(value) > (max_bytes * 4 // 3) + 16:
        raise PaintError("生成的图片过大")
    try:
        data = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise PaintError("图片数据解析失败") from exc
    if not data:
        raise PaintError("图片数据为空")
    if len(data) > max_bytes:
        raise PaintError("生成的图片过大")
    return data


async def _validate_image_url(url: str) -> None:
    if not is_public_url(url):
        raise PaintError("图片地址不合法")
    if not await is_safe_public_url_async(url):
        raise PaintError("图片地址不可访问")


async def _extract_image_bytes(
    client: httpx.AsyncClient,
    payload: Any,
    *,
    max_image_bytes: int,
) -> bytes:
    """从 OpenAI-compatible 响应中提取图片二进制并进行安全校验。"""
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list) or not items:
        raise PaintError("图片接口未返回图片")

    item = items[0]
    if not isinstance(item, dict):
        raise PaintError("图片接口返回格式异常")

    b64_json = item.get("b64_json") or item.get("b64")
    if isinstance(b64_json, str) and b64_json.strip():
        return _decode_b64(b64_json, max_image_bytes)

    url = item.get("url")
    if isinstance(url, str) and url.strip():
        image_url = url.strip()
        if image_url.startswith("data:"):
            return _decode_b64(image_url, max_image_bytes)
        await _validate_image_url(image_url)
        response = await client.get(image_url)
        if 300 <= response.status_code < 400:
            raise PaintError("下载生成图片失败（不允许重定向）")
        if response.status_code >= 400:
            raise PaintError("下载生成图片失败")
        headers = getattr(response, "headers", None) or {}
        content_type = ""
        if hasattr(headers, "get"):
            content_type = str(headers.get("content-type", "")).lower()
        if content_type and not (
            content_type.startswith("image/")
            or content_type.startswith("application/octet-stream")
        ):
            raise PaintError("下载到的内容不是图片")
        data = response.content
        if not data:
            raise PaintError("下载到的图片为空")
        if len(data) > max_image_bytes:
            raise PaintError("生成的图片过大")
        return data

    raise PaintError("图片接口未返回有效的图片数据")


async def generate_image(
    config: PaintConfig,
    prompt: str,
    *,
    size: str | None = None,
) -> bytes:
    """调用图片生成接口，返回图片二进制。"""
    prompt = validate_prompt(config, prompt)
    final_size = _validate_size(config, size)

    url = config.api_base.rstrip("/") + "/images/generations"
    headers = {
        "Authorization": f"Bearer {config.api_key}",
        "Content-Type": "application/json",
    }
    body = {
        "model": config.model,
        "prompt": prompt,
        "n": 1,
        "size": final_size,
    }

    client_kwargs: dict[str, Any] = {"timeout": httpx.Timeout(config.timeout)}
    proxy = get_httpx_proxy()
    if proxy:
        client_kwargs["proxy"] = proxy
    async with httpx.AsyncClient(**client_kwargs) as client:
        response = await client.post(url, headers=headers, json=body)
        if response.status_code >= 400:
            # 上游响应正文可能包含敏感信息，只写日志不返回给用户/模型
            logger.warning(
                "生图接口返回 HTTP {}: {}",
                response.status_code,
                (getattr(response, "text", "") or "")[:200],
            )
            raise PaintError(f"图片接口返回错误（HTTP {response.status_code}）")
        try:
            payload = response.json()
        except ValueError as exc:
            raise PaintError("图片接口返回格式异常") from exc
        return await _extract_image_bytes(
            client, payload, max_image_bytes=config.max_image_bytes
        )


async def generate_for_user(
    config: PaintConfig,
    user_key: str,
    prompt: str,
    size: str | None = None,
) -> bytes:
    """带启用状态、配置完整性、冷却与并发检查的生图入口。"""
    if not config.enabled:
        raise PaintError("AI 生图功能未启用")
    if not config.ready:
        raise PaintError("AI 生图配置不完整：请设置 PAINT_API_KEY / PAINT_MODEL")

    cleaned = validate_prompt(config, prompt)
    remaining = paint_rate_limiter.acquire(user_key, config.cooldown_seconds)
    if remaining < 0:
        raise PaintError("正在生成图片，请稍候")
    if remaining > 0:
        raise PaintError(f"画得太快了，{int(remaining + 0.999)} 秒后再试吧")
    try:
        return await generate_image(config, cleaned, size=size)
    finally:
        paint_rate_limiter.release(user_key)
