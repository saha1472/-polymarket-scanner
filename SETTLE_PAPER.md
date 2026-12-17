# Settlement carry: a separate paper log

Written 17 December 2026, before this log had recorded anything. It places no orders and needs no
keys. It is separate from every other record and writes only `settle_paper_state.json` and
`settle_paper_log*.jsonl`.

Already seen when these rules were chosen: one snapshot of Polymarket's markets on 17 December
(896 open markets whose result UMA had already proposed: 624 had no ask at all on the side the
market treats as the winner, 223 asked 0.996 or more, one odd old market asked 0.989). A back-test of
buying favourites *before* the event (2,672 resolved markets) lost money; that is a different
strategy and is not what this log tests. No result from this log has been seen.

## The question

After UMA has publicly **proposed** an outcome, can we buy the side the market treats as the winner
at an all-in price of 0.995 or less, with enough shares behind it, and does holding it to payout earn
at least 12% a year on a small portfolio once the occasional wrong or disputed result is counted?

## What is logged

Each run (about every 15 minutes), all read from public data:

- **Supply line** (once per UTC hour): how many open markets have a proposed outcome and in what
  shape: `one_sided` (the likely winner has no ask), `ask_above` (the ask is above 0.995),
  `undetermined` (no side is bid at 0.90 or more), `candidate` (an ask at or below 0.995 on a side
  bid at 0.90 or more), plus how many markets fell outside the window below.
- **Opportunity** (once per event): a candidate whose order book really has at least 20 shares for
  sale at an all-in price (price plus the market's own taker fee, per share) of 0.995 or less. We
  pretend to buy up to **$10** by walking the asks. Only markets whose end date is in the past 30
  days count. Markets without a known fee are skipped. At most 20 are open at once (a $200 paper
  portfolio).
- **Settlement line**: when the market closes. Payout is 1, 0.5 or 0 per share from its final result.
  A market still unpaid after 60 days is counted as a total loss.

## Pass mark

Read once, after recording stops (90 days after the first run; positions still open are settled for
up to 60 more days).

**Enough data first:** at least **1,000 settled opportunities in different events**. If fewer, the
answer is "not proven" and the test ends.

**PASS** needs all of:

1. portfolio return, annualised over the recording period (total result ÷ $200, scaled to a year),
   of at least **12%**;
2. the 5th percentile of that return, from 2,000 re-draws of the events (with one extra total loss
   added to the sample for the loss not yet seen), at least **8%**;
3. the largest fall from a peak in the running total under **5% of $200** (under $10).

Anything else is **FAIL**.

**Early stops** (the report says so, recording continues harmlessly):

- **NO SUPPLY:** 14 days after the first record, fewer than 30 events have had an opportunity.
  That is the answer: nothing to buy at this price, and the test can be switched off.
- **STOPPED: drawdown:** the running total has fallen more than $10 from its peak.

Numbers seen earlier are interim and decide nothing. These rules do not change after the first
record; a change means a new test with a new log.

## What a pass would not mean

- Prices are the visible order book. Our order would take part of it, and depth can vanish.
- A proposal can be disputed; the final answer can then differ and the wait can be long. The 60-day
  total-loss rule is deliberately harsh.
- Passing is not permission to trade. Country restrictions and the project's other go/no-go gates
  still apply.

## Reading the results

```
git pull
python settle_paper.py --report
```
