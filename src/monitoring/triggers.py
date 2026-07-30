"""트리거 패널 식별 + spike 시점 추출 (Phase 1).

흐름:
  1. 발견된 패널 중 `trigger.panel_patterns` 에 매칭되는 것만 선별 (ERROR/WARN/5XX 등)
  2. 거친 step (예: 1h) 으로 빠르게 fetch
  3. samples 에서 spike 시점 (value >= threshold) 추출
  4. 인접 spike 들을 merge_gap 으로 합쳐 시간 윈도우 목록 생성
  5. spikes 테이블에 저장
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import duckdb

from .sources.base import PanelTarget


@dataclass(frozen=True)
class SpikeWindow:
    """raw 로그 fetch 대상 시간 구간 (인접 spike 합친 결과)."""

    start: datetime
    end: datetime
    spike_count: int
    sample_panel_ids: tuple[int, ...]


def select_trigger_panels(panels: list[PanelTarget], patterns: list[str]) -> list[PanelTarget]:
    compiled = [re.compile(p) for p in patterns]
    return [p for p in panels if any(c.search(p.panel_title) for c in compiled)]


def detect_spikes(
    con: duckdb.DuckDBPyConnection,
    *,
    window_start: datetime,
    window_end: datetime,
    threshold: float = 1.0,
    panel_ids: list[int] | None = None,
) -> list[tuple[datetime, int, str, float]]:
    """samples 에서 value >= threshold 인 시점 조회."""
    base = """
        SELECT ts, panel_id, series_key, value
        FROM samples
        WHERE ts >= ? AND ts < ? AND value >= ?
    """
    args = [window_start, window_end, threshold]
    if panel_ids:
        placeholders = ",".join(["?"] * len(panel_ids))
        base += f" AND panel_id IN ({placeholders})"
        args.extend(panel_ids)
    base += " ORDER BY ts"
    return con.execute(base, args).fetchall()


def detect_peak_spikes(
    con: duckdb.DuckDBPyConnection,
    *,
    window_start: datetime,
    window_end: datetime,
    panel_ids: list[int],
    p95_mult: float = 3.0,
    top_k: int = 8,
    min_floor: float = 1.0,
) -> list[tuple[datetime, int, str, float]]:
    """고볼륨 패널(WARN Log / 4XX)용 — 시리즈별 **피크 시간** 추출 (하이브리드).

    피크 = 다음 둘 중 하나 (사용자 정책: WARN/4XX 는 피크 시간대만, 단 그 시간대 로그는 전부):
      (1) value ≥ 평소(p95) × p95_mult  — 뾰족하게 튄 spike
      (2) 해당 시리즈 카운트 상위 top_k 시간 — 평탄하게 '계속 높은' 지속 고부하 커버
    (1)만 쓰면 User WARN 처럼 평탄-고부하(spike 아님) 시리즈가 0건으로 빠져 핵심 신호를 놓친다.
    그래서 항상 가장 바쁜 top_k 시간은 포함한다. p95 가 0 이면 min_floor 적용.
    """
    if not panel_ids:
        return []
    ph = ",".join(["?"] * len(panel_ids))
    sql = f"""
        WITH base AS (
            SELECT ts, panel_id, series_key, value
            FROM samples
            WHERE ts >= ? AND ts < ? AND panel_id IN ({ph}) AND value > 0
        ),
        stats AS (
            SELECT panel_id, series_key, quantile_cont(value, 0.95) AS p95 FROM base
            GROUP BY panel_id, series_key
        ),
        ranked AS (
            SELECT b.ts, b.panel_id, b.series_key, b.value,
                   ROW_NUMBER() OVER (PARTITION BY b.panel_id, b.series_key ORDER BY b.value DESC) AS rn
            FROM base b
        )
        SELECT r.ts, r.panel_id, r.series_key, r.value
        FROM ranked r JOIN stats st USING (panel_id, series_key)
        WHERE r.value >= GREATEST(COALESCE(st.p95, 0) * ?, ?)   -- (1) 뾰족한 spike
           OR r.rn <= ?                                          -- (2) 상위 top_k 지속 고부하
        ORDER BY r.ts
    """
    args = [window_start, window_end, *panel_ids, p95_mult, min_floor, top_k]
    return con.execute(sql, args).fetchall()


def merge_to_windows(
    spike_rows: list[tuple[datetime, int, str, float]],
    *,
    around_hours: int = 12,
    merge_gap_hours: int = 1,
) -> list[SpikeWindow]:
    """spike ts 들을 around_hours 기반으로 확장 후 merge_gap 안에 들면 합침."""
    if not spike_rows:
        return []
    around = timedelta(hours=around_hours)
    gap = timedelta(hours=merge_gap_hours)
    # (start, end, count, panel_ids)
    sorted_rows = sorted(spike_rows, key=lambda r: r[0])
    windows: list[SpikeWindow] = []
    cur_start = sorted_rows[0][0] - around
    cur_end = sorted_rows[0][0] + around
    cur_count = 1
    cur_panels = {sorted_rows[0][1]}
    for ts, panel_id, _series, _val in sorted_rows[1:]:
        expanded_start = ts - around
        expanded_end = ts + around
        if expanded_start <= cur_end + gap:
            cur_end = max(cur_end, expanded_end)
            cur_count += 1
            cur_panels.add(panel_id)
        else:
            windows.append(SpikeWindow(cur_start, cur_end, cur_count, tuple(sorted(cur_panels))))
            cur_start, cur_end = expanded_start, expanded_end
            cur_count = 1
            cur_panels = {panel_id}
    windows.append(SpikeWindow(cur_start, cur_end, cur_count, tuple(sorted(cur_panels))))
    return windows


def persist_spikes(
    con: duckdb.DuckDBPyConnection,
    spike_rows: list[tuple[datetime, int, str, float]],
    window_label: str,
) -> int:
    if not spike_rows:
        return 0
    # DuckDB 의 `executemany` 는 DML(INSERT ON CONFLICT / DELETE)에서 overlap 재수집처럼
    # 기존 테이블 row 와 충돌/중복 키가 배치에 섞이면 FatalException 으로 프로세스가 죽는 버그가 있다.
    # → executemany 를 아예 쓰지 않고, DataFrame register + set-based 단일 SQL 로 멱등 보장.
    # ① (ts, panel_id, series_key) dedup (배치 내 중복 제거 + ts 를 python datetime 으로 정규화)
    import pandas as pd
    dedup: dict[tuple, float] = {}
    for ts, panel_id, series_key, value in spike_rows:
        ts_norm = ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else ts
        dedup[(ts_norm, int(panel_id), series_key)] = value
    if not dedup:
        return 0
    df = pd.DataFrame(
        [(ts, pid, sk, v) for (ts, pid, sk), v in dedup.items()],
        columns=["ts", "panel_id", "series_key", "value"],
    )
    # ② 기존 충돌 키 set-based DELETE (EXISTS) → ③ set-based INSERT ... SELECT.
    #    둘 다 단일 SQL 이라 executemany 버그 회피. dedup 으로 df 내 PK 유일 보장.
    con.register("_new_spikes", df)
    try:
        con.execute(
            """
            DELETE FROM spikes s WHERE EXISTS (
                SELECT 1 FROM _new_spikes n
                WHERE n.ts = s.ts AND n.panel_id = s.panel_id AND n.series_key = s.series_key
            )
            """
        )
        con.execute(
            "INSERT INTO spikes (ts, panel_id, series_key, value, window_label) "
            "SELECT ts, panel_id, series_key, value, ? FROM _new_spikes",
            [window_label],
        )
    finally:
        con.unregister("_new_spikes")
    return len(df)
