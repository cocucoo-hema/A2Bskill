# 风控与账号池设计参考（来自开源模型网关）

本 skill 的守卫/账号池不是拍脑袋定的，参考了三类开源网关的成熟做法，并落到本模板里。
原则：**保护用户自己的账号不被判成机器刷量**；只做礼貌节流与故障隔离，不绕过平台风控/付费。

## 1. 开源实现里值得抄的点

| 来源 | 做法 | 本模板落地 |
|---|---|---|
| CLIProxyAPI | 多凭据轮询/加权；失败计数达到阈值熔断并冷却摘除，之后探测恢复；429/5xx 按能力接近度降级换号；连接超时换号、读超时再重试；凭据文件 `chmod 600` | `Store.pick` + 策略（balance/round_robin/lru）；账号级 `auth_failed` / `cooldown_until` / `rate_limit_until`；`_chat` 同一请求内换号；`accounts.json` 0600；`session_ttl_days` 过期摘除 |
| LiteLLM | `allowed_fails` + `cooldown_time` 熔断；RPM/TPM/并发三维限流；指数退避；`/health` 不探上游烧钱；SSE 关闭缓冲 | `RateGuard`（并发/间隔/RPM/排队上限）；429 退避 `base×2^strikes×jitter` 上限 120s；`/health` 只读本地状态；流式逐行透传并 `flush` |
| New API / One API | 渠道健康度 + 延迟加权；模型别名映射；RPM/TPM 限流；指数退避 1s/2s/4s | 账号级独立 guard；按余额/最久未用选择；日志记录 latency/tokens 与换号原因（不记凭据） |
| 通用实践 | 错误码统一映射；日志脱敏；密钥只存本地；只监听 127.0.0.1 | 401/402/429/5xx 分类表（build-standards §3.3）；日志无 token/密码/验证码；默认绑定回环地址 |

## 2. 账号级状态机

```
        登录/粘贴凭据
             │
             ▼
          [正常] ──429──▶ [限流退避 rate_limit_until] ──到期──▶ [正常]
             │                      │
             ├──402──▶ [额度冷却 cooldown_until] ──到期──▶ [正常]（需重新请求触发）
             │                      │
             ├──401/403──▶ [登录失效 auth_failed] ──重新登录/粘贴──▶ [正常]
             │
             └──过 expire_at──▶ [已过期] ──重新登录──▶ [正常]
```

- 选择顺序：`active` 钉选 > 策略（`balance` 可用额度最大 / `round_robin` 轮询 / `lru` 最久未用）。
- 不可用账号不参与选择；全部不可用时按「有 429 → 429+Retry-After；否则最后一个失败原因（401/402/透传）」回给 B 端。
- 运行时状态持久化到 `accounts.json`，网关与控制台按 mtime 同步，重启后仍生效（冷却/失效不会被重启"洗白"）。

## 3. 节流参数怎么定

| 参数 | 默认 | 依据 / 调整建议 |
|---|---|---|
| `max_concurrent` | 2 | 单账号同时 2 个在途足够交互式使用；多人共用或触发 429 时降到 1 |
| `min_interval_seconds` | 0.4 | 约 2.5 req/s 上限，避免瞬时突发；遇到 429 可提到 0.8~1.5 |
| `max_requests_per_minute` | 30 | 留足余量；平台有明确 RPM 时按 70% 设 |
| `max_queue_wait_seconds` | 30 | 超过就快速失败回 429+Retry-After，不让 B 端无限挂起 |
| `rate_limit_cooldown_seconds` | 10 | 429 退避基数；连续 429 指数增长（上限 120s）并加 15% 抖动避免齐步重试 |
| `quota_cooldown_seconds` | 300 | 402 后暂停该账号 5 分钟，避免拿一个没额度的号反复试 |
| `checkin_retry_seconds` | 1800 | 签到被拒（如「暂不满足领取条件」）后 30 分钟内不自动重试，防止打爆奖励接口 |

## 4. 登录 / 注册 / 短信的风控礼貌

- 短信发送：同一手机号 60 秒冷却；pending 会话 10 分钟过期；发送与校验复用同一个 `identity`（设备指纹一致）；参数本地校验（手机号/验证码/密码格式）后再打上游。
- 注册：仅用户本人在控制台触发；注册成功后顺序执行（拉模型 → 领新手任务 → 签到），不并发轰炸。
- 签到：每天一次；失败记录原因并节流；网关守护线程每小时才检查一轮（每轮重读配置）。
- 登录：密码登录失败直接返回上游文案，不自动循环重试；不保存密码（Loomy 只存 session；需要密码时由用户再次输入或走短信/设密）。

## 5. 隐私与凭据

- `accounts.json` 权限 0600；`config.json` 不含任何 token；`.gitignore` 排除 `accounts.json`、`logs/`、`run/`。
- 控制台/`/health`/`/api/status` 只返回掩码（`…后4位`）与状态，不回显完整凭据。
- 日志只记 `model/status/latency/tokens/upstream_model/note(账号名)`，不记请求头、密码、验证码、完整请求体。
- 所有服务只监听 `127.0.0.1`；不向任何第三方发送数据。
