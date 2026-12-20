import json
from pathlib import Path
import re
import sys
import tempfile
import unittest

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import benchmark
import install

EDITORS = json.loads((ROOT / "config/editors.lock.json").read_text())
BY_ID = {editor["id"]: editor for editor in EDITORS}
MEMORY_OPTIMIZED_MAIN = "packages/shared-process/dist-memory-optimized/mainProcessMain.js"


def write_app(root, main, files):
    app = root / "Lvce.app"
    package_json = app / "Contents/Resources/app/package.json"
    package_json.parent.mkdir(parents=True)
    package_json.write_text(json.dumps({"main": main}))
    for file in files:
        path = package_json.parent / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
    return app


class LockTest(unittest.TestCase):
    def test_workflow_matrix_matches_lock(self):
        workflow = (ROOT / ".github/workflows/benchmark.yml").read_text()
        matrix = re.search(r"^\s+editor: \[(.*)\]$", workflow, re.MULTILINE).group(1)
        self.assertEqual([item.strip() for item in matrix.split(",")], [editor["id"] for editor in EDITORS])

    def test_memory_optimized_lvce_is_pinned_next_to_the_same_lvce_version(self):
        regular, optimized = BY_ID["lvce"], BY_ID["lvce-memory-optimized"]
        self.assertEqual(optimized["version"], regular["version"])
        self.assertEqual(optimized["platform"], "macos-arm64")
        version = regular["version"]
        self.assertEqual(optimized["archive"], f"lvce-memory-optimized-{version}_arm64.dmg")
        self.assertEqual(optimized["url"], f"https://github.com/lvce-editor/lvce-editor/releases/download/{version}/"
                                           f"lvce-memory-optimized-{version}_arm64.dmg")
        self.assertEqual(regular["url"], f"https://github.com/lvce-editor/lvce-editor/releases/download/{version}/"
                                         f"lvce-{version}_arm64.dmg")
        self.assertRegex(optimized["sha256"], r"^[0-9a-f]{64}$")
        self.assertNotEqual(optimized["sha256"], regular["sha256"])
        self.assertEqual(optimized["electronMain"], MEMORY_OPTIMIZED_MAIN)
        self.assertNotIn("electronMain", regular)

    def test_editor_ids_and_archives_are_unique(self):
        self.assertEqual(len(BY_ID), len(EDITORS))
        self.assertEqual(len({editor["archive"] for editor in EDITORS}), len(EDITORS))


class LaunchTest(unittest.TestCase):
    def test_memory_optimized_lvce_launches_like_lvce(self):
        home, workspace, fixture = Path("/tmp/home"), Path("/tmp/home/workspace"), Path("/tmp/home/workspace/energy.txt")
        for editor_id in ("lvce", "lvce-memory-optimized"):
            command = benchmark.command_for(BY_ID[editor_id], Path("/apps/Lvce"), home, workspace, fixture)
            self.assertEqual(command, ["/apps/Lvce", "--user-data-dir", "/tmp/home/profile", str(fixture)])


    def test_rscode_launches_like_vscode_with_an_isolated_profile(self):
        home, workspace, fixture = Path("/tmp/home"), Path("/tmp/home/workspace"), Path("/tmp/home/workspace/energy.txt")
        vscode = benchmark.command_for(BY_ID["vscode"], Path("/apps/Code"), home, workspace, fixture)
        rscode = benchmark.command_for(BY_ID["rscode"], Path("/apps/RSCode"), home, workspace, fixture)
        self.assertEqual(rscode[1:], vscode[1:])
        self.assertIn("--user-data-dir", rscode)

    def test_every_editor_has_a_launch_adapter_that_opens_the_fixture(self):
        home, workspace, fixture = Path("/tmp/home"), Path("/tmp/home/workspace"), Path("/tmp/home/workspace/energy.txt")
        for editor in EDITORS:
            command = benchmark.command_for(editor, Path("/apps/editor"), home, workspace, fixture)
            # Theia opens the folder and then the fixture with Quick Open; Eclipse
            # receives the fixture as an open-documents event once it runs.
            if editor["id"] == "theia":
                self.assertIn(str(workspace), command)
            elif editor["id"] != "eclipse":
                self.assertIn(str(fixture), command, editor["id"])

    def test_single_file_editors_open_the_fixture_directly(self):
        home, workspace, fixture = Path("/tmp/home"), Path("/tmp/home/workspace"), Path("/tmp/home/workspace/energy.txt")
        commands = {editor_id: benchmark.command_for(BY_ID[editor_id], Path("/apps/editor"), home, workspace, fixture)
                    for editor_id in ("intellij", "eclipse", "lapce", "sublime")}
        self.assertEqual(commands["intellij"][-2:], ["-e", str(fixture)])
        self.assertNotIn(str(fixture), commands["eclipse"])
        self.assertIn("/tmp/home/eclipse-workspace", commands["eclipse"])
        self.assertIn("--wait", commands["lapce"])
        self.assertEqual(commands["sublime"], ["/apps/editor", str(fixture)])


class ProfileTest(unittest.TestCase):
    def prepare(self, editor_id, app_files=()):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        app, home = root / "Editor.app", root / "home"
        home.mkdir()
        for name, text in app_files:
            path = app / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        environment = {"HOME": "/Users/runner"}
        benchmark.prepare_profile(BY_ID[editor_id], app, home, environment)
        return home, environment

    def test_home_based_profiles_move_home_and_library_into_the_trial(self):
        for editor_id in ("lapce", "sublime"):
            home, environment = self.prepare(editor_id)
            self.assertEqual(environment["HOME"], str(home))
            self.assertEqual(environment["CFFIXED_USER_HOME"], str(home))
        self.assertEqual(set(benchmark.PROFILE_MARKERS), benchmark.HOME_PROFILE_IDS)

    def test_intellij_keeps_bundled_vm_options_and_isolates_its_paths(self):
        home, environment = self.prepare("intellij", [("Contents/bin/idea.vmoptions", "-Xmx2048m\n-XX:+UseG1GC\n")])
        options = Path(environment["IDEA_VM_OPTIONS"]).read_text().splitlines()
        self.assertEqual(options[:2], ["-Xmx2048m", "-XX:+UseG1GC"])
        self.assertIn("-Djb.consents.confirmation.enabled=false", options)
        self.assertIn(f"-Duser.home={home}", options)
        properties = Path(environment["IDEA_PROPERTIES"]).read_text()
        for name in ("config", "system", "plugins", "log"):
            self.assertIn(f"idea.{name}.path={home / 'idea' / name}\n", properties)
        self.assertIn('name="CHECK_NEEDED" value="false"', (home / "idea/config/options/updates.xml").read_text())

    def test_eclipse_uses_a_private_configuration_and_workspace(self):
        home, environment = self.prepare("eclipse", [("Contents/Eclipse/configuration/config.ini", "osgi=1\n")])
        self.assertEqual((home / "eclipse-configuration/config.ini").read_text(), "osgi=1\n")
        preferences = home / "eclipse-workspace/.metadata/.plugins/org.eclipse.core.runtime/.settings"
        self.assertIn("showIntro=false", (preferences / "org.eclipse.ui.prefs").read_text())
        self.assertEqual(environment["JAVA_TOOL_OPTIONS"].split(),
                         [f"-Duser.home={home}", "-Dorg.eclipse.oomph.setup.donate=false"])

    def test_sublime_settings_disable_update_checks_and_session_restore(self):
        home, _ = self.prepare("sublime")
        settings = home / "Library/Application Support/Sublime Text/Packages/User/Preferences.sublime-settings"
        self.assertEqual(json.loads(settings.read_text()), benchmark.SUBLIME_SETTINGS)


class EntryPointTest(unittest.TestCase):
    def test_entry_point_is_only_checked_when_pinned(self):
        with tempfile.TemporaryDirectory() as directory:
            app = write_app(Path(directory), "packages/main-process/dist/mainProcessMain.js", [])
            self.assertIsNone(install.check_entry_point(BY_ID["lvce"], app))

    def test_memory_optimized_entry_point_is_accepted(self):
        with tempfile.TemporaryDirectory() as directory:
            app = write_app(Path(directory), MEMORY_OPTIMIZED_MAIN, [MEMORY_OPTIMIZED_MAIN])
            self.assertEqual(install.check_entry_point(BY_ID["lvce-memory-optimized"], app), MEMORY_OPTIMIZED_MAIN)

    def test_regular_build_is_rejected_as_memory_optimized(self):
        with tempfile.TemporaryDirectory() as directory:
            app = write_app(Path(directory), "packages/main-process/dist/mainProcessMain.js", [MEMORY_OPTIMIZED_MAIN])
            with self.assertRaises(ValueError):
                install.check_entry_point(BY_ID["lvce-memory-optimized"], app)

    def test_missing_entry_point_file_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            app = write_app(Path(directory), MEMORY_OPTIMIZED_MAIN, [])
            with self.assertRaises(FileNotFoundError):
                install.check_entry_point(BY_ID["lvce-memory-optimized"], app)


if __name__ == "__main__":
    unittest.main()


class ChromeTraceTest(unittest.TestCase):
    def test_switches_name_categories_file_and_duration(self):
        switches = benchmark.chrome_trace_switches(Path("/tmp/trace.json"), 50.5)
        self.assertEqual(switches[1:], ["--trace-startup-file=/tmp/trace.json", "--trace-startup-duration=50"])
        self.assertTrue(switches[0].startswith("--trace-startup=toplevel,"))
        self.assertIn("disabled-by-default-devtools.timeline.frame", switches[0])

    def test_traced_runs_never_publish_the_report(self):
        workflow = (ROOT / ".github/workflows/benchmark.yml").read_text()
        self.assertEqual(workflow.count("!inputs.chrome-trace"), 3)
        self.assertIn("${{ inputs.chrome-trace && '--chrome-trace-dir results/traces' || '' }}", workflow)

