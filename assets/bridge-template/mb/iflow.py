"""iFlow (心流) adapter.

iFlow 官方 API 是 **OpenAI 兼容**（``https://apis.iflow.cn/v1``，
``Authorization: Bearer <API Key>``），API Key 在官网「个人信息」页生成。
参考实现：AIClient-2-API 的 ``src/auth/iflow-oauth.js``（OAuth 授权码 +
本地回调服务器）。**本适配器不实现 OAuth 回调**（控制台无法可靠承接
本地回调端口）：走「粘贴 API Key」的 OpenAI 兼容路径，最省事、最稳。
**未在本机真机验证** — 现场接入前按 references/a-end.md 核实。
"""

from __future__ import annotations

from typing import Any, Dict

from . import net
from .providers import AuthExpired, Provider

IFLOW_API_BASE = "https://apis.iflow.cn/v1"
IFLOW_USER_AGENT = "iFlow-Cli"

#: 官方文档示例模型（/models 不可用时的兜底）
IFLOW_MODEL_LIST = [
    "tstars2.0",
    "deepseek-v3.1",
    "kimi-k2",
    "glm-4.6",
    "qwen3-coder-plus",
]


class IflowProvider(Provider):
    """iFlow OpenAI 兼容 API（粘贴 API Key）。"""

    name = "iflow"

    def _api_base(self) -> str:
        return str(self.up.get("base_url") or IFLOW_API_BASE).rstrip("/")

    def models_url(self) -> str:
        return self._api_base() + "/models"

    def chat_url(self) -> str:
        return self._api_base() + "/chat/completions"

    def auth_headers(self, account: Any) -> Dict[str, str]:
        headers = super().auth_headers(account)
        headers["User-Agent"] = IFLOW_USER_AGENT
        return headers

    def fetch_models(self, account: Any) -> list:
        try:
            status, _h, obj = net.request_json(
                "GET", self.models_url(), headers=self.auth_headers(account), timeout=15)
            if status in (401, 403):
                raise AuthExpired(f"iFlow 上游拒绝 API Key（HTTP {status}）")
            if status == 200 and isinstance(obj, dict):
                items = obj.get("data")
                if isinstance(items, list) and items:
                    models = [{"id": str(m.get("id")), "object": "model",
                               "owned_by": "iflow"} for m in items
                              if isinstance(m, dict) and m.get("id")]
                    if models:
                        return models
        except AuthExpired:
            raise
        except Exception:                                   # noqa: BLE001
            pass                                            # 兜底：用内置清单
        return [{"id": mid, "object": "model", "owned_by": "iflow"}
                for mid in IFLOW_MODEL_LIST]

    def capabilities(self) -> Dict[str, bool]:
        return {"device_login": False, "password_login": False,
                "sms_login": False, "register": False,
                "set_password": False, "checkin": False}
