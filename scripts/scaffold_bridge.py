#!/usr/bin/env python3
"""Scaffold a new model-bridge project from the bundled template.

Creates a ready-to-run, zero-dependency project (gateway + local console +
detached service + smoke tests) with config.json prefilled for the chosen
A-end. The agent fills in the A-end adapter and/or B-end writer afterwards.

Usage:
  python3 scaffold_bridge.py --dir ~/model-bridge \\
      --platform loomy --label Loomy \\
      [--base-url https://loomyad.xunfei.cn/api/v1] \\
      [--gw-port 17890] [--console-port 17891] [--no-checkin] [--force]

For ``--platform loomy`` the Loomy adapter (``mb/loomy.py``) is already wired
in, so login / register / check-in work out of the box; ``--no-checkin`` turns
the automatic daily reward off. Other built-in adapters:
``qwen`` / ``kimi`` (OAuth device-code login), ``iflow`` / ``zcode``
(OpenAI-compatible API Key), ``trae`` (via a local trae2api-family bridge).
"""

from __future__ import annotations

import argparse
import json
import shutil
import socket
import sys
from pathlib import Path
from typing import Any, Dict

SKILL_DIR = Path(__file__).resolve().parent.parent
TEMPLATE = SKILL_DIR / "assets" / "bridge-template"

#: 内置参考适配器的默认配置（base_url / 凭据最长有效期天数 / 默认标签）
PLATFORM_PRESETS: Dict[str, Dict[str, Any]] = {
    "loomy": {"base_url": "https://loomyad.xunfei.cn/api/v1", "ttl": 14,
              "label": "Loomy", "extra": {"loomy_version": "0.9.38"}},
    "qwen": {"base_url": "https://portal.qwen.ai/v1", "ttl": 0,
             "label": "Qwen Code", "extra": {"qwen_version": "0.2.1"}},
    "kimi": {"base_url": "https://api.kimi.com/coding/v1", "ttl": 0,
             "label": "Kimi", "extra": {"kimi_version": "1.0.0"}},
    "iflow": {"base_url": "https://apis.iflow.cn/v1", "ttl": 0,
              "label": "iFlow 心流", "extra": {}},
    "zcode": {"base_url": "https://open.bigmodel.cn/api/paas/v4", "ttl": 0,
              "label": "智谱 GLM", "extra": {}},
    "trae": {"base_url": "http://127.0.0.1:7864/v1", "ttl": 0,
             "label": "Trae CN（经 trae2api）", "extra": {}},
}


def _port_free(port: int) -> bool:
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def _pick_port(start: int, skip: int = -1) -> int:
    for port in range(start, start + 60):
        if port != skip and _port_free(port):
            return port
    raise SystemExit(f"从 {start} 起找不到空闲端口，请用 --gw-port / --console-port 指定")


def main() -> int:
    parser = argparse.ArgumentParser(description="Scaffold a model-bridge project")
    parser.add_argument("--dir", default="~/model-bridge", help="项目目录（默认 ~/model-bridge）")
    parser.add_argument("--platform", default="generic", help="A 端 slug，如 loomy / trae / qwen")
    parser.add_argument("--label", default="模型平台", help="A 端中文名，如 Loomy")
    parser.add_argument("--base-url", default="", help="A 端 API base，如 https://.../api/v1")
    parser.add_argument("--gw-port", type=int, default=17890)
    parser.add_argument("--console-port", type=int, default=17891)
    parser.add_argument("--no-checkin", action="store_true", help="关闭自动每日签到（默认对支持的平台开启）")
    parser.add_argument("--force", action="store_true", help="目标目录已有内容时覆盖")
    args = parser.parse_args()

    platform = args.platform.strip().lower()
    preset = PLATFORM_PRESETS.get(platform, {})
    if not args.base_url and preset.get("base_url"):
        args.base_url = str(preset["base_url"])
    if args.label == "模型平台" and preset.get("label"):
        args.label = str(preset["label"])

    target = Path(args.dir).expanduser().resolve()
    if target.exists() and any(target.iterdir()) and not args.force:
        raise SystemExit(f"目录已有内容：{target}\n换一个 --dir，或加 --force 覆盖。")
    if target.exists() and args.force:
        shutil.rmtree(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(TEMPLATE, target)

    gw_port = args.gw_port if _port_free(args.gw_port) else _pick_port(args.gw_port + 2)
    console_port = (args.console_port if _port_free(args.console_port)
                    else _pick_port(args.console_port + 2, skip=gw_port))
    if console_port == gw_port:
        console_port = _pick_port(console_port + 1, skip=gw_port)

    config = {
        "platform": args.platform,
        "platform_label": args.label,
        "host": "127.0.0.1",
        "port": gw_port,
        "console_port": console_port,
        "gateway_api_key": "",
        "upstream": {
            "base_url": args.base_url.rstrip("/"),
            "auth": "bearer",
            "auth_header": "Authorization",
            "auth_prefix": "Bearer ",
            "extra_headers": {},
            "identity_header": "",
            "models_path": "/models",
            "chat_path": "/chat/completions",
        },
        "guard": {
            "max_concurrent": 2,
            "min_interval_seconds": 0.4,
            "max_requests_per_minute": 30,
            "max_queue_wait_seconds": 30,
            "rate_limit_cooldown_seconds": 10,
        },
        "timeout": 600,
        "log_dir": "logs",
        "log_requests": True,
        "session_ttl_days": int(preset.get("ttl") or 0),
        "strategy": "balance",
        "quota_cooldown_seconds": 300,
        "auto_checkin": bool(platform == "loomy" and not args.no_checkin),
        "checkin_retry_seconds": 1800,
    }
    config.update(preset.get("extra") or {})
    (target / "config.json").write_text(
        json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    replacements = {
        "{{PLATFORM_LABEL}}": args.label,
        "{{PLATFORM}}": args.platform,
        "{{GATEWAY_PORT}}": str(gw_port),
        "{{CONSOLE_PORT}}": str(console_port),
        "{{BASE_URL}}": args.base_url or "（待填）",
    }
    for name in ("README.md", "使用说明.md"):
        doc = target / name
        text = doc.read_text(encoding="utf-8")
        for key, value in replacements.items():
            text = text.replace(key, value)
        doc.write_text(text, encoding="utf-8")

    print(f"已创建项目：{target}")
    print(f"  网关   http://127.0.0.1:{gw_port}/v1")
    print(f"  控制台 http://127.0.0.1:{console_port}/")
    print(f"  上手说明 {target / '使用说明.md'}")
    print("下一步：")
    print(f"  cd {target}")
    print("  python3 -m unittest discover -s tests -t .     # 自检（可选）")
    print("  python3 service.py start --no-open              # 后台启动")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
