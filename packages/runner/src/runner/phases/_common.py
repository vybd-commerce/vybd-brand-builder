"""Shared prompt scaffolding and source-URL grounding for research phases."""

from __future__ import annotations

from collections.abc import Iterable

from runner.context import ProposalDraft, ResearchClaim, RunContext
from runner.search import is_valid_http_url

ROLE = (
    "You are the Vybd Brand Brain, a pragmatic early-stage brand strategist working for a "
    "founder. Ground everything in their brand brief. Never invent facts about the brand; "
    "label assumptions as assumptions. Be concrete and brief. Respect decisions already in the "
    "brief, including rejected suggestions: never re-propose something the founder rejected."
)

PROPOSAL_RULES = (
    "`proposals`: 0-2 suggested additions or sharper versions of brief statements, only when "
    "you have a genuinely better line grounded in the brief and web search evidence. Each is "
    "one sentence in the founder's voice, with a section key, a kind, a short rationale, and "
    "a `source_url` copied verbatim from the provided search sources (never invent a URL). "
    "Empty list is fine if no source supports a proposal."
)


def user_prompt(ctx: RunContext, task: str, *prior: str, extra: str = "") -> str:
    parts = [f"TASK: {task}", f"BRAND: {ctx.brand_name}", "BRAND BRIEF:", ctx.brief]
    if prior:
        parts += ["EARLIER RESEARCH IN THIS RUN:", ctx.prior(*prior)]
    if extra:
        parts.append(extra)
    parts.append("Now do the TASK above, grounded in the brief.")
    return "\n\n".join(parts)


def bullets(items: list[str]) -> str:
    return "\n".join(f"- {i}" for i in items) or "- (none)"


def _canonical_url_map(allowed_urls: Iterable[str]) -> tuple[list[str], dict[str, str]]:
    ordered: list[str] = []
    lookup: dict[str, str] = {}
    for raw in allowed_urls:
        url = str(raw or "").strip()
        if not is_valid_http_url(url):
            continue
        if url not in lookup:
            ordered.append(url)
            lookup[url] = url
        stripped = url.rstrip("/")
        lookup.setdefault(stripped, url)
    return ordered, lookup


def resolve_source_url(
    raw_url: str | None,
    allowed_urls: Iterable[str],
    *,
    allow_fake_fallback: bool = False,
) -> str | None:
    """Return a canonical fetched http(s) URL if `raw_url` is grounded, else None."""
    ordered, lookup = _canonical_url_map(allowed_urls)
    if not ordered:
        return None
    candidate = str(raw_url or "").strip()
    if is_valid_http_url(candidate):
        if candidate in lookup:
            return lookup[candidate]
        stripped = candidate.rstrip("/")
        if stripped in lookup:
            return lookup[stripped]
        return None
    # FakeLLM.build_default emits `"fake <field>: ..."` placeholders; bind them to the first
    # deterministic FakeSearch URL while still rejecting intentionally blank/invalid URLs.
    if allow_fake_fallback and candidate.startswith("fake "):
        return ordered[0]
    return None


def ground_claims(
    ctx: RunContext,
    claims: Iterable[ResearchClaim],
    allowed_urls: Iterable[str],
) -> list[ResearchClaim]:
    """Keep only research claims carrying a valid fetched source URL."""
    ordered, _ = _canonical_url_map(allowed_urls)
    allow_fake = ctx.search.name == "fake"
    kept: list[ResearchClaim] = []
    for cl in claims:
        resolved = resolve_source_url(cl.source_url, ordered, allow_fake_fallback=allow_fake)
        if resolved is None:
            ctx.log("source_dropped", f"dropped uncited claim: {cl.text[:200]}",
                    source_url=cl.source_url)
            continue
        kept.append(cl.model_copy(update={"source_url": resolved}))
    return kept


def ground_proposals(
    ctx: RunContext,
    proposals: Iterable[ProposalDraft],
    extra_urls: Iterable[str] = (),
) -> list[ProposalDraft]:
    """Keep only proposals carrying a valid fetched source URL."""
    allowed = [*extra_urls, *ctx.source_urls()]
    allow_fake = ctx.search.name == "fake"
    kept: list[ProposalDraft] = []
    for p in proposals:
        resolved = resolve_source_url(p.source_url, allowed, allow_fake_fallback=allow_fake)
        if resolved is None:
            ctx.log("source_dropped", f"dropped uncited proposal: {p.text[:200]}",
                    source_url=p.source_url)
            continue
        kept.append(p.model_copy(update={"source_url": resolved}))
    return kept
