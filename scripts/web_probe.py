#!/usr/bin/env python3
"""web_probe.py - 手动探测 web 搜索 provider 与网页抓取是否可用。

用法（在项目根目录执行）：
    python scripts/web_probe.py
    python scripts/web_probe.py "Python 3.14 新特性"
    python scripts/web_probe.py --fetch https://example.com
    python scripts/web_probe.py "查询词" --fetch https://example.com

不会打印任何 API Key / Token；不依赖 NoneBot driver 初始化。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from plugins.web.config import get_web_config  # noqa: E402
from plugins.web.fetch import fetch_url  # noqa: E402
from plugins.web.search import (  # noqa: E402
    build_providers,
    search_configured,
)


async def _run_provider(provider, query: str, count: int, timeout: float):
    return await asyncio.wait_for(provider.search(query, count), timeout=timeout)


def _probe_providers(config, query: str) -> tuple[int, int]:
    """逐个探测搜索 provider，返回 (成功数, 配置数)。"""
    providers = build_providers(config)
    built_names = {getattr(p, "name", "unknown") for p in providers}
    configured_names = list(config.search_providers)

    print(f"搜索配置: search_configured={search_configured(config)}")
    print(
        "SEARCH_PROVIDERS: "
        + (", ".join(configured_names) if configured_names else "(未配置)")
    )
    print(
        "可用 provider: "
        + (", ".join(sorted(built_names)) if built_names else "(无)")
    )

    for name in configured_names:
        if name not in built_names:
            print(f"[SKIP] {name} 未配置必要参数或不可用")

    if not providers:
        print(
            "没有可用的搜索 provider。请在 .env 中设置 SEARCH_PROVIDERS"
            "（如 tavily,bocha,searxng,duckduckgo）并配置对应的 API Key / Base URL。"
        )
        return 0, len(configured_names)

    succeeded = 0
    for provider in providers:
        name = getattr(provider, "name", "unknown")
        started = time.perf_counter()
        try:
            results = asyncio.run(
                _run_provider(
                    provider,
                    query,
                    3,
                    float(config.search_timeout_seconds),
                )
            )
        except Exception as exc:  # noqa: BLE001 - 探测脚本逐项报告失败
            latency = time.perf_counter() - started
            message = " ".join(str(exc).split())[:200]
            print(
                f"[FAIL] {name} results=0 latency={latency:.2f}s "
                f"error={type(exc).__name__}: {message}"
            )
            continue

        latency = time.perf_counter() - started
        items = list(results or [])
        print(f"[OK] {name} results={len(items)} latency={latency:.2f}s")
        if items:
            first = items[0]
            print(f"    title: {getattr(first, 'title', '')}")
            print(f"    url:   {getattr(first, 'url', '')}")
        succeeded += 1

    return succeeded, len(providers)


def _probe_fetch(config, url: str) -> bool:
    print(f"\n抓取测试: {url}")
    started = time.perf_counter()
    try:
        result = asyncio.run(fetch_url(url, config=config))
    except Exception as exc:  # noqa: BLE001 - 探测脚本逐项报告失败
        latency = time.perf_counter() - started
        message = " ".join(str(exc).split())[:200]
        print(
            f"[FAIL] fetch latency={latency:.2f}s "
            f"error={type(exc).__name__}: {message}"
        )
        return False

    latency = time.perf_counter() - started
    ok = getattr(result, "status", "") == "ok"
    tag = "[OK]" if ok else "[FAIL]"
    print(
        f"{tag} fetch status={result.status} latency={latency:.2f}s "
        f"title={result.title!r} chars={len(result.content or '')} "
        f"truncated={result.truncated}"
    )
    if result.error:
        print(f"    error: {result.error}")
    return ok


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(
        description="探测 foxMeido web 搜索 provider 与网页抓取是否可用"
    )
    parser.add_argument(
        "query",
        nargs="?",
        default="Python programming language",
        help="搜索关键词（默认: Python programming language）",
    )
    parser.add_argument(
        "--fetch",
        metavar="URL",
        default="",
        help="额外测试抓取指定 URL",
    )
    args = parser.parse_args(argv)

    config = get_web_config()
    print(
        "Web 配置: "
        f"tools_enabled={config.tools_enabled} "
        f"fetch_enabled={config.fetch_enabled} "
        f"search_enabled={config.search_enabled}"
    )
    print(f"搜索关键词: {args.query}")

    succeeded, configured = _probe_providers(config, args.query)
    fetch_ok = _probe_fetch(config, args.fetch) if args.fetch else False

    if succeeded > 0 or fetch_ok:
        print("\n探测结果: 至少一项成功")
        return 0

    if configured == 0:
        print(
            "\n探测结果: 未配置任何搜索 provider，也没有成功的抓取。"
            "请检查 SEARCH_PROVIDERS 与对应 API Key（TAVILY_API_KEY / BOCHA_API_KEY / "
            "SEARXNG_BASE_URL）。"
        )
    else:
        print("\n探测结果: 所有探测均失败，请检查网络、代理与 provider 配置。")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
