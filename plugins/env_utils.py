"""
env_utils.py - 环境变量与网络代理工具

通用工具函数，不依赖任何业务模块。
从 .env 文件读取配置、获取代理设置等。
"""

from __future__ import annotations

import math
import os
import re
import threading

from nonebot.log import logger


# 项目根目录：此文件位于 plugins/，往上级 1 层
_PROJECT_ROOT: str = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_ENV_LINE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")
_CACHE_LOCK = threading.Lock()
_ENV_FILE_CACHE: dict[str, tuple[tuple[int, int], dict[str, str]]] = {}


def clear_dotenv_cache() -> None:
    """清空 .env 文件解析缓存（测试或运行期重载配置时使用）。"""
    with _CACHE_LOCK:
        _ENV_FILE_CACHE.clear()


def _parse_quoted_value(
    rest: str,
    lines: list[str],
    index: int,
) -> tuple[str, int]:
    """解析带引号的值，支持跨行与双引号转义。

    返回 (值, 额外消费的行数)。
    """
    quote = rest[0]
    chunks: list[str] = []
    current = rest[1:]
    consumed = 0
    while True:
        escaped = False
        end_index = -1
        for pos, ch in enumerate(current):
            if quote == '"' and ch == "\\" and not escaped:
                escaped = True
                continue
            if ch == quote and not escaped:
                end_index = pos
                break
            escaped = False

        if end_index >= 0:
            chunks.append(current[:end_index])
            break

        chunks.append(current)
        if index + consumed >= len(lines):
            # 引号未闭合：返回已收集内容，避免吞掉整个文件
            break
        current = lines[index + consumed]
        consumed += 1

    raw = "\n".join(chunks)
    if quote == '"':
        raw = (
            raw.replace("\\n", "\n")
            .replace("\\r", "\r")
            .replace("\\t", "\t")
            .replace('\\"', '"')
            .replace("\\\\", "\\")
        )
    return raw, consumed


def _parse_value(rest: str, lines: list[str], index: int) -> tuple[str, int]:
    """解析 ``KEY=`` 右侧的值，正确处理引号、# 与行内注释。"""
    value = rest.strip()
    if not value:
        return "", 0

    if value[0] in ('"', "'"):
        return _parse_quoted_value(value, lines, index)

    # 非引号值：只有空白后的 # 才视为行内注释，保留 token 中的 #
    comment_pos = -1
    for pos, ch in enumerate(value):
        if ch == "#" and (pos == 0 or value[pos - 1].isspace()):
            comment_pos = pos
            break
    if comment_pos >= 0:
        value = value[:comment_pos]
    return value.strip(), 0


def _parse_env_file(fpath: str) -> dict[str, str]:
    """解析单个 .env 文件为键值字典。"""
    with open(fpath, "r", encoding="utf-8-sig", errors="ignore") as f:
        lines = f.read().splitlines()

    result: dict[str, str] = {}
    index = 0
    while index < len(lines):
        raw_line = lines[index]
        index += 1
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()

        match = _ENV_LINE_RE.match(line)
        if not match:
            continue

        key = match.group(1)
        value, consumed = _parse_value(match.group(2), lines, index)
        index += consumed
        result[key] = value
    return result


def _load_env_file(fpath: str) -> dict[str, str]:
    """按 mtime/size 缓存解析结果，避免每次读取都扫描整个文件。"""
    try:
        stat = os.stat(fpath)
    except OSError:
        return {}
    signature = (stat.st_mtime_ns, stat.st_size)
    with _CACHE_LOCK:
        cached = _ENV_FILE_CACHE.get(fpath)
        if cached is not None and cached[0] == signature:
            return cached[1]
    try:
        parsed = _parse_env_file(fpath)
    except OSError:
        return {}
    with _CACHE_LOCK:
        _ENV_FILE_CACHE[fpath] = (signature, parsed)
    return parsed


def _candidate_env_files() -> list[str]:
    env_name = os.getenv("ENVIRONMENT", "").strip()
    candidates: list[str] = []
    if env_name:
        candidates.append(os.path.join(_PROJECT_ROOT, f".env.{env_name}"))
    candidates.append(os.path.join(_PROJECT_ROOT, ".env"))
    return candidates


def _read_dotenv(key: str) -> str:
    """
    从环境变量或 .env 文件读取配置。

    读取优先级：
    1. 进程环境变量（保留其中的 ``#`` 等原始字符）
    2. ``.env.{ENVIRONMENT}``（如果设置了 ENVIRONMENT）
    3. ``.env``

    文件解析支持：
    - ``export KEY=VALUE``
    - 单/双引号值（引号内的 ``#`` 不会被截断）
    - 跨行引号值
    - 行内注释（非引号值仅将空白后的 ``#`` 视为注释）
    - Windows BOM（``utf-8-sig``）
    """
    value = os.getenv(key)
    if value is not None and value.strip() != "":
        return value

    for fpath in _candidate_env_files():
        if not os.path.isfile(fpath):
            continue
        parsed = _load_env_file(fpath)
        if key in parsed and parsed[key] != "":
            return parsed[key]

    return ""


def _env_bool(key: str, default: str) -> bool:
    """读取布尔类型的环境变量。"""
    return (_read_dotenv(key) or default).strip().lower() in ("true", "1", "yes", "on")


def _env_int(
    key: str,
    default: int,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    """读取整数环境变量，非法值回退默认值并记录警告。"""
    raw = _read_dotenv(key).strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("环境变量 {}={!r} 不是整数，使用默认值 {}", key, raw, default)
        return default
    if minimum is not None and value < minimum:
        logger.warning("环境变量 {}={} 小于最小值 {}，已修正", key, value, minimum)
        value = minimum
    if maximum is not None and value > maximum:
        logger.warning("环境变量 {}={} 大于最大值 {}，已修正", key, value, maximum)
        value = maximum
    return value


def _env_float(
    key: str,
    default: float,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    """读取浮点环境变量，拒绝 NaN/Inf，非法值回退默认值并记录警告。"""
    raw = _read_dotenv(key).strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("环境变量 {}={!r} 不是数字，使用默认值 {}", key, raw, default)
        return default
    if not math.isfinite(value):
        logger.warning("环境变量 {}={!r} 不是有限数字，使用默认值 {}", key, raw, default)
        return default
    if minimum is not None and value < minimum:
        logger.warning("环境变量 {}={} 小于最小值 {}，已修正", key, value, minimum)
        value = minimum
    if maximum is not None and value > maximum:
        logger.warning("环境变量 {}={} 大于最大值 {}，已修正", key, value, maximum)
        value = maximum
    return value


def _normalized_proxy_pair() -> tuple[str, str]:
    http_proxy = _read_dotenv("HTTP_PROXY").strip()
    https_proxy = _read_dotenv("HTTPS_PROXY").strip()
    if http_proxy and not https_proxy:
        https_proxy = http_proxy
    elif https_proxy and not http_proxy:
        http_proxy = https_proxy
    return http_proxy, https_proxy


def get_http_proxy() -> str:
    """获取 HTTP 代理地址（Playwright / httpx 用）。每次调用时从环境变量读取。"""
    http_proxy, _ = _normalized_proxy_pair()
    return http_proxy


def get_proxies() -> dict[str, str]:
    """获取代理配置字典（requests 用）。每次调用时从环境变量读取。"""
    http_proxy, https_proxy = _normalized_proxy_pair()
    proxies: dict[str, str] = {}
    if http_proxy:
        proxies["http"] = http_proxy
        proxies["https"] = https_proxy
    return proxies


def get_httpx_proxy() -> str | None:
    """获取 httpx.AsyncClient 可用的代理 URL（未配置时返回 None）。"""
    http_proxy, https_proxy = _normalized_proxy_pair()
    return https_proxy or http_proxy or None
