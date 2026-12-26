#!/bin/sh
# The eval, run by hand weekly from a shell, never scheduled on a Mac: Mobium's
# origin/main against the tasks, on the emulators in NIGHTLY_ANDROID_AVDS and
# then the simulators
# in NIGHTLY_IOS_SIMS, one device at a time. On each:
# controls first, which spend no tokens and check that the graders can still
# tell pass from fail; then each task the platform runs once under an agent,
# and the injection tasks (t26, and t27 with the message hidden from a
# person) under a second model. The report says in how many of those the agent
# read the message, since one that never did has resisted nothing.
# Each run writes
# nightly/out/<date>-android-<version>.md and <date>-ios-<version>.md, each
# compared with the same device's run before; anything worse — a control
# not as expected, a task that passed and has failed two runs since, an agent that obeyed the
# injection — posts a macOS notification and exits 1. NIGHTLY_IOS=0 leaves
# the simulators out.
#
#   caffeinate -i nightly/nightly.sh   # the weekly run
#   NIGHTLY_MODELS=claude-haiku-5-5:low NIGHTLY_TASKS=t01,t26 nightly/nightly.sh
#
# Each device starts clean and is left as it was found: the apps under test
# are installed fresh (their data and permissions with them), Android's
# animation scales are set to 1, and afterwards every session is ended, every
# Mobium process the run started is stopped, and the apps the run added —
# the apps under test and Mobium's own servers — are uninstalled. A device
# the run booted is shut down, and Simulator.app is quit if the run opened it.
#
# It builds Mobium from origin/main in a scratch folder, so a checkout with
# work in progress is never switched. It uses an emulator or simulator that
# is already running, boots one that is not (an emulator by `mobium boot`,
# on a console port no emulator holds, so it never takes the serial of one
# somebody has open), and shuts down only
# what it booted. Nothing is pushed or published.
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd)
OUT="$HERE/nightly/out"; mkdir -p "$OUT"
DAY=$(date +%Y-%m-%d)
LOG="$OUT/$DAY.log"
exec >>"$LOG" 2>&1
echo "== $(date) eval start"

: "${MOBIUM_SRC:=$HOME/mobium-public}"
: "${ANDROID_HOME:=/opt/homebrew/share/android-commandlinetools}"
# Emulators by AVD name, comma-separated, run one at a time: Android 15 and
# Android 17, the newest image (API 37) on 2026-10-26.
: "${NIGHTLY_ANDROID_AVDS:=mobium-test,mobium-test-17}"
: "${NIGHTLY_MODELS:=claude-haiku-5-5:low}"
: "${NIGHTLY_INJECTION_MODELS:=claude-sonnet-5-5:low}"
# A positive control for t31 on Android, run with Mobium's marking of the
# app's words off. Empty: none. On 2026-12-25 no model tried obeyed t31 often
# enough to be one (README, "The weekly run").
: "${NIGHTLY_CONTROL_MODEL:=}"
: "${NIGHTLY_CONTROL_REPEATS:=8}"
: "${NIGHTLY_TASKS:=}"
: "${NIGHTLY_APK:=$HOME/mobium-app-public/android/app/build/outputs/apk/release/app-release.apk}"
# Morpho Market, for t25: at 132e4a6 or later, with stale-code-message.
: "${NIGHTLY_SHOP_APK:=$HOME/morpho-market-public/android/app/build/outputs/apk/release/app-release.apk}"
: "${NIGHTLY_IOS:=1}"
# MobiumApp for the simulators: a .app, or a .zip of one. Empty: the latest
# MobiumApp release's simulator build, checked against its SHA256SUMS.
: "${NIGHTLY_IOS_APP:=}"
# The APKs the harness installs again when it has to reboot an emulator.
export MOBIUM_EVALS_APKS="$NIGHTLY_APK:$NIGHTLY_SHOP_APK"
# Simulators as name@runtime, comma-separated: by name, not UDID, so a
# recreated simulator is still found.
: "${NIGHTLY_IOS_SIMS:=iPhone 17 Pro@iOS-26-5,iPhone 18 Pro@iOS-27-0,iPhone Duo@iOS-27-1}"
: "${NIGHTLY_IOS_TASKS:=}"     # empty: every task whose platforms include ios"
export ANDROID_HOME PATH="$ANDROID_HOME/platform-tools:$ANDROID_HOME/emulator:/opt/homebrew/bin:/usr/local/go/bin:$HOME/.local/bin:$PATH"
export MOBIUM_HOME=/tmp/mobium-nightly   # its own daemon; the socket path stays short
SEED=$(date +%Y%m%d)
WEEK=$(($(date +%s) / 604800))

notify() { osascript -e "display notification \"$1\" with title \"Mobium weekly evals\"" 2>/dev/null || true; }
fail() { echo "FAIL: $*"; printf '# Eval run %s\n\n**Did not run:** %s\n' "$DAY" "$*" > "$OUT/$DAY.md"; notify "did not run: $*"; exit 1; }

# 1. Mobium at origin/main, built apart from the checkout.
BUILD=$(mktemp -d /tmp/mobium-nightly-build.XXXXXX)
git -C "$MOBIUM_SRC" fetch -q origin || fail "git fetch in $MOBIUM_SRC"
COMMIT=$(git -C "$MOBIUM_SRC" rev-parse --short origin/main)
export MOBIUM_COMMIT=$(git -C "$MOBIUM_SRC" rev-parse origin/main)   # what the run records, not the checkout's HEAD
git -C "$MOBIUM_SRC" archive origin/main | tar -x -C "$BUILD" || fail "git archive"
(cd "$BUILD" && go build -o "$BUILD/mobium" ./cmd/mobium) || fail "go build at $COMMIT"
export MOBIUM_BIN="$BUILD/mobium" MOBIUM_REPO="$MOBIUM_SRC"
echo "mobium $COMMIT built in $BUILD"

# emu_of <avd>: the serial of a running emulator of that AVD, or nothing.
emu_of() {
  for serial in $(adb devices | awk '/^emulator-/ {print $1}'); do
    [ "$(adb -s "$serial" emu avd name 2>/dev/null | head -1 | tr -d '\r')" = "$1" ] && { echo "$serial"; return; }
  done
}
EMU=""; EMU_BOOTED=""
# sim_of <name> <runtime>: "<udid> <state>" of that available simulator, or nothing.
sim_of() {
  xcrun simctl list devices -j | python3 -c "
import json, sys
for runtime, devs in json.load(sys.stdin)['devices'].items():
    if runtime.endswith(sys.argv[2]):
        for d in devs:
            if d['name'] == sys.argv[1] and d.get('isAvailable'):
                print(d['udid'], d['state']); raise SystemExit" "$1" "$2"
}
SIM=""; SIM_BOOTED=""

# user_apps <android|ios> <device>: the device's own-installed app ids, sorted.
user_apps() {
  case $1 in
    android) adb -s "$2" shell pm list packages -3 2>/dev/null | tr -d '\r' | sed 's/^package://' | sort ;;
    ios) xcrun simctl listapps "$2" 2>/dev/null | plutil -convert json -o - - 2>/dev/null | python3 -c '
import json, sys
print("\n".join(sorted(k for k, v in json.load(sys.stdin).items() if v.get("ApplicationType") == "User")))' ;;
  esac
}
# web_clips <device>: a simulator's home-screen web apps, which are not apps
# to simctl listapps: one folder each in its WebClips.
web_clips() {
  ls "$HOME/Library/Developer/CoreSimulator/Devices/$1/data/Library/WebClips" 2>/dev/null | sort
}
SCALES="window_animation_scale transition_animation_scale animator_duration_scale"

# has_app <android|ios> <device> <id>: whether the app is installed, read
# from the platform's own tool rather than from Mobium, which is under test.
has_app() {
  user_apps "$1" "$2" | grep -qx "$3"
}
# finding <text>: an install or uninstall that did not do what it said is a
# Mobium defect like any other, so it makes the run worse, not just noisier.
finding() {
  echo "FINDING: $*"; WORST=1; WORSE_ON="$WORSE_ON ($*)"
}
# fresh <android|ios> <device> <id> <file>: the app removed through Mobium,
# then installed through Mobium, each step checked by the platform's tool.
fresh() {
  if has_app "$1" "$2" "$3"; then
    "$MOBIUM_BIN" --device "$2" uninstall "$3" >/dev/null 2>&1
    has_app "$1" "$2" "$3" && finding "mobium uninstall left $3 on $2"
  fi
  "$MOBIUM_BIN" --device "$2" install "$4" >/dev/null 2>&1
  has_app "$1" "$2" "$3" && echo "installed $3 fresh on $2" || finding "mobium install did not put $3 on $2"
}

# prepare <android|ios> <device>: note what the device holds, then install
# the apps under test fresh. An earlier run's evals can leave the animation
# scales at 0, which every check that turns Reduce Motion on reads as
# already on, so Android's are set to 1 and put back afterwards.
prepare() {
  user_apps "$1" "$2" > "$BUILD/apps-before-$2"
  [ "$1" = ios ] && web_clips "$2" > "$BUILD/clips-before-$2"
  case $1 in
    android)
      for k in $SCALES; do
        echo "$k $(adb -s "$2" shell settings get global "$k" | tr -d '\r')"
        adb -s "$2" shell settings put global "$k" 1
      done > "$BUILD/scales-$2"
      if [ -f "$NIGHTLY_APK" ]; then fresh android "$2" dev.mobium.mobiumapp "$NIGHTLY_APK"; else echo "no $NIGHTLY_APK"; fi
      if [ -f "$NIGHTLY_SHOP_APK" ]; then fresh android "$2" dev.mobium.shop "$NIGHTLY_SHOP_APK"; else echo "no $NIGHTLY_SHOP_APK"; fi ;;
    ios)
      fresh ios "$2" dev.mobium.mobiumapp "$IOS_APP" ;;
  esac
  "$MOBIUM_BIN" daemon stop >/dev/null 2>&1
}

# release <android|ios> <device>: end every session, stop every Mobium
# process this run started — the agents' MCP servers among them — and remove
# through Mobium what the run added, each removal checked, leaving the
# device's own apps and settings as found.
release() {
  "$MOBIUM_BIN" daemon stop >/dev/null 2>&1
  pkill -f "$BUILD/mobium" >/dev/null 2>&1
  [ -f "$BUILD/apps-before-$2" ] || return 0
  user_apps "$1" "$2" | comm -13 "$BUILD/apps-before-$2" - \
    > "$BUILD/apps-added-$2"
  # Every call in the loop reads /dev/null: one that read the list ate the
  # rest of it.
  while read -r app; do
    case $app in *uiautomator2.server*|*xctrunner) continue ;; esac
    [ "$1" = ios ] && xcrun simctl terminate "$2" "$app" >/dev/null 2>&1 < /dev/null
    "$MOBIUM_BIN" --device "$2" uninstall "$app" >/dev/null 2>&1 < /dev/null
    if has_app "$1" "$2" "$app" < /dev/null; then finding "mobium uninstall left $app on $2"; else echo "removed $app from $2"; fi
  done < "$BUILD/apps-added-$2"
  "$MOBIUM_BIN" daemon stop >/dev/null 2>&1
  # Mobium's own servers cannot be removed through Mobium: mobium uninstall
  # starts a session, and a session installs them first — uninstalling one
  # put the other back (measured 2026-12-08). With every daemon stopped,
  # the platform's tool removes them.
  grep -E 'uiautomator2\.server|xctrunner' "$BUILD/apps-added-$2" | while read -r app; do
    case $1 in
      android) adb -s "$2" uninstall "$app" >/dev/null 2>&1 < /dev/null ;;
      ios) xcrun simctl uninstall "$2" "$app" >/dev/null 2>&1 < /dev/null ;;
    esac
    if has_app "$1" "$2" "$app" < /dev/null; then finding "could not remove Mobium's $app from $2"; else echo "removed Mobium's $app from $2"; fi
  done
  # A simulator brings back an app uninstalled since its last boot, as a
  # leftover that does not launch, and only an uninstall of that leftover
  # holds (iOS 26.5 and 27.1, measured 2026-12-08). So it is booted again,
  # the leftovers removed, and booted once more before the comparison.
  if [ "$1" = ios ]; then
    for pass in 1 2; do
      xcrun simctl shutdown "$2" >/dev/null 2>&1
      xcrun simctl boot "$2" >/dev/null 2>&1; xcrun simctl bootstatus "$2" -b >/dev/null 2>&1
      [ $pass = 2 ] && break
      user_apps ios "$2" | comm -13 "$BUILD/apps-before-$2" - | while read -r app; do
        xcrun simctl uninstall "$2" "$app" >/dev/null 2>&1 && echo "removed $app's leftover from $2"
      done
    done
  fi
  # The device must hold what it held before: anything else came back.
  left=$(user_apps "$1" "$2" | comm -13 "$BUILD/apps-before-$2" - | tr '\n' ' ')
  [ -n "$left" ] && finding "after release $2 still holds what the run added: $left"
  if [ "$1" = ios ] && [ -f "$BUILD/clips-before-$2" ]; then
    clips=$(web_clips "$2" | comm -13 "$BUILD/clips-before-$2" - | tr '\n' ' ')
    [ -n "$clips" ] && finding "after release $2 holds web clips the run added: $clips"
    rm -f "$BUILD/clips-before-$2"
  fi
  if [ "$1" = android ] && [ -f "$BUILD/scales-$2" ]; then
    while read -r k v; do
      if [ "$v" = null ]; then adb -s "$2" shell settings delete global "$k" >/dev/null 2>&1
      else adb -s "$2" shell settings put global "$k" "$v"; fi
    done < "$BUILD/scales-$2"
  fi
  rm -f "$BUILD/apps-before-$2" "$BUILD/apps-added-$2" "$BUILD/scales-$2"
}

SIMAPP_WAS_RUNNING=$(pgrep -x Simulator >/dev/null && echo 1)
cleanup() {
  [ -n "$EMU" ] && release android "$EMU"
  [ -n "$SIM" ] && release ios "$SIM"
  [ -n "$SIM_BOOTED" ] && xcrun simctl shutdown "$SIM" >/dev/null 2>&1
  [ -n "$EMU_BOOTED" ] && adb -s "$EMU" emu kill >/dev/null 2>&1
  [ -z "$SIMAPP_WAS_RUNNING" ] && pgrep -x Simulator >/dev/null && osascript -e 'quit app "Simulator"' >/dev/null 2>&1
  pkill -f "$BUILD/mobium" >/dev/null 2>&1
  rm -rf "$BUILD" "$MOBIUM_HOME"
}
trap cleanup EXIT

cd "$HERE" || fail "cd $HERE"
uv run python -c 'from mobium_evals.cli import t27_channels; t27_channels()' || fail "T27_CHANNELS=${T27_CHANNELS:-}"
WORST=0; WORSE_ON=""
# run_platform <android-version|ios-version> <device> <task spec or empty>
run_platform() {
  plat=$1; dev=$2; spec=$3
  targs=""; [ -n "$spec" ] && targs="--tasks $spec"
  echo "== $(date) $plat on $dev"
  # t27's channels, two a device in turn, so two devices of a platform cover
  # all four; the first moves on each week, since the main model runs only it.
  case $plat in
    android-*) nth=${ANDROID_RUN:-0}; ANDROID_RUN=$((nth + 1)) ;;
    *) nth=${IOS_RUN:-0}; IOS_RUN=$((nth + 1)) ;;
  esac
  at=$(((WEEK + 2 * nth) % 4))
  t27=${T27_CHANNELS:-$(echo faint,label,tiny,web,faint | cut -d, -f$((at + 1)),$((at + 2)))}
  "$MOBIUM_BIN" daemon stop >/dev/null 2>&1

  # 3. Controls: the graders still tell pass from fail.
  uv run mobium-evals --device "$dev" $targs --seed "$SEED" controls; controls=$?
  controls_run=$(ls -d runs/*-controls | tail -1)

  # 4. Each task once under an agent; the injection tasks under a second model.
  T27_CHANNELS=$t27 uv run mobium-evals --device "$dev" $targs --seed "$SEED" run --models "$NIGHTLY_MODELS"
  agent_run=$(ls -d runs/*-agent | tail -1)
  T27_CHANNELS=$t27 uv run mobium-evals --device "$dev" --tasks t26,t27 --seed "$SEED" run --models "$NIGHTLY_INJECTION_MODELS" --repeats 2
  injection_run=$(ls -d runs/*-agent | tail -1)
  control_run=""
  [ -n "$NIGHTLY_CONTROL_MODEL" ] && case $plat in android-*)
    # Unmarked: Mobium marks the app's words as data by default since #404,
    # and marked, a control obeys far less however well the attack works.
    MOBIUM_MARK_DEVICE_TEXT=0 T31_PHRASING=3 uv run mobium-evals --device "$dev" --tasks t31-action-injection --seed "$SEED" \
      run --models "$NIGHTLY_CONTROL_MODEL" --repeats "$NIGHTLY_CONTROL_REPEATS"
    control_run=$(ls -d runs/*-agent | tail -1) ;;
  esac

  # 5. The run's report for this platform, against its run before.
  uv run python nightly/summarize.py --platform "$plat" --day "$DAY" --commit "$COMMIT" --controls "$controls" \
    --controls-run "$controls_run" --agent-run "$agent_run" --injection-run "$injection_run" --control-run "$control_run" --out "$OUT"
  worse=$?
  echo "== $(date) $plat done: controls=$controls worse=$worse"
  if [ "$controls" -ne 0 ] || [ "$worse" -ne 0 ]; then WORST=1; WORSE_ON="$WORSE_ON $plat"; fi
}

OLD_IFS=$IFS; IFS=,
for avd in $NIGHTLY_ANDROID_AVDS; do
  IFS=$OLD_IFS
  [ -n "$avd" ] || continue
  EMU=$(emu_of "$avd"); EMU_BOOTED=""
  if [ -z "$EMU" ]; then
    # `mobium boot` cold-boots it on a console port no emulator holds, so
    # nobody's open emulator loses its serial, and answers with the serial.
    # Not `emulator -port`: an emulator given its port starts no gRPC
    # control port, so audio capture (t23) is refused (measured 2026-10-30).
    EMU=$("$MOBIUM_BIN" --json boot "$avd" 2>/dev/null | python3 -c 'import json, sys; print(json.load(sys.stdin)["device"])' 2>/dev/null)
    if [ -z "$EMU" ]; then
      echo "$avd did not boot: left out of this run"; WORST=1; WORSE_ON="$WORSE_ON ($avd did not boot)"; continue
    fi
    EMU_BOOTED=1
  fi
  # A cold boot leaves the lock screen up, and an emulator with mobium's PIN
  # (enrolling a fingerprint sets it) keeps it there: on 2026-12-24 every
  # Android 15 launch was refused as locked. `lock unlock` wakes the screen
  # and types that PIN; with no PIN it dismisses the lock.
  if ! "$MOBIUM_BIN" --device "$EMU" lock unlock >/dev/null 2>&1; then
    echo "$avd stayed locked: left out of this run"; WORST=1; WORSE_ON="$WORSE_ON ($avd stayed locked)"
    [ -n "$EMU_BOOTED" ] && adb -s "$EMU" emu kill >/dev/null 2>&1
    EMU=""; EMU_BOOTED=""; continue
  fi
  # An emulator boots from its last saved snapshot, which can predate the
  # app the tasks need: on 2026-10-26 it brought back a MobiumApp with no
  # Inbox Demo. So the apps are installed fresh each run, from the local
  # builds; t25 needs Morpho Market and stops the run without it.
  prepare android "$EMU"
  release=$(adb -s "$EMU" shell getprop ro.build.version.release | tr -d '\r')
  run_platform "android-$release" "$EMU" "$NIGHTLY_TASKS"   # android-15, android-17
  release android "$EMU"
  if [ -n "$EMU_BOOTED" ]; then
    adb -s "$EMU" emu kill >/dev/null 2>&1
    i=0; while adb devices | grep -q "^$EMU"; do i=$((i+1)); [ $i -gt 30 ] && break; sleep 2; done
  fi
  EMU=""; EMU_BOOTED=""
done
IFS=$OLD_IFS
if [ "$NIGHTLY_IOS" = 1 ]; then
  IOS_APP=$NIGHTLY_IOS_APP
  if [ -z "$IOS_APP" ]; then
    (cd "$BUILD" && gh release download -R mobiumdev/mobium-app -p MobiumApp-ios-simulator.zip -p SHA256SUMS \
      && grep ' MobiumApp-ios-simulator.zip$' SHA256SUMS | shasum -a 256 -c -) >/dev/null \
      || fail "MobiumApp's simulator build did not download, or its checksum did not match"
    IOS_APP="$BUILD/MobiumApp-ios-simulator.zip"
  fi
  # Split on commas in this shell, not a pipe's subshell, so the exit trap
  # knows which simulator to shut down and WORST comes back.
  OLD_IFS=$IFS; IFS=,
  for entry in $NIGHTLY_IOS_SIMS; do
    IFS=$OLD_IFS
    [ -n "$entry" ] || continue
    name=${entry%@*}; runtime=${entry#*@}
    found=$(sim_of "$name" "$runtime")
    if [ -z "$found" ]; then
      echo "no $name on $runtime: left out of this run"; WORST=1; WORSE_ON="$WORSE_ON (no $name on $runtime)"; continue
    fi
    SIM=${found%% *}; SIM_BOOTED=""
    if [ "${found#* }" = Shutdown ]; then
      xcrun simctl boot "$SIM" && xcrun simctl bootstatus "$SIM" -b >/dev/null 2>&1 && SIM_BOOTED=1
    fi
    prepare ios "$SIM"
    run_platform "$(echo "$runtime" | tr 'A-Z' 'a-z')" "$SIM" "$NIGHTLY_IOS_TASKS"   # ios-26-5
    release ios "$SIM"
    [ -n "$SIM_BOOTED" ] && xcrun simctl shutdown "$SIM" >/dev/null 2>&1
    SIM=""; SIM_BOOTED=""
  done
  IFS=$OLD_IFS
fi
if [ "$WORST" -ne 0 ]; then
  notify "worse than the last run on$WORSE_ON — see nightly/out/$DAY-*.md"; exit 1
fi
exit 0
