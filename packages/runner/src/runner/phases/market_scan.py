from __future__ import annotations

from pydantic import BaseModel, Field

from runner.budget import BudgetedSearch
from runner.context import PhaseOutput, ProposalDraft, ResearchClaim, RunContext
from runner.phases._common import (
    PROPOSAL_RULES,
    ROLE,
    ground_claims,
    ground_proposals,
    resolve_source_url,
    user_prompt,
)

MAX_QUERIES = 4


class Queries(BaseModel):
    queries: list[str] = Field(description="2-4 web searches about competitors and the category")


class Competitor(BaseModel):
    name: str
    note: str = Field(description="How they compare, one sentence")
    url: str = Field(description="Exact http(s) URL from SEARCH RESULTS for this competitor")


class Scan(BaseModel):
    summary: str = Field(description="Category and competitor landscape, 3-6 sentences")
    claims: list[ResearchClaim] = Field(
        description="3-6 factual market or competitor claims, each with an exact source_url "
                    "from SEARCH RESULTS"
    )
    competitors: list[Competitor]
    proposals: list[ProposalDraft]


class MarketScan:
    name = "market_scan"

    def run(self, ctx: RunContext) -> PhaseOutput:
        q = ctx.llm.complete_structured(
            ROLE,
            user_prompt(
                ctx,
                "Write 2-4 web search queries to map this brand's category "
                "and closest competitors.",
                "understand",
            ),
            Queries,
        ).value
        results: list[dict[str, str]] = []
        for query in q.queries[:MAX_QUERIES]:
            hits = ctx.search.query(query)
            if not isinstance(ctx.search, BudgetedSearch):
                ctx.log("search", query, provider=ctx.search.name, results=len(hits))
            results += [h.model_dump() for h in hits]

        allowed_urls = [r["url"] for r in results]
        sources = "\n".join(f"- [{r['title']}]({r['url']}): {r['snippet']}" for r in results)
        scan = ctx.llm.complete_structured(
            ROLE,
            user_prompt(
                ctx,
                "Summarize the competitive landscape using the search results. Every claim in "
                "`claims`, every competitor's `url`, and every proposal's `source_url` MUST use "
                "an exact URL copied verbatim from SEARCH RESULTS (never invent a URL; say so if "
                "results are thin). " + PROPOSAL_RULES,
                "understand",
                extra=f"SEARCH RESULTS ({ctx.search.name}):\n{sources or '(none)'}",
            ),
            Scan,
        ).value

        allow_fake = ctx.search.name == "fake"
        claims = ground_claims(ctx, scan.claims, allowed_urls)
        competitors: list[Competitor] = []
        for c in scan.competitors:
            resolved = resolve_source_url(c.url, allowed_urls, allow_fake_fallback=allow_fake)
            if resolved is None:
                ctx.log("source_dropped", f"dropped uncited competitor: {c.name}",
                        source_url=c.url)
                continue
            competitors.append(c.model_copy(update={"url": resolved}))
        proposals = ground_proposals(ctx, scan.proposals, extra_urls=allowed_urls)

        claims_md = "\n".join(
            f"- {cl.text} ([source]({cl.source_url}))" for cl in claims
        ) or "- (none)"
        comp_md = "\n".join(
            f"- **{c.name}**: {c.note} ([source]({c.url}))" for c in competitors
        ) or "- (none identified)"
        md = f"{scan.summary}\n\n**Key findings**\n{claims_md}\n\n**Competitors**\n{comp_md}"
        if ctx.search.name == "fake":
            md += "\n\n_Note: search used the fake provider; results are placeholders._"
        return PhaseOutput(
            summary_md=md,
            proposals=proposals,
            artifacts={
                "queries": q.queries[:MAX_QUERIES],
                "sources": results,
                "claims": [cl.model_dump() for cl in claims],
                "competitors": [c.model_dump() for c in competitors],
            },
        )
