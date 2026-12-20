"""Measure energy proxies for one installed editor on macOS."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import time

from energy import attribute_samples, detect_source, editor_processes, parse_ps, process_role, split_plists

ROOT = Path(__file__).resolve().parent.parent
LOCK = ROOT / "config/editors.lock.json"
APPS = ROOT / ".tmp/apps"
WINDOWS = ROOT / ".tmp/windows"
SCENARIOS = ("idle", "typing")
TYPING_WORD = "lorem "
TYPING_MARKER = "lorem lorem"
# The memory optimized LVCE build launches like the regular one.
LVCE_IDS = {"lvce", "lvce-memory-optimized"}
# Diagnostic Chromium trace (--chrome-trace-dir). Tracing adds overhead, so traced
# runs are marked in the protocol and are never used for the published report.
CHROME_TRACE_CATEGORIES = ("toplevel", "devtools.timeline", "disabled-by-default-devtools.timeline.frame", "v8.execute",
                           "disabled-by-default-v8.cpu_profiler", "blink", "cc", "viz", "gpu", "benchmark", "__metadata")
VSCODE_FAMILY = {"vscode", "cursor", "rscode"}
# Editors without a profile flag read their settings from the home directory.
# CoreFoundation ignores HOME but honors CFFIXED_USER_HOME, which also moves
# ~/Library (application support and Java preferences) into the trial directory.
HOME_PROFILE_IDS = {"intellij", "eclipse", "lapce", "sublime"}
# Proof that an editor really used the trial home instead of the runner's.
PROFILE_MARKERS = {
    "intellij": "idea/log/idea.log",
    "eclipse": "eclipse-workspace/.metadata/version.ini",
    "lapce": "Library/Application Support/dev.lapce.Lapce-Stable",
    "sublime": "Library/Application Support/Sublime Text/Installed Packages",
}
# Self-updates are not steady-state editor work: Cursor's ShipIt replaced its
# own bundle in the middle of a measurement before this was set.
VSCODE_SETTINGS = {"update.mode": "none"}
THEIA_SETTINGS = {"security.workspace.trust.enabled": False, "workbench.startupEditor": "none"}
SUBLIME_SETTINGS = {"update_check": False, "hot_exit": "disabled", "remember_open_files": False}
# Appended to IntelliJ's bundled VM options. The consent properties skip the
# data sharing and privacy policy prompts of a fresh profile.
INTELLIJ_OPTIONS = (
    "-Djb.consents.confirmation.enabled=false",
    "-Djb.privacy.policy.text=<!--999.999-->",
    "-Didea.trust.all.projects=true",
    "-Didea.initially.ask.config=never",
    "-Dide.show.tips.on.startup.default.value=false",
)
ECLIPSE_PREFERENCES = {
    "org.eclipse.ui.prefs": "showIntro=false\n",
    "org.eclipse.ui.ide.prefs": "SHOW_TIPS_AND_TRICKS=false\nEXIT_PROMPT_ON_CLOSE_LAST_WINDOW=false\n",
    "org.eclipse.equinox.p2.ui.sdk.scheduler.prefs": "enabled=false\n",
}
CURSOR_WELCOME_VALUES = {
    "cursorai/donotchange/privacyMode": "true",
    "workbench.services.onFirstStartupService.isVeryFirstTime": "false",
    "cursorAuth/stripeMembershipType": "free",
    "src.vs.platform.reactivestorage.browser.reactiveStorageServiceImpl.persistentStorage.applicationUser": json.dumps(
        {"authenticationSettings": {"githubLoggedIn": False}}, separators=(",", ":")
    ),
}
# Plain text on purpose: a source file starts language tooling that differs per
# editor (Zed ran `npm install` for a JS language server in every fresh profile),
# which would measure first-run downloads instead of the editor.
FIXTURE = """Energy benchmark fixture.

This plain text file is opened by every editor in the benchmark.
"""


class TrialError(RuntimeError):
    pass


def load_editor(editor_id):
    for editor in json.loads(LOCK.read_text()):
        if editor["id"] == editor_id:
            return editor
    raise ValueError(f"unknown editor: {editor_id}")


def installed(editor):
    manifest_path = APPS / editor["id"] / "install.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"install first: python3 scripts/install.py --editors {editor['id']}")
    manifest = json.loads(manifest_path.read_text())
    app = APPS / editor["id"] / manifest["app"]
    return app, APPS / editor["id"] / manifest["executable"]


def command_for(editor, executable, home, workspace, fixture):
    profile = str(home / "profile")
    editor_id = editor["id"]
    if editor_id in LVCE_IDS:
        return [str(executable), "--user-data-dir", profile, str(fixture)]
    if editor_id in VSCODE_FAMILY:
        return [str(executable), "--user-data-dir", profile, "--extensions-dir", str(home / "extensions"),
                "--disable-extensions", "--disable-workspace-trust", "--skip-welcome", "--skip-release-notes",
                "--new-window", *(["--skip-onboarding", "--suppress-popups-on-startup"] if editor_id == "cursor" else []),
                str(workspace), str(fixture)]
    if editor_id == "zed":
        return [str(executable), "--user-data-dir", profile, str(fixture)]
    if editor_id == "theia":
        return [str(executable), str(workspace)]
    if editor_id == "intellij":
        # LightEdit (-e) opens the single file without creating or indexing a project.
        return [str(executable), "nosplash", "dontReopenProjects", "-e", str(fixture)]
    if editor_id == "eclipse":
        # The fixture is sent to the running instance in after_ready: the macOS
        # launcher ignores --launcher.openFile.
        return [str(executable), "-nosplash", "-data", str(home / "eclipse-workspace"),
                "-configuration", str(home / "eclipse-configuration")]
    if editor_id == "lapce":
        # Without --wait, Lapce relaunches itself detached and the launched process exits.
        return [str(executable), "--new", "--wait", str(fixture)]
    if editor_id == "sublime":
        return [str(executable), str(fixture)]
    raise ValueError(f"no launch adapter for {editor_id}")


def chrome_trace_switches(trace_file, seconds):
    """Chromium startup tracing switches; the trace is written when ``seconds`` after launch have passed."""
    return [f"--trace-startup={','.join(CHROME_TRACE_CATEGORIES)}", f"--trace-startup-file={trace_file}",
            f"--trace-startup-duration={int(seconds)}"]


def terminate(process):
    if not process:
        return
    for sig, timeout in ((signal.SIGTERM, 10), (signal.SIGKILL, 5)):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            return
        try:
            process.wait(timeout=timeout)
            return
        except subprocess.TimeoutExpired:
            continue


def kill_stragglers(app):
    """Helpers re-parented to launchd survive killpg; stop anything still running from the bundle."""
    subprocess.run(["pkill", "-9", "-f", str(app)], check=False)


def snapshot(root_pid, app):
    text = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,comm="], capture_output=True, text=True, check=True).stdout
    return editor_processes(parse_ps(text), root_pid, str(app))


def process_roles(pids):
    """Roles (renderer, gpu-process, utility:...) of the tracked processes that are still running."""
    if not pids:
        return {}
    text = subprocess.run(["ps", "-o", "pid=,args=", "-p", ",".join(str(pid) for pid in sorted(pids))],
                          capture_output=True, text=True, check=False).stdout
    roles = {}
    for line in text.splitlines():
        fields = line.strip().split(None, 1)
        if fields and fields[0].isdigit():
            roles[fields[0]] = process_role(fields[1] if len(fields) > 1 else "")
    return roles


def windows():
    result = subprocess.run([str(WINDOWS)], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise TrialError(f"window helper failed: {result.stderr.strip()}")
    return json.loads(result.stdout)


def wait_for_window(process, app, timeout):
    """Ready means a normal-layer, editor-sized window owned by the editor's process tree."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise TrialError(f"editor exited during startup ({process.returncode})")
        pids = snapshot(process.pid, app)
        for window in windows():
            if window["pid"] in pids and window["layer"] == 0 and window["width"] >= 400 and window["height"] >= 300:
                return window
        time.sleep(0.5)
    raise TrialError(f"no editor window appeared within {timeout} s")


def osascript(script):
    result = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise TrialError(f"osascript failed: {result.stderr.strip()}")
    return result.stdout.strip()


def focus(pid):
    osascript(f'tell application "System Events" to set frontmost of (first process whose unix id is {pid}) to true')


def prepare_cursor_profile(executable, home, workspace, environment):
    """Initialize Cursor once, then seed its version-specific welcome state (as in idle-cpu)."""
    database = home / "profile/User/globalStorage/state.vscdb"
    process = None
    try:
        process = subprocess.Popen([str(executable), "--user-data-dir", str(home / "profile"), "--extensions-dir",
                                    str(home / "extensions"), "--disable-extensions", "--skip-onboarding",
                                    "--suppress-popups-on-startup", str(workspace)],
                                   env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   start_new_session=True)
        deadline = time.monotonic() + 60
        while not database.exists() and time.monotonic() < deadline:
            if process.poll() is not None:
                raise TrialError(f"Cursor exited while creating its profile ({process.returncode})")
            time.sleep(0.25)
        if not database.exists():
            raise TrialError("Cursor did not create its profile database")
        time.sleep(2)
    finally:
        terminate(process)
    with sqlite3.connect(database, timeout=10) as connection:
        connection.executemany("INSERT OR REPLACE INTO ItemTable (key, value) VALUES (?, ?)",
                               CURSOR_WELCOME_VALUES.items())


def prepare_profile(editor, app, home, environment):
    if editor["id"] in HOME_PROFILE_IDS:
        environment["HOME"] = str(home)
        environment["CFFIXED_USER_HOME"] = str(home)
    if editor["id"] == "intellij":
        bundled = (app / "Contents/bin/idea.vmoptions").read_text().rstrip("\n").splitlines()
        options = home / "idea.vmoptions"
        options.write_text("\n".join([*bundled, *INTELLIJ_OPTIONS, f"-Duser.home={home}"]) + "\n")
        (home / "idea.properties").write_text("".join(f"idea.{name}.path={home / 'idea' / name}\n"
                                                      for name in ("config", "system", "plugins", "log")))
        updates = home / "idea/config/options/updates.xml"
        updates.parent.mkdir(parents=True)
        updates.write_text('<application><component name="UpdatesConfigurable">'
                           '<option name="CHECK_NEEDED" value="false" /></component></application>\n')
        environment["IDEA_VM_OPTIONS"] = str(options)
        environment["IDEA_PROPERTIES"] = str(home / "idea.properties")
    if editor["id"] == "eclipse":
        # A private copy of the configuration area keeps the OSGi cache out of the app bundle.
        shutil.copytree(app / "Contents/Eclipse/configuration", home / "eclipse-configuration")
        preferences = home / "eclipse-workspace/.metadata/.plugins/org.eclipse.core.runtime/.settings"
        preferences.mkdir(parents=True)
        for name, values in ECLIPSE_PREFERENCES.items():
            (preferences / name).write_text("eclipse.preferences.version=1\n" + values)
        # The launcher passes eclipse.ini's -vmargs to the in-process JVM; Java
        # takes user.home from the passwd database, not HOME. Oomph opens the
        # eclipse.org sponsor page in the browser on the first start of every
        # fresh configuration unless org.eclipse.oomph.setup.donate is false.
        environment["JAVA_TOOL_OPTIONS"] = f"-Duser.home={home} -Dorg.eclipse.oomph.setup.donate=false"
    if editor["id"] == "sublime":
        settings = home / "Library/Application Support/Sublime Text/Packages/User/Preferences.sublime-settings"
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps(SUBLIME_SETTINGS, indent=2) + "\n")
    if editor["id"] in VSCODE_FAMILY:
        settings = home / "profile/User/settings.json"
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(json.dumps(VSCODE_SETTINGS, indent=2) + "\n")
    if editor["id"] == "theia":
        # Theia's backend resolves its config directory from HOME / THEIA_CONFIG_DIR.
        config = home / ".theia-ide"
        config.mkdir(parents=True, exist_ok=True)
        (config / "settings.json").write_text(json.dumps(THEIA_SETTINGS, indent=2) + "\n")
        environment["HOME"] = str(home)
        environment["THEIA_CONFIG_DIR"] = str(config)


def after_ready(editor, app, window_pid, fixture):
    """Bring the fixture into a focused editor where a launch argument cannot."""
    if editor["id"] == "zed":
        # Zed asks whether to trust the new worktree; Return accepts ("Trust and Continue").
        focus(window_pid)
        osascript('tell application "System Events" to key code 36')
        time.sleep(2)
    if editor["id"] == "theia":
        # Theia opens the folder only; use Quick Open to open the fixture file.
        focus(window_pid)
        osascript('tell application "System Events" to keystroke "p" using command down')
        time.sleep(2)
        osascript(f'tell application "System Events" to keystroke "{fixture.name}"')
        time.sleep(2)
        osascript('tell application "System Events" to key code 36')
        time.sleep(3)
    if editor["id"] == "eclipse":
        # An open-documents Apple event to the running instance, as when a file is opened from Finder.
        subprocess.run(["open", "-a", str(app), str(fixture)], check=True, capture_output=True)
        time.sleep(5)


def window_titles(pid):
    """Window titles through Accessibility, as evidence of which document each editor shows."""
    try:
        return osascript(f'tell application "System Events" to get name of every window of '
                         f'(first process whose unix id is {pid})')
    except TrialError as error:
        return f"unavailable: {error}"


def screenshot(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["screencapture", "-x", str(path)], check=False, capture_output=True)


def measure(process, app, seconds, scenario, focus_pid):
    """Run powermetrics for ``seconds`` while tracking the editor tree (and typing, if asked)."""
    with tempfile.NamedTemporaryFile(prefix="powermetrics-", suffix=".plist", delete=False) as output:
        output_path = Path(output.name)
    seen: dict[int, str] = {}
    typed = 0
    with output_path.open("wb") as sink:
        sampler = subprocess.Popen(
            ["sudo", "-n", "powermetrics", "--samplers", "tasks", "--show-process-energy",
             "-i", "1000", "-n", str(int(seconds)), "-f", "plist"],
            stdout=sink, stderr=subprocess.PIPE)
        next_key = time.monotonic()
        deadline = time.monotonic() + seconds + 30
        while sampler.poll() is None:
            if time.monotonic() > deadline:
                sampler.kill()
                raise TrialError("powermetrics did not finish")
            if process.poll() is not None:
                sampler.kill()
                raise TrialError(f"editor exited during measurement ({process.returncode})")
            seen.update(snapshot(process.pid, app))
            if scenario == "typing" and time.monotonic() >= next_key:
                osascript(f'tell application "System Events" to keystroke "{TYPING_WORD}"')
                typed += 1
                next_key += 1.0
            time.sleep(0.25)
        stderr = sampler.stderr.read().decode(errors="replace")
    if sampler.returncode != 0:
        raise TrialError(f"powermetrics failed ({sampler.returncode}): {stderr[-2000:]}")
    data = output_path.read_bytes()
    output_path.unlink()
    samples = split_plists(data)
    result = attribute_samples(samples, set(seen))
    result["trackedProcesses"] = {str(pid): name for pid, name in sorted(seen.items())}
    result["processRoles"] = process_roles(seen)
    first_task = next((task for sample in samples for task in sample.get("tasks", []) if task.get("pid") in seen), {})
    result["powermetricsTaskKeys"] = sorted(first_task)
    result["typedChunks"] = typed
    return result


def trial(editor, scenario, settle_seconds, sample_seconds, screens, chrome_trace=None):
    """``chrome_trace`` is an optional ``(trace_file, seconds)`` pair for a diagnostic Chromium trace."""
    app, executable = installed(editor)
    with tempfile.TemporaryDirectory(prefix=f"energy-{editor['id']}-") as directory:
        home = Path(directory)
        workspace = home / "workspace"
        workspace.mkdir()
        fixture = workspace / "energy.txt"
        fixture.write_text(FIXTURE)
        environment = {**os.environ, "ELECTRON_NO_ATTACH_CONSOLE": "1"}
        stdout_path, stderr_path = home / "stdout.log", home / "stderr.log"
        process = None
        try:
            prepare_profile(editor, app, home, environment)
            if editor["id"] == "cursor":
                prepare_cursor_profile(executable, home, workspace, environment)
            with stdout_path.open("w") as stdout, stderr_path.open("w") as stderr:
                command = command_for(editor, executable, home, workspace, fixture)
                if chrome_trace:
                    command[1:1] = chrome_trace_switches(*chrome_trace)
                process = subprocess.Popen(command,
                                           cwd=workspace, env=environment, stdout=stdout, stderr=stderr,
                                           start_new_session=True)
            window = wait_for_window(process, app, timeout=90)
            focus(window["pid"])
            after_ready(editor, app, window["pid"], fixture)
            titles = window_titles(window["pid"])
            time.sleep(settle_seconds)
            screenshot(screens / f"{editor['id']}-{scenario}-ready.png")
            if scenario == "typing":
                focus(window["pid"])
            result = measure(process, app, sample_seconds, scenario, window["pid"])
            if scenario == "typing":
                focus(window["pid"])
                osascript('tell application "System Events" to keystroke "s" using command down')
                time.sleep(3)
                screenshot(screens / f"{editor['id']}-{scenario}-end.png")
                if TYPING_MARKER not in fixture.read_text():
                    raise TrialError("typed text was not saved to the fixture; keystrokes did not reach the editor")
            marker = PROFILE_MARKERS.get(editor["id"])
            if marker and not (home / marker).exists():
                raise TrialError(f"{marker} is missing; the editor did not use the trial profile")
            result.update({"valid": True, "pid": process.pid, "windowOwnerPid": window["pid"], "windowTitles": titles})
            return result
        except (OSError, ValueError, TrialError, subprocess.SubprocessError) as error:
            screenshot(screens / f"{editor['id']}-{scenario}-error.png")
            return {"valid": False, "error": str(error), "pid": process.pid if process else None,
                    "stdout": stdout_path.read_text(errors="replace")[-4000:] if stdout_path.exists() else "",
                    "stderr": stderr_path.read_text(errors="replace")[-4000:] if stderr_path.exists() else ""}
        finally:
            terminate(process)
            kill_stragglers(app)
            time.sleep(2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--editor", required=True)
    parser.add_argument("--scenarios", default=",".join(SCENARIOS))
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--settle-seconds", type=float, default=20)
    parser.add_argument("--idle-seconds", type=int, default=120)
    parser.add_argument("--typing-seconds", type=int, default=60)
    parser.add_argument("--output", type=Path, default=ROOT / "results/results.json")
    parser.add_argument("--chrome-trace-dir", type=Path,
                        help="diagnostic: write a Chromium trace of each LVCE typing trial to this directory")
    parser.add_argument("--chrome-trace-seconds", type=int, default=50,
                        help="trace duration from launch; it must end before the typing trial ends")
    args = parser.parse_args()
    scenarios = args.scenarios.split(",")
    if set(scenarios) - set(SCENARIOS) or args.repeats < 1 or args.idle_seconds < 1 or args.typing_seconds < 1:
        parser.error("invalid scenario, repeat count or interval")
    source = detect_source()
    if source != "powermetrics-tasks":
        parser.error(f"benchmark.py measures macOS editors; detected source {source}")
    editor = load_editor(args.editor)
    screens = args.output.parent / "screens"
    results = {}
    for scenario in scenarios:
        seconds = args.idle_seconds if scenario == "idle" else args.typing_seconds
        results[scenario] = []
        for repeat in range(args.repeats):
            print(f"{editor['id']} {scenario} trial {repeat + 1}/{args.repeats}", flush=True)
            chrome_trace = None
            if args.chrome_trace_dir and scenario == "typing" and editor["id"] in LVCE_IDS:
                args.chrome_trace_dir.mkdir(parents=True, exist_ok=True)
                trace_file = args.chrome_trace_dir.resolve() / f"{editor['id']}-{scenario}-{repeat + 1}.json"
                chrome_trace = (trace_file, args.chrome_trace_seconds)
            result = trial(editor, scenario, args.settle_seconds, seconds, screens, chrome_trace)
            result["repeat"] = repeat + 1
            print(json.dumps({k: result.get(k) for k in ("valid", "error", "energyImpact", "cpuPercent", "wakeupsPerSecond")}), flush=True)
            results[scenario].append(result)
    payload = {
        "editor": editor,
        "install": json.loads((APPS / editor["id"] / "install.json").read_text()),
        "source": source,
        "protocol": {"settleSeconds": args.settle_seconds, "idleSeconds": args.idle_seconds,
                      "typingSeconds": args.typing_seconds, "typing": f"'{TYPING_WORD}' once per second via System Events",
                      "attribution": "launched process tree plus processes running from the app bundle",
                      "chromeTrace": bool(args.chrome_trace_dir)},
        "host": {"platform": platform.platform(), "machine": platform.machine(), "python": platform.python_version(),
                 "cpuCount": os.cpu_count(),
                 "model": subprocess.run(["sysctl", "-n", "hw.model"], capture_output=True, text=True).stdout.strip()},
        "scenarios": results,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, indent=2) + "\n")
    if not all(trial["valid"] for trials in results.values() for trial in trials):
        raise SystemExit("one or more trials were invalid")


if __name__ == "__main__":
    main()
