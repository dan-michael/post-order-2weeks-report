"""Grafana Proxy 데이터 소스 어댑터.

대시보드 패널을 발견(discover_panels)하고, 각 패널의 target 을 그대로
`/api/ds/query` 에 forward 함으로써 CloudWatch / Prometheus / OpenSearch /
Loki 등 19개 데이터소스를 통일된 코드 경로로 다룬다.
"""

from __future__ import annotations

import copy
import json
import math
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

from .base import DataSource, FetchResult, PanelTarget, SeriesMetadata, SeriesSample


VAR_PATTERN = re.compile(r"\$\{(\w+)(?::[^}]*)?\}|\$(\w+)\b")


class GrafanaError(RuntimeError):
    pass


def _resolve_template_vars(obj: Any, variables: dict[str, str]) -> Any:
    """target dict 전체를 재귀로 돌며 `$var`, `${var:pipe}` 치환."""

    def repl_str(s: str) -> str:
        def repl(m: re.Match) -> str:
            key = m.group(1) or m.group(2)
            return variables.get(key, m.group(0))

        return VAR_PATTERN.sub(repl, s)

    if isinstance(obj, str):
        return repl_str(obj)
    if isinstance(obj, list):
        return [_resolve_template_vars(x, variables) for x in obj]
    if isinstance(obj, dict):
        return {k: _resolve_template_vars(v, variables) for k, v in obj.items()}
    return obj


def _series_key_from_labels(
    labels: dict[str, str] | None,
    *,
    ref_id: str | None = None,
    field_name: str = "",
    fallback_name: str = "",
) -> str:
    """series_key 안정 생성.

    이전엔 labels 만 사용 → 동일 패널 안 A/B target 이 같은 라벨을 내면 시리즈가 병합/덮어쓰기 됐다.
    refId 와 field name 을 prefix 로 추가해 target 간 분리 보장.
    예: "A|count|ServiceName=order,...", "B|sum|host=..."
    labels 없으면 fallback_name (legacy 호환).
    """
    parts: list[str] = []
    if ref_id:
        parts.append(ref_id)
    if field_name:
        parts.append(field_name)
    if labels:
        parts.append(",".join(f"{k}={v}" for k, v in sorted(labels.items())))
    if parts:
        return "|".join(parts)
    return fallback_name or "value"


def _frame_to_samples(
    frame: dict,
    panel_id: int,
    *,
    ref_id: str | None = None,
) -> list[tuple[SeriesMetadata, list[SeriesSample]]]:
    """Grafana DataFrame 한 개를 [(메타데이터, 샘플), ...] 리스트로 변환.

    이전 구현은 첫 numeric 필드만 골라 wide frame (시간 + value1 + value2 + ...) 의
    나머지 시리즈를 조용히 누락시켰다. 이제 모든 numeric 필드를 별도 시리즈로 반환.
    time 필드 없거나 numeric 필드 없는 frame 은 빈 list (table 패널 등).
    """
    schema = frame.get("schema", {})
    data = frame.get("data", {})
    fields = schema.get("fields", []) or []
    values = data.get("values", []) or []
    if len(fields) < 2 or len(values) < 2:
        return []

    time_idx = next((i for i, f in enumerate(fields) if f.get("type") == "time"), None)
    if time_idx is None:
        return []
    val_indices = [
        i
        for i, f in enumerate(fields)
        if i != time_idx and f.get("type") in ("number", "long", "double")
    ]
    if not val_indices:
        return []

    # Grafana 시간은 epoch ms (UTC). 프로젝트 표준은 KST naive → 변환 후 저장.
    from ..time_utils import to_kst_naive

    out: list[tuple[SeriesMetadata, list[SeriesSample]]] = []
    for val_idx in val_indices:
        val_field = fields[val_idx]
        labels = val_field.get("labels") or {}
        field_name = val_field.get("name", "")
        series_key = _series_key_from_labels(
            labels, ref_id=ref_id, field_name=field_name, fallback_name=field_name
        )
        samples: list[SeriesSample] = []
        for ts_raw, v in zip(values[time_idx], values[val_idx]):
            if v is None:
                continue
            if isinstance(v, float) and math.isnan(v):
                continue
            try:
                ts_int = int(ts_raw)
                value = float(v)
            except (TypeError, ValueError):
                continue
            ts_dt = to_kst_naive(datetime.fromtimestamp(ts_int / 1000.0, tz=timezone.utc))
            samples.append(
                SeriesSample(ts=ts_dt, panel_id=panel_id, series_key=series_key, value=value)
            )
        if samples:
            meta = SeriesMetadata(panel_id=panel_id, series_key=series_key, labels=labels)
            out.append((meta, samples))
    return out


class GrafanaProxySource(DataSource):
    def __init__(self, base_url: str, api_token: str, org_id: int = 1, *, timeout: int = 15):
        if not api_token:
            raise GrafanaError(
                "GRAFANA_API_TOKEN 이 비어있습니다. .env 또는 환경변수로 토큰을 주입하세요."
            )
        self.base_url = base_url.rstrip("/")
        self.api_token = api_token
        self.org_id = org_id
        self.timeout = timeout
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Authorization": f"Bearer {api_token}",
                "Accept": "application/json",
                "X-Grafana-Org-Id": str(org_id),
            }
        )

    # ---------- HTTP helpers ----------

    def _get(self, path: str, params: dict | None = None) -> Any:
        url = f"{self.base_url}{path}"
        r = self._session.get(url, params=params, timeout=self.timeout)
        if r.status_code >= 400:
            raise GrafanaError(f"GET {url} -> {r.status_code}: {r.text[:300]}")
        return r.json() if r.text else None

    def _post(self, path: str, body: dict) -> Any:
        url = f"{self.base_url}{path}"
        r = self._session.post(url, json=body, timeout=self.timeout)
        if r.status_code >= 400:
            raise GrafanaError(f"POST {url} -> {r.status_code}: {r.text[:300]}")
        return r.json() if r.text else None

    # ---------- discovery ----------

    def get_dashboard(self, uid: str) -> dict:
        return self._get(f"/api/dashboards/uid/{uid}")

    def discover_panels(self, *, dashboard_uid: str | None = None) -> list[PanelTarget]:
        if not dashboard_uid:
            raise GrafanaError("discover_panels: dashboard_uid 필수")
        dash = self.get_dashboard(dashboard_uid)
        return self._extract_panels(dash)

    @staticmethod
    def _extract_panels(dashboard_json: dict) -> list[PanelTarget]:
        """dashboard JSON → PanelTarget 리스트.

        Grafana 의 row 구조 처리 규칙:
          - **Collapsed row** (`{type:"row", panels:[...]}`): 자식 패널이 row 안에 nested. 자식만 그 row 소속.
          - **Expanded row** (`{type:"row"}` sibling, panels 키 없음): 다음 sibling 패널들이 새 row 변경 시까지 그 row 소속.

        이전 구현은 nonlocal state 로 current_row 를 관리했는데, collapsed row walk 후 nonlocal 이 collapsed
        의 title 로 남아 다음 sibling 패널에 잘못 전파됐다. → 로컬 변수 `current_row` 로 panel_list 순회 안에서만 관리.
        """
        panels = dashboard_json.get("dashboard", {}).get("panels", []) or []
        results: list[PanelTarget] = []
        counter = {"i": 0}

        def walk(panel_list: list[dict], parent_row: str):
            current_row = parent_row   # 이 panel_list 순회 동안만 유지 (sibling expanded row 가 갱신)
            for p in panel_list:
                if p.get("type") == "row":
                    row_title = p.get("title") or current_row
                    if p.get("panels"):
                        # Collapsed row — 자식들만 이 row 소속. parent 컨텍스트는 변경 안 됨.
                        walk(p["panels"], row_title)
                    else:
                        # Expanded row — 다음 sibling 부터 새 row 적용.
                        current_row = row_title
                    continue
                targets = p.get("targets") or []
                for t in targets:
                    ds = t.get("datasource") or p.get("datasource") or {}
                    ds_type = ds.get("type") if isinstance(ds, dict) else None
                    ds_uid = ds.get("uid") if isinstance(ds, dict) else None
                    if not ds_type or not ds_uid:
                        continue
                    results.append(
                        PanelTarget(
                            panel_id=int(p.get("id")),
                            panel_title=p.get("title") or "",
                            panel_type=p.get("type") or "",
                            datasource_type=ds_type,
                            datasource_uid=ds_uid,
                            refId=t.get("refId") or "A",
                            raw_target=t,
                            display_order=counter["i"],
                            row_title=current_row,
                        )
                    )
                    counter["i"] += 1

        walk(panels, "")
        return results

    # ---------- query ----------

    def fetch_panel(
        self,
        panel: PanelTarget,
        start: datetime,
        end: datetime,
        step_seconds: int,
        template_vars: dict[str, str] | None = None,
        chunk_seconds: int | None = None,
        chunk_concurrency: int = 1,
    ) -> FetchResult:
        """patrn 의 한 윈도우 fetch. chunk_seconds 지정 시 윈도우를 분할.

        chunk_concurrency > 1 이면 chunk 들을 동시에 호출 (한 patrn 내부 병렬).
        """
        total = (end - start).total_seconds()
        if not chunk_seconds or chunk_seconds >= total:
            return self._fetch_one(panel, start, end, step_seconds, template_vars)

        # chunk 범위 생성
        chunks: list[tuple[datetime, datetime]] = []
        cursor = start
        delta = timedelta(seconds=chunk_seconds)
        while cursor < end:
            chunk_end = min(cursor + delta, end)
            chunks.append((cursor, chunk_end))
            cursor = chunk_end

        meta_by_key: dict[str, SeriesMetadata] = {}
        all_samples: list[SeriesSample] = []
        errors: list[str] = []

        def _do_chunk(rng: tuple[datetime, datetime]) -> tuple[datetime, FetchResult]:
            return rng[0], self._fetch_one(panel, rng[0], rng[1], step_seconds, template_vars)

        if chunk_concurrency <= 1 or len(chunks) <= 1:
            results = [_do_chunk(c) for c in chunks]
        else:
            with ThreadPoolExecutor(max_workers=min(chunk_concurrency, len(chunks))) as ex:
                # submit 순서 유지 — 결과는 순서 무관하게 합쳐도 OK (DuckDB PRIMARY KEY ts 정렬)
                results = list(ex.map(_do_chunk, chunks))

        for cstart, r in results:
            if r.error:
                errors.append(f"[{cstart:%m-%d %H:%M}] {r.error}")
            for m in r.metadata:
                meta_by_key[m.series_key] = m
            all_samples.extend(r.samples)

        return FetchResult(
            panel=panel,
            metadata=list(meta_by_key.values()),
            samples=all_samples,
            error="; ".join(errors)[:500] if errors else None,
        )

    def _fetch_one(
        self,
        panel: PanelTarget,
        start: datetime,
        end: datetime,
        step_seconds: int,
        template_vars: dict[str, str] | None = None,
    ) -> FetchResult:
        """단일 윈도우 fetch (기존 fetch_panel 로직)."""
        target = copy.deepcopy(panel.raw_target)
        if template_vars:
            target = _resolve_template_vars(target, template_vars)
        # /api/ds/query 가 필요로 하는 메타필드 보강
        max_dp = max(1, int((end - start).total_seconds() // max(1, step_seconds)))
        target["refId"] = target.get("refId") or panel.refId
        target["intervalMs"] = step_seconds * 1000
        target["maxDataPoints"] = max_dp
        # 시간대 안전장치: naive datetime 으로 들어오면 KST 로 간주 (.timestamp() 가 OS 로컬 timezone 영향 받지 않도록).
        # 절대 epoch ms 자체는 timezone-agnostic 이지만, naive 인 경우 Python 이 OS 로컬을 적용하기 때문에 명시.
        from ..time_utils import KST
        if start.tzinfo is None:
            start = start.replace(tzinfo=KST)
        if end.tzinfo is None:
            end = end.replace(tzinfo=KST)
        payload = {
            "queries": [target],
            "from": str(int(start.timestamp() * 1000)),
            "to": str(int(end.timestamp() * 1000)),
            # Grafana 일부 데이터소스(SQL, alert evaluation 등)에서 aggregation/displaying timezone 영향 → KST 명시.
            "timezone": "Asia/Seoul",
        }
        try:
            resp = self._post("/api/ds/query", payload)
        except GrafanaError as e:
            return FetchResult(panel=panel, metadata=[], samples=[], error=str(e)[:500])

        results = (resp or {}).get("results") or {}
        ref_obj = results.get(target["refId"]) or {}
        if ref_obj.get("error"):
            return FetchResult(panel=panel, metadata=[], samples=[], error=str(ref_obj.get("error"))[:500])
        frames = ref_obj.get("frames", []) or []

        all_metadata: list[SeriesMetadata] = []
        all_samples: list[SeriesSample] = []
        for f in frames:
            for meta, samples in _frame_to_samples(f, panel.panel_id, ref_id=panel.refId):
                all_metadata.append(meta)
                all_samples.extend(samples)
        return FetchResult(panel=panel, metadata=all_metadata, samples=all_samples)

    # ---------- 유틸 ----------

    def health(self) -> dict:
        return self._get("/api/health")

    def list_datasources(self) -> list[dict]:
        return self._get("/api/datasources")
