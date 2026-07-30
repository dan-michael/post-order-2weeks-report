"""수집 오케스트레이션.

흐름:
  1. Grafana 에서 패널 발견 → panels 테이블 upsert
  2. current 윈도우 / previous 윈도우 각각에 대해:
       각 PanelTarget 의 시계열을 fetch → series + samples 적재
  3. fetch_runs 에 실행 이력 기록 (멱등성·디버깅)
"""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Any

from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn, BarColumn, TimeElapsedColumn

from .config import resolve_windows
from .sources.base import PanelTarget
from .sources.grafana import GrafanaError, GrafanaProxySource
from .storage import schema as schema_mod
from .storage.repo import (
    insert_samples_batch,
    record_fetch_run,
    upsert_panel,
    upsert_series_batch,
)


def _template_vars_from_config(cfg: dict[str, Any]) -> dict[str, str]:
    """settings.yaml 의 template_variables 를 Grafana 표준 `|` 조인 문자열로."""
    tvars: dict[str, str] = {}
    for k, vals in (cfg.get("template_variables") or {}).items():
        if isinstance(vals, list):
            tvars[k] = "|".join(map(str, vals))
        else:
            tvars[k] = str(vals)
    return tvars


def _protect_existing_nonzero_samples(panel: PanelTarget) -> bool:
    """OpenSearch 보관 만료로 재조회 0 이 나오는 로그 카운트 패널만 보호한다."""
    ds_type = (panel.datasource_type or "").lower()
    title = panel.panel_title or ""
    return "opensearch" in ds_type and (("ERROR Log" in title) or ("WARN Log" in title))


def _write_fetch_errors(cfg: dict[str, Any], *, window: dict, errored_panels: list[dict]) -> None:
    """현재 윈도우에서 fetch 에 실패한 패널 목록을 data/fetch_errors.json 에 기록.

    리포트(render)가 이 목록을 읽어 해당 패널을 '조회 안됨(일시적 조회 오류)' 으로 표시한다.
    성공 시 파일은 항상 새로 써져서 이전 run 의 stale 에러가 남지 않는다.
    """
    import json
    from pathlib import Path

    db_path = Path(cfg["storage"]["duckdb_path"])
    out = db_path.parent / "fetch_errors.json"
    payload = {
        "generated_at": __import__(
            "monitoring.time_utils", fromlist=["kst_now_aware"]
        ).kst_now_aware().isoformat(),
        "current_window": {
            "start": window["start"].isoformat() if hasattr(window["start"], "isoformat") else str(window["start"]),
            "end": window["end"].isoformat() if hasattr(window["end"], "isoformat") else str(window["end"]),
        },
        "panel_ids": sorted({int(e["panel_id"]) for e in errored_panels if e.get("panel_id") is not None}),
        "errors": errored_panels,
    }
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _collect_window(
    *,
    source: GrafanaProxySource,
    con,
    panels: list[PanelTarget],
    window_label: str,
    start: datetime,
    end: datetime,
    step_seconds: int,
    template_vars: dict[str, str],
    console: Console,
    chunk_seconds: int | None = None,
    concurrency: int = 1,
    chunk_concurrency: int = 1,
) -> dict[str, int]:
    """patrn 들의 fetch 를 동시에 N개씩 처리하고, DB 적재는 메인 thread 에서 직렬.

    DuckDB connection 은 thread-safe 가 아니라 fetch 만 병렬, write 는 single-thread.
    """
    run_id = str(uuid.uuid4())
    started_at = __import__("monitoring.time_utils", fromlist=["kst_now_aware"]).kst_now_aware()
    total_samples = 0
    total_errors = 0
    errored_panels: list[dict] = []

    def _do_fetch(panel: PanelTarget):
        try:
            return panel, source.fetch_panel(
                panel,
                start=start,
                end=end,
                step_seconds=step_seconds,
                template_vars=template_vars,
                chunk_seconds=chunk_seconds,
                chunk_concurrency=chunk_concurrency,
            ), None
        except Exception as e:  # noqa: BLE001
            return panel, None, str(e)[:300]

    with Progress(
        SpinnerColumn(),
        TextColumn("[bold]{task.description}"),
        BarColumn(),
        TextColumn("{task.completed}/{task.total}"),
        TimeElapsedColumn(),
        console=console,
        transient=True,
    ) as prog:
        task = prog.add_task(
            f"{window_label} 수집 (concurrency={concurrency})", total=len(panels)
        )
        if concurrency <= 1:
            iterator = (_do_fetch(p) for p in panels)
        else:
            executor = ThreadPoolExecutor(max_workers=concurrency)
            futures = [executor.submit(_do_fetch, p) for p in panels]
            iterator = (f.result() for f in as_completed(futures))

        done = 0
        for panel, result, exc in iterator:
            if exc:
                console.log(f"[red]panel {panel.panel_id} {panel.panel_title}: {exc}")
                total_errors += 1
                errored_panels.append(
                    {"panel_id": panel.panel_id, "title": panel.panel_title, "error": exc}
                )
            elif result is not None:
                if result.error:
                    total_errors += 1
                    errored_panels.append(
                        {"panel_id": panel.panel_id, "title": panel.panel_title, "error": str(result.error)[:300]}
                    )
                else:
                    upsert_series_batch(con, result.metadata, seen_at=started_at)
                    inserted = insert_samples_batch(
                        con,
                        result.samples,
                        protect_existing_nonzero=_protect_existing_nonzero_samples(panel),
                    )
                    total_samples += inserted
            prog.advance(task)
            done += 1
            if done % 20 == 0:
                console.log(
                    f"[dim]{window_label}: {done}/{len(panels)} 처리 / 누적 샘플 {total_samples} / 에러 {total_errors}"
                )

        if concurrency > 1:
            executor.shutdown(wait=True)

    finished_at = __import__("monitoring.time_utils", fromlist=["kst_now_aware"]).kst_now_aware()
    record_fetch_run(
        con,
        run_id=run_id,
        window_label=window_label,
        window_start=start,
        window_end=end,
        step_seconds=step_seconds,
        started_at=started_at,
        finished_at=finished_at,
        panel_count=len(panels),
        sample_count=total_samples,
        error_count=total_errors,
        notes="",
    )
    console.log(
        f"[green]{window_label}[/] 완료: 패널 {len(panels)} / 샘플 {total_samples} / 에러 {total_errors} "
        f"({(finished_at - started_at).total_seconds():.1f}s)"
    )
    return {
        "panels": len(panels),
        "samples": total_samples,
        "errors": total_errors,
        "errored_panels": errored_panels,
    }


def run_fetch(
    cfg: dict[str, Any],
    *,
    duration: str | None = None,
    offset: str | None = None,
    step: str | None = None,
    end: str | None = None,
    chunk: str | None = None,
    concurrency: int | None = None,
    chunk_concurrency: int | None = None,
    console: Console | None = None,
) -> dict[str, Any]:
    console = console or Console()
    # snap="none": 수집은 항상 지금까지. (snap=day 는 분석 윈도우 전용 —
    # fetch/sync 에 적용하면 오늘 자정으로 floor 되어 당일 데이터를 못 가져온다.)
    w = resolve_windows(cfg, duration=duration, offset=offset, step=step, end=end, snap="none")
    step_seconds = int(w["step"].total_seconds())

    # chunk: CLI > settings.yaml > 비활성
    from .config import parse_duration
    chunk_cfg = chunk or (cfg.get("window") or {}).get("chunk")
    chunk_seconds = int(parse_duration(chunk_cfg).total_seconds()) if chunk_cfg else None

    # concurrency: CLI > settings.yaml > 1
    conc = int(concurrency or (cfg.get("window") or {}).get("concurrency", 1) or 1)
    chunk_conc = int(chunk_concurrency or (cfg.get("window") or {}).get("chunk_concurrency", 1) or 1)

    console.log(
        f"[cyan]윈도우[/] current={w['current']['start']:%Y-%m-%d %H:%M} ~ {w['current']['end']:%Y-%m-%d %H:%M} "
        f"/ previous={w['previous']['start']:%Y-%m-%d %H:%M} ~ {w['previous']['end']:%Y-%m-%d %H:%M} "
        f"/ step={step_seconds}s"
        + (f" / chunk={chunk_seconds}s ({chunk_cfg})" if chunk_seconds else " / chunk=none")
        + f" / concurrency={conc} / chunk_concurrency={chunk_conc}"
    )

    source = GrafanaProxySource(
        base_url=cfg["grafana"]["base_url"],
        api_token=cfg["grafana"]["api_token"],
        org_id=cfg["grafana"].get("org_id", 1),
    )

    # 1) 패널 발견 + 메타 적재
    panels = source.discover_panels(dashboard_uid=cfg["dashboard"]["uid"])
    console.log(f"[cyan]패널 발견[/] {len(panels)} target")

    con = schema_mod.connect(cfg["storage"]["duckdb_path"])
    schema_mod.migrate(con)

    now = __import__("monitoring.time_utils", fromlist=["kst_now_aware"]).kst_now_aware()
    for p in panels:
        upsert_panel(con, p, fetched_at=now)
    con.commit()

    # 2) 두 윈도우 수집
    # 일반 fetch 경로(run_fetch)는 항상 current+previous 둘 다 수집한다.
    # skip_previous_window 는 sync 명령이 사용하는 smart-fetch 전용 옵션이므로 여기선 미사용.
    template_vars = _template_vars_from_config(cfg)
    summary = {}
    for label, win in [("current", w["current"]), ("previous", w["previous"])]:
        summary[label] = _collect_window(
            source=source,
            con=con,
            panels=panels,
            window_label=label,
            start=win["start"],
            end=win["end"],
            step_seconds=step_seconds,
            template_vars=template_vars,
            console=console,
            chunk_seconds=chunk_seconds,
            concurrency=conc,
            chunk_concurrency=chunk_conc,
        )
        con.commit()
        if label == "current":
            _write_fetch_errors(cfg, window=win, errored_panels=summary[label].get("errored_panels", []))

    con.close()
    return {"window": {k: {"start": v["start"].isoformat(), "end": v["end"].isoformat()} for k, v in w.items() if isinstance(v, dict)}, "summary": summary}


# =============================================================================
#  Smart Fetch (Phase 1: trigger → spike → Phase 2: metrics → Phase 3: raw logs)
# =============================================================================


def run_smart_fetch(
    cfg: dict[str, Any],
    *,
    duration: str | None = None,
    offset: str | None = None,
    end: str | None = None,
    console: Console | None = None,
    skip_raw_logs: bool = False,
    skip_previous_window: bool = False,
) -> dict[str, Any]:
    """4단계 통합 fetch.

    Phase 1: 트리거 패널(ERROR/WARN/5XX 카운트) 만 trigger_step(예 1h) 으로 빠르게 fetch.
    Phase 2: samples 에서 value >= threshold 시점 추출 → spikes 테이블 저장.
    Phase 3: 그 외 시계열 패널 (table·호출수 제외) 을 trigger_step 으로 한 번에 fetch
             (정밀 5m 은 다음 사이클에서 spike 시점에만 추가 가능).
    Phase 4: spike 윈도우 raw 로그 → OpenSearch 직접 → raw_logs 테이블.

    skip_previous_window=True (sync 명령에서 사용) — previous 윈도우 fetch skip.
    incremental sync 는 cur 윈도우만 새로 fetch 하므로 prev 시간 절약.
    """
    from .config import parse_duration  # 지연 임포트
    from .triggers import (
        detect_peak_spikes,
        detect_spikes,
        persist_spikes,
        select_trigger_panels,
    )

    console = console or Console()
    # snap="none": 수집은 항상 지금까지 (snap=day 는 분석 전용 — 위 run_fetch 주석 참고).
    w = resolve_windows(cfg, duration=duration, offset=offset, end=end, snap="none")
    trigger_step_s = int(parse_duration((cfg["window"] or {}).get("trigger_step", "1h")).total_seconds())
    metric_step_s = int(parse_duration((cfg["window"] or {}).get("metric_step", "5m")).total_seconds())
    conc = int((cfg["window"] or {}).get("concurrency", 4) or 4)

    trigger_cfg = cfg.get("trigger") or {}
    exclude_cfg = cfg.get("exclude_panels") or {}

    console.log(
        f"[cyan]smart-fetch 시작[/] current={w['current']['start']:%m-%d %H:%M}~{w['current']['end']:%m-%d %H:%M} "
        f"prev={w['previous']['start']:%m-%d %H:%M}~{w['previous']['end']:%m-%d %H:%M}"
    )

    source = GrafanaProxySource(
        base_url=cfg["grafana"]["base_url"],
        api_token=cfg["grafana"]["api_token"],
        org_id=cfg["grafana"].get("org_id", 1),
    )

    panels = source.discover_panels(dashboard_uid=cfg["dashboard"]["uid"])

    # 분석 의미 없는 패널 제외 (table 등)
    import re
    excl_types = set((exclude_cfg.get("panel_types") or []))
    excl_title_res = [re.compile(p) for p in (exclude_cfg.get("title_patterns") or [])]
    filtered = [
        p
        for p in panels
        if p.panel_type not in excl_types
        and not any(r.search(p.panel_title) for r in excl_title_res)
    ]
    console.log(f"[cyan]패널[/] 발견 {len(panels)} → 분석 대상 {len(filtered)}")

    trigger_panels = select_trigger_panels(filtered, trigger_cfg.get("panel_patterns") or [])
    other_panels = [p for p in filtered if p not in trigger_panels]
    console.log(f"[cyan]트리거[/] {len(trigger_panels)}개 / [cyan]일반[/] {len(other_panels)}개")

    con = schema_mod.connect(cfg["storage"]["duckdb_path"])
    schema_mod.migrate(con)
    now = __import__("monitoring.time_utils", fromlist=["kst_now_aware"]).kst_now_aware()
    for p in panels:
        upsert_panel(con, p, fetched_at=now)
    con.commit()

    template_vars = _template_vars_from_config(cfg)

    # ---------- Phase 1: 트리거 패널 거친 fetch ----------
    console.rule("[bold]Phase 1: 트리거 패널 거친 fetch")
    windows_to_process = ([("current", w["current"])]
                           if skip_previous_window
                           else [("current", w["current"]), ("previous", w["previous"])])
    for label, win in windows_to_process:
        _collect_window(
            source=source,
            con=con,
            panels=trigger_panels,
            window_label=f"trigger-{label}",
            start=win["start"],
            end=win["end"],
            step_seconds=trigger_step_s,
            template_vars=template_vars,
            console=console,
            chunk_seconds=None,
            concurrency=conc,
            chunk_concurrency=1,
        )
        con.commit()

    # ---------- Phase 2: spike 식별 ----------
    console.rule("[bold]Phase 2: spike 시점 식별")
    threshold = float(trigger_cfg.get("spike_threshold", 1))
    _peak_mult = float(trigger_cfg.get("peak_p95_mult", 3.0))
    _peak_top_k = int(trigger_cfg.get("peak_top_k", 8))
    # 정책(2026-06-12): ERROR Log/5XX = 절대 임계(발생 전부 조사) / WARN Log/4XX = 피크(p95×N)만.
    def _is_peak_panel(p) -> bool:
        t = p.panel_title or ""
        return ("WARN Log" in t) or ("4XX" in t)
    abs_ids = [p.panel_id for p in trigger_panels if not _is_peak_panel(p)]   # ERROR/5XX
    peak_ids = [p.panel_id for p in trigger_panels if _is_peak_panel(p)]      # WARN/4XX
    console.log(f"  [dim]전부조사(ERROR/5XX) {len(abs_ids)}패널 / 피크조사(WARN/4XX, p95×{_peak_mult} OR 상위{_peak_top_k}) {len(peak_ids)}패널[/]")
    spike_total = 0
    windows_to_process = ([("current", w["current"])]
                           if skip_previous_window
                           else [("current", w["current"]), ("previous", w["previous"])])
    for label, win in windows_to_process:
        spike_rows = detect_spikes(
            con,
            window_start=win["start"],
            window_end=win["end"],
            threshold=threshold,
            panel_ids=abs_ids,
        ) if abs_ids else []
        spike_rows += detect_peak_spikes(
            con,
            window_start=win["start"],
            window_end=win["end"],
            panel_ids=peak_ids,
            p95_mult=_peak_mult,
            top_k=_peak_top_k,
        ) if peak_ids else []
        n = persist_spikes(con, spike_rows, window_label=label)
        spike_total += n
        console.log(f"  {label}: spike {n}건")
    con.commit()

    # ---------- Phase 3: 일반 시계열 패널 fetch ----------
    # CPU·Memory·Latency 등 일반 메트릭은 spike 검출이 아니라 변화율·z-score 분석 대상.
    # trigger_step(보통 1h)으로 굵게 떠올리면 단발 spike 가 평탄화돼 의미가 사라진다.
    # 따라서 metric_step(보통 5m)으로 정밀하게 fetch — settings.yaml window.metric_step 적용.
    console.rule(f"[bold]Phase 3: 일반 시계열 패널 fetch (step={metric_step_s}s)")
    windows_to_process = ([("current", w["current"])]
                           if skip_previous_window
                           else [("current", w["current"]), ("previous", w["previous"])])
    for label, win in windows_to_process:
        _res = _collect_window(
            source=source,
            con=con,
            panels=other_panels,
            window_label=f"metric-{label}",
            start=win["start"],
            end=win["end"],
            step_seconds=metric_step_s,
            template_vars=template_vars,
            console=console,
            chunk_seconds=None,
            concurrency=conc,
            chunk_concurrency=1,
        )
        con.commit()
        if label == "current":
            _write_fetch_errors(cfg, window=win, errored_panels=_res.get("errored_panels", []))

    # ---------- Phase 4: spike 시점 raw 로그 (OpenSearch 직접) ----------
    raw_summary: dict[str, int] = {}
    if not skip_raw_logs and (cfg.get("opensearch") or {}).get("enabled"):
        console.rule("[bold]Phase 4: spike raw 로그 (OpenSearch)")
        from .raw_logs import fetch_raw_for_windows
        from .sources.opensearch import OpenSearchClient, OpenSearchError

        try:
            os_client = OpenSearchClient.from_env(
                base_url=(cfg["opensearch"] or {}).get("base_url") or None,
            )
            # 분석 윈도우 (cur + prev) 안의 spike 만 대상 — 4주 이전 누적 spike 까지 매번 재조회되는 비용 방지.
            # skip_previous_window 면 cur 만, 아니면 prev.start ~ cur.end.
            _rw_start = w["current"]["start"] if skip_previous_window else w["previous"]["start"]
            _rw_end = w["current"]["end"]
            raw_summary = fetch_raw_for_windows(
                con,
                os_client,
                around_hours=int(trigger_cfg.get("around_hours", 12)),
                merge_gap_hours=int(trigger_cfg.get("merge_gap_hours", 1)),
                size_per_window=int((cfg["opensearch"] or {}).get("default_size", 100)),
                # WARN Log 패널 전용 — 더 큰 merge_gap, 좁은 around, 작은 size
                warn_around_hours=int(trigger_cfg.get("warn_around_hours", 0)) or None,
                warn_merge_gap_hours=int(trigger_cfg.get("warn_merge_gap_hours", 0)) or None,
                warn_size_per_window=int(trigger_cfg.get("warn_size_per_window", 0)) or None,
                exclude_index_patterns=(cfg["opensearch"] or {}).get("exclude_index_patterns") or [],
                window_start=_rw_start,
                window_end=_rw_end,
                console=console,
            )
            # Phase 4.b — 5XX/4XX 패널은 CloudWatch metric 카운터라 raw 가 자동으로 안 따라옴.
            # 같은 서비스의 OpenSearch backend-{svc}-service-* 에서 response.status_code 필터로 별도 fetch.
            try:
                from .raw_logs import fetch_http_status_for_panels, fetch_trace_details_for_critical_panels
                console.rule("[bold]Phase 4.b: HTTP 5XX/4XX 응답 raw (status_code 필터)")
                http_status_summary = fetch_http_status_for_panels(
                    con, os_client,
                    window_start=_rw_start, window_end=_rw_end,
                    size_per_panel=int((cfg["opensearch"] or {}).get("default_size", 500)),
                    exclude_index_patterns=(cfg["opensearch"] or {}).get("exclude_index_patterns") or [],
                    console=console,
                )
                con.commit()
                raw_summary["http_status"] = http_status_summary
            except Exception as _e:
                console.log(f"[red]Phase 4.b HTTP status fetch 실패: {_e}")

            # Phase 4.c — 5XX/ERROR Log 패널의 카테고리별 대표 trace_id deep fetch.
            # 한 trace 의 모든 로그 (logger·exception·메시지) 를 trace_details 테이블에 적재 →
            # monitoring-diagnose 가 trace 별 흐름 + 코드 매칭에 사용.
            try:
                console.rule("[bold]Phase 4.c: 대표 trace deep fetch (5XX/ERROR Log)")
                trace_summary = fetch_trace_details_for_critical_panels(
                    con, os_client,
                    window_start=_rw_start, window_end=_rw_end,
                    around_hours=int(trigger_cfg.get("trace_around_hours", 6)),
                    max_traces_per_category=int((cfg.get("trigger") or {}).get("max_traces_per_category", 2)),
                    size_per_trace=int((cfg["opensearch"] or {}).get("trace_size", 50)),
                    exclude_index_patterns=(cfg["opensearch"] or {}).get("exclude_index_patterns") or [],
                    console=console,
                )
                con.commit()
                raw_summary["trace_details"] = trace_summary
            except Exception as _e:
                console.log(f"[red]Phase 4.c trace deep fetch 실패: {_e}")

            # Phase 4 마무리 — truncated(↑ 마커) 백필. fetch 경로 무관하게 한도 도달 윈도우 보정.
            try:
                from .raw_logs import backfill_truncated_flags
                backfill_truncated_flags(
                    con,
                    warn_size=int(trigger_cfg.get("warn_size_per_window", 100) or 100),
                    default_size=int((cfg["opensearch"] or {}).get("default_size", 500) or 500),
                    console=console,
                )
                con.commit()
            except Exception as _e:
                console.log(f"[red]truncated 백필 실패: {_e}")
            con.commit()
        except OpenSearchError as e:
            console.log(f"[red]OpenSearch 실패: {e}")
    else:
        console.log("[yellow]Phase 4 skip (opensearch.enabled=false 또는 --skip-raw-logs)")

    con.close()
    return {
        "spike_count": spike_total,
        "raw_logs": raw_summary,
    }
