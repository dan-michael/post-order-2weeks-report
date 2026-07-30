"""DuckDB 스키마 정의 및 마이그레이션.

테이블 구성 (모두 KST naive datetime 기준):
  schema_meta — 스키마 버전 추적
  panels    — 대시보드 패널 메타데이터 (제목·타입·데이터소스·row 그룹)
  series    — 패널 내 개별 시리즈 (label 조합으로 식별)
  samples   — 실제 시계열 데이터 포인트
  spikes    — Phase 2 결과: spike (이상치) 시점
  raw_logs  — Phase 3 결과: spike 시점의 raw OpenSearch 로그
  raw_log_panel_links — raw 로그 ↔ 관련 패널 다대다 연결
  traces    — Tempo trace 압축 캐시 (영구 — 같은 trace_id 는 한 번만 fetch)
  deploys   — git PR merge 이벤트 (배포 시각 vline + 변경 요약)
  fetch_runs — 수집 이력 (디버깅·멱등성)

설계 원칙:
  - PK 로 멱등성 보장 (INSERT OR REPLACE 으로 재실행 안전)
  - 초기 스키마에 모든 컬럼 포함, 호환 가능한 신규 컬럼/테이블은 migrate() 로 멱등 추가
  - 인덱스는 PK 외에 자주 조회되는 (panel_id, ts) / (repo, ts) 패턴에 명시
"""

from __future__ import annotations

from pathlib import Path

import duckdb


SCHEMA_VERSION = 3


# 각 테이블에 반드시 존재해야 할 컬럼 목록.
# CREATE TABLE IF NOT EXISTS 만으론 기존 테이블의 컬럼 누락을 감지할 수 없으므로,
# migrate() 가 이 매트릭스를 기준으로 information_schema 와 대조 → 누락 컬럼을 ALTER ADD.
# 다음 스키마 변경 시 여기에 컬럼 등록 → DDL/마이그레이션 누락 여부 자동 감지.
EXPECTED_COLUMNS: dict[str, list[str]] = {
    "schema_meta": ["version", "applied_at"],
    "panels": [
        "panel_id", "title", "panel_type", "datasource_type", "datasource_uid",
        "category", "target_raw", "fetched_at", "display_order", "row_title",
    ],
    "series": ["panel_id", "series_key", "labels", "first_seen", "last_seen"],
    "samples": ["ts", "panel_id", "series_key", "value"],
    "spikes": ["ts", "panel_id", "series_key", "value", "window_label"],
    "raw_logs": [
        "ts", "spike_ts", "source_panel_id", "log_index", "log_id",
        "level", "message", "fields", "trace_id", "category_sig", "truncated",
    ],
    "raw_log_panel_links": [
        "source_panel_id", "log_index", "log_id", "spike_ts", "category_sig", "truncated",
    ],
    "traces": [
        "trace_id", "fetched_at", "root_service", "root_span_name",
        "root_duration_ms", "has_error", "span_count", "service_count", "summary",
    ],
    "trace_details": [
        "trace_id", "source_panel_id", "category_sig", "log_seq", "ts",
        "log_index", "log_id", "level", "logger", "message", "stack_trace",
        "fields", "fetched_at",
    ],
    "deploys": [
        "repo", "ts", "sha", "pr_number", "branch", "author",
        "title", "body", "description",
    ],
    "fetch_runs": [
        "run_id", "window_label", "phase", "window_start", "window_end",
        "step_seconds", "started_at", "finished_at",
        "panel_count", "sample_count", "error_count", "notes",
    ],
}


DDL_STATEMENTS: list[str] = [
    # ────────── 메타 ──────────
    """
    CREATE TABLE IF NOT EXISTS schema_meta (
        version INTEGER PRIMARY KEY,
        applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,

    # ────────── panels ──────────
    """
    CREATE TABLE IF NOT EXISTS panels (
        panel_id        INTEGER PRIMARY KEY,
        title           VARCHAR NOT NULL,
        panel_type      VARCHAR,             -- timeseries / stat / table
        datasource_type VARCHAR,             -- cloudwatch / prometheus / grafana-opensearch-datasource
        datasource_uid  VARCHAR,
        category        VARCHAR,             -- 휴리스틱 분류 (Order / User / Kafka …) — 사용 시 채움
        target_raw      JSON,                -- 원본 target 정의 (변경 추적)
        fetched_at      TIMESTAMP,           -- 메타데이터 마지막 갱신
        display_order   INTEGER,             -- Grafana dashboard JSON walk 순서 (시각 순서 보존)
        row_title       VARCHAR              -- Grafana row 섹션 제목 (📊 Order 등)
    )
    """,

    # ────────── series ──────────
    """
    CREATE TABLE IF NOT EXISTS series (
        panel_id        INTEGER NOT NULL,
        series_key      VARCHAR NOT NULL,    -- label 조합을 정렬·직렬화한 안정 키
        labels          JSON,                -- {"ServiceName": "...", ...}
        first_seen      TIMESTAMP,
        last_seen       TIMESTAMP,
        PRIMARY KEY (panel_id, series_key)
    )
    """,

    # ────────── samples ──────────
    """
    CREATE TABLE IF NOT EXISTS samples (
        ts              TIMESTAMP NOT NULL,
        panel_id        INTEGER NOT NULL,
        series_key      VARCHAR NOT NULL,
        value           DOUBLE,
        PRIMARY KEY (ts, panel_id, series_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_samples_panel_ts ON samples (panel_id, ts)",
    "CREATE INDEX IF NOT EXISTS idx_samples_ts ON samples (ts)",

    # ────────── spikes ──────────
    """
    CREATE TABLE IF NOT EXISTS spikes (
        ts              TIMESTAMP NOT NULL,
        panel_id        INTEGER NOT NULL,
        series_key      VARCHAR NOT NULL,
        value           DOUBLE,
        window_label    VARCHAR,             -- "current" / "previous"
        PRIMARY KEY (ts, panel_id, series_key)
    )
    """,
    # ⚠️ spikes 에는 secondary 인덱스를 두지 않는다.
    # persist_spikes 는 overlap 재수집 시 set-based DELETE-then-INSERT 로 멱등 적재하는데,
    # DuckDB 는 secondary 인덱스가 있는 테이블에서 DELETE 시 인덱스-테이블 불일치
    # ("Failed to delete all rows from index") FatalException 으로 죽는 버그가 있다.
    # spikes 는 수천 건 규모라 PK(ts,panel_id,series_key) ART 만으로 조회 충분 → secondary 제거.

    # ────────── raw_logs ──────────
    """
    CREATE TABLE IF NOT EXISTS raw_logs (
        ts              TIMESTAMP NOT NULL,
        spike_ts        TIMESTAMP,           -- spike 컨텍스트로 fetch 된 경우 매핑 ts (없으면 NULL)
        source_panel_id INTEGER,             -- 트리거 패널 id (e.g., 14 = Order API WARN Log)
        log_index       VARCHAR NOT NULL,    -- OpenSearch 인덱스 (e.g., backend-order-service-2026-w21)
        log_id          VARCHAR NOT NULL,    -- _id
        level           VARCHAR,             -- INFO/WARN/ERROR
        message         VARCHAR,             -- 메시지 본문
        fields          JSON,                -- 기타 필드 (logger, stack, url, ecs_task_arn …)
        trace_id        VARCHAR,             -- fields.trace_id 캐시 (빠른 매핑용)
        category_sig    VARCHAR,             -- 메시지 패턴 카테고리 (hikari-pool-timeout 등)
        truncated       BOOLEAN DEFAULT FALSE,  -- 이 row 가 속한 spike 윈도우가 size limit 으로 잘렸는지
        PRIMARY KEY (log_index, log_id)
    )
    """,
    # 기존 DB 에 truncated 컬럼이 없는 경우 자동 ALTER (멱등)
    "ALTER TABLE raw_logs ADD COLUMN IF NOT EXISTS truncated BOOLEAN DEFAULT FALSE",
    "CREATE INDEX IF NOT EXISTS idx_raw_logs_panel_ts ON raw_logs (source_panel_id, ts)",
    "CREATE INDEX IF NOT EXISTS idx_raw_logs_spike ON raw_logs (spike_ts)",
    "CREATE INDEX IF NOT EXISTS idx_raw_logs_trace ON raw_logs (trace_id)",
    "CREATE INDEX IF NOT EXISTS idx_raw_logs_category ON raw_logs (source_panel_id, category_sig)",

    # 같은 OpenSearch document 는 ERROR Log, 5XX, 4XX 같은 여러 패널에서 동시에 의미가 있다.
    # raw_logs 는 물리 로그 1건만 저장하고, 패널 귀속은 이 bridge table 에 누적한다.
    """
    CREATE TABLE IF NOT EXISTS raw_log_panel_links (
        source_panel_id INTEGER NOT NULL,
        log_index       VARCHAR NOT NULL,
        log_id          VARCHAR NOT NULL,
        spike_ts        TIMESTAMP,
        category_sig    VARCHAR,
        truncated       BOOLEAN DEFAULT FALSE,
        PRIMARY KEY (source_panel_id, log_index, log_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_raw_log_links_panel ON raw_log_panel_links (source_panel_id)",
    "CREATE INDEX IF NOT EXISTS idx_raw_log_links_log ON raw_log_panel_links (log_index, log_id)",
    """
    INSERT OR IGNORE INTO raw_log_panel_links
        (source_panel_id, log_index, log_id, spike_ts, category_sig, truncated)
    SELECT source_panel_id, log_index, log_id, spike_ts, category_sig, COALESCE(truncated, FALSE)
    FROM raw_logs
    WHERE source_panel_id IS NOT NULL
    """,

    # ────────── trace_details ──────────
    # 5XX/ERROR Log 진단 시 대표 trace_id 별 OpenSearch deep search 결과.
    # 한 trace 의 시간순 로그 전체 — 어느 logger·exception·메시지인지 추적용.
    # category_sig 별 1~2건 대표 trace 만 적재 (전체 trace 적재는 비용 큼).
    """
    CREATE TABLE IF NOT EXISTS trace_details (
        trace_id        VARCHAR NOT NULL,
        source_panel_id INTEGER,             -- 어느 패널의 대표 trace 인지
        category_sig    VARCHAR,             -- raw_logs 의 카테고리 (대표 trace 의 카테고리)
        log_seq         INTEGER NOT NULL,    -- trace 안의 순서 (시간순)
        ts              TIMESTAMP NOT NULL,
        log_index       VARCHAR,
        log_id          VARCHAR,
        level           VARCHAR,
        logger          VARCHAR,             -- json_extract logger_name (빠른 조회)
        message         VARCHAR,
        stack_trace     VARCHAR,             -- 첫 1000자
        fields          JSON,                -- 나머지 (url, http_method 등)
        fetched_at      TIMESTAMP,
        PRIMARY KEY (trace_id, log_seq)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_trace_details_panel ON trace_details (source_panel_id, category_sig)",
    "CREATE INDEX IF NOT EXISTS idx_trace_details_logger ON trace_details (logger)",

    # ────────── traces ──────────
    # 같은 trace_id 는 결정론적 → 한번만 fetch + 압축 후 영구 캐시.
    """
    CREATE TABLE IF NOT EXISTS traces (
        trace_id          VARCHAR PRIMARY KEY,
        fetched_at        TIMESTAMP,         -- KST
        root_service      VARCHAR,
        root_span_name    VARCHAR,
        root_duration_ms  DOUBLE,
        has_error         BOOLEAN,
        span_count        INTEGER,
        service_count     INTEGER,
        summary           JSON               -- 압축된 span breakdown
    )
    """,

    # ────────── deploys ──────────
    # git log first-parent 로 수집한 PR merge 이벤트. 차트 vline + 변경 요약 표시용.
    """
    CREATE TABLE IF NOT EXISTS deploys (
        repo            VARCHAR NOT NULL,
        ts              TIMESTAMP NOT NULL,  -- merge 시각 (KST naive)
        sha             VARCHAR NOT NULL,
        pr_number       INTEGER,
        branch          VARCHAR,
        author          VARCHAR,
        title           VARCHAR,             -- PR 제목
        body            VARCHAR,             -- PR 본문 (raw)
        description     VARCHAR,             -- body 에서 추출한 사람 읽기용 설명
        PRIMARY KEY (repo, sha)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_deploys_repo_ts ON deploys (repo, ts)",

    # ────────── fetch_runs ──────────
    # 수집 실행 이력 (디버깅·멱등성).
    """
    CREATE TABLE IF NOT EXISTS fetch_runs (
        run_id          VARCHAR PRIMARY KEY, -- uuid
        window_label    VARCHAR,             -- "current" / "previous"
        phase           VARCHAR,             -- "trigger" / "metric" / "raw_log"
        window_start    TIMESTAMP,
        window_end      TIMESTAMP,
        step_seconds    INTEGER,
        started_at      TIMESTAMP,
        finished_at     TIMESTAMP,
        panel_count     INTEGER,
        sample_count    INTEGER,
        error_count     INTEGER,
        notes           VARCHAR
    )
    """,
]


def connect(db_path: str | Path) -> duckdb.DuckDBPyConnection:
    """DB 파일에 접속하고 디렉토리를 보장."""
    p = Path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    return duckdb.connect(str(p))


def prune_old_data(
    con: duckdb.DuckDBPyConnection,
    *,
    days: int,
    meta_days: int | None = None,
) -> dict[str, int]:
    """retention 정책 — 지정 일수보다 오래된 데이터 삭제.

    데이터 테이블(ts 컬럼 기준): samples, spikes, raw_logs, deploys
    메타 테이블(별도 일수): traces/trace_details (fetched_at), fetch_runs (started_at)
    panels / series / schema_meta 는 메타데이터라 prune 대상 아님.

    반환: {table: 삭제 row 수}
    """
    from datetime import timedelta
    from ..time_utils import kst_now_naive

    if days <= 0:
        return {}
    cutoff = kst_now_naive() - timedelta(days=days)
    meta_cutoff = (
        kst_now_naive() - timedelta(days=meta_days)
        if meta_days and meta_days > 0
        else cutoff
    )

    deleted: dict[str, int] = {}
    for table, col, cut in [
        ("samples", "ts", cutoff),
        ("spikes", "ts", cutoff),
        ("raw_logs", "ts", cutoff),
        ("deploys", "ts", cutoff),
        ("trace_details", "fetched_at", meta_cutoff),
        ("traces", "fetched_at", meta_cutoff),
        ("fetch_runs", "started_at", meta_cutoff),
    ]:
        try:
            # DELETE 전 카운트 (DuckDB rowcount 가 일관되지 않을 수 있어 별도 SELECT)
            before = con.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {col} < ?", [cut]
            ).fetchone()[0]
            con.execute(f"DELETE FROM {table} WHERE {col} < ?", [cut])
            deleted[table] = int(before or 0)
        except duckdb.CatalogException:
            # 테이블/컬럼 부재 케이스 — 무시
            deleted[table] = -1
    try:
        before = con.execute("""
            SELECT COUNT(*) FROM raw_log_panel_links l
            WHERE NOT EXISTS (
                SELECT 1 FROM raw_logs r
                WHERE r.log_index = l.log_index AND r.log_id = l.log_id
            )
        """).fetchone()[0]
        con.execute("""
            DELETE FROM raw_log_panel_links
            WHERE NOT EXISTS (
                SELECT 1 FROM raw_logs r
                WHERE r.log_index = raw_log_panel_links.log_index
                  AND r.log_id = raw_log_panel_links.log_id
            )
        """)
        deleted["raw_log_panel_links"] = int(before or 0)
    except duckdb.CatalogException:
        deleted["raw_log_panel_links"] = -1
    # 디스크 공간 회수 — DuckDB 는 VACUUM 으로 free space 회복
    try:
        con.execute("VACUUM")
    except Exception:
        pass
    return deleted


def _existing_columns(con: duckdb.DuckDBPyConnection, table: str) -> list[str]:
    try:
        rows = con.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = ?",
            [table],
        ).fetchall()
        return [r[0] for r in rows]
    except duckdb.CatalogException:
        return []


def migrate(con: duckdb.DuckDBPyConnection) -> int:
    """모든 DDL 적용 + schema_meta 에 버전 기록.

    실행 순서:
      1) CREATE TABLE — 의존 컬럼 먼저 정의
      2) EXPECTED_COLUMNS 와 information_schema 대조 → 누락 컬럼이 있으면 stderr 경고
         (자동 ALTER 는 컬럼 타입 추론 위험 때문에 보수적으로 사용자가 보고 직접 결정)
      3) CREATE INDEX — 정의된 컬럼 참조. 실패 시 silent skip 대신 어떤 인덱스가 실패했는지 stderr 경고.
      4) SCHEMA_VERSION 올라가지 않은 채 누락 컬럼이 있으면 버전 기록 보류 (다음 실행 때 재시도).
    """
    import sys

    # 1) CREATE TABLE
    for stmt in DDL_STATEMENTS:
        if not stmt.strip().upper().startswith("CREATE INDEX"):
            con.execute(stmt)

    # 2) 컬럼 무결성 검증 (이 호출에서는 자동 ALTER 하지 않음 — 운영자에게 결정 위임)
    missing_report: dict[str, list[str]] = {}
    for tbl, cols in EXPECTED_COLUMNS.items():
        actual = set(_existing_columns(con, tbl))
        if not actual:
            continue  # 테이블 자체가 없는 케이스 (DDL 실패) — 위 단계에서 이미 raise 됐을 것.
        missing = [c for c in cols if c not in actual]
        if missing:
            missing_report[tbl] = missing
    if missing_report:
        print("[schema] ⚠️ 누락 컬럼 감지 — DB 재초기화 또는 수동 ALTER 필요:", file=sys.stderr)
        for tbl, miss in missing_report.items():
            print(f"  - {tbl}: {', '.join(miss)}", file=sys.stderr)

    # 3) CREATE INDEX — 실패 시 어떤 인덱스인지 노출
    failed_indexes: list[str] = []
    for stmt in DDL_STATEMENTS:
        if stmt.strip().upper().startswith("CREATE INDEX"):
            try:
                con.execute(stmt)
            except duckdb.CatalogException as e:
                # 인덱스 명은 stmt 에서 추출 (e.g. "CREATE INDEX IF NOT EXISTS idx_xxx ON ...")
                import re as _re
                m = _re.search(r"INDEX\s+(?:IF NOT EXISTS\s+)?(\w+)", stmt, _re.IGNORECASE)
                idx_name = m.group(1) if m else stmt[:40]
                failed_indexes.append(f"{idx_name}: {str(e)[:120]}")
    if failed_indexes:
        print("[schema] ⚠️ 인덱스 생성 실패 (DB 동작은 계속됨, 성능만 영향):", file=sys.stderr)
        for f in failed_indexes:
            print(f"  - {f}", file=sys.stderr)

    # 4) 스키마 버전 기록 — 누락 컬럼이 있으면 보류해서 다음 실행 때 재시도 유도
    if not missing_report:
        current = con.execute("SELECT COALESCE(MAX(version), 0) FROM schema_meta").fetchone()[0]
        if current < SCHEMA_VERSION:
            con.execute("INSERT INTO schema_meta (version) VALUES (?)", [SCHEMA_VERSION])
    return SCHEMA_VERSION
