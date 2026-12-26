"""Logistic regression, tested walk-forward. For every test day the model and its
calibration have seen only outcomes that ended at least 20 sessions earlier."""
from dataclasses import dataclass

import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression

from .signals import NAMES, Market, scaled

HORIZON = 20      # trading days held
GAP = 20          # trading days between the last training outcome and the test day
STEP = 20         # one sample every 20 sessions, so outcomes do not overlap
MIN_TRAIN = 36    # sample days before the first test (about three years)
MIN_CALIBRATE = 24  # test days before the first calibrated chance (about two years)
MIN_CASES = 100
NO_EDGE = (0.45, 0.55)
LEVELS = [0.55, 0.60, 0.65, 0.70, 0.75, 0.80, 1.0001]


# --- Building blocks ---------------------------------------------------------

def sample_days(sessions: int, start: int = 0) -> list[int]:
    """Session numbers on a fixed grid, each with a full year of prices behind it."""
    return list(range(252 + start, sessions, STEP))


def known_by(j: int, i: int) -> bool:
    """Was the outcome of a sample from session j over at least GAP sessions before i?"""
    return j + 1 + HORIZON + GAP <= i


def panel(market: Market, days: list[int]) -> pd.DataFrame:
    out = []
    for i in days:
        df = market.at(i)
        df.insert(0, "i", i)
        if i + 1 + HORIZON < len(market.sessions):
            df = pd.concat([df, market.forward(i, df["ticker"].tolist(), HORIZON)], axis=1)
        out.append(df)
    df = pd.concat(out, ignore_index=True)
    excess = df["stock_return"] - df["spy_return"]
    df["beat"] = (excess > 0).astype(float).where(excess.notna())
    return df


def fit(X: np.ndarray, y: np.ndarray) -> tuple[np.ndarray, float]:
    m = LogisticRegression(C=1.0, max_iter=1000).fit(X, y)
    return m.coef_[0], float(m.intercept_[0])


def sigmoid(z):
    return 1 / (1 + np.exp(-z))


def fit_calibration(score: np.ndarray, y: np.ndarray) -> tuple[float, float]:
    """(slope, intercept) from raw out-of-sample score to chance. When higher scores did not
    go with more wins the slope is 0: everyone gets the base rate, never a flipped signal."""
    if y.min() == y.max():
        return 0.0, float(np.log((y.mean() * len(y) + 1) / ((1 - y.mean()) * len(y) + 1)))
    slope, intercept = fit(score.reshape(-1, 1), y)
    if slope[0] <= 0:
        base = y.mean()
        return 0.0, float(np.log(base / (1 - base)))
    return float(slope[0]), intercept


def walk_forward(df: pd.DataFrame, features: list[int]) -> pd.DataFrame:
    """Raw score, calibrated chance and the then-known base rate for every test day."""
    days = sorted(df["i"].unique())
    X, usable = np.vstack([scaled(df[df["i"] == i]) for i in days])[:, features], df["beat"].notna().to_numpy()
    at, y = df["i"].to_numpy(), df["beat"].to_numpy()
    score, chance, base = (np.full(len(df), np.nan) for _ in range(3))
    for i in days:
        past = [j for j in days if known_by(j, i)]
        if len(past) < MIN_TRAIN:
            continue
        train, test = usable & np.isin(at, past), at == i
        w, b = fit(X[train], y[train])
        score[test] = X[test] @ w + b
        base[test] = y[train].mean()
        tested = usable & np.isin(at, past) & np.isfinite(score)
        if len(np.unique(at[tested])) >= MIN_CALIBRATE:
            slope, shift = fit_calibration(score[tested], y[tested])
            chance[test] = sigmoid(slope * score[test] + shift)
    return pd.DataFrame({"score": score, "chance": chance, "base": base}, index=df.index)


# --- Confidence --------------------------------------------------------------

def levels(chance: np.ndarray, y: np.ndarray, at: np.ndarray) -> list[dict]:
    """How often past calls at each confidence level came true, out of sample only."""
    out, ok = [], np.isfinite(chance) & np.isfinite(y)
    chance, y, at = chance[ok], y[ok], at[ok]
    for side, p, hit in (("up", chance, y), ("down", 1 - chance, 1 - y)):
        for low, high in zip(LEVELS, LEVELS[1:]):
            inside = (p >= low) & (p < high)
            out.append({"side": side, "low": low, "high": min(high, 1.0), "cases": int(inside.sum()),
                        "days": int(len(np.unique(at[inside]))),
                        "hits": int(hit[inside].sum()),
                        "hit_rate": float(hit[inside].mean()) if inside.any() else None,
                        "average_chance": float(p[inside].mean()) if inside.any() else None})
    return out


@dataclass(frozen=True)
class Confidence:
    side: str            # up / down
    percent: float       # chance of that side
    status: str          # signal / no_edge / not_enough_data
    hit_rate: float | None
    cases: int
    days: int


def confidence(chance: float, table: list[dict]) -> Confidence:
    side = "up" if chance >= 0.5 else "down"
    p = chance if side == "up" else 1 - chance
    if p <= NO_EDGE[1]:
        return Confidence(side, p, "no_edge", None, 0, 0)
    low = max(x for x in LEVELS if x <= p)
    row = next(r for r in table if r["side"] == side and r["low"] == low)
    status = "signal"
    if row["cases"] < MIN_CASES:
        status = "not_enough_data"
    elif row["hit_rate"] <= 0.5:
        status = "no_edge"  # past calls at this level were wrong at least half the time
    return Confidence(side, p, status, row["hit_rate"], row["cases"], row["days"])


# --- Backtest ----------------------------------------------------------------

def _t(x) -> float | None:
    x = np.asarray(x, float)
    x = x[np.isfinite(x)]
    return float(x.mean() / x.std(ddof=1) * np.sqrt(len(x))) if len(x) > 2 and x.std() > 0 else None


def portfolio(df: pd.DataFrame, picks: pd.Series, cost: float, against: str = "spy", short: bool = False) -> dict:
    """Equal weights in the picked stocks, re-formed every 20 sessions, as return over SPY (or over
    all stocks). `cost` is paid on every dollar bought or sold. A day without picks earns 0 extra.
    A short earns the opposite; the fee for borrowing shares is not included."""
    held: dict[str, float] = {}
    rows = []
    for i, day in df.groupby("i"):
        spy = day["spy_return"].iloc[0]
        chosen = day[picks.loc[day.index] & day["stock_return"].notna()]
        now = dict.fromkeys(chosen["ticker"], 1 / len(chosen)) if len(chosen) else {}
        traded = sum(abs(now.get(t, 0) - held.get(t, 0)) for t in now.keys() | held.keys())
        gross = chosen["stock_return"].mean() if len(chosen) else spy
        compare = spy if against == "spy" else day["stock_return"].mean()
        extra = (compare - gross) if short else (gross - compare)
        rows.append((i, extra, extra - traded * cost, traded, len(chosen)))
        held = now
    r = pd.DataFrame(rows, columns=["i", "gross", "net", "traded", "n"])
    return {"periods": len(r), "with_picks": int((r["n"] > 0).sum()), "average_picks": float(r["n"].mean()),
            "gross": float(r["gross"].mean()), "net": float(r["net"].mean()), "t_net": _t(r["net"]),
            "t_gross": _t(r["gross"]), "won": float((r["net"] > 0).mean()), "turnover": float(r["traded"].mean())}


def quality(df: pd.DataFrame, chance: pd.Series, base: pd.Series) -> dict:
    """Log loss and Brier score next to always saying the base rate; ranking skill per day."""
    p, b, y = chance.clip(1e-6, 1 - 1e-6), base, df["beat"]
    loss = -(y * np.log(p) + (1 - y) * np.log(1 - p))
    base_loss = -(y * np.log(b) + (1 - y) * np.log(1 - b))
    gain = (base_loss - loss).groupby(df["i"]).mean()
    excess = df["stock_return"] - df["spy_return"]
    ic = [g["p"].rank().corr(g["x"].rank()) for _, g in pd.DataFrame({"p": chance, "x": excess, "i": df["i"]}).groupby("i")
          if g["p"].nunique() > 1]
    ic = [x for x in ic if np.isfinite(x)]
    return {"log_loss": float(loss.mean()), "base_log_loss": float(base_loss.mean()),
            "brier": float(((p - y) ** 2).mean()), "base_brier": float(((b - y) ** 2).mean()),
            "gain_t": _t(gain), "rank_correlation": float(np.mean(ic)) if ic else None, "rank_t": _t(ic)}


def _extreme(df, column, top: bool, share: float = 0.1) -> pd.Series:
    r = df.groupby("i")[column].rank(pct=True)
    return r > 1 - share if top else r <= share


def evaluate(market: Market, df: pd.DataFrame) -> tuple[dict, pd.DataFrame]:
    """The full report. `df` comes back with score, chance and base columns."""
    cost = market.cfg.finder_cost_bps / 1e4
    df = df.join(walk_forward(df, list(range(len(NAMES)))))
    simple = walk_forward(df, [NAMES.index("rs_spy")])
    df["simple_score"], df["simple_chance"] = simple["score"], simple["chance"]
    # Every comparison below uses the same rows: tested, calibrated and with a known outcome.
    t = df[df["chance"].notna() & df["beat"].notna()].copy()
    if t.empty:
        raise SystemExit("Not enough history for a test.")
    table = levels(t["chance"].to_numpy(), t["beat"].to_numpy(), t["i"].to_numpy())
    t["order_up"] = t["chance"].where(t["chance"] > NO_EDGE[1])
    t["order_down"] = (1 - t["chance"]).where(t["chance"] < NO_EDGE[0])

    def listed(column):
        return t.groupby("i")[column].rank(ascending=False, method="first") <= 10

    everyone = pd.Series(True, index=t.index)
    day = [str(d.date()) for d in market.sessions]
    result = {
        "first_test": day[t["i"].min()], "last_test": day[t["i"].max()], "test_days": int(t["i"].nunique()),
        "cases": len(t), "stocks": int(t["ticker"].nunique()), "base_rate": float(t["beat"].mean()),
        "cost_bps": market.cfg.finder_cost_bps,
        "model": quality(t, t["chance"], t["base"]),
        "simple": quality(t, t["simple_chance"], t["base"]),
        "chance_range": [float(x) for x in t["chance"].quantile([0, .01, .5, .99, 1])],
        "levels": table,
        "portfolios": {
            "model_top_tenth": portfolio(t, _extreme(t, "score", True), cost),
            "simple_top_tenth": portfolio(t, _extreme(t, "rs_spy", True), cost),
            "all_stocks": portfolio(t, everyone, cost),
            "model_bottom_tenth": portfolio(t, _extreme(t, "score", False), cost, short=True),
            "simple_bottom_tenth": portfolio(t, _extreme(t, "rs_spy", False), cost, short=True),
            "model_top_vs_all": portfolio(t, _extreme(t, "score", True), cost, "all"),
            "simple_top_vs_all": portfolio(t, _extreme(t, "rs_spy", True), cost, "all"),
            "page_up": portfolio(t, listed("order_up"), cost),
            "page_down": portfolio(t, listed("order_down"), cost, short=True),
        },
        "years": [],
    }
    year = t["i"].map(lambda i: day[i][:4])
    for y, g in t.groupby(year):
        q = quality(g, g["chance"], g["base"])
        result["years"].append({"year": y, "cases": len(g), "base_rate": float(g["beat"].mean()),
                                "rank_correlation": q["rank_correlation"],
                                "log_loss_gain": q["base_log_loss"] - q["log_loss"],
                                "top_tenth_net": portfolio(g, _extreme(g, "score", True), cost)["net"]})
    result["edge"] = verdict(result)
    return result, df


def verdict(r: dict) -> bool:
    """An edge must be better than the base rate and than the simple rule, and survive costs.
    Each bar is t > 2, set before the first test was run."""
    top = r["portfolios"]["model_top_vs_all"]
    return bool((r["model"]["gain_t"] or 0) > 2 and (r["model"]["rank_t"] or 0) > 2
                and r["model"]["log_loss"] < r["simple"]["log_loss"] and (top["t_net"] or 0) > 2)


def final(df: pd.DataFrame, i: int) -> dict:
    """The model for session i: same rules as in the test. `df` is evaluate()'s table."""
    past = [j for j in df["i"].unique() if known_by(j, i)]
    train = df[df["i"].isin(past) & df["beat"].notna()]
    X = np.vstack([scaled(df[df["i"] == j])[df.loc[df["i"] == j, "beat"].notna().to_numpy()] for j in sorted(past)])
    w, b = fit(X, train["beat"].to_numpy())
    tested = train[train["score"].notna()]
    slope, shift = fit_calibration(tested["score"].to_numpy(), tested["beat"].to_numpy())
    done = train[train["chance"].notna()]
    return {"weights": dict(zip(NAMES, w.tolist())), "intercept": b, "slope": slope, "shift": shift,
            "levels": levels(done["chance"].to_numpy(), done["beat"].to_numpy(), done["i"].to_numpy()),
            "base_rate": float(done["beat"].mean()), "trained_on": len(train), "calibrated_on": len(tested)}


def predict(model: dict, X: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """(raw score, calibrated chance of beating SPY)"""
    score = X @ np.array([model["weights"][n] for n in NAMES]) + model["intercept"]
    return score, sigmoid(model["slope"] * score + model["shift"])
