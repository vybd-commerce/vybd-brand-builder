"""Live web search & MarketScan checks (`uv run --env-file .env pytest -m live`).

Needs SEARCH_API_KEY (or TAVILY_API_KEY) for live Tavily tests, and LLM_API_KEY for the
live MarketScan competitor test.
"""

from __future__ import annotations

import os

import pytest

from brain.providers import get_llm
from runner.budget import BudgetedLLM, BudgetedSearch, BudgetTracker
from runner.context import RunContext
from runner.phases.market_scan import MarketScan
from runner.phases.understand import Understand
from runner.search import CachedSearch, TavilySearch, is_valid_http_url

pytestmark = pytest.mark.live


def _tavily_key() -> str:
    return (
        os.environ.get("SEARCH_API_KEY")
        or os.environ.get("TAVILY_API_KEY")
        or os.environ.get("TAVILY_KEY")
        or ""
    ).strip()


def test_live_tavily_search_and_cache() -> None:
    key = _tavily_key()
    if not key:
        pytest.skip("SEARCH_API_KEY / TAVILY_API_KEY not set")
    tavily = TavilySearch(api_key=key, max_results=3)
    tracker = BudgetTracker({"max_cost_usd": 0.50})
    search = BudgetedSearch(CachedSearch(tavily), tracker)

    hits = search.query("Indian hot sauce brands USA Brooklyn Delhi")
    assert hits, "Tavily returned no results"
    assert all(is_valid_http_url(h.url) for h in hits)
    assert tracker.spent["searches"] == 1
    assert tracker.spent["search_cost_usd"] > 0

    # Repeat query should hit cache and cost $0
    hits2 = search.query("  indian hot sauce brands usa brooklyn delhi ")
    assert hits2 == hits
    assert tracker.spent["searches"] == 1
    assert tracker.spent["search_cache_hits"] == 1


def test_live_market_scan_sample_brand() -> None:
    key = _tavily_key()
    llm_key = os.environ.get("LLM_API_KEY", "").strip()
    if not key or not llm_key:
        pytest.skip("Need both SEARCH_API_KEY (or TAVILY_API_KEY) and LLM_API_KEY")

    os.environ.setdefault("LLM_PROVIDER", "openai_compat")
    tracker = BudgetTracker({"max_cost_usd": 1.0, "max_steps": 10})
    search = BudgetedSearch(CachedSearch(TavilySearch(api_key=key, max_results=5)), tracker)
    ctx = RunContext(
        run_id="live-test",
        brand_id="live-kanthari",
        brand_name="Kanthari",
        frozen={
            "brief_version": "v1",
            "context_pack": (
                "# Brand brief\n"
                "One-liner: Small-batch hot sauce made with Kerala green chillies and coconut "
                "vinegar, for Indian-American home cooks.\n"
                "Product & Price: One 5oz bottle at $9.\n"
                "Channels: Austin farmers markets, DTC website, Texas Indian grocery stores.\n"
            ),
        },
        brain=None,  # type: ignore[arg-type]
        llm=BudgetedLLM(get_llm("runner"), tracker),
        search=search,
        outputs={},
        spent=lambda: tracker.spent,
    )

    ctx.outputs["understand"] = Understand().run(ctx)
    scan_out = MarketScan().run(ctx)

    assert scan_out.artifacts["competitors"], "Expected named competitors from live search"
    assert all(is_valid_http_url(c["url"]) for c in scan_artifacts_list(scan_out, "competitors"))
    assert all(is_valid_http_url(c["source_url"]) for c in scan_artifacts_list(scan_out, "claims"))
    assert all(is_valid_http_url(p.source_url) for p in scan_out.proposals)
    assert tracker.spent["searches"] >= 1
    assert tracker.spent["search_cost_usd"] > 0


def scan_artifacts_list(out, key: str) -> list[dict]:
    return list(out.artifacts.get(key) or [])
