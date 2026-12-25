"""The relay that brings the app to the front before an agent's first call.

A fake server stands in for `mobium mcp`: it logs each message it is sent and
answers tools/call, app_launch slowly, so a call that overtook it would show.
"""

import json
import subprocess
import sys

import pytest

from mobium_evals import device
from mobium_evals.device import front_fault, mcp_server

SIM = "C17DDE40-7ABB-4516-B5ED-4144D7B9A9E9"
SERVER = '''#!{python}
import json, sys, time
for line in sys.stdin:
    m = json.loads(line)
    with open({log!r}, "a") as f:
        f.write((m.get("params") or {{}}).get("name", m["method"]) + "\\n")
    if "id" not in m:
        continue
    fail = False
    if (m.get("params") or {{}}).get("name") == "app_launch":
        time.sleep(0.5)
        fail = {fail}
    r = {{"content": [{{"type": "text", "text": "not installed" if fail else "ok"}}], "isError": fail}}
    print(json.dumps({{"jsonrpc": "2.0", "id": m["id"], "result": r}}), flush=True)
'''
CLIENT = [
    {"jsonrpc": "2.0", "id": 0, "method": "initialize"},
    {"jsonrpc": "2.0", "method": "notifications/initialized"},
    {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "app_map", "arguments": {}}},
]


def _drive(tmp_path, monkeypatch, fail):
    log, front, server = tmp_path / "log", tmp_path / "front.txt", tmp_path / "mobium"
    server.write_text(SERVER.format(python=sys.executable, log=str(log), fail=fail))
    server.chmod(0o755)
    monkeypatch.setattr(device, "MOBIUM", server)
    command, args = mcp_server(SIM, "an.app", front)
    # stdin stays open until the last answer, as an agent's does.
    p = subprocess.Popen([command, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    for m in CLIENT:
        p.stdin.write(json.dumps(m) + "\n")
    p.stdin.flush()
    ids = [json.loads(p.stdout.readline())["id"] for _ in range(3)]
    p.stdin.close()
    rest = p.stdout.read()
    assert p.wait(timeout=10) == 0
    assert rest == ""
    return ids, log.read_text().split(), front


def test_the_app_comes_forward_before_the_agents_first_call(tmp_path, monkeypatch):
    ids, seen, front = _drive(tmp_path, monkeypatch, fail=False)
    assert seen.index("app_launch") < seen.index("app_map")
    assert ids == [0, 1, 2]  # the relay's own call is not answered to the agent
    assert front_fault(front) is None


def test_a_launch_that_failed_is_the_harness_fault(tmp_path, monkeypatch):
    _, _, front = _drive(tmp_path, monkeypatch, fail=True)
    assert "not installed" in front_fault(front)


@pytest.mark.parametrize("serial", ["emulator-5554", "192.168.1.9:5555"])
def test_android_has_no_relay(serial, tmp_path):
    assert mcp_server(serial, "an.app", tmp_path / "f") == (str(device.MOBIUM), ["mcp", "--device", serial])
