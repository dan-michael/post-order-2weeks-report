"""DuckDB 적재 함수 (멱등성 보장)."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Iterable

import duckdb

from ..sources.base import PanelTarget, SeriesMetadata, SeriesSample


def upsert_panel(con: duckdb.DuckDBPyConnection, panel: PanelTarget, fetched_at: datetime) -> None:
    """panels 테이블 upsert. 동일 panel_id 는 메타데이터만 갱신.

    한 panel 안에 target 이 여러 개(A/B/C target multi-query)면 raw 마지막 호출이
    target_raw 를 덮어써 raw_logs Phase 4 의 index_pattern 추출이 어긋날 수 있다.
    → target_raw 에는 항상 list-of-targets 가 들어가도록 normalize 한다.
    동일 panel_id 가 다시 들어오면 기존 list 에 신규 target 을 dedupe-append.
    refId 기준으로 dedupe (같은 refId 의 target 은 항상 가장 최근으로 덮어쓰기).
    """
    existing = con.execute(
        "SELECT target_raw FROM panels WHERE panel_id = ?", [panel.panel_id]
    ).fetchone()
    new_target = panel.raw_target if isinstance(panel.raw_target, dict) else {}
    new_ref = (new_target.get("refId") if isinstance(new_target, dict) else None) or panel.refId or "A"

    merged: list[dict] = []
    if existing and existing[0]:
        try:
            prev = json.loads(existing[0])
            if isinstance(prev, list):
                merged = [t for t in prev if isinstance(t, dict)]
            elif isinstance(prev, dict):
                merged = [prev]
        except (TypeError, ValueError, json.JSONDecodeError):
            merged = []

    # dedupe by refId
    merged = [
        t for t in merged
        if (t.get("refId") or "A") != new_ref
    ]
    merged.append(new_target)
    target_raw_json = json.dumps(merged, ensure_ascii=False)

    con.execute(
        """
        INSERT INTO panels (panel_id, title, panel_type, datasource_type, datasource_uid, target_raw, fetched_at, display_order, row_title)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (panel_id) DO UPDATE SET
            title = excluded.title,
            panel_type = excluded.panel_type,
            datasource_type = excluded.datasource_type,
            datasource_uid = excluded.datasource_uid,
            target_raw = excluded.target_raw,
            fetched_at = excluded.fetched_at,
            display_order = excluded.display_order,
            row_title = excluded.row_title
        """,
        [
            panel.panel_id,
            panel.panel_title,
            panel.panel_type,
            panel.datasource_type,
            panel.datasource_uid,
            target_raw_json,
            fetched_at,
            panel.display_order,
            panel.row_title,
        ],
    )


def upsert_series_batch(
    con: duckdb.DuckDBPyConnection,
    metas: Iterable[SeriesMetadata],
    seen_at: datetime,
) -> int:
    """series 테이블 upsert. first_seen 은 최초 1회만, last_seen 은 매번 갱신."""
    rows = [
        [m.panel_id, m.series_key, json.dumps(m.labels, ensure_ascii=False), seen_at, seen_at]
        for m in metas
    ]
    if not rows:
        return 0
    con.executemany(
        """
        INSERT INTO series (panel_id, series_key, labels, first_seen, last_seen)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (panel_id, series_key) DO UPDATE SET
            labels = excluded.labels,
            last_seen = excluded.last_seen
        """,
        rows,
    )
    return len(rows)


def insert_samples_batch(
    con: duckdb.DuckDBPyConnection,
    samples: Iterable[SeriesSample],
    *,
    protect_existing_nonzero: bool = False,
) -> int:
    """samples 대량 적재. 중복 (ts, panel_id, series_key) 은 value 갱신.

    protect_existing_nonzero=True 일 때만 이미 저장된 non-zero 값을 재수집된 0 으로 덮어쓰지 않는다.
    이 보호는 OpenSearch 보관 만료 구간 재조회 방어용이며, 일반 metric 에 전역 적용하면
    실제 non-zero→0 정정도 막아 stale 값이 남는다.
    """
    rows = [[s.ts, s.panel_id, s.series_key, s.value] for s in samples]
    if not rows:
        return 0
    if protect_existing_nonzero:
        con.executemany(
            """
            INSERT INTO samples (ts, panel_id, series_key, value)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (ts, panel_id, series_key) DO UPDATE SET value = excluded.value
                WHERE excluded.value <> 0 OR samples.value = 0
            """,
            rows,
        )
    else:
        con.executemany(
            """
            INSERT INTO samples (ts, panel_id, series_key, value)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (ts, panel_id, series_key) DO UPDATE SET value = excluded.value
            """,
            rows,
        )
    return len(rows)


def record_fetch_run(
    con: duckdb.DuckDBPyConnection,
    *,
    run_id: str,
    window_label: str,
    phase: str | None = None,
    window_start: datetime,
    window_end: datetime,
    step_seconds: int,
    started_at: datetime,
    finished_at: datetime,
    panel_count: int,
    sample_count: int,
    error_count: int,
    notes: str = "",
) -> None:
    if phase is None:
        head = (window_label or "").split("-", 1)[0]
        phase = head if head in {"trigger", "metric", "raw_log", "raw"} else None
    con.execute(
        """
        INSERT INTO fetch_runs
            (run_id, window_label, phase, window_start, window_end, step_seconds,
             started_at, finished_at, panel_count, sample_count, error_count, notes)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            run_id,
            window_label,
            phase,
            window_start,
            window_end,
            step_seconds,
            started_at,
            finished_at,
            panel_count,
            sample_count,
            error_count,
            notes,
        ],
    )


def count_samples_in_window(
    con: duckdb.DuckDBPyConnection, start: datetime, end: datetime
) -> int:
    return con.execute(
        "SELECT COUNT(*) FROM samples WHERE ts >= ? AND ts < ?",
        [start, end],
    ).fetchone()[0]
