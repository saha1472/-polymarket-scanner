"""READ-ONLY: judge copied wallets against the PRICE THEY PAID, and stop a copy test as soon as the evidence allows.

Two problems with the old bar (win rate >= 58%, ROI >= 10%, 30 bets):
  - a wallet that buys 90-cent favourites wins 90% of the time with no skill at all, so win rate
    and a short hot streak both flatter it;
  - a fixed "wait for N bets" test waits long after the answer is already clear (or clearly absent).

What this file adds (pure functions plus a no-network report; it writes nothing):
  1. fair_z / shrink: a bet bought at price p and held to the end is a coin that lands with
     probability p if the market is fair, so its profit has mean 0 and variance cost^2 (1-p)/p.
     That gives every wallet a z-score AGAINST THE PRICE PAID (cheap longshot wins count for more
     than favourite wins). `shrink` then pulls each wallet's return toward the pool average by
     how noisy it is (DerSimonian-Laird random effects), so a 7-bet streak cannot outrank a
     49-bet record. When the wallets differ less than their noise explains, the spread (tau) is 0
     and every wallet gets the pool average: that is the honest answer, not a bug.
  2. sequential test (SPRT): after each settled bet, add log(P(result | win chance = break-even + delta)
     / P(result | win chance = break-even)). Cross the top line: edge shown. Cross the bottom: no
     edge worth having. In between: keep going. Break-even includes the fee. The test decides at the
     FIRST line crossed, with bets taken in the order they settle. Bets that share a day or event are
     not independent, so the sum is divided by the design effect from scorecard.py: a rough
     allowance, not an exact correction. `simulate` shows how often a decision is reached by N bets
     on independent bets (the wrong-"edge" rate is checked by the tests; Wald's lines are approximate).
  Pass at most one bet per wallet and event to `shrink` (the sizes of one event's price buckets
  are mutually exclusive, not independent).

Only bets OPENED on or after FORWARD_FROM count towards the decision; earlier bets are shown
separately as history (they were looked at before this rule existed).

No network: it reads the ledger file. (Fetching wallet histories is done by the caller.)
Usage:  python wallet_score.py [ledger_weather.json] [--delta 0.05]
"""
import math
import random
import sys
from datetime import datetime, timezone
from statistics import NormalDist

import scorecard
import simcore

ALPHA = 0.05            # chance of a wrong "edge shown"
BETA = 0.20             # chance of missing an edge of size DELTA
DELTA = 0.05            # the smallest edge worth finding: 5 points of win chance (about +7% per $ at 70c)
FORWARD_FROM = datetime(2026, 12, 19, tzinfo=timezone.utc)   # bets opened from here on decide; fixed before any of them existed
CHECKPOINTS = (100, 200, 300, 500, 800, 1250)
P_MIN, P_MAX, P_ALT_MAX = 0.01, 0.99, 0.995
UP = math.log((1 - BETA) / ALPHA)      # cross above: edge shown
DOWN = math.log(BETA / (1 - ALPHA))    # cross below: no edge worth having


def _clip(p):
    return min(max(p, P_MIN), P_MAX)


# ---------- 1. wallets against the price they paid ----------

def null_var(bet):
    """Variance of one bet's profit if the price paid was fair: cost^2 (1-p)/p."""
    p = _clip(bet["price"])
    return bet["cost"] ** 2 * (1 - p) / p


def fair_z(bets):
    """Profit over its fair-price noise, in standard errors. None with no bets."""
    var = sum(null_var(b) for b in bets)
    return None if var <= 0 else sum(b["pnl"] for b in bets) / math.sqrt(var)


def shrink(wallets):
    """wallets: {name: [bets with cost, price, pnl]} -> (rows, pooled mean, tau).
    A row per wallet: n, cost, pnl, roi (per $), se (fair-price noise per $), z, post (shrunk return per $),
    p_pos (chance its true return is above zero). Random effects with DerSimonian-Laird tau^2."""
    rows = []
    for name, bets in wallets.items():
        cost = sum(b["cost"] for b in bets)
        var = sum(null_var(b) for b in bets)
        if cost <= 0 or var <= 0:
            continue
        pnl = sum(b["pnl"] for b in bets)
        rows.append({"name": name, "n": len(bets), "cost": cost, "pnl": pnl, "roi": pnl / cost,
                     "v": var / cost ** 2, "z": pnl / math.sqrt(var)})
    if not rows:
        return [], None, None
    w = [1 / r["v"] for r in rows]
    fixed = sum(wi * r["roi"] for wi, r in zip(w, rows)) / sum(w)
    q = sum(wi * (r["roi"] - fixed) ** 2 for wi, r in zip(w, rows))
    c = sum(w) - sum(wi * wi for wi in w) / sum(w)
    tau2 = max(0.0, (q - (len(rows) - 1)) / c) if len(rows) > 1 and c > 0 else 0.0
    ws = [1 / (r["v"] + tau2) for r in rows]
    pooled = sum(wi * r["roi"] for wi, r in zip(ws, rows)) / sum(ws)
    var_pooled = 1 / sum(ws)
    nd = NormalDist()
    for r in rows:
        b = tau2 / (tau2 + r["v"])
        r["post"] = pooled + b * (r["roi"] - pooled)
        r["post_sd"] = math.sqrt(b * r["v"] + (1 - b) ** 2 * var_pooled)
        r["p_pos"] = nd.cdf(r["post"] / r["post_sd"])
        r["se"] = math.sqrt(r["v"])
    return sorted(rows, key=lambda r: -r["post"]), pooled, math.sqrt(tau2)


# ---------- 2. early-stop (sequential) test ----------

def alt(p0, delta):
    """The win chance the test looks for: break-even plus delta, never a sure thing (so the ratio stays finite)."""
    return min(_clip(p0) + delta, P_ALT_MAX)


def llr(p0, won, delta=DELTA):
    """One bet's log-likelihood ratio: win chance break-even + delta against break-even."""
    p0 = _clip(p0)
    p1 = alt(p0, delta)
    return math.log(p1 / p0) if won else math.log((1 - p1) / (1 - p0))


def decide(total):
    return "edge shown" if total >= UP else "no edge worth having" if total <= DOWN else "keep going"


def sprt(bets, delta=DELTA, deflate=1.0):
    """bets: dicts with p0 (break-even win chance) and won, in the order they SETTLED. Returns the evidence now
    (divided by the design effect `deflate`) and the verdict. A test stops at the first line it crosses, so the
    verdict is that first crossing even if the evidence later drifts back between the lines."""
    d, total, verdict = max(deflate, 1.0), 0.0, "keep going"
    for b in bets:
        total += llr(b["p0"], b["won"], delta) / d
        if verdict == "keep going":
            verdict = decide(total)
    return total, verdict


def simulate(p0s, delta=DELTA, truth_edge=0.0, n_max=1250, sims=2000, seed=1, checkpoints=CHECKPOINTS):
    """Independent bets with break-even chances drawn from p0s and a true edge of truth_edge (the win chance is capped
    like the test's own alternative). Returns {N: (share decided 'edge', share decided 'no edge')} for each checkpoint N;
    every checkpoint is simulated in full."""
    rng = random.Random(seed)
    n_max = max(n_max, *checkpoints)
    first = [(None, None)] * sims            # (bets when decided, which)
    for i in range(sims):
        total = 0.0
        for n in range(1, n_max + 1):
            p0 = _clip(rng.choice(p0s))
            won = rng.random() < min(max(p0 + truth_edge, 0.0), P_ALT_MAX)
            total += llr(p0, won, delta)
            if total >= UP or total <= DOWN:
                first[i] = (n, "edge" if total >= UP else "none")
                break
    return {c: (sum(1 for n, k in first if n is not None and n <= c and k == "edge") / sims,
                sum(1 for n, k in first if n is not None and n <= c and k == "none") / sims)
            for c in checkpoints}


# ---------- 3. the ledger report ----------

def _when(text):
    try:
        dt = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def ledger_bets(ledger):
    """Settled won/lost bets of a ledger as plain dicts, oldest first (split/stopped results are not coin flips and are left out)."""
    out = []
    for b in ledger.get("bets", []):
        if b.get("status") not in ("won", "lost") or not simcore.finite(b.get("pnl")):
            continue
        shares, stake, fee, price = (simcore.num(b.get(k)) for k in ("shares", "stake", "fee", "price"))
        when = _when(b.get("opened"))
        if shares <= 0 or stake <= 0 or not 0 < price < 1 or when is None:
            continue
        settled = _when(b.get("ends")) or when        # a market resolves at its end: that is the order results arrive in
        out.append({"wallet": scorecard._first_trader(b) or "?", "cost": stake, "price": price,
                    "pnl": b["pnl"] + fee,              # before fee: judge the wallet's choice, not the fee
                    "net": b["pnl"], "won": b["status"] == "won", "p0": (stake + fee) / shares,
                    "opened": when, "settled": settled, "day": when.date().isoformat(),
                    "event": b.get("event") or b.get("condition")})
    return sorted(out, key=lambda b: b["settled"])


def design_effect(bets):
    """How much less than independent these bets are worth (clustered by event, day and wallet), at least 1."""
    st = scorecard.cluster_stats([{"pnl": b["net"], "cost": b["cost"], "event": b["event"], "opened": b["day"],
                                   "traders": [b["wallet"]]} for b in bets], scorecard.KEYS)
    return scorecard.design_effect(st["se"], st["se_iid"])


def _line(name, bets, delta):
    if not bets:
        return f"  {name}: no settled bets yet."
    de = design_effect(bets) if len(bets) > 1 else 1.0
    total, verdict = sprt(bets, delta, de)
    wins = sum(b["won"] for b in bets)
    return (f"  {name}: {len(bets)} bets ({wins} won), net ${sum(b['net'] for b in bets):+.2f}; evidence {total:+.2f} "
            f"(edge shown above {UP:+.2f}, no edge below {DOWN:+.2f}; bets divided by design effect {de:.2f}) -> {verdict}")


def report(ledger, delta=DELTA, sims=1000):
    bets = ledger_bets(ledger)
    fwd = [b for b in bets if b["opened"] >= FORWARD_FROM]
    old = [b for b in bets if b["opened"] < FORWARD_FROM]
    lines = [f"Early-stop test: win chance {delta:.0%} above break-even (fees included) against break-even; the line between "
             f"them sits at about half of that, so 'edge shown' means the win chance is probably more than about half of "
             f"{delta:.0%} above break-even. Wrong 'edge' chance <= {ALPHA:.0%}, missed-edge chance <= {BETA:.0%} "
             f"(approximate: bets on one day or event are not independent, which the design effect only roughly allows for).",
             f"  DECIDES (opened from {FORWARD_FROM.date()} on):", _line("forward", fwd, delta),
             "  HISTORY (looked at before the rule; information only):", _line("history", old, delta), ""]
    wallets = {}
    for b in bets:
        wallets.setdefault(b["wallet"], []).append(b)
    rows, pooled, tau = shrink(wallets)
    if rows:
        lines += [f"Wallets against the price they paid, ALL bets, history and forward (information only; before fees). Pool average {pooled:+.1%} per $; real spread between wallets "
                  f"{tau:.1%} per $" + ("  <- zero: the wallets cannot be told apart yet" if tau < 1e-9 else ""),
                  f"  {'wallet':16}{'bets':>5}{'pnl':>8}{'raw/$':>8}{'shrunk/$':>9}{'P(>0)':>7}{'z vs fair':>10}"]
        lines += [f"  {r['name'][:15]:16}{r['n']:5d}{r['pnl']:8.2f}{r['roi']:8.1%}{r['post']:9.1%}{r['p_pos']:7.0%}{r['z']:10.2f}"
                  for r in rows]
        lines.append("")
    p0s = [b["p0"] for b in bets]
    if p0s:
        de = max(design_effect(bets) if len(bets) > 1 else 1.0, 1.0)
        effective = tuple(max(1, round(c / de)) for c in CHECKPOINTS)     # bets that count as independent
        lines.append(f"Chance the test has decided by N settled bets (prices like these; design effect {de:.2f} applied):")
        lines.append(f"  {'':24}" + "".join(f"{c:>8}" for c in CHECKPOINTS))
        for label, edge, pick in ((f"edge of {delta:.0%}: says 'edge'", delta, 0), ("no edge: says 'edge'", 0.0, 0),
                                  ("no edge: says 'no edge'", 0.0, 1)):
            sim = simulate(p0s, delta, edge, n_max=max(effective), sims=sims, checkpoints=effective)
            lines.append(f"  {label:24}" + "".join(f"{sim[e][pick]:8.0%}" for e in effective))
    return "\n".join(lines)


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    delta = DELTA
    if "--delta" in args:
        i = args.index("--delta")
        try:
            delta = float(args[i + 1])
        except (IndexError, ValueError):
            delta = float("nan")
        del args[i:i + 2]
        if not 0 < delta < 0.5:
            print("--delta must be a number above 0 and below 0.5 (the extra win chance to look for, e.g. 0.05)")
            return 2
    path = args[0] if args else "ledger_weather.json"
    ledger = simcore.read_json(path, None)
    if not isinstance(ledger, dict) or not isinstance(ledger.get("bets"), list):
        print(f"{path}: not a readable ledger")
        return 1
    print(report(ledger, delta))
    return 0


if __name__ == "__main__":
    sys.exit(main())
