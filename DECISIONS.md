# Decisions made without asking

Each one is easy to reverse. Newest at the bottom.

| # | Decision | Why | How to change |
|---|---|---|---|
| 1 | Branch `claude/kind-planck-6adl7u` | Created for this session and identical to `main` at the start. This session may push only there. | Rename it |
| 2 | Universe comes from SEC filings (every company with a recent balance sheet and a US-listed ticker) | Finnhub key missing, Nasdaq's stock list did not answer, SEC's own ticker file refuses requests without a contact address | `fetch.company_numbers` |
| 3 | Only companies that file 10-K/10-Q count as US stocks. Foreign filers (20-F) are out | Their figures are yearly and tagged differently | `fetch.company` |
| 4 | One ticker per company (the first listed one, e.g. GOOGL and not GOOG) | Two classes of one company are not two cases | `fetch.company` |
| 5 | Commodity and crypto trusts, asset-backed notes and shells are out | They are not operating companies | `NOT_STOCKS` |
| 6 | Your email was not sent to SEC | You did not say it may be shared | Set `SEC_CONTACT` in `.env` |
| 7 | Downloads live in `data/finder_cache.db`, predictions in `data/8rnings.db` | The cache can be rebuilt, the log cannot | `FINDER_CACHE` |
| 8 | Prices use yfinance on Yahoo's host query1 | The usual host query2 is blocked here; both serve the same data | `fetch._yfinance` |
| 9 | Results are measured from the *next* close to the close 20 sessions later, dividends included | You cannot trade at a close you needed for the signals | `Market.forward` |
| 10 | Signals enter the model as ranks among that day's stocks; a missing value counts as the middle | One wild figure cannot dominate; missing data never pushes the % | `signals.scaled` |
| 11 | One sample every 20 trading days | Outcomes do not overlap. Three other start days are run as a check | `model.STEP` |
| 12 | About 3 years of training before the first test, then 2 years of tests before the first calibrated % | The % needs its own past results | `MIN_TRAIN`, `MIN_CALIBRATE` |
| 13 | A level above 55% whose past calls were wrong at least half the time also shows "no edge" | Listing it would mislead. It currently removes the only level reached (down, 55-60%) | `model.confidence` |
| 14 | "Edge" needs four things: better than the base rate (t > 2), ranking skill (t > 2), better than the simple rule, and top tenth beats all stocks after costs (t > 2) | Fixed before the first result was seen | `model.verdict` |
| 15 | Cost 0.10% per side of every dollar traded. No fee for borrowing shares in the "down" test | Simple guess for liquid stocks | `FINDER_COST_BPS` |
| 16 | Every scored stock is logged, not only the listed ones | Otherwise the track record would be picked by hand. The first log of a day counts | `live.log_today` |
| 17 | Share count comes from the cover of the filing, else the balance sheet, else the quarter's average | Some companies give no single total | `Known.shares` |
| 18 | A 20-fold change in shares counts as missing | It is a filing in thousands next to one in units | `Known.dilution` |
| 19 | Not added to `rnings run` | A long download could delay the locking of earnings predictions | Schedule `rnings finder all` separately |
| 20 | SEC requests slowed from 8 to 5 a second | At 8, SEC refused 96 requests; all succeeded on the slower second run | `sources.Sec` |
