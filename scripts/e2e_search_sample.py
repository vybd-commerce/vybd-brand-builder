"""Run the 6-phase research pipeline on the sample brand (Kanthari) to verify web search.

Modes:
  --mode mock  (default) Offline run using TavilySearch over mocked HTTP + scripted LLM responses.
               Verifies real-style named competitors, per-query caching, budget cost metering,
               and source URLs on every research claim without Postgres or API keys.
  --mode live  Live run using SEARCH_PROVIDER (Tavily) and LLM_PROVIDER (openai_compat) from env.

Usage:
  uv run python scripts/e2e_search_sample.py --mode mock
  uv run --env-file .env python scripts/e2e_search_sample.py --mode live
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import time
from datetime import UTC, datetime
from typing import Any

import httpx

from brain.providers import get_llm
from brain.providers.fake import FakeLLM
from runner.budget import BudgetedLLM, BudgetedSearch, BudgetTracker
from runner.context import ProposalDraft, ResearchClaim, RunContext
from runner.phases.customer_insight import Hypothesis, Insight
from runner.phases.focus_plan import PlanOut, Week
from runner.phases.market_scan import Competitor, Queries, Scan
from runner.phases.opportunities import Opportunity, OpportunityList
from runner.phases.understand import Understanding
from runner.pipeline import default_pipeline
from runner.search import CachedSearch, TavilySearch, get_search, is_valid_http_url

ROOT = pathlib.Path(__file__).resolve().parents[1]

SAMPLE_BRIEF = "\n".join([
    "# Brand brief (version sample-v1)",
    "Purpose: Brand Brain run: grow this brand",
    "",
    "## One-liner",
    "- Small-batch hot sauce made with Kerala green chillies and coconut vinegar, "
    "for people who cook Indian food at home.",
    "",
    "## Customer",
    "- Indian-American home cooks in their 30s who make dal and sabzi on weeknights "
    "and shop at Patel Brothers and Whole Foods.",
    "",
    "## Problem",
    "- Supermarket hot sauces are sweet or vinegary and taste wrong on Indian food, "
    "so people mix their own chilli paste every time.",
    "",
    "## Current alternative",
    "- Sriracha, or chilli pickle brought back from India. "
    "Sriracha is too sweet; pickle is oily and inconsistent.",
    "",
    "## Positioning",
    "- The only hot sauce made to go on Indian home cooking, not on wings.",
    "",
    "## Product",
    "- One 5oz bottle of green chilli sauce; a red version later.",
    "",
    "## Price",
    "- $9 per 5oz bottle.",
    "",
    "## Channels",
    "- Farmers markets in Austin now, then our own website and Indian grocery stores in Texas.",
    "",
    "## Goals",
    "- Decide between grocery wholesale and direct online sales for the first six months, "
    "and check whether $9 is the right price.",
])


def _build_mock_providers() -> tuple[Any, Any]:
    bd_url = "https://brooklyndelhi.com/collections/hot-sauce"
    dc_url = "https://www.diasporaco.com/collections/all"
    yb_url = "https://www.yellowbirdfoods.com/collections/hot-sauce"
    fbj_url = "https://flybyjing.com/shop/sichuan-chili-crisp/"

    def tavily_handler(req: httpx.Request) -> httpx.Response:
        q = json.loads(req.content)["query"].lower()
        if "texas" in q or "yellowbird" in q:
            results = [
                {
                    "title": "Yellowbird Foods — Austin Small-Batch Hot Sauce",
                    "url": yb_url,
                    "content": (
                        "Austin-founded condiment maker selling organic & agave hot sauces "
                        "at Whole Foods and Texas grocers."
                    ),
                },
                {
                    "title": "Fly By Jing — Sichuan Chili Crisp",
                    "url": fbj_url,
                    "content": (
                        "Specialty Asian chili condiment distributed via DTC and Whole Foods."
                    ),
                },
            ]
        else:
            results = [
                {
                    "title": "Brooklyn Delhi — Indian Hot Sauce & Achaar",
                    "url": bd_url,
                    "content": (
                        "Small-batch Indian condiments including Guntur Sannam and Ghost "
                        "Pepper hot sauces sold at specialty grocers and online."
                    ),
                },
                {
                    "title": "Diaspora Co. — Single-Origin Indian Spices",
                    "url": dc_url,
                    "content": (
                        "Direct-trade Indian spices and chillies focused on heritage flavour "
                        "for modern home cooks."
                    ),
                },
            ]
        return httpx.Response(200, json={"results": results})

    search = TavilySearch(
        api_key="tvly-mock-local",
        client=httpx.Client(transport=httpx.MockTransport(tavily_handler)),
        sleep=lambda _: None,
    )
    llm = FakeLLM(
        model="mock/strategist",
        structured_handlers={
            Understanding: lambda _s, _u: Understanding(
                known=[
                    "Kerala green chilli & coconut vinegar hot sauce for Indian home cooking.",
                    (
                        "Target buyer: Indian-American home cooks shopping at "
                        "Patel Brothers & Whole Foods."
                    ),
                    "Current traction: ~40 bottles/month at Austin farmers markets at $9/5oz.",
                ],
                unknown=[
                    "Wholesale margin viability at $9 MSRP for regional Indian grocers.",
                    "Online repeat purchase rate vs farmers market tasting conversion.",
                ],
                focus=(
                    "Validate $9 pricing against specialty peers and choose DTC vs "
                    "Texas grocery wholesale."
                ),
            ),
            Queries: lambda _s, _u: Queries(
                queries=[
                    "Indian hot sauce brands USA specialty grocery",
                    "Texas small batch hot sauce Whole Foods competitors",
                    "  indian hot sauce brands usa specialty grocery ",  # verifies cache hit
                ]
            ),
            Scan: lambda _s, _u: Scan(
                summary=(
                    "US specialty shelves now carry modern South Asian condiments led by "
                    "Brooklyn Delhi and single-origin spice brands like Diaspora Co., while "
                    "Austin's Yellowbird anchors Texas grocery hot sauces with sweeter profiles."
                ),
                claims=[
                    ResearchClaim(
                        text=(
                            "Brooklyn Delhi distributes small-batch Indian hot sauces and achaar "
                            "across US specialty grocery and DTC."
                        ),
                        source_url=bd_url,
                    ),
                    ResearchClaim(
                        text=(
                            "Diaspora Co. built a direct-trade audience among Indian-American "
                            "home cooks around single-origin Indian chillies."
                        ),
                        source_url=dc_url,
                    ),
                    ResearchClaim(
                        text=(
                            "Yellowbird holds Texas small-batch hot sauce shelf space using "
                            "agave-sweetened recipes rather than savoury Indian flavour profiles."
                        ),
                        source_url=yb_url,
                    ),
                ],
                competitors=[
                    Competitor(
                        name="Brooklyn Delhi",
                        note="Closest direct peer in Indian-inspired hot sauces and achaar.",
                        url=bd_url,
                    ),
                    Competitor(
                        name="Diaspora Co.",
                        note=(
                            "Shares the same Indian-American home-cook audience with "
                            "heritage sourcing."
                        ),
                        url=dc_url,
                    ),
                    Competitor(
                        name="Yellowbird",
                        note="Austin-born hot sauce incumbent in Texas grocery and Whole Foods.",
                        url=yb_url,
                    ),
                ],
                proposals=[
                    ProposalDraft(
                        text=(
                            "Benchmark $9 pricing against Brooklyn Delhi's specialty condiments "
                            "and Yellowbird's Austin grocery lineup."
                        ),
                        section="competitors",
                        kind="fact",
                        rationale=(
                            "Direct US retail benchmarks confirm $9 sits comfortably in the "
                            "specialty tier."
                        ),
                        source_url=bd_url,
                    ),
                ],
            ),
            Insight: lambda _s, _u: Insight(
                hypotheses=[
                    Hypothesis(
                        hypothesis=(
                            "Cooks who already buy Diaspora Co. spices will try an "
                            "unsweetened Kerala green chilli sauce at $9-$11."
                        ),
                        test=(
                            "Run an Austin farmers market A/B price test ($9 vs $11) "
                            "over two weekends."
                        ),
                    )
                ],
                objections=["Already use homemade chilli pickle or green chillies at home."],
                summary="Busy weeknight cooks trade up when convenience matches authentic taste.",
                proposals=[
                    ProposalDraft(
                        text=(
                            "Use Fly By Jing's Whole Foods playbook: start with in-store tasting "
                            "demos before expanding SKU count."
                        ),
                        section="channels",
                        kind="hypothesis",
                        rationale=(
                            "Specialty Asian chili condiments convert first-time buyers via "
                            "sampling."
                        ),
                        source_url=fbj_url,
                    ),
                ],
            ),
            OpportunityList: lambda _s, _u: OpportunityList(
                opportunities=[
                    Opportunity(
                        title="Pilot 3 Texas Indian grocers (Patel Brothers & local independents)",
                        rationale=(
                            "Reaches core buyer where they already buy dal and sabzi staples."
                        ),
                        impact=5,
                        confidence=4,
                        effort=2,
                    ),
                    Opportunity(
                        title="DTC 2-pack subscription with dal/sabzi pairing card",
                        rationale="Offsets shipping cost and tests repeat demand online.",
                        impact=4,
                        confidence=4,
                        effort=2,
                    ),
                ]
            ),
            PlanOut: lambda _s, _u: PlanOut(
                top3=[
                    "Pilot 3 Texas Indian grocers",
                    "DTC 2-pack with pairing card",
                    "Weekend tasting demos",
                ],
                why="Proves wholesale pull in Texas before committing to regional distribution.",
                weeks=[
                    Week(
                        week=1,
                        steps=["Audit retail prices at Patel Brothers & Whole Foods Austin"],
                    ),
                    Week(
                        week=2,
                        steps=["Pitch 3 local Indian grocers with 40-bottle/mo sell-through"],
                    ),
                    Week(week=3, steps=["Run weekend in-store tasting demo and track velocity"]),
                    Week(week=4, steps=["Compare grocery reorder rate vs DTC 2-pack conversion"]),
                ],
                proposals=[
                    ProposalDraft(
                        text=(
                            "Lead positioning with unsweetened savoury heat to contrast directly "
                            "with Yellowbird's sweetened sauces."
                        ),
                        section="positioning",
                        kind="idea",
                        rationale="Sharpens shelf contrast against the local Austin leader.",
                        source_url=yb_url,
                    ),
                ],
            ),
        },
    )
    return llm, search


def run_sample(mode: str) -> int:
    t0 = time.monotonic()
    if mode == "mock":
        llm, raw_search = _build_mock_providers()
    else:
        os.environ.setdefault("LLM_PROVIDER", "openai_compat")
        os.environ.setdefault("SEARCH_PROVIDER", "tavily")
        llm = get_llm("runner")
        raw_search = get_search()

    events: list[dict[str, Any]] = []
    tracker = BudgetTracker(
        {"max_cost_usd": 2.0, "max_steps": 20, "max_wall_seconds": 600},
        on_search=lambda _spent, info: events.append({"kind": "search", **info}),
    )
    cache_store: dict[str, list[dict[str, Any]]] = {}
    search = BudgetedSearch(CachedSearch(raw_search, store=cache_store), tracker)

    ctx = RunContext(
        run_id=f"sample-{mode}-{datetime.now(UTC):%Y%m%d%H%M%S}",
        brand_id="sample-kanthari",
        brand_name="Kanthari",
        frozen={"brief_version": "sample-v1", "context_pack": SAMPLE_BRIEF},
        brain=None,  # type: ignore[arg-type]
        llm=BudgetedLLM(llm, tracker),
        search=search,
        outputs={},
        log=lambda kind, msg, **data: events.append({"kind": kind, "message": msg, **data}),
        spent=lambda: tracker.spent,
    )

    for phase in default_pipeline():
        ctx.outputs[phase.name] = phase.run(ctx)

    report = ctx.outputs["report"]
    scan_out = ctx.outputs["market_scan"]
    claims = list(scan_out.artifacts.get("claims") or [])
    competitors = list(scan_out.artifacts.get("competitors") or [])
    proposals = report.proposals

    # Verify acceptance marks
    assert raw_search.name != "fake", "Expected a real search provider (not fake)"
    assert tracker.spent["searches"] >= 1, f"Expected live searches, got {tracker.spent}"
    assert tracker.spent["search_cost_usd"] > 0, f"Expected search cost > 0, got {tracker.spent}"
    assert competitors, "Expected named competitors in market_scan"
    assert all(is_valid_http_url(c["url"]) for c in competitors), competitors
    assert all(is_valid_http_url(c["source_url"]) for c in claims), claims
    assert all(is_valid_http_url(p.source_url) for p in proposals), proposals
    assert "fake provider" not in report.summary_md.lower()

    elapsed = time.monotonic() - t0
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    out_path = ROOT / "evals" / "runs" / f"sample_brand-{mode}-{stamp}.md"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    header = [
        f"# Sample brand search verification ({mode})",
        "",
        f"- provider: `{raw_search.name}` · elapsed: {elapsed:.2f}s",
        f"- spent: `{json.dumps(tracker.spent)}`",
        f"- competitors ({len(competitors)}): "
        + ", ".join(f"{c['name']} ({c['url']})" for c in competitors),
        f"- grounded claims: {len(claims)} · grounded proposals: {len(proposals)}",
        f"- search events: `{json.dumps([e for e in events if e['kind'] == 'search'])}`",
        "",
        "---",
        "",
        report.summary_md,
    ]
    out_path.write_text("\n".join(header), encoding="utf-8")
    print(f"PASSED ({mode}) in {elapsed:.2f}s")
    print(f"  provider:    {raw_search.name}")
    print(f"  spent:       {tracker.spent}")
    print(f"  competitors: {[c['name'] for c in competitors]}")
    print(f"  claims:      {len(claims)} (all with source URLs)")
    print(f"  proposals:   {len(proposals)} (all with source URLs)")
    print(f"  report:      {out_path}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify web search pipeline on sample brand.")
    parser.add_argument("--mode", choices=["mock", "live"], default="mock")
    args = parser.parse_args()
    return run_sample(args.mode)


if __name__ == "__main__":
    sys.exit(main())
