# 모니터링 자동화 — 현재 구성도

> 이 문서는 현재 코드와 `config/settings.yaml`을 기준으로 한다. 기본 분석 단위는 **2주 스프린트**이며, 현재·이전 스프린트를 합쳐 최대 **4주(28일)** 를 비교한다.

## 1. 런타임과 외부 의존성

```mermaid
flowchart LR
    subgraph host["실행 호스트"]
        cli["monitoring CLI\nall / sync / analyze / report"]
        proxy["scripts/host_proxy.py\n:8443 → Grafana :443"]
        repos["repositories/\nPR merge 이력용 Git clone"]
    end

    subgraph container["monitoring Docker 컨테이너"]
        collect["수집\ncollect.py"]
        analyze["분석\nanalyze/"]
        render["리포트\nreport/render.py"]
        db[("DuckDB\ndata/monitoring.duckdb")]
        json["data/analysis.json\ndiagnoses.json / synthesis.json"]
        html["reports/report_*.html\nPlotly self-contained"]
    end

    subgraph internal["사내망"]
        grafana["Grafana\n대시보드·CloudWatch·Prometheus"]
    end

    subgraph external["외부 서비스"]
        os["OpenSearch\nraw log / trace_id log"]
        tempo["Tempo\nGrafana Explore 링크 대상"]
    end

    cli --> collect
    cli --> analyze
    cli --> render
    collect -- "HTTPS :8443" --> proxy
    proxy -- "TCP forward :443" --> grafana
    collect -- "HTTPS" --> os
    collect --> db
    repos -. "PR merge 수집\n(deploys 명령 / all / sync)" .-> collect
    db --> analyze
    analyze --> json
    db --> render
    json --> render
    render --> html
    render -. "Explore deep link 생성" .-> tempo
```

- Docker Compose 는 `data/`, `reports/`, `config/`을 `/app`에 마운트한다. Grafana가 호스트에서만 접근 가능한 경우 `host_proxy.py`가 필요하다.
- `repositories/`는 배포 시각 수집용 별도 입력이다. `monitoring all` 또는 `sync`를 컨테이너에서 실행할 때 배포 상관분석이 필요하면 이 디렉터리도 접근 가능해야 한다.
- OpenSearch를 끄거나 `--skip-raw-logs`를 지정하면 raw 로그 수집 단계는 건너뛴다. 표준 수집 경로의 대표 trace 상세는 OpenSearch의 `trace_id` 로그에서 가져오며, Tempo는 리포트의 Grafana Explore deep link 생성에 사용한다.
- `sources/slack.py`는 읽기 전용 보조 클라이언트로 존재하지만, 기본 설정은 비활성이고 표준 CLI 파이프라인에는 연결되어 있지 않다.

## 2. 실행 명령과 역할

```mermaid
flowchart TB
    all["monitoring all\n회고용 전체 실행"]
    deploys["1. deploys\nPR merge 이벤트 적재"]
    smart["2. smart-fetch\n4단계 수집"]
    ana["3. analyze\n비교·이상 탐지"]
    report["4. report\nHTML 생성"]
    diagnose["/monitoring-diagnose (선택)\n도메인별 AI 진단·종합"]
    rerender["monitoring report 재실행\n진단 결과 반영"]

    all --> deploys --> smart --> ana --> report
    ana --> diagnose --> rerender

    sync["monitoring sync\n매시간 증분 수집"] --> syncfetch["현재 구간만 smart-fetch\nraw 로그 기본 생략"]
    syncfetch --> syncdeploy["deploys 갱신 + retention"]
```

| 명령 | 용도 | 주요 결과 |
|---|---|---|
| `monitoring all` | 회고 시 전체 파이프라인 | deploys → 수집 → 분석 → HTML |
| `monitoring smart-run` | 배포 수집을 제외한 4단계 수집 + 분석 + HTML | 최신 수집·분석·HTML |
| `monitoring sync` | 매시간 증분 수집 | 현재 구간의 samples/spikes, deploys 갱신, 보관정책 적용 |
| `monitoring analyze` | 적재된 DuckDB만 재분석 | `data/analysis.json` |
| `monitoring report` | 분석·진단 JSON을 HTML로 렌더링 | `reports/report_*.html` |
| `/monitoring-diagnose` | `crit`/`warn` 패널의 전문 에이전트 진단과 종합 | `data/diagnoses.json`, `data/synthesis.json` |

`all`은 AI 진단을 직접 호출하지 않는다. 진단을 실행한 뒤 `monitoring report`를 다시 실행해야 진단 및 Executive Summary가 HTML에 반영된다.

## 3. smart-fetch — 4단계 수집

```mermaid
flowchart TB
    start(["smart-fetch\ncurrent + previous window"])
    discover["Grafana dashboard JSON에서\n패널·target 발견"]
    filter["제외 규칙 적용\ntable / 호출 수 / Deploy Age 제외"]

    p1["Phase 1: 트리거 패널 수집\n1시간 간격\nERROR Log · WARN Log · 5XX · 4XX"]
    samples1[("samples\n트리거 카운트")]
    p2["Phase 2: spike 식별\nERROR/5XX: value ≥ 1\nWARN/4XX: p95×3 또는 상위 8개"]
    spikes[("spikes\n시점·패널·시리즈")]
    p3["Phase 3: 일반 시계열 수집\n5분 간격\nCPU·Memory·Lag·Latency 등"]
    samples2[("samples\n정밀 메트릭")]

    p4{"Phase 4\nOpenSearch enabled\nand raw logs not skipped?"}
    p4a["4.a trigger spike 주변 raw log\nERROR/5XX/4XX: 기본 ±12h\nWARN: ±6h, 병합 6h"]
    p4b["4.b 5XX/4XX HTTP status raw log\n서비스별 status_code 필터"]
    p4c["4.c 5XX/ERROR 대표 trace deep fetch\n카테고리당 최대 25 trace"]
    raw[("raw_logs + raw_log_panel_links\ntrace_details / traces")]
    done(["수집 완료"])

    start --> discover --> filter --> p1 --> samples1 --> p2 --> spikes --> p3 --> samples2 --> p4
    p4 -- yes --> p4a --> p4b --> p4c --> raw --> done
    p4 -- no --> done
```

- `sync`는 previous window를 다시 수집하지 않고 마지막 적재 시각부터 현재까지를 overlap과 함께 적재한다. raw 로그는 기본적으로 생략한다.
- OpenSearch raw 로그는 같은 물리 로그를 한 번만 저장하고, 여러 트리거 패널과의 관계는 `raw_log_panel_links`에 별도로 저장한다.
- Phase 4 수집 결과가 size limit에 도달했는지 `truncated`로 표시해, 리포트와 진단에서 표본의 한계를 알 수 있게 한다.

## 4. 분석·배포 상관·AI 진단

```mermaid
flowchart LR
    samples[("samples")] --> stats["윈도우 통계\nmean / p50 / p95 / max / sum"]
    samples --> zscore["z-score 이상 시점"]
    samples --> stl["STL 잔차 이상 시점"]
    thresholds["thresholds.yaml\n절대 임계·변화율 규칙"] --> severity["severity 결정\ncrit / warn / info / ok"]
    stats --> diff["이전 스프린트 대비"] --> severity
    zscore --> severity
    stl --> severity

    deploys[("deploys\nPR merge 시각")] --> correlate["이상 시점 ±30분\n배포 상관 판별"]
    severity --> correlate
    domain["domain_rules.yaml\n동시 이상 상관"] --> result["data/analysis.json"]
    correlate --> result
    raw[("raw_logs / trace_details")] -. "근거 보강" .-> result

    result --> agents["도메인별 진단 에이전트\nOrder / User / CRM / Braze / Infra"]
    raw --> agents
    agents --> diagnoses["diagnoses.json"]
    diagnoses --> synthesis["종합 분석\n사건 묶음·실영향 판정"]
    synthesis --> synthjson["synthesis.json"]
```

- 분석 윈도우는 기본적으로 현재 `[now-14d, now]`, 이전 `[now-28d, now-14d]`이며 분석 시 `snap: hour` 경계로 정렬한다.
- CPU/Memory 같은 자원 이상은 PR merge 시각과 ±30분 이내인지 확인한다. 배포와 무관한 spike는 실제 이상 신호로 유지하고, 배포 직후에만 정상 워밍업·캐시 재축적 패턴으로 구분할 근거를 얻는다.
- AI 진단은 `crit`·`warn` 패널만 다룬다. raw 로그, trace, 동시 이상, 배포 정보를 근거로 반환하고 원인이 불명확하면 `⚠️ 확인 필요`와 `low` confidence를 명시한다.

## 5. DuckDB 데이터 모델

```mermaid
erDiagram
    panels ||--o{ series : "has"
    panels ||--o{ samples : "contains"
    panels ||--o{ spikes : "triggers"
    panels ||--o{ raw_log_panel_links : "links"
    series ||--o{ samples : "has"
    raw_logs ||--o{ raw_log_panel_links : "linked from"
    raw_logs ||--o{ trace_details : "trace context"

    panels {
        int panel_id PK
        string title
        string panel_type
        string datasource_type
        json target_raw
        string row_title
    }
    series {
        int panel_id PK
        string series_key PK
        json labels
    }
    samples {
        timestamp ts PK
        int panel_id PK
        string series_key PK
        double value
    }
    spikes {
        timestamp ts PK
        int panel_id PK
        string series_key PK
        double value
        string window_label
    }
    raw_logs {
        string log_index PK
        string log_id PK
        timestamp ts
        string level
        string trace_id
        string category_sig
        boolean truncated
    }
    raw_log_panel_links {
        int source_panel_id PK
        string log_index PK
        string log_id PK
        timestamp spike_ts
    }
    trace_details {
        string trace_id PK
        int log_seq PK
        int source_panel_id
        string category_sig
    }
    deploys {
        string repo PK
        string sha PK
        timestamp ts
        int pr_number
        string author
        string description
    }
    fetch_runs {
        string run_id PK
        string phase
        string window_label
        timestamp window_start
        timestamp window_end
    }
```

`samples`, `spikes`, `raw_logs`, `deploys`는 retention(기본 35일)을 적용한다. trace와 fetch 이력은 별도 retention(기본 90일)을 적용한다. `panels`·`series`는 메타데이터로 유지한다.

> OpenSearch 원본 로그 보관 기간(약 9일)은 28일 비교 윈도우보다 짧다. 따라서 이전 스프린트의 ERROR/WARN 원본 로그는 재수집 시 보관 만료로 비어 있을 수 있으며, 이미 DuckDB에 적재된 데이터와 구분해서 해석한다.

## 6. 현재 기본 설정

| 설정 | 현재값 | 의미 |
|---|---:|---|
| `window.duration` / `offset` | `14d` / `14d` | 현재 2주 vs 이전 2주 비교 |
| `window.snap` | `hour` | 분석 윈도우를 정시 경계로 정렬 |
| `trigger_step` / `metric_step` | `1h` / `5m` | 트리거는 가볍게, 일반 메트릭은 정밀하게 수집 |
| `trigger.panel_patterns` | ERROR, WARN, 5XX, 4XX | spike 후보 패널 |
| `spike_threshold` | `1` | ERROR/5XX의 절대 spike 기준 |
| `peak_p95_mult` / `peak_top_k` | `3.0` / `8` | WARN/4XX의 피크 조사 기준 |
| 기본 raw log 범위 | ±12h | ERROR/5XX/4XX spike 주변 로그 |
| WARN raw log 범위 | ±6h | WARN량을 제한하는 별도 정책 |
| 대표 trace 상한 | 카테고리당 25개 | 5XX/ERROR의 trace 상세 수집 |
| DuckDB retention | 35일 | 28일 비교 윈도우 + 7일 여유 |
| `report.chart_max_points` | 800 | HTML 차트의 표시용 다운샘플 상한 |

## 7. OpenSearch 인덱스 자동 매핑

```mermaid
flowchart LR
    target["Grafana panel target query\n_index:backend-order-service-*\nAND level:WARN"]
    target --> index["_index 추출\nbackend-order-service-*"]
    target --> level["level 추출\nWARN"]
    spike[("spikes.ts")] --> window["spike window\n기본 ±12h / WARN ±6h"]
    index --> query["OpenSearch _search"]
    level --> query
    window --> query
    query --> log["raw_logs\nmessage·stack_trace·user_id·trace_id"]
```

CloudWatch 기반 5XX/4XX 패널은 Grafana target의 로그 인덱스를 직접 갖지 않을 수 있다. 이 경우 서비스명을 기준으로 OpenSearch 인덱스를 추정하고 `response.status_code` 조건으로 별도 raw 로그를 수집한다.
