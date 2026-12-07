#!/usr/bin/env python3
"""Verify the rule "upstream correction invalidates old query slips" on the
real deposit-bulletin service, and persist a compact evidence record.

Builds a fresh SQLite state with the West Bay morning edition at 15 cents,
issues an old query handoff (the offline morning slips' electronic counterpart),
publishes the correction amending the same barcode to 10 cents, then rechecks
the old handoff and issues a new one against the corrected edition.

Output: reports/evidence-lifecycle.json
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from service.application import Application  # noqa: E402
from service.domain import workflow  # noqa: E402

DAY = "2026-12-07"
QUERY = {"barcode": "4006-381333931", "market": "west-bay", "day": DAY}

OLD_EDITION = {
    "revision": "morning-1207",
    "source": "westbay-morning-20261207.json",
    "entries": [
        {"id": "spring-water", "barcode": "4006381333931", "market": "west-bay",
         "material": "pet", "capacity_ml": 500, "deposit_cents": 15,
         "from": "2026-10-01", "until": "2027-01-01",
         "bulletin": "WB supplier circular 31 (morning 1207)"},
    ],
}

CORRECTION = {
    "revision": "correction-1207",
    "parent": "morning-1207",
    "source": "WB supplier correction circular 12 (15 -> 10)",
    "entries": [
        {"id": "spring-water", "barcode": "4006381333931", "market": "west-bay",
         "material": "pet", "capacity_ml": 500, "deposit_cents": 10,
         "from": "2026-10-01", "until": "2027-01-01",
         "bulletin": "WB supplier correction circular 12"},
    ],
}


def main():
    state_dir = ROOT / "state"
    state_dir.mkdir(exist_ok=True)
    db_path = state_dir / "evidence-lifecycle.sqlite3"
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            p.unlink()

    app = Application(db_path, workflow.configure, workflow.ACTIONS)

    stage_old, _ = app.dispatch("stage-packaging-bulletin", OLD_EDITION)
    publish_old, _ = app.dispatch("publish-packaging-bulletin",
                                  {"revision": "morning-1207", "expected_epoch": 0})
    old_check, _ = app.dispatch("check-deposit-barcode", QUERY)
    old_slip, _ = app.dispatch("issue-packaging-return-slip", QUERY)
    old_token = old_slip["handoff"]
    old_deposit = old_check["matches"][0]["deposit_cents"]

    stage_new, _ = app.dispatch("stage-packaging-bulletin", CORRECTION)
    publish_new, _ = app.dispatch("publish-packaging-bulletin",
                                  {"revision": "correction-1207", "expected_epoch": 1})

    recheck, _ = app.dispatch("recheck-handoff", {"handoff": old_token})
    current_check, _ = app.dispatch("check-deposit-barcode", QUERY)
    new_slip, _ = app.dispatch("issue-packaging-return-slip", QUERY)
    new_token = new_slip["handoff"]
    new_deposit = current_check["matches"][0]["deposit_cents"]

    record = {
        "day": DAY,
        "old_edition": {"revision": publish_old["revision"], "epoch": publish_old["epoch"],
                        "deposit_cents": old_deposit,
                        "handoff_token": old_token},
        "correction": {"revision": publish_new["revision"], "epoch": publish_new["epoch"],
                      "deposit_cents": new_deposit,
                      "stage_accepted": stage_new["accepted"], "stage_rejected": stage_new["rejected"]},
        "old_slip_recheck": {
            "status": recheck["status"],
            "issued_revision": recheck["issued_revision"],
            "current_revision": recheck["current_revision"],
            "issued_match_ids": recheck["issued_match_ids"],
            "current_match_ids": recheck["current_match_ids"],
            "match_changes": recheck["match_changes"],
        },
        "new_slip": {"handoff_token": new_token, "revision": new_slip["revision"],
                     "deposit_cents": new_deposit},
        "assertions": {
            "old_deposit_is_15": old_deposit == 15,
            "new_deposit_is_10": new_deposit == 10,
            "old_handoff_evidence_changed": recheck["status"] == "evidence_changed",
            "spring_water_updated": "spring-water" in recheck["match_changes"]["updated"],
            "new_handoff_on_correction": new_slip["revision"] == "correction-1207",
        },
    }
    report_dir = ROOT / "reports"
    report_dir.mkdir(exist_ok=True)
    out = report_dir / "evidence-lifecycle.json"
    out.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(json.dumps(record["assertions"], ensure_ascii=False, indent=2))
    print(f"evidence record: {out}")
    if not all(record["assertions"].values()):
        print("LIFECYCLE VERIFICATION FAILED", file=sys.stderr)
        return 1
    print("LIFECYCLE VERIFIED: old slip evidence_changed (15->10); new slip issued at 10")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
