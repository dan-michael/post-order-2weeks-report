"""분석 오케스트레이터.

DuckDB 에 적재된 두 윈도우 데이터를 읽어 시리즈별로:
  - 통계 + 변화율 (compare.py)
  - 임계치 룰 + z-score + STL (anomaly.py)
적용 후 analysis.json 생성.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd
import yaml
from rich.console import Console
from rich.progress import BarColumn, Progress, TextColumn, TimeElapsedColumn, SpinnerColumn

from ..config import resolve_windows
from .anomaly import (
    AnomalyFlag,
    apply_threshold_rules,
    detect_stl_anomalies,
    detect_zscore_anomalies,
    priority_score,
    severity_rank,
)
from .compare import WindowDiff, WindowStats
from .correlate import apply_correlation, load_domain_rules


def _load_thresholds(cfg: dict[str, Any]) -> dict:
    rel = (cfg.get("anomaly") or {}).get("thresholds_file", "config/thresholds.yaml")
    p = Path(rel)
    if not p.is_absolute():
        candidates = [Path.cwd() / p, Path(__file__).resolve().parents[3] / p]
        for c in candidates:
            if c.exists():
                p = c
                break
    if not p.exists():
        return {"rules": [], "default": {}}
    with p.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {"rules": [], "default": {}}


def _load_series_window(
    con: duckdb.DuckDBPyConnection, panel_id: int, series_key: str, start: datetime, end: datetime
) -> pd.Series:
    df = con.execute(
        """
        SELECT ts, value FROM samples
        WHERE panel_id = ? AND series_key = ? AND ts >= ? AND ts < ?
        ORDER BY ts
        """,
        [panel_id, series_key, start, end],
    ).fetch_df()
    if df.empty:
        return pd.Series(dtype=float)
    # DB ts 는 KST naive (프로젝트 표준). utc=True 로 강제 라벨링하면 KST wall-clock 이 UTC 라벨로
    # 잘못 해석돼 Plotly/anomaly_ts/deploy_line 이 9시간 어긋날 수 있음 → naive Timestamp 유지.
    return pd.Series(df["value"].values, index=pd.to_datetime(df["ts"].values))


_VOLATILE_ID = re.compile(
    r"(client_id|consumer_id|member_host|instance)=[^,|]*"
)


def _normalize_series_key(series_key: str) -> str:
    """재시작마다 바뀌는 식별자를 제거한 안정 키.

    Kafka 컨슈머는 재시작·리밸런스 때 client_id 끝 번호와 consumer_id UUID 가 바뀐다
    (예: consumer-...-group-25 → group-31). series_key 에 그대로 들어가 있어 이전 스프린트
    데이터가 DB 에 있어도 '신규 지표 → 비교 불가' 로 잘못 표시됐다. (2026-07-24)
    """
    return _VOLATILE_ID.sub(lambda m: f"{m.group(1)}=*", series_key or "")


def _load_prev_window_matched(
    con: duckdb.DuckDBPyConnection,
    panel_id: int,
    series_key: str,
    start: datetime,
    end: datetime,
) -> pd.Series:
    """이전 윈도우 로드 — 정확 매칭 우선, 없으면 정규화 키로 같은 컨슈머 그룹을 찾아 합산.

    같은 논리적 시리즈가 식별자만 바뀐 경우를 이어 붙여 비교가 끊기지 않게 한다.
    """
    exact = _load_series_window(con, panel_id, series_key, start, end)
    if len(exact) > 0:
        return exact
    norm = _normalize_series_key(series_key)
    if norm == series_key:
        return exact  # 휘발성 식별자가 없는 시리즈 → 정말로 이전 데이터 없음
    rows = con.execute(
        "SELECT DISTINCT series_key FROM series WHERE panel_id = ?", [panel_id]
    ).fetchall()
    cands = [r[0] for r in rows if _normalize_series_key(r[0]) == norm and r[0] != series_key]
    if not cands:
        return exact
    frames = [_load_series_window(con, panel_id, k, start, end) for k in cands]
    frames = [f for f in frames if len(f) > 0]
    if not frames:
        return exact
    merged = pd.concat(frames).sort_index()
    return merged.groupby(merged.index).max()


def _ts_to_iso(ts) -> str:
    if hasattr(ts, "isoformat"):
        return ts.isoformat()
    return pd.Timestamp(ts).isoformat()


def analyze_all(
    cfg: dict[str, Any],
    *,
    duration: str | None = None,
    offset: str | None = None,
    step: str | None = None,
    end: str | None = None,
    console: Console | None = None,
) -> dict[str, Any]:
    console = console or Console()
    w = resolve_windows(cfg, duration=duration, offset=offset, step=step, end=end)

    db_path = cfg["storage"]["duckdb_path"]
    con = duckdb.connect(db_path, read_only=True)

    # 분석 대상 시리즈 목록
    series_rows = con.execute(
        """
        SELECT p.panel_id, p.title, p.panel_type, p.datasource_type, s.series_key, s.labels
        FROM series s JOIN panels p USING (panel_id)
        ORDER BY p.panel_id, s.series_key
        """
    ).fetchall()
    console.log(f"[cyan]분석 대상[/] {len(series_rows)} 시리즈")

    anomaly_cfg = cfg.get("anomaly", {}) or {}
    zscore_thr = float(anomaly_cfg.get("zscore_threshold", 3.0))
    stl_enabled = bool(anomaly_cfg.get("enable_stl", True))
    stl_period = int(anomaly_cfg.get("stl_period", 288))
    thresholds_cfg = _load_thresholds(cfg)

    results: list[dict[str, Any]] = []
    cur_w = w["current"]
    prev_w = w["previous"]

    # compare_previous=false 면 prev 윈도우 분석 비활성 — cur 윈도우만으로 측정/리포트.
    # prev 가 빈 Series 가 되어 mean_pct/max_pct/zero_to_nonzero 룰은 자동 무력화되고
    # severity 는 절대 임계 (strict_error_count, threshold:absolute_*) + zscore + STL 만 적용.
    compare_previous = bool((cfg.get("window") or {}).get("compare_previous", True))
    if not compare_previous:
        console.log("[yellow]ℹ︎ compare_previous=false — prev 윈도우 비활성. cur 2주만 측정.[/]")

    # ────────── 배포 시각 캐시 (deploy-correlation downgrade 용) ──────────
    # 룰: anomaly_points 가 모두 배포 시각 ±N분 이내면 = 배포로 인한 정상 spike → warn 강등.
    # 예: Order API CPU 99% 단발 spike 가 PR #1837 배포 시각 부근이면 정상 패턴이므로 info.
    from datetime import timedelta as _td
    _DEPLOY_NEAR_MIN = int(anomaly_cfg.get("deploy_near_minutes", 30))
    _deploy_ts_by_repo: dict[str, list[datetime]] = {}

    def _to_naive(v):
        """resolve_windows 는 datetime(+09:00 aware) 을 돌려준다.
        deploys.ts 는 KST naive 로 저장돼 있으므로 비교 전 tzinfo 제거.
        혹시 이미 문자열로 들어오는 경우(ISO Z 포맷)도 안전하게 처리.
        """
        if isinstance(v, str):
            v = datetime.fromisoformat(v.replace("Z", "+00:00"))
        if hasattr(v, "tzinfo") and v.tzinfo is not None:
            return v.replace(tzinfo=None)
        return v

    try:
        for r in con.execute(
            "SELECT repo, ts FROM deploys WHERE ts >= ? AND ts <= ?",
            [_to_naive(cur_w["start"]), _to_naive(cur_w["end"])],
        ).fetchall():
            _deploy_ts_by_repo.setdefault(r[0], []).append(r[1])
    except Exception as _e:
        console.log(f"[yellow]deploys 조회 실패: {_e}[/]")

    def _is_deploy_correlated(
        panel_title: str,
        candidate_points: list[dict],
    ) -> bool:
        """배포 시각과 cur 윈도우 이상이 상관 있는지 판단.

        이상 발생 시각이 명확히 있어야만 판단한다. 단순히 "현재 2주 윈도우 안에 배포가 있음"만으로
        CPU/Memory spike 를 강등하면, 배포와 며칠 떨어진 진짜 이상도 info 로 내려갈 수 있다.
        """
        from ..deploys import infer_repo
        repo = infer_repo(panel_title)
        ts_list = _deploy_ts_by_repo.get(repo or "", [])
        if not ts_list or not candidate_points:
            return False

        delta = _td(minutes=_DEPLOY_NEAR_MIN)
        for ap in candidate_points:
            ap_ts_raw = ap.get("ts")
            try:
                ap_ts = datetime.fromisoformat(ap_ts_raw.replace("Z", "+00:00")).replace(tzinfo=None)
            except Exception:
                return False
            if not any(abs(ap_ts - d) <= delta for d in ts_list):
                return False
        return True

    # API Gateway Error Count 는 같은 ApiId 의 "요청 수" 평균과 나눠 rate 로 판단한다.
    _apigw_traffic_mean_by_api: dict[str, float] = {}
    try:
        rows = con.execute(
            """
            WITH per_series AS (
                SELECT COALESCE(json_extract_string(s.labels, '$.ApiId'), '') AS api_id,
                       s.series_key,
                       AVG(sa.value) AS mean_value
                FROM samples sa
                JOIN series s ON s.panel_id = sa.panel_id AND s.series_key = sa.series_key
                JOIN panels p ON p.panel_id = sa.panel_id
                WHERE p.title = '요청 수' AND sa.ts >= ? AND sa.ts < ?
                GROUP BY api_id, s.series_key
            )
            SELECT api_id, SUM(mean_value) FROM per_series GROUP BY api_id
            """,
            [_to_naive(cur_w["start"]), _to_naive(cur_w["end"])],
        ).fetchall()
        _apigw_traffic_mean_by_api = {api_id or "": float(v or 0) for api_id, v in rows}
    except Exception as _e:
        console.log(f"[yellow]API Gateway 요청 수 매핑 실패: {_e}[/]")
    _apigw_traffic_mean_global = (
        sum(_apigw_traffic_mean_by_api.values()) if _apigw_traffic_mean_by_api else None
    )

    with Progress(
        SpinnerColumn(),
        TextColumn("[bold]{task.description}"),
        BarColumn(),
        TextColumn("{task.completed}/{task.total}"),
        TimeElapsedColumn(),
        console=console,
        transient=True,
    ) as prog:
        task = prog.add_task("이상 탐지", total=len(series_rows))
        for panel_id, title, panel_type, ds_type, series_key, labels_json in series_rows:
            cur = _load_series_window(con, panel_id, series_key, cur_w["start"], cur_w["end"])
            if compare_previous:
                prev = _load_prev_window_matched(con, panel_id, series_key, prev_w["start"], prev_w["end"])
            else:
                prev = pd.Series(dtype=float)

            cur_stats = WindowStats.from_values(cur.values)
            prev_stats = WindowStats.from_values(prev.values)
            diff = WindowDiff(current=cur_stats, previous=prev_stats)
            diff_d = diff.to_dict()

            # within-window baseline 룰 용 — cur 자체 p50 (median).
            import numpy as _np
            _cur_p50 = float(_np.quantile(cur.values, 0.5)) if len(cur.values) > 0 else None

            # labels 파싱 — Latency Max/Avg/Min, SLI 등에서 series 구분 용
            _labels = json.loads(labels_json) if labels_json else {}
            _series_label = _labels.get("Series") or _labels.get("name") or ""
            _sibling_traffic_mean = None
            if title == "Error Count":
                _api_id = _labels.get("ApiId") or ""
                _sibling_traffic_mean = _apigw_traffic_mean_by_api.get(_api_id) or _apigw_traffic_mean_global

            # 윈도우 임계치 룰 (패널 카테고리별 분기)
            flags = apply_threshold_rules(
                panel_title=title,
                cur_mean=cur_stats.mean,
                cur_max=cur_stats.max,
                prev_mean=prev_stats.mean,
                mean_pct=diff.mean_pct,
                max_pct=diff.max_pct,
                thresholds_cfg=thresholds_cfg,
                cur_min=cur_stats.min,
                cur_p50=_cur_p50,
                cur_p95=cur_stats.p95,
                series_label=_series_label,
                sibling_traffic_mean=_sibling_traffic_mean,
            )

            # 시점 이상 (z-score)
            # severity=info — zscore 발동만으로 'warn' 분류하지 않음 (2026-05-27 변경).
            # 이유: CPU 같이 평탄한 baseline + 가끔 99% 단발 spike 시계열은 σ 가 매우 작아
            # spike 1건만 있어도 자동 |z|≥3 매칭됨. 평균 변화 -0.3% 인 케이스도 무조건 warn 으로
            # 끌어올려져 의미 없는 alert 가 다수 발생했음. 진짜 warn 은 절대 임계 / 변화율 룰이
            # 별도로 잡고, zscore 는 anomaly_points 좌표만 차트에 표시하는 정보성으로 둠.
            z_points = detect_zscore_anomalies(cur, threshold=zscore_thr)
            if not z_points.empty:
                flags.append(
                    AnomalyFlag(
                        severity="info",
                        rule="zscore",
                        message=f"|z|≥{zscore_thr} 시점 {len(z_points)}개 (정보성)",
                    )
                )

            # STL
            stl_points = pd.DataFrame()
            if stl_enabled:
                stl_points = detect_stl_anomalies(cur, period=stl_period, residual_z_threshold=zscore_thr)
                if not stl_points.empty:
                    flags.append(
                        AnomalyFlag(
                            severity="info",
                            rule="stl_residual",
                            message=f"STL 잔차 이상 시점 {len(stl_points)}개",
                        )
                    )

            anomaly_points = [
                {"ts": _ts_to_iso(r.ts), "value": float(r.value), "zscore": float(r.zscore), "method": "zscore"}
                for r in z_points.itertuples()
            ]
            if not stl_points.empty:
                anomaly_points.extend(
                    {
                        "ts": _ts_to_iso(r.ts),
                        "value": float(r.value),
                        "zscore": float(r.zscore),
                        "residual": float(r.residual),
                        "method": "stl",
                    }
                    for r in stl_points.itertuples()
                )

            # 배포 직후 단발 spike 룰 — 원인이 된 시각이 배포 ±N분 안에 있으면 warn → info 강등.
            # threshold 절대 임계 위반(crit)은 강등 대상 아님. 회복 다운그레이드와 별개로 동작.
            _deploy_candidate_points = anomaly_points
            _warn_flags = [f for f in flags if f.severity == "warn"]
            if _warn_flags and all((f.metric or "") == "max_pct" for f in _warn_flags) and not cur.empty:
                _max_ts = cur.idxmax()
                _deploy_candidate_points = [{"ts": _ts_to_iso(_max_ts), "value": float(cur.loc[_max_ts])}]
            deploy_correlated = _is_deploy_correlated(title, _deploy_candidate_points)
            if deploy_correlated:
                flags = [
                    AnomalyFlag(
                        severity="info" if f.severity == "warn" else f.severity,
                        rule=f.rule,
                        message=f.message + " (배포 시각 부근, info 강등)",
                        metric=f.metric,
                    )
                    for f in flags
                ]

            # 🚨 배포와 무관한 큰 단발 spike → warn 승격 (사용자 피드백 2026-06-12).
            # CLAUDE.md severity 정의: '통계적 spike'=Warn, 'zscore 단독/배포 부근 spike'=Info.
            # "평소와 다른 갑작스런 튐"이 핵심 신호인데 zscore/stl 은 기본 info 라 묻혔음.
            # 노이즈(작은 σ 평탄선의 미세 spike) 방지: 배포 미연관 + 현재 info 만 + spike peak 이
            # 평소(p95) 의 N배(기본 3) 이상일 때만 승격. 단발 큰 튐만 잡고 잔노이즈는 제외.
            if (not deploy_correlated) and anomaly_points:
                _stat_only = (
                    any(f.rule in ("zscore", "stl_residual") for f in flags)
                    and not any(f.severity in ("warn", "crit") for f in flags)
                )
                _cur_p95 = (diff_d.get("current") or {}).get("p95")
                _spike_mult = float(anomaly_cfg.get("undeployed_spike_p95_mult", 3.0))
                if _stat_only and _cur_p95 and _cur_p95 > 0:
                    _peak = max((ap.get("value") or 0) for ap in anomaly_points)
                    if _peak >= _cur_p95 * _spike_mult:
                        flags.append(AnomalyFlag(
                            severity="warn", rule="undeployed_spike", metric="max",
                            message=(f"배포 무관 단발 spike — 평소(p95 {_cur_p95:.0f}) 대비 "
                                     f"{_peak / _cur_p95:.0f}배(peak {_peak:.0f}) 튐, 확인 권장"),
                        ))

            # Slow API 절대 응답시간 경보 (사용자 정책 2026-06-26): 평소 대비 spike 가 아니어도,
            # 응답 자체가 느리면(상시 느림/피크) WARN. 기존 baseline_spike 룰은 '갑자기 튄' 것만 잡아
            # '계속 3~5초씩 걸리는 상시 느림'(예: Coupon Slow API)을 놓쳤음. (단위는 초; Node Mobile 은 ms·정책상 제외)
            if "Slow API" in (title or "") and not (title or "").startswith("Node Mobile"):
                _sc = diff_d.get("current") or {}
                _s_p95 = _sc.get("p95")
                _s_max = _sc.get("max")
                _s_n = int(_sc.get("count") or 0)   # 표본 수 — Slow API 는 느린 요청만 sparse 하게 기록됨
                _slow_p95_bar = float(anomaly_cfg.get("slow_api_p95_warn_sec", 3.0))     # 상시 느림 p95
                _slow_max_bar = float(anomaly_cfg.get("slow_api_max_warn_sec", 5.0))     # 느린 요청 최대
                _slow_min_n = int(anomaly_cfg.get("slow_api_p95_min_samples", 10))       # '상시' 판정 최소 표본
                _slow_why = []
                # (A) 상시 느림 — 표본 충분(≥N)하고 p95 높을 때만. 표본 1~2개면 mean=max=p95 라
                #     '평균/p95'가 호도됨(예: /order/prepare 1건 8.3초) → 상시로 판정하지 않음.
                if _s_p95 is not None and _s_p95 >= _slow_p95_bar and _s_n >= _slow_min_n:
                    _slow_why.append(f"상시 느림 — p95 {_s_p95:.1f}초 ({_s_n}건)")
                # (B) 느린 요청 발생 — 표본 적어도 최대가 길면. 단 '평균'이 아니라 'N건·최대'로 정직하게.
                if _s_max is not None and _s_max >= _slow_max_bar:
                    _slow_why.append(f"느린 요청 {_s_n}건 · 최대 {_s_max:.1f}초")
                if _slow_why and not any(f.rule == "slow_api:slow_response" for f in flags):
                    flags.append(AnomalyFlag(
                        severity="warn", rule="slow_api:slow_response", metric="max",
                        message=f"응답 느림 — {' · '.join(_slow_why)}"))

            # Slow API 는 1초 이상만 경보 대상 (사용자 정책 2026-06-12).
            # "(0.5초+)" 같은 1초 미만 패널은 sub-1s slow 까지 포함하므로 **상대 spike** 룰은 info 로 강등.
            # 단 절대 임계 룰(slow_api:slow_response, p95≥3s/max≥5s)은 이미 1초+ 가 확정이므로 유지한다.
            # (안 그러면 0.5초 패널의 /user/logout 상시 5초 같은 진짜 느림이 통째로 억제됨 — 2026-07-10 보정.)
            _slow_m = re.search(r"Slow API.*\(\s*([\d.]+)\s*초", title or "")
            if _slow_m and float(_slow_m.group(1)) < 1.0:
                flags = [
                    f if f.rule == "slow_api:slow_response"
                    else AnomalyFlag(
                        severity="info" if f.severity in ("warn", "crit") else f.severity,
                        rule=f.rule,
                        message=f.message + " (Slow API 1초 미만 패널 — 상대 spike 경보 제외, info)",
                        metric=f.metric,
                    )
                    for f in flags
                ]

            sev = severity_rank(flags)
            results.append(
                {
                    "panel_id": panel_id,
                    "title": title,
                    "panel_type": panel_type,
                    "datasource_type": ds_type,
                    "series_key": series_key,
                    "labels": json.loads(labels_json) if labels_json else {},
                    "diff": diff_d,
                    "flags": [asdict(f) for f in flags],
                    "severity": sev,
                    "anomaly_points": anomaly_points,
                    "deploy_correlated": deploy_correlated,
                    "priority": priority_score(diff_d),
                }
            )
            prog.advance(task)

    con.close()

    # 원인 후보 추출 (Phase A: 시간 매칭 + 도메인 룰)
    corr_cfg = cfg.get("correlation") or {}
    rules = load_domain_rules(cfg)
    if rules:
        apply_correlation(
            results,
            rules,
            time_window_minutes=int(corr_cfg.get("time_window_minutes", 10)),
        )
        with_corr = sum(1 for r in results if r.get("correlated_anomalies"))
        console.log(f"[cyan]원인 후보[/] {with_corr}/{len(results)} 시리즈에 매칭")

    # 우선순위 정렬 (crit→warn→info→ok 안에서 priority 내림차순)
    sev_order = {"crit": 0, "warn": 1, "info": 2, "ok": 3}
    results.sort(
        key=lambda r: (
            sev_order.get(r["severity"], 9),
            -(r["priority"] if r["priority"] != float("inf") else 1e18),
        )
    )

    from ..time_utils import kst_now_aware
    out = {
        "generated_at": kst_now_aware().isoformat(),
        "window": {
            "current": {"start": cur_w["start"].isoformat(), "end": cur_w["end"].isoformat()},
            "previous": {"start": prev_w["start"].isoformat(), "end": prev_w["end"].isoformat()},
            "duration_seconds": w["duration"].total_seconds(),
            "offset_seconds": w["offset"].total_seconds(),
            "step_seconds": w["step"].total_seconds(),
        },
        "summary": {
            "total_series": len(results),
            "by_severity": {
                "crit": sum(1 for r in results if r["severity"] == "crit"),
                "warn": sum(1 for r in results if r["severity"] == "warn"),
                "info": sum(1 for r in results if r["severity"] == "info"),
                "ok": sum(1 for r in results if r["severity"] == "ok"),
            },
        },
        "series": results,
    }
    return out


def run_analyze(cfg: dict[str, Any], *, console: Console | None = None, **window_overrides) -> Path:
    console = console or Console()
    result = analyze_all(cfg, console=console, **window_overrides)

    out_dir = Path(cfg["storage"].get("duckdb_path", "data/")).parent
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "analysis.json"

    def _default(o):
        if isinstance(o, float) and math.isinf(o):
            return "inf" if o > 0 else "-inf"
        return str(o)

    with out_path.open("w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2, default=_default)
    console.log(
        f"[green]분석 완료[/] {out_path} "
        f"(crit={result['summary']['by_severity']['crit']}, "
        f"warn={result['summary']['by_severity']['warn']}, "
        f"info={result['summary']['by_severity']['info']})"
    )
    return out_path
