"""
errors.py - 协议错误归一化

插件只需要关心「发送失败是否值得重试」，不需要知道失败来自
OneBot V11 的 ActionFailed 还是 Milky 的 ActionFailed。
"""

from __future__ import annotations


_KNOWN_SEND_EXCEPTIONS = {
    "ActionFailed",
    "NetworkError",
    "ApiNotAvailable",
    "ApiTimeout",
}

_RETRYABLE_SEND_EXCEPTIONS = {
    "ActionFailed",
    "NetworkError",
    "ApiTimeout",
}


class SendError(Exception):
    """消息发送失败。"""

    def __init__(self, *, retryable: bool, cause: BaseException) -> None:
        self.retryable = retryable
        self.cause = cause
        super().__init__(f"{type(cause).__name__}: {cause}")


_NON_RETRYABLE_NAMES = {
    "UnsupportedApi",
    "UnsupportedContentType",
    "InvalidAccessToken",
}
_NON_RETRYABLE_RETCODES = {"400", "401", "403", "404", "1400", "1401", "1403", "1404"}


def _mro_names(exc: BaseException) -> set[str]:
    return {cls.__name__ for cls in type(exc).__mro__}


def is_send_exception(exc: BaseException) -> bool:
    """是否为已知的协议端发送异常（含 Milky 异常子类）。"""
    return bool(_mro_names(exc) & _KNOWN_SEND_EXCEPTIONS)


def _is_retryable(exc: BaseException) -> bool:
    names = _mro_names(exc)
    if names & _NON_RETRYABLE_NAMES:
        return False
    if "ActionFailed" in names:
        info = getattr(exc, "info", None)
        if isinstance(info, dict):
            retcode = info.get("retcode")
            if retcode is None:
                retcode = info.get("code")
            if str(retcode) in _NON_RETRYABLE_RETCODES:
                return False
        return True
    return bool(names & _RETRYABLE_SEND_EXCEPTIONS)


def wrap_send_error(exc: BaseException) -> SendError:
    """把协议端异常包装为插件可见的 SendError。"""
    return SendError(retryable=_is_retryable(exc), cause=exc)