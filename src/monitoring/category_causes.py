"""category_sig → 짧은 추정 원인 한 줄 매핑.

🚨 단일 source of truth = `sources/tempo.py` 의 `CATEGORY_RULES`.
이 파일은 그것에서 자동 파생하므로 새 카테고리 추가 시 **tempo.py 한 곳만** 수정.

(과거 두 dict (`_CATEGORY_PATTERNS` vs `_CAUSES`) 가 분리돼 있어 sync 누락 버그가 반복됐던 것 → 통합)

원칙:
- 1-2 문장. 군더더기 없음.
- 사실 → 가능한 원인 후보 (확정 아님).
- "확인 필요" 같은 가드 표현은 agent 진단 박스 쪽에서 처리.
"""

from __future__ import annotations

from .sources.tempo import CATEGORY_CAUSES as _CAUSES

# 분류되지 않은 메시지용 fallback
_CAUSES_WITH_OTHER: dict[str, str] = {
    **_CAUSES,
    "other": "(분류되지 않음 — 메시지 패턴 매칭 안 됨)",
}


def infer_cause(category_sig: str | None) -> str:
    """category_sig → 짧은 추정 원인. 매칭 없으면 빈 문자열."""
    if not category_sig:
        return ""
    return _CAUSES_WITH_OTHER.get(category_sig, "")


def all_categories() -> list[str]:
    """등록된 카테고리 시그니처 전체 — invariant check 용."""
    return list(_CAUSES_WITH_OTHER.keys())
