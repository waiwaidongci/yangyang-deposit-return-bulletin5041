#!/usr/bin/env python3
"""Build the station-master recommendation artifacts from the morning roster.

Reads fixtures/morning-shifts.json (the two offline stations' transcribed
morning query-slip lists), runs the exact allocation planner, and writes:

  reports/morning-plan-<day>.json   machine-readable full recommendation
  reports/morning-plan-<day>.md     Chinese station-master report

Usage:
    python3 scripts/build_morning_report.py [roster.json] [out-dir]
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from service.domain.morning_plan import evaluate, render_markdown  # noqa: E402


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    roster_path = Path(argv[0]) if argv else ROOT / "fixtures" / "morning-shifts.json"
    out_dir = Path(argv[1]) if len(argv) > 1 else ROOT / "reports"
    out_dir.mkdir(parents=True, exist_ok=True)

    case_data = json.loads(roster_path.read_text(encoding="utf-8"))
    result = evaluate(case_data)
    day = result["case"]["day"]
    stem = f"morning-plan-{day}"

    json_path = out_dir / f"{stem}.json"
    md_path = out_dir / f"{stem}.md"
    json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
                         encoding="utf-8")
    md_path.write_text(render_markdown(result), encoding="utf-8")

    totals = result["recommended"]["totals"]
    print(f"roster: {roster_path}")
    print(f"json:   {json_path}")
    print(f"report: {md_path}")
    print(f"served {totals['served_people']}/{totals['distinct_slips']} "
          f"people; deferred {totals['deferred_people']}: "
          f"{[d['slip_id'] for d in result['recommended']['deferred']]}")
    print(f"guarantee {totals['guarantee_used_cents']}/{totals['guarantee_cap_cents']} cents")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
