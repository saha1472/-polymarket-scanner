"""Tests for the esports fast-list shadow test (18 Dec 2026): a frozen list of wallets from the wide wallet
scan, copied as shadow records only. No network: every call is faked.

Run:  python -m unittest discover -s tests -v
"""
import contextlib
import inspect
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
_argv = sys.argv
sys.argv = ["signals.py", "ESPORTS"]
import signals                                 # noqa: E402
sys.argv = _argv
import shadow                                  # noqa: E402

BAR, SHRUNK = "0xaaaa111122223333444455556666777788889999", "0xbbbb111122223333444455556666777788889999"
BOTH = "0xcccc111122223333444455556666777788889999"
OUTSIDER = "0xdddd" + "0" * 36
LISTS = {"bar": {BAR, BOTH}, "shrunk": {SHRUNK, BOTH}}


class Patch:
    def __init__(self, mod, **values):
        self.mod, self.values, self.saved = mod, values, {}

    def __enter__(self):
        for k, v in self.values.items():
            self.saved[k] = getattr(self.mod, k)
            setattr(self.mod, k, v)

    def __exit__(self, *exc):
        for k, v in self.saved.items():
            setattr(self.mod, k, v)


class InTempDir(unittest.TestCase):
    def setUp(self):
        self._old = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)

    def tearDown(self):
        os.chdir(self._old)
        self._tmp.cleanup()


def cand(n, wallets, event=None):
    """A signal held by these wallets (what find_candidates would return for a pool containing them)."""
    holders = {w: {"name": w[:6], "size": 90, "entry": 0.55, "win_rate": None, "roi": None, "n": None} for w in wallets}
    return {"asset": f"A{n}", "condition": f"c{n}", "title": "t", "event": event or f"e{n}", "outcome": "Yes",
            "traders": [h["name"] for h in holders.values()], "holders": holders, "avg_entry": 0.55, "price": 0.56, "hours": 5}


def finder(cands, seen=None):
    """find_candidates as the real one behaves for these purposes: only the pool's own wallets are read, so a
    signal keeps just the holders that are in the pool and vanishes when none are."""
    def find(pool, **kw):
        if seen is not None:
            seen.append((dict(pool), kw))
        out = []
        for c in cands:
            held = {w: h for w, h in c["holders"].items() if w in pool}
            if held:
                out.append(dict(c, holders=held, traders=[h["name"] for h in held.values()]))
        return out
    return find


def size(c, **kw):
    assert kw == {}                                  # the bot's own band and position size, nothing looser
    return dict(c, shares=1.8, stake=1.0, fee=0.03)


class Lists(InTempDir):
    def write(self, data):
        with open("fast.json", "w") as fh:
            json.dump(data, fh)

    def test_reads_the_frozen_file_and_lowercases(self):
        self.write({"lists": {"bar": ["0xAB", "0xcd"], "shrunk": ["0xEF"]}})
        self.assertEqual(signals.fast_lists("fast.json"), {"bar": {"0xab", "0xcd"}, "shrunk": {"0xef"}})

    def test_missing_or_broken_file_means_no_lists(self):
        self.assertEqual(signals.fast_lists("nope.json"), {})
        self.write({"lists": "not a dict"})
        self.assertEqual(signals.fast_lists("fast.json"), {})
        self.write(["x"])
        self.assertEqual(signals.fast_lists("fast.json"), {})
        self.write({"lists": {"bar": "0xab", "shrunk": [1, "0xEF"]}})
        self.assertEqual(signals.fast_lists("fast.json"), {"shrunk": {"0xef"}})

    def test_the_real_frozen_files_are_well_formed(self):
        for scan, names in (("esports", {"bar", "shrunk"}), ("sports", {"shrunk"})):
            lists = signals.fast_lists(os.path.join(ROOT, f"{scan}_fast_wallets.json"))
            self.assertEqual(set(lists), names, scan)
            self.assertTrue(all(len(v) > 50 for v in lists.values()), scan)
            self.assertTrue(all(w.startswith("0x") and len(w) == 42 and w == w.lower()
                                for v in lists.values() for w in v), scan)

    def test_every_fast_scan_has_its_own_frozen_file(self):
        self.assertEqual(signals.FAST_SCANS, {"ESPORTS", "SPORTS"})
        self.assertEqual(signals.FAST_FILE, f"{signals.SCAN.lower()}_fast_wallets.json")   # SCAN depends on who imported first
        for scan in signals.FAST_SCANS:
            self.assertTrue(os.path.exists(os.path.join(ROOT, f"{scan.lower()}_fast_wallets.json")), scan)


class Shadow(InTempDir):
    def run_(self, book, cands, lists=None, scan="ESPORTS", seen=None):
        with Patch(signals, SCAN=scan):
            return signals.shadow_fast(book, LISTS if lists is None else lists, find=finder(cands, seen), size=size)

    def test_records_a_list_wallets_copy_under_its_own_strategy(self):
        b, seen = shadow.Book("s.json"), []
        self.assertEqual(self.run_(b, [cand(1, [BAR])], seen=seen), 1)
        r = b.bets[0]
        self.assertEqual((r["strategy"], r["kind"], r["reason"], r["fast"]), ("ESPORTS_FAST_BAR", "skipped", "fast_list", "bar"))
        self.assertEqual((r["price"], r["stake"], r["status"]), (0.56, 1.0, "open"))
        self.assertTrue(all(kw == {} for _, kw in seen))                     # normal band, $50 minimum, hours window

    def test_each_list_is_searched_on_its_own(self):
        seen = []
        self.run_(shadow.Book("s.json"), [], seen=seen)
        self.assertEqual(sorted(set(p) for p, _ in seen), sorted([{BAR, BOTH}, {SHRUNK, BOTH}], key=sorted))
        self.assertTrue(all(v["name"].startswith("0x") for p, _ in seen for v in p.values()))

    def test_a_wallet_on_both_lists_is_recorded_once_for_each(self):
        b = shadow.Book("s.json")
        self.assertEqual(self.run_(b, [cand(1, [BOTH])]), 2)
        self.assertEqual(sorted(r["strategy"] for r in b.bets), ["ESPORTS_FAST_BAR", "ESPORTS_FAST_SHRUNK"])

    def test_only_wallets_on_a_list_count(self):
        b = shadow.Book("s.json")
        self.assertEqual(self.run_(b, [cand(1, [OUTSIDER])]), 0)
        self.assertEqual(self.run_(b, [cand(2, [SHRUNK, OUTSIDER])]), 1)
        self.assertEqual(b.bets[0]["strategy"], "ESPORTS_FAST_SHRUNK")
        self.assertEqual(b.bets[0]["traders"], [SHRUNK[:6]])               # the outsider is not credited

    def test_a_signal_the_real_ledger_or_another_pool_holds_is_still_recorded(self):
        b = shadow.Book("s.json")
        b.add("ESPORTS", "skipped", "deep_pool", asset="A1", condition="c1", title="t", event="e1",
              price=0.5, shares=2, stake=1, fee=0.01)
        self.assertEqual(self.run_(b, [cand(1, [BAR])]), 1)                 # a separate test: nothing is left out

    def test_one_record_per_event_and_list_even_across_runs(self):
        b = shadow.Book("s.json")
        cands = [cand(1, [BAR], event="m"), cand(2, [BAR], event="m"), cand(3, [BAR])]
        self.assertEqual(self.run_(b, cands), 2)
        self.assertEqual(self.run_(b, [cand(4, [BAR], event="m"), cand(5, [BAR])]), 1)
        self.assertEqual(self.run_(b, cands), 0)
        self.assertEqual(len(b.bets), 3)

    def test_per_run_cap_is_per_list(self):
        b = shadow.Book("s.json")
        cands = [cand(i, [BOTH]) for i in range(30)]
        self.assertEqual(self.run_(b, cands), 2 * signals.FAST_MAX_PER_RUN)

    def test_only_in_the_fast_scans_and_named_after_the_scan(self):
        for scan in ("WEATHER", "GENERAL", "TECH"):
            b = shadow.Book("s.json")
            self.assertEqual(self.run_(b, [cand(1, [BAR])], scan=scan), 0)
            self.assertEqual(b.bets, [])
        b = shadow.Book("s.json")
        self.assertEqual(self.run_(b, [cand(1, [BAR])], scan="SPORTS"), 1)
        self.assertEqual(b.bets[0]["strategy"], "SPORTS_FAST_BAR")

    def test_no_lists_or_an_empty_list_means_no_work(self):
        def never(pool, **kw):
            raise AssertionError("must not look")
        with Patch(signals, SCAN="ESPORTS"):
            self.assertEqual(signals.shadow_fast(shadow.Book("s.json"), {}, find=never), 0)
            self.assertEqual(signals.shadow_fast(shadow.Book("s.json"), {"bar": set()}, find=never), 0)

    def test_a_signal_the_sizer_rejects_is_not_recorded(self):
        b = shadow.Book("s.json")
        with Patch(signals, SCAN="ESPORTS"):
            n = signals.shadow_fast(b, LISTS, find=finder([cand(1, [BAR])]), size=lambda c, **kw: None)
        self.assertEqual((n, b.bets), (0, []))

    def test_the_other_shadow_pools_keep_their_own_dedup_keys(self):
        b = shadow.Book("s.json")
        self.run_(b, [cand(1, [BAR])])
        self.assertIsNotNone(b.add("ESPORTS", "skipped", "wide_low_roi", asset="A1", condition="c1", title="t",
                                   price=0.5, shares=2, stake=1, fee=0.01))


class RealFind(InTempDir):
    """The real find_candidates, with only the network calls faked: one list's wallets must never change what
    another list would have copied."""

    def positions_for(self, rows):
        end = (datetime.now(timezone.utc) + timedelta(hours=5)).isoformat()

        def positions(wallet, **kw):
            return [{"asset": asset, "conditionId": cond, "title": "t", "eventSlug": "ev", "outcome": outcome,
                     "curPrice": 0.6, "size": 200, "avgPrice": entry, "endDate": end, "redeemable": False}
                    for w, asset, cond, outcome, entry in rows if w == wallet]
        return positions

    def run_(self, rows, lists, sizer):
        with Patch(signals, SCAN="ESPORTS", positions=self.positions_for(rows), in_scan=lambda slug: True,
                   warm_tags=lambda slugs: None):
            b = shadow.Book("s.json")
            signals.shadow_fast(b, lists, size=sizer)
        return b

    def test_opposite_sides_held_by_wallets_of_different_lists_do_not_cancel_each_other(self):
        rows = [(BAR, "YES", "m1", "Yes", 0.55), (SHRUNK, "NO", "m1", "No", 0.40)]
        b = self.run_(rows, {"bar": {BAR}, "shrunk": {SHRUNK}}, lambda c, **kw: dict(c, shares=1.8, stake=1.0, fee=0.03))
        self.assertEqual(sorted((r["strategy"], r["asset"]) for r in b.bets),
                         [("ESPORTS_FAST_BAR", "YES"), ("ESPORTS_FAST_SHRUNK", "NO")])

    def test_each_list_is_sized_on_its_own_entry_prices(self):
        rows = [(BAR, "YES", "m1", "Yes", 0.45), (SHRUNK, "YES", "m1", "Yes", 0.59)]
        entries = []

        def sizer(c, **kw):
            entries.append(round(c["avg_entry"], 2))
            return dict(c, shares=1.8, stake=1.0, fee=0.03)
        b = self.run_(rows, {"bar": {BAR}, "shrunk": {SHRUNK}}, sizer)
        self.assertEqual(sorted(entries), [0.45, 0.59])                     # not the pooled 0.52 for both
        self.assertEqual(len(b.bets), 2)


class Report(InTempDir):
    def test_report_shows_each_list_as_its_own_strategy_with_a_readable_label(self):
        import shadow_report
        b = shadow.Book("shadow_esports.json")
        for n, (strat, status, pnl) in enumerate([("ESPORTS_FAST_BAR", "won", 0.6), ("ESPORTS_FAST_BAR", "lost", -1.0),
                                                  ("ESPORTS_FAST_SHRUNK", "won", 0.5)]):
            r = b.add(strat, "skipped", "fast_list", asset=f"A{n}", condition=f"c{n}", title="t",
                      price=0.6, shares=1.6, stake=1.0, fee=0.01)
            r.update(status=status, pnl=pnl)
        b.save()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            shadow_report.main()
        out = buf.getvalue()
        self.assertIn("ESPORTS_FAST_BAR: active", out)
        self.assertIn("ESPORTS_FAST_SHRUNK: active", out)
        lines = [ln for ln in out.splitlines() if "fast list: wide wallet scan" in ln]
        self.assertEqual(len(lines), 2)
        self.assertIn("1-1", lines[0])
        self.assertNotIn("skipped: fast_list", out)


class Recording(InTempDir):
    def run_quiet(self, fn):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            return fn(), out.getvalue()

    def test_a_failure_never_stops_the_bot(self):
        def boom(pool, **kw):
            raise RuntimeError("API down")
        b = shadow.Book("s.json")
        with Patch(signals, SCAN="ESPORTS"):
            n, out = self.run_quiet(lambda: signals.record_fast(b, LISTS, find=boom, size=size))
        self.assertEqual(n, 0)
        self.assertIn("WARNING", out)
        self.assertEqual(b.bets, [])

    def test_a_failure_after_some_records_still_counts_what_was_recorded(self):
        b = shadow.Book("s.json")
        real_add, tries = b.add, []

        def flaky_add(*a, **kw):                  # the second record cannot be written
            tries.append(1)
            if len(tries) == 2:
                raise RuntimeError("disk")
            return real_add(*a, **kw)
        b.add = flaky_add
        with Patch(signals, SCAN="ESPORTS"):
            n, out = self.run_quiet(lambda: signals.record_fast(
                b, {"bar": {BAR}}, find=finder([cand(1, [BAR]), cand(2, [BAR])]), size=size))
        self.assertEqual((n, len(b.bets)), (1, 1))                         # the report says what the book holds
        self.assertIn("WARNING", out)

    def test_reads_the_frozen_file_when_no_lists_are_given(self):
        with open("fast.json", "w") as fh:
            json.dump({"lists": {"bar": [BAR]}}, fh)
        b = shadow.Book("s.json")
        with Patch(signals, SCAN="ESPORTS", FAST_FILE="fast.json"):
            n, _ = self.run_quiet(lambda: signals.record_fast(b, find=finder([cand(1, [BAR])]), size=size))
        self.assertEqual(n, 1)

    def test_a_missing_frozen_file_is_said_out_loud(self):
        b = shadow.Book("s.json")
        with Patch(signals, SCAN="ESPORTS", FAST_FILE="nope.json"):
            n, out = self.run_quiet(lambda: signals.record_fast(b))
        self.assertEqual(n, 0)
        self.assertIn("WARNING", out)
        self.assertIn("nope.json", out)

    def test_the_scan_runs_after_the_real_bets_are_placed_and_saved_and_before_the_book_is_saved(self):
        src = inspect.getsource(signals.main)
        order = [src.index(x) for x in ("open_paper_bets(ledger, signals, book", "save_ledger(ledger)",
                                        "record_fast(book)", "book.save()")]
        self.assertEqual(order, sorted(order))
        self.assertIn("if SCAN in FAST_SCANS:", src)


if __name__ == "__main__":
    unittest.main()
