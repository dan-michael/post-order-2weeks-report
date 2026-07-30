"""Phase 3: spike 시점 raw 로그 fetch.

흐름:
  1. spikes 테이블에서 (panel_id, ts) 들을 읽음
  2. 각 trigger panel 의 OpenSearch query 에서 인덱스 패턴을 자동 추출
  3. 인접 spike 들을 merge_gap 으로 합쳐 시간 윈도우 목록 생성
  4. 각 윈도우마다 OpenSearch _search 호출 → raw 로그 가져옴
  5. raw_logs 테이블에 저장
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any

import duckdb
from rich.console import Console

from .sources.opensearch import OpenSearchClient, OpenSearchError, RawLogRecord
from .triggers import SpikeWindow, merge_to_windows


INDEX_PATTERN_RE = re.compile(r"_index\s*:\s*(\S+)")
LEVEL_PATTERN_RE = re.compile(r"level\s*:\s*(\S+)", re.IGNORECASE)


def extract_index_pattern(query_string: str) -> str | None:
    """Grafana OpenSearch 쿼리에서 _index:<pattern> 추출."""
    m = INDEX_PATTERN_RE.search(query_string or "")
    if not m:
        return None
    return m.group(1).strip().strip('"').strip("'")


def extract_level(query_string: str) -> str | None:
    m = LEVEL_PATTERN_RE.search(query_string or "")
    if not m:
        return None
    return m.group(1).strip().strip('"').strip("'")


def backfill_truncated_flags(
    con: duckdb.DuckDBPyConnection,
    *,
    warn_size: int = 100,
    default_size: int = 500,
    console: Console | None = None,
) -> int:
    """raw_logs.truncated 플래그를 (panel, spike_ts) 윈도우 적재 건수 기준으로 재계산.

    왜 필요한가:
      OpenSearch fetch 시점에 `total_hits > len(records)` 로 truncated 를 마킹하지만,
      여러 fetch 경로(monitoring all / 부분 재수집)가 섞이거나 ON CONFLICT 갱신이 누락되면
      한도 도달 윈도우인데도 truncated 가 False 로 남는 사고가 반복됐다 (↑ 마커 누락).
      이 함수는 fetch 방식과 무관하게 "윈도우 적재 건수 >= size 한도" 면 truncated=TRUE 로 보정한다.
      한도 도달 = OpenSearch 에 더 있었을 가능성 = "이 숫자 이상" ↑ 경고가 맞다 (보수적).
      truncated 를 켜기만 하고 끄지 않으므로 안전 (멱등).

    WARN Log 패널은 warn_size, 그 외(ERROR/5XX/4XX/http)는 default_size 기준.
    """
    console = console or Console()
    ws = int(warn_size)
    ds = int(default_size)
    # WARN 패널
    con.execute(f"""
        UPDATE raw_logs SET truncated = TRUE
        WHERE (source_panel_id, spike_ts) IN (
            SELECT r.source_panel_id, r.spike_ts FROM raw_logs r
            JOIN panels p ON r.source_panel_id = p.panel_id
            WHERE p.title LIKE '%WARN Log%'
            GROUP BY r.source_panel_id, r.spike_ts HAVING COUNT(*) >= {ws}
        )
    """)
    # 그 외 (ERROR / 5XX / 4XX / http-status)
    con.execute(f"""
        UPDATE raw_logs SET truncated = TRUE
        WHERE (source_panel_id, spike_ts) IN (
            SELECT r.source_panel_id, r.spike_ts FROM raw_logs r
            JOIN panels p ON r.source_panel_id = p.panel_id
            WHERE p.title NOT LIKE '%WARN Log%'
            GROUP BY r.source_panel_id, r.spike_ts HAVING COUNT(*) >= {ds}
        )
    """)
    try:
        con.execute(f"""
            UPDATE raw_log_panel_links SET truncated = TRUE
            WHERE (source_panel_id, spike_ts) IN (
                SELECT l.source_panel_id, l.spike_ts FROM raw_log_panel_links l
                JOIN panels p ON l.source_panel_id = p.panel_id
                WHERE p.title LIKE '%WARN Log%'
                GROUP BY l.source_panel_id, l.spike_ts HAVING COUNT(*) >= {ws}
            )
        """)
        con.execute(f"""
            UPDATE raw_log_panel_links SET truncated = TRUE
            WHERE (source_panel_id, spike_ts) IN (
                SELECT l.source_panel_id, l.spike_ts FROM raw_log_panel_links l
                JOIN panels p ON l.source_panel_id = p.panel_id
                WHERE p.title NOT LIKE '%WARN Log%'
                GROUP BY l.source_panel_id, l.spike_ts HAVING COUNT(*) >= {ds}
            )
        """)
    except duckdb.CatalogException:
        pass
    n = con.execute("SELECT COUNT(*) FROM raw_logs WHERE truncated = TRUE").fetchone()[0]
    console.log(f"[cyan]truncated 백필[/] (WARN≥{ws} / 그외≥{ds}) → truncated=TRUE {n}건")
    return int(n)


def fetch_raw_for_windows(
    con: duckdb.DuckDBPyConnection,
    client: OpenSearchClient,
    *,
    around_hours: int = 12,
    merge_gap_hours: int = 1,
    size_per_window: int = 100,
    warn_around_hours: int | None = None,
    warn_merge_gap_hours: int | None = None,
    warn_size_per_window: int | None = None,
    exclude_index_patterns: list[str] | None = None,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
    console: Console | None = None,
) -> dict[str, int]:
    """spikes 테이블 기반 raw 로그 수집 후 raw_logs 테이블 적재.

    window_start/end 가 주어지면 그 분석 윈도우 안의 spike 만 대상 (대규모 누적 spike 재조회 차단).

    WARN Log 패널 (title 에 "WARN Log" 포함) 은 ERROR/5XX/4XX 보다 중요도 낮고 양이 많으므로
    warn_* 옵션이 주어지면 그 값으로 더 가볍게 fetch (큰 merge_gap, 좁은 around, 작은 size).
    None 이면 일반 옵션 그대로.
    """
    console = console or Console()

    # spike WHERE — 분석 윈도우가 주어졌으면 그 범위로 한정 (오래된 spike 재조회 방지).
    # window 가 +09:00 aware 면 KST naive 로 변환 (spikes.ts 는 KST naive).
    spike_where = ""
    spike_params: list = []
    if window_start is not None and window_end is not None:
        _ws = window_start.replace(tzinfo=None) if window_start.tzinfo else window_start
        _we = window_end.replace(tzinfo=None) if window_end.tzinfo else window_end
        spike_where = " AND ts >= ? AND ts <= ?"
        spike_params = [_ws, _we]

    # trigger panel 정보: id, title, query (인덱스 패턴 + level 추출용)
    panels_with_query = con.execute(
        f"""
        SELECT p.panel_id, p.title, p.target_raw
        FROM panels p
        WHERE p.panel_id IN (
            SELECT DISTINCT panel_id FROM spikes WHERE 1=1 {spike_where}
        )
        """,
        spike_params,
    ).fetchall()

    panel_info: dict[int, tuple[str, str | None, str | None]] = {}
    for panel_id, title, target_raw_json in panels_with_query:
        try:
            parsed = json.loads(target_raw_json)
        except Exception:
            continue
        # panels.target_raw 는 list-of-targets (2026-05-27 normalization) 또는 legacy dict.
        # multi-target panel 도 안전하게 처리: OpenSearch 쿼리가 있는 첫 target 의 _index/level 사용.
        targets = parsed if isinstance(parsed, list) else [parsed]
        idx_pat = lvl = None
        for t in targets:
            if not isinstance(t, dict):
                continue
            q = t.get("query") or ""
            cand_idx = extract_index_pattern(q)
            if cand_idx:
                idx_pat = cand_idx
                lvl = extract_level(q)
                break
        panel_info[panel_id] = (title, idx_pat, lvl)

    if not panel_info:
        console.log("[yellow]적재된 spike 없음 — Phase 1 먼저 실행")
        return {"windows": 0, "logs": 0}

    exclude_res = [re.compile(p) for p in (exclude_index_patterns or [])]

    total_logs = 0
    total_windows = 0
    errors = 0
    skipped = 0

    for panel_id, (title, index_pattern, level) in panel_info.items():
        if not index_pattern:
            console.log(f"[yellow]panel {panel_id} {title}: 인덱스 패턴 추출 실패")
            continue

        # 제외 매칭
        if any(r.search(index_pattern) for r in exclude_res):
            skipped += 1
            console.log(f"[yellow]panel {panel_id} {title}: 인덱스 '{index_pattern}' exclude → skip")
            continue

        # 이 panel 의 spike ts 들 — 분석 윈도우 안만
        spike_rows = con.execute(
            f"""
            SELECT ts, panel_id, series_key, value
            FROM spikes
            WHERE panel_id = ? {spike_where}
            ORDER BY ts
            """,
            [panel_id, *spike_params],
        ).fetchall()
        if not spike_rows:
            continue

        # WARN Log 패널은 더 가벼운 정책 적용 (양 많고 중요도 낮음)
        is_warn = "WARN Log" in title
        _ah = (warn_around_hours if (is_warn and warn_around_hours is not None) else around_hours)
        _mg = (warn_merge_gap_hours if (is_warn and warn_merge_gap_hours is not None) else merge_gap_hours)
        _size = (warn_size_per_window if (is_warn and warn_size_per_window is not None) else size_per_window)

        windows = merge_to_windows(
            spike_rows,
            around_hours=_ah,
            merge_gap_hours=_mg,
        )
        total_windows += len(windows)
        policy = "WARN(가벼움)" if is_warn else "ERROR/5XX(정밀)"
        console.log(
            f"[cyan]panel {panel_id}[/] {title} — spike {len(spike_rows)}건 → 윈도우 {len(windows)}개 "
            f"/ 인덱스 {index_pattern} / {policy} (merge={_mg}h around=±{_ah}h size={_size})"
        )

        for win in windows:
            try:
                records, total_hits = client.fetch_raw_logs(
                    index_pattern=index_pattern,
                    start=win.start,
                    end=win.end,
                    query_string=f"level:{level}" if level else None,
                    size=_size,
                )
            except OpenSearchError as e:
                console.log(f"[red]panel {panel_id} {win.start:%m-%d %H:%M}: {e}")
                errors += 1
                continue

            # OpenSearch 가 매치한 총 건수가 size 한도(panel 별 _size)보다 크면 잘린 상태.
            # 이 윈도우의 모든 row 에 truncated=True 마킹 → 카드 표시에 ↑ 사용.
            truncated = total_hits > len(records)
            if truncated:
                console.log(
                    f"[yellow]  panel {panel_id} {win.start:%m-%d %H:%M}~{win.end:%H:%M}: "
                    f"매치 {total_hits}건 중 {len(records)}건만 적재 (size={_size})[/]"
                )
            inserted = persist_raw_logs(
                con, records, source_panel_id=panel_id, spike_ts=win.start,
                truncated=truncated,
            )
            total_logs += inserted

    console.log(
        f"[green]raw 로그 적재[/] windows={total_windows} logs={total_logs} "
        f"errors={errors} skipped={skipped}"
    )
    return {"windows": total_windows, "logs": total_logs, "errors": errors, "skipped": skipped}


# ─── HTTP 5XX/4XX 패널 → OpenSearch 서비스 인덱스 매핑 ───
# 5XX/4XX 카운트 패널은 CloudWatch ALB 메트릭이라 raw 응답이 안 들어옴.
# 같은 서비스의 backend-{service}-service-* 인덱스에 response.status_code 필터로 별도 fetch.
_HTTP_PANEL_PREFIX_MAP: dict[str, str] = {
    "Order Worker":       "backend-order-worker-service",
    "Order API":          "backend-order-service",
    "User Worker":        "backend-user-worker-service",
    "User API":           "backend-user-service",
    "Crm Worker":         "backend-crm-worker-service",
    "Braze":              "backend-braze-service",
    "Coupon":             "backend-coupon-service",
    # ⚠️ Grafana 패널 제목 오타 대응 — "Coupo API 5XX"(n 누락) 가 실제 대시보드에 존재.
    #    매핑이 없으면 'prefix 추정 실패 → skip' 으로 5XX raw 로그가 통째 누락된다 (2026-07-22 확인).
    "Coupo":              "backend-coupon-service",
    "Node Mobile Worker": "backend-mobile-worker-service",
    "Node Mobile":        "backend-mobile-service",
    # fallback: 예전/축약 제목 호환. 구체 prefix 들보다 뒤에 있어야 한다.
    "Order":              "backend-order-service",
    "User":               "backend-user-service",
    "Crm":                "backend-crm-worker-service",
}


def _infer_service_prefix_from_title(title: str) -> str | None:
    """panel title 의 prefix → backend-{service}-service 인덱스 prefix.

    예: "User API 5XX" → "backend-user-service"
    매핑 없는 도메인은 None (skip).
    """
    if not title:
        return None
    for prefix, svc in _HTTP_PANEL_PREFIX_MAP.items():
        if title.startswith(prefix + " "):
            return svc
    return None


def fetch_http_status_for_panels(
    con: duckdb.DuckDBPyConnection,
    client: OpenSearchClient,
    *,
    window_start: datetime,
    window_end: datetime,
    size_per_panel: int = 500,
    exclude_index_patterns: list[str] | None = None,
    console: Console | None = None,
) -> dict[str, int]:
    """5XX/4XX 패널들에 대해 response.status_code 필터로 OpenSearch raw 응답 별도 fetch.

    CloudWatch 메트릭 패널이 카운터만 보여주는 한계 해결.
    panel title 매칭: "<도메인> API (5XX|4XX)" 패턴.
    적재: category_sig = 'http-5xx-response' / 'http-4xx-response', spike_ts = window_start.
    분석 윈도우 전체를 한 윈도우로 fetch (spike 잡지 않고 응답코드 자체로 raw 모음).
    """
    console = console or Console()
    exclude_res = [re.compile(p) for p in (exclude_index_patterns or [])]

    # 5XX/4XX 패널만 추출
    panels_rows = con.execute(
        "SELECT panel_id, title FROM panels WHERE regexp_matches(title, '(5XX|4XX)$')"
    ).fetchall()
    if not panels_rows:
        console.log("[dim]HTTP 5XX/4XX 패널 없음 — skip")
        return {"panels": 0, "logs": 0}

    total_logs = 0
    fetched_panels = 0
    skipped_panels = 0
    truncated_windows = 0

    for panel_id, title in panels_rows:
        svc_prefix = _infer_service_prefix_from_title(title)
        if not svc_prefix:
            console.log(f"[yellow]panel {panel_id} {title}: 서비스 prefix 추정 실패 — skip")
            continue
        # exclude 매칭
        if any(r.search(svc_prefix) for r in exclude_res):
            console.log(f"[yellow]panel {panel_id} {title}: {svc_prefix} exclude → skip")
            skipped_panels += 1
            continue
        index_pattern = svc_prefix + "-*"
        # 5XX or 4XX
        is_5xx = "5XX" in title
        status_gte, status_lt = (500, 600) if is_5xx else (400, 500)
        cat_sig = "http-5xx-response" if is_5xx else "http-4xx-response"

        try:
            records, total_hits = client.fetch_status_code_logs(
                index_pattern=index_pattern,
                start=window_start, end=window_end,
                status_gte=status_gte, status_lt=status_lt,
                size=size_per_panel,
            )
        except OpenSearchError as e:
            console.log(f"[red]panel {panel_id} {title}: {e}")
            continue

        truncated = total_hits > len(records)
        if truncated:
            console.log(
                f"[yellow]  panel {panel_id} {title}: {status_gte}-{status_lt-1} 매치 {total_hits}건 중 {len(records)}건만 적재 (size limit)"
            )
            truncated_windows += 1

        # category_sig 강제 (extract_trace_id 는 그대로 작동, categorize 결과 무시)
        inserted = _persist_http_status_logs(
            con, records, source_panel_id=panel_id,
            spike_ts=window_start, truncated=truncated, category_sig=cat_sig,
        )
        total_logs += inserted
        fetched_panels += 1
        console.log(
            f"[cyan]  panel {panel_id} {title}: 인덱스 {index_pattern} | {status_gte}-{status_lt-1} → {len(records)}건 적재 (total={total_hits})"
        )

    console.log(
        f"[green]HTTP status fetch[/] panels={fetched_panels} logs={total_logs} "
        f"truncated_windows={truncated_windows} skipped={skipped_panels}"
    )
    return {"panels": fetched_panels, "logs": total_logs,
            "truncated_windows": truncated_windows, "skipped": skipped_panels}


def fetch_trace_details_for_critical_panels(
    con: duckdb.DuckDBPyConnection,
    client: OpenSearchClient,
    *,
    window_start: datetime,
    window_end: datetime,
    around_hours: int = 6,
    # ERROR/5XX 는 저볼륨(윈도우당 수십 건)이라 카테고리당 2건만 deep fetch 하면
    # upstream(외부 호출 대상)이 stack 에만 남는 케이스를 대부분 놓친다.
    # 실제 사례: external-5xx-response 9건 중 3건만 stack 확보 → BFF 외 user 서비스 실패 2건 누락.
    # 전량 커버가 가능하도록 상향. (2026-07-24)
    max_traces_per_category: int = 25,
    size_per_trace: int = 50,
    exclude_index_patterns: list[str] | None = None,
    console: Console | None = None,
) -> dict[str, int]:
    """5XX/ERROR Log 패널의 카테고리별 대표 trace 를 깊이 분석 (deep search).

    절차:
      1) cur 윈도우 안 raw_logs 에서 panel 별·category_sig 별 대표 trace_id 추출 (max_traces_per_category)
      2) panel title → 서비스 인덱스 추정 (backend-{svc}-service-*)
      3) trace_id 별 OpenSearch fetch — 그 trace 의 모든 로그 (around_hours 범위)
      4) trace_details 테이블에 시간순 적재

    대상 패널: 4개 도메인(Order/User/Crm/Coupon) 의 ERROR Log + 5XX (Node Mobile 제외 — exclude).
    사용처: monitoring-diagnose 스킬 — sub-agent 가 trace 별 logger/exception/메시지 흐름을 보고 코드 매칭.
    """
    console = console or Console()
    exclude_res = [re.compile(p) for p in (exclude_index_patterns or [])]

    # 대상 패널: ERROR Log + 5XX
    panels_rows = con.execute("""
        SELECT panel_id, title FROM panels
        WHERE regexp_matches(title, '(ERROR Log| 5XX)$')
        ORDER BY panel_id
    """).fetchall()
    if not panels_rows:
        return {"panels": 0, "traces": 0, "logs": 0}

    total_traces = 0
    total_logs = 0
    fetched_panels = 0

    _ws = window_start.replace(tzinfo=None) if window_start.tzinfo else window_start
    _we = window_end.replace(tzinfo=None) if window_end.tzinfo else window_end

    for panel_id, title in panels_rows:
        svc_prefix = _infer_service_prefix_from_title(title)
        if not svc_prefix:
            continue
        if any(r.search(svc_prefix) for r in exclude_res):
            console.log(f"[yellow]  panel {panel_id} {title}: {svc_prefix} exclude → skip")
            continue
        index_pattern = svc_prefix + "-*"

        # 카테고리별 대표 trace_id 추출 (cur 윈도우 안, trace_id 채워진 row 중).
        # bridge table 이 있으면 패널 다대다 귀속을 기준으로 보고, 구 DB 는 raw_logs.source_panel_id 로 fallback.
        try:
            rows = con.execute(f"""
                WITH linked AS (
                    SELECT COALESCE(l.category_sig, r.category_sig) AS category_sig,
                           r.trace_id,
                           r.ts
                    FROM raw_logs r
                    JOIN raw_log_panel_links l
                      ON l.log_index = r.log_index AND l.log_id = r.log_id
                    WHERE l.source_panel_id = ? AND r.ts >= ? AND r.ts <= ?
                      AND r.trace_id IS NOT NULL AND r.trace_id != ''
                ),
                ranked AS (
                    SELECT category_sig, trace_id, ts,
                           ROW_NUMBER() OVER (PARTITION BY category_sig ORDER BY ts DESC) AS rn
                    FROM linked
                )
                SELECT category_sig, trace_id, ts FROM ranked
                WHERE rn <= {int(max_traces_per_category)}
                ORDER BY category_sig, ts DESC
            """, [panel_id, _ws, _we]).fetchall()
        except duckdb.CatalogException:
            rows = con.execute(f"""
                WITH ranked AS (
                    SELECT category_sig, trace_id, ts,
                           ROW_NUMBER() OVER (PARTITION BY category_sig ORDER BY ts DESC) AS rn
                    FROM raw_logs
                    WHERE source_panel_id = ? AND ts >= ? AND ts <= ?
                      AND trace_id IS NOT NULL AND trace_id != ''
                )
                SELECT category_sig, trace_id, ts FROM ranked
                WHERE rn <= {int(max_traces_per_category)}
                ORDER BY category_sig, ts DESC
            """, [panel_id, _ws, _we]).fetchall()
        if not rows:
            continue

        console.log(f"[cyan]  panel {panel_id} {title}: 대표 trace {len(rows)}건 deep fetch")
        delta = timedelta(hours=around_hours)
        for cat_sig, trace_id, trace_ts in rows:
            # trace ts ±around_hours 윈도우로 fetch (시간 좁히면 더 빠르고 정확)
            t_start = trace_ts - delta
            t_end = trace_ts + delta
            try:
                records = client.fetch_trace_id_logs(
                    index_pattern=index_pattern, trace_id=trace_id,
                    start=t_start, end=t_end, size=size_per_trace,
                )
            except OpenSearchError as e:
                console.log(f"[red]    trace {trace_id[:8]}...: {e}")
                continue
            if not records:
                continue
            inserted = _persist_trace_details(
                con, records, panel_id=panel_id,
                trace_id=trace_id, category_sig=cat_sig,
            )
            total_logs += inserted
            total_traces += 1
        fetched_panels += 1

    console.log(
        f"[green]trace_details deep fetch[/] panels={fetched_panels} traces={total_traces} logs={total_logs}"
    )
    return {"panels": fetched_panels, "traces": total_traces, "logs": total_logs}


def _persist_trace_details(
    con: duckdb.DuckDBPyConnection,
    records: list[RawLogRecord],
    *,
    panel_id: int,
    trace_id: str,
    category_sig: str,
) -> int:
    if not records:
        return 0
    from .time_utils import kst_now_naive
    fetched = kst_now_naive()
    rows = []
    for seq, r in enumerate(records):
        keep_fields = {k: v for k, v in r.fields.items() if k not in ("@timestamp", "level", "message", "stack_trace")}
        cleaned = {}
        for k, v in keep_fields.items():
            cleaned[k] = (v[:300] + "...[t]") if (isinstance(v, str) and len(v) > 300) else v
        try:
            fields_json = json.dumps(cleaned, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            fields_json = "{}"
        if len(fields_json) > 5000:
            fields_json = json.dumps({"_truncated": True, "_size": len(fields_json)})
        logger = r.fields.get("logger_name") or ""
        stack = (r.fields.get("stack_trace") or "")[:1000]
        rows.append([
            trace_id, panel_id, category_sig, seq, r.ts,
            r.log_index, r.log_id, r.level, logger,
            (r.message or "")[:500], stack, fields_json, fetched,
        ])
    con.executemany(
        """
        INSERT INTO trace_details (trace_id, source_panel_id, category_sig, log_seq, ts,
                                   log_index, log_id, level, logger, message, stack_trace, fields, fetched_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (trace_id, log_seq) DO UPDATE SET
            ts = excluded.ts, level = excluded.level, logger = excluded.logger,
            message = excluded.message, stack_trace = excluded.stack_trace,
            fields = excluded.fields, fetched_at = excluded.fetched_at
        """,
        rows,
    )
    return len(rows)


def _upsert_raw_log_panel_links(
    con: duckdb.DuckDBPyConnection,
    rows: list[list[Any]],
) -> None:
    """raw_logs 물리 row 와 별도로 panel 귀속을 누적한다.

    rows 는 raw_logs INSERT 와 같은 column order:
    ts, spike_ts, source_panel_id, log_index, log_id, level, message,
    fields, trace_id, category_sig, truncated
    """
    if not rows:
        return
    link_rows = [
        [r[2], r[3], r[4], r[1], r[9], r[10]]
        for r in rows
        if r[2] is not None and r[3] and r[4]
    ]
    if not link_rows:
        return
    try:
        con.executemany(
            """
            INSERT INTO raw_log_panel_links
                (source_panel_id, log_index, log_id, spike_ts, category_sig, truncated)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (source_panel_id, log_index, log_id) DO UPDATE SET
                spike_ts = COALESCE(excluded.spike_ts, raw_log_panel_links.spike_ts),
                category_sig = COALESCE(excluded.category_sig, raw_log_panel_links.category_sig),
                truncated = COALESCE(raw_log_panel_links.truncated, FALSE)
                            OR COALESCE(excluded.truncated, FALSE)
            """,
            link_rows,
        )
    except duckdb.CatalogException:
        # 기존 DB 에 bridge table 이 아직 없을 때의 하위호환. 다음 schema.migrate 후부터 사용된다.
        return


def _persist_http_status_logs(
    con: duckdb.DuckDBPyConnection,
    records: list[RawLogRecord],
    *,
    source_panel_id: int,
    spike_ts: datetime,
    truncated: bool,
    category_sig: str,
) -> int:
    """fetch_http_status_for_panels 전용 persist — 5xx 는 error_message 패턴으로 세부 분류.

    5xx 응답 로그의 message 에는 `error_message=...` 필드가 들어있어 (CircuitBreaker OPEN,
    TimeoutException, UnknownHostException 등) ERROR Log 와 동일하게 categorize() 로 세부
    카테고리(circuit-breaker-open/webclient-timeout/dns-resolution-fail 등) 분류가 가능하다.
    분류 실패 시 fallback 으로 넘어온 category_sig(http-5xx-response/http-4xx-response) 사용.
    → 5xx 카드도 ERROR Log 처럼 원인별 breakdown 표가 나온다.
    """
    if not records:
        return 0
    from .sources.tempo import extract_trace_id, categorize
    is_5xx = category_sig == "http-5xx-response"
    rows = []
    for r in records:
        keep_fields = {k: v for k, v in r.fields.items() if k not in ("@timestamp", "level", "message")}
        cleaned: dict[str, Any] = {}
        for k, v in keep_fields.items():
            cleaned[k] = (v[:500] + "...[truncated]") if (isinstance(v, str) and len(v) > 500) else v
        try:
            fields_json = json.dumps(cleaned, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            fields_json = "{}"
        if len(fields_json) > 10000:
            fields_json = json.dumps({"_truncated": True, "_size": len(fields_json)})
        trace_id = extract_trace_id(cleaned)
        # 5xx 는 error_message 추출 후 세부 카테고리 분류 (4xx 는 클라이언트 오류라 fallback 유지)
        row_cat = category_sig
        if is_5xx:
            _msg = r.message or ""
            _m = re.search(r"error_message=(.+)$", _msg)
            _err = _m.group(1) if _m else _msg
            _detail = categorize(_err) if _err else "other"
            # categorize 결과가 의미있는 카테고리면 사용, 'other' 면 http-5xx-response fallback
            row_cat = _detail if _detail and _detail != "other" else category_sig
        rows.append([
            r.ts, spike_ts, source_panel_id, r.log_index, r.log_id, r.level,
            r.message[:1000] if r.message else None,
            fields_json, trace_id, row_cat, truncated,
        ])
    con.executemany(
        """
        INSERT INTO raw_logs (ts, spike_ts, source_panel_id, log_index, log_id,
                              level, message, fields, trace_id, category_sig, truncated)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (log_index, log_id) DO UPDATE SET
            truncated = COALESCE(raw_logs.truncated, FALSE) OR COALESCE(excluded.truncated, FALSE),
            category_sig = COALESCE(excluded.category_sig, raw_logs.category_sig)
        """,
        rows,
    )
    _upsert_raw_log_panel_links(con, rows)
    return len(rows)


def persist_raw_logs(
    con: duckdb.DuckDBPyConnection,
    records: list[RawLogRecord],
    *,
    source_panel_id: int,
    spike_ts: datetime,
    truncated: bool = False,
) -> int:
    if not records:
        return 0
    rows = []
    for r in records:
        # @timestamp, level, message, stack_trace 등은 별도 컬럼, 나머지는 fields JSON
        keep_fields = {
            k: v for k, v in r.fields.items()
            if k not in ("@timestamp", "level", "message")
        }
        # 긴 string 값 먼저 자르고 직렬화 → 유효한 JSON 유지
        cleaned: dict[str, Any] = {}
        for k, v in keep_fields.items():
            if isinstance(v, str) and len(v) > 500:
                cleaned[k] = v[:500] + "...[truncated]"
            else:
                cleaned[k] = v
        try:
            fields_json = json.dumps(cleaned, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            fields_json = "{}"
        # 최후 안전 cap — 매우 큰 nested object 도 차단
        if len(fields_json) > 10000:
            fields_json = json.dumps({"_truncated": True, "_size": len(fields_json)})
        # trace_id 와 category_sig 추출 — 리포트 카드의 breakdown 표와 진단 prompt 의 필수 컬럼.
        # 이전엔 INSERT 에서 빠져서 모두 NULL 로 적재됐고, 결과 breakdown 이 'other' 한 줄로 뭉뚱그려졌음.
        from .sources.tempo import extract_trace_id, categorize
        trace_id = extract_trace_id(cleaned)
        # message 가 너무 짧으면 (BusinessException(module), Exception 등 placeholder) stack_trace 도 함께 분류 입력으로.
        # GlobalExceptionHandler 가 짧은 메시지만 남기고 실제 원인이 stack 에 있는 케이스가 많음.
        _msg = r.message or ""
        _stack = cleaned.get("stack_trace") or ""
        msg_for_cat = f"{_msg} {_stack[:500]}" if (_stack and len(_msg) < 50) else _msg
        category_sig = categorize(msg_for_cat)
        rows.append(
            [
                r.ts,
                spike_ts,
                source_panel_id,
                r.log_index,
                r.log_id,
                r.level,
                r.message[:1000] if r.message else None,
                fields_json,
                trace_id,
                category_sig,
                truncated,
            ]
        )
    # truncated 만 OR 로 갱신 (한 번이라도 True 였으면 유지). 다른 컬럼은 보존.
    # 이전엔 DO NOTHING 이라 size 변경 후 재 fetch 시 truncated 마킹이 누락되는 버그 있었음.
    con.executemany(
        """
        INSERT INTO raw_logs (ts, spike_ts, source_panel_id, log_index, log_id,
                              level, message, fields, trace_id, category_sig, truncated)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (log_index, log_id) DO UPDATE SET
            truncated = COALESCE(raw_logs.truncated, FALSE) OR COALESCE(excluded.truncated, FALSE)
        """,
        rows,
    )
    _upsert_raw_log_panel_links(con, rows)
    return len(rows)
