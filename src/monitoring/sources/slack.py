"""Slack read-only 클라이언트 — 이슈 추적·배포 상황 확인용.

목적:
  모니터링 회고 시 Slack 채널의 배포/CI 봇 알림과 사람들이 남긴 이슈 관련
  메시지를 함께 끌어와, 메트릭 spike·5xx·ERROR 와 시간축으로 대조하기 위함.
  예) "CPU 100% 가 배포 봇 메시지(PR #1234 deploy) 직후였나?"

🚨 절대 원칙 — READ-ONLY
  이 모듈은 **읽기 전용**이다. 메시지 전송/수정/삭제(chat.postMessage 등),
  채널 가입/탈퇴, reaction 추가 등 **write 동작은 일절 구현하지 않는다.**
  WebClient 를 쓰더라도 호출하는 메서드는 conversations.* / search.* 의
  조회 계열로만 한정한다. (필요 OAuth scope: channels:history, groups:history,
  channels:read, groups:read — 전부 read scope)

인증:
  - 환경변수 SLACK_BOT_TOKEN (xoxb-...) 또는 SLACK_USER_TOKEN (xoxp-...)
  - search.messages 는 user token(xoxp) 에서만 동작. bot token 은 history 만 가능.

의존성:
  slack_sdk (pyproject.toml). 미설치/미연동 시에도 import 는 안전하게 통과하고
  실제 호출 시점에 SlackError 로 명확히 알린다 (OpenSearch 모듈과 동일한 graceful 정책).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


class SlackError(RuntimeError):
    pass


@dataclass
class SlackMessage:
    """Slack 메시지 1건 (조회 결과)."""

    ts: datetime                       # KST naive (프로젝트 표준)
    raw_ts: str                        # 원본 Slack ts ("1700000000.123456") — thread/permalink 용
    channel_id: str
    user: str | None                   # 사람 user id (U...) — 없으면 None
    bot_id: str | None                 # 봇 메시지면 봇 id (B...) — 배포/CI 봇 식별용
    username: str | None               # 봇이 표시한 이름 (예: "GitHub", "Deploy")
    text: str
    subtype: str | None                # bot_message / channel_join 등
    fields: dict[str, Any] = field(default_factory=dict)  # 원본 payload (attachments/blocks 포함)

    @property
    def is_bot(self) -> bool:
        return self.bot_id is not None or self.subtype == "bot_message"


def _slack_ts_to_kst(raw_ts: str) -> datetime:
    """Slack ts ("1700000000.123456", epoch seconds) → KST naive datetime."""
    from datetime import timezone

    from ..time_utils import to_kst_naive

    epoch = float(raw_ts)
    return to_kst_naive(datetime.fromtimestamp(epoch, tz=timezone.utc))


def _kst_to_slack_ts(dt: datetime) -> str:
    """KST(naive or aware) datetime → Slack oldest/latest 파라미터용 epoch seconds 문자열."""
    from datetime import timezone

    from ..time_utils import KST

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KST)
    return f"{dt.astimezone(timezone.utc).timestamp():.6f}"


class SlackClient:
    """Slack Web API read-only wrapper.

    write 메서드(post/update/delete/join/react)는 의도적으로 미구현.
    """

    def __init__(self, token: str, *, timeout: int = 15):
        if not token:
            raise SlackError("Slack token 미지정 (SLACK_BOT_TOKEN / SLACK_USER_TOKEN)")
        try:
            from slack_sdk import WebClient
        except ImportError as e:  # pragma: no cover - 환경 의존
            raise SlackError(
                "slack_sdk 미설치 — `uv add slack_sdk` 후 재시도하세요."
            ) from e
        self._token = token
        self._client = WebClient(token=token, timeout=timeout)

    @classmethod
    def from_env(cls) -> "SlackClient":
        token = os.environ.get("SLACK_BOT_TOKEN") or os.environ.get("SLACK_USER_TOKEN") or ""
        return cls(token=token)

    @property
    def is_user_token(self) -> bool:
        """search.messages 가능 여부 (user token=xoxp 만 지원)."""
        return self._token.startswith("xoxp-")

    # ── 채널 목록 (ID 확인용) ──────────────────────────────────────────────
    def list_channels(
        self,
        *,
        types: str = "public_channel,private_channel",
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """워크스페이스 채널 목록 — settings.yaml 에 넣을 channel ID 확인용.

        반환: [{"id": "C...", "name": "deploy-alerts", "is_private": bool}, ...]
        """
        try:
            from slack_sdk.errors import SlackApiError
        except ImportError as e:  # pragma: no cover
            raise SlackError("slack_sdk 미설치") from e
        out: list[dict[str, Any]] = []
        cursor: str | None = None
        try:
            while True:
                resp = self._client.conversations_list(
                    types=types,
                    limit=limit,
                    exclude_archived=True,
                    cursor=cursor,
                )
                for ch in resp.get("channels", []):
                    out.append(
                        {
                            "id": ch.get("id"),
                            "name": ch.get("name"),
                            "is_private": ch.get("is_private", False),
                        }
                    )
                cursor = (resp.get("response_metadata") or {}).get("next_cursor") or ""
                if not cursor:
                    break
        except SlackApiError as e:  # type: ignore[name-defined]
            raise SlackError(f"conversations.list 실패: {e.response.get('error')}") from e
        return out

    # ── 채널 메시지 히스토리 ───────────────────────────────────────────────
    def fetch_channel_history(
        self,
        *,
        channel_id: str,
        start: datetime,
        end: datetime,
        limit: int = 200,
        max_pages: int = 5,
    ) -> list[SlackMessage]:
        """conversations.history — 한 채널의 [start, end] 구간 메시지.

        시간 윈도우는 KST datetime 으로 받아 Slack epoch 으로 변환.
        페이지네이션은 max_pages 로 상한 (안전장치). 봇/사람 메시지 모두 포함.
        """
        try:
            from slack_sdk.errors import SlackApiError
        except ImportError as e:  # pragma: no cover
            raise SlackError("slack_sdk 미설치") from e
        oldest = _kst_to_slack_ts(start)
        latest = _kst_to_slack_ts(end)
        out: list[SlackMessage] = []
        cursor: str | None = None
        pages = 0
        try:
            while pages < max_pages:
                resp = self._client.conversations_history(
                    channel=channel_id,
                    oldest=oldest,
                    latest=latest,
                    limit=limit,
                    inclusive=True,
                    cursor=cursor,
                )
                for m in resp.get("messages", []):
                    out.append(self._to_message(m, channel_id))
                pages += 1
                if not resp.get("has_more"):
                    break
                cursor = (resp.get("response_metadata") or {}).get("next_cursor") or ""
                if not cursor:
                    break
        except SlackApiError as e:  # type: ignore[name-defined]
            err = e.response.get("error")
            if err == "not_in_channel":
                raise SlackError(
                    f"봇이 채널({channel_id})에 미초대 — Slack 에서 봇을 채널에 /invite 하세요."
                ) from e
            raise SlackError(f"conversations.history 실패: {err}") from e
        out.sort(key=lambda x: x.ts)
        return out

    def fetch_bot_alerts(
        self,
        *,
        channel_id: str,
        start: datetime,
        end: datetime,
        username_filter: list[str] | None = None,
        limit: int = 200,
        max_pages: int = 5,
    ) -> list[SlackMessage]:
        """배포/CI 봇 알림만 추려서 반환.

        fetch_channel_history 결과에서 is_bot 인 것만 필터.
        username_filter 주어지면 봇 표시이름에 그 키워드가 포함된 것만
        (예: ["GitHub", "Deploy", "CircleCI", "Argo"]). 대소문자 무시.
        """
        msgs = self.fetch_channel_history(
            channel_id=channel_id,
            start=start,
            end=end,
            limit=limit,
            max_pages=max_pages,
        )
        bots = [m for m in msgs if m.is_bot]
        if username_filter:
            keys = [k.lower() for k in username_filter]
            bots = [
                m
                for m in bots
                if m.username and any(k in m.username.lower() for k in keys)
            ]
        return bots

    # ── 검색 (user token 전용) ─────────────────────────────────────────────
    def search_messages(
        self,
        *,
        query: str,
        count: int = 50,
    ) -> list[SlackMessage]:
        """search.messages — 키워드로 워크스페이스 전체 검색.

        ⚠️ user token(xoxp) 에서만 동작. bot token 이면 SlackError.
        이슈 키워드(예: "OrderController 500", "HikariPool") 추적용.
        """
        if not self.is_user_token:
            raise SlackError(
                "search.messages 는 user token(xoxp-) 필요. "
                "SLACK_USER_TOKEN 을 설정하거나 채널 history 만 사용하세요."
            )
        try:
            from slack_sdk.errors import SlackApiError
        except ImportError as e:  # pragma: no cover
            raise SlackError("slack_sdk 미설치") from e
        out: list[SlackMessage] = []
        try:
            resp = self._client.search_messages(query=query, count=count)
            matches = ((resp.get("messages") or {}).get("matches")) or []
            for m in matches:
                ch = m.get("channel") or {}
                out.append(self._to_message(m, ch.get("id", "")))
        except SlackApiError as e:  # type: ignore[name-defined]
            raise SlackError(f"search.messages 실패: {e.response.get('error')}") from e
        return out

    # ── 내부 변환 ──────────────────────────────────────────────────────────
    @staticmethod
    def _to_message(m: dict[str, Any], channel_id: str) -> SlackMessage:
        raw_ts = str(m.get("ts", "0"))
        try:
            ts = _slack_ts_to_kst(raw_ts)
        except (ValueError, OSError):
            from ..time_utils import kst_now_naive

            ts = kst_now_naive()
        return SlackMessage(
            ts=ts,
            raw_ts=raw_ts,
            channel_id=channel_id,
            user=m.get("user"),
            bot_id=m.get("bot_id"),
            username=m.get("username") or (m.get("bot_profile") or {}).get("name"),
            text=str(m.get("text") or ""),
            subtype=m.get("subtype"),
            fields=m,
        )
