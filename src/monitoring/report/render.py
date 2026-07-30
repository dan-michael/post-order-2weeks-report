"""HTML 리포트 렌더러.

analysis.json + DuckDB samples → self-contained HTML.

- 이상(crit/warn/info) 시리즈는 인터랙티브 Plotly 차트 + 카드
- 정상(ok) 시리즈는 접힌 섹션의 테이블만 (페이지 무거워지지 않게)
- Plotly JS 는 한 번만 inline → 자족적 단일 파일
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd
import plotly.graph_objects as go
from jinja2 import Environment, FileSystemLoader, select_autoescape
from plotly.offline import get_plotlyjs
from rich.console import Console


# 상단 root_cause 요약 + 휴리스틱 자연어 진단 전용 보조 패턴.
# ⚠️ 패널 카드의 log_breakdown(상세 카테고리·cause·URL 등)은 단일 source인
#    src/monitoring/sources/tempo.py: CATEGORY_RULES 를 사용한다 (raw_logs.category_sig).
#    이 목록은 "상단 요약 카드(by_domain)와 _generate_panel_diagnosis 의 자연어 추론" 에서만
#    사용되며, 일부 도메인-친화적 라벨(예: "RDS 연결 실패", "HikariCP Pool 고갈")이
#    이미 다양한 곳에 노출돼 있어 유지한다. 새 패턴 추가는 CATEGORY_RULES 쪽이 정답.
ROOT_CAUSE_PATTERNS = [
    ("RDS 연결 실패",       r"Socket fail to connect.*host=(?P<host>[\w.-]+)"),
    ("HikariCP Pool 고갈",  r"HikariPool-\d+ - Connection is not available"),
    ("MySQL Lock 대기 초과", r"Lock wait timeout exceeded"),
    ("외부 호출 Timeout",   r"TimeoutException.*Did not observe"),
    ("Kafka Dead Record",   r"Dead Record id:"),
    ("문자 인코딩 오류",     r"Incorrect string value"),
    ("Braze API 실패",      r"Braze canvas trigger failed"),
]


def _table_exists(con: duckdb.DuckDBPyConnection, table_name: str) -> bool:
    try:
        return bool(con.execute(
            "SELECT 1 FROM information_schema.tables WHERE table_name = ? LIMIT 1",
            [table_name],
        ).fetchone())
    except Exception:
        return False


def _empty_bucket() -> dict:
    return {"count": 0, "services": {}, "hosts": set(), "sample": None}


def build_root_cause_section(
    duckdb_path: str,
    *,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
) -> dict:
    """raw_logs 테이블에서 분석 윈도우 동안의 ERROR/WARN 원인을 도메인별로 분류.

    window_start/end 가 주어지면 그 시간 범위로 raw_logs.ts 를 필터링.
    None 이면 (구버전 호환) 누적 raw_logs 전체를 읽는데, 이 경로는 "이번 스프린트" 라벨과
    의미가 다르므로 새 코드 경로에서는 반드시 윈도우를 넘기는 것이 옳다.
    raw_logs.ts 는 KST naive 로 저장돼 있다 — aware 가 들어오면 tzinfo 제거.

    반환:
      {
        "enabled": bool,
        "total_logs": int, "error_logs": int, "affected_panels": int,
        "by_domain": {"Order (주문)": [category dict, ...], ...},
        "overall": [category dict, ...]   # 전체 합산 (헤더 요약용)
      }
    """
    con = duckdb.connect(duckdb_path, read_only=True)
    if _table_exists(con, "raw_log_panel_links"):
        sql = """
            SELECT p.title, r.level,
                   COALESCE(r.message, '') AS msg,
                   json_extract_string(r.fields, '$.logger_name') AS logger,
                   json_extract_string(r.fields, '$.stack_trace') AS stack
            FROM raw_logs r
            JOIN raw_log_panel_links l
              ON l.log_index = r.log_index AND l.log_id = r.log_id
            JOIN panels p ON l.source_panel_id = p.panel_id
        """
    else:
        sql = """
            SELECT p.title, r.level,
                   COALESCE(r.message, '') AS msg,
                   json_extract_string(r.fields, '$.logger_name') AS logger,
                   json_extract_string(r.fields, '$.stack_trace') AS stack
            FROM raw_logs r JOIN panels p ON r.source_panel_id = p.panel_id
        """
    params: list = []
    if window_start is not None and window_end is not None:
        _ws = window_start.replace(tzinfo=None) if window_start.tzinfo else window_start
        _we = window_end.replace(tzinfo=None) if window_end.tzinfo else window_end
        sql += " WHERE r.ts >= ? AND r.ts <= ?"
        params = [_ws, _we]
    rows = con.execute(sql, params).fetchall()
    con.close()

    if not rows:
        return {"enabled": False}

    # 도메인별 → 카테고리별 bucket
    by_domain: dict[str, dict[str, dict]] = {}
    overall_buckets: dict[str, dict] = {}
    total_logs = len(rows)
    error_only = 0
    services_affected: set[str] = set()

    def _categorize(combined_msg: str) -> tuple[str, dict | None]:
        for cat_name, pat in ROOT_CAUSE_PATTERNS:
            m = re.search(pat, combined_msg)
            if m:
                return cat_name, m
        return "기타", None

    for title, level, msg, logger, stack in rows:
        if level == "ERROR":
            error_only += 1
        services_affected.add(title)
        combined = f"{msg or ''} {stack or ''}"

        # 1) 도메인 분류 (헤더 row 기반)
        domain = "기타"
        for pat, name in CATEGORY_PATTERNS:
            if pat.search(title):
                domain = name
                break

        # 2) 원인 카테고리
        cat_name, m = _categorize(combined)

        # 도메인 bucket
        domain_dict = by_domain.setdefault(domain, {})
        b = domain_dict.setdefault(cat_name, _empty_bucket())
        b["count"] += 1
        b["services"][title] = b["services"].get(title, 0) + 1
        if m and "host" in (m.groupdict() or {}) and m.group("host"):
            b["hosts"].add(m.group("host"))
        if b["sample"] is None:
            b["sample"] = {"msg": (msg or "")[:200], "logger": logger}

        # overall bucket
        ob = overall_buckets.setdefault(cat_name, _empty_bucket())
        ob["count"] += 1
        ob["services"][title] = ob["services"].get(title, 0) + 1
        if m and "host" in (m.groupdict() or {}) and m.group("host"):
            ob["hosts"].add(m.group("host"))
        if ob["sample"] is None:
            ob["sample"] = {"msg": (msg or "")[:200], "logger": logger}

    def _to_list(bucket_dict: dict[str, dict]) -> list[dict]:
        out = []
        for name, b in bucket_dict.items():
            if b["count"] == 0:
                continue
            out.append({
                "name": name,
                "count": b["count"],
                "services": sorted(b["services"].items(), key=lambda x: -x[1])[:8],
                "hosts": sorted(b["hosts"])[:5],
                "sample": b["sample"],
            })
        out.sort(key=lambda c: -c["count"])
        return out

    return {
        "enabled": True,
        "total_logs": total_logs,
        "error_logs": error_only,
        "affected_panels": len(services_affected),
        "by_domain": {d: _to_list(cats) for d, cats in by_domain.items()},
        "overall": _to_list(overall_buckets),
    }


# row 제목(이모지 포함) 기반 카테고리 추론 — 사용자가 명확히 이해할 수 있는 도메인명 사용
CATEGORY_PATTERNS = [
    (re.compile(r"^Order ", re.I), "Order (주문)"),
    (re.compile(r"^Coupon", re.I), "Coupon (쿠폰)"),
    (re.compile(r"^Node Mobile", re.I), "Node Mobile (모바일 API)"),
    (re.compile(r"^User ", re.I), "User (사용자)"),
    (re.compile(r"^(Agent|DB )", re.I), "뿌리오 SMS Agent (외부 발송)"),
    (re.compile(r"^Crm ", re.I), "CRM (Braze/캠페인)"),
    (re.compile(r"(token|user-expire)", re.I), "AWS Lambda (인증)"),
    (re.compile(r"^(요청 수|Latency|Error Count)", re.I), "AWS API Gateway"),
    (re.compile(r"(EngineCPU|Cache|TTL이|Memory \(stat\)|사용 중인 용량)", re.I), "User Redis"),
    (re.compile(r"^(CPU\(|Connection|FreeStorageSpace|ReplicaLag)", re.I), "RDS (DB 인스턴스)"),
    (re.compile(r"(Consumer Group Lag|분당 메시지)", re.I), "Kafka"),
    (re.compile(r"^(LCP|CLS|TBT)", re.I), "Lighthouse (프론트 성능)"),
]


def _category(title: str) -> str:
    for pat, name in CATEGORY_PATTERNS:
        if pat.search(title):
            return name
    return "기타"


def _fmt_num(v) -> str:
    if v is None:
        return "—"
    if isinstance(v, str):
        return v
    if isinstance(v, float):
        if math.isnan(v):
            return "—"
        if math.isinf(v):
            return "∞"
        if abs(v) >= 1_000_000:
            return f"{v:,.0f}"
        if abs(v) >= 1000:
            return f"{v:,.1f}"
        return f"{v:.3f}" if abs(v) < 1 else f"{v:.2f}"
    return str(v)


def _fmt_pct(v) -> str:
    if v is None:
        return "—"
    if isinstance(v, str):
        if v in ("inf", "-inf"):
            return "🔼∞" if v == "inf" else "🔽-∞"
        return v
    if isinstance(v, float):
        if math.isnan(v):
            return "—"
        if math.isinf(v):
            return "🔼∞" if v > 0 else "🔽-∞"
        sign = "+" if v >= 0 else ""
        return f"{sign}{v:.1f}%"
    return str(v)


def _pct_class(v) -> str:
    if v is None or isinstance(v, str):
        return "pct-up" if v == "inf" else "pct-flat"
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return "pct-up" if (isinstance(v, float) and v > 0) else "pct-flat"
    if v >= 5:
        return "pct-up"
    if v <= -5:
        return "pct-down"
    return "pct-flat"


def _stat_rows(diff: dict) -> list[dict]:
    cur = diff.get("current") or {}
    prev = diff.get("previous") or {}
    keys = [("mean", "mean_pct"), ("p95", "p95_pct"), ("max", "max_pct"), ("sum", "sum_pct"), ("count", None)]
    out = []
    for stat_key, pct_key in keys:
        pct_val = diff.get(pct_key) if pct_key else None
        out.append(
            {
                "label": stat_key,
                "current": _fmt_num(cur.get(stat_key)),
                "previous": _fmt_num(prev.get(stat_key)),
                "pct": _fmt_pct(pct_val) if pct_key else "",
                "pct_class": _pct_class(pct_val) if pct_key else "pct-flat",
            }
        )
    return out


def _load_series_window(
    con: duckdb.DuckDBPyConnection, panel_id: int, series_key: str, start: datetime, end: datetime
) -> pd.Series:
    # DB ts 는 KST naive. start/end 가 aware (+09:00) 로 들어오면 DuckDB 가 자동 변환하면서
    # 9시간 어긋난 윈도우로 검색될 위험 → 명시적으로 tzinfo 제거 후 비교.
    _s = start.replace(tzinfo=None) if start.tzinfo else start
    _e = end.replace(tzinfo=None) if end.tzinfo else end
    df = con.execute(
        """
        SELECT ts, value FROM samples
        WHERE panel_id = ? AND series_key = ? AND ts >= ? AND ts < ?
        ORDER BY ts
        """,
        [panel_id, series_key, _s, _e],
    ).fetch_df()
    if df.empty:
        return pd.Series(dtype=float)
    # utc=True 로 강제 라벨링하면 KST wall-clock 이 UTC 로 라벨링돼 Plotly/anomaly_ts/deploy_line 이
    # 9시간 어긋날 위험. naive Timestamp 유지하고 표시 측에서 KST 그대로 보여줌.
    return pd.Series(df["value"].values, index=pd.to_datetime(df["ts"].values))


def _spike_pad(s: pd.Series, gap_seconds: int = 60) -> pd.Series:
    """sparse counter 시계열을 0 baseline spike 형태로 변환.

    CloudWatch 5xx/4xx/ERROR 카운트 메트릭은 '0인 시점은 데이터포인트를 안 보냄'(sparse).
    이를 mode='lines'로 그대로 이으면 멀리 떨어진 두 발생 지점을 직선으로 연결해
    spike(예: 252건)가 묻혀 평평하게 보인다.
    각 실제 데이터포인트 양옆 gap_seconds 위치에 0 을 삽입하면, 발생 지점이
    0 baseline 에서 솟구친 뾰족한 spike 로 표현되어 '평소와 다른 순간'이 한눈에 보인다.
    (missing=0events 가 카운트 메트릭의 의미상 정확하므로 0 삽입이 올바름.)
    """
    if s.empty:
        return s
    pts: dict = {}
    existing = set(s.index)
    for t, v in s.items():
        pts[t] = v
        before = t - pd.Timedelta(seconds=gap_seconds)
        after = t + pd.Timedelta(seconds=gap_seconds)
        if before not in existing:
            pts.setdefault(before, 0.0)
        if after not in existing:
            pts.setdefault(after, 0.0)
    return pd.Series(pts).sort_index()


def _downsample_series(s, max_points: int = 800):
    """차트용 다운샘플 — 버킷별 min+max 를 원본 시각 그대로 보존(스파이크·딥 유지).

    2주 차트는 ~1000px 폭이라 5분 간격 4000+ 포인트가 어차피 겹친다. 버킷마다 최소·최대
    2점만 남겨도 시각상 동일하면서 임베드 용량이 수배 감소. 임계 이하면 원본 그대로.
    """
    if s is None or len(s) <= max_points:
        return s
    n = len(s)
    n_buckets = max(1, max_points // 2)  # 버킷당 min+max 2점
    vals = s.values
    keep: set[int] = set()
    size = n / n_buckets
    for b in range(n_buckets):
        lo = int(b * size)
        hi = int((b + 1) * size)
        if hi <= lo:
            continue
        chunk = vals[lo:hi]
        keep.add(lo + int(chunk.argmin()))
        keep.add(lo + int(chunk.argmax()))
    return s.iloc[sorted(keep)]


def _round_vals(s):
    """임베드 float 정밀도 축소 — 4 유효 느낌으로 반올림(용량↓, 시각 무손실)."""
    try:
        return s.round(4)
    except Exception:
        return s


def _build_multi_figure(
    series_data: list[dict],
    *,
    offset_seconds: float,
    deploys_current: list[dict] | None = None,
    deploys_previous: list[dict] | None = None,
    is_count_metric: bool = False,
    window_start=None,
    window_end=None,
    chart_max_points: int = 800,
    show_anomaly_markers: bool = False,
) -> go.Figure:
    """한 patrn 의 여러 시리즈를 1개 차트에 trace 로 묶음.

    series_data: [{label, cur: pd.Series, prev: pd.Series, anomaly_points: [...]}]
    deploys_current/previous: [{ts, pr_number, title, author, repo}] — vertical line 으로 표시
    is_count_metric: True 면 sparse counter (5xx/4xx/ERROR Log 등) — 0-spike pad + markers 로 그려
                     발생 spike 가 묻히지 않게 한다.
    """
    fig = go.Figure()
    palette = [
        "#dc2626", "#1d4ed8", "#16a34a", "#9333ea", "#ea580c",
        "#0891b2", "#db2777", "#65a30d", "#4338ca", "#b45309",
    ]
    # 카운트 메트릭이면 발생 지점을 markers 로도 표시 + 0 baseline spike, area fill 로 강조.
    _mode = "lines+markers" if is_count_metric else "lines"
    # 가용영역(AZ: ap-northeast-2a/b/c 등)별 시리즈는 기본 숨김(legendonly) — 범례 클릭 시 켜짐.
    # 전체(=비-AZ, 예: HTTPCode_Target_5XX_Count) 시리즈가 하나라도 있을 때만 적용(없으면 빈 차트 방지).
    _az_re = re.compile(r"ap-[a-z]+east-\d[a-d]\b")
    _has_total = any(not _az_re.search(str(sd.get("label", ""))) for sd in series_data)
    for i, sd in enumerate(series_data):
        color = palette[i % len(palette)]
        label = sd["label"]
        cur = sd["cur"]
        prev = sd["prev"]
        # AZ 세분 시리즈면 기본 숨김(전체 지표만 기본 노출, 궁금하면 범례 클릭)
        _vis = "legendonly" if (_has_total and bool(_az_re.search(str(label)))) else True
        if is_count_metric:
            cur = _spike_pad(cur)
            prev = _spike_pad(prev)
        # 용량 축소: 버킷별 min+max 다운샘플 + float 정밀도 반올림 (스파이크 보존, 시각 무손실)
        cur = _round_vals(_downsample_series(cur, chart_max_points))
        prev = _round_vals(_downsample_series(prev, chart_max_points))
        if not prev.empty:
            shifted_idx = prev.index + pd.Timedelta(seconds=offset_seconds)
            fig.add_trace(
                go.Scatter(
                    x=shifted_idx, y=prev.values, mode="lines",
                    name=f"{label} 지난번",
                    line=dict(color=color, dash="dot", width=1.2),
                    opacity=0.5, visible=_vis,
                    legendgroup=label, showlegend=True,
                    hovertemplate="%{x|%Y-%m-%d %H:%M}<br>" + label + " 지난번 %{y:.2f}<extra></extra>",
                )
            )
        if not cur.empty:
            fig.add_trace(
                go.Scatter(
                    x=cur.index, y=cur.values, mode=_mode,
                    name=f"{label} 이번",
                    line=dict(color=color, width=2),
                    marker=dict(color=color, size=5) if is_count_metric else None,
                    fill="tozeroy" if is_count_metric else None,
                    visible=_vis,
                    legendgroup=label, showlegend=True,
                    hovertemplate="%{x|%Y-%m-%d %H:%M}<br>" + label + " 이번 %{y:.2f}<extra></extra>",
                )
            )
        # anomaly markers — zscore/stl 통계 이상점 X 표시. 기본 OFF(노이즈·무용).
        # 선이 이미 spike 를 보여주고, 중요한 튐은 undeployed_spike warn 룰이 잡으므로 기본 숨김.
        pts = sd.get("anomaly_points") or []
        if show_anomaly_markers and pts:
            ax = [pd.Timestamp(p["ts"]) for p in pts]
            ay = [p["value"] for p in pts]
            fig.add_trace(
                go.Scatter(
                    x=ax, y=ay, mode="markers",
                    name=f"{label} 이상",
                    marker=dict(color="#fbbf24", size=9, line=dict(color=color, width=1.5), symbol="x"),
                    visible=_vis,
                    legendgroup=label, showlegend=False,
                    hovertemplate="%{x|%Y-%m-%d %H:%M}<br>%{y:.2f}<extra></extra>",
                )
            )
    # 배포 vertical line — Plotly add_vline 은 datetime 직접 처리 불안정 → add_shape + add_annotation 사용
    def _vline(ts_iso: str, *, dash: str, color: str, label: str, position: str, font_size: int, font_color: str, width: float, y: float | None = None, xanchor: str = "left"):
        fig.add_shape(
            type="line",
            xref="x", yref="paper",
            x0=ts_iso, x1=ts_iso, y0=0, y1=1,
            line=dict(color=color, dash=dash, width=width),
            layer="below",
        )
        # annotation y 위치: 인접 배포 라벨이 겹치지 않게 호출부에서 계단식 y 를 넘긴다.
        _yy = y if y is not None else (1.05 if position == "top" else -0.10)
        # xanchor: 오른쪽 끝 배포는 'right' 로 줘서 라벨이 왼쪽(차트 안)으로 뻗게 → 화면 밖 잘림 방지.
        fig.add_annotation(
            x=ts_iso, y=_yy,
            xref="x", yref="paper",
            text=label, showarrow=False,
            font=dict(size=font_size, color=font_color),
            xanchor=xanchor, yanchor=("bottom" if position == "top" else "top"),
        )

    def _naive(t):
        t = pd.Timestamp(t)
        return t.tz_localize(None) if t.tzinfo is not None else t

    def _xanchor_for(ts_ts) -> str:
        """배포 라벨은 기본 'center'(세로선 정중앙) — 한쪽으로 쏠려 보이지 않게.
        단 양 끝단(6%/94% 밖)은 화면 밖 잘림 방지로 left/right 로 anchor.

        deploy ts(tz-aware 가능)와 window 경계(naive) 타입 불일치 방지로 둘 다 naive 정규화.
        """
        if window_start is None or window_end is None:
            return "center"
        try:
            ws, we, t = _naive(window_start), _naive(window_end), _naive(ts_ts)
            frac = (t - ws) / (we - ws)
            if frac < 0.06:
                return "left"
            if frac > 0.94:
                return "right"
            return "center"
        except Exception:
            return "center"

    def _short_desc(d: dict, limit: int = 28) -> str:
        desc = (d.get("description") or "").strip()
        if not desc:
            return ""
        if len(desc) > limit:
            return desc[:limit] + "…"
        return desc

    def _pr_label(d: dict, *, suffix: str = "") -> str:
        """Plotly annotation text 용 PR 라벨. Plotly 는 <a href> 태그 지원."""
        pr = d.get("pr_number")
        repo = d.get("repo")
        if pr and repo:
            link = f'<a href="https://github.com/teampetfriends/{repo}/pull/{pr}">PR #{pr}{suffix}</a>'
            base = f"🚀 {link}"
        elif pr:
            base = f"🚀 PR #{pr}{suffix}"
        else:
            base = f"🚀 배포{suffix}"
        desc = _short_desc(d)
        return f"{base} — {desc}" if desc else base

    # 인접 배포가 시간상 겹치면 라벨이 포개져 안 보인다 → 시각순 정렬 후 y 를 3단 계단식으로 순환 배치.
    _top_levels = [1.04, 1.11, 1.18]
    _cur_sorted = sorted(
        [d for d in (deploys_current or []) if d.get("ts") is not None],
        key=lambda d: pd.Timestamp(d["ts"]),
    )
    # 차트 마커엔 'PR 번호 + 링크'만 (긴 제목은 카드 아래 '배포 이벤트' 목록으로). 짧아서 겹침 최소.
    def _pr_link(d: dict, *, rocket: bool) -> str:
        pr = d.get("pr_number")
        repo = d.get("repo")
        head = "🚀" if rocket else ""
        if pr and repo:
            return f'{head}<a href="https://github.com/teampetfriends/{repo}/pull/{pr}">PR #{pr}</a>'
        if pr:
            return f"{head}PR #{pr}"
        return f"{head}배포"

    for i, d in enumerate(_cur_sorted):
        _ts = pd.Timestamp(d["ts"])
        _vline(
            _ts.isoformat(),
            dash="dash", color="#10b981", label=_pr_link(d, rocket=True),
            position="top", font_size=10, font_color="#065f46", width=1.5,
            y=_top_levels[i % len(_top_levels)], xanchor=_xanchor_for(_ts),
        )
    _bot_levels = [-0.10, -0.16, -0.22]
    _prev_sorted = sorted(
        [d for d in (deploys_previous or []) if d.get("ts") is not None],
        key=lambda d: pd.Timestamp(d["ts"]),
    )
    for i, d in enumerate(_prev_sorted):
        _ts_shifted = pd.Timestamp(d["ts"]) + pd.Timedelta(seconds=offset_seconds)
        _vline(
            _ts_shifted.isoformat(), dash="dot", color="#9ca3af", label=_pr_link(d, rocket=False),
            position="bottom", font_size=9, font_color="#6b7280", width=1,
            y=_bot_levels[i % len(_bot_levels)], xanchor=_xanchor_for(_ts_shifted),
        )

    # 위쪽: legend(y=1.20) + 배포 annotation(y=1.05) 두 줄 공간 확보 → margin t 늘림
    # 아래쪽: x축 라벨 + 배포 annotation(y=-0.10) → margin b 늘림
    # 배포 라벨 3단 계단식(top 1.18 / bottom -0.25) 공간 확보 → 위/아래 margin 확대, height ↑.
    fig.update_layout(
        height=440,
        margin=dict(l=40, r=20, t=110, b=95),
        showlegend=True,
        legend=dict(orientation="h", yanchor="bottom", y=1.26, xanchor="left", x=0, font=dict(size=10)),
        hovermode="x unified",
        # 날짜 라벨 일별 표시 — dtick=86400000ms(=1일). 라벨 빽빽해지므로 -45도 기울임.
        # range 를 분석 윈도우(예: 금~금)로 고정 — 미고정 시 이전 오버레이/패딩으로 일요일까지 늘어나
        # "일요일이 기준" 처럼 보이는 문제 방지. window_start/end 는 KST naive.
        xaxis=dict(
            showgrid=True, gridcolor="#eee",
            dtick=86400000, tickformat="%m-%d", tickangle=-45,
            range=([window_start, window_end] if (window_start is not None and window_end is not None) else None),
        ),
        yaxis=dict(showgrid=True, gridcolor="#eee"),
        plot_bgcolor="white",
    )
    return fig


def _diagnoses_window_matches(analysis: dict, data_dir: Path | str) -> bool:
    """diagnoses.json 의 analysis_window 가 현재 analysis.json window 와 일치하는지.

    True = 일치(또는 비교 불가) / False = 명확한 불일치. 불일치면 카드에 첨부하면 안 됨.
    """
    p = Path(data_dir) / "diagnoses.json"
    if not p.exists():
        return True
    try:
        with p.open("r", encoding="utf-8") as f:
            diag = json.load(f)
        dw = diag.get("analysis_window") or {}
        aw = analysis.get("window") or {}
        for label in ("current", "previous"):
            a_side = aw.get(label) or {}
            d_side = dw.get(label) or {}
            for key in ("start", "end"):
                av = a_side.get(key)
                dv = d_side.get(key)
                if av and dv and av != dv:
                    return False
        return True
    except Exception:
        return True


def load_diagnoses(data_dir: Path | str) -> dict[int, dict]:
    """data/diagnoses.json 이 있으면 panel_id → 진단 객체 매핑으로 반환.

    스킬(`/monitoring-diagnose`) 이 실행된 후에만 존재. 없으면 빈 dict.
    """
    p = Path(data_dir) / "diagnoses.json"
    if not p.exists():
        return {}
    try:
        with p.open("r", encoding="utf-8") as f:
            doc = json.load(f)
        out: dict[int, dict] = {}
        for pid, diag in (doc.get("by_panel_id") or {}).items():
            try:
                out[int(pid)] = diag
            except (TypeError, ValueError):
                continue
        return out
    except Exception:
        return {}


def load_synthesis(data_dir: Path | str) -> dict:
    """data/synthesis.json (종합 분석 — Executive Summary·사건·회귀·조치) 로드. 없으면 빈 dict.

    구조: one_line_conclusion / domain_rollup / panel_verdicts / incidents /
    regression_vs_prev / recommendations. panel_verdicts 는 panel_id(str) → 판정.
    """
    p = Path(data_dir) / "synthesis.json"
    if not p.exists():
        return {}
    try:
        with p.open("r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _generate_panel_diagnosis(
    panel_card: dict,
    raw_logs_for_domain: list[dict] | None = None,
) -> str:
    """patrn 카드의 자동 분석 의견 (자연어).

    - 어떤 시리즈가 가장 크게 변했는지
    - 동시 spike 매칭 (correlated_anomalies)
    - raw 로그 카테고리 추론
    """
    if panel_card["highest_severity"] == "ok":
        return ""

    series_list = panel_card["series_list"]
    title = panel_card["title"]
    parts: list[str] = []

    # 1. 가장 크게 변한 시리즈 식별
    top = sorted(
        series_list,
        key=lambda s: abs(s["diff"].get("mean_pct") or 0)
                       if isinstance(s["diff"].get("mean_pct"), (int, float))
                          and not math.isinf(s["diff"].get("mean_pct"))
                       else 1e15,
        reverse=True,
    )[:3]
    for s in top:
        diff = s["diff"]
        label = s.get("display_label") or s["series_key"][:50]
        mp = diff.get("mean_pct")
        xp = diff.get("max_pct")
        if mp is None and xp is None:
            continue
        mp_s = _fmt_pct(mp)
        xp_s = _fmt_pct(xp)
        cur_mean = diff.get("current", {}).get("mean")
        prev_mean = diff.get("previous", {}).get("mean")
        if cur_mean is not None and prev_mean is not None:
            parts.append(
                f"<b>{label}</b>: 평균 {prev_mean:.1f} → {cur_mean:.1f} ({mp_s}), 최대 {xp_s}"
            )

    # 2. 동시 spike 매칭 (correlated_anomalies)
    correlated = []
    for s in series_list:
        for c in s.get("correlated_anomalies") or []:
            correlated.append(c)
    if correlated:
        # rule_id 별 카운트 + 대표 candidate
        seen = set()
        msgs = []
        for c in correlated:
            key = (c.get("rule_id"), c.get("candidate_title"))
            if key in seen: continue
            seen.add(key)
            msgs.append(f"<b>{c.get('candidate_title')}</b>")
            if len(msgs) >= 4:
                break
        if msgs:
            parts.append("같은 시간대 동시 이상 발생: " + " · ".join(msgs))

    # 3. raw 로그 추론
    if raw_logs_for_domain:
        # 카테고리 분포
        cat_counts: dict[str, int] = {}
        for log in raw_logs_for_domain:
            cat_counts[log["category"]] = cat_counts.get(log["category"], 0) + 1
        top_cats = sorted(cat_counts.items(), key=lambda x: -x[1])[:3]
        if top_cats:
            cat_str = " · ".join(f"<b>{c}</b>({n})" for c, n in top_cats)
            parts.append(f"같은 도메인 raw 로그에서 발견된 패턴: {cat_str}")

    # 4. 추론 문장 (heuristic)
    inferences: list[str] = []
    if raw_logs_for_domain:
        cat_counts = {l["category"]: cat_counts.get(l["category"], 0) for l in raw_logs_for_domain}
        if cat_counts.get("RDS 연결 실패", 0) > 0 and cat_counts.get("HikariCP Pool 고갈", 0) > 0:
            inferences.append("→ RDS 서버 도달 실패로 인한 connection pool 고갈 가능성 높음")
        elif cat_counts.get("HikariCP Pool 고갈", 0) > 0:
            inferences.append("→ DB connection pool 고갈 (트래픽 폭증 또는 slow query 의심)")
        elif cat_counts.get("외부 호출 Timeout", 0) > 0:
            inferences.append("→ 외부 API 응답 지연 또는 네트워크 문제")
        elif cat_counts.get("Braze API 실패", 0) > 0:
            inferences.append("→ Braze 외부 서비스 timeout — CRM 캠페인 영향")
        elif cat_counts.get("문자 인코딩 오류", 0) > 0:
            inferences.append("→ DB 컬럼 인코딩 (utf8mb4) 미적용으로 인한 입력 거부")

    if "CPU" in title or "Memory" in title:
        cur = panel_card.get("max_cur_value") or 0
        if cur >= 85: inferences.append(f"→ {title} 절대값 {cur:.0f}% — 임계치 초과, 스케일 업/아웃 검토")

    if inferences:
        parts.extend(inferences)

    return " · ".join(parts)


def _build_figure(
    cur: pd.Series,
    prev: pd.Series,
    *,
    offset_seconds: float,
    anomaly_points: list[dict],
    series_label: str,
) -> go.Figure:
    fig = go.Figure()
    # previous 를 offset 만큼 앞당겨 같은 X축에 overlay
    if not prev.empty:
        shifted_idx = prev.index + pd.Timedelta(seconds=offset_seconds)
        fig.add_trace(
            go.Scatter(
                x=shifted_idx,
                y=prev.values,
                mode="lines",
                name="지난번",
                line=dict(color="#9ca3af", dash="dot", width=1.5),
                hovertemplate="%{x|%Y-%m-%d %H:%M}<br>지난번 %{y:.2f}<extra></extra>",
            )
        )
    if not cur.empty:
        fig.add_trace(
            go.Scatter(
                x=cur.index,
                y=cur.values,
                mode="lines",
                name="이번",
                line=dict(color="#dc2626", width=2),
                hovertemplate="%{x|%Y-%m-%d %H:%M}<br>이번 %{y:.2f}<extra></extra>",
            )
        )
    if anomaly_points:
        ax = [pd.Timestamp(p["ts"]) for p in anomaly_points]
        ay = [p["value"] for p in anomaly_points]
        texts = [f"{p.get('method', '')} z={p.get('zscore', 0):.1f}" for p in anomaly_points]
        fig.add_trace(
            go.Scatter(
                x=ax,
                y=ay,
                mode="markers",
                name="이상 시점",
                marker=dict(color="#fbbf24", size=10, line=dict(color="#92400e", width=1.5), symbol="x"),
                text=texts,
                hovertemplate="%{x|%Y-%m-%d %H:%M}<br>%{y:.2f}<br>%{text}<extra></extra>",
            )
        )
    fig.update_layout(
        height=260,
        margin=dict(l=40, r=20, t=20, b=30),
        showlegend=True,
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1, font=dict(size=10)),
        hovermode="x unified",
        # 날짜 라벨 일별 표시 — dtick=86400000ms(=1일). 라벨 빽빽해지므로 -45도 기울임.
        xaxis=dict(
            showgrid=True, gridcolor="#eee",
            dtick=86400000, tickformat="%m-%d", tickangle=-45,
        ),
        yaxis=dict(showgrid=True, gridcolor="#eee", title=series_label[:40]),
        plot_bgcolor="white",
    )
    return fig


def render_report(
    cfg: dict[str, Any],
    *,
    analysis_path: Path | str | None = None,
    output_path: Path | str | None = None,
    console: Console | None = None,
) -> Path:
    console = console or Console()
    data_dir = Path(cfg["storage"]["duckdb_path"]).parent
    analysis_path = Path(analysis_path or (data_dir / "analysis.json"))
    if not analysis_path.exists():
        raise FileNotFoundError(f"analysis.json 없음: {analysis_path} — 먼저 monitoring analyze 실행")

    with analysis_path.open("r", encoding="utf-8") as f:
        analysis = json.load(f)

    report_cfg = cfg.get("report") or {}
    out_dir = Path(report_cfg.get("output_dir", "reports"))
    out_dir.mkdir(parents=True, exist_ok=True)
    today = datetime.now().strftime("%Y-%m-%d_%H%M")
    output_path = Path(output_path or (out_dir / f"report_{today}.html"))

    con = duckdb.connect(cfg["storage"]["duckdb_path"], read_only=True)
    has_raw_log_links = _table_exists(con, "raw_log_panel_links")
    cur_w = analysis["window"]["current"]
    prev_w = analysis["window"]["previous"]
    cur_start = datetime.fromisoformat(cur_w["start"].replace("Z", "+00:00"))
    cur_end = datetime.fromisoformat(cur_w["end"].replace("Z", "+00:00"))
    prev_start = datetime.fromisoformat(prev_w["start"].replace("Z", "+00:00"))
    prev_end = datetime.fromisoformat(prev_w["end"].replace("Z", "+00:00"))
    offset_seconds = float(analysis["window"]["offset_seconds"])

    # 배포 이벤트 로드 (현재/이전 윈도우) — panel 차트 vertical line 으로 표시
    from collections import defaultdict as _defaultdict

    from ..deploys import infer_repo, load_in_window

    try:
        _dep_cur = load_in_window(cfg["storage"]["duckdb_path"], cur_start, cur_end)
        _dep_prev = load_in_window(cfg["storage"]["duckdb_path"], prev_start, prev_end)
    except Exception:
        _dep_cur, _dep_prev = [], []
    deploys_by_repo_cur: dict[str, list] = _defaultdict(list)
    deploys_by_repo_prev: dict[str, list] = _defaultdict(list)
    for d in _dep_cur:
        deploys_by_repo_cur[d["repo"]].append(d)
    for d in _dep_prev:
        deploys_by_repo_prev[d["repo"]].append(d)
    console.log(
        f"[cyan]배포 이벤트[/] 현재 {len(_dep_cur)}건 · 이전 {len(_dep_prev)}건 "
        f"({', '.join(f'{r}:{len(v)}' for r, v in deploys_by_repo_cur.items()) or '-'})"
    )

    # compare_previous=false 면 prev 윈도우 비활성: prev 시리즈·배포 vline 안 그림 + 헤더 안내.
    compare_previous = bool((cfg.get("window") or {}).get("compare_previous", True))
    if not compare_previous:
        console.log("[yellow]ℹ︎ compare_previous=false — prev overlay/배포 비활성. cur 2주만 표시.[/]")
        _dep_prev = []
        deploys_by_repo_prev = _defaultdict(list)

    series_list = analysis["series"]
    # settings.yaml exclude_panels 패턴을 리포트 단계에서도 적용 (이미 적재된 데이터의 패널 카드 숨김)
    import re as _re
    _excl_cfg = cfg.get("exclude_panels") or {}
    _excl_title_res = [_re.compile(p) for p in (_excl_cfg.get("title_patterns") or [])]
    _excl_panel_types = set(_excl_cfg.get("panel_types") or [])
    def _excluded(s: dict) -> bool:
        t = s.get("title") or ""
        if any(r.search(t) for r in _excl_title_res):
            return True
        if s.get("panel_type") in _excl_panel_types:
            return True
        return False
    _excluded_count = sum(1 for s in series_list if _excluded(s))
    if _excluded_count:
        console.log(f"[dim]exclude_panels 패턴으로 {_excluded_count} 시리즈 제외[/]")
    series_list = [s for s in series_list if not _excluded(s)]
    anomalous = [s for s in series_list if s["severity"] != "ok"]
    ok_list = [s for s in series_list if s["severity"] == "ok"]

    # 모든 패널에 차트 — 단 정상 패널은 lazy 렌더(펼칠 때만)라 한 번에 로딩 부담 없음.
    MAX_CHARTS = int(report_cfg.get("max_charts", 200))

    # 라벨에서 카드 제목 보강용 핵심 값 추출 (예: ServiceName/Series/FunctionName/TargetGroup)
    DISPLAY_LABEL_KEYS = [
        "Series", "ServiceName", "FunctionName",
        "TargetGroup", "DBInstanceIdentifier", "consumergroup",
        "client_id", "topic", "uri", "url.keyword", "metricId",
    ]
    def _display_label(labels: dict) -> str:
        for k in DISPLAY_LABEL_KEYS:
            if labels.get(k):
                v = str(labels[k])
                # backend-ppurio-agent-realtime-prod-service → realtime
                if v.startswith("backend-") and v.endswith("-prod-service"):
                    return v.removeprefix("backend-").removesuffix("-prod-service")
                # targetgroup/backend-order-prod-tg/abc → backend-order-prod-tg
                if v.startswith("targetgroup/"):
                    parts = v.split("/")
                    return parts[1] if len(parts) > 1 else v
                return v
        # fallback: 라벨 값들 join
        return ",".join(f"{k}={v}" for k, v in list(labels.items())[:2]) if labels else ""

    for idx, s in enumerate(series_list):
        s["category"] = _category(s["title"])
        s["stat_rows"] = _stat_rows(s.get("diff") or {})
        s["display_label"] = _display_label(s.get("labels") or {})

    # 에이전트 진단 의견 (스킬이 만든 diagnoses.json) 로드.
    # window mismatch 시 카드에 첨부되기 전에 통째로 무시 — 옛 윈도우 진단이 새 카드에 붙으면
    # 사용자가 시간이 어긋난 분석을 신뢰할 위험. (경고만 띄우는 건 부족, 표시 단계에서 차단.)
    synthesis = load_synthesis(data_dir)
    _panel_verdicts = (synthesis.get("panel_verdicts") or {}) if synthesis else {}
    agent_diagnoses = load_diagnoses(data_dir)
    if agent_diagnoses and not _diagnoses_window_matches(analysis, data_dir):
        console.log(
            "[yellow]⚠️ diagnoses.json window 가 analysis.json 과 불일치 — 카드 첨부 차단. "
            "/monitoring-diagnose 재실행 후 monitoring report 다시 호출하세요.[/]"
        )
        agent_diagnoses = {}

    # fetch 실패 패널 (data/fetch_errors.json) 로드 — 대시보드 일시 오류 등으로 조회 실패한 패널을
    # '조회 안됨' 으로 표시하기 위함. 파일이 없으면 빈 집합(정상 케이스).
    _fetch_error_ids: set[int] = set()
    _fetch_error_msgs: dict[int, str] = {}
    try:
        _fe_path = data_dir / "fetch_errors.json"
        if _fe_path.exists():
            _fe_doc = json.loads(_fe_path.read_text(encoding="utf-8")) or {}
            _fetch_error_ids = {int(x) for x in (_fe_doc.get("panel_ids") or [])}
            for _e in (_fe_doc.get("errors") or []):
                if _e.get("panel_id") is not None:
                    _fetch_error_msgs[int(_e["panel_id"])] = str(_e.get("error") or "")
            if _fetch_error_ids:
                console.log(f"[yellow]조회 실패 패널[/] {len(_fetch_error_ids)}개 → '조회 안됨' 표시")
    except Exception as _e:
        console.log(f"[dim]fetch_errors.json 로드 실패(무시): {_e}[/]")

    # raw 로그를 도메인별로 분류 (휴리스틱 diagnosis 생성용 — fallback).
    # ⚠️ 카드 카테고리/cause 단일 source는 raw_logs.category_sig (CATEGORY_RULES) 이고
    #    이 dict 는 agent diagnoses 가 없을 때만 사용되는 _generate_panel_diagnosis 의 입력.
    #    "이번 스프린트" 카드에 4주 이전 로그가 섞이지 않도록 cur 윈도우로 필터.
    _cs_naive = cur_start.replace(tzinfo=None) if cur_start.tzinfo else cur_start
    _ce_naive = cur_end.replace(tzinfo=None) if cur_end.tzinfo else cur_end
    raw_logs_by_domain: dict[str, list[dict]] = {}
    try:
        if has_raw_log_links:
            rl_rows = con.execute(
                """
                SELECT p.title, r.level,
                       COALESCE(r.message, '') AS msg,
                       json_extract_string(r.fields, '$.stack_trace') AS stack
                FROM raw_logs r
                JOIN raw_log_panel_links l
                  ON l.log_index = r.log_index AND l.log_id = r.log_id
                JOIN panels p ON l.source_panel_id = p.panel_id
                WHERE r.ts >= ? AND r.ts <= ?
                """,
                [_cs_naive, _ce_naive],
            ).fetchall()
        else:
            rl_rows = con.execute(
                """
                SELECT p.title, r.level,
                       COALESCE(r.message, '') AS msg,
                       json_extract_string(r.fields, '$.stack_trace') AS stack
                FROM raw_logs r JOIN panels p ON r.source_panel_id = p.panel_id
                WHERE r.ts >= ? AND r.ts <= ?
                """,
                [_cs_naive, _ce_naive],
            ).fetchall()
        for title, level, msg, stack in rl_rows:
            domain = _category(title)
            combined = f"{msg or ''} {stack or ''}"
            cat = "기타"
            for cat_name, pat in ROOT_CAUSE_PATTERNS:
                if re.search(pat, combined):
                    cat = cat_name
                    break
            raw_logs_by_domain.setdefault(domain, []).append({"category": cat, "level": level, "msg": msg})
    except Exception:
        pass  # raw_logs 없을 수 있음

    # ────────── patrn 단위로 묶기 ──────────
    # 모든 패널(정상 ok 포함)을 카드로 — 정상 패널도 섹션에서 펼쳐 차트 확인 가능하게 (2026-06-25).
    panel_groups: dict[int, list[dict]] = {}
    for s in series_list:
        panel_groups.setdefault(s["panel_id"], []).append(s)

    console.log(f"[cyan]patrn 카드 빌드[/] {len(panel_groups)}개 (시리즈 {len(series_list)})")

    panel_cards: list[dict] = []
    chart_count = 0
    for panel_id, slist in panel_groups.items():
        first = slist[0]
        category = first["category"]
        title = first["title"]

        # refId → alias(페이지명) 매핑 — Lighthouse 처럼 시리즈가 metricId 번호로만 보일 때,
        # target_raw 의 alias(주문결제/장바구니/주문내역/마이 등)를 라벨로 사용한다. alias 는 이미
        # target_raw 에 저장돼 있음. 단 한 refId 가 여러 시리즈(AZ 분해)면 라벨이 충돌하므로
        # refId 당 시리즈가 정확히 1개일 때만 alias 적용(아니면 기존 라벨 유지).
        _alias_map: dict[str, str] = {}
        _ref_counts: dict[str, int] = {}
        for _s in slist:
            _r = (_s.get("series_key") or "").split("|", 1)[0].strip()
            _ref_counts[_r] = _ref_counts.get(_r, 0) + 1
        try:
            _tr_row = con.execute("SELECT target_raw FROM panels WHERE panel_id = ?", [panel_id]).fetchone()
            _tr_list = (json.loads(_tr_row[0]) if _tr_row and isinstance(_tr_row[0], str)
                        else (_tr_row[0] if _tr_row else None)) or []
            for _t in _tr_list:
                if isinstance(_t, dict) and _t.get("alias"):
                    _alias_map[(_t.get("refId") or "").strip()] = _t["alias"]
        except Exception:
            _alias_map = {}

        def _label_for(series_key: str, fallback: str) -> str:
            _r = (series_key or "").split("|", 1)[0].strip()
            _al = _alias_map.get(_r)
            return _al if (_al and _ref_counts.get(_r, 0) == 1) else fallback

        # 가장 높은 severity
        sev_order = {"crit": 0, "warn": 1, "info": 2, "ok": 3}
        highest = min(slist, key=lambda x: sev_order.get(x["severity"], 9))["severity"]

        # multi-trace 차트 데이터 준비
        series_data = []
        all_anomaly_count = 0
        max_cur = 0.0
        for s in slist:
            cur_s = _load_series_window(con, panel_id, s["series_key"], cur_start, cur_end)
            # compare_previous=false 면 prev 시리즈 비활성 — cur 범위에 offset shift 되어 점선 overlay 로 표시되는 것까지 차단.
            prev_s = (
                _load_series_window(con, panel_id, s["series_key"], prev_start, prev_end)
                if compare_previous else pd.Series(dtype=float)
            )
            label = _label_for(s["series_key"], s.get("display_label") or s["series_key"][:30])
            series_data.append({
                "label": label,
                "cur": cur_s,
                "prev": prev_s,
                "anomaly_points": s.get("anomaly_points") or [],
            })
            all_anomaly_count += len(s.get("anomaly_points") or [])
            cm = (s["diff"].get("current") or {}).get("max")
            if cm and cm > max_cur:
                max_cur = cm

        # panel 의 repo 추정 → 배포 이벤트 vertical line 으로 표시
        _panel_repo = infer_repo(title, [s.get("labels") or {} for s in slist])
        _panel_deps_cur = deploys_by_repo_cur.get(_panel_repo, []) if _panel_repo else []
        _panel_deps_prev = deploys_by_repo_prev.get(_panel_repo, []) if _panel_repo else []

        # 차트 빌드 (limit 적용)
        # sparse counter 패널(5xx/4xx/ERROR Log/Slow API 등)은 0-baseline spike 로 그려
        # 발생 순간이 묻히지 않게 한다. classify_panel 의 카운트성 카테고리로 판별.
        from ..analyze.anomaly import classify_panel as _classify_panel
        _COUNT_CATEGORIES = {
            "log_count_strict", "log_count_high_volume", "http_4xx_traffic_proportional",
            "api_gateway_error_rate", "slow_api_count", "lambda_throttle",
        }
        _is_count = _classify_panel(title) in _COUNT_CATEGORIES
        chart_html = ""   # 확인 대상 카드(실영향·판단보류·미진단) — 항상 렌더
        chart_json = ""   # 논이슈/Info/OK — lazy: 펼칠 때만 JS 로 렌더 (초기 로딩 부담 0)
        # 차트 포맷 = 부각 여부와 동일. crit/warn 이라도 '논이슈'(user_impact 없음) 판정이면 요약표(lazy)로.
        # (사용자 정책 2026-07-03: 논이슈는 Info 로 낮춰 요약표. 카드는 실영향·판단보류·미진단만.)
        _pv_here = (_panel_verdicts.get(str(panel_id)) or {})
        _is_issue_card = highest in ("crit", "warn") and _pv_here.get("user_impact") != "없음"
        if chart_count < MAX_CHARTS:
            # 정상 패널은 포인트를 줄여 파일 크기 억제 (펼쳐서 추이만 보면 됨).
            _pts = int(report_cfg.get("chart_max_points", 800)) if _is_issue_card else 300
            fig = _build_multi_figure(
                series_data, offset_seconds=offset_seconds,
                deploys_current=_panel_deps_cur, deploys_previous=_panel_deps_prev,
                is_count_metric=_is_count,
                window_start=(cur_start.replace(tzinfo=None) if cur_start.tzinfo else cur_start),
                window_end=(cur_end.replace(tzinfo=None) if cur_end.tzinfo else cur_end),
                chart_max_points=_pts,
                show_anomaly_markers=bool(report_cfg.get("show_anomaly_markers", False)),
            )
            if _is_issue_card:
                chart_html = fig.to_html(full_html=False, include_plotlyjs=False, div_id=f"chart-{panel_id}")
            else:
                chart_json = fig.to_json()
            chart_count += 1

        # 통합 flag 메시지 (중복 제거)
        flag_set = {}
        for s in slist:
            for f in s.get("flags") or []:
                key = (f.get("severity"), f.get("rule"), f.get("message"))
                flag_set[key] = f
        flags_summary = list(flag_set.values())

        # series별 통계 표
        # Slow API 단위 통일: Order/User/Coupon 은 Prometheus http_server_requests_seconds_max(초),
        # Node Mobile 은 OpenSearch response.taken_time(ms). 표시는 전부 '초'로 통일한다.
        _is_slow_panel = "Slow API" in (title or "")
        _slow_ms = _is_slow_panel and (title or "").startswith("Node Mobile")  # ms → 초 변환 대상

        def _slow_num(v):
            if v is None:
                return _fmt_num(v)
            try:
                fv = float(v) / 1000.0 if _slow_ms else float(v)
                return f"{fv:.2f}초"
            except (TypeError, ValueError):
                return _fmt_num(v)

        _valfmt = _slow_num if _is_slow_panel else _fmt_num

        stat_table = []
        for s in slist:
            d = s["diff"]
            stat_table.append({
                "label": _label_for(s["series_key"], s.get("display_label") or s["series_key"][:50]),
                "series_key": s["series_key"],
                "severity": s["severity"],
                "cur_mean": _valfmt((d.get("current") or {}).get("mean")),
                "prev_mean": _valfmt((d.get("previous") or {}).get("mean")),
                "cur_count": (d.get("current") or {}).get("count"),   # 표본 수 (sparse 패널 명확화용)
                "cur_max": _valfmt((d.get("current") or {}).get("max")),
                "mean_pct": _fmt_pct(d.get("mean_pct")),
                "mean_pct_class": _pct_class(d.get("mean_pct")),
                "max_pct": _fmt_pct(d.get("max_pct")),
                "max_pct_class": _pct_class(d.get("max_pct")),
                "anomaly_count": len(s.get("anomaly_points") or []),
            })

        # correlated_anomalies (중복 제거)
        corr_set = {}
        for s in slist:
            for c in s.get("correlated_anomalies") or []:
                key = (c.get("rule_id"), c.get("candidate_panel_id"), c.get("candidate_series_key"))
                corr_set[key] = c
        correlated_uniq = list(corr_set.values())

        # ERROR Log / WARN Log 패널은 raw_logs.category_sig 기준 breakdown 을 카드에 첨부.
        # "어떤 에러가 / 어디서(logger·url·task 목록) / 어떤 메시지 / Tempo 링크" 한 표로.
        # 또한 OpenSearch _count API 로 분석 윈도우 동안의 panel 전체 ERROR/WARN 총 카운트도 채움.
        log_breakdown = None
        log_total_current = None       # 분석 윈도우(current) 동안 panel 전체 매치 카운트
        log_total_previous = None      # 분석 윈도우(previous) 동안 카운트 (비교용)
        log_total_previous_expired = False  # previous 윈도우가 OpenSearch 보관주기 이전 → "보관 만료"
        log_total_source = None        # 총 건수 출처 라벨: "OpenSearch"(ERROR/WARN) / "ALB 메트릭"(5XX/4XX)
        raw_captured = None            # 실제 확보한 raw 로그 건수 (진단 근거 규모 — log_total_current 와 비교)
        # ERROR/WARN Log 뿐 아니라 5XX/4XX 패널도 raw_logs(category_sig)breakdown 표를 그린다.
        # 5XX 는 fetch 시 error_message 패턴으로 세부 분류(circuit-breaker-open 등)되어 있어
        # ERROR Log 와 동일한 원인별 breakdown 이 나온다. (사용자 요청 2026-05-29)
        _is_log_panel = ("ERROR Log" in title) or ("WARN Log" in title)
        _is_status_panel = ("5XX" in title) or ("4XX" in title)
        if _is_log_panel or _is_status_panel:
            # 분석 윈도우(cur_start ~ cur_end) 시간 필터 — 카드 헤더의 OpenSearch _count 와 정합 맞추기 위해.
            # cur_start/cur_end 는 KST aware. raw_logs.ts 는 KST naive. naive 비교를 위해 tzinfo 제거.
            _cs = cur_start.replace(tzinfo=None) if cur_start.tzinfo else cur_start
            _ce = cur_end.replace(tzinfo=None) if cur_end.tzinfo else cur_end
            # 대표 로그 1행에서 url·logger·message·trace_id·stack 을 '함께' 뽑는다.
            # (이전엔 필드마다 독립 서브쿼리라 'other' 처럼 이질적 카테고리에서 서로 다른 로그의
            #  url/메시지/trace 가 한 행에 짜깁기되는 버그가 있었음 — 2026-06-12 수정.)
            # 대표 행 우선순위: trace_id 있는 행 > 최신(ts DESC). → Tempo 링크도 일관.
            if has_raw_log_links:
                rows = con.execute("""
                    WITH base AS (
                        SELECT r.ts, r.message, r.trace_id, r.fields, r.log_index,
                               COALESCE(l.category_sig, r.category_sig) AS category_sig,
                               COALESCE(l.truncated, r.truncated, FALSE) AS truncated
                        FROM raw_logs r
                        JOIN raw_log_panel_links l
                          ON l.log_index = r.log_index AND l.log_id = r.log_id
                        WHERE l.source_panel_id = ? AND r.ts >= ? AND r.ts <= ?
                    ),
                    rep AS (
                        SELECT category_sig,
                               substr(message, 1, 200) AS r_msg,
                               trace_id AS r_trace_id,
                               ts AS r_ts,
                               json_extract_string(fields, '$.logger_name') AS r_logger,
                               json_extract_string(fields, '$.url') AS r_url,
                               log_index AS r_log_index,
                               json_extract_string(fields, '$.stack_trace') AS r_stack,
                               ROW_NUMBER() OVER (
                                   PARTITION BY category_sig
                                   ORDER BY (CASE WHEN trace_id IS NOT NULL THEN 1 ELSE 0 END) DESC, ts DESC
                               ) AS rn
                        FROM base
                    ),
                    agg AS (
                        SELECT category_sig,
                               COUNT(*) AS cnt,
                               COUNT(DISTINCT trace_id) AS trace_cnt,
                               list(DISTINCT json_extract_string(fields, '$.ecs_task_arn')) AS task_arns,
                               BOOL_OR(COALESCE(truncated, FALSE)) AS has_truncated
                        FROM base GROUP BY category_sig
                    )
                    SELECT a.category_sig, a.cnt, a.trace_cnt,
                           r.r_msg AS sample,
                           r.r_trace_id AS sample_trace_id,
                           r.r_ts AS sample_trace_ts,
                           r.r_logger AS sample_logger,
                           r.r_url AS sample_url,
                           a.task_arns,
                           r.r_log_index AS sample_log_index,
                           r.r_stack AS sample_stack,
                           a.has_truncated
                    FROM agg a
                    JOIN rep r ON r.category_sig = a.category_sig AND r.rn = 1
                    ORDER BY a.cnt DESC
                """, [panel_id, _cs, _ce]).fetchall()
            else:
                rows = con.execute("""
                    WITH base AS (
                        SELECT * FROM raw_logs
                        WHERE source_panel_id = ? AND ts >= ? AND ts <= ?
                    ),
                    rep AS (
                        SELECT category_sig,
                               substr(message, 1, 200) AS r_msg,
                               trace_id AS r_trace_id,
                               ts AS r_ts,
                               json_extract_string(fields, '$.logger_name') AS r_logger,
                               json_extract_string(fields, '$.url') AS r_url,
                               log_index AS r_log_index,
                               json_extract_string(fields, '$.stack_trace') AS r_stack,
                               ROW_NUMBER() OVER (
                                   PARTITION BY category_sig
                                   ORDER BY (CASE WHEN trace_id IS NOT NULL THEN 1 ELSE 0 END) DESC, ts DESC
                               ) AS rn
                        FROM base
                    ),
                    agg AS (
                        SELECT category_sig,
                               COUNT(*) AS cnt,
                               COUNT(DISTINCT trace_id) AS trace_cnt,
                               list(DISTINCT json_extract_string(fields, '$.ecs_task_arn')) AS task_arns,
                               BOOL_OR(COALESCE(truncated, FALSE)) AS has_truncated
                        FROM base GROUP BY category_sig
                    )
                    SELECT a.category_sig, a.cnt, a.trace_cnt,
                           r.r_msg AS sample,
                           r.r_trace_id AS sample_trace_id,
                           r.r_ts AS sample_trace_ts,
                           r.r_logger AS sample_logger,
                           r.r_url AS sample_url,
                           a.task_arns,
                           r.r_log_index AS sample_log_index,
                           r.r_stack AS sample_stack,
                           a.has_truncated
                    FROM agg a
                    JOIN rep r ON r.category_sig = a.category_sig AND r.rn = 1
                    ORDER BY a.cnt DESC
                """, [panel_id, _cs, _ce]).fetchall()

            # 두 링크 헬퍼: (1) Grafana Tempo Explore, (2) OpenSearch Dashboards Discover (직접)
            import os as _os
            from ..sources.tempo import tempo_explore_url, opensearch_dashboards_url, extract_service_prefix
            _g = cfg.get("grafana") or {}
            _gbase = _g.get("base_url", "")
            _tuid = _g.get("tempo_datasource_uid", "")
            # OpenSearch API 와 Dashboards URL 은 다를 수 있다.
            # _count API 는 api base, Discover deep-link 는 dashboards base 를 사용한다.
            _os_cfg = cfg.get("opensearch") or {}
            _os_api_base = (_os.environ.get("OPENSEARCH_URL")
                            or _os_cfg.get("base_url") or "")
            _os_dash_base = (_os.environ.get("OPENSEARCH_DASHBOARDS_URL")
                             or _os_cfg.get("dashboards_url")
                             or _os_api_base)
            _os_pattern_map = _os_cfg.get("index_pattern_ids") or {}
            _os_default_pattern = _os_cfg.get("default_index_pattern_id", "")

            from ..category_causes import infer_cause as _infer_cause

            # OpenSearch _count API — 분석 윈도우 동안의 panel level:ERROR|WARN 총 카운트.
            # 5XX/4XX 패널은 level 기반이 아니라 status_code 기반이므로 _count 건너뜀
            # (raw_logs 적재 합으로 충분, log_total 은 None 유지).
            try:
                _level = "ERROR" if "ERROR Log" in title else ("WARN" if "WARN Log" in title else None)
                # log_index 의 service prefix 로 index pattern 결정 (raw_logs.log_index 첫 row 활용)
                if has_raw_log_links:
                    _sample_idx_row = con.execute(
                        """
                        SELECT r.log_index
                        FROM raw_logs r
                        JOIN raw_log_panel_links l
                          ON l.log_index = r.log_index AND l.log_id = r.log_id
                        WHERE l.source_panel_id = ?
                        LIMIT 1
                        """,
                        [panel_id],
                    ).fetchone()
                else:
                    _sample_idx_row = con.execute(
                        "SELECT log_index FROM raw_logs WHERE source_panel_id = ? LIMIT 1",
                        [panel_id],
                    ).fetchone()
                _sample_idx = _sample_idx_row[0] if _sample_idx_row else None
                from ..sources.tempo import extract_service_prefix as _esp
                _svc_prefix = _esp(_sample_idx) if _sample_idx else None
                # OpenSearch index pattern (title) — 예: "backend-order-service-*"
                _os_index_pattern = (_svc_prefix + "-*") if _svc_prefix else "backend-*"
                if _os_api_base and _level:
                    from ..sources.opensearch import OpenSearchClient
                    _osc = OpenSearchClient.from_env(base_url=_os_api_base)
                    _c = _osc.count(_os_index_pattern, level=_level, start=cur_start, end=cur_end)
                    _p = _osc.count(_os_index_pattern, level=_level, start=prev_start, end=prev_end)
                    log_total_current = _c if _c >= 0 else None
                    log_total_previous = _p if _p >= 0 else None
                    if log_total_current is not None:
                        log_total_source = "OpenSearch"
                    # 보관주기 만료 감지: previous 카운트가 0 인데 그 윈도우가 OpenSearch 에
                    # 남아있는 가장 오래된 로그보다 이전이면 '발생 0' 이 아니라 '보관 만료'.
                    # ('0건' 오표시 방지 — OpenSearch 보관 < 비교 윈도우일 때 발생)
                    if log_total_previous == 0:
                        _earliest = _osc.earliest_timestamp(_os_index_pattern)
                        if _earliest is not None and prev_end <= _earliest:
                            # OpenSearch 보관 밖이라 raw 직접 카운트는 불가하지만, DuckDB 에 적재된
                            # 메트릭 samples(분당 카운트) 합으로 이전 윈도우 총량을 산출 가능.
                            # (40일 retention 으로 이전 윈도우 메트릭이 보관됨 → '만료'가 아니라 실수치.)
                            try:
                                _psum = con.execute(
                                    "SELECT SUM(value) FROM samples WHERE panel_id=? AND ts>=? AND ts<?",
                                    [panel_id, prev_start, prev_end],
                                ).fetchone()[0]
                            except Exception:
                                _psum = None
                            if _psum is not None:
                                log_total_previous = int(round(_psum))  # 메트릭 기반 이전 총량 (0 이면 진짜 0건)
                                log_total_source = (log_total_source or "") + " · 이전은 메트릭합"
                            else:
                                log_total_previous_expired = True
                                log_total_previous = None
            except Exception as _e:
                console.log(f"[dim red]OpenSearch count 실패 (panel {panel_id}): {_e}[/]")

            # 5XX/4XX 패널은 ALB 메트릭(samples) 합계 series 로 총 발생량 표시.
            # OpenSearch status_code count 대신 메트릭 sum 사용 — ALB 가 센 실제 5xx/4xx 총량이 가장 정확.
            if _is_status_panel:
                try:
                    _tot = con.execute(
                        """
                        SELECT SUM(value) FROM samples
                        WHERE panel_id = ? AND series_key LIKE '%HTTPCode_Target%'
                          AND ts >= ? AND ts <= ?
                        """,
                        [panel_id, _cs, _ce],
                    ).fetchone()[0]
                    if _tot is not None:
                        log_total_current = int(_tot)
                        log_total_source = "ALB 메트릭"
                except Exception as _e:
                    console.log(f"[dim red]ALB 메트릭 합계 실패 (panel {panel_id}): {_e}[/]")

            # 진단 근거 투명성 — 이 패널에 실제로 확보된 raw 로그 건수.
            # ALB 5XX 지표는 LB 계층 집계라 앱 로그(OpenSearch)와 1:1 대응하지 않는다
            # (LB단 502/503/504·타겟 unhealthy 는 앱에 도달하지 않아 로그가 없음).
            # 몇 건 기반 진단인지 카드에 드러내야 '수집이 덜 된 것'과 구분된다. (2026-07-22)
            try:
                raw_captured = con.execute(
                    "SELECT COUNT(*) FROM raw_logs WHERE source_panel_id = ? AND ts >= ? AND ts <= ?",
                    [panel_id, _cs, _ce],
                ).fetchone()[0]
            except Exception:
                raw_captured = None

            if rows:
                log_breakdown = []
                for cat, cnt, tcnt, sample, sample_tid, sample_trace_ts, sample_logger, sample_url, task_arns, sample_log_index, sample_stack, has_truncated in rows:
                    # message 가 너무 짧으면 (BusinessException(module) 같은 placeholder) stack_trace 첫 줄에서 진짜 내용 결합.
                    # 예: 'BusinessException(module)' + 'BusinessException: 유효하지 않은 데이터 입니다.\n\tat ...' → 두 정보 모두 노출.
                    if sample and len(sample) < 60 and sample_stack:
                        _stack_head = sample_stack.split("\n", 1)[0].strip()
                        if _stack_head and _stack_head not in sample:
                            sample = f"{sample} → {_stack_head}"[:300]
                    # logger_name 마지막 클래스명만 (kr.co.petfriends.order.ClassName → ClassName)
                    short_logger = (sample_logger or "").rsplit(".", 1)[-1] if sample_logger else ""
                    # ecs_task_arn 의 마지막 32자 hex 에서 앞 8자만 (task 식별자)
                    # arn:aws:ecs:...:task/petfriends-prod/<32자 hex> → <앞 8자>
                    tasks_short: list[str] = []
                    if task_arns:
                        for arn in task_arns:
                            if not arn:
                                continue
                            tid = str(arn).rsplit("/", 1)[-1]   # 마지막 segment = 32자 hex
                            tasks_short.append(tid[:8])
                    # 두 링크 — Tempo (Grafana Explore) + OpenSearch Dashboards Discover (직접 UI)
                    # 분석 기간(cur_start~cur_end)을 UTC ISO-Z 포맷으로 변환해 링크 시간 범위로 사용.
                    # cur_start 는 +09:00 aware datetime → UTC 변환 후 strftime 해야 올바른 Z 문자열.
                    from datetime import timezone as _utc_tz, timedelta as _td_lib
                    _wfrom = cur_start.astimezone(_utc_tz.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                    _wto = cur_end.astimezone(_utc_tz.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                    tempo_url = ""
                    opensearch_url = ""
                    # Tempo URL — trace 발생 시각 ±1h 로 시간 범위 좁힘 (검색 정확도↑).
                    # Tempo retention(보통 7일)이 만료된 trace 는 어차피 못 찾으므로 7일 이상 오래된 trace 는 URL 생성 안 함.
                    from ..time_utils import kst_now_naive as _kst_now
                    TEMPO_RETENTION_DAYS = int((cfg.get("grafana") or {}).get("tempo_retention_days", 7))
                    _trace_too_old = False
                    if sample_trace_ts is not None:
                        _trace_age = (_kst_now() - sample_trace_ts).total_seconds() / 86400
                        _trace_too_old = _trace_age > TEMPO_RETENTION_DAYS
                        # 시간 범위 ±1h 로 좁힘 (KST naive 를 UTC aware 로 변환)
                        if not _trace_too_old:
                            from ..time_utils import KST as _KST_TZ
                            _ts_aware = sample_trace_ts.replace(tzinfo=_KST_TZ)
                            _wfrom = (_ts_aware - _td_lib(hours=1)).astimezone(_utc_tz.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                            _wto = (_ts_aware + _td_lib(hours=1)).astimezone(_utc_tz.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                    # Tempo 는 trace_id 가 있어야 가능 + retention 안 이어야 함
                    if sample_tid and _gbase and _tuid and not _trace_too_old:
                        tempo_url = tempo_explore_url(_gbase, _tuid, sample_tid, window_from=_wfrom, window_to=_wto)
                    # OpenSearch logs 링크는 trace_id 없어도 카테고리 키워드로 검색 가능 (kafka-dead-record 등).
                    if _os_dash_base:
                        svc_prefix = extract_service_prefix(sample_log_index)
                        pattern_id = _os_pattern_map.get(svc_prefix or "", _os_default_pattern)
                        if pattern_id:
                            if sample_tid:
                                # trace_id 우선 — 가장 정확
                                opensearch_url = opensearch_dashboards_url(
                                    _os_dash_base, sample_tid, index_pattern_id=pattern_id,
                                    window_from=_wfrom, window_to=_wto,
                                )
                            else:
                                # trace 없으면 카테고리 키워드로 logs 검색 (예: kafka-dead-record → "Dead Record" OR "DeadLetter")
                                _cat_kw_map = {
                                    "kafka-dead-record":   "(\"Dead Record\" OR DeadLetterPublishingRecoverer)",
                                    "kafka-seek-current":  "\"Seek to current after exception\"",
                                    "kafka-retry-record":  "\"Retry Record topic\"",
                                    "kafka-error-handler": "\"Error handler threw an exception\"",
                                    "kafka-listener-fail": "ListenerExecutionFailedException",
                                    "braze-timeout":       "(Braze AND (TimeoutException OR \"timed out\"))",
                                }
                                _lucene = _cat_kw_map.get(cat or "")
                                if _lucene:
                                    opensearch_url = opensearch_dashboards_url(
                                        _os_dash_base, None, index_pattern_id=pattern_id,
                                        window_from=_wfrom, window_to=_wto,
                                        lucene_query=_lucene,
                                    )
                    log_breakdown.append({
                        "category": cat or "other",
                        "inferred_cause": _infer_cause(cat or "other"),
                        "count": int(cnt),
                        "trace_count": int(tcnt or 0),
                        "sample": sample or "",
                        "sample_trace_id": sample_tid or "",
                        "sample_trace_url": tempo_url,
                        "sample_trace_ts": str(sample_trace_ts) if sample_trace_ts else "",
                        "trace_url_skipped_reason": "retention_expired" if _trace_too_old else "",
                        "sample_opensearch_url": opensearch_url,
                        "logger": short_logger,
                        "logger_full": sample_logger or "",
                        "url": sample_url or "",
                        "tasks": tasks_short[:5],
                        "task_count": len(tasks_short),
                        "has_truncated": bool(has_truncated),
                    })

        # 🔬 trace 심층 — 원인 체인 (trace_details). '발생 카테고리(raw)' 와 명확히 분리한다:
        # 이건 대표 trace 를 따라간 원인 맥락(다른 레벨·외부 의존성 포함)이지 ERROR/WARN 발생 건수가 아니다.
        # (예: ERROR 는 reactor-error-dropped 22건뿐인데, trace 를 따라가면 CJ webclient-timeout →
        #  circuit-breaker-open → CJ 401 토큰만료 같은 '원인' 이 보인다 — 이걸 발생 카테고리로 착각하면 안 됨.)
        trace_breakdown = []
        if _is_log_panel or _is_status_panel:
            _tcs = cur_start.replace(tzinfo=None) if cur_start.tzinfo else cur_start
            _tce = cur_end.replace(tzinfo=None) if cur_end.tzinfo else cur_end
            try:
                for _csig, _logs, _traces, _smp in con.execute(
                    """
                    SELECT category_sig, COUNT(*) AS logs, COUNT(DISTINCT trace_id) AS traces,
                           ANY_VALUE(substr(message, 1, 160)) AS sample
                    FROM trace_details
                    WHERE source_panel_id = ? AND ts >= ? AND ts <= ?
                    GROUP BY category_sig ORDER BY traces DESC, logs DESC
                    """,
                    [panel_id, _tcs, _tce],
                ).fetchall():
                    trace_breakdown.append({
                        "category": _csig or "(미분류)",
                        "logs": int(_logs or 0),
                        "traces": int(_traces or 0),
                        "sample": _smp or "",
                    })
            except Exception:
                trace_breakdown = []

        # 🔗 외부 호출 실패 대상(upstream) 집계.
        # WebClientHelper 의 '5xx 외부 시스템 오류' 로그에는 대상 URL 이 없다(메시지·필드 모두).
        # 대상은 같은 trace 의 GlobalExceptionHandler stack_trace 안 Reactor checkpoint 에만 남는다:
        #   *__checkpoint ⇢ 503 SERVICE_UNAVAILABLE from POST http://bff.petfriends.internal:8080/...
        # → 이걸 파싱해 "어느 시스템에서 몇 건" 으로 분리해야 조치가 가능하다. (2026-07-24 사용자 요청)
        upstream_failures = []
        if _is_log_panel or _is_status_panel:
            _ckpt = re.compile(
                r"__checkpoint\s*⇢\s*(\d{3})\s+[A-Z_]+\s+from\s+([A-Z]+)\s+(https?://[^\s\)]+)"
            )
            _exc_head = re.compile(r"^([A-Za-z0-9_.]*Exception):\s*(.+)$", re.M)
            _agg: dict[tuple, dict] = {}
            try:
                _tcs2 = cur_start.replace(tzinfo=None) if cur_start.tzinfo else cur_start
                _tce2 = cur_end.replace(tzinfo=None) if cur_end.tzinfo else cur_end
                for _st, _tid in con.execute(
                    """
                    SELECT stack_trace, trace_id FROM trace_details
                    WHERE source_panel_id = ? AND ts >= ? AND ts <= ?
                      AND stack_trace IS NOT NULL AND stack_trace <> ''
                    """,
                    [panel_id, _tcs2, _tce2],
                ).fetchall():
                    _st = _st or ""
                    _m = _exc_head.search(_st)
                    _why = (_m.group(2).strip()[:80] if _m else "")
                    for _code, _method, _u in _ckpt.findall(_st):
                        _bare = re.sub(r"^https?://", "", _u)
                        _host = _bare.split("/")[0]
                        _path = "/" + "/".join(_bare.split("/")[1:])
                        # 같은 엔드포인트가 쿼리스트링·경로 ID 때문에 여러 행으로 갈라지지 않도록 정규화.
                        _path = _path.split("?")[0]
                        _path = re.sub(r"/\d+(?=/|$)", "/{id}", _path)
                        _k = (_code, _method, _host, _path[:70])
                        _e = _agg.setdefault(_k, {"count": 0, "reasons": set(), "trace_id": _tid})
                        _e["count"] += 1
                        if _why:
                            _e["reasons"].add(_why)
                for (_code, _method, _host, _path), _e in sorted(
                    _agg.items(), key=lambda kv: -kv[1]["count"]
                ):
                    upstream_failures.append({
                        "status": _code, "method": _method, "host": _host, "path": _path,
                        "count": _e["count"], "trace_id": _e["trace_id"],
                        "reason": " / ".join(sorted(_e["reasons"]))[:160],
                    })
            except Exception as _e:
                console.log(f"[dim]upstream 집계 실패 (panel {panel_id}): {_e}[/]")
                upstream_failures = []

        # 📊 이전 스프린트 대비 비교 (회귀 탐지) — 진단 박스에 표시.
        # 핵심: "이번에 새로 생겼거나 이전보다 나빠진 지표인가?"
        # 2026-06-25 수정: 예전엔 로그 패널 prev≈0 을 "OpenSearch 만료"로 처리했으나, DuckDB
        # retention(40일)으로 이전 윈도우 메트릭·raw 가 실제 보관됨. 이제 이전 윈도우 메트릭
        # samples 가 있으면(prev count>0) prev=0 은 '진짜 0건' → '신규 발생'으로 본다.
        # 메트릭 자체가 없을 때만(수집 시작 전) '비교 불가'.
        sprint_comparison = None
        if slist:
            def _curmax(s):
                c = (s.get("diff") or {}).get("current") or {}
                return c.get("max") or 0
            _ps = max(slist, key=_curmax)
            _df = _ps.get("diff") or {}
            _cc = _df.get("current") or {}
            _pp = _df.get("previous") or {}

            def _num(v):
                try:
                    return float(v) if v is not None and v != "" else None
                except (TypeError, ValueError):
                    return None
            _cm, _pm = _num(_cc.get("mean")), _num(_pp.get("mean"))
            _cx, _px = _num(_cc.get("max")), _num(_pp.get("max"))
            _mp, _xp = _num(_df.get("mean_pct")), _num(_df.get("max_pct"))

            def _fnum(v):
                if v is None:
                    return "-"
                return f"{v:.0f}" if abs(v) >= 1 else f"{v:.2f}"

            _prev_missing = (not _pm) and (not _px)
            _prev_has_samples = (_num(_pp.get("count")) or 0) > 0   # 이전 윈도우 메트릭이 수집됐나
            _cmp = f"이번 평균 {_fnum(_cm)} / 지난 {_fnum(_pm)}"
            if _mp is not None:
                _cmp += f", 평균 {_mp:+.0f}%"
            if _prev_missing and (_cx or 0) > 0 and not _prev_has_samples:
                # 이전 윈도우에 이 지표 samples 가 0 = 보관 만료가 아니라 '아직 수집 전'.
                # (예: Kafka 패널이 이번 스프린트 중간부터 수집 시작 → 이전 스프린트 데이터 없음)
                sprint_comparison = {"icon": "🆕", "verdict": "비교 불가 (신규 지표)",
                    "note": "이번 스프린트 중 수집 시작된 지표 — 이전 스프린트엔 데이터가 없어 비교 불가 (다음 회고부터 가능)"}
            elif _prev_missing and (_cx or 0) > 0:
                # 이전 메트릭은 있는데 값이 0 → 진짜 '이전 0건'. 이번에 발생 = 신규/회귀.
                sprint_comparison = {"icon": "🆕", "verdict": "신규 발생 (이전 0건)",
                    "note": f"이전 스프린트엔 0건 → 이번에 발생 (이번 최대 {_fnum(_cx)})"}
            elif _mp is not None and (_mp >= 30 or (_xp or 0) >= 50):
                _n = _cmp + (f" · max {_xp:+.0f}%" if _xp is not None else "")
                sprint_comparison = {"icon": "🔺", "verdict": "이전 대비 증가", "note": _n}
            elif _mp is not None and _mp <= -30:
                sprint_comparison = {"icon": "🔻", "verdict": "이전 대비 감소·회복", "note": _cmp}
            elif _mp is not None:
                sprint_comparison = {"icon": "➡️", "verdict": "이전과 유사", "note": _cmp}

        from ..panel_descriptions import describe as _describe_panel
        card = {
            "panel_id": panel_id,
            "title": title,
            "category": category,
            "highest_severity": highest,
            "series_count": len(slist),
            "anomaly_count": all_anomaly_count,
            "max_cur_value": max_cur,
            "series_list": slist,
            "stat_table": stat_table,
            "flags_summary": flags_summary,
            "correlated_anomalies": correlated_uniq,
            "chart_html": chart_html,
            "chart_json": chart_json,
            "log_breakdown": log_breakdown,
            "log_total_current": log_total_current,
            "raw_captured": raw_captured,
            "log_total_previous": log_total_previous,
            "log_total_previous_expired": log_total_previous_expired,
            "log_total_source": log_total_source,
            "trace_breakdown": trace_breakdown,
            "upstream_failures": upstream_failures,
            "sprint_comparison": sprint_comparison,
            "verdict": _panel_verdicts.get(str(panel_id)),  # 실영향/측정한계/조치 (synthesis)
            "repo": _panel_repo,
            "deploys_current": _panel_deps_cur,
            "deploys_previous": _panel_deps_prev,
            # 차트 세로선 번호 배지(🚀1·2…)와 1:1 대응하는 배포 목록 — 차트 밖에 상세 표시.
            # 차트 루프와 동일하게 ts 오름차순 정렬 후 enumerate 하므로 번호가 일치한다.
            "deploy_list_current": [
                {"num": _i + 1, "pr": _d.get("pr_number"),
                 "title": (_d.get("description") or _d.get("title") or ""),
                 "ts": str(_d.get("ts")), "repo": _d.get("repo")}
                for _i, _d in enumerate(sorted(
                    [x for x in _panel_deps_cur if x.get("ts") is not None],
                    key=lambda x: pd.Timestamp(x["ts"])))
            ],
            "deploy_list_previous": [
                {"num": _i + 1, "pr": _d.get("pr_number"),
                 "title": (_d.get("description") or _d.get("title") or ""),
                 "ts": str(_d.get("ts")), "repo": _d.get("repo")}
                for _i, _d in enumerate(sorted(
                    [x for x in _panel_deps_prev if x.get("ts") is not None],
                    key=lambda x: pd.Timestamp(x["ts"])))
            ],
            "description": _describe_panel(title),
            # 대시보드 일시 오류 등으로 이번 수집에서 조회 실패한 패널 → '조회 안됨' 배지 표시.
            "fetch_error": panel_id in _fetch_error_ids,
            "fetch_error_msg": _fetch_error_msgs.get(panel_id, ""),
        }
        # diagnosis — 에이전트 결과(diagnoses.json) 우선, 없으면 휴리스틱
        agent_diag = agent_diagnoses.get(panel_id)
        if agent_diag:
            card["agent_diagnosis"] = agent_diag
            card["diagnosis_source"] = "agent"
        else:
            card["agent_diagnosis"] = None
            card["diagnosis_source"] = "heuristic"
            card["diagnosis"] = _generate_panel_diagnosis(
                card,
                raw_logs_for_domain=raw_logs_by_domain.get(category, []),
            )
        panel_cards.append(card)

    con.close()

    # Grafana 대시보드의 시각 순서 / row 섹션 구조를 그대로 재현.
    # panels 테이블의 display_order / row_title 을 카드에 부여 (DB 한 번 조회).
    _meta_con = duckdb.connect(cfg["storage"]["duckdb_path"], read_only=True)
    panel_meta_map = {
        r[0]: {"display_order": r[1] if r[1] is not None else 999999, "row_title": r[2] or ""}
        for r in _meta_con.execute("SELECT panel_id, display_order, row_title FROM panels").fetchall()
    }
    _meta_con.close()
    # Grafana 패널 deep-link — 정상/논이슈 패널도 실제 대시보드에서 바로 확인 가능하게.
    _g = cfg.get("grafana") or {}
    _dash = cfg.get("dashboard") or {}
    _gbase = (_g.get("base_url") or "").rstrip("/")
    _guid = _dash.get("uid") or ""
    _gslug = _dash.get("slug") or ""
    try:
        _from_ms = int(cur_start.timestamp() * 1000)
        _to_ms = int(cur_end.timestamp() * 1000)
    except Exception:
        _from_ms = _to_ms = None
    for c in panel_cards:
        meta = panel_meta_map.get(c["panel_id"], {})
        c["display_order"] = meta.get("display_order", 999999)
        c["row_title"] = meta.get("row_title", "") or "(미분류)"
        if _gbase and _guid and _from_ms:
            c["grafana_url"] = (f"{_gbase}/d/{_guid}/{_gslug}?orgId=1"
                                f"&viewPanel={c['panel_id']}&from={_from_ms}&to={_to_ms}")
        else:
            c["grafana_url"] = None

    # row_title 별 첫 등장 display_order (= 섹션의 시작 위치). 섹션 정렬 키로 사용.
    row_first_order: dict[str, int] = {}
    for c in panel_cards:
        rt = c["row_title"]
        if rt not in row_first_order or c["display_order"] < row_first_order[rt]:
            row_first_order[rt] = c["display_order"]

    # 정렬: row 섹션 순서(Grafana) → 섹션 내부 [verdict 우선] → severity → display_order
    # 핵심(2026-06-23): severity(Critical/Warn) 만으로 정렬하면 raw 0건 '판단보류' 노이즈가
    # 실제 '실영향' 카드보다 위로 올라간다. 종합분석(synthesis) verdict 를 1차 정렬키로 써서
    # 실영향 → 판단보류 → (진단전) → 논이슈 순으로 "봐야 할 것"을 섹션 최상단에 모은다.
    _sev_rank = {"crit": 0, "warn": 1, "info": 2, "ok": 3}

    # ERROR Log / 5XX 패널은 1건이라도 무조건 분석·부각 (사용자 정책 2026-06-26): 절대 강등 금지.
    # Node Mobile 은 정책상 제외(exclude_index_patterns).
    def _is_error_panel(c: dict) -> bool:
        t = c.get("title") or ""
        if t.startswith("Node Mobile"):
            return False
        return ("ERROR Log" in t) or ("5XX" in t) or ("5xx" in t)

    # 같은 severity 안에서의 2차 정렬 — 실영향 먼저, 논이슈 나중 (severity 가 1차 기준).
    def _verdict_rank(c: dict) -> int:
        v = c.get("verdict") or {}
        ui = v.get("user_impact")
        if ui == "있음":
            return 0   # 실영향
        if ui == "판단보류":
            return 1   # 확인 필요
        if v and v.get("is_real_issue") is False:
            return 3   # 논이슈/확인된 노이즈
        return 2       # 진단 전 / 기타

    # 사용자 확정 노이즈 자동 적용 (config/known_noise.yaml) — 진단 원인이 등록 패턴과 매칭되면
    # verdict 를 강제 '영향없음'으로 덮어쓴다. 사용자가 매 회고마다 "이건 영향없어"를 반복하지
    # 않도록 한 번 확정한 패턴은 다음부터 자동 처리. (synthesis 가 놓쳐도 여기서 보장 = 백스톱)
    _known_noise = []
    try:
        import yaml as _yaml
        _kn_path = Path("config/known_noise.yaml")
        if _kn_path.exists():
            _known_noise = (_yaml.safe_load(_kn_path.read_text()) or {}).get("known_noise") or []
        for _e in _known_noise:
            _e["_rx"] = [re.compile(p) for p in (_e.get("match_any") or [])]
    except Exception as _e:
        console.log(f"[dim]known_noise.yaml 로드 실패(무시): {_e}[/]")
    if _known_noise:
        _kn_hit = 0
        for c in panel_cards:
            # '논이슈' = "지표는 crit/warn 인데 실영향 아님". info/ok 패널은 애초에 지표 이상이 아니므로
            # 노이즈 판정 대상이 아니다. (예: 뿌리오 SMS agent 인스턴스명 'bulk-01' 이 'bulk' 패턴에
            #  걸려 정상 info 패널이 '논이슈'로 오표시되던 문제 방지.)
            if c["highest_severity"] not in ("crit", "warn"):
                continue
            # synthesis 가 명시적으로 실영향('있음')·판단보류로 판정한 패널은 백스톱이 덮어쓰지 않는다.
            # (예: iamport webhook 이 '결제.*webhook.*500' 패턴에 걸려도, 원인이 Lock wait timeout →
            #  결제 지연 실영향이면 노이즈가 아님. 백스톱은 synthesis 가 '놓친' 것만 보정.)
            _cv = c.get("verdict") or {}
            if _cv.get("user_impact") in ("있음", "판단보류"):
                continue
            ad = c.get("agent_diagnosis") or {}
            _hay = " ".join(str(x) for x in [
                c.get("title"), ad.get("summary"), ad.get("root_cause_inference"),
                " ".join(ad.get("evidence") or []), c.get("diagnosis") or "",
            ])
            for _e in _known_noise:
                if any(rx.search(_hay) for rx in _e["_rx"]):
                    c["verdict"] = {
                        "user_impact": "없음", "is_real_issue": False,
                        "measurement_caveat": _e.get("reason"), "recommendation": None,
                    }
                    c["known_noise"] = _e.get("id")
                    _kn_hit += 1
                    break
        console.log(f"[dim]known_noise 자동 노이즈 적용: {_kn_hit}패널[/]")

    # featured: 본문 상세 카드로 표시할지 (사용자 정책 2026-07-03).
    # = crit/warn severity 이되 **'논이슈'(user_impact 없음) 판정이면 제외** → Info 로 낮춰 요약표로.
    #   카드로 남는 것 = 실영향 + 판단보류 + 미진단 crit/warn (진짜 확인할 것만).
    #   논이슈/known_noise 는 요약표(open)에 '지표 Warn → 논이슈'로 접근 가능(숨김 아님).
    for c in panel_cards:
        c["is_error_panel"] = _is_error_panel(c)
        _v = c.get("verdict") or {}
        # 조회 실패(fetch_error) 패널은 데이터가 없어 이슈 판정 불가 → featured 제외, '조회 안됨' 으로만 표기.
        c["featured"] = (
            c["highest_severity"] in ("crit", "warn")
            and _v.get("user_impact") != "없음"
            and not c.get("fetch_error")
        )

    # 정렬: 섹션(Grafana) → severity(Critical→Warn→Info→ok) → 같은 등급 내 실영향 먼저 → display_order
    panel_cards.sort(key=lambda c: (
        row_first_order.get(c["row_title"], 999999),
        _sev_rank.get(c["highest_severity"], 4),
        _verdict_rank(c),
        c["display_order"],
    ))

    # row_title 기준으로 그룹핑 (Grafana 섹션 그대로 — "📊 Order", "📊 User" 등)
    groups: dict[str, list[dict]] = {}
    for c in panel_cards:
        groups.setdefault(c["row_title"], []).append(c)

    # 섹션(도메인)별 배포 이벤트 — 섹션 카드들의 배포를 PR 기준 중복 제거해 1회만 표시.
    # (패널마다 같은 배포 목록을 반복하지 않도록 — 차트 세로선/PR배지는 패널별 유지.)
    section_deploys: dict[str, dict] = {}
    for _sec, _cards in groups.items():
        _cur: dict = {}
        _prev: dict = {}
        for _c in _cards:
            for _d in _c.get("deploy_list_current") or []:
                _k = _d.get("pr") or _d.get("ts")
                _cur.setdefault(_k, {"pr": _d.get("pr"), "repo_full": _d.get("repo"),
                                     "title": _d.get("title"), "ts": str(_d.get("ts"))[:16]})
            for _d in _c.get("deploy_list_previous") or []:
                _k = _d.get("pr") or _d.get("ts")
                _prev.setdefault(_k, {"pr": _d.get("pr"), "repo_full": _d.get("repo"),
                                      "title": _d.get("title"), "ts": str(_d.get("ts"))[:16]})
        section_deploys[_sec] = {
            "current": sorted(_cur.values(), key=lambda x: x["ts"]),
            "previous": sorted(_prev.values(), key=lambda x: x["ts"]),
        }

    # root_cause.by_domain 의 키(이전 _category() 결과) → row_title 변환
    # (같은 category 에 속한 첫 카드의 row_title 을 매핑 키로 사용)
    _cat_to_row: dict[str, str] = {}
    for c in panel_cards:
        _cat_to_row.setdefault(c["category"], c["row_title"])

    # ok 시리즈에 변화율 미리 포맷 (기존)
    for s in ok_list:
        diff = s.get("diff") or {}
        s["mean_pct"] = _fmt_pct(diff.get("mean_pct"))
        s["max_pct"] = _fmt_pct(diff.get("max_pct"))
        s["mean_pct_class"] = _pct_class(diff.get("mean_pct"))
        s["max_pct_class"] = _pct_class(diff.get("max_pct"))

    # 사건(incident) 정렬: 실영향 → high/medium(확인필요) → 논이슈. "봐야 할 것"을 위로.
    if synthesis and synthesis.get("incidents"):
        _isev = {"high": 0, "medium": 1, "low": 2}
        synthesis["incidents"].sort(key=lambda inc: (
            0 if inc.get("user_facing") else 1,
            _isev.get(inc.get("severity"), 3),
        ))

    # 템플릿 렌더
    template_dir = Path(__file__).parent / "templates"
    env = Environment(loader=FileSystemLoader(str(template_dir)), autoescape=select_autoescape(["html"]))

    # 핵심 수치 형광펜 필터 — 숫자+단위(500·3400초·181MB·1.6만·-97.8% 등)를 .hl 로 강조.
    import re as _re
    from markupsafe import Markup, escape as _esc
    _num_re = _re.compile(r"(-?\d[\d,\.]*\s*(?:초|건|만|MB|GB|KB|ms|%|배|패널|개)|\b\d{3,}\b)")
    def _emph(text):
        if not text:
            return ""
        parts = []
        last = 0
        s = str(text)
        for m in _num_re.finditer(s):
            parts.append(_esc(s[last:m.start()]))
            parts.append(Markup('<span class="hl">') + _esc(m.group(0)) + Markup("</span>"))
            last = m.end()
        parts.append(_esc(s[last:]))
        return Markup("").join(parts)
    env.filters["emph"] = _emph

    # 용어 쉬운 말 변환 — 에이전트 진단 '문장'에만 적용(raw 로그 원문·코드참조엔 미적용).
    # 사용자 정책(2026-06-25): 통계 용어는 쉬운 말로, 개발 식별자(trace_id·conn)는 원문 유지.
    _term_subs = [
        (r"cur_max\s*=\s*", "이번 최대 "), (r"cur_mean\s*=\s*", "이번 평균 "),
        (r"prev_mean\s*=\s*", "지난 평균 "), (r"prev_max\s*=\s*", "지난 최대 "),
        (r"max_pct\s*=\s*", "최대 변화율 "), (r"mean_pct\s*=\s*", "평균 변화율 "),
        (r"\bmax_pct\b", "최대 변화율"), (r"\bmean_pct\b", "평균 변화율"),
        (r"\bcur_max\b", "이번 최대"), (r"\bcur_mean\b", "이번 평균"),
        (r"\bprev_mean\b", "지난 평균"), (r"\bprev_max\b", "지난 최대"),
        (r"taken_time\s*=\s*", "소요시간 "), (r"\btaken_time\b", "소요시간"),
        (r"status_code\s*=\s*", "응답코드 "), (r"\bstatus_code\b", "응답코드"),
        (r"\|z\|\s*≥\s*3\.0", "평소와 크게 다른"), (r"\|z\|\s*≥\s*3", "평소와 크게 다른"),
        (r"\bz-?score\b", "평소와 다름"),
        (r"STL\s*잔차", "추세 이탈"),
        (r"\bp95\b", "평소수준"),
        (r"anomaly_count", "이상시점수"),
        (r"\(\s*prev\s+", "(지난 "), (r"\bprev\s+(\d)", r"지난 \1"),
    ]
    _term_compiled = [(_re.compile(p), r) for p, r in _term_subs]
    def _term(text):
        if not text:
            return ""
        s = str(text)
        for rx, rep in _term_compiled:
            s = rx.sub(rep, s)
        return s
    env.filters["term"] = _term

    template = env.get_template("report.html.j2")

    duration_h = int(round(analysis["window"]["duration_seconds"] / 3600))
    offset_h = int(round(analysis["window"]["offset_seconds"] / 3600))

    def _human_span(hours: int) -> str:
        """336h 같은 시간 표시 대신 사람 읽기 쉬운 라벨 (예: '14일 (2주)') 생성."""
        days = hours // 24
        weeks = days // 7
        if days >= 7 and days % 7 == 0:
            return f"{days}일 ({weeks}주)"
        if days >= 1:
            return f"{days}일"
        return f"{hours}h"

    duration_label = _human_span(duration_h)
    offset_label = _human_span(offset_h)

    # 분석 윈도우(현재 스프린트) 안의 raw_logs 만 합산. 누적 전체를 읽으면 4주 이전 데이터까지
    # "이번 스프린트 (2주) ERROR 원인 요약" 카드에 포함돼 카운트가 부풀려진다.
    root_cause = build_root_cause_section(
        cfg["storage"]["duckdb_path"],
        window_start=cur_start,
        window_end=cur_end,
    )
    # by_domain 키를 row_title 로 재매핑 (group 키와 일치하도록)
    if root_cause and root_cause.get("by_domain"):
        new_by_domain: dict[str, list] = {}
        for cat_key, lst in root_cause["by_domain"].items():
            new_key = _cat_to_row.get(cat_key, cat_key)
            # 같은 row_title 로 매핑된 두 카테고리가 있으면 list 병합
            if new_key in new_by_domain:
                new_by_domain[new_key].extend(lst)
            else:
                new_by_domain[new_key] = list(lst)
        root_cause["by_domain"] = new_by_domain

    # 프로젝트 표준: 모든 ts/시각 표시는 KST. cur_start 등은 +09:00 aware datetime 이므로
    # .strftime 은 wall-clock 을 그대로 출력 (= KST 시각). 이전엔 "UTC" 라벨이 잘못 붙어있었음.
    from ..time_utils import KST as _KST
    _gen_at_raw = analysis.get("generated_at") or datetime.now(timezone.utc).isoformat()
    try:
        _gen_dt = datetime.fromisoformat(_gen_at_raw.replace("Z", "+00:00"))
        _gen_kst = _gen_dt.astimezone(_KST).strftime("%Y-%m-%d %H:%M KST")
    except Exception:
        _gen_kst = _gen_at_raw  # 파싱 실패 시 raw

    html = template.render(
        title=report_cfg.get("title", "2주 스프린트 모니터링 비교 리포트"),
        generated_at=_gen_kst,
        root_cause=root_cause,
        window={
            "current": {
                "start": cur_start.strftime("%Y-%m-%d %H:%M KST"),
                "end": cur_end.strftime("%Y-%m-%d %H:%M KST"),
            },
            "previous": {
                "start": prev_start.strftime("%Y-%m-%d %H:%M KST"),
                "end": prev_end.strftime("%Y-%m-%d %H:%M KST"),
            },
        },
        duration_h=duration_h,
        offset_h=offset_h,
        duration_label=duration_label,
        offset_label=offset_label,
        compare_previous=compare_previous,
        summary=analysis["summary"],
        groups=groups,
        fetch_error_count=sum(1 for c in panel_cards if c.get("fetch_error")),
        ok_series=ok_list,
        section_deploys=section_deploys,
        synthesis=synthesis,
        deploys_all=sorted(
            [{"ts": str(d.get("ts"))[:16], "repo": (d.get("repo") or "").replace("petfriends-backend-", ""),
              "pr": d.get("pr_number"), "repo_full": d.get("repo"),
              "title": (d.get("description") or d.get("title") or "")}
             for v in deploys_by_repo_cur.values() for d in v if d.get("ts") is not None],
            key=lambda x: x["ts"],
        ),
        duckdb_path=cfg["storage"]["duckdb_path"],
        plotly_js=f"<script>{get_plotlyjs()}</script>",
    )

    output_path.write_text(html, encoding="utf-8")

    # ────────── invariant check ──────────
    # 과거에 카테고리 추가 시 cause 누락, URL 형식 오류, severity sync 누락 등이 부분적으로만
    # 발견됐던 패턴 (한 도메인에서만 사용자가 발견) 을 시스템적으로 막기 위한 자동 검증.
    # 누락 발견 시 stderr 로 ⚠️ 경고만 출력 (리포트 생성은 차단 안 함).
    _invariant_check(panel_cards, console)
    _invariant_window_check(cfg, analysis, data_dir, console)

    console.log(f"[green]HTML 리포트 생성[/] {output_path} ({output_path.stat().st_size / 1024:.0f} KB)")
    return output_path


def _invariant_check(panel_cards: list[dict], console) -> None:
    """전 도메인 카드에 대한 일관성 검증.

    검증 항목:
      1. log_breakdown 의 모든 카테고리에 inferred_cause 가 있는지 (단, 'other' 제외)
      2. Tempo / OpenSearch URL 이 trace_id 있는 카테고리에 모두 생성됐는지
      3. severity 가 유효 값('crit'/'warn'/'info'/'ok') 인지
      4. 카테고리 sig 가 tempo.CATEGORY_RULES 에 등록된 것인지 (= 사용 중인 모든 sig 가 cause 매핑됨)
    """
    from ..category_causes import all_categories
    valid_cats = set(all_categories())
    issues: list[str] = []

    for c in panel_cards:
        pid = c.get("panel_id")
        title = c.get("title", "")
        sev = c.get("highest_severity")
        if sev not in ("crit", "warn", "info", "ok"):
            issues.append(f"panel {pid} '{title}': 알 수 없는 severity={sev!r}")
        for lb in (c.get("log_breakdown") or []):
            cat = lb.get("category") or "other"
            cause = (lb.get("inferred_cause") or "").strip()
            cnt = lb.get("count", 0)
            if cat not in valid_cats:
                issues.append(f"panel {pid} '{title}': 미등록 카테고리 '{cat}' ({cnt}건) — tempo.CATEGORY_RULES 에 추가 필요")
            elif cat != "other" and not cause:
                issues.append(f"panel {pid} '{title}': 카테고리 '{cat}' 에 cause 빈값 ({cnt}건)")
            tid = lb.get("sample_trace_id")
            # trace retention 만료로 의도적으로 URL 비운 케이스는 경고 제외 (정상 동작).
            if tid and not lb.get("sample_trace_url") and lb.get("trace_url_skipped_reason") != "retention_expired":
                issues.append(f"panel {pid} '{title}/{cat}': trace_id 있는데 Tempo URL 빈값")
            if tid and not lb.get("sample_opensearch_url"):
                issues.append(f"panel {pid} '{title}/{cat}': trace_id 있는데 OpenSearch URL 빈값")

    if issues:
        console.log(f"[yellow]⚠️ invariant check {len(issues)}건 경고[/]")
        for msg in issues[:15]:
            console.log(f"  [dim yellow]{msg}[/]")
        if len(issues) > 15:
            console.log(f"  [dim]... +{len(issues) - 15} more[/]")
    else:
        console.log("[green]✓ invariant check 통과[/] (전 도메인 카드의 cause/URL/severity 일관성 OK)")


def _invariant_window_check(cfg: dict, analysis: dict, data_dir: Path, console) -> None:
    """window 일관성 검증.

    검증 항목:
      1. settings.yaml window.duration ↔ analysis.json window.duration_seconds 일치
         (config 만 바꾸고 analyze 재실행 안 했을 때 잡힌다)
      2. diagnoses.json 의 analysis_window ↔ analysis.json window 일치
         (오래된 diagnoses 가 새 analysis 와 조합돼 카드 박스가 시간 어긋나는 사고 방지)
    """
    from ..config import parse_duration
    issues: list[str] = []

    # (1) settings ↔ analysis duration/offset
    try:
        win_cfg = cfg.get("window") or {}
        cfg_duration = parse_duration(win_cfg.get("duration", "14d")).total_seconds()
        cfg_offset = parse_duration(win_cfg.get("offset", "14d")).total_seconds()
        a_duration = float(analysis["window"]["duration_seconds"])
        a_offset = float(analysis["window"]["offset_seconds"])
        if abs(cfg_duration - a_duration) > 1:
            issues.append(
                f"analysis.json duration={a_duration:.0f}s (≈{a_duration/86400:.1f}d) "
                f"≠ settings.yaml window.duration={cfg_duration:.0f}s "
                f"(≈{cfg_duration/86400:.1f}d) — 설정 변경 후 monitoring analyze 재실행 필요"
            )
        if abs(cfg_offset - a_offset) > 1:
            issues.append(
                f"analysis.json offset={a_offset:.0f}s ≠ settings.yaml window.offset={cfg_offset:.0f}s"
            )
    except Exception as e:
        issues.append(f"settings↔analysis window 비교 실패: {e}")

    # (2) analysis ↔ diagnoses window
    diag_path = Path(data_dir) / "diagnoses.json"
    if diag_path.exists():
        try:
            with diag_path.open("r", encoding="utf-8") as f:
                diag = json.load(f)
            dw = diag.get("analysis_window") or {}
            aw = analysis.get("window") or {}
            for label in ("current", "previous"):
                a_side = aw.get(label) or {}
                d_side = dw.get(label) or {}
                for key in ("start", "end"):
                    av = a_side.get(key)
                    dv = d_side.get(key)
                    if av and dv and av != dv:
                        issues.append(
                            f"diagnoses.json {label}.{key}={dv} ≠ analysis.json {label}.{key}={av} "
                            f"— diagnoses 가 오래된 analysis 기반. /monitoring-diagnose 재실행 권장"
                        )
        except Exception as e:
            issues.append(f"diagnoses.json window 비교 실패: {e}")

    if issues:
        console.log(f"[yellow]⚠️ window invariant {len(issues)}건 경고[/]")
        for msg in issues:
            console.log(f"  [dim yellow]{msg}[/]")
    else:
        console.log("[green]✓ window invariant 통과[/] (settings/analysis/diagnoses 시간 일치)")
