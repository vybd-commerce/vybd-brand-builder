"""Simulated storage tests for Worker persistence (no Postgres required).

Exercises Worker.execute() and Worker._finish() end-to-end against an in-memory Run/RunEvent
and BrandBrain store:
  - Run.spent (searches, search_cache_hits, search_cost_usd, cost_usd)
  - RunEvent persistence (kind="search" with cost_usd + cached flag)
  - Run.checkpoint["search_cache"] saved on completion, budget stop, and failure
  - Crash-and-resume rehydrating checkpoint["search_cache"] into a fresh Worker
  - Proposal persistence with source URLs preserved in rationale + idempotency
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import pytest

from brain.providers.fake import FakeLLM
from brain.types import Claim, Evidence, Proposal
from runner.context import PhaseOutput, ProposalDraft, ResearchClaim, RunContext
from runner.phases.customer_insight import Hypothesis, Insight
from runner.phases.focus_plan import PlanOut, Week
from runner.phases.market_scan import Competitor, MarketScan, Queries, Scan
from runner.phases.opportunities import Opportunity, OpportunityList
from runner.phases.understand import Understanding
from runner.pipeline import default_pipeline
from runner.search import SearchResult, is_valid_http_url
from runner.worker import Worker
from server.models import Brand, Run, RunEvent


class InMemoryBrain:
    """Minimal BrandBrain double storing proposals and accepted claims in memory."""

    def __init__(self) -> None:
        self.proposals: list[Proposal] = []
        self.claims: list[Claim] = []

    def propose(
        self,
        brand_id: str,
        text: str,
        *,
        section: str,
        kind: str,
        rationale: str,
        origin: str,
        origin_ref: str | None = None,
    ) -> Proposal:
        p = Proposal(
            id=str(uuid.uuid4()),
            brand_id=brand_id,
            text=text.strip(),
            section=section,
            kind=kind,  # type: ignore[arg-type]
            rationale=rationale,
            origin=origin,
            origin_ref=origin_ref,
            status="pending",
            created_at=datetime.now(UTC),
        )
        self.proposals.append(p)
        return p

    def list_proposals(self, brand_id: str, status: str | None = "pending") -> list[Proposal]:
        return [
            p
            for p in self.proposals
            if p.brand_id == brand_id and (status is None or p.status == status)
        ]

    def accept_proposal(self, brand_id: str, proposal_id: str, by: str) -> Claim:
        for i, p in enumerate(self.proposals):
            if p.brand_id == brand_id and p.id == proposal_id and p.status == "pending":
                now = datetime.now(UTC)
                c = Claim(
                    id=str(uuid.uuid4()),
                    brand_id=brand_id,
                    text=p.text,
                    section=p.section,
                    kind=p.kind,
                    status="accepted",
                    authority="user_approved",
                    confidence=1.0,
                    created_at=now,
                    updated_at=now,
                    evidence=[Evidence(raw_input_id=p.id, excerpt=p.rationale)],
                )
                self.claims.append(c)
                self.proposals[i] = p.model_copy(
                    update={
                        "status": "accepted",
                        "decided_by": by,
                        "decided_at": now,
                        "resulting_claim_id": c.id,
                    }
                )
                return c
        raise KeyError(proposal_id)


class InMemoryDB:
    """Holds Run, Brand, and RunEvent objects in memory for SimulatedWorker."""

    def __init__(self) -> None:
        self.brands: dict[uuid.UUID, Brand] = {}
        self.runs: dict[uuid.UUID, Run] = {}
        self.events: list[RunEvent] = []

    def add_run(self, *, budget: dict[str, Any], brand_name: str = "Kanthari") -> uuid.UUID:
        owner_id = uuid.uuid4()
        brand = Brand(id=uuid.uuid4(), owner_id=owner_id, name=brand_name)
        run = Run(
            id=uuid.uuid4(),
            brand_id=brand.id,
            requested_by=owner_id,
            status="running",
            budget=dict(budget),
            spent={},
            checkpoint={
                "frozen": {
                    "brief_version": "v1",
                    "context_pack": "# Brand brief\nKerala green chilli hot sauce at $9.",
                },
                "completed_phases": [],
                "outputs": {},
            },
        )
        self.brands[brand.id] = brand
        self.runs[run.id] = run
        return run.id

    def session_factory(self):
        db = self

        class _Session:
            def get(self, model: type, key: uuid.UUID):
                if model is Run:
                    return db.runs.get(key)
                if model is Brand:
                    return db.brands.get(key)
                return None

        @contextmanager
        def _ctx():
            yield _Session()

        return _ctx


class SimulatedWorker(Worker):
    """Worker wired to InMemoryDB instead of Postgres; execute() and _finish() run unmodified."""

    def __init__(self, db: InMemoryDB, **kwargs: Any) -> None:
        self._db = db
        super().__init__(
            session_factory=db.session_factory(),  # type: ignore[arg-type]
            heartbeat_seconds=3600,
            **kwargs,
        )

    def _event(
        self,
        run_id: uuid.UUID,
        kind: str,
        message: str,
        *,
        phase: str | None = None,
        tokens: int = 0,
        cost_usd: float = 0.0,
        **data: Any,
    ) -> None:
        self._db.events.append(
            RunEvent(
                id=uuid.uuid4(),
                run_id=run_id,
                phase=phase,
                kind=kind,
                message=message[:4000],
                data=data,
                tokens=tokens,
                cost_usd=cost_usd,
                created_at=datetime.now(UTC),
            )
        )

    def _update(self, run_id: uuid.UUID, *, only_if_running: bool = True, **values: Any) -> bool:
        run = self._db.runs.get(run_id)
        if run is None or (only_if_running and run.status != "running"):
            return False
        for k, v in values.items():
            setattr(run, k, v)
        return True

    def _status(self, run_id: uuid.UUID) -> str | None:
        run = self._db.runs.get(run_id)
        return run.status if run is not None else None


class CountingTavilyStub:
    name = "tavily"
    cost_per_query_usd = 0.008

    def __init__(self) -> None:
        self.calls: list[str] = []

    def query(self, q: str) -> list[SearchResult]:
        self.calls.append(q)
        return [
            SearchResult(
                title="Brooklyn Delhi",
                url="https://brooklyndelhi.com/collections/hot-sauce",
                snippet="Small-batch Indian condiments & hot sauces.",
            ),
            SearchResult(
                title="Yellowbird Foods",
                url="https://www.yellowbirdfoods.com/collections/hot-sauce",
                snippet="Austin small-batch hot sauces.",
            ),
        ]


def _scripted_llm() -> FakeLLM:
    bd = "https://brooklyndelhi.com/collections/hot-sauce"
    yb = "https://www.yellowbirdfoods.com/collections/hot-sauce"
    return FakeLLM(
        structured_handlers={
            Understanding: lambda _s, _u: Understanding(
                known=["Kerala chilli hot sauce at $9."],
                unknown=["DTC vs grocery mix."],
                focus="Validate competitors and pricing.",
            ),
            Queries: lambda _s, _u: Queries(
                queries=["Indian hot sauce USA", "  indian hot sauce usa "]
            ),
            Scan: lambda _s, _u: Scan(
                summary="Brooklyn Delhi and Yellowbird anchor the specialty shelf.",
                claims=[
                    ResearchClaim(text="Brooklyn Delhi sells Indian hot sauces.", source_url=bd),
                ],
                competitors=[
                    Competitor(name="Brooklyn Delhi", note="Indian condiment peer.", url=bd),
                    Competitor(name="Yellowbird", note="Austin grocery hot sauce.", url=yb),
                ],
                proposals=[
                    ProposalDraft(
                        text="Compare Kanthari directly against Brooklyn Delhi at $9.",
                        section="competitors",
                        kind="fact",
                        rationale="Direct Indian-inspired condiment benchmark.",
                        source_url=bd,
                    )
                ],
            ),
            Insight: lambda _s, _u: Insight(
                hypotheses=[Hypothesis(hypothesis="Home cooks prefer unsweetened heat.", test="T")],
                objections=["Already use chilli pickle."],
                summary="Busy home cooks want authentic convenience.",
                proposals=[
                    ProposalDraft(
                        text="Differentiate from Yellowbird's agave-sweetened sauces.",
                        section="positioning",
                        kind="idea",
                        rationale="Sharp contrast against Austin shelf leader.",
                        source_url=yb,
                    )
                ],
            ),
            OpportunityList: lambda _s, _u: OpportunityList(
                opportunities=[
                    Opportunity(title="Texas grocer pilot", rationale="Core buyer", impact=5,
                                confidence=4, effort=2),
                ]
            ),
            PlanOut: lambda _s, _u: PlanOut(
                top3=["Texas grocer pilot"],
                why="Fastest validation.",
                weeks=[Week(week=1, steps=["Audit local grocers"])],
                proposals=[],
            ),
        }
    )


def test_simulated_worker_stores_cache_costs_events_and_sourced_proposals() -> None:
    db = InMemoryDB()
    brain = InMemoryBrain()
    search = CountingTavilyStub()
    rid = db.add_run(budget={"max_cost_usd": 1.0, "max_steps": 20, "max_wall_seconds": 600})

    worker = SimulatedWorker(db, brain=brain, llm=_scripted_llm(), search=search)
    worker.execute(rid)

    run = db.runs[rid]
    assert run.status == "completed"
    assert run.report_md and "Brooklyn Delhi" in run.report_md
    assert "Yellowbird" in run.report_md

    # Search called once; second duplicate query served from cache at $0
    assert len(search.calls) == 1
    assert run.spent["searches"] == 1
    assert run.spent["search_cache_hits"] == 1
    assert run.spent["search_cost_usd"] == pytest.approx(0.008)
    assert run.spent["cost_usd"] == pytest.approx(0.008)

    # Checkpoint persisted search_cache + completed_phases
    assert run.checkpoint["completed_phases"] == [p.name for p in default_pipeline()]
    assert "tavily:indian hot sauce usa" in run.checkpoint["search_cache"]

    # RunEvents recorded search cost and cache flag
    search_events = [e for e in db.events if e.kind == "search"]
    assert len(search_events) == 2
    assert search_events[0].data["cached"] is False
    assert search_events[0].cost_usd == pytest.approx(0.008)
    assert search_events[1].data["cached"] is True
    assert search_events[1].cost_usd == 0.0

    # Proposals stored in brain with source URLs in rationale, and accept -> Claim works
    stored = brain.list_proposals(str(run.brand_id), status="pending")
    assert len(stored) == 2
    assert all("(Source: https://" in p.rationale for p in stored)
    accepted_claim = brain.accept_proposal(str(run.brand_id), stored[0].id, by="founder-1")
    assert accepted_claim.status == "accepted"
    assert any("https://" in ev.excerpt for ev in accepted_claim.evidence)


def test_simulated_worker_crash_resume_reuses_stored_search_cache() -> None:
    db = InMemoryDB()
    brain = InMemoryBrain()
    search = CountingTavilyStub()
    rid = db.add_run(budget={"max_cost_usd": 1.0, "max_steps": 20, "max_wall_seconds": 600})

    class RequeryAndCrashOnce:
        name = "requery_phase"
        crashed = False

        def run(self, ctx: RunContext) -> PhaseOutput:
            # First run: hits cache populated by market_scan, then simulates a crash!
            hits = ctx.search.query("INDIAN HOT SAUCE USA")
            assert hits and is_valid_http_url(hits[0].url)
            if not self.crashed:
                self.crashed = True
                raise RuntimeError("simulated worker crash")
            return PhaseOutput(summary_md="Recovered using cached search.")

    base = default_pipeline()
    flaky = RequeryAndCrashOnce()
    phases = [base[0], MarketScan(), flaky, base[-1]]

    # First worker crashes during phase 3
    w1 = SimulatedWorker(db, brain=brain, llm=_scripted_llm(), search=search, phases=phases)
    w1.execute(rid)
    run = db.runs[rid]
    assert run.status == "failed"
    assert run.checkpoint["completed_phases"] == ["understand", "market_scan"]
    assert "tavily:indian hot sauce usa" in run.checkpoint["search_cache"]
    assert len(search.calls) == 1

    # Re-queue and resume on a brand-new Worker instance (no shared in-memory state!)
    run.status = "running"
    w2 = SimulatedWorker(db, brain=brain, llm=_scripted_llm(), search=search, phases=phases)
    w2.execute(rid)
    assert run.status == "completed"
    # Fresh worker rehydrated search_cache from checkpoint -> still only 1 network call total!
    assert len(search.calls) == 1
    assert run.spent["searches"] == 1
    assert run.spent["search_cache_hits"] >= 3
    assert run.spent["search_cost_usd"] == pytest.approx(0.008)


def test_simulated_worker_budget_stop_on_search_cost_completes_cleanly() -> None:
    db = InMemoryDB()
    brain = InMemoryBrain()
    search = CountingTavilyStub()
    # Cap below 1 Tavily query ($0.008)
    rid = db.add_run(budget={"max_cost_usd": 0.005, "max_steps": 20, "max_wall_seconds": 600})

    worker = SimulatedWorker(db, brain=brain, llm=_scripted_llm(), search=search)
    worker.execute(rid)

    run = db.runs[rid]
    assert run.status == "completed"
    assert run.spent["stopped_by"] == "max_cost_usd"
    assert len(search.calls) == 0  # blocked before spending
    assert "Stopped early" in (run.report_md or "")
    assert any(e.kind == "budget_stop" for e in db.events)
