# foxMeido

基于 [NoneBot2](https://nonebot.dev/) 的 QQ 机器人，主要功能是查询 Steam 相关数据。

## 快速开始

### 安装依赖

```bash
pip install -r requirements.txt
playwright install chromium
```

### 配置

```bash
cp .env.example .env
```

编辑 `.env`，配置 NapCat 连接信息。详见下方 [配置](#配置)。

### 运行

```bash
nb run
```

## 配置

所有配置通过 `.env` 文件设置（已 gitignore）。参考 `.env.example`。

### 必需（NapCat / OneBot V11）

通过 WebSocket 连接 [NapCat](https://github.com/NapNeko/NapCatQQ)（或其他 OneBot V11 实现），无需 QQ 开放平台凭证。

| 变量 | 说明 |
|------|------|
| `DRIVER` | NoneBot 驱动，必须包含 `~websockets` 以支持 ws 连接 |
| `ONEBOT_WS_URLS` | NapCat WebSocket 地址，格式 `["ws://ip:port"]` |
| `ONEBOT_API_ROOTS` | NapCat HTTP API 地址，格式 `{"bot_qq": "http://ip:port/"}` |
| `HOST` | 监听地址，默认 `127.0.0.1` |
| `PORT` | 监听端口 |
| `COMMAND_START` | 指令前缀，`.env.example` 默认 `["#"]`（需用 `#price ...`）；设为 `[""]` 可关闭前缀（直接发 `price ...`） |
| `NICKNAME` | 机器人昵称，JSON 数组（如 `["小狐","foxmeido"]`），用于 AI 对话的昵称唤醒 |

`.env` 示例：

```env
DRIVER=~httpx+~websockets
ONEBOT_API_ROOTS={"2326291391": "http://127.0.0.1:26657/"}
ONEBOT_WS_URLS=["ws://192.168.10.14:26657"]
HOST=127.0.0.1
PORT=26657
COMMAND_START=["#"]
# 不想用指令前缀时改为 COMMAND_START=[""]（直接发 id 3251240）
```

### 多协议（OneBot V11 / Milky）

插件通过 `plugins/protocol/` 使用协议无关接口：消息构建/发送、用户/群/昵称/消息引用、表情回应、主动推送。新增协议时只需要在 `plugins/protocol/` 增加能力实现，业务插件不用改 import。

当前支持：

| 协议 | 适配器 | 协议端示例 |
|------|--------|-----------|
| OneBot V11 | `nonebot-adapter-onebot` | NapCat、LLBot |
| Milky | `nonebot-adapter-milky` | LLBot、Lagrange.Milky、Yogurt |

> **重要：** 同一个 QQ 号不能在同一 NoneBot 进程里同时连接 OneBot V11 和 Milky。NoneBot 会因 `self_id` 重复抛 `RuntimeError`。用 `PROTOCOL_PRIMARY` 选择当前启用的协议端；主动消息（定时推送 / git pull 通知）也会按它选择 Bot。

迁移期建议用 LLBot 同时开 OB11 + Milky 端点，但 NoneBot 一次只连一个；先用独立测试账号/群验证 Milky 的收发、图片、表情和定时推送，再把 `PROTOCOL_PRIMARY` 切到 `milky`。

```env
# 当前启用的协议端：onebot_v11 | milky
PROTOCOL_PRIMARY=onebot_v11
# 可选，进一步限定 Bot 的 self_id
# PROTOCOL_SELF_ID=

# Milky 协议端 HTTP + WebSocket 地址（与 OneBot 二选一同时连接）
MILKY_CLIENTS='
[
  {
    "host": "127.0.0.1",
    "port": 3010,
    "access_token": "",
    "secure": false
  }
]'
```

Milky 适配器要求 **Python >= 3.10**、**NoneBot >= 2.4.2**；本项目已按此版本声明依赖。

### 数据库（可选）

登记游戏领取记录的后端数据库，两种后端可选：**SQLite**（默认）或 **NocoDB**。

> 不用数据库功能？可删除 `plugins/db/` 目录，但需**同时**删除依赖它的命令插件（bind / get / remain / report / unfinished / unreported / queryWishlist / probe / calendar / wish；pending 需关闭其中的数据库同步）。Steam 查询、`price` 比价、截图、代理等功能不需要数据库——配置读取已解耦到 `plugins/config.py`，删除后不受影响。

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `DB_BACKEND` | 智能默认 | 后端选择：`sqlite`（默认）或 `noco`。不设置时若检测到 `NOCO_TOKEN` 已配置则默认 `noco`，否则 `sqlite` |
| `SQLITE_PATH` | `data/db/foxmeido.db` | SQLite 数据库文件路径（仅 `sqlite` 后端使用，首次使用自动建表） |

**NocoDB 后端**（`DB_BACKEND=noco` 时需自行部署 [nocodb/nocodb](https://github.com/nocodb/nocodb)）：

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `NOCO_URL` | `https://127.0.0.1:52533/api/v2/tables` | NocoDB API 地址 |
| `NOCO_TOKEN` | — | API Token（必填） |
| `NOCO_ACCOUNT_TABLE` | — | account 表格 ID |
| `NOCO_RECORD_TABLE` | — | record 表格 ID |
| `NOCO_REMAIN_TABLE` | — | remain 表格 ID |
| `NOCO_CHECK_REMAIN` | `true` | `get` 指令是否检查 remain 表剩余副本数；`false` 时跳过检查直接登记 |
| `NOCO_WISHLIST_TABLE` | — | wishlist 表格 ID |
| `NOCO_VERIFY_SSL` | `false` | 是否验证 SSL（国内自建通常用自签名证书，默认关闭） |

**后端迁移**：两个后端可随时切换，数据迁移用 `scripts/migrate_db.py`：

```bash
# NocoDB → SQLite（换 sqlite 后端前执行）
python scripts/migrate_db.py --from noco --to sqlite

# SQLite → NocoDB（回迁）
python scripts/migrate_db.py --from sqlite --to noco
```

**数据库抽象层（插件开发用）**：`sqlite` / `noco` 各自实现为独立后端指令，统一继承 `DatabaseBackend` 抽象基类。命令插件通过 `get_backend()` 获取当前配置（`DB_BACKEND`）对应的后端实例，只依赖抽象接口，不感知具体后端。配置读取统一在 `plugins/config.py`（全局配置中心，与可选的 db 文件夹解耦）：

```python
from plugins.db import get_backend
from plugins import config as cfg  # 全局配置中心（DB_BACKEND / SQLITE_PATH 等）

backend = get_backend()  # DB_BACKEND=sqlite → SqliteBackend，DB_BACKEND=noco → NocoBackend

# where: [(field, op, value), ...]，op ∈ {eq, gt, ne}，value=None 表示 NULL 判断
rec = backend.get_record("account", [("account", "eq", "123456")])
rows = backend.get_records("remain", [("canBeClaimed", "gt", 0)], sort="created_at")
rec = backend.create_record("wishlist", {...})
rec = backend.update_record("records", 42, {"report": 1})
```

逻辑表名：`account` / `records` / `remain` / `wishlist`。
返回约定：查询为空返回 `""`，失败返回 `{"error": ...}`，列表返回 `{"list": [...], "pageInfo": {"totalRows": n}}`。
表结构参考 `plugins/db/createTables.sql`（sqlite 自动建表同源）。

### 代理（可选）

国内访问 Steam 需要代理转发。只设 `HTTP_PROXY` 即可，`HTTPS_PROXY` 自动同步。

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `HTTP_PROXY` | — | 代理地址，如 `http://127.0.0.1:7890`。不设则不走代理 |
| `HTTPS_PROXY` | — | 跟随 `HTTP_PROXY`，通常无需单独设置 |

### Steam（可选）

| 变量 | 说明 |
|------|------|
| `STEAM_COOKIE` | Steam **商店页面** Cookie，`wish` 功能和热门标签提取需要。从浏览器访问 store.steampowered.com → F12 → 复制请求头 `Cookie:` 整行。格式：`sessionid=xxx; steamLogin=xxx; ...` |
| `STEAM_CC` | 目标国家/地区码，控制 Steam API 返回的货币和区域定价。如 `cn` → 人民币、`us` → 美元、`jp` → 日元。留空则按出口 IP 自动决定 |
| `PRICE_REGIONS` | `price` 命令查询的区域列表，逗号/空格分隔可多个。如 `cn,us,jp`。留空则用默认集合：`cn,us,jp,kr,hk,tw,sg,gb,de,fr,br,au,ca` |
| `CURATOR_ID` | Steam 鉴赏家 ID（unreported 功能需要） |

**price 多区域比价：**

```text
price 1091500
比价 https://store.steampowered.com/app/1091500/Cyberpunk_2077/
```

输出按折合人民币升序排列，自动标出最低价区：

```text
Cyberpunk 2077（AppID 1091500）各区现价，按折合人民币升序
US 美国  $19.99 ≈¥141.63 （-50%，原价 $39.99）
JP 日本  ¥3,280 ≈¥160.90
CN 中国  ¥ 298.00
无价格（锁区/未上架/网络异常）：RU 俄罗斯
最低：US 美国 ¥141.63
```

说明：外币统一用实时汇率（open.er-api.com，基准人民币）折算便于比较；结果在内存缓存 15 分钟；区域码不区分大小写，重复自动去重。

### Playwright（可选）

Playwright 用于 Steam 页面截图（`steamGoods`、`pub` 等命令）。

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `PLAYWRIGHT_ENABLED` | `true` | 全局 Playwright 开关。设为 `false` 时**完全不启动任何 Playwright 浏览器**：`steamGoods` 等游戏详情截图改用 Steam Store API 封面回落，`pub` 发行商截图改用 requests 抓取封面，`calendar` 改用 requests 抓取日历文本，`finder` 改用 requests 抓取页面图片；`pending` 鉴赏家监控改用 requests（优先由 `CURATOR_COOKIE_FILE` 转换出 Cookie 头，其次续期旁路文件，最后才用 `CURATOR_COOKIE`） |
| `PLAYWRIGHT_HEADLESS` | `true` | 无头模式。设为 `false` 可在调试时看到浏览器窗口 |
| `PLAYWRIGHT_COOKIE_FILE` | — | Playwright 格式的 Cookie 文件路径（JSON），用于登录态截图。参考 `data/cookies/steam_playwright.json.example` |

**获取 Playwright Cookie：**

```bash
python scripts/get_steam_cookies.py
```

弹出浏览器 → 手动登录 Steam → 回车 → cookie 自动写入 `data/cookies/steam_playwright.json`。然后在 `.env` 中添加：

```env
PLAYWRIGHT_COOKIE_FILE=data/cookies/steam_playwright.json
```

> Playwright 的 cookie 格式与 `STEAM_COOKIE`（requests 用）不通用，需要单独的文件。`STEAM_COOKIE` 用于 wish 命令，`PLAYWRIGHT_COOKIE_FILE` 用于截图功能。

**截图失败调试：**

截图遇到超时或页面加载失败时，系统会自动将当前页面可见内容保存为 PNG 快照，存放到 `log/failed_screenshot_*.png`。文件名包含失败来源和时间戳，可用于排查页面结构变化或网络问题。

### 鉴赏家副本监控（可选）

监控 Steam 鉴赏家后台的待处理游戏副本邀请，有新副本到达时通过 QQ 群消息（和/或 ntfy）推送通知。

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `CURATOR_COOKIE_FILE` | — | **（推荐）** Playwright 格式的 Cookie 文件路径（JSON），通过 `python scripts/get_curator_cookies.py` 获取。bot 运行时通过 Playwright 加载，session 维持更久 |
| `CURATOR_COOKIE` | — | **（旧方式/降级）** 静态 Cookie 字符串，从浏览器复制。仅在未设置 `CURATOR_COOKIE_FILE` 时使用 |
| `CURATOR_ENABLED` | `false` | 是否启用每日定时检查 |
| `CURATOR_NAME` | 自动探测 | 鉴赏家显示名称。不设则自动从 Steam 页面抓取 |
| `CURATOR_NOTIFY_GROUP` | — | 每日定时推送的目标群号 |
| `CURATOR_NOTIFY_USER` | — | 每日定时推送的目标 QQ 号（可选，与 GROUP 可同时设置） |
| `CURATOR_CHECK_TIME` | `09:00` | 每日定时检查时间，多个用逗号分隔，如 `09:00,15:00,21:00` |
| `CURATOR_SYNC_REMAIN` | `false` | 把新到游戏同步进 remain 台账（跟随 `DB_BACKEND` 后端；NocoDB 需配置 `NOCO_REMAIN_TABLE`） |
| `CURATOR_NTFY_TOPIC` | — | ntfy topic，设了则额外推送到手机 |
| `CURATOR_COOKIE_REFRESH` | `true` | 是否用长期刷新令牌 `steamRefresh_steam` 自动续期鉴赏家会话 |
| `CURATOR_COOKIE_REFRESH_BEFORE_HOURS` | `12` | 访问令牌剩余不足该小时数时提前续期 |

**推荐设置方式：**

```bash
# 1. 运行获取脚本（弹出浏览器 → 登录 Steam → 导航到鉴赏家后台 → 回车）
python scripts/get_curator_cookies.py

# 2. 在 .env 中添加：
CURATOR_COOKIE_FILE=data/cookies/curator_playwright.json
CURATOR_ID=你的鉴赏家ID
```

> **Playwright 禁用时**：当 `PLAYWRIGHT_ENABLED=false` 时，pending 监控仍可正常工作 —— 改用 requests 抓取，Cookie 按 `CURATOR_COOKIE_FILE` → 续期旁路文件 `data/db/curator_cookie_header.txt` → `CURATOR_COOKIE` 的优先级解析。`CURATOR_COOKIE_FILE`（Playwright JSON 或 Cookie 头文本）会自动转换出 `Cookie` 请求头（支持 Steam 域名：`steampowered.com` / `steamcommunity.com`）。若 Cookie 含 `steamRefresh_steam`，还会自动续期（见下方工作流）。因此只配置 `CURATOR_COOKIE_FILE` 也能在禁用 Playwright 时长期运行（无需启动浏览器）。另外，即使 `PLAYWRIGHT_ENABLED=true`，只要浏览器启动或抓取失败（如未执行 `playwright install chromium`），pending 也会自动回落到 requests。

**服务器无法运行 Playwright（性能不足）：自动续期工作流**

Steam 登录后会保留一个长期刷新令牌 `steamRefresh_steam`（login 域）。只要它在
Cookie 里，**禁用 Playwright 的服务器也能用纯 requests 自动续期**，无需再次人工登录：

1. **一次性登录**：在任意能运行 Playwright 的机器上执行
   `python scripts/get_curator_cookies.py` 完成一次登录。脚本会在保存前轮询约 10 秒，
   确保捕获到 `steamRefresh_steam`（Steam 会稍晚下发）。缺该令牌时脚本会告警。
2. **部署 Cookie**：把生成的 `curator_playwright.json`（**推荐**）配置到服务器
   `CURATOR_COOKIE_FILE`；也可用 `export_cookie_header.py` 导出为 Cookie 头文本文件，
   或直接配置 `CURATOR_COOKIE`。
3. **自动续期**：服务器上的 `pending` 在访问令牌临近过期（默认剩余 < 12 小时）或
   被判定为登录页时，会用 `steamRefresh_steam` 调用 Steam `finalizelogin` → `settoken`
   换取新的 `steamLoginSecure` / `sessionid`，并把结果写回：
   - `CURATOR_COOKIE_FILE` 为 JSON 数组时，只更新相关项（保留其余 cookie 与数组格式）；
   - 为 Cookie 头文本时，整体写回；
   - 只配置了 `CURATOR_COOKIE` 时，写入旁路文件 `data/db/curator_cookie_header.txt`
     （下次优先使用）。

本地手动续期 / 导出（无需 Playwright）：

```bash
# 用 steamRefresh_steam 自动续期，按原格式写回文件并输出 Cookie 头
python scripts/export_cookie_header.py --refresh

# 同时写回本机 .env 的 CURATOR_COOKIE
python scripts/export_cookie_header.py --refresh --write-env
```

若只想临时用浏览器刷新（旧行为）：`python scripts/export_cookie_header.py --browser-refresh`。

> 若 Cookie 中**没有** `steamRefresh_steam`，则无法自动续期，行为与以前一致：过期后
> `pending` 会提示重新运行 `python scripts/get_curator_cookies.py`。请在过期前重跑，
> 或换用能捕获刷新令牌的方式重新登录。刷新令牌也可能随 Steam 轮换，续期成功后会把
> 新值一并持久化。

**命令：**

| 命令 | 说明 |
|------|------|
| `pending` | 手动触发一次检查，结果发送到当前群。有今日新到游戏时额外输出 `📋 今日新到游戏` 列表 |
| `pending <appid/商店链接>` | 查询已入库的待处理游戏详情（含“来自创作者”留言）；只读，不联网、不写库 |
| `pending <关键字>` | 在游戏名称和“来自创作者”留言中搜索已入库记录；多条命中时提示用 `pending <appid>` 查看全文 |
| `pending init` | 建立历史基线：抓取当前所有待处理游戏并标记为历史入库（不推送、不计入「今日新到」），用于首次接入监控时防止积压库存刷屏 |
| `pending init force` | 数据库已有记录时强制重建基线（不给 `force` 会被拦截，避免把真正的新到游戏误设为历史） |
| `pending test` | 发送测试推送（QQ 消息 + ntfy 如有配置） |

> **自动首跑**：若数据库从未初始化过（SQLite `meta` 表无 `initialized` 标记），普通 `pending` 与定时检查也会自动走上述「静默基线」路径，不会刷屏；已有历史数据的旧库视为已初始化，不受影响。基线初始化时是否把库存同步进 remain 台账，沿用现有 `CURATOR_SYNC_REMAIN` 开关。

> **创作者留言**：保存在 SQLite `seen_games.creator_message`；随后续检查自动补全，空内容不会覆盖已有留言。
>
> `pending <appid/商店链接>` / `pending <关键字>` 为只读查询，不联网、不写库；多个 appid/链接可用空格分隔。

**消息格式：**

```
📦 鉴赏家名 新增待处理副本：        ← 本次新增的游戏
  🆕 游戏A（123456）（1 个副本）

📋 鉴赏家名 今日新到游戏：           ← 今天所有新到游戏（含本次新增）
  📅 游戏A（123456）（1 个副本）
  📅 游戏B（789012）（2 个副本）

💡 共 5 款游戏待处理
```

**日志输出：**

每次检查在后台输出一条日志，三种情况：

```
鉴赏家检查完成: 待处理 5, 游戏 7 款, 新增 2, 累计 7
最新: 霍格沃茨之遗             ← 有新增时
```

```
鉴赏家检查完成: 待处理 3, 游戏 3 款, 新增 0, 累计 7
无新增                          ← 有游戏但无变化
```

```
鉴赏家检查完成: 待处理 0, 游戏 0 款, 新增 0, 累计 7
探测结果为空                     ← Cookie 过期或页面抓取失败
```

**数据库修复：**

如果因版本升级导致 `📋 今日新到` 显示了所有历史游戏（而非仅当天），执行：

```bash
python scripts/fix_curator_db.py
```

这会重置 `first_seen_at` 错误记录，仅保留真正当天入库的游戏。

> 注：`pending init force` 可在 bot 内完成同类重置，无需停服执行脚本。

`累计` 为 SQLite 中累积的唯一游戏总数（不会回缩）。

**Cookie 过期提示：**
- 使用 `CURATOR_COOKIE_FILE`（Playwright 方式）时，如果 cookie 过期，系统会自动检测登录页面，提示 `❌ CURATOR_COOKIE_FILE 已过期，请重新运行 python scripts/get_curator_cookies.py`
- 使用 `CURATOR_COOKIE`（旧方式）时，同样会检测登录页并给出提示，建议迁移到 Playwright 方式
- 若 Cookie 含 `steamRefresh_steam`，过期前会自动续期；只有续期令牌本身失效（被撤销 / 换账号）时才会提示重新登录

### 消息表情回复（可选）

收到消息后立即添加 QQ 表情回应（如 ✅），类似 frontier 的 `send_group_message_reaction` 模式。OneBot V11（NapCat 的 `set_msg_emoji_like` 扩展）和 Milky（`send_group_message_reaction`）均支持，不支持时自动忽略。命令插件和 AI 对话均接入该机制；AI 对话处理结束（含失败）时，若启用自动撤回会移除表情。

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `MESSAGE_REACTION_ENABLED` | `false` | 是否启用表情回复 |
| `MESSAGE_REACTION_FACE_ID` | `32` | QQ 表情 ID，详见常见 ID 表 |
| `MESSAGE_REACTION_AUTO_REMOVE` | `false` | 处理结束后是否自动撤回表情 |

**常见 QQ 表情 ID：**

| ID | 视觉 | 推荐场景 |
|----|------|---------|
| `32` | ✅ 对勾 | 安全通过 |
| `26` | ❌ 叉 | 拒绝/不通过 |
| `212` | 🤔 思考 | 处理中 |
| `351` | 👍 强 | 赞同/完成 |
| `324` | 👌 好的 | 收到/等待 |
| `319` | 🎉 庆祝 | 任务完成 |
| `0` | 😲 惊讶 | — |
| `14` | 🙂 微笑 | — |
| `13` | 😁 呲牙 | — |
| `67` | ❤️ 爱心 | — |
| `107` | ⭕ OK | — |
| `105` | 👍 爱你 | — |
| `101` | 🙏 抱拳 | — |
| `74` | 💩 便便 | — |

### 崩溃推送 ntfy（可选）

`log_crash()` 调用时会额外推送 ntfy 通知。可自建 ntfy 服务器。

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `CRASH_NTFY_SERVER` | `https://ntfy.sh` | ntfy 服务器地址 |
| `CRASH_NTFY_TOPIC` | — | ntfy topic，不设则不推送 |

### 自动拉取仓库更新（可选）

定时或手动执行 `git pull`，检测到新提交后自动重启机器人以加载新代码。

> **更新流程：** 检测到更新后，机器人先把更新状态写入项目根目录的 `.lock` 标记文件，再发送「🔄 更新成功」提示。提示为尽力送达（best-effort）：若 `nb run` 的自动重载恰好在拉取瞬间关闭了连接导致提示发送失败，不会报错——重启完成后会依据 `.lock` 自动补发「✅ 更新完成 + 本次提交列表」，保证用户一定能收到结果（群聊触发回发到该群，私聊触发回发到该用户私聊）。默认**不主动退出进程** —— `nb run` 自带自动重载（reload），检测到代码文件变化后会优雅重启并加载新代码。
>
> 若以 `--no-reload` 运行或部署在生产环境（进程管理器托管），请设置 `GIT_AUTO_PULL_FORCE_EXIT=true`：拉取成功后会主动退出进程，由 `GIT_AUTO_PULL_RESTART_CMD` / 进程管理器 / 启动脚本接管拉起。
>
> **权限：** `update` / `pull` / `reload` 命令仅允许 `UPDATE_ALLOW_USERS`（QQ 号）或 `UPDATE_ALLOW_GROUPS`（群号，群内任意成员）白名单中的用户触发，NoneBot `SUPERUSERS` 不再自动放行；两项均留空时任何人均不可触发。`update` 默认会强制对齐远端并丢弃本地改动，配置群白名单前请评估风险。
>
> **手动重启：** `reload` 命令不拉取代码，仅重启机器人以重新加载插件/配置：配置了 `GIT_AUTO_PULL_RESTART_CMD` 时先执行该命令再退出；`GIT_AUTO_PULL_FORCE_EXIT=true` 时按主动退出逻辑重启；默认则通过触发 NoneBot 文件监听自动重载（不修改文件内容）。重启前同样会写入 `.lock` 标记，重启完成后向触发会话补发「✅ 重启完成！用时 N 秒」提示（与 `update` 同一套恢复机制，只是不附带提交列表）。

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `GIT_AUTO_PULL_ENABLED` | `false` | 是否启用自动检查 |
| `GIT_AUTO_PULL_INTERVAL` | `30` | 间隔模式：每 N 分钟检查一次 |
| `GIT_AUTO_PULL_TIME` | `06:00` | 定时模式：每天检查时间 |
| `GIT_AUTO_PULL_SCHEDULE_TYPE` | `both` | 调度类型：`cron` / `interval` / `both` |
| `GIT_AUTO_PULL_NOTIFY_GROUP` | — | 拉取结果通知的目标群号（可选） |
| `GIT_AUTO_PULL_REMOTE` | `origin` | 远程仓库名或 URL（如 `origin` 或 `https://github.com/user/repo.git`） |
| `GIT_AUTO_PULL_GIT_PATH` | `git` | git 可执行文件路径（绝对路径或仅文件名） |
| `GIT_AUTO_PULL_RESTART_CMD` | — | 自定义重启命令（在 `FORCE_EXIT=true` 或 `reload` 命令时生效；如 `systemctl restart foxmeido`） |
| `GIT_AUTO_PULL_FORCE_EXIT` | `false` | 是否主动退出进程。默认 `false`：交给 NoneBot 自动重载；`true`：主动退出，由 `RESTART_CMD` / 进程管理器接管 |
| `GIT_AUTO_PULL_BRANCH` | — | 目标分支（留空自动检测当前分支） |
| `UPDATE_ALLOW_GROUPS` | — | 允许触发 `update` / `reload` 的群号，逗号/空格分隔（群内任意成员；留空不解锁） |
| `UPDATE_ALLOW_USERS` | — | 允许触发 `update` / `reload` 的 QQ 号，逗号/空格分隔（留空不解锁） |

### AI 对话（可选，默认关闭）

当群友 `@机器人`、用机器人昵称开头，或开启回复唤醒后引用回复机器人消息，且**没有被任何插件响应**时，自动进入 AI 对话流程。命令插件优先级为 1~20 且 `block=True`，本功能以最低优先级（99）兜底，只在无人响应时触发。

- 仅群聊生效；私聊不会触发
- 唤醒方式由三个独立开关控制，**默认都关闭**，至少启用一个才会触发：
  - `CHAT_WAKE_AT_ENABLED=true`：消息 `@机器人`
  - `CHAT_WAKE_NAME_ENABLED=true`：消息以 `NICKNAME` 中配置的昵称开头（如 `小狐 这个游戏多少钱`）
  - `CHAT_WAKE_REPLY_ENABLED=true`：引用回复机器人自己发送的消息（仍需有文本内容）
- 默认仅回复机器人消息（不 `@`、不带昵称）不会触发；开启 `CHAT_WAKE_REPLY_ENABLED` 后才支持
- 引用唤醒会区分机器人消息来源：引用插件回复（Steam 卡片、命令结果等）时不把随引用自动附带的 `@` 当作唤醒，仅显式昵称等意图仍可唤醒；引用 AI 回复时按 `CHAT_WAKE_REPLY_ENABLED` 生效。`CHAT_WAKE_REPLY_TARGETS=all` 可恢复旧行为；进程重启后来源未知时按 `CHAT_REPLY_WAKE_UNKNOWN` 处理（默认 `legacy` 旧行为，`ignore` 则不唤醒）
- 按群维护多轮上下文，独立存储于 `data/db/chat.db`（不依赖业务数据库）
- 同一群并发请求串行处理，调用失败时回复统一错误提示
- **默认关闭**，需在 `.env` 中设置 `CHAT_ENABLED=true` 并配置 API
- 若同时启用 AI 生图（`PAINT_ENABLED=true` 且配置完整），对话模型可通过 `generate_image` 工具在回复中直接发图（需要模型支持 function calling）
- 默认向模型提供 Steam 只读工具：`steam_search_games`（搜索游戏）、`steam_game_detail`（游戏详情）、`steam_region_price`（多区域价格）；可用 `CHAT_STEAM_TOOLS_ENABLED=false` 关闭
- 同时开启消息归档（`MESSAGE_ARCHIVE_ENABLED=true`）时，向模型提供当前会话的归档只读工具：`chat_read_messages`（按日期读取，默认今天，可按昵称/QQ 过滤）、`chat_search_messages`（关键词搜索）、`chat_get_message`（按 `message_id` 查发送者、内容与图片数量）、`chat_get_message_image`（读取某条历史消息中的图片并作为多模态输入交给模型查看）；可用 `CHAT_ARCHIVE_TOOLS_ENABLED=false` 关闭。工具只能访问当前群聊/私聊，不能跨会话查询。归档会保存消息的原始消息段（图片消息记录为 `[图片]` 并保留图片段），便于之后按消息 ID 找回图片
- 支持本地网页抓取与联网搜索（按意图按需暴露，闲聊轮不携带 web 工具 schema）：`web_fetch` 可读取公网 `http(s)` 页面正文，或读取 GitHub 仓库（`https://github.com/owner/repo`、`github:owner/repo`、`owner/repo`），带 SSRF 校验、重定向逐跳校验、大小/字符截断；`web_search` 按 `SEARCH_PROVIDERS` 配置的 provider 链（`tavily` / `bocha` / `searxng` / `duckduckgo`）顺序搜索并自动降级，带失败熔断与短时缓存。`web_fetch` 不依赖搜索 API；`web_search` 未配置 provider 时不注册。详见下方「Web 工具（AI 对话联网）」
- 回复消息时会自动附带被引用消息的文本摘要；设置 `CHAT_VISION_ENABLED=true` 后，当前消息及引用消息中的公网图片会经安全校验后作为多模态输入发送给模型（需模型支持图片输入）。引用回复历史图片消息时，会从适配器 Reply、归档原始消息段或平台 `get_msg`/`get_message` 回源取图，链接失效时通过 `get_image` / `get_resource_temp_url` 刷新；未引用但文本像是在追问近期图片（如“看看刚才那张图”“这张图是什么”“小喵，描述一下我刚刚发的图”“翻译一下图上的文字”“评价一下刚才那张照片”）时，会在开启消息归档的前提下找回同一发送者 5 分钟内最近一条带图片的消息；也可通过 `chat_get_message_image` 按消息 ID 查看任意归档历史图片
- 支持读取用户发送的文件：开启 `CHAT_FILE_ENABLED=true`（默认开启）后，当前消息或引用消息中的 `file` 段会通过消息直链或平台接口（Milky `get_group_file_download_url` / `get_private_file_download_url`，OneBot `get_file` / `get_group_file_url` / `get_private_file_url`）下载并在内存中提取文本，支持常见文本/代码文件、DOCX，安装 `pypdf` 后可读取 PDF；单条消息最多读取 `CHAT_FILE_MAX_FILES` 个文件、单文件不超过 `CHAT_FILE_MAX_BYTES`，注入模型的总字符数不超过 `CHAT_FILE_MAX_CHARS`（默认 12000，超出截断）。文件正文只进入当轮模型输入，对话历史仅记录 `[附带 N 个文件: ...]` 摘要；纯文件消息配合 `@机器人` 也可唤醒对话。若文件先单独发出、随后再 `@机器人` 追问“看看刚才的文件”（开启 `MESSAGE_ARCHIVE_ENABLED=true` 时），会像近期图片追问一样，从归档找回同一发送者 5 分钟内最近一条带文件的消息。二进制文件或不支持的格式会告知模型无法读取，不会下载到磁盘保存
- 支持让 AI 生成文件并发送到 QQ：开启 `CHAT_FILE_SEND_ENABLED=true`（默认开启）后，对话模型可使用 `chat_send_file` 工具创建 `.py` / `.txt` / `.md` / `.json` 等文本文件，由协议层通过 OneBot `upload_group_file` / `upload_private_file`（优先 `base64://` 直传，兼容 NapCat 运行在 Docker/其他主机；实现不支持时回退本地临时文件并在发送后清理）或 Milky `upload_group_file` / `upload_private_file` 上传。例如“写个 Python 脚本并把文件发我”。只能发送文本类扩展名，单个文件不超过 `CHAT_FILE_SEND_MAX_BYTES`（默认 256 KiB）
- 入站的 Milky `markdown` 消息段会被提取文本，用于引用摘要、对话与消息归档；设置 `CHAT_MARKDOWN_ENABLED=true` 后，AI 的纯文本回复会尝试以 Milky 原生 Markdown 发送，其他协议或发送失败时自动降级为纯文本（含图片回复保持文本+图片）
- 设置 `CHAT_MARKDOWN_IMAGE_ENABLED=true` 后，仅当 AI 回复超过 `CHAT_MARKDOWN_IMAGE_MIN_CHARS`（默认 800 字符）的长文，或包含表格、围栏代码块时，才用 Playwright 在本地渲染为 PNG 图片发送，兼容不渲染原生 Markdown 的 OneBot V11 / NapCat；普通文本、短 Markdown（粗体/标题/列表等）仍直接按文本发送。**含链接（Markdown 链接或 http(s)/www URL）的回复不转图，保留原文文本以保证可点击**；原始 HTML 会被转义；渲染失败或 `PLAYWRIGHT_ENABLED=false` 时回退到 `CHAT_MARKDOWN_ENABLED` 的原生 Markdown / 纯文本路径；含 AI 生图结果的回复仍按文本+图片发送
- 用户消息中若包含公网 `http(s)` 图片直链，默认会自动安全下载并随 AI 回复一起发送（`CHAT_IMAGE_LINK_ENABLED=true`）；仅接受明确的 `image/jpeg|jpg|png|gif|webp` 响应，拒绝内网/私有地址、非图片类型和超限文件；重定向会逐跳重新做安全校验（最多 4 跳）；最多 `CHAT_IMAGE_LINK_MAX_IMAGES` 张，单张不超过 `CHAT_IMAGE_LINK_MAX_BYTES`。开启图片理解时，下载成功的图片链接也会一并作为多模态输入提供给模型。模型下载图片时也支持安全重定向与按文件头识别图片类型，兼容 QQ 图片 CDN 返回 `application/octet-stream` 的情况
- 支持按能力拆分服务商/模型：默认仍使用 `CHAT_*`；可分别配置 `CHAT_VISION_*`（图片理解）和 `CHAT_TOOL_*`（带 Steam/生图工具的对话）。图片与工具同时存在时优先选择同时支持两者的 profile；都不支持时保留图片并关闭工具。覆盖不同 origin 的 `API_BASE` 且未填对应 `API_KEY` 时不会继承 `CHAT_API_KEY`
- 支持从文件加载人设：设置 `CHAT_SYSTEM_PROMPT_FILE=data/personas/fox.md`（相对项目根目录，也支持绝对路径），文件内容作为系统提示词并优先于 `CHAT_SYSTEM_PROMPT`；每轮请求重新读取，修改文件后下一条消息生效。文件读取失败或内容为空时回退到 `CHAT_SYSTEM_PROMPT`，再回退内置提示词

**配置（`.env`）：**

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `CHAT_ENABLED` | `false` | 是否启用 AI 对话 |
| `CHAT_WAKE_AT_ENABLED` | `false` | 群聊 `@机器人` 唤醒 |
| `CHAT_WAKE_NAME_ENABLED` | `false` | 群聊以 `NICKNAME` 中的昵称开头唤醒 |
| `CHAT_WAKE_REPLY_ENABLED` | `false` | 群聊引用回复机器人消息时唤醒（仍需有文本内容） |
| `CHAT_WAKE_REPLY_TARGETS` | `ai` | 引用唤醒目标：`ai` 仅 AI 回复（插件回复不唤醒）/ `all` 全部机器人消息（旧行为） |
| `CHAT_REPLY_WAKE_UNKNOWN` | `legacy` | 引用来源未知（如重启后）：`legacy` 按旧行为触发 / `ignore` 不唤醒 |
| `CHAT_API_BASE` | `https://api.openai.com/v1` | OpenAI-compatible API 地址 |
| `CHAT_API_KEY` | — | API Key（启用时必填） |
| `CHAT_MODEL` | `gpt-4o-mini` | 模型名 |
| `CHAT_SYSTEM_PROMPT_FILE` | — | 从 UTF-8 文件加载人设/系统提示词（相对项目根目录；优先于 `CHAT_SYSTEM_PROMPT`，读取失败或为空时回退） |
| `CHAT_SYSTEM_PROMPT` | 内置提示词 | 内联系统提示词（未配置文件或文件不可用时使用） |
| `CHAT_MAX_HISTORY` | `12` | 携带的历史消息条数 |
| `CHAT_TIMEOUT` | `60` | 单次请求超时秒数 |
| `CHAT_MAX_RETRIES` | `2` | 瞬时失败（5xx/429/连接错误）自动重试次数，`0` 不重试 |
| `CHAT_MAX_OUTPUT` | `2000` | 回复最大字符数（`<=0` 不截断） |
| `CHAT_MAX_TOKENS` | `1024` | 单次回复最大 token 数 |
| `CHAT_MAX_INPUT` | `2000` | 单条问题最大字符数 |
| `CHAT_USER_COOLDOWN_SECONDS` | `5` | 同一用户两次对话最小间隔秒数（`0` 不限制） |
| `CHAT_MAX_CONCURRENT` | `8` | 全局最大并发对话数 |
| `CHAT_MAX_TOOL_ROUNDS` | `2` | 工具调用轮次上限 |
| `CHAT_MAX_TOOL_CALLS` | `4` | 单轮最多执行的工具调用数 |
| `CHAT_TOOL_TIMEOUT_SECONDS` | `30` | 单个工具调用超时秒数 |
| `CHAT_STEAM_TOOLS_ENABLED` | `true` | 是否向模型提供 Steam 只读工具 |
| `CHAT_ARCHIVE_TOOLS_ENABLED` | `true` | 是否向模型提供消息归档只读工具（需开启 `MESSAGE_ARCHIVE_ENABLED`） |
| `CHAT_WEB_TOOLS_ENABLED` | `true` | 是否按意图向模型提供 web 工具（`web_fetch` / `web_search`） |
| `CHAT_WEB_FETCH_ENABLED` | `true` | 是否提供本地 `web_fetch` 网页抓取工具 |
| `CHAT_WEB_SEARCH_ENABLED` | `true` | 是否提供 `web_search` 工具（需配置 `SEARCH_PROVIDERS`） |
| `CHAT_MARKDOWN_ENABLED` | `false` | AI 纯文本回复尝试使用原生 Markdown（Milky 生效；其他协议/失败时降级纯文本） |
| `CHAT_MARKDOWN_IMAGE_ENABLED` | `false` | 仅长文/表格/代码块的 AI 回复用 Playwright 渲染为图片发送（含链接回复保留原文；失败回退原生 Markdown / 纯文本） |
| `CHAT_MARKDOWN_IMAGE_MIN_CHARS` | `800` | 长文转图片的最小字符数（超过该值才转图） |
| `CHAT_IMAGE_LINK_ENABLED` | `true` | 自动识别消息中的公网图片链接并下载发送 |
| `CHAT_IMAGE_LINK_MAX_IMAGES` | `2` | 单条消息最多自动发送的图片链接数（1-4） |
| `CHAT_IMAGE_LINK_MAX_BYTES` | `5242880` | 图片链接单张最大字节数（默认 5 MiB） |
| `CHAT_IMAGE_LINK_TIMEOUT_SECONDS` | `15` | 图片链接下载超时秒数 |
| `CHAT_VISION_ENABLED` | `false` | 是否启用图片理解（需模型支持多模态输入） |
| `CHAT_VISION_MAX_IMAGES` | `2` | 单条消息最多携带的图片数（1-4） |
| `CHAT_VISION_MAX_IMAGE_BYTES` | `5242880` | 单张图片最大字节数（默认 5 MiB） |
| `CHAT_VISION_TIMEOUT_SECONDS` | `15` | 图片下载超时秒数 |
| `CHAT_FILE_ENABLED` | `true` | 是否读取用户发送的文件（文本/代码/DOCX，PDF 需安装 `pypdf`） |
| `CHAT_FILE_MAX_FILES` | `2` | 单条消息最多读取的文件数（1-4） |
| `CHAT_FILE_MAX_BYTES` | `2097152` | 单个入站文件最大字节数（默认 2 MiB） |
| `CHAT_FILE_MAX_CHARS` | `12000` | 单条消息注入模型的文件文本总字符上限 |
| `CHAT_FILE_TIMEOUT_SECONDS` | `15` | 文件下载超时秒数 |
| `CHAT_FILE_SEND_ENABLED` | `true` | 是否允许 AI 通过 `chat_send_file` 生成并发送文件 |
| `CHAT_FILE_SEND_MAX_BYTES` | `262144` | 单个 AI 生成文件最大字节数（默认 256 KiB） |
| `CHAT_VISION_API_BASE` | 回退 `CHAT_API_BASE` | 图片理解服务商地址 |
| `CHAT_VISION_API_KEY` | 同源继承 `CHAT_API_KEY` | 图片理解 API Key |
| `CHAT_VISION_MODEL` | 回退 `CHAT_MODEL` | 图片理解模型名 |
| `CHAT_VISION_SUPPORTS_TOOLS` | `false` | 视觉模型是否支持 function calling |
| `CHAT_TOOL_API_BASE` | 回退 `CHAT_API_BASE` | 工具调用服务商地址 |
| `CHAT_TOOL_API_KEY` | 同源继承 `CHAT_API_KEY` | 工具调用 API Key |
| `CHAT_TOOL_MODEL` | 回退 `CHAT_MODEL` | 工具调用模型名 |
| `CHAT_TOOL_SUPPORTS_VISION` | `false` | 工具模型是否支持图片输入 |
| `CHAT_ALLOW_GROUPS` | — | 允许使用的群号，逗号分隔（留空 = 所有群） |
| `CHAT_DB_PATH` | `data/db/chat.db` | 对话历史 SQLite 路径 |

### Web 工具（AI 对话联网，可选）

AI 对话可按意图按需获得两个只读工具（闲聊轮不暴露，避免每轮携带工具 schema 的固定 token 开销）：

- `web_fetch`：本地抓取公网 `http(s)` 页面正文，或读取 GitHub 仓库（`https://github.com/owner/repo`、`github:owner/repo`、`owner/repo`）。带 SSRF 校验、重定向逐跳校验、下载大小上限与正文截断（默认 3500 字符），不依赖任何搜索 API。
- `web_search`：按 `SEARCH_PROVIDERS` 配置的 provider 链顺序搜索，失败自动切换下一个 provider，并带连续失败熔断与短时结果缓存。仅当配置了可用 provider 时才会注册该工具。

触发条件（本地规则预筛）：消息包含 `http(s)` 链接 / `github:owner/repo` / 带仓库上下文的 `owner/repo` / 明确的读页意图时暴露 `web_fetch`；包含明确搜索词（如“搜一下”“上网查”“最新消息”“官网”等）时暴露 `web_search`。

搜索 provider：

| provider | 配置 | 说明 |
|----------|------|------|
| `tavily` | `TAVILY_API_KEY`（可选 `TAVILY_API_BASE`，默认 `https://api.tavily.com`） | Tavily Search API（`POST /search`） |
| `bocha` | `BOCHA_API_KEY`（可选 `BOCHA_API_BASE`，默认 `https://api.bocha.cn`） | 博查 Web Search API（`POST /v1/web-search`） |
| `searxng` | `SEARXNG_BASE_URL`（可选 `SEARXNG_LANGUAGE`，默认 `zh-CN`） | 自建 SearXNG，需在 `settings.yml` 的 `search.formats` 中启用 `json` |
| `duckduckgo` | 无 | DuckDuckGo HTML 页面解析，免 key，可能触发验证码/风控，建议作为最后一级 |

`web_fetch` 与搜索请求均遵守 `HTTP_PROXY` / `HTTPS_PROXY`。可用 `python scripts/web_probe.py [关键词]`（或加 `--fetch URL`）探测当前环境下各 provider 的可用性与延迟。

**配置（`.env`）：**

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `CHAT_WEB_TOOLS_ENABLED` | `true` | web 工具总开关 |
| `CHAT_WEB_FETCH_ENABLED` | `true` | 是否提供 `web_fetch` |
| `CHAT_WEB_SEARCH_ENABLED` | `true` | 是否提供 `web_search` |
| `SEARCH_PROVIDERS` | — | 搜索 provider 链，按顺序尝试：`tavily,bocha,searxng,duckduckgo`；留空 = 不启用搜索 |
| `SEARCH_TIMEOUT_SECONDS` | `10` | 单个 provider 请求超时秒数 |
| `SEARCH_TOTAL_TIMEOUT_SECONDS` | `20` | 整条搜索链总超时秒数 |
| `SEARCH_MAX_RESULTS` | `5` | 默认返回结果数（1-10） |
| `SEARCH_CACHE_TTL_SECONDS` | `300` | 相同查询缓存秒数（0 关闭） |
| `SEARCH_FAILURE_THRESHOLD` | `3` | 连续失败多少次后熔断该 provider |
| `SEARCH_COOLDOWN_SECONDS` | `60` | 熔断冷却秒数 |
| `WEB_FETCH_TIMEOUT_SECONDS` | `15` | 单次抓取超时秒数 |
| `WEB_FETCH_MAX_BYTES` | `5242880` | 单页最大下载字节数（默认 5 MiB） |
| `WEB_FETCH_MAX_CHARS` | `3500` | 返回给模型的正文最大字符数（上限 3500） |
| `WEB_FETCH_MAX_REDIRECTS` | `4` | 最大重定向跳数 |
| `WEB_FETCH_USER_AGENT` | 浏览器 UA | 抓取用 User-Agent |
| `GITHUB_TOKEN` | — | 可选 GitHub Token（提高 GitHub API 速率限制） |
| `TAVILY_API_KEY` / `TAVILY_API_BASE` | — / `https://api.tavily.com` | Tavily 搜索配置 |
| `BOCHA_API_KEY` / `BOCHA_API_BASE` | — / `https://api.bocha.cn` | 博查搜索配置 |
| `SEARXNG_BASE_URL` / `SEARXNG_LANGUAGE` | — / `zh-CN` | SearXNG 配置 |

### AI 生图（可选，默认关闭）

支持两种入口：

- 命令：`paint <提示词>`（别名 `画图` / `绘画`）
- AI 对话：启用后，对话模型可调用 `generate_image` 工具，在回复中直接发送生成的图片

调用 OpenAI-compatible 的 `/images/generations` 接口，兼容 `b64_json` 与 `url` 两种返回；同一用户默认有 10 秒冷却时间。`PAINT_API_BASE` / `PAINT_API_KEY` 留空时回退到 `CHAT_API_BASE` / `CHAT_API_KEY`。

**配置（`.env`）：**

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `PAINT_ENABLED` | `false` | 是否启用 AI 生图 |
| `PAINT_API_BASE` | 回退 `CHAT_API_BASE`，再回退 `https://api.openai.com/v1` | OpenAI-compatible API 地址 |
| `PAINT_API_KEY` | 回退 `CHAT_API_KEY` | API Key（启用时必填） |
| `PAINT_MODEL` | `gpt-image-1` | 图片模型名（按供应商实际模型填写） |
| `PAINT_SIZE` | `1024x1024` | 默认图片尺寸（`宽x高`） |
| `PAINT_TIMEOUT` | `120` | 单次请求超时秒数 |
| `PAINT_COOLDOWN_SECONDS` | `10` | 同一用户两次生图最小间隔秒数（`0` 不限制） |
| `PAINT_MAX_PROMPT_LENGTH` | `1000` | 提示词最大字符数 |
| `PAINT_MAX_IMAGE_BYTES` | `10485760` | 生成图片最大字节数（默认 10 MiB） |

### 消息归档（可选，默认关闭）

开启后会归档收到的群聊/私聊文本消息到独立 SQLite（`data/db/message_archive.db`），并建立 FTS5 全文索引。搜索仅在当前群聊/私聊范围内进行；SQLite 不支持 FTS5 或查询过短时自动回退 `LIKE`。

同时开启 AI 对话（`CHAT_ENABLED=true`）后，对话模型会自动获得四个只读归档工具：`chat_read_messages`（按日期读取当前会话消息，默认今天，可用 `user` 按昵称/QQ 过滤）、`chat_search_messages`（关键词搜索）、`chat_get_message`（按平台消息 ID 查发送者、内容与图片数量）和 `chat_get_message_image`（读取某条历史消息中的图片交给模型查看，需开启图片理解）。可用于“总结今天的发言”“某条消息是谁发的”“看看上午那张图”这类请求；工具严格限定在当前会话内，设置 `CHAT_ARCHIVE_TOOLS_ENABLED=false` 可关闭。归档同时保存消息的原始消息段（含图片段），图片/语音/表情等消息也会记录占位符，不会因没有文本而被跳过。归档命令与 `chat_read_messages` / `chat_search_messages` 的返回条数统一由 `MESSAGE_ARCHIVE_MAX_RESULTS` 控制（默认 5，不设硬编码上限；工具传入的 `limit` 不会超过该配置）。

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `MESSAGE_ARCHIVE_ENABLED` | `false` | 是否启用消息归档 |
| `MESSAGE_ARCHIVE_DB_PATH` | `data/db/message_archive.db` | 归档 SQLite 路径 |
| `MESSAGE_ARCHIVE_MAX_RESULTS` | `5` | 搜索/最近消息及 AI 归档工具返回条数（默认 5，无硬编码上限） |

```text
archive <关键字>
archive
```

### 个人提醒（可选，默认关闭）

开启后可在群聊/私聊中创建个人定时提醒，到期由 APScheduler 投递到创建时的会话。提醒状态保存在独立 SQLite（`data/db/reminders.db`），发送失败最多重试 5 次。

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `REMINDER_ENABLED` | `false` | 是否启用提醒命令和定时投递 |
| `REMINDER_DB_PATH` | `data/db/reminders.db` | 提醒 SQLite 路径 |
| `REMINDER_MAX_PER_USER` | `20` | 单用户最多待发送提醒数 |
| `REMINDER_TICK_SECONDS` | `30` | 到期检查间隔秒数（5-300） |

```text
remind <时间> <内容>   # 例：remind 10m 喝水 / remind 2026-12-20 09:00 开会
reminders              # 查看自己的待发送提醒
unremind <编号>        # 取消自己的提醒
```

时间格式：相对时间 `30s` / `10m` / `2h` / `1d`（也支持 `秒/分钟/分/小时/天`）；绝对时间 `HH:MM`（当天已过则顺延到明天）或 `YYYY-MM-DD HH:MM`。

### 愿望单降价监控（可选，默认关闭）

读取业务数据库 `wishlist` 表中登记的愿望单游戏，定时调用 Steam 价格接口检查；折扣变大或同折扣下现价更低时向配置的群/用户推送。同一轮促销不会重复推送，折扣结束后会重置状态，下次再打折可重新提醒。状态保存在独立 SQLite（`data/db/wish_watch.db`）。查询区域使用 `STEAM_CC`（未设置时默认 `cn`）。

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `WISHLIST_WATCH_ENABLED` | `false` | 是否启用愿望单降价监控 |
| `WISHLIST_WATCH_DB_PATH` | `data/db/wish_watch.db` | 监控状态 SQLite 路径 |
| `WISHLIST_WATCH_INTERVAL_MINUTES` | `120` | 轮询间隔分钟数（5-1440） |
| `WISHLIST_WATCH_MIN_DISCOUNT` | `0` | 最低折扣百分比（0 表示任何正折扣都推送） |
| `WISHLIST_WATCH_NOTIFY_GROUP` | — | 推送目标群号，逗号分隔 |
| `WISHLIST_WATCH_NOTIFY_USER` | — | 推送目标 QQ 号，逗号分隔 |

```text
wishwatch              # 手动执行一次检查并推送到配置目标
```

### pi 调用（可选，默认关闭）

在 QQ 里调用 [pi](https://github.com/earendil-works/pi) 命令行 AI agent。`pi` 以**完整 agent**模式运行（可读写文件、执行 shell 命令），在**服务器当前工作目录**下工作。

> 与上面的 AI 对话功能定位重叠且权限更大，默认关闭（`PI_ENABLED=false`），需要时显式开启，或改用更安全的 AI 对话功能。

> ⚠️ **安全提示**：完整 agent 能力等同把服务器 shell 暴露给了使用者。默认仅 NoneBot **SUPERUSERS** 可用；向群/个人开放前务必评估风险，建议把 `PI_WORKDIR` 收窄到隔离目录。

> 未启用（`PI_ENABLED=false`）或服务器未安装 `pi` 时，`pi` 指令会被静默忽略，不回复任何消息。

**安装依赖**（服务器需 Node ≥ 22.19，且 `pi` 已登录模型）：

```bash
npm install -g @earendil-works/pi-coding-agent
pi   # 首次进入后 /login 连接模型，之后即可被 bot 调用
```

**用法：**

```text
pi 帮我看下项目里有没有内存泄漏
pi 把 plugins 下所有 Python 文件改成 4 空格缩进
```

按群（私聊按用户）维持独立会话上下文（`--session-id`），接着上次继续聊。

**配置（`.env`）：**

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `PI_ENABLED` | `false` | 是否启用 pi 命令 |
| `PI_CLI` | `pi` | pi 可执行文件路径（Windows 下若无法直接调用，请指向 exe/wrapper） |
| `PI_MODEL` | — | 指定模型（如 `sonnet:high`；留空用 pi 默认模型） |
| `PI_WORKDIR` | 项目根目录 | pi 工作目录，agent 可读写该目录下的文件 |
| `PI_TIMEOUT` | `300` | 单次调用超时秒数 |
| `PI_MAX_OUTPUT` | `2000` | 返回文本最大字符数（超出截断） |
| `PI_APPROVE` | `true` | 是否信任项目本地配置/资源（等价 `--approve`） |
| `PI_ALLOW_GROUPS` | — | 允许使用 pi 的群号，逗号分隔（留空则仅 SUPERUSERS） |
| `PI_ALLOW_USERS` | — | 允许使用 pi 的 QQ 号，逗号分隔 |

## Steam Store API 参考

Steam 非官方 API `store.steampowered.com/api/appdetails` 的参数说明、返回格式、注意事项和常用货币对照表 → [`scripts/steam_store_api.md`](scripts/steam_store_api.md)

## 命令

| 命令 | 别名 | 插件文件 | 说明 |
|------|------|----------|------|
| `id <appid/url>` | `steam` `查商店` `steamGoods` | `plugins/id.py` | 查询游戏详情（名称、类型、热门标签、厂商、发行日期、价格、截图） |
| `price <appid/url>` | `比价` | `plugins/price.py` | 查询多个区域的游戏价格比价（区域由 `PRICE_REGIONS` 配置，输出按折合人民币升序） |
| `morepic <appid/url>` | `更多截图` | `plugins/morepic.py` | 发送游戏全部截图缩略图（Steam API screenshots.path_thumbnail） |
| `pub <publisher>` | `steamPublishers` | `plugins/pub.py` | 查询发行商页面截图（`?flavor=all_upcoming`，即将推出列表） |
| `find <关键字>` | `搜索steam游戏` | `plugins/find.py` | 交互式搜索 Steam 游戏，搜索结果选编号后显示详情（名称、类型、热门标签、语言、日期、发行商、价格、截图） |
| `pending` | — | `plugins/pending.py` | 鉴赏家副本监控，手动触发检查；首次运行自动静默建立基线 |
| `pending <appid/关键字>` | — | `plugins/pending.py` | 查询/搜索已入库的鉴赏家待处理记录（含创作者留言，只读） |
| `bind` | — | `plugins/bind.py` | 将 Steam ID 绑定到 QQ 账号 |
| `get <游戏ID> [用户ID]` | — | `plugins/get.py` | 登记游戏领取记录（可代他人登记） |
| `remain <游戏ID> [份数]` | — | `plugins/remain.py` | 剩余份数登记 / 查询当前领取情况 |
| `wish <游戏ID>` | — | `plugins/wish.py` | 将游戏加入 Steam 愿望单 |
| `report <游戏ID>` | — | `plugins/report.py` | 将指定游戏的记录标记为已报告 |
| `probe` | — | `plugins/probe.py` | 检测领取记录链接是否有效并更新提交时间 |
| `unfinished` | — | `plugins/unfinished.py` | 输出未完成（未提交评测）的记录 |
| `unreported` | — | `plugins/unreported.py` | 输出未报告的游戏及用户 |
| `queryWishlist <游戏ID>` | `queryWish` `qwish` | `plugins/queryWishlist.py` | 查询愿望单记录 |
| `calendar` | `cale` `愿望单` `冤枉单` `任务` | `plugins/calendar.py` | Steam 个人日历截图 |
| `finder <url>` | — | `plugins/finder.py` | 通用页面截图 |
| `prase <文本/链接>` | — | `plugins/prase.py` | 从文本中提取 Steam AppID（辅助调试） |
| `archive [关键字]` | `消息归档` `搜索记录` | `plugins/message_archive/` | 搜索当前会话归档消息；不带关键字显示最近消息（默认关闭） |
| `remind <时间> <内容>` | `提醒` `reminder` | `plugins/reminders.py` | 创建个人定时提醒（默认关闭，需 `REMINDER_ENABLED=true`） |
| `reminders` | `我的提醒` `提醒列表` | `plugins/reminders.py` | 查看自己的待发送提醒 |
| `unremind <编号>` | `取消提醒` `删除提醒` | `plugins/reminders.py` | 取消自己的提醒 |
| `wishwatch` | `愿望单降价` `降价监控` | `plugins/wish_watch.py` | 手动检查愿望单降价并推送（默认关闭） |
| `update` / `pull` | — | `plugins/update.py` | 手动更新并重启（纯镜像：fetch 后 reset 对齐远端，丢弃本地改动；仅 `UPDATE_ALLOW_*` 白名单可用） |
| `update safe` | — | `plugins/update.py` | 保留本地更改：有未提交改动时拒绝更新（旧默认行为；仅 `UPDATE_ALLOW_*` 白名单可用） |
| `reload` | — | `plugins/update.py` | 重启机器人（不拉取代码；仅 `UPDATE_ALLOW_*` 白名单可用） |
| `ping` | — | `plugins/ping.py` | 心跳测试 |
| `paint <提示词>` | `画图` `绘画` | `plugins/paint/` | AI 生图（OpenAI-compatible Images API，默认关闭，需配置 `PAINT_ENABLED=true`） |
| `pi <问题>` | — | `plugins/pi.py` | 调用 pi AI agent（完整 agent：可读写文件、执行命令，按群持久记忆，需白名单授权；默认关闭，未启用/未安装时静默忽略） |
| `help` | — | `plugins/help.py` | 显示帮助 |

**自动触发（不对应指令）：**

- Steam 商店链接 → `plugins/idAuto.py`（如发送 `https://store.steampowered.com/app/3251240`）
- 发行商链接 → `plugins/pubAuto.py`（如发送 `https://store.steampowered.com/publisher/...`）
- 群聊 `@机器人` 且未被任何插件响应 → `plugins/chat/`（需 `CHAT_ENABLED=true`，默认关闭）

> 工具/库模块（`config` / `env_utils` / `net_utils` / `steam_utils` / `steam_store` / `steam_publisher` / `steam_tools` / `steam_session_refresh` / `playwright_utils` / `error_logger` / `message_reaction` / `protocol/` / `db/`）不对应任何指令，见下方「项目结构」。

## 错误日志

运行中的异常自动写入 `log/` 目录，每次错误一个时间戳文件。

- 文件格式：`error_<时间戳>.log` 或 `crash_<时间戳>.log`
- 内容：`[时间] [来源] 描述` + 异常堆栈
- 截图失败快照：`failed_screenshot_<来源>_<时间戳>.png`（Playwright 截图失败时自动保存的页面快照，用于排查页面加载问题）

## 项目结构

```
foxMeido/
├── .env.example          # 配置模板
├── pyproject.toml        # NoneBot 项目配置
├── scripts/              # 工具脚本
│   ├── get_steam_cookies.py    # 获取 Playwright 格式的 Steam cookie
│   ├── get_curator_cookies.py  # 获取鉴赏家后台 Playwright cookie
│   ├── export_cookie_header.py # 从 Playwright cookie 生成 requests 用 Cookie 请求头（可 --refresh 续期）
│   ├── fix_curator_db.py       # 修复 curator 数据库 first_seen_at 记录
│   ├── migrate_db.py           # NocoDB ↔ SQLite 双向迁移
│   ├── steam_curator_views.py  # 刷鉴赏家评测浏览量
│   ├── steam_store_api.md      # Steam Store API 参考（appdetails / 多区比价用）
│   ├── steam_reviews.md         # steam_reviews.py 使用说明
│   ├── steam_reviews.py        # 提取 Steam 用户评测中的鉴赏家链接 → [`doc`](scripts/steam_reviews.md)
│   └── web_probe.py            # 探测搜索 provider / 网页抓取在当前环境的可用性与延迟
├── data/                 # 运行时数据（gitignore）
│   ├── cookies/          #   Playwright cookie 文件
│   │   └── steam_playwright.json.example  #   cookie 格式模板
│   └── db/               #   SQLite 数据库文件
├── log/                  # 错误日志与失败截图（自动创建，gitignore）
└── plugins/
    ├── env_utils.py        # 环境变量读取、代理配置（通用工具）
    ├── config.py           # 全局配置中心（读取 .env：DB/Steam/代理/PRICE_REGIONS）
    ├── net_utils.py        # 公网 URL / SSRF 校验（DNS 解析）
    ├── protocol/           # 协议中立层（消息 / 身份 / 表情 / 主动推送）
    ├── steam_utils.py      # Steam 通用工具
    ├── steam_store.py      # Steam 详情消息格式化与发送
    ├── steam_publisher.py  # Steam 发行商页面查询共享实现（pub / pubAuto）
    ├── steam_tools.py      # AI 对话 Steam 只读工具
    ├── steam_session_refresh.py # Steam 会话自动续期（steamRefresh_steam，纯 requests）
    ├── prase.py            # 从文本提取 Steam AppID（辅助指令）
    ├── pending.py        # Steam 鉴赏家副本监控（pending 指令）
    ├── finder.py         # 通用页面截图
    ├── help.py           # 帮助命令
    ├── ping.py           # 心跳测试
    ├── id.py             # Steam 游戏详情查询（id 指令）
    ├── idAuto.py         # Steam 链接自动触发查询
    ├── pub.py            # 发行商页面查询（pub 指令）
    ├── pubAuto.py        # 发行商链接自动触发
    ├── morepic.py        # 发送游戏全部截图缩略图（morepic 指令）
    ├── find.py           # Steam 游戏搜索（find 指令）
    ├── price.py          # 多区域价格比价命令
    ├── playwright_utils.py # 共享 Playwright 工具
    ├── update.py           # 自动拉取仓库更新与重启（update / pull / reload 指令）
    ├── message_reaction.py # 表情回复模块（核心函数 + 自动钩子）
    ├── error_logger.py     # 错误日志模块（全模块共用）
    ├── bind.py           # 登记 Steam ID（绑定账号）
    ├── get.py            # 登记游戏领取记录
    ├── wish.py           # 愿望单登记
    ├── remain.py         # 剩余份数登记/查询
    ├── probe.py          # 检测领取记录链接是否有效
    ├── report.py         # 标记游戏已报告
    ├── unfinished.py     # 输出未完成记录
    ├── unreported.py     # 输出未报告记录
    ├── queryWishlist.py  # 查询愿望单记录
    ├── calendar.py       # Steam 个人日历截图
    ├── chat/             # 群聊 @ 未被插件响应时的兜底 AI 对话（默认关闭）
    │   ├── __init__.py   #   NoneBot matcher 与事件处理
    │   ├── config.py     #   配置读取
    │   ├── gate.py       #   触发条件判断
    │   ├── context.py    #   引用消息与图片上下文提取
    │   ├── files.py      #   用户文件读取与 AI 生成文件发送工具
    │   ├── limits.py     #   冷却、会话锁与并发限制
    │   ├── tools.py      #   工具注册表、校验与超时
    │   ├── store.py      #   会话历史存储（独立 SQLite）
    │   ├── llm.py        #   OpenAI-compatible 调用、生图/Steam/web 工具与回复生成
    │   └── markdown_image.py # Markdown 转安全 HTML 并用 Playwright 截图发送
    ├── web/              # AI 对话 web 工具（本地抓取 + 可插拔搜索）
    │   ├── __init__.py   #   包导出
    │   ├── config.py     #   Web 工具配置读取（开关、超时、provider key）
    │   ├── fetch.py      #   本地网页抓取（SSRF / 重定向校验 / 截断 / GitHub 特判）
    │   ├── intent.py     #   按用户消息意图判断是否暴露 web_fetch / web_search
    │   ├── search.py     #   搜索 provider 链（tavily/bocha/searxng/duckduckgo）+ 熔断 + 缓存
    │   └── tools.py      #   web_fetch / web_search 工具注册与格式化
    ├── paint/            # AI 生图（默认关闭，paint / 画图 / 绘画 命令 + 对话工具）
    │   ├── __init__.py   #   paint 命令入口
    │   ├── config.py     #   配置读取
    │   └── service.py    #   Images API 调用与冷却限制
    ├── reminders.py      # 个人定时提醒（默认关闭，remind / reminders / unremind）
    ├── wish_watch.py     # 愿望单降价监控（默认关闭，wishwatch）
    ├── message_archive/  # 消息归档 + FTS5 搜索（默认关闭，archive 命令）
    │   ├── __init__.py   #   归档 matcher 与 archive 命令
    │   ├── store.py      #   SQLite / FTS5 存储与 LIKE 回退
    │   └── tools.py      #   AI 对话归档只读工具（当前会话范围）
    ├── pi.py             # 调用 pi 命令行 AI agent（完整 agent + 白名单鉴权，默认关闭）
    └── db/                 # 数据库抽象层（sqlite / noco 双后端指令）
        ├── __init__.py     #   抽象层：DatabaseBackend 接口 + get_backend() 工厂
        ├── base.py         #   DatabaseBackend 抽象基类（接口定义）
        ├── sqlite.py       #   SqliteBackend 指令（SQLite 后端实现）
        ├── noco_backend.py #   NocoBackend 指令（NocoDB 后端实现）
        └── createTables.sql#   4 张表结构参考（sqlite 自动建表同源）
```

## TODO

- wish功能每隔一段时间自动探测游戏何时发售
- 获取领取记录，用于核对