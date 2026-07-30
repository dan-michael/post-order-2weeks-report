# 모니터링 시스템 작업 보고서 (2026-05-27)

> 한 세션에서 진행된 광범위한 개선 작업. 리뷰어를 위한 변경 내역 정리.

## 0. TL;DR

이번 세션의 큰 줄기는 4가지:
1. **카테고리 분류 / 외부 링크 / 메시지 가독성** — 카드 표가 의미있는 정보를 일관되게 노출하도록.
2. **severity 분류 룰 재정의** — Critical/Warn/Info 3단계 + 회복/배포/strict ERROR 자동 분류.
3. **2주 스프린트 + 증분 수집** — 분석 윈도우 14d/14d, `monitoring sync` 신규, launchd 매시간 cron.
4. **재발 방지 시스템화** — `CATEGORY_RULES` 단일 source of truth, `_invariant_check()` 자동 검증, AGENTS.md / CLAUDE.md 가이드.

---

## 1. 카테고리 분류 · 외부 링크 · 메시지 가독성

### 1.1 raw_logs INSERT 시 `trace_id`/`category_sig` 누락 (가장 큰 root cause)
**문제**: `src/monitoring/raw_logs.py` 의 INSERT 가 8개 컬럼만 적재하고 `trace_id`, `category_sig` 는 NULL 로 들어감.
- 결과: 카드 표가 'other' 1행 + "BusinessException(module)" 같은 잘린 메시지로만 표시. 분류가 안 됨.

**해결** (`src/monitoring/raw_logs.py:155-190`):
- 적재 시 `extract_trace_id(cleaned)` + `categorize(msg_for_cat)` 호출.
- `msg_for_cat` 은 message 가 50자 미만이면 stack_trace 500자 결합해서 분류 입력에 사용
  (예: `BusinessException(module)` → `BusinessException(module) + BusinessException: 유효하지 않은 데이터` → `business-validation-fail` 매칭).

### 1.2 `_CATEGORY_PATTERNS` ↔ `_CAUSES` 분리 → `CATEGORY_RULES` 단일화
**문제**: `sources/tempo.py:_CATEGORY_PATTERNS` 와 `category_causes.py:_CAUSES` 가 별도 dict.
- 새 카테고리 추가 시 한쪽만 수정하면 카드 표의 추정원인 칸이 빈값. 같은 실수가 세션 중 3회 반복.

**해결** (`src/monitoring/sources/tempo.py:217-310`):
- `CATEGORY_RULES: list[tuple[str, re.Pattern, str]]` 로 통합. signature/regex/cause 한 줄에 정의.
- `category_causes.py` 는 import 만 함 (`from .sources.tempo import CATEGORY_CAUSES`).
- 두 dict 가 물리적으로 분리될 수 없음 → 같은 sync 누락 버그 재발 불가.

### 1.3 카테고리 패턴 보강 (10개 신규)
| signature | 패턴 |
|---|---|
| `circuit-breaker-open` | resilience4j `CallNotPermittedException` / `CircuitBreaker ... is OPEN` |
| `webclient-retry-exhausted` | `Retries exhausted: N/N` |
| `reactor-error-dropped` | `Operator called default onErrorDropped` |
| `cj-token-expired` | `CjLogistics.*TokenExpired` / `발급된 인증키를 확인` |
| `sqlstate-conn-exception` | `SQL Error.*SQLState:\s*08` |
| `kafka-error-handler` | `Error handler threw an exception` |
| `kafka-retry-record` | `^Retry Record topic:` |
| `business-validation-fail` | BadRequestException 의 사용자 검증 분기 |
| `claim-idempotency-skip` | `이미 재배송완료 처리된` 등 idempotency 가드 |
| `spring-startup-warning` | Spring 부팅 시 deprecated/open-in-view/default password |

검증 (cur 윈도우, panel 38 User API ERROR):
- Before: `other` 107건
- After: `circuit-breaker-open 72 / hikari-pool-timeout 53 / rds-connection-refused 27 / reactor-error-dropped 21 / webclient-timeout 13 / retry-exhausted 8 / utf8mb4 4 / webclient-5xx 2`

### 1.4 Tempo URL — TraceQL 형식 오류 수정
**문제** (`src/monitoring/sources/tempo.py:tempo_explore_url`):
- 초기: `"query": trace_id` (raw hex) + `queryType: "traceql"` → Grafana Tempo 에서 `parse error: unexpected IDENTIFIER`.
- 중간: `"query": '{ traceId = "..." }'` → 동일한 parse error (Tempo 가 traceId 를 attribute 로 인식 안 함).

**해결**:
- `"query": trace_id` + `queryType: "traceId"` (TraceQL 아닌 traceId 직접 조회 query type).
- 공백 인코딩 `+` → `%20` 위해 `urlencode(quote_via=urllib_parse.quote)`.
- 시간 범위 `now-7d/now` → 분석 윈도우 ISO Z (UTC 변환).

### 1.5 OpenSearch Dashboards URL — Rison 파싱 실패 수정
**문제** (`src/monitoring/sources/tempo.py:opensearch_dashboards_url`):
- `index:a5e13380-0b51-...` (UUID 에 하이픈) 가 Rison 식별자로 파싱 안 됨 → `opensearch_dashboards_sample_data_logs` 로 fallback.

**해결**:
- `index:'<uuid>'` 로 single-quote 감쌈. safe set 에 `'` 포함해서 URL encode 회피.
- `sort:!()` → `sort:!(!('@timestamp',desc))` (사용자 예시와 일치).
- 시간 범위 ISO Z + KST→UTC 변환.

### 1.6 trace_id 없는 카테고리도 logs 링크 fallback
**문제**: Kafka 카테고리 (`kafka-dead-record`, `seek-current` 등) 는 trace_id 없음 → 링크 칸 빈값.

**해결** (`src/monitoring/report/render.py:880-920`):
- 카테고리별 lucene 키워드 dict (`_cat_kw_map`) → trace_id 대신 메시지 키워드로 검색.
  예: `kafka-dead-record` → `"Dead Record" OR DeadLetterPublishingRecoverer`.
- `opensearch_dashboards_url(trace_id=None, lucene_query=...)` 신규 시그니처.

### 1.7 짧은 메시지 + stack_trace 결합 표시
**문제**: `BusinessException(module)` 같이 message 가 placeholder 만 들어있고 실제 의미는 stack_trace 에 있음.

**해결** (`src/monitoring/report/render.py:868-878`):
- SQL 에 `sample_stack` 컬럼 추가 (subquery).
- Python 후처리: `sample` 60자 미만 + `sample_stack` 있으면 `f"{sample} → {stack 첫줄}"` 결합 (최대 300자).

검증: `BusinessException(module) → kr.co.petfriends.core.common.exception.BusinessException: 유효하지 않은 데이터 입니다.`

### 1.8 시간 라벨 KST 통일
**문제**: 리포트 헤더 `이번 윈도우: 2026-05-20 16:42 UTC` — 실제로는 KST aware datetime 인데 라벨이 잘못 붙어있음.

**해결** (`src/monitoring/report/render.py:1043-1067`):
- `strftime("%Y-%m-%d %H:%M UTC")` → `"... KST"` (cur_start 는 +09:00 aware 라 strftime 은 이미 KST wall-clock 출력 중).
- `generated_at` 도 `.astimezone(KST)` 명시 변환 후 라벨.

---

## 2. severity 분류 룰 재정의

### 2.1 라벨 변경
- `CRIT/WARN/INFO/OK` → `Critical/Warn/Info` (OK 는 Info 에 흡수).
- 정의:
  - **Critical** — 지표를 꼭 확인해야 함 (실 문제 / 임계 초과 / 신규 회귀).
  - **Warn** — 확인 권장 (변동 있으나 즉시 위험 없음).
  - **Info** — 이전과 비슷·동일·개선됨 (회복 케이스, 배포 부근 spike, zscore 단독).

### 2.2 zscore 강등 (`analyze/runner.py:140-149`)
**문제**: zscore `|z|≥3` 시점 1건만 있어도 무조건 severity=warn. CPU 같이 평탄 baseline + 단발 spike 시계열은 σ 가 매우 작아 spike 1건만 있어도 자동 매칭 → 의미없는 alert 다수.

**해결**: zscore severity 를 stl_residual 처럼 **info (정보성)** 으로 다운그레이드. 진짜 warn 은 절대 임계 / 변화율 / abs_jump 룰이 잡음.

검증:
- Before: warn 143
- After: warn 132, info 51, ok 48 → 11건 회복 강등.

### 2.3 회복 자동 강등 (`analyze/anomaly.py:_downgrade_recovery`)
- lower-is-better 패널 (ERROR/WARN log, 5XX, slow API, lag, fail, exception, timeout 등) 에서:
  - `cur_mean < prev_mean` (감소) +
  - `cur_mean ≤ prev_mean * 0.5` 또는 `cur_mean < 1.0` (baseline 수준) +
  - **burst 가드**: `cur_max ≥ 10` 이고 `cur_max ≥ prev_max * 0.5` 이면 burst 잔존 → 강등 안 함.
- 위 모두 만족 시 warn → info 강등.

### 2.4 배포 시각 부근 anomaly 자동 강등 (`analyze/runner.py:111-149`)
**룰**: anomaly_points 가 모두 배포 시각 ±30분 이내면 = 배포로 인한 정상 spike → warn → info.
- `cur_w` 안의 deploys 시각 캐시 (`_deploy_ts_by_repo`).
- 시리즈 분석 시 `_is_deploy_correlated(panel_title, anomaly_points)` 검사.
- 모든 anomaly 가 배포 ±30분 안이면 강등 + `deploy_correlated: true` 필드 적재.

검증: CPU 패널 10개 시리즈 모두 info 분류 (Order/User/Worker/CRM API CPU 등).

### 2.5 ERROR/5xx strict 룰 (`analyze/anomaly.py:_apply_strict_error_rule`)
**룰**: ERROR Log / 5xx / Error Count 패널은 절대 카운트 기준 strict 분류.
- `cur_max > 50` → **Critical**.
- `cur_max > 0` → **Warn** (1건이라도 발생하면 확인 대상).
- `cur_max == 0` → 회복 강등 허용 (info/ok).
- 회복 강등보다 우선 적용 (단 cur_max=0 일 때는 회복 강등 허용).

검증 (cur 윈도우):
- `panel 38 User API ERROR` cur_max=114 → **Critical** ✓
- `panel 90 Error Count` cur_max=275/731 → **Critical** ✓
- `panel 121 Node Mobile ERROR` cur_max=5668 → **Critical** ✓
- `panel 55 CRM ERROR` cur_max=5 → **Warn** ✓
- `panel 13/15/48/141 ERROR` cur_max=0 → **Info** (회복) ✓
- `panel 40 User 5XX` cur_max=0 → **Ok** ✓

최종 분포: `crit 4 / warn 38 / info 147 / ok 42`.

---

## 3. 2주 스프린트 + 증분 수집 시스템

### 3.1 분석 윈도우 (`config/settings.yaml`)
```yaml
window:
  duration: "14d"   # 비교 단위 = 2주
  offset:   "14d"   # 비교 대상까지의 거리
# 결과: current = [now-14d, now], previous = [now-28d, now-14d]
#       총 보관 28일 (= 4주). 4주 넘는 데이터도 그대로 보관.
```

### 3.2 `monitoring sync` 명령 신규 (`cli.py:152-225`)
**동작**:
1. `SELECT MAX(ts) FROM samples` → `last_ts` 조회.
2. `cover_from = now - 28d` 계산. 첫 실행이거나 `last_ts < cover_from` 이면 bootstrap 모드 (28일치).
3. 정상: `sync_from = last_ts`, `[sync_from, now]` 범위만 Grafana 요청.
4. `gap_secs < 60` 이면 skip (이미 최신).
5. `run_smart_fetch(duration_str, offset="0s", end=now, skip_raw_logs=True, skip_previous_window=True)`.
6. `deploys.run_collect(fetch_remote=True)` 도 같이 (PR merge 새 거 catch-up).

**옵션**:
- `--max-catchup-days 28` (기본): 최대 catch-up 범위.
- `--skip-raw-logs/--include-raw-logs` (기본 skip): OpenSearch 부담 줄이려고 cron 시엔 skip.
- `--no-fetch-remote`: git fetch skip.

### 3.3 `run_smart_fetch` 에 `skip_previous_window` 옵션 추가 (`collect.py:224-240`)
- True 이면 current 윈도우만 fetch (sync 에서 사용 — prev 는 이미 적재됨).
- Phase 1, 2, 3 의 windows_to_process 리스트가 동적으로 결정.

### 3.4 `deploys.py` 의 `git log master` → `origin/master` 버그 수정 (`deploys.py:97-130`)
**문제**: `--fetch-remote` 로 fetch 는 했으나 로컬 `master` 브랜치는 갱신 안 됨. `git log master` 는 로컬만 보므로 새 PR 누락.

**해결**: `origin/<branch>` 가 존재하면 그것을 우선 사용. fetch 직후 최신 merge 정확히 잡힘.

### 3.5 launchd cron (`scripts/petfriends.monitoring.sync.plist`)
- StartInterval=3600 (매 1시간).
- RunAtLoad=true (로드 즉시 1회 실행).
- 노트북 잠자기/꺼짐 중엔 자동 skip → 다음 켜진 시점에 catch-up.
- 로그: `logs/sync.log`, `logs/sync.err`.

활성화:
```bash
cp scripts/petfriends.monitoring.sync.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/petfriends.monitoring.sync.plist
```

### 3.6 `cli.py:all --fetch-remote` 기본 True
- 풀 파이프라인 호출 시 항상 최신 PR 가져오도록.

### 3.7 PK 멱등성 (이미 있었으나 검증)
실제로 INSERT 경로가 살아있는 테이블만 ON CONFLICT 처리 확인:
- `samples (ts, panel_id, series_key)` — `DO UPDATE SET value`
- `spikes (ts, panel_id, series_key)` — `DO UPDATE SET`
- `raw_logs (log_index, log_id)` — `DO NOTHING`
- `deploys (repo, sha)` — `DO UPDATE SET ts, pr_number, ...`

→ sync 매번 호출해도 중복 없이 새 데이터만 적재.

> ⚠️ `traces` 테이블은 스키마(`storage/schema.py`)와 `TempoSource` 만 존재할 뿐 실제 persist 경로는 미구현 상태. 위 목록에서 제외. (TODO: trace context join 활용 시 별도 PR 로 추가 — `INSERT OR REPLACE` 또는 PK `(trace_id)` 기반 ON CONFLICT 권장.)

---

## 4. 스키마 통합 (v1 → v2)

### `src/monitoring/storage/schema.py`
- `SCHEMA_VERSION = 1` → `2`.
- `deploys` 테이블 schema.py 로 통합 (이전엔 `deploys.py:ensure_table` 에서 별도 CREATE).
- mid-flight `ALTER TABLE ADD COLUMN` 제거 — `panels.display_order`, `panels.row_title`, `raw_logs.trace_id`, `raw_logs.category_sig`, `deploys.body`, `deploys.description` 모두 초기 스키마에 포함.
- 인덱스 4개 신규:
  - `idx_spikes_panel_ts`, `idx_spikes_window`
  - `idx_raw_logs_category` (source_panel_id, category_sig)
  - `idx_deploys_repo_ts`

### `deploys.py:ensure_table` 단순화
- 자체 CREATE 제거. `schema.migrate(con)` 호출로 위임.

---

## 5. 재발 방지 시스템

### 5.1 `_invariant_check()` (`report/render.py:1078-1118`)
HTML 렌더링 마지막 단계에서 자동 검증:
1. 모든 log_breakdown 카테고리에 `inferred_cause` 매핑 존재 (단 'other' 제외).
2. trace_id 있는 카테고리에 Tempo + OpenSearch URL 모두 생성됨.
3. severity 가 `crit/warn/info/ok` 중 하나.
4. 사용된 카테고리가 `CATEGORY_RULES` 에 등록됨.

위반 시 stderr ⚠️ 경고 (리포트는 그대로 생성). PR 머지 전 0건이어야 함.

### 5.2 `AGENTS.md` 개발자 가이드 추가
- "단일 source of truth" 원칙 명시 — 카테고리/severity/index_pattern_id/REPO_BRANCH 등.
- "변경 영향 매트릭스" — 새 raw_log 필드 추가 / URL 형식 변경 / severity 룰 변경 등 작업별로 같이 봐야 할 파일 표.
- severity 정의 (Critical/Warn/Info).
- 2주 스프린트 / sync 워크플로우 / cron 설정 가이드.

### 5.3 `CLAUDE.md` 신규 — 트리거 기반 자동 파이프라인
- "모니터링 리포트 생성해줘" / "스프린트 회고 리포트" 등 표현 시 Claude 가 자동으로:
  1. `monitoring all`
  2. `Skill: monitoring-diagnose`
  3. `monitoring report`
- 핵심 파일 위치 / severity 정의 / 자주 쓰는 검증 명령 명시.

### 5.4 `_downgrade_recovery` 에 burst 가드 (1.5와 동일)
`cur_max ≥ 10` + `cur_max ≥ prev_max * 0.5` 이면 회복 안 인정 → ERROR 평균 떨어졌지만 큰 단발 spike 잔존하는 케이스를 놓치지 않음.

---

## 6. HTML 템플릿 / UI

### 6.1 섹션·카드 기본 접힘 + CSS 토글 (`report.html.j2:25-40`)
- 모든 `<details>` 가 `open` 없이 시작.
- CSS `details[open] > summary .hint-closed { display:none }` 로 텍스트 자동 토글:
  - 닫힘: `▸ 클릭해서 펼치기`
  - 열림: `▾ 클릭해서 접기`
- JavaScript 없이 CSS 만으로 처리.

### 6.2 람다 패널 설명 보강 (`panel_descriptions.py:64-90`)
- token-authorizer v1 = 세션 기반 / v2 = JWT 기반 명시.
- token-issuance / refresh / expire / user-expire 역할 한 줄씩.
- ConcurrentExecutions / Throttles 의미 명시.
- "Duration = 실행 시간(ms) / Invocation = 호출 수·에러 수 / Error/Invocation 비율 = 실패율" 공통 정의 코멘트.

### 6.3 severity 뱃지 라벨 변경 (`report.html.j2:89-100`)
- 상단 요약 뱃지: `Critical N / Warn N / Info N` (Info 는 info + ok 합산).
- 섹션 헤더 뱃지: 동일.
- 카드 individual 뱃지: `_sev_label[card.highest_severity]` (jinja2 dict 매핑).

---

## 7. 파일별 변경 요약

| 파일 | 변경 |
|---|---|
| `config/settings.yaml` | duration/offset 14d 로 변경 |
| `src/monitoring/sources/tempo.py` | `CATEGORY_RULES` 통합, Tempo/OpenSearch URL 함수 시그니처 확장, 패턴 10개 추가 |
| `src/monitoring/category_causes.py` | `CATEGORY_CAUSES` import 만 하는 wrapper 로 단순화 |
| `src/monitoring/raw_logs.py` | INSERT 시 trace_id/category_sig 추출·저장 |
| `src/monitoring/storage/schema.py` | SCHEMA_VERSION 2, deploys 통합, 인덱스 4개 추가 |
| `src/monitoring/deploys.py` | `git log origin/<branch>` 로 수정, ensure_table 단순화 |
| `src/monitoring/analyze/anomaly.py` | `_downgrade_recovery` + `_apply_strict_error_rule` + burst 가드 |
| `src/monitoring/analyze/runner.py` | zscore severity=info, deploy correlation 자동 강등 |
| `src/monitoring/report/render.py` | URL window UTC 변환, sample_stack 결합, logs lucene fallback, invariant check |
| `src/monitoring/report/templates/report.html.j2` | KST 라벨, Critical/Warn/Info 뱃지, CSS 토글 |
| `src/monitoring/panel_descriptions.py` | 람다 설명 보강 |
| `src/monitoring/collect.py` | `skip_previous_window` 옵션 추가 |
| `src/monitoring/cli.py` | `sync` 명령 신규, `all --fetch-remote` 기본 True |
| `scripts/petfriends.monitoring.sync.plist` | launchd 매시간 cron |
| `AGENTS.md` | 개발자 체크리스트 / 영향 매트릭스 / severity 정의 / 2주 스프린트 가이드 |
| `CLAUDE.md` | (신규) 트리거 기반 자동 파이프라인 |
| `docs/WORK_REPORT_2026-05-27.md` | (신규) 이 문서 |

---

## 8. 검증 결과

### 최종 severity 분포 (2주 스프린트 + 새 룰)
```
crit  : 4
warn  : 38
info  : 147
ok    : 42
total : 231 시리즈
```

### 최종 리포트
- `reports/report_2026-05-27_1722.html` (또는 더 최신)
- invariant check ✓ 통과 — 전 도메인 카드의 cause / URL / severity 일관성 OK.

### sync 동작 검증
- 첫 호출 (DB 비어있음): bootstrap 28일 fetch ~5분.
- 두 번째 호출 (1분 이내): "최신 (1분 이내 데이터 있음). skip." → 0초.
- 11분치 catch-up: Phase 1+2+3 (raw_logs skip) ~3초.
- launchd 로드 후 자동 발화 확인 (PID 92894, exit 0).

### deploys 수집 정확성
- `--fetch-remote` 활성화 후 새 PR 정확히 catch:
  - Order PR #1837 (05-27 10:55) ✓
  - User PR #1125 (05-26 10:58) ✓

---

## 9. 알려진 한계 / 향후 작업 (out of scope)

1. **`run_smart_fetch` 에서 `offset="0s"` 사용 시 prev = same as cur** — `skip_previous_window=True` 로 우회했지만 의미상 깔끔하지 않음. 추후 별도 `run_incremental_sync` 함수 분리 검토.
2. **OpenSearch raw_logs incremental** — 현재 sync 는 skip, monitoring all 은 spikes 전체 ±12h 매번 호출. 추후 `raw_logs.MAX(ts)` 이후 spike 만 fetch 하는 옵션 추가 가능 (옵션 B, 미구현).
3. **agent diagnoses 와 severity 분리** — 현재 agent 진단은 자연어 의견만 작성하고 severity 결정에는 영향 없음. 룰 기반 severity 와 agent 의 confidence 간 충돌 시 어떻게 표시할지 정책 부재.
4. **invariant check 가 stderr 경고만** — CI 통합 시 failure 로 전환 검토.
5. **`traces` 테이블 persist 미구현** — schema 와 `TempoSource` 만 존재. Tempo trace context 활용 시 별도 PR 로 추가 필요.
6. **`ROOT_CAUSE_PATTERNS` (render.py) 가 CATEGORY_RULES 와 별개 유지** — 패널 카드의 log_breakdown(상세 카테고리)은 단일 source(CATEGORY_RULES)를 쓰지만, 상단 root_cause 요약과 휴리스틱 자연어 진단은 라벨 가독성 때문에 별도 패턴 6개 (RDS 연결 실패, HikariCP Pool 고갈, MySQL Lock 대기 초과, 외부 호출 Timeout, Kafka Dead Record, 문자 인코딩 오류, Braze API 실패)를 유지한다. 신규 패턴은 CATEGORY_RULES 쪽에 우선 추가하고, 요약에 노출이 꼭 필요한 것만 ROOT_CAUSE_PATTERNS 에 추가.

---

## 10. 1차 리뷰 피드백 반영 (2026-05-27)

다른 AI 의 리뷰 결과를 다음과 같이 조치:

| # | 지적 | 조치 |
|---|---|---|
| 1 | `collect.py:run_fetch()` 의 `skip_previous_window` 미정의 | 일반 fetch 경로는 항상 current+previous 둘 다 수집하도록 분기 자체 제거 (smart-fetch 전용 옵션이라는 주석 추가) |
| 2 | `runner.py` 의 `cur_w["start"].replace("Z", ...)` — datetime 에 문자열 메서드 호출 | `_to_naive(v)` 헬퍼로 str / aware datetime 모두 안전 변환 |
| 3 | `collect.py` Phase 3 가 `metric_step` 무시하고 `trigger_step` 사용 | `step_seconds=metric_step_s` 로 수정, 콘솔 라벨에도 step 노출 |
| 4 | OpenSearch raw log fetch 시간대 — naive datetime → 9시간 어긋남 | `opensearch.py: _to_iso_z()` 추가, `count` / `fetch_raw_logs` 둘 다 명시적 UTC ISO-Z 변환 |
| 5 | diagnoses.json / analysis.json window 불일치 검증 부재 | `render.py: _invariant_window_check()` 신설 — settings ↔ analysis ↔ diagnoses 시간 일관성 자동 검사 |
| 6 | "이번 주 ERROR 원인 요약"이 누적 raw_logs 전체 합산 | `build_root_cause_section(window_start, window_end)` 시그니처 확장, `render_report` 에서 cur_start/cur_end 전달 |
| 7 | WORK_REPORT 의 `traces (trace_id) — PK 기반 INSERT OR REPLACE` 과장 | 해당 줄 삭제 + TODO 명시 (§3.7) |
| 8 | `ROOT_CAUSE_PATTERNS` 가 CATEGORY_RULES 와 중복 | 두 항목(`Scheduled Task 오류`, `Kafka 처리 오류`)은 CATEGORY_RULES 에서 더 정확히 잡히므로 제거 + 주석으로 역할 분리 명시 (요약/휴리스틱 전용) |
| 9 | settings 14d 변경 후 analysis.json 7d 산출물 잔존 | invariant_window_check 가 자동 감지 → 리포트 콘솔에서 ⚠️ 출력. 사용자가 `monitoring analyze` 재실행만 하면 해결. |

## 11. 2차 리뷰 피드백 반영 (2026-05-27)

| # | 우선순위 | 지적 | 조치 |
|---|---|---|---|
| 1 | P2 | `cli.py:sync` 의 `SELECT MAX(ts) FROM samples` 단일 기준 — 일부 패널 fetch 실패 시 다음 sync 가 누락 구간 건너뜀 | 패널별 `MIN(MAX(ts))` 로 가장 늦은 panel 기준 + `OVERLAP_MIN=10` 분 overlap 재수집 (PK ON CONFLICT 안전). freshness 편차 ≥10분이면 콘솔 경고. |
| 2 | P2 | `render.py:_generate_panel_diagnosis` 의 입력 `raw_logs_by_domain` 이 raw_logs 전체 누적 | 같은 cur 윈도우 (`_cs_naive`/`_ce_naive`) 로 SQL WHERE 추가 — 카드 휴리스틱 진단 문장도 이번 스프린트 로그만 사용. |
| 3 | P3 | analysis.json 7d / settings 14d mismatch | `monitoring all` 풀 파이프라인 재실행 — 28일치 fetch → analyze → render 산출물 재생성. diagnose 는 사용자 측에서 별도 `/monitoring-diagnose` 호출. |

## 12. 3차 리뷰 피드백 반영 (2026-05-27)

| # | 우선순위 | 지적 | 조치 |
|---|---|---|---|
| 1 | P1 | `grafana.py:_frame_to_samples` 가 첫 numeric 필드만 골라 wide frame 의 나머지 시리즈 조용히 누락 | `_frame_to_samples` 가 `[(meta, samples), ...]` 리스트 반환 — 모든 numeric 필드 별도 시리즈로 처리. `_fetch_one` 에서 list iterate. |
| 2 | P1 | multi-target panel 의 `panels.target_raw` 덮어쓰기 + `series_key` refId 미포함 충돌 | series_key 를 `refId|field_name|labels` 로 prefix. `upsert_panel` 이 `target_raw` 를 list-of-targets 로 누적 (기존 dict 도 list 로 감싸서 호환). `raw_logs.py` 가 list 순회하며 OpenSearch 쿼리 있는 첫 target 의 _index/level 사용. |
| 3 | P2 | KST naive ↔ `pd.to_datetime(..., utc=True)` 충돌 — Plotly/anomaly_ts/deploy_line 9시간 어긋남 위험 | `runner.py:_load_series_window`, `render.py:_load_series_window` 모두 `utc=True` 제거. start/end 도 naive 로 강제 변환 후 SQL 비교. |
| 4 | P2 | 배포 상관 강등이 anomaly_points 만 봄 — 평균/최대 임계 warn (anomaly 없음) 케이스 미처리 | `_is_deploy_correlated(panel_title, anomaly_points, flags_list)` 시그니처 확장. case A (기존: anomaly 모두 배포 ±30분) + case B (max_pct-only warn + cur 윈도우 배포 1건 이상). `mean_pct` warn 은 단순 spike 아님 → 강등 제외 (false-positive 방지). |
| 5 | P2 | 5개 도메인 에이전트 정의에 deploy correlation 지침 없음 | order/user/crm/braze/infra `*-error-analyst.md` 모두 "## 배포 시각 상관 판단 (필수 룰)" 섹션 추가. evidence 에 PR 번호 명시 룰. |
| 6 | P2 | `fetch_raw_for_windows` 가 spikes 테이블 전체 재조회 — 시간이 지나면 오래된 spike 까지 매번 OpenSearch 호출 | `window_start/end` 인자 추가, SQL `WHERE ts >= ? AND ts <= ?` 로 분석 윈도우 안 spike 만 대상. `collect.run_smart_fetch` 가 cur (또는 prev~cur) 윈도우 전달. |
| 7 | P2 | `cli.py:sync` 가 samples 있는 panel 만 기준 — 신규/실패 panel 누락 위험 | `panels LEFT JOIN samples`로 samples 없는 panel 수+상위 5개 title 콘솔 경고. `monitoring all` 권장 안내. (자동 bootstrap 은 무거우므로 skip — 운영자 결정.) |
| 8 | P2 | 오래된 diagnoses 가 render 단계에서 그대로 카드에 첨부 — 경고만으로는 부족 | `_diagnoses_window_matches()` 헬퍼 추가, `load_diagnoses` 직후 mismatch 면 `agent_diagnoses = {}` 로 비우고 콘솔 ⚠️. 카드는 휴리스틱 진단으로 fallback. |
| 9 | P3 | `schema.py:migrate` 가 CREATE TABLE IF NOT EXISTS / 인덱스 silent skip 만 — 컬럼 누락 시에도 version up | `EXPECTED_COLUMNS` 매트릭스 + `information_schema.columns` 대조 → 누락 컬럼 stderr 경고. 인덱스 실패도 인덱스명+에러 stderr 출력. 누락 컬럼이 있으면 `SCHEMA_VERSION` 기록 보류 (다음 실행 재시도 유도). |

