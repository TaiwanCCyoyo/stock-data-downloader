"""Year-end shares issued: invented securities and counts, no request."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import fetch_issued_shares as issued
import pytest
from fetch_official_daily_price import connect, init_db

FIELDS = ["證券代號", "證券名稱", "國際證券編碼", "發行股數", "外資及陸資尚可投資股數"]


def page(day: str, rows: list[list[str]] | None = None, fields: list[str] | None = None, stat: str = "OK") -> dict[str, Any]:
    rows = [["1101", "甲 ", "TW0", "1,000,000", "5"], ["2330", "乙", "TW1", "25,000,000", "7"]] if rows is None else rows
    return {"stat": stat, "date": day.replace("-", ""), "fields": fields or FIELDS, "data": rows}


@pytest.fixture
def price_db(tmp_path: Path) -> Path:
    path = tmp_path / "official_daily.sqlite"
    init_db(path)
    tpex = json.dumps({"代號": "5483", "發行股數": "586,000,000"}, ensure_ascii=False)
    rows = [("TWSE", "1101", day, "{}") for day in ("2023-12-28", "2023-12-29", "2024-12-31")]
    rows += [("TPEx", "5483", day, tpex) for day in ("2023-12-29", "2024-12-31")]
    with closing(connect(path)) as conn, conn:
        conn.executemany("INSERT INTO official_daily_price (market, code, date, name, raw_fields_json, fetched_at) VALUES (?, ?, ?, '丙', ?, 'x')", rows)
    return path


def stored(path: Path) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT market, code, date, name, shares FROM issued_shares ORDER BY date, market, code").fetchall()


def test_each_year_end_is_stored_once(tmp_path: Path, price_db: Path) -> None:
    asked: list[str] = []

    def fetch(day: str) -> dict[str, Any]:
        asked.append(day)
        return page(day)

    db, raw = tmp_path / "issued.sqlite", tmp_path / "raw"
    assert issued.run_fetch(range(2023, 2025), db, price_db, raw, fetch=fetch) == []
    assert asked == ["2023-12-29", "2024-12-31"]  # the last stored session of each year; nothing is asked for TPEx
    first = stored(db)
    assert first[:3] == [
        ("TPEx", "5483", "2023-12-29", "丙", 586_000_000),
        ("TWSE", "1101", "2023-12-29", "甲", 1_000_000),
        ("TWSE", "2330", "2023-12-29", "乙", 25_000_000),
    ]
    assert json.loads((raw / "twse_mi_qfiis_2023-12-29.json").read_text(encoding="utf-8")) == page("2023-12-29")
    assert issued.run_fetch(range(2023, 2025), db, price_db, raw, fetch=fetch) == [] and len(asked) == 2 and stored(db) == first


@pytest.mark.parametrize(
    "answer",
    [
        page("2023-12-29", stat="很抱歉，沒有符合條件的資料!", rows=[]),
        page("2023-12-28"),  # another day
        page("2023-12-29", fields=["證券代號", "證券名稱", "國際證券編碼", "股數", "外資"]),
        page("2023-12-29", rows=[["1101", "甲", "TW0", "--", "5"], ["2330", "乙", "TW1", "1,000", "7"]]),
        [],
    ],
)
def test_an_answer_that_is_not_that_table_stores_nothing(tmp_path: Path, price_db: Path, answer: Any) -> None:
    db = tmp_path / "issued.sqlite"
    assert issued.run_fetch(range(2023, 2024), db, price_db, tmp_path / "raw", fetch=lambda _: answer) == ["TWSE 2023"]
    assert [row[0] for row in stored(db)] == ["TPEx"]


def test_a_year_without_its_last_sessions_is_a_gap(tmp_path: Path, price_db: Path) -> None:
    with closing(connect(price_db)) as conn, conn:
        conn.execute("DELETE FROM official_daily_price WHERE date = '2024-12-31'")
        conn.execute("INSERT INTO official_daily_price (market, code, date, raw_fields_json, fetched_at) VALUES ('TWSE', '1101', '2024-12-20', '{}', 'x')")
    assert issued.run_fetch(range(2024, 2025), tmp_path / "issued.sqlite", price_db, tmp_path / "raw", fetch=page) == ["TWSE 2024", "TPEx 2024"]
