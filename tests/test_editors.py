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
