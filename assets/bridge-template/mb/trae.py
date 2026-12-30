"""Trae CN adapter — via an open-source Trae bridge (trae2api-family).

Trae CN / SOLO 的模型通道是**原生私有协议**（Cloud-IDE-JWT、Remote
``/api/remote/v1/chat_sessions`` 两步 SSE、IDE ``/api/ide/v2/llm_raw_chat``
等），不同客户端版本字段与调度主机还会变动；社区逆向实现见
``gitee.com/ly1558842988/trae2api``、``github.com/240xu/trae2api-more``、
``github.com/glei4134-collab/Trae2api-cn-toolfix``。

按本 skill 红线「没实测过的接口不写进适配器」，本适配器**不臆造 Trae 原生
协议**，而是接在用户本机运行的 trae2api 系桥的 OpenAI 兼容端点之后（默认
``http://127.0.0.1:7864/v1``，Key 为 trae2api 的 ``TW2A_API_KEY``）：

    用户 Trae 账号 ──(网页 OAuth 登录)──→ trae2api 系桥 ──OpenAI 兼容──→ 本桥 ──→ B 端

这样 Trae 协议演进由专门项目跟进，本桥仍负责多账号池、节流/退避、
B 端一键写入、防静默回落验证与控制台。**未在本机真机验证**。
"""

from __future__ import annotations

from typing import Any, Dict

from .providers import OpenAICompatible

TRAE_BRIDGE_BASE = "http://127.0.0.1:7864/v1"


class TraeProvider(OpenAICompatible):
    """Trae CN（经本机 trae2api 系桥的 OpenAI 兼容接入）。"""

    name = "trae"

    def _api_base(self) -> str:
        return str(self.up.get("base_url") or TRAE_BRIDGE_BASE).rstrip("/")

    def models_url(self) -> str:
        return self._api_base() + "/models"

    def chat_url(self) -> str:
        return self._api_base() + "/chat/completions"

    def capabilities(self) -> Dict[str, bool]:
        # 登录 / 签到由 trae2api 系桥承担；本桥只粘贴其网关 Key
        return {"device_login": False, "password_login": False,
                "sms_login": False, "register": False,
                "set_password": False, "checkin": False}
