# 搭建标准（把 loomy2workbuddy 的工程经验压成一份可执行清单）

照着 `scripts/scaffold_bridge.py` 生成的模板即可满足大部分条目；换 A 端 / B 端时，只改适配器和写入器，网关、控制台、守卫不用动。

## 1. 架构

```
A 端（平台 API）  ←  mb/providers.py 适配器（如 mb/loomy.py）  ←  mb/gateway.py 网关 :17890  ←  B 端（WorkBuddy / OpenCode / dsh / …）
                                                                      ↑  mb/guard.py（每账号节流/退避） + mb/checkin.py（签到）
用户浏览器 ──→ mb/console.py 控制台 :17891 ────────────────────────────┘（账号池、登录/注册/签到、写 B 端、验证、服务开关）
                       ↑ service.py（后台常驻：PID 在 run/，日志在 logs/）      ↑ mb/store.py（accounts.json，0600，网关/控制台按 mtime 同步）
```

- 网关只暴露 OpenAI 兼容的 `/v1/models`、`/v1/chat/completions` 和 `/health`；**B 端永远只连本机**。
- 只有 `mb/providers.py`（及其平台模块如 `mb/loomy.py`）说 A 端的话；只有 `mb/agents.py` 说 B 端的话。

## 2. 模板结构

| 文件 | 职责 |
|---|---|
| `bridge.py` | CLI：`gateway` / `console` / `start|stop|restart|status` |
| `service.py` | 脱离终端的常驻管理（新会话启动、PID 文件、日志、优雅退出） |
| `mb/config.py` | 默认配置 + `config.json` 合并加载 |
| `mb/store.py` | 本机账号池（`accounts.json`，0600，多账号 + 策略 + 手动钉选 + 运行时冷却/失效标记 + 签到状态 + 设备 `identity`；`refresh_if_changed()` 按 mtime 同步） |
| `mb/providers.py` | A 端适配器接口（含 `prepare_chat`/`parse_chat`、`device_login`/登录/短信/签到/注册后钩子、`renew`）+ `OpenAICompatible` + `make_provider` 工厂 |
| `mb/loomy.py` | Loomy 适配器参考实现（RSA、HMAC-SHA1、`{base,param}` 信封、登录/注册/设密/签到/额度/新手任务） |
| `mb/qwen.py` / `mb/kimi.py` | OAuth 设备码登录参考适配器（移植自 AIClient-2-API / CLIProxyAPI，待真机核实） |
| `mb/iflow.py` / `mb/zcode.py` / `mb/trae.py` | OpenAI 兼容 API Key 参考适配器（待真机核实；Trae 经本机 trae2api 系桥） |
| `mb/oauth.py` | OAuth2 设备码/PKCE 公共工具（纯标准库） |
| `mb/checkin.py` | `run_checkin()`：每日签到、拒绝原因持久化、30 分钟重试节流、`force` 手动重试 |
| `mb/guard.py` | `RateGuard`：每账号 并发 / 间隔 / RPM / 429 指数退避 + 抖动 |
| `mb/gateway.py` | 网关：客户端鉴权、账号池路由与换号、故障分类、日志、流式透传、签到守护线程 |
| `mb/agents.py` | B 端写入器（WorkBuddy / OpenCode / dsh 自动，豆包手动） |
| `mb/console.py` | 控制台页面 + JSON API（账号池、能力驱动的登录/注册/签到 UI） |
| `使用说明.md` | 面向最终用户的上手说明（脚手架按平台/端口渲染；Step 7 按能力裁剪后交付） |
| `tests/test_smoke.py` | 假上游 + 真网关的冒烟测试（32 项，不联网） |

## 3. 标准逐项落实

### 3.1 风控守卫（防封号，速度与安全平衡）

`config.json → guard`，全部可在配置文件调，`0` = 关闭；**每个账号一套独立 guard**（`gateway.guard_for(name)`），一个账号被限流不会拖累其它账号：

| 配置 | 默认 | 作用 |
|---|---|---|
| `max_concurrent` | 2 | 同一账号同时最多 2 个在途请求，其余排队 |
| `min_interval_seconds` | 0.4 | 两次请求发起的最小间隔，避免瞬时突发 |
| `max_requests_per_minute` | 30 | 每账号每分钟上限（滚动 60s），超过排队或 429 |
| `max_queue_wait_seconds` | 30 | 排队上限，超出返回 429 + Retry-After，避免请求无限挂起 |
| `rate_limit_cooldown_seconds` | 10 | 上游 429 后的退避基数：`基数 × 2^连续次数`（上限 120s）× 0.85~1.15 抖动；有 `Retry-After` 优先用它 |

退避期间**不要打上游**：网关在 `acquire()` 里先看退避截止时间，窗口内直接本地回 429（测试 `test_upstream_429_backs_off_without_hammering` 就是验证这一点）。

### 3.1.1 账号池与换号（用户自己的多个账号）

- `config.json → strategy`：`balance`（默认，可用额度最多优先）/ `round_robin`（轮询）/ `lru`（最久未用优先）；`active` 可手动钉选主账号（优先于策略）。
- `Store.pick(exclude)` 只挑 `有 token && !auth_failed && !过期 && !冷却中` 的账号。
- 网关 `_chat` 失败自动换号：401/403 → 标记 `auth_failed` 换下一个；402 → 按 `quota_cooldown_seconds`（默认 300s）冷却换下一个；429 → 退避换下一个；全部不可用时按原因回 401 / 402 / 429(+Retry-After)。**换号必须发生在同一请求内**，B 端只看到一次成功或最终错误。
- 网关与控制台是两个进程：`Store.refresh_if_changed()` 在每次请求/状态读取前比对 `accounts.json` 的 mtime，新登录或另一个进程写的运行时标记立即生效，无需重启。
- 只接用户本人账号；不批量注册、不买卖账号。

### 3.2 Session 续期

- `store.set_token` 记 `obtained_at` / `expire_at`（`session_ttl_days`，Loomy 为 14 天，未知填 0），保留每账号 `identity`（Loomy 的 `devid/ua/modelid/version`、Kimi 的 `device_id`、Qwen/Kimi 的 `refresh_token` 等在登录/发送验证码时生成并持久化，换号不串设备）。
- 平台有续期接口 → 在 `providers.renew(account)` 里实现（到期前刷新并 `store.save()`）；网关 `_maybe_renew` 在 access_token 剩余 <300s 时自动调用（每账号 5 分钟最多尝试一次，避免打爆刷新接口）。没有续期接口（如 Loomy）就返回 `False`，过期后控制台显示「已过期，请重新登录」。
- 续不上（401/403 或已过期）→ **如实报告**「登录态失效，请到控制台重新登录」，不做无限重试；`account.last_error` 写清原因，控制台与 `/health` 看得到。
- 控制台登录/验证码发送有冷却（短信 60s/手机号；登录失败即时报错，不自动循环重试）。

### 3.3 故障分类（不要一刀切）

| 上游状态 | 含义 | 网关动作 | 给 B 端的响应 |
|---|---|---|---|
| 401 / 403 | 登录态失效 | 标记该账号 `auth_failed` 并换下一个；全部失效才返回 | 401 `authentication_error`：文案含「打开控制台…重新登录」 |
| 402 | 额度耗尽 | 该账号冷却 `quota_cooldown_seconds` 并换下一个 | 全部不可用才回 402 `insufficient_quota`：「上游额度不足」 |
| 429 | 限流 | 该账号/其 guard 短退避（见 3.1）并换下一个 | 全部不可用才回 429 `rate_limit_error` + `Retry-After`（秒） |
| 5xx / 网络 | 上游/链路异常 | 连接失败给 502，其它原样透传 | 透传状态码+原始错误体，方便排查 |
| 400 / 404 / 422 | 请求本身有问题 | 不重试 | 原样透传上游错误体 |
| 200 | 正常 | `note_success()` 清零退避计数 | 原样透传（**不改 `model` 字段**） |

### 3.4 额度可见

- `providers.fetch_quota(account)` 返回小 JSON（余额/每日额度），写入 `account.quota`，控制台账号池按账号展示；没有额度接口就返回 `None`，页面显示「—」，别编数字。
- 签到（`provider.checkin`）同时可带回最新 `quota`，控制台/网关落盘。
- 每次请求把 `usage`（prompt/completion tokens）写进日志；控制台「④ 验证」也显示本次用量与延迟。

### 3.5 健康检查

`GET /health` → `{"ok":true,"service":"model-bridge-gateway","version":…,"platform":"…","accounts_total":2,"accounts_usable":2,"account":{"logged_in":true,"expired":false},"checkin_supported":true}`。
控制台每 15s 轮询它来画服务状态胶囊；外部监控/脚本也可直接探这个接口。`service.py status` 则检查 PID + 端口。

### 3.5.1 注册 / 短信登录 / 设置密码 / 签到（能力驱动）

- 控制台只按 `provider.capabilities()` 显示入口；不支持就只保留「粘贴凭据」。
- 短信：`/api/sms/send` 校验手机号 + 60s/手机号冷却 + 暂存 `{msgid, identity, ts}`（10 分钟过期）；`/api/sms/submit` 校验 `^\d{4,8}$` 验证码，失败保留 pending 允许重试，成功才清掉。注册/设密要求密码 6~32 位。
- 注册成功：登录 → 拉模型 → `provider.post_register(account)`（Loomy 领 8 项新手任务共 10000 分）→ 立即尝试一次签到 → 刷新额度。
- 签到：`run_checkin(provider, account, cfg, force=False)` 按 Asia/Shanghai 业务日判断；被拒原因（如「暂不满足领取条件」）持久化并在 `checkin_retry_seconds`（默认 1800s）内不自动重试；控制台手动点「签到」用 `force=True` 重试一次；`auto_checkin` 由网关守护线程每小时复查（每轮重读配置，控制台开关无需重启网关）。
- 验证码/密码只由用户在控制台输入，agent 不代填、不接码。

### 3.6 日志

- `logs/gateway.log`，每请求一行：`POST /v1/chat/completions model=<请求模型> status=<码> latency_ms=<耗时> in=<prompt> out=<completion> upstream_model=<若与请求不同> note=<stream/auth_expired account=…/quota_exhausted account=…/rate_limited backoff=… account=…>`。
- 签到与守护线程写 `[签到] <账号> 已领取…` / `未领取：<原因>`。
- **不打 token / 凭据 / 完整请求体 / 密码 / 验证码**（隐私红线）。

### 3.7 设备标识

- 一个账号一套稳定标识：`accounts.json → account.identity`。通用平台用 `device_id = "mb-<随机16位>"`；Loomy 用 `devid = "web-<16hex>"`、`ua`、`modelid`、`version`、`campus_device_id`，登录/注册/发验证码时生成并持久化，后续请求复用。
- A 端要求用请求头带设备号的，在 `config.json → upstream.identity_header` 填头名即可（适配器自动带上）。
- 换账号不换设备、也不共用设备标识；`traceid` 等一次性字段每次请求新生成。

### 3.8 测试

- 模板自带 `tests/test_smoke.py`（32 项，不联网）：假上游覆盖 200（含流式）/ 401 / 402 / 429 / 静默回落不改写；多账号轮换、401/402/429 换号、全冷却回 429；Store 策略与持久化；签到拒绝节流与强制重试；DshWriter 幂等/备份/保留其它条目；Loomy RSA 加密、HMAC 签名、`{base,param}` 信封与 traceid、签到成功/被拒；Qwen/Kimi/iFlow/智谱/Trae 参考适配器与设备码登录流程、控制台设备码登录 API。
- 跑：`python3 -m unittest discover -s tests -t .`（在项目目录）。
- 改了适配器/网关后必须重跑；改了 B 端写入器，用临时 `HOME` 验证备份与"不动其它 provider"。

### 3.9 常驻（关终端不断）

- `service.py`：`start_new_session=True`（POSIX）/ `DETACHED_PROCESS`（Windows）拉起 `bridge.py gateway` 与 `bridge.py console`；PID 写 `run/*.pid`，输出写 `logs/gateway.log` / `logs/console.log`。
- 子进程环境要**清洗**：去掉启动器注入的沙箱/代理变量（`CODEBUDDY_*`、`SANDBOX_*`、`PYTHONPATH` 等），否则父进程退出后守护进程会连到失效的通道。
- 控制台提供 启动/停止/重启 网关 与 停止全部；`python3 service.py start` 可随时拉起。
- 优雅退出：SIGTERM → 停服务循环。
- 想要双击启动：macOS 加 `start.command`（`chmod +x`），Windows 加 `start.cmd`。

### 3.10 零依赖

只用 Python 标准库（`urllib`、`http.server`、`hashlib`/`hmac`/`pow` 做 RSA；JSON 文件即可）。不引 `requests`/`fastapi`/`flask`/`cryptography`；Python 3.9+ 可跑。

## 4. 控制台（`mb/console.py`）必需功能

| 区块 | 功能 | API |
|---|---|---|
| ① 账号池 | 能力驱动的设备码登录 / 密码登录 / 短信登录 / 一键注册 / 设置密码；粘贴凭据；账号表（状态、额度、凭据剩余、签到标签+原因、钉选/删除）；策略与自动签到开关 | `POST /api/account`、`/api/account/remove`、`/api/account/clear`、`/api/accounts/active`、`/api/strategy`、`/api/device/login/start`、`/api/device/login/poll`、`/api/login/password`、`/api/sms/send`、`/api/sms/submit`、`/api/checkin`、`/api/checkin/toggle` |
| ② 模型 | 列表（勾选要用的）、刷新 | `POST /api/models/refresh` |
| ③ 写入智能体 | 选 agent → 写入所选模型（先备份）→ 回报路径；可移除；手动型给出字段+步骤；dsh 下一个请求生效 | `POST /api/agents/apply`、`POST /api/agents/remove` |
| ④ 验证 | 发测试消息，显示 请求模型 / 返回模型 / 一致性 / 延迟 / 用量 | `POST /api/verify` |
| 服务 | 启停/重启网关、停止全部 | `POST /api/service`、`POST /api/service/stop-all` |
| 状态 | 账号列表、策略、能力开关、模型、agent 已写入标记、服务健康 | `GET /api/status` |

约束：只监听 `127.0.0.1`；页面不显示完整凭据（只给掩码/提示）；不向任何第三方发数据；登录/注册/签到只在能力支持时出现；所有输出经 `esc()` 转义。

## 5. 换端 checklist

**换 A 端**：改 `config.json → upstream`（base/鉴权/路径/额外头）→ 需要时在 `mb/providers.py`（或 `mb/<platform>.py`）加子类并注册，按平台实现 `capabilities/prepare_chat/parse_chat/renew/device_login/login_password/send_sms/submit_sms/checkin/post_register` → 控制台登录或粘贴新凭据 → 刷新模型 → 跑 `tests` + `verify_bridge.py`。

**换 B 端**：在 `mb/agents.py` 加一个 writer（照 `WorkBuddyWriter` / `DshWriter`），加进 `AGENTS` → 控制台自动出现 → 写入后**真机开一次会话**确认（不要只看文件写成功）。dsh 写入后下一个请求生效。

**风控调参**：见 `references/risk-control.md`；账号池策略、冷却/退避参数都在 `config.json`，改完重启网关（`strategy` 也可在控制台切）。

## 6. 验收清单（交付前逐项打勾）

- [ ] `python3 -m unittest discover -s tests -t .` 全绿（模板 32 项）
- [ ] `GET /health` 返回 `ok:true`、`accounts_total/accounts_usable` 与账号池一致、`checkin_supported` 正确
- [ ] `/v1/models` 有模型，列表与 A 端一致
- [ ] `verify_bridge.py` 通过且 `model_match: exact`（无静默回落）
- [ ] 流式请求（`stream:true`）能正常吐完 `[DONE]`
- [ ] 401/402/429 各触发一次：单账号回对应错误；多账号时能自动换号成功，全部不可用才回错
- [ ] 日志里有 model / tokens / latency / 换号原因，且没有凭据/密码/验证码
- [ ] 控制台能写入 B 端并生成备份；原有其它 provider 未被改动（dsh 原有 patch 条目保留）
- [ ] 关闭终端 / 关掉启动它的应用后，网关与控制台仍在跑（`service.py status`）
- [ ] 重启电脑/重启服务后配置与凭据仍在，`/v1/models` 仍可用
- [ ] 若启用了登录/注册/签到：短信 60s 冷却生效、验证码错不丢 pending、注册后新手奖励与签到成功、签到被拒显示原因且 30 分钟内不自动重试
- [ ] 项目内《使用说明.md》已渲染、无 `{{...}}` 残留，并按 `capabilities` 裁剪；对话交付摘要已给出控制台地址、项目路径、B 端写入路径与备份路径（见 `references/delivery.md`）
