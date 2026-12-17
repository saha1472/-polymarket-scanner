"""Settlement carry: a separate PAPER log. READ-ONLY on Polymarket (it places no order and needs no key);
it writes only its own two files. The rules and the pass mark are in SETTLE_PAPER.md, written before the
first record.

Each run (about every 15 minutes, a step in scan.yml):
  1. settle the pretend positions whose market has closed (or give them up after 60 days);
  2. while recording: read every open market whose result UMA has proposed, log how many of them have
     anything to buy (once per UTC hour), and open a pretend $10 position on each new event whose
     order book really offers the likely winner at an all-in price of 0.995 or less.

Report: python settle_paper.py --report
"""
import argparse
import json
import os
import random
import re
import sys
import time
from collections import Counter
from datetime import datetime, timezone

import fees
import rewards_estimate as rx
import simcore

STATE_FILE = "settle_paper_state.json"
LOG_FILE = "settle_paper_log.jsonl"
GAMMA = rx.GAMMA_MARKETS
MAX_ASK = 0.995               # all-in price (ask plus the market's own taker fee, per share)
MIN_BID = 0.90                # a side counts as "the likely winner" when it is bid at least this high
MIN_DEPTH = 20.0              # shares on offer at or below MAX_ASK before we call it an opportunity
STAKE = 10.0                  # pretend dollars per event
PORTFOLIO = 200.0
MAX_OPEN = 20                 # PORTFOLIO / STAKE
WINDOW_S = 30 * 86400         # only markets that ended in the last 30 days
RECORD_DAYS = 90
RECORD_FOR_S = RECORD_DAYS * 86400
GIVE_UP_S = 60 * 86400        # unpaid this long after entry: a total loss
NO_SUPPLY_DAYS, NO_SUPPLY_MIN = 14, 30
TARGET_EVENTS, PASS_RETURN, PASS_BOUND, MAX_DRAWDOWN = 1000, 0.12, 0.08, 0.05 * PORTFOLIO
DRAWS = 2000
PAGE, MAX_OFFSET = 100, 2100  # Gamma refuses offsets past about 2,100
CHUNK = 20
DAY_S = 86400
EPS = 1e-9
VALID_PAYOUTS = (0.0, 0.5, 1.0)
SUPPLY_KEYS = ("proposed", "one_sided", "ask_above", "undetermined", "candidate", "out_of_window", "thin",
               "fee_unknown", "full")


# ---------- pure helpers (tested) ----------

def parse_time(text):
    """Seconds since 1970 (UTC) for a Gamma timestamp, or None."""
    if not text or not isinstance(text, str):
        return None
    text = text.strip().replace("Z", "+00:00")
    if re.search(r"[+-]\d\d$", text):
        text += ":00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()


def in_window(market, now):
    """True if the market's end date passed within the last 30 days."""
    end = parse_time(market.get("endDate"))
    return end is not None and now - WINDOW_S < end <= now


def classify(market):
    """(shape, side) of a proposed market from the best prices Gamma shows for its YES token (NO's book
    mirrors it). shape: one_sided (the likely winner has no ask), ask_above (ask over MAX_ASK),
    undetermined (no side is bid at MIN_BID), or candidate (side has an ask at or below MAX_ASK)."""
    bid, ask = rx.num(market.get("bestBid")), rx.num(market.get("bestAsk"))
    sides = {"YES": (ask, bid),
             "NO": (None if bid is None else round(1 - bid, 6), None if ask is None else round(1 - ask, 6))}
    for side, (side_ask, side_bid) in sides.items():
        if side_bid is not None and side_bid >= MIN_BID - EPS:
            if side_ask is None:
                return "one_sided", side
            return ("candidate" if side_ask <= MAX_ASK + EPS else "ask_above"), side
    return "undetermined", None


def entry(book, fee_rate):
    """The pretend purchase of up to STAKE dollars walking the asks at or below MAX_ASK:
    {"shares", "cost", "fee", "price", "depth"}, or None if the book offers fewer than MIN_DEPTH shares there
    or the all-in price (with the taker fee) is above MAX_ASK."""
    asks = [(p, s) for p, s in rx.levels(book, "asks") if p <= MAX_ASK + EPS]
    depth = sum(s for _, s in asks)
    if depth < MIN_DEPTH - EPS:
        return None
    shares = cost = 0.0
    for price, size in asks:
        if cost >= STAKE - EPS:
            break
        take = min(size, (STAKE - cost) / price)
        shares += take
        cost += take * price
    price = cost / shares
    fee = fees.fee_amount(shares, price, fee_rate)
    if (cost + fee) / shares > MAX_ASK + EPS:
        return None
    return {"shares": shares, "cost": cost, "fee": fee, "price": price, "depth": depth}


def payout(market, side):
    """Final payout per share (0, 0.5 or 1) of `side` in a closed market, or None if not (yet) final."""
    if not market.get("closed"):
        return None
    try:
        prices = [float(x) for x in json.loads(market["outcomePrices"])]
    except (KeyError, TypeError, ValueError):
        return None
    if len(prices) != 2 or abs(sum(prices) - 1) > 0.02:
        return None
    value = prices[0 if side == "YES" else 1]
    return next((v for v in VALID_PAYOUTS if abs(value - v) < 0.02), None)


def settle(opp, market, now):
    """The log line for a pretend position whose market has closed with a final payout, else None."""
    pay = payout(market, opp["side"])
    if pay is None:
        return None
    closed = parse_time((market.get("closedTime") or "")) or now
    return {"kind": "settled", "t": closed, "opened": opp["t"], "event": opp["event"], "side": opp["side"],
            "question": opp.get("question"), "payout": pay, "cost": opp["cost"] + opp["fee"],
            "pnl": round(opp["shares"] * pay - opp["cost"] - opp["fee"], 9), "days": (closed - opp["t"]) / DAY_S}


def give_up(opp, now):
    """A position still unpaid after 60 days: a total loss."""
    return {"kind": "unpaid", "t": now, "opened": opp["t"], "event": opp["event"], "side": opp["side"],
            "question": opp.get("question"), "payout": 0.0, "cost": opp["cost"] + opp["fee"],
            "pnl": round(-(opp["cost"] + opp["fee"]), 9), "days": (now - opp["t"]) / DAY_S}


# ---------- the pass mark ----------

def judge(records, start, now):
    """The pass-mark numbers over the settled and given-up positions in `records`."""
    done = sorted((r for r in records if r["kind"] in ("settled", "unpaid")), key=lambda r: r["t"])
    per_event = Counter()
    for r in done:
        per_event[r["event"]] += r["pnl"]
    period_days = min(max((now - start) / DAY_S, 1.0), float(RECORD_DAYS))
    scale = 365.0 / period_days / PORTFOLIO
    total = sum(per_event.values())
    peak = run = worst = 0.0
    for r in done:
        run += r["pnl"]
        peak = max(peak, run)
        worst = max(worst, peak - run)
    out = {"events": len(per_event), "pnl": total, "annual_return": total * scale, "drawdown": worst,
           "wins": sum(1 for v in per_event.values() if v > 0), "losses": sum(1 for v in per_event.values() if v < 0)}
    out["bound"] = None
    if per_event:
        sample = list(per_event.values()) + [-STAKE]      # plus one total loss not yet seen
        rng = random.Random(1)
        draws = sorted(sum(rng.choices(sample, k=len(sample))) * scale for _ in range(DRAWS))
        out["bound"] = draws[int(0.05 * DRAWS)]
    out["passes"] = (out["events"] >= TARGET_EVENTS and out["annual_return"] >= PASS_RETURN - EPS
                     and out["bound"] >= PASS_BOUND - EPS and worst < MAX_DRAWDOWN)
    return out


def report(records, now):
    if not records:
        return "No records yet."
    start = min(r["t"] for r in records)
    elapsed = (now - start) / DAY_S

    def when(t):
        return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M")

    supply = [r for r in records if r["kind"] == "supply"]
    opened = {r["event"] for r in records if r["kind"] == "opportunity"}
    j = judge(records, start, now)
    still_open = len(opened - {r["event"] for r in records if r["kind"] in ("settled", "unpaid")})
    out = [f"Settlement carry paper log. First record {when(start)} UTC; latest {when(now)} UTC (day {elapsed:.1f} of {RECORD_DAYS})."]
    if supply:
        last = supply[-1]
        out.append("Supply, latest hourly line: " + ", ".join(f"{k} {last.get(k, 0)}" for k in SUPPLY_KEYS)
                   + ("; list cut off at the 2,100-market limit" if last.get("truncated") else ""))
        out.append(f"Candidates seen in {len(supply)} hourly lines: {sum(r.get('candidate', 0) for r in supply)} market-hours.")
    out.append(f"Opportunities: {len(opened)} events logged; {j['events']} settled ({j['wins']} won, {j['losses']} lost), "
               f"{still_open} still open.")
    bound = "n/a" if j["bound"] is None else f"{j['bound']:+.1%}"
    out.append(f"Result so far: ${j['pnl']:+.2f}; annualised on $200 {j['annual_return']:+.1%}; "
               f"5th percentile {bound}; largest fall ${j['drawdown']:.2f} (limit ${MAX_DRAWDOWN:.0f}).")
    if j["drawdown"] >= MAX_DRAWDOWN:
        out.append(f"STOPPED: drawdown over ${MAX_DRAWDOWN:.0f} (5% of $200). Fails.")
    elif elapsed >= NO_SUPPLY_DAYS and len(opened) < NO_SUPPLY_MIN:
        out.append(f"NO SUPPLY: after {NO_SUPPLY_DAYS} days only {len(opened)} events had anything to buy at 0.995 or "
                   f"less (need {NO_SUPPLY_MIN}). Nothing to harvest; the log can be switched off.")
    elif elapsed < RECORD_DAYS + 1:
        out.append(f"INTERIM, day {elapsed:.0f} of {RECORD_DAYS} (decides nothing).")
    elif j["events"] < TARGET_EVENTS:
        out.append(f"VERDICT: not proven ({j['events']} settled events, need {TARGET_EVENTS}); the test ends.")
    else:
        out.append(f"VERDICT: {'PASS' if j['passes'] else 'FAIL'}")
    return "\n".join(out)


# ---------- network ----------

def proposed_markets(session):
    """([markets], truncated) for every open market whose result UMA has proposed, or None if not all read."""
    rows, seen = [], set()
    for off in range(0, MAX_OFFSET, PAGE):
        page = rx.http_get(session, GAMMA, {"closed": "false", "uma_resolution_status": "proposed",
                                           "limit": PAGE, "offset": off})
        if not isinstance(page, list):
            return None
        for m in page:
            if isinstance(m, dict) and m.get("conditionId") not in seen:
                seen.add(m.get("conditionId"))
                rows.append(m)
        if len(page) < PAGE:
            return rows, False
    return rows, True


def closed_markets(session, conditions):
    """{condition: market} for those that are closed now, or None if the lookup failed."""
    out = {}
    for i in range(0, len(conditions), CHUNK):
        page = rx.http_get(session, GAMMA, {"condition_ids": conditions[i:i + CHUNK], "closed": "true", "limit": PAGE})
        if not isinstance(page, list):
            return None
        out.update({m["conditionId"]: m for m in page if isinstance(m, dict) and m.get("conditionId")})
    return out


def token_of(market, side):
    try:
        tokens = json.loads(market["clobTokenIds"]) if isinstance(market["clobTokenIds"], str) else market["clobTokenIds"]
        return tokens[0 if side == "YES" else 1]
    except (KeyError, TypeError, ValueError, IndexError):
        return None


def event_of(market):
    events = market.get("events") or []
    return str((events[0] or {}).get("id")) if events and (events[0] or {}).get("id") else market.get("conditionId")


def main(session=None, fetch=simcore.fetch_books, clock=time.time):
    if os.path.exists(STATE_FILE):
        state = simcore.read_json(STATE_FILE, None)
    else:
        state = None if simcore.log_files(LOG_FILE) else {}
    if state is None:
        print(f"Settlement paper log: {STATE_FILE} is missing or unreadable beside an existing log; nothing changed.")
        return 1
    now = clock()
    if session is None:
        import requests
        session = requests.Session()
    state.setdefault("started", now)
    open_, seen = state.setdefault("open", {}), state.setdefault("events", [])
    lines = []

    # 1. settle what has closed; give up on what stays unpaid
    if open_:
        closed = closed_markets(session, sorted(open_))
        if closed is None:
            print("Settlement paper log: could not look up open positions; they wait for the next run.")
        else:
            for cond, opp in list(open_.items()):
                line = settle(opp, closed[cond], now) if cond in closed else None
                if line is None and now - opp["t"] > GIVE_UP_S:
                    line = give_up(opp, now)
                if line:
                    lines.append(dict(line, condition=cond))
                    del open_[cond]

    # 2. supply and new opportunities, while recording
    if now - state["started"] <= RECORD_FOR_S:
        read = proposed_markets(session)
        if read is None:
            print("Settlement paper log: the proposed-market list was not read in full; nothing recorded.")
        else:
            rows, truncated = read
            counts, candidates = Counter(), []
            counts["proposed"] = len(rows)
            for m in rows:
                if not in_window(m, now):
                    counts["out_of_window"] += 1
                    continue
                shape, side = classify(m)
                counts[shape] += 1
                if shape == "candidate":
                    candidates.append((m, side))
            todo = [(m, side) for m, side in candidates if event_of(m) not in seen and m["conditionId"] not in open_]
            books = fetch(token_of(m, side) for m, side in todo) if todo else {}
            for m, side in todo:
                if len(open_) >= MAX_OPEN:
                    counts["full"] += 1
                    continue
                fee = fees.market_fee(m)
                if fee is None:
                    counts["fee_unknown"] += 1
                    continue
                buy = entry(books.get(token_of(m, side)), fee["rate"])
                if buy is None:
                    counts["thin"] += 1
                    continue
                opp = {"t": now, "side": side, "event": event_of(m), "question": m.get("question", "?"),
                       "shares": buy["shares"], "cost": buy["cost"], "fee": buy["fee"], "price": buy["price"],
                       "depth": buy["depth"], "end": m.get("endDate")}
                open_[m["conditionId"]] = opp
                seen.append(opp["event"])
                lines.append(dict(opp, kind="opportunity", condition=m["conditionId"]))
            hour = int(now // 3600)
            if state.get("supply_hour") != hour:
                state["supply_hour"] = hour
                lines.append(dict({k: counts.get(k, 0) for k in SUPPLY_KEYS}, kind="supply", t=now, truncated=truncated))

    simcore.write_json_atomic(STATE_FILE, state, indent=1)
    if lines:
        simcore.append_log(LOG_FILE, lines, now=datetime.fromtimestamp(now, timezone.utc))
    print(f"Settlement paper log: {len(lines)} line(s) logged, {len(open_)} position(s) open.")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Settlement-carry paper log (SETTLE_PAPER.md).")
    ap.add_argument("--report", action="store_true")
    if ap.parse_args().report:
        print(report(simcore.read_log(LOG_FILE), time.time()))
        sys.exit(0)
    sys.exit(main())
