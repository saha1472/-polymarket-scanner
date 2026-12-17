"""Offline tests for the settlement-carry paper log (settle_paper.py). The rules they pin are in SETTLE_PAPER.md."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import settle_paper as sp  # noqa: E402
import simcore  # noqa: E402

DAY = 86400.0
NOW = 1_800_000_000.0          # a fixed "now" (UTC, January 2027)


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def market(cond="c1", bid=None, ask=None, ended_ago=3600.0, event="e1", fee=0.0, final=None):
    """A Gamma market row. final=("1","0") makes it a closed market with that payout."""
    row = {"conditionId": cond, "question": f"q {cond}", "endDate": iso(NOW - ended_ago),
           "bestBid": bid, "bestAsk": ask, "clobTokenIds": json.dumps([f"{cond}-yes", f"{cond}-no"]),
           "feesEnabled": fee > 0, "feeSchedule": {"rate": fee, "exponent": 1} if fee > 0 else None,
           "events": [{"id": event}], "closed": final is not None, "umaResolutionStatus": "proposed"}
    if final:
        row["outcomePrices"] = json.dumps(list(final))
        row["closedTime"] = datetime.fromtimestamp(NOW + 2 * DAY, timezone.utc).strftime("%Y-%m-%d %H:%M:%S+00")
    return row


def book(asks, bids=()):
    return {"asks": [{"price": str(p), "size": str(s)} for p, s in asks],
            "bids": [{"price": str(p), "size": str(s)} for p, s in bids]}


class Classify(unittest.TestCase):
    def test_a_winner_with_no_ask_is_one_sided(self):
        self.assertEqual(sp.classify(market(bid=None, ask=0.001)), ("one_sided", "NO"))

    def test_an_ask_above_the_limit_is_not_a_candidate(self):
        self.assertEqual(sp.classify(market(bid=0.999, ask=1.0)), ("ask_above", "YES"))
        self.assertEqual(sp.classify(market(bid=0.99, ask=0.996)), ("ask_above", "YES"))

    def test_an_ask_at_or_below_the_limit_on_a_side_bid_at_90_is_a_candidate(self):
        self.assertEqual(sp.classify(market(bid=0.99, ask=0.992)), ("candidate", "YES"))
        self.assertEqual(sp.classify(market(bid=0.008, ask=0.010)), ("candidate", "NO"))   # NO asks 0.992

    def test_no_side_bid_at_90_is_undetermined(self):
        for b, a in ((0.4, 0.6), (None, None), (None, 0.7), (0.89, 0.9)):
            self.assertEqual(sp.classify(market(bid=b, ask=a))[0], "undetermined", (b, a))


class Window(unittest.TestCase):
    def test_only_markets_that_ended_in_the_last_30_days_count(self):
        self.assertTrue(sp.in_window(market(ended_ago=60), NOW))
        self.assertTrue(sp.in_window(market(ended_ago=29 * DAY), NOW))
        self.assertFalse(sp.in_window(market(ended_ago=31 * DAY), NOW))
        self.assertFalse(sp.in_window(market(ended_ago=-60), NOW))                       # not ended yet
        self.assertFalse(sp.in_window(dict(market(), endDate=None), NOW))


class Entry(unittest.TestCase):
    def test_it_buys_up_to_ten_dollars_walking_the_asks(self):
        e = sp.entry(book([(0.99, 6), (0.994, 100)]), 0.0)
        self.assertAlmostEqual(e["cost"], 10.0, places=6)
        self.assertAlmostEqual(e["shares"], 6 + (10 - 5.94) / 0.994, places=6)

    def test_levels_above_the_limit_are_never_bought_or_counted_as_depth(self):
        self.assertIsNone(sp.entry(book([(0.996, 500)]), 0.0))
        self.assertIsNone(sp.entry(book([(0.99, 15), (0.999, 500)]), 0.0))             # only 15 shares at or below 0.995
        e = sp.entry(book([(0.99, 25), (0.999, 500)]), 0.0)
        self.assertAlmostEqual(e["shares"], 10 / 0.99, places=6)
        self.assertAlmostEqual(e["depth"], 25.0)

    def test_fewer_than_20_shares_on_offer_is_too_thin(self):
        self.assertIsNone(sp.entry(book([(0.99, 19.9)]), 0.0))
        self.assertIsNotNone(sp.entry(book([(0.99, 20)]), 0.0))

    def test_the_fee_counts_towards_the_limit(self):
        # 0.99 plus a fee of 0.05 * 0.99 * 0.01 = 0.0005 a share stays under 0.995; at rate 1.0 (0.0099 a share) it does not
        self.assertIsNotNone(sp.entry(book([(0.99, 100)]), 0.05))
        self.assertIsNone(sp.entry(book([(0.99, 100)]), 1.0))

    def test_it_records_the_fee_in_dollars(self):
        e = sp.entry(book([(0.99, 100)]), 0.05)
        self.assertAlmostEqual(e["fee"], e["shares"] * 0.05 * 0.99 * 0.01, places=9)


class Settle(unittest.TestCase):
    OPP = {"t": NOW, "side": "YES", "event": "e1", "shares": 10.1, "cost": 10.0, "fee": 0.0, "question": "q"}

    def test_a_winning_side_pays_one_per_share(self):
        line = sp.settle(self.OPP, market(final=("1", "0")), NOW + 3 * DAY)
        self.assertAlmostEqual(line["pnl"], 10.1 - 10.0, places=9)
        self.assertEqual(line["kind"], "settled")
        self.assertAlmostEqual(line["days"], 2.0, places=3)           # closedTime is two days after entry

    def test_the_other_side_winning_loses_everything_and_the_fee(self):
        line = sp.settle(dict(self.OPP, fee=0.05), market(final=("0", "1")), NOW + 3 * DAY)
        self.assertAlmostEqual(line["pnl"], -10.05, places=9)

    def test_the_no_side_reads_the_second_price(self):
        line = sp.settle(dict(self.OPP, side="NO"), market(final=("0", "1")), NOW + 3 * DAY)
        self.assertAlmostEqual(line["pnl"], 0.1, places=9)

    def test_a_split_result_pays_half(self):
        line = sp.settle(self.OPP, market(final=("0.5", "0.5")), NOW + 3 * DAY)
        self.assertAlmostEqual(line["pnl"], 10.1 * 0.5 - 10.0, places=9)

    def test_a_market_that_is_not_closed_or_not_final_is_not_settled(self):
        self.assertIsNone(sp.settle(self.OPP, market(), NOW + DAY))
        self.assertIsNone(sp.settle(self.OPP, market(final=("0.62", "0.38")), NOW + DAY))

    def test_after_60_days_it_is_counted_as_a_total_loss(self):
        line = sp.give_up(dict(self.OPP, fee=0.05), NOW + 61 * DAY)
        self.assertEqual(line["kind"], "unpaid")
        self.assertAlmostEqual(line["pnl"], -10.05, places=9)


def settled(day, pnl, event=None, t0=NOW, cost=10.0):
    return {"kind": "settled", "t": t0 + day * DAY, "event": event or f"e{day}-{pnl}", "pnl": pnl, "cost": cost, "days": 1.0}


def opportunity(day, event, t0=NOW):
    return {"kind": "opportunity", "t": t0 + day * DAY, "event": event, "cost": 10.0}


class Judge(unittest.TestCase):
    def test_a_steady_profit_over_1000_events_passes(self):
        lines = [settled(i % 90, 0.05, event=f"e{i}") for i in range(1000)]
        j = sp.judge(lines, NOW, NOW + 90 * DAY)
        self.assertEqual(j["events"], 1000)
        self.assertAlmostEqual(j["annual_return"], 50.0 / 200 * 365 / 90, places=6)
        self.assertGreater(j["bound"], 0.08)
        self.assertTrue(j["passes"])

    def test_one_event_counts_once_however_many_markets_it_has(self):
        lines = [settled(1, 0.05, event="same") for _ in range(10)]
        self.assertEqual(sp.judge(lines, NOW, NOW + 90 * DAY)["events"], 1)

    def test_a_return_under_12_percent_fails(self):
        lines = [settled(i % 90, 0.005, event=f"e{i}") for i in range(1000)]
        self.assertFalse(sp.judge(lines, NOW, NOW + 90 * DAY)["passes"])

    def test_a_drawdown_over_five_percent_of_200_fails(self):
        lines = [settled(i % 80, 0.1, event=f"e{i}") for i in range(1000)]
        lines += [settled(85, -10.5, event="blowup")]
        j = sp.judge(lines, NOW, NOW + 90 * DAY)
        self.assertGreater(j["drawdown"], 10.0)
        self.assertFalse(j["passes"])

    def test_with_nothing_settled_there_is_no_bound_and_no_pass(self):
        j = sp.judge([opportunity(1, "a")], NOW, NOW + 5 * DAY)
        self.assertEqual((j["events"], j["bound"], j["passes"]), (0, None, False))
        self.assertNotIn("-1825", sp.report([opportunity(1, "a")], NOW + 5 * DAY))

    def test_the_bound_includes_one_loss_not_yet_seen(self):
        few = [settled(i % 90, 0.05, event=f"e{i}") for i in range(1000)]
        with_phantom = sp.judge(few, NOW, NOW + 90 * DAY)
        self.assertLess(with_phantom["bound"], with_phantom["annual_return"])


class Report(unittest.TestCase):
    def test_an_empty_log_says_so(self):
        self.assertIn("No records", sp.report([], NOW))

    def test_after_14_days_with_fewer_than_30_opportunities_it_says_no_supply(self):
        recs = [{"kind": "supply", "t": NOW, "proposed": 900, "one_sided": 800, "ask_above": 90, "undetermined": 10,
                 "candidate": 0, "out_of_window": 0, "truncated": False}]
        recs += [opportunity(2, "a"), opportunity(5, "b")]
        text = sp.report(recs, NOW + 15 * DAY)
        self.assertIn("NO SUPPLY", text)

    def test_before_day_14_it_is_interim(self):
        recs = [opportunity(1, "a")]
        text = sp.report(recs, NOW + 5 * DAY)
        self.assertIn("INTERIM", text)
        self.assertNotIn("NO SUPPLY", text)

    def test_with_plenty_of_supply_and_90_days_it_gives_a_verdict(self):
        recs = [opportunity(i % 90, f"e{i}") for i in range(1000)] + [settled(i % 90, 0.05, event=f"e{i}") for i in range(1000)]
        self.assertIn("PASS", sp.report(recs, NOW + 91 * DAY))

    def test_too_few_settled_events_after_90_days_is_not_proven(self):
        recs = [opportunity(i, f"e{i}") for i in range(60)] + [settled(i, 0.05, event=f"e{i}") for i in range(60)]
        self.assertIn("not proven", sp.report(recs, NOW + 91 * DAY))

    def test_a_drawdown_stop_is_reported_early(self):
        recs = [opportunity(i, f"e{i}") for i in range(40)] + [settled(3, -10.0, event="x1"), settled(4, -1.0, event="x2")]
        self.assertIn("STOPPED: drawdown", sp.report(recs, NOW + 20 * DAY))


class Reply:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status

    def json(self):
        return self.body


class FakeSession:
    """Answers the Gamma /markets queries the log makes."""

    def __init__(self):
        self.proposed, self.closed, self.fail = [], [], False
        self.asked = []

    def get(self, url, params=None, timeout=None):
        self.asked.append(dict(params or {}))
        if self.fail:
            return Reply({}, 400)
        if "uma_resolution_status" in (params or {}):
            off = int(params.get("offset", 0))
            return Reply(self.proposed[off:off + int(params.get("limit", 100))])
        if "condition_ids" in (params or {}):
            wanted = params["condition_ids"]
            wanted = wanted if isinstance(wanted, list) else [wanted]
            return Reply([m for m in self.closed if m["conditionId"] in wanted])
        return Reply([])


class Run(unittest.TestCase):
    def setUp(self):
        self.old = os.getcwd()
        self.tmp = tempfile.TemporaryDirectory()
        os.chdir(self.tmp.name)
        self.session = FakeSession()
        self.books = {"c1-yes": book([(0.99, 500)], [(0.985, 500)])}

    def tearDown(self):
        os.chdir(self.old)
        self.tmp.cleanup()

    def run_at(self, t):
        with contextlib.redirect_stdout(io.StringIO()):
            return sp.main(session=self.session, fetch=lambda tokens: self.books, clock=lambda: t)

    def log(self):
        return simcore.read_log(sp.LOG_FILE)

    def state(self):
        return simcore.read_json(sp.STATE_FILE, {})

    def kinds(self):
        return [r["kind"] for r in self.log()]

    def test_a_candidate_with_depth_becomes_one_opportunity_and_a_supply_line(self):
        self.session.proposed = [market("c1", bid=0.985, ask=0.99), market("c2", bid=None, ask=0.001, event="e2")]
        self.assertEqual(self.run_at(NOW), 0)
        self.assertEqual(sorted(self.kinds()), ["opportunity", "supply"])
        supply = next(r for r in self.log() if r["kind"] == "supply")
        opp = next(r for r in self.log() if r["kind"] == "opportunity")
        self.assertEqual((supply["proposed"], supply["candidate"], supply["one_sided"]), (2, 1, 1))
        self.assertEqual((opp["event"], opp["side"]), ("e1", "YES"))
        self.assertIn("c1", self.state()["open"])

    def test_the_same_event_is_not_recorded_twice(self):
        self.session.proposed = [market("c1", bid=0.985, ask=0.99)]
        self.run_at(NOW)
        self.run_at(NOW + 900)
        self.assertEqual(self.kinds().count("opportunity"), 1)

    def test_one_supply_line_per_hour(self):
        self.session.proposed = [market("c2", bid=None, ask=0.001, event="e2")]
        self.run_at(NOW)
        self.run_at(NOW + 900)
        self.run_at(NOW + 3600)
        self.assertEqual(self.kinds().count("supply"), 2)

    def test_the_position_is_settled_when_the_market_closes(self):
        self.session.proposed = [market("c1", bid=0.985, ask=0.99)]
        self.run_at(NOW)
        self.session.proposed = []
        self.session.closed = [market("c1", final=("1", "0"))]
        self.run_at(NOW + 3 * DAY)
        self.assertEqual(self.kinds().count("settled"), 1)
        self.assertEqual(self.state()["open"], {})
        self.assertGreater([r for r in self.log() if r["kind"] == "settled"][0]["pnl"], 0)

    def test_an_unpaid_position_is_given_up_after_60_days(self):
        self.session.proposed = [market("c1", bid=0.985, ask=0.99)]
        self.run_at(NOW)
        self.session.proposed = []
        self.run_at(NOW + 61 * DAY)
        self.assertIn("unpaid", self.kinds())
        self.assertEqual(self.state()["open"], {})

    def test_a_thin_book_or_unknown_fee_is_not_an_opportunity(self):
        self.books = {"c1-yes": book([(0.99, 5)])}
        self.session.proposed = [market("c1", bid=0.985, ask=0.99)]
        self.run_at(NOW)
        unknown = dict(market("c3", bid=0.985, ask=0.99, event="e3"), feesEnabled=None, feeSchedule=None)
        self.session.proposed = [unknown]
        self.books = {"c3-yes": book([(0.99, 500)])}
        self.run_at(NOW + 3600)
        self.assertNotIn("opportunity", self.kinds())

    def test_markets_outside_the_30_day_window_are_counted_but_not_bought(self):
        self.session.proposed = [market("c1", bid=0.985, ask=0.99, ended_ago=40 * DAY)]
        self.run_at(NOW)
        (supply,) = self.log()
        self.assertEqual((supply["out_of_window"], supply["candidate"]), (1, 0))

    def test_at_most_20_positions_are_open_at_once(self):
        self.session.proposed = [market(f"k{i}", bid=0.985, ask=0.99, event=f"ev{i}") for i in range(25)]
        self.books = {f"k{i}-yes": book([(0.99, 500)]) for i in range(25)}
        self.run_at(NOW)
        self.assertEqual(len(self.state()["open"]), 20)

    def test_an_unreadable_list_changes_nothing(self):
        self.session.fail = True
        self.assertEqual(self.run_at(NOW), 0)
        self.assertEqual(self.log(), [])

    def test_a_missing_state_file_beside_an_old_log_stops_the_test(self):
        self.session.proposed = [market("c2", bid=None, ask=0.001, event="e2")]
        self.run_at(NOW)
        os.remove(sp.STATE_FILE)
        self.assertEqual(self.run_at(NOW + 7200), 1)

    def test_it_stops_recording_after_90_days_but_still_settles(self):
        self.session.proposed = [market("c1", bid=0.985, ask=0.99)]
        self.run_at(NOW)
        n = len(self.log())
        self.session.proposed = [market("c9", bid=0.985, ask=0.99, event="e9")]
        self.session.closed = [market("c1", final=("1", "0"))]
        self.books = {"c9-yes": book([(0.99, 500)])}
        self.run_at(NOW + 91 * DAY)
        self.assertEqual([r["kind"] for r in self.log()[n:]], ["settled"])

    def test_only_its_own_files_are_written(self):
        self.session.proposed = [market("c1", bid=0.985, ask=0.99)]
        self.run_at(NOW)
        self.assertTrue(all(n.startswith("settle_paper_") for n in os.listdir(".")))


if __name__ == "__main__":
    unittest.main()
