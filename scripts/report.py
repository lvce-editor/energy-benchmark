"""Build a static, validated report from the editor matrix artifacts."""
from __future__ import annotations

import argparse
import html
import json
import math
from pathlib import Path
import statistics

ROOT = Path(__file__).resolve().parent.parent
EDITORS = json.loads((ROOT / "config/editors.lock.json").read_text())
METRICS = (
    ("energyImpact", "Energy Impact", "{:.2f}"),
    ("wakeupsPerSecond", "Wakeups/s", "{:.1f}"),
    ("cpuPercent", "CPU", "{:.2f}%"),
)
SCENARIO_TITLES = {"idle": "Idle with a file open", "typing": "Typing one word per second"}


def _finite(value):
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value) and value >= 0


def validate_result(data: dict, editor_id: str) -> dict:
    """Reject incomplete measurements instead of interpreting them as zero."""
    if not isinstance(data, dict) or not isinstance(data.get("editor"), dict) or data["editor"].get("id") != editor_id:
        raise ValueError(f"{editor_id}: result has the wrong editor identity")
    scenarios = data.get("scenarios")
    if not isinstance(scenarios, dict) or not scenarios:
        raise ValueError(f"{editor_id}: result has no scenarios")
    for scenario, trials in scenarios.items():
        if not isinstance(trials, list) or not trials:
            raise ValueError(f"{editor_id}: {scenario} has no trials")
        for index, trial in enumerate(trials, 1):
            if not isinstance(trial, dict) or trial.get("valid") is not True:
                raise ValueError(f"{editor_id}: {scenario} trial {index} is invalid")
            for key, _, _ in METRICS:
                if not _finite(trial.get(key)):
                    raise ValueError(f"{editor_id}: {scenario} trial {index} has invalid {key}")
            if not isinstance(trial.get("samples"), int) or trial["samples"] < 1:
                raise ValueError(f"{editor_id}: {scenario} trial {index} has no samples")
    if not isinstance(data.get("source"), str) or not isinstance(data.get("host"), dict):
        raise ValueError(f"{editor_id}: result is missing source or host metadata")
    return data


def load_results(results_root: Path) -> list[dict]:
    found: dict[str, Path] = {}
    for path in results_root.glob("energy-*/results.json"):
        try:
            editor_id = json.loads(path.read_text())["editor"]["id"]
        except (OSError, json.JSONDecodeError, KeyError, TypeError) as error:
            raise ValueError(f"malformed benchmark artifact {path}: {error}") from error
        if path.parent.name != f"energy-{editor_id}":
            raise ValueError(f"artifact directory does not match editor {editor_id}: {path}")
        if editor_id in found:
            raise ValueError(f"duplicate benchmark artifact for {editor_id}")
        found[editor_id] = path
    expected = {editor["id"] for editor in EDITORS}
    if found.keys() != expected:
        raise ValueError(f"editor artifacts do not match the matrix (missing: {sorted(expected - found.keys())}; "
                         f"extra: {sorted(found.keys() - expected)})")
    return [{"editor": editor, "data": validate_result(json.loads(found[editor["id"]].read_text()), editor["id"])}
            for editor in EDITORS]


def summarize(results: list[dict]) -> list[dict]:
    entries = []
    for item in results:
        editor, data = item["editor"], item["data"]
        scenarios = {}
        for scenario, trials in data["scenarios"].items():
            scenarios[scenario] = {
                "median": {key: statistics.median(trial[key] for trial in trials) for key, _, _ in METRICS},
                "trials": [{key: trial[key] for key, _, _ in METRICS} | {"repeat": trial.get("repeat"),
                            "samples": trial["samples"]} for trial in trials],
            }
        entries.append({"id": editor["id"], "name": editor["name"], "version": editor["version"],
                        "source": data["source"], "host": data["host"], "protocol": data["protocol"],
                        "scenarios": scenarios, "raw": f"raw/{editor['id']}.json"})
    return entries


def bar_chart(entries: list[dict], scenario: str, key: str, label: str, fmt: str) -> str:
    rows = sorted((e for e in entries if scenario in e["scenarios"]),
                  key=lambda e: e["scenarios"][scenario]["median"][key])
    # The label column fits the longest editor name, "LVCE Editor (memory optimized)".
    width, row_height, left, right = 760, 30, 240, 90
    height = row_height * len(rows) + 20
    maximum = max((e["scenarios"][scenario]["median"][key] for e in rows), default=0) or 1
    parts = [f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" xmlns="http://www.w3.org/2000/svg">',
             f'<title>Median {html.escape(label)} by editor, {html.escape(SCENARIO_TITLES.get(scenario, scenario))}; lower is better</title>']
    for index, entry in enumerate(rows):
        value = entry["scenarios"][scenario]["median"][key]
        y = 10 + index * row_height
        bar = (width - left - right) * value / maximum
        text = fmt.format(value)
        parts.append(f'<text class="name" x="{left - 10}" y="{y + 19}" text-anchor="end">{html.escape(entry["name"])}</text>')
        parts.append(f'<rect class="bar" x="{left}" y="{y + 5}" width="{max(bar, 1):.1f}" height="{row_height - 10}" rx="3"/>')
        parts.append(f'<text class="value" x="{left + bar + 8:.1f}" y="{y + 19}">{text}</text>')
    parts.append("</svg>")
    return "".join(parts)


def build_report(results: list[dict], output: Path, run_url: str, commit: str) -> None:
    output.mkdir(parents=True, exist_ok=True)
    (output / "raw").mkdir(exist_ok=True)
    for item in results:
        (output / "raw" / f"{item['editor']['id']}.json").write_text(json.dumps(item["data"], indent=2) + "\n")
    entries = summarize(results)
    (output / "report.json").write_text(json.dumps({"complete": True, "runUrl": run_url, "commit": commit,
                                                    "editors": entries}, indent=2) + "\n")
    scenario_ids = [s for s in SCENARIO_TITLES if any(s in e["scenarios"] for e in entries)]
    sections = []
    for scenario in scenario_ids:
        charts = "".join(f"<h3>{html.escape(label)}</h3><div class=\"chart-box\">{bar_chart(entries, scenario, key, label, fmt)}</div>"
                         for key, label, fmt in METRICS)
        rows = []
        for entry in entries:
            data = entry["scenarios"].get(scenario)
            if not data:
                continue
            cells = "".join(f"<td>{fmt.format(data['median'][key])}<br><small>"
                            f"{' · '.join(fmt.format(t[key]) for t in data['trials'])}</small></td>"
                            for key, _, fmt in METRICS)
            rows.append(f"<tr><th scope=\"row\">{html.escape(entry['name'])}</th><td>{html.escape(entry['version'])}</td>"
                        f"{cells}<td><a href=\"{entry['raw']}\" download>JSON</a></td></tr>")
        sections.append(f"<section><h2>{html.escape(SCENARIO_TITLES[scenario])}</h2>{charts}"
                        "<div class=\"scroll\"><table><thead><tr><th>Editor</th><th>Version</th>"
                        + "".join(f"<th>{html.escape(label)} (median; trials)</th>" for _, label, _ in METRICS)
                        + f"<th>Raw</th></tr></thead><tbody>{''.join(rows)}</tbody></table></div></section>")
    host = entries[0]["host"] if entries else {}
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>LVCE energy benchmark</title><style>
:root{{font:16px/1.5 system-ui,sans-serif;color:#17212b;background:#f4f7fa}}body{{max-width:1000px;margin:3rem auto;padding:0 1rem}}
.note{{padding:1rem;background:#fff4dc;border-left:4px solid #c98a00;border-radius:.4rem}}.scroll{{overflow-x:auto}}
table{{border-collapse:collapse;width:100%;background:white;margin:1rem 0}}th,td{{padding:.6rem;border-bottom:1px solid #d7e0e8;text-align:left;vertical-align:top}}
th{{background:#e8f1fa}}small{{color:#5b6b7a}}a{{color:#0759a5}}.chart-box{{background:white;border:1px solid #d7e0e8;border-radius:.4rem;overflow-x:auto}}
.chart{{display:block;width:100%;min-width:560px;height:auto}}.bar{{fill:#2f6fa8}}.name,.value{{font:13px system-ui,sans-serif;fill:#17212b}}.value{{font-weight:600}}
h3{{font-size:1rem;margin:1.2rem 0 .4rem}}
</style></head><body><main><h1>LVCE energy benchmark</h1>
<p class="note"><strong>These are energy proxies, not measured watts.</strong> GitHub-hosted macOS runners are virtual machines without
power sensors, so this report shows Apple's per-process <em>Energy Impact</em> model (the value behind Activity Monitor's Energy tab),
wakeups per second and CPU use, summed over each editor's processes. Lower is better for all three. Energy Impact is a relative score,
not a unit of energy; compare editors only within one run.</p>
<p>Latest complete run: <a href="{html.escape(run_url, quote=True)}">GitHub Actions run</a> · commit <code>{html.escape(commit)}</code> ·
host <code>{html.escape(str(host.get('model', '')))}</code> <code>{html.escape(str(host.get('platform', '')))}</code></p>
{''.join(sections)}
<p><a href="report.json">Download complete report JSON</a></p></main></body></html>
"""
    (output / "index.html").write_text(page)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=ROOT / "results/editors")
    parser.add_argument("--output", type=Path, default=ROOT / ".tmp/pages")
    parser.add_argument("--run-url", default="")
    parser.add_argument("--commit", default="")
    args = parser.parse_args()
    results = load_results(args.input)
    build_report(results, args.output, args.run_url, args.commit)
    print(f"Built a complete report for {len(results)} editors at {args.output}")


if __name__ == "__main__":
    main()
