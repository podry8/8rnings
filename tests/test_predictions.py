import json
import sqlite3
from datetime import date, timedelta

import pytest

from rnings import predict, snapshot
from rnings.clock import to_db
from rnings.db import add_fetch, event_id, insert
from rnings.scheduler import due
from tests.conftest import DAY, NEXT, Broken, Clock, FakeAlpaca, FakeFinnhub, report, utc

CUTOFF, CLOSE = utc(20, 45), utc(21)


def collect(conn, cfg, rows, at=None, **alpaca):
    clock = Clock(at or utc(20, 20))
    return snapshot.run(conn, cfg, FakeFinnhub(rows), FakeAlpaca(clock, **alpaca), clock)


def lock(conn, cfg, at=None):
    return predict.lock(conn, cfg, Clock(at or CUTOFF))


def only(conn):
    rows = conn.execute("SELECT * FROM predictions").fetchall()
    assert len(rows) == 1
    return rows[0], json.loads(rows[0]["inputs_json"])


def skips(conn):
    return {r["ticker"]: r["reason"] for r in conn.execute(
        "SELECT ticker, reason FROM prediction_skips s JOIN earnings_events e ON e.id = s.event_id")}


def add_gap(conn, ticker, move, fetched, available=None):
    insert(conn, "outcomes", event_id=event_id(conn, ticker, 2026, 3), kind="opening_gap", reaction_session="x",
           start_price=100, end_price=100 * (1 + move), move=move, fetch_id=add_fetch(conn, "test", "gap", fetched),
           available_at=to_db(available or fetched))


# --- nothing from after the cutoff ---

def test_data_fetched_after_the_cutoff_is_ignored(conn, cfg):
    collect(conn, cfg, [report("AAA", eps=1.5)])
    collect(conn, cfg, [report("AAA", eps=9.9)], at=CUTOFF + timedelta(seconds=1), price=500.0)
    lock(conn, cfg, CUTOFF + timedelta(minutes=5))
    row, inputs = only(conn)
    assert inputs["eps_estimate"]["value"] == 1.5
    assert inputs["last_price"]["value"] == 100.0
    assert inputs["previous_close"]["value"] == 100.0
    assert inputs["implied_move"]["value"] == pytest.approx(0.06)
    assert all(i["fetched_at"] <= row["cutoff_at"] and i["available_at"] <= row["cutoff_at"]
               for i in inputs.values() if i["value"] is not None)


def test_a_correction_before_the_cutoff_is_used(conn, cfg):
    collect(conn, cfg, [report("AAA", eps=1.5)])
    collect(conn, cfg, [report("AAA", eps=1.6)], at=utc(20, 30))
    lock(conn, cfg)
    assert only(conn)[1]["eps_estimate"]["value"] == 1.6


def test_results_known_after_the_cutoff_do_not_change_the_probability(conn, cfg):
    before, after = utc(15), CUTOFF + timedelta(seconds=1)
    for t, move in [("P1", 0.02), ("P2", -0.01), ("P3", 0.03), ("P4", 0.01)]:
        add_gap(conn, t, move, before)
    add_gap(conn, "LATE1", -0.5, after)
    collect(conn, cfg, [report("AAA")])
    lock(conn, cfg)
    row, _ = only(conn)
    assert (row["probability"], row["known_results"], row["experimental"]) == (0.75, 4, 1)


@pytest.mark.parametrize("field", ["fetched_at", "available_at"])
def test_the_database_refuses_an_input_from_after_the_cutoff(conn, cfg, field):
    collect(conn, cfg, [report("AAA")])
    lock(conn, cfg)
    row, inputs = only(conn)
    inputs["eps_estimate"][field] = to_db(CUTOFF + timedelta(microseconds=1))
    late = dict(row) | {"id": None, "reaction_session": "2027-01-20", "row_hash": "x", "inputs_json": json.dumps(inputs)}
    with pytest.raises(sqlite3.IntegrityError, match="newer than the cutoff"):
        insert(conn, "predictions", **late)


def test_unfinished_daily_bars_are_refused(conn):
    fetch = add_fetch(conn, "test", "bars", utc(20))
    with pytest.raises(sqlite3.IntegrityError, match="unfinished session"):
        insert(conn, "daily_bars", ticker="AAA", session=DAY.isoformat(), fetch_id=fetch, available_at=to_db(CLOSE),
               open=1, high=1, low=1, close=1, volume=1)


def test_nothing_is_locked_before_the_cutoff_or_after_the_close(conn, cfg):
    collect(conn, cfg, [report("AAA")])
    assert lock(conn, cfg, CUTOFF - timedelta(minutes=1))["status"] == "skipped"
    assert lock(conn, cfg, CLOSE)["locked"] == 0
    assert skips(conn) == {"AAA": "missed_the_close"}


# --- locked means locked ---

def test_locked_predictions_cannot_be_changed(conn, cfg):
    collect(conn, cfg, [report("AAA")])
    lock(conn, cfg)
    before = tuple(only(conn)[0])
    columns = [r["name"] for r in conn.execute("PRAGMA table_info(predictions)")]
    for c in columns:
        with pytest.raises(sqlite3.IntegrityError, match="locked"):
            conn.execute(f"UPDATE predictions SET {c} = {c}")
    with pytest.raises(sqlite3.IntegrityError, match="locked"):
        conn.execute("DELETE FROM predictions")
    row = dict(only(conn)[0])
    for changed in (row | {"known_results": 7}, row | {"id": None, "row_hash": "x"}, row | {"id": 99, "event_id": 99}):
        with pytest.raises(sqlite3.IntegrityError, match="locked"):
            conn.execute(f"INSERT OR REPLACE INTO predictions ({','.join(changed)}) "
                         f"VALUES ({','.join('?' * len(changed))})", list(changed.values()))
    assert tuple(only(conn)[0]) == before


def test_locking_twice_changes_nothing(conn, cfg):
    collect(conn, cfg, [report("AAA")])
    assert lock(conn, cfg)["locked"] == 1
    assert lock(conn, cfg, CUTOFF + timedelta(minutes=1))["locked"] == 0
    only(conn)


def test_tampering_around_the_database_locks_is_detected(conn, cfg):
    collect(conn, cfg, [report("AAA"), report("BBB")])
    lock(conn, cfg)
    assert predict.verify(conn) == []
    conn.execute("DROP TRIGGER predictions_no_update")
    conn.execute("UPDATE predictions SET known_results = 500 WHERE id = 1")
    assert predict.verify(conn) == [1]


# --- which reports, and which data ---

def test_only_reports_whose_entry_day_is_today_are_locked(conn, cfg):
    collect(conn, cfg, [report("AMC_TODAY"), report("BMO_NEXT", NEXT, "bmo"), report("BMO_TODAY", DAY, "bmo"),
                        report("AMC_NEXT", NEXT, "amc")])
    lock(conn, cfg)
    got = {r["ticker"] for r in conn.execute(
        "SELECT ticker FROM predictions p JOIN earnings_events e ON e.id = p.event_id")}
    assert got == {"AMC_TODAY", "BMO_NEXT"}


def test_reports_without_a_prediction_are_listed_with_the_reason(conn, cfg):
    collect(conn, cfg, [report("NOTIME", timing="unknown"), report("MIDDAY", timing="dmh"), report("DONE", reported=True),
                        report("NOOPT"), report("NOBARS"), report("OK")], no_options=["NOOPT"], no_bars=["NOBARS"])
    lock(conn, cfg)
    assert skips(conn) == {"NOTIME": "report_time_unknown", "MIDDAY": "reports_during_trading",
                           "DONE": "already_reported", "NOOPT": "no_listed_options", "NOBARS": "price_missing"}


@pytest.mark.parametrize("market,reason", [({"price": 5.0}, "price_too_low"), ({"volume": 2e5}, "volume_too_low")])
def test_liquidity_filter(conn, cfg, market, reason):
    collect(conn, cfg, [report("AAA")], **market)
    lock(conn, cfg)
    assert skips(conn) == {"AAA": reason}


def test_missing_values_stay_missing(conn, cfg):
    collect(conn, cfg, [report("AAA", eps=None, revenue=None)])
    lock(conn, cfg)
    row, inputs = only(conn)
    assert inputs["eps_estimate"]["value"] is None and inputs["eps_estimate"]["missing_reason"]
    assert row["probability"] is None and row["missing_reason"] == "no_known_results_yet"


def test_yesterdays_calendar_is_not_passed_off_as_todays(conn, cfg):
    collect(conn, cfg, [report("AAA")], at=utc(20, 20, date(2027, 1, 13)))
    lock(conn, cfg)
    assert skips(conn) == {"AAA": "calendar_not_updated_today"}


def test_an_older_close_is_not_passed_off_as_yesterdays(conn, cfg):
    collect(conn, cfg, [report("AAA")], at=utc(20, 20, date(2027, 1, 13)))
    collect(conn, cfg, [report("AAA")], no_bars=["AAA"])
    lock(conn, cfg)
    assert skips(conn) == {"AAA": "price_missing"}


def test_failed_sources_are_recorded_and_nothing_is_invented(conn, cfg):
    result = snapshot.run(conn, cfg, Broken(), Broken(), Clock(utc(20, 20)))
    assert result["status"] == "failed"
    assert conn.execute("SELECT COUNT(*) FROM fetches WHERE error = 'HTTP 503'").fetchone()[0] == 17
    assert conn.execute("SELECT COUNT(*) FROM calendar_snapshots").fetchone()[0] == 0


def test_schedule_follows_the_real_close(conn, cfg):
    assert due(conn, cfg, utc(16, 59)) == []
    assert due(conn, cfg, utc(17)) == ["history"]
    assert due(conn, cfg, utc(20, 19)) == ["history"]
    assert due(conn, cfg, utc(20, 20)) == ["snapshot"]
    assert due(conn, cfg, utc(20, 45)) == ["lock"]
    assert due(conn, cfg, utc(17, 20, date(2026, 12, 24))) == ["snapshot"]
    assert due(conn, cfg, utc(20, 45, date(2027, 1, 16))) == []
    lock(conn, cfg)
    assert due(conn, cfg, utc(20, 50)) == []
