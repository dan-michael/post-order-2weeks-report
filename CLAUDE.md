# Pet Friends 모니터링 — Claude 작업 가이드

이 프로젝트는 Grafana 메트릭 + OpenSearch raw 로그 + git 배포 이벤트를 수집해서 2주 스프린트 비교 리포트(HTML)와 도메인별 에이전트 진단을 만든다.

## 🎯 트리거 — "모니터링 리포트 생성" 류 요청

다음 표현 중 하나라도 들어오면 **즉시 아래 3단계 풀 파이프라인을 순차 실행** (사용자에게 추가 확인 안 묻고 바로 진행):

- "모니터링 리포트 생성해줘" / "모니터링 리포트 만들어줘"
- "스프린트 회고 리포트"
- "주간 리포트 생성"
- "monitoring report 전체"
- "리포트 풀로 돌려줘"
- "2주치 리포트"

### 실행 순서 (3단계)

#### 실행 전 확인

- Grafana 접근을 위한 VPN과 `.env` 토큰을 확인한다.
- `monitoring all`은 기본적으로 `repositories/petfriends-backend-*`의 PR merge 이력을 수집하고 원격 이력을 갱신한다. 배포 상관분석이 필요하면 해당 clone이 준비되어 있어야 하며, Docker 실행 시 컨테이너에서도 이 경로에 접근 가능해야 한다.
- 실행 중인 `sync`가 있으면 임의로 중지하지 않는다. DuckDB lock 충돌 시 실행이 끝날 때까지 기다리거나 사용자에게 알린다.

```bash
# Step 1 — 데이터 수집 + 1차 리포트 (휴리스틱 진단)
set -a; source .env; set +a
uv run python -m monitoring.cli all
```
산출물: `data/monitoring.duckdb` 갱신, `data/analysis.json`, `reports/report_*.html` (1차)
예상 시간: 5~10분 (smart-fetch + raw_logs + deploys + analyze + render)

명령의 종료 코드만으로 수집 성공을 판단하지 않는다. `data/fetch_errors.json`의 `errors`가 비어 있는지 확인하고, 실패 패널이 있으면 해당 패널의 원인·수치 해석을 보류한 채 사용자에게 알린다.

```
Step 2 — Claude 스킬 호출 (sub-agent 진단)
```
**`Skill` tool 로 `monitoring-diagnose` 호출**. CLI에서는 호출 불가, Claude Code 내부에서만 가능.
산출물: `data/diagnoses.json`, `data/synthesis.json` (5개 도메인 에이전트의 진단 의견 + 종합 분석)
예상 시간: 2~3분

```bash
# Step 3 — 진단 통합된 최종 리포트
uv run python -m monitoring.cli report
```
산출물: `reports/report_*.html` (agent 진단 박스 통합된 최종본)
예상 시간: ~10초

`analysis.json`과 `diagnoses.json`의 window invariant가 다르면 JSON을 수동 수정하지 않는다. `/monitoring-diagnose`를 현재 분석 결과로 다시 실행한 뒤 report를 재생성한다.

### 완료 시 사용자에게 알릴 것
- 최종 HTML 경로 (`reports/report_YYYY-MM-DD_HHMM.html`)
- severity 분포 (Critical/Warn/Info 카운트)
- 핵심 발견 사항 1~3줄 요약
- `fetch_errors.json` 실패 패널 유무
- `invariant check ✓ 통과` 또는 ⚠️ 경고 건수 및 window invariant 결과

## 📅 분석 윈도우 — 2주 스프린트

- 단위: 2주 = 1 스프린트 (`settings.yaml: duration=14d, offset=14d`)
- 비교: `current=[now-14d, now]` vs `previous=[now-28d, now-14d]`
- 비교 범위는 28일(=4주)이고, DuckDB retention은 기본 35일(비교 범위 + 7일 여유)이다.
- OpenSearch 원본 로그(약 9일)·Tempo trace(설정상 14일)는 비교 범위보다 짧다. 원본 조회 불가는 발생 0건으로 해석하지 않는다.

## ⏱ 매시간 cron (자동)

`monitoring sync` 가 launchd 로 매 1시간마다 자동 실행 — Grafana 메트릭만 incremental 적재. OpenSearch raw 로그는 skip (회고 시 `monitoring all` 에서 한 번에).

회고용 `all`과 `sync`는 동시에 실행하지 않는다. 자동 실행을 임의로 중지하지 말고, 충돌 시 기존 실행의 완료를 기다리거나 사용자에게 상태를 알린다. n8n으로 이관할 경우 워크플로 동시성은 반드시 1로 제한하거나 동등한 단일 실행 lock을 둔다.

```bash
# 활성화 / 비활성화 / 상태
launchctl load   ~/Library/LaunchAgents/petfriends.monitoring.sync.plist
launchctl unload ~/Library/LaunchAgents/petfriends.monitoring.sync.plist
launchctl list | grep petfriends
tail -f logs/sync.log
```

## 🚨 절대 원칙 — READ-ONLY (코드 분석 한정)

`/monitoring-diagnose` 스킬 안의 sub-agent 와 분석 단계의 Claude (메인) 는:
- ❌ `repositories/petfriends-backend-*` 코드 수정 일체 금지
- ❌ git pull/checkout/commit 일체 금지
- ❌ DuckDB 데이터 변경 일체 금지

상세 규칙은 `AGENTS.md` 참고.

## 📂 핵심 파일 위치

| 영역 | 파일 |
|---|---|
| 카테고리 패턴 + 추정원인 (단일 source) | `src/monitoring/sources/tempo.py: CATEGORY_RULES` |
| severity 분류 룰 | `src/monitoring/analyze/anomaly.py` |
| HTML 템플릿 | `src/monitoring/report/templates/report.html.j2` |
| DB 스키마 | `src/monitoring/storage/schema.py` |
| 패널 설명 (한국어) | `src/monitoring/panel_descriptions.py` |
| 도메인 에이전트 정의 | `.claude/agents/*-error-analyst.md` |
| 진단 스킬 | `.claude/skills/monitoring-diagnose/SKILL.md` |

## severity 정의 (2026-05-27)

- **Critical** — 지표를 꼭 확인해야 함 (ERROR/5xx cur_max>50, 절대 임계 위반, 신규 회귀)
- **Warn** — 확인 권장 (ERROR/5xx cur_max>0, 변화율 임계 초과, 통계적 spike)
- **Info** — 이전과 비슷·동일·개선됨 (회복 케이스, 배포 시각 부근 spike, zscore 단독)

## 자주 쓰는 검증 명령

```bash
# DB 마지막 수집 시점
uv run python -c "import duckdb; print(duckdb.connect('data/monitoring.duckdb', read_only=True).execute('SELECT MAX(ts) FROM samples').fetchone()[0])"

# 최신 리포트
ls -t reports/ | head -1

# 분석 결과 severity 분포
uv run python -c "
import json
from collections import Counter
print(Counter(s['severity'] for s in json.load(open('data/analysis.json'))['series']))
"
```
