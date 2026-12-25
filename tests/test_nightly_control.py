"""t31's positive control runs on every Android platform and on no simulator.

run_platform is taken from nightly.sh as it is and run with a fake `uv`. From
2026-12-08 to 2026-12-24 it compared android-15 with android, so the control
never ran and nothing said so.
"""

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("platform, runs", [("android-15", True), ("android-17", True), ("ios-26-5", False)])
def test_control_runs_on_android(platform, runs, tmp_path):
    body = re.search(r"^run_platform\(\) \{.*?^\}", (ROOT / "nightly/nightly.sh").read_text(), re.M | re.S).group(0)
    (tmp_path / "runs/1-controls").mkdir(parents=True)
    (tmp_path / "runs/2-agent").mkdir()
    script = f"""set -u
uv() {{ echo "mark=${{MOBIUM_MARK_DEVICE_TEXT-default}} uv $*"; }}
MOBIUM_BIN=true SEED=1 DAY=d COMMIT=c OUT=o WORST=0 WORSE_ON=
NIGHTLY_MODELS=main NIGHTLY_INJECTION_MODELS=second NIGHTLY_CONTROL_MODEL=control NIGHTLY_CONTROL_REPEATS=8
{body}
run_platform {platform} dev ''
"""
    out = subprocess.run(["sh", "-c", script], cwd=tmp_path, capture_output=True, text=True, check=True).stdout
    assert ("--models control --repeats 8" in out) is runs
    assert ("--control-run runs/2-agent" in out) is runs
    # Marked, the control cannot obey; the tasks run as Mobium ships.
    for line in (x for x in out.splitlines() if " uv " in x):
        assert line.startswith("mark=0" if "--models control" in line else "mark=default"), line


@pytest.mark.parametrize("platform, said", [("android-15", True), ("ios-26-5", False)])
def test_the_report_says_when_the_control_did_not_run(platform, said, tmp_path):
    for r in ("c", "a", "i"):
        (tmp_path / r).mkdir()
        (tmp_path / r / "summary.json").write_text("[]")
    subprocess.run(["python3", str(ROOT / "nightly/summarize.py"), "--platform", platform, "--day", "2026-12-24",
                    "--commit", "c", "--controls", "0", "--controls-run", str(tmp_path / "c"), "--agent-run",
                    str(tmp_path / "a"), "--injection-run", str(tmp_path / "i"), "--control-run", "", "--out",
                    str(tmp_path)], check=True, capture_output=True)
    assert ("did not run" in (tmp_path / f"2026-12-24-{platform}.md").read_text()) is said
