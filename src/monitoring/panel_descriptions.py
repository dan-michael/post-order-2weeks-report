"""패널 title → 한국어 설명 매핑.

리포트 카드 헤더에 표시되어 처음 보는 운영자가 패널 의미를 즉시 이해할 수 있게 한다.
title 의 부분 문자열 매칭으로 동작 (순서대로 검사 — 더 구체적인 패턴을 먼저 둠).

추가 시:
- 패턴은 ASCII (영어/숫자/기호) 위주로. 한국어 title 은 사용 안 함.
- 설명은 1-2줄로 짧게, 단위와 위험 임계도 포함하면 유용.
"""

from __future__ import annotations

# (title 부분문자열, 설명) 쌍. 위에서부터 매칭.
_RULES: list[tuple[str, str]] = [
    # ===== 메타·헬스 =====
    (
        "Deploy Age",
        "마지막 배포 후 경과 시간(초). 시간이 흐르면 자연스럽게 매시간 3600씩 증가하고, "
        "새 배포가 일어나면 0으로 리셋. 차트가 우상향으로 꾸준히 오르다가 떨어지는 시점이 배포 시각.",
    ),
    (
        "SLI",
        "Service Level Indicator — 성공률·가용성 등 종합 지표. "
        "보통 99.9% 이상이 목표. 0에 가까운 갑작스러운 하락은 장애 신호.",
    ),
    (
        "Task",
        "ECS service 의 running task 수. desired count 대비 부족하면 헬스체크 실패/배포 중단 신호.",
    ),

    # ===== 로그 =====
    ("ERROR Log", "ERROR 레벨 로그 발생 건수(분당). 1건만 증가해도 주목 — 실 사용자 영향."),
    ("WARN Log",  "WARN 레벨 로그 발생 건수(분당). 운영적으로 무시 가능한 경고가 섞여있을 수 있음."),

    # ===== HTTP 응답 =====
    ("4XX",     "HTTP 4xx 응답 카운트(분당). 클라이언트 오류 — 인증 실패, 입력 검증 실패, 스캐너 트래픽 등."),
    ("5XX",     "HTTP 5xx 응답 카운트(분당). 서버 오류 — 백엔드 장애, 외부 의존성 실패. 1건 증가도 즉시 주목."),
    ("Slow API","응답시간이 임계 초과한 요청. uri 별 cur_max 는 그 시점 최대 응답시간(초)."),

    # ===== ECS 자원 =====
    ("CPU",     "ECS task CPU 사용률(%). Maximum/Average 두 통계. 80% 이상 지속 시 스케일아웃 검토."),
    ("Memory",  "ECS task Memory 사용률(%). 85% 이상 위험 — heap leak 또는 작업셋 증가 가능성."),

    # ===== Kafka =====
    ("Consumer Group Lag", "Kafka consumer 처리 지연(초). 0=실시간, 지속 증가=컨슈머 처리 속도 부족 → 스케일아웃 또는 처리 로직 점검."),
    ("Lag",     "처리 지연(초). 컨슈머가 publisher 를 못 따라잡고 있다는 신호."),

    # ===== RDS =====
    ("ReplicaLag",       "RDS read replica 가 write 를 적용하는 데 걸리는 지연(초). 0 에 가까워야 정상. 1초 이상이면 위험."),
    ("FreeStorageSpace", "RDS 가용 디스크 공간(bytes). 지속 감소 추세면 용량 산정 필요."),
    ("Freeable Memory",  "RDS 가용 메모리(bytes). **200MB 미만일 때만 위험** — 증가/스파이크는 메모리 회수의 정상 패턴."),
    ("Connection",       "RDS 동시 연결 수. 급증 = connection leak 또는 트래픽 폭증 (앱 HikariPool 고갈과 함께 보기)."),
    ("DB CPU",           "RDS 인스턴스 CPU(%). Master/Slave 분리. 80% 이상 지속 시 slow query 분석 + 스케일업 검토."),
    ("CPU(Master)",      "RDS Master 인스턴스 CPU(%). 80% 이상 위험."),
    ("CPU(Slave",        "RDS Slave(read replica) CPU(%). read 쿼리 부하."),

    # ===== Redis =====
    ("EngineCPUUtilization", "Redis 엔진 자체 CPU 사용률(%). 일반적으로 매우 낮게 유지 (<10%)."),
    ("CacheHit",             "Redis 캐시 적중률. 높을수록 좋음 — 낮으면 RDS 부담 전이."),
    ("Cache Misses",         "Redis 캐시 미스 카운트. 증가 = 캐시 정책 점검 필요."),
    ("TTL이 설정된",         "Redis TTL 설정된 key 수. 키 폭증 = leak 가능성."),
    ("사용 중인 용량",       "Redis Memory/Capacity 사용률(%). 85% 이상 시 eviction 발생."),

    # ===== Lambda =====
    # 람다 패널 공통 의미:
    #   - Duration            : 람다 실행 시간(ms). 콜드스타트가 max 를 끌어올리는 경우가 많음.
    #   - Invocation / Error  : 호출 수 / 그중 에러 발생 수. Error/Invocation 비율이 곧 실패율.
    #   - ConcurrentExecutions: 동시 요청으로 동시에 떠 있는 람다 인스턴스 수.
    #   - Throttles           : AWS 계정·함수별 동시성 한도까지 차서 새 호출이 막힌 카운트.
    # 함수별 역할:
    #   - token-authorizer-v1 : 세션 기반 권한부여자 (구버전)
    #   - token-authorizer-v2 : JWT 기반 권한부여자 (현행)
    #   - token-issuance      : 로그인 시 토큰 발급
    #   - token-refresh       : 만료 임박 토큰 갱신
    #   - token-expire        : 로그아웃 시 토큰 만료 처리
    #   - user-expire         : 탈퇴 시 user_id 기준 접근 차단
    ("token-authorizer-v1 Duration",     "세션 기반 권한부여자(v1) Lambda 실행 시간(ms). 매 API 호출마다 거치는 경로 — Max 가 latency 영향 큼. 콜드스타트 시 spike 정상."),
    ("token-authorizer-v2 Duration",     "JWT 기반 권한부여자(v2) Lambda 실행 시간(ms). 현행 인증 경로 — 모든 API GW 요청에서 호출. 콜드스타트 시 max spike 정상."),
    ("token-authorizer-v1 Invocation",   "세션 기반 권한부여자(v1) Lambda 호출 수 / 에러 발생 수. Error/Invocation 비율이 인증 실패율 — 401 응답 분율과 직결."),
    ("token-authorizer-v2 Invocation",   "JWT 기반 권한부여자(v2) Lambda 호출 수 / 에러 발생 수. Error/Invocation 비율이 토큰 검증 실패율."),
    ("token-issuance Duration",          "토큰 발급 Lambda 실행 시간(ms). 신규 로그인 시 access/refresh 토큰 생성."),
    ("token-issuance Invocation",        "토큰 발급 Lambda 호출 수 / 에러 수. 로그인 시도량과 직결 — 캠페인/이벤트 시 증가 자연스러움."),
    ("token-refresh Duration",           "토큰 갱신 Lambda 실행 시간(ms). 만료 임박 토큰을 새 토큰으로 재발급."),
    ("token-refresh Invocation",         "토큰 갱신 Lambda 호출 수 / 에러 수. 활성 사용자 수 기준 일정한 패턴."),
    ("token-expire Duration",            "토큰 만료 Lambda 실행 시간(ms). 로그아웃 시 토큰 무효화 처리."),
    ("token-expire Invocation",          "토큰 만료 Lambda 호출 수 / 에러 수. 로그아웃 트래픽 반영."),
    ("user-expire Duration",             "유저 탈퇴 Lambda 실행 시간(ms). 탈퇴 시 user_id 기준 접근 차단 등록."),
    ("user-expire Invocation",           "유저 탈퇴 Lambda 호출 수 / 에러 수. 탈퇴 트래픽 — 평소 매우 낮음."),
    ("권한 람다 동시성",                 "권한 람다(token-*) 의 ConcurrentExecutions — 동시 요청 처리 위해 떠있는 람다 인스턴스 수. reserved concurrency 한도 근접 시 throttle 발생."),
    ("권한 람다 쓰로틀링",               "권한 람다 Throttles 카운트 — AWS 계정/함수별 동시성 한도까지 차서 새 호출이 막힌 건수. 1 이상이면 reserved concurrency 상향 필요."),

    # ===== API Gateway =====
    ("Latency",     "API Gateway 응답시간(ms). 백엔드 처리 시간 포함 — Min/Avg/Max 세 통계."),
    ("Error Count", "API Gateway 5xx 응답 카운트. 백엔드 장애 또는 GW 자체 이슈."),
    ("요청 수",     "API Gateway 분당 요청 수. 트래픽 자연 추세 + 캠페인 효과 등 비즈니스 영향."),

    # ===== 뿌리오 SMS Agent =====
    ("Agent CPU",    "뿌리오 SMS 발송 Agent ECS task CPU(%). bulk-01~04 + realtime."),
    ("Agent Memory", "뿌리오 SMS 발송 Agent ECS task Memory(%). 24% 미만이면 안전."),
    ("Agent Task",   "뿌리오 SMS 발송 Agent ECS task 수. 보통 service 당 1."),

    # ===== Web Vitals =====
    ("LCP", "Largest Contentful Paint(ms). 페이지 주요 콘텐츠 로딩 완료 시각. 2.5초 미만이 권장."),
    ("CLS", "Cumulative Layout Shift. 화면 레이아웃 흔들림 지표. 0.1 미만이 권장."),
    ("TBT", "Total Blocking Time(ms). 인터랙티브 도달까지 메인 스레드 블로킹 누적. 200ms 미만이 권장."),
]


def describe(title: str | None) -> str | None:
    """patrn title → 짧은 한국어 설명. 매칭 안 되면 None."""
    if not title:
        return None
    for needle, desc in _RULES:
        if needle in title:
            return desc
    return None
