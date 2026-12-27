# Good morning

**There is no proven edge.** The Stock Finder works from download to page, but its predictions are barely better than a simple guess.
So today's list is empty: no stock qualifies as up or down. Please do not trade on it.

## How to start it

    .venv/bin/pip install -e '.[dev]'
    .venv/bin/rnings finder all     # first time about an hour, later about 15 minutes on a new trading day
    .venv/bin/rnings serve          # then open http://127.0.0.1:8000/finder

Run `finder all` once each trading day, after the US market closes. Single steps: `finder update`, `backtest`, `predict`, `score`.

The downloads and the prediction log are in `data/`, which is not in git. They were made in a temporary cloud machine, so
your computer starts with a fresh download and its own log.

## Past test

Feb 2021 to Oct 2026, 73 test days, 96,772 cases, all outside the training data. Costs are included.

| Per 20 trading days | This model | Simple rule (6-month return) |
|---|---|---|
| Top tenth minus SPY | -0.25% | -0.45% |
| Top tenth minus all stocks | +0.09% (t 0.4) | -0.11% (t -0.2) |
| Betting against the bottom tenth | +0.33% (t 0.7) | +0.80% (t 1.2) |
| Prediction error (lower is better; always saying the base rate = 0.6917) | 0.6913 | 0.6915 |

- "t" says how far a result is from luck. Above 2 counts; nothing here gets there.
- 46.6% of cases beat SPY. The model's chances only ran from 43% to 50%, so it never made an "up" call above 55%.
- Its 1,249 "down" calls above 55% promised 55.3% and came true 47.5% of the time.
- Starting the test on three other days gave the same answer: no edge.

## What works
- Universe: 1,642 US stocks above $1B and $20M daily turnover. Both limits are in `.env`.
- Real prices since 2015 and SEC filings for 3,019 companies, stored with source and time.
- Ten signals. SEC figures count only from the day after they were filed.
- The page, the locked prediction log (1,642 logged) and scoring. The first results are due after 27 January 2027.
- 95 tests pass. One checks that the model does find an effect when a real one is planted.

## What does not
- **Finnhub:** there was no API key here. Next earnings dates and estimates are missing for every stock, and estimate changes are not
  being logged yet. That code has never run against the real service. Add `FINNHUB_API_KEY` to `.env`.
- **57 liquid companies are left out** because their filings give no single share count, among them Visa, Berkshire, Citigroup,
  NextEra and Duke.
- Some signals do not fit every company: inventory is present for 51% of stocks, receivables for 67%, cash flow for 74%.

## Known biases
- **Delisted stocks are missing.** Yahoo has no prices for them. Of the 6,672 companies that filed a balance sheet at the end of 2016,
  3,230 (48%) no longer file. Many were small, but bankruptcies and takeovers are absent, so the test probably looks better than
  reality for buying. The size of the effect is unknown.
- Stocks on the same day move together. 96,772 cases are really about 73 independent days, which is little.
- The test covers 2021 to 2026 only, mostly years in which SPY beat the average stock.
- Industry codes are today's, also for past years. Yahoo's old prices were not checked against a second source.
- The "down" test ignores the fee for borrowing shares, so real results would be worse.
- Any new signal tried on this same history makes a lucky result more likely.

## Please review
1. **Rule 13:** a level above 55% is also hidden when its past calls were wrong at least half the time. You did not ask for this. Without it,
   today's page would list one stock: RDW, down, 55.0%.
2. **Rule 15:** cost of 0.10% per side.
3. **Rule 3:** foreign companies that file 20-F are out.
4. **Rule 6:** your email was not sent to SEC. Everything worked without it.

All 20 decisions are in `DECISIONS.md`, blocked items in `BLOCKED.md`.
My advice: leave the model as it is, add the Finnhub key, and let the log collect real results for a few months before changing signals.
