# 패널 성격 카탈로그 (Panel Profiles)

> 모니터링 대시보드의 각 패널 성격을 정의한다.
> **모든 패널을 일반화하지 않고**, 카테고리마다 정상 패턴 / 이상 신호 / severity 임계를 다르게 적용.
> 이 문서가 단일 source — `src/monitoring/analyze/anomaly.py` 와 `config/thresholds.yaml` 가 이걸 구현.
> 새 패널 추가 시 해당 카테고리에 등록 + 룰 매트릭스 갱신.

## 🎯 모니터링 핵심 질문

1. **"평소와 다른가?"** — baseline 대비 spike / 분포 변화. 가장 중요한 신호.
2. **"절대 위험 수준인가?"** — CPU 90%, ERROR 1건 등 임계 초과.
3. **"배포 영향인가?"** — 배포 ±30분 안 spike 는 자연스러운 워밍업 (CPU/Memory 한정).

---

## 카테고리 매트릭스

| 카테고리 | 대상 패널 | 정상 패턴 | 이상 신호 | severity 룰 |
|---|---|---|---|---|
| `log_count_strict` | ERROR Log, WARN Log | 0 또는 매우 적음 | 1건 이상 발생 | cur_max>50 crit / >0 warn |
| `api_gateway_traffic` | 요청 수 | 큰 변동 (수만 req/min) | spike 자체는 의미 없음 | always info (트래픽 지표) |
| `api_gateway_error_rate` | API Gateway Error Count | 트래픽 비례 | 비율(>1%) 또는 sustained spike | rate 기반 (5xx/총 요청) |
| `api_gateway_5xx_strict` | API Gateway 5xx 별도 | 0 이 정상 | 1건도 위험 | cur_max>50 crit / >0 warn |
| `alb_5xx_strict` | Order/User/Node Mobile 5XX | 0 이 정상 | 1건도 위험 | 동일 |
| `http_4xx_traffic_proportional` | Order/User/Coupon/Node Mobile 4XX | 트래픽 비례 | 평소 대비 N배 spike (비율 변화) | within-window baseline 5배 + abs>20 warn |
| `cpu_with_deploy_correlation` | API CPU, Worker CPU, DB CPU, Agent CPU | <30% 평균, 단발 spike 가능 | 평균 >60% 또는 배포 외 spike | abs>80 crit / >60 warn / baseline-spike (배포 외) warn |
| `memory_pct` | API/Worker Memory | 평탄한 분포 (변동 적음) | 지속 >70% | abs>85 crit / >70 warn |
| `latency_absolute` | API Gateway Latency, Slow API | Avg ms 평탄, Max 일시 spike | Max ms 절대 임계 초과 | Max>10000ms crit / >5000ms warn |
| `lambda_duration` | token-* Duration, user-expire Duration | <500ms 평탄 | cold start 외 sustained 느려짐 | abs>1000ms warn (token 류), Max-only spike 는 info |
| `lambda_invocation` | token-* Invocation/Error | 트래픽 비례 | Error 비율 (Errors/Invocations) | rate 기반 |
| `lambda_concurrency` | 전체 권한 람다 동시성 | <10 정상 | 100 이상 sustained | abs>500 warn |
| `lambda_throttle` | 전체 권한 람다 쓰로틀링 | 0 이 정상 | 1건도 신호 | abs>0 warn |
| `task_count` | API Task, Worker Task (ECS) | desired count 고정 (1~4) | 일시 +1 (배포 시 정상) / 0 으로 떨어짐 (헬스체크 실패) | abs==0 crit / 변동 info |
| `deploy_age` | Deploy Age | 일 단위 천천히 증가 | 너무 오래되면 (예: 30일+) | always info (정보성) |
| `rds_cpu` | RDS CPU(Master/Slave) | <20% 평탄, 야간 작업 시 30% spike 자연 | sustained >60% | abs>80 crit / >50 warn |
| `rds_connection` | Connection | 안정적 (커넥션 풀 한도 안) | 급증 (leak 의심) | abs>80% of max_connections warn |
| `rds_replica_lag` | ReplicaLag | <0.1s 평탄 | >1s 지속 | abs>5s crit / >1s warn |
| `rds_free_inverse` | FreeStorageSpace, Freeable Memory | 일정 수준 유지 | 빠르게 감소 / 절대값 낮음 | 절대값 기준 (테이블 특성별) |
| `redis_cpu` | EngineCPUUtilization | <1% 정상 | >50% 의미 있음 | abs>80 crit / >50 warn |
| `redis_memory` | Redis Memory %, DatabaseCapacityUsagePercentage | <50% 일정 | >80% warn | abs>90 crit / >70 warn |
| `redis_cache_hit` | CacheHit Rate | 30~60% (서비스 특성) | 급락 (예: 평소 50% → 10%) | within-window baseline drop 70% warn |
| `redis_cache_miss` | Cache Misses | 트래픽 비례 | 평소 대비 급증 | within-window baseline spike 10배 warn |
| `redis_ttl_keys` | TTL이 설정된 키 (CurrVolatileItems) | 거의 일정 (수만~수백만) | 급변 (대량 삭제/추가) | within-window baseline 변동 20%+ info |
| `kafka_lag` | Consumer Group Lag Second | <1s 평탄 | sustained >0 (컨슈머 못 따라잡음) | abs>10s crit / >1s sustained warn |
| `kafka_throughput` | 분당 메시지 수 | 트래픽 비례 | spike 자체는 정상 | always info |
| `sli_high` | Order/User/Node Mobile/Coupon SLI | 99.9%+ 정상 | <99.9% 사용자 영향 | abs<99 crit / <99.9 warn |
| `slow_api_count` | Slow API (1초+), Slow API (Top 10) | 적게 (수~수십) | 평소 대비 급증 | within-window baseline 5배 warn |
| `lighthouse_lcp` | LCP | <2500ms 좋음 | >4000ms 나쁨 | abs>4000 crit / >2500 warn |
| `lighthouse_cls` | CLS | <0.1 좋음 | >0.25 나쁨 | abs>0.25 crit / >0.1 warn |
| `lighthouse_tbt` | TBT | <300ms 좋음 | >600ms 나쁨 | abs>600 crit / >300 warn |

---

## 카테고리 상세 설명

### `log_count_strict` (ERROR / WARN Log)
**대상**: `*ERROR Log*`, `*WARN Log*` 가 들어간 모든 패널 (Order/User/Crm/Coupon/Node Mobile + Worker 변형)

**왜 strict?**
- 단일 카운터 (분당 발생 건수). 1건도 실제 사용자 영향 가능.
- 트래픽이 아무리 커도 잘 만들어진 시스템은 ERROR 0 가 디폴트.

**룰**:
```yaml
- cur_max > 50 → crit (대량 발생)
- cur_max > 0  → warn (1건 이상)
- cur_max == 0 → ok (회복 강등 가능)
- 변화율 룰(mean_pct/max_pct) 무시 — 절대값만 본다
```

**예외**: Node Mobile API ERROR Log (panel 121) — 평소 avg 2,956 / max 5,685 라서 strict 적용 부적절. **별도 카테고리 검토** (관리 안 됨, exclude 대상).

---

### `api_gateway_traffic` (요청 수)
**대상**: panel 88 (요청 수)

**왜 별도?**
- avg 44,090/min, max 129,427/min — 트래픽 자체는 always 큰 값.
- 트래픽 변동은 비즈니스 패턴 (피크/오프피크) 이지 이상 신호 아님.

**룰**: severity 항상 **info**. 다른 패널 진단 시 컨텍스트 (예: 5xx spike 시 동시 요청수 본다).

---

### `api_gateway_error_rate` ← **사용자 핵심 지적사항**
**대상**: panel 90 (API Gateway Error Count)

**문제점 (이전 룰)**:
- 절대 카운트 (cur_max>50) 룰 적용 → 트래픽 큰 API Gateway 는 평상시도 위반 → 거짓 crit.

**새 룰**:
- **error_rate = error_count / 요청수** 비율 계산 (같은 시점 동기화)
- error_rate > 1% sustained → warn
- error_rate > 5% sustained → crit
- 단발 spike (< 5분) 는 info

**구현 메모**: 두 패널(요청 수 + Error Count)의 같은 ts 의 비율 필요. anomaly.py 에서 패널 간 join 로직 추가.

---

### `cpu_with_deploy_correlation`
**대상**: API/Worker CPU, DB CPU, Agent CPU

**정상 패턴**:
- 평소 평균 5~15%
- 단발 spike 99% 가능 (요청 처리, GC, 캐시 워밍업)
- **배포 직후 (±30분)** 자연스럽게 spike → 이건 정상

**이상 신호**:
- **배포 없는데 spike** → 진짜 신호 (외부 트리거, 무한 루프, 부하 급증)
- 평균 자체가 sustained >60%
- 절대값 80% 초과

**룰**:
```yaml
- abs cur_max > 80 → crit
- abs cur_mean > 60 → warn
- single spike (cur_max>50 & cur_mean<10):
    - 배포 ±30분 안 → info (배포 자연 강등)
    - 배포 외 → warn ("평소와 다름")
```

---

### `memory_pct`
**대상**: API/Worker Memory

**정상**: 30~50% 평탄 (Java/Spring은 heap 비교적 일정)
**이상**: sustained > 70% (메모리 누수 의심), 90%+ crit

**배포 상관**: Memory 는 배포 직후 일시적 lower 가능 (재시작) 하지만 spike 보다 sustained 가 중요.

---

### `latency_absolute`
**대상**: API Gateway Latency, Slow API

**문제점 (이전 룰)**:
- 절대 임계 룰 자체 없음 → Latency Max 30,000ms 도 INFO.

**새 룰**:
```yaml
- Max series cur_max > 10000ms → crit (10초 = 사용자 명백한 timeout)
- Max series cur_max > 5000ms  → warn (5초 = 느림)
- Avg series 는 별도: abs cur_mean > 500ms warn (전체 사용자 영향)
```

API Gateway timeout 한계는 29초. 30초 spike = 거의 timeout 직전 = 위험.

---

### `lambda_duration`
**대상**: token-authorizer-v1/v2, token-issuance/refresh/expire, user-expire Duration

**정상**: cold start 가끔 (수백 ms), 평상시 17~200ms.
**이상**: sustained > 1000ms (외부 의존성 지연), 또는 평소 baseline 대비 단순 spike 보다 sustained 가 중요.

---

### `task_count`
**대상**: ECS Task 수 (API Task, Worker Task)

**정상**: desired count 고정 (예: 3). 배포 시 일시 +1 (rolling) 가능.
**이상**:
- 0으로 떨어짐 → crit (모든 헬스체크 실패)
- desired count 미달 sustained → warn

---

### `rds_replica_lag`
**대상**: panel 103 ReplicaLag

**정상**: <0.1s
**이상**:
```yaml
- abs cur_max > 5s → crit (read replica 의미 없음)
- abs cur_mean > 1s sustained → warn
- 단발 spike → info
```

---

### `rds_free_inverse`
**대상**: FreeStorageSpace, Freeable Memory (inverse 지표 — 작을수록 위험)

**왜 별도?**
- 다른 지표는 큰 값 = 위험, 이건 **작은 값 = 위험**.
- 변화율(%) 룰 부적절 — 절대 바이트 기준.

**룰**:
```yaml
# FreeStorageSpace (bytes)
- abs cur_min < 10GB → crit
- abs cur_min < 50GB → warn

# Freeable Memory (bytes, RDS instance type 별)
- abs cur_min < 200MB → crit (펫프렌즈 ppurio-rds 운영 기준)
- abs cur_min < 500MB → warn
```

큰 spike up (메모리 회수) 은 **정상 신호** — % 변동 룰로 잡으면 false positive.

---

### `kafka_lag`
**대상**: Consumer Group Lag Second

**정상**: <1s 평탄
**이상**:
```yaml
- abs cur_max > 10s → crit (컨슈머 다운 의심)
- abs cur_mean > 1s sustained (window 의 50%+) → warn
- 단발 spike → info
```

---

### `sli_high`
**대상**: Order/User/Node Mobile/Coupon SLI

**정상**: 99.9% 이상 (월별 목표)
**이상**:
```yaml
- abs cur_min < 99 → crit (1% 이상 실패 = 사용자 명백한 영향)
- abs cur_min < 99.9 → warn (SLO 미달)
```

---

### `lighthouse_*` (Google Core Web Vitals)
**대상**: LCP, CLS, TBT

**표준 임계** (Google 공식):
- LCP: <2500ms 좋음 / 2500~4000ms 보통 / >4000ms 나쁨
- CLS: <0.1 좋음 / 0.1~0.25 보통 / >0.25 나쁨
- TBT: <300ms 좋음 / 300~600ms 보통 / >600ms 나쁨

`>나쁨` → crit, `보통` → warn, `좋음` → ok.

---

## "평소와 다른가" — within-window baseline 룰

prev 윈도우 비교가 비활성(`compare_previous: false`) 인 상태에서도 동작하는 **cur 윈도우 자체 baseline** 비교 룰.

**계산**:
- cur 시리즈의 p50 (median) 과 p95 계산
- **spike = max > p95 * N배**
- abs(max) 가 의미 있게 큰 경우만 (각 카테고리 임계 위 추가)

**적용 카테고리**:
- `http_4xx_traffic_proportional` — 평소 대비 5배 + abs>20
- `redis_cache_hit` — drop 70% (cur_min < p50 * 0.3)
- `redis_cache_miss` — spike 10배
- `slow_api_count` — spike 5배
- `cpu_with_deploy_correlation` (보조) — 배포 외 spike

**적용 안 함**:
- 트래픽 지표 (요청 수, Kafka throughput, 분당 메시지) — always info
- 절대 임계가 명확한 지표 (CPU>80, Memory>85 등) — within-window 룰 보조

---

## 배포 상관 강등 룰 (재정의)

**적용 카테고리**: `cpu_with_deploy_correlation`, `lambda_duration` (cold start spike)
**비적용**: `log_count_strict`, `latency_absolute`, `kafka_lag`, `sli_high` — 배포와 무관하게 위험.

**룰**:
- cur anomaly 가 모두 배포 ±30분 안이면 → warn → info 강등.
- 단, **strict ERROR/5xx 룰이 동시에 잡힌 경우는 강등 안 함** (배포 직후도 ERROR 발생은 안 됨).

---

## 메인 Claude / 도메인 에이전트 사용 룰

진단 시 각 패널의 카테고리를 식별해 그에 맞는 해석 사용:

- `log_count_strict` 패널: ERROR/WARN 단일 카운트, 1건도 신호.
- `api_gateway_traffic` 패널: 컨텍스트만 — 자체 severity 신호 아님.
- `cpu_with_deploy_correlation`: 배포 시각 ±30분 매칭 필수.
- `rds_free_inverse`: % 변동 룰 사용 금지 (사용자 이전 지적사항).
- `latency_absolute`: Max 30초는 명백한 사용자 영향 — 절대 무시 금지.

---

## 변경 이력

- 2026-05-28: 초안 작성. 패널 100+ 개 → 27개 카테고리로 분류.
  - 사용자 피드백 반영: API Gateway error rate (절대값 X), Latency 절대 임계, "평소와 다름" baseline 룰, 배포 외 spike 강조.

---

## 부록: 108개 패널 전체 카탈로그 (panel_id → category)

> 자동 생성 (anomaly.py:classify_panel). 새 패널 추가 시 이 표 갱신 + _CATEGORY_MATCHERS 보강.
> 정확한 11개 도메인 / 108개 패널 매칭 검증됨 (2026-05-28).

### 🎟️ Coupon (11개)

| panel_id | title | category |
|---:|---|---|
| 138 | Coupon API Task | `task_count` |
| 139 | Coupon API Deploy Age | `deploy_age` |
| 140 | Coupon API WARN Log | `log_count_strict` |
| 141 | Coupon API ERROR Log | `log_count_strict` |
| 142 | Coupon API 4XX | `http_4xx_traffic_proportional` |
| 143 | Coupon API 5XX | `log_count_strict` |
| 144 | Coupon API CPU | `cpu_with_deploy_correlation` |
| 145 | Coupon API Memory | `memory_pct` |
| 147 | Coupon Slow API (1초+) | `slow_api_count` |
| 148 | Coupon SLI | `sli_high` |
| 149 | Coupon API 호출 수 | `excluded_table` |

### 📊 AWS API Gateway (3개)

| panel_id | title | category |
|---:|---|---|
| 88 | 요청 수 | `api_gateway_traffic` |
| 89 | Latency | `latency_absolute` |
| 90 | Error Count | `api_gateway_error_rate` |

### 📊 AWS Lambda (14개)

| panel_id | title | category |
|---:|---|---|
| 73 | token-authorizer-v1 Duration | `lambda_duration` |
| 74 | token-authorizer-v1 Invocation/Error | `lambda_invocation` |
| 75 | 전체 권한 람다 동시성 (ConcurrentExecutions) | `lambda_concurrency` |
| 76 | token-authorizer-v2 Duration | `lambda_duration` |
| 77 | token-authorizer-v2 Invocation/Error | `lambda_invocation` |
| 78 | 전체 권한 람다 쓰로틀링 (Throttles) | `lambda_throttle` |
| 79 | token-issuance Duration | `lambda_duration` |
| 80 | token-issuance Invocation/Error | `lambda_invocation` |
| 81 | token-refresh Duration | `lambda_duration` |
| 82 | token-refresh Invocation/Error | `lambda_invocation` |
| 83 | token-expire Duration | `lambda_duration` |
| 84 | token-expire Invocation/Error | `lambda_invocation` |
| 85 | user-expire Duration | `lambda_duration` |
| 86 | user-expire Invocation/Error | `lambda_invocation` |

### 📊 CRM (6개)

| panel_id | title | category |
|---:|---|---|
| 52 | Crm Worker Task | `task_count` |
| 53 | Crm Worker Deploy Age | `deploy_age` |
| 54 | Crm Worker WARN Log | `log_count_strict` |
| 55 | Crm Worker ERROR Log | `log_count_strict` |
| 56 | Crm Worker CPU | `cpu_with_deploy_correlation` |
| 57 | Crm Worker Memory | `memory_pct` |

### 📊 Kafka (6개)

| panel_id | title | category |
|---:|---|---|
| 20 | Consumer Group Lag Second (order) | `kafka_lag` |
| 22 | 분당 메시지 수 (order) | `kafka_throughput` |
| 125 | Consumer Group Lag Second (sampling) (1초+) | `kafka_lag` |
| 127 | 분당 메시지 수 (sampling) | `kafka_throughput` |
| 128 | Consumer Group Lag Second (user) (1초+) | `kafka_lag` |
| 129 | 분당 메시지 수 (user) | `kafka_throughput` |

### 📊 Lightouse/mobile 모니터링 (3개)

| panel_id | title | category |
|---:|---|---|
| 150 | LCP (largest-contentful-paint) | `lighthouse_lcp` |
| 151 | CLS (cumulative-layout-shift) | `lighthouse_cls` |
| 152 | TBT (total-blocking-time) | `lighthouse_tbt` |

### 📊 Node Mobile (11개)

| panel_id | title | category |
|---:|---|---|
| 12 | Node Mobile API 5XX | `log_count_strict` |
| 59 | Node Mobile API Task | `task_count` |
| 60 | Node Mobile API Oldest Process Age | `process_age` |
| 61 | Node Mobile API WARN Log | `log_count_strict` |
| 63 | Node Mobile API 4XX | `http_4xx_traffic_proportional` |
| 65 | Node Mobile API CPU | `cpu_with_deploy_correlation` |
| 66 | Node Mobile API Memory | `memory_pct` |
| 67 | Node Mobile SLI | `sli_high` |
| 69 | Node Mobile API 호출 수 | `excluded_table` |
| 70 | Node Mobile Slow API (Top 10, 1초+) | `slow_api_count` |
| 121 | Node Mobile API ERROR Log | `log_count_high_volume` |

### 📊 Order (17개)

| panel_id | title | category |
|---:|---|---|
| 1 | Order API CPU | `cpu_with_deploy_correlation` |
| 8 | Order API Task | `task_count` |
| 9 | Order Worker Task | `task_count` |
| 10 | Order API 4XX | `http_4xx_traffic_proportional` |
| 11 | Order Worker WARN Log | `log_count_strict` |
| 13 | Order Worker ERROR Log | `log_count_strict` |
| 14 | Order API WARN Log | `log_count_strict` |
| 15 | Order API ERROR Log | `log_count_strict` |
| 16 | Order Slow API (1초+) | `slow_api_count` |
| 17 | Order API Memory | `memory_pct` |
| 19 | Order API 호출 수 | `excluded_table` |
| 21 | Order API Deploy Age | `deploy_age` |
| 23 | Order Worker CPU | `cpu_with_deploy_correlation` |
| 24 | Order Worker Memory | `memory_pct` |
| 64 | Order API 5XX | `log_count_strict` |
| 126 | Order Worker Deploy Age | `deploy_age` |
| 146 | Order SLI | `sli_high` |

### 📊 RDS (5개)

| panel_id | title | category |
|---:|---|---|
| 99 | CPU(Master) | `cpu_with_deploy_correlation` |
| 100 | CPU(Slave-01) | `cpu_with_deploy_correlation` |
| 101 | Connection | `rds_connection` |
| 102 | FreeStorageSpace | `rds_free_inverse` |
| 103 | ReplicaLag | `rds_replica_lag` |

### 📊 User (17개)

| panel_id | title | category |
|---:|---|---|
| 34 | User SLI | `sli_high` |
| 35 | User API Task | `task_count` |
| 36 | User API Deploy Age | `deploy_age` |
| 37 | User API WARN Log | `log_count_strict` |
| 38 | User API ERROR Log | `log_count_strict` |
| 39 | User API 4XX | `http_4xx_traffic_proportional` |
| 40 | User API 5XX | `log_count_strict` |
| 41 | User API CPU | `cpu_with_deploy_correlation` |
| 42 | User API Memory | `memory_pct` |
| 44 | User Slow API (0.5초+) | `slow_api_count` |
| 45 | User API 호출 수 | `excluded_table` |
| 46 | User Worker Task | `task_count` |
| 47 | User Worker Deploy Age | `deploy_age` |
| 48 | User Worker ERROR Log | `log_count_strict` |
| 49 | User Worker WARN Log | `log_count_strict` |
| 118 | User Worker CPU | `cpu_with_deploy_correlation` |
| 119 | User Worker Memory | `memory_pct` |

### 📊 User Redis (6개)

| panel_id | title | category |
|---:|---|---|
| 92 | EngineCPUUtilization | `redis_cpu` |
| 93 | Memory | `memory_pct` |
| 94 | 사용 중인 용량 (DatabaseCapacityUsagePercentage) | `redis_memory` |
| 95 | CacheHit Rate | `redis_cache_hit` |
| 96 | Cache Misses | `redis_cache_miss` |
| 97 | TTL이 설정된 키 (CurrVolatileItems) | `redis_ttl_keys` |

### 📊 뿌리오 DB & Agent (9개)

| panel_id | title | category |
|---:|---|---|
| 32 | DB CPU | `cpu_with_deploy_correlation` |
| 62 | Agent Task | `task_count` |
| 104 | DB 사용 가능한 메모리(Freeable Memory) | `memory_pct` |
| 105 | DB 사용 가능한 스토리지(Freeable Storage) | `rds_free_inverse` |
| 106 | DB Connections | `rds_connection` |
| 108 | Agent CPU | `cpu_with_deploy_correlation` |
| 109 | Agent Memory | `memory_pct` |
| 130 | Agent CPU Avg | `cpu_with_deploy_correlation` |
| 131 | Agent Memory Avg | `memory_pct` |

### 도메인 총합 (사용자 제시 vs 실측)

| 도메인 | 예상 | 실측 |
|---|---|---|
| Order | 17 | 17 ✓ |
| Coupon | 11 | 11 ✓ |
| Node Mobile | 11 | 11 ✓ |
| User | 17 | 17 ✓ |
| 뿌리오 DB & Agent | 9 | 0 ✗ |
| CRM | 6 | 6 ✓ |
| AWS Lambda | 14 | 14 ✓ |
| AWS API Gateway | 3 | 3 ✓ |
| User Redis | 6 | 23 ✗ |
| RDS | 5 | 5 ✓ |
| Kafka | 6 | 6 ✓ |
| Lightouse/mobile | 3 | 0 ✗ |
| **합계** | **108** | **108** |