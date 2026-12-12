"""Run the documented relay workflow against a disposable loopback HTTP server."""

import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from secrets import token_urlsafe
from unittest.mock import patch

import httpx
import uvicorn


ROOT = Path(__file__).resolve().parent


def run_rehearsal(port, *args):
    result = subprocess.run(
        [sys.executable, "-B", str(ROOT / "relay_rehearsal.py"),
         "--port", str(port), *args],
        cwd=ROOT, capture_output=True, text=True, timeout=30, check=False,
    )
    if result.returncode:
        raise RuntimeError("Local relay CLI failed.")
    return json.loads(result.stdout)


def smoke():
    # A standalone process: never inherit the operator's key or execution settings.
    with patch.dict(os.environ, {
        "WEDGE_API_KEY": token_urlsafe(32),
        "WEDGE_ENABLE_LIVE_MT5": "0",
        "WEDGE_ENABLE_SOLANA_QUOTES": "0",
        "DISCORD_WEBHOOK_URL": "",
        "TELEGRAM_BOT_TOKEN": "",
        "TELEGRAM_CHAT_ID": "",
    }):
        import app as webhook

        with (
            patch.object(webhook, "execute_mt5_order",
                         side_effect=AssertionError("Adapter dispatch forbidden")) as mt5,
            patch.object(webhook, "execute_solana_swap",
                         side_effect=AssertionError("Adapter dispatch forbidden")) as solana,
            patch.object(webhook, "notify_safely",
                         side_effect=AssertionError("Notification forbidden")) as notify,
            patch.object(httpx.HTTPTransport, "handle_request",
                         side_effect=AssertionError("Outbound HTTP forbidden")) as sync_http,
            patch.object(httpx.AsyncHTTPTransport, "handle_async_request",
                         side_effect=AssertionError("Outbound HTTP forbidden")) as async_http,
            socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener,
        ):
            # Keep the OS-assigned port bound throughout startup; no port-selection race.
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(
                webhook.app, host="127.0.0.1", port=port,
                log_level="warning", access_log=False,
            ))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]},
                                      daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() >= deadline:
                        raise RuntimeError("Disposable local server did not start.")
                    time.sleep(0.02)

                preflight = run_rehearsal(port, "--preflight")
                if preflight != {
                    "status": "passed", "health": "online", "readiness": "ready",
                    "capabilities": {"mt5": "simulated", "solana": "simulated"},
                    "transport": "local_http",
                }:
                    raise RuntimeError("Local simulation preflight did not pass.")

                suite = run_rehearsal(
                    port, "--suite-file", str(ROOT / "examples/relay/suite.json"),
                )
                if (suite.get("status"), suite.get("passed"), suite.get("failed")) != ("passed", 6, 0):
                    raise RuntimeError("Local example suite did not pass all six cases.")
                if sorted(case.get("status") for case in suite["alerts"]) != (
                    ["rejected"] * 3 + ["simulated"] * 3
                ):
                    raise RuntimeError("Unexpected local example suite outcomes.")
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                if thread.is_alive():
                    raise RuntimeError("Disposable local server did not stop.")

            for guard in (mt5, solana, notify, sync_http, async_http):
                guard.assert_not_called()

    return {"status": "passed", "transport": "local_http", "preflight": "passed",
            "suite_passed": 6, "suite_failed": 0}


if __name__ == "__main__":
    try:
        print(json.dumps(smoke(), indent=2))
    except (RuntimeError, AssertionError, OSError, ValueError, subprocess.SubprocessError) as exc:
        # Diagnostics contain no alert contents or configured credentials.
        diagnostic = str(exc) if type(exc) is RuntimeError else type(exc).__name__
        print(f"Local relay smoke failed: {diagnostic}", file=sys.stderr)
        raise SystemExit(1)
