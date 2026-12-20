from pathlib import Path
import plistlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))

from energy import (attribute_samples, detect_source, editor_processes, parse_ps, proc_status_switches, process_role,
                    rapl_delta_uj, rapl_domains, split_plists)


def task(pid, energy, cpu=10.0, intr=2.0, idle=1.0, name="x"):
    return {"pid": pid, "name": name, "energy_impact": energy, "cputime_ms_per_s": cpu,
            "intr_wakeups_per_s": intr, "idle_wakeups_per_s": idle}


class PowermetricsTest(unittest.TestCase):
    def test_nul_separated_plists_are_split(self):
        data = b"\x00".join(plistlib.dumps({"tasks": [], "elapsed_ns": n}) for n in (1, 2)) + b"\x00"
        self.assertEqual([s["elapsed_ns"] for s in split_plists(data)], [1, 2])

    def test_only_editor_tasks_are_summed_and_samples_averaged(self):
        samples = [
            {"elapsed_ns": 1_000_000_000, "tasks": [task(10, 4.0), task(11, 2.0), task(99, 100.0)]},
            {"elapsed_ns": 1_000_000_000, "tasks": [task(10, 2.0), task(99, 100.0)]},
        ]
        result = attribute_samples(samples, {10, 11})
        self.assertEqual(result["energyImpact"], 4.0)  # (6 + 2) / 2
        self.assertEqual(result["cpuPercent"], 1.5)  # (20 + 10) / 2 ms/s -> percent
        self.assertEqual(result["wakeupsPerSecond"], 4.5)
        self.assertEqual(result["sampledSeconds"], 2.0)

    def test_per_process_means_add_up_to_totals(self):
        samples = [
            {"elapsed_ns": 1_000_000_000, "tasks": [task(10, 4.0), task(11, 2.0), task(99, 100.0)]},
            {"elapsed_ns": 1_000_000_000, "tasks": [task(10, 2.0), task(99, 100.0)]},
        ]
        result = attribute_samples(samples, {10, 11})
        self.assertEqual(result["perProcess"], {
            "10": {"energyImpact": 3.0, "cpuPercent": 1.0, "wakeupsPerSecond": 3.0},
            "11": {"energyImpact": 1.0, "cpuPercent": 0.5, "wakeupsPerSecond": 1.5},
        })
        self.assertEqual(sum(p["energyImpact"] for p in result["perProcess"].values()), result["energyImpact"])

    def test_process_role_from_command_line(self):
        self.assertEqual(process_role("/Applications/x.app/Contents/MacOS/Electron --flag"), "main")
        self.assertEqual(process_role("Electron Helper (Renderer) --type=renderer --lang=en"), "renderer")
        self.assertEqual(process_role("Electron Helper --type=gpu-process"), "gpu-process")
        self.assertEqual(process_role("Electron Helper --type=utility --utility-sub-type=node.mojom.NodeService"),
                         "utility:node.mojom.NodeService")

    def test_missing_energy_field_is_invalid_not_zero(self):
        bad = task(10, 1.0)
        del bad["energy_impact"]
        with self.assertRaises(ValueError):
            attribute_samples([{"elapsed_ns": 1, "tasks": [bad]}], {10})

    def test_no_matching_task_is_invalid(self):
        with self.assertRaises(ValueError):
            attribute_samples([{"elapsed_ns": 1, "tasks": [task(99, 1.0)]}], {10})
        with self.assertRaises(ValueError):
            attribute_samples([], {10})
        with self.assertRaises(ValueError):
            attribute_samples([{"elapsed_ns": 1}], {10})


class ProcessTreeTest(unittest.TestCase):
    def test_descendants_and_bundle_helpers_are_included(self):
        rows = parse_ps("""
          1     0 /sbin/launchd
         50     1 /Apps/Code.app/Contents/MacOS/Code
         51    50 /Apps/Code.app/Contents/Frameworks/Code Helper (Renderer).app/Contents/MacOS/Code Helper (Renderer)
         52    51 /usr/bin/node
         60     1 /Apps/Code.app/Contents/Frameworks/Some.xpc/Contents/MacOS/Some
         70     1 /usr/bin/unrelated
        """)
        result = editor_processes(rows, 50, "/Apps/Code.app")
        self.assertEqual(set(result), {50, 51, 52, 60})
        self.assertIn("Code Helper (Renderer)", result[51])

    def test_vanished_root_without_bundle_yields_nothing(self):
        self.assertEqual(editor_processes(parse_ps("1 0 /sbin/launchd"), 50, None), {})


class RaplTest(unittest.TestCase):
    def test_wraparound(self):
        self.assertEqual(rapl_delta_uj(10, 30, 100), 20)
        self.assertEqual(rapl_delta_uj(90, 5, 100), 15)
        with self.assertRaises(ValueError):
            rapl_delta_uj(-1, 5, 100)

    def test_rapl_is_detected_only_with_readable_package_domains(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(detect_source("Linux", root), "proc-proxies")
            zone = root / "intel-rapl:0"
            zone.mkdir()
            (zone / "energy_uj").write_text("123\n")
            (zone / "max_energy_range_uj").write_text("1000\n")
            (zone / "name").write_text("package-0\n")
            sub = root / "intel-rapl:0:0"
            sub.mkdir()
            self.assertEqual([d.name for d in rapl_domains(root)], ["package-0"])
            self.assertEqual(detect_source("Linux", root), "rapl")
        self.assertEqual(detect_source("Darwin", "/nonexistent"), "powermetrics-tasks")

    def test_context_switch_counters(self):
        self.assertEqual(proc_status_switches("Name:\tx\nvoluntary_ctxt_switches:\t7\nnonvoluntary_ctxt_switches:\t3\n"), (7, 3))
        with self.assertRaises(ValueError):
            proc_status_switches("Name:\tx\n")


if __name__ == "__main__":
    unittest.main()
