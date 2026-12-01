"""Phase plugin interface (spec §10.3): RunContext in, PhaseOutput out."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from brain import BrandBrain
from brain.providers import LLMProvider
from brain.types import ClaimKind
from runner.search import Search, is_valid_http_url

BriefSectionKey = Literal["one_liner", "customer", "problem", "alternative", "positioning",
                          "product", "price", "channels", "competitors", "goals"]


class ResearchClaim(BaseModel):
    """A factual finding produced by a research phase, backed by a fetched web source URL."""

    text: str = Field(description="One-sentence factual finding grounded in the search results")
    source_url: str = Field(
        description="Exact http(s) URL from the search results supporting this finding"
    )


class ProposalDraft(BaseModel):
    """A suggested change to the brief. Becomes a brain proposal; never a claim directly."""

    text: str = Field(description="The exact statement to add to the brief, one sentence")
    section: BriefSectionKey
    kind: ClaimKind
    rationale: str = Field(
        description="Why, in one or two sentences, citing the brief and search evidence"
    )
    source_url: str = Field(
        description="Exact http(s) URL from the search results supporting this proposal"
    )


class PhaseOutput(BaseModel):
    summary_md: str
    artifacts: dict[str, Any] = Field(default_factory=dict)
    proposals: list[ProposalDraft] = Field(default_factory=list)


@dataclass
class RunContext:
    run_id: str
    brand_id: str
    brand_name: str
    frozen: dict[str, Any]  # brief_version + context_pack snapshot taken at submit time
    brain: BrandBrain
    llm: LLMProvider  # budget-wrapped
    search: Search
    outputs: dict[str, PhaseOutput] = field(default_factory=dict)  # prior phases
    log: Callable[..., None] = lambda kind, message, **data: None
    spent: Callable[[], dict[str, Any]] = dict
    stopped_by: str | None = None

    @property
    def brief(self) -> str:
        return self.frozen.get("context_pack", "")

    def prior(self, *names: str) -> str:
        parts = [f"### {n}\n{self.outputs[n].summary_md}" for n in names if n in self.outputs]
        return "\n\n".join(parts) or "(none)"

    def all_sources(self) -> list[dict[str, str]]:
        """Return deduplicated search results collected by completed phases."""
        seen: set[str] = set()
        out: list[dict[str, str]] = []
        for phase_out in self.outputs.values():
            raw_sources = phase_out.artifacts.get("sources") or []
            if not isinstance(raw_sources, list):
                continue
            for item in raw_sources:
                if not isinstance(item, dict):
                    continue
                url = str(item.get("url") or "").strip()
                if not is_valid_http_url(url) or url in seen:
                    continue
                seen.add(url)
                out.append({
                    "title": str(item.get("title") or url),
                    "url": url,
                    "snippet": str(item.get("snippet") or ""),
                })
        return out

    def source_urls(self) -> list[str]:
        return [s["url"] for s in self.all_sources()]

    def sources_markdown(self, extra_sources: list[dict[str, str]] | None = None) -> str:
        items = list(self.all_sources())
        seen = {s["url"] for s in items}
        for s in extra_sources or []:
            url = str(s.get("url") or "").strip()
            if is_valid_http_url(url) and url not in seen:
                seen.add(url)
                items.append({
                    "title": str(s.get("title") or url),
                    "url": url,
                    "snippet": str(s.get("snippet") or ""),
                })
        return "\n".join(f"- [{s['title']}]({s['url']}): {s['snippet']}" for s in items)


class Phase(Protocol):
    name: str

    def run(self, ctx: RunContext) -> PhaseOutput: ...
