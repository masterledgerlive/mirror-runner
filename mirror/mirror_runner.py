#!/usr/bin/env python3
"""MIRROR RUNNER (paper-only) — STACK-1.

The HANDS of the cloud/blob trigger mirror: a minimal, replaceable
program that loads a model manifest (the BRAIN, normally fetched from
a Walrus blob and hash-verified), watches for Terry's first call, runs
the pure math, and records a would-fire decision per window.

PAPER ONLY. This runner never places a live order: the order function
is a stub that logs the would-be order and books a paper fill at the
read ask. Promotion to live money is a separate, David-approved step
that is NOT in this file (see MIRROR-DESIGN.md §7).

Modes:
  dry (fixture)   python3 mirror_runner.py --manifest M --fixture F
  replay          python3 mirror_runner.py --manifest M --replay \
                      --state <micro_lane_state.json> \
                      --path-dir <snapshots/path> \
                      --ridge-state <ridge_state.json> --out R.jsonl
  live paper loop python3 mirror_runner.py --manifest M --live-paper \
                      --state mirror_state.json --records R.jsonl \
                      --claims mirror_claims.jsonl \
                      [--duration 330] [--tick 20] [--runner-id ID]

Stdlib only. Live adapters use urllib (gamma/clob public book reads,
Terry history feed) — no API key is read or needed in paper mode.
"""

import argparse
import json
import math
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone

UA = {"User-Agent": "mirror-runner-paper"}
WINDOW_S = 300


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def epoch_of(wiso):
    return int(datetime.strptime(wiso, "%Y-%m-%dT%H:%M:%SZ")
               .replace(tzinfo=timezone.utc).timestamp())


def fetch_json(url, timeout=15):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


# ------------------------------------------------------------------
# Adapters — the ONLY places the outside world touches the runner.
# ------------------------------------------------------------------

class FixtureSignalSource:
    """Signal board stand-in: serves the fixture's sealed call records."""

    def __init__(self, fixture):
        self._calls = {w["window"]: w.get("terry_first_call")
                       for w in fixture["windows"]}

    def first_call(self, window):
        return self._calls.get(window)


class LiveSignalSource:
    """Terry signal via the history feed (the portable transport).

    The VM lane's primary transport is the live socket
    (wss://terrycalls.com/live?patch=1); the history feed
    (https://terrycalls.com/btc-history?days=1&flow=0) is the house
    fallback and the only transport a cloud runner needs — the design
    accepts a first-call record from either (§2). Feed shape (per
    terry_ingest.py): windows[] entries {h:'5m', start:<epoch>,
    call:[ts, side, price_at_call, pct], lock:[...], result:1/0}.
    Fail-silent: any fetch problem returns None (no call seen).
    """

    HIST = "https://terrycalls.com/btc-history?days=1&flow=0"

    def __init__(self):
        self._cache = {}
        self._fetched_at = 0.0

    def _refresh(self, now):
        if now - self._fetched_at < 20:
            return
        self._fetched_at = now
        try:
            data = fetch_json(self.HIST, timeout=20)
        except Exception:
            return
        for w in data.get("windows") or []:
            if w.get("h") != "5m" or not w.get("start"):
                continue
            self._cache[int(w["start"])] = w

    def first_call(self, window, now=None):
        now = now if now is not None else time.time()
        self._refresh(now)
        w = self._cache.get(epoch_of(window))
        if not w or not w.get("call"):
            return None
        ts, side, _px, pct = (list(w["call"]) + [None] * 4)[:4]
        if side not in ("up", "down"):
            return None
        return {"side": side, "pct": float(pct),
                "seconds_in": int(ts) - int(w["start"]),
                "source": "history_fallback"}


class FixtureBook:
    """Venue book stand-in: serves the fixture's asks and price path."""

    def __init__(self, fixture):
        self._w = {w["window"]: w for w in fixture["windows"]}

    def ask_at_decision(self, window):
        return self._w[window]["ask_at_decision"]

    def ask_series(self, window):
        return self._w[window].get("price_path", [])

    def mid_series(self, window):
        return self._w[window].get("price_path", [])

    def ridge_fire(self, window):
        return self._w[window].get("ridge_fire")


class LiveVenue:
    """Polymarket public book reads (gamma + clob), paper only.

    Same read pattern as the house's btc_arena.poly_book: gamma event
    by slug `btc-updown-5m-<epoch>` -> clobTokenIds -> clob /book,
    with the gamma bestBid/bestAsk complement fallback. Settlement
    reads the closed gamma event's outcomePrices (never the activity
    feed). The write path does not exist here: place_order() logs the
    would-be order and returns a paper fill at the read ask.
    """

    GAMMA = "https://gamma-api.polymarket.com"
    CLOB = "https://clob.polymarket.com"

    def __init__(self):
        self._toks = {}

    def _tokens(self, wepoch):
        if wepoch in self._toks:
            return self._toks[wepoch]
        ev = fetch_json("%s/events/slug/btc-updown-5m-%d"
                        % (self.GAMMA, wepoch), timeout=15)
        ms = ev.get("markets") or []
        toks = []
        if ms:
            try:
                toks = json.loads(ms[0].get("clobTokenIds") or "[]")
            except Exception:
                toks = []
        self._toks[wepoch] = (toks, ms[0] if ms else None)
        return self._toks[wepoch]

    def book(self, wepoch):
        """{'up': {'bid','ask'}, 'down': {...}} or None (fail-silent)."""
        try:
            toks, m = self._tokens(wepoch)
        except Exception:
            return None
        if m is None:
            return None
        out = {}
        for i, nm in enumerate(("up", "down")):
            bk = None
            if i < len(toks):
                try:
                    b = fetch_json("%s/book?token_id=%s"
                                   % (self.CLOB, toks[i]), timeout=10)
                    asks = sorted(float(x["price"])
                                  for x in b.get("asks", []))
                    bids = sorted((float(x["price"])
                                   for x in b.get("bids", [])),
                                  reverse=True)
                    if asks and bids:
                        bk = {"bid": bids[0], "ask": asks[0]}
                except Exception:
                    bk = None
            if bk is None:
                bb, ba = m.get("bestBid"), m.get("bestAsk")
                if bb is None or ba is None:
                    return None
                if nm == "up":
                    bk = {"bid": float(bb), "ask": float(ba)}
                else:
                    bk = {"bid": 1.0 - float(ba), "ask": 1.0 - float(bb)}
            out[nm] = bk
        return out

    def settlement_side(self, wepoch):
        """'up'/'down' once the gamma event is closed, else None."""
        try:
            ev = fetch_json("%s/events/slug/btc-updown-5m-%d"
                            % (self.GAMMA, wepoch), timeout=15)
        except Exception:
            return None
        if not ev.get("closed"):
            return None
        ms = ev.get("markets") or []
        if not ms:
            return None
        try:
            prices = [float(x) for x in
                      json.loads(ms[0].get("outcomePrices") or "[]")]
        except Exception:
            return None
        if len(prices) >= 2:
            if prices[0] >= 0.99:
                return "up"
            if prices[1] >= 0.99:
                return "down"
        return None

    def place_order(self, slug, side, price, stake, kind):
        """PAPER stub — logs the would-be order, books a paper fill
        at the read price. NO live order exists in this phase."""
        rec = {"paper_order": True, "kind": kind, "slug": slug,
               "side": side, "limit_price": price, "stake": stake,
               "fill_price": price, "placed_at": iso(time.time())}
        print("[paper-order] %s" % json.dumps(rec), file=sys.stderr)
        return rec


# ------------------------------------------------------------------
# Claim store — the duplicate-fire lock (design §5). One JSONL file;
# a runner writes its claim BEFORE acting on a window. Only the
# claim holder may fire that window; any other runner stands down
# and only observes. Claims expire with the window (+ grace).
# ------------------------------------------------------------------

class ClaimStore:
    def __init__(self, path, runner_id):
        self.path = path
        self.runner_id = runner_id

    def _claims(self):
        out = {}
        try:
            with open(self.path) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    c = json.loads(line)
                    out.setdefault(c["window"], c)
        except FileNotFoundError:
            pass
        return out

    def claim(self, window):
        """True if THIS runner holds the window's claim."""
        existing = self._claims().get(window)
        if existing:
            return existing.get("runner_id") == self.runner_id
        rec = {"type": "CLAIM", "window": window,
               "runner_id": self.runner_id,
               "claimed_at": iso(time.time())}
        with open(self.path, "a") as f:
            f.write(json.dumps(rec) + "\n")
        # Re-read: if a racing runner's claim landed first in file
        # order, the first record wins and we stand down.
        first = self._claims().get(window)
        return first and first.get("runner_id") == self.runner_id


# ------------------------------------------------------------------
# Pure math — every constant is read from the manifest, never
# hard-coded here. Ports of the live model's formulas
# (micro_lane.py); the manifest is the contract.
# ------------------------------------------------------------------

def ladder_tf(manifest, tokens):
    t = manifest["growth_solve"]["tf_table"]
    if tokens < 3:
        return t["tokens_lt_3"]
    return min(t["ceiling"], t["tokens_3"] + t["per_extra_token"] * (tokens - 3))


def ladder_tokens(bank, unit):
    """Completed tokens = whole bank / unit, floored, with the
    lane's half-cent dust tolerance (micro_lane.ladder_tokens)."""
    if unit <= 0 or bank <= 0:
        return 0
    return int((bank + 0.005) // unit)


def growth_solve(manifest, bank, tokens, ask, win_streak, terry_pct, q):
    """stake = TF x bank x ask/(1-ask) x succession x overdue, clamped.

    Returns (stake, parts); parts mirrors the live lane's stake_rule
    string so the grading harness can compare explanations too.
    """
    gs = manifest["growth_solve"]
    tf = ladder_tf(manifest, tokens)
    succession = min(1.25 ** win_streak, 3.0)
    floored = terry_pct < gs["confidence_floor_pct"]
    if floored:
        succession = 1.0
    brake = 1.0
    if win_streak >= math.ceil(2.0 / q):
        brake = gs["overdue_brake"]["second_cut_mult"]
    elif win_streak >= math.ceil(1.0 / q):
        brake = gs["overdue_brake"]["first_cut_mult"]
    raw = tf * bank * (ask / (1.0 - ask)) * succession * brake
    c = gs["clamp"]
    stake = max(c["floor"], min(raw, c["hard_cap"],
                                c["max_frac_of_bank"] * bank, bank))
    parts = {"tf": tf, "bank": bank, "ask": ask,
             "win_streak": win_streak, "succession": succession,
             "confidence_floored": floored, "q": q, "overdue_mult": brake,
             "raw": round(raw, 4), "stake": round(stake, 4)}
    return round(stake, 4), parts


def dip_add_stake(manifest, orig_stake):
    """Add #1 stakes DIP_FRACS[0] of the ORIGINAL stake; no add #2."""
    d = manifest["dip_ladder"]
    if d["max_adds"] < 1:
        return None
    return round(orig_stake * d["add_stake_frac_of_original"][0], 4)


def ticket_price(manifest, fill_price):
    """The add's ONE premade ticket: 100% of shares at fill + lift."""
    t = manifest["dip_ladder"]["ticket"]
    return min(t["cap"], round(fill_price + t["lift"], 2))


def ridge_band_boost(manifest, fire, side, add_elapsed_s):
    """The confidence wire. Returns (mult, call_price, why).

    Never gates: every non-qualifying case returns mult 1.0.
    Mirrors micro_lane._ridge_band_boost exactly.
    """
    b = manifest["ridge_band_boost"]
    if not fire:
        return 1.0, None, "no RIDGE call yet"
    px = fire.get("price")
    if fire.get("side") != side:
        return 1.0, px, "RIDGE called the other side"
    if px is None:
        return 1.0, None, "RIDGE call carries no price"
    el = fire.get("elapsed")
    if el is not None and float(el) > float(add_elapsed_s):
        return 1.0, px, "RIDGE call lands after this add"
    lo, hi = b["band"]
    if lo <= float(px) <= hi:
        return b["mult"], float(px), "in the band"
    return 1.0, float(px), "outside the band"


def exit30_trigger(manifest, entry_price, live_price):
    """True when EXIT-30 sells: entry < 0.70 and entry*1.30 <= live < 0.97."""
    e = manifest["exit30"]
    if not e["enabled"] or entry_price >= e["applies_only_if_entry_below"]:
        return False
    return entry_price * e["mult"] <= live_price < e["ride_above"]


def ridge_fire_from_path(manifest, mid_series):
    """RIDGE's rule computed from the runner's own mid path
    (manifest ridge_rule; the cloud runner has no overlay file, so
    it runs the same rule on its own polls). mid_series is
    [(elapsed, up_mid), ...]. Returns the fire dict or None:
    from 120s in, <=1 crossing of 0.50, leader on >=75% of polls,
    leader distance >= 0.15 -> call the leader at that poll."""
    rule = manifest["ridge_rule"]
    if not mid_series:
        return None
    crossings = 0
    prev = None
    for _e, p in mid_series:
        s = "up" if p >= 0.5 else "down"
        if prev is not None and s != prev:
            crossings += 1
        prev = s
    if crossings > rule["max_crossings"]:
        return None
    for e, p in mid_series:
        if e < rule["min_elapsed_s"]:
            continue
        leader = "up" if p >= 0.5 else "down"
        lead = p if leader == "up" else 1.0 - p
        upto = [q for ee, q in mid_series if ee <= e]
        dom = sum(1 for q in upto
                  if (q >= 0.5) == (leader == "up")) / len(upto)
        # leader distance on the overlay's measure: the leader's
        # price minus the trailer's price == lead - (1 - lead).
        if dom >= rule["min_dominant_frac"] and \
                (lead - (1.0 - lead)) >= rule["min_leader_dist"]:
            return {"side": leader, "elapsed": int(e),
                    "price": round(lead, 4), "source": "self-path"}
    return None


def catch_layers(manifest):
    """The live catch set from the manifest: [(engine, tier), ...]
    from swap_record.live_catch_engines (STACK-1: CATCH-3025 tiers
    0.30/0.25, DEEP-GRAB-10 tier 0.10). Falls back to the
    bottom_catch dials' live tiers if no swap record exists."""
    sr = (manifest.get("swap_record") or {}).get("live_catch_engines")
    out = []
    if sr:
        for eng, blk in sr.items():
            if eng.startswith("CATCH"):
                name = "catch-3025"
            elif eng.startswith("DEEP"):
                name = "deep-grab-10"
            else:
                continue
            for tier in blk.get("tiers", []):
                out.append((name, float(tier)))
        return sorted(out, key=lambda x: -x[1])
    return []


def decide_catches(manifest, mid_series, entry_elapsed):
    """STACK-1 catch decisions from the side mid series.

    Mirrors micro_lane catch semantics: the set is placed just
    after the entry fills (if the entry lands inside the 60s gate,
    no set is placed); a resting limit at a tier fills at the first
    print at-or-below the tier; unfilled orders are cancelled at
    the gate (60s remaining = elapsed 240); a fill first seen
    inside the final 60s is booked but flagged gated; every fill
    carries its sell ticket at the catch sell price (0.50).
    """
    bc = manifest.get("bottom_catch")
    if not bc:
        return []
    dials = {d["name"]: d["current"] for d in bc["dials"]}
    gate_s = int(dials["clock_gate_seconds"])
    gate_el = WINDOW_S - gate_s
    stake = float(dials["stake_flat_usd"])
    sell_px = 0.50
    for d in bc["dials"]:
        if d["name"] == "primary_exit" and d["current"] == "sell_at_0.50":
            sell_px = 0.50
    out = []
    layers = catch_layers(manifest)
    if entry_elapsed > gate_el:
        return [{"engine": e, "tier": t, "placed": False,
                 "note": "entry landed inside the 60s gate — "
                         "no catch set placed"}
                for e, t in layers]
    for engine, tier in layers:
        c = {"engine": engine, "tier": tier, "placed": True,
             "stake": stake, "qty": max(round(stake / tier, 2), 0.01),
             "sell_px": sell_px, "state": "unfilled",
             "fill_elapsed": None, "fill_price": None,
             "gated": False, "order_state": "gate_cancelled"}
        for elapsed, px in mid_series:
            if elapsed < entry_elapsed:
                continue
            if px <= tier:
                c["state"] = "filled"
                c["fill_elapsed"] = int(elapsed)
                c["fill_price"] = tier
                c["gated"] = elapsed > gate_el
                c["order_state"] = "filled"
                break
        out.append(c)
    return out


# ------------------------------------------------------------------
# The per-window decision — the runner loop's core. Pure function of
# (manifest, window inputs); the live loop only feeds it fresher
# inputs on the poll cadence (see MIRROR-DESIGN.md §4).
# ------------------------------------------------------------------

def decide_window(manifest, window, call, book, acct):
    """Compute the STACK-1 decision record for one window (PAPER)."""
    rec = {"window": window, "model": manifest["model"]["name"],
           "stack": (manifest.get("stack") or {}).get("name"),
           "mode": "PAPER", "action": "NO_PLAY", "reasons": []}
    if call is None:
        rec["reasons"].append("no Terry first call")
        return rec

    side = call["side"]
    ask = book.ask_at_decision(window)
    if ask is None:
        rec["reasons"].append("book unreadable at decision")
        return rec
    stake, parts = growth_solve(
        manifest, acct["bank"], acct["tokens"], ask,
        acct["win_streak"], call["pct"], acct["q"])
    rec.update({"action": "PLAY", "side": side,
                "terry_first_call": {"side": side, "pct": call["pct"],
                                     "seconds_in": call["seconds_in"]},
                "entry_ask": ask, "entry_price": ask, "stake": stake,
                "solve": parts})
    rec["run_cum_pl"] = acct["run_cum_pl"]
    rec["guard_target"] = manifest["run_guard"]["target"]

    # Dip watch: the add fires at the first ask print at or below
    # entry - DIP_STEP (the lane reads venue.ask; the paper entry
    # fills at the decision ask, so the trigger basis is that ask).
    # The watch starts AT the entry — prints from before the call
    # (the book sits near 50/50 at window open) are not dips.
    d = manifest["dip_ladder"]
    rec["dip_add"] = None
    rec["exit30"] = False
    fire = book.ridge_fire(window)
    entry_elapsed = int(call["seconds_in"]) + 5
    for elapsed, px in book.ask_series(window):
        if elapsed < entry_elapsed:
            continue
        if rec["dip_add"] is None and px <= ask - d["step"]:
            base = dip_add_stake(manifest, stake)
            mult, call_px, why = ridge_band_boost(
                manifest, fire, side, elapsed)
            rec["dip_add"] = {
                "n": 1, "trigger_price": round(ask - d["step"], 4),
                "fill_price": px, "fill_elapsed": int(elapsed),
                "base_stake": base,
                "boost_mult": mult, "ridge_call_price": call_px,
                "boost_why": why,
                "stake": round(base * mult, 4),
                "ticket": {"kind": "safe",
                           "price": ticket_price(manifest, px),
                           "share_frac": d["ticket"]["share_frac"]}}
        if exit30_trigger(manifest, ask, px):
            rec["exit30"] = True
    if rec["dip_add"] is None:
        rec["reasons"].append("price never dipped to entry - %.2f"
                              % d["step"])

    # Bottom-catch layers (STACK-1): placed at the entry, filled
    # off the side mid series, 60s clock gate.
    rec["catches"] = decide_catches(manifest, book.mid_series(window),
                                    entry_elapsed)
    return rec


# ------------------------------------------------------------------
# Replay mode — rebuild the lane's own windows from its recorded
# state + the pathwatch path files + the RIDGE overlay state, and
# run the mirror's decision over them (grading harness input).
# ------------------------------------------------------------------

def clean_polls(polls):
    """The re-arm/catch studies' F/T/G cleaning, per side series.
    polls: [{elapsed, mid, bid, ask}] -> cleaned list."""
    DROP = {"F": 0, "T": 0, "G": 0}
    out = []
    i = 0
    while i < len(polls):
        j = i
        while j + 1 < len(polls) and \
                (polls[j + 1]["mid"], polls[j + 1]["bid"],
                 polls[j + 1]["ask"]) == \
                (polls[i]["mid"], polls[i]["bid"], polls[i]["ask"]):
            j += 1
        if j == i:
            out.append(polls[i])
        else:
            DROP["F"] += j - i + 1
        i = j + 1
    res = []
    for p in out:
        if res and abs(p["mid"] - res[-1]["mid"]) > 0.25 \
                and abs(p["mid"] - 0.5) < 0.10 \
                and abs(res[-1]["mid"] - 0.5) > 0.35:
            DROP["T"] += 1
            continue
        res.append(p)
    fin = []
    for i, p in enumerate(res):
        if 0 < i < len(res) - 1:
            prev, nxt = res[i - 1], res[i + 1]
            if abs(p["mid"] - prev["mid"]) > 0.25 \
                    and abs(p["mid"] - nxt["mid"]) > 0.25 \
                    and abs(prev["mid"] - nxt["mid"]) < 0.15:
                DROP["G"] += 1
                continue
        fin.append(p)
    return fin, DROP


class ReplayBook:
    """Book rebuilt from a pathwatch path file for one window."""

    def __init__(self, path_dir, window, side, ask_at_decision,
                 ridge_fire_rec):
        self._ask = ask_at_decision
        self._fire = ridge_fire_rec
        self._ask_series = []
        self._mid_series = []
        wepoch = epoch_of(window)
        p = os.path.join(path_dir, "%d.jsonl" % wepoch)
        raw = []
        if os.path.exists(p):
            with open(p) as f:
                for line in f:
                    try:
                        x = json.loads(line)
                    except Exception:
                        continue
                    if x.get("elapsed") is None or x["elapsed"] > 300:
                        continue
                    raw.append({"elapsed": int(x["elapsed"]),
                                "mid": x.get("%s_mid" % side),
                                "bid": x.get("%s_bid" % side),
                                "ask": x.get("%s_ask" % side)})
            raw = [r for r in raw if r["mid"] is not None
                   and r["ask"] is not None]
        cleaned, _drop = clean_polls(raw)
        self._ask_series = [(r["elapsed"], r["ask"]) for r in cleaned]
        self._mid_series = [(r["elapsed"], r["mid"]) for r in cleaned]
        self.dropped = _drop

    def ask_at_decision(self, window):
        return self._ask

    def ask_series(self, window):
        return self._ask_series

    def mid_series(self, window):
        return self._mid_series

    def ridge_fire(self, window):
        return self._fire


def parse_stake_rule(rule):
    """Recover the lane's solve inputs from its stake_rule string:
    'GROWTH priced $X — solve on whole bank $B (N tokens) at ladder
    TF t%, ask A, win streak S, succession xM (...), overdue xO
    (q Q, due >=d, deep >=e), run cum_pl +C'."""
    import re
    m = re.search(r"whole bank \$([\d.]+) \((\d+) tokens\)", rule or "")
    if not m:
        return None
    out = {"bank": float(m.group(1)), "tokens": int(m.group(2))}
    mq = re.search(r"\(q ([\d.]+)", rule or "")
    out["q"] = float(mq.group(1)) if mq else 0.25
    ms = re.search(r"win streak (\d+)", rule or "")
    out["win_streak"] = int(ms.group(1)) if ms else 0
    mc = re.search(r"run cum_pl ([+-]?[\d.]+)", rule or "")
    out["run_cum_pl"] = float(mc.group(1)) if mc else 0.0
    return out


def run_replay(manifest, state_path, path_dir, ridge_state_path, out_path,
               since=None):
    with open(state_path) as f:
        st = json.load(f)
    ridge_windows = {}
    if ridge_state_path and os.path.exists(ridge_state_path):
        with open(ridge_state_path) as f:
            ridge_windows = (json.load(f).get("windows") or {})
    records = []
    for r in st.get("rounds") or []:
        w = r["window"]
        if since and w < since:
            continue
        if r.get("lane") == "EARLY_POCKET":
            continue
        call = r.get("terry_first_call") or \
            (r.get("signals") or {}).get("terry_call")
        call_rec = None
        if call and call.get("side") in ("up", "down"):
            call_rec = {"side": call["side"], "pct": call.get("pct"),
                        "seconds_in": call.get("seconds_in") or 0}
        ask = None
        for k in ("ask_at_decision", "ask_at_first_call"):
            if r.get(k) and r[k].get("price") is not None:
                ask = float(r[k]["price"])
                break
        side = r.get("side") or (call_rec or {}).get("side") or "up"
        fire = ridge_windows.get(w)
        if fire and fire.get("source") != "live-path":
            fire = None
        book = ReplayBook(path_dir, w, side, ask, fire)
        acct = parse_stake_rule(r.get("stake_rule")) or {
            "bank": 0.0, "tokens": 0, "q": 0.25, "win_streak": 0,
            "run_cum_pl": 0.0}
        if call_rec is not None and ask is not None:
            rec = decide_window(manifest, w, call_rec, book, acct)
        else:
            rec = {"window": w, "model": manifest["model"]["name"],
                   "stack": (manifest.get("stack") or {}).get("name"),
                   "mode": "PAPER-REPLAY", "action": "NO_PLAY",
                   "reasons": ["no Terry first call" if not call_rec
                               else "no recorded ask"]}
        rec["mode"] = "PAPER-REPLAY"
        rec["lane_status"] = r.get("status")
        rec["lane_entry_price"] = r.get("entry_price")
        records.append(rec)
    with open(out_path, "w") as f:
        for rec in records:
            f.write(json.dumps(rec) + "\n")
    return records


# ------------------------------------------------------------------
# Live paper loop — the cloud runner's shape. Polls the Terry
# history feed and the public book on a tick, claims each window
# before deciding it, books paper fills, settles from gamma, and
# checkpoints its own paper account to a state file.
# ------------------------------------------------------------------

def load_paper_state(path, manifest):
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return {"bank": 14.747, "unit": 5.8986, "wins": 444, "losses": 132,
            "win_streak": 0, "cum_pl": 0.0, "open": {}, "done": {}}


def save_paper_state(path, st):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, path)


def acct_of(st):
    n = st["wins"] + st["losses"]
    q = st["losses"] / n if st["losses"] else (3.0 / n if n else 0.25)
    return {"bank": st["bank"],
            "tokens": ladder_tokens(st["bank"], st["unit"]),
            "win_streak": st["win_streak"], "q": q,
            "run_cum_pl": st["cum_pl"]}


class LiveBook:
    """Accumulates the loop's own polls for the open window."""

    def __init__(self, side, ask):
        self._side = side
        self._ask = ask
        self.ask_pts = []
        self.mid_pts = []      # OUR side's mid (catches)
        self.up_mid_pts = []   # UP mid (RIDGE rule input)
        self.fire = None

    def ask_at_decision(self, window):
        return self._ask

    def ask_series(self, window):
        return self.ask_pts

    def mid_series(self, window):
        return self.mid_pts

    def ridge_fire(self, window):
        return self.fire


def run_live_loop(manifest, args):
    signals = LiveSignalSource()
    venue = LiveVenue()
    claims = ClaimStore(args.claims, args.runner_id)
    st = load_paper_state(args.state, manifest)
    records_f = open(args.records, "a")
    started = time.time()
    cur_window = None
    book = None
    decided = {}
    print("[mirror] live paper loop up: runner=%s tick=%ss duration=%ss"
          % (args.runner_id, args.tick, args.duration), file=sys.stderr)
    while time.time() - started < args.duration:
        now = time.time()
        wepoch = int(now // WINDOW_S) * WINDOW_S
        window = iso(wepoch)
        elapsed = int(now - wepoch)
        if window != cur_window:
            cur_window = window
            book = None
        # settle finished windows
        for w in list(st["open"].keys()):
            if epoch_of(w) + WINDOW_S + 30 <= now:
                side_won = venue.settlement_side(epoch_of(w))
                if side_won is not None:
                    st["done"][w] = side_won
                    del st["open"][w]
                    save_paper_state(args.state, st)
        # signal + decision for the current window
        if window not in decided and window not in st["done"]:
            call = signals.first_call(window, now)
            if call is not None:
                if not claims.claim(window):
                    decided[window] = "observed (claimed by another)"
                    records_f.write(json.dumps({
                        "window": window, "mode": "PAPER",
                        "action": "OBSERVE_ONLY",
                        "reasons": ["window claimed by another "
                                    "runner"]}) + "\n")
                    records_f.flush()
                else:
                    bk = venue.book(wepoch)
                    ask = bk[call["side"]]["ask"] if bk else None
                    if ask is None:
                        decided[window] = "book unreadable"
                    else:
                        book = LiveBook(call["side"], ask)
                        decided[window] = book
            elif elapsed > 285:
                decided[window] = "no call"
                records_f.write(json.dumps({
                    "window": window, "mode": "PAPER",
                    "action": "NO_PLAY",
                    "reasons": ["no Terry first call"]}) + "\n")
                records_f.flush()
        # accumulate the path for a decided window
        if isinstance(decided.get(window), LiveBook):
            bk = venue.book(wepoch)
            if bk:
                lb = decided[window]
                s = bk[lb._side]
                u = bk["up"]
                lb.ask_pts.append((elapsed, s["ask"]))
                lb.mid_pts.append(
                    (elapsed, round((s["bid"] + s["ask"]) / 2.0, 4)))
                lb.up_mid_pts.append(
                    (elapsed, round((u["bid"] + u["ask"]) / 2.0, 4)))
                if lb.fire is None:
                    lb.fire = ridge_fire_from_path(manifest,
                                                   lb.up_mid_pts)
            if elapsed >= 295:
                lb = decided[window]
                call = signals.first_call(window, now) or {
                    "side": lb._side, "pct": 0.0, "seconds_in": 0}
                rec = decide_window(manifest, window, call, lb,
                                    acct_of(st))
                rec["mode"] = "PAPER"
                if rec.get("action") == "PLAY":
                    venue.place_order(
                        "cpc-btc-updown-5m-" + window, rec["side"],
                        rec["entry_ask"], rec["stake"], "entry")
                records_f.write(json.dumps(rec) + "\n")
                records_f.flush()
                st["open"][window] = {"side": rec.get("side"),
                                      "stake": rec.get("stake")}
                save_paper_state(args.state, st)
                decided[window] = "finalized"
        time.sleep(args.tick)
    records_f.close()
    save_paper_state(args.state, st)
    print("[mirror] loop done", file=sys.stderr)
    return 0


# ------------------------------------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser(
        description="STACK-1 mirror runner (paper only)")
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--fixture", help="dry-mode fixture JSON")
    ap.add_argument("--out", default="mirror_records.jsonl")
    ap.add_argument("--replay", action="store_true")
    ap.add_argument("--state", help="lane state (replay) or paper "
                                    "state file (live loop)")
    ap.add_argument("--path-dir", help="pathwatch snapshots/path dir")
    ap.add_argument("--ridge-state", help="ridge_state.json (replay)")
    ap.add_argument("--since", help="replay: only windows >= this ISO")
    ap.add_argument("--live-paper", action="store_true")
    ap.add_argument("--records", default="mirror_records.jsonl")
    ap.add_argument("--claims", default="mirror_claims.jsonl")
    ap.add_argument("--runner-id", default=os.environ.get(
        "MIRROR_RUNNER_ID", "mirror-local"))
    ap.add_argument("--duration", type=int, default=330)
    ap.add_argument("--tick", type=int, default=20)
    args = ap.parse_args(argv)

    with open(args.manifest) as f:
        manifest = json.load(f)

    if args.live_paper:
        if not args.state:
            ap.error("--live-paper needs --state")
        return run_live_loop(manifest, args)

    if args.replay:
        if not (args.state and args.path_dir):
            ap.error("--replay needs --state and --path-dir")
        records = run_replay(manifest, args.state, args.path_dir,
                             args.ridge_state, args.out,
                             since=args.since)
        print("replayed %d window(s) -> %s" % (len(records), args.out),
              file=sys.stderr)
        return 0

    if not args.fixture:
        ap.error("one of --fixture / --replay / --live-paper is "
                 "required")
    with open(args.fixture) as f:
        fixture = json.load(f)
    signals = FixtureSignalSource(fixture)
    book = FixtureBook(fixture)
    acct = fixture["account"]
    records = []
    for w in fixture["windows"]:
        rec = decide_window(manifest, w["window"],
                            signals.first_call(w["window"]), book, acct)
        records.append(rec)
        print(json.dumps(rec, indent=1))
    with open(args.out, "w") as f:
        for rec in records:
            f.write(json.dumps(rec) + "\n")
    print("wrote %d paper decision record(s) to %s"
          % (len(records), args.out), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
