#!/usr/bin/env python3
"""Verify a model bridge end-to-end (Python stdlib only, safe to run anywhere).

What it checks
  1. the gateway answers on /v1/chat/completions (OpenAI-compatible);
  2. the reply has non-empty content;
  3. **the response `model` field equals the requested model** — this catches
     "silent fallback" (upstream quietly answering with a cheaper model);
  4. prints latency + token usage, and optional quota JSON.

Exit codes
  0  ok and model matches
  2  model mismatch / missing (possible silent fallback)
  3  HTTP error from the gateway (401 login lost, 402 quota, 429 throttled, 5xx …)
  4  network error (gateway not running / wrong URL)

Examples
  python3 verify_bridge.py --base-url http://127.0.0.1:17890/v1 --model deepseek-v3
  python3 verify_bridge.py --base-url http://127.0.0.1:17890 --model deepseek-v3 --api-key gw-key
  python3 verify_bridge.py --base-url http://127.0.0.1:17890/v1 --list
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request


def _root(base: str) -> str:
    base = base.rstrip("/")
    return base[:-3] if base.endswith("/v1") else base


def _http(url: str, method: str = "GET", headers=None, body=None, timeout: float = 60.0):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req_headers = dict(headers or {})
    if data is not None:
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=req_headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        raw = b""
        try:
            raw = exc.read()
        except Exception:                                   # noqa: BLE001
            pass
        return exc.code, dict(exc.headers or {}), raw


def _emit(result: dict) -> None:
    print(json.dumps(result, ensure_ascii=False, indent=2))


def _hint_for(status: int, body_text: str) -> str:
    if status in (401, 403):
        return "登录态失效或网关 Key 不对：打开控制台重新录入上游凭据，并检查 --api-key。"
    if status == 402:
        return "上游额度不足：换账号/等额度恢复后再验证。"
    if status == 429:
        return "被限流或处于本地退避窗口：等几秒后用同一命令重试，不要连续猛刷。"
    if status >= 500:
        return f"网关或上游服务异常（HTTP {status}）：看 logs/gateway.log 定位。{body_text[:200]}"
    return f"请求被拒（HTTP {status}）：{body_text[:300]}"


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify a model bridge")
    parser.add_argument("--base-url", required=True,
                        help="网关地址，如 http://127.0.0.1:17890 或 http://127.0.0.1:17890/v1")
    parser.add_argument("--model", default="", help="要验证的模型名")
    parser.add_argument("--api-key", default="", help="网关访问 Key（若设置了 gateway_api_key）")
    parser.add_argument("--prompt", default="请只回复四个字：桥接正常")
    parser.add_argument("--timeout", type=float, default=90.0)
    parser.add_argument("--list", action="store_true", help="只列出网关 /v1/models，不发送消息")
    parser.add_argument("--allow-prefix", action="store_true",
                        help="返回模型是请求模型的前缀变体时也算通过（例如带日期后缀）")
    parser.add_argument("--quota-url", default="", help="可选：查询额度的 URL（用同一 Key 发 GET）")
    args = parser.parse_args()

    root = _root(args.base_url)

    headers = {}
    if args.api_key:
        headers["Authorization"] = "Bearer " + args.api_key

    if args.list:
        try:
            status, _h, raw = _http(root + "/v1/models", headers=headers, timeout=15)
        except Exception as exc:                            # noqa: BLE001
            _emit({"ok": False, "error": f"网络错误：{exc}",
                   "hint": "网关没在运行，或 --base-url 不对。"})
            return 4
        if status != 200:
            _emit({"ok": False, "http_status": status,
                   "error": raw[:500].decode("utf-8", "replace"),
                   "hint": _hint_for(status, raw.decode("utf-8", "replace"))})
            return 3
        try:
            data = json.loads(raw.decode("utf-8"))
            models = [m.get("id") for m in (data.get("data") or [])]
        except Exception as exc:                            # noqa: BLE001
            _emit({"ok": False, "error": f"响应不是 JSON：{exc}"})
            return 3
        _emit({"ok": True, "base_url": root, "models": models, "count": len(models)})
        return 0

    if not args.model:
        _emit({"ok": False, "error": "缺少 --model"})
        return 5

    url = root + "/v1/chat/completions"
    payload = {"model": args.model, "stream": False, "max_tokens": 32,
               "messages": [{"role": "user", "content": args.prompt}]}

    started = time.time()
    try:
        status, _h, raw = _http(url, method="POST", headers=headers, body=payload,
                                timeout=args.timeout)
    except Exception as exc:                                # noqa: BLE001
        _emit({"ok": False, "error": f"网络错误：{exc}",
               "hint": "网关没在运行，或 --base-url 不对。"})
        return 4
    latency_ms = int((time.time() - started) * 1000)
    text = raw.decode("utf-8", "replace")

    if status != 200:
        result = {"ok": False, "http_status": status, "latency_ms": latency_ms,
                  "error": text[:600], "hint": _hint_for(status, text)}
        if status == 429:
            retry_after = ""
            for key in ("Retry-After", "retry-after"):
                if key in _h:
                    retry_after = _h[key]
            result["retry_after"] = retry_after
        _emit(result)
        return 3

    try:
        obj = json.loads(text)
    except Exception as exc:                                # noqa: BLE001
        _emit({"ok": False, "error": f"响应不是 JSON：{exc}", "raw": text[:300]})
        return 3

    returned = str(obj.get("model") or "")
    usage = obj.get("usage") or {}
    try:
        content = str(obj["choices"][0]["message"].get("content") or "")
    except Exception:                                       # noqa: BLE001
        content = ""

    if not returned:
        match = "missing"
    elif returned == args.model:
        match = "exact"
    elif args.allow_prefix and (returned.startswith(args.model) or args.model.startswith(returned)):
        match = "prefix"
    else:
        match = "mismatch"

    result = {
        "ok": match in ("exact", "prefix") and bool(content.strip()),
        "gateway": root,
        "requested_model": args.model,
        "returned_model": returned,
        "model_match": match,
        "silent_fallback_suspected": match in ("mismatch", "missing"),
        "latency_ms": latency_ms,
        "content": content[:200],
        "usage": usage,
    }
    if args.quota_url:
        try:
            q_status, _qh, q_raw = _http(args.quota_url, headers=headers, timeout=15)
            try:
                result["quota"] = json.loads(q_raw.decode("utf-8"))
            except Exception:                               # noqa: BLE001
                result["quota"] = {"http_status": q_status,
                                   "body": q_raw[:300].decode("utf-8", "replace")}
        except Exception as exc:                            # noqa: BLE001
            result["quota"] = {"error": str(exc)}

    _emit(result)
    if not content.strip():
        print("结论：返回内容为空，不能算通过。", file=sys.stderr)
        return 2
    if match in ("mismatch", "missing"):
        print(f"结论：返回 model={returned!r} 与请求 {args.model!r} 不一致，"
              "疑似上游静默回落；换模型或换 A 端，不要对外宣称接通。", file=sys.stderr)
        return 2
    print(f"结论：通过（model 一致：{returned}；延迟 {latency_ms} ms）。", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
