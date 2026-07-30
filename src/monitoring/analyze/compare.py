"""두 윈도우 통계 비교."""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
import pandas as pd


@dataclass
class WindowStats:
    count: int
    mean: float | None
    max: float | None
    min: float | None
    p95: float | None
    stdev: float | None
    sum: float | None

    @classmethod
    def from_values(cls, values: np.ndarray | pd.Series) -> "WindowStats":
        v = np.asarray(values, dtype=float)
        v = v[~np.isnan(v)]
        if v.size == 0:
            return cls(count=0, mean=None, max=None, min=None, p95=None, stdev=None, sum=None)
        return cls(
            count=int(v.size),
            mean=float(v.mean()),
            max=float(v.max()),
            min=float(v.min()),
            p95=float(np.quantile(v, 0.95)),
            stdev=float(v.std(ddof=0)),
            sum=float(v.sum()),
        )

    def to_dict(self) -> dict:
        return {
            "count": self.count,
            "mean": self.mean,
            "max": self.max,
            "min": self.min,
            "p95": self.p95,
            "stdev": self.stdev,
            "sum": self.sum,
        }


def pct_change(cur: float | None, prev: float | None) -> float | None:
    """변화율(%). prev=0 일 때:
    - cur=0   → 0.0
    - cur>0   → inf (위로 발산)
    - cur<0   → -inf (아래로 발산)
    """
    if cur is None or prev is None:
        return None
    if prev == 0:
        if cur == 0:
            return 0.0
        return math.inf if cur > 0 else -math.inf
    return (cur - prev) * 100.0 / abs(prev)


@dataclass
class WindowDiff:
    current: WindowStats
    previous: WindowStats
    mean_pct: float | None = None
    max_pct: float | None = None
    sum_pct: float | None = None
    p95_pct: float | None = None
    abs_diff_mean: float | None = None
    abs_diff_max: float | None = None

    def __post_init__(self):
        c, p = self.current, self.previous
        self.mean_pct = pct_change(c.mean, p.mean)
        self.max_pct = pct_change(c.max, p.max)
        self.sum_pct = pct_change(c.sum, p.sum)
        self.p95_pct = pct_change(c.p95, p.p95)
        if c.mean is not None and p.mean is not None:
            self.abs_diff_mean = c.mean - p.mean
        if c.max is not None and p.max is not None:
            self.abs_diff_max = c.max - p.max

    def to_dict(self) -> dict:
        def _safe(v):
            if isinstance(v, float) and math.isinf(v):
                return "inf" if v > 0 else "-inf"
            return v

        return {
            "current": self.current.to_dict(),
            "previous": self.previous.to_dict(),
            "mean_pct": _safe(self.mean_pct),
            "max_pct": _safe(self.max_pct),
            "sum_pct": _safe(self.sum_pct),
            "p95_pct": _safe(self.p95_pct),
            "abs_diff_mean": _safe(self.abs_diff_mean),
            "abs_diff_max": _safe(self.abs_diff_max),
        }
