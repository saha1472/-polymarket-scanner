# Polymarket scanner (paper trading)

A bot that tests trading ideas on [Polymarket](https://polymarket.com) **on paper only**. It places no real orders and holds no keys or money. It runs on GitHub Actions every 15 minutes, saves its results back to this repo, and posts to Discord.

Nothing here is proven to make money. Most ideas tested so far lose or are within noise; `scorecard.py` shows the current state.

## What runs every 15 minutes

`.github/workflows/scan.yml`, in this order:

1. **Self-tests.** If any test fails, nothing below trades or saves (a Discord warning is posted, and a failed run keeps its ledgers as a run artifact when saving was the step that failed).
2. **Arbitrage scanner** (`scanner.py`).
3. **Copy-trading scans** (`signals.py`: general, sports, esports, tech, weather, geopolitics) and the **weather desk** (`weather.py`), side by side, each with its own ledger.
4. **Shadow experiments** that only record what would have happened: the forecast-model log (`wx_ensemble.py`), its daily calibration check (`wx_calibrate.py`) and the politics consensus test (`shadow_politics.py`).
5. **Book watcher** (`watch_books.py`) and the **rewards tracker** (`rewards_tracker.py`), a hypothetical market-making record.
6. **GPU paper test** (`gpu_paper.py`), a separate market-making paper test on the GPU rental-price markets, with its own files and a pass mark written in advance (`GPU_PAPER.md`).
6b. **Settlement paper log** (`settle_paper.py`), a separate read-only log of whether anything can be bought at 0.995 or less after UMA has proposed a result, with its own files and a pass mark written in advance (`SETTLE_PAPER.md`).
7. **Daily heartbeat** to Discord (`heartbeat.py`) and the **scorecard** on the run's summary page (`scorecard.py`).
8. **Save**: ledgers and logs are committed back to the repo.

## Files

| File | What it does |
|---|---|
| `simcore.py` | Shared rules: ledgers, safe writes, settlement, audit records, Discord, monthly logs, small helpers |
| `signals.py` | Copy-trading paper bot. `python signals.py SPORTS` runs one scan; no argument runs the general scan |
| `weather.py` | Weather desk strategies (DEAD, LATE, MORNING, AFTERNOON, SHIFT) |
| `fees.py` | Each market's own taker fee |
| `trader_watch.py` | Per-trader pause judged on our own copies of each trader. Shadow only until `TRADER_PAUSE_LIVE` in `signals.py` is set to True |
| `flow.py` | Shadow-only money-flow tag on esports signals: how one-sided the recent betting is, whether one wallet dominates, how fast the price moved |
| `shadow.py`, `shadow_politics.py` | Shadow records and the automatic pause/resume switch |
| `wx_ensemble.py`, `wx_ensemble_eval.py`, `wx_calibrate.py` | Forecast-model shadow log, its scorer, and the daily model-versus-market check |
| `rewards_tracker.py`, `watch_books.py` | Paper market-making record and the 30-second book watcher (both in the 15-minute run) |
| `gpu_paper.py` | Separate paper test on the GPU price markets; fills counted from the public trade feed (rules and pass mark: `GPU_PAPER.md`) |
| `settle_paper.py` | Separate paper log of "settlement carry" after a proposed result (rules and pass mark: `SETTLE_PAPER.md`) |
| `rewards_estimate.py` | Liquidity-reward estimate. Not in the 15-minute run: start it by hand from the Actions tab (`rewards.yml`, "Rewards estimate") |
| `heartbeat.py`, `scanner.py`, `scorecard.py` | Daily summary, arbitrage scanner, and the per-strategy scorecard shown on each run's summary page |
| `tests/` | Self-tests, run before every scan |

### Reports you can run by hand (all read-only, except that `clv_report.py --cache FILE` writes its cache file)

| Command | Question it answers |
|---|---|
| `python scorecard.py` | Is any strategy proven yet, and how many more bets would it take? |
| `python shadow_report.py` | What would the skipped and paused signals have made? |
| `python trader_watch.py` | What has copying each trader actually made for us, and who is flagged? |
| `python flow.py` | Do esports bets flagged for lopsided money do worse than the rest? |
| `python copy_quality.py` | Which copied traders made money for us, and does chasing their price hurt? |
| `python clv_report.py` | Did the price move our way after we bought? |
| `python wallet_score.py [ledger_weather.json]` | Early-stop test (bets opened from 19 Dec 2026 decide; earlier bets are history) and each copied wallet judged against the price it paid, shrunk toward the pool. No network |
| `python shadow_report.py` (lines `ESPORTS_FAST_BAR` / `ESPORTS_FAST_SHRUNK` / `SPORTS_FAST_SHRUNK`) | Do the frozen wallet lists from the wide scan earn when copied forward? Shadow only, pass mark in `FAST_LIST.md` |
| `python verify_settlements.py` | Do the ledgers agree with Polymarket's official results? |
| `python rewards_tracker.py --report` | The rewards tracker's record so far |
| `python gpu_paper.py --report` | The GPU paper test so far, and its verdict once 14 days are in |
| `python settle_paper.py --report` | The settlement-carry log so far (supply, opportunities, result, verdict) |
| `python wx_ensemble_eval.py` | The forecast model scored against settled results |

## Data files

- `ledger*.json`: one paper account per strategy ($50 start, $1 bets).
- `shadow_*.json`: "what would have happened" records. They never touch a ledger.
- `traders_*.json`: cached trader scores.
- `wx_shadow*.jsonl`, `rewards_log*.jsonl`, `gpu_paper_log*.jsonl`, `settle_paper_log*.jsonl`: append-only logs, **one file per month** (for example `wx_shadow_2026-11.jsonl`). The original un-dated files are still read but no longer grow.
- `wx_state.json`, `wx_calibration.json`, `wx_winners.json`, `rewards_state.json`, `gpu_paper_state.json`, `settle_paper_state.json`, `heartbeat.json`: working state.

## Switching a strategy off by hand

- A copy scan: add its name to `MANUAL_PAUSE` in `signals.py`.
- A weather strategy: add its name to `MANUAL_PAUSE` in `weather.py`.

A paused strategy places no new paper bets, still settles what is open, and keeps recording its signals as shadow bets. Delete the line to switch it back on.

## Running it yourself

```
pip install -r requirements.txt
python -m unittest discover -s tests
python signals.py TECH
```

Set `DISCORD_WEBHOOK_URL` to get the messages; without it everything is only printed. On GitHub it is a repository secret of the same name.

## Not for real money as it stands

GitHub Actions is not a place to run live orders (runs can be late or skipped, and this repo is public). The conditions for going live are tracked separately in the go/no-go notes.
