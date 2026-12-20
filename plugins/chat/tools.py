"""tools.py - AI 对话工具注册表（schema、参数校验、超时与输出截断）。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from nonebot.log import logger

from plugins.protocol import FileAttachment

_MAX_TOOL_RESULT_CHARS = 4000


@dataclass
class ToolContext:
    """一次工具调用的上下文。"""

    user_key: str
    session: str = ""
    bot: Any = None
    config: Any = None


@dataclass
class ToolResult:
    """工具执行结果：文本 + 随回复发送的图片/文件 + 供模型查看的图片 data URL。"""

    text: str
    images: list[bytes] = field(default_factory=list)
    model_images: list[str] = field(default_factory=list)
    files: list[FileAttachment] = field(default_factory=list)


ToolHandler = Callable[[dict[str, Any], ToolContext], Awaitable[ToolResult]]


@dataclass
class ToolSpec:
    """单个工具定义。"""

    name: str
    description: str
    parameters: dict[str, Any]
    handler: ToolHandler
    timeout: float = 30.0

    def schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class ToolRegistry:
    """收集工具并按 OpenAI function calling 协议暴露与执行。"""

    def __init__(self, *, default_timeout: float = 30.0) -> None:
        self._tools: dict[str, ToolSpec] = {}
        self._default_timeout = default_timeout

    def register(
        self,
        name: str,
        description: str,
        parameters: dict[str, Any],
        handler: ToolHandler,
        *,
        timeout: float | None = None,
    ) -> None:
        self._tools[name] = ToolSpec(
            name=name,
            description=description,
            parameters=parameters,
            handler=handler,
            timeout=self._default_timeout if timeout is None else timeout,
        )

    def has_tools(self) -> bool:
        return bool(self._tools)

    def specs(self) -> list[dict[str, Any]]:
        return [spec.schema() for spec in self._tools.values()]

    @staticmethod
    def _parse_arguments(arguments: str | dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        if isinstance(arguments, dict):
            return arguments, ""
        if not isinstance(arguments, str) or not arguments.strip():
            return {}, ""
        try:
            parsed = json.loads(arguments)
        except json.JSONDecodeError:
            return None, "工具参数不是合法 JSON"
        if not isinstance(parsed, dict):
            return None, "工具参数必须是 JSON 对象"
        return parsed, ""

    @staticmethod
    def _validate_required(spec: ToolSpec, args: dict[str, Any]) -> str:
        required = spec.parameters.get("required")
        if not isinstance(required, list):
            return ""
        missing = [name for name in required if name not in args or args[name] is None]
        if missing:
            return f"缺少必要参数：{', '.join(str(item) for item in missing)}"
        return ""

    async def execute(
        self,
        name: str,
        arguments: str | dict[str, Any],
        context: ToolContext,
    ) -> ToolResult:
        spec = self._tools.get(name)
        if spec is None:
            return ToolResult(f"未知工具：{name}")

        args, parse_error = self._parse_arguments(arguments)
        if args is None:
            return ToolResult(parse_error)
        missing_error = self._validate_required(spec, args)
        if missing_error:
            return ToolResult(missing_error)

        try:
            result = await asyncio.wait_for(
                spec.handler(args, context), timeout=spec.timeout
            )
        except (asyncio.TimeoutError, TimeoutError):
            logger.warning("AI 工具 {} 执行超时（{} 秒）", name, spec.timeout)
            return ToolResult(f"工具 {name} 执行超时，请稍后重试")
        except Exception as exc:  # noqa: BLE001 - 工具异常不向模型泄漏内部细节
            logger.warning("AI 工具 {} 执行失败: {}: {}", name, type(exc).__name__, exc)
            return ToolResult(f"工具 {name} 执行失败（{type(exc).__name__}）")

        if not isinstance(result, ToolResult):
            return ToolResult(str(result))
        text = result.text
        if len(text) > _MAX_TOOL_RESULT_CHARS:
            text = text[:_MAX_TOOL_RESULT_CHARS] + "…（结果过长已截断）"
        return ToolResult(
            text=text,
            images=list(result.images),
            model_images=list(result.model_images),
            files=list(result.files),
        )
