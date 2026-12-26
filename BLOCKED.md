# Blocked

| What | Tried | Effect |
|---|---|---|
| **Finnhub**: no API key in this environment (no `.env`, no variable) | 1. Environment and `.env`. 2. A request without a key (HTTP 401). 3. Nasdaq's public site instead (no answer) | Next earnings dates and estimates show as **missing**. The code is there and starts logging once `FINNHUB_API_KEY` is in `.env`. |
| **SEC ticker list** (`www.sec.gov`) refuses requests without a contact address | 1. The app's normal name. 2. A second list on the same site. 3. `data.sec.gov`, which works | None: tickers are read company by company from `data.sec.gov`. |
| **Yahoo host query2 and its cookie host** are not allowed by this environment | 1. query2. 2. query1, which works. 3. Running without the cookie, which works | None for prices. |
