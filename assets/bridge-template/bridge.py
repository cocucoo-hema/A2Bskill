#!/usr/bin/env python3
"""model-bridge CLI.

    python3 bridge.py gateway                 # run the OpenAI-compatible gateway (foreground)
    python3 bridge.py console                 # run the local setup console (foreground)
    python3 bridge.py start|stop|restart|status [all|gateway|console] [--no-open]
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mb.config import load_config                          # noqa: E402
from mb.guard import RateGuard                            # noqa: E402
from mb.providers import make_provider                    # noqa: E402
from mb.store import Store                                # noqa: E402


def run_gateway() -> None:
    cfg = load_config(ROOT)
    store = Store(ROOT / "accounts.json", cfg)
    provider = make_provider(cfg)
    guard = RateGuard(cfg)
    from mb.gateway import serve_gateway
    serve_gateway(cfg, store, provider, guard)


def run_console() -> None:
    cfg = load_config(ROOT)
    store = Store(ROOT / "accounts.json", cfg)
    from mb.console import serve_console
    serve_console(cfg, store)


def main(argv: list) -> int:
    cmd = argv[1] if len(argv) > 1 else "status"
    if cmd in ("gateway", "serve"):
        run_gateway()
        return 0
    if cmd == "console":
        run_console()
        return 0
    if cmd in ("start", "stop", "restart", "status"):
        import service
        return service.main(argv[1:])
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
