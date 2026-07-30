"""데이터 소스 추상 베이스.

향후 Grafana proxy 외에 OpenSearch/CloudWatch/Prometheus 직접 어댑터를 추가할 수 있도록.
현재 단계에서는 GrafanaProxySource 하나만 구현.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class PanelTarget:
    """패널의 단일 쿼리 정의 (어댑터-무관 표현)."""

    panel_id: int
    panel_title: str
    panel_type: str
    datasource_type: str
    datasource_uid: str
    refId: str
    raw_target: dict[str, Any]  # /api/ds/query 에 그대로 forward 할 target
    # Grafana 대시보드 순서/섹션 정보 — 리포트 렌더링 시 동일한 시각 순서를 재현하기 위해 사용
    display_order: int = 0       # dashboard JSON 의 walk 순서 (오름차순 → Grafana 시각 순서와 동일)
    row_title: str = ""           # 속한 row 섹션 제목 (Grafana 의 그룹 헤더). row 없으면 빈 문자열.


@dataclass
class SeriesSample:
    """수집된 시계열 한 포인트 (DuckDB samples 테이블에 1:1 매핑)."""

    ts: datetime
    panel_id: int
    series_key: str
    value: float


@dataclass
class SeriesMetadata:
    """series 테이블에 적재될 메타데이터."""

    panel_id: int
    series_key: str
    labels: dict[str, str]


@dataclass
class FetchResult:
    panel: PanelTarget
    metadata: list[SeriesMetadata]
    samples: list[SeriesSample]
    error: str | None = None


class DataSource(ABC):
    """모든 데이터 소스 어댑터의 공통 인터페이스."""

    @abstractmethod
    def discover_panels(self) -> list[PanelTarget]:
        """소스에서 모든 패널 정의를 수집."""

    @abstractmethod
    def fetch_panel(
        self,
        panel: PanelTarget,
        start: datetime,
        end: datetime,
        step_seconds: int,
        template_vars: dict[str, str] | None = None,
    ) -> FetchResult:
        """단일 패널의 한 시간 윈도우 데이터를 수집."""
