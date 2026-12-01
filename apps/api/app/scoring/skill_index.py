"""Fast "does the user have this skill?" lookup over a large skill catalog.

The scorer and the tracker's skill heatmap both match a JD skill `n`
against the user's catalog terms with the same rule: an exact hit, or a
bidirectional substring hit (`n in t or t in n` for some term `t`, so
"aws" matches "aws ecs" and vice versa). Done naively that is a Python
loop over every catalog term for every JD skill — with thousands of
skills + aliases and thousands of jobs it's millions of comparisons.

SkillTermIndex answers the identical question without the loop:
  * `n in t` for some t  → one C-level substring search of all terms
    joined by NUL (terms are normalized to [a-z0-9 ], so a hit can never
    straddle two terms);
  * `t in n` for some t  → check every substring of `n` whose length is
    a length some term actually has, against the term set (n is a short
    skill name, so that's a few hundred set lookups at most).
Results are memoized per index.
"""
from __future__ import annotations

from typing import Iterable


class SkillTermIndex:
    __slots__ = ("terms", "_joined", "_lengths", "_memo")

    def __init__(self, terms: Iterable[str]):
        self.terms = {t for t in terms if t}
        self._joined = "\x00" + "\x00".join(self.terms) + "\x00"
        self._lengths = sorted({len(t) for t in self.terms})
        self._memo: dict[str, bool] = {}

    def __bool__(self) -> bool:
        return bool(self.terms)

    def matches(self, n: str) -> bool:
        """`n` must already be normalized the same way as the terms."""
        if not n:
            return False
        hit = self._memo.get(n)
        if hit is not None:
            return hit
        hit = n in self.terms or n in self._joined or self._has_term_inside(n)
        self._memo[n] = hit
        return hit

    def _has_term_inside(self, n: str) -> bool:
        size = len(n)
        terms = self.terms
        for length in self._lengths:
            if length > size:
                break
            for i in range(size - length + 1):
                if n[i:i + length] in terms:
                    return True
        return False
