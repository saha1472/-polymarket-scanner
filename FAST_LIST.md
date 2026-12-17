# Fast lists (esports and sports): forward shadow test (frozen 18 Dec 2026)

**What it is.** Fixed lists of wallets, found by scanning every wallet in the trade tape (not a
leaderboard), copied by the bot's own scan as **shadow records only**. No paper bet, no ledger, no money.
Code: `shadow_fast` / `record_fast` in `signals.py`. Wallets: `esports_fast_wallets.json`, `sports_fast_wallets.json`.

| List | Rule (on esports markets that ended 1-17 Dec, positions of $50+, price 0.40-0.90) | Wallets |
|---|---|---|
| `ESPORTS_FAST_BAR` | the bot's current bar: win rate 58%+, return +10%+ per $, 30+ positions | 127 |
| `ESPORTS_FAST_SHRUNK` | 20+ positions, return shrunk toward the pool +4%+ per $, 80% sure above zero | 157 |

104 wallets are on both lists; a signal on both is recorded once per list.

**Sports (added 18 Dec 2026, same rules).** One list, `SPORTS_FAST_SHRUNK` (138 wallets, `sports_fast_wallets.json`), trained
on sports markets that ended 16 Nov-15 Dec (top market per event, volume $20k+, positions of $50+, price 0.40-0.90, fee 5%).
Only the shrunk rule is carried forward: on the 1-15 Dec hold-out (rule frozen on 16-30 Nov, run once) it made +$36
(+6.7%, 536 bets, 90% range +$5 to +$71) at a 30-minute delay against +$19 for the 95th percentile of random
wallets, fading to +$6 at 4 h; the bar rule lost (-4.8%) and copying every wallet lost (-7.8%). About 40 comparisons
were made across categories, so one lucky cell is expected. The sports scan is paused for real bets
(`MANUAL_PAUSE`); that does not stop shadow records. Same pass mark as below, read per list.

**Why a forward test (esports).** On the 1-15 Dec hold-out the bar list made +$34.68 (+7.5%, 461 bets) when copied 30 minutes
late, but lost -$9.17 at 4 hours; on a second walk-forward (train 1-10 Dec, test 11-17 Dec) it made +11% at 30 minutes.
Random lists of the same size made +$5 to +$8 at the median, so most of that is luck and the selection adds
only about $9-11 per 150 bets, at the edge of what chance can produce. Only new bets can settle it.

**Rules that never change.**
- The wallet file is frozen. Never edit it after the first forward record. A new list means a new test.
- Same price band (0.40-0.90), hours window (0.5-36), $50 position minimum, chase limit and fresh order book as the
  real esports bot. One record per event and list. Max 20 records per list per run.
- Fee is the market's own rate (5% on esports), in every record.
- The bot copies every market of an event, so handicap and side markets are in; the backtest used the top market
  per event only. The title is stored, so the report can be split by market type afterwards.
- Copy lag is the scan interval (about 15 min plus queue time), inside the 10-60 min range tested.

**Pass mark (written before the first record).** Read `python shadow_report.py` per list.
1. Look first at 300 settled records per list, decide at 600. Fewer than 300 is "too early", not a result.
2. A list passes only if at 600 settled records ROI is +5% or more and the low end of the 90% range is above zero.
3. A list fails if at 300 or later the high end of the 90% range is below +5%.
4. Anything between is "no evidence either way" and the test keeps running or stops by the user's choice.
5. Even a pass is paper evidence. Real-money use stays behind the user's own gates and decision.

At about 10-20 records per day, 300 settled records take roughly 3-5 weeks.
