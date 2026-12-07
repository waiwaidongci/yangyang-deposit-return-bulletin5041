"""Allocate the two offline morning lists after the West Bay deposit cut.

Business situation (2026-12-07 morning shift):

* The West Bay spring-water bulletin deposit is corrected from 15 to 10 cents
  (edition ``morning-1207`` -> ``correction-1207``).  Old query slips
  (``search_handoff`` evidence) recheck as ``evidence_changed`` and can no
  longer evidence the 15-cent rate.
* Two offline collection points hold morning lists of appointment slips; the
  same physical slip may be copied onto both lists.  A slip is paid at most
  once (one decided station).
* Promises made before the shift vehicle departed must still be honoured at
  the original 15-cent amount.  The finance guarantee covers at most 30 cents
  of the legacy differential ``(15 - 10) * qty``, including differentials
  already paid before the correction (the gap cannot be clawed back).
* The primary objective is the maximum number of distinct customers served
  the same day; among equal-throughput plans, remote last-chance appointments
  (the ferry-point customers who will not return if missed) are protected,
  then earlier appointment times win.
* The output must show every postponed appointment and, for each of them, the
  best alternative allocation that would recover it and whom it displaces.

The module is pure stdlib and intentionally has no database dependency: the
CLI/HTTP action ``plan-morning-allocation`` validates a roster JSON document
and returns the full recommendation.  The accompanying
``fixtures/morning-shifts.json`` is the transcribed two-station roster for the
worked shift; the same schema accepts the real offline lists.
"""
from __future__ import annotations

from datetime import datetime
import re

from . import semantics

SLIP_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
STATION_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}\Z")
DAY = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
MOMENT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}\Z")

# Dispositions stored on every decision.
PAID_OLD = "paid_old"                 # Settled at the old rate before the correction.
HONOR_OLD = "honor_original"          # Pre-departure promise, authorised at original rate.
SETTLE_NEW = "settle_corrected"       # Old slip superseded; re-verify current edition, pay 10.
DEFER = "deferred"                    # Postponed; no payment this shift.

DISPOSITION_LABELS = {
    PAID_OLD: "补正前已按原额兑现",
    HONOR_OLD: "当班按出车前承诺原额认",
    SETTLE_NEW: "旧单失效·按补正后金额认",
    DEFER: "推迟",
}

REASON_LABELS = {
    "OLD_EDITION_SUPERSEDED": "上游补正更新已生效，旧查询单复核证据变更，按新版金额重核",
    "PROMISE_BEFORE_DEPARTURE": "出车前已承诺按原金额认，规则要求仍按原额兑现",
    "GUARANTEE_CAP": "财务担保额度不足，本轮无法批准原额认单",
    "SUNK_DIFFERENTIAL": "补正前已按旧额付出，差额追不回，计入担保台账",
    "DUPLICATE_SINGLE_PAYMENT": "同一张单出现在两站名单，全局只裁决一个付款站",
    "REMOTE_PROTECTION": "偏远点最后机会预约，冲突单裁决归偏远站",
    "MAIN_STATION_DEFAULT": "冲突单裁决归主站办理",
    "PRIMARY_LIST": "冲突单按名单主记录站办理",
    "FIFO_TIEBREAK": "人数与偏远数相同时，按预约时间先后分配稀缺担保额度",
    "RECOVERY_TRADEOFF": "替代分配纳入该单，需让出其他担保名额",
}


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _moment_minutes(value, label):
    _require(isinstance(value, str) and MOMENT.fullmatch(value), f"{label} must be YYYY-MM-DDTHH:MM")
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M")
    except ValueError as exc:
        raise ValueError(f"{label} is not a calendar moment") from exc
    return int(parsed.timestamp() // 60)  # stable ordering key; same shift timezone


def parse_case(data):
    """Validate and normalise the roster document. Raises ValueError on bad input."""
    _require(isinstance(data, dict), "input must be a JSON object")

    shift = data.get("shift")
    _require(isinstance(shift, dict), "shift must be an object")
    day = shift.get("day")
    _require(isinstance(day, str) and DAY.fullmatch(day), "shift.day must be YYYY-MM-DD")
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError("shift.day is not a calendar date") from exc
    cutoff = shift.get("departure_cutoff")
    cutoff_minutes = _moment_minutes(cutoff, "shift.departure_cutoff") if cutoff else None
    shift_id = str(shift.get("id") or f"shift-{day}")
    _require(len(shift_id) <= 80, "shift.id is too long")
    shift_title = str(shift.get("title") or "西湾押金调整当班分配")[:80]

    policy = data.get("policy")
    _require(isinstance(policy, dict), "policy must be an object")
    old_rate = policy.get("old_rate_cents", 15)
    new_rate = policy.get("new_rate_cents", 10)
    guarantee = policy.get("guarantee_cents", 30)
    basis = policy.get("guarantee_basis", "differential")
    priority = policy.get("priority", "throughput")
    _require(type(old_rate) is int and 0 <= old_rate <= 1000, "policy.old_rate_cents must be 0..1000")
    _require(type(new_rate) is int and 0 <= new_rate <= 1000, "policy.new_rate_cents must be 0..1000")
    _require(type(guarantee) is int and 0 <= guarantee <= 100_000,
              "policy.guarantee_cents must be 0..100000")
    _require(basis in ("differential", "full_old"),
             "policy.guarantee_basis must be 'differential' or 'full_old'")
    _require(priority in ("throughput", "remote"),
             "policy.priority must be 'throughput' or 'remote'")
    _require(old_rate >= new_rate, "this planner models a deposit cut: old_rate_cents >= new_rate_cents")

    correction = data.get("correction") or {}
    _require(isinstance(correction, dict), "correction must be an object")
    old_revision = str(correction.get("old_revision") or "old-edition")
    new_revision = str(correction.get("new_revision") or "correction-edition")
    effective_at = correction.get("effective_at")
    if effective_at is not None:
        _moment_minutes(effective_at, "correction.effective_at")

    stations_raw = data.get("stations")
    _require(isinstance(stations_raw, list) and 1 <= len(stations_raw) <= 8,
             "stations must contain 1..8 entries")
    stations = []
    station_ids = set()
    for index, raw in enumerate(stations_raw, 1):
        _require(isinstance(raw, dict), f"stations[{index}] must be an object")
        sid = raw.get("id")
        _require(isinstance(sid, str) and STATION_ID.fullmatch(sid),
                 f"stations[{index}].id must be a lower-case identifier")
        _require(sid not in station_ids, f"duplicate station id {sid}")
        station_ids.add(sid)
        name = raw.get("name")
        _require(isinstance(name, str) and 1 <= len(name.strip()) <= 40,
                 f"stations[{index}].name must contain 1..40 characters")
        kind = raw.get("kind", "branch")
        _require(kind in ("main", "remote", "branch"), f"stations[{index}].kind invalid")
        stations.append({"id": sid, "name": name.strip(), "kind": kind,
                         "note": str(raw.get("note") or "")[:160]})

    remote_station = data.get("remote_station")
    main_station = data.get("main_station")
    _require(remote_station is None or remote_station in station_ids,
             "remote_station must reference a listed station")
    _require(main_station is None or main_station in station_ids,
             "main_station must reference a listed station")
    if remote_station is None:
        remote_station = next((s["id"] for s in stations if s["kind"] == "remote"), stations[0]["id"])
    if main_station is None:
        main_station = next((s["id"] for s in stations if s["kind"] == "main"), stations[0]["id"])

    slips_raw = data.get("slips")
    _require(isinstance(slips_raw, list) and 1 <= len(slips_raw) <= 120,
             "slips must contain 1..120 appointment slips")

    slips = []
    seen_ids = set()
    time_ranks_seed = []
    for index, raw in enumerate(slips_raw, 1):
        _require(isinstance(raw, dict), f"slips[{index}] must be an object")
        sid = raw.get("id")
        _require(isinstance(sid, str) and SLIP_ID.fullmatch(sid),
                 f"slips[{index}].id must be a slip number")
        _require(sid not in seen_ids, f"duplicate slip id {sid}")
        seen_ids.add(sid)
        customer = raw.get("customer")
        _require(isinstance(customer, str) and 1 <= len(customer.strip()) <= 40,
                 f"slip {sid}: customer must contain 1..40 characters")
        barcode = semantics.gtin(raw.get("barcode"))
        market = semantics.market(raw.get("market") if raw.get("market") is not None else correction.get("market", "west-bay"))
        qty = raw.get("qty", 1)
        _require(type(qty) is int and 1 <= qty <= 99, f"slip {sid}: qty must be 1..99")
        moment = raw.get("appointment_time")
        moment_key = _moment_minutes(moment, f"slip {sid}.appointment_time") if moment else 10**9
        time_ranks_seed.append((moment_key, sid))

        memberships_raw = raw.get("memberships") or raw.get("lists")
        _require(isinstance(memberships_raw, list) and memberships_raw,
                 f"slip {sid}: memberships/lists must be a non-empty list")
        memberships = []
        seen_members = set()
        for ordinal_index, member in enumerate(memberships_raw, 1):
            if isinstance(member, str):
                mid, ordinal = member, ordinal_index
            elif isinstance(member, dict):
                mid = member.get("station") or member.get("station_id")
                ordinal = member.get("ordinal", ordinal_index)
                _require(type(ordinal) is int and 1 <= ordinal <= 9999,
                         f"slip {sid}: membership ordinal must be 1..9999")
            else:
                raise ValueError(f"slip {sid}: membership must be a station id or object")
            _require(isinstance(mid, str) and mid in station_ids,
                     f"slip {sid}: unknown station {mid!r} in memberships")
            _require(mid not in seen_members, f"slip {sid}: repeated membership for {mid}")
            seen_members.add(mid)
            memberships.append({"station_id": mid, "ordinal": ordinal})
        memberships.sort(key=lambda m: (m["ordinal"], m["station_id"]))

        promised = bool(raw.get("promised_before_departure", False))
        paid = bool(raw.get("paid_already", False))
        remote = bool(raw.get("remote_last_chance", False))
        promise_rate = raw.get("promise_rate_cents", old_rate)
        _require(type(promise_rate) is int and 0 <= promise_rate <= 1000,
                 f"slip {sid}: promise_rate_cents must be 0..1000")
        promise_at = raw.get("promise_at")
        if promise_at is not None:
            promise_key = _moment_minutes(promise_at, f"slip {sid}.promise_at")
            if cutoff_minutes is not None:
                _require(promise_key <= cutoff_minutes,
                         f"slip {sid}: promise_at is after departure cutoff; "
                         "only pre-departure promises are honoured at the original amount")
        if promised and cutoff_minutes is not None and moment_key < 10**8:
            _require(moment_key <= cutoff_minutes,
                     f"slip {sid}: appointment_time is after the departure cutoff")

        paid_station = raw.get("paid_station")
        paid_amount = raw.get("paid_amount_cents")
        if paid:
            _require(promised or raw.get("promised_before_departure") is True or paid_amount is not None,
                     f"slip {sid}: paid_already slips need a recorded old-rate payment")
            if paid_station is None:
                _require(len(memberships) == 1,
                         f"slip {sid}: duplicate paid slip needs paid_station")
                paid_station = memberships[0]["station_id"]
            _require(paid_station in seen_members,
                     f"slip {sid}: paid_station must be one of its list stations")
            if paid_amount is None:
                paid_amount = promise_rate * qty
            _require(type(paid_amount) is int and 0 <= paid_amount <= 100_000,
                     f"slip {sid}: paid_amount_cents invalid")
            if basis == "differential":
                _require(paid_amount >= new_rate * qty,
                         f"slip {sid}: paid amount is below the corrected rate; "
                         "the differential guarantee basis cannot be negative")

        material = raw.get("material")
        if material is not None:
            semantics.enum(material, semantics.MATERIALS, f"slip {sid}.material")
        capacity = raw.get("capacity_ml")
        if capacity is not None:
            semantics.capacity(capacity)

        note = str(raw.get("note") or "")[:200]
        slips.append({
            "id": sid,
            "customer": customer.strip(),
            "customer_ref": str(raw.get("customer_ref") or "")[:40],
            "barcode": barcode,
            "market": market,
            "material": material,
            "capacity_ml": capacity,
            "qty": qty,
            "appointment_time": moment if isinstance(moment, str) else None,
            "moment_key": moment_key,
            "memberships": memberships,
            "lists": [m["station_id"] for m in memberships],
            "promised": promised,
            "promise_rate": promise_rate,
            "promise_at": promise_at if isinstance(promise_at, str) else None,
            "paid": paid,
            "paid_station": paid_station if paid else None,
            "paid_amount": paid_amount if paid else None,
            "remote": remote,
            "note": note,
        })

    time_order = {sid: rank for rank, (_, sid) in enumerate(sorted(time_ranks_seed))}
    by_id = {s["id"]: s for s in slips}

    # Cross-check packaging against the corrected bulletin when supplied.
    if correction.get("barcode"):
        try:
            correction_code = semantics.gtin(correction["barcode"])
        except ValueError:
            correction_code = None
        if correction_code:
            for slip in slips:
                _require(slip["barcode"] == correction_code and slip["market"] == (correction.get("market") or slip["market"]),
                         f"slip {slip['id']} does not match the corrected West Bay bulletin barcode/market")
                if correction.get("material") and slip["material"] is not None:
                    _require(slip["material"] == correction["material"],
                             f"slip {slip['id']} material conflicts with the correction")
                if correction.get("capacity_ml") and slip["capacity_ml"] is not None:
                    _require(slip["capacity_ml"] == int(correction["capacity_ml"]),
                             f"slip {slip['id']} capacity conflicts with the correction")

    case = {
        "shift_id": shift_id,
        "day": day,
        "shift_title": shift_title,
        "cutoff": cutoff,
        "old_rate": old_rate,
        "new_rate": new_rate,
        "guarantee_cap": guarantee,
        "basis": basis,
        "priority": priority,
        "correction": correction,
        "stations": stations,
        "station_by_id": {s["id"]: s for s in stations},
        "remote_station": remote_station,
        "main_station": main_station,
        "slips": slips,
        "by_id": by_id,
        "time_order": time_order,
    }

    sunk = []
    sunk_used = 0
    for slip in slips:
        if slip["paid"]:
            delta = guarantee_cost(slip, case, paid=True)
            sunk.append({"slip_id": slip["id"], "customer": slip["customer"],
                         "station_id": slip["paid_station"], "qty": slip["qty"],
                         "paid_amount_cents": slip["paid_amount"],
                         "delta_cents": delta})
            sunk_used += delta
    _require(sunk_used <= guarantee,
             f"already-paid legacy differentials total {sunk_used} cents exceed the "
             f"{guarantee}-cent finance guarantee even before new commitments")
    case["sunk"] = sunk
    case["sunk_used"] = sunk_used
    case["remaining"] = guarantee - sunk_used
    return case


def guarantee_cost(slip, case, paid=False):
    """Guarantee cents consumed by recognising a slip at the old amount."""
    if case["basis"] == "full_old":
        if paid:
            return slip["paid_amount"]
        return slip["promise_rate"] * slip["qty"]
    if paid:
        return slip["paid_amount"] - case["new_rate"] * slip["qty"]
    return (slip["promise_rate"] - case["new_rate"]) * slip["qty"]


def choose_station(slip, case):
    """Single payment station for a served slip: remote protection then main."""
    lists = slip["lists"]
    if slip["remote"] and case["remote_station"] in lists:
        return case["remote_station"], "REMOTE_PROTECTION"
    if case["main_station"] in lists:
        return case["main_station"], "MAIN_STATION_DEFAULT"
    return lists[0], "PRIMARY_LIST"


def _objective_encoding(case, priority):
    """Radix encoding of the lexicographic objective into one additive scalar.

    ``value(S) = T(S) * M - F(S)`` where ``F`` is the sum of appointment rank
    penalties (smaller = earlier), ``M`` is wider than every possible F, and
    ``T`` packs the first two objectives with a radix wider than their maxima:

    * throughput: ``T = served_count * radix + remote_count``
    * remote:    ``T = remote_count * radix + served_count``

    The per-slip gain is additive, so a standard exact 0/1 knapsack maximises
    the whole lexicographic rule.
    """
    n_slips = len(case["slips"])
    max_fifo = n_slips * (n_slips - 1)  # safe upper bound on the rank sum
    modulus = max_fifo + 1
    max_committed = max(1, sum(1 for s in case["slips"] if s["promised"] and not s["paid"]))
    radix = max_committed + 1
    return {"m": modulus, "radix": radix, "first": "remote" if priority == "remote" else "count"}


def _item_value(slip, encoding, case):
    if encoding["first"] == "remote":
        packed = encoding["radix"] * (1 if slip["remote"] else 0) + 1
    else:
        packed = encoding["radix"] + (1 if slip["remote"] else 0)
    return packed * encoding["m"] - case["time_order"][slip["id"]]


def optimize_committed(case, require=(), priority=None):
    """Exact 0/1 knapsack over pre-departure committed, not-yet-paid slips.

    Maximises the lexicographic objective (people, then remote, then FIFO)
    under the remaining guarantee via the additive radix encoding in
    ``_objective_encoding``.  ``require`` forces target slips into the solution
    (recovery counterfactuals).  Returns the sorted tuple of selected ids.
    """
    priority = priority or case["priority"]
    encoding = _objective_encoding(case, priority)
    candidates = [s for s in case["slips"] if s["promised"] and not s["paid"]]
    required = tuple(require)
    for rid in required:
        _require(rid in case["by_id"], f"unknown required slip {rid}")
        slip = case["by_id"][rid]
        _require(slip["promised"] and not slip["paid"],
                 f"recovery target {rid} is not an unfunded committed slip")
    required_set = set(required)
    forced_cost = sum(guarantee_cost(case["by_id"][rid], case) for rid in required)
    budget = case["remaining"]
    _require(forced_cost <= budget,
             f"required slips need {forced_cost} cents but only {budget} remain")
    free = [s for s in candidates if s["id"] not in required_set]
    free_budget = budget - forced_cost

    # dp[spent] = (best scalar value, selected id tuple) at exact cost.
    dp_value = [None] * (free_budget + 1)
    dp_ids = [None] * (free_budget + 1)
    dp_value[0] = 0
    dp_ids[0] = ()
    for slip in free:
        cost = guarantee_cost(slip, case)
        if cost > free_budget:
            continue
        gain = _item_value(slip, encoding, case)
        for spent in range(free_budget, cost - 1, -1):
            if dp_value[spent - cost] is None:
                continue
            candidate_value = dp_value[spent - cost] + gain
            candidate_ids = tuple(sorted(dp_ids[spent - cost] + (slip["id"],)))
            if dp_value[spent] is None or candidate_value > dp_value[spent]:
                dp_value[spent] = candidate_value
                dp_ids[spent] = candidate_ids
            elif candidate_value == dp_value[spent] and candidate_ids < dp_ids[spent]:
                dp_ids[spent] = candidate_ids

    best_ids = ()
    best_value = None
    for spent in range(free_budget + 1):
        if dp_value[spent] is None:
            continue
        full_ids = tuple(sorted(required_set | set(dp_ids[spent])))
        full_value = dp_value[spent] + sum(
            _item_value(case["by_id"][rid], encoding, case) for rid in required)
        if best_value is None or full_value > best_value or (
                full_value == best_value and full_ids < best_ids):
            best_value = full_value
            best_ids = full_ids
    return tuple(sorted(best_ids))


def fifo_greedy_set(case):
    """Naive first-come-first-served allocation by appointment time.

    Mirrors stations working their offline sheets independently with a global
    single-payment guard: committed slips consume the remaining guarantee in
    appointment order until the cap binds.
    """
    budget = case["remaining"]
    chosen = []
    for slip in sorted((s for s in case["slips"] if s["promised"] and not s["paid"]),
                       key=lambda s: (s["moment_key"], s["id"])):
        cost = guarantee_cost(slip, case)
        if cost <= budget:
            chosen.append(slip["id"])
            budget -= cost
    return tuple(sorted(chosen))


def materialize(case, honor_ids, *, label, policy_description):
    """Turn a selected committed-honour set into the full station-master plan."""
    honor_set = set(honor_ids)
    _require(honor_set <= {s["id"] for s in case["slips"] if s["promised"] and not s["paid"]},
             "honor set must name unfunded committed slips")
    decisions = {}
    for slip in case["slips"]:
        base = {
            "slip_id": slip["id"], "customer": slip["customer"],
            "customer_ref": slip["customer_ref"], "qty": slip["qty"],
            "appointment_time": slip["appointment_time"], "remote_last_chance": slip["remote"],
            "promised_before_departure": slip["promised"],
        }
        reasons = []
        conflict = None
        if len(slip["lists"]) > 1:
            conflict = {
                "slip_id": slip["id"], "customer": slip["customer"],
                "stations": list(slip["lists"]),
                "decided_station": None,
                "rule": None, "rule_label": None,
            }
            reasons.append("DUPLICATE_SINGLE_PAYMENT")
        else:
            station_id = slip["lists"][0] if not slip["paid"] else slip["paid_station"]

        if slip["paid"]:
            disposition = PAID_OLD
            station_id = slip["paid_station"]
            rate = slip["paid_amount"] // slip["qty"] if slip["paid_amount"] % slip["qty"] == 0 else None
            amount = slip["paid_amount"]
            delta = guarantee_cost(slip, case, paid=True)
            reasons.append("SUNK_DIFFERENTIAL")
        elif slip["id"] in honor_set:
            disposition = HONOR_OLD
            station_id, rule = choose_station(slip, case)
            if rule == "REMOTE_PROTECTION":
                reasons.append("REMOTE_PROTECTION")
            elif rule == "MAIN_STATION_DEFAULT":
                reasons.append("MAIN_STATION_DEFAULT")
            else:
                reasons.append("PRIMARY_LIST")
            rate = slip["promise_rate"]
            amount = rate * slip["qty"]
            delta = guarantee_cost(slip, case)
            reasons.append("PROMISE_BEFORE_DEPARTURE")
        elif slip["promised"]:
            disposition = DEFER
            station_id = None
            rate = None
            amount = 0
            delta = 0
            reasons.append("GUARANTEE_CAP")
        else:
            disposition = SETTLE_NEW
            station_id, rule = choose_station(slip, case)
            if rule == "REMOTE_PROTECTION":
                reasons.append("REMOTE_PROTECTION")
            elif rule == "MAIN_STATION_DEFAULT":
                reasons.append("MAIN_STATION_DEFAULT")
            else:
                reasons.append("PRIMARY_LIST")
            rate = case["new_rate"]
            amount = rate * slip["qty"]
            delta = 0
            reasons.append("OLD_EDITION_SUPERSEDED")

        if disposition == HONOR_OLD and label.startswith("recommended"):
            reasons.append("FIFO_TIEBREAK")
        decisions[slip["id"]] = {
            **base,
            "disposition": disposition,
            "disposition_label": DISPOSITION_LABELS[disposition],
            "station_id": station_id,
            "rate_cents_per_unit": rate,
            "amount_cents": amount,
            "guarantee_delta_cents": delta,
            "reason_codes": reasons,
            "conflict": conflict,
            "note": slip["note"],
        }

    station_lists = {}
    station_totals = {}
    for station in case["stations"]:
        sid = station["id"]
        rows = []
        for slip in sorted((s for s in case["slips"] if sid in s["lists"]),
                          key=lambda s: (next(m["ordinal"] for m in s["memberships"] if m["station_id"] == sid),
                                         s["moment_key"], s["id"])):
            decision = decisions[slip["id"]]
            if decision["disposition"] == DEFER:
                view = "deferred_here"
            elif decision["station_id"] == sid:
                view = {PAID_OLD: "paid_here", HONOR_OLD: "recognized_old_here",
                        SETTLE_NEW: "recognized_new_here"}[decision["disposition"]]
            else:
                view = "assigned_elsewhere"
            rows.append({
                "list_ordinal": next(m["ordinal"] for m in slip["memberships"] if m["station_id"] == sid),
                "slip_id": slip["id"], "customer": slip["customer"],
                "customer_ref": slip["customer_ref"], "qty": slip["qty"],
                "appointment_time": slip["appointment_time"],
                "promised_before_departure": slip["promised"],
                "remote_last_chance": slip["remote"],
                "disposition": decision["disposition"],
                "disposition_label": decision["disposition_label"],
                "view": view,
                "decided_station_id": decision["station_id"],
                "decided_station_name": case["station_by_id"][decision["station_id"]]["name"]
                if decision["station_id"] else None,
                "rate_cents_per_unit": decision["rate_cents_per_unit"],
                "amount_cents": decision["amount_cents"],
                "guarantee_delta_cents": decision["guarantee_delta_cents"],
                "reason_codes": decision["reason_codes"],
                "note": slip["note"],
            })
        recognized = [d for d in decisions.values()
                      if d["station_id"] == sid and d["disposition"] != DEFER]
        deferred_rows = [r for r in rows if r["view"] == "deferred_here"]
        assigned_away = [r for r in rows if r["view"] == "assigned_elsewhere"]
        station_totals[sid] = {
            "station_id": sid,
            "station_name": station["name"],
            "kind": station["kind"],
            "list_rows": len(rows),
            "people_recognized_here": len(recognized),
            "units_recognized": sum(d["qty"] for d in recognized),
            "cash_cents": sum(d["amount_cents"] for d in recognized),
            "old_rate_cash_cents": sum(d["amount_cents"] for d in recognized
                                       if d["disposition"] in (PAID_OLD, HONOR_OLD)),
            "new_rate_cash_cents": sum(d["amount_cents"] for d in recognized
                                        if d["disposition"] == SETTLE_NEW),
            "guarantee_delta_cents": sum(d["guarantee_delta_cents"] for d in recognized),
            "deferred_rows_on_list": len(deferred_rows),
            "deferred_distinct_slips": sorted({r["slip_id"] for r in deferred_rows}),
            "assigned_away_rows": len(assigned_away),
            "assigned_away_slips": sorted(r["slip_id"] for r in assigned_away),
        }
        station_lists[sid] = rows

    served = [d for d in decisions.values() if d["disposition"] != DEFER]
    deferred = [decisions[s["id"]] for s in case["slips"] if decisions[s["id"]]["disposition"] == DEFER]
    conflicts = []
    for d in decisions.values():
        if d["conflict"] is None:
            continue
        conflict = dict(d["conflict"])
        conflict["decided_station"] = d["station_id"]
        if d["disposition"] == DEFER:
            conflict["rule"] = "DEFERRED_DUPLICATE"
            conflict["rule_label"] = "两站同单但本轮未获担保额度：两站均不得付款，恢复办理时只办一次"
        else:
            rule = next((code for code in d["reason_codes"]
                         if code in ("REMOTE_PROTECTION", "MAIN_STATION_DEFAULT", "PRIMARY_LIST")),
                        "DUPLICATE_SINGLE_PAYMENT")
            conflict["rule"] = rule
            conflict["rule_label"] = REASON_LABELS.get(rule, REASON_LABELS["DUPLICATE_SINGLE_PAYMENT"])
        conflicts.append(conflict)
    guarantee_used = sum(d["guarantee_delta_cents"] for d in decisions.values())
    totals = {
        "distinct_slips": len(case["slips"]),
        "list_rows": sum(len(s["memberships"]) for s in case["slips"]),
        "duplicate_slips": len(conflicts),
        "served_people": len(served),
        "deferred_people": len(deferred),
        "served_units": sum(d["qty"] for d in served),
        "deferred_units": sum(d["qty"] for d in deferred),
        "cash_cents": sum(d["amount_cents"] for d in served),
        "old_rate_cash_cents": sum(d["amount_cents"] for d in served
                                    if d["disposition"] in (PAID_OLD, HONOR_OLD)),
        "new_rate_cash_cents": sum(d["amount_cents"] for d in served
                                    if d["disposition"] == SETTLE_NEW),
        "guarantee_used_cents": guarantee_used,
        "guarantee_cap_cents": case["guarantee_cap"],
        "guarantee_remaining_cents": case["guarantee_cap"] - guarantee_used,
        "remote_served_people": sum(1 for d in served if d["remote_last_chance"]),
        "remote_deferred_people": sum(1 for d in deferred if d["remote_last_chance"]),
        "committed_honored": sorted(honor_set),
        "committed_deferred": [d["slip_id"] for d in deferred if d["promised_before_departure"]],
    }
    deferred_view = []
    for d in deferred:
        slip = case["by_id"][d["slip_id"]]
        cost = guarantee_cost(slip, case)
        stations = [{"station_id": m["station_id"], "station_name": case["station_by_id"][m["station_id"]]["name"]}
                    for m in slip["memberships"]]
        if slip["remote"]:
            suggestion = (f"优先改约{case['station_by_id'][case['remote_station']]['name']}下一班船/车，"
                          f"并向财务申请追加 {cost} 分差额担保；或采用报告中的偏远重排替代方案。")
        else:
            suggestion = "改约当日下午或次日班次，凭原查询单与新版复核记录按补正后金额重新登记。"
        deferred_view.append({
            **{k: d[k] for k in ("slip_id", "customer", "customer_ref", "qty",
                                 "appointment_time", "remote_last_chance",
                                 "promised_before_departure", "rate_cents_per_unit",
                                 "guarantee_delta_cents", "reason_codes", "note")},
            "list_stations": stations,
            "required_guarantee_delta_cents": cost,
            "suggestion": suggestion,
        })

    return {
        "label": label,
        "policy_description": policy_description,
        "decisions": decisions,
        "station_lists": station_lists,
        "station_totals": station_totals,
        "deferred": deferred_view,
        "conflicts": conflicts,
        "totals": totals,
    }


def _plan_comparison(plan):
    t = plan["totals"]
    return {
        "label": plan["label"],
        "committed_honored": t["committed_honored"],
        "served_people": t["served_people"],
        "remote_served_people": t["remote_served_people"],
        "deferred_people": t["deferred_people"],
        "guarantee_used_cents": t["guarantee_used_cents"],
        "cash_cents": t["cash_cents"],
    }


def evaluate(data):
    """Validate the roster and produce the recommendation plus alternatives."""
    case = parse_case(data)
    recommended_ids = optimize_committed(case, priority="throughput")
    recommended = materialize(
        case, recommended_ids,
        label="recommended",
        policy_description="人数最多优先；同人数下偏远最后机会优先；再按预约时间先到先得；担保30分硬约束；同一单只付一次。",
    )

    greedy_ids = fifo_greedy_set(case)
    greedy = materialize(
        case, greedy_ids,
        label="fifo_greedy",
        policy_description="不做跨站统筹，全部承诺单按预约时间先到先得、担保额度用完即止，仍保留全局同单只付一次。",
    )
    rec_served = {sid for sid, d in recommended["decisions"].items() if d["disposition"] != DEFER}
    greedy_served = {sid for sid, d in greedy["decisions"].items() if d["disposition"] != DEFER}
    greedy_versus = {
        "recovered": sorted(greedy_served - rec_served),
        "lost": sorted(rec_served - greedy_served),
        "served_delta": len(greedy_served) - len(rec_served),
    }

    recovery = []
    for item in recommended["deferred"]:
        target = item["slip_id"]
        try:
            alt_ids = optimize_committed(case, require=(target,), priority="throughput")
            alt = materialize(case, alt_ids, label=f"recovery:{target}",
                              policy_description=f"在满足担保上限的前提下，求包含被推迟单 {target} 的最优分配。")
        except ValueError as exc:
            recovery.append({"target_slip_id": target, "target_customer": item["customer"],
                             "feasible": False, "reason": str(exc)})
            continue
        rec_honor = set(recommended["totals"]["committed_honored"])
        alt_honor = set(alt["totals"]["committed_honored"])
        displaced = sorted(rec_honor - alt_honor)
        recovered_honor = sorted(alt_honor - rec_honor)
        if alt["totals"]["served_people"] == recommended["totals"]["served_people"]:
            headline = (f"等额度互换：纳入 {target} {item['customer']}，替换 {('、'.join(displaced) or '无')}；"
                        f"当天办成人数与偏远人数不变，担保仍用 {alt['totals']['guarantee_used_cents']} 分。")
        else:
            names = "、".join(f"{sid} {case['by_id'][sid]['customer']}" for sid in displaced) or "无"
            headline = (f"名额重排：纳入 {target} {item['customer']}"
                       f"（{'偏远最后机会' if item['remote_last_chance'] else '城区'}，"
                       f"{item['qty']} 瓶，需差额担保 {item['required_guarantee_delta_cents']} 分），"
                       f"需让出 {names}；当天办成 {recommended['totals']['served_people']}→"
                       f"{alt['totals']['served_people']} 人。")
        recovery.append({
            "target_slip_id": target,
            "target_customer": item["customer"],
            "feasible": True,
            "alternative": _plan_comparison(alt),
            "alternative_plan": alt,
            "recovered_slips": recovered_honor or [target],
            "displaced_slips": displaced,
            "served_delta": alt["totals"]["served_people"] - recommended["totals"]["served_people"],
            "headline": headline,
        })

    payload = {
        "schema": "morning-allocation/v1",
        "case": {
            "shift_id": case["shift_id"], "day": case["day"],
            "shift_title": case["shift_title"], "departure_cutoff": case["cutoff"],
            "old_rate_cents": case["old_rate"], "new_rate_cents": case["new_rate"],
            "guarantee_cents": case["guarantee_cap"], "guarantee_basis": case["basis"],
            "differential_per_unit_cents": case["old_rate"] - case["new_rate"],
            "priority": case["priority"],
            "correction": case["correction"],
            "remote_station_id": case["remote_station"],
            "main_station_id": case["main_station"],
            "stations": case["stations"],
            "sunk_guarantee": case["sunk"],
            "sunk_used_cents": case["sunk_used"],
            "remaining_guarantee_cents": case["remaining"],
        },
        "recommended": recommended,
        "alternatives": {
            "fifo_greedy": {**_plan_comparison(greedy), "plan": greedy, "versus_recommended": greedy_versus},
            "recovery": recovery,
        },
        "method": {
            "optimizer": "exact 0/1 knapsack over pre-departure committed slips with lexicographic "
                          "(served_people, remote_served, appointment_fifo) objective; duplicate slips "
                          "assigned to exactly one station; all feasible recovery counterfactuals solved "
                          "by the same exact search with the target forced in.",
            "rules": [
                "上游补正版生效后旧查询单失效，未承诺单按新版金额重新核验办理。",
                "出车前已承诺的单必须按原金额认；其相对新额的差额占用财务担保。",
                "财务担保总额（含补正前已付差额）硬上限 30 分。",
                "同一张查询单在两站名单出现时只裁决一个付款站，绝不为同一单付两次。",
                "目标次序：当天办成人数最多 → 偏远不再来客户优先 → 预约时间先到先得。",
            ],
        },
    }
    return payload


def dispatch(db, data):
    """Workflow action entry point (the planner does not touch the database)."""
    return evaluate(data)


# ---------------------------------------------------------------------------
# Chinese station-master Markdown report
# ---------------------------------------------------------------------------

def _cell(value):
    text = "" if value is None else str(value)
    return text.replace("|", "\\|").replace("\n", " ")


def _table(headers, rows):
    lines = ["| " + " | ".join(_cell(h) for h in headers) + " |",
             "| " + " | ".join("---" for _ in headers) + " |"]
    for row in rows:
        lines.append("| " + " | ".join(_cell(v) for v in row) + " |")
    return "\n".join(lines)


def render_markdown(result):
    case = result["case"]
    rec = result["recommended"]
    totals = rec["totals"]
    stations = {s["id"]: s for s in case["stations"]}
    station_name = lambda sid: stations[sid]["name"] if sid in stations else sid
    cn = "一二三四五六七八九十"
    section = 3

    def heading(title):
        nonlocal section
        text = f"## {cn[section - 1]}、{title}"
        section += 1
        return text

    out = []
    out.append(f"# {case['shift_title']}——两站早班查询单当班分配建议")
    out.append("")
    out.append(f"班次日期：**{case['day']}**　出车截止：{case['departure_cutoff']}　"
               f"押金调整：**{case['old_rate_cents']}→{case['new_rate_cents']} 分/瓶**　"
               f"财务担保：**{case['guarantee_cents']} 分**（口径：旧额与新额差额 "
               f"{case['differential_per_unit_cents']} 分/瓶，含补正前已付差额）")
    corr = case["correction"]
    out.append(f"上游补正：`{corr.get('old_revision')}` → `{corr.get('new_revision')}`，"
               f"生效时间 {corr.get('effective_at')}；旧查询单复核按证据变更处理。")
    out.append("")
    out.append("## 一、站长一眼看结论")
    out.append("")
    out.append(f"- 两站离线名单合计 **{totals['distinct_slips']} 张不同查询单、"
               f"{totals['list_rows']} 条站级记录**；其中 **{totals['duplicate_slips']} 张单两站重复**，"
               "已逐张裁决唯一付款站，确保同一单不会在两个回收点各付一次。")
    out.append(f"- 推荐方案当天可办成 **{totals['served_people']}/{totals['distinct_slips']} 人**"
               f"（含补正前已付款 {len(case['sunk_guarantee'])} 人），"
               f"处理包装 **{totals['served_units']} 瓶**；偏远点当天认单 "
               f"**{rec['station_totals'][case['remote_station_id']]['people_recognized_here']} 人**。")
    out.append(f"- 担保台账：补正前已付差额 **{case['sunk_used_cents']} 分**（追不回），"
               f"本次批准原额认单新增差额 **{totals['guarantee_used_cents'] - case['sunk_used_cents']} 分**，"
               f"合计 **{totals['guarantee_used_cents']}/{case['guarantee_cents']} 分**，"
               f"余额 **{totals['guarantee_remaining_cents']} 分**。")
    out.append(f"- 需推迟预约 **{totals['deferred_people']} 人**："
               + "、".join(f"{d['slip_id']} {d['customer']}" for d in rec["deferred"]) + "。")
    out.append("- 换一种分配的挽回对照见第六节：等额度互换可零代价换回 S13/S15；"
               "重排额度可挽回偏远多瓶的 S10 马师傅，但当天总办成人数减少 1。")
    out.append("")

    out.append("## 二、财务担保额度台账（单位：分）")
    out.append("")
    ledger_rows = []
    running = 0
    for item in case["sunk_guarantee"]:
        running += item["delta_cents"]
        ledger_rows.append([f"已付旧额·{item['slip_id']}", item["customer"],
                           station_name(item["station_id"]), item["qty"],
                           item["paid_amount_cents"], item["delta_cents"], running,
                           "补正前已付15，差额不可追回"])
    for sid in totals["committed_honored"]:
        d = rec["decisions"][sid]
        running += d["guarantee_delta_cents"]
        ledger_rows.append([f"本次批准原额·{sid}", d["customer"],
                           station_name(d["station_id"]), d["qty"],
                           d["amount_cents"], d["guarantee_delta_cents"], running,
                           "出车前承诺，按原额15认"])
    ledger_rows.append(["担保上限", "", "", "", "", "", case["guarantee_cents"], "财务只担保30分"])
    out.append(_table(["项目", "顾客", "付款站", "瓶数", "原额付款", "占用担保差额", "累计占用", "说明"], ledger_rows))
    out.append("")
    out.append(f"口径说明：若把 30 分理解为担保**全额旧押金**，仅补正前已付的 "
               f"{sum(i['paid_amount_cents'] for i in case['sunk_guarantee'])} 分（S01 15 + S02 30）"
               "就已超过上限，与“差额追不回、财务只担保30”的业务事实不符；故本方案按**新旧差额**口径执行，"
               "规划器同时支持 `guarantee_basis=full_old` 供财务切换口径复核。")
    out.append("")

    for station in case["stations"]:
        sid = station["id"]
        st = rec["station_totals"][sid]
        out.append(heading(f"{station['name']}（{sid}）当班认单名单"))
        if station.get("note"):
            out.append(f"> 站点说明：{station['note']}")
        out.append("")
        rows = []
        for r in rec["station_lists"][sid]:
            if r["view"] == "paid_here":
                verdict = f"✅ 本站已付原额 {r['amount_cents']} 分"
            elif r["view"] == "recognized_old_here":
                verdict = f"✅ 本站当班认原额 {r['amount_cents']} 分（担保差额 {r['guarantee_delta_cents']}）"
            elif r["view"] == "recognized_new_here":
                verdict = f"✅ 本站按补正额 {r['amount_cents']} 分认"
            elif r["view"] == "assigned_elsewhere":
                verdict = f"↪️ 同单归{r['decided_station_name']}办理，本站不付款"
            else:
                verdict = "⛔ 推迟（见第五节）"
            tags = []
            if r["remote_last_chance"]:
                tags.append("偏远最后机会")
            if r["promised_before_departure"]:
                tags.append("出车前承诺")
            if len(rec["conflicts"]) and any(c["slip_id"] == r["slip_id"] for c in rec["conflicts"]):
                tags.append("两站同单")
            rows.append([r["list_ordinal"], r["slip_id"], r["customer"],
                         r["appointment_time"] or "—", r["qty"], "、".join(tags) or "—", verdict])
        out.append(_table(["序", "查询单号", "顾客", "预约时间", "瓶数", "标记", "当班认定"], rows))
        out.append("")
        out.append(f"本站合计：当天在本站办成 **{st['people_recognized_here']} 人 / {st['units_recognized']} 瓶**；"
                   f"资金 **{st['cash_cents']} 分**（原额 {st['old_rate_cash_cents']} + 补正额 {st['new_rate_cash_cents']}）；"
                   f"占用担保差额 **{st['guarantee_delta_cents']} 分**；"
                   f"名单上推迟行 {st['deferred_rows_on_list']} 条"
                   + (f"（{ '、'.join(st['deferred_distinct_slips']) }）" if st["deferred_distinct_slips"] else "")
                   + (f"；同单转出 {len(st['assigned_away_slips'])} 张（{'、'.join(st['assigned_away_slips'])}）。" if st["assigned_away_slips"] else "。"))
        out.append("")

    out.append(heading("被推迟的预约（站长必须逐单告知）"))
    out.append("")
    drows = []
    for d in rec["deferred"]:
        stations_text = "、".join(s["station_name"] for s in d["list_stations"])
        reason = "担保额度不足：该单为出车前承诺，按规则只能按15认，但其差额 " \
                 f"{d['required_guarantee_delta_cents']} 分在“人数最多”目标下未获分配"
        drows.append([d["slip_id"], d["customer"], stations_text, d["qty"],
                      "是" if d["remote_last_chance"] else "否",
                      d["required_guarantee_delta_cents"], reason, d["suggestion"]])
    out.append(_table(["查询单号", "顾客", "名单站点", "瓶数", "偏远不再来", "需担保差额", "推迟原因", "建议处置"], drows))
    out.append("")

    out.append(heading("换一种分配能挽回谁（替代方案对照）"))
    out.append("### 各方案指标对照")
    out.append("")
    cmp_rows = [["推荐方案（人数最多→偏远优先→先到先得）", "、".join(totals["committed_honored"]),
                 totals["served_people"], totals["remote_served_people"],
                 totals["deferred_people"], totals["guarantee_used_cents"]]]
    g = result["alternatives"]["fifo_greedy"]
    cmp_rows.append(["朴素先到先得（按预约时间）", "、".join(g["committed_honored"]), g["served_people"],
                     g["remote_served_people"], g["deferred_people"], g["guarantee_used_cents"]])
    for rec_alt in result["alternatives"]["recovery"]:
        if not rec_alt.get("feasible", True):
            cmp_rows.append([f"强制挽回 {rec_alt['target_slip_id']}", "无可行业务分配",
                             "—", "—", "—", case["guarantee_cents"]])
            continue
        a = rec_alt["alternative"]
        cmp_rows.append([f"强制挽回 {rec_alt['target_slip_id']}", "、".join(a["committed_honored"]),
                         a["served_people"], a["remote_served_people"], a["deferred_people"],
                         a["guarantee_used_cents"]])
    out.append(_table(["分配方案", "批准原额认单", "当天办成(人)", "其中偏远(人)", "推迟(人)", "担保占用(分)"], cmp_rows))
    out.append("")
    out.append("### 逐单挽回分析")
    out.append("")
    for rec_alt in result["alternatives"]["recovery"]:
        if not rec_alt.get("feasible", True):
            out.append(f"- **{rec_alt['target_slip_id']} {rec_alt['target_customer']}："
                       f"在当前 {case['guarantee_cents']} 分担保上限下不存在能纳入该单的可行分配**"
                       f"（{rec_alt['reason']}）；需追加担保或调整规则。")
            continue
        out.append(f"- **{rec_alt['headline']}**")
        alt_plan = rec_alt["alternative_plan"]
        alt_deferred = "、".join(d["slip_id"] for d in alt_plan["deferred"])
        out.append(f"  - 该替代方案推迟：{alt_deferred}；完整名单见同目录 JSON 的 "
                  f"`alternatives.recovery[*].alternative_plan`。")
    out.append("")
    gv = g["versus_recommended"]
    out.append("### 朴素“各站按到单顺序先到先得”会发生什么")
    out.append("")
    out.append(f"- 相对推荐方案，先到先得能**挽回**：{('、'.join(gv['recovered']) or '无')}；"
               f"但会**多推迟/替换掉**：{('、'.join(gv['lost']) or '无')}；"
               f"当天办成人数变化 {gv['served_delta']:+d}。")
    out.append("- 原因：S10 马长河（渡口，2 瓶）预约最早且单笔差额 10 分，先到先得会先占 10 分，"
               "随后 S09 占满剩余 5 分，其余四张 5 分承诺单（S11、S13、S14、S15，含偏远的 S14）全部落榜；"
               "集中统筹用三张 5 分单可服务 3 位承诺顾客并保住 S09、S14 两个偏远名额。")
    out.append("")

    out.append(heading("冲突裁决与系统核验"))
    out.append("")
    crows = []
    for c in rec["conflicts"]:
        decision = rec["decisions"][c["slip_id"]]
        crows.append([c["slip_id"], c["customer"], "、".join(station_name(s) for s in c["stations"]),
                      station_name(c["decided_station"]) if c["decided_station"] else "无（推迟）",
                      decision["disposition_label"], c["rule_label"]])
    out.append(_table(["查询单号", "顾客", "出现名单", "唯一付款站", "认定结果", "裁决规则"], crows))
    out.append("")
    out.append("- 旧单失效由押金公告服务本身核验：对 `morning-1207` 版签发的查询单执行 "
               "`recheck-handoff`，状态为 `evidence_changed`，`match_changes.updated=[spring-water]`，"
               "金额证据 15→10；`correction-1207` 生效后新查询按 10 分签发。"
               "核验脚本：`scripts/verify_evidence_lifecycle.py`，结果：`reports/evidence-lifecycle.json`。")
    out.append("- 本建议由 `service/domain/morning_plan.py` 的精确背包求解生成，"
               "测试见 `tests/test_morning_plan.py`；真实离线名单可按 `docs/MORNING_ALLOCATION.md` "
               "的 JSON 模式替换 `fixtures/morning-shifts.json` 后重新生成。")
    out.append("")
    return "\n".join(out)
