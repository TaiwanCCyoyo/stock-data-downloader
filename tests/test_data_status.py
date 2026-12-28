"""Status publication reads actual synthetic artifacts and preserves prior output."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import fetch_official_daily_price
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from shp_utils import data_status

NOW = datetime(2026, 10, 24, 0, 0, tzinfo=UTC)
RECENT = "2026-10-23T18:00:00+00:00"


def create_sqlite(root: Path, dataset: data_status.Dataset, *, empty: bool = False) -> None:
    period_column = "fetched_at" if dataset.id == "symbol_meta" else dataset.period
    columns = dict.fromkeys(["code", period_column, dataset.updated], "TEXT")
    with sqlite3.connect(root / dataset.file) as connection:
        connection.execute(f"CREATE TABLE {dataset.table} ({', '.join(name + ' ' + kind for name, kind in columns.items())})")
        if not empty:
            periods = ["2026-09", "2026-09"] if dataset.id == "monthly_revenue" else ["2026-10-22", "2026-10-23"]
            for code, period in zip(["2330", "2317"], periods, strict=True):
                values = {"code": code, period_column: period, dataset.updated: RECENT}
                connection.execute(f"INSERT INTO {dataset.table} VALUES ({','.join('?' for _ in columns)})", [values[name] for name in columns])


def create_parquet(root: Path) -> None:
    path = root / "price_daily.parquet"
    pq.write_table(pa.table({"Code": ["2330", "2330", "2317"], "Date": ["2026-10-22", "2026-10-23", "2026-10-23"]}), path)
    os.utime(path, (NOW.timestamp(), NOW.timestamp()))


def indexed(root: Path, *, failed_datasets: set[str] | None = None) -> dict[str, dict]:
    payload = data_status.collect_data_status(root, now=NOW, failed_datasets=failed_datasets)
    return {entry["id"]: entry for entry in payload["datasets"]}


def test_all_artifacts_report_measured_periods_counts_and_timestamps(tmp_path: Path) -> None:
    for dataset in data_status.DATASETS:
        if dataset.table:
            create_sqlite(tmp_path, dataset)
    create_parquet(tmp_path)
    entries = indexed(tmp_path)
    assert set(entries) == {dataset.id for dataset in data_status.DATASETS}
    assert all(entry["status"] == "ok" for entry in entries.values())
    assert entries["price_daily"]["rows"] == 3
    assert entries["price_daily"]["symbols"] == 2
    assert entries["official_daily"]["data_period"] == {"from": "2026-10-22", "to": "2026-10-23"}
    assert entries["monthly_revenue"]["data_period"] == {"from": "2026-09", "to": "2026-09"}
    assert entries["symbol_meta"]["data_period"] == {"from": "2026-10-23", "to": "2026-10-23"}
    assert entries["institutional"]["last_updated"] == RECENT


def test_missing_empty_and_corrupt_are_separate_from_known_zero(tmp_path: Path) -> None:
    create_sqlite(tmp_path, data_status.DATASETS[0], empty=True)
    (tmp_path / "institutional.sqlite").write_bytes(b"not sqlite")
    entries = indexed(tmp_path)
    assert all(entry["status"] == "missing" for entry in entries.values())
    assert entries["official_daily"]["rows"] == 0
    assert entries["official_daily"]["symbols"] == 0
    assert entries["institutional"]["rows"] is None
    assert entries["price_daily"]["rows"] is None


def test_recent_backfill_of_old_period_remains_stale(tmp_path: Path) -> None:
    dataset = data_status.DATASETS[0]
    create_sqlite(tmp_path, dataset)
    with sqlite3.connect(tmp_path / dataset.file) as connection:
        connection.execute(f"UPDATE {dataset.table} SET date='2020-01-01'")
    assert indexed(tmp_path)[dataset.id]["status"] == "stale"


def test_failed_refresh_and_old_observation_are_stale(tmp_path: Path) -> None:
    dataset = data_status.DATASETS[0]
    create_sqlite(tmp_path, dataset)
    assert indexed(tmp_path, failed_datasets={dataset.id})[dataset.id]["status"] == "stale"
    with sqlite3.connect(tmp_path / dataset.file) as connection:
        connection.execute(f"UPDATE {dataset.table} SET fetched_at='2026-09-01T00:00:00+00:00'")
    assert indexed(tmp_path)[dataset.id]["status"] == "stale"


def test_sqlite_reads_committed_rows_still_in_wal(tmp_path: Path) -> None:
    dataset = data_status.DATASETS[0]
    create_sqlite(tmp_path, dataset)
    connection = sqlite3.connect(tmp_path / dataset.file)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute(f"INSERT INTO {dataset.table} VALUES ('2454', '2026-10-23', ?)", [RECENT])
        connection.commit()
        assert indexed(tmp_path)[dataset.id]["rows"] == 3
    finally:
        connection.close()


def rewritten_parquet(root: Path, monkeypatch: pytest.MonkeyPatch, *, times: int) -> list[Path]:
    """A price cache rewritten during its first `times` reads."""
    path = root / "price_daily.parquet"
    path.write_bytes(b"rows")
    calls: list[Path] = []

    def read(source: Path) -> dict:
        calls.append(source)
        if len(calls) <= times:
            source.write_bytes(source.read_bytes() + b"changed")
        return {"rows": 3, "symbols": 2, "data_period": {"from": "2026-10-22", "to": "2026-10-23"}, "last_updated": RECENT}

    monkeypatch.setattr(data_status, "_parquet_stats", read)
    return calls


def test_parquet_that_keeps_changing_is_not_published_as_healthy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rewritten_parquet(tmp_path, monkeypatch, times=2)
    entry = indexed(tmp_path)["price_daily"]
    assert entry["status"] == "missing"
    assert entry["rows"] is None
    assert entry["unavailable_reason"] == "changed_during_read"


def test_atomic_failure_keeps_previous_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    destination = tmp_path / "data-status.json"
    destination.write_bytes(b"previous status")

    def failure(*_args: object) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(data_status.os, "replace", failure)
    with pytest.raises(OSError, match="replace failed"):
        data_status.write_data_status(tmp_path, now=NOW)
    assert destination.read_bytes() == b"previous status"
    assert not list(tmp_path.glob(".data-status-*"))


def test_successful_publication_is_readable_json(tmp_path: Path) -> None:
    payload = data_status.write_data_status(tmp_path, now=NOW)
    assert json.loads((tmp_path / "data-status.json").read_text(encoding="utf-8")) == payload
    assert payload["schema"] == "producer-data-status.v1"
    assert payload["generated_at"] == NOW.isoformat(timespec="seconds")


def test_one_mid_read_parquet_change_is_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = rewritten_parquet(tmp_path, monkeypatch, times=1)
    entry = indexed(tmp_path)["price_daily"]
    assert entry["status"] == "ok" and len(calls) == 2
    assert "unavailable_reason" not in entry


def test_unavailable_entries_name_their_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    create_sqlite(tmp_path, data_status.DATASETS[0])

    def deadline(_path: Path, _definition: data_status.Dataset, _deadline: float) -> dict:
        raise sqlite3.OperationalError("interrupted")

    monkeypatch.setattr(data_status, "_sqlite_stats", deadline)
    entries = indexed(tmp_path)
    assert entries["official_daily"]["unavailable_reason"] == "read_deadline"
    assert entries["official_daily"]["status"] == "missing" and entries["official_daily"]["rows"] is None
    assert entries["price_daily"]["unavailable_reason"] == "absent"


@pytest.mark.parametrize("period_index", [False, True])
def test_last_updated_observes_the_newest_period(tmp_path: Path, period_index: bool) -> None:
    dataset = next(item for item in data_status.DATASETS if item.id == "institutional")
    create_sqlite(tmp_path, dataset)
    with sqlite3.connect(tmp_path / dataset.file) as connection:
        if period_index:
            connection.execute(f"CREATE INDEX by_period ON {dataset.table} ({dataset.period}, code)")
        connection.execute(f"INSERT INTO {dataset.table} VALUES ('1101', '2012-05-02', '2026-10-23T23:00:00+00:00')")
    entry = indexed(tmp_path)[dataset.id]
    assert entry["last_updated"] == RECENT
    assert entry["rows"] == 3 and entry["symbols"] == 3
    assert entry["data_period"] == {"from": "2012-05-02", "to": "2026-10-23"}


def test_null_code_is_not_counted_as_a_symbol(tmp_path: Path) -> None:
    dataset = next(item for item in data_status.DATASETS if item.id == "symbol_meta")
    with sqlite3.connect(tmp_path / dataset.file) as connection:
        connection.execute("CREATE TABLE symbol_meta (code TEXT PRIMARY KEY, name TEXT, fetched_at TEXT)")
        connection.execute("INSERT INTO symbol_meta VALUES (NULL, 'unknown', ?)", [RECENT])
    entry = indexed(tmp_path)[dataset.id]
    assert entry["status"] == "missing" and entry["unavailable_reason"] == "unreadable"
    with sqlite3.connect(tmp_path / dataset.file) as connection:
        connection.execute("INSERT INTO symbol_meta VALUES ('2330', 'TSMC', ?)", [RECENT])
    entry = indexed(tmp_path)[dataset.id]
    assert entry["status"] == "ok" and entry["rows"] == 2 and entry["symbols"] == 1


def test_deadline_keeps_the_last_measured_numbers_as_stale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for dataset in data_status.DATASETS:
        if dataset.table:
            create_sqlite(tmp_path, dataset)
    create_parquet(tmp_path)
    data_status.write_data_status(tmp_path, now=NOW)
    real = data_status._sqlite_stats

    def slow_official(path: Path, definition: data_status.Dataset, deadline: float) -> dict:
        if definition.id == "official_daily":
            raise sqlite3.OperationalError("interrupted")
        return real(path, definition, deadline)

    monkeypatch.setattr(data_status, "_sqlite_stats", slow_official)
    later = datetime(2026, 10, 25, tzinfo=UTC)
    payload = data_status.write_data_status(tmp_path, now=later)
    entries = {entry["id"]: entry for entry in payload["datasets"]}
    assert entries["official_daily"]["status"] == "stale" and entries["official_daily"]["rows"] == 2
    assert entries["official_daily"]["unavailable_reason"] == "read_deadline"
    assert entries["official_daily"]["carried_from"] == NOW.isoformat(timespec="seconds")
    # a second miss keeps pointing at the run that actually measured the numbers
    again = data_status.write_data_status(tmp_path, now=datetime(2026, 10, 26, tzinfo=UTC))
    assert {entry["id"]: entry for entry in again["datasets"]}["official_daily"]["carried_from"] == NOW.isoformat(timespec="seconds")
    assert entries["institutional"]["status"] == "ok" and "carried_from" not in entries["institutional"]


def test_absent_file_is_not_carried_forward(tmp_path: Path) -> None:
    previous = {
        "official_daily": {
            "id": "official_daily",
            "rows": 5,
            "status": "ok",
            "published_at": "x",
            **{k: None for k in data_status.CARRIED_FIELDS if k != "rows"},
        }
    }
    payload = data_status.collect_data_status(tmp_path, now=NOW, previous=previous)
    entry = {item["id"]: item for item in payload["datasets"]}["official_daily"]
    assert entry["status"] == "missing" and entry["rows"] is None


@pytest.mark.parametrize(
    "cached",
    [
        {"id": "official_daily", "status": "ok", "rows": 2},
        {"id": "official_daily", "status": "ok", "rows": 2, "symbols": 2, "last_updated": RECENT, "data_period": {"from": None, "to": "2026-10-23"}},
        {"id": "official_daily", "status": "ok", "rows": True, "symbols": 2, "last_updated": RECENT, "data_period": {"from": "a", "to": "b"}},
        {"id": "official_daily", "status": "missing", "rows": 2, "symbols": 2, "last_updated": RECENT, "data_period": {"from": "a", "to": "b"}},
        "not-a-dict",
    ],
)
def test_malformed_cached_entry_is_not_carried_and_others_still_publish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cached: object) -> None:
    for dataset in data_status.DATASETS:
        if dataset.table:
            create_sqlite(tmp_path, dataset)
    create_parquet(tmp_path)
    summary = {"schema": data_status.SCHEMA, "generated_at": NOW.isoformat(), "datasets": [cached]}
    (tmp_path / "data-status.json").write_text(json.dumps(summary), encoding="utf-8")
    real = data_status._sqlite_stats

    def slow_official(path: Path, definition: data_status.Dataset, deadline: float) -> dict:
        if definition.id == "official_daily":
            raise sqlite3.OperationalError("interrupted")
        return real(path, definition, deadline)

    monkeypatch.setattr(data_status, "_sqlite_stats", slow_official)
    entries = {entry["id"]: entry for entry in data_status.write_data_status(tmp_path, now=NOW)["datasets"]}
    assert entries["official_daily"]["status"] == "missing" and entries["official_daily"]["unavailable_reason"] == "read_deadline"
    assert entries["official_daily"]["rows"] is None and "carried_from" not in entries["official_daily"]
    assert entries["price_daily"]["status"] == "ok"


def official_prices(root: Path) -> Path:
    """The producer's real schema: no index leads with the date, one leads with the code."""
    path = root / "official_daily.sqlite"
    fetch_official_daily_price.init_db(path)
    rows = [
        ("TWSE", "2330", "2026-10-22", "2026-10-22T18:00:00+00:00"),
        ("TWSE", "2330", "2026-10-23", RECENT),
        ("TPEX", "6488", "2026-10-23", "2026-10-23T17:00:00+00:00"),
        # An expired code observed after the newest day's rows were: its time is not the newest period's.
        ("TPEX", "70001P", "2012-05-02", "2026-10-23T23:00:00+00:00"),
        # One code listed in both markets is one symbol and two rows.
        ("TPEX", "2330", "2010-01-04", "2026-10-23T23:30:00+00:00"),
    ]
    with sqlite3.connect(path) as connection:
        connection.executemany("INSERT INTO official_daily_price (market, code, date, raw_fields_json, fetched_at) VALUES (?, ?, ?, '{}', ?)", rows)
    return path


def test_official_schema_statistics_come_from_one_index_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = official_prices(tmp_path)
    connect = sqlite3.connect
    statements: list[str] = []

    def traced(*args: object, **kwargs: object) -> sqlite3.Connection:
        connection = connect(*args, **kwargs)  # type: ignore[call-overload]
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(data_status.sqlite3, "connect", traced)
    entry = indexed(tmp_path)["official_daily"]
    monkeypatch.undo()
    assert (entry["rows"], entry["symbols"], entry["last_updated"]) == (5, 3, RECENT)
    assert entry["data_period"] == {"from": "2010-01-04", "to": "2026-10-23"}
    with sqlite3.connect(path) as connection:
        plan = [row[3] for sql in statements if sql.startswith("SELECT") for row in connection.execute(f"EXPLAIN QUERY PLAN {sql}")]
    # The full pass costs minutes on a cold disk, so listing the codes must not repeat it.
    assert [step for step in plan if step.startswith("SCAN official_daily_price") or step.startswith("SCAN t")] == [
        "SCAN official_daily_price USING COVERING INDEX idx_official_daily_price_code_date"
    ]


def test_each_sqlite_phase_logs_its_wall_and_cpu_time(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    official_prices(tmp_path)
    caplog.set_level("INFO", logger=data_status.LOGGER.name)
    indexed(tmp_path)
    phases = [record.getMessage() for record in caplog.records if "Data status read dataset=official_daily " in record.getMessage()]
    assert [message.split(" phase=")[1].split()[0] for message in phases] == ["group_by_code", "newest_period"]
    assert all(" wall=" in message and " cpu=" in message for message in phases)
    assert phases[1].endswith("codes=2")


def test_a_writer_committing_mid_read_leaves_one_consistent_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    path = official_prices(tmp_path)
    leads_index = data_status._leads_index
    moved: list[bool] = []
    writer = sqlite3.connect(path)

    def backfill(day: str) -> None:
        with writer:
            writer.executemany(
                "INSERT INTO official_daily_price (market, code, date, raw_fields_json, fetched_at) VALUES ('TPEX', ?, ?, ?, ?)",
                [(f"8{number:03d}", day, "x" * 4000, f"{day}T19:00:00+00:00") for number in range(50)],
            )

    def commit_between_statements(connection: sqlite3.Connection, table: str, column: str) -> bool:
        if table == "official_daily_price" and not moved:
            size = path.stat().st_size
            backfill("2026-10-24")
            writer.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()  # moves the earlier commit into the main file
            moved.append(path.stat().st_size > size)
        return leads_index(connection, table, column)

    backfill("2026-10-23")
    monkeypatch.setattr(data_status, "_leads_index", commit_between_statements)
    caplog.set_level("INFO", logger=data_status.LOGGER.name)
    during = indexed(tmp_path)["official_daily"]
    after = indexed(tmp_path)["official_daily"]
    writer.close()
    assert moved == [True]  # the file did change mid-read
    assert (during["status"], during["rows"], during["data_period"]["to"]) == ("ok", 55, "2026-10-23")
    assert during["last_updated"] == "2026-10-23T19:00:00+00:00"
    assert after["rows"] == 105 and after["data_period"]["to"] == "2026-10-24"
    # One pass per collection: the change did not make the read repeat.
    assert sum("dataset=official_daily phase=group_by_code" in record.getMessage() for record in caplog.records) == 2
