"""설정 로딩 및 시간 단위 파싱."""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml


DURATION_PATTERN = re.compile(r"^(\d+)\s*([smhdw])$", re.IGNORECASE)
_UNIT_TO_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def parse_duration(s: str) -> timedelta:
    """`10h`, `7d`, `1w`, `30m`, `5m` 같은 표기를 timedelta 로.

    숫자만 들어오면 초 단위로 해석.
    """
    if isinstance(s, (int, float)):
        return timedelta(seconds=float(s))
    s = s.strip()
    if s.isdigit():
        return timedelta(seconds=int(s))
    m = DURATION_PATTERN.match(s)
    if not m:
        raise ValueError(f"duration 파싱 실패: {s!r} (예: 10h, 7d, 1w, 30m)")
    n, unit = int(m.group(1)), m.group(2).lower()
    return timedelta(seconds=n * _UNIT_TO_SECONDS[unit])


def parse_instant(s: str | None, *, default: datetime | None = None) -> datetime:
    """ISO8601 또는 None 을 KST datetime (timezone-aware) 으로.

    프로젝트 표준: 모든 시각은 KST(+09:00). UTC 로 들어와도 KST 로 변환.
    """
    from .time_utils import KST, kst_now_aware

    if not s:
        return default or kst_now_aware()
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        # tzinfo 없으면 KST 로 간주
        dt = dt.replace(tzinfo=KST)
    else:
        dt = dt.astimezone(KST)
    return dt


def load_settings(path: str | Path) -> dict[str, Any]:
    p = Path(path)
    if not p.is_absolute():
        # 프로젝트 루트 기준 상대 경로 허용
        candidates = [Path.cwd() / p, Path(__file__).resolve().parents[2] / p]
        for c in candidates:
            if c.exists():
                p = c
                break
    if not p.exists():
        raise FileNotFoundError(f"설정 파일을 찾을 수 없습니다: {path}")
    with p.open("r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    # 환경변수로 토큰 주입
    cfg.setdefault("grafana", {})
    cfg["grafana"]["api_token"] = os.environ.get("GRAFANA_API_TOKEN", cfg["grafana"].get("api_token", ""))
    cfg["grafana"]["base_url"] = os.environ.get("GRAFANA_BASE_URL", cfg["grafana"].get("base_url", ""))
    return cfg


def snap_instant(dt: datetime, mode: str) -> datetime:
    """윈도우 경계를 안정적인 그리드(자정/정시)로 floor.

    배경: 윈도우는 실행 시각(`now`)에 앵커링되는데 메트릭 샘플은 정시(00:00,01:00…)
    단위로 적재된다. 수집~분석 시각 사이 드리프트가 생기면 경계가 데이터 사이를 가르게 되어,
    예컨대 직전 스프린트 시작이 05-18 11:03 으로 밀리면 05-18 새벽(01~08시) spike 가
    통째로 윈도우 밖으로 잘려 mean=0 으로 잘못 표시된다.
    → end 를 경계로 floor 해 윈도우가 항상 풀 스프린트(일/시 정렬)를 담도록 한다.

    mode:
      - "day"  : 자정(00:00) 으로 floor. 2주 스프린트(일 단위)에 적합 — 기본값.
      - "hour" : 정시(HH:00) 로 floor. 시간 단위 분석용.
      - "none" : 스냅 안 함 (legacy — now 그대로).
    duration/offset 이 일(day)의 정수배면 end 만 floor 해도 4개 경계가 모두 정렬된다.
    """
    if mode == "day":
        return dt.replace(hour=0, minute=0, second=0, microsecond=0)
    if mode == "hour":
        return dt.replace(minute=0, second=0, microsecond=0)
    return dt


def resolve_windows(
    cfg: dict[str, Any],
    *,
    duration: str | None = None,
    offset: str | None = None,
    step: str | None = None,
    end: str | None = None,
    snap: str | None = None,
) -> dict[str, Any]:
    """CLI override + settings.yaml + 디폴트를 합쳐 윈도우 시간 범위 계산.

    snap: 경계 스냅 모드 ("day"|"hour"|"none"). None 이면 settings.yaml 의
    window.snap (기본 "day") 사용. CLI 로 --end 를 명시한 경우엔 그 값을 존중하되
    동일 스냅을 적용해 정시/자정 경계로 정렬한다.
    """
    w = cfg.get("window", {})
    dur = parse_duration(duration or w.get("duration", "7d"))
    off = parse_duration(offset or w.get("offset", "7d"))
    stp = parse_duration(step or w.get("step", "5m"))
    end_dt = parse_instant(end)
    snap_mode = snap if snap is not None else w.get("snap", "day")
    end_dt = snap_instant(end_dt, snap_mode)
    return {
        "duration": dur,
        "offset": off,
        "step": stp,
        "snap": snap_mode,
        "current": {"start": end_dt - dur, "end": end_dt},
        "previous": {"start": end_dt - dur - off, "end": end_dt - off},
    }
