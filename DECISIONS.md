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
