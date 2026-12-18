"""
service.py - AI 生图服务

调用 OpenAI-compatible /images/generations 接口，兼容 b64_json 与 url 两种返回。
同时提供按用户维度的心跳间隔限制（命令与 AI 工具共用）。
"""

from __future__ import annotations

import base64
import binascii
import threading
import time
from typing import Any

import httpx

from .config import PaintConfig, normalize_size


class PaintError(RuntimeError):
    """面向用户展示的生图错误（不包含密钥等敏感信息）。"""


class PaintRateLimiter:
    """按用户维度的冷却时间限制器（进程内内存）。"""

    def __init__(self) -> None:
        self._next_allowed: dict[str, float] = {}
        self._lock = threading.Lock()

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
            if len(self._next_allowed) > 4096:
                self._next_allowed = {
                    k: v for k, v in self._next_allowed.items() if v > current
                }
            return 0.0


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


def _decode_b64(raw: str) -> bytes:
    value = raw.strip()
    if value.startswith("data:") and "," in value:
        value = value.split(",", 1)[1]
    try:
        data = base64.b64decode(value)
    except (binascii.Error, ValueError) as exc:
        raise PaintError("图片数据解析失败") from exc
    if not data:
        raise PaintError("图片数据为空")
    return data


async def _extract_image_bytes(client: httpx.AsyncClient, payload: Any) -> bytes:
    """从 OpenAI-compatible 响应中提取图片二进制。"""
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list) or not items:
        raise PaintError("图片接口未返回图片")

    item = items[0]
    if not isinstance(item, dict):
        raise PaintError("图片接口返回格式异常")

    b64_json = item.get("b64_json") or item.get("b64")
    if isinstance(b64_json, str) and b64_json.strip():
        return _decode_b64(b64_json)

    url = item.get("url")
    if isinstance(url, str) and url.strip():
        if url.startswith("data:"):
            return _decode_b64(url)
        response = await client.get(url.strip())
        if response.status_code >= 400:
            raise PaintError(f"下载生成图片失败（{response.status_code}）")
        if not response.content:
            raise PaintError("下载到的图片为空")
        return response.content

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

    async with httpx.AsyncClient(timeout=httpx.Timeout(config.timeout)) as client:
        response = await client.post(url, headers=headers, json=body)
        if response.status_code >= 400:
            detail = response.text[:200]
            raise PaintError(f"图片接口返回 {response.status_code}: {detail}")
        payload = response.json()
        return await _extract_image_bytes(client, payload)


async def generate_for_user(
    config: PaintConfig,
    user_key: str,
    prompt: str,
    size: str | None = None,
) -> bytes:
    """带启用状态、配置完整性与冷却时间检查的生图入口。"""
    if not config.enabled:
        raise PaintError("AI 生图功能未启用")
    if not config.ready:
        raise PaintError("AI 生图配置不完整：请设置 PAINT_API_KEY / PAINT_MODEL")

    cleaned = validate_prompt(config, prompt)
    remaining = paint_rate_limiter.check(user_key, config.cooldown_seconds)
    if remaining > 0:
        raise PaintError(f"画得太快了，{int(remaining + 0.999)} 秒后再试吧")
    return await generate_image(config, cleaned, size=size)
