# 8rnings

Predicts the chance that a stock opens higher after its earnings report, and keeps honest score.
No AI calls at runtime. Not investment advice.

**Status: step 2 of 4.** Daily snapshots, locked predictions and questions 1-7 on the stock page. Until there are results to learn from,
the probability is the historical share of up gaps, labelled "experimental", or missing.

## Set up

    python3 -m venv .venv
    .venv/bin/pip install -e '.[dev]'
    cp .env.example .env    # then add your Finnhub and Alpaca keys

## Use

    .venv/bin/rnings run      # leave running: collects and locks every trading day
    .venv/bin/rnings history AAPL   # look up one stock's past now
    .venv/bin/rnings serve    # web page on http://127.0.0.1:8000 (no login, so keep it local)
    .venv/bin/rnings verify   # check that locked predictions are untouched
    .venv/bin/python -m pytest

Back up `data/8rnings.db`: missed or lost days cannot be collected later.

## Stock Finder

Chance that a US stock beats SPY over the next 20 trading days, at `/finder`. **The past test shows no proven edge**, see `MORNING.md`.

    .venv/bin/rnings finder all     # download, score old predictions, test the model, log today's list

## Rules in the code

- **Entry day:** the last trading day that closes before the report. **Reaction day:** the first that opens after it.
- **Opening gap:** entry close to reaction open. **Close-to-close:** entry close to reaction close. Zero is not "up".
- **History look-up:** 4 hours before the close, for stocks reporting within 14 days. **Snapshot:** 40 minutes before the entry close. **Cutoff:** 15 minutes before it (15:45 New York, earlier on short days).
- Every model input is read in `asof.py`, limited to what was fetched by the cutoff. The database also refuses later inputs.
- Predictions can only be saved between the cutoff and the close. The database refuses edits, deletes and replacements,
  and a hash chain (`verify`) reveals changes made around it. Someone with full access to the file could rebuild the
  chain, so keep backups elsewhere.
- **Liquidity filter:** yesterday's close above $5, 20-day average dollar volume above $20M, listed options.
- **Implied move:** at-the-money straddle midpoint / stock price, first expiry on or after the reaction day.
  Alpaca's free option quotes are indicative, not real exchange quotes.
- Missing stays missing, with a reason. Reports without a prediction are listed with a reason too.

## How the questions are answered (`questions.py`)

- **Surprises and revisions** are relative to the size of the estimate. Revisions compare today's estimate with the first
  one *we saved* after the last report, so they start empty and the page shows the start date.
- **Report times** come from SEC filing times. If the filing came during trading, the calendar's before-open/after-close is
  used. If the two sources disagree, that report's gap is missing.
- **Growth** is year on year, missing when the year-ago figure was zero or a loss. EPS actuals come from Finnhub, on the same
  basis as the estimates. Revenue actuals come from SEC; a fourth quarter is the year minus nine months.
- **Price / earnings** uses diluted GAAP EPS of the last four quarters as filed by each date, adjusted for splits.
- **Sector** is a fund chosen from the company's SEC industry code. That code is coarse (Meta counts as technology, for example).
- **Guidance** is typed in and counts only for predictions locked after it was saved.
- News headlines and the "priced in" sentence are for reading only. The model never sees them.
