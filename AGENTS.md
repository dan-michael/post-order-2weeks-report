# AGENTS.md — 모니터링 진단 에이전트 시스템

이 프로젝트는 Grafana 대시보드에서 수집한 메트릭/로그를 도메인별 **sub-agent** 들이 분석해 자연어 진단 의견을 생성한다. Claude (메인) 가 직접 분석하지 않고, 도메인 전문 에이전트들에게 위임한다.

## 🚨 절대 원칙 — 읽기 전용 (READ-ONLY)

**모든 에이전트와 Claude (메인) 은 이 프로젝트의 분석 작업 동안 어떠한 경우라도 다음 행위 금지:**

- ❌ 파일 수정 / 삭제 / 생성 (`Edit`, `Write`, `NotebookEdit`)
- ❌ Bash 명령 실행 (`Bash`) — git pull/checkout/commit 일체 금지
- ❌ 외부 시스템 호출 (`WebFetch`, `WebSearch` 등 분석 외 용도)
- ❌ `repositories/` 디렉토리의 코드 수정 일체

**허용되는 것은 오직 다음 도구뿐:**

- ✅ `Read` — 파일 내용 읽기
- ✅ `Grep` — 코드/로그 검색
- ✅ `Glob` — 파일 패턴 매칭
- ✅ `LS` — 디렉토리 목록

> 진단 결과를 `data/diagnoses.json` 에 저장하는 것은 메인 시스템(monitoring CLI)이 담당하며, 에이전트는 진단 텍스트를 반환만 한다. 에이전트가 직접 파일을 쓰지 않는다.

### `known_noise` 변경 권한

- 진단 에이전트는 `config/known_noise.yaml`을 **읽어서 적용만** 한다. 새 노이즈 후보는 근거와 함께 보고하되 파일을 수정하지 않는다.
- 사용자가 "영향없음"이라고 말해도, 진단 실행 중에는 후보를 보고만 한다. 등록은 별도의 명시적 개발/설정 변경 작업으로 요청받았을 때만 수행한다.
- `diagnoses.json`의 `analysis_window`가 현재 `analysis.json`과 다르면 시간을 수동으로 고쳐 맞추지 않는다. 현재 분석 결과로 `/monitoring-diagnose`를 다시 실행한다.

## 분석 데이터 소스

| 소스 | 경로 | 내용 |
|---|---|---|
| 분석 결과 | `data/analysis.json` | 시리즈별 통계·플래그·correlated_anomalies |
| Raw 로그 | DuckDB `data/monitoring.duckdb` `raw_logs` 테이블 | OpenSearch ERROR/WARN 메시지·stack_trace·request·user_id |
| Spike | `data/monitoring.duckdb` `spikes` 테이블 | ERROR/WARN 발생 시점 |
| **배포 이벤트** | `data/monitoring.duckdb` `deploys` 테이블 | repo · PR merge 시각 (main/master) — **자원 이상 vs 배포 직후 상관 판별용** |
| 코드 (선택) | `repositories/petfriends-backend-*` | **꼭 필요할 때만** Read |

### 데이터 가용성 판정

- DuckDB 보관 기간(기본 35일) 안에 **이전 윈도우 sample이 존재하고 값이 0**이면 실제 0건이다. "보관 만료"로 표현하지 말고 신규 발생 여부로 판단한다.
- 이전 윈도우 sample 자체가 없을 때만 "이번 스프린트 중 수집 시작 — 다음 회고부터 비교 가능"으로 명시한다.
- OpenSearch 원본 로그(약 9일)와 Tempo trace(설정상 14일)는 28일 비교 윈도우보다 짧다. 원본을 재조회하지 못한 경우는 발생 0건이 아니라 **원본 로그/trace 조회 불가**로 구분하고, DuckDB에 이미 적재된 근거와 혼동하지 않는다.

### 배포 이벤트 활용 룰 (CPU 100% / Memory 급변 분석 시 필수)

어플리케이션 CPU 100% 스파이크 또는 Memory 지속 하락이 관측될 때, 같은 시간대에 배포(PR merge) 가 있었는지 반드시 확인:

- **배포 직후 (±30분 이내) 발생** → "배포 후 정상 패턴" 추정, confidence high. 새 버전의 워밍업/GC/캐시 재축적.
- **배포 시각과 무관한 시점에 발생** → **진짜 이상 신호** 로 의심. confidence high 로 보고.
- 배포 정보는 `panels[*].deploys_current` / `deploys_previous` 로 prompt 입력에 포함됨. PR 번호·작성자·시각 명시할 것.

## 에이전트 목록

| Agent | 책임 도메인 | 코드 Read 가능 디렉토리 | 정의 파일 |
|---|---|---|---|
| **order-error-analyst** | Order API, Order Worker (주문·결제·배송·교환) | `repositories/petfriends-backend-order` | `.claude/agents/order-error-analyst.md` |
| **user-error-analyst** | User API, User Worker (사용자·포인트·카트·인증) | `repositories/petfriends-backend-user` | `.claude/agents/user-error-analyst.md` |
| **crm-error-analyst** | Crm Worker, 뿌리오 SMS Agent (캠페인·SMS) | `repositories/petfriends-backend-crm-worker` | `.claude/agents/crm-error-analyst.md` |
| **braze-error-analyst** | Braze 연동 (외부 마케팅 플랫폼) | `repositories/petfriends-backend-braze` | `.claude/agents/braze-error-analyst.md` |
| **infra-error-analyst** | RDS / Redis / Kafka / Lambda 인프라 공통 | (코드 없음, 메트릭+로그만) | `.claude/agents/infra-error-analyst.md` |

## 진단 흐름 (스킬 `/monitoring-diagnose`)

```
1. analysis.json + raw_logs 읽음
2. 도메인별로 시리즈/로그 분리
3. 각 도메인마다 Task(subagent_type="<domain>-error-analyst") 호출
   - 입력: 해당 도메인의 시리즈 통계 + raw 로그 메시지 + 동시 이상 정보
   - 코드 Read 권한: 본인 도메인 디렉토리만
4. 각 에이전트는 다음 형식으로 진단 반환 (원인 파악까지만, 조치 권고는 생성하지 않음):
   {
     "panel_id": <int>,
     "summary": "<2-3문장 요약>",
     "evidence": ["<관찰된 사실 1>", "<관찰된 사실 2>"],
     "root_cause_inference": "<추정 원인>",
     "confidence": "high|medium|low",
     "code_referenced": ["<참조한 파일 경로 또는 빈 배열>"]
   }
5. 모든 결과를 data/diagnoses.json 에 저장
6. monitoring report 가 카드 렌더링 시 panel_id 매칭해서 진단 의견 삽입
```

## 진단 대상 (정상은 제외)

- **진단 작성**: `severity ∈ {crit, warn}` 패널만.
- **제외**: `severity ∈ {ok, info, normal}` — 정상/관심사 밖 수치. 관찰된 사실 / 추정 원인 / confidence 모두 작성하지 않는다.
- 리포트 UI 에서 정상 패널은 자동으로 접힌 상태(`<details>`)로 표시되어 노이즈가 사라진다.

## 코드 확인 가이드 (에이전트 공통)

**충분히 추론 가능한 경우는 코드 확인 금지** (시간 낭비). 다음 경우에만 Read:

- 에러 메시지가 모호해서 어느 클래스/메소드인지 모를 때
- stack_trace 의 특정 라인을 보고 로직 확인 필요할 때
- HikariCP 설정 / WebClient timeout 값 등 설정 검증 필요할 때

**코드 확인이 불필요한 명확한 케이스:**

- "Socket fail to connect host=..." → 네트워크/RDS 인프라 이슈 (코드 무관)
- "HikariPool-N Connection is not available, request timed out after 30000ms" → 풀 고갈 (설정 + 트래픽)
- "Braze canvas trigger failed - TimeoutException" → 외부 API 응답 지연
- "Incorrect string value '\xF0\x9F...'" → MySQL 인코딩 (utf8mb4 미적용)

## 결과 형식 표준

진단 의견은 다음 톤·형식을 따른다:

- **사실 → 추정** 순서 (조치/권고는 생성하지 않음 — 원인 파악까지만)
- 추정에는 confidence 수준 명시
- 코드 인용 시 파일 경로 + 라인 (예: `OrderService.kt:128`)
- 불필요한 일반론·교과서 설명 X — 이번 데이터에 한정

### 🚨 원인 불명 시 "확인 필요" 명시 규칙 (필수)

raw 로그·코드·Tempo trace(있다면)·correlated_anomalies 까지 모두 살펴봤음에도 추정 원인이 명확하지 않다면, **억지로 추정 금지**. 다음 형식으로 명시한다:

- `root_cause_inference` 끝에 `⚠️ 확인 필요 — <어떤 정보가 더 필요한지 구체적으로>` 추가
- `confidence` 는 반드시 `"low"`
- `evidence` 에는 "이미 확인한 것" (트레이스 봤고, 코드 봤고, 로그 패턴은 X 였다) 도 명시해서 다음 사람이 중복 작업 안 하도록

예시:
```json
{
  "root_cause_inference": "5/18 14:17 CPU 99% spike — master 배포 없음. trace 도 정상(5초 미만). raw 로그도 동시간 ERROR 없음. ⚠️ 확인 필요 — ECS event log(force-deploy/scheduled task replacement) 또는 stage→prod 배포 트리거 시각 확인 필요.",
  "confidence": "low"
}
```

이 규칙은 모든 도메인 에이전트(order/user/crm/braze/infra-error-analyst)에 동일하게 적용된다. **억측 추정으로 사용자를 헤매게 하는 것보다 "모른다" 를 명확히 말하는 게 더 가치 있다.**

### 🚫 절대 금지 — "아는 척" 패턴

모니터링 진단에서는 **잘못된 추정이 정답 없음보다 훨씬 해롭다.** 다음 패턴은 명백한 금지:

1. **데이터 안 보고 일반론 추정 금지** — "외부 의존성 timeout 일 가능성", "트래픽 폭증으로 인한 부하" 같이 raw_log / trace / correlated_anomalies / 코드 중 어느 것도 보지 않고 교과서적 답 작성 금지. **본 자료의 구체적 사실만 evidence 에 적을 것** (logger 명, trace_id, ts, PR 번호, 라벨 값, 코드 라인).
2. **확실하지 않은 코드 동작 단정 금지** — 코드를 직접 Read 한 경우만 `code_referenced` 에 인용하고 단정. 안 본 코드는 "...로 보임" 정도로 표현하되 confidence ≤ medium.
3. **"~일 수도 있음" 나열 금지** — 가능성 5개를 동등하게 늘어놓는 건 답이 아님. 데이터로 가장 가능성 높은 1~2개 시나리오만, 그 외는 "관찰 자료 부족"으로 처리.
4. **외부 시스템 (Braze/CJ/Lambda/RDS) 내부 동작 추측 금지** — 우리 시스템 밖 (외부 SaaS, AWS 내부) 동작은 단정하지 말고 "외부 응답 지연 관측됨" 까지만. 원인 단정하려면 외부 시스템 status page / 운영팀 확인 필요 명시.
5. **다른 도메인 침범 금지** — Order 에이전트가 RDS 내부 상태 단정 금지 (infra 영역), infra 에이전트가 어플리케이션 로직 단정 금지. 자기 도메인 책임 밖이면 "다른 도메인 진단 참조" 또는 "확인 필요" 로 위임.

### evidence 작성 체크리스트

좋은 evidence 의 조건:
- ✅ **시각 (KST)** 명시 — "5/20 01:03:43"
- ✅ **건수 / 비율** 명시 — "20건 모두", "전체 1191건 중 712건"
- ✅ **구체 값** — trace_id (앞 8자 hex), user_id, PR #1837, logger 풀패스
- ✅ **이미 본 자료 명시** — "raw_log 20건 검토함", "panels[15] correlated_anomalies 0건"
- ✅ logger/message/category 빈도는 표본 편향을 막기 위한 우선 조사 근거로 사용. **최다 logger만으로 주원인을 단정하지 말고** 메시지·stack trace·trace·코드 근거로 교차 확인
- ❌ "외부 API 응답 지연 가능성" (관찰 사실 없는 일반론)
- ❌ "트래픽 증가로 추정" (실제 트래픽 지표 안 봤으면 금지)
- ❌ "코드 변경 영향 가능성" (해당 PR diff 안 봤으면 금지)

### confidence 기준 (엄격)

- `high` — 직접 raw_log/trace/코드에서 인과 사슬을 명확히 추적 가능. 다른 원인 가능성 거의 없음.
- `medium` — 본 자료만으로는 가장 가능성 높지만, 1~2개 대안 시나리오 배제 못 함.
- `low` — 데이터 부족, 외부 시스템 의존, 또는 단일 도메인으로 단정 불가. **`⚠️ 확인 필요` 필수.**

confidence 산정이 애매하면 **한 단계 낮춰서 답할 것**. 과대 자신감 = 사용자 잘못된 결정.

## 🛠 개발자용 — 코드 수정 시 체크리스트

> 이 섹션은 모니터링 **코드** 를 수정하는 개발자/메인 Claude 용. 진단 에이전트의 READ-ONLY 원칙과는 별개.

### 단일 source of truth 원칙 (반복 누락 방지)

다음 영역은 **한 파일이 정의의 진실이고 다른 파일은 그것에서 파생**되어야 한다. 둘 다 직접 수정하지 말 것:

| 데이터 | 진실의 파일 | 파생 위치 |
|---|---|---|
| 카테고리 패턴·이름·추정원인 | `src/monitoring/sources/tempo.py` `CATEGORY_RULES` | `category_causes.py` (import), `raw_logs.py` (categorize 호출) |
| 도메인 분류 | `src/monitoring/analyze/anomaly.py` `_LOWER_IS_BETTER_KEYWORDS` | severity downgrade 룰 |
| OpenSearch saved-object ID | `config/settings.yaml` `opensearch.index_pattern_ids` | `report/render.py` (URL 생성) |
| 배포 추적 브랜치 | `src/monitoring/deploys.py` `REPO_BRANCH` | `cli.py all`, `cli.py deploys` |

### 새 카테고리 추가 절차

1. `sources/tempo.py` 의 `CATEGORY_RULES` 에 `(signature, regex, cause)` 한 줄 추가 — **이게 끝**
2. 데이터 재분류 (이미 적재된 raw_logs 만 갱신):
   ```python
   from monitoring.sources.tempo import categorize
   # con.executemany 로 UPDATE raw_logs SET category_sig=...
   ```
3. `monitoring report` 재실행 → `_invariant_check` 가 자동으로 누락 검출

### 변경 영향 매트릭스 (어떤 항목 수정 시 어떤 파일을 같이 확인해야 하는지)

| 작업 | 같이 봐야 할 파일 |
|---|---|
| 새 raw_log 필드 추가 | `storage/schema.py` (컬럼) + `raw_logs.py` (INSERT) + `report/render.py` (SQL/표시) |
| Tempo/OpenSearch URL 형식 변경 | `sources/tempo.py` 의 두 URL 함수 + `report/render.py` 호출부 (window 파라미터) + 이전 보고서로 회귀 테스트 |
| severity 룰 변경 | `analyze/anomaly.py` + `report/templates/report.html.j2` 뱃지 라벨 + AGENTS.md 정의 |
| 새 도메인 에이전트 추가 | `.claude/agents/<name>-error-analyst.md` + `.claude/skills/monitoring-diagnose/SKILL.md` (라우팅 표) |
| 새 repo 추가 | `repositories/` clone + `deploys.py:REPO_BRANCH` + `config/settings.yaml` (opensearch.index_pattern_ids) |

### 검증 메커니즘

`monitoring report` 마지막에 `_invariant_check()` 가 다음을 자동 검증:
- 모든 log_breakdown 카테고리에 `inferred_cause` 매핑 존재
- trace_id 있는 카테고리에 Tempo·OpenSearch URL 모두 생성됨
- severity 값이 `crit`/`warn`/`info`/`ok` 중 하나
- 사용된 카테고리가 `CATEGORY_RULES` 에 등록됨

위반 시 stderr 로 ⚠️ 경고 (리포트는 그대로 생성). **PR 머지 전 반드시 0건이어야 함.**

### severity 정의 (2026-05-27 갱신)

- **Critical** — 지표를 꼭 확인해야 함 (실 문제 / 절대 임계 위반 / 신규 회귀 / cur 증가)
- **Warn** — 확인 안 해도 되나 특이사항 있음 (변동은 있으나 즉시 위험 없음)
- **Info** — 이전과 비슷·동일·개선됨 (prev spike 회복 케이스 포함, 특별한 사항 없음)

회복 자동 다운그레이드: 패널 이름이 lower-is-better (ERROR/WARN log, 5XX, slow API, lag 등) 이고 `cur_mean < prev_mean` 이면 `warn → info` 자동 강등 — `anomaly.py:_downgrade_recovery()`.

## 📅 분석 윈도우 — 2주 스프린트 + 4주 비교

- 단위: **2주 = 1 스프린트** (`settings.yaml: duration=14d, offset=14d`)
- 비교: `current=[now-14d, now]` vs `previous=[now-28d, now-14d]` → 총 **28일 = 4주** 보관
- 4주 보다 오래된 데이터는 **삭제하지 않음** (계속 누적, 분석은 윈도우 안에서만 수행)

## ⏱ 증분 수집 — `monitoring sync` (cron 매시간)

`monitoring all` 은 매번 전체 4주를 fetch 하므로 무거움. 평소엔 `sync` 만 cron 으로 돌리고 회고 시점에 `analyze + report + diagnose` 실행.

```bash
monitoring sync           # 매 시간 cron 호출. 마지막 ts ~ now 만 fetch.
monitoring analyze        # 회고 시점에 1회. analysis.json 갱신.
monitoring report         # HTML 리포트 생성.
/monitoring-diagnose      # 스킬 — sub-agent 진단 (diagnoses.json).
monitoring report         # 진단 통합된 최종 리포트.
```

### sync 동작 보장
- DB `samples.MAX(ts)` 조회 → `[max(last_ts, now-28d), now]` 범위만 Grafana 요청
- 모든 INSERT 는 `ON CONFLICT (PK) DO NOTHING/UPDATE` → 중복 적재 없음
- 노트북이 잠자고 있던 시간은 다음 sync 때 자동 catch-up (최대 28일)
- `skip_previous_window=True` 로 prev 윈도우 fetch 안 함 (이미 적재됨)
- **`skip_raw_logs=True` 기본** — cron 부담 최소화. OpenSearch raw 로그는 회고 시 `monitoring all` 한 번에.
  (sync 매시간 호출에 OpenSearch 까지 부르면 spikes×±12h 범위가 매번 다시 fetch 돼서 시간 낭비.)

### cron 설정 (macOS launchd)
1. `scripts/petfriends.monitoring.sync.plist` 의 경로(`/Users/user/...`) 를 본인 환경에 맞게 수정
2. `cp scripts/petfriends.monitoring.sync.plist ~/Library/LaunchAgents/`
3. `launchctl load ~/Library/LaunchAgents/petfriends.monitoring.sync.plist`
4. 로그 확인: `tail -f logs/sync.log`

### cron (Linux / 일반)
```cron
0 * * * * cd /path/to/monitoring && source .env && uv run python -m monitoring.cli sync >> logs/sync.log 2>&1
```

## 변경 이력

- 2026-05-22: 초기 작성. 5개 도메인 에이전트 정의. READ-ONLY 원칙 명시.
- 2026-05-27: 개발자용 단일 source of truth 원칙 / 변경 영향 매트릭스 / invariant check / Critical-Warn-Info severity 재정의 추가. `_CATEGORY_PATTERNS` 와 `_CAUSES` 분리 → `CATEGORY_RULES` 단일화로 sync 버그 시스템적 차단.
- 2026-05-27: **2주 스프린트 / 4주 비교 윈도우** 로 전환 (duration=14d, offset=14d). `monitoring sync` 증분 수집 명령 추가 — cron 매 시간 호출용. PK ON CONFLICT 로 중복 없이 catch-up. ERROR/5xx 패널 strict 분류 룰 (cur_max>50→crit, >0→warn) + 배포 시각 부근 anomaly 자동 강등 룰 추가.
