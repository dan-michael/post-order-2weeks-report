"""Tempo trace 소스 — Grafana datasource proxy 를 통해 trace 한 건씩 fetch + 압축.

옵션 C(영구 캐시): 같은 trace_id 는 한 번만 fetch → 압축 → DuckDB `traces` 테이블 저장.
- 두 번째 진단 호출 / 다른 panel / 같은 카테고리 매칭 모두 캐시 hit 으로 토큰 0.
- 압축본은 root span + top-N longest span + error span 만 추출 (raw 30-150KB → 300-1500 bytes).

인증: 기존 Grafana API token 재사용.
네트워크: Mac 호스트(VPN 연결) 에서는 직접, Docker 안에서는 host_proxy.py 통한 사내망 접근.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import requests


@dataclass(slots=True)
class TraceSummary:
    """trace fetch + 압축 결과 (DB `traces` 테이블에 1:1)."""

    trace_id: str
    root_service: str
    root_span_name: str
    root_duration_ms: float
    has_error: bool
    span_count: int
    service_count: int
    summary: dict[str, Any]  # 압축된 breakdown


class TempoError(Exception):
    pass


class TempoSource:
    """Grafana datasource proxy 우회로 Tempo HTTP API 호출.

    URL 예: GET {grafana_base}/api/datasources/proxy/uid/{ds_uid}/api/traces/{traceID}
    """

    def __init__(self, grafana_base_url: str, api_token: str, datasource_uid: str, *, timeout: int = 15):
        if not api_token:
            raise TempoError("GRAFANA_API_TOKEN 이 비어있습니다.")
        if not datasource_uid:
            raise TempoError("Tempo datasource UID 가 비어있습니다.")
        self.base = grafana_base_url.rstrip("/")
        self.ds_uid = datasource_uid
        self.session = requests.Session()
        self.session.headers["Authorization"] = f"Bearer {api_token}"
        self.timeout = timeout

    def _proxy_url(self, tempo_path: str) -> str:
        return f"{self.base}/api/datasources/proxy/uid/{self.ds_uid}{tempo_path}"

    def health(self) -> bool:
        try:
            r = self.session.get(self._proxy_url("/api/echo"), timeout=self.timeout)
            return r.status_code == 200
        except Exception:
            return False

    def fetch_trace_raw(self, trace_id: str) -> dict | None:
        """trace_id → Tempo raw JSON. 404 면 None (만료).

        Tempo HTTP API: GET /api/traces/{traceID} → OTLP 형식 (batches/resourceSpans).
        """
        url = self._proxy_url(f"/api/traces/{trace_id}")
        r = self.session.get(url, timeout=self.timeout)
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise TempoError(f"Tempo fetch {trace_id} failed: HTTP {r.status_code} {r.text[:200]}")
        return r.json()

    def fetch_trace(self, trace_id: str) -> TraceSummary | None:
        """trace_id → 압축된 TraceSummary. trace 가 만료됐으면 None."""
        raw = self.fetch_trace_raw(trace_id)
        if raw is None:
            return None
        return compress_trace(trace_id, raw)


# ---------- 압축 로직 ----------

def _attr_value(attr_value: dict | None) -> str | int | float | bool | None:
    """OTLP AnyValue 타입에서 실제 값 추출."""
    if not attr_value:
        return None
    for k in ("stringValue", "intValue", "doubleValue", "boolValue"):
        if k in attr_value:
            v = attr_value[k]
            if k == "intValue":
                try:
                    return int(v)
                except Exception:
                    return v
            return v
    return None


def _attrs_dict(attrs: list[dict] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for a in (attrs or []):
        v = _attr_value(a.get("value"))
        if v is not None:
            out[a.get("key")] = v
    return out


def _span_status_is_error(span: dict) -> bool:
    st = span.get("status") or {}
    # OTLP: STATUS_CODE_ERROR (2) 또는 code="ERROR" / "STATUS_CODE_ERROR"
    code = st.get("code")
    if isinstance(code, int) and code == 2:
        return True
    if isinstance(code, str) and "ERROR" in code.upper():
        return True
    return False


def _interesting_keys(attr: dict[str, Any]) -> dict[str, Any]:
    """span attribute 에서 진단에 유용한 키만 추림."""
    keep = {
        "http.method", "http.url", "http.target", "http.status_code", "http.route",
        "db.statement", "db.system", "db.operation",
        "rpc.service", "rpc.method",
        "messaging.destination.name", "messaging.kafka.topic",
        "exception.type", "exception.message", "exception.stacktrace",
    }
    out = {}
    for k in keep:
        if k in attr:
            v = attr[k]
            if isinstance(v, str) and len(v) > 200:
                v = v[:200] + "..."
            out[k] = v
    return out


def compress_trace(trace_id: str, raw: dict, *, top_n: int = 10, max_error_spans: int = 5) -> TraceSummary:
    """OTLP raw trace JSON → 압축된 TraceSummary."""
    resource_spans = raw.get("batches") or raw.get("resourceSpans") or []

    # 모든 span 을 flat list 로
    all_spans: list[dict] = []
    services = set()
    for rs in resource_spans:
        svc = _attrs_dict(rs.get("resource", {}).get("attributes")).get("service.name") or "?"
        services.add(svc)
        for ss in (rs.get("scopeSpans") or rs.get("instrumentationLibrarySpans") or []):
            for span in (ss.get("spans") or []):
                start_ns = int(span.get("startTimeUnixNano") or 0)
                end_ns = int(span.get("endTimeUnixNano") or 0)
                dur_ms = max(0.0, (end_ns - start_ns) / 1_000_000)
                all_spans.append({
                    "service": svc,
                    "name": span.get("name") or "?",
                    "duration_ms": dur_ms,
                    "start_ns": start_ns,
                    "kind": span.get("kind"),
                    "is_error": _span_status_is_error(span),
                    "parent_span_id": span.get("parentSpanId") or "",
                    "span_id": span.get("spanId") or "",
                    "attrs": _interesting_keys(_attrs_dict(span.get("attributes"))),
                })

    if not all_spans:
        # 빈 trace
        return TraceSummary(
            trace_id=trace_id, root_service="?", root_span_name="?",
            root_duration_ms=0, has_error=False, span_count=0,
            service_count=0, summary={"empty": True},
        )

    # root = parent 없는 span (없으면 가장 긴 것)
    roots = [s for s in all_spans if not s["parent_span_id"]]
    root = roots[0] if roots else max(all_spans, key=lambda s: s["duration_ms"])

    # top-N longest spans
    top_longest = sorted(all_spans, key=lambda s: -s["duration_ms"])[:top_n]
    # error spans
    err_spans = [s for s in all_spans if s["is_error"]][:max_error_spans]

    def _slim(s: dict) -> dict:
        out = {
            "svc": s["service"],
            "name": s["name"][:80],
            "ms": round(s["duration_ms"], 2),
        }
        if s["is_error"]:
            out["error"] = True
        if s["attrs"]:
            out["attrs"] = s["attrs"]
        return out

    summary_dict = {
        "root": _slim(root),
        "top_longest": [_slim(s) for s in top_longest],
        "errors": [_slim(s) for s in err_spans],
    }

    return TraceSummary(
        trace_id=trace_id,
        root_service=root["service"],
        root_span_name=root["name"][:120],
        root_duration_ms=round(root["duration_ms"], 2),
        has_error=any(s["is_error"] for s in all_spans),
        span_count=len(all_spans),
        service_count=len(services),
        summary=summary_dict,
    )


# ---------- 카테고리 시그니처 (메시지 패턴 정규식 + 추정 원인) ----------
#
# 🚨 단일 source of truth — 새 카테고리 추가 시 여기 한 곳만 수정.
#   tuple = (signature, compiled_regex, cause_text)
#   - signature : DB 컬럼 (raw_logs.category_sig) 값 + 리포트 카드 표 좌측 라벨
#   - regex     : message + (옵션: stack_trace) 매칭 패턴
#   - cause     : 카드 표에서 ↳ 옆에 표시되는 1-2문장 추정 원인
#
# 과거 버그: tempo.py 에 패턴만 추가하고 category_causes.py 의 _CAUSES 사전 갱신을 잊어
# 카드 표에 추정 원인이 빈 칸으로 나왔음. 두 dict 분리가 root cause 였음.
# → 이 파일로 통합. category_causes.infer_cause() 는 이제 이 데이터에서 파생.

import re as _re

CATEGORY_RULES: list[tuple[str, _re.Pattern, str]] = [
    # HTTP 응답 코드 (raw_logs.fetch_http_status_for_panels 가 직접 마킹) ─────────
    # 패턴 매칭은 안 됨 — fetch 함수가 INSERT 시 category_sig 강제. 여기 등록은 cause 보여주기 위함.
    ("http-5xx-response", _re.compile(r"^$_NEVER_MATCH_$^"),
     "HTTP 5xx 서버 측 오류 응답 (response.status_code ∈ [500, 599]). "
     "ALB 5XX 카운트 패널이 잡은 카운트의 진짜 raw — 어느 endpoint·user·요청 본문이었는지 확인 가능. "
     "동시간 panel ERROR Log 와 trace_id 매칭하면 백엔드 예외 원인까지 따라갈 수 있음."),
    ("http-4xx-response", _re.compile(r"^$_NEVER_MATCH_$^"),
     "HTTP 4xx 클라이언트 측 오류 응답 (response.status_code ∈ [400, 499]). "
     "401 인증 만료·403 권한·404 path 오류·429 rate limit 등 endpoint 별 비중 확인 권장. "
     "트래픽 비례 일정 비율 발생은 정상, 비율 급증은 클라이언트/배포 변경 의심."),

    # DB pool / 연결 ─────────────────────────────────────────────────────────
    ("hikari-pool-timeout", _re.compile(r"HikariPool.*Connection is not available.*timed out"),
     "HikariCP pool 고갈 — pool size 부족 또는 long-running query / 미반환 connection. "
     "동시에 DB 자체 부하 또는 외부 호출이 transaction 안에 끼어있으면 함께 의심."),
    ("hikari-validate-fail", _re.compile(r"HikariPool.*Failed to validate connection"),
     "Hikari `maxLifetime` 이 RDS `wait_timeout` 보다 길어 DB가 먼저 close 한 connection 을 재사용한 신호. "
     "maxLifetime 을 RDS wait_timeout - 30s 이하로 조정 권장."),
    ("rds-connection-refused", _re.compile(r"Socket fail to connect.*Connection refused"),
     "RDS 인스턴스 도달 실패 — 일시적 다운/페일오버/네트워크 단절. "
     "동시간 AWS RDS event log 와 ECS task 의 ENI/보안그룹 확인."),
    ("sqlstate-conn-exception", _re.compile(r"SQL Error.*SQLState:\s*08"),
     "JDBC SQLState 08xxx (connection exception) — DB 가 먼저 connection 끊었거나 네트워크 단절. "
     "Hikari maxLifetime vs RDS wait_timeout 불일치 또는 RDS 재시작/페일오버 의심."),
    ("jpa-tx-fail", _re.compile(r"Could not open JPA EntityManager for transaction"),
     "JPA EntityManager 트랜잭션 시작 실패 — 거의 항상 DB 연결 문제 (Hikari 풀 고갈 또는 RDS 도달 실패의 후속)."),
    ("lock-wait-timeout", _re.compile(r"Lock wait timeout exceeded"),
     "MySQL row lock 경합 — long transaction 또는 같은 row 의 동시 update. "
     "트랜잭션 분리 + 외부 호출이 트랜잭션 안에 있는지 확인."),
    ("utf8mb4-encoding", _re.compile(r"Incorrect string value.*\\x[a-fA-F0-9]{2}"),
     "MySQL 컬럼이 utf8mb4 미적용 — 이모지 등 4-byte 문자 입력 실패. ALTER TABLE 또는 입력단 필터링."),
    # 외부 HTTP / WebClient ──────────────────────────────────────────────────
    ("webclient-timeout",
     _re.compile(r"(TimeoutException.*within \d+ms|WebClientRequestException.*Timeout|Did not observe any item or terminal signal)"),
     "외부 HTTP 호출 timeout — 외부 의존성(다른 서비스/외부 SaaS) 응답 지연. "
     "WebClient 의 timeout 값 vs 외부 SLA, trace 의 downstream span 확인."),
    ("webclient-5xx", _re.compile(r"WebClientResponseException.*5\d\d"),
     "외부 API 가 5xx 반환 — 외부 서비스 자체 장애 또는 요청 payload 오류."),
    ("webclient-retry-exhausted", _re.compile(r"Retries exhausted:\s*\d+/\d+"),
     "WebClient 재시도 한도 소진 — 외부 호출이 retry 한도(보통 3회) 모두 실패. "
     "외부 의존성 장기 장애 + 재시도 정책 부적합 가능. timeout/backoff 검토."),
    ("circuit-breaker-open",
     _re.compile(r"(CallNotPermittedException|CircuitBreaker\s+\S+\s+is\s+(OPEN|HALF_OPEN))"),
     "resilience4j CircuitBreaker OPEN — 실패율 임계 초과로 회로 차단. "
     "원인 호출(예: 토큰 만료·외부 5xx)이 누적된 결과. OPEN 동안엔 fallback 동작 확인."),
    ("dns-resolution-fail",
     _re.compile(r"(UnknownHostException|Name or service not known|Temporary failure in name resolution)"),
     "DNS 이름 해석 실패 — 외부 엔드포인트(AWS Lambda·외부 API) 호스트명을 못 찾음. "
     "VPC DNS / Route53 / 엔드포인트 URL 오타 / 일시적 DNS 장애 확인."),
    ("reactor-error-dropped", _re.compile(r"Operator called default onErrorDropped"),
     "Reactor onErrorDropped — 비동기 체인에서 cancellation 후 도착한 신호. "
     "보통 client 측 cancellation (timeout, 사용자 이탈) 의 부수효과로 단독 분석 가치 낮음."),
    # 외부 SaaS ──────────────────────────────────────────────────────────────
    ("braze-timeout",
     _re.compile(r"Braze.*(TimeoutException|timed out|canvas trigger.*Server Error)"),
     "Braze SaaS 응답 지연/타임아웃 — outbound 의존성 이슈. fallback 미구성 시 메시지 유실/재시도 폭증."),
    ("cj-token-expired", _re.compile(r"CjLogistics.*TokenExpired|발급된 인증키를 확인"),
     "CJ대한통운 인증키 만료(401) — 키 재발급 또는 자동 갱신 누락. 외부 권역조회/주소정제 호출 영향."),
    # Kafka ──────────────────────────────────────────────────────────────────
    ("kafka-listener-fail", _re.compile(r"ListenerExecutionFailedException"),
     "Kafka consumer listener 메소드 예외 — handler 내부 비즈니스/DB/외부 호출 실패. "
     "보통 DefaultErrorHandler 의 재시도 → Dead Record 흐름을 따라감."),
    ("kafka-seek-current", _re.compile(r"Seek to current after exception"),
     "Kafka 재시도 메커니즘이 발생시킨 WARN — 실패 자체가 아니라 retry 진행 신호. "
     "진짜 실패는 retry 한도 후 Dead Record 가 있는지 확인."),
    ("kafka-dead-record", _re.compile(r"Dead Record|DeadLetterPublishingRecoverer"),
     "재시도 실패로 Dead Letter Topic 전송됨 — 영구 실패. 수동 재처리 또는 DLT replay 필요."),
    ("kafka-error-handler", _re.compile(r"Error handler threw an exception"),
     "Kafka DefaultErrorHandler 가 예외 처리 중 자신도 예외 던짐. "
     "보통 listener 비즈니스 실패 + DLT publish 실패 조합. listener 내부 + DLT 토픽 설정 동시 확인."),
    ("kafka-retry-record", _re.compile(r"^Retry Record topic:"),
     "Kafka 리스너 재시도 record — 실패 후 retry 동작 중 (실패 자체는 아님). "
     "동일 record 가 max retry 후 Dead Record 로 전이되는지 추적."),
    # 비즈니스 검증 / 정상 흐름 ──────────────────────────────────────────────
    ("business-validation-fail",
     _re.compile(r"BadRequestException.*(이미 가입|존재하지 않는|일치하지 않|네이버 간편 로그인|비밀번호를 정확)"),
     "사용자 입력 검증 실패 (BadRequestException) — 잘못된 로그인/중복 가입/누락 필드 등 정상 흐름의 검증 분기. "
     "ERROR 가 아닌 WARN 로 분류되며 보통 운영 조치 불필요 (INFO 다운그레이드 검토)."),
    ("claim-idempotency-skip",
     _re.compile(r"이미 재배송완료 처리된|이미 처리된 교환|이미 .*처리.*skip"),
     "재배송완료/교환 처리 멱등성 가드 — 같은 record 가 다시 들어왔을 때 skip 동작. "
     "Kafka at-least-once 의 정상 흐름. 운영 조치 불필요."),
    ("spring-startup-warning",
     _re.compile(r"(spring\.jpa\.open-in-view is enabled|convention-based annotation attribute overrides is deprecated|Using generated security password)"),
     "Spring Framework 부팅 시 기본 설정 경고 — 운영 영향 없는 안내성 로그. 노이즈 필터링 권장."),
    # 결제 / 인증 / 코드 버그 ────────────────────────────────────────────────
    ("iamport-callback-fail", _re.compile(r"iamport callback fail"),
     "결제 PG(iamport) webhook 비즈니스 응답 실패 — 잔액 부족/사용자 취소/카드 한도 등 "
     "정상 흐름의 일부도 포함. INFO 다운그레이드 검토."),
    ("auth-failure",
     _re.compile(r"AuthenticationException.*Full authentication is required"),
     "인증 실패(401) — 토큰 만료/잘못된 토큰. /index.php /eval-stdin.php 같은 path 면 스캐너 봇 트래픽."),
    ("npe", _re.compile(r"NullPointerException"),
     "NullPointerException — 코드 버그. stack_trace 의 첫 라인 확인."),
    # 미분류('other')로 뭉개지던 실제 다발 패턴 보강 (2026-07-22)
    # — ERROR Log 카드의 '발생 카테고리' 표가 'other N건' 으로만 나와 설명이 부실했던 원인.
    ("arg-type-mismatch",
     _re.compile(r"MethodArgumentTypeMismatchException|Failed to convert value of type"),
     "요청 파라미터 타입 불일치 — 클라이언트가 경로/쿼리 변수에 잘못된 형식을 전송 "
     "(예: 숫자 자리에 문자열 'NaN'). 서버는 400 으로 마감하지만 ERROR 레벨로 기록돼 "
     "ERROR 카운트를 부풀린다. 프론트 전송값 검증으로 제거 가능."),
    ("external-5xx-response",
     _re.compile(r"5xx 외부 시스템 오류|외부 시스템 오류.*statusCode:\s*5\d\d"),
     "연동 시스템이 5xx 응답 — 우리 코드 결함이 아닌 upstream 장애·타임아웃. "
     "statusCode 와 response 본문으로 어느 서비스인지 특정하고 재시도·폴백 설정을 확인."),
]


# 후방 호환 alias — 일부 모듈이 _CATEGORY_PATTERNS 의 (sig, regex) tuple 로 사용 중.
_CATEGORY_PATTERNS: list[tuple[str, _re.Pattern]] = [(sig, pat) for sig, pat, _ in CATEGORY_RULES]


# 카테고리 → 추정 원인 dict (category_causes.infer_cause 가 import 해서 사용).
# CATEGORY_RULES 변경 시 자동 동기화 — sync 누락 버그 방지.
CATEGORY_CAUSES: dict[str, str] = {sig: cause for sig, _, cause in CATEGORY_RULES}


def categorize(message: str) -> str:
    """메시지에서 카테고리 시그니처 추출. 매칭 안 되면 'other'."""
    if not message:
        return "other"
    head = message[:1000]
    for name, pat in _CATEGORY_PATTERNS:
        if pat.search(head):
            return name
    return "other"


# ---------- trace_id 추출 (fields JSON 에서) ----------

_TRACE_KEYS = ("trace_id", "traceId", "trace.id", "traceID", "X-B3-TraceId", "x-b3-traceid")


def extract_trace_id(fields: dict | None) -> str | None:
    if not fields or not isinstance(fields, dict):
        return None
    for k in _TRACE_KEYS:
        v = fields.get(k)
        if v and isinstance(v, str) and len(v) >= 16:
            return v
    return None


# ---------- Grafana Tempo Explore URL 생성 ----------

import urllib.parse as _urllib_parse


def tempo_explore_url(
    grafana_base_url: str,
    datasource_uid: str,
    trace_id: str,
    *,
    window_from: str = "now-14d",
    window_to: str = "now",
) -> str:
    """trace_id → Grafana Explore (Tempo) 페이지 직접 링크.

    클릭 한 번으로 새 탭에서 trace 풀 화면 진입 가능.

    핵심: 사용자 환경(grafana.pet-friends.co.kr)에서 UI 가 직접 만드는 URL 형식과 동일해야 함.
    실측된 정답 형식:
      - queryType: "traceql" (NOT "traceId")
      - query: raw hex trace_id 그대로 (TraceQL `{ traceId = "..." }` 표현식 아님)
      - 추가 필드: limit=20, tableType="traces", metricsQueryType="range",
                   serviceMapUseNativeHistograms=false
      - compact: false 포함
    이전엔 "traceId" 로 잘못 만들어 "트레이스 아이디 조회되어서 보여지지 않음" 발생.
    window_from/window_to 는 ISO-8601 Z string 또는 "now-Xd" relative string.
    """
    panes = {
        "a": {
            "datasource": datasource_uid,
            "queries": [{
                "query": trace_id,
                "queryType": "traceql",
                "refId": "A",
                "datasource": {"type": "tempo", "uid": datasource_uid},
                "limit": 20,
                "tableType": "traces",
                "metricsQueryType": "range",
                "serviceMapUseNativeHistograms": False,
            }],
            "range": {"from": window_from, "to": window_to},
            "compact": False,
        }
    }
    # quote_via=quote 로 공백을 %20 으로 인코딩 (기본 urlencode 는 + 로 변환해 TraceQL 파싱 오류).
    qs = _urllib_parse.urlencode(
        {"schemaVersion": "1", "panes": json.dumps(panes, separators=(",", ":")), "orgId": "1"},
        quote_via=_urllib_parse.quote,
    )
    return f"{grafana_base_url.rstrip('/')}/explore?{qs}"


def opensearch_dashboards_url(
    dashboards_base_url: str,
    trace_id: str | None,
    *,
    index_pattern_id: str,
    window_from: str = "now-14d",
    window_to: str = "now",
    lucene_query: str | None = None,
) -> str:
    """OpenSearch Dashboards Discover 직접 링크 생성 (Grafana 우회).

    OpenSearch Dashboards 의 `index` 파라미터는 **pattern title 이 아니라 saved-object ID** 여야 한다.
    title 을 넘기면 sample data 인덱스로 fallback 되어 결과가 없음. ID 는 settings.yaml 의 매핑 사용.
    Rison 에선 hyphen 포함 UUID 가 식별자로 파싱 안 되므로 single-quote 로 감싸야 함. 이전엔 따옴표 없어서
    OpenSearch Dashboards 가 invalid ref 로 보고 sample_data_logs 로 fallback 됐다.

    query 우선순위:
      - lucene_query 명시 시 그것을 사용 (예: 'category 키워드 검색')
      - 아니면 trace_id 있으면 trace_id 검색
      - 둘 다 없으면 query 절 생략 (전체 보기)
    window_from/window_to 는 ISO-8601 Z string (e.g. "2026-05-13T00:00:00.000Z") 또는 relative ("now-14d").
    """
    # OpenSearch Dashboards 7.10 의 Discover URL — Rison 형식.
    # 필드 순서 columns→filters→index→interval→query→sort. query 안의 " 는 %22 로 인코딩.
    if lucene_query:
        # lucene 안의 single-quote 는 \' 로 이스케이프
        _q = lucene_query.replace("'", "\\'")
        query_part = f"query:(language:lucene,query:'{_q}'),"
    elif trace_id:
        query_part = f"query:(language:lucene,query:'trace_id:\"{trace_id}\"'),"
    else:
        query_part = "query:(language:lucene,query:''),"
    a_param = (
        f"(columns:!(_source),"
        f"filters:!(),"
        f"index:'{index_pattern_id}',"               # ← single-quote 로 감싸 Rison 파싱 안전화
        f"interval:auto,"
        f"{query_part}"
        f"sort:!(!('@timestamp',desc)))"
    )
    g_param = f"(time:(from:'{window_from}',to:'{window_to}'))"
    # single quote(') 는 Rison 문법의 일부이므로 safe set 에 포함 — encode 되면 OpenSearch Dashboards 가 파싱 못함
    a_enc = _urllib_parse.quote(a_param, safe=":,()!*-'\\")
    g_enc = _urllib_parse.quote(g_param, safe=":,()!*-'")
    return f"{dashboards_base_url.rstrip('/')}/_dashboards/app/discover#/?_g={g_enc}&_a={a_enc}"


# log_index 에서 service prefix 추출 — settings.yaml 의 index_pattern_ids 매핑 키와 매칭용.
# 예: "backend-order-service-2026-w21" → "backend-order-service"
import re as _re_mod

_LOG_INDEX_PREFIX_RE = _re_mod.compile(r"^(backend-[a-z\-]+-service)")


def extract_service_prefix(log_index: str | None) -> str | None:
    if not log_index:
        return None
    m = _LOG_INDEX_PREFIX_RE.match(log_index)
    return m.group(1) if m else None
