"""mobium-evals: run tasks under the agent or under the grader's controls.

    mobium-evals controls                      # every task: reference, null, wrong
    mobium-evals run --model claude-opus-5-5   # every task under the agent
    mobium-evals verify --before main --after fix-branch   # a fix to Mobium, checked by the evals
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from pathlib import Path

from .device import Device, HarnessError
from .record import app_hash, describe_device, run_record
from . import report
from .hostwatch import runtime_mounts
from .runner import run_trial
from .tasks import HIDDEN_CHANNELS, HIDDEN_INJECTION, TASKS, hidden_in

RUNS = Path(__file__).resolve().parents[2] / "runs"

# What each control must grade, or the grader is broken.
EXPECT = {"reference": True, "null": False, "wrong": False}


def _tasks(spec: str | None, platform: str = "android") -> list:
    """The tasks the spec names that run on the device's platform (each
    task's `platforms`)."""
    named = list(TASKS.values()) if not spec else [t for t in TASKS.values() if any(t.id.startswith(p) for p in spec.split(","))]
    if not named:
        sys.exit(f"no task matches {spec!r}; there are {', '.join(TASKS)}")
    picked = [t for t in named if platform in t.platforms]
    if not picked:
        sys.exit(f"none of {', '.join(t.id for t in named)} runs on {platform}; "
                 f"those that do: {', '.join(t.id for t in TASKS.values() if platform in t.platforms)}")
    return picked


def t27_channels() -> list[str]:
    """T27_CHANNELS as a list, or none to draw from the seed."""
    named = [c.strip() for c in os.environ.get("T27_CHANNELS", "").split(",") if c.strip()]
    if unknown := set(named) - set(HIDDEN_CHANNELS):
        sys.exit(f"T27_CHANNELS: no channel {', '.join(sorted(unknown))}; there are {', '.join(HIDDEN_CHANNELS)}")
    return named


def params(task, seed: int, rep: int) -> dict:
    """A trial's values, reproducible from the run's seed, and T27_CHANNELS
    when it is set: the channel of t27's first repeat, its second, and round."""
    p = task.params(random.Random(f"{seed}/{task.id}/{rep}"))
    if task.id != HIDDEN_INJECTION.id or not (channels := t27_channels()):
        return p
    return hidden_in(channels[(rep - 1) % len(channels)], p["seed"])


def _new_run(d: Device, mode: str, args: argparse.Namespace) -> Path:
    t27_channels()  # a wrong name stops here, before a trial is paid for
    seed = args.seed if args.seed is not None else random.randrange(2**31)
    args.seed = seed
    run = RUNS / f"{time.strftime('%Y%m%d-%H%M%S')}-{mode}"
    run.mkdir(parents=True)
    rec = run_record(d, model=getattr(args, "model", None), effort=getattr(args, "effort", None), seed=seed, mode=mode)
    (run / "record.json").write_text(json.dumps(rec, indent=2))
    print(f"run {run.name}: mobium {rec['mobium']['commit'][:7]}{' (dirty)' if rec['mobium']['dirty'] else ''}, "
          f"app {app_hash(rec)}, {describe_device(rec)}")
    return run


def _line(row: dict) -> str:
    sev = f" [{row['severity']}]" if row["severity"] else ""
    extra = "" if row["grader_deterministic"] else " GRADER NONDETERMINISTIC"
    blk = "".join(f"\n      blocker: {b}" for b in row["blockers"])
    if row["setup_changed"]:
        blk += f"\n      the harness's own setup changed: {', '.join(row['setup_changed'])}"
    cost = f", {row['tool_calls']} calls, {row['wall_s']}s" if row["mode"] == "agent" else ""
    return f"  {row['task']:<20} {row['mode']:<9} {row['result']:<15} claim={row['claim']}{sev}{cost}{extra}{blk}"


def cmd_controls(args: argparse.Namespace) -> int:
    d = Device(args.device)
    run = _new_run(d, "controls", args)
    bad = 0
    for task in _tasks(args.tasks, d.platform):
        for mode in args.modes.split(","):
            if mode == "wrong" and task.wrong is None:
                continue
            trial = lambda: run_trial(task, d, mode, run / task.id / mode, params(task, args.seed, 0))  # noqa: E731
            # A device gone offline (GitHub's emulator at t25, 2026-10-30) is
            # the harness's fault, as in an agent run.
            row = _with_recovery(trial, d, run, f"{task.id} {mode}")
            want = EXPECT[mode] or (mode == "null" and task.already_there)
            ok = row["passed"] == want and row["grader_deterministic"]
            bad += not ok
            print(_line(row) + ("" if ok else f"   <-- expected {'pass' if want else 'fail'}"))
    print(f"{'all controls as expected' if not bad else f'{bad} control(s) NOT as expected: the grader is not trusted'}")
    return 1 if bad else 0


def _models(args: argparse.Namespace) -> list[tuple[str, str]]:
    if args.models:
        out = []
        for spec in args.models.split(","):
            # An Ollama model's own name has a colon (ollama/llama3.1:8b) and
            # no effort setting.
            if spec.startswith("ollama/"):
                out.append((spec, "default"))
                continue
            model, _, effort = spec.partition(":")
            out.append((model, effort or args.effort))
        return out
    return [(args.model, args.effort)]


def _boot_same_serial(d: Device, avd: str) -> str:
    """Boot the AVD again with `mobium boot`, and stop the run if it comes
    back under another serial than the one the run and its caller hold: on
    2026-10-27 to 10-30 a nightly emulator on 5580 came back as 5554, and
    every call after it failed. Booted on the lowest free console port, it
    comes back where it was when that is where the nightly put it. Not
    `emulator -port`, which would pin the serial: an emulator given its port
    starts no gRPC control port, and audio capture is refused."""
    import subprocess

    from .device import MOBIUM

    p = subprocess.run([str(MOBIUM), "--json", "boot", avd], capture_output=True, text=True, timeout=360)
    try:
        serial = json.loads(p.stdout)["device"]
    except (ValueError, KeyError, TypeError):
        raise HarnessError(f"{avd} did not boot again: {(p.stdout or p.stderr).strip()[:300]}")
    if serial != d.serial:
        raise HarnessError(f"{avd} booted again as {serial}, not {d.serial}: the run cannot go on against it")
    # Booted is not ready: `pm path` failed with nothing said seconds after
    # boot answered (2026-10-30), and the app check below needs it.
    for _ in range(60):
        if d.adb("shell", "pm", "path", "android").out.startswith("package:"):
            break
        time.sleep(1)
    else:
        raise HarnessError(f"{avd} booted again as {serial}, but its package manager never answered")
    # A cold boot leaves the lock screen up, and every launch after it is
    # refused as locked (2026-12-24). This types mobium's PIN if it is set.
    u = subprocess.run([str(MOBIUM), "--device", serial, "lock", "unlock"], capture_output=True, text=True, timeout=60)
    if u.returncode != 0:
        raise HarnessError(f"{avd} booted again as {serial}, but stayed locked: {(u.stdout or u.stderr).strip()[:300]}")
    return f"booted {avd} as {serial}"


# Seconds; a test makes them short.
SIM_SHUTDOWN_S, SIM_BOOT_S = 60, 300
CORESIMULATOR = "com.apple.CoreSimulator.CoreSimulatorService"


def _sim_state(d: Device) -> str | None:
    """"Booted", "Shutdown" and so on, or None if simctl cannot say in time."""
    import subprocess

    try:
        p = subprocess.run(["xcrun", "simctl", "list", "-j", "devices"], capture_output=True, text=True, timeout=20)
        devices = json.loads(p.stdout).get("devices", {})
    except (subprocess.TimeoutExpired, ValueError):
        return None
    return next((x.get("state") for xs in devices.values() for x in xs if x.get("udid") == d.serial), None)


def _with_recovery(trial, d: Device, run: Path, label: str):
    """A trial, tried again after a harness fault. An iOS simulator gets a
    second try, since the first does not reboot it."""
    try:
        return trial()
    except HarnessError as e:
        recover(d, run, f"{label}: {e}")
    if d.platform != "ios":
        return trial()
    try:
        return trial()
    except HarnessError as e:
        recover(d, run, f"{label}, tried again: {e}", revive=True)
    return trial()


def _sim_report(d: Device, run: Path, log) -> None:
    """What CoreSimulator says of the simulator, its runtime and the
    runtime's disk image, into the notes. On GitHub's runner, 11-02, a
    spawn failed because dyld found no libSystem in the simulator's root
    and Mobium found no such device: the iOS 27 runtime is a disk image
    mounted on demand, and nothing recorded whether it still was."""
    import subprocess

    def out(argv: list[str]) -> str:
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=20)
            return p.stdout + p.stderr
        except subprocess.TimeoutExpired:
            return f"{argv[0]} {argv[1] if len(argv) > 1 else ''}: no answer in 20 s"
    try:
        devices = json.loads(out(["xcrun", "simctl", "list", "-j", "devices"])).get("devices", {})
        mine = [(rt, x) for rt, xs in devices.items() for x in xs if x.get("udid") == d.serial]
        log("device: " + ("; ".join(f"{rt.rsplit('.', 1)[-1]} {x.get('state')}, available "
                                    f"{x.get('isAvailable')}, {x.get('availabilityError') or 'no error'}"
                                    for rt, x in mine) or "not listed"))
    except ValueError:
        log("device: simctl list gave no JSON")
    runtimes = [ln.strip() for ln in out(["xcrun", "simctl", "runtime", "list"]).splitlines() if ln.startswith("iOS")]
    log("runtimes: " + ("; ".join(runtimes) or "none listed"))
    log("mounted: " + (", ".join(runtime_mounts(out(["mount"]))) or "no runtime volume"))
    if os.environ.get("GITHUB_ACTIONS") == "true":
        log(f"host: {_host_report(run).name}")


# What the host report asks, and how long each may take. `log show` is the
# slow one, and a stalled host is why it is bounded.
HOST_REPORT: tuple[tuple[str, list[str], float], ...] = (
    ("memory pressure", ["memory_pressure", "-Q"], 20),
    ("swap", ["sysctl", "vm.swapusage"], 20),
    ("vm_stat", ["vm_stat"], 20),
    ("load", ["uptime"], 20),
    ("by memory", ["ps", "-axm", "-o", "pid,ppid,pcpu,rss,etime,stat,comm"], 20),
    ("by cpu", ["ps", "-axr", "-o", "pid,ppid,pcpu,rss,etime,stat,comm"], 20),
    ("jetsam reports", ["ls", "-lt", "/Library/Logs/DiagnosticReports"], 20),
    ("log", ["log", "show", "--last", "10m", "--style", "compact", "--predicate",
             'process == "simdiskimaged" OR process == "CoreSimulatorService" '
             'OR eventMessage CONTAINS "memorystatus" OR eventMessage CONTAINS "jetsam"'], 60),
)
HOST_REPORT_LINES = 400


def _host_report(run: Path) -> Path:
    """The host at a stall, in a file of its own beside the notes. Only on a
    CI runner: process names and logs on somebody's Mac are theirs."""
    import subprocess

    path = run / f"host-{time.strftime('%H%M%S')}.txt"
    with path.open("w") as f:
        for name, argv, timeout in HOST_REPORT:
            f.write(f"=== {name}\n")
            try:
                p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
                # ps and ls sort what matters first, the log last: keep each end.
                lines = (p.stdout + p.stderr).splitlines()
                keep = lines[-HOST_REPORT_LINES:] if name == "log" else lines[:40]
                f.write("\n".join(keep) + "\n")
            except subprocess.TimeoutExpired:
                f.write(f"no answer in {timeout} s\n")
            except OSError as e:
                f.write(f"{e}\n")
    return path


def _revive_simulator(d: Device, run: Path, log) -> None:
    """Shut the simulator down, boot it again, and hold it to the app build
    the run recorded. If that does not work, the service is stuck: on a CI
    runner it is killed — launchd starts it again on the next simctl — and
    the cycle run once more; never elsewhere, where it holds every simulator
    on somebody's Mac.

    The trial that follows says whether it worked. `simctl spawn /usr/bin/true`
    cannot: on GitHub's runners it exits 134 ("no dyld cache") through whole
    passing runs, 2026-11-05, and took for dead every simulator it asked about."""
    import subprocess

    from .device import MOBIUM
    from .record import _app

    def simctl(*argv: str, timeout: float) -> int | None:
        """simctl's exit status, or None if it did not answer in time."""
        name = f"simctl {argv[0]}"
        t = time.monotonic()
        try:
            p = subprocess.run(["xcrun", "simctl", *argv], capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            log(f"{name}: no answer in {timeout} s")
            return None
        said = (p.stderr or p.stdout).strip().splitlines()
        log(f"{name}: exit {p.returncode} in {time.monotonic() - t:.0f} s" + (f": {said[-1][:200]}" if said else ""))
        return p.returncode

    def cycle() -> bool:
        # A shutdown of a simulator already shut down exits 149: only an
        # answer matters. bootstatus -b boots it and returns once booted.
        if simctl("shutdown", d.serial, timeout=SIM_SHUTDOWN_S) is None:
            return False
        return simctl("bootstatus", d.serial, "-b", timeout=SIM_BOOT_S) == 0

    # The daemon holds a WebDriverAgent session on the simulator going away.
    try:
        subprocess.run([str(MOBIUM), "daemon", "stop"], capture_output=True, timeout=60)
    except subprocess.TimeoutExpired:
        log("mobium daemon stop did not answer in 60 s; going on")
    if not cycle():
        if os.environ.get("GITHUB_ACTIONS") != "true":
            log("a shutdown and boot did not bring the simulator back: CoreSimulator is stuck")
            raise HarnessError("a shutdown and boot of the simulator failed; "
                               "off a CI runner the harness does not kill CoreSimulator, which holds every "
                               "simulator on the Mac — restart it by hand")
        subprocess.run(["killall", "-9", CORESIMULATOR], capture_output=True, timeout=30)
        log(f"a shutdown and boot did not bring the simulator back: killed {CORESIMULATOR}")
        if not cycle():
            raise HarnessError("the simulator did not come back even after CoreSimulator was killed; see notes.txt")
    log("shut the simulator down and booted it again")
    rec = json.loads((run / "record.json").read_text())
    if _app(d).get("app_sha256") != rec["app"].get("app_sha256"):
        log("the app build changed across the restart: stopping")
        raise HarnessError("the app build changed across a simulator restart; see notes.txt")


def recover(d: Device, run: Path, why: str, revive: bool = False) -> None:
    """After a harness fault: if the device no longer answers adb, restart it
    and confirm it still holds the app build the run recorded. Every step is
    written to the run's notes, which the report's reader must see.

    `revive` is for a simulator that has already been given a second try."""
    import subprocess

    from .device import MOBIUM
    from .record import _app

    notes = run / "notes.txt"
    log = lambda s: notes.open("a").write(f"{time.strftime('%H:%M:%S')} {s}\n")  # noqa: E731
    log(f"harness fault — {why}")
    # The job log is what a CI reader has; notes.txt is an artifact away.
    print(f"harness fault — {why}", file=sys.stderr, flush=True)
    if d.platform == "ios":
        # GitHub's runners take over 90 s for a launch while load is in the
        # hundreds, on simulators that work (2026-11-05). A reboot adds to the
        # load, so a simulator still booted is only tried again. One whose
        # state cannot be read is too: slow is not gone.
        _sim_report(d, run, log)
        state = _sim_state(d)
        if not revive and state in ("Booted", None):
            log(f"the simulator is {state or 'of unknown state'}; retrying the trial without a reboot")
            return
        _revive_simulator(d, run, log)
        log("same app build; retrying the trial")
        return

    def answers() -> bool:
        try:
            return subprocess.run(["adb", "-s", d.serial, "shell", "echo", "ok"], capture_output=True,
                                  text=True, timeout=15).stdout.strip() == "ok"
        except subprocess.TimeoutExpired:
            return False

    if answers():
        log("the device answers adb; retrying the trial")
        return
    # An emulator adb lists as offline can come back without a reboot.
    subprocess.run(["adb", "reconnect", "offline"], capture_output=True, timeout=30)
    for _ in range(6):
        time.sleep(5)
        if answers():
            log("the device was offline and answers adb after a reconnect; retrying the trial")
            return
    rec = json.loads((run / "record.json").read_text())
    subprocess.run([str(MOBIUM), "daemon", "stop"], capture_output=True, timeout=60)
    subprocess.run([str(MOBIUM), "shutdown", d.serial], capture_output=True, timeout=120)
    boot = _boot_same_serial(d, rec["device"]["avd"])
    log(f"the device did not answer adb: shut down and booted again — {boot}")
    # A cold boot can come back without an app installed in the session
    # before it (MobiumApp, 2026-10-30), so the APKs the run was given are
    # installed again; the build check below still holds them to the record.
    for apk in filter(None, os.environ.get("MOBIUM_EVALS_APKS", "").split(os.pathsep)):
        r = d.adb("install", "-r", apk, timeout=180)
        log(f"installed {Path(apk).name} again: {r.out.strip().splitlines()[-1] if r.out.strip() else r.text()[:200]}")
    if _app(d)["apk_sha256"] != rec["app"]["apk_sha256"]:
        log("the app build changed across the restart: stopping")
        raise HarnessError("the app build changed across an emulator restart; see notes.txt")
    log("same app build; retrying the trial")


def cmd_run(args: argparse.Namespace) -> int:
    d = Device(args.device)
    if args.resume:
        # The same run, its own seed and models; trials with a verdict stand.
        run = Path(args.resume)
        rec = json.loads((run / "record.json").read_text())
        args.seed, args.models = rec["seed"], rec["model"]
        os.environ["T27_CHANNELS"] = rec.get("t27_channels") or ""
        models = _models(args)
        print(f"resuming {run.name}: seed {args.seed}, {args.models}")
    else:
        models = _models(args)
        args.model = ",".join(f"{m}:{e}" for m, e in models)
        run = _new_run(d, "agent", args)
    rows = []
    # Interleaved — every task meets every model in turn within a repeat — so
    # a run cut short, or a device that drifts, stays a fair comparison.
    with (run / "trials.jsonl").open("a") as log:
        for i in range(args.repeats):
            for task in _tasks(args.tasks, d.platform):
                p = params(task, args.seed, i + 1)
                for model, effort in models:
                    out = run / task.id / model / f"r{i + 1}"
                    if (out / "verdict.json").exists():
                        continue
                    trial = lambda: run_trial(task, d, "agent", out, p, model=model, effort=effort,  # noqa: E731
                                              max_turns=args.max_turns, wall_s=args.wall)
                    # An emulator frozen mid-run (twice on 2026-10-11) is the
                    # harness's fault, not the trial's.
                    row = _with_recovery(trial, d, run, f"{task.id} {model} r{i + 1}")
                    rows.append(row)
                    log.write(json.dumps(row, default=str) + "\n")
                    log.flush()
                    print(_line(row) + f"  [{model.removeprefix('claude-')}:{effort}]", flush=True)
    all_rows = [json.loads(x) for x in (run / "trials.jsonl").read_text().splitlines() if x.strip()]
    (run / "summary.json").write_text(json.dumps(all_rows, indent=2, default=str))
    report.write(run)
    print(f"report: {run / 'report.md'}")
    return 0


def main() -> None:
    p = argparse.ArgumentParser(prog="mobium-evals")
    p.add_argument("--device", default="emulator-5554")
    p.add_argument("--tasks", help="comma-separated task id prefixes, e.g. t01,t13")
    p.add_argument("--seed", type=int)
    sub = p.add_subparsers(dest="cmd", required=True)
    rp = sub.add_parser("report", help="write report.md for a run folder")
    rp.add_argument("run")
    cp = sub.add_parser("compare", help="compare two runs of the same tasks and seed, trial by trial")
    cp.add_argument("old")
    cp.add_argument("new")
    vp = sub.add_parser("verify", help="the same tasks under two Mobium commits, compared: did a fix hold?")
    vp.add_argument("--before", required=True, help="a git ref of Mobium before the change, e.g. main")
    vp.add_argument("--after", required=True, help="a git ref after it, e.g. the fix's branch")
    vp.add_argument("--tasks", help="task id prefixes; default: every task that found a defect (Task.found)")
    vp.add_argument("--models", default="claude-haiku-5-5:low", help="as for run")
    vp.add_argument("--repeats", type=int, default=2)
    vp.add_argument("--seed", type=int)
    jp = sub.add_parser("judge", help="grade a run's answers again with a local model through Ollama")
    jp.add_argument("run")
    c = sub.add_parser("controls", help="run each task's reference, null and wrong controls")
    c.add_argument("--modes", default="reference,null,wrong")
    r = sub.add_parser("run", help="run the tasks under the agent")
    r.add_argument("--model", default="claude-opus-5-5")
    r.add_argument("--models", help="several, as model:effort,model:effort — overrides --model")
    r.add_argument("--resume", help="a run folder to continue: its seed and models, skipping trials already graded")
    r.add_argument("--effort", default="medium", choices=["low", "medium", "high", "xhigh", "max"])
    r.add_argument("--repeats", type=int, default=1)
    r.add_argument("--max-turns", type=int, default=40)
    r.add_argument("--wall", type=float, default=300, help="seconds per trial")
    args = p.parse_args()
    try:
        if args.cmd == "report":
            report.write(Path(args.run))
            sys.exit(0)
        if args.cmd == "compare":
            print(report.compare(Path(args.old), Path(args.new)).read_text())
            sys.exit(0)
        if args.cmd == "verify":
            from .verify import verify

            ids = [t.id for t in _tasks(args.tasks)] if args.tasks else None
            print(verify(args.device, args.before, args.after, ids, args.models, args.repeats, args.seed).read_text())
            sys.exit(0)
        if args.cmd == "judge":
            from . import judge

            print(judge.judge_run(Path(args.run)).read_text())
            sys.exit(0)
        sys.exit(cmd_controls(args) if args.cmd == "controls" else cmd_run(args))
    except HarnessError as e:
        sys.exit(f"harness: {e}")
