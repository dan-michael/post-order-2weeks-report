"""OpenSearch 직접 _search 클라이언트 (Grafana proxy 우회).

목적: spike 시점의 raw 로그 메시지를 정확히 가져오기 위해 OpenSearch 에 직접 호출.
Grafana 의 카운트 집계로는 메시지·stack·request_id 같은 분석 핵심 데이터를 얻을 수 없음.

인증:
  - basic auth (username/password) 또는 API key
  - 환경변수 OPENSEARCH_URL / OPENSEARCH_USERNAME / OPENSEARCH_PASSWORD / OPENSEARCH_API_KEY

주의: 이 모듈은 아직 placeholder 상태. raw_logs.py 와 함께 다음 단계에서 본격 구현.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import requests


def _to_iso_z(dt: datetime) -> str:
    """OpenSearch _search/_count 요청용 시간 직렬화.

    프로젝트 내부 datetime 은 KST(+09:00 aware) 또는 KST naive 두 종류가 섞여 있다.
    OpenSearch 서버는 timezone offset 이 없으면 입력을 UTC 로 해석하므로,
    naive 가 흘러들어오면 9시간 어긋난 윈도우로 검색되어 결과가 비거나 옆 윈도우 로그가 잡힌다.
    → 어떤 입력이든 명시적으로 UTC 로 변환한 ISO-Z 문자열로 통일.
    """
    if dt.tzinfo is None:
        # KST naive 로 간주 (프로젝트 표준)
        from ..time_utils import KST
        dt = dt.replace(tzinfo=KST)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class OpenSearchError(RuntimeError):
    pass


@dataclass
class RawLogRecord:
    ts: datetime
    log_index: str
    log_id: str
    level: str | None
    message: str
    fields: dict[str, Any]


class OpenSearchClient:
    def __init__(
        self,
        base_url: str,
        *,
        username: str | None = None,
        password: str | None = None,
        api_key: str | None = None,
        timeout: int = 15,
    ):
        if not base_url:
            raise OpenSearchError("OpenSearch base_url 미지정")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._session = requests.Session()
        if api_key:
            self._session.headers["Authorization"] = f"ApiKey {api_key}"
        elif username and password:
            self._session.auth = (username, password)

    @classmethod
    def from_env(cls, base_url: str | None = None) -> "OpenSearchClient":
        return cls(
            base_url=base_url or os.environ.get("OPENSEARCH_URL", ""),
            username=os.environ.get("OPENSEARCH_USERNAME"),
            password=os.environ.get("OPENSEARCH_PASSWORD"),
            api_key=os.environ.get("OPENSEARCH_API_KEY"),
        )

    def count(self, index_pattern: str, *, level: str, start: datetime, end: datetime) -> int:
        """`level:ERROR|WARN` + 시간 윈도우 매치 카운트. _count API 사용 (가벼움).

        분석 윈도우(현재/이전) 동안의 panel 전체 ERROR/WARN 건수 표시용.
        """
        url = f"{self.base_url}/{index_pattern}/_count"
        body = {
            "query": {
                "bool": {
                    "must": [{"match_phrase": {"level": level}}],
                    "filter": [{
                        "range": {
                            "@timestamp": {
                                "gte": _to_iso_z(start),
                                "lte": _to_iso_z(end),
                            }
                        }
                    }],
                }
            }
        }
        try:
            r = self._session.post(url, json=body, timeout=self.timeout)
            if r.status_code >= 400:
                return -1   # 실패 시 silent. UI 에서 "-" 표시.
            return int((r.json() or {}).get("count", 0))
        except Exception:
            return -1

    def earliest_timestamp(self, index_pattern: str) -> datetime | None:
        """index_pattern 에 현재 남아있는 가장 오래된 @timestamp (= 보관주기 경계).

        OpenSearch 는 retention 으로 오래된 인덱스를 삭제하므로, 이 시각 이전의
        윈도우 카운트가 0 으로 나오는 건 '발생 0' 이 아니라 '보관 만료(조회 불가)' 다.
        리포트에서 직전 윈도우를 '0건' 으로 오표시하지 않으려고 이 경계와 비교한다.
        반환: UTC tz-aware datetime (실패 시 None).
        """
        url = f"{self.base_url}/{index_pattern}/_search"
        body = {"size": 0, "aggs": {"_min_ts": {"min": {"field": "@timestamp"}}}}
        try:
            r = self._session.post(url, json=body, timeout=self.timeout)
            if r.status_code >= 400:
                return None
            agg = ((r.json() or {}).get("aggregations") or {}).get("_min_ts") or {}
            iso = agg.get("value_as_string")
            if not iso:
                return None
            return datetime.fromisoformat(iso.replace("Z", "+00:00"))
        except Exception:
            return None

    def search(self, index_pattern: str, body: dict) -> dict:
        url = f"{self.base_url}/{index_pattern}/_search"
        r = self._session.post(url, json=body, timeout=self.timeout)
        if r.status_code >= 400:
            raise OpenSearchError(f"POST {url} → {r.status_code}: {r.text[:300]}")
        return r.json()

    def fetch_trace_id_logs(
        self,
        *,
        index_pattern: str,
        trace_id: str,
        start: datetime,
        end: datetime,
        size: int = 50,
    ) -> list[RawLogRecord]:
        """trace_id 로 OpenSearch 전체 로그 deep search.

        사용자 OpenSearch Dashboards URL 동일 형식:
          index: backend-user-service-*
          query: kuery, value="<trace_id>"  (32-hex)
          time: trace 발생 시각 ±N 시간
        한 trace 의 모든 로그(서비스 단위) — 어느 logger, 어느 메시지, stack 까지 추적 가능.
        spike 진단 시 카테고리 대표 trace 1~2건만 가져와도 충분히 깊은 분석.
        """
        # kuery 의 "<32-hex>" 검색 = 모든 텍스트 필드에서 그 문자열 포함하는 doc 매치
        # query_string 형식: 그냥 trace_id 자체 (큰따옴표 없어도 동작)
        body = {
            "size": size,
            "track_total_hits": True,
            "query": {
                "bool": {
                    "filter": [
                        {"range": {"@timestamp": {"gte": _to_iso_z(start), "lte": _to_iso_z(end)}}},
                        {"query_string": {"query": f'"{trace_id}"'}},
                    ]
                }
            },
            "sort": [{"@timestamp": "asc"}],   # trace 순서대로
        }
        try:
            resp = self.search(index_pattern, body)
        except OpenSearchError:
            return []
        hits = ((resp.get("hits") or {}).get("hits")) or []
        out: list[RawLogRecord] = []
        for h in hits:
            src = h.get("_source") or {}
            ts_raw = src.get("@timestamp")
            try:
                from ..time_utils import to_kst_naive
                ts = to_kst_naive(datetime.fromisoformat(ts_raw.replace("Z", "+00:00")))
            except Exception:
                continue
            out.append(
                RawLogRecord(
                    ts=ts,
                    log_index=h.get("_index", ""),
                    log_id=h.get("_id", ""),
                    level=src.get("level"),
                    message=str(src.get("message") or src.get("msg") or ""),
                    fields=src,
                )
            )
        return out

    def fetch_status_code_logs(
        self,
        *,
        index_pattern: str,
        start: datetime,
        end: datetime,
        status_gte: int,
        status_lt: int,
        size: int = 500,
    ) -> tuple[list[RawLogRecord], int]:
        """HTTP 응답 status code 필터로 raw 로그 fetch.

        예시 (사용자 OpenSearch Dashboards URL 동일 형식):
          index: backend-user-service-*
          filter: response.status_code in [500, 599)  →  status_gte=500, status_lt=600
        5XX 패널의 진짜 raw 응답을 가져오는 데 사용 (CloudWatch metric 카운터로는 fetch 불가).
        반환: (records, total_hits) — total_hits > size 면 truncated.
        """
        body = {
            "size": size,
            "track_total_hits": True,
            "query": {
                "bool": {
                    "filter": [
                        {"range": {"@timestamp": {"gte": _to_iso_z(start), "lte": _to_iso_z(end)}}},
                        {"range": {"response.status_code": {"gte": status_gte, "lt": status_lt}}},
                    ]
                }
            },
            "sort": [{"@timestamp": "desc"}],
        }
        resp = self.search(index_pattern, body)
        hits_obj = (resp.get("hits") or {})
        hits = hits_obj.get("hits") or []
        total_raw = hits_obj.get("total")
        total_hits = int(total_raw.get("value", 0)) if isinstance(total_raw, dict) else int(total_raw or 0)
        out: list[RawLogRecord] = []
        for h in hits:
            src = h.get("_source") or {}
            ts_raw = src.get("@timestamp")
            try:
                from ..time_utils import to_kst_naive
                ts = to_kst_naive(datetime.fromisoformat(ts_raw.replace("Z", "+00:00")))
            except Exception:
                continue
            out.append(
                RawLogRecord(
                    ts=ts,
                    log_index=h.get("_index", ""),
                    log_id=h.get("_id", ""),
                    level=src.get("level"),
                    message=str(src.get("message") or src.get("msg") or ""),
                    fields=src,
                )
            )
        return out, total_hits

    def fetch_raw_logs(
        self,
        *,
        index_pattern: str,
        start: datetime,
        end: datetime,
        query_string: str | None = None,
        size: int = 100,
    ) -> tuple[list[RawLogRecord], int]:
        """시간 범위 안의 raw 로그 hit 들과 total_hits 를 반환.

        index_pattern: e.g. "backend-order-service-*"
        query_string : e.g. "level:ERROR" — Lucene 표기
        반환 (records, total_hits) — total_hits 는 OpenSearch 가 매치한 진짜 총 건수.
        len(records) < total_hits 면 size limit 으로 잘린 것 (truncated).
        track_total_hits=true 로 OpenSearch 가 정확한 카운트 반환하도록 명시.
        """
        must: list[dict] = [
            {
                "range": {
                    "@timestamp": {
                        "gte": _to_iso_z(start),
                        "lte": _to_iso_z(end),
                    }
                }
            }
        ]
        if query_string:
            must.append({"query_string": {"query": query_string}})
        body = {
            "size": size,
            "track_total_hits": True,   # default 10000 cap 회피 — 정확한 total 받기
            "query": {"bool": {"must": must}},
            "sort": [{"@timestamp": "desc"}],
        }
        resp = self.search(index_pattern, body)
        hits_obj = (resp.get("hits") or {})
        hits = hits_obj.get("hits") or []
        # total 은 ES 7+ dict ({"value":N,"relation":"eq|gte"}), legacy 는 int
        total_raw = hits_obj.get("total")
        if isinstance(total_raw, dict):
            total_hits = int(total_raw.get("value") or 0)
        else:
            total_hits = int(total_raw or 0)
        out: list[RawLogRecord] = []
        for h in hits:
            src = h.get("_source") or {}
            ts_raw = src.get("@timestamp")
            try:
                from ..time_utils import to_kst_naive
                ts = to_kst_naive(datetime.fromisoformat(ts_raw.replace("Z", "+00:00")))
            except Exception:
                continue
            out.append(
                RawLogRecord(
                    ts=ts,
                    log_index=h.get("_index", ""),
                    log_id=h.get("_id", ""),
                    level=src.get("level"),
                    message=str(src.get("message") or src.get("msg") or ""),
                    fields=src,
                )
            )
        return out, total_hits
