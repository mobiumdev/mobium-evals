"""A relay before `mobium mcp` that brings the app under test to the front.

On an iOS simulator a new session starts WebDriverAgent, whose runner leaves
the home screen in front (Mobium's CHALLENGES 250). The agent's own server
opens that session, after setup, so every iOS trial began on the home screen
until 2026-12-24, and some agents answered "MobiumApp is not open".

Nothing outside that server can fix it: each new Mobium process starts the
runner again. So the relay asks the server for one `app_launch` once the
client is ready, and holds the agent's calls until it is answered. The call
and its answer never reach the agent. The launch brings a running app back as
it was, state and all.

    python -I mcp_front.py <app> <result file> <command> [args...]

The result file says the launch is unanswered until it is, then `ok` or why it
failed: the trial is then a harness fault, never the model's. Standard library
only, since it runs by path.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

FRONT_ID = "mobium-evals-front"
UNANSWERED = "app_launch was never answered"


def _message(line: bytes) -> dict[str, Any]:
    try:
        m = json.loads(line)
    except ValueError:
        return {}
    return m if isinstance(m, dict) else {}


def _why(reply: dict[str, Any]) -> str | None:
    """Why the launch failed, or None when it did not."""
    if "error" in reply:
        return str(reply["error"].get("message", reply["error"]))
    result = reply.get("result") or {}
    if result.get("isError"):
        return " ".join(c.get("text", "") for c in result.get("content", [])) or "app_launch failed"
    return None


def main(argv: list[str]) -> int:
    app, result_file, command = argv[0], Path(argv[1]), argv[2:]
    child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    assert child.stdin and child.stdout
    to_server, from_server = child.stdin, child.stdout
    answered = threading.Event()
    # The server ends its own device session on a signal, so it gets the one
    # sent here, and this waits for it below.
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda n, _: child.send_signal(n))

    def client_to_server() -> None:
        try:
            for line in sys.stdin.buffer:
                m = _message(line)
                if m.get("method") == "tools/call":
                    answered.wait()
                to_server.write(line)
                to_server.flush()
                if m.get("method") == "notifications/initialized":
                    result_file.write_text(UNANSWERED)
                    call = {"jsonrpc": "2.0", "id": FRONT_ID, "method": "tools/call",
                            "params": {"name": "app_launch", "arguments": {"app": app}}}
                    to_server.write(json.dumps(call).encode() + b"\n")
                    to_server.flush()
            to_server.close()
        except (BrokenPipeError, ValueError):
            pass  # the server is gone, and its exit code is passed on

    threading.Thread(target=client_to_server, daemon=True).start()
    for line in from_server:
        m = _message(line)
        if m.get("id") == FRONT_ID:
            result_file.write_text(_why(m) or "ok")
            answered.set()
            continue
        sys.stdout.buffer.write(line)
        sys.stdout.buffer.flush()
    code = child.wait()
    if not answered.is_set() and result_file.exists():
        result_file.write_text(f"the server exited with {code} before app_launch was answered")
    return code


if __name__ == "__main__":
    exit_code = main(sys.argv[1:])
    # Not sys.exit: the thread may be reading stdin still, and Python aborts
    # when it cannot take that lock at shutdown.
    os._exit(exit_code if exit_code >= 0 else 128 - exit_code)
