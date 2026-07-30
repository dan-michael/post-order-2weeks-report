"""각 리포지토리(petfriends-backend-*)의 main/master 브랜치 PR merge 이벤트를 수집해
DuckDB `deploys` 테이블에 저장한다.

목적:
  - 리포트 차트에 배포 시각을 vertical line 으로 표시
  - 어플리케이션 CPU 스파이크 / Memory 급변이 배포 직후 발생했는지 즉시 판별
  - 배포 이력이 없는데 자원 이상이 발생했다면 진짜 이상 신호로 의심

READ-ONLY 원칙: 이 모듈은 분석 작업 도중 호출되지 않고,
별도 CLI 명령(`monitoring deploys`)에서만 사용된다. 분석/진단 에이전트는 절대 호출하지 않는다.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

import duckdb

# repo 별 추적 브랜치 (default branch)
REPO_BRANCH = {
    "petfriends-backend-order": "master",
    "petfriends-backend-user": "main",
    "petfriends-backend-crm-worker": "master",
    "petfriends-backend-braze": "main",
    # 권한 Lambda (token-issuance/refresh/expire, user-expire, token-authorizer 등)
    "petfriends-commerce-auth-lambda": "master",
    # Node Mobile 백엔드 (backend-mobile-prod-*)
    "petfriends-backend": "master",
}

PR_MERGE_RE = re.compile(r"^Merge pull request #(\d+) from ")


@dataclass(slots=True)
class DeployEvent:
    repo: str
    ts: datetime  # UTC
    sha: str
    pr_number: int | None
    branch: str
    author: str
    title: str
    body: str = ""  # merge commit body — GitHub PR body 또는 작성자 메모. 자주 한국어 설명 포함.
    description: str = ""  # body 첫 줄을 정제한 한 줄 설명 (UI 표시용)


def _git(repo_path: Path, *args: str) -> str:
    cp = subprocess.run(
        ["git", "-C", str(repo_path), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    return cp.stdout


_DESC_PREFIX_RE = re.compile(
    r"^\s*"
    r"(?:\[[^\]]*\]\s*)?"          # [2026-05-21 14:10] / [상용 배포] 등 시각·태그 제거
    r"(?:PODEV-\d+\s*[:\-]\s*)?"    # PODEV-1703: prefix 제거
)


def _clean_description(body: str) -> str:
    """body 첫 줄에서 시각/JIRA prefix 제거 후 한 줄 설명만 반환."""
    if not body:
        return ""
    first_line = next((ln for ln in body.splitlines() if ln.strip()), "")
    cleaned = _DESC_PREFIX_RE.sub("", first_line).strip()
    # 너무 길면 잘라냄
    if len(cleaned) > 200:
        cleaned = cleaned[:200] + "..."
    return cleaned


# git log record 구분자: \x1e (record separator). field 구분자: \x1f (unit separator).
_REC_SEP = "\x1e"
_FLD_SEP = "\x1f"


def _parse_record(rec: str) -> tuple[str, datetime, str, str, str] | None:
    """`<sha>\x1f<iso>\x1f<author>\x1f<subject>\x1f<body>` 형식 파싱."""
    parts = rec.split(_FLD_SEP)
    if len(parts) < 4:
        return None
    sha, iso, author, subject = parts[0], parts[1], parts[2], parts[3]
    body = _FLD_SEP.join(parts[4:]) if len(parts) >= 5 else ""
    try:
        # git log %aI 는 +09:00 포함 timezone-aware ISO. 그대로 반환하고 upsert 에서 KST 변환.
        ts = datetime.fromisoformat(iso)
    except Exception:
        return None
    return sha.strip(), ts, author.strip(), subject.strip(), body.strip()


def collect_repo(repo_path: Path, repo_name: str, branch: str, since: datetime) -> list[DeployEvent]:
    """단일 repo 의 PR merge commit 을 since 이후로 추출.

    git log --first-parent <ref> 로 메인 브랜치 직선 history 만 조회 →
    "Merge pull request #N from ..." 패턴을 PR merge 로 인정.
    %b (body) 까지 캡처해서 멀티라인을 record separator(\x1e) 로 안전 분리.

    ref 선택 규칙: origin/<branch> 가 있으면 그것을, 없으면 local <branch> 사용.
    fetch 후 local branch 가 갱신되지 않을 수 있어 항상 remote-tracking ref 를 우선.
    """
    if not repo_path.exists():
        return []
    since_iso = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    fmt = f"tformat:%H{_FLD_SEP}%aI{_FLD_SEP}%an{_FLD_SEP}%s{_FLD_SEP}%b{_REC_SEP}"
    # origin/<branch> 우선 — fetch 직후 최신 merge 를 잡기 위함.
    remote_ref = f"origin/{branch}"
    check = subprocess.run(
        ["git", "-C", str(repo_path), "rev-parse", "--verify", remote_ref],
        capture_output=True, text=True, check=False,
    )
    ref = remote_ref if check.returncode == 0 else branch
    raw = _git(
        repo_path,
        "log",
        f"--since={since_iso}",
        "--first-parent",
        ref,
        f"--pretty={fmt}",
    )
    out: list[DeployEvent] = []
    for rec in raw.split(_REC_SEP):
        rec = rec.strip("\n")
        if not rec.strip():
            continue
        parsed = _parse_record(rec)
        if not parsed:
            continue
        sha, ts, author, subject, body = parsed
        m = PR_MERGE_RE.match(subject)
        if not m:
            continue
        pr_num = int(m.group(1))
        out.append(
            DeployEvent(
                repo=repo_name,
                ts=ts,
                sha=sha,
                pr_number=pr_num,
                branch=branch,
                author=author,
                title=subject,
                body=body,
                description=_clean_description(body),
            )
        )
    return out


def ensure_table(con: duckdb.DuckDBPyConnection) -> None:
    """deploys 테이블 보장. storage/schema.migrate 가 이미 정의하지만,
    독립 호출 케이스(예: tests, 단독 deploys.sync_*)를 위해 idempotent CREATE 유지.
    """
    from .storage.schema import migrate as _migrate
    _migrate(con)


def upsert(con: duckdb.DuckDBPyConnection, events: Iterable[DeployEvent]) -> int:
    # 프로젝트 표준: 모든 ts 는 KST naive datetime. git log %aI 는 +09:00 포함 ISO →
    # KST 로 변환 후 tzinfo 제거하여 DuckDB TIMESTAMP 에 저장.
    from .time_utils import to_kst_naive

    rows = [
        (e.repo, to_kst_naive(e.ts), e.sha, e.pr_number, e.branch, e.author, e.title, e.body, e.description)
        for e in events
    ]
    if not rows:
        return 0
    con.executemany(
        """
        INSERT INTO deploys (repo, ts, sha, pr_number, branch, author, title, body, description)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (repo, sha) DO UPDATE SET
            ts = excluded.ts,
            pr_number = excluded.pr_number,
            branch = excluded.branch,
            author = excluded.author,
            title = excluded.title,
            body = excluded.body,
            description = excluded.description;
        """,
        rows,
    )
    return len(rows)


def run_collect(
    duckdb_path: str | Path,
    repositories_dir: str | Path = "repositories",
    since: datetime | None = None,
    fetch_remote: bool = False,
) -> dict:
    """모든 repo 의 PR merge 를 수집해 DuckDB 에 저장.

    since 미지정 시 30일 전. fetch_remote=True 면 git fetch 로 최신 history 우선 갱신.
    """
    if since is None:
        from datetime import timedelta

        since = datetime.now(timezone.utc) - timedelta(days=30)
    repos_dir = Path(repositories_dir)
    total: dict[str, int] = {}
    all_events: list[DeployEvent] = []
    for repo_name, branch in REPO_BRANCH.items():
        repo_path = repos_dir / repo_name
        if fetch_remote and repo_path.exists():
            _git(repo_path, "fetch", "--quiet", "origin", branch)
        events = collect_repo(repo_path, repo_name, branch, since)
        total[repo_name] = len(events)
        all_events.extend(events)
    con = duckdb.connect(str(duckdb_path))
    try:
        ensure_table(con)
        n = upsert(con, all_events)
    finally:
        con.close()
    return {"since": since.isoformat(), "by_repo": total, "inserted": n}


def load_in_window(
    duckdb_path: str | Path,
    start: datetime,
    end: datetime,
) -> list[dict]:
    """주어진 시간 윈도우 내 모든 배포 이벤트를 dict 리스트로 반환."""
    con = duckdb.connect(str(duckdb_path), read_only=True)
    try:
        ensure_table.__wrapped__ if False else None  # noqa
        # ensure_table 은 read_only 모드에선 호출 안 함 (테이블 존재 가정)
        rows = con.execute(
            """
            SELECT repo, ts, sha, pr_number, branch, author, title, body, description
            FROM deploys
            WHERE ts >= ? AND ts <= ?
            ORDER BY ts ASC
            """,
            [start, end],
        ).fetchall()
    except duckdb.CatalogException:
        return []
    finally:
        con.close()
    return [
        {
            "repo": r[0],
            "ts": r[1].replace(tzinfo=timezone.utc) if r[1].tzinfo is None else r[1],
            "sha": r[2],
            "pr_number": r[3],
            "branch": r[4],
            "author": r[5],
            "title": r[6],
            "body": r[7] or "",
            "description": r[8] or "",
        }
        for r in rows
    ]


# ----- panel ↔ repo 매핑 -----

# panel.title 시작 패턴 → repo 매핑 (가장 신뢰도 높은 fallback)
TITLE_PREFIX_TO_REPO = {
    "Order ": "petfriends-backend-order",
    "User ": "petfriends-backend-user",
    "Crm ": "petfriends-backend-crm-worker",
    # Coupon 은 별도 repo 가 아니라 petfriends-backend-order/modules/coupon-api 모듈.
    # 배포(PR)·코드 매칭 모두 order repo 기준 (단 OpenSearch 인덱스는 backend-coupon-service-* 로 별개).
    "Coupon ": "petfriends-backend-order",
    # Node Mobile = petfriends-backend (Node) repo
    "Node Mobile ": "petfriends-backend",
    # 권한 Lambda 패널들 (petfriends-commerce-auth-lambda repo) — title 이 함수명으로 시작
    "token-": "petfriends-commerce-auth-lambda",
    "user-expire": "petfriends-commerce-auth-lambda",
    "전체 권한 람다": "petfriends-commerce-auth-lambda",
}

# series labels(ServiceName/TargetGroup) 에서 repo 추정
_SERVICE_PATTERNS = [
    (re.compile(r"backend-order(-worker)?-prod"), "petfriends-backend-order"),
    (re.compile(r"backend-user(-worker)?-prod"), "petfriends-backend-user"),
    (re.compile(r"backend-crm-worker-prod"), "petfriends-backend-crm-worker"),
    (re.compile(r"backend-braze"), "petfriends-backend-braze"),
    # coupon-api 는 order repo 모듈 → coupon ECS service 도 order repo 로 매핑
    (re.compile(r"backend-coupon"), "petfriends-backend-order"),
    # 권한 Lambda — FunctionName=auth-lambda-prod-token-expire 등
    (re.compile(r"auth-lambda-prod"), "petfriends-commerce-auth-lambda"),
    # Node Mobile — ServiceName/TargetGroup=backend-mobile-prod-*
    (re.compile(r"backend-mobile"), "petfriends-backend"),
]


def infer_repo(panel_title: str, series_labels: list[dict] | None = None) -> str | None:
    """panel 의 repo 를 추정. title 우선, 그다음 labels 의 ServiceName/TargetGroup."""
    if panel_title:
        for prefix, repo in TITLE_PREFIX_TO_REPO.items():
            if panel_title.startswith(prefix):
                return repo
    if series_labels:
        for lbl in series_labels:
            for key in ("ServiceName", "TargetGroup", "FunctionName"):
                v = lbl.get(key) if isinstance(lbl, dict) else None
                if not v:
                    continue
                for pat, repo in _SERVICE_PATTERNS:
                    if pat.search(v):
                        return repo
    return None
