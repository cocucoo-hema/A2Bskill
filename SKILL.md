---
name: model-bridge
description: 把用户自己的模型平台账号（A 端，如 Loomy / Qwen Code / Kimi / iFlow / 智谱 GLM / Trae CN / 千问办公 / DuMate / ZCode）的额度，通过一个本机 OpenAI 兼容网关 + 本地控制台，桥接进用户正在用的智能体（B 端，如 WorkBuddy / OpenCode / dsh / 豆包工作）。当用户说「把 X 平台的模型接到 Y 里」「用自己的账号给 WorkBuddy/dsh 供模型」「搭一个本地模型网关/中转」「把 Loomy 接到 dsh」「没有 API Key，想用网页/客户端账号跑智能体」时使用本 skill。产出是一个零依赖、可常驻、带控制台与冒烟测试的本地项目，并完成 B 端配置写入与防静默回落验证。
agent_created: true
---

# Model Bridge（模型桥接）

> **文档分工**：本文件是编排骨架（触发条件、7 步流程、红线、资源索引）；按步骤需要细节时再读对应 `references/`（A 端 / B 端 / 搭建标准 / 风控 / 交付规范），最终用户拿到的是项目内渲染好的《使用说明.md》。不必一次读完所有文件。

## 这个 skill 做什么

把「**A 端账号额度** → **本机 OpenAI 兼容网关** → **B 端智能体**」这条链路，按一套已验证的工程标准现场搭出来，并配一个本地控制台让用户自己完成登录/注册/签到/写配置/验证；**部署完成后必须交付一份用户可直接上手的使用说明**。

- **A 端**（额度来源）：如 Loomy（讯飞）、Qwen Code / 千问、Kimi、iFlow、智谱 GLM / ZCode、Trae CN 等。Loomy 有**已真机验证**的完整适配器（密码/短信登录、手机号一键注册、设置密码、额度、每日签到、新手任务）；Qwen / Kimi / iFlow / 智谱 / Trae 有**参考开源桥移植的参考适配器**（待真机核实，见 `references/a-end.md` §6）。
- **B 端**（用模型的智能体）：WorkBuddy、OpenCode、dsh（DeepSeek Harness）自动写入；豆包工作等 GUI 型给出手动步骤。
- **不写死平台**：A 端由 `mb/providers.py` 适配器 + `config.json` 决定，B 端由 `mb/agents.py` 写入器决定。换端只改这两个文件。

## 何时触发

- 「把 Loomy 的模型接到 dsh / WorkBuddy / OpenCode」
- 「用我的某平台账号给智能体供模型，没有官方 API Key」
- 「搭个本地模型网关 / 中转 / 代理，给我自己的 agent 用」
- 「多账号轮换、自动签到、手机号注册领额度，再接到智能体」

## 交互流程（7 步，少问多做）

原则：**能从上下文/本机探测推断的就不问；必须用户决定的才问，且每次只问一件事并给默认选项。**

### Step 1 明确模型（必问，除非用户已说）
问用户想用哪些模型（如 DeepSeek / GLM / Kimi / Qwen / Spark / MiniMax）。若用户已点名模型或场景（如「Loomy 接到 dsh」），直接进入 Step 2，不再确认。

### Step 2 定 A 端（默认推荐，不反复问）
- 用户已指定 A 端 → 用 `references/model-matrix.md` 核对模型覆盖，最终以该 A 端 `GET /models` 实测为准。
- 未指定 → 默认推荐 **Loomy**（已实测：手机号可注册、有密码/短信登录、有额度和每日签到、OpenAI 兼容网关、支持多账号池）。只有用户明确不选 Loomy 或模型不覆盖时，才按 `references/a-end.md` 选内置参考适配器（Qwen / Kimi / iFlow / 智谱 / Trae）或现场探测其他平台。
- 用户要 Claude/GPT/Gemini：直说国内 A 端基本没有，请其在「换国产模型」和「自备海外账号/API」之间选。

### Step 3 定 B 端（优先自动探测，不先问）
先探测本机（只读）：`~/.dsh/profiles/*/cordis.patch.yml`（dsh）、`~/.workbuddy/`（WorkBuddy）、`~/.config/opencode/`（OpenCode）。
- 探测到 1 个 → 默认就是它，直接写。
- 探测到多个 → 默认写全部已安装的（控制台可逐个写入/移除），汇报时列出每个写到哪。
- 一个都没探测到 → 问用户用哪个智能体（给 WorkBuddy / dsh / OpenCode / 豆包 选项），并说明手动型也能接。
- 用户已说「接到 dsh/WorkBuddy/…」→ 直接用它。

### Step 4 搭建并启动（agent 执行，不问）
```bash
# 在 skill 目录下执行；--dir 默认 ~/model-bridge（已有项目就复用/先问是否覆盖）
python3 scripts/scaffold_bridge.py --dir ~/model-bridge \
    --platform loomy --label Loomy            # 自动选空闲端口，写 config.json
cd ~/model-bridge
python3 -m unittest discover -s tests -t .    # 自检必须全绿
python3 service.py start --no-open            # 后台常驻：网关 + 控制台
```
- `--platform loomy` 时 Loomy 适配器（`mb/loomy.py`）已内置，登录/注册/设密/签到/新手任务开箱可用，`auto_checkin` 默认开启。
- 其他内置参考适配器：`--platform qwen|kimi`（设备码 OAuth 登录 + 自动续期）、`--platform iflow|zcode|trae`（粘贴 API Key / 网关 Key），脚手架自动预填 `base_url` 与标签。四类参考适配器移植自开源桥接软件，**未真机验证**，现场须按 `references/a-end.md` §2 探测并用 `verify_bridge.py` 确认后再交付。
- 未内置的平台：按 `references/a-end.md` 探测接口，在 `mb/providers.py`（或新建 `mb/<platform>.py`）加适配器并在 `make_provider` 注册；不确定的接口先实测再写。
- 启动后把控制台地址告诉用户：`http://127.0.0.1:<console_port>/`。**凭据/验证码/密码一律由用户自己在控制台里填**，agent 不索要、不代填。

### Step 5 让用户完成登录/注册（控制台，能力按需显示）
控制台只按 `provider.capabilities()` 显示入口：设备码登录（Qwen / Kimi）、密码/短信登录与一键注册（Loomy）、或「粘贴凭据」（iFlow / 智谱 / Trae 等）。账号池支持多本人账号轮换/钉选；签到与节流规则见 `references/build-standards.md` §3.5.1、Loomy 注册与短信规避见 `references/a-end.md` §4。**凭据/验证码/密码一律由用户自己在控制台填，agent 不索要、不代填。**

### Step 6 写 B 端 + 验证（agent 或控制台完成）
- 控制台 ③ 选智能体 → 勾选模型 → 「写入所选模型」：先备份、只增改指向本桥的条目；dsh 写 `cordis.patch.yml` 的 `# >>> model-bridge (managed) >>>` 标记块，**下一个请求生效**。各 B 端路径与写入原则见 `references/b-end.md`。也可调用控制台 API `POST /api/agents/apply {"agent":"dsh","models":[...]}`。
- 控制台 ④「发送测试消息」或：
```bash
python3 <skill 目录>/scripts/verify_bridge.py --base-url http://127.0.0.1:<gw_port> --model <模型>
```
  必须 `model_match: exact`；不一致 = 上游静默回落，如实告知并换模型/换 A 端，**不得说成功**。
- 最后核对：`GET /health` 的 `accounts_total/accounts_usable`、`/v1/models` 与 A 端一致、流式 `[DONE]` 正常、日志无凭据、重启服务后仍可用。

### Step 7 交付使用说明（必做，不可只说「弄好了」）
- 脚手架已把 `assets/bridge-template/使用说明.md` 渲染到项目目录（填好端口、平台名、上游地址）；按 `GET /api/status` 的 `capabilities` 与实际写入的 B 端**裁剪掉不适用段落**（规则见 `references/delivery.md`），确保文档按钮与控制台一致。
- 在对话里给出一份简短交付摘要：控制台地址、网关地址、项目目录与《使用说明.md》路径、账号池里用户要做的第一步（登录/注册/粘贴凭据）、已写入的 B 端与备份路径、验证结论、`service.py` 常用命令、日志位置。
- 交付前逐项核对 `references/delivery.md` §3 的自检清单；凭据/验证码只由用户自己在控制台填，对话与文档里不出现完整凭据。

## 搭建标准（必须全部满足）

完整清单见 `references/build-standards.md`（含架构、风控参数、故障分类、控制台 API、验收清单）。核心底线：

- **纯标准库 + 127.0.0.1**：Python 3.9+ 零依赖；`accounts.json` 0600；日志/控制台/对话不出现完整 token、密码、验证码。
- **每账号独立风控守卫**：并发/间隔/RPM/排队上限，429 指数退避 + 抖动，402 冷却换号，401/403 标记失效并跳过，连接失败换号；账号池 `balance|round_robin|lru` + 钉选 + mtime 跨进程同步。
- **能力驱动 + 礼貌节流**：设备码/密码/短信/注册/续期/签到只在 `capabilities()` 声明支持时启用；短信 60s 冷却、验证码会话 10 分钟并绑定设备身份；签到拒绝记原因并 30 分钟节流，可手动强制重试。
- **B 端写入与常驻**：先读后写、先备份、只动指向本桥的条目、原子写、可移除、写后回读；dsh 用 `# >>> model-bridge (managed) >>>` 标记块、`api: openai-completions`、省略 `apiKeyEnv`；`service.py` 新会话常驻并清洗环境变量。
- **测试**：`tests/test_smoke.py` 覆盖多账号轮换/401/402/429 换号与退避、静默回落不改写、签到节流、dsh 写入幂等、Loomy RSA/签名/信封、新参考适配器与设备码登录流程。交付前必须全绿。

## 红线（不可越界）

- 只接**用户本人**的账号；不批量注册、不买卖账号、不做撞库/接码平台。
- 密码、验证码、token **只由用户在控制台输入**；agent 不在对话里索要或回显，不写进代码/日志/README/git。
- 不做自动刷量、不绕过平台付费或验证码/风控机制；只做**礼貌节流**（并发/间隔/RPM/退避/冷却）保护用户账号。
- 静默回落必须检测并如实报告；不把不一致说成成功，不伪造 `/health`、额度或验证结果。
- 没实测过的接口不写进适配器，不向用户声称「已接通」。

## 资源索引

| 路径 | 何时读 / 怎么用 |
|---|---|
| `scripts/scaffold_bridge.py` | Step 4 生成项目（`--platform loomy/qwen/kimi/iflow/zcode/trae` 预填配置与端口） |
| `scripts/verify_bridge.py` | Step 6 验证（OpenAI 协议，`--list` 列模型，exit 2 = 静默回落） |
| `references/model-matrix.md` | Step 1-2 选 A 端、防静默回落说明 |
| `references/a-end.md` | A 端清单、现场探测 5 步、适配器契约、Loomy 接口细节（含 RSA/签名/注册/签到/验证码规避）、参考适配器接口细节（§6） |
| `references/b-end.md` | B 端清单与写入十原则、dsh YAML 示例、新 writer 模板 |
| `references/build-standards.md` | 架构、风控、故障分类、控制台 API、验收清单 |
| `references/risk-control.md` | 开源网关风控参考（CLIProxyAPI / LiteLLM / New API）与账号池策略 |
| `references/delivery.md` | Step 7 交付规范：按能力裁剪使用说明、对话交付摘要模板、交付前自检清单 |
| `assets/bridge-template/使用说明.md` | 面向最终用户的上手说明模板（脚手架渲染为项目内《使用说明.md》，含控制台/网关地址、4 步上手、日常功能、服务管理、故障排查、安全边界） |
| `assets/bridge-template/` | 项目模板（`mb/loomy.py`、`mb/qwen.py`、`mb/kimi.py`、`mb/iflow.py`、`mb/zcode.py`、`mb/trae.py`、`mb/oauth.py`、`mb/checkin.py`、`mb/gateway.py`、`mb/console.py`、`mb/agents.py`、`tests/`） |

## 快速自检

```bash
# 1) 模板测试（不联网）
cd assets/bridge-template && python3 -m unittest discover -s tests -t .
# 2) 脚手架 → 项目内测试
python3 scripts/scaffold_bridge.py --dir /tmp/mb-check --platform loomy --force
cd /tmp/mb-check && python3 -m unittest discover -s tests -t .
```
