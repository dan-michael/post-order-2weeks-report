"""KST 시간대 헬퍼.

이 프로젝트는 모든 시각을 **KST(+09:00) naive datetime** 으로 통일한다.

- DB(samples/raw_logs/spikes/deploys 등)의 ts 컬럼은 모두 KST 의 wall-clock 값 (timezone-naive).
- Grafana/CloudWatch 응답은 UTC ISO 또는 epoch ms → 받자마자 KST naive 로 변환해 저장.
- OpenSearch @timestamp 도 동일.
- git log %aI 은 +09:00 포함 ISO → KST naive 로 변환.
- 차트(Plotly) / 카드 표시는 naive datetime 을 그대로 표시 → 자동으로 KST 로 보임.

DB 의 ts 가 timezone-aware 였다면 DuckDB TIMESTAMP 컬럼에 들어가면서 timezone 정보가
떨어져 wall-clock 만 남으므로, 명시적으로 .replace(tzinfo=None) 후 저장.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9), name="KST")


def to_kst_naive(dt: datetime) -> datetime:
    """timezone-aware datetime 을 KST 로 변환 후 tzinfo 제거.

    naive datetime 은 이미 KST 라고 가정 (호출자 책임).
    """
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(KST).replace(tzinfo=None)


def kst_now_naive() -> datetime:
    """현재 KST 시각 (naive)."""
    return datetime.now(KST).replace(tzinfo=None)


def kst_now_aware() -> datetime:
    """현재 KST 시각 (timezone-aware). Grafana API epoch 계산 등 timezone 필요한 곳에 사용."""
    return datetime.now(KST)


def epoch_ms(dt: datetime) -> int:
    """datetime → epoch milliseconds. naive 면 KST 로 간주."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KST)
    return int(dt.timestamp() * 1000)
