"""Publish small, read-only descriptions of the existing local data artifacts."""

from __future__ import annotations

import calendar
import json
import logging
import os
import sqlite3
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow.compute as pc
import pyarrow.parquet as pq

LOGGER = logging.getLogger(__name__)
SCHEMA = "producer-data-status.v1"
# A cold full-table read of official prices took 108 s alone (2026-10-31) and passed 120 s every weekday
# inside run_daily 2026-10-26..30, where the previous steps have just evicted the cache.
SQLITE_READ_SECONDS = 600
STABLE_READ_ATTEMPTS = 2


@dataclass(frozen=True)
class Dataset:
    id: str
    name: str
    file: str
    table: str = ""
    period: str = "date"
    updated: str = "fetched_at"
    days: int = 7
    observation_only: bool = False


DATASETS = (
    Dataset("official_daily", "每日官方股價", "official_daily.sqlite", "official_daily_price"),
    Dataset("price_daily", "整合每日股價", "price_daily.parquet"),
    Dataset("institutional", "三大法人每日買賣", "institutional.sqlite", "institutional_daily"),
    Dataset("monthly_revenue", "每月營收", "monthly_revenue.sqlite", "monthly_revenue_current", "revenue_month", "last_fetched_at", 45),
    Dataset("corporate_actions", "除權息與減資", "corporate_actions.sqlite", "corporate_actions", "ex_date", observation_only=True),
    Dataset("symbol_meta", "股票名稱與產業", "symbol_meta.sqlite", "symbol_meta", "substr(fetched_at, 1, 10)", days=14, observation_only=True),
)


def _identity(path: Path) -> tuple[tuple[int, int] | None, ...]:
    result: list[tuple[int, int] | None] = []
    for source in (path, Path(str(path) + "-wal")):
        try:
            info = source.stat()
            # An empty WAL holds no data; its modification time moves when a connection is
            # opened or closed (monthly_revenue was "changed during read" on every run_daily).
            result.append((info.st_size, 0 if source is not path and info.st_size == 0 else info.st_mtime_ns))
        except FileNotFoundError:
            result.append(None)
    return tuple(result)


def _timestamp(value: str) -> datetime:
    timestamp = datetime.fromisoformat(value)
    if timestamp.tzinfo is None:
        raise ValueError("observation timestamp has no timezone")
    return timestamp.astimezone(UTC)


def _leads_index(connection: sqlite3.Connection, table: str, column: str) -> bool:
    for index in connection.execute(f"PRAGMA index_list({table})"):
        first = connection.execute(f"PRAGMA index_info({index[1]})").fetchone()
        if first is not None and first[2] == column:
            return True
    return False


class _PhaseClock:
    """Log each SQLite phase's wall and CPU time: wall far above CPU means the read waited for the disk."""

    def __init__(self, dataset_id: str) -> None:
        self.dataset_id = dataset_id
        self.wall, self.cpu = time.monotonic(), time.thread_time()

    def done(self, phase: str, detail: str = "") -> None:
        wall, cpu = time.monotonic(), time.thread_time()
        LOGGER.info("Data status read dataset=%s phase=%s wall=%.3f cpu=%.3f%s", self.dataset_id, phase, wall - self.wall, cpu - self.cpu, detail)
        self.wall, self.cpu = wall, cpu


def _sqlite_stats(path: Path, dataset: Dataset, deadline: float) -> dict[str, Any]:
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    # This is a once-per-refresh inventory, not an interactive request. One
    # statement mixing these aggregates reads the whole table (16 GB for official
    # prices) and exceeded this deadline on a cold cache; grouping by code lets
    # SQLite answer counts and period bounds from one pass, over a (code, period)
    # index where the artifact has one. The deadline is shared by every read of
    # the artifact, retries included.
    try:
        connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 10_000)
        connection.execute("BEGIN")  # one snapshot for every statement below
        clock = _PhaseClock(dataset.id)
        rows = symbols = 0
        first: str | None = None
        last: str | None = None
        newest_codes: list[str] = []
        # Expressions come only from the static definitions above, never user input.
        for code, count, low, high in connection.execute(
            f"SELECT code, COUNT(*), MIN({dataset.period}), MAX({dataset.period}) FROM {dataset.table} GROUP BY code"
        ):
            rows += count
            symbols += code is not None  # rows without a code are counted but are not a symbol
            if low is not None and (first is None or low < first):
                first = low
            if high is not None and (last is None or high > last):
                last, newest_codes = high, []
            if code is not None and high is not None and high == last:
                newest_codes.append(code)
        clock.done("group_by_code")
        if dataset.observation_only or last is None:
            # Small tables; observation time is their only freshness signal.
            updated = connection.execute(f"SELECT MAX({dataset.updated}) FROM {dataset.table}").fetchone()[0]
        elif _leads_index(connection, dataset.table, dataset.period) or not _leads_index(connection, dataset.table, "code"):
            updated = connection.execute(f"SELECT MAX({dataset.updated}) FROM {dataset.table} WHERE {dataset.period} = ?", [last]).fetchone()[0]
        else:
            # No period-leading index: seek only the codes the pass above saw on the newest period.
            # Listing the codes again with SELECT DISTINCT would read the whole index a second time.
            updated = connection.execute(
                f"SELECT MAX(t.{dataset.updated}) FROM json_each(?) AS c CROSS JOIN {dataset.table} AS t ON t.code = c.value AND t.{dataset.period} = ?",
                [json.dumps(newest_codes), last],
            ).fetchone()[0]
        clock.done("newest_period", f" codes={len(newest_codes)}")
        return {"rows": rows, "symbols": symbols, "data_period": {"from": first, "to": last}, "last_updated": updated}
    finally:
        connection.close()


def _parquet_stats(path: Path) -> dict[str, Any]:
    symbols: set[str] = set()
    first: date | None = None
    last: date | None = None
    rows = 0
    parquet = pq.ParquetFile(path)
    for batch in parquet.iter_batches(columns=["Code", "Date"], batch_size=131_072):
        if batch.column("Code").null_count or batch.column("Date").null_count:
            raise ValueError("price identity columns contain nulls")
        symbols.update(str(code) for code in pc.call_function("unique", [batch.column("Code")]).to_pylist())
        bounds = pc.call_function("min_max", [batch.column("Date")]).as_py()
        if bounds["min"] is not None:
            low = date.fromisoformat(str(bounds["min"])[:10])
            high = date.fromisoformat(str(bounds["max"])[:10])
            first = low if first is None else min(first, low)
            last = high if last is None else max(last, high)
        rows += batch.num_rows
    return {
        "rows": rows,
        "symbols": len(symbols),
        "data_period": {"from": first.isoformat() if first else None, "to": last.isoformat() if last else None},
        "last_updated": datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat(timespec="seconds"),
    }


def _fresh(stats: dict[str, Any], dataset: Dataset, now: datetime) -> bool:
    updated = _timestamp(stats["last_updated"])
    tolerance = timedelta(days=dataset.days)
    if updated > now + timedelta(minutes=5) or now - updated > tolerance:
        return False
    if dataset.observation_only:
        return True
    last = stats["data_period"]["to"]
    if dataset.id == "monthly_revenue":
        year, month = (int(part) for part in last.split("-"))
        end = date(year, month, calendar.monthrange(year, month)[1])
    else:
        end = date.fromisoformat(last)
    return timedelta(0) <= now.date() - end <= tolerance


class ArtifactChanged(ValueError):
    """The artifact's size or modification time moved while it was being read."""


def _stable_stats(source: Path, dataset: Dataset) -> dict[str, Any]:
    """Read once more if the artifact moved mid-read; a WAL checkpoint by another reader can do that."""
    deadline = time.monotonic() + SQLITE_READ_SECONDS
    for attempt in range(1, STABLE_READ_ATTEMPTS + 1):
        if attempt > 1 and time.monotonic() >= deadline:
            raise sqlite3.OperationalError("interrupted")
        before = _identity(source)
        stats = _sqlite_stats(source, dataset, deadline) if dataset.table else _parquet_stats(source)
        if before == _identity(source):
            return stats
        LOGGER.info("Data status dataset=%s changed during read attempt %d", dataset.id, attempt)
    raise ArtifactChanged("artifact changed while gathering status")


def _unavailable_reason(exc: Exception) -> str:
    if isinstance(exc, FileNotFoundError):
        return "absent"
    if isinstance(exc, ArtifactChanged):
        return "changed_during_read"
    if isinstance(exc, sqlite3.OperationalError) and str(exc) == "interrupted":
        return "read_deadline"
    return "unreadable"


CARRY_FORWARD_REASONS = {"read_deadline", "changed_during_read"}
CARRIED_FIELDS = ("data_period", "last_updated", "symbols", "rows")


def _usable(item: Any, known: set[str]) -> bool:
    """True only for a complete, measured entry; anything else is never carried forward."""
    if not isinstance(item, dict) or item.get("id") not in known or item.get("status") not in {"ok", "stale"}:
        return False
    period = item.get("data_period")
    counts = (item.get("rows"), item.get("symbols"))
    return (
        isinstance(period, dict)
        and all(isinstance(period.get(side), str) and period[side] for side in ("from", "to"))
        and isinstance(item.get("last_updated"), str)
        and bool(item["last_updated"])
        and all(isinstance(count, int) and not isinstance(count, bool) and count >= 1 for count in counts)
        and (item.get("carried_from") is None or isinstance(item["carried_from"], str))
    )


def _previous_entries(data_dir: Path) -> dict[str, dict[str, Any]]:
    """Usable entries of the last published summary; a missing or malformed one yields nothing."""
    try:
        payload = json.loads((data_dir / "data-status.json").read_text(encoding="utf-8"))
        if payload["schema"] != SCHEMA or not isinstance(payload["generated_at"], str):
            return {}
        known = {dataset.id for dataset in DATASETS}
        return {item["id"]: {**item, "published_at": payload["generated_at"]} for item in payload["datasets"] if _usable(item, known)}
    except (OSError, ValueError, TypeError, KeyError):
        return {}


def collect_data_status(
    data_dir: Path,
    *,
    now: datetime | None = None,
    failed_datasets: set[str] | None = None,
    previous: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Read statistics in isolation; missing or unreadable data never look healthy.

    A read that only ran out of time or raced a writer keeps the last measured numbers marked
    ``stale`` with ``carried_from``; a file that is absent or unreadable stays ``missing``.
    """
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        raise ValueError("timezone-aware status time required")
    moment = moment.astimezone(UTC)
    failed = failed_datasets or set()
    entries = []
    for dataset in DATASETS:
        started = time.monotonic()
        entry: dict[str, Any] = {
            "id": dataset.id,
            "name": dataset.name,
            "data_period": {"from": None, "to": None},
            "last_updated": None,
            "symbols": None,
            "rows": None,
            "status": "missing",
        }
        source = data_dir / dataset.file
        try:
            if not source.is_file():
                raise FileNotFoundError(dataset.file)
            stats = _stable_stats(source, dataset)
            if stats["rows"]:
                if stats["symbols"] < 1 or not all(stats["data_period"].values()) or not stats["last_updated"]:
                    raise ValueError("nonempty artifact has incomplete identity metadata")
                entry["status"] = "ok" if _fresh(stats, dataset, moment) and dataset.id not in failed else "stale"
            entry.update(stats)
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
            entry["unavailable_reason"] = _unavailable_reason(exc)
            LOGGER.warning("Data status unavailable dataset=%s reason=%s: %s", dataset.id, entry["unavailable_reason"], exc)
            last = (previous or {}).get(dataset.id)
            if entry["unavailable_reason"] in CARRY_FORWARD_REASONS and last and last.get("rows") and last.get("status") in {"ok", "stale"}:
                entry.update({key: last[key] for key in CARRIED_FIELDS})
                entry.update(status="stale", carried_from=last.get("carried_from", last["published_at"]))
        entries.append(entry)
        LOGGER.info("Data status dataset=%s state=%s rows=%s seconds=%.3f", dataset.id, entry["status"], entry["rows"], time.monotonic() - started)
    LOGGER.info("Collected data status for %d artifacts", len(entries))
    return {"schema": SCHEMA, "generated_at": moment.isoformat(timespec="seconds"), "datasets": entries}


def write_data_status(data_dir: Path, *, now: datetime | None = None, failed_datasets: set[str] | None = None) -> dict[str, Any]:
    """Atomically replace only the summary; preserve its previous bytes on failure."""
    payload = collect_data_status(data_dir, now=now, failed_datasets=failed_datasets, previous=_previous_entries(data_dir))
    destination = data_dir / "data-status.json"
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=data_dir, prefix=".data-status-", suffix=".json", delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(payload, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
        LOGGER.info("Published data status (%d datasets)", len(payload["datasets"]))
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return payload
