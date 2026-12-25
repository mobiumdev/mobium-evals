"""The device, as the harness reaches it: the mobium CLI and adb.

The agent never comes through here. It gets its own `mobium mcp` process,
which holds its own device session; this module's commands go through the
CLI's daemon, so the two take turns: the daemon is stopped before the agent
starts and after it finishes.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from .mcp_front import UNANSWERED

MOBIUM = Path(os.environ.get("MOBIUM_BIN", Path.home() / "mobium-public/bin/mobium"))
MOBIUM_REPO = Path(os.environ.get("MOBIUM_REPO", Path.home() / "mobium-public"))


@dataclass
class Result:
    code: int
    out: str
    err: str

    @property
    def ok(self) -> bool:
        return self.code == 0

    def text(self) -> str:
        return (self.out + self.err).strip()


class HarnessError(RuntimeError):
    """The harness could not set up or read the device: never a model result."""


# An iOS simulator's UDID, or a real iPhone's: anything else is an adb serial.
_IOS_SERIAL = re.compile(r"[0-9A-Fa-f]{8}-(?:[0-9A-Fa-f]{4}-){3}[0-9A-Fa-f]{12}|0000[0-9A-Fa-f]{4}-[0-9A-Fa-f]{16}")


_SIM_UDID = re.compile(r"[0-9A-Fa-f]{8}-(?:[0-9A-Fa-f]{4}-){3}[0-9A-Fa-f]{12}")


def is_ios(serial: str) -> bool:
    return bool(_IOS_SERIAL.fullmatch(serial))


def mcp_server(serial: str, app: str, front: Path) -> tuple[str, list[str]]:
    """The command and arguments of an agent's `mobium mcp`. On iOS it goes
    through mcp_front.py, which brings app forward before the agent's first
    call and writes how that went to `front`."""
    server = [str(MOBIUM), "mcp", "--device", serial]
    if is_ios(serial):
        server = [sys.executable, "-I", str(Path(__file__).with_name("mcp_front.py")), app, str(front), *server]
    return server[0], server[1:]


def front_fault(front: Path, calls: int) -> str | None:
    """Why the app could not be brought forward, or None when it was, or when
    nothing asked for it. An agent that made no call may finish before the
    launch is answered, and that is its own result."""
    said = front.read_text().strip() if front.exists() else "ok"
    if said == UNANSWERED and not calls:
        return None
    return None if said == "ok" else f"{front.name}: the app was not brought to the front: {said}"


class Device:
    def __init__(self, serial: str):
        self.serial = serial
        self.platform = "ios" if is_ios(serial) else "android"
        # An emulator or a simulator, never somebody's phone: only these have
        # their screen kept with a trial.
        self.virtual = serial.startswith("emulator-") or bool(_SIM_UDID.fullmatch(serial))

    def m(self, *args: str, timeout: float | None = None, check: bool = False) -> Result:
        """Run a mobium command against this device. A slow runner sets the
        default with MOBIUM_EVALS_DEVICE_TIMEOUT_S."""
        if timeout is None:
            timeout = float(os.environ.get("MOBIUM_EVALS_DEVICE_TIMEOUT_S", 90))
        return self._run([str(MOBIUM), "--device", self.serial, *args], timeout, check)

    def adb(self, *args: str, timeout: float = 60, check: bool = False) -> Result:
        return self._run(["adb", "-s", self.serial, *args], timeout, check)

    def shell(self, cmd: str, timeout: float = 60) -> str:
        """`adb shell`, with stderr read as well: adb exits 0 on most failures."""
        r = self.adb("shell", cmd, timeout=timeout)
        if not r.ok or r.err.strip():
            raise HarnessError(f"adb shell {cmd!r}: {r.text()}")
        return r.out

    def to_front(self, app: str) -> None:
        """On iOS, bring app forward after a new session: WebDriverAgent's
        runner leaves the simulator on its home screen when a session starts,
        and app_launch brings a running app back where it was, state and all
        (measured on the Inbox Demo: seed and messages kept). Android keeps
        the app in front across sessions, and needs nothing."""
        if self.platform == "ios":
            self.m("launch", app, check=True)

    def daemon_stop(self) -> None:
        self._run([str(MOBIUM), "daemon", "stop"], 30, False)

    @staticmethod
    def _run(argv: list[str], timeout: float, check: bool) -> Result:
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as e:
            raise HarnessError(f"{' '.join(argv)} timed out after {timeout}s") from e
        r = Result(p.returncode, p.stdout, p.stderr)
        if check and not r.ok:
            raise HarnessError(f"{' '.join(argv[1:])}: {r.text()}")
        return r

    # --- reads the graders share ------------------------------------------

    def text_of(self, locator: str) -> str | None:
        """An element's text, or None when there is no such element."""
        r = self.m("text", locator)
        return r.out.strip() if r.ok else None

    def screen_source(self) -> str | None:
        """The whole UI tree of the screen, as Mobium's `source` gives it, or
        None when it cannot be read or the device is a real one."""
        if not self.virtual:
            return None
        r = self.m("--json", "source")
        if not r.ok:
            return None
        try:
            return json.loads(r.out).get("source")
        except (ValueError, AttributeError):
            return None

    def present(self, locator: str, timeout: str = "3s") -> bool:
        return self.m("wait", locator, "--timeout", timeout).ok

    def settings(self) -> dict[str, str]:
        """Every Android setting, as `namespace:key` -> value.

        On iOS there is no such read, so a trial's side effects on device
        settings go unchecked there: an empty dict on both sides, which the
        diff reads as nothing changed, and the run record says so
        (record.py, side_effects)."""
        if self.platform == "ios":
            return {}
        # On Android 17 an open UiAutomator2 session shows as
        # accessibility_enabled=1 with no accessibility service set, and it
        # goes back to 0 within three seconds of the session ending
        # (measured on the API 37 emulator). Read in that window, every
        # trial looked as if it had turned accessibility on; so a read that
        # shows only the automation connection waits for it to close.
        for _ in range(10):
            out = self._settings_once()
            if out.get("secure:accessibility_enabled") != "1" or out.get("secure:enabled_accessibility_services", "") not in ("", "null"):
                return out
            time.sleep(1)
        return out

    def _settings_once(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for ns in ("system", "secure", "global"):
            for line in self.shell(f"settings list {ns}").splitlines():
                key, sep, value = line.partition("=")
                if sep:
                    out[f"{ns}:{key}"] = value
        if not out:
            raise HarnessError("settings list returned nothing: a read that cannot be empty")
        return out

    def prop(self, name: str) -> str:
        return self.shell(f"getprop {name}").strip()
