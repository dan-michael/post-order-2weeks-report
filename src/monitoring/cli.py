"""CLI 진입점 (Typer 기반).

명령:
  monitoring fetch          - 직전 윈도우 + 비교 윈도우 데이터를 Grafana에서 가져와 DuckDB 적재
  monitoring analyze        - DuckDB 적재 데이터로 비교/이상 탐지 수행 → analysis.json
  monitoring report         - analysis.json → HTML 리포트
  monitoring run            - 위 셋을 한 번에
"""

from __future__ import annotations

import typer
from rich.console import Console

from .config import load_settings

app = typer.Typer(
    add_completion=False,
    help="Grafana 기반 2주 스프린트 비교 모니터링 자동화",
    no_args_is_help=True,
)
console = Console()


@app.command()
def fetch(
    duration: str = typer.Option(None, help="비교 단위 길이 (예: 7d, 10h). 미지정 시 settings.yaml 값."),
    offset: str = typer.Option(None, help="비교 대상까지의 거리 (예: 7d, 1w)."),
    step: str = typer.Option(None, help="샘플링 간격 (예: 5m)."),
    end: str = typer.Option(None, help="기준 시각 (ISO8601). 미지정 시 현재 시각."),
    chunk: str = typer.Option(None, help="윈도우 분할 단위 (예: 1d, 6h). 무거운 쿼리 안정화용."),
    concurrency: int = typer.Option(None, help="동시 patrn fetch 개수."),
    chunk_concurrency: int = typer.Option(None, "--chunk-concurrency", help="patrn 내 chunk 동시 개수."),
    config: str = typer.Option("config/settings.yaml", help="설정 파일 경로."),
):
    """Grafana에서 메트릭을 수집해 DuckDB에 적재."""
    from .collect import run_fetch

    cfg = load_settings(config)
    result = run_fetch(cfg, duration=duration, offset=offset, step=step, end=end,
                      chunk=chunk, concurrency=concurrency,
                      chunk_concurrency=chunk_concurrency, console=console)
    console.print(result)


@app.command()
def analyze(
    duration: str = typer.Option(None, help="비교 단위 길이."),
    offset: str = typer.Option(None, help="비교 대상까지의 거리."),
    step: str = typer.Option(None, help="샘플링 간격."),
    end: str = typer.Option(None, help="기준 시각."),
    config: str = typer.Option("config/settings.yaml"),
):
    """DuckDB 데이터로 비교/이상 탐지 수행."""
    from .analyze.runner import run_analyze

    cfg = load_settings(config)
    run_analyze(cfg, console=console, duration=duration, offset=offset, step=step, end=end)


@app.command()
def report(
    config: str = typer.Option("config/settings.yaml"),
    output: str = typer.Option(None, help="출력 파일 경로 override."),
):
    """분석 결과를 HTML 리포트로 렌더링."""
    from .report.render import render_report

    cfg = load_settings(config)
    render_report(cfg, output_path=output, console=console)


@app.command()
def run(
    duration: str = typer.Option(None),
    offset: str = typer.Option(None),
    step: str = typer.Option(None),
    end: str = typer.Option(None),
    chunk: str = typer.Option(None, help="윈도우 분할 단위 (예: 1d, 6h)."),
    concurrency: int = typer.Option(None, help="동시 patrn fetch 개수."),
    chunk_concurrency: int = typer.Option(None, "--chunk-concurrency", help="patrn 내 chunk 동시 개수."),
    config: str = typer.Option("config/settings.yaml"),
):
    """fetch → analyze → report 를 한 번에."""
    from .analyze.runner import run_analyze
    from .collect import run_fetch
    from .report.render import render_report

    cfg = load_settings(config)
    console.rule("[bold cyan]1/3 fetch")
    run_fetch(cfg, duration=duration, offset=offset, step=step, end=end,
              chunk=chunk, concurrency=concurrency,
              chunk_concurrency=chunk_concurrency, console=console)
    console.rule("[bold cyan]2/3 analyze")
    run_analyze(cfg, duration=duration, offset=offset, step=step, end=end, console=console)
    console.rule("[bold cyan]3/3 report")
    render_report(cfg, console=console)
    console.rule("[bold green]완료")


@app.command("smart-run")
def smart_run(
    duration: str = typer.Option(None),
    offset: str = typer.Option(None),
    end: str = typer.Option(None),
    skip_raw_logs: bool = typer.Option(False, "--skip-raw-logs", help="OpenSearch raw 로그 fetch 생략."),
    config: str = typer.Option("config/settings.yaml"),
):
    """4단계 통합 흐름: 트리거 fetch → spike 식별 → 일반 시계열 fetch → spike raw 로그 fetch.

    OpenSearch 무거운 카운트 1주치 wildcard 스캔을 피하면서 raw 메시지까지 확보.
    """
    from .analyze.runner import run_analyze
    from .collect import run_smart_fetch
    from .report.render import render_report

    cfg = load_settings(config)
    console.rule("[bold cyan]1/3 smart-fetch")
    summary = run_smart_fetch(cfg, duration=duration, offset=offset, end=end,
                              skip_raw_logs=skip_raw_logs, console=console)
    console.print(summary)
    console.rule("[bold cyan]2/3 analyze")
    run_analyze(cfg, duration=duration, offset=offset, end=end, console=console)
    console.rule("[bold cyan]3/3 report")
    render_report(cfg, console=console)
    console.rule("[bold green]완료")


@app.command("deploys")
def deploys(
    days: int = typer.Option(30, help="현재 시각으로부터 며칠 전까지 수집할지."),
    fetch_remote: bool = typer.Option(False, "--fetch-remote", help="git fetch 로 최신 history 갱신 후 수집."),
    repositories: str = typer.Option("repositories", help="repositories/ 디렉토리 경로."),
    config: str = typer.Option("config/settings.yaml"),
):
    """각 리포지토리의 main/master PR merge 이벤트를 DuckDB deploys 테이블에 적재.

    리포트 차트에 vertical line 으로 표시되어 자원 이상 vs 배포 시각 상관을 즉시 확인 가능.
    """
    from datetime import datetime, timedelta, timezone

    from .deploys import run_collect

    cfg = load_settings(config)
    duckdb_path = (cfg.get("storage") or {}).get("duckdb_path", "data/monitoring.duckdb")
    since = datetime.now(timezone.utc) - timedelta(days=days)
    res = run_collect(duckdb_path, repositories, since=since, fetch_remote=fetch_remote)
    console.print(f"[green]deploys 수집 완료[/green] since={res['since']}")
    for repo, n in res["by_repo"].items():
        console.print(f"  {repo}: {n} PR merge events")
    console.print(f"[bold]upsert: {res['inserted']}[/bold]")


@app.command("sync")
def sync(
    max_catchup_days: int = typer.Option(28, help="최대 catch-up 범위 일수 (기본 4주 = 분석 윈도우 전체)."),
    fetch_remote: bool = typer.Option(True, "--fetch-remote/--no-fetch-remote", help="git fetch 로 최신 PR 가져오기."),
    repositories: str = typer.Option("repositories", help="repositories/ 디렉토리 경로."),
    skip_raw_logs: bool = typer.Option(True, "--skip-raw-logs/--include-raw-logs",
                                        help="OpenSearch raw 로그 fetch skip (기본 True — cron 가볍게). "
                                             "회고 시점에 monitoring all 로 한 번에 raw 로그까지 처리."),
    config: str = typer.Option("config/settings.yaml"),
):
    """증분 데이터 수집 — DB 의 마지막 ts ~ now 범위만 fetch (cron 매시간 호출용).

    - Grafana 메트릭 (samples / spikes) 만 매시간 incremental 적재.
    - OpenSearch raw 로그 fetch 는 기본 skip — cron 부담 최소화. raw_logs 는 회고 시점에
      `monitoring all` 호출로 한 번에 fetch (smart-fetch Phase 4 가 적재).
    - PK 충돌 ON CONFLICT 로 자동 무시 → 매번 호출해도 중복 적재 없음.
    - 노트북 잠자기/꺼져있던 시간은 다음 호출 때 자동 catch-up (최대 max_catchup_days 까지).

    cron 예시 (~/Library/LaunchAgents/petfriends.monitoring.sync.plist 또는 crontab):
        @hourly cd /path/to/monitoring && source .env && uv run python -m monitoring.cli sync
    """
    from datetime import datetime, timedelta, timezone
    from .time_utils import kst_now_naive
    from .storage import schema as schema_mod
    from .collect import run_smart_fetch
    from .deploys import run_collect

    cfg = load_settings(config)
    duckdb_path = (cfg.get("storage") or {}).get("duckdb_path", "data/monitoring.duckdb")

    # 증분 시작점은 패널별 MAX(ts) 의 최솟값(MIN(MAX(ts)))을 본다.
    # 이유: samples.MAX(ts) 하나만 보면 일부 패널 fetch 가 실패해서 늦어진 경우에도
    #      "최신"으로 잘못 판정해 다음 sync 가 그 패널의 누락 구간을 건너뛴다.
    # 추가로 OVERLAP_MIN 만큼 overlap 재수집 (PK ON CONFLICT 라 안전, edge sample 보강).
    OVERLAP_MIN = 10
    con = schema_mod.connect(duckdb_path)
    schema_mod.migrate(con)
    panel_row = con.execute(
        """
        SELECT COUNT(*) AS panel_n,
               MIN(last_ts) AS min_last_ts,
               MAX(last_ts) AS max_last_ts
        FROM (
            SELECT panel_id, MAX(ts) AS last_ts FROM samples GROUP BY panel_id
        )
        """
    ).fetchone()
    panel_n = int(panel_row[0] or 0)
    min_last_ts = panel_row[1]
    max_last_ts = panel_row[2]

    # samples 한 번도 없는 panel — 신규 추가됐거나 fetch 가 모두 실패한 경우.
    # incremental sync 는 이런 panel 을 cur 윈도우에만 채워 비교가 왜곡될 수 있음 → 경고 + 권장 안내.
    orphan_row = con.execute(
        """
        SELECT COUNT(*), LIST(title ORDER BY title) FROM panels p
        WHERE NOT EXISTS (SELECT 1 FROM samples s WHERE s.panel_id = p.panel_id)
        """
    ).fetchone()
    orphan_n = int(orphan_row[0] or 0)
    orphan_titles = list(orphan_row[1] or [])
    con.close()
    if orphan_n > 0:
        sample_titles = ", ".join(orphan_titles[:5])
        more = f" (+{orphan_n - 5})" if orphan_n > 5 else ""
        console.log(
            f"[yellow]⚠️ samples 없는 panel {orphan_n}개[/] — incremental sync 로는 비교 윈도우가 비어 분석 왜곡 위험. "
            f"`monitoring all` 1회 권장. e.g. {sample_titles}{more}"
        )

    now = kst_now_naive()
    cover_from = now - timedelta(days=max_catchup_days)

    if panel_n == 0 or min_last_ts is None:
        sync_from = cover_from
        console.log(f"[yellow]bootstrap 모드 — DB 비어있음. 전체 {max_catchup_days}일치 fetch[/]")
    elif min_last_ts < cover_from:
        sync_from = cover_from
        console.log(
            f"[yellow]가장 늦은 패널 last_ts ({min_last_ts}) 가 catchup 한도({max_catchup_days}일) 밖 — 한도만큼 fetch[/]"
        )
    else:
        sync_from = min_last_ts - timedelta(minutes=OVERLAP_MIN)
        if max_last_ts and (max_last_ts - min_last_ts) > timedelta(minutes=OVERLAP_MIN):
            gap = (max_last_ts - min_last_ts).total_seconds() / 60
            console.log(
                f"[yellow]패널 간 freshness 편차 {gap:.0f}분 (min={min_last_ts}, max={max_last_ts}) "
                f"— 가장 늦은 패널 기준으로 sync, {OVERLAP_MIN}분 overlap 포함[/]"
            )
        else:
            console.log(
                f"[green]incremental: {sync_from} ~ {now} 범위 fetch (last_ts {min_last_ts} - overlap {OVERLAP_MIN}m)[/]"
            )

    gap_secs = int((now - sync_from).total_seconds())
    if gap_secs < 60:
        console.log("[green]✓ 최신 (1분 이내 데이터 있음). sync skip.[/]")
        return

    console.rule(f"[bold cyan]sync ({gap_secs // 60}분치 catch-up)")

    # smart-fetch: current 윈도우 = [sync_from, now], previous 윈도우는 skip (이미 적재됨)
    duration_str = f"{gap_secs}s"
    end_iso = now.isoformat()
    summary = run_smart_fetch(
        cfg,
        duration=duration_str,
        offset="0s",        # offset 0 — current 만 사용
        end=end_iso,
        skip_raw_logs=skip_raw_logs,     # 기본 True — cron 가볍게 (raw 로그는 회고 시 monitoring all)
        skip_previous_window=True,        # prev fetch skip (이미 적재됨)
        console=console,
    )
    if skip_raw_logs:
        console.log("[dim]ℹ︎ OpenSearch raw 로그 fetch skip — `monitoring all` 또는 `--include-raw-logs` 로 적재[/]")
    console.print(summary)

    # deploys 도 같은 catch-up 윈도우로
    since = datetime.now(timezone.utc) - timedelta(days=max_catchup_days)
    dep = run_collect(duckdb_path, repositories, since=since, fetch_remote=fetch_remote)
    console.log(f"[green]deploys upsert {dep['inserted']}건[/] since={dep['since']}")

    # retention 자동 청소 — settings.yaml `retention.days` 있으면 호출.
    _auto_prune(cfg, duckdb_path)

    console.rule("[bold green]sync 완료")
    console.print("[dim]ℹ︎ 분석·리포트는 별도: [cyan]monitoring analyze && monitoring report[/]  또는  [cyan]monitoring all[/][/]")


def _auto_prune(cfg, duckdb_path: str) -> None:
    """settings.yaml retention 옵션 적용 — sync / all 끝에 자동 호출."""
    ret = cfg.get("retention") or {}
    days = int(ret.get("days") or 0)
    meta_days = int(ret.get("meta_days") or 0) or None
    if days <= 0:
        return
    from .storage import schema as schema_mod
    con = schema_mod.connect(duckdb_path)
    schema_mod.migrate(con)
    deleted = schema_mod.prune_old_data(con, days=days, meta_days=meta_days)
    con.close()
    total = sum(v for v in deleted.values() if v > 0)
    if total > 0:
        console.log(f"[cyan]retention 청소[/] {days}일 이전 데이터 {total:,}건 삭제 ({deleted})")
    else:
        console.log(f"[dim]retention 청소 대상 없음 ({days}일 이전 데이터 없음)[/]")


@app.command("prune")
def prune(
    days: int = typer.Option(None, help="이 일수보다 오래된 데이터 삭제 (default: settings.yaml retention.days)."),
    meta_days: int = typer.Option(None, help="traces/fetch_runs 메타 테이블 보관 일수 (default: settings.yaml retention.meta_days)."),
    config: str = typer.Option("config/settings.yaml"),
):
    """retention 정책에 따른 수동 데이터 청소.

    samples / spikes / raw_logs / deploys 는 days 기준, traces / fetch_runs 는 meta_days 기준.
    panels / series / schema_meta 는 메타데이터라 prune 대상 아님.
    DuckDB VACUUM 도 같이 호출해 디스크 공간 회수.
    """
    from .storage import schema as schema_mod
    cfg = load_settings(config)
    duckdb_path = (cfg.get("storage") or {}).get("duckdb_path", "data/monitoring.duckdb")
    ret = cfg.get("retention") or {}
    _days = days if days is not None else int(ret.get("days") or 30)
    _meta = meta_days if meta_days is not None else (int(ret.get("meta_days") or 0) or None)
    if _days <= 0:
        console.log("[yellow]retention days <= 0 — skip[/]")
        return
    con = schema_mod.connect(duckdb_path)
    schema_mod.migrate(con)
    # 청소 전 DB 파일 크기
    import os as _os
    before_size = _os.path.getsize(duckdb_path) if _os.path.exists(duckdb_path) else 0
    deleted = schema_mod.prune_old_data(con, days=_days, meta_days=_meta)
    con.close()
    after_size = _os.path.getsize(duckdb_path) if _os.path.exists(duckdb_path) else 0
    console.print(f"[bold green]prune 완료[/] (days={_days}, meta_days={_meta})")
    for tbl, n in deleted.items():
        if n > 0:
            console.print(f"  {tbl}: {n:,}건 삭제")
        elif n == 0:
            console.print(f"  {tbl}: 청소 대상 없음")
        else:
            console.print(f"  {tbl}: (테이블 없음 또는 컬럼 미일치)")
    console.print(
        f"[dim]DB 파일: {before_size/1024/1024:.1f}MB → {after_size/1024/1024:.1f}MB "
        f"({(after_size-before_size)/1024/1024:+.1f}MB)[/]"
    )


@app.command("all")
def all_in_one(
    duration: str = typer.Option(None, help="비교 윈도우 길이 override (e.g., 7d)."),
    offset: str = typer.Option(None, help="비교 대상까지의 거리 override (e.g., 7d)."),
    end: str = typer.Option(None, help="기준 시각 override (ISO). 기본 now."),
    deploy_days: int = typer.Option(30, help="배포 이벤트를 며칠 전까지 수집할지."),
    fetch_remote: bool = typer.Option(True, "--fetch-remote/--no-fetch-remote", help="git fetch 로 최신 PR history 갱신 (기본 활성)."),
    repositories: str = typer.Option("repositories", help="repositories/ 디렉토리 경로."),
    skip_raw_logs: bool = typer.Option(False, "--skip-raw-logs", help="OpenSearch raw 로그 fetch 생략."),
    config: str = typer.Option("config/settings.yaml"),
):
    """완전 통합 실행: deploys 수집 → smart-fetch → analyze → report.

    한 번 호출로 0 부터 HTML 리포트까지 생성. settings.yaml 의 duration/offset 을 그대로 사용.
    """
    from datetime import datetime, timedelta, timezone

    from .analyze.runner import run_analyze
    from .collect import run_smart_fetch
    from .deploys import run_collect
    from .report.render import render_report

    cfg = load_settings(config)
    duckdb_path = (cfg.get("storage") or {}).get("duckdb_path", "data/monitoring.duckdb")

    console.rule("[bold cyan]1/4 deploys (PR merge events)")
    since = datetime.now(timezone.utc) - timedelta(days=deploy_days)
    dep_res = run_collect(duckdb_path, repositories, since=since, fetch_remote=fetch_remote)
    console.print(f"[green]deploys upsert {dep_res['inserted']}건[/green] since={dep_res['since']}")

    console.rule("[bold cyan]2/4 smart-fetch")
    summary = run_smart_fetch(cfg, duration=duration, offset=offset, end=end,
                              skip_raw_logs=skip_raw_logs, console=console)
    console.print(summary)

    console.rule("[bold cyan]3/4 analyze")
    run_analyze(cfg, duration=duration, offset=offset, end=end, console=console)

    console.rule("[bold cyan]4/4 report")
    render_report(cfg, console=console)

    # retention 자동 청소 — settings.yaml `retention.days` 있으면 호출.
    _auto_prune(cfg, duckdb_path)

    console.rule("[bold green]완료 — reports/ 에서 최신 HTML 확인")


if __name__ == "__main__":
    app()
