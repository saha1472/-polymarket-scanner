import math
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests

import fees
import flow
import shadow
import simcore
import trader_watch

DATA_API = "https://data-api.polymarket.com"
GAMMA_API = "https://gamma-api.polymarket.com"
BOOK_URL = "https://clob.polymarket.com/book"

# ---------- Which scan is this? ----------
# python signals.py           -> general scan (all categories), ledger.json
# python signals.py SPORTS    -> sports-only scan, ledger_sports.json
# Each category: leaderboard filter, Gamma tag slug used to recognise its
# markets, taker fee rate, and the price band to buy in.
CATEGORIES = {
    "SPORTS":  {"tag": "sports",  "fee": 0.05, "min_price": 0.40, "max_price": 0.90,
                "stop": 0.40},
    "ESPORTS": {"tag": "esports", "fee": 0.05, "min_price": 0.40, "max_price": 0.90,
                "stop": 0.40},
    "TECH":    {"tag": "tech",    "fee": 0.04, "min_price": 0.40, "max_price": 0.90},
    "WEATHER": {"tag": "weather", "fee": 0.05, "min_price": 0.40, "max_price": 0.90},
    # Fee-free test. The leaderboard has NO geopolitics category (asking for it returns nothing),
    # so traders come from the POLITICS board ("board"); the markets copied are the ones tagged
    # geopolitics, and only those whose own fee schedule says they charge no fee ("fee_free_only").
    # "fee" is only the fallback used when a market's schedule cannot be read (then it is skipped).
    "GEOPOLITICS": {"tag": "geopolitics", "board": "POLITICS", "fee": 0.04, "min_price": 0.40,
                    "max_price": 0.90, "fee_free_only": True},
}
# The SIGNALS_SCAN environment variable wins over the command line (handy for
# tools and tests that import this file).
SCAN = (os.environ.get("SIGNALS_SCAN")
        or (sys.argv[1] if len(sys.argv) > 1 else "GENERAL")).upper()
if SCAN != "GENERAL" and SCAN not in CATEGORIES:
    if __name__ == "__main__":
        sys.exit(f"Unknown scan {SCAN}. Use one of: {', '.join(CATEGORIES)}")
    # Imported, not run: argv belongs to whoever imported us (a test runner's
    # "discover", another script's own options), so it says nothing about the scan.
    SCAN = "GENERAL"
CAT = CATEGORIES.get(SCAN)
LEDGER_FILE = "ledger.json" if SCAN == "GENERAL" else f"ledger_{SCAN.lower()}.json"
TRADERS_FILE = f"traders_{SCAN.lower()}.json"   # cached trader scores
TAGS_FILE = "tags.json"                         # event -> tags cache (not committed)

# ---------- Your settings ----------
START_BANKROLL = 50.00
MAX_BET = 1.00             # never stake more than this on one bet
MARKET_ORDER_MIN_USD = 1.00
DEFAULT_MIN_SHARES = 5     # used if a market doesn't report its minimum
MAX_OPEN_BETS = 40
HOURS_MIN = 0.5
HOURS_MAX = 36             # set to None to ignore time to resolution
MIN_PRICE = CAT["min_price"] if CAT else 0.55
MAX_PRICE = CAT["max_price"] if CAT else 0.95
FEE_RATE = CAT["fee"] if CAT else 0.07   # general scan uses the worst case
MIN_RETURN_IF_WIN = 0.03   # need at least 3% profit on the stake if it wins

# ---------- Trader filter ----------
LEADERBOARD_SIZE = 100 if SCAN == "GENERAL" else 50
HISTORY_DAYS = 30          # judge traders on bets resolved in the last 30 days
MIN_HISTORY_DAYS = 7       # a busy trader's list can be cut off by the page cap; covering less than this is no basis to score
MIN_RESOLVED = 30          # need at least this many resolved bets to judge
MIN_WIN_RATE = 0.58
MIN_ROI = 0.10
SCORE_REFRESH_HOURS = 6    # re-score traders this often (slow step)
MIN_PNL_TO_VOLUME = 0.01   # weeds out market makers
MIN_POSITION_USD = 50      # ignore tiny positions
MIN_TRADERS_AGREE = 1
MAX_CHASE = 0.10           # skip if price ran 10c+ past their entry

# ---------- Exit tracking (shadow only: bets still ride to resolution) ----------
EXIT_CUT = 0.50            # a trader "exited" if they cut their size by 50%+
EXIT_MAJORITY = 0.50       # shadow-sell once this share of a bet's traders exited

# ---------- Stop-loss test (shadow only) ----------
# Record the first time the best bid falls this far below the entry price.
STOP_LEVELS = (0.25, 0.40, 0.60)

# ---------- Loss controls ----------
# Real stop-loss: actually sell (on paper) when the bid falls this far below
# entry. On for sports/esports, where the shadow test showed it helps.
REAL_STOP = CAT.get("stop") if CAT else None
MAX_BETS_PER_EVENT = 1     # one bet per match/event (game 1, game 2, handicap... are one bet)
MAX_OPEN_PER_TRADER = 2    # one trader's opinion can't drive more than this
DAILY_LOSS_LIMIT = 3.00    # stop opening bets after losing this much in 24h

# Scans switched off BY HAND (same idea as MANUAL_PAUSE in weather.py). A paused
# scan places no new paper bets but still scores traders, settles what is open
# and records every signal as a shadow bet (reason "manual_pause"), so
# shadow_report.py shows what it would have done. Delete the line to switch the
# scan back on.
MANUAL_PAUSE = {
    "SPORTS": "2026-11-17: paper 31 settled, -$7.18 (-23% per bet), negative under every setting tried",
}

# Named traders scored next to the leaderboard (found in the 10 Nov 2026 sweep,
# see RESEARCH_2026-11-10_strategy_sweep.md). The leaderboard only shows the
# top 50-100 by profit, which misses steady mid-size specialists. Watchlisted
# traders face exactly the same bar as everyone else: no shortcut to real bets.
WATCHLIST = {
    "ESPORTS": {"0x3231d2d67053e5dc3715f6429124741e52866e75": "DotaBotReborn",
                "0x8c0b024c17831a0dde038547b7e791ae6a0d7aa5": "THEHIGHLIFE"},
    "WEATHER": {"0xf8dc8cd0fd55eccb5409ed99ed90a86bc7f0f31f": "dingdingdangdang"},
}

# New trader bar, SHADOW ONLY (it decides nothing yet). Instead of a win-rate
# cutoff: the low end of the ROI range must be above zero, ROI must be at
# least ALT_MIN_ROI, and ROI must be positive in both halves of the 30 days. Every score and copied bet carries
# an "alt" flag so the two bars can be compared later.
ALT_Z = 1.2816             # low end = 10th percentile (one-sided)
ALT_MIN_HALF = 10          # each half needs at least this many bets
ALT_MIN_ROI = 0.05         # 99%-win grinders at +1-2% have a tight range but
                           # nothing left after a follower's fee and worse price

# Cheap-bucket shadow test (weather only): copy qualifying or watchlisted
# traders' buys priced under the normal band, as shadow records only.
CHEAP_SCANS = {"WEATHER"}
CHEAP_MIN_PRICE = 0.15
CHEAP_MAX_PRICE = 0.395    # just under the normal band's 0.40
CHEAP_MIN_USD = 5          # these traders bet $5-30, far under MIN_POSITION_USD
CHEAP_MAX_PER_RUN = 20

# Deep-pool shadow test (sports, esports, weather): traders ranked below the
# normal pool on the category board (LEADERBOARD_SIZE+1 to DEEP_BOARD_SIZE) who
# clear the same bar, copied as shadow records only. Their scores live in their
# own file and are refreshed a few wallets per run, so a scan's run time barely
# moves. See RESEARCH_2026-11-11_leaderboard_depth.md.
DEEP_SCANS = {"SPORTS", "ESPORTS", "WEATHER"}
DEEP_FILE = f"traders_deep_{SCAN.lower()}.json"
DEEP_BOARD_SIZE = 200
DEEP_BOARD_HOURS = 24        # re-read the board this often
DEEP_RESCORE_HOURS = 24      # re-score a wallet this often (ranks 51-200 move slowly)
DEEP_MAX_SCORED_PER_RUN = 40
DEEP_CHUNK = 10              # wallets scored per step, so the time budget is checked often
DEEP_BUDGET_S = 150          # stop scoring for this run after this long
DEEP_MAX_WIN_RATE = 0.90     # above this it is usually a hedger or bot, not a person to copy
DEEP_MAX_PER_RUN = 20

# Per-trader pause, judged on our own copies of each trader (see trader_watch.py).
# False = SHADOW ONLY: flagged traders are marked on bets and reported, and are
# still copied. True = a signal is skipped (and shadow-recorded) when every
# trader behind it is flagged.
TRADER_PAUSE_LIVE = False

# Money-flow tag (shadow only, see flow.py): every sized signal of these scans
# gets a record of how lopsided the recent betting on its market is. It is stored
# with the bet or the shadow record and changes no decision.
FLOW_SCANS = {"ESPORTS"}
FLOW_MAX_PER_RUN = 15

SESSION = requests.Session()


def get(url, params=None, raw=False):
    for attempt in range(3):
        try:
            resp = SESSION.get(url, params=params, timeout=20)
        except requests.RequestException as err:
            print(f"Request failed for {url}: {err}")
            time.sleep(1 + attempt)
            continue
        if resp.status_code == 429 or resp.status_code >= 500:
            time.sleep(2 + attempt * 2)
            continue
        if resp.status_code != 200:
            print(f"{url} returned {resp.status_code}: {resp.text[:200]}")
            return None
        time.sleep(0.15)
        data = simcore.response_json(resp)
        if data is None:                 # 200 but not JSON (cut-off reply, error page)
            print(f"{url} answered 200 with a body that is not JSON; retrying")
            time.sleep(1 + attempt)
            continue
        if not raw and isinstance(data, dict) and "data" in data:
            data = data["data"]
        return data
    return None


# ---------- Data API v2 (v1 was retired on 2026-11-03 and answers 410) ----------
# v2 wraps rows in {"data": [...], "pagination": {"next_cursor": ...}}, pages
# with a cursor (no offset) and uses snake_case. Rows are mapped back to the
# v1 names the rest of this file was written for.

POSITION_FIELDS = {"token_id": "asset", "condition_id": "conditionId",
                   "current_size": "size", "avg_price": "avgPrice",
                   "current_price": "curPrice", "end_date": "endDate",
                   "event_slug": "eventSlug", "current_value": "currentValue",
                   "total_cost_usdc": "initialValue", "realized_pnl": "realizedPnl",
                   "total_size": "totalBought", "last_event_at": "timestamp"}


def v1_position(row):
    out = dict(row)
    for new, old in POSITION_FIELDS.items():
        if new in row:
            out[old] = row[new]
    return out


def v1_leader(row):
    return {"proxyWallet": row.get("user_id"), "userName": row.get("user_name"),
            "pnl": row.get("pnl"), "vol": row.get("volume")}


class PagedRows(list):
    """The rows of a paged list. `capped` is True when paging ended at max_pages
    with more rows still left (so the list is only the first part of it)."""
    capped = False


def data_v2(path, params, max_pages=10, stop=None, complete=False, stop_page=None):
    """All rows of a v2 Data API list, following the cursor. Returns None if
    the API failed (so callers can tell "no data" from "API down").
    `stop(row)` ends paging early once it returns True for a row (the rest of
    that page is dropped). `stop_page(rows)` ends paging after a whole page has
    been kept, once it returns True for that page's rows.
    `complete=True`: a page that fails after the first one also gives None, not
    the rows read so far (for callers that must not mistake half a list for all of it).
    The rows come back as PagedRows, which says whether the page cap cut the list off."""
    rows, cursor, capped = PagedRows(), None, False
    for n in range(1, max_pages + 1):
        q = dict(params, **({"cursor": cursor} if cursor else {}))
        page = get(f"{DATA_API}/v2/{path}", q, raw=True)
        if not isinstance(page, dict) or not isinstance(page.get("data"), list):
            return None if complete or not rows else rows
        for r in page["data"]:
            if stop and stop(r):
                return rows
            rows.append(r)
        cursor = (page.get("pagination") or {}).get("next_cursor")
        if not cursor or (stop_page and stop_page(page["data"])):
            break
        capped = n == max_pages
    rows.capped = capped
    return rows


def positions(wallet, max_pages=6, complete=False, stop_page=None, **params):
    rows = data_v2("positions", dict(params, user=wallet, limit=500), max_pages,
                   complete=complete, stop_page=stop_page)
    if rows is None:
        return None
    out = PagedRows(v1_position(r) for r in rows)
    out.capped = getattr(rows, "capped", False)
    return out


pmap = simcore.pmap            # shared helpers live in simcore.py
num = simcore.num
read_json = simcore.read_json


def hours_until(end):
    if not end:
        return None
    try:
        dt = datetime.fromisoformat(str(end).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (dt - datetime.now(timezone.utc)).total_seconds() / 3600


def write_json(path, data, indent=None):
    simcore.write_json_atomic(path, data, indent)


def sell_fill(book, shares, fee_rate=None):
    return simcore.sell_fill(book, shares, FEE_RATE if fee_rate is None else fee_rate)


def bet_fee_rate(bet):
    """The fee rate this bet was opened under (its own market's), else the scan's constant."""
    rate = num(bet.get("fee_rate"), None) if isinstance(bet, dict) else None
    return FEE_RATE if rate is None or rate < 0 else rate


FEE_CACHE = {}


def market_fee_rate(s):
    """(rate, source) for a candidate: its market's own taker fee from Gamma's feeSchedule
    ("market"), else the scan's constant ("scan"). A failed lookup is not cached."""
    cid = s.get("condition")
    if not cid:
        return FEE_RATE, "scan"
    if cid not in FEE_CACHE:
        rows = get(f"{GAMMA_API}/markets", {"condition_ids": cid})
        if rows is None:
            return FEE_RATE, "scan"
        FEE_CACHE[cid] = fees.market_fee(rows[0]) if isinstance(rows, list) and rows else None
    info = FEE_CACHE[cid]
    return (info["rate"], "market") if info else (FEE_RATE, "scan")


# ---------- Category tags (which markets belong to which category) ----------

TAGS = read_json(TAGS_FILE, {})


def event_tags(slug):
    if not slug:
        return []
    if slug not in TAGS:
        rows = get(f"{GAMMA_API}/events", {"slug": slug})
        if rows is None:
            return []  # don't cache API failures
        TAGS[slug] = [t.get("slug") for t in ((rows[0].get("tags") or [])
                                              if rows else [])]
    return TAGS[slug]


def in_scan(slug):
    return CAT is None or CAT["tag"] in event_tags(slug)


def warm_tags(slugs):
    todo = [s for s in set(slugs) if s and s not in TAGS]
    with ThreadPoolExecutor(6) as pool:
        list(pool.map(event_tags, todo))


# ---------- Step 1: find good traders ----------

def top_traders():
    wallets = {}
    for period in ("MONTH", "ALL"):
        params = {"timePeriod": period, "orderBy": "PNL",
                  "limit": LEADERBOARD_SIZE}
        if CAT:
            params["category"] = CAT.get("board", SCAN)
        rows = data_v2("leaderboard", params, max_pages=1) or []
        for row in map(v1_leader, rows):
            wallet = row.get("proxyWallet")
            if not wallet:
                continue
            pnl, vol = num(row.get("pnl")), num(row.get("vol"))
            if vol > 0 and pnl / vol < MIN_PNL_TO_VOLUME:
                continue
            wallets[wallet] = row.get("userName") or wallet[:10]
    have = {w.lower() for w in wallets}
    for wallet, name in WATCHLIST.get(SCAN, {}).items():
        if wallet.lower() not in have:      # no market-maker filter: picked by hand
            wallets[wallet] = name
    return wallets


def end_ts(value):
    """Unix time of an endDate string ('2026-11-10' or ISO), or None."""
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def covered_from(rows, since):
    """Where in time a newest-first list is known to be complete. A list the page
    cap cut off only reaches back to its last rows; the newest of the last five
    dated rows is used because a few rows sit out of order (some with no
    timestamp at all, which are skipped). A cut-off list with nothing dated
    covers nothing."""
    if not getattr(rows, "capped", False) or not rows:
        return since
    dated = [t for t in (num(r.get("last_event_at")) for r in rows) if t > 0]
    return max(since, max(dated[-5:])) if dated else float("inf")


def trader_history(wallet, with_time=False):
    """Every bet this trader had resolved in the last HISTORY_DAYS, wins AND
    losses, as (event slug, pnl, cost), or (event slug, pnl, cost, time) with
    with_time. Closed positions alone miss most
    losses: a losing bet resolves to $0 and is usually never redeemed, so it
    stays in /positions as 'redeemable'.
    Both lists are read newest first and a bet belongs to the window by its
    last_event_at. A busy trader's list can be cut off by the page cap; then the
    window shrinks to the stretch BOTH lists cover, so wins and losses always
    come from the same period. If that stretch is shorter than MIN_HISTORY_DAYS
    the trader is not judged at all (no bets): a day or two of a very busy
    wallet says little about it."""
    since = (datetime.now(timezone.utc) - timedelta(days=HISTORY_DAYS)).timestamp()
    newest_first = {"sort_by": "TIMESTAMP", "sort_direction": "DESC"}
    def past_window(page):
        # the end of the window: a page whose dated rows are ALL older than it. Single old
        # rows turn up among new ones, and an empty or undated page says nothing, so neither ends the list
        dated = [t for t in (num(r.get("last_event_at")) for r in page) if t > 0]
        return bool(dated) and all(t < since for t in dated)
    closed = data_v2("positions", {"user": wallet, "status": "CLOSED", "limit": 500, **newest_first},
                     max_pages=5, stop_page=past_window, complete=True)
    if closed is None:
        return None                      # also when a later page failed: a half-read history is not scored
    # resolved but never redeemed (most losers end up here)
    unredeemed = positions(wallet, status="REDEEMABLE", complete=True, stop_page=past_window,
                           **newest_first)
    if unredeemed is None:
        return None
    start = max(covered_from(closed, since), covered_from(unredeemed, since))
    if start > since + (HISTORY_DAYS - MIN_HISTORY_DAYS) * 86400:
        return []                        # the lists reach back less than MIN_HISTORY_DAYS: too short a window to judge
    # a shrunken window is judged strictly after its edge: batch redemptions share a second
    inside = (lambda r: num(r.get("last_event_at")) > start) if start > since else (
        lambda r: num(r.get("last_event_at")) >= since)
    out = []
    for r in filter(inside, map(v1_position, closed)):
        cost = num(r.get("totalBought")) * num(r.get("avgPrice"))
        out.append((r.get("eventSlug"), num(r.get("realizedPnl")), cost,
                    num(r.get("timestamp"), None)))
    for p in filter(inside, unredeemed):
        cost = num(p.get("initialValue"))
        out.append((p.get("eventSlug"), num(p.get("currentValue")) - cost, cost,
                    end_ts(p.get("endDate"))))
    return [x if with_time else x[:3] for x in out if x[2] > 0]


def score_traders(traders):
    """Win rate and ROI on recent resolved bets (in this scan's category)."""
    with ThreadPoolExecutor(6) as pool:
        histories = dict(zip(traders, pool.map(
            lambda w: trader_history(w, with_time=True), traders)))
    if CAT:
        warm_tags(x[0] for h in histories.values() if h for x in h)
    scores = {}
    for wallet, hist in histories.items():
        if not hist:
            continue
        bets = [x for x in hist if in_scan(x[0])]
        if len(bets) < 15:
            continue
        wins = sum(1 for x in bets if x[1] > 0)
        cost = sum(x[2] for x in bets)
        scores[wallet] = {"name": traders[wallet], "n": len(bets),
                          "win_rate": wins / len(bets),
                          "roi": sum(x[1] for x in bets) / cost,
                          **alt_bar(bets)}
    return scores


def alt_bar(bets):
    """The new (shadow-only) bar for a list of (slug, pnl, cost[, time]) bets.
    roi_lo: low end of the ROI range (ratio estimate, 10th percentile).
    roi_h1/roi_h2: ROI in the older and newer half of the bets by time."""
    n = len(bets)
    cost = sum(x[2] for x in bets)
    if n < 2 or cost <= 0:
        return {"roi_lo": None, "roi_h1": None, "roi_h2": None, "alt": False}
    roi = sum(x[1] for x in bets) / cost
    spread = sum((x[1] - roi * x[2]) ** 2 for x in bets) * n / (n - 1)
    lo = roi - ALT_Z * math.sqrt(spread) / cost
    timed = sorted((x for x in bets if len(x) > 3 and x[3] is not None), key=lambda x: x[3])
    h1 = h2 = None
    if len(timed) >= 2 * ALT_MIN_HALF:
        half = len(timed) // 2
        parts = [timed[:half], timed[half:]]
        h1, h2 = (sum(x[1] for x in p) / sum(x[2] for x in p) for p in parts)
    ok = (n >= MIN_RESOLVED and lo > 0 and roi >= ALT_MIN_ROI
          and h1 is not None and h1 > 0 and h2 > 0)
    return {"roi_lo": lo, "roi_h1": h1, "roi_h2": h2, "alt": ok}


def trader_scores():
    """Every scored trader (cached for SCORE_REFRESH_HOURS), good or not."""
    cache = read_json(TRADERS_FILE, {})
    age = hours_until(cache.get("scored_at"))
    if age is not None and -age < SCORE_REFRESH_HOURS:
        scores = cache["scores"]
        print(f"Using trader scores from {-age:.1f}h ago.")
    else:
        traders = top_traders()
        print(f"{len(traders)} traders after the leaderboard filter. Scoring...")
        scores = score_traders(traders)
        write_json(TRADERS_FILE, {
            "scored_at": datetime.now(timezone.utc).isoformat(),
            "scores": scores}, indent=1)
    return scores


def passes_bar(s):
    return s["win_rate"] >= MIN_WIN_RATE and s["roi"] >= MIN_ROI and s["n"] >= MIN_RESOLVED


def good_traders(scores=None):
    scores = trader_scores() if scores is None else scores
    good = {w: s for w, s in scores.items() if passes_bar(s)}
    print(f"{len(good)} of {len(scores)} scored traders pass: " + ", ".join(
        f"{s['name']} ({s['win_rate']:.0%}, ROI {s['roi']:+.0%}, n={s['n']})"
        for s in good.values()))
    return good


# ---------- Wide pool: shadow-only test of a looser trader bar ----------

WIDE_MIN_N = 15          # score_traders already drops anyone with fewer
WIDE_MAX_PER_RUN = 20    # keep the shadow file from growing without bound


def wide_band(s):
    """Why a profitable trader misses the strict bar (None: passes it, or isn't
    profitable, or too little history). The first rule they miss names the band."""
    if passes_bar(s) or s["roi"] <= 0 or s["n"] < WIDE_MIN_N:
        return None
    if s["roi"] < MIN_ROI:
        return "wide_low_roi"        # profitable, but under the ROI bar
    if s["n"] < MIN_RESOLVED:
        return "wide_few_bets"       # good numbers, but a short record
    return "wide_low_win"            # ROI and record fine, win rate under the bar


def wide_pool(scores):
    """Profitable traders the strict bar leaves out, each tagged with its band."""
    return {w: dict(s, band=b) for w, s in scores.items() if (b := wide_band(s))}


def shadow_wide(book, wide, strict_candidates, ledger, find=None, size=None):
    """Record what copying the wide pool would have done: shadow bets (kind
    "skipped", reason = the band), never in the ledger. Signals the strict pool
    already has, markets we hold, and events already recorded are left out, so the
    wide record is only what the looser bar adds. Returns the number added."""
    if not wide:
        return 0
    taken_assets = {c["asset"] for c in strict_candidates}
    taken_markets = {c["condition"] for c in strict_candidates}
    taken_markets |= {b["condition"] for b in ledger["bets"]}
    cands = [c for c in (find or find_candidates)(wide)
             if c["asset"] not in taken_assets and c["condition"] not in taken_markets]
    sized = [s for s in pmap(size or size_bet, cands) if s]
    seen_events = {b.get("event") for b in book.bets
                   if b["kind"] == "skipped" and str(b["reason"]).startswith("wide_")
                   and b.get("event")}
    before = book.added
    for s in sized:
        if book.added - before >= WIDE_MAX_PER_RUN:
            break
        if s.get("event") and s["event"] in seen_events:
            continue                      # one bet per match/event, like the real bot
        best = max(s["holders"].values(), key=lambda h: h.get("roi") or 0)
        scores = [{k: h.get(k) for k in ("name", "win_rate", "roi", "n", "band", "alt")}
                  for h in s["holders"].values()]
        rec = book.add(SCAN, "skipped", best.get("band") or "wide_low_roi",
                       asset=s["asset"], condition=s["condition"], title=s["title"],
                       event=s.get("event"), outcome=s["outcome"], price=s["price"],
                       shares=s["shares"], stake=s["stake"], fee=s["fee"],
                       extra={"traders": s["traders"], "wide": scores})
        if rec and s.get("event"):
            seen_events.add(s["event"])
    return book.added - before


def record_wide_pool(book, scores, strict_candidates, ledger, **kw):
    """shadow_wide that can never stop the bot: this is evidence, not money."""
    try:
        return shadow_wide(book, wide_pool(scores), strict_candidates, ledger, **kw)
    except Exception as err:               # noqa: BLE001
        import traceback
        traceback.print_exc()
        print(f"WARNING: wide-pool shadow failed ({err!r}); real bets are unaffected.")
        return 0


def cheap_pool(scores):
    """Traders whose cheap buys are shadow-copied: those passing the strict bar,
    plus this scan's watchlist (whatever their score, if they have one)."""
    watch = {w.lower() for w in WATCHLIST.get(SCAN, {})}
    return {w: s for w, s in scores.items() if passes_bar(s) or w.lower() in watch}


def shadow_cheap(book, scores, strict_candidates, ledger, find=None, size=None):
    """Shadow-copy buys priced under the normal band (CHEAP_MIN_PRICE to
    CHEAP_MAX_PRICE), from positions as small as CHEAP_MIN_USD. Records only
    (reason "cheap_band"), one per event, never in the ledger."""
    if SCAN not in CHEAP_SCANS:
        return 0
    pool = cheap_pool(scores)
    if not pool:
        return 0
    taken_assets = {c["asset"] for c in strict_candidates}
    taken_markets = {c["condition"] for c in strict_candidates}
    taken_markets |= {b["condition"] for b in ledger["bets"]}
    cands = [c for c in (find or find_candidates)(pool, min_price=CHEAP_MIN_PRICE,
                                                  max_price=CHEAP_MAX_PRICE,
                                                  min_usd=CHEAP_MIN_USD)
             if c["asset"] not in taken_assets and c["condition"] not in taken_markets]
    sizer = size or size_bet
    sized = [s for s in pmap(lambda c: sizer(c, min_price=CHEAP_MIN_PRICE,
                                             max_price=CHEAP_MAX_PRICE), cands) if s]
    seen_events = {b.get("event") for b in book.bets
                   if b["kind"] == "skipped" and b["reason"] == "cheap_band" and b.get("event")}
    before = book.added
    for s in sized:
        if book.added - before >= CHEAP_MAX_PER_RUN:
            break
        if s.get("event") and s["event"] in seen_events:
            continue
        scores_ = [{k: h.get(k) for k in ("name", "win_rate", "roi", "n", "alt")}
                   for h in s["holders"].values()]
        rec = book.add(SCAN, "skipped", "cheap_band", asset=s["asset"],
                       condition=s["condition"], title=s["title"], event=s.get("event"),
                       outcome=s["outcome"], price=s["price"], shares=s["shares"],
                       stake=s["stake"], fee=s["fee"],
                       extra={"traders": s["traders"], "cheap": scores_})
        if rec and s.get("event"):
            seen_events.add(s["event"])
    return book.added - before


def record_cheap(book, scores, strict_candidates, ledger, **kw):
    """shadow_cheap that can never stop the bot."""
    try:
        return shadow_cheap(book, scores, strict_candidates, ledger, **kw)
    except Exception as err:               # noqa: BLE001
        import traceback
        traceback.print_exc()
        print(f"WARNING: cheap-bucket shadow failed ({err!r}); real bets are unaffected.")
        return 0


# ---------- Deep pool: shadow-only test of reading the leaderboard deeper ----------

def deep_board():
    """{wallet: name} of traders ranked just below the normal pool on this
    category's month and all-time boards. Wallets already in the normal pool,
    market makers and the hand-picked watchlist are left out."""
    main, deep = set(), {}
    for period in ("MONTH", "ALL"):
        rows = data_v2("leaderboard", {"timePeriod": period, "orderBy": "PNL",
                                       "limit": DEEP_BOARD_SIZE, "category": SCAN},
                       max_pages=1) or []
        for i, row in enumerate(map(v1_leader, rows)):
            wallet = row.get("proxyWallet")
            if not wallet:
                continue
            if i < LEADERBOARD_SIZE:
                main.add(wallet.lower())
                continue
            pnl, vol = num(row.get("pnl")), num(row.get("vol"))
            if vol > 0 and pnl / vol < MIN_PNL_TO_VOLUME:
                continue
            deep.setdefault(wallet, row.get("userName") or wallet[:10])
    main |= {w.lower() for w in WATCHLIST.get(SCAN, {})}
    return {w: n for w, n in deep.items() if w.lower() not in main}


def deep_refresh(cache, now=None, score=None, board=None, clock=time.monotonic):
    """Bring the deep-pool cache up to date: re-read the board once a day, then
    score the wallets never scored or scored longest ago, a few per run.
    cache = {"board_at", "board": {wallet: name}, "checked": {wallet: time},
    "scores": {wallet: score}}. Returns (cache, number of wallets scored now)."""
    now = now or datetime.now(timezone.utc)
    age = hours_until(cache.get("board_at"))
    if not cache.get("board") or age is None or -age >= DEEP_BOARD_HOURS:
        fresh = (board or deep_board)()
        if fresh:                       # a failed read keeps the old board
            cache["board"], cache["board_at"] = fresh, now.isoformat()
    board_now = cache.get("board") or {}
    cache["checked"] = {w: t for w, t in (cache.get("checked") or {}).items() if w in board_now}
    cache["scores"] = {w: s for w, s in (cache.get("scores") or {}).items() if w in board_now}

    def hours_since(w):
        h = hours_until(cache["checked"].get(w))
        return None if h is None else -h

    due = [w for w in board_now
           if hours_since(w) is None or hours_since(w) >= DEEP_RESCORE_HOURS]
    # never scored first, then the oldest
    due.sort(key=lambda w: float("-inf") if hours_since(w) is None else -hours_since(w))
    due = due[:DEEP_MAX_SCORED_PER_RUN]
    done, start = 0, clock()
    for i in range(0, len(due), DEEP_CHUNK):
        if clock() - start > DEEP_BUDGET_S:
            break
        chunk = due[i:i + DEEP_CHUNK]
        try:
            got = (score or score_traders)({w: board_now[w] for w in chunk})
        except Exception as err:               # noqa: BLE001
            # one bad wallet must not hold up the rest: skip these until tomorrow
            print(f"WARNING: could not score {len(chunk)} deep-pool wallets ({err!r}).")
            got = None
        stamp = datetime.now(timezone.utc).isoformat()
        for w in chunk:
            cache["checked"][w] = stamp           # also when too few bets: don't retry all day
            if got is None:
                continue                          # failed: keep any older score
            if w in got:
                cache["scores"][w] = got[w]
            else:
                cache["scores"].pop(w, None)
        done += len(chunk)
    return cache, done


def deep_pool(scores):
    """Deep-board traders who clear the normal bar, whose ROI range stays above
    zero, and who don't win so often that the record is probably a hedger's."""
    return {w: s for w, s in scores.items()
            if passes_bar(s) and (s.get("roi_lo") or 0) > 0
            and s["win_rate"] <= DEEP_MAX_WIN_RATE}


def shadow_deep(book, pool, strict_candidates, ledger, find=None, size=None):
    """Record what copying the deep pool would have done: shadow bets (kind
    "skipped", reason "deep_pool"), one per event, never in the ledger. Signals
    the normal pool already has and markets we hold are left out, so the record
    is only what the deeper board adds. Returns the number added."""
    if SCAN not in DEEP_SCANS or not pool:
        return 0
    taken_assets = {c["asset"] for c in strict_candidates}
    taken_markets = {c["condition"] for c in strict_candidates}
    taken_markets |= {b["condition"] for b in ledger["bets"]}
    cands = [c for c in (find or find_candidates)(pool)
             if c["asset"] not in taken_assets and c["condition"] not in taken_markets]
    sized = [s for s in pmap(size or size_bet, cands) if s]
    seen_events = {b.get("event") for b in book.bets
                   if b["kind"] == "skipped" and b["reason"] == "deep_pool" and b.get("event")}
    before = book.added
    for s in sized:
        if book.added - before >= DEEP_MAX_PER_RUN:
            break
        if s.get("event") and s["event"] in seen_events:
            continue
        held = [{k: h.get(k) for k in ("name", "win_rate", "roi", "n", "alt")}
                for h in s["holders"].values()]
        rec = book.add(SCAN, "skipped", "deep_pool", asset=s["asset"],
                       condition=s["condition"], title=s["title"], event=s.get("event"),
                       outcome=s["outcome"], price=s["price"], shares=s["shares"],
                       stake=s["stake"], fee=s["fee"],
                       extra={"traders": s["traders"], "deep": held})
        if rec and s.get("event"):
            seen_events.add(s["event"])
    return book.added - before


def record_deep_pool(book, strict_candidates, ledger, board=None, score=None,
                     find=None, size=None):
    """Refresh the deep pool and shadow-copy it, in a way that can never stop
    the bot: this is evidence, not money. Returns the number of records added."""
    if SCAN not in DEEP_SCANS:
        return 0
    try:
        cache = read_json(DEEP_FILE, {})
        if not isinstance(cache, dict):
            cache = {}
        cache, scored = deep_refresh(cache, board=board, score=score)
        write_json(DEEP_FILE, cache, indent=1)
        pool = deep_pool(cache["scores"])
        print(f"Deep pool (shadow only): {len(cache.get('board') or {})} board wallets, "
              f"{len(cache['scores'])} scored ({scored} this run), {len(pool)} pass the bar.")
        return shadow_deep(book, pool, strict_candidates, ledger, find=find, size=size)
    except Exception as err:               # noqa: BLE001
        import traceback
        traceback.print_exc()
        print(f"WARNING: deep-pool shadow failed ({err!r}); real bets are unaffected.")
        return 0


# ---------- Fast list: shadow-only forward test of a wallet list from the wide wallet scan ----------

# FROZEN lists of wallets found by scanning every wallet in the trade tape, not a leaderboard
# (<scan>_fast_wallets.json, frozen 18 Dec 2026; rules and pass mark in FAST_LIST.md). They are
# copied as shadow records only, at this bot's own speed, band and sizing, so that only time decides
# whether a list earns. Each list is its own strategy name (e.g. ESPORTS_FAST_BAR / ESPORTS_FAST_SHRUNK),
# so a signal on two lists is recorded for both and nothing shares a dedup key with the other pools.
# The sports scan is paused for real bets; that does not stop shadow records.
FAST_SCANS = {"ESPORTS", "SPORTS"}
FAST_FILE = f"{SCAN.lower()}_fast_wallets.json"
FAST_MAX_PER_RUN = 20      # per list


def fast_lists(path=None):
    """{list name: set of lower-case wallets} from the frozen file; {} when it is missing or unreadable."""
    data = read_json(path or FAST_FILE, {})
    lists = data.get("lists") if isinstance(data, dict) else None
    if not isinstance(lists, dict):
        return {}
    return {name: {w.lower() for w in ws if isinstance(w, str)}
            for name, ws in lists.items() if isinstance(ws, list)}


def shadow_fast(book, lists, find=None, size=None):
    """Shadow-copy the frozen lists. Each list is searched and sized on its own, exactly like the real bot's
    own pool (same band, $50 minimum, hours window, chase limit, fresh order book), so one list's wallets
    can never cancel or reprice another list's signal. Recorded as "skipped" bets (reason "fast_list")
    under one strategy per list, one per event and list. Signals the real ledger or another pool already
    holds are recorded too: this is a separate test. Returns the number added."""
    if SCAN not in FAST_SCANS:
        return 0
    before = book.added
    for name, wallets in sorted(lists.items()):
        if not wallets:
            continue
        strategy = f"{SCAN}_FAST_{name.upper()}"
        pool = {w: {"name": f"{w[:6]}..{w[-4:]}"} for w in wallets}
        sized = [s for s in pmap(size or size_bet, (find or find_candidates)(pool)) if s]
        seen = {b.get("event") for b in book.bets if b["strategy"] == strategy and b.get("event")}
        added = 0
        for s in sized:
            if added >= FAST_MAX_PER_RUN or (s.get("event") and s["event"] in seen):
                continue
            rec = book.add(strategy, "skipped", "fast_list", asset=s["asset"], condition=s["condition"],
                           title=s["title"], event=s.get("event"), outcome=s["outcome"], price=s["price"],
                           shares=s["shares"], stake=s["stake"], fee=s["fee"],
                           extra={"traders": s["traders"], "fast": name})
            if rec:
                added += 1
                if s.get("event"):
                    seen.add(s["event"])
    return book.added - before


def record_fast(book, lists=None, **kw):
    """shadow_fast that can never stop the bot: this is evidence, not money. Returns the number of records
    the book gained, also when it failed part-way."""
    before = book.added
    try:
        if lists is None:
            lists = fast_lists()
            if not any(lists.values()):
                print(f"WARNING: fast list not read from {FAST_FILE} (missing or empty); the test is not running.")
        return shadow_fast(book, lists, **kw)
    except Exception as err:               # noqa: BLE001
        import traceback
        traceback.print_exc()
        print(f"WARNING: fast-list shadow failed ({err!r}); real bets are unaffected.")
        return book.added - before


# ---------- Step 2: find what they agree on ----------

def find_candidates(good, min_price=None, max_price=None, min_usd=None):
    min_price = MIN_PRICE if min_price is None else min_price
    max_price = MAX_PRICE if max_price is None else max_price
    min_usd = MIN_POSITION_USD if min_usd is None else min_usd
    by_asset, assets_by_condition = {}, {}
    wallets = list(good)
    all_rows = pmap(lambda w: positions(w, max_pages=2, status="OPEN") or [], wallets)
    if CAT:
        warm_tags(p.get("eventSlug") for rows in all_rows for p in rows
                  if not p.get("redeemable")
                  and HOURS_MIN <= (hours_until(p.get("endDate")) or -1) <= (HOURS_MAX or 1e9))
    for wallet, rows in zip(wallets, all_rows):
        name = good[wallet]["name"]
        for p in rows:
            if p.get("redeemable"):
                continue
            price = num(p.get("curPrice"))
            if num(p.get("size")) * price < min_usd:
                continue
            hrs = hours_until(p.get("endDate"))
            if HOURS_MAX is not None and (
                    hrs is None or hrs < HOURS_MIN or hrs > HOURS_MAX):
                continue
            if not in_scan(p.get("eventSlug")):
                continue
            asset, cond = p.get("asset"), p.get("conditionId")
            if not asset:
                continue
            s = by_asset.setdefault(asset, {
                "asset": asset, "condition": cond,
                "title": p.get("title", "?"),
                "event": p.get("eventSlug"),
                "outcome": p.get("outcome", "?"),
                "price": price, "hours": hrs,
                "traders": [], "entries": [], "holders": {},
            })
            s["traders"].append(name)
            s["entries"].append(num(p.get("avgPrice")))
            g = good[wallet]
            s["holders"][wallet] = {"name": name, "size": num(p.get("size")),
                                    "entry": num(p.get("avgPrice")),
                                    # the trader's score when we copied them
                                    "win_rate": g.get("win_rate"), "roi": g.get("roi"),
                                    "n": g.get("n"),
                                    **({"band": g["band"]} if "band" in g else {}),
                                    **({"alt": g["alt"]} if "alt" in g else {})}
            assets_by_condition.setdefault(cond, set()).add(asset)

    candidates = []
    for s in by_asset.values():
        if len(assets_by_condition.get(s["condition"], ())) > 1:
            continue  # good traders are on opposite sides
        if len(s["traders"]) < MIN_TRADERS_AGREE:
            continue
        if not min_price <= s["price"] <= max_price:
            continue
        s["avg_entry"] = sum(s["entries"]) / len(s["entries"])
        candidates.append(s)
    return sorted(candidates, key=lambda s: len(s["traders"]), reverse=True)


# ---------- Step 3: size each bet from the live order book ----------

def size_bet(s, min_price=None, max_price=None):
    """Use the real best ask and the market's minimum order size to find
    the cheapest legal bet. Returns the updated signal, or None."""
    min_price = MIN_PRICE if min_price is None else min_price
    max_price = MAX_PRICE if max_price is None else max_price
    book = get(BOOK_URL, {"token_id": s["asset"]})
    if not book:
        return None
    asks = sorted((num(a.get("price")), num(a.get("size")))
                  for a in book.get("asks", []))
    if not asks:
        return None
    ask, ask_size = asks[0]

    s["ask_seen"] = ask                 # for the shadow limit-bid variant
    if not min_price <= ask <= max_price:
        return None
    if ask - s["avg_entry"] > MAX_CHASE:
        s["reject"] = "chase"           # recorded as a shadow "would-have" bet
        return None

    min_shares = num(book.get("min_order_size"),
                     DEFAULT_MIN_SHARES) or DEFAULT_MIN_SHARES
    limit_cost = min_shares * ask
    if limit_cost < MARKET_ORDER_MIN_USD:
        order, shares, stake = "limit", min_shares, limit_cost
    else:
        order = "market"
        shares = MARKET_ORDER_MIN_USD / ask
        stake = MARKET_ORDER_MIN_USD

    if stake > MAX_BET or ask_size < shares:
        return None

    rate, fee_src = market_fee_rate(s)
    if CAT and CAT.get("fee_free_only") and not (fee_src == "market" and rate == 0.0):
        s["reject"] = "fee"             # this scan only copies markets that charge no fee
        return None
    fee = fees.fee_amount(shares, ask, rate)
    profit = shares - stake - fee
    if profit / stake < MIN_RETURN_IF_WIN:
        return None

    s.update(price=ask, order=order, shares=shares, stake=stake, fee=fee, fee_rate=rate, fee_src=fee_src,
             profit_if_win=profit, breakeven=(stake + fee) / shares, book=book)
    return s


# ---------- Money-flow tag (shadow only) ----------

def flow_rows(condition, stop):
    """Recent taker buys on one market (newest first), or None if the API failed."""
    return data_v2("trades", flow.trade_params(condition), max_pages=flow.MAX_PAGES, stop=stop)


def tag_flow(sized, fetch=None):
    """Attach s["flow"] to this run's sized signals. Never raises and never drops
    a signal: this is evidence gathering, the bets must not depend on it."""
    tagged = 0
    for s in sized[:FLOW_MAX_PER_RUN]:
        try:
            rec = flow.tag(s, fetch or flow_rows)
        except Exception as err:                    # noqa: BLE001
            print(f"flow tag failed for {s.get('title')}: {err}")
            rec = None
        if rec:
            s["flow"] = rec
            tagged += 1
    return tagged


# ---------- Step 4: paper trading ledger ----------

def settings_snapshot():
    """The rules in force for this scan, stored with every bet."""
    return {"min_price": MIN_PRICE, "max_price": MAX_PRICE, "fee_rate": FEE_RATE,
            "max_bet": MAX_BET, "max_chase": MAX_CHASE, "hours": [HOURS_MIN, HOURS_MAX],
            "min_return_if_win": MIN_RETURN_IF_WIN, "min_traders_agree": MIN_TRADERS_AGREE,
            "trader_bar": {"win_rate": MIN_WIN_RATE, "roi": MIN_ROI, "n": MIN_RESOLVED,
                           "days": HISTORY_DAYS, "min_days": MIN_HISTORY_DAYS},
            "real_stop": REAL_STOP, "per_event": MAX_BETS_PER_EVENT,
            "per_trader": MAX_OPEN_PER_TRADER, "daily_loss_limit": DAILY_LOSS_LIMIT}


def load_ledger():
    """Missing -> fresh account. Unreadable, NaN/infinite or malformed -> stop."""
    return simcore.load_ledger(LEDGER_FILE, START_BANKROLL)


def save_ledger(ledger):
    write_json(LEDGER_FILE, ledger, indent=2)


def hold_baseline(bet):
    """P&L of simply holding the ORIGINAL position to resolution."""
    return bet["hold_pnl"] if "hold_pnl" in bet else bet["pnl"]


def settle(ledger):
    """Settle on Polymarket's final payout (see simcore). Every bet touched by
    a stop-loss, partial or full, also gets `hold_pnl`: what holding all the
    original shares would have made."""
    msgs = []
    todo = [b for b in ledger["bets"] if b["status"] == "open"
            or (b["status"] == "stopped" and "hold_pnl" not in b)]
    if not todo:
        return msgs
    payouts = simcore.final_payouts(get, todo)
    now = datetime.now(timezone.utc).isoformat()
    for bet in todo:
        pay = payouts.get(bet["asset"])
        if pay is None:
            continue
        if "orig_shares" in bet:
            bet["hold_pnl"] = bet["orig_shares"] * pay - bet["stake"] - bet["fee"]
        if bet["status"] == "stopped":
            msgs.append(f"ℹ️ Stopped bet resolved ({simcore.outcome_label(pay)}): "
                        f"stop {bet['pnl']:+.2f} vs hold {bet['hold_pnl']:+.2f} "
                        f"| {bet['title']}")
            continue
        payout = bet["shares"] * pay                 # remaining shares only
        ledger["cash"] += payout
        bet["closed"] = now
        bet["status"] = simcore.outcome_label(pay)
        # "recovered" = cash already taken out by a partial stop-loss sale
        bet["pnl"] = payout + bet.get("recovered", 0.0) - bet["stake"] - bet["fee"]
        icon = {"won": "✅ WON", "lost": "❌ LOST", "split": "➗ SPLIT 50/50"}[bet["status"]]
        extra = (f" (holding all shares: {bet['hold_pnl']:+.2f})"
                 if "hold_pnl" in bet else "")
        msgs.append(f"{icon} {bet['outcome']} | {bet['title']} | "
                    f"P&L ${bet['pnl']:+.2f}{extra}")
    return msgs


def shadow_skip(book, s, reason):
    """Record a signal the bot didn't bet, with the exact sizing it would have used."""
    if book is None:
        return
    book.add(SCAN, "skipped", reason, asset=s["asset"], condition=s["condition"],
             title=s["title"], event=s.get("event"), outcome=s["outcome"],
             price=s["price"], shares=s["shares"], stake=s["stake"], fee=s["fee"],
             extra={"traders": s["traders"],
                    **({"flow": s["flow"]} if s.get("flow") else {})})


def record_shadow_candidates(book, candidates, fetch=None):
    """Shadow evidence from this run's candidates (never touches the ledger):
      - a limit bid at the traders' own entry price, filled later if the price comes back
      - signals rejected only because the price had run too far past their entry
    Then checks every resting shadow limit against the current asks.
    Returns the number of shadow limits filled."""
    for c in candidates:
        if c.get("ask_seen") is None:
            continue
        ends = ((datetime.now(timezone.utc) + timedelta(hours=c["hours"])).isoformat()
                if c.get("hours") else None)
        limit = math.floor(c["avg_entry"] * 100 + 1e-9) / 100
        info = {"traders": c["traders"], "avg_entry": c["avg_entry"]}
        if MIN_PRICE <= limit <= MAX_PRICE:
            book.add_limit(SCAN, asset=c["asset"], condition=c["condition"], title=c["title"],
                           limit_price=limit, best_ask=c["ask_seen"], fee_rate=market_fee_rate(c)[0],
                           ends=ends, event=c.get("event"), outcome=c["outcome"], extra=info)
        if c.get("reject") == "chase" and MIN_PRICE <= c["ask_seen"] <= MAX_PRICE:
            book.add_taker(SCAN, "chase", asset=c["asset"], condition=c["condition"],
                           title=c["title"], price=c["ask_seen"], fee_rate=market_fee_rate(c)[0],
                           event=c.get("event"), outcome=c["outcome"], extra=info)
    # resting shadow limits: anything selling at or below our bid right now?
    rest = {b["asset"] for b in book.resting()}
    seen = {c["asset"]: c["ask_seen"] for c in candidates
            if c.get("ask_seen") is not None and c["asset"] in rest}
    missing = rest - set(seen)
    if missing:
        books = (fetch or simcore.fetch_books)(missing)
        seen.update({t: simcore.best_ask(bk) for t, bk in books.items()})
    return book.check_limits({t: a for t, a in seen.items() if a is not None})


def trader_keys(item):
    """Who stands behind a bet or a signal, for the per-trader cap: the wallets (lower case), because a
    display name can be shared by two wallets or changed by one. A record that kept no wallets falls
    back to its names, marked so a name can never be mistaken for a wallet."""
    keys = {str(w).lower() for w in (item.get("holders") or {})}
    return keys or {f"name:{t}" for t in item.get("traders") or ()}


def cap_keys(signal):
    """What the cap looks up for a signal: its wallets, plus its names so that a bet recorded
    without wallets (counted by name only) still counts against it. Bets that have wallets are
    only ever counted by wallet, so two wallets sharing a name stay independent."""
    return trader_keys(signal) | {f"name:{t}" for t in signal.get("traders") or ()}


def open_paper_bets(ledger, signals, book=None, refresh=None):
    """Book the signals that pass every cap. `refresh` (the sizer) re-prices each one
    on a fresh order book just before it is booked: signals are sized early in the
    run and the slow shadow steps (up to minutes) come before booking, so the sized
    price can be out of date. A signal whose fresh book no longer fits is not booked
    (and not recorded); the next scan looks at it again."""
    msgs = []
    open_bets = [b for b in ledger["bets"] if b["status"] == "open"]
    held = {b["asset"] for b in open_bets}
    held_markets = {b["condition"] for b in open_bets}
    # never re-enter a market or event we were stopped out of
    stopped = [b for b in ledger["bets"] if b["status"] == "stopped" or b.get("recovered")]
    held_markets |= {b["condition"] for b in stopped}
    stopped_events = {b.get("event") for b in stopped if b.get("event")}
    per_event, per_trader = {}, {}
    for b in open_bets:
        if b.get("event"):
            per_event[b["event"]] = per_event.get(b["event"], 0) + 1
        for t in trader_keys(b):
            per_trader[t] = per_trader.get(t, 0) + 1

    cutoff =(datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    lost_24h = sum(b["pnl"] for b in ledger["bets"]
                   if b["status"] != "open" and b.get("closed", "") >= cutoff)
    paused = lost_24h <= -DAILY_LOSS_LIMIT
    if paused != ledger.get("paused", False):
        ledger["paused"] = paused
        msgs.append(f"⏸️ Paused new bets: ${lost_24h:+.2f} in the last 24h "
                    f"(limit -${DAILY_LOSS_LIMIT:.2f})" if paused else
                    "▶️ Resumed new bets (24h loss back under the limit)")
    if SCAN in MANUAL_PAUSE or paused or shadow.is_paused(ledger):
        why = ("manual_pause" if SCAN in MANUAL_PAUSE else
               "auto_paused" if shadow.is_paused(ledger) else "daily_loss_limit")
        for s in signals:
            if s["asset"] not in held and s["condition"] not in held_markets:
                shadow_skip(book, s, why)
        return msgs

    watched = trader_watch.flagged(ledger)
    for s in signals:
        if s["asset"] in held or s["condition"] in held_markets:
            continue  # never hold both sides (or two bets) of one market
        if TRADER_PAUSE_LIVE and trader_watch.blocked(s, watched):
            shadow_skip(book, s, "trader_paused")
            continue  # every trader behind it has lost us money: shadow only
        if len(held) >= MAX_OPEN_BETS:
            shadow_skip(book, s, "max_open")
            continue
        if s.get("event") in stopped_events:
            shadow_skip(book, s, "stopped_event")
            continue  # stopped out of this event before: no re-entry
        if s.get("event") and per_event.get(s["event"], 0) >= MAX_BETS_PER_EVENT:
            shadow_skip(book, s, "per_event")
            continue  # already have a bet on this match/event
        if max((per_trader.get(t, 0) for t in cap_keys(s)), default=0) >= MAX_OPEN_PER_TRADER:
            shadow_skip(book, s, "per_trader")
            continue  # strict cap: ANY supporting trader already drives enough open bets
        if refresh:
            fresh = refresh(dict(s))     # a copy: a failed re-check must not touch the signal
            if not fresh:
                print(f"Not booked, the fresh order book no longer fits: {s['title']} "
                      f"(sized at {s['price']:.3f})")
                continue
            if fresh["price"] != s["price"]:
                print(f"Re-priced on the fresh book: {s['title']} {s['price']:.3f} -> {fresh['price']:.3f}")
            s = fresh
        if ledger["cash"] < s["stake"] + s["fee"]:
            shadow_skip(book, s, "cash")
            continue  # try cheaper signals further down the list
        ledger["cash"] -= s["stake"] + s["fee"]
        ledger["bets"].append({
            "asset": s["asset"], "condition": s["condition"],
            "title": s["title"], "outcome": s["outcome"],
            "event": s.get("event"),
            "price": s["price"], "shares": s["shares"],
            "stake": s["stake"], "fee": s["fee"], "order": s["order"],
            "fee_rate": s.get("fee_rate", FEE_RATE), "fee_src": s.get("fee_src", "scan"),
            "status": "open", "traders": s["traders"],
            "holders": s["holders"],
            **({"flow": s["flow"]} if s.get("flow") else {}),
            **({"watch": trader_watch.hits(s, watched)} if trader_watch.hits(s, watched) else {}),
            "audit": simcore.audit(SCAN, settings_snapshot(), s.get("book")),
            "opened": datetime.now(timezone.utc).isoformat(),
            "ends": ((datetime.now(timezone.utc) + timedelta(hours=s["hours"])).isoformat()
                     if s["hours"] else None),
        })
        held.add(s["asset"])
        held_markets.add(s["condition"])
        if s.get("event"):
            per_event[s["event"]] = per_event.get(s["event"], 0) + 1
        for t in trader_keys(s):
            per_trader[t] = per_trader.get(t, 0) + 1
        ends =f"ends in {s['hours']:.0f}h | " if s["hours"] else ""
        msgs.append(
            f"📝 Paper bet ${s['stake']:.2f} ({s['shares']:.2f} shares, "
            f"{s['order']} order) on {s['outcome']} @ {s['price']:.2f} | "
            f"{s['title']} | {len(s['traders'])} traders (avg entry "
            f"{s['avg_entry']:.2f}) | {ends}win +${s['profit_if_win']:.2f}, "
            f"needs >{s['breakeven']:.1%} to break even"
        )
    return msgs


def check_exits(ledger):
    """Watch the traders behind each open bet. If enough of them sell (or
    flip sides), record a shadow exit at the current best bid. The real
    paper bet still rides to resolution, so both strategies can be compared."""
    msgs = []
    for bet in ledger["bets"]:
        if bet.get("shadow_exit") and bet["shadow_exit"]["bid"] <= 0:
            del bet["shadow_exit"]  # recorded against an empty book: not real
        if bet["status"] != "open" or not bet.get("holders"):
            continue
        if bet.get("ends") and hours_until(bet["ends"]) is not None \
                and hours_until(bet["ends"]) <= 0:
            continue  # trading is over; traders cashing out isn't a signal
        if bet.get("shadow_exit"):
            continue  # already shadow-sold
        watch = [(w, h) for w, h in bet["holders"].items() if not h.get("exited")]
        found = pmap(lambda wh: positions(wh[0], max_pages=1, condition=bet["condition"]),
                     watch)
        for (wallet, h), rows in zip(watch, found):
            if rows is None:
                continue  # API hiccup: don't count it as an exit
            now_size, flipped = 0.0, False
            for p in rows:
                if p.get("asset") == bet["asset"]:
                    now_size = num(p.get("size"))
                elif num(p.get("size")) * num(p.get("curPrice")) >= MIN_POSITION_USD:
                    flipped = True
            if flipped or now_size <= h["size"] * (1 - EXIT_CUT):
                h["exited"] = datetime.now(timezone.utc).isoformat()
                h["exit_reason"] = "flipped" if flipped else (
                    "sold all" if now_size <= 0 else
                    f"cut {1 - now_size / h['size']:.0%}")
                msgs.append(f"👀 {h['name']} {h['exit_reason']} on "
                            f"{bet['outcome']} | {bet['title']}")

        exited = sum(1 for h in bet["holders"].values() if h.get("exited"))
        if exited / len(bet["holders"]) < EXIT_MAJORITY:
            continue
        # shadow exit = exiting the ORIGINAL position (as if no stop had sold any)
        full = bet.get("orig_shares", bet["shares"])
        book = get(BOOK_URL, {"token_id": bet["asset"]})
        sold, cash, avg = sell_fill(book, full, bet_fee_rate(bet))
        if sold < full - 1e-9 or avg <= 0:
            continue  # the book can't absorb the whole position yet; retry next run
        bid = avg
        bet["shadow_exit"] = {
            "time": datetime.now(timezone.utc).isoformat(),
            "bid": bid,
            "pnl": cash - bet["stake"] - bet["fee"],
        }
        msgs.append(f"🚪 Shadow exit {bet['outcome']} @ {bid:.2f} "
                    f"(entry {bet['price']:.2f}) → would lock "
                    f"${bet['shadow_exit']['pnl']:+.2f} | {bet['title']}")
    return msgs


def check_stops(ledger):
    """Shadow stop-losses: for each open bet, note the first run where the
    best bid sits 25% / 40% / 60% below entry, and what selling there would
    have locked in. The bet itself still rides to resolution."""
    msgs = []
    watch = [b for b in ledger["bets"] if b["status"] == "open"
             and not (b.get("ends") and hours_until(b["ends"]) is not None
                      and hours_until(b["ends"]) <= 0)
             and (REAL_STOP or any(str(lvl) not in b.get("stops", {})
                                   for lvl in STOP_LEVELS))]
    books = pmap(lambda b: get(BOOK_URL, {"token_id": b["asset"]}), watch)
    for bet, book in zip(watch, books):
        stops = bet.setdefault("stops", {})
        todo = [lvl for lvl in STOP_LEVELS if str(lvl) not in stops]
        bids = [num(b.get("price")) for b in (book or {}).get("bids", [])]
        bid = max(bids) if bids else 0.0
        if bid <= 0:
            continue  # empty book: nothing to sell into
        full = bet.get("orig_shares", bet["shares"])
        sold_all, cash_all, avg_all = sell_fill(book, full, bet_fee_rate(bet))
        for lvl in todo:
            if bid > bet["price"] * (1 - lvl):
                continue
            if sold_all < full - 1e-9:
                continue  # shadow stop only counts if the whole position could be sold
            pnl = cash_all - bet["stake"] - bet["fee"]
            stops[str(lvl)] = {"time": datetime.now(timezone.utc).isoformat(),
                               "bid": avg_all, "pnl": pnl}
            msgs.append(f"🛑 Stop -{lvl:.0%} hit: {bet['outcome']} @ {bid:.2f} "
                        f"(entry {bet['price']:.2f}) → would lock ${pnl:+.2f} "
                        f"| {bet['title']}")
        if REAL_STOP and bid <= bet["price"] * (1 - REAL_STOP):
            # sell only what the book can actually take; keep the rest open
            sold, cash, avg = sell_fill(book, bet["shares"], bet_fee_rate(bet))
            if sold <= 1e-9:
                continue
            bet.setdefault("orig_shares", bet["shares"])
            bet.setdefault("stop_audit", []).append(dict(
                simcore.audit(SCAN, settings_snapshot(), book),
                sold=sold, cash=cash, avg_price=avg))
            ledger["cash"] += cash
            bet["recovered"] = bet.get("recovered", 0.0) + cash
            bet["shares"] -= sold
            if bet["shares"] > 1e-9:
                msgs.append(f"✂️ Partly stopped: sold {sold:.2f} of "
                            f"{bet['orig_shares']:.2f} shares @ ~{avg:.2f}, "
                            f"{bet['shares']:.2f} left open | {bet['title']}")
                continue
            bet["shares"] = 0.0
            bet["status"] = "stopped"
            bet["pnl"] = bet["recovered"] - bet["stake"] - bet["fee"]
            bet["closed"] = datetime.now(timezone.utc).isoformat()
            msgs.append(f"✂️ STOPPED OUT {bet['outcome']} @ ~{avg:.2f} (entry "
                        f"{bet['price']:.2f}) | P&L ${bet['pnl']:+.2f} | {bet['title']}")
    return msgs


def notify(lines):
    """True if delivered (or nothing to send / no webhook configured)."""
    return simcore.notify(lines)


def save_tags():
    """Write the tag cache. The scans run side by side and each one loaded the
    file at its start, so merge with what is on disk now: otherwise the last
    scan to finish throws away the lookups the others just made."""
    if len(TAGS) > 30000:
        merged = {}                  # keep the cache from growing forever
        TAGS.clear()
    else:
        on_disk = read_json(TAGS_FILE, {})
        merged = {**(on_disk if isinstance(on_disk, dict) else {}), **TAGS}
    tmp = f"{TAGS_FILE}.{SCAN}.tmp"
    write_json(tmp, merged)
    os.replace(tmp, TAGS_FILE)       # atomic: safe if scans run side by side


def main():
    """One full scan: settle, score traders, find signals, bet on paper, save, notify."""
    print(f"=== {SCAN} scan | ledger {LEDGER_FILE} | price {MIN_PRICE}-{MAX_PRICE} "
          f"| fee rate {FEE_RATE} ===")
    if SCAN in MANUAL_PAUSE:
        print(f"PAUSED BY HAND (shadow only): {MANUAL_PAUSE[SCAN]}")
    ledger = load_ledger()
    exit_msgs = check_exits(ledger)  # before settling, so bogus shadows get cleaned
    exit_msgs += check_stops(ledger)
    msgs = settle(ledger) + exit_msgs

    book = shadow.Book(shadow.shadow_file(SCAN))
    shadow_settled = book.settle(get)
    msg = shadow.switch_update(ledger, book.bets, SCAN)
    if msg:
        msgs.append(msg)
    msgs += trader_watch.update(ledger, book.bets, live=TRADER_PAUSE_LIVE)
    watched = trader_watch.flagged(ledger)
    if watched:
        print(f"Traders flagged on our own results ({'LIVE' if TRADER_PAUSE_LIVE else 'shadow only'}): "
              + ", ".join(sorted(watched)))

    scores = trader_scores()
    good = good_traders(scores)
    candidates = find_candidates(good)
    print(f"{len(candidates)} candidate(s) before order book checks.")
    signals = [s for s in pmap(size_bet, candidates) if s]
    print(f"{len(signals)} signal(s) after sizing and fee checks.")
    if SCAN in FLOW_SCANS:
        n_flow = tag_flow(signals)
        flagged = sum(1 for s in signals if (s.get("flow") or {}).get("flags"))
        print(f"Money flow (shadow only): {n_flow} signal(s) tagged, {flagged} flagged.")

    filled = record_shadow_candidates(book, candidates)
    wide_added = record_wide_pool(book, scores, candidates, ledger)
    print(f"Wide pool (shadow only): {len(wide_pool(scores))} extra trader(s), "
          f"{wide_added} new record(s).")
    if SCAN in CHEAP_SCANS:
        cheap_added = record_cheap(book, scores, candidates, ledger)
        print(f"Cheap buckets (shadow only): {len(cheap_pool(scores))} trader(s), "
              f"{cheap_added} new record(s).")
    if SCAN in DEEP_SCANS:
        deep_added = record_deep_pool(book, candidates, ledger)
        print(f"Deep pool: {deep_added} new record(s).")
    alt =[s["name"] for s in scores.values() if s.get("alt")]
    print(f"New bar (shadow only): {len(alt)} of {len(scores)} pass"
          + (f": {', '.join(alt)}" if alt else "."))

    msgs += open_paper_bets(ledger, signals, book, refresh=size_bet)
    save_ledger(ledger)
    if SCAN in FAST_SCANS:          # last on purpose: slow shadow work must never delay the real paper bets
        print(f"Fast list (shadow only): {record_fast(book)} new record(s).")
    book.save()
    print(f"Shadow: +{book.added} new record(s), {filled} limit fill(s), "
          f"{shadow_settled} settled, {len(book.resting())} limit bid(s) resting")
    save_tags()

    if msgs:
        done = [b for b in ledger["bets"] if b["status"] != "open"]
        wins = sum(1 for b in done if b["status"] == "won")
        stopped = [b for b in done if b["status"] == "stopped"]
        split = sum(1 for b in done if b["status"] == "split")
        open_n = sum(1 for b in ledger["bets"] if b["status"] == "open")
        msgs.append(
            f"💰 Cash ${ledger['cash']:.2f} | open bets {open_n} | "
            f"record {wins}-{len(done) - wins - len(stopped) - split}"
            + (f" (+{len(stopped)} stopped)" if stopped else "")
            + (f" (+{split} split)" if split else "")
            + f" | realized P&L ${sum(b['pnl'] for b in done):+.2f}"
        )
        # every resolved bet a stop touched (fully OR partly): actual vs holding
        judged = [b for b in done if "hold_pnl" in b]
        if judged:
            diff = sum(b["pnl"] - b["hold_pnl"] for b in judged)
            msgs.append(f"✂️ Stop-loss so far: ${diff:+.2f} vs holding "
                        f"({len(judged)} stopped bet(s) resolved)")
        # comparisons below are all against HOLDING THE ORIGINAL POSITION;
        # stopped bets whose market hasn't resolved yet are left out
        done = [dict(b, pnl=hold_baseline(b)) for b in done
                if b["status"] != "stopped" or "hold_pnl" in b]
        follow = sum(b["shadow_exit"]["pnl"] if b.get("shadow_exit")
                     else b["pnl"] for b in done)
        shadowed = sum(1 for b in done if b.get("shadow_exit"))
        if shadowed:
            msgs.append(f"🔁 Following exits instead: ${follow:+.2f} "
                        f"({shadowed} settled bet(s) had a shadow exit)")
        if done:
            parts = []
            for lvl in STOP_LEVELS:
                hit = [b for b in done if str(lvl) in b.get("stops", {})]
                total = sum(b["stops"][str(lvl)]["pnl"] if b in hit else b["pnl"]
                            for b in done)
                parts.append(f"-{lvl:.0%}: ${total:+.2f} ({len(hit)} hit)")
            msgs.append("🛑 With stop-loss " + " | ".join(parts))
        msgs = [f"**[{SCAN}]**"] + msgs
    print("\n".join(msgs))
    if not notify(msgs):
        sys.exit("Discord delivery failed (ledger was saved). Failing the run so it's visible.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
