"""Year-end shares issued per security, for market capitalization and turnover rate.

One table, `issued_shares(market, code, date, name, shares, source, fetched_at)` in `data/issued_shares.sqlite`, one
date per market and year: the last session, found by asking TWSE from December 31 back.

- TPEx: no request. Its daily history page carries `發行股數`, and `official_daily_price.raw_fields_json` kept it.
- TWSE: MI_QFIIS (foreign holdings of all listed securities), which carries `發行股數`. The
  response is kept unchanged under `data/raw/issued_shares/`.

These are the shares of that date, delisted securities included; they are not restated for later splits. A market-year
already stored is skipped and nothing stored is overwritten. An unrecognized answer, or a page or stored day that covers
less than 95% of the stocks then trading, stores nothing for that market-year and exits nonzero.
"""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import time
from collections.abc import Callable, Iterable
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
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
MOST_CLOSED_DAYS = 9  # before a year end; more than that is not a holiday
MIN_COVER = 0.95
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
    ask = fetch or fetch_twse_foreign_holdings
    with closing(sqlite3.connect(f"{price_db_path.resolve().as_uri()}?mode=ro", uri=True)) as prices, closing(sqlite3.connect(db_path)) as shares:
        init_db(shares)
        for year in years:
            span = (f"{year}-01-01", f"{year}-12-31")
            done = {row[0] for row in shares.execute("SELECT DISTINCT market FROM issued_shares WHERE date BETWEEN ? AND ?", span)}
            missing = [market for market in (MARKET_TWSE, MARKET_TPEX) if market not in done]
            if not missing:
                continue
            try:
                day, payload = year_end(prices, year, raw_dir, ask, sleep)
            except (ValueError, RuntimeError) as error:
                logger.error("%s: %s", year, error)
                failed += [f"{market} {year}" for market in missing]
                continue
            for market in missing:
                try:
                    rows = twse_rows(payload) if market == MARKET_TWSE else tpex_rows(prices, day)
                    require_cover(prices, market, day, rows)
                except ValueError as error:
                    logger.error("%s %s: %s", market, day, error)
                    failed.append(f"{market} {year}")
                    continue
                source = TWSE_FOREIGN_HOLDINGS_URL if market == MARKET_TWSE else "official_daily.raw_fields_json"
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


def year_end(prices: sqlite3.Connection, year: int, raw_dir: Path, ask: Callable[[str], Any], sleep: float) -> tuple[str, dict[str, Any]]:
    """The year's last session and its TWSE page: from December 31 back, the first day TWSE has rows for.

    A closed day is answered like an open one, `OK` with its own date and the same fields, but with no row and `total` 0
    (read on 2021-12-31, 2022-12-31 and 2011-12-31). Such a page of a day with stored TWSE prices is a gap, not a closed
    day, and stops. The last stored date is never taken for the year end. Both markets share one calendar.
    """
    for back in range(MOST_CLOSED_DAYS + 1):
        day = (date(year, 12, 31) - timedelta(days=back)).isoformat()
        path = raw_dir / f"twse_mi_qfiis_{day}.json"
        kept = path.is_file()
        payload = json.loads(path.read_text(encoding="utf-8")) if kept else ask(day)
        if not kept:
            time.sleep(sleep)
        if not isinstance(payload, dict) or payload.get("stat") != "OK" or str(payload.get("date")) != day.replace("-", ""):
            about = {name: payload.get(name) for name in ("stat", "date", "fields")} if isinstance(payload, dict) else type(payload).__name__
            raise ValueError(f"not a page of {day}: {about}")
        if payload.get("data") == [] and payload.get("total") == 0:
            if prices.execute("SELECT 1 FROM official_daily_price WHERE market = ? AND date = ? LIMIT 1", (MARKET_TWSE, day)).fetchone():
                raise ValueError(f"the page of {day} is empty, but TWSE prices of that day are stored")
            continue
        if not payload.get("data"):
            raise ValueError(f"the page of {day} has no rows and does not say so: total {payload.get('total')}")
        if not kept:
            raw_dir.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".partial")
            temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            temporary.replace(path)
        return day, payload
    raise ValueError(f"TWSE has no session in the last {MOST_CLOSED_DAYS + 1} days of {year}")


def fetch_twse_foreign_holdings(day: str) -> Any:
    return fetch_json_with_retry(TWSE_FOREIGN_HOLDINGS_URL, params={"date": day.replace("-", ""), "selectType": "ALLBUT0999", "response": "json"})


def twse_rows(payload: dict[str, Any]) -> list[Row]:
    """Columns are read by name; a page without the named columns is refused, and stays in the raw folder to be looked at."""
    fields = [str(name).strip() for name in payload.get("fields") or []]
    if missing := [name for name in (CODE, NAME, SHARES) if fields.count(name) != 1]:
        raise ValueError(f"the page has not exactly one column {missing}: {fields}")
    if short := [row for row in payload["data"] if len(row) != len(fields)]:
        raise ValueError(f"{len(short)} rows do not have the {len(fields)} named columns")
    code, name, shares = (fields.index(column) for column in (CODE, NAME, SHARES))
    return checked((row[code], row[name], row[shares]) for row in payload["data"])


def tpex_rows(prices: sqlite3.Connection, day: str) -> list[Row]:
    stored = prices.execute("SELECT code, name, raw_fields_json FROM official_daily_price WHERE market = ? AND date = ?", (MARKET_TPEX, day))
    return checked((code, name, json.loads(raw).get(SHARES)) for code, name, raw in stored)


def checked(rows: Iterable[tuple[Any, Any, Any]]) -> list[Row]:
    """The securities with a share count above zero; one without is left out as unknown. A missing or repeated code refuses the page."""
    every = [(str(code).strip(), str(name or "").strip() or None, parse_int(shares)) for code, name, shares in rows]
    codes = [code for code, _, _ in every]
    if "" in codes or len(set(codes)) != len(codes):
        raise ValueError("a security has no code, or one code has two rows")
    return [(code, name, shares) for code, name, shares in every if shares is not None and shares > 0]


def require_cover(prices: sqlite3.Connection, market: str, day: str, rows: list[Row]) -> None:
    """Refuse half a market: of the stocks with a stored price on that day or the ten days before, nearly all need a count."""
    since = (date.fromisoformat(day) - timedelta(days=10)).isoformat()
    traded = prices.execute("SELECT DISTINCT code FROM official_daily_price WHERE market = ? AND date BETWEEN ? AND ?", (market, since, day))
    stocks = {code for (code,) in traded if len(code) == 4 and code.isdigit() and code[0] != "0"}
    have = stocks & {code for code, _, _ in rows}
    if not stocks or len(have) < MIN_COVER * len(stocks):
        raise ValueError(f"only {len(have)} of the {len(stocks)} stocks traded around {day} have a share count")


if __name__ == "__main__":
    main()
