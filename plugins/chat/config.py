"""
config.py - AI 对话配置

配置（.env）：
    CHAT_ENABLED          是否启用（默认 false）
    CHAT_WAKE_AT_ENABLED  群聊 @机器人 唤醒（默认 false）
    CHAT_WAKE_NAME_ENABLED 群聊以 NICKNAME 中的昵称开头唤醒（默认 false）
    CHAT_WAKE_REPLY_ENABLED 群聊引用回复机器人消息时唤醒（默认 false）
    CHAT_WAKE_REPLY_TARGETS 引用唤醒目标：ai（默认，仅 AI 回复，插件回复不唤醒）/ all（旧行为）
    CHAT_REPLY_WAKE_UNKNOWN 引用来源未知时（如重启后）：legacy（默认旧行为）/ ignore（不唤醒）
    CHAT_API_BASE         OpenAI-compatible API 地址（默认 https://api.openai.com/v1）
    CHAT_API_KEY          API Key（启用时必填）
    CHAT_MODEL            模型名（默认 gpt-4o-mini）
    CHAT_SYSTEM_PROMPT_FILE 从文件加载人设/系统提示词（优先于 CHAT_SYSTEM_PROMPT）
    CHAT_SYSTEM_PROMPT    系统提示词（未配置文件或文件读取失败时使用）
    CHAT_MAX_HISTORY      携带的历史消息条数（默认 12）
    CHAT_TIMEOUT          单次请求超时秒数（默认 60）
    CHAT_MAX_RETRIES      瞬时失败（5xx/429/连接错误）自动重试次数（默认 2，0 不重试）
    CHAT_MAX_OUTPUT       回复最大字符数（默认 2000，<=0 不截断）
    CHAT_MAX_TOKENS       单次回复最大 token 数（默认 1024）
    CHAT_MAX_INPUT        单条问题最大字符数（默认 2000）
    CHAT_USER_COOLDOWN_SECONDS 同一用户两次对话最小间隔秒数（默认 5，0 不限制）
    CHAT_MAX_CONCURRENT   全局最大并发对话数（默认 8）
    CHAT_MAX_TOOL_ROUNDS  工具调用轮次上限（默认 2）
    CHAT_MAX_TOOL_CALLS   单轮最多执行的工具调用数（默认 4）
    CHAT_TOOL_TIMEOUT_SECONDS 单个工具调用超时秒数（默认 30）
    CHAT_STEAM_TOOLS_ENABLED 是否向模型暴露 Steam 只读工具（默认 true）
    CHAT_ARCHIVE_TOOLS_ENABLED 是否向模型暴露消息归档只读工具（默认 true；需开启 MESSAGE_ARCHIVE_ENABLED）
    CHAT_WEB_TOOLS_ENABLED 是否向模型暴露 web 工具（默认 true；按意图按需暴露）
    CHAT_WEB_FETCH_ENABLED 是否提供 web_fetch 工具（默认 true）
    CHAT_WEB_SEARCH_ENABLED 是否提供 web_search 工具（默认 true；需配置 SEARCH_PROVIDERS）
    CHAT_MARKDOWN_ENABLED 是否尝试以原生 Markdown 发送 AI 回复（默认 false，Milky 生效）
    CHAT_MARKDOWN_IMAGE_ENABLED 是否把 AI 回复的 Markdown 渲染为图片发送（默认 false）
    CHAT_MARKDOWN_IMAGE_MIN_CHARS 长文转图片的最小字符数（默认 800）
    CHAT_IMAGE_LINK_ENABLED 是否自动下载并发送消息中的图片链接（默认 true）
    CHAT_IMAGE_LINK_MAX_IMAGES 单条消息最多自动发送的图片链接数（默认 2）
    CHAT_IMAGE_LINK_MAX_BYTES 图片链接单张最大字节数（默认 5 MiB）
    CHAT_IMAGE_LINK_TIMEOUT_SECONDS 图片链接下载超时秒数（默认 15）
    CHAT_VISION_ENABLED   是否把图片作为多模态输入发送给模型（默认 false）
    CHAT_VISION_MAX_IMAGES 单条消息最多携带的图片数（默认 2）
    CHAT_VISION_MAX_IMAGE_BYTES 单张图片最大字节数（默认 5 MiB）
    CHAT_VISION_TIMEOUT_SECONDS 图片下载超时秒数（默认 15）
    CHAT_FILE_ENABLED     是否读取用户发送的文件（文本/代码/DOCX，可选 PDF，默认 true）
    CHAT_FILE_MAX_FILES   单条消息最多读取的文件数（默认 2，最大 4）
    CHAT_FILE_MAX_BYTES   单个文件最大字节数（默认 2 MiB）
    CHAT_FILE_MAX_CHARS   单条消息注入模型的文件文本总字符上限（默认 12000）
    CHAT_FILE_TIMEOUT_SECONDS 文件下载超时秒数（默认 15）
    CHAT_FILE_SEND_ENABLED 是否允许 AI 生成文件并上传发送（默认 true）
    CHAT_FILE_SEND_MAX_BYTES 单个生成文件最大字节数（默认 256 KiB）
    CHAT_ALLOW_GROUPS     允许的群号，逗号分隔（留空 = 所有群）
    CHAT_DB_PATH          对话历史 SQLite 路径（默认 data/db/chat.db）

多服务商 / 多模型（可选，均默认回退 CHAT_*）：
    CHAT_VISION_API_BASE / CHAT_VISION_API_KEY / CHAT_VISION_MODEL
        图片理解使用的服务商与模型；未设置时沿用 CHAT_*。
    CHAT_VISION_SUPPORTS_TOOLS
        视觉模型是否同时支持 function calling（默认 false）。
    CHAT_TOOL_API_BASE / CHAT_TOOL_API_KEY / CHAT_TOOL_MODEL
        工具调用使用的服务商与模型；未设置时沿用 CHAT_*。
    CHAT_TOOL_SUPPORTS_VISION
        工具模型是否同时支持图片输入（默认 false）。

安全：覆盖配置使用不同 API Base 且未显式设置对应 API Key 时，不会继承
CHAT_API_KEY，避免把聊天密钥发给第三方。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from nonebot.log import logger

from plugins.env_utils import _env_bool, _env_float, _env_int, _read_dotenv

# 项目根目录：此文件位于 plugins/chat/，往上级 2 层
_PROJECT_ROOT: str = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)

DEFAULT_API_BASE = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4o-mini"
DEFAULT_SYSTEM_PROMPT = (
    "你是一个运行在 QQ 群里的 AI 助手。请用简洁、自然的中文回答，直接解决问题；"
    "不确定的内容如实说明，不要编造。"
)


@dataclass(frozen=True)
class LLMProfile:
    """一次请求使用的服务商 / 模型 profile。"""

    name: str
    api_base: str
    api_key: str
    model: str
    timeout: float
    max_tokens: int
    supports_vision: bool = False
    supports_tools: bool = False
    max_retries: int = 2

    @property
    def ready(self) -> bool:
        return bool(self.api_base and self.api_key and self.model)


@dataclass(frozen=True)
class ChatConfig:
    """AI 对话配置快照。"""

    enabled: bool
    wake_at_enabled: bool
    wake_name_enabled: bool
    api_base: str
    api_key: str
    model: str
    system_prompt: str
    max_history: int
    timeout: float
    max_output: int
    max_tokens: int
    allow_groups: frozenset[int]
    db_path: str
    max_input: int = 2000
    user_cooldown_seconds: float = 5.0
    max_concurrent: int = 8
    max_tool_rounds: int = 2
    max_tool_calls: int = 4
    tool_timeout_seconds: float = 30.0
    steam_tools_enabled: bool = True
    archive_tools_enabled: bool = True
    web_tools_enabled: bool = True
    web_fetch_enabled: bool = True
    web_search_enabled: bool = True
    markdown_enabled: bool = False
    markdown_image_enabled: bool = False
    markdown_image_min_chars: int = 800
    image_link_enabled: bool = True
    image_link_max_images: int = 2
    image_link_max_bytes: int = 5 * 1024 * 1024
    image_link_timeout_seconds: float = 15.0
    vision_enabled: bool = False
    vision_max_images: int = 2
    vision_max_image_bytes: int = 5 * 1024 * 1024
    vision_timeout_seconds: float = 15.0
    vision_api_base: str = ""
    vision_api_key: str = ""
    vision_model: str = ""
    vision_supports_tools: bool = False
    tool_api_base: str = ""
    tool_api_key: str = ""
    tool_model: str = ""
    tool_supports_vision: bool = False
    wake_reply_enabled: bool = False
    wake_reply_targets: str = "ai"
    reply_wake_unknown: str = "legacy"
    max_retries: int = 2
    file_read_enabled: bool = True
    file_max_files: int = 2
    file_max_bytes: int = 2 * 1024 * 1024
    file_max_chars: int = 12000
    file_timeout_seconds: float = 15.0
    file_send_enabled: bool = True
    file_send_max_bytes: int = 256 * 1024

    @property
    def ready(self) -> bool:
        """配置是否完整到可以发起请求。"""
        return bool(self.api_base and self.api_key and self.model)

    @property
    def default_profile(self) -> LLMProfile:
        return LLMProfile(
            name="default",
            api_base=self.api_base,
            api_key=self.api_key,
            model=self.model,
            timeout=self.timeout,
            max_tokens=self.max_tokens,
            supports_vision=True,
            supports_tools=True,
            max_retries=self.max_retries,
        )

    @property
    def vision_profile(self) -> LLMProfile | None:
        if not (self.vision_api_base or self.vision_api_key or self.vision_model):
            return None
        base = self.vision_api_base or self.api_base
        if self.vision_api_key:
            key = self.vision_api_key
        elif self.vision_api_base and not _same_origin(
            self.vision_api_base, self.api_base
        ):
            key = ""
        else:
            key = self.api_key
        return LLMProfile(
            name="vision",
            api_base=base,
            api_key=key,
            model=self.vision_model or self.model,
            timeout=self.timeout,
            max_tokens=self.max_tokens,
            supports_vision=True,
            supports_tools=self.vision_supports_tools,
            max_retries=self.max_retries,
        )

    @property
    def tool_profile(self) -> LLMProfile | None:
        if not (self.tool_api_base or self.tool_api_key or self.tool_model):
            return None
        base = self.tool_api_base or self.api_base
        if self.tool_api_key:
            key = self.tool_api_key
        elif self.tool_api_base and not _same_origin(
            self.tool_api_base, self.api_base
        ):
            key = ""
        else:
            key = self.api_key
        return LLMProfile(
            name="tool",
            api_base=base,
            api_key=key,
            model=self.tool_model or self.model,
            timeout=self.timeout,
            max_tokens=self.max_tokens,
            supports_vision=self.tool_supports_vision,
            supports_tools=True,
            max_retries=self.max_retries,
        )

    def select_profile(
        self,
        *,
        has_images: bool,
        has_tools: bool,
    ) -> tuple[LLMProfile, bool]:
        """按能力选择本次对话使用的 profile。

        Returns:
            (profile, allow_tools)。当图片与工具同时存在，但视觉/工具覆盖
            profile 都不支持另一项能力时，优先保证图片输入并关闭本轮工具。
        """
        default = self.default_profile
        vision = self.vision_profile
        tool = self.tool_profile

        if has_images and has_tools:
            if vision is not None and vision.ready and vision.supports_tools:
                return vision, True
            if tool is not None and tool.ready and tool.supports_vision:
                return tool, True
            if vision is not None and vision.ready:
                return vision, False
            if vision is None:
                # 未配置视觉覆盖时，默认 profile 仍按旧行为同时承担图片与工具。
                return default, True
            return default, True
        if has_images:
            if vision is not None and vision.ready:
                return vision, False
            return default, has_tools
        if has_tools:
            if tool is not None and tool.ready:
                return tool, True
            return default, True
        return default, False


def _int_env(
    key: str,
    default: int,
    *,
    minimum: int = 0,
    maximum: int | None = None,
) -> int:
    """读取整数配置；非法值回退默认值。"""
    return _env_int(key, default, minimum=minimum, maximum=maximum)


def _float_env(
    key: str,
    default: float,
    *,
    minimum: float = 0.1,
    maximum: float | None = None,
) -> float:
    """读取浮点配置；拒绝 NaN/Inf，非法值回退默认值。"""
    return _env_float(key, default, minimum=minimum, maximum=maximum)


def _choice_env(key: str, default: str, choices: set[str]) -> str:
    """读取枚举配置；非法值回退默认值。"""
    raw = _read_dotenv(key).strip().lower()
    return raw if raw in choices else default


def parse_group_ids(raw: str) -> frozenset[int]:
    """解析逗号/空格分隔的群号列表。"""
    result: set[int] = set()
    for part in re.split(r"[,，\s]+", raw.strip()):
        part = part.strip()
        if part.isdigit():
            result.add(int(part))
    return frozenset(result)


def _same_origin(url_a: str, url_b: str) -> bool:
    """判断两个 API 地址是否同源（scheme + host + port）。"""
    try:
        a = urlsplit(url_a)
        b = urlsplit(url_b)
    except ValueError:
        return False
    return (a.scheme.lower(), a.netloc.lower()) == (
        b.scheme.lower(),
        b.netloc.lower(),
    )


def _resolve_profile_fields(
    prefix: str,
    *,
    default_base: str,
    default_key: str,
    default_model: str,
) -> tuple[str, str, str]:
    """解析覆盖 profile 的 base/key/model。

    三者均未配置时返回空字符串，表示没有覆盖 profile。
    覆盖了不同 origin 的 API Base 且未显式提供 key 时，不继承默认 key。
    """
    raw_base = _read_dotenv(f"{prefix}API_BASE").strip()
    raw_key = _read_dotenv(f"{prefix}API_KEY").strip()
    raw_model = _read_dotenv(f"{prefix}MODEL").strip()
    if not (raw_base or raw_key or raw_model):
        return "", "", ""

    base = raw_base or default_base
    if raw_key:
        key = raw_key
    elif raw_base and not _same_origin(raw_base, default_base):
        key = ""
    else:
        key = default_key
    model = raw_model or default_model
    return base, key, model


def _load_system_prompt() -> str:
    """读取人设/系统提示词；文件优先，失败或为空时回退内联配置。"""
    fallback = _read_dotenv("CHAT_SYSTEM_PROMPT") or DEFAULT_SYSTEM_PROMPT
    raw_path = _read_dotenv("CHAT_SYSTEM_PROMPT_FILE").strip()
    if not raw_path:
        return fallback

    path = Path(raw_path)
    if not path.is_absolute():
        path = Path(_PROJECT_ROOT) / path
    try:
        content = path.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError) as exc:
        logger.warning(
            "读取 CHAT_SYSTEM_PROMPT_FILE 失败（{}）: {}，回退 CHAT_SYSTEM_PROMPT",
            path,
            exc,
        )
        return fallback
    if not content:
        logger.warning(
            "CHAT_SYSTEM_PROMPT_FILE 内容为空: {}，回退 CHAT_SYSTEM_PROMPT",
            path,
        )
        return fallback
    return content


def get_chat_config() -> ChatConfig:
    """每次调用时从环境变量 / .env 读取配置。"""
    db_path = _read_dotenv("CHAT_DB_PATH") or os.path.join("data", "db", "chat.db")
    if not os.path.isabs(db_path):
        db_path = os.path.join(_PROJECT_ROOT, db_path)

    api_base = (_read_dotenv("CHAT_API_BASE") or DEFAULT_API_BASE).strip()
    api_key = _read_dotenv("CHAT_API_KEY").strip()
    model = (_read_dotenv("CHAT_MODEL") or DEFAULT_MODEL).strip()
    vision_base, vision_key, vision_model = _resolve_profile_fields(
        "CHAT_VISION_",
        default_base=api_base,
        default_key=api_key,
        default_model=model,
    )
    tool_base, tool_key, tool_model = _resolve_profile_fields(
        "CHAT_TOOL_",
        default_base=api_base,
        default_key=api_key,
        default_model=model,
    )

    return ChatConfig(
        enabled=_env_bool("CHAT_ENABLED", "false"),
        wake_at_enabled=_env_bool("CHAT_WAKE_AT_ENABLED", "false"),
        wake_name_enabled=_env_bool("CHAT_WAKE_NAME_ENABLED", "false"),
        wake_reply_enabled=_env_bool("CHAT_WAKE_REPLY_ENABLED", "false"),
        wake_reply_targets=_choice_env(
            "CHAT_WAKE_REPLY_TARGETS", "ai", {"ai", "all"}
        ),
        reply_wake_unknown=_choice_env(
            "CHAT_REPLY_WAKE_UNKNOWN", "legacy", {"legacy", "ignore"}
        ),
        api_base=api_base,
        api_key=api_key,
        model=model,
        system_prompt=_load_system_prompt(),
        max_history=_int_env("CHAT_MAX_HISTORY", 12, maximum=200),
        timeout=_float_env("CHAT_TIMEOUT", 60.0, minimum=1.0, maximum=600.0),
        max_retries=_int_env("CHAT_MAX_RETRIES", 2, minimum=0, maximum=5),
        max_output=_int_env("CHAT_MAX_OUTPUT", 2000, maximum=20000),
        max_tokens=_int_env("CHAT_MAX_TOKENS", 1024, minimum=1, maximum=65536),
        allow_groups=parse_group_ids(_read_dotenv("CHAT_ALLOW_GROUPS")),
        db_path=db_path,
        max_input=_int_env("CHAT_MAX_INPUT", 2000, minimum=1, maximum=20000),
        user_cooldown_seconds=_float_env(
            "CHAT_USER_COOLDOWN_SECONDS", 5.0, minimum=0.0, maximum=86400.0
        ),
        max_concurrent=_int_env(
            "CHAT_MAX_CONCURRENT", 8, minimum=1, maximum=100
        ),
        max_tool_rounds=_int_env(
            "CHAT_MAX_TOOL_ROUNDS", 2, minimum=0, maximum=5
        ),
        max_tool_calls=_int_env(
            "CHAT_MAX_TOOL_CALLS", 4, minimum=1, maximum=20
        ),
        tool_timeout_seconds=_float_env(
            "CHAT_TOOL_TIMEOUT_SECONDS", 30.0, minimum=1.0, maximum=300.0
        ),
        steam_tools_enabled=_env_bool("CHAT_STEAM_TOOLS_ENABLED", "true"),
        archive_tools_enabled=_env_bool("CHAT_ARCHIVE_TOOLS_ENABLED", "true"),
        web_tools_enabled=_env_bool("CHAT_WEB_TOOLS_ENABLED", "true"),
        web_fetch_enabled=_env_bool("CHAT_WEB_FETCH_ENABLED", "true"),
        web_search_enabled=_env_bool("CHAT_WEB_SEARCH_ENABLED", "true"),
        markdown_enabled=_env_bool("CHAT_MARKDOWN_ENABLED", "false"),
        markdown_image_enabled=_env_bool("CHAT_MARKDOWN_IMAGE_ENABLED", "false"),
        markdown_image_min_chars=_int_env(
            "CHAT_MARKDOWN_IMAGE_MIN_CHARS", 800, minimum=50, maximum=20000
        ),
        image_link_enabled=_env_bool("CHAT_IMAGE_LINK_ENABLED", "true"),
        image_link_max_images=_int_env(
            "CHAT_IMAGE_LINK_MAX_IMAGES", 2, minimum=1, maximum=4
        ),
        image_link_max_bytes=_int_env(
            "CHAT_IMAGE_LINK_MAX_BYTES",
            5 * 1024 * 1024,
            minimum=1024,
            maximum=20 * 1024 * 1024,
        ),
        image_link_timeout_seconds=_float_env(
            "CHAT_IMAGE_LINK_TIMEOUT_SECONDS", 15.0, minimum=1.0, maximum=60.0
        ),
        vision_enabled=_env_bool("CHAT_VISION_ENABLED", "false"),
        vision_max_images=_int_env(
            "CHAT_VISION_MAX_IMAGES", 2, minimum=1, maximum=4
        ),
        vision_max_image_bytes=_int_env(
            "CHAT_VISION_MAX_IMAGE_BYTES",
            5 * 1024 * 1024,
            minimum=1024,
            maximum=20 * 1024 * 1024,
        ),
        vision_timeout_seconds=_float_env(
            "CHAT_VISION_TIMEOUT_SECONDS", 15.0, minimum=1.0, maximum=60.0
        ),
        file_read_enabled=_env_bool("CHAT_FILE_ENABLED", "true"),
        file_max_files=_int_env("CHAT_FILE_MAX_FILES", 2, minimum=1, maximum=4),
        file_max_bytes=_int_env(
            "CHAT_FILE_MAX_BYTES",
            2 * 1024 * 1024,
            minimum=1024,
            maximum=20 * 1024 * 1024,
        ),
        file_max_chars=_int_env(
            "CHAT_FILE_MAX_CHARS", 12000, minimum=500, maximum=100000
        ),
        file_timeout_seconds=_float_env(
            "CHAT_FILE_TIMEOUT_SECONDS", 15.0, minimum=1.0, maximum=60.0
        ),
        file_send_enabled=_env_bool("CHAT_FILE_SEND_ENABLED", "true"),
        file_send_max_bytes=_int_env(
            "CHAT_FILE_SEND_MAX_BYTES",
            256 * 1024,
            minimum=1024,
            maximum=5 * 1024 * 1024,
        ),
        vision_api_base=vision_base,
        vision_api_key=vision_key,
        vision_model=vision_model,
        vision_supports_tools=_env_bool(
            "CHAT_VISION_SUPPORTS_TOOLS", "false"
        ),
        tool_api_base=tool_base,
        tool_api_key=tool_key,
        tool_model=tool_model,
        tool_supports_vision=_env_bool("CHAT_TOOL_SUPPORTS_VISION", "false"),
    )
