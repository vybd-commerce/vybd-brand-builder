"""Run budget: wraps every LLM and search call, meters usage/cost, and stops cleanly.

A budget stop is not a failure: the runner skips remaining research phases, still writes the
report, and completes the run with `spent.stopped_by` set.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from brain.providers import LLMProvider, LLMResult, StructuredResult
from brain.providers.base import T
from runner.search import CachedSearch, Search, SearchResult, query_cost_usd

# budget key -> spent key
LIMITS = {
    "max_steps": "steps",
    "max_tokens": "tokens",
    "max_cost_usd": "cost_usd",
    "max_wall_seconds": "wall_seconds",
}


class BudgetExceeded(Exception):
    def __init__(self, limit: str, spent: float, cap: float):
        super().__init__(f"budget limit {limit} reached ({spent:g} >= {cap:g})")
        self.limit = limit


class BudgetTracker:
    def __init__(
        self,
        budget: dict[str, Any],
        spent: dict[str, Any] | None = None,
        *,
        on_change: Callable[[dict[str, Any], LLMResult | None, str], None] | None = None,
        on_search: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.budget = dict(budget or {})
        prev = dict(spent or {})
        self._base_wall = float(prev.get("wall_seconds", 0.0))
        self._t0 = clock()
        self._clock = clock
        self.steps = int(prev.get("steps", 0))
        self.input_tokens = int(prev.get("input_tokens", 0))
        self.output_tokens = int(prev.get("output_tokens", 0))
        self.searches = int(prev.get("searches", 0))
        self.search_cache_hits = int(prev.get("search_cache_hits", 0))
        self.search_cost_usd = float(prev.get("search_cost_usd", 0.0))
        self.cost_usd = float(prev.get("cost_usd", 0.0))
        self.stopped_by: str | None = prev.get("stopped_by")
        self.on_change = on_change
        self.on_search = on_search

    @property
    def spent(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "steps": self.steps,
            "tokens": self.input_tokens + self.output_tokens,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "searches": self.searches,
            "search_cache_hits": self.search_cache_hits,
            "search_cost_usd": round(self.search_cost_usd, 6),
            "cost_usd": round(self.cost_usd, 6),
            "wall_seconds": round(self._base_wall + (self._clock() - self._t0), 2),
        }
        if self.stopped_by:
            out["stopped_by"] = self.stopped_by
        return out

    def check(self) -> None:
        spent = self.spent
        for limit, key in LIMITS.items():
            cap = self.budget.get(limit)
            if cap is not None and spent[key] >= cap:
                self.stopped_by = limit
                raise BudgetExceeded(limit, spent[key], cap)

    def check_search(self, estimated_cost_usd: float = 0.0) -> None:
        """Enforce run limits before an uncached web search call."""
        self.check()
        cap = self.budget.get("max_cost_usd")
        est = max(0.0, float(estimated_cost_usd))
        if cap is not None and est > 0 and (self.cost_usd + est) > cap:
            self.stopped_by = "max_cost_usd"
            raise BudgetExceeded("max_cost_usd", round(self.cost_usd + est, 6), cap)

    def record(self, result: LLMResult, label: str) -> None:
        self.input_tokens += result.input_tokens
        self.output_tokens += result.output_tokens
        self.cost_usd += result.cost_usd
        if self.on_change:
            self.on_change(self.spent, result, label)

    def record_search(
        self,
        query: str,
        *,
        provider: str,
        results: int,
        cost_usd: float,
        cached: bool,
    ) -> None:
        if cached:
            self.search_cache_hits += 1
            charge = 0.0
        else:
            self.searches += 1
            charge = max(0.0, float(cost_usd))
            self.search_cost_usd += charge
            self.cost_usd += charge
        if self.on_search:
            self.on_search(
                self.spent,
                {
                    "query": query,
                    "provider": provider,
                    "results": results,
                    "cached": cached,
                    "cost_usd": round(charge, 6),
                },
            )


class BudgetedLLM(LLMProvider):
    """LLMProvider that checks the budget before each call and records usage after it."""

    def __init__(self, inner: LLMProvider, tracker: BudgetTracker):
        self.inner = inner
        self.tracker = tracker
        self.model = inner.model

    def _start(self) -> None:
        self.tracker.check()
        self.tracker.steps += 1

    def complete(self, system: str, user: str, max_tokens: int = 1024) -> LLMResult:
        self._start()
        r = self.inner.complete(system, user, max_tokens)
        self.tracker.record(r, "complete")
        return r

    def complete_structured(
        self, system: str, user: str, schema: type[T], max_tokens: int = 2048
    ) -> StructuredResult[T]:
        self._start()
        r = self.inner.complete_structured(system, user, schema, max_tokens)
        self.tracker.record(r.raw, f"structured:{schema.__name__}")
        return r


class BudgetedSearch:
    """Search wrapper that checks budget before uncached calls and meters search cost."""

    def __init__(self, inner: Search, tracker: BudgetTracker):
        self.inner = inner
        self.tracker = tracker
        self.name = inner.name
        self.cost_per_query_usd = query_cost_usd(inner)

    def query(self, q: str) -> list[SearchResult]:
        if isinstance(self.inner, CachedSearch) and self.inner.peek(q) is not None:
            hits = self.inner.query(q)
            self.tracker.record_search(
                q, provider=self.name, results=len(hits), cost_usd=0.0, cached=True
            )
            return hits

        est_cost = query_cost_usd(self.inner)
        self.tracker.check_search(est_cost)
        hits = self.inner.query(q)
        actual_cost = float(getattr(self.inner, "last_cost_usd", est_cost))
        self.tracker.record_search(
            q, provider=self.name, results=len(hits), cost_usd=actual_cost, cached=False
        )
        return hits
