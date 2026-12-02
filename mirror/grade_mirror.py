#!/usr/bin/env python3
"""MIRROR GRADING HARNESS — MIRROR-DESIGN.md §6.

Pairs mirror decision records (replay or live-paper JSONL) with the
VM lane's rounds in micro_lane_state.json, keyed by window, and
compares field by field:

  played-or-not - side - entry ask (delta reported, flag > 0.02) -
  stake (deterministic given the same inputs: any mismatch on
  identical inputs is a bug, not noise) - dip fired-or-not + fill +
  boost (mult, RIDGE call price) - ticket price - EXIT-30 - catches
  (per tier: filled-or-not, gated flag).

For replay records the harness ALSO re-derives the stake straight
from the lane's own stake_rule inputs (parse_stake_rule) and checks
lane stake == solve == mirror stake to the cent.

Every mismatch is classified: book-read delta (entry basis differs),
timing/path delta (the mirror's cleaned path series vs the lane's
live venue reads), lane-state (the lane's guard/fill machinery the
mirror does not model), or UNEXPLAINED (a bug until proven otherwise).

Usage:
  python3 grade_mirror.py --records mirror_records.replay.jsonl \
      --state <micro_lane_state.json> [--out grade.json]
"""

import argparse
import json
import sys

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from mirror_runner import growth_solve, parse_stake_rule  # noqa: E402

PLAYED = ("PLAYED", "EXITED_30")


def lane_dip(r):
    adds = r.get("dip_adds") or []
    if not adds:
        return None
    a = adds[0]
    ticket = None
    for s in a.get("sells") or []:
        if s.get("kind") == "safe":
            ticket = s.get("price")
            break
    return {"fill_price": a.get("fill_price"),
            "stake": a.get("stake"),
            "boost_mult": a.get("boost_mult"),
            "ridge_call_price": a.get("ridge_call_price"),
            "ticket": ticket}


def lane_catch_filled(c):
    return bool(c.get("fill_price") is not None
                or float(c.get("shares") or 0.0) > 0)


def grade(records, st):
    rounds = {r["window"]: r for r in st.get("rounds") or []
              if r.get("lane") != "EARLY_POCKET"}
    rows = []
    counts = {"windows": 0, "played_match": 0, "side_match": 0,
              "stake_checked": 0, "stake_match": 0,
              "stake_mismatch": [],
              "dip_compared": 0, "dip_match": 0, "dip_mismatch": [],
              "exit30_compared": 0, "exit30_match": 0,
              "exit30_mismatch": [],
              "catch_compared": 0, "catch_match": 0,
              "catch_mismatch": [],
              "ask_delta_flagged": []}
    for rec in records:
        w = rec["window"]
        r = rounds.get(w)
        if r is None:
            continue
        counts["windows"] += 1
        lane_played = r.get("status") in PLAYED or \
            r.get("status") == "NO_FILL"
        mirror_played = rec.get("action") == "PLAY"
        row = {"window": w, "lane_status": r.get("status"),
               "mirror_action": rec.get("action")}
        if lane_played == mirror_played:
            counts["played_match"] += 1
        else:
            row["played_mismatch"] = (
                "lane-state" if r.get("status") in
                ("NO_PLAY", "POT_DONE") else "UNEXPLAINED")
        if mirror_played and lane_played:
            if rec.get("side") == r.get("side"):
                counts["side_match"] += 1
            else:
                row["side_mismatch"] = True
            # entry ask delta
            la = None
            for k in ("ask_at_decision", "ask_at_first_call"):
                if r.get(k) and r[k].get("price") is not None:
                    la = float(r[k]["price"])
                    break
            if la is not None and rec.get("entry_ask") is not None:
                d = round(abs(rec["entry_ask"] - la), 4)
                row["ask_delta"] = d
                if d > 0.02:
                    counts["ask_delta_flagged"].append(
                        {"window": w, "delta": d})
            # stake: solve from the lane's own inputs
            inputs = parse_stake_rule(r.get("stake_rule"))
            if inputs and r.get("stake") is not None:
                counts["stake_checked"] += 1
                solve, _p = growth_solve(
                    MANIFEST, inputs["bank"], inputs["tokens"], la,
                    inputs["win_streak"],
                    (r.get("terry_first_call") or {}).get("pct") or 0.0,
                    inputs["q"])
                ok = abs(solve - float(r["stake"])) <= 0.005 and \
                    abs((rec.get("stake") or -1) - float(r["stake"])) \
                    <= 0.005
                row["stake_lane"] = r["stake"]
                row["stake_solve"] = solve
                row["stake_mirror"] = rec.get("stake")
                if ok:
                    counts["stake_match"] += 1
                else:
                    counts["stake_mismatch"].append({
                        "window": w, "lane": r["stake"], "solve": solve,
                        "mirror": rec.get("stake"),
                        "class": "UNEXPLAINED"})
            # dip
            ld = lane_dip(r)
            md = rec.get("dip_add")
            counts["dip_compared"] += 1
            if (ld is None) == (md is None):
                dip_ok = True
                fill_delta = None
                if ld and md:
                    if abs((md.get("boost_mult") or 1.0)
                           - (ld.get("boost_mult") or 1.0)) > 1e-9:
                        dip_ok = False
                    # ticket FORMULA must hold on both sides
                    # (fill + lift, capped); the fill PRICES may
                    # differ — the mirror reads the public book,
                    # the lane fills on the US venue.
                    lift = MANIFEST["dip_ladder"]["ticket"]["lift"]
                    cap = MANIFEST["dip_ladder"]["ticket"]["cap"]
                    if ld.get("ticket") is not None and \
                            abs(ld["ticket"] - min(
                                cap, round(ld["fill_price"] + lift,
                                           2))) > 0.011:
                        dip_ok = False
                    if abs(md["ticket"]["price"] - min(
                            cap, round(md["fill_price"] + lift,
                                       2))) > 0.011:
                        dip_ok = False
                    fill_delta = round(abs(
                        md["fill_price"] - ld["fill_price"]), 4)
                if dip_ok:
                    counts["dip_match"] += 1
                    if fill_delta:
                        row["dip_fill_delta"] = fill_delta
                else:
                    counts["dip_mismatch"].append({
                        "window": w, "lane": ld, "mirror": md,
                        "class": "UNEXPLAINED"})
            else:
                counts["dip_mismatch"].append({
                    "window": w,
                    "lane_fired": ld is not None,
                    "mirror_fired": md is not None,
                    "class": "timing/path delta"})
            # exit30
            counts["exit30_compared"] += 1
            lane_x = r.get("status") == "EXITED_30"
            if lane_x == bool(rec.get("exit30")):
                counts["exit30_match"] += 1
            else:
                counts["exit30_mismatch"].append({
                    "window": w, "lane": lane_x,
                    "mirror": bool(rec.get("exit30")),
                    "class": "timing/path delta"})
            # catches, per tier
            lane_c = {c["tier"]: c for c in r.get("catches") or []}
            for mc in rec.get("catches") or []:
                lc = lane_c.get(mc["tier"])
                if lc is None:
                    continue
                counts["catch_compared"] += 1
                lf = lane_catch_filled(lc)
                mf = mc.get("state") == "filled"
                if lf == mf and (not lf or
                                 bool(lc.get("gated")) ==
                                 bool(mc.get("gated"))):
                    counts["catch_match"] += 1
                else:
                    counts["catch_mismatch"].append({
                        "window": w, "tier": mc["tier"],
                        "lane_filled": lf, "mirror_filled": mf,
                        "lane_gated": bool(lc.get("gated")),
                        "mirror_gated": bool(mc.get("gated")),
                        "lane_fill_elapsed": lc.get("fill_elapsed"),
                        "mirror_fill_elapsed":
                            mc.get("fill_elapsed"),
                        "class": "timing/path delta"})
        rows.append(row)
    return counts, rows


MANIFEST = None


def main(argv=None):
    global MANIFEST
    ap = argparse.ArgumentParser(description="Mirror grading harness")
    ap.add_argument("--records", required=True)
    ap.add_argument("--state", required=True)
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--out")
    args = ap.parse_args(argv)
    with open(args.manifest) as f:
        MANIFEST = json.load(f)
    records = [json.loads(l) for l in open(args.records) if l.strip()]
    with open(args.state) as f:
        st = json.load(f)
    counts, rows = grade(records, st)
    n = counts["windows"]
    played_n = counts["played_match"]
    summary = {
        "windows_compared": n,
        "played_match": "%d/%d" % (played_n, n),
        "side_match": counts["side_match"],
        "stake_checked": counts["stake_checked"],
        "stake_match": counts["stake_match"],
        "stake_mismatches": counts["stake_mismatch"],
        "dip": "%d/%d" % (counts["dip_match"], counts["dip_compared"]),
        "dip_mismatches": counts["dip_mismatch"],
        "exit30": "%d/%d" % (counts["exit30_match"],
                             counts["exit30_compared"]),
        "exit30_mismatches": counts["exit30_mismatch"],
        "catches": "%d/%d" % (counts["catch_match"],
                              counts["catch_compared"]),
        "catch_mismatches": counts["catch_mismatch"],
        "ask_delta_over_0.02": counts["ask_delta_flagged"],
    }
    print(json.dumps(summary, indent=1))
    if args.out:
        with open(args.out, "w") as f:
            json.dump({"summary": summary, "rows": rows}, f, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
