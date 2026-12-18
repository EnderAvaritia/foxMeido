"""
config.py - AI 生图配置

配置（.env）：
    PAINT_ENABLED              是否启用（默认 false）
    PAINT_API_BASE             OpenAI-compatible API 地址（默认回退 CHAT_API_BASE，再回退 OpenAI）
    PAINT_API_KEY              API Key（默认回退 CHAT_API_KEY）
    PAINT_MODEL                图片模型名（默认 gpt-image-1）
    PAINT_SIZE                 默认图片尺寸（默认 1024x1024）
    PAINT_TIMEOUT              单次请求超时秒数（默认 120）
    PAINT_COOLDOWN_SECONDS     同一用户两次生图的最小间隔秒数（默认 10，0 不限制）
    PAINT_MAX_PROMPT_LENGTH    提示词最大字符数（默认 1000）
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

from plugins.env_utils import _env_bool, _read_dotenv

DEFAULT_API_BASE = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-image-1"
DEFAULT_SIZE = "1024x1024"

_SIZE_RE = re.compile(r"^\d{2,5}[xX]\d{2,5}$")


@dataclass(frozen=True)
class PaintConfig:
    """AI 生图配置快照。"""

    enabled: bool
    api_base: str
    api_key: str
    model: str
    size: str
    timeout: float
    cooldown_seconds: float
    max_prompt_length: int

    @property
    def ready(self) -> bool:
        """配置是否完整到可以发起请求。"""
        return bool(self.api_base and self.api_key and self.model)


def _int_env(key: str, default: int, *, minimum: int = 0) -> int:
    """读取整数配置；非法值回退默认值。"""
    raw = _read_dotenv(key)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(value, minimum)


def _float_env(key: str, default: float, *, minimum: float = 0.0) -> float:
    """读取浮点配置；非法值回退默认值。"""
    raw = _read_dotenv(key)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return max(value, minimum)


def normalize_size(raw: str | None) -> str | None:
    """校验图片尺寸格式；非法返回 None。"""
    if not raw:
        return None
    value = raw.strip().lower()
    return value if _SIZE_RE.fullmatch(value) else None


def get_paint_config() -> PaintConfig:
    """每次调用时从环境变量 / .env 读取配置。"""
    size = normalize_size(_read_dotenv("PAINT_SIZE")) or DEFAULT_SIZE
    api_base = (
        _read_dotenv("PAINT_API_BASE")
        or _read_dotenv("CHAT_API_BASE")
        or DEFAULT_API_BASE
    ).strip()
    api_key = (_read_dotenv("PAINT_API_KEY") or _read_dotenv("CHAT_API_KEY")).strip()

    return PaintConfig(
        enabled=_env_bool("PAINT_ENABLED", "false"),
        api_base=api_base,
        api_key=api_key,
        model=(_read_dotenv("PAINT_MODEL") or DEFAULT_MODEL).strip(),
        size=size,
        timeout=_float_env("PAINT_TIMEOUT", 120.0, minimum=1.0),
        cooldown_seconds=_float_env("PAINT_COOLDOWN_SECONDS", 10.0),
        max_prompt_length=_int_env("PAINT_MAX_PROMPT_LENGTH", 1000, minimum=1),
    )
