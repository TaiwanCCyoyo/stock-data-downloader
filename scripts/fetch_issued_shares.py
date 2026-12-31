"""Year-end shares issued per security, for market capitalization and turnover rate.

One table, `issued_shares(market, code, date, name, shares, source, fetched_at)` in `data/issued_shares.sqlite`, one
date per market and year: the last date of that year already stored in `official_daily.sqlite`.

- TPEx: no request. Its daily history page carries `發行股數`, and `official_daily_price.raw_fields_json` kept it.
- TWSE: one request per year to MI_QFIIS (foreign holdings of all listed securities), which carries `發行股數`. The
  response is kept unchanged under `data/raw/issued_shares/`.

These are the shares of that date, delisted securities included; they are not restated for later splits. A date already
stored is skipped, and nothing stored is overwritten. An empty or unrecognized answer stores nothing and exits nonzero.
"""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from fetch_official_daily_price import MARKET_TPEX, MARKET_TWSE

from config import config
from shp_utils.logging_utils import setup_logging
from shp_utils.official_api import fetch_json_with_retry
from shp_utils.official_parsing import parse_int

logger = logging.getLogger(__name__)

TWSE_FOREIGN_HOLDINGS_URL = "https://www.twse.com.tw/rwd/zh/fund/MI_QFIIS"
CODE, NAME, SHARES = "證券代號", "證券名稱", "發行股數"
FIRST_YEAR = 2010
DEFAULT_DB_PATH = config.DATA_DIR / "issued_shares.sqlite"
DEFAULT_PRICE_DB_PATH = config.DATA_DIR / "official_daily.sqlite"
DEFAULT_RAW_DIR = config.DATA_DIR / "raw" / "issued_shares"

Row = tuple[str, str | None, int]  # code, name, shares


def main() -> None:
    setup_logging("fetch_issued_shares.log")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--start-year", type=int, default=FIRST_YEAR)
    parser.add_argument("--end-year", type=int, default=date.today().year - 1, help="a finished year")
    parser.add_argument("--sleep", type=float, default=3.0, help="seconds between two requests")
    parser.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--price-db-path", type=Path, default=DEFAULT_PRICE_DB_PATH)
    parser.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW_DIR)
    args = parser.parse_args()
    if args.end_year >= date.today().year:
        parser.error("--end-year must be a finished year")
    failed = run_fetch(range(args.start_year, args.end_year + 1), args.db_path, args.price_db_path, args.raw_dir, sleep=args.sleep)
    if failed:
        raise SystemExit(f"no issued shares stored for: {', '.join(failed)}")


def run_fetch(years: range, db_path: Path, price_db_path: Path, raw_dir: Path, *, sleep: float = 0.0, fetch: Callable[[str], Any] | None = None) -> list[str]:
    """Store every missing market-year; returns the ones that could not be stored."""
    failed: list[str] = []
    fetch = fetch or fetch_twse_foreign_holdings
    with closing(sqlite3.connect(f"{price_db_path.resolve().as_uri()}?mode=ro", uri=True)) as prices, closing(sqlite3.connect(db_path)) as shares:
        init_db(shares)
        for year in years:
            for market in (MARKET_TWSE, MARKET_TPEX):
                try:
                    day = last_stored_day(prices, market, year)
                    if shares.execute("SELECT 1 FROM issued_shares WHERE market = ? AND date = ? LIMIT 1", (market, day)).fetchone():
                        continue
                    if market == MARKET_TPEX:
                        rows, source = tpex_rows(prices, day), "official_daily.raw_fields_json"
                    else:
                        rows, source = twse_rows(fetched(day, raw_dir, fetch)), TWSE_FOREIGN_HOLDINGS_URL
                        time.sleep(sleep)
                except (ValueError, RuntimeError) as error:
                    logger.error("%s %s: %s", market, year, error)
                    failed.append(f"{market} {year}")
                    continue
                stamp = datetime.now(UTC).isoformat(timespec="seconds")
                with shares:
                    shares.executemany(
                        "INSERT INTO issued_shares VALUES (?, ?, ?, ?, ?, ?, ?)",
                        [(market, code, day, name, count, source, stamp) for code, name, count in rows],
                    )
                logger.info("%s %s: %d securities", market, day, len(rows))
    return failed


def init_db(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS issued_shares (market TEXT NOT NULL, code TEXT NOT NULL, date TEXT NOT NULL, name TEXT, "
        "shares INTEGER NOT NULL, source TEXT NOT NULL, fetched_at TEXT NOT NULL, PRIMARY KEY (market, code, date))"
    )


def last_stored_day(prices: sqlite3.Connection, market: str, year: int) -> str:
    """The market's last session of a finished year; one that does not reach the last ten days of December is a gap, not a year end."""
    day = prices.execute(
        "SELECT MAX(date) FROM official_daily_price WHERE market = ? AND date BETWEEN ? AND ?", (market, f"{year}-01-01", f"{year}-12-31")
    ).fetchone()[0]
    if day is None or day < f"{year}-12-22":
        raise ValueError(f"official_daily.sqlite has no year-end session (last: {day})")
    return str(day)


def tpex_rows(prices: sqlite3.Connection, day: str) -> list[Row]:
    stored = prices.execute("SELECT code, name, raw_fields_json FROM official_daily_price WHERE market = ? AND date = ?", (MARKET_TPEX, day))
    return positive((code, name, json.loads(raw).get(SHARES)) for code, name, raw in stored)


def fetch_twse_foreign_holdings(day: str) -> Any:
    return fetch_json_with_retry(TWSE_FOREIGN_HOLDINGS_URL, params={"date": day.replace("-", ""), "selectType": "ALLBUT0999", "response": "json"})


def fetched(day: str, raw_dir: Path, fetch: Callable[[str], Any]) -> Any:
    """The kept response of that day, or a new one, kept only when it has rows for that very day."""
    path = raw_dir / f"twse_mi_qfiis_{day}.json"
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    payload = fetch(day)
    if not isinstance(payload, dict) or payload.get("stat") != "OK" or not payload.get("data"):
        raise ValueError(f"no rows for {day}: {payload.get('stat') if isinstance(payload, dict) else type(payload).__name__}")
    if str(payload.get("date")) != day.replace("-", ""):
        raise ValueError(f"asked for {day}, the page is about {payload.get('date')}")
    raw_dir.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".partial")
    temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)
    return payload


def twse_rows(payload: dict[str, Any]) -> list[Row]:
    """Columns are read by name; a page without the named columns is refused, and stays in the raw folder to be looked at."""
    fields = [str(name).strip() for name in payload.get("fields") or []]
    if missing := [name for name in (CODE, NAME, SHARES) if fields.count(name) != 1]:
        raise ValueError(f"the page has not exactly one column {missing}: {fields}")
    code, name, shares = (fields.index(column) for column in (CODE, NAME, SHARES))
    return positive((row[code], row[name], row[shares]) for row in payload["data"])


def positive(rows: Any) -> list[Row]:
    """Rows with a known count; a day on which most securities have none is refused, since a partial day would then count as stored."""
    every = [(str(code).strip(), str(name).strip() or None, parse_int(shares)) for code, name, shares in rows]
    known = [(code, name, shares) for code, name, shares in every if shares]
    if len(known) * 2 <= len(every) or not known:
        raise ValueError(f"only {len(known)} of {len(every)} securities have a share count")
    return known


if __name__ == "__main__":
    main()
