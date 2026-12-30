# A 端清单（额度来源）与接入方法

A 端 = 提供模型额度的平台。选 A 端只看两件事：**有没有用户要的模型**、**用户能不能拿到账号**。
访问本文件时，按用户已选的模型来查表（模型覆盖见 `model-matrix.md`）。

## 1. 平台清单

| 平台（运营方） | 能否直接注册 | 登录方式 | 接入形态（接到桥里之前需现场核实） |
|---|---|---|---|
| Loomy（讯飞） | ✅ 手机号验证码直接开号 | 手机号+密码 / 短信验证码 | **已验证（内置适配器 `mb/loomy.py`）**：OpenAI 兼容网关 + 账号服务 + 积分/签到服务；支持密码登录、短信登录、一键注册、设置密码、额度、每日签到、新手任务、多账号池 |
| Qwen Code / 千问（阿里） | ✅ 通义千问账号 | OAuth 设备码（浏览器授权） | **参考适配器 `mb/qwen.py`（移植自 AIClient-2-API / CLIProxyAPI，待真机核实）**：设备码登录 + `renew` 自动续期；OpenAI 兼容 `https://portal.qwen.ai/v1`，请求头带 `X-DashScope-*` |
| Kimi（月之暗面） | ✅ kimi.com 账号 | OAuth 设备码（浏览器授权） | **参考适配器 `mb/kimi.py`（移植自 CLIProxyAPI，待真机核实）**：设备码登录 + `renew` 自动续期；`https://api.kimi.com/coding/v1`，带 `X-Msh-*` 设备头 |
| iFlow 心流 | ✅ 手机号验证码 | 官网「个人信息」生成 API Key | **参考适配器 `mb/iflow.py`（待真机核实）**：OpenAI 兼容 `https://apis.iflow.cn/v1` + `User-Agent: iFlow-Cli`；粘贴 API Key（OAuth 授权码回调需本地端口，本桥不承接，改由官网取 Key） |
| 智谱 GLM / ZCode | ⚠️ 需 Z.ai / BigModel 账号 | 控制台生成 API Key | **参考适配器 `mb/zcode.py`（待真机核实）**：OpenAI 兼容 `https://open.bigmodel.cn/api/paas/v4`，粘贴 API Key |
| Trae CN（字节） | ✅ 手机号验证码注册 | 手机号 / 抖音 / 飞书 | **参考适配器 `mb/trae.py`（待真机核实）**：原生协议私有且多变，不臆造；接在本机 trae2api 系桥的 OpenAI 兼容端点后（默认 `http://127.0.0.1:7864/v1`），粘贴其 `TW2A_API_KEY` |
| DuMate 百度搭子 | ✅ 手机号一键注册 | 百度账号 / 手机号验证码 | 待核实（无已核实开源桥实现，按 §2 探测） |
| 商汤小浣熊 | ✅ 手机号短信 / 微信扫码 | 官方登录页授权 | 待核实（按 §2 探测） |
| WorkBuddy（腾讯） | ❌ 需已有腾讯系账号 | 微信扫码 / 手机号验证码登录 | 待核实 |
| Qoder CN（阿里） | ⚠️ 阿里云账号 / 邮箱 / GitHub | 设备授权登录 | 待核实（CLIProxyAPI 分支有设备码 OAuth，未核实） |
| 有道龙虾 | ⚠️ 官方登录页 | OAuth 回跳 | 待核实 |
| CodeArts（华为）/ WPS 灵犀 | 待核实 | 账号登录 | 待核实 |

**判断逻辑（Step 2 照做）**

1. 用户已指定 A 端：核对它是否覆盖用户要的模型（查 `model-matrix.md`，**最终以该 A 端 `/models` 实际返回为准**）。不覆盖就明说缺哪个模型，并给出覆盖该模型的替代 A 端。
2. 用户没指定：默认推荐 **Loomy**（覆盖广、已验证、可手机号注册、有签到与新手奖励、内置适配器）。用户明确排除 Loomy 时，按「能手机号直接注册 > 接入形态最省事（已验证 > 设备码 OAuth > OpenAI 兼容 + API Key > 需抓包适配）」挑选。
3. 只能经已有账号登录的平台（❌ / ⚠️）：先问用户「有没有这个平台的账号」；没有就推荐换能直接注册的 A 端，或等用户注册好再继续。
4. 用户点名要 Claude / GPT / Gemini：国内 A 端基本没有 → 先向用户说明，再请他在「改用国产模型」和「自备海外账号/官方 API」之间选。

> **验证程度红线**：只有 Loomy 是本机真机实测过的；`mb/qwen.py`、`mb/kimi.py`、`mb/iflow.py`、`mb/zcode.py`、`mb/trae.py` 是**参考开源桥接软件移植的参考适配器**，接口与字段名来自开源实现，仅做了离线单元测试，**未在本机真机验证**。现场接入这类平台时，先按 §2 探测并跑 `verify_bridge.py` 验证，通过后再向用户声称「已接通」。

## 2. 摸清一个 A 端怎么接（现场探测，5 步）

不要猜接口。对没验证过的 A 端，按顺序做，每步有结论再往下：

1. **看官方有没有给 API**：控制台/文档里若给出 Base URL + API Key（OpenAI 兼容），直接走 `upstream.auth = bearer`，让用户在控制台粘贴 Key 即可，不用登录页。
2. **看官方客户端怎么说话**：桌面端多为 Electron —— 配置/安装包的 `app.asar`、`resources/` 里的 JS/JSON 能看到 base URL、请求头、模型列表路径、额度接口；网页端可用浏览器开发者工具看 XHR。只读、只观察。
3. **确认三件事并记下来**：
   - `base_url`（如 `https://xxx/api/v1`）与 `models` / `chat/completions` 路径；
   - 鉴权头：单 `Authorization: Bearer <token>`，还是自定义头（如 `token:`）、多带一个必填头（如 `traceparent`）；
   - 登录态从哪来：网页 cookie、localStorage 里的 token、还是短信/密码登录接口返回的 session；有效期多久。
4. **curl 验证**：先 `GET {base}/models` 看模型列表；再发一条非流式 chat（max_tokens 小、问题短）；再试流式。用用户**自己的账号**、低频。
5. **把结论写进代码**：填入 `config.json` 的 `upstream`，需要特殊头/额度/登录/签到接口就在 `mb/providers.py`（或新建 `mb/<platform>.py`）加一个适配器（见 §3）。没验证过的接口不要写进代码，也不要告诉用户"已接通"。

## 3. 适配器契约（`mb/providers.py`）

网关和控制台只调用这些钩子。换 A 端 = 加一个 `Provider` 子类 + 在 `make_provider` 注册（多数平台只改 `config.json` 的 `upstream` 就够）。

| 钩子 | 何时覆写 | 返回/行为 |
|---|---|---|
| `auth_headers(account)` | 鉴权不是标准 `Bearer`，或需要多个头 | 返回请求头 dict |
| `fetch_models(account)` | 模型列表不在 `/models` 或返回结构不同 | `[{id, object, owned_by}]`；401/403 抛 `AuthExpired` |
| `fetch_quota(account)` | 平台有额度接口 | 小 JSON（余额等）或 `None` |
| `renew(account)` | 凭据能在过期前自动续 | 原地更新 `account.token` 返回 `True`；默认 `False` |
| `capabilities()` | 控制台能力开关 | `{device_login, password_login, sms_login, register, set_password, checkin}`，默认全 `False` |
| `start_device_login()` / `poll_device_login(device_code, code_verifier)` | OAuth 设备码登录（Qwen / Kimi） | start → `{auth_url, user_code, device_code, code_verifier, expires_in, interval}`；poll → `{token, label, name, identity}` |
| `prepare_chat(payload)` | 上游 chat 载荷不是标准 OpenAI 形状时 | 返回 `(改写后的请求体 dict, 额外请求头 dict)`；默认原样透传 |
| `parse_chat(obj, model)` | 上游非流式响应信封不同 | 返回 OpenAI 形状 dict（含 `choices`）；默认原样透传 |
| `renew(account)` | 凭据能在过期前自动续 | 原地更新 `account.token` 返回 `True`；默认 `False`。网关在临近过期（剩余 <300s）时自动调用，并持久化 |
| `login_password(phone, password)` | 有密码登录接口 | `{"token", "label", "name", "identity"}` |
| `send_sms(purpose, phone, identity=None)` | 有短信接口 | `{"msgid", "identity"}`；`purpose ∈ login/register/set_password` |
| `submit_sms(purpose, phone, code, msgid, password="", identity=None)` | 校验验证码/注册/设密 | 同上；注册与设密需带 `password` |
| `checkin(account)` | 有每日签到/奖励 | `{"ok","claimed","status","amount","business_date","error","quota"?}`；不因「暂不可领」抛异常 |
| `post_register(account)` | 注册后领新手奖励 | `{"claimed_points", ...}`，best effort |

**示例：Loomy 适配器（完整实现在模板 `mb/loomy.py`，已实测）**

```python
class LoomyProvider(Provider):
    name = "loomy"

    def auth_headers(self, account):
        headers = super().auth_headers(account)      # Authorization: Bearer <session>
        headers["token"] = account.token             # 同一凭据的第二种头名
        headers["traceparent"] = ("00-" + uuid.uuid4().hex + "-"
                                  + uuid.uuid4().hex[:16] + "-01")   # 不带会一直挂到超时
        headers["loomy-version"] = str(self.cfg.get("loomy_version") or "0.9.38")
        return headers

    def fetch_quota(self, account):
        status, _h, obj = net.request_json(
            "GET", self._base() + "/points/records?record_type=all&page_no=1&page_size=1",
            headers=self.auth_headers(account), timeout=15)
        data = (obj or {}).get("data") or {}
        return {"balance": data.get("balance"),
                "daily_balance": data.get("dailyBalance"),
                "available": data.get("availableBalance")}
```

对应 `config.json`：`upstream.base_url = "https://loomyad.xunfei.cn/api/v1"`，`auth = "bearer"`，
`models_path = "/models"`，`chat_path = "/chat/completions"`，`session_ttl_days = 14`。

## 4. Loomy 平台接口细节（写/改适配器时看）

三个服务，全部 HTTPS + JSON：

| 服务 | base | 用途 |
|---|---|---|
| 模型网关 | `https://loomyad.xunfei.cn/api/v1` | `/models`、`/chat/completions`、`/points/records?...`（额度）、`/onboarding/tasks*`（新手任务） |
| 账号服务 | `https://account.xfinfr.com` | 登录/注册/设密/短信，HMAC-SHA1 签名 |
| 积分/签到 | `https://loomy.xunfei.cn` | `GET /api/workspace/auth/points-summary`、`POST /api/workspace/points/daily-check-in` |

**模型网关请求头**：`Authorization: Bearer <session>`、`token: <session>`、`traceparent: 00-<32hex>-<16hex>-01`（每次新生成）、`loomy-version: 0.9.38`。缺 `traceparent` 会挂到超时。

**账号服务请求**：
- 签名：`Authorization: account <ak>:<base64(hmac_sha1(ak_secret, stringToSign))>`，`stringToSign` 9 行（METHOD / path / query / Content-MD5 / Content-Type / Date / Nonce / 两个空行），配 `Date`、`Nonce`、`Content-MD5`、`Content-Type`。客户端内置常量：`ak_id=2thryby66wxi53sk`、`ak_secret=zsak6eadrbawz683wf5r3m2snrwj868r`（可用 `loomy_ak_id/loomy_ak_secret` 覆盖）。
- 信封：**每个请求体必须是** `{"base": {appid:"GM3LOOMY", modelid:"Web", version:"1.0.0", devid:<每账号稳定>, ua:"Loomy|Desktop|Electron|macOS", traceid:<每次新 uuid hex>}, "param": {...}}`，否则 `参数不合法`。
- 响应 `{code:"000000", desc, data}`，非 `000000` 即失败；登录成功取 `data.session`（14 天有效，无 refresh token）。
- 密码加密：`/login/account/getPuKey` → `data.{pukey, rcode}`，密码用 RSA/PKCS#1 v1.5 加密（DER SubjectPublicKeyInfo，纯标准库实现见 `mb/loomy.py::rsa_encrypt`）。

| 动作 | 接口（param） |
|---|---|
| 密码登录 | `/login/account/getPuKey` → `/login/account/byPwd` `{loginid, password: enc, rcode, type:1, expire:1209600}` |
| 短信登录 | `/login/phone/sendMsgCode` `{ccode:"86", phone, expire:300}` → msgid；`/login/phone/checkCode` `{ccode, phone, mcode, msgid, expire}` |
| 注册 | `/register/phone/sendMsgCode` → msgid；`/register/phone/checkCode` `{msgid, mcode, phone}` → `{pukey, rcode}`；`/register/phone/submit` `{phone, rcode, password: enc}` → 再密码登录 |
| 设置密码 | `/userinfo/findPwdV2/sendMsgCode` → msgid；`/userinfo/findPwdV2/checkCode` → `{pukey, rcode}`；`/userinfo/findPwdV2/submitPwd` `{rcode, password: enc}` → 再密码登录 |
| 额度 | `GET /api/v1/points/records?record_type=all&page_no=1&page_size=1` → `data.{balance, dailyBalance, availableBalance}` |
| 签到查询 | `GET /api/workspace/auth/points-summary`（头 `token`）→ `data.dailyCheckIn.{status, amount, businessDate}` |
| 签到领取 | `POST /api/workspace/points/daily-check-in` `{"businessDate":"YYYY-MM-DD"}`（Asia/Shanghai）；被拒 `FREE_REWARD_REJECTED` → 「当前账号暂不满足领取条件」 |
| 新手任务 | `GET /api/v1/onboarding/tasks`；`POST /api/v1/onboarding/tasks/complete {"key":...}` 8 项共 10000 分（幂等，`alreadyCompleted` 也算成功） |

**短信验证码规避（必须照做）**
- 同一手机号 60 秒发送冷却（控制台 `sms_sent_at`）；验证码 pending 会话 10 分钟过期。
- 发送与校验必须使用**同一个设备身份 `identity`**（`devid/ua/modelid/version` 在 send 时生成并随 pending 暂存），否则上游校验失败或风控。
- 手机号 `^1\d{10}$`、验证码 `^\d{4,8}$`、密码 6~32 位；不合法在本地就拒绝，不打上游。
- 验证码只能由用户在控制台输入；agent 不索要、不代填、不接码、不批量注册。

## 5. 凭据从哪来、放哪

- 支持控制台登录的平台：用户在控制台自己填手机号/密码/验证码，或粘贴凭据；结果只落本机 `accounts.json`（0600）。
- agent 不在对话里索要密码、验证码、token；不把任何凭据写进代码、日志、README、git。
- 允许用户本人登录**多个自己的账号**组成账号池（轮换/钉选/自动跳过失效账号）；一键注册只做用户本人点一次的注册表单，**不做批量注册、不买卖账号**。

## 6. 参考适配器接口细节（移植自开源桥，待真机核实）

以下平台适配器均已内置于 `assets/bridge-template/mb/`，由 `make_provider` 按
`config.json → platform` 自动加载；`scaffold_bridge.py --platform <slug>` 会预填
默认 `base_url` 与标签。**下面接口均来自开源项目源码，未在本机真机验证**，
现场接入前必须按 §2 探测 + `verify_bridge.py` 确认。

| 平台 / 文件 | 参考开源项目 | 端点与鉴权 | 登录 / 续期 |
|---|---|---|---|
| Qwen Code `mb/qwen.py` | AIClient-2-API `src/auth/qwen-oauth.js`、`src/providers/openai/qwen-core.js` | `https://portal.qwen.ai/v1`（`/models`、`/chat/completions`）；头 `Authorization: Bearer`、`X-DashScope-CacheControl: enable`、`X-DashScope-UserAgent: QwenCode/0.2.1 ...`、`X-DashScope-AuthType: qwen-oauth` | PKCE S256 设备码：`POST https://chat.qwen.ai/api/v1/oauth2/device/code`（`client_id=f0304373b74a44d2b584a3fb70ca9e56`，`scope=openid profile email model.completion`）→ 轮询 `/api/v1/oauth2/token`（`grant_type=urn:ietf:params:oauth:grant-type:device_code` + `code_verifier`）；refresh_token 续期同端点 |
| Kimi `mb/kimi.py` | CLIProxyAPI `internal/auth/kimi`、`internal/runtime/executor/kimi_executor.go` | `https://api.kimi.com/coding/v1`；头 `Authorization: Bearer`，`X-Msh-Platform/Version/Device-Name/Device-Model/Device-Id`（每账号稳定 `device_id`） | 设备码：`POST https://auth.kimi.com/api/oauth/device_authorization`（`client_id=17e5f671-d194-4dfb-9706-5516cb48c098`）→ 轮询 `/api/oauth/token`；refresh_token 续期同端点 |
| iFlow `mb/iflow.py` | AIClient-2-API `src/auth/iflow-oauth.js`、官方文档 `docs.iflow.cn` | `https://apis.iflow.cn/v1`（`/models`、`/chat/completions`）；`Authorization: Bearer <API Key>`、`User-Agent: iFlow-Cli` | API Key 由官网「个人信息」页生成后粘贴；开源实现的 OAuth 授权码回调需本地端口，本桥不承接回调 |
| 智谱 GLM `mb/zcode.py` | 智谱 BigModel 官方文档 | `https://open.bigmodel.cn/api/paas/v4`；标准 OpenAI 兼容 + Bearer API Key | 控制台生成 API Key 后粘贴 |
| Trae CN `mb/trae.py` | `gitee.com/ly1558842988/trae2api`、`github.com/240xu/trae2api-more`、`github.com/glei4134-collab/Trae2api-cn-toolfix` | 接本机 trae2api 系桥 `http://127.0.0.1:7864/v1`（`/models`、`/chat/completions`），Bearer `TW2A_API_KEY` | Trae 网页 OAuth 登录与签到由 trae2api 承担；其原生协议（Cloud-IDE-JWT、Remote `chat_sessions`、IDE `llm_raw_chat`）私有且多变，本桥不臆造 |

**设备码登录在控制台怎么用**：`capabilities().device_login == True` 时，控制台 ① 自动出现「设备码登录」按钮 → 点它打开授权页（显示 user_code）→ 用户在浏览器完成授权 → 点「完成设备码登录」（或等待自动轮询）→ 保存账号与 `refresh_token`。网关在 access_token 临近过期（剩余 <300s，且每账号 5 分钟最多尝试一次）时自动 `renew` 并落盘。

**如果参考适配器在真机上不通**：以实测为准，按 §3 契约修 `auth_headers` / `prepare_chat` / `parse_chat` / 登录钩子，或退回 `OpenAICompatible` + 粘贴凭据；不要对外声称已接通。
