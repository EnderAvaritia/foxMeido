"""intent.py - 根据用户消息判断是否需要暴露 web_fetch / web_search 工具。

设计目标：闲聊轮不暴露任何 web 工具，避免工具 schema 的固定 token 开销；
只有消息里出现链接、github 仓库引用或明确搜索意图时才按需暴露。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_URL_RE = re.compile(r"https?://[^\s<>\"'`）)】\]，。；！？]+", re.I)
_GITHUB_SHORT_RE = re.compile(
    r"(?<![\w/])github:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", re.I
)
# owner/repo 形式（每侧至少包含一个字母，避免把 2024/12 当作仓库）
_REPO_PAIR_RE = re.compile(
    r"(?<![\w/.-])([A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*)"
    r"(?![\w/.-])"
)
_REPO_CONTEXT_KEYWORDS = (
    "github",
    "仓库",
    "项目",
    "repo",
    "代码库",
    "看看",
    "看一下",
    "看下",
    "查一下",
    "搜一下",
    "看",
    "读",
    "打开",
    "搜",
)

_SEARCH_KEYWORDS = (
    "搜一下",
    "搜一搜",
    "搜搜",
    "搜索",
    "帮我搜",
    "帮忙搜",
    "上网查",
    "网上查",
    "联网查",
    "百度一下",
    "谷歌一下",
    "google一下",
    "查一下资料",
    "查资料",
    "查网上",
    "网上搜",
    "最新消息",
    "最新新闻",
    "最近新闻",
    "今日新闻",
    "官网是什么",
    "官方网站",
    "search the web",
    "search online",
    "web search",
    "look it up online",
    "google it",
)

_FETCH_KEYWORDS = (
    "打开这个链接",
    "看看这个链接",
    "看一下这个链接",
    "读取这个链接",
    "读一下这个链接",
    "抓取这个网页",
    "读取这个网页",
    "读一下这个网页",
    "总结这个网页",
    "看看这个网页",
    "打开这个网页",
    "打开这个页面",
    "看看这个页面",
    "读取这个页面",
    "这个网址",
    "fetch this url",
    "open this link",
    "read this page",
    "read this url",
)


@dataclass(frozen=True)
class WebIntent:
    """本轮需要暴露的 web 工具。"""

    fetch: bool = False
    search: bool = False


def contains_url(text: str) -> bool:
    """文本中是否包含 http(s) 链接或 github:owner/repo 简写。"""
    if not isinstance(text, str) or not text.strip():
        return False
    return bool(_URL_RE.search(text) or _GITHUB_SHORT_RE.search(text))


def _repo_reference(text: str) -> str:
    """返回文本中形似 owner/repo 的引用（需带仓库上下文词），否则空串。"""
    lower = text.lower()
    if not any(keyword in lower for keyword in _REPO_CONTEXT_KEYWORDS):
        return ""
    for match in _REPO_PAIR_RE.finditer(text):
        candidate = match.group(1)
        left, _, right = candidate.partition("/")
        # 两侧都至少包含一个字母，排除纯数字/日期
        if any(ch.isalpha() for ch in left) and any(ch.isalpha() for ch in right):
            return candidate
    return ""


def wants_fetch(text: str) -> bool:
    """是否需要 web_fetch：包含链接、github 仓库引用或明确读页意图。"""
    if not isinstance(text, str) or not text.strip():
        return False
    if contains_url(text):
        return True
    if _repo_reference(text):
        return True
    lower = text.lower()
    return any(keyword in lower for keyword in _FETCH_KEYWORDS)


def wants_search(text: str) -> bool:
    """是否需要 web_search：明确的联网搜索意图。"""
    if not isinstance(text, str) or not text.strip():
        return False
    lower = text.lower()
    if any(keyword in lower for keyword in _SEARCH_KEYWORDS):
        return True
    return False


def detect_web_intent(text: str) -> WebIntent:
    """根据用户输入返回本轮应暴露的 web 工具。"""
    if not isinstance(text, str) or not text.strip():
        return WebIntent()
    return WebIntent(fetch=wants_fetch(text), search=wants_search(text))
