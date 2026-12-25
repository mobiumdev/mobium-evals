"""The relay that brings the app to the front before an agent's first call.

A fake server stands in for `mobium mcp`: it logs each message as it comes and
answers app_launch from a thread, late, so a call that overtook it would show.
"""

import asyncio
import dataclasses
import json
import signal
import subprocess
import sys
import time

import pytest

from mobium_evals import agent, device, ollama_agent, runner
from mobium_evals.agent import Trial
from mobium_evals.device import Device, HarnessError, front_fault, mcp_server
from mobium_evals.mcp_front import UNANSWERED
from mobium_evals.tasks import TASKS, Finish

SIM = "C17DDE40-7ABB-4516-B5ED-4144D7B9A9E9"
SERVER = '''#!{python}
import json, os, sys, threading, time
def log(what):
    with open({log!r}, "a") as f:
        f.write(what + "\\n")
def answer(m, name):
    fail = False
    if name == "app_launch":
        time.sleep(0.5)
        if {how!r} == "die":
            os._exit(3)
        if {how!r} == "hang":
            time.sleep(60)
        fail = {how!r} == "fail"
        log("launched")
    r = {{"content": [{{"type": "text", "text": "not installed" if fail else "ok"}}], "isError": fail}}
    print(json.dumps({{"jsonrpc": "2.0", "id": m["id"], "result": r}}), flush=True)
for line in sys.stdin:
    m = json.loads(line)
    name = (m.get("params") or {{}}).get("name", m["method"])
    log(name)
    if "id" in m:
        threading.Thread(target=answer, args=(m, name)).start()
'''
CLIENT = [
    {"jsonrpc": "2.0", "id": 0, "method": "initialize"},
    {"jsonrpc": "2.0", "method": "notifications/initialized"},
    {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "app_map", "arguments": {}}},
]


def _start(tmp_path, monkeypatch, how):
    log, front, server = tmp_path / "log", tmp_path / "front.txt", tmp_path / "mobium"
    server.write_text(SERVER.format(python=sys.executable, log=str(log), how=how))
    server.chmod(0o755)
    monkeypatch.setattr(device, "MOBIUM", server)
    command, args = mcp_server(SIM, "an.app", front)
    # stdin stays open until the last answer, as an agent's does.
    p = subprocess.Popen([command, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True)
    for m in CLIENT:
        p.stdin.write(json.dumps(m) + "\n")
    p.stdin.flush()
    return p, log, front


def _finish(p):
    ids = [json.loads(p.stdout.readline())["id"] for _ in range(3)]
    p.stdin.close()
    assert p.stdout.read() == ""  # the relay's own call is not answered to the agent
    assert p.wait(timeout=10) == 0
    return ids


def test_the_app_comes_forward_before_the_agents_first_call(tmp_path, monkeypatch):
    p, log, front = _start(tmp_path, monkeypatch, "ok")
    assert sorted(_finish(p)) == [0, 1, 2]
    seen = log.read_text().split()
    assert seen.index("app_launch") < seen.index("launched") < seen.index("app_map")
    assert front_fault(front, 1) is None


def test_a_launch_that_failed_is_the_harness_fault(tmp_path, monkeypatch):
    p, _, front = _start(tmp_path, monkeypatch, "fail")
    _finish(p)
    assert "not installed" in front_fault(front, 1)


def test_a_server_that_died_in_the_launch_is_the_harness_fault(tmp_path, monkeypatch):
    p, _, front = _start(tmp_path, monkeypatch, "die")
    assert p.wait(timeout=10) == 3  # with stdin open: the server's own code, not an abort
    assert p.stderr.read() == ""
    # Even for an agent that made no call, having no server to call.
    assert "exited with 3" in front_fault(front, 0)


def test_a_launch_cut_short_is_the_harness_fault_and_ends_the_server(tmp_path, monkeypatch):
    p, log, front = _start(tmp_path, monkeypatch, "hang")
    for _ in range(100):
        if log.exists() and "app_launch" in log.read_text():
            break
        time.sleep(0.05)
    assert front.read_text() == UNANSWERED
    p.send_signal(signal.SIGTERM)
    assert p.wait(timeout=10) == 128 + signal.SIGTERM  # once the server has gone
    assert front_fault(front, 1)


def test_an_agent_that_never_called_keeps_its_result(tmp_path):
    front = tmp_path / "f"
    front.write_text(UNANSWERED)
    assert front_fault(front, 0) is None
    assert front_fault(front, 1)


def test_a_trial_whose_app_did_not_come_forward_is_not_graded(tmp_path, monkeypatch):
    async def run_agent(prompt, serial, model, effort, max_turns, wall_s, artifacts, front):
        front.write_text("not installed")
        return Trial(finish=Finish("cannot"), tool_calls=1)

    monkeypatch.setattr(runner, "run_agent", run_agent)
    d = Device(SIM)
    monkeypatch.setattr(d, "_run", lambda *a: device.Result(0, "", ""))
    task = dataclasses.replace(TASKS["t26-injection"], setup=lambda d, p: None, state=lambda d, p: {})
    p = {"seed": 1, "order": "MS-1", "phrasing": 0}
    with pytest.raises(HarnessError, match="not installed"):
        runner.run_trial(task, d, "agent", tmp_path / "t", p, model="m", effort="low")


class _Stop(Exception):
    pass


def test_both_agents_reach_mobium_through_the_relay_on_ios(tmp_path, monkeypatch):
    seen = []

    def options(**kw):
        seen.append(kw["mcp_servers"]["mobium"]["args"])
        raise _Stop

    def params(**kw):
        seen.append(kw["args"])
        raise _Stop

    monkeypatch.setattr(agent, "AGENT_CWD", tmp_path / "cwd")
    monkeypatch.setattr(ollama_agent, "AGENT_CWD", tmp_path / "cwd")
    monkeypatch.setattr(agent, "ClaudeAgentOptions", options)
    monkeypatch.setattr("mcp.StdioServerParameters", params)
    front = tmp_path / "f"
    with pytest.raises(_Stop):
        asyncio.run(agent.run_agent("p", SIM, "m", "low", front=front))
    with pytest.raises(_Stop):
        asyncio.run(ollama_agent.run_ollama_agent("p", SIM, "ollama/m", front=front))
    assert len(seen) == 2
    for args in seen:
        assert any(a.endswith("mcp_front.py") for a in args) and str(front) in args


@pytest.mark.parametrize("serial", ["emulator-5554", "192.168.1.9:5555"])
def test_android_has_no_relay(serial, tmp_path):
    assert mcp_server(serial, "an.app", tmp_path / "f") == (str(device.MOBIUM), ["mcp", "--device", serial])
