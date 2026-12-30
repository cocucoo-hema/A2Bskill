# B 端清单（用模型的 agent）与配置写入方法

B 端 = 用户平时干活的那个智能体。目标：把「Base URL + API Key + 模型名」三样，用**备份 + 只改自己的条目**的方式写进 B 端配置，其它服务商一律不动。

## 1. 清单与写入方式

| Agent | 控制台能否自动写 | 配置文件 / 入口 | 写入内容 | 生效方式 |
|---|---|---|---|---|
| WorkBuddy | ✅ 自动 | `~/.workbuddy/models.json`（数组，可带 `{"models":[...]}` 包装） | 每个模型一条：`id` / `name`（`平台 · 模型`）/ `vendor:"Custom"` / `url:"http://127.0.0.1:<网关端口>/v1"` / `apiKey` / `supportsToolCall:true` / `supportsImages:false` / `supportsReasoning:false` | 保存即被 `fs.watch` 热加载；没出现就重启一次 WorkBuddy |
| OpenCode | ✅ 自动 | `~/.config/opencode/opencode.json`（Windows：`%USERPROFILE%\.config\opencode\`） | `provider["model-bridge"] = {npm:"@ai-sdk/openai-compatible", name, options:{baseURL, apiKey}, models:{id:{name}}}` | 新开会话；`opencode models` 可核对 |
| dsh（DeepSeek Harness） | ✅ 自动 | `~/.dsh/profiles/desktop/cordis.patch.yml`（找不到 desktop 就取 `profiles/*/cordis.patch.yml` 第一个） | 在文件末尾追加 `# >>> model-bridge (managed) >>>` 标记块：顶层 `- insert:` 一条 `@deepseek-ai/dsh-llm-pi-ai/provider`，`provider: model-bridge`、`api: openai-completions`、`baseURL: http://127.0.0.1:<端口>/v1`、`models` 列表；**省略 `apiKeyEnv`**（本机网关免 Key） | 配置按请求解析，**下一个请求生效，无需重启**；在模型选择器里选「Model Bridge」 |
| 豆包工作 | ❌ 手动（界面填写） | 桌面端 → 切「本地电脑模式」→ 设置 → 模型服务/自定义模型 | 填入 Base URL（`.../v1`）、API Key、模型名 | **必须本地电脑模式**；云电脑沙箱会被回收，配置不保留 |

> 路径与字段可能随版本变化（标 ⚠️ 的都要先看本机实际文件再动手）。给用户报告时写清「写到哪个文件、备份在哪」。

## 2. 写入十原则（每个 writer 都要满足）

1. **先读后写**：目标文件已存在就先解析；不是合法 JSON 就中止并告诉用户，不覆盖。
2. **先备份**：`<文件>.bak-YYYYmmdd-HHMMSS`，把备份路径报告到控制台。
3. **只动自己的**：按 URL 前缀（`http://127.0.0.1:<端口>/v1`）识别本桥的条目，只增改它们；其它 provider / 模型一个字节都不改。
4. **原子写**：写临时文件 → `fsync` → `os.replace`，避免写一半被读到。
5. **保留原格式**：缩进 2 格、`ensure_ascii=False`、结尾换行；不要重排其它键。
6. **不删用户手写内容**：同 URL 的旧条目可以替换为本桥的新条目；用户手改过的 `apiKey` 若与新值不同，以本次写入为准（这是本轮明确操作）但保留备份。
7. **可移除**：提供 `remove`，只删本桥条目。
8. **写后回读**：写完重新读一遍确认条目在，再把路径回报。
9. **缺客户端不假装成功**：若目标客户端明显没装（配置目录不存在且用户说没装），提醒用户先装或改用「手动」方式。
10. **密钥不外泄**：控制台/日志只显示掩码或"已写入"，不回显完整 key。

## 3. 手动型 B 端的引导话术

给用户的内容 = **要粘贴的字段** + **步骤**，例如豆包工作：

```
Base URL : http://127.0.0.1:17890/v1
API Key  : （你的网关 Key，未设置就填 local）
模型名   : deepseek-v4-flash, glm-4.6

1. 打开「豆包工作」桌面端，切到「本地电脑模式」（云电脑沙箱会被回收，配置不保留）
2. 设置 → 模型服务 / 自定义模型 → 新增自定义服务商
3. 填入上面的 Base URL、API Key、模型名并保存
4. 新建对话选对应模型，发一条消息验证
```

dsh 已内置自动写入器（`mb/agents.py::DshWriter`）：它会在 `cordis.patch.yml` 末尾维护一个标记块，重写时只替换块内内容、移除时只删该块，用户原有的 patch 条目一个字节不动。写入后的块长这样：

```yaml
# >>> model-bridge (managed) >>>
- insert:
    - id: llm-pi-ai-model-bridge
      name: '@deepseek-ai/dsh-llm-pi-ai/provider'
      config:
        provider: model-bridge
        displayName: "Model Bridge · Loomy"
        api: openai-completions
        baseURL: "http://127.0.0.1:17890/v1"
        models:
          - id: "deepseek-v4-flash-0731"
# <<< model-bridge (managed) <<<
```

要点：dsh 的 profile 是 cordis YAML patch 层（顶层数组）；新增 provider 用 `- insert:` 块；`apiKeyEnv` 省略即「configured-but-keyless」；无需重启，下一个请求生效。若本机 dsh 目录不存在，`DshWriter` 会报错并提示先安装/启动一次 dsh 或改用手动方式。

其它 GUI 型 B 端（如豆包工作）仍按 §3 的手动话术给字段+步骤；若拿不准某个新 B 端的配置结构，把原文件贴给 agent，按 §2 的原则补一个 writer 到 `mb/agents.py`（加一个类 + 注册进 `AGENTS` 即可，控制台无需改）。

## 4. 加一个新的自动写入器（换 B 端流程不变）

在 `mb/agents.py` 里仿照 `WorkBuddyWriter` 写一个类：

```python
class MyAgentWriter:
    id = "my-agent"; label = "My Agent"; kind = "auto"

    def __init__(self): self.path = Path.home() / ".my-agent" / "config.json"
    def installed(self, base_url): ...            # 返回本桥已写入的模型 id 列表（给控制台打 ✓）
    def apply(self, *, models, base_url, api_key, platform_label): ...
    def remove(self, *, base_url): ...
```

再把实例加进 `AGENTS`。控制台会自动列出、写前备份、写后回报路径。
