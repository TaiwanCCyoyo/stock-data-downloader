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
ROWS = [["1101", "甲 ", "TW0", "1,000,000", "5"], ["2330", "乙", "TW1", "25,000,000", "7"]]
CLOSED = {"2023-12-31", "2023-12-30"}


def page(day: str, rows: list[list[str]] | None = None, fields: list[str] | None = None) -> dict[str, Any]:
    if day in CLOSED:
        return {"stat": issued.NO_DATA}
    return {"stat": "OK", "date": day.replace("-", ""), "fields": fields or FIELDS, "data": ROWS if rows is None else rows}


def price_rows(market: str, code: str, days: tuple[str, ...], raw: str = "{}") -> list[tuple[str, ...]]:
    return [(market, code, day, raw) for day in days]


@pytest.fixture
def price_db(tmp_path: Path) -> Path:
    path = tmp_path / "official_daily.sqlite"
    init_db(path)
    tpex = json.dumps({"代號": "5483", "發行股數": "586,000,000"}, ensure_ascii=False)
    ends = ("2023-12-28", "2023-12-29", "2024-12-31")
    with closing(connect(path)) as conn, conn:
        conn.executemany(
            "INSERT INTO official_daily_price (market, code, date, name, raw_fields_json, fetched_at) VALUES (?, ?, ?, '丙', ?, 'x')",
            price_rows("TWSE", "1101", ends) + price_rows("TWSE", "2330", ends) + price_rows("TPEx", "5483", ends, tpex),
        )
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
    assert asked == ["2023-12-31", "2023-12-30", "2023-12-29", "2024-12-31"]  # back to the last session; nothing is asked for TPEx
    first = stored(db)
    assert first[:3] == [
        ("TPEx", "5483", "2023-12-29", "丙", 586_000_000),
        ("TWSE", "1101", "2023-12-29", "甲", 1_000_000),
        ("TWSE", "2330", "2023-12-29", "乙", 25_000_000),
    ]
    assert json.loads((raw / "twse_mi_qfiis_2023-12-29.json").read_text(encoding="utf-8")) == page("2023-12-29")
    assert issued.run_fetch(range(2023, 2025), db, price_db, raw, fetch=fetch) == [] and len(asked) == 4 and stored(db) == first


BAD_PAGES: list[Any] = [
    {"stat": "查詢過於頻繁"},  # not the closed-day answer, so no day before it is tried
    {"stat": "OK", "date": "20231231", "fields": FIELDS, "data": []},
    page("2023-12-28"),  # another day
    [],
]
BAD_ROWS: list[dict[str, Any]] = [
    page("2023-12-29", fields=["證券代號", "證券名稱", "國際證券編碼", "股數", "外資"]),
    page("2023-12-29", rows=[*ROWS, ROWS[0]]),  # a code twice
    page("2023-12-29", rows=[*ROWS, ["", "丁", "TW2", "9", "9"]]),
    page("2023-12-29", rows=[*ROWS, ["1102", "丁", "TW2", "9"]]),  # a short row
    page("2023-12-29", rows=ROWS[:1]),  # half the market
    page("2023-12-29", rows=[ROWS[0], ["2330", "乙", "TW1", "-25,000,000", "7"]]),
    page("2023-12-29", rows=[ROWS[0], ["2330", "乙", "TW1", "--", "7"]]),
]


@pytest.mark.parametrize("answer", BAD_PAGES)
def test_an_unknown_answer_is_not_a_closed_day(tmp_path: Path, price_db: Path, answer: Any) -> None:
    db = tmp_path / "issued.sqlite"
    assert issued.run_fetch(range(2023, 2024), db, price_db, tmp_path / "raw", fetch=lambda _: answer) == ["TWSE 2023", "TPEx 2023"]
    assert stored(db) == [] and not (tmp_path / "raw").exists()


@pytest.mark.parametrize("kept", [False, True])
@pytest.mark.parametrize("answer", BAD_ROWS)
def test_a_page_with_wrong_rows_stores_nothing_new_or_kept(tmp_path: Path, price_db: Path, answer: dict[str, Any], kept: bool) -> None:
    db, raw = tmp_path / "issued.sqlite", tmp_path / "raw"
    if kept:
        raw.mkdir()
        (raw / "twse_mi_qfiis_2023-12-29.json").write_text(json.dumps(answer), encoding="utf-8")
    assert issued.run_fetch(range(2023, 2024), db, price_db, raw, fetch=lambda day: page(day) if day in CLOSED else answer) == ["TWSE 2023"]
    assert [row[0] for row in stored(db)] == ["TPEx"]


def test_a_kept_page_of_another_day_is_refused(tmp_path: Path, price_db: Path) -> None:
    raw = tmp_path / "raw"
    raw.mkdir()
    (raw / "twse_mi_qfiis_2023-12-29.json").write_text(json.dumps(page("2023-12-28")), encoding="utf-8")
    assert issued.run_fetch(range(2023, 2024), tmp_path / "issued.sqlite", price_db, raw, fetch=page) == ["TWSE 2023", "TPEx 2023"]


def test_an_earlier_stored_day_never_stands_in_for_the_year_end(tmp_path: Path, price_db: Path) -> None:
    with closing(connect(price_db)) as conn, conn:
        conn.execute("DELETE FROM official_daily_price WHERE market = 'TPEx' AND date = '2023-12-29'")
    db = tmp_path / "issued.sqlite"
    assert issued.run_fetch(range(2023, 2024), db, price_db, tmp_path / "raw", fetch=page) == ["TPEx 2023"]
    assert {row[2] for row in stored(db)} == {"2023-12-29"}
