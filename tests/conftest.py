from __future__ import annotations

import nonebot

# 测试进程需要一个最小化的 NoneBot 实例，供 on_command/on_message 注册 matcher 使用。
nonebot.init(driver="~none", command_start={"#"}, superusers=set())
