"""B-end writers: one-click provider config for the agent the user actually uses.

Rules every writer must follow:
1. read the existing file first, never overwrite blindly;
2. back it up (``<file>.bak-YYYYmmdd-HHMMSS``) before touching it;
3. only add/replace the entries that point at THIS bridge — every other
   provider/model the user configured must stay untouched;
4. write atomically (temp file + os.replace);
5. report the file path + backup path back to the console.

Adding a new B-end = add one writer class and put it in ``AGENTS``; gateway
and console need no change.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from typing import Any, Dict, List, Optional


class AgentError(RuntimeError):
    pass


def _stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        raw = json.loads(path.read_text(encoding="utf-8") or "null")
    except Exception as exc:                            # noqa: BLE001
        raise AgentError(f"{path} 不是合法 JSON，已中止写入：{exc}") from exc
    return default if raw is None else raw


def _backup(path: Path) -> str:
    if not path.exists():
        return ""
    target = path.with_name(path.name + ".bak-" + _stamp())
    shutil.copy2(path, target)
    return str(target)


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


class WorkBuddyWriter:
    """WorkBuddy custom providers live in ~/.workbuddy/models.json (an array)."""

    id = "workbuddy"
    label = "WorkBuddy"
    kind = "auto"

    def __init__(self) -> None:
        self.path = Path.home() / ".workbuddy" / "models.json"

    def _own(self, entry: Dict[str, Any], base_url: str) -> bool:
        url = str(entry.get("url") or "").rstrip("/")
        root = base_url.rstrip("/") + "/v1"
        return url == root or url.startswith(root + "/")

    def installed(self, base_url: str) -> List[str]:
        raw = _read_json(self.path, [])
        if isinstance(raw, dict):
            raw = raw.get("models") or []
        return [str(e.get("id")) for e in raw or []
                if isinstance(e, dict) and self._own(e, base_url)]

    def apply(self, *, models: List[str], base_url: str, api_key: str,
              platform_label: str) -> Dict[str, Any]:
        raw = _read_json(self.path, [])
        if isinstance(raw, dict):
            raw = raw.get("models") or []
        if not isinstance(raw, list):
            raise AgentError(f"{self.path} 结构异常（应为数组），已中止写入")
        kept = [e for e in raw if not (isinstance(e, dict) and self._own(e, base_url))]
        added = [{
            "id": mid,
            "name": f"{platform_label} · {mid}",
            "vendor": "Custom",
            "url": base_url.rstrip("/") + "/v1",
            "apiKey": api_key or "local",
            "supportsToolCall": True,
            "supportsImages": False,
            "supportsReasoning": False,
        } for mid in models]
        backup = _backup(self.path)
        _write_json(self.path, kept + added)
        return {"path": str(self.path), "backup": backup, "count": len(added),
                "models": list(models), "manual": False}

    def remove(self, *, base_url: str) -> Dict[str, Any]:
        raw = _read_json(self.path, [])
        if isinstance(raw, dict):
            raw = raw.get("models") or []
        kept = [e for e in raw if not (isinstance(e, dict) and self._own(e, base_url))]
        removed = len(raw) - len(kept)
        if removed:
            backup = _backup(self.path)
            _write_json(self.path, kept)
        else:
            backup = ""
        return {"path": str(self.path), "removed": removed, "backup": backup}


class OpenCodeWriter:
    """OpenCode custom provider via the openai-compatible SDK package."""

    id = "opencode"
    label = "OpenCode"
    kind = "auto"
    provider_key = "model-bridge"

    def __init__(self) -> None:
        self.path = Path.home() / ".config" / "opencode" / "opencode.json"

    def installed(self, base_url: str) -> List[str]:
        cfg = _read_json(self.path, {})
        block = ((cfg or {}).get("provider") or {}).get(self.provider_key) or {}
        return [str(m) for m in (block.get("models") or {}).keys()]

    def apply(self, *, models: List[str], base_url: str, api_key: str,
              platform_label: str) -> Dict[str, Any]:
        cfg = _read_json(self.path, {})
        if not isinstance(cfg, dict):
            raise AgentError(f"{self.path} 结构异常（应为对象），已中止写入")
        backup = _backup(self.path)
        providers = cfg.get("provider")
        if not isinstance(providers, dict):
            providers = {}
            cfg["provider"] = providers
        providers[self.provider_key] = {
            "npm": "@ai-sdk/openai-compatible",
            "name": f"Model Bridge · {platform_label}",
            "options": {"baseURL": base_url.rstrip("/") + "/v1", "apiKey": api_key or "local"},
            "models": {mid: {"name": mid} for mid in models},
        }
        _write_json(self.path, cfg)
        return {"path": str(self.path), "backup": backup, "count": len(models),
                "models": list(models), "manual": False}

    def remove(self, *, base_url: str) -> Dict[str, Any]:
        cfg = _read_json(self.path, {})
        providers = cfg.get("provider") if isinstance(cfg, dict) else None
        removed = 0
        if isinstance(providers, dict) and self.provider_key in providers:
            backup = _backup(self.path)
            providers.pop(self.provider_key, None)
            _write_json(self.path, cfg)
            removed = 1
        else:
            backup = ""
        return {"path": str(self.path), "removed": removed, "backup": backup}


class DshWriter:
    """DeepSeek Harness (dsh) custom provider via ``@deepseek-ai/dsh-llm-pi-ai``.

    dsh profiles are cordis YAML patch layers: a provider entry added as a
    top-level ``- insert:`` block in ``~/.dsh/profiles/<profile>/cordis.patch.yml``
    is picked up on the next request (no restart needed).  ``apiKeyEnv`` is
    omitted on purpose — the local gateway needs no key, and dsh then runs the
    route in "configured-but-keyless" mode.  The block is wrapped in markers so
    re-writing / removing only touches our own entry.
    """

    id = "dsh"
    label = "dsh (DeepSeek Harness)"
    kind = "auto"
    START = "# >>> model-bridge (managed) >>>"
    END = "# <<< model-bridge (managed) <<<"

    def _path(self) -> Optional[Path]:
        root = Path.home() / ".dsh" / "profiles"
        if not root.exists():
            return None
        desktop = root / "desktop" / "cordis.patch.yml"
        if desktop.exists():
            return desktop
        candidates = sorted(root.glob("*/cordis.patch.yml"))
        return candidates[0] if candidates else None

    @property
    def path(self) -> Path:
        found = self._path()
        if found is None:
            raise AgentError("未找到 dsh 配置（~/.dsh/profiles/*/cordis.patch.yml）。"
                             "请先安装并启动一次 DeepSeek Harness，或改用「手动」方式。")
        return found

    @staticmethod
    def _q(value: str) -> str:
        return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'

    def _block(self, models: List[str], base_url: str, platform_label: str) -> str:
        lines = [
            self.START,
            "- insert:",
            "    - id: llm-pi-ai-model-bridge",
            "      name: '@deepseek-ai/dsh-llm-pi-ai/provider'",
            "      config:",
            "        provider: model-bridge",
            f"        displayName: {self._q('Model Bridge · ' + platform_label)}",
            "        api: openai-completions",
            f"        baseURL: {self._q(base_url.rstrip('/') + '/v1')}",
            "        models:",
        ]
        for mid in models:
            lines.append(f"          - id: {self._q(mid)}")
        lines.append(self.END)
        return "\n".join(lines) + "\n"

    def _read(self) -> str:
        try:
            return self.path.read_text(encoding="utf-8")
        except OSError:
            return ""

    def installed(self, base_url: str) -> List[str]:
        try:
            text = self._read()
        except AgentError:
            return []
        if self.START not in text:
            return []
        out: List[str] = []
        inside = False
        for line in text.splitlines():
            if line.strip() == self.START:
                inside = True
                continue
            if line.strip() == self.END:
                break
            if inside and line.strip().startswith("- id:") and "llm-pi-ai-model-bridge" not in line:
                out.append(line.split(":", 1)[1].strip().strip('"'))
        return out

    def apply(self, *, models: List[str], base_url: str, api_key: str,
              platform_label: str) -> Dict[str, Any]:
        path = self.path
        text = self._read()
        backup = _backup(path)
        block = self._block(models, base_url, platform_label)
        if self.START in text and self.END in text:
            head, rest = text.split(self.START, 1)
            _old, tail = rest.split(self.END, 1)
            head = (head.rstrip("\n") + "\n") if head.strip() else ""
            new_text = head + block + tail.lstrip("\n")
        else:
            prefix = text
            if prefix and not prefix.endswith("\n"):
                prefix += "\n"
            if prefix.strip():
                prefix += "\n"
            new_text = prefix + block
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(new_text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        return {"path": str(path), "backup": backup, "count": len(models),
                "models": list(models), "manual": False,
                "note": "dsh 下一个请求生效（无需重启）；在模型选择器里选 Model Bridge。"}

    def remove(self, *, base_url: str) -> Dict[str, Any]:
        try:
            path = self.path
        except AgentError:
            return {"removed": 0, "manual": False}
        text = self._read()
        if self.START not in text or self.END not in text:
            return {"path": str(path), "removed": 0, "backup": ""}
        backup = _backup(path)
        head, rest = text.split(self.START, 1)
        _old, tail = rest.split(self.END, 1)
        head = (head.rstrip("\n") + "\n") if head.strip() else ""
        new_text = head + tail.lstrip("\n")
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(new_text)
        os.replace(tmp, path)
        return {"path": str(path), "removed": 1, "backup": backup}


class ManualAgent:
    """B-ends configured by hand (GUI-only or unknown config format).

    ``apply`` does not write anything: it returns the exact fields to paste
    and the steps to follow, so the console can show them.
    """

    kind = "manual"

    def __init__(self, agent_id: str, label: str, steps: List[str]):
        self.id = agent_id
        self.label = label
        self.steps = steps

    def installed(self, base_url: str) -> List[str]:
        return []

    def apply(self, *, models: List[str], base_url: str, api_key: str,
              platform_label: str) -> Dict[str, Any]:
        return {
            "manual": True,
            "count": len(models),
            "fields": {
                "Base URL": base_url.rstrip("/") + "/v1",
                "API Key": api_key or "local",
                "模型名": ", ".join(models),
            },
            "steps": list(self.steps),
        }

    def remove(self, *, base_url: str) -> Dict[str, Any]:
        return {"removed": 0, "manual": True}


AGENTS: List[Any] = [
    WorkBuddyWriter(),
    OpenCodeWriter(),
    DshWriter(),
    ManualAgent("doubao", "豆包工作（手动）", [
        "打开「豆包工作」桌面端，切到「本地电脑模式」——云电脑沙箱会被回收，配置不会保留。",
        "进入 设置 → 模型服务 / 自定义模型 → 新增自定义服务商。",
        "把上面的 Base URL、API Key、模型名逐个填入并保存。",
        "新建对话选择对应模型，发一条消息验证。",
    ]),
]


def get_agent(agent_id: str) -> Optional[Any]:
    for agent in AGENTS:
        if agent.id == agent_id:
            return agent
    return None


def list_agents(base_url: str = "") -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for agent in AGENTS:
        out.append({
            "id": agent.id,
            "label": agent.label,
            "kind": agent.kind,
            "installed": agent.installed(base_url) if base_url else [],
        })
    return out
