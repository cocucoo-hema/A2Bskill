"""Detached supervisor: keeps the gateway + console alive after the terminal closes.

    python3 service.py start [--no-open]     # start gateway + console in background
    python3 service.py stop                  # stop both
    python3 service.py restart [all|gateway|console]
    python3 service.py status

The processes are spawned in a new session (``start_new_session`` on POSIX,
``DETACHED_PROCESS`` on Windows) with a cleaned environment, so closing the
terminal or the app that launched them does not stop the bridge.  PID files
live in ``run/`` and logs in ``logs/``.
"""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mb.config import load_config                            # noqa: E402

RUN_DIR = ROOT / "run"
LOG_DIR = ROOT / "logs"


# ------------------------------------------------------------------ helpers
def _ports() -> tuple:
    cfg = load_config(ROOT)
    return int(cfg.get("port") or 17890), int(cfg.get("console_port") or 17891)


def _clean_env() -> Dict[str, str]:
    """Drop variables that inject a sandbox/broker into child processes.

    A detached daemon must not inherit a launcher-scoped environment: once the
    launcher exits, anything that depends on its socket/broker breaks.
    """
    env = dict(os.environ)
    for key in list(env):
        if key.startswith(("CODEBUDDY_SANDBOX_", "CODEBUDDY_BROKERED_", "SANDBOX_")):
            env.pop(key, None)
        elif key in ("PYTHONPATH", "PYTHONSTARTUP", "BASH_ENV", "CODEBUDDY_ENV_FILE"):
            env.pop(key, None)
    return env


def port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _pid_path(name: str) -> Path:
    return RUN_DIR / f"{name}.pid"


def _read_pid(name: str) -> int:
    try:
        return int(_pid_path(name).read_text(encoding="utf-8").strip() or 0)
    except Exception:                                       # noqa: BLE001
        return 0


def _alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _wait_port(port: int, timeout: float = 10.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if port_open(port):
            return True
        time.sleep(0.15)
    return False


def _wait_closed(port: int, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not port_open(port):
            return True
        time.sleep(0.1)
    return False


def _terminate(pid: int, timeout: float = 5.0) -> bool:
    if not _alive(pid):
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return False
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.1)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    return True


def _spawn(name: str, argv: List[str], log_name: str) -> int:
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    kwargs: Dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = (getattr(subprocess, "DETACHED_PROCESS", 0)
                                   | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    else:
        kwargs["start_new_session"] = True
    log = open(LOG_DIR / log_name, "ab")
    try:
        proc = subprocess.Popen(argv, cwd=str(ROOT), env=_clean_env(),
                                stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, **kwargs)
    finally:
        log.close()
    _pid_path(name).write_text(str(proc.pid), encoding="utf-8")
    return proc.pid


def _layer(name: str, port: int, argv: List[str], log_name: str) -> Dict[str, Any]:
    pid = _read_pid(name)
    running = _alive(pid) and port_open(port)
    return {
        "name": name,
        "running": bool(running),
        "pid": pid if _alive(pid) else 0,
        "port": port,
        "url": f"http://127.0.0.1:{port}",
        "argv": argv,
        "log": str(LOG_DIR / log_name),
    }


# ------------------------------------------------------------------ status
def gateway_status() -> Dict[str, Any]:
    port, _ = _ports()
    return _layer("gateway", port, [sys.executable, str(ROOT / "bridge.py"), "gateway"], "gateway.log")


def console_status() -> Dict[str, Any]:
    _, port = _ports()
    return _layer("console", port, [sys.executable, str(ROOT / "bridge.py"), "console"], "console.log")


def status() -> Dict[str, Any]:
    return {"gateway": gateway_status(), "console": console_status()}


# ------------------------------------------------------------- start / stop
def start_gateway() -> Dict[str, Any]:
    info = gateway_status()
    if info["running"]:
        return info
    _spawn("gateway", info["argv"], "gateway.log")
    _wait_port(info["port"], 10.0)
    return gateway_status()


def stop_gateway() -> Dict[str, Any]:
    info = gateway_status()
    _terminate(info["pid"])
    try:
        _pid_path("gateway").unlink()
    except OSError:
        pass
    _wait_closed(info["port"], 5.0)
    return gateway_status()


def restart_gateway() -> Dict[str, Any]:
    stop_gateway()
    return start_gateway()


def start_console() -> Dict[str, Any]:
    info = console_status()
    if info["running"]:
        return info
    _spawn("console", info["argv"], "console.log")
    _wait_port(info["port"], 10.0)
    return console_status()


def stop_console() -> Dict[str, Any]:
    info = console_status()
    _terminate(info["pid"])
    try:
        _pid_path("console").unlink()
    except OSError:
        pass
    _wait_closed(info["port"], 5.0)
    return console_status()


def restart_console() -> Dict[str, Any]:
    stop_console()
    return start_console()


def start_all() -> Dict[str, Any]:
    start_gateway()
    start_console()
    return status()


def stop_all() -> Dict[str, Any]:
    stop_gateway()
    stop_console()
    return status()


# --------------------------------------------------------------------- CLI
def _print_status(state: Dict[str, Any]) -> None:
    for key, label in (("gateway", "gateway "), ("console", "console ")):
        info = state.get(key) or {}
        if info.get("running"):
            print(f"{label} 运行中 · {info.get('url')} · PID {info.get('pid')}")
        else:
            print(f"{label} 未运行")


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    open_browser = "--no-open" not in args
    args = [a for a in args if a != "--no-open"]
    action = args[0] if args else "status"
    target = args[1] if len(args) > 1 else "all"

    if action == "start":
        state = start_all()
        _print_status(state)
        console = state["console"]
        if open_browser and console.get("running"):
            try:
                import webbrowser
                webbrowser.open(console["url"])
            except Exception:                               # noqa: BLE001
                pass
        return 0
    if action == "stop":
        _print_status(stop_all())
        return 0
    if action == "restart":
        if target == "gateway":
            restart_gateway()
        elif target == "console":
            restart_console()
        else:
            stop_all()
            start_all()
        print("已重启。" if target == "all" else f"已重启 {target}。")
        _print_status(status())
        return 0
    if action == "status":
        _print_status(status())
        return 0
    print("用法：python3 service.py [start|stop|restart|status] [all|gateway|console] [--no-open]")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
