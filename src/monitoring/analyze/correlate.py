"""원인 후보 추출 (Phase A: 시간 매칭 + 도메인 룰).

흐름:
  1. 이상 시점(anomaly_points)이 있는 시리즈만 추림
  2. 각 이상 시리즈에 대해 도메인 룰의 `when_title` 매칭 시도
  3. 매칭된 룰의 `look_at_titles` 패턴(named group 치환 포함)으로 후보 시리즈 모음
  4. 후보 시리즈의 anomaly_points 중 원 시리즈의 anomaly_point ±N분 안에 있는 것 카운트
  5. 매칭이 있으면 원 시리즈의 `correlated_anomalies` 에 기록
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import yaml


def load_domain_rules(cfg: dict[str, Any]) -> list[dict]:
    rel = (cfg.get("correlation") or {}).get("domain_rules_file", "config/domain_rules.yaml")
    p = Path(rel)
    if not p.is_absolute():
        for c in (Path.cwd() / p, Path(__file__).resolve().parents[3] / p):
            if c.exists():
                p = c
                break
    if not p.exists():
        return []
    with p.open("r", encoding="utf-8") as f:
        doc = yaml.safe_load(f) or {}
    return doc.get("rules", []) or []


def _ts_parse(s: str | datetime) -> datetime:
    if isinstance(s, datetime):
        return s
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _format_pattern(pattern: str, captures: dict[str, str]) -> str:
    """`{service}` 같은 자리표시자를 named-group 캡처값으로 치환."""
    out = pattern
    for k, v in captures.items():
        out = out.replace("{" + k + "}", re.escape(v))
    return out


def apply_correlation(
    series_results: list[dict],
    rules: list[dict],
    *,
    time_window_minutes: int = 10,
) -> None:
    """series_results 의 각 항목에 correlated_anomalies 필드를 in-place 로 채움."""

    # 이상 시점 시리즈만 후보 풀
    anomaly_series = [s for s in series_results if s.get("anomaly_points")]

    # title → list[series] 인덱스
    title_index: dict[str, list[dict]] = {}
    for s in anomaly_series:
        title_index.setdefault(s["title"], []).append(s)
    all_anomaly_titles = list(title_index.keys())

    window_delta = timedelta(minutes=time_window_minutes)

    for s in anomaly_series:
        own_ts = [_ts_parse(p["ts"]) for p in s["anomaly_points"]]
        if not own_ts:
            continue

        matches: list[dict] = []
        for rule in rules:
            when_re = rule.get("when_title")
            if not when_re:
                continue
            try:
                m = re.search(when_re, s["title"], re.IGNORECASE)
            except re.error:
                continue
            if not m:
                continue
            captures = {k: v for k, v in (m.groupdict() or {}).items() if v}

            for look_pat in rule.get("look_at_titles", []) or []:
                resolved = _format_pattern(look_pat, captures)
                try:
                    look_re = re.compile(resolved, re.IGNORECASE)
                except re.error:
                    continue

                for candidate_title in all_anomaly_titles:
                    if candidate_title == s["title"]:
                        continue
                    if not look_re.search(candidate_title):
                        continue
                    for cand in title_index[candidate_title]:
                        # 동일 (panel_id, series_key) 자기자신 방지
                        if cand["panel_id"] == s["panel_id"] and cand["series_key"] == s["series_key"]:
                            continue
                        cand_ts = [_ts_parse(p["ts"]) for p in cand.get("anomaly_points") or []]
                        overlap = 0
                        for ots in own_ts:
                            for cts in cand_ts:
                                if abs(cts - ots) <= window_delta:
                                    overlap += 1
                                    break
                        if overlap > 0:
                            matches.append(
                                {
                                    "rule_id": rule.get("id"),
                                    "rationale": rule.get("rationale"),
                                    "candidate_panel_id": cand["panel_id"],
                                    "candidate_title": cand["title"],
                                    "candidate_series_key": cand["series_key"],
                                    "overlap_count": overlap,
                                    "candidate_severity": cand["severity"],
                                }
                            )

        if matches:
            # 중복 제거 (rule_id, candidate_panel_id, candidate_series_key)
            seen = set()
            uniq = []
            for mch in sorted(matches, key=lambda x: -x["overlap_count"]):
                key = (mch["rule_id"], mch["candidate_panel_id"], mch["candidate_series_key"])
                if key in seen:
                    continue
                seen.add(key)
                uniq.append(mch)
            s["correlated_anomalies"] = uniq
