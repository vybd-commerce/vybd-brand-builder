"""Offline unit and mocked end-to-end tests for web search, caching, budget, and source URLs."""

from __future__ import annotations

import json
import pathlib
from typing import Any

import httpx
import pytest

from brain.providers.fake import FakeLLM
from runner.budget import BudgetedLLM, BudgetedSearch, BudgetExceeded, BudgetTracker
from runner.context import ProposalDraft, ResearchClaim, RunContext
from runner.phases.customer_insight import CustomerInsight, Hypothesis, Insight
from runner.phases.focus_plan import PlanOut, Week
from runner.phases.market_scan import Competitor, MarketScan, Queries, Scan
from runner.phases.opportunities import Opportunity, OpportunityList
from runner.phases.understand import Understanding
from runner.pipeline import default_pipeline
from runner.search import (
    CachedSearch,
    FakeSearch,
    SearchError,
    SearchResult,
    TavilySearch,
    get_search,
    is_valid_http_url,
    normalize_query,
)

# ---------- TavilySearch + factory ----------


def test_tavily_search_parses_filters_and_deduplicates() -> None:
    captured: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append(req)
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "Brooklyn Delhi Achaar & Hot Sauce",
                        "url": "https://brooklyndelhi.com/collections/hot-sauce",
                        "content": (
                            "Indian-inspired condiments and hot sauces made in small batches."
                        ),
                    },
                    {
                        "title": "Duplicate URL should be skipped",
                        "url": "https://brooklyndelhi.com/collections/hot-sauce",
                        "content": "Duplicate entry.",
                    },
                    {
                        "title": "Invalid URL should be skipped",
                        "url": "javascript:alert(1)",
                        "content": "Bad URL.",
                    },
                    {
                        "title": "Diaspora Co. Single-Origin Spices",
                        "url": "https://www.diasporaco.com/",
                        "content": "Direct-trade Indian spices and chillies.",
                    },
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    search = TavilySearch(
        api_key="tvly-test-key", max_results=4, client=client, sleep=lambda _: None
    )

    hits = search.query("Indian hot sauce competitors USA")
    assert len(captured) == 1
    req = captured[0]
    assert str(req.url) == "https://api.tavily.com/search"
    assert req.headers["authorization"] == "Bearer tvly-test-key"
    body = json.loads(req.content)
    assert body["query"] == "Indian hot sauce competitors USA"
    assert body["search_depth"] == "basic"
    assert body["max_results"] == 4

    assert len(hits) == 2
    assert hits[0].title == "Brooklyn Delhi Achaar & Hot Sauce"
    assert hits[0].url == "https://brooklyndelhi.com/collections/hot-sauce"
    assert "small batches" in hits[0].snippet
    assert hits[1].url == "https://www.diasporaco.com/"
    assert search.cost_per_query_usd == pytest.approx(0.008)


def test_tavily_retries_transient_errors_and_raises_on_401() -> None:
    calls = {"n": 0}

    def retry_handler(_req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, text="rate limited", headers={"retry-after": "1"})
        if calls["n"] == 2:
            return httpx.Response(503, text="upstream down")
        return httpx.Response(
            200,
            json={"results": [{"title": "Yellowbird", "url": "https://www.yellowbirdfoods.com/",
                               "content": "Texas small-batch hot sauce."}]},
        )

    sleeps: list[float] = []
    client = httpx.Client(transport=httpx.MockTransport(retry_handler))
    search = TavilySearch(api_key="tvly-key", client=client, sleep=sleeps.append)
    hits = search.query("Texas hot sauce")
    assert calls["n"] == 3 and len(hits) == 1 and sleeps

    def auth_fail(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="invalid api key")

    bad_client = httpx.Client(transport=httpx.MockTransport(auth_fail))
    bad_search = TavilySearch(api_key="tvly-bad", client=bad_client, sleep=lambda _: None)
    with pytest.raises(SearchError, match="HTTP 401"):
        bad_search.query("anything")


def test_get_search_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SEARCH_PROVIDER", raising=False)
    assert isinstance(get_search(), FakeSearch)

    monkeypatch.setenv("SEARCH_PROVIDER", "tavily")
    monkeypatch.delenv("SEARCH_API_KEY", raising=False)
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    with pytest.raises(SearchError, match="API key is empty"):
        get_search()

    monkeypatch.setenv("SEARCH_API_KEY", "tvly-abc")
    monkeypatch.setenv("TAVILY_SEARCH_DEPTH", "advanced")
    monkeypatch.setenv("SEARCH_COST_PER_QUERY_USD", "0.02")
    s = get_search()
    assert isinstance(s, TavilySearch)
    assert s.search_depth == "advanced"
    assert s.cost_per_query_usd == pytest.approx(0.02)

    monkeypatch.setenv("SEARCH_PROVIDER", "bogus")
    with pytest.raises(ValueError, match="Unknown SEARCH_PROVIDER"):
        get_search()


# ---------- CachedSearch ----------


class CountingSearch:
    name = "counting"
    cost_per_query_usd = 0.01

    def __init__(self) -> None:
        self.calls: list[str] = []

    def query(self, q: str) -> list[SearchResult]:
        self.calls.append(q)
        return [
            SearchResult(
                title=f"Result for {q}",
                url=f"https://example.org/{len(self.calls)}",
                snippet=f"Snippet for {q}",
            )
        ]


def test_cached_search_normalizes_persists_checkpoint_and_disk_ttl(tmp_path: pathlib.Path) -> None:
    assert normalize_query("  Indian   Hot Sauce  ") == "indian hot sauce"
    assert is_valid_http_url("https://example.com/a")
    assert not is_valid_http_url("ftp://example.com/a")
    assert not is_valid_http_url("not-a-url")

    inner = CountingSearch()
    checkpoint_store: dict[str, list[dict[str, Any]]] = {}
    now_t = [1000.0]

    cached = CachedSearch(
        inner,
        store=checkpoint_store,
        cache_dir=tmp_path,
        ttl_seconds=60.0,
        clock=lambda: now_t[0],
    )
    first = cached.query("Indian Hot Sauce")
    second = cached.query("  indian   hot sauce ")
    assert first == second
    assert len(inner.calls) == 1
    assert cached.misses == 1 and cached.hits == 1 and cached.last_cached is True

    # Simulate worker resume from checkpoint_store alone (no disk needed)
    resumed = CachedSearch(inner, store=dict(checkpoint_store))
    third = resumed.query("INDIAN hot sauce")
    assert third == first
    assert len(inner.calls) == 1
    assert resumed.hits == 1

    # Fresh memory store hits disk cache while within TTL
    from_disk = CachedSearch(
        inner, store={}, cache_dir=tmp_path, ttl_seconds=60.0, clock=lambda: now_t[0]
    )
    fourth = from_disk.query("indian hot sauce")
    assert fourth == first
    assert len(inner.calls) == 1

    # Advance past TTL -> disk cache expires and inner is called again
    now_t[0] += 120.0
    expired = CachedSearch(
        inner, store={}, cache_dir=tmp_path, ttl_seconds=60.0, clock=lambda: now_t[0]
    )
    fifth = expired.query("indian hot sauce")
    assert len(inner.calls) == 2
    assert fifth[0].url == "https://example.org/2"


# ---------- BudgetedSearch ----------


def test_budgeted_search_tracks_cost_cache_hits_and_enforces_cap() -> None:
    inner = CountingSearch()
    inner.cost_per_query_usd = 0.01
    events: list[dict[str, Any]] = []
    tracker = BudgetTracker(
        {"max_cost_usd": 0.015, "max_steps": 10},
        on_search=lambda _spent, info: events.append(info),
    )
    cached = CachedSearch(inner)
    search = BudgetedSearch(cached, tracker)

    # First query: $0.01 charged
    search.query("kerala chilli sauce")
    assert tracker.spent["searches"] == 1
    assert tracker.spent["search_cache_hits"] == 0
    assert tracker.spent["search_cost_usd"] == pytest.approx(0.01)
    assert tracker.spent["cost_usd"] == pytest.approx(0.01)
    assert events[-1]["cached"] is False and events[-1]["cost_usd"] == pytest.approx(0.01)

    # Duplicate query: cache hit, $0.00 charged (allowed even when a live call would exceed cap)
    search.query("  Kerala Chilli Sauce ")
    assert tracker.spent["searches"] == 1
    assert tracker.spent["search_cache_hits"] == 1
    assert tracker.spent["cost_usd"] == pytest.approx(0.01)
    assert events[-1]["cached"] is True and events[-1]["cost_usd"] == 0.0

    # New uncached query: $0.01 + $0.01 = $0.02 > $0.015 -> BudgetExceeded before hitting provider
    with pytest.raises(BudgetExceeded) as exc:
        search.query("brooklyn delhi pricing")
    assert exc.value.limit == "max_cost_usd"
    assert tracker.stopped_by == "max_cost_usd"
    assert len(inner.calls) == 1  # never paid for the blocked query


# ---------- Source URL grounding ----------


def _make_ctx(llm: FakeLLM, search: Any, outputs: dict[str, Any] | None = None) -> RunContext:
    logs: list[tuple[str, str, dict[str, Any]]] = []
    ctx = RunContext(
        run_id="run-test-1",
        brand_id="brand-test-1",
        brand_name="Kanthari",
        frozen={"brief_version": "v1", "context_pack": "# Brand brief\nKerala green chilli sauce."},
        brain=None,  # type: ignore[arg-type]
        llm=llm,
        search=search,
        outputs=outputs if outputs is not None else {},
        log=lambda kind, msg, **data: logs.append((kind, msg, data)),
    )
    ctx._test_logs = logs  # type: ignore[attr-defined]
    return ctx


def test_market_scan_drops_uncited_and_hallucinated_source_urls() -> None:
    real_url = "https://brooklyndelhi.com/collections/hot-sauce"

    class StubRealSearch:
        name = "tavily"
        cost_per_query_usd = 0.008

        def query(self, q: str) -> list[SearchResult]:
            return [
                SearchResult(
                    title="Brooklyn Delhi",
                    url=real_url,
                    snippet="Indian condiments & hot sauce at $10-$12.",
                )
            ]

    llm = FakeLLM(
        structured_handlers={
            Queries: lambda _s, _u: Queries(queries=["Indian hot sauce brands"]),
            Scan: lambda _s, _u: Scan(
                summary="Small-batch Indian condiments compete at $9-$12.",
                claims=[
                    ResearchClaim(
                        text="Brooklyn Delhi sells Indian-inspired hot sauces around $10-$12.",
                        source_url=real_url,
                    ),
                    ResearchClaim(
                        text="Fabricated market size stat with made-up link.",
                        source_url="https://hallucinated.example.com/report",
                    ),
                    ResearchClaim(
                        text="Claim with empty source URL.",
                        source_url="",
                    ),
                ],
                competitors=[
                    Competitor(name="Brooklyn Delhi", note="Achaar & hot sauces", url=real_url),
                    Competitor(
                        name="Ghost Sauce Co",
                        note="Invented competitor",
                        url="https://not-in-search.example.com",
                    ),
                ],
                proposals=[
                    ProposalDraft(
                        text="Brooklyn Delhi sells Indian condiments at $10-$12, anchoring our $9 "
                             "bottle as accessible.",
                        section="competitors",
                        kind="fact",
                        rationale="Grounded in Brooklyn Delhi's store listing.",
                        source_url=real_url,
                    ),
                    ProposalDraft(
                        text="Uncited proposal that should be dropped.",
                        section="price",
                        kind="hypothesis",
                        rationale="No real source.",
                        source_url="https://invented.example.com/nope",
                    ),
                ],
            ),
        }
    )

    ctx = _make_ctx(llm, StubRealSearch())
    out = MarketScan().run(ctx)

    # Only grounded items survive
    assert len(out.artifacts["claims"]) == 1
    assert out.artifacts["claims"][0]["source_url"] == real_url
    assert len(out.artifacts["competitors"]) == 1
    assert out.artifacts["competitors"][0]["name"] == "Brooklyn Delhi"
    assert out.artifacts["competitors"][0]["url"] == real_url
    assert len(out.proposals) == 1
    assert out.proposals[0].source_url == real_url
    assert real_url in out.summary_md
    assert "placeholder" not in out.summary_md.lower()

    dropped = [entry for entry in ctx._test_logs if entry[0] == "source_dropped"]  # type: ignore[attr-defined]
    assert len(dropped) == 4  # 2 claims + 1 competitor + 1 proposal


def test_fake_search_pipeline_attaches_valid_fake_urls_and_rejects_blank() -> None:
    llm = FakeLLM()
    ctx = _make_ctx(llm, FakeSearch())
    scan_out = MarketScan().run(ctx)
    ctx.outputs["market_scan"] = scan_out

    assert scan_out.artifacts["claims"]
    assert all(is_valid_http_url(c["source_url"]) for c in scan_out.artifacts["claims"])
    assert scan_out.proposals
    assert all(is_valid_http_url(p.source_url) for p in scan_out.proposals)
    assert "fake provider" in scan_out.summary_md

    # Downstream phase still drops intentionally invalid URLs even under FakeSearch
    bad_llm = FakeLLM(
        structured_handlers={
            Insight: lambda _s, _u: Insight(
                hypotheses=[Hypothesis(hypothesis="H1", test="T1")],
                objections=["Too spicy"],
                summary="Summary",
                proposals=[
                    ProposalDraft(
                        text="Bad uncited proposal",
                        section="customer",
                        kind="hypothesis",
                        rationale="No source",
                        source_url="https://not-fetched.example.com",
                    )
                ],
            )
        }
    )
    ctx.llm = bad_llm
    insight_out = CustomerInsight().run(ctx)
    assert insight_out.proposals == []


# ---------- Full mocked E2E sample brand run (Kanthari) ----------


def test_mocked_e2e_sample_brand_produces_named_real_competitors_cached_and_sourced() -> None:
    """Runs all 6 runner phases on Kanthari with mocked Tavily HTTP + BudgetedSearch."""
    tavily_calls: list[str] = []

    fixtures = {
        "indian hot sauce": [
            {
                "title": "Brooklyn Delhi — Indian Condiments & Hot Sauce",
                "url": "https://brooklyndelhi.com/collections/hot-sauce",
                "content": "Brooklyn Delhi crafts Indian-inspired hot sauces and achaar in the US.",
            },
            {
                "title": "Diaspora Co. — Single-Origin Indian Spices",
                "url": "https://www.diasporaco.com/collections/all",
                "content": "Direct-trade single-origin Indian chillies and spices for home cooks.",
            },
        ],
        "texas small batch hot sauce": [
            {
                "title": "Yellowbird Foods — Austin Small-Batch Hot Sauce",
                "url": "https://www.yellowbirdfoods.com/collections/hot-sauce",
                "content": (
                    "Austin-based condiment brand selling agave-sweetened hot sauces nationwide."
                ),
            },
            {
                "title": "Fly By Jing — Sichuan Chili Crisp",
                "url": "https://flybyjing.com/shop/sichuan-chili-crisp/",
                "content": "Premium Asian specialty chili condiment sold DTC and at Whole Foods.",
            },
        ],
    }

    def tavily_handler(req: httpx.Request) -> httpx.Response:
        q = json.loads(req.content)["query"]
        tavily_calls.append(q)
        ql = q.lower()
        if "texas" in ql or "yellowbird" in ql:
            items = fixtures["texas small batch hot sauce"]
        else:
            items = fixtures["indian hot sauce"]
        return httpx.Response(200, json={"results": items})

    tavily = TavilySearch(
        api_key="tvly-mock",
        client=httpx.Client(transport=httpx.MockTransport(tavily_handler)),
        sleep=lambda _: None,
    )
    tracker = BudgetTracker({"max_cost_usd": 1.0, "max_steps": 20})
    search_store: dict[str, list[dict[str, Any]]] = {}
    cached_search = CachedSearch(tavily, store=search_store)
    budgeted_search = BudgetedSearch(cached_search, tracker)

    bd_url = "https://brooklyndelhi.com/collections/hot-sauce"
    dc_url = "https://www.diasporaco.com/collections/all"
    yb_url = "https://www.yellowbirdfoods.com/collections/hot-sauce"
    fbj_url = "https://flybyjing.com/shop/sichuan-chili-crisp/"

    llm = FakeLLM(
        structured_handlers={
            Understanding: lambda _s, _u: Understanding(
                known=["Kerala green chilli hot sauce at $9/5oz for Indian-American home cooks."],
                unknown=["Whether DTC or Texas grocery wholesale converts faster."],
                focus="Validate $9 positioning and pick DTC vs grocery wholesale for 6 months.",
            ),
            Queries: lambda _s, _u: Queries(
                queries=[
                    "Indian hot sauce brands USA",
                    "Texas small batch hot sauce Whole Foods",
                    "  indian   hot sauce brands usa ",  # intentional duplicate to test cache hit
                ]
            ),
            Scan: lambda _s, _u: Scan(
                summary="Indian condiment peers like Brooklyn Delhi and Diaspora Co. anchor "
                        "specialty pricing while Austin's Yellowbird leads Texas grocery shelves.",
                claims=[
                    ResearchClaim(
                        text="Brooklyn Delhi positions Indian-inspired hot sauces and achaar "
                             "in US specialty retail.",
                        source_url=bd_url,
                    ),
                    ResearchClaim(
                        text="Diaspora Co. wins Indian-American home cooks via single-origin "
                             "sourcing storytelling.",
                        source_url=dc_url,
                    ),
                    ResearchClaim(
                        text="Yellowbird owns Texas small-batch hot sauce distribution but uses "
                             "sweetened profiles.",
                        source_url=yb_url,
                    ),
                ],
                competitors=[
                    Competitor(
                        name="Brooklyn Delhi",
                        note="Closest Indian-inspired condiment peer in US specialty retail.",
                        url=bd_url,
                    ),
                    Competitor(
                        name="Diaspora Co.",
                        note="Strong cultural credibility with single-origin Indian chillies.",
                        url=dc_url,
                    ),
                    Competitor(
                        name="Yellowbird",
                        note="Austin-born hot sauce with national Whole Foods presence.",
                        url=yb_url,
                    ),
                ],
                proposals=[
                    ProposalDraft(
                        text="Position Kanthari explicitly as unsweetened Kerala heat vs "
                             "sweetened Texas hot sauces like Yellowbird.",
                        section="positioning",
                        kind="idea",
                        rationale="Differentiates directly against Austin shelf leader Yellowbird.",
                        source_url=yb_url,
                    ),
                ],
            ),
            Insight: lambda _s, _u: Insight(
                hypotheses=[
                    Hypothesis(
                        hypothesis="Home cooks buying Diaspora Co. spices will pay $9 for an "
                                   "authentic unsweetened green chilli sauce.",
                        test=(
                            "Run a 2-week Austin farmers market tasting table "
                            "comparing $9 vs $11."
                        ),
                    )
                ],
                objections=["Already have homemade chilli pickle at home."],
                summary="Target cooks value convenience without sacrificing authentic flavour.",
                proposals=[
                    ProposalDraft(
                        text="Test Whole Foods and specialty retail parity with Fly By Jing's "
                             "premium Asian condiment tier.",
                        section="channels",
                        kind="hypothesis",
                        rationale="Fly By Jing proves specialty chili condiments convert in "
                                  "Whole Foods.",
                        source_url=fbj_url,
                    )
                ],
            ),
            OpportunityList: lambda _s, _u: OpportunityList(
                opportunities=[
                    Opportunity(
                        title="Texas Indian grocery pilot (Patel Brothers)",
                        rationale="Matches existing customer shopping habits.",
                        impact=5,
                        confidence=4,
                        effort=2,
                    ),
                    Opportunity(
                        title="Direct-to-consumer bundle with tasting notes",
                        rationale="Builds repeat online margin.",
                        impact=4,
                        confidence=4,
                        effort=2,
                    ),
                ]
            ),
            PlanOut: lambda _s, _u: PlanOut(
                top3=["Texas Indian grocery pilot (Patel Brothers)", "Direct-to-consumer bundle"],
                why="Proves repeat demand in Austin before scaling wholesale.",
                weeks=[
                    Week(
                        week=1,
                        steps=["Pitch 3 Texas Indian grocers with market sell-through"],
                    )
                ],
                proposals=[
                    ProposalDraft(
                        text="Lead with Brooklyn Delhi-style sampling demos at Texas grocers.",
                        section="goals",
                        kind="idea",
                        rationale=(
                            "In-store tasting drives first-bottle trial for specialty sauces."
                        ),
                        source_url=bd_url,
                    )
                ],
            ),
        }
    )

    ctx = RunContext(
        run_id="run-kanthari-e2e",
        brand_id="brand-kanthari",
        brand_name="Kanthari",
        frozen={
            "brief_version": "v1",
            "context_pack": (
                "# Brand brief\nSmall-batch hot sauce made with Kerala green chillies and coconut "
                "vinegar for Indian-American home cooks. 5oz bottle at $9."
            ),
        },
        brain=None,  # type: ignore[arg-type]
        llm=BudgetedLLM(llm, tracker),
        search=budgeted_search,
        outputs={},
        spent=lambda: tracker.spent,
    )

    for phase in default_pipeline():
        ctx.outputs[phase.name] = phase.run(ctx)

    report = ctx.outputs["report"]
    # 1. Real Tavily adapter called only twice (3rd query hit per-query cache)
    assert len(tavily_calls) == 2
    assert tracker.spent["searches"] == 2
    assert tracker.spent["search_cache_hits"] == 1
    assert tracker.spent["search_cost_usd"] == pytest.approx(0.016)
    assert tracker.spent["cost_usd"] == pytest.approx(0.016)
    assert len(search_store) == 2

    # 2. Every research claim, competitor, and proposal carries a valid fetched source URL
    fetched_urls = {bd_url, dc_url, yb_url, fbj_url}
    scan_artifacts = ctx.outputs["market_scan"].artifacts
    assert scan_artifacts["claims"]
    assert all(c["source_url"] in fetched_urls for c in scan_artifacts["claims"])
    assert scan_artifacts["competitors"]
    assert all(c["url"] in fetched_urls for c in scan_artifacts["competitors"])
    assert len(report.proposals) == 3
    assert all(p.source_url in fetched_urls for p in report.proposals)

    # 3. Named real competitors appear in final report with no fake disclaimer
    assert "Brooklyn Delhi" in report.summary_md
    assert "Diaspora Co." in report.summary_md
    assert "Yellowbird" in report.summary_md
    assert "fake provider" not in report.summary_md.lower()
    for p in report.proposals:
        assert p.source_url in report.summary_md
