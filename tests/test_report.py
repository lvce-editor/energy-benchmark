import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))

import report


def trial(value):
    return {"valid": True, "repeat": 1, "samples": 10, "energyImpact": value, "wakeupsPerSecond": value * 10,
            "cpuPercent": value}


def result(editor, value=1.0):
    return {"editor": editor, "source": "powermetrics-tasks", "host": {"model": "VirtualMac2,1"}, "protocol": {},
            "scenarios": {"idle": [trial(value), trial(value * 3), trial(value * 2)], "typing": [trial(value * 5)]}}


def write(root, data):
    directory = root / f"energy-{data['editor']['id']}"
    directory.mkdir(parents=True)
    (directory / "results.json").write_text(json.dumps(data))


class ReportTest(unittest.TestCase):
    def test_complete_matrix_builds_report_with_medians(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for index, editor in enumerate(report.EDITORS, 1):
                write(root / "in", result(editor, float(index)))
            report.build_report(report.load_results(root / "in"), root / "out", "https://run", "abc")
            data = json.loads((root / "out/report.json").read_text())
            self.assertEqual(data["editors"][0]["scenarios"]["idle"]["median"]["energyImpact"], 2.0)
            self.assertIn("not measured watts", (root / "out/index.html").read_text())

    def test_missing_editor_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write(root, result(report.EDITORS[0]))
            with self.assertRaises(ValueError):
                report.load_results(root)

    def test_invalid_trial_is_rejected_not_zero(self):
        editor = report.EDITORS[0]
        data = result(editor)
        data["scenarios"]["idle"][1] = {"valid": False, "error": "editor exited"}
        with self.assertRaises(ValueError):
            report.validate_result(data, editor["id"])
        data = result(editor)
        data["scenarios"]["idle"][0]["energyImpact"] = float("nan")
        with self.assertRaises(ValueError):
            report.validate_result(data, editor["id"])


if __name__ == "__main__":
    unittest.main()
