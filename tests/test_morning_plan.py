"""Tests for the two-station morning allocation planner and its service wiring."""
import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from service.application import Application
from service.domain import morning_plan as mp
from service.domain import workflow
from tests import FIXTURE_DIRECTORY

ROOT = FIXTURE_DIRECTORY.parent
CASE_PATH = FIXTURE_DIRECTORY / "morning-shifts.json"


def load_case():
    return json.loads(CASE_PATH.read_text(encoding="utf-8"))


class GoldenRosterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = load_case()
        cls.result = mp.evaluate(cls.data)
        cls.plan = cls.result["recommended"]
        cls.totals = cls.plan["totals"]
        cls.case = mp.parse_case(cls.data)

    def test_fixture_is_the_two_station_roster(self):
        self.assertEqual({s["id"] for s in self.case["stations"]}, {"jiekou", "dukou"})
        self.assertEqual(len(self.case["slips"]), 15)
        self.assertEqual(self.totals["list_rows"], 18)
        self.assertEqual(self.totals["duplicate_slips"], 3)

    def test_recommended_honours_exactly_the_three_budget_winners(self):
        self.assertEqual(self.totals["committed_honored"],
                         ["XW-AM-09", "XW-AM-11", "XW-AM-14"])
        self.assertEqual(self.totals["committed_deferred"],
                         ["XW-AM-10", "XW-AM-12", "XW-AM-13", "XW-AM-15"])
        self.assertEqual(self.totals["served_people"], 11)
        self.assertEqual(self.totals["deferred_people"], 4)
        self.assertEqual(self.totals["served_units"], 13)
        self.assertEqual(self.totals["guarantee_used_cents"], 30)
        self.assertEqual(self.totals["guarantee_remaining_cents"], 0)
        self.assertEqual(self.result["case"]["sunk_used_cents"], 15)
        self.assertEqual(self.result["case"]["remaining_guarantee_cents"], 15)

    def test_remote_quietly_protected_in_the_optimum(self):
        # Both affordable remote one-bottle promises make the cut; the expensive
        # remote two-bottle slip S10 is the throughput casualty.
        decisions = self.plan["decisions"]
        self.assertEqual(decisions["XW-AM-09"]["disposition"], mp.HONOR_OLD)
        self.assertEqual(decisions["XW-AM-14"]["disposition"], mp.HONOR_OLD)
        self.assertEqual(decisions["XW-AM-10"]["disposition"], mp.DEFER)
        self.assertEqual(self.totals["remote_served_people"], 6)

    def test_every_rule_is_respected_by_the_recommended_plan(self):
        decisions = self.plan["decisions"]
        # Pre-departure promises are never downgraded to the new rate.
        for sid, d in decisions.items():
            slip = self.case["by_id"][sid]
            if slip["promised"] and not slip["paid"]:
                self.assertIn(d["disposition"], (mp.HONOR_OLD, mp.DEFER))
                if d["disposition"] == mp.HONOR_OLD:
                    self.assertEqual(d["rate_cents_per_unit"], 15)
                    self.assertEqual(d["amount_cents"], 15 * slip["qty"])
            elif not slip["promised"] and not slip["paid"]:
                self.assertEqual(d["disposition"], mp.SETTLE_NEW)
                self.assertEqual(d["rate_cents_per_unit"], 10)
                self.assertEqual(d["guarantee_delta_cents"], 0)
            else:
                self.assertEqual(d["disposition"], mp.PAID_OLD)
        # Guarantee hard cap.
        self.assertLessEqual(self.totals["guarantee_used_cents"], 30)
        # Every served slip has exactly one payment station; station counts sum.
        assigned = [d for d in decisions.values() if d["disposition"] != mp.DEFER]
        self.assertEqual(len(assigned), 11)
        self.assertTrue(all(d["station_id"] for d in assigned))
        station_people = sum(st["people_recognized_here"]
                             for st in self.plan["station_totals"].values())
        self.assertEqual(station_people, len(assigned))
        # Cash ledger cross-foot.
        self.assertEqual(self.totals["cash_cents"],
                         sum(st["cash_cents"] for st in self.plan["station_totals"].values()))
        self.assertEqual(self.totals["cash_cents"], 160)

    def test_duplicate_slips_are_assigned_once_or_deferred_on_both_lists(self):
        by_id = self.plan["decisions"]
        self.assertEqual(by_id["XW-AM-05"]["station_id"], "jiekou")  # main default
        self.assertEqual(by_id["XW-AM-08"]["station_id"], "dukou")   # remote protection
        self.assertEqual(by_id["XW-AM-13"]["disposition"], mp.DEFER)  # unfunded conflict
        # The transferred rows are visible on the other station's list.
        dukou_rows = {r["slip_id"]: r["view"] for r in self.plan["station_lists"]["dukou"]}
        jiekou_rows = {r["slip_id"]: r["view"] for r in self.plan["station_lists"]["jiekou"]}
        self.assertEqual(dukou_rows["XW-AM-05"], "assigned_elsewhere")
        self.assertEqual(jiekou_rows["XW-AM-08"], "assigned_elsewhere")
        self.assertEqual(dukou_rows["XW-AM-13"], "deferred_here")
        self.assertEqual(jiekou_rows["XW-AM-13"], "deferred_here")

    def test_station_lists_match_the_required_station_master_view(self):
        dukou = self.plan["station_totals"]["dukou"]
        jiekou = self.plan["station_totals"]["jiekou"]
        self.assertEqual((dukou["people_recognized_here"], dukou["cash_cents"],
                          dukou["guarantee_delta_cents"]), (6, 75, 15))
        self.assertEqual((jiekou["people_recognized_here"], jiekou["cash_cents"],
                          jiekou["guarantee_delta_cents"]), (5, 85, 15))
        self.assertEqual(dukou["deferred_distinct_slips"], ["XW-AM-10", "XW-AM-13"])
        self.assertEqual(jiekou["deferred_distinct_slips"],
                         ["XW-AM-12", "XW-AM-13", "XW-AM-15"])

    def test_exhaustive_oracle_confirms_dp_optimum(self):
        committed = [s for s in self.case["slips"] if s["promised"] and not s["paid"]]

        def oracle(require=()):
            best_key = None
            best_ids = None
            for mask in range(1 << len(committed)):
                chosen = [committed[i]["id"] for i in range(len(committed)) if mask & (1 << i)]
                if any(r not in chosen for r in require):
                    continue
                cost = sum(mp.guarantee_cost(self.case["by_id"][i], self.case) for i in chosen)
                if cost > self.case["remaining"]:
                    continue
                ids = tuple(sorted(chosen))
                key = (len(ids),
                       sum(1 for i in ids if self.case["by_id"][i]["remote"]),
                       -sum(self.case["time_order"][i] for i in ids))
                if best_key is None or key > best_key:
                    best_key, best_ids = key, ids
            return best_ids

        self.assertEqual(mp.optimize_committed(self.case), oracle())
        for target in ("XW-AM-10", "XW-AM-12", "XW-AM-13", "XW-AM-15"):
            forced = mp.optimize_committed(self.case, require=(target,))
            self.assertIn(target, forced)
            self.assertEqual(set(forced), set(oracle(require=(target,))))

    def test_recovery_analysis_names_who_is_recovered_and_displaced(self):
        recovery = {item["target_slip_id"]: item for item in self.result["alternatives"]["recovery"]}
        self.assertEqual(set(recovery), {"XW-AM-10", "XW-AM-12", "XW-AM-13", "XW-AM-15"})
        s10 = recovery["XW-AM-10"]
        self.assertEqual(s10["alternative"]["committed_honored"],
                         ["XW-AM-09", "XW-AM-10"])
        self.assertEqual(s10["displaced_slips"], ["XW-AM-11", "XW-AM-14"])
        self.assertEqual(s10["served_delta"], -1)
        s13 = recovery["XW-AM-13"]
        self.assertEqual(s13["displaced_slips"], ["XW-AM-11"])
        self.assertEqual(s13["served_delta"], 0)
        # Every counterfactual stays inside the guarantee.
        for item in self.result["alternatives"]["recovery"]:
            self.assertLessEqual(item["alternative"]["guarantee_used_cents"], 30)

    def test_fifo_greedy_is_a_feasible_but_worse_coordination_plan(self):
        greedy = self.result["alternatives"]["fifo_greedy"]
        self.assertEqual(greedy["committed_honored"], ["XW-AM-09", "XW-AM-10"])
        self.assertEqual(greedy["versus_recommended"]["recovered"], ["XW-AM-10"])
        self.assertEqual(greedy["versus_recommended"]["lost"], ["XW-AM-11", "XW-AM-14"])
        self.assertEqual(greedy["versus_recommended"]["served_delta"], -1)
        self.assertLessEqual(greedy["guarantee_used_cents"], 30)

    def test_markdown_report_contains_the_station_master_views(self):
        md = mp.render_markdown(self.result)
        for name in ("芦滩渡口回收点", "西湾街口回收点", "马长河", "胡永强", "林志成", "罗启明"):
            self.assertIn(name, md)
        self.assertIn("被推迟的预约", md)
        self.assertIn("换一种分配能挽回谁", md)
        self.assertIn("同一单", md)
        self.assertIn("evidence_changed", md)


class ValidationTests(unittest.TestCase):
    def base_case(self):
        return {
            "shift": {"id": "t", "day": "2026-12-07", "departure_cutoff": "2026-12-07T07:50"},
            "policy": {"old_rate_cents": 15, "new_rate_cents": 10, "guarantee_cents": 30},
            "stations": [{"id": "s1", "name": "测试站", "kind": "main"}],
            "slips": [
                {"id": "S1", "customer": "甲", "barcode": "4006381333931", "market": "west-bay",
                 "qty": 1, "appointment_time": "2026-12-07T07:00",
                 "memberships": [{"station": "s1", "ordinal": 1}],
                 "promised_before_departure": True},
            ],
        }

    def test_bad_check_digit_is_rejected(self):
        case = self.base_case()
        case["slips"][0]["barcode"] = "4006381333930"
        with self.assertRaises(ValueError):
            mp.parse_case(case)

    def test_unknown_station_membership_rejected(self):
        case = self.base_case()
        case["slips"][0]["memberships"] = [{"station": "ghost", "ordinal": 1}]
        with self.assertRaises(ValueError):
            mp.parse_case(case)

    def test_sunk_differential_over_guarantee_rejected(self):
        case = self.base_case()
        case["slips"][0].update({"paid_already": True, "paid_station": "s1",
                                "paid_amount_cents": 100})
        with self.assertRaises(ValueError):
            mp.parse_case(case)

    def test_promise_after_cutoff_rejected(self):
        case = self.base_case()
        case["slips"][0]["appointment_time"] = "2026-12-07T09:00"
        with self.assertRaises(ValueError):
            mp.parse_case(case)

    def test_duplicate_slip_id_rejected(self):
        case = self.base_case()
        case["slips"].append(dict(case["slips"][0]))
        with self.assertRaises(ValueError):
            mp.parse_case(case)

    def test_zero_guarantee_defers_all_committed_but_still_serves_uncommitted(self):
        case = self.base_case()
        case["policy"]["guarantee_cents"] = 0
        case["slips"].append({
            "id": "S2", "customer": "乙", "barcode": "4006381333931", "market": "west-bay",
            "qty": 1, "appointment_time": "2026-12-07T07:10",
            "memberships": [{"station": "s1", "ordinal": 2}],
            "promised_before_departure": False,
        })
        result = mp.evaluate(case)
        decisions = result["recommended"]["decisions"]
        self.assertEqual(decisions["S1"]["disposition"], mp.DEFER)
        self.assertEqual(decisions["S2"]["disposition"], mp.SETTLE_NEW)
        self.assertEqual(result["recommended"]["totals"]["served_people"], 1)
        self.assertEqual(result["recommended"]["totals"]["guarantee_used_cents"], 0)

    def test_duplicate_slip_is_paid_at_most_once(self):
        case = self.base_case()
        case["stations"].append({"id": "s2", "name": "偏远站", "kind": "remote"})
        case["remote_station"] = "s2"
        case["slips"][0]["promised_before_departure"] = False
        case["slips"][0]["memberships"] = [
            {"station": "s1", "ordinal": 1}, {"station": "s2", "ordinal": 1}]
        result = mp.evaluate(case)
        d = result["recommended"]["decisions"]["S1"]
        self.assertEqual(d["disposition"], mp.SETTLE_NEW)
        self.assertEqual(d["station_id"], "s1")  # main station default; one payment only
        served = [x for x in result["recommended"]["decisions"].values()
                  if x["disposition"] != mp.DEFER]
        self.assertEqual(len(served), 1)
        self.assertEqual({x["station_id"] for x in served}, {"s1"})


class ServiceWiringTests(unittest.TestCase):
    def test_action_is_registered_and_runs_through_application(self):
        self.assertIn("plan-morning-allocation", workflow.ACTIONS)
        with TemporaryDirectory() as directory:
            app = Application(Path(directory) / "plan.db", workflow.configure, workflow.ACTIONS)
            result, replayed = app.dispatch("plan-morning-allocation", load_case())
            self.assertFalse(replayed)
            self.assertEqual(result["recommended"]["totals"]["deferred_people"], 4)

    def test_cli_subcommand_returns_the_plan_json(self):
        completed = subprocess.run(
            [sys.executable, "-m", "service", "plan-morning-allocation",
             "--input", str(CASE_PATH)],
            cwd=str(ROOT), check=False, capture_output=True, text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        parsed = json.loads(completed.stdout)
        self.assertEqual(parsed["result"]["schema"], "morning-allocation/v1")
        self.assertEqual(parsed["result"]["recommended"]["totals"]["served_people"], 11)


class EvidenceLifecycleTests(unittest.TestCase):
    QUERY = {"barcode": "4006-381333931", "market": "west-bay", "day": "2026-12-07"}
    OLD = {
        "revision": "morning-1207", "source": "morning.json",
        "entries": [{"id": "spring-water", "barcode": "4006381333931", "market": "west-bay",
                     "material": "pet", "capacity_ml": 500, "deposit_cents": 15,
                     "from": "2026-10-01", "until": "2027-01-01", "bulletin": "circular 31"}],
    }
    CORRECTION = {
        "revision": "correction-1207", "parent": "morning-1207", "source": "correction.json",
        "entries": [{"id": "spring-water", "barcode": "4006381333931", "market": "west-bay",
                     "material": "pet", "capacity_ml": 500, "deposit_cents": 10,
                     "from": "2026-10-01", "until": "2027-01-01", "bulletin": "circular 12"}],
    }

    def test_correction_amendment_makes_old_handoff_evidence_changed(self):
        with TemporaryDirectory() as directory:
            app = Application(Path(directory) / "ev.db", workflow.configure, workflow.ACTIONS)
            app.dispatch("stage-packaging-bulletin", self.OLD)
            app.dispatch("publish-packaging-bulletin",
                         {"revision": "morning-1207", "expected_epoch": 0})
            old_slip = app.dispatch("issue-packaging-return-slip", self.QUERY)[0]
            app.dispatch("stage-packaging-bulletin", self.CORRECTION)
            app.dispatch("publish-packaging-bulletin",
                         {"revision": "correction-1207", "expected_epoch": 1})
            recheck = app.dispatch("recheck-handoff", {"handoff": old_slip["handoff"]})[0]
            self.assertEqual(recheck["status"], "evidence_changed")
            self.assertEqual(recheck["match_changes"]["updated"], ["spring-water"])
            current = app.dispatch("check-deposit-barcode", self.QUERY)[0]
            self.assertEqual(current["matches"][0]["deposit_cents"], 10)
            new_slip = app.dispatch("issue-packaging-return-slip", self.QUERY)[0]
            self.assertEqual(new_slip["revision"], "correction-1207")
            self.assertEqual(new_slip["matches"][0]["deposit_cents"], 10)


if __name__ == "__main__":
    unittest.main()
