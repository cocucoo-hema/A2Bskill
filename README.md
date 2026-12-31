# model-bridge（模型桥接 Skill）

把用户自己的模型平台账号额度（**A 端**）通过本机 OpenAI 兼容网关 + 本地控制台，桥接到正在用的智能体（**B 端**）。

> 链路：**A 端账号额度 → 本机 OpenAI 兼容网关（仅监听 127.0.0.1）→ B 端智能体**
>
> 产出是一个零第三方 Python 依赖、可常驻、带控制台与冒烟测试的本地项目，并附带一份用户可直接上手的使用说明。

## 快速安装

### 作为 Skill 使用（按你用的智能体选一行）

```bash
# WorkBuddy
git clone https://github.com/cocucoo-hema/A2Bskill.git ~/.workbuddy/skills/model-bridge

# dsh（DeepSeek Harness，全局）
git clone https://github.com/cocucoo-hema/A2Bskill.git ~/.dsh/skills/model-bridge

# OpenCode（全局）
git clone https://github.com/cocucoo-hema/A2Bskill.git ~/.config/opencode/skills/model-bridge

# 多个智能体共用一份（dsh / OpenCode 都认这个目录）
git clone https://github.com/cocucoo-hema/A2Bskill.git ~/.agents/skills/model-bridge
```

不用 git 也行：GitHub 页面 Code → Download ZIP，解压到上面对应的 `model-bridge/` 目录即可。豆包工作没有本地 skill 目录，把本仓库的 `SKILL.md` 内容发给它、让它照着做，或者用下面的脚手架自建。

安装后，在对话里直接说「把 Loomy 的模型接到 dsh」或「用我的某平台账号给 WorkBuddy 供模型」即可触发。

### 不用 Skill，直接用脚手架自建

```bash
python3 scripts/scaffold_bridge.py --dir ~/model-bridge --platform loomy --label Loomy
cd ~/model-bridge
python3 -m unittest discover -s tests -t .   # 32 项离线自检
python3 service.py start --no-open           # 启动网关 + 控制台
```

打开控制台（启动时输出地址，默认 `http://127.0.0.1:<console_port>/`），在页面里登录/注册、选模型、写入 B 端配置并验证即可。

## 支持范围

| 角色 | 支持 | 验证状态 |
| --- | --- | --- |
| A 端（已真机实测） | **Loomy（讯飞）**：密码/短信登录、手机号一键注册与验证码规避、设置密码、额度查询、每日签到、新手任务、多账号池 | 已真机验证 |
| A 端（参考适配器） | Qwen Code、Kimi、iFlow 心流、智谱 GLM / ZCode、Trae CN（经本机 trae2api） | 移植自开源桥接实现，**离线测试通过、待真机核实**；现场需探测并用 `verify_bridge.py` 确认 |
| A 端（可扩展） | 任意 OpenAI 兼容上游，或按 `references/a-end.md` 现场新增适配器 | 按需 |
| B 端 | WorkBuddy、OpenCode、dsh（DeepSeek Harness）自动写入；豆包工作等 GUI 型给出手动步骤 | 已验证 |

网关只提供 **OpenAI 兼容协议**（`/v1/chat/completions`、`/v1/models`）。

## 主要能力

- **多账号池**：按策略轮换 / 钉选；401/402/429 自动分类与换号退避。
- **登录与注册**：控制台按 A 端能力动态显示入口（密码登录、短信登录、手机号一键注册、设备码 OAuth、粘贴 API Key）。**凭据、密码、验证码一律由用户本人在控制台填写。**
- **自动签到与自动续期**：签到 keeper 与 OAuth token 临近过期自动刷新。
- **防静默回落验证**：`scripts/verify_bridge.py` 逐项核对请求模型与响应模型是否一致，避免「请求了 A 却偷偷返回 B」。
- **完整交付**：部署完成后agent 按 `references/delivery.md` 裁剪并交付项目内《使用说明.md》。

## 目录结构

```text
.
├── SKILL.md                        # skill 编排骨架（触发条件、7 步流程、红线、资源索引）
├── references/                     # 按步骤配合读取的细节文档
│   ├── a-end.md                    # A 端清单、接口探测、适配器契约、参考适配器细节
│   ├── b-end.md                    # B 端清单、写入十原则、配置示例
│   ├── build-standards.md          # 工程架构、风控、控制台 API、验收清单
│   ├── delivery.md                 # 交付使用说明规范与自检清单
│   ├── model-matrix.md             # 模型 ↔ A 端选型与静默回落说明
│   └── risk-control.md             # 开源网关风控参考与账号池策略
├── scripts/
│   ├── scaffold_bridge.py          # 脚手架：生成项目、配置与《使用说明.md》
│   └── verify_bridge.py            # 端到端验证（防静默回落）
└── assets/bridge-template/         # 零依赖 Python 标准库网关模板
    ├── bridge.py / service.py
    ├── 使用说明.md / README.md
    ├── tests/test_smoke.py         # 32 项离线冒烟测试
    └── mb/                         # providers、loomy、qwen、kimi、iflow、zcode、
                                    # trae、oauth、gateway、console、agents、store …
```

## 安全边界

- 网关与控制台只监听 `127.0.0.1`，不对外开放端口。
- 账号凭据保存在生成项目内的 `accounts.json`（权限 0600），仓库不包含任何真实账号凭据、配置或日志。
- 仅用于桥接**用户自己合法持有**的模型平台账号额度；请遵守各平台服务条款，控制请求频率，不用于批量滥用。

## 自检

```bash
python3 <skill-creator>/scripts/quick_validate.py .
python3 -m unittest discover -s assets/bridge-template/tests -v
```
