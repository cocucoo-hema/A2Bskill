# model-bridge · {{PLATFORM_LABEL}}

把你自己的 **{{PLATFORM_LABEL}}** 账号里的模型额度，通过一个本地网关接进你正在用的智能体。
全部零依赖（纯 Python 标准库），凭据只保存在本机。

## 启动

```bash
python3 service.py start          # 后台启动网关 + 控制台，关掉终端也不停
python3 service.py status         # 查看状态
python3 service.py stop           # 停止
```

启动后打开控制台：<http://127.0.0.1:{{CONSOLE_PORT}}/>
**第一次使用请先读项目目录里的《使用说明.md》**（4 步上手、日常功能、故障排查）；本文档偏工程结构与配置说明。

网关地址（OpenAI 兼容）：`http://127.0.0.1:{{GATEWAY_PORT}}/v1`

## 控制台里做四件事

1. **登录上游**：支持设备码登录的平台（Qwen / Kimi）点「设备码登录」，在浏览器完成授权后点「完成设备码登录」；
   支持密码/短信的平台（如 Loomy）可直接「密码登录 / 短信登录 / 手机号一键注册 / 设置密码」；
   其他平台到官网或客户端登录后，把凭据（token / session / API Key）粘贴进控制台，点「保存并校验」。
   多个账号会自动组成**账号池**，可钉选主账号、切换轮换策略（按余额 / 轮询 / 最久未用）、删除单个账号。
2. **选模型**：控制台会从上游实时拉 `/models`，勾选要用的模型。
3. **写入智能体**：选择你的智能体（WorkBuddy / OpenCode / dsh / 豆包工作），一键写入配置并自动备份原文件。
4. **验证**：发一条测试消息，核对返回的 `model` 字段与请求一致。

如果平台支持每日奖励，控制台可开关「自动每日签到」并查看每个账号的签到状态/不可领原因；
一键注册后会自动领取新手任务奖励（如 Loomy 的 8 项任务）并签到。

## 目录

| 文件 | 作用 |
|---|---|
| `bridge.py` | 入口：`gateway`（网关）/ `console`（控制台）/ `start|stop|restart|status` |
| `service.py` | 后台常驻管理（PID 在 `run/`，日志在 `logs/`） |
| `mb/providers.py` | A 端适配器接口 + 工厂（换平台加一个子类） |
| `mb/loomy.py` | Loomy 适配器（RSA 登录 / 短信注册 / 签到 / 额度 / 新手任务，纯标准库，已真机验证） |
| `mb/qwen.py` / `mb/kimi.py` | OAuth 设备码登录参考适配器（移植自开源桥，待真机核实） |
| `mb/iflow.py` / `mb/zcode.py` / `mb/trae.py` | OpenAI 兼容 API Key 参考适配器（待真机核实） |
| `mb/oauth.py` | OAuth2 设备码/PKCE 公共工具（纯标准库） |
| `mb/checkin.py` | 每日签到执行与节流（拒绝原因持久化，默认 30 分钟内不自动重试） |
| `mb/agents.py` | B 端写入器（WorkBuddy / OpenCode / dsh 自动，豆包手动） |
| `mb/gateway.py` | OpenAI 兼容网关：鉴权、账号池路由、风控节流、故障分类/换号、日志 |
| `mb/guard.py` | 防风控守卫：并发 / 间隔 / 每分钟上限 / 429 退避 |
| `mb/console.py` | 本地控制台页面与 API（账号池、登录/注册、签到、写 B 端、验证） |
| `mb/store.py` | 本机账号池存储（`accounts.json`，0600 权限） |
| `mb/config.py` | 配置默认值 |
| `tests/test_smoke.py` | 自带冒烟测试（假上游，不联网）：`python3 -m unittest discover -s tests -t .` |

## 配置

`config.json`：

- `upstream.base_url`：{{PLATFORM_LABEL}} 的 API 地址（当前 `{{BASE_URL}}`）
- `upstream.auth`：`bearer` / `header` / `none`，以及 `auth_header`、`auth_prefix`、`extra_headers`
- `guard.*`：防风控节流参数（0 表示关闭对应限制）
- `strategy`：账号池轮换策略 `balance` / `round_robin` / `lru`；`quota_cooldown_seconds`：402 后冷却时长
- `auto_checkin`：自动每日签到；`checkin_retry_seconds`：签到被拒后的重试间隔
- `gateway_api_key`：给网关设一个本地访问 Key（留空 = 仅本机免 Key）

## 注意

- `config.json`、`accounts.json`、`logs/`、`run/` 都不要提交到 git（已写进 `.gitignore`）。
- 凭据只在本机使用；请只接入你自己的账号，合理使用额度。
