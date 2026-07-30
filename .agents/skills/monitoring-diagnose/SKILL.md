---
name: monitoring-diagnose
description: 모니터링 분석 결과(analysis.json + raw_logs)를 도메인별 sub-agent 에게 위임해 진단 의견을 생성하고 data/diagnoses.json 에 저장한다. monitoring smart-run 이후 호출. 모든 분석은 READ-ONLY 원칙 준수.
---

# monitoring-diagnose

`monitoring smart-run` 실행 후 만들어진 `data/analysis.json` 과 DuckDB `raw_logs` 테이블을 읽어, 도메인별 전문 sub-agent 에게 진단을 위임한다. 각 에이전트는 자기 도메인의 데이터(메트릭+raw 로그+동시 이상)와 (필요 시) 자기 도메인 코드만 보고 진단 의견을 JSON 으로 반환한다. 결과는 `data/diagnoses.json` 에 모인다.

## 🚨 절대 원칙 — READ-ONLY

이 스킬은 다음을 **절대 금지**한다:

- ❌ 파일 수정 (Edit/Write) — 단, `data/diagnoses.json` **생성·갱신만 예외** (스킬의 최종 산출물)
- ❌ Bash 명령 일체 (git pull/checkout/commit 포함)
- ❌ `repositories/petfriends-backend-*` 의 코드 수정
- ❌ 외부 시스템 호출 (WebFetch/WebSearch 등 분석 외 용도)
- ❌ DuckDB 데이터 변경

각 sub-agent 도 동일한 원칙을 따른다 (frontmatter `tools: Read, Grep, Glob, LS` 만).

## 흐름

### 1. 입력 데이터 로딩

다음을 Read 로 읽는다:
- `data/analysis.json` — 시리즈별 분석 결과
- DuckDB `data/monitoring.duckdb` 의 `raw_logs` 테이블 — uv run python 한 줄로 SELECT (Bash 사용은 데이터 조회 한정으로 허용. 단 Read-only 쿼리만)

### 2. 도메인 분류

> **🚫 정상 수치(`severity` 가 `ok` / `info` / `normal`)는 진단 대상에서 제외.**
> 관찰된 사실·추정 원인은 비정상(`crit` / `warn`) 패널에만 작성한다. 정상 패널은 카드로 표시되지만 진단 박스 없이 접힌 상태로 노출.

`analysis.json` 의 series 들을 다음 카테고리 함수로 분류 (이미 `_category` 가 결과에 포함되어 있을 수 있음):

| panel.title 패턴 | 도메인 | 담당 에이전트 |
|---|---|---|
| `^Order ` | Order | `order-error-analyst` |
| `^User ` | User | `user-error-analyst` |
| `^Crm ` | CRM | `crm-error-analyst` |
| `^Coupon ` | Coupon | `order-error-analyst` (★ coupon-api 는 order repo 모듈) |
| `Braze` 관련 | Braze | `braze-error-analyst` |
| `^Agent `, `^DB `, RDS/Redis/Kafka/Lambda/API Gateway | 인프라 | `infra-error-analyst` |
| Node Mobile / Lighthouse 등 | (스킵 또는 infra-analyst) | — |

> **★ Coupon 은 별도 repo 가 아니라 `repositories/petfriends-backend-order/modules/coupon-api/` 모듈이다.**
> - 코드 매칭(Grep): `repositories/petfriends-backend-order/modules/coupon-api/` 에서 logger/메시지 검색
> - 배포 상관: `infer_repo` 가 Coupon → `petfriends-backend-order` 로 매핑 (order PR 이벤트와 ±30분 매칭)
> - OpenSearch 인덱스는 별개: `backend-coupon-service-*` (raw 로그 fetch 용)
> - 담당 에이전트는 `order-error-analyst` 가 겸임 (같은 Spring/Kotlin 구조, order repo 내 모듈이므로)

### 2.5 5XX / ERROR Log 패널 — trace_details 깊이 분석 (필수)

**가장 중요한 지표 ERROR Log + 5XX 는 카테고리별 대표 trace 의 전체 로그 흐름 + 코드 매칭까지 진단해야 한다.**

준비된 데이터:
- DuckDB `trace_details` 테이블 — Phase 4.c 가 카테고리별 대표 trace_id 별로 OpenSearch 깊이 fetch 한 결과
- 컬럼: `trace_id, source_panel_id, category_sig, log_seq, ts, logger, message, stack_trace, fields(JSON)`
- 한 trace 의 시간순 로그 흐름 — 어느 logger 가 어떤 예외를 던졌고, 무엇이 그 앞뒤에서 일어났는지 추적 가능
- **반드시 현재 `analysis_window.current` 안의 `trace_details.ts` 만 사용** — 이전 윈도우 trace 가 남아 있어도 진단 prompt 에 섞지 않는다.

sub-agent prompt 에 panel.trace_details 필드로 포함:
```json
{
  "trace_details": {
    "<category_sig>": [
      {
        "trace_id": "846f4e1c6adf...",
        "trace_url": "<OpenSearch Dashboards URL>",
        "logs": [
          {"seq": 0, "ts": "...", "logger": "...", "level": "...", "message": "...", "stack_trace_head": "..."},
          ...
        ]
      }
    ]
  }
}
```

각 도메인 에이전트는 trace_details 를 받으면 다음 추가 작업을 수행한다:
1. **trace 시간순 흐름 검토** — 첫 요청 → 외부 호출 → 예외 발생 → 응답 chain.
2. **logger + stack_trace 첫 줄 → 코드 위치 매칭** — `repositories/petfriends-backend-<domain>/` 에서 Grep:
   - logger 풀패스 (예: `kr.co.petfriends.user.application.LoginService`) → `LoginService.kt`
   - 메시지 일부 (예: "Retries exhausted: 0/0") → 코드 라인 찾기
   - `code_referenced` 에 `파일:라인` 명시
3. **외부 호출 식별** — fields.url, fields.upstream_service 등으로 어느 외부 의존성에서 실패했는지.

대상 패널: Order/User/CRM/Coupon ERROR Log + 5XX (Node Mobile 제외 — exclude_index_patterns).

### 3. 도메인별 sub-agent 호출

각 도메인 마다 `Task(subagent_type="<domain>-error-analyst")` 호출. 입력으로 다음 JSON 을 prompt 에 포함:

```json
{
  "panels": [
    {
      "panel": { "id": ..., "title": ..., "category": ..., "repo": "petfriends-backend-order" },
      "diff": { "current": {...}, "previous": {...}, "mean_pct": ..., "max_pct": ... },
      "series_summary": [ {"label":..., "cur_mean":..., "prev_mean":..., "mean_pct":..., "anomaly_count":...} ],
      "raw_log_samples": [ {"ts":..., "level":..., "logger":..., "message":..., "stack_trace":..., "user_id":..., "fields_extra":{...}} ],
      "correlated_anomalies": [...],
      "deploys_current": [ {"ts":..., "pr_number":..., "author":..., "title":...} ],
      "deploys_previous": [ {"ts":..., "pr_number":..., "author":...} ]
    },
    ...
  ]
}
```

- **panel 당 raw_log_samples 는 최대 20건**
- **stack_trace 는 첫 800자만** 발췌
- correlated_anomalies 는 panel 의 시리즈들에 매칭된 것 합산 + dedup
- **deploys_current / deploys_previous** 는 `data/monitoring.duckdb` `deploys` 테이블에서 panel 의 추정 repo 와 매칭된 PR merge 이벤트. CPU 100% 스파이크·Memory 급변 같은 이상이 배포 직후(±30분)인지 판별하는 핵심 단서. 배포 없는 시점의 자원 이상은 진짜 이상 신호로 의심.

여러 도메인 에이전트는 **병렬 호출** (independent 작업이므로 한 메시지에 여러 Task tool use).

### 4. 결과 수집

각 sub-agent 는 panels 마다 진단 객체를 반환 (원인 파악까지만 — actions/권고는 생성하지 않음).

**🚨 원인 불명 시 "확인 필요" 명시 규칙 (필수)**:

각 sub-agent 에게 위임할 prompt 에 다음 원칙을 반드시 명시 (스킬 메인 Claude 도 동일):

1. **모르는 것은 모른다고 말할 것** — raw 로그·코드·trace·correlated_anomalies 다 봤음에도 원인 명확치 않으면 `root_cause_inference` 끝에 `⚠️ 확인 필요 — <필요한 추가 정보>` + `confidence: "low"`. 억지 추정 금지.
2. **데이터 안 보고 일반론 답 금지** — "외부 API 응답 지연 가능성", "트래픽 증가 추정" 같은 raw_log/trace 안 보고 쓴 교과서 답 금지. **본 자료의 구체 사실** (logger·trace_id·ts·PR 번호·user_id·라벨값) 만 evidence 에.
3. **"~일 수도 있음" 가능성 나열 금지** — 가능성 5개 나열은 답이 아님. 데이터로 가장 가능성 높은 1~2개만, 그 외는 "관찰 자료 부족".
4. **다른 도메인 침범 금지** — RDS/Kafka 내부 상태는 infra, Braze 내부는 Braze 도메인. 자기 도메인 밖이면 "다른 도메인 진단 참조" 또는 "확인 필요" 위임.
5. **confidence 산정 애매하면 한 단계 낮출 것** — high → medium, medium → low. 과대 자신감 = 사용자 잘못된 결정 유발.

(자세한 규칙은 `AGENTS.md` 의 "🚫 절대 금지 — 아는 척 패턴" 섹션 참고. 각 에이전트 `.md` 에도 동일 룰 명시.)

```json
{
  "diagnoses": [
    {
      "panel_id": <int>,
      "summary": "...",
      "evidence": [...],
      "root_cause_inference": "...",
      "confidence": "high|medium|low",
      "code_referenced": [...]
    }
  ]
}
```

### 5. data/diagnoses.json 작성

모든 에이전트 결과를 merge 해 다음 형태로 저장:

```json
{
  "generated_at": "<iso>",
  "analysis_window": { "current": {...}, "previous": {...} },
  "by_panel_id": {
    "<panel_id>": { ...진단 객체... }
  },
  "by_domain": {
    "Order (주문)": [<panel_id>, ...],
    "User (사용자)": [...],
    ...
  }
}
```

### 5.5 종합 분석(synthesis) 생성 — **필수**

`diagnoses.json` 의 25개 패널 진단을 **시니어 분석가 1명(Task, opus)** 에게 종합 위임해, "Critical N개"를 "실제론 M건"으로 증류한 Executive Summary 를 만든다. 이전 회차 Notion 리포트(`#10`)의 정제 수준을 목표로 한다.

**입력**: `data/diagnoses.json` + `data/analysis.json` (read) + (가능하면) 직전 스프린트 Notion 리포트 핵심 베이스라인.

**출력 → `data/synthesis.json`** (이 구조 그대로):
```json
{
  "one_line_conclusion": ["<핵심 결론 4~5 bullet — '이번 실영향은 X N건' 식 증류>"],
  "domain_rollup": [{"domain":"...","status":"🔴|⚠️|✅","real_issue_count":<int>,"message":"<한 줄>"}],
  "panel_verdicts": {"<panel_id>": {"user_impact":"있음|없음|판단보류","is_real_issue":<bool>,"measurement_caveat":"<or null>","recommendation":"<or null>"}},
  "incidents": [{"title":"...","panel_ids":[...],"severity":"high|medium|low","user_facing":<bool>,"summary":"...","timeline":[{"ts":"...","event":"...","role":"발단|연쇄|복구|전조"}]}],
  "regression_vs_prev": {"new_real_incidents":[...],"resolved_from_prev":[...],"chronic":[...],"verdict":"<한 줄: 진짜 새 실사용자 사건 N개>"},
  "recommendations": [{"priority":"high|medium|low","action":"...","rationale":"..."}]
}
```

핵심 원칙:
- **패널을 사건(incident)으로 묶기** (예: Kafka 리밸런싱 1건이 여러 워커 WARN 동시 유발).
- **실 사용자 영향 vs 노이즈 판정** — 외부 봇 스캐닝·외부 SaaS 지연·측정 아티팩트·정상 비즈니스 거부는 `user_impact:"없음"`, `is_real_issue:false`.
- **직전 대비 증류** — "진짜 새로 터진 실사용자 영향 사건 N개" verdict.
- render(`load_synthesis`)가 이 파일을 읽어 Executive Summary·사건 timeline·카드별 실영향 판정·헤더 '논이슈' 태그를 자동 렌더한다.

### 6. monitoring report 재실행 안내

스킬은 마지막에 사용자에게 안내:

> `monitoring report` 를 다시 실행하면 새 진단 + **종합 분석(synthesis)** 이 HTML 의 Executive Summary·사건·카드 판정에 자동 통합됩니다.

## 도메인 분류 예시

| panel.title | 도메인 → 에이전트 |
|---|---|
| Order API ERROR Log | Order → `order-error-analyst` |
| Order Worker WARN Log | Order → `order-error-analyst` |
| User API 5XX | User → `user-error-analyst` |
| Crm Worker ERROR Log | CRM → `crm-error-analyst` |
| Agent CPU Avg | 인프라 (뿌리오 SMS Agent) → `infra-error-analyst` |
| ReplicaLag | 인프라 (RDS) → `infra-error-analyst` |
| Consumer Group Lag Second (user) | 인프라 (Kafka) → `infra-error-analyst` |
| token-authorizer-v2 Duration | 인프라 (Lambda) → `infra-error-analyst` |

## 호출 순서 (실행 시 권장)

1. **데이터 로딩** — 1번
2. **분류 + payload 준비** — Order/User/CRM/Braze/Infra
3. **5개 에이전트 병렬 호출** — 한 메시지에 5개 Task tool use
4. **결과 merge** — diagnoses.json 작성
5. 안내 메시지

## 에이전트가 진단 JSON 외 자유 텍스트 반환 시

각 에이전트는 JSON 으로 응답하도록 정의됨. 만약 JSON 파싱 실패 시:

- 텍스트를 그대로 `summary` 필드에 넣고 confidence: "low" 로 마킹
- 사용자에게 경고 (해당 panel 의 분석 품질 저하)
