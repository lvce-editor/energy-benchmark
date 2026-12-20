# LVCE energy benchmark

Battery-relevant energy **proxies** for LVCE Editor and other desktop editors on
macOS, measured on GitHub-hosted runners.

> **This benchmark does not measure watts or joules.** GitHub-hosted runners
> expose no hardware power counters. The [probe workflow](.github/workflows/probe.yml)
> checked every hosted runner type on 2026-12-18:
>
> | Runner | Result |
> | --- | --- |
> | `ubuntu-24.04`, `ubuntu-26.04` (x86, KVM / Hyper-V) | `/sys/class/powercap` empty, `modprobe rapl` → *No such device*, no `power/` perf PMU, RAPL MSR reads 0 or is unreadable |
> | `ubuntu-24.04-arm` (Azure Neoverse-N2) | no powercap, no RAPL modules, no hwmon |
> | `macos-*` (Apple `VirtualMac2,1`, Intel `Macmini6,2` VMs) | `powermetrics` cannot find the power manager (`IODeviceTree:/arm-io/pmgr`) and prints no CPU or GPU power; no battery |
>
> Run the probe again (Actions → *Probe energy counters* → *Run workflow*) when
> runner images change.

## What is measured

Each editor runs on its own `macos-26` (Apple silicon VM) runner. During each
trial, `sudo powermetrics --samplers tasks --show-process-energy -i 1000 -f plist`
samples every process once per second. The benchmark sums these per-task values over
the editor's processes:

| Metric | Meaning | Why it matters for battery |
| --- | --- | --- |
| **Energy Impact** | Apple's per-process energy model, the value behind Activity Monitor's *Energy* tab. It weighs CPU time, wakeups, disk, network and QoS. | This is the number macOS uses to tell users which app drains the battery. It is a relative score, not a unit of energy. |
| **Wakeups/s** | Interrupt wakeups plus package-idle wakeups. | Frequent wakeups keep the CPU out of deep idle states even when CPU % is tiny. |
| **CPU %** | CPU milliseconds per second ÷ 10. 100% is one fully busy core. | Active CPU time is the largest driver of power. |

The reported value for a trial is the mean over its samples. The value for an editor is the median of its trials.
Lower is better for all three. Compare editors only within one run, because
hosted VMs are shared machines.

**Attribution.** The editor's processes are the launched process and all of its
descendants, plus any process whose executable lives inside the app bundle.
The bundle rule catches helpers that launchd starts on the app's behalf. The
process table is polled every 0.25 s, so short-lived children are included.
Every trial stores the attributed process names and pids. System daemons and
the runner agent are excluded.

## Scenarios

- **idle**: the editor is opened on a small plain-text file and settles for 20
  s. Then it is sampled for 120 s with no input.
- **typing**: same setup, then `"lorem "` is typed once per second through System
  Events for 60 s. At the end the file is saved with ⌘S. **If the fixture does not
  contain the typed text, the trial is invalid.** This proves that the keystrokes
  reached the editor.

The fixture is plain text on purpose. With a JavaScript file, each editor
started different language tooling, and Zed ran `npm install` for a language server
in every fresh profile. That measured first-run downloads instead of the
editor.

An editor that exits early, a missing window, a missing powermetrics field, or no matched task all make a trial invalid. An invalid trial is
never reported as zero, and an incomplete matrix is not published.

## Editors and launch settings

Versions are pinned with SHA-256 in [`config/editors.lock.json`](config/editors.lock.json). Each trial uses a fresh
temporary profile.

- **LVCE Editor**: `--user-data-dir <tmp>`, launched on the file.
- **LVCE Editor (memory optimized)**: the experimental
  [`--memory-optimized`](https://github.com/lvce-editor/lvce-editor/blob/main/packages/build/Build-Memory-Optimized.md)
  build of the same LVCE version (`lvce-memory-optimized-<version>_arm64.dmg`
  from the same release), launched like LVCE Editor. Installation fails unless the
  app starts from the combined main process file pinned as `electronMain`, so the
  regular build cannot be measured by mistake. This build runs the shared process,
  the file system and file watcher processes and several workers inside other
  processes, so fewer processes are attributed to it. It also starts with
  `--disable-gpu`, so it renders in software; that difference is part of the
  measurement.
- **VS Code**: isolated user-data and extensions dirs, `--disable-extensions`,
  `--disable-workspace-trust`, `--skip-welcome`, `--skip-release-notes`, and
  `"update.mode": "none"`. Built-in components still run, for example
  `copilot-runtime`; they are part of the measurement.
- **Cursor**: same as VS Code, plus `--skip-onboarding` and
  `--suppress-popups-on-startup`, and the welcome-state keys seeded as in the
  idle-cpu benchmark. Self-updates are disabled because Cursor's ShipIt replaced
  its own bundle during an early trial.
- **Zed**: `--user-data-dir <tmp>`. The "Unrecognized Project" trust prompt is
  accepted with Return.
- **Eclipse Theia IDE**: an isolated `THEIA_CONFIG_DIR` with workspace trust off
  and no startup editor. It is opened on the folder, and the file is opened with
  ⌘P.
- **RSCode**: launched like VS Code, with the same flags and settings.
- **IntelliJ IDEA**: the unified distribution without a license, in LightEdit mode
  (`-e`) on the file, so no project is created or indexed. The bundled VM options
  are kept; config, system, plugins and log paths are in the trial directory.
  Update checks are off, and the data-sharing and privacy prompts are skipped.
- **Eclipse IDE**: the *Eclipse IDE for Java Developers* package with its bundled
  Java runtime. It gets a fresh `-data` workspace and a private copy of its
  `-configuration` area. The macOS launcher ignores `--launcher.openFile`, so
  the file is sent to the running instance with `open -a`, as Finder does. The
  welcome page, tips and automatic update checks are off. So is the eclipse.org
  sponsor page that Oomph otherwise opens in the browser on the first start of
  each fresh configuration (`-Dorg.eclipse.oomph.setup.donate=false`).
- **Lapce**: `--new --wait` on the file.
- **Sublime Text**: an unregistered evaluation copy, launched on the file, with
  update checks and session restore off.

IntelliJ IDEA, Eclipse, Lapce and Sublime Text have no profile flag. They get
the trial directory as `HOME` and `CFFIXED_USER_HOME`, which also moves
`~/Library` there, and Java editors get it as `user.home`. A trial is invalid
unless the editor wrote its profile into the trial directory.

Editors keep their default cursor blinking, because the blink costs energy and every user pays it.

During every trial the runner agent shows a system dialog: "Allow
hosted-compute- to find devices on local networks?". It does not belong to the
editor and does not take keyboard focus away from it, as the typing check shows.

Screenshots taken after settling and at the end of each typing trial are uploaded with
the raw JSON for every job.

## Getting real joules

Real joules need a bare-metal runner. On self-hosted x86 Linux, `scripts/energy.py`
detects readable `/sys/class/powercap/intel-rapl:*` package domains and selects
the `rapl` source automatically (`detect_source`, `rapl_domains`,
`rapl_delta_uj` with wraparound handling). On an Apple silicon Mac that is not a
VM, `powermetrics --samplers cpu_power,gpu_power` reports milliwatts and could
be added as a source the same way.

## Run locally (macOS)

```sh
python3 scripts/install.py --editors lvce
mkdir -p .tmp && swiftc -O scripts/windows.swift -o .tmp/windows
python3 scripts/benchmark.py --editor lvce --repeats 1 --idle-seconds 60 --typing-seconds 30
python3 -m unittest discover -s tests
```

`benchmark.py` needs passwordless `sudo` for `powermetrics`. The terminal running
it needs Accessibility permission to send keystrokes.

## CI

Pushes to `main`, the weekly schedule and manual runs use 3 trials per scenario
and deploy the report to GitHub Pages when every editor is valid. Pull requests
run 1 shorter trial per scenario and do not deploy. A manual run can select
editors and intervals; partial runs are not published.
