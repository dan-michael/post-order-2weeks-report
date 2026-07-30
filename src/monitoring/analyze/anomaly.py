"""이상 탐지 알고리즘.

1. **윈도우 임계치 룰** (config/thresholds.yaml) — 패널 title 매칭
   - absolute_warn / absolute_crit : 현재 윈도우 평균이 절대 임계치 초과
   - absolute_min_jump : 절대 변화량 (현재 mean - 이전 mean) 임계치
   - mean_pct / max_pct : 변화율(%) 임계치

2. **z-score 시점 이상** — 현재 윈도우 안에서 평균 ± k*σ 를 벗어나는 시점
   - 통계 기반 단순 outlier 탐지. 빠르고 직관적.

3. **STL 분해 잔차 이상** — 추세·계절성 제거 후 잔차의 큰 값
   - 주기적 패턴(일일 트래픽 사이클 등)을 제거하므로 진짜 이상만 남음
   - 데이터가 2*period 미만이면 비활성화
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd


@dataclass
class AnomalyFlag:
    severity: str  # "warn" / "crit" / "info"
    rule: str  # "threshold:absolute" / "zscore" / "stl_residual" / "window_pct"
    message: str
    metric: dict[str, float | str | None] | None = None


# -------------------- 1. 임계치 룰 --------------------


def _title_match(rule_match: dict, title: str) -> bool:
    if not rule_match:
        return False
    if "title_contains" in rule_match:
        return rule_match["title_contains"].lower() in title.lower()
    if "title_regex" in rule_match:
        return re.search(rule_match["title_regex"], title) is not None
    return False


# 사용자 정의 severity 기준 (2026-05-27 갱신):
#   Critical = 지표를 꼭 확인해야 함 (실 문제 발생: 현재값이 임계 초과 / 신규 spike / 명확한 회귀)
#   Warn     = 확인 안해도 되나 특이사항 있음 (변동은 있으나 즉시 위험 없음)
#   Info     = 이전과 비슷·동일·개선됨 (특별한 사항 없음, prev spike 가 사라진 경우 포함)
#
# 핵심 후처리 규칙:
#   - 패널이 "낮을수록 좋음" (ERROR/WARN log, 5XX, slow API, lag, fail, error count 등) 이고
#     cur_mean < prev_mean (값 감소) 이면 = 회복/정상화 → warn 을 info 로 다운그레이드.
#   - cur_mean 이 절대 baseline (=0 또는 매우 낮음) 이면 더 강하게 info 로 강등.
_LOWER_IS_BETTER_KEYWORDS = (
    "error log", "warn log", "5xx", "4xx", "slow api", "lag", "fail",
    "exception", "timeout", "deadlock", "dead record", "throttle",
    "error count", "errors",
)

# ERROR/5xx — '1건이라도 발생하면 운영자가 즉시 확인해야 하는' 패널.
# 회복 다운그레이드 적용 안 하고, 절대 카운트 기준으로 strict 분류한다.
#   cur_max > 50  → critical
#   cur_max > 0   → warn
#   cur_max == 0  → ok (변경 안 함)
# API Gateway "Error Count" 는 별도 처리 — 트래픽 큰 GW 는 절대 카운트가 평상시도 큼 (rate 기반 룰).
_STRICT_ERROR_KEYWORDS = ("error log", "5xx")
_STRICT_CRIT_THRESHOLD = 50  # cur_max 단위 (분 또는 5분 step 의 1 bucket 안 카운트)


# ─────────────── 패널 카테고리 분류기 (docs/PANEL_PROFILES.md 매트릭스) ───────────────
# 패널마다 성격이 다르므로 일반 룰을 일률적으로 적용하면 거짓 양성/음성이 많아진다.
# 패널 제목 패턴으로 카테고리 식별 후 카테고리별 룰만 적용. 새 패널 추가 시 여기에 등록.
import re as _re

_CATEGORY_MATCHERS: list[tuple[str, _re.Pattern]] = [
    # table 패널 (호출 수 등) — 시계열 분석 안 됨
    ("excluded_table",            _re.compile(r"(?i)호출 수")),
    # Node Mobile API ERROR Log — 평소 수천 단위라 strict 부적절. 별도 카테고리 (전체 매처 위에 우선).
    ("log_count_high_volume",     _re.compile(r"(?i)^Node Mobile API ERROR Log$")),
    # Process Age — 정보 패널 (Deploy Age 와 유사)
    ("process_age",               _re.compile(r"(?i)Process Age|Oldest Process")),
    # 로그 카운트 strict (ERROR Log / WARN Log / 5XX)
    ("log_count_strict",          _re.compile(r"(?i)\b(ERROR Log|WARN Log|5XX)\b")),
    # API Gateway Error Count 는 별도 — 비율 룰
    ("api_gateway_error_rate",    _re.compile(r"(?i)^Error Count$")),
    # API Gateway 요청 수 / Kafka throughput — info only
    ("api_gateway_traffic",       _re.compile(r"(?i)^요청 수$")),
    ("kafka_throughput",          _re.compile(r"(?i)분당 메시지")),
    # 4XX 는 트래픽 비례
    ("http_4xx_traffic_proportional", _re.compile(r"(?i)\b4XX\b")),
    # Slow API count (Slow API 패널이 latency_absolute 보다 우선 — 카운트 기반)
    ("slow_api_count",            _re.compile(r"(?i)Slow API")),
    # Latency
    ("latency_absolute",          _re.compile(r"(?i)^Latency$")),
    # Lambda
    ("lambda_duration",           _re.compile(r"(?i)(token-\S+|user-expire)\s+Duration")),
    ("lambda_invocation",         _re.compile(r"(?i)(token-|user-expire).*Invocation")),
    ("lambda_concurrency",        _re.compile(r"(?i)(ConcurrentExecutions|동시성)")),
    ("lambda_throttle",           _re.compile(r"(?i)(Throttles|쓰로틀링)")),
    # ECS Task
    ("task_count",                _re.compile(r"(?i)\bTask\b")),
    ("deploy_age",                _re.compile(r"(?i)Deploy Age")),
    # RDS — Freeable Memory / FreeStorage 는 memory_pct 매처보다 우선 (bytes 절대값 비교, % 룰 부적합)
    ("rds_free_inverse",          _re.compile(r"(?i)(FreeStorageSpace|사용 가능한 메모리|사용 가능한 스토리지|Freeable|Free Storage)")),
    ("rds_replica_lag",           _re.compile(r"(?i)ReplicaLag")),
    ("rds_connection",            _re.compile(r"(?i)^Connection|^DB Connections")),
    # CPU / Memory (일반 어플리케이션)
    ("cpu_with_deploy_correlation", _re.compile(r"(?i)\bCPU\b")),
    ("memory_pct",                _re.compile(r"(?i)\bMemory\b")),
    # Redis
    ("redis_cache_hit",           _re.compile(r"(?i)CacheHit Rate")),
    ("redis_cache_miss",          _re.compile(r"(?i)Cache Misses")),
    ("redis_ttl_keys",            _re.compile(r"(?i)TTL이 설정된 키|CurrVolatileItems")),
    ("redis_memory",              _re.compile(r"(?i)DatabaseCapacityUsagePercentage|사용 중인 용량")),
    ("redis_cpu",                 _re.compile(r"(?i)EngineCPU")),
    # Kafka
    ("kafka_lag",                 _re.compile(r"(?i)Consumer Group Lag")),
    # SLI / Lighthouse
    ("sli_high",                  _re.compile(r"(?i)\bSLI\b")),
    ("lighthouse_lcp",            _re.compile(r"(?i)^LCP")),
    ("lighthouse_cls",            _re.compile(r"(?i)^CLS")),
    ("lighthouse_tbt",            _re.compile(r"(?i)^TBT")),
    # Slow API count
    ("slow_api_count",            _re.compile(r"(?i)Slow API.*\(1초\+\)|Slow API.*\(0.5초")),
]


def classify_panel(title: str) -> str:
    """패널 제목 → 카테고리 (docs/PANEL_PROFILES.md 단일 source).

    매처는 위에서부터 첫 매치 반환 — 우선순위 순서가 중요.
    예: Node Mobile API ERROR Log 는 log_count_high_volume 이 log_count_strict 보다 위에 정의됨.
    """
    if not title:
        return "uncategorized"
    for cat, pat in _CATEGORY_MATCHERS:
        if pat.search(title):
            return cat
    return "uncategorized"


def _is_lower_better(title: str) -> bool:
    """이 메트릭이 '낮을수록 좋은' 종류인지 추정. 매칭 안 되면 보수적으로 False."""
    if not title:
        return False
    t = title.lower()
    return any(k in t for k in _LOWER_IS_BETTER_KEYWORDS)


def _is_strict_error_panel(title: str) -> bool:
    """ERROR Log / 5xx 같이 1건도 위험한 패널인지."""
    if not title:
        return False
    t = title.lower()
    return any(k in t for k in _STRICT_ERROR_KEYWORDS)


def _apply_strict_error_rule(
    flags: list["AnomalyFlag"],
    panel_title: str,
    cur_mean: float | None,
    cur_max: float | None,
) -> list["AnomalyFlag"]:
    """ERROR Log / 5xx 패널의 강제 분류 — 절대 카운트 기준.

    Critical: cur_max > 50 (대량 발생)
    Warn    : cur_max > 0  (1건 이상 발생 — 무조건 확인)
    cur_max == 0 인 경우엔 변경 안 함 (회복/ok 유지).
    회복 다운그레이드(_downgrade_recovery) 보다 우선 적용.
    """
    if not _is_strict_error_panel(panel_title) or cur_max is None:
        return flags
    if cur_max > _STRICT_CRIT_THRESHOLD:
        flags = list(flags) + [
            AnomalyFlag(
                severity="crit",
                rule="strict_error_count",
                message=f"cur_max={cur_max:.0f} > {_STRICT_CRIT_THRESHOLD} — ERROR/5xx 대량 발생",
            )
        ]
    elif cur_max > 0:
        # 기존 flags 에 warn 이 이미 있으면 중복 추가 안 함 (severity_rank 가 어차피 warn 으로 결정)
        flags = list(flags) + [
            AnomalyFlag(
                severity="warn",
                rule="strict_error_any",
                message=f"ERROR/5xx 발생 (cur_max={cur_max:.0f}) — 1건이라도 발생하면 확인 대상",
            )
        ]
    return flags


def _downgrade_recovery(
    flags: list["AnomalyFlag"],
    panel_title: str,
    cur_mean: float | None,
    prev_mean: float | None,
    cur_max: float | None = None,
    prev_max: float | None = None,
) -> list["AnomalyFlag"]:
    """'회복' 패턴이면 warn 을 info 로 다운그레이드.

    조건 (모두 만족):
      A. 패널이 lower-is-better (ERROR/WARN/5XX/Slow API/Lag 등)
      B. cur_mean < prev_mean  (값이 감소)
      C. cur_mean 이 prev_mean 의 50% 미만이거나, cur_mean 자체가 1.0 미만 (사실상 baseline)
      D. (가드) cur_max 가 prev_max 대비 50% 미만 또는 cur_max < 10
         — cur 윈도우에 큰 단발 spike(예: ERROR burst) 가 있으면 회복이라도 강등 금지.
           ERROR Log 평균만 보면 떨어졌지만 한 시점에 850건 spike 같은 burst 는 운영자가 확인해야 함.

    crit 은 절대 임계 위반이므로 다운그레이드하지 않음.
    """
    if not flags or cur_mean is None or prev_mean is None:
        return flags
    if not _is_lower_better(panel_title):
        return flags
    if cur_mean >= prev_mean:
        return flags
    if not (cur_mean <= prev_mean * 0.5 or cur_mean < 1.0):
        return flags
    # 가드 D — burst 검출. cur_max 모를 때만 통과 (보수적으로 강등).
    if cur_max is not None:
        # cur_max 자체가 큰 절대값 (≥10) 이고 prev_max 의 절반 이상이면 burst 잔존 → 강등 안 함.
        if cur_max >= 10.0 and (prev_max is None or cur_max >= prev_max * 0.5):
            return flags
    return [
        AnomalyFlag(
            severity="info" if f.severity == "warn" else f.severity,
            rule=f.rule,
            message=f.message + " (회복: cur < prev, info 강등)",
            metric=f.metric,
        )
        for f in flags
    ]


# ─────────────── 카테고리별 룰 함수 ───────────────
# 각 함수는 cur stats 와 cur 시리즈의 p50/p95 를 받아 AnomalyFlag list 반환.
# within-window baseline 룰: prev 윈도우 없어도 cur 자체 분포로 "평소와 다름" 판단.

def _rule_latency_absolute(cur_max: float | None, cur_mean: float | None, *, series_label: str = "") -> list[AnomalyFlag]:
    """Latency Max 절대 임계 — 30000ms 같은 거짓 INFO 분류 차단."""
    flags: list[AnomalyFlag] = []
    if cur_max is None:
        return flags
    is_max = "max" in (series_label or "").lower()
    if is_max:
        if cur_max >= 10000:
            flags.append(AnomalyFlag(severity="crit", rule="latency:max_absolute",
                                     message=f"Max Latency {cur_max:.0f}ms ≥ 10000ms (사용자 timeout 임박)"))
        elif cur_max >= 5000:
            flags.append(AnomalyFlag(severity="warn", rule="latency:max_absolute",
                                     message=f"Max Latency {cur_max:.0f}ms ≥ 5000ms (느림)"))
    # Avg series — 전체 사용자 영향
    if not is_max and cur_mean is not None:
        if cur_mean >= 500:
            flags.append(AnomalyFlag(severity="warn", rule="latency:avg_absolute",
                                     message=f"Avg Latency {cur_mean:.0f}ms ≥ 500ms"))
    return flags


def _rule_cpu_with_deploy(cur_max: float | None, cur_mean: float | None, cur_p95: float | None) -> list[AnomalyFlag]:
    """CPU — 절대 임계 + within-window spike. 배포 ±30분 강등은 runner 에서 별도 적용."""
    flags: list[AnomalyFlag] = []
    if cur_mean is not None:
        if cur_mean >= 80:
            flags.append(AnomalyFlag(severity="crit", rule="cpu:absolute_sustained",
                                     message=f"평균 CPU {cur_mean:.1f}% ≥ 80% (sustained)"))
        elif cur_mean >= 60:
            flags.append(AnomalyFlag(severity="warn", rule="cpu:absolute_sustained",
                                     message=f"평균 CPU {cur_mean:.1f}% ≥ 60%"))
    # within-window spike — p95 대비 max 가 큰 폭 spike + abs 의미 있는 값
    if cur_max is not None and cur_p95 is not None and cur_p95 > 0:
        if cur_max >= 50 and cur_max >= cur_p95 * 3 and cur_mean is not None and cur_mean < 20:
            flags.append(AnomalyFlag(severity="warn", rule="cpu:baseline_spike", metric="max_pct",
                                     message=f"단발 spike cur_max={cur_max:.0f}% (p95={cur_p95:.1f}%의 {cur_max/cur_p95:.1f}배) — 평균은 안정. 배포 ±30분 외면 진짜 신호"))
    return flags


def _rule_memory_pct(cur_mean: float | None) -> list[AnomalyFlag]:
    flags: list[AnomalyFlag] = []
    if cur_mean is None:
        return flags
    if cur_mean >= 85:
        flags.append(AnomalyFlag(severity="crit", rule="memory:absolute",
                                 message=f"평균 Memory {cur_mean:.1f}% ≥ 85%"))
    elif cur_mean >= 70:
        flags.append(AnomalyFlag(severity="warn", rule="memory:absolute",
                                 message=f"평균 Memory {cur_mean:.1f}% ≥ 70%"))
    return flags


def _rule_rds_replica_lag(cur_max: float | None, cur_mean: float | None) -> list[AnomalyFlag]:
    flags: list[AnomalyFlag] = []
    if cur_max is None:
        return flags
    if cur_max >= 5:
        flags.append(AnomalyFlag(severity="crit", rule="rds:replica_lag",
                                 message=f"ReplicaLag max {cur_max:.1f}s ≥ 5s — replica 의미 없음"))
    elif cur_mean is not None and cur_mean >= 1:
        flags.append(AnomalyFlag(severity="warn", rule="rds:replica_lag",
                                 message=f"ReplicaLag 평균 {cur_mean:.2f}s ≥ 1s sustained"))
    return flags


def _rule_kafka_lag(cur_max: float | None, cur_mean: float | None) -> list[AnomalyFlag]:
    flags: list[AnomalyFlag] = []
    if cur_max is None:
        return flags
    if cur_max >= 10:
        flags.append(AnomalyFlag(severity="crit", rule="kafka:lag",
                                 message=f"Consumer Lag max {cur_max:.1f}s ≥ 10s — 컨슈머 다운 의심"))
    elif cur_mean is not None and cur_mean >= 1:
        flags.append(AnomalyFlag(severity="warn", rule="kafka:lag",
                                 message=f"Consumer Lag 평균 {cur_mean:.2f}s ≥ 1s sustained"))
    return flags


def _rule_sli_high(cur_min: float | None, cur_mean: float | None) -> list[AnomalyFlag]:
    """SLI — 99.9%+ 정상. 떨어지면 위험."""
    flags: list[AnomalyFlag] = []
    val = cur_min if cur_min is not None else cur_mean
    if val is None:
        return flags
    if val < 99:
        flags.append(AnomalyFlag(severity="crit", rule="sli:below",
                                 message=f"SLI min {val:.2f}% < 99% (1%+ 사용자 영향)"))
    elif val < 99.9:
        flags.append(AnomalyFlag(severity="warn", rule="sli:below",
                                 message=f"SLI min {val:.2f}% < 99.9% (SLO 미달)"))
    return flags


def _rule_lighthouse(category: str, cur_max: float | None) -> list[AnomalyFlag]:
    """Lighthouse Web Vitals — **Grafana 패널 기준선(fieldConfig.thresholds red line)** 기준.

    Grafana 는 green/red 단일 임계만 둔다 (2026-06-12 대시보드 확인):
      LCP red ≥ 4000ms / CLS red ≥ 0.25 / TBT red ≥ 600ms.
    그 선을 넘으면 '나쁨(red)', 이하면 '좋음(green)' 으로 이분 분류한다.
    (이전엔 AI 가 임의 중간 warn tier 2500/0.1/300 을 뒀으나 Grafana 엔 없어 제거 — 사용자 피드백.)
    """
    flags: list[AnomalyFlag] = []
    if cur_max is None:
        return flags
    GRAFANA_RED = {  # Grafana fieldConfig.thresholds 의 red step value 와 동기화
        "lighthouse_lcp": (4000, "ms"),
        "lighthouse_cls": (0.25, ""),
        "lighthouse_tbt": (600, "ms"),
    }
    if category not in GRAFANA_RED:
        return flags
    red_t, unit = GRAFANA_RED[category]
    name = category.replace("lighthouse_", "").upper()
    if cur_max >= red_t:
        flags.append(AnomalyFlag(severity="crit", rule=f"{category}:over_threshold",
                                 message=f"{name} max {cur_max:.2f}{unit} ≥ {red_t}{unit} (Grafana 기준선 초과 — 나쁨)"))
    else:
        # 기준선 이하 = '좋음'. 프론트 핵심 지표라 ok 로 숨기지 않고 info 로 항상 카드에 노출.
        flags.append(AnomalyFlag(severity="info", rule=f"{category}:good",
                                 message=f"{name} max {cur_max:.2f}{unit} < {red_t}{unit} (Grafana 기준선 이하 — 좋음)"))
    return flags


def _rule_slow_api_baseline(cur_max: float | None, cur_p95: float | None) -> list[AnomalyFlag]:
    """Slow API 카운트 — within-window baseline spike."""
    flags: list[AnomalyFlag] = []
    if cur_max is None or cur_p95 is None or cur_p95 <= 0:
        return flags
    if cur_max >= 20 and cur_max >= cur_p95 * 5:
        flags.append(AnomalyFlag(severity="warn", rule="slow_api:baseline_spike",
                                 message=f"Slow API spike {cur_max:.0f} (p95 {cur_p95:.0f}의 {cur_max/cur_p95:.1f}배)"))
    return flags


def _rule_redis_cache_hit_drop(cur_min: float | None, cur_p50: float | None) -> list[AnomalyFlag]:
    flags: list[AnomalyFlag] = []
    if cur_min is None or cur_p50 is None or cur_p50 <= 0:
        return flags
    if cur_min < cur_p50 * 0.3 and cur_p50 >= 20:
        flags.append(AnomalyFlag(severity="warn", rule="redis:cache_hit_drop",
                                 message=f"CacheHit min {cur_min:.1f}% (p50 {cur_p50:.1f}% 의 30% 미만)"))
    return flags


def _rule_log_count_strict(panel_title: str, cur_max: float | None) -> list[AnomalyFlag]:
    """ERROR/WARN/5XX 카운트 — 1건도 위험."""
    flags: list[AnomalyFlag] = []
    if cur_max is None:
        return flags
    if cur_max > 50:
        flags.append(AnomalyFlag(severity="crit", rule="strict_error_count",
                                 message=f"cur_max={cur_max:.0f} > 50 — ERROR/WARN/5xx 대량 발생"))
    elif cur_max > 0:
        flags.append(AnomalyFlag(severity="warn", rule="strict_error_any",
                                 message=f"ERROR/WARN/5xx 발생 (cur_max={cur_max:.0f}) — 1건이라도 확인 대상"))
    return flags


def _rule_log_count_high_volume(cur_max: float | None, cur_mean: float | None, cur_p95: float | None) -> list[AnomalyFlag]:
    """Node Mobile API ERROR Log 같이 평소 수천 단위 패널 — within-window baseline spike + 큰 절대 임계."""
    flags: list[AnomalyFlag] = []
    if cur_max is None:
        return flags
    # 절대 임계 — 평소 수천 단위라 1만건 이상이면 진짜 큰 신호
    if cur_max >= 10000:
        flags.append(AnomalyFlag(severity="crit", rule="log_high_volume:absolute",
                                 message=f"cur_max={cur_max:.0f} ≥ 10000 (대량 발생)"))
    elif cur_p95 is not None and cur_p95 > 0 and cur_max >= cur_p95 * 3 and cur_max >= 1000:
        flags.append(AnomalyFlag(severity="warn", rule="log_high_volume:baseline_spike",
                                 message=f"cur_max={cur_max:.0f} (p95 {cur_p95:.0f}의 {cur_max/cur_p95:.1f}배) — 평소 대비 spike"))
    return flags


def _rule_http_4xx_traffic_proportional(cur_max: float | None, cur_p95: float | None) -> list[AnomalyFlag]:
    """4XX — 트래픽 비례. 평소 대비 5배 spike + 절대값 20 이상."""
    flags: list[AnomalyFlag] = []
    if cur_max is None or cur_p95 is None or cur_p95 <= 0:
        return flags
    if cur_max >= 20 and cur_max >= cur_p95 * 5:
        flags.append(AnomalyFlag(severity="warn", rule="http_4xx:baseline_spike",
                                 message=f"4XX cur_max={cur_max:.0f} (p95 {cur_p95:.0f}의 {cur_max/cur_p95:.1f}배) — 평소 대비 큰 spike"))
    return flags


def _rule_task_count(cur_min: float | None, cur_max: float | None, cur_mean: float | None) -> list[AnomalyFlag]:
    """ECS Task 수 — 0 으로 떨어지면 crit. 일시 변동은 info."""
    flags: list[AnomalyFlag] = []
    if cur_min is not None and cur_min == 0 and cur_mean is not None and cur_mean < 1:
        flags.append(AnomalyFlag(severity="crit", rule="task_count:zero",
                                 message=f"Task count min=0 — 모든 인스턴스 다운"))
    return flags


def _rule_lambda_duration(cur_max: float | None, cur_mean: float | None) -> list[AnomalyFlag]:
    """Lambda Duration — 절대 ms 임계. 단발 max spike 는 cold start 가능."""
    flags: list[AnomalyFlag] = []
    if cur_mean is None:
        return flags
    if cur_mean >= 1000:
        flags.append(AnomalyFlag(severity="warn", rule="lambda_duration:sustained",
                                 message=f"평균 Duration {cur_mean:.0f}ms ≥ 1000ms (외부 의존성 지연 의심)"))
    # Max spike 는 cold start 가능성 — info 로 둠. 다만 매우 큰 값 (5초+) 은 warn.
    if cur_max is not None and cur_max >= 5000:
        flags.append(AnomalyFlag(severity="warn", rule="lambda_duration:max_spike",
                                 message=f"max Duration {cur_max:.0f}ms ≥ 5000ms (cold start 추정 가능하나 확인 필요)"))
    return flags


def _rule_lambda_concurrency(cur_max: float | None, cur_mean: float | None) -> list[AnomalyFlag]:
    """Lambda ConcurrentExecutions — 1000 (default 한도) 근접 시 위험."""
    flags: list[AnomalyFlag] = []
    if cur_max is None:
        return flags
    if cur_max >= 800:
        flags.append(AnomalyFlag(severity="crit", rule="lambda_concurrency:near_limit",
                                 message=f"max ConcurrentExecutions {cur_max:.0f} ≥ 800 (default 한도 1000 근접)"))
    elif cur_max >= 500:
        flags.append(AnomalyFlag(severity="warn", rule="lambda_concurrency:high",
                                 message=f"max ConcurrentExecutions {cur_max:.0f} ≥ 500"))
    return flags


def _rule_rds_cpu(cur_mean: float | None, cur_max: float | None) -> list[AnomalyFlag]:
    """RDS CPU — abs 임계. 야간 vacuum 등 단발 spike 자연스러우니 mean 위주."""
    flags: list[AnomalyFlag] = []
    if cur_mean is not None:
        if cur_mean >= 80:
            flags.append(AnomalyFlag(severity="crit", rule="rds_cpu:sustained",
                                     message=f"평균 RDS CPU {cur_mean:.1f}% ≥ 80%"))
        elif cur_mean >= 50:
            flags.append(AnomalyFlag(severity="warn", rule="rds_cpu:sustained",
                                     message=f"평균 RDS CPU {cur_mean:.1f}% ≥ 50%"))
    return flags


def _rule_rds_connection(cur_max: float | None, cur_mean: float | None) -> list[AnomalyFlag]:
    """RDS Connection 수 — leak 의심 패턴.

    절대 임계는 RDS instance 별 max_connections 모르니 보수적으로:
    - cur_max 가 cur_mean 의 1.5배 이상이면 spike 의심
    - cur_mean 자체가 보통 운영 안정값 대비 매우 크면 확인 필요 (사용자 운영 정책으로 조정)
    """
    flags: list[AnomalyFlag] = []
    # 명확한 임계 룰 없음 — info 만. 사용자 운영팀이 instance 별 max_connections 명시 시 추가 가능.
    return flags


def _rule_redis_cpu(cur_mean: float | None, cur_max: float | None) -> list[AnomalyFlag]:
    flags: list[AnomalyFlag] = []
    if cur_mean is None:
        return flags
    if cur_mean >= 80:
        flags.append(AnomalyFlag(severity="crit", rule="redis_cpu:high",
                                 message=f"Redis EngineCPU {cur_mean:.1f}% ≥ 80%"))
    elif cur_mean >= 50:
        flags.append(AnomalyFlag(severity="warn", rule="redis_cpu:high",
                                 message=f"Redis EngineCPU {cur_mean:.1f}% ≥ 50%"))
    return flags


def _rule_redis_memory(cur_mean: float | None) -> list[AnomalyFlag]:
    flags: list[AnomalyFlag] = []
    if cur_mean is None:
        return flags
    if cur_mean >= 90:
        flags.append(AnomalyFlag(severity="crit", rule="redis_memory:high",
                                 message=f"Redis Memory {cur_mean:.1f}% ≥ 90%"))
    elif cur_mean >= 70:
        flags.append(AnomalyFlag(severity="warn", rule="redis_memory:high",
                                 message=f"Redis Memory {cur_mean:.1f}% ≥ 70%"))
    return flags


def _rule_redis_cache_miss(cur_max: float | None, cur_p95: float | None) -> list[AnomalyFlag]:
    """Cache Miss — 트래픽 비례. 평소 대비 10배 spike."""
    flags: list[AnomalyFlag] = []
    if cur_max is None or cur_p95 is None or cur_p95 <= 0:
        return flags
    if cur_max >= cur_p95 * 10 and cur_max >= 100:
        flags.append(AnomalyFlag(severity="warn", rule="redis_cache_miss:spike",
                                 message=f"Cache Miss spike {cur_max:.0f} (p95 {cur_p95:.0f}의 {cur_max/cur_p95:.1f}배)"))
    return flags


def _rule_redis_ttl_keys(cur_max: float | None, cur_min: float | None, cur_mean: float | None) -> list[AnomalyFlag]:
    """TTL Keys 수 — 평소 거의 일정. 20% 변동이면 info, 50% 이상 변동이면 warn."""
    flags: list[AnomalyFlag] = []
    if cur_max is None or cur_min is None or cur_mean is None or cur_mean <= 0:
        return flags
    swing = (cur_max - cur_min) / cur_mean
    if swing >= 0.5:
        flags.append(AnomalyFlag(severity="warn", rule="redis_ttl:swing",
                                 message=f"TTL Keys 변동폭 {swing*100:.0f}% (대량 추가/삭제 의심)"))
    return flags


def _rule_rds_free_inverse(panel_title: str, cur_min: float | None, cur_mean: float | None) -> list[AnomalyFlag]:
    """FreeStorageSpace, Freeable Memory (inverse — 작을수록 위험)."""
    flags: list[AnomalyFlag] = []
    if cur_min is None:
        return flags
    t = (panel_title or "").lower()
    # Storage 패턴: GB 단위 — bytes 로 들어오니 환산
    is_storage = "storage" in t or "스토리지" in t
    is_memory = ("freeable memory" in t) or ("사용 가능한 메모리" in t)
    if is_storage:
        # 10GB / 50GB cutoff
        if cur_min < 10 * 1024**3:
            flags.append(AnomalyFlag(severity="crit", rule="rds_free:storage_low",
                                     message=f"Free Storage min {cur_min/1024**3:.1f}GB < 10GB"))
        elif cur_min < 50 * 1024**3:
            flags.append(AnomalyFlag(severity="warn", rule="rds_free:storage_low",
                                     message=f"Free Storage min {cur_min/1024**3:.1f}GB < 50GB"))
    elif is_memory:
        # 200MB / 500MB cutoff (ppurio-rds 등 작은 instance 기준)
        if cur_min < 200 * 1024**2:
            flags.append(AnomalyFlag(severity="crit", rule="rds_free:memory_low",
                                     message=f"Freeable Memory min {cur_min/1024**2:.0f}MB < 200MB"))
        elif cur_min < 500 * 1024**2:
            flags.append(AnomalyFlag(severity="warn", rule="rds_free:memory_low",
                                     message=f"Freeable Memory min {cur_min/1024**2:.0f}MB < 500MB"))
    return flags


def _rule_api_gateway_error_rate(cur_max: float | None, cur_mean: float | None, total_requests_mean: float | None) -> list[AnomalyFlag]:
    """API Gateway Error Count — rate 기반.

    total_requests_mean 이 없으면 fallback 으로 절대 임계 매우 큰 값 (>500) 만 잡음.
    """
    flags: list[AnomalyFlag] = []
    if cur_max is None:
        return flags
    if total_requests_mean and total_requests_mean > 0 and cur_mean is not None:
        rate_pct = (cur_mean / total_requests_mean) * 100
        if rate_pct >= 5:
            flags.append(AnomalyFlag(severity="crit", rule="apigw:error_rate",
                                     message=f"Error Rate {rate_pct:.2f}% ≥ 5% (총 요청 {total_requests_mean:.0f}/min 중)"))
        elif rate_pct >= 1:
            flags.append(AnomalyFlag(severity="warn", rule="apigw:error_rate",
                                     message=f"Error Rate {rate_pct:.2f}% ≥ 1%"))
    else:
        # rate 계산 불가 — abs fallback (트래픽 패널 기준이 안 잡힐 때)
        if cur_max >= 500:
            flags.append(AnomalyFlag(severity="warn", rule="apigw:error_abs_fallback",
                                     message=f"Error Count max {cur_max:.0f} ≥ 500 (rate 계산 불가)"))
    return flags


# ─────────────── 메인 dispatch ───────────────

def apply_threshold_rules(
    panel_title: str,
    cur_mean: float | None,
    cur_max: float | None,
    prev_mean: float | None,
    mean_pct: float | None,
    max_pct: float | None,
    thresholds_cfg: dict,
    *,
    cur_min: float | None = None,
    cur_p50: float | None = None,
    cur_p95: float | None = None,
    series_label: str = "",
    sibling_traffic_mean: float | None = None,  # API Gateway error rate 용 (요청 수 panel mean)
) -> list[AnomalyFlag]:
    flags: list[AnomalyFlag] = []
    # 카테고리별 dispatch (docs/PANEL_PROFILES.md 단일 source).
    # 일반 룰 매트릭스(thresholds.yaml)는 fallback 으로만 사용.
    category = classify_panel(panel_title)

    # 카테고리별 룰 dispatch — docs/PANEL_PROFILES.md 매트릭스 그대로.
    # 매처 안 잡힌 패널만 마지막 fallback (일반 threshold.yaml) 사용.
    if category == "log_count_strict":
        return _rule_log_count_strict(panel_title, cur_max)
    if category == "log_count_high_volume":
        return _rule_log_count_high_volume(cur_max, cur_mean, cur_p95)
    if category == "http_4xx_traffic_proportional":
        return _rule_http_4xx_traffic_proportional(cur_max, cur_p95)
    if category == "latency_absolute":
        return _rule_latency_absolute(cur_max, cur_mean, series_label=series_label)
    if category == "cpu_with_deploy_correlation":
        # API/Worker CPU. RDS CPU 는 별도 rds_cpu 매처가 잡았어야 하나 \bCPU\b 가 먼저 매치 가능 →
        # 보수적으로 cpu_with_deploy 와 rds_cpu 룰을 모두 적용 (둘 다 absolute 80%/60% 기준 일치).
        return _rule_cpu_with_deploy(cur_max, cur_mean, cur_p95)
    if category == "memory_pct":
        return _rule_memory_pct(cur_mean)
    if category == "task_count":
        return _rule_task_count(cur_min, cur_max, cur_mean)
    if category == "rds_replica_lag":
        return _rule_rds_replica_lag(cur_max, cur_mean)
    if category == "rds_connection":
        return _rule_rds_connection(cur_max, cur_mean)
    if category == "rds_free_inverse":
        return _rule_rds_free_inverse(panel_title, cur_min, cur_mean)
    if category == "kafka_lag":
        return _rule_kafka_lag(cur_max, cur_mean)
    if category == "sli_high":
        return _rule_sli_high(cur_min, cur_mean)
    if category in ("lighthouse_lcp", "lighthouse_cls", "lighthouse_tbt"):
        return _rule_lighthouse(category, cur_max)
    if category == "slow_api_count":
        return _rule_slow_api_baseline(cur_max, cur_p95)
    if category == "redis_cpu":
        return _rule_redis_cpu(cur_mean, cur_max)
    if category == "redis_memory":
        return _rule_redis_memory(cur_mean)
    if category == "redis_cache_hit":
        return _rule_redis_cache_hit_drop(cur_min, cur_p50)
    if category == "redis_cache_miss":
        return _rule_redis_cache_miss(cur_max, cur_p95)
    if category == "redis_ttl_keys":
        return _rule_redis_ttl_keys(cur_max, cur_min, cur_mean)
    if category == "lambda_duration":
        return _rule_lambda_duration(cur_max, cur_mean)
    if category == "lambda_concurrency":
        return _rule_lambda_concurrency(cur_max, cur_mean)
    if category == "api_gateway_error_rate":
        return _rule_api_gateway_error_rate(cur_max, cur_mean, sibling_traffic_mean)
    if category in ("api_gateway_traffic", "kafka_throughput", "deploy_age",
                     "lambda_invocation", "process_age", "excluded_table"):
        return []  # always info — 트래픽/메타/표 지표
    if category == "lambda_throttle":
        if cur_max is not None and cur_max > 0:
            return [AnomalyFlag(severity="warn", rule="lambda:throttle",
                                message=f"Throttles cur_max={cur_max:.0f} > 0")]
        return []

    # fallback — 카테고리 미정 패널 (uncategorized) 은 기존 thresholds.yaml 룰 적용
    rules = thresholds_cfg.get("rules", []) or []
    default = thresholds_cfg.get("default", {}) or {}

    matched_rule = None
    for r in rules:
        if _title_match(r.get("match", {}), panel_title):
            matched_rule = r
            break
    eff = matched_rule or default

    # 절대값 임계치 (현재 윈도우 평균)
    if cur_mean is not None:
        warn = eff.get("absolute_warn")
        crit = eff.get("absolute_crit")
        if crit is not None and cur_mean >= float(crit):
            flags.append(
                AnomalyFlag(
                    severity="crit",
                    rule="threshold:absolute",
                    message=f"평균 {cur_mean:.2f} ≥ crit {crit}",
                )
            )
        elif warn is not None and cur_mean >= float(warn):
            flags.append(
                AnomalyFlag(
                    severity="warn",
                    rule="threshold:absolute",
                    message=f"평균 {cur_mean:.2f} ≥ warn {warn}",
                )
            )

        # 낮을수록 위험한 메트릭 (Freeable Memory, FreeStorage 등)
        warn_below = eff.get("absolute_warn_below")
        crit_below = eff.get("absolute_crit_below")
        if crit_below is not None and cur_mean <= float(crit_below):
            flags.append(
                AnomalyFlag(
                    severity="crit",
                    rule="threshold:absolute_below",
                    message=f"평균 {cur_mean:.2f} ≤ crit {crit_below}",
                )
            )
        elif warn_below is not None and cur_mean <= float(warn_below):
            flags.append(
                AnomalyFlag(
                    severity="warn",
                    rule="threshold:absolute_below",
                    message=f"평균 {cur_mean:.2f} ≤ warn {warn_below}",
                )
            )

    # 절대 변화량
    abs_jump_thr = eff.get("absolute_min_jump")
    if abs_jump_thr is not None and cur_mean is not None and prev_mean is not None:
        diff = cur_mean - prev_mean
        if abs(diff) >= float(abs_jump_thr):
            flags.append(
                AnomalyFlag(
                    severity="warn",
                    rule="threshold:abs_jump",
                    message=f"평균 절대 변화 {diff:+.2f} ≥ {abs_jump_thr}",
                )
            )

    # 변화율(%)
    mean_pct_thr = eff.get("mean_pct")
    if mean_pct_thr is not None and mean_pct is not None and not math.isinf(mean_pct):
        if abs(mean_pct) >= float(mean_pct_thr):
            flags.append(
                AnomalyFlag(
                    severity="warn",
                    rule="threshold:mean_pct",
                    message=f"mean Δ {mean_pct:+.1f}% ≥ {mean_pct_thr}%",
                )
            )

    max_pct_thr = eff.get("max_pct")
    if max_pct_thr is not None and max_pct is not None and not math.isinf(max_pct):
        if abs(max_pct) >= float(max_pct_thr):
            flags.append(
                AnomalyFlag(
                    severity="warn",
                    rule="threshold:max_pct",
                    message=f"max Δ {max_pct:+.1f}% ≥ {max_pct_thr}%",
                )
            )

    # 0 → 증가 (mean_pct == inf)
    if isinstance(mean_pct, float) and math.isinf(mean_pct):
        flags.append(
            AnomalyFlag(
                severity="warn",
                rule="threshold:zero_to_nonzero",
                message="이전 윈도우 평균 0 → 현재 윈도우 발생",
            )
        )

    # 후처리 ① — ERROR/5xx 패널의 strict 룰: cur_max > 50 → critical, cur_max > 0 → warn.
    # 회복 다운그레이드보다 먼저 적용해 강등 대상에서 제외되도록 함.
    flags = _apply_strict_error_rule(flags, panel_title, cur_mean, cur_max)

    # 후처리 ② — lower-is-better 패널 회복 강등.
    # strict ERROR 패널이라도 cur_max == 0 (현재 윈도우 발생 0건) 이면 회복 인정 — info 로 강등.
    # cur 에 발생 1건 이상이면 strict 룰이 warn/crit 을 이미 추가했으므로 강등 안 함.
    _is_strict = _is_strict_error_panel(panel_title)
    _no_current_event = (cur_max is not None and cur_max == 0)
    if (not _is_strict) or _no_current_event:
        flags = _downgrade_recovery(flags, panel_title, cur_mean, prev_mean, cur_max, None)
    return flags


# -------------------- 2. z-score 시점 이상 --------------------


def detect_zscore_anomalies(
    series: pd.Series,  # ts -> value
    threshold: float = 3.0,
) -> pd.DataFrame:
    """현재 윈도우 내에서 z-score 가 threshold 를 넘는 시점들을 반환."""
    if series.empty or series.size < 3:
        return pd.DataFrame(columns=["ts", "value", "zscore"])
    vals = series.values.astype(float)
    mu = float(np.nanmean(vals))
    sigma = float(np.nanstd(vals, ddof=0))
    if sigma == 0 or math.isnan(sigma):
        return pd.DataFrame(columns=["ts", "value", "zscore"])
    z = (vals - mu) / sigma
    mask = np.abs(z) >= threshold
    if not mask.any():
        return pd.DataFrame(columns=["ts", "value", "zscore"])
    out = pd.DataFrame(
        {"ts": series.index[mask], "value": vals[mask], "zscore": z[mask]}
    )
    return out.sort_values("zscore", key=lambda c: c.abs(), ascending=False).reset_index(drop=True)


# -------------------- 3. STL 분해 잔차 이상 --------------------


def detect_stl_anomalies(
    series: pd.Series,
    period: int = 288,
    residual_z_threshold: float = 3.0,
) -> pd.DataFrame:
    """STL 분해 후 잔차의 z-score 기반 이상 시점.

    데이터 길이가 2*period 이상이어야 동작. 부족하면 빈 DataFrame.
    """
    if series.empty or len(series) < 2 * period:
        return pd.DataFrame(columns=["ts", "value", "residual", "zscore"])

    try:
        from statsmodels.tsa.seasonal import STL  # 지연 임포트
    except ImportError:
        return pd.DataFrame(columns=["ts", "value", "residual", "zscore"])

    # NaN 보간 후 STL
    s = series.interpolate(limit_direction="both").dropna()
    if len(s) < 2 * period:
        return pd.DataFrame(columns=["ts", "value", "residual", "zscore"])

    try:
        stl = STL(s, period=period, robust=True)
        result = stl.fit()
    except Exception:
        return pd.DataFrame(columns=["ts", "value", "residual", "zscore"])

    resid = result.resid.values
    sigma = float(np.nanstd(resid, ddof=0))
    if sigma == 0 or math.isnan(sigma):
        return pd.DataFrame(columns=["ts", "value", "residual", "zscore"])
    z = resid / sigma
    mask = np.abs(z) >= residual_z_threshold
    if not mask.any():
        return pd.DataFrame(columns=["ts", "value", "residual", "zscore"])
    return (
        pd.DataFrame(
            {
                "ts": s.index[mask],
                "value": s.values[mask],
                "residual": resid[mask],
                "zscore": z[mask],
            }
        )
        .sort_values("zscore", key=lambda c: c.abs(), ascending=False)
        .reset_index(drop=True)
    )


# -------------------- 종합 --------------------


def severity_rank(flags: list[AnomalyFlag]) -> str:
    if any(f.severity == "crit" for f in flags):
        return "crit"
    if any(f.severity == "warn" for f in flags):
        return "warn"
    if flags:
        return "info"
    return "ok"


def priority_score(diff_dict: dict[str, Any]) -> float:
    """우선순위 정렬용 점수. 큰 변화일수록 큰 점수."""
    candidates = []
    for k in ("mean_pct", "max_pct", "p95_pct"):
        v = diff_dict.get(k)
        if isinstance(v, str):
            return float("inf")  # ±inf 문자열
        if isinstance(v, (int, float)) and not math.isinf(v):
            candidates.append(abs(v))
    return max(candidates) if candidates else 0.0
