"""ZCode / 智谱 GLM Coding Plan adapter.

智谱 BigModel / Z.ai 提供标准 OpenAI 兼容端点（``/chat/completions``、
``/models``，``Authorization: Bearer <API Key>``），API Key 在
bigmodel.cn / z.ai 控制台生成后粘贴进本桥控制台即可。
**未在本机真机验证** — 现场接入前按 references/a-end.md 核实。
"""

from __future__ import annotations

from typing import Any, Dict

from . import net
from .providers import AuthExpired, Provider

ZCODE_API_BASE = "https://open.bigmodel.cn/api/paas/v4"
ZCODE_MODEL_LIST = [
    "glm-4.6",
    "glm-4.5",
    "glm-4.5-air",
    "glm-4.5-flash",
    "glm-4-plus",
]


class ZcodeProvider(Provider):
    """智谱 GLM（OpenAI 兼容，粘贴 API Key）。"""

    name = "zcode"

    def _api_base(self) -> str:
        return str(self.up.get("base_url") or ZCODE_API_BASE).rstrip("/")

    def models_url(self) -> str:
        return self._api_base() + "/models"

    def chat_url(self) -> str:
        return self._api_base() + "/chat/completions"

    def fetch_models(self, account: Any) -> list:
        try:
            status, _h, obj = net.request_json(
                "GET", self.models_url(), headers=self.auth_headers(account), timeout=15)
            if status in (401, 403):
                raise AuthExpired(f"智谱上游拒绝 API Key（HTTP {status}）")
            if status == 200 and isinstance(obj, dict):
                items = obj.get("data")
                if isinstance(items, list) and items:
                    models = [{"id": str(m.get("id")), "object": "model",
                               "owned_by": "zhipu"} for m in items
                              if isinstance(m, dict) and m.get("id")]
                    if models:
                        return models
        except AuthExpired:
            raise
        except Exception:                                   # noqa: BLE001
            pass                                            # 兜底：用内置清单
        return [{"id": mid, "object": "model", "owned_by": "zhipu"}
                for mid in ZCODE_MODEL_LIST]

    def capabilities(self) -> Dict[str, bool]:
        return {"device_login": False, "password_login": False,
                "sms_login": False, "register": False,
                "set_password": False, "checkin": False}
