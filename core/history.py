"""Local SQLite conversion history store (WAL mode, zero telemetry)."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.models import ConversionResult, HistoryRecord


class HistoryStore:
    """Thread-safe local SQLite store for conversion history and reports."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_schema(self) -> None:
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS conversion_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    source_path TEXT NOT NULL,
                    output_path TEXT,
                    source_ext TEXT NOT NULL,
                    target_ext TEXT NOT NULL,
                    status TEXT NOT NULL,
                    fidelity TEXT NOT NULL,
                    engine_name TEXT NOT NULL,
                    duration_seconds REAL NOT NULL DEFAULT 0.0,
                    source_size_bytes INTEGER NOT NULL DEFAULT 0,
                    output_size_bytes INTEGER NOT NULL DEFAULT 0,
                    warnings_json TEXT NOT NULL DEFAULT '[]',
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    report_json TEXT NOT NULL DEFAULT '{}'
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_history_created_at ON conversion_history(created_at DESC);"
            )
            conn.commit()

    def record(self, job_id: str, result: ConversionResult) -> int:
        """Persist a completed, failed, skipped, or cancelled conversion result."""
        now_iso = datetime.now(timezone.utc).isoformat()
        report_json = json.dumps(result.to_dict(), ensure_ascii=False)
        warnings_json = json.dumps(result.warnings, ensure_ascii=False)

        with self._lock, closing(self._connect()) as conn:
            cur = conn.execute(
                """
                INSERT INTO conversion_history (
                    job_id, source_path, output_path, source_ext, target_ext,
                    status, fidelity, engine_name, duration_seconds,
                    source_size_bytes, output_size_bytes, warnings_json,
                    error_message, created_at, report_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    job_id,
                    str(result.source_path),
                    str(result.output_path) if result.output_path else None,
                    result.source_ext,
                    result.target_ext,
                    result.status.value,
                    result.fidelity.value,
                    result.engine_name,
                    float(result.duration_seconds),
                    int(result.source_size_bytes),
                    int(result.output_size_bytes),
                    warnings_json,
                    result.error_message,
                    now_iso,
                    report_json,
                ),
            )
            conn.commit()
            return int(cur.lastrowid or 0)

    def list_records(
        self,
        limit: int = 200,
        offset: int = 0,
        status_filter: str | None = None,
        search: str | None = None,
    ) -> list[HistoryRecord]:
        clauses: list[str] = []
        params: list[object] = []

        if status_filter and status_filter.lower() != "all":
            clauses.append("status = ?")
            params.append(status_filter.lower())
        if search:
            like = f"%{search.strip()}%"
            clauses.append("(source_path LIKE ? OR output_path LIKE ? OR source_ext LIKE ? OR target_ext LIKE ?)")
            params.extend([like, like, like, like])

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT * FROM conversion_history
            {where}
            ORDER BY id DESC
            LIMIT ? OFFSET ?;
        """
        params.extend([int(limit), int(offset)])

        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(sql, params).fetchall()

        records: list[HistoryRecord] = []
        for row in rows:
            try:
                warnings = json.loads(row["warnings_json"] or "[]")
            except Exception:
                warnings = []
            records.append(
                HistoryRecord(
                    id=row["id"],
                    job_id=row["job_id"],
                    source_path=row["source_path"],
                    output_path=row["output_path"],
                    source_ext=row["source_ext"],
                    target_ext=row["target_ext"],
                    status=row["status"],
                    fidelity=row["fidelity"],
                    engine_name=row["engine_name"],
                    duration_seconds=row["duration_seconds"],
                    source_size_bytes=row["source_size_bytes"],
                    output_size_bytes=row["output_size_bytes"],
                    warnings=warnings,
                    error_message=row["error_message"],
                    created_at=row["created_at"],
                    report_json=row["report_json"],
                )
            )
        return records

    def get_record(self, record_id: int) -> HistoryRecord | None:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM conversion_history WHERE id = ?;", (record_id,)).fetchone()
        if row is None:
            return None
        return HistoryRecord(
            id=row["id"],
            job_id=row["job_id"],
            source_path=row["source_path"],
            output_path=row["output_path"],
            source_ext=row["source_ext"],
            target_ext=row["target_ext"],
            status=row["status"],
            fidelity=row["fidelity"],
            engine_name=row["engine_name"],
            duration_seconds=row["duration_seconds"],
            source_size_bytes=row["source_size_bytes"],
            output_size_bytes=row["output_size_bytes"],
            warnings=json.loads(row["warnings_json"] or "[]"),
            error_message=row["error_message"],
            created_at=row["created_at"],
            report_json=row["report_json"],
        )

    def prune_older_than(self, days: int) -> int:
        if days <= 0:
            return 0
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        with self._lock, closing(self._connect()) as conn:
            cur = conn.execute("DELETE FROM conversion_history WHERE created_at < ?;", (cutoff,))
            conn.commit()
            return cur.rowcount

    def clear_all(self) -> int:
        with self._lock, closing(self._connect()) as conn:
            cur = conn.execute("DELETE FROM conversion_history;")
            conn.commit()
            return cur.rowcount

    def export_json(self, destination: Path, limit: int = 1000) -> Path:
        records = [r.to_dict() for r in self.list_records(limit=limit)]
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(json.dumps(records, indent=2, ensure_ascii=False), encoding="utf-8")
        return destination
