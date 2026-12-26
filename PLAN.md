# Stock Finder: plan

**Question answered:** will this stock beat SPY over the next 20 trading days?

## Reused from the project
- `sources.py`: `Http` (rate limits, retries), `Sec`, `Finnhub` clients. `clock.py`: trading days. `config.py`: `.env`.
- `fundamentals.py`: sector fund from SEC industry code, list of revenue line items.
- `db.py`: migrations, append-only locks, `fetches` (source + time). `calendar_snapshots` already logs estimates by day.
- `web.py`, `style.html`: the page gets a new route, `/finder`.

## New: `rnings/finder/`
| File | Job |
|---|---|
| `cache.py` | `data/finder_cache.db`: downloaded prices and filings, each with source and time. Can be rebuilt. |
| `fetch.py` | Company list, prices (yfinance), filings (SEC EDGAR), earnings dates and estimates (Finnhub) |
| `signals.py` | The signals, using only what was public on each day |
| `model.py` | Logistic regression, walk-forward test, calibration, costs, baselines |
| `live.py` | Today's list, prediction log, scoring after 20 trading days |

The prediction log goes in the main database (`8rnings.db`), locked against edits, because it cannot be rebuilt.

## Steps
1. Plan. 2. Universe. 3. Data + cache. 4. Signals. 5-6. Target and model. 7. Confidence. 8. Page. 9. Log and scoring. 10. Full run, `MORNING.md`.

## Fixed before seeing any result
- Samples every 20 trading days, so outcomes do not overlap. Other start days are only a robustness check.
- Signals known after the close of day t. Entry at the close of t+1, exit at the close of t+21.
- One model, one set of signals, no tuning on test results.
