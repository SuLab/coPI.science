"""The bake-off and the regression gate against Postgres (spec §10.1, §10.2, §10.4; D43, D65,
X9).

Every model call is faked at ``bakeoff.call_sync`` (the regression gate sends through the same
helper), routed per stage to a function of the model and the user message; normalization and the
evidence lookups are faked too, so nothing leaves the process. Every session shares one
connection whose outer transaction rolls back. Every name below is invented.
"""
import contextlib
import json
import re
import uuid
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import get_settings
from src.landscaping import epochs, ideas
from src.landscaping.eval import bakeoff, regression
from src.landscaping.llm_client import CallResult
from src.landscaping.schemas import GATING_KEYS, KEY_POINT_KEYS
from src.landscaping.scoring import TRIAGE_DIMENSIONS
from src.landscaping.stages import deep, extract
from src.models import AppSetting
from src.models.landscape import (
    LandscapeAssessment,
    LandscapeComparison,
    LandscapeDeep,
    LandscapeDocument,
    LandscapeEpoch,
    LandscapeExpertJudgment,
    LandscapeExtraction,
    LandscapeIdea,
    LandscapeOpportunity,
    LandscapeOpportunityVersion,
    LandscapeRegressionItem,
    LandscapeRegressionRun,
    LandscapeReport,
    LandscapeScreen,
    LandscapeSimilarity,
    LandscapeTriage,
)
from src.services.blackbird_rubric import load_rubric

pytestmark = pytest.mark.integration

HAIKU, SONNET, SONNET_55 = bakeoff.CANDIDATE_MODELS
REFERENCE = bakeoff.REFERENCE_MODEL
#: The rubric on disk's dimensions, which ``epochs.build_snapshot`` stores.
DIMENSION_KEYS = tuple(dim.key for dim in load_rubric().dimensions)
REFUSE = object()
_INDEX = re.compile(r"\bINV(\d+)\b")
_PAIR = re.compile(r"\bpair-(\d+)\b")


@pytest_asyncio.fixture
async def db_factory(engine):
    async with engine.connect() as conn:
        trans = await conn.begin()

        @contextlib.asynccontextmanager
        async def factory():
            session = AsyncSession(
                bind=conn, expire_on_commit=False, join_transaction_mode="create_savepoint"
            )
            try:
                yield session
            finally:
                await session.close()

        try:
            yield factory
        finally:
            if trans.is_active:
                await trans.rollback()


def _user_text(request: dict) -> str:
    content = request["messages"][0]["content"]
    if isinstance(content, list):
        return "\n".join(part.get("text", "") for part in content if isinstance(part, dict))
    return content


class FakeModels:
    """``call_sync`` stand-in: ``routes[stage](model, user)`` gives the reply (a dict sent back
    as JSON, or ``REFUSE`` for a refusal the chain could not serve); ``tokens[model]`` is each
    reply's input-token count, so costs differ by model."""

    def __init__(self) -> None:
        self.routes: dict = {}
        self.tokens: dict[str, int] = {}
        self.calls: list[tuple[str, str, str]] = []

    async def __call__(self, stage, request, *, db_factory, item_ref, skip_models=frozenset(),
                       ledger_stage=None):
        model, user = request["model"], _user_text(request)
        self.calls.append((stage, model, user))
        reply = self.routes[stage](model, user)
        usage = {"input_tokens": self.tokens.get(model, 0), "output_tokens": 0}
        if reply is REFUSE:
            return CallResult(None, "", "refusal", "bio", model, usage, None)
        return CallResult(SimpleNamespace(), json.dumps(reply), "end_turn", None, model, usage,
                          None)

    def stages(self) -> set[str]:
        return {stage for stage, _, _ in self.calls}


@pytest.fixture
def models(monkeypatch):
    fake = FakeModels()
    monkeypatch.setattr(bakeoff, "call_sync", fake)
    return fake


@pytest.fixture
def offline(monkeypatch):
    """Normalization keeps each candidate as written; evidence and S6 records find nothing."""

    async def as_written(idea, *, annotations, criteria):
        return dict(idea)

    async def no_evidence(db, *, targets, disease, agent):
        return {"evidence_summary": {}, "data_flags": {}, "errors": {}}

    async def no_records(db_factory, idea):
        return {}

    monkeypatch.setattr(extract, "_normalized", as_written)
    monkeypatch.setattr(ideas, "evidence_payload", no_evidence)
    monkeypatch.setattr(deep, "_records", no_records)


# --- fixtures in the database --------------------------------------------------------------------


def _quote(i: int) -> str:
    return f"knockdown of INV{i} slowed an invented carcinoma in mice"


async def _epoch(db_factory, *, status="candidate", changed=None, after_now=False) -> uuid.UUID:
    async with db_factory() as db:
        epoch = LandscapeEpoch(
            status=status, components={}, snapshot=epochs.build_snapshot(),
            changed_stages=changed,
        )
        if after_now:
            epoch.created_at = func.clock_timestamp()
        db.add(epoch)
        await db.commit()
        return epoch.id


async def _documents(db_factory, n: int) -> None:
    async with db_factory() as db:
        db.add_all([
            LandscapeDocument(
                kind="work", canonical_external_id=f"doi:10.9999/invented-{uuid.uuid4().hex}",
                title=f"INV{i} in an invented carcinoma", summary_text=f"We show {_quote(i)}.",
                summary_hash=uuid.uuid4().hex, published_on=date(2025 + i % 2, 3, 1),
                document_type="article",
                details={"extra": {"primary_topic": "Invented Oncology"}},
                lab_key=f"lab:invented-{i}", s1_status="eligible",
            )
            for i in range(n)
        ])
        await db.commit()


async def _seed_set(db_factory, items: list[dict]) -> int:
    async with db_factory() as db:
        version = await bakeoff.new_set_version(db, notes="invented test set")
        db.add_all([
            LandscapeRegressionItem(set_version=version, origin=item.pop("origin", "bakeoff"),
                                    **item)
            for item in items
        ])
        await db.commit()
        return version


def _screen_items(n: int, decision: str = "yes") -> list[dict]:
    return [
        {"item_kind": "screen", "item_ref": {"document_id": str(uuid.uuid4()),
                                             "user": f"Title: INV{i} invented"},
         "expected": {"decision": decision}}
        for i in range(n)
    ]


def _index(user: str) -> int:
    return int(_INDEX.search(user).group(1))


def _screen(answer: str):
    return lambda model, user: {"in_scope": answer, "research_kind": [], "reason": "Invented."}


def _extraction(i: int) -> dict:
    return {
        "ideas": [{
            "idea_type": "biology",
            "targets": [{"as_written": f"INV{i}", "kind": "gene", "species": "human",
                         "hgnc_id": f"HGNC:9{i:04d}"}],
            "direction": "inhibit",
            "agent": {"as_written": "", "kind": "other"},
            "disease": {"as_written": "invented carcinoma", "mondo_id": "MONDO:9999999"},
            "stage": "target_validation",
            "evidence_grade": "in_vivo",
            "evidence_summary": f"INV{i} loss slows an invented carcinoma.",
            "target_rubric": [],
            "key_results": [{"claim": "Growth fell.", "quote": _quote(i), "section": "abstract"}],
        }],
        "linked_publications": [],
    }


def _triage(shift: int = 0) -> dict:
    return {
        "gating": {key: "met" for key in GATING_KEYS},
        "scores": {key: 3 + shift for key in TRIAGE_DIMENSIONS},
        "in_therapeutic_scope": True,
        "target_rubric": [],
    }


def _all_agree(fake: FakeModels) -> None:
    fake.routes = {
        "screen": _screen("yes"),
        "extract": lambda model, user: _extraction(_index(user)),
        "triage": lambda model, user: _triage(),
    }


def _verdict() -> dict:
    return {
        "company_or_project": "Invented marsh programme",
        "headline": "Blocking INV1 slows an invented carcinoma",
        "key_points": {key: [f"An invented point on {key}."] for key in KEY_POINT_KEYS},
        "gating": {key: "met" for key in GATING_KEYS},
        "scores": {key: 2 + n % 4 for n, key in enumerate(DIMENSION_KEYS)},
        "recommendation": "conditional",
        "confidence": "Moderate",
    }


async def _report(db_factory, report_id: uuid.UUID) -> dict:
    async with db_factory() as db:
        return (await db.get(LandscapeReport, report_id)).payload


async def _epoch_row(db_factory, epoch_id: uuid.UUID) -> LandscapeEpoch:
    async with db_factory() as db:
        return await db.get(LandscapeEpoch, epoch_id)


# --- the bake-off --------------------------------------------------------------------------------


async def test_cheapest_passing_model_chosen(db_factory, models, offline):
    await _epoch(db_factory)
    await _documents(db_factory, 10)
    _all_agree(models)
    models.routes["screen"] = lambda model, user: {
        "in_scope": "no" if model == HAIKU else "yes", "reason": "Invented."
    }
    models.tokens = {HAIKU: 10, SONNET: 1000, SONNET_55: 100}

    payload = await _report(
        db_factory, await bakeoff.run_bakeoff(db_factory, sample_sizes=(10, 5, 5))
    )

    screen = payload["stages"]["screen"]
    assert screen["candidates"][HAIKU]["passed"] is False
    assert screen["pick"] == SONNET_55 and screen["passed"] is True
    assert payload["stages"]["extract"]["pick"] == HAIKU
    assert payload["stages"]["triage"]["pick"] == HAIKU
    assert payload["recommended_settings"] == {
        "LANDSCAPE_SCREEN_MODEL": SONNET_55,
        "LANDSCAPE_EXTRACT_MODEL": HAIKU,
        "LANDSCAPE_TRIAGE_MODEL": HAIKU,
    }
    assert payload["shortfall"] == []


async def test_bakeoff_writes_no_stage_rows(db_factory, models, offline):
    await _epoch(db_factory)
    await _documents(db_factory, 6)
    _all_agree(models)

    report_id = await bakeoff.run_bakeoff(db_factory, sample_sizes=(6, 3, 3))

    async with db_factory() as db:
        for model in (LandscapeScreen, LandscapeExtraction, LandscapeIdea, LandscapeTriage,
                      LandscapeDeep, LandscapeComparison, LandscapeAssessment):
            assert await db.scalar(select(func.count()).select_from(model)) == 0, model
        version = (await db.get(LandscapeReport, report_id)).payload["regression_set_version"]
        kinds = (
            await db.scalars(
                select(LandscapeRegressionItem.item_kind)
                .where(LandscapeRegressionItem.set_version == version)
            )
        ).all()
    assert sorted(set(kinds)) == ["extract", "screen", "triage"]
    assert kinds.count("screen") == 6
    stages = models.stages()
    assert stages == {"screen", "extract", "triage"}


async def test_no_pass_picks_best_haiku_or_sonnet_and_flags(db_factory, models, offline):
    await _epoch(db_factory)
    await _documents(db_factory, 10)
    _all_agree(models)
    # Each candidate screens out some of what the reference keeps: none reaches recall 0.95.
    misses = {HAIKU: 10, SONNET: 5, SONNET_55: 2}
    models.routes["screen"] = lambda model, user: {
        "in_scope": "no" if model != REFERENCE and _index(user) < misses[model] else "yes",
    }

    payload = await _report(
        db_factory, await bakeoff.run_bakeoff(db_factory, sample_sizes=(10, 5, 5))
    )

    screen = payload["stages"]["screen"]
    assert screen["pick"] == SONNET_55
    assert screen["passed"] is False and screen["shortfall"] is True
    assert payload["shortfall"] == ["screen"]
    assert payload["recommended_settings"]["LANDSCAPE_SCREEN_MODEL"] == SONNET_55


async def test_reference_refusals_excluded_from_agreement(db_factory, models, offline):
    await _epoch(db_factory)
    await _documents(db_factory, 10)
    _all_agree(models)

    def screen(model, user):
        refused = _index(user) < 2
        if model == REFERENCE and refused:
            return REFUSE
        # The candidates screen the two refused documents out: counted, recall would fall.
        return {"in_scope": "no" if refused else "yes"}

    models.routes["screen"] = screen

    report_id = await bakeoff.run_bakeoff(db_factory, sample_sizes=(10, 5, 5))

    payload = await _report(db_factory, report_id)
    stage = payload["stages"]["screen"]
    assert stage["reference_refused"] == 2
    assert all(stage["candidates"][m]["recall"] == 1.0 for m in bakeoff.CANDIDATE_MODELS)
    assert all(stage["candidates"][m]["items"] == 8 for m in bakeoff.CANDIDATE_MODELS)
    async with db_factory() as db:
        seeded = await db.scalar(
            select(func.count()).select_from(LandscapeRegressionItem).where(
                LandscapeRegressionItem.set_version == payload["regression_set_version"],
                LandscapeRegressionItem.item_kind == "screen",
            )
        )
    assert seeded == 8


async def test_s4_repeatability_metric(db_factory, models):
    epoch_id = await _epoch(db_factory)
    async with db_factory() as db:
        for i in range(4):
            idea = LandscapeIdea(
                epoch_id=epoch_id, idea_key=f"biology;INV{i};inhibit;invented", idea_type="biology",
                version_hash=f"v{i}",
            )
            db.add(idea)
            await db.flush()
            db.add(LandscapeTriage(
                idea_id=idea.id, idea_version=f"v{i}", epoch_id=epoch_id, status="done",
                raw={"dossier": f"Dossier of INV{i}"},
            ))
        await db.commit()
    asked: dict[int, int] = {}

    def triage(model, user):
        i = _index(user)
        asked[i] = asked.get(i, 0) + 1
        # The second answer on INV3 moves every score by 2: not within ±1.
        return _triage(shift=2 if i == 3 and asked[i] == 2 else 0)

    models.routes["triage"] = triage

    result = await bakeoff.run_s4_repeatability(db_factory, n=50)

    assert result["ideas"] == 4
    assert result["consistent"] == 3
    assert result["share"] == 0.75
    assert result["model"] == epochs.build_snapshot()["models"]["triage"]
    assert asked == {0: 2, 1: 2, 2: 2, 3: 2}


# --- the regression gate -------------------------------------------------------------------------


async def test_regression_fail_holds_epoch(db_factory, models):
    await _seed_set(db_factory, _screen_items(10))
    epoch_id = await _epoch(db_factory)
    models.routes["screen"] = _screen("no")

    assert await regression.run_regression(db_factory, epoch_id) is False

    epoch = await _epoch_row(db_factory, epoch_id)
    assert epoch.status == "held"
    assert "screen" in epoch.hold_reason
    async with db_factory() as db:
        run = await db.get(LandscapeRegressionRun, epoch.regression_run_id)
    assert run.status == "failed"
    assert run.results["stages"]["screen"]["passed"] is False


async def test_regression_pass_allows_activation(db_factory, models):
    await _seed_set(db_factory, _screen_items(10))
    epoch_id = await _epoch(db_factory, changed=["screen"])
    models.routes["screen"] = _screen("yes")

    assert await regression.run_regression(db_factory, epoch_id) is True
    assert (await _epoch_row(db_factory, epoch_id)).status == "candidate"

    async def no_hook(db, old_id, new_id):
        return None

    async with db_factory() as db:
        await epochs.activate(db, epoch_id, on_activate=no_hook)
    assert (await _epoch_row(db_factory, epoch_id)).status == "active"


def _pair_items(n: int) -> list[dict]:
    return [
        {"item_kind": "pair", "origin": "frozen",
         "item_ref": {"first": f"pair-{i} first", "second": f"pair-{i} second"},
         "expected": {"winner": "A"}}
        for i in range(n)
    ]


def _final_items(n: int) -> list[dict]:
    verdict = _verdict()
    return [
        {"item_kind": "final", "origin": "frozen", "item_ref": {"user": f"Opportunity {i}"},
         "expected": {"recommendation": verdict["recommendation"],
                      "gating": verdict["gating"], "scores": verdict["scores"]}}
        for i in range(n)
    ]


async def test_final_md_only_change_runs_s9_items(db_factory, models):
    await _epoch(db_factory, status="active")
    await _seed_set(db_factory, _screen_items(5) + _pair_items(5) + _final_items(5))
    epoch_id = await _epoch(db_factory, changed=["final"])
    models.routes["final"] = lambda model, user: _verdict()

    assert await regression.run_regression(db_factory, epoch_id) is True

    assert models.stages() == {"final"}
    assert len(models.calls) == 5
    async with db_factory() as db:
        run = await db.scalar(
            select(LandscapeRegressionRun).where(LandscapeRegressionRun.epoch_id == epoch_id)
        )
    assert set(run.results["stages"]) == {"final"}


async def test_s7_pairs_pass_at_80_percent(db_factory, models):
    await _epoch(db_factory, status="active")
    await _seed_set(db_factory, _pair_items(10))
    agreeing = {"n": 8}
    models.routes["rerank"] = lambda model, user: {
        "winner": "A" if int(_PAIR.search(user).group(1)) < agreeing["n"] else "B",
        "reason": "Invented.",
    }

    at_80 = await _epoch(db_factory, changed=["rerank"])
    assert await regression.run_regression(db_factory, at_80) is True

    agreeing["n"] = 7
    at_70 = await _epoch(db_factory, changed=["rerank"])
    assert await regression.run_regression(db_factory, at_70) is False
    assert (await _epoch_row(db_factory, at_70)).status == "held"


async def test_s8_similarity_pass_at_85_percent(db_factory, models):
    await _epoch(db_factory, status="active")
    await _seed_set(db_factory, [
        {"item_kind": "similarity", "origin": "frozen",
         "item_ref": {"user": f"# Idea A\n\npair-{i} a\n\n# Idea B\n\npair-{i} b"},
         "expected": {"verdict": "same"}}
        for i in range(20)
    ])
    agreeing = {"n": 17}
    models.routes["similarity"] = lambda model, user: {
        "same_program": int(_PAIR.search(user).group(1)) < agreeing["n"], "reason": "Invented.",
    }

    at_85 = await _epoch(db_factory, changed=["similarity"])
    assert await regression.run_regression(db_factory, at_85) is True

    agreeing["n"] = 16
    at_80 = await _epoch(db_factory, changed=["similarity"])
    assert await regression.run_regression(db_factory, at_80) is False


async def test_first_epoch_checks_s2_s4_only(db_factory, models):
    await _seed_set(db_factory, _screen_items(5) + _pair_items(5) + _final_items(5))
    epoch_id = await _epoch(db_factory, changed=["screen", "rerank", "final"])
    models.routes["screen"] = _screen("yes")

    assert await regression.run_regression(db_factory, epoch_id) is True

    assert models.stages() == {"screen"}
    async with db_factory() as db:
        run = await db.scalar(
            select(LandscapeRegressionRun).where(LandscapeRegressionRun.epoch_id == epoch_id)
        )
    assert run.results["first_epoch"] is True
    assert set(run.results["stages"]) == {"screen"}


async def test_touched_stage_without_items_fails_and_holds(db_factory, models):
    """A set version frozen before any S6 output exists holds no ``deep`` items: a candidate
    whose change touches S6 fails that stage instead of passing it unchecked (spec §10.4)."""
    await _epoch(db_factory, status="active")
    await _seed_set(db_factory, _screen_items(5) + _final_items(5))
    epoch_id = await _epoch(db_factory, changed=["deep"])

    assert await regression.run_regression(db_factory, epoch_id) is False

    assert models.calls == []
    epoch = await _epoch_row(db_factory, epoch_id)
    assert epoch.status == "held"
    assert "deep" in epoch.hold_reason
    async with db_factory() as db:
        run = await db.get(LandscapeRegressionRun, epoch.regression_run_id)
    assert run.status == "failed"
    assert run.results["stages"] == {
        "deep": {"items": 0, "checks": {"items": False}, "passed": False},
    }


async def test_empty_expert_kind_does_not_fail_the_gate(db_factory, models):
    await _epoch(db_factory, status="active")
    await _seed_set(db_factory, _final_items(5))
    epoch_id = await _epoch(db_factory, changed=["final"])
    models.routes["final"] = lambda model, user: _verdict()

    assert await regression.run_regression(db_factory, epoch_id) is True

    async with db_factory() as db:
        run = await db.scalar(
            select(LandscapeRegressionRun).where(LandscapeRegressionRun.epoch_id == epoch_id)
        )
    assert "expert" in run.results["kinds"]
    assert set(run.results["stages"]) == {"final"}


async def test_empty_pair_and_similarity_kinds_do_not_hold_a_candidate(db_factory, models):
    """A small active cut (K = 1) answers no comparison and records no related pair, so a set
    frozen from it holds no ``pair`` or ``similarity`` items: a change touching S7, S8 and S9
    is judged on its S9 items and not held for the missing pairs."""
    await _epoch(db_factory, status="active")
    await _seed_set(db_factory, _screen_items(5) + _final_items(5))
    epoch_id = await _epoch(db_factory, changed=["rerank", "similarity", "final"])
    models.routes["final"] = lambda model, user: _verdict()

    assert await regression.run_regression(db_factory, epoch_id) is True

    assert models.stages() == {"final"}
    epoch = await _epoch_row(db_factory, epoch_id)
    assert epoch.status == "candidate"
    async with db_factory() as db:
        run = await db.get(LandscapeRegressionRun, epoch.regression_run_id)
    assert run.status == "passed"
    assert {"pair", "similarity", "final"} <= set(run.results["kinds"])
    assert set(run.results["stages"]) == {"final"}


async def test_change_with_nothing_to_check_is_held(db_factory, models):
    """A change of S7 and S8 alone against a set with no pairs checks nothing: it is held for
    an admin (L28), never passed unchecked."""
    await _epoch(db_factory, status="active")
    await _seed_set(db_factory, _screen_items(5) + _final_items(5))
    epoch_id = await _epoch(db_factory, changed=["rerank", "similarity"])

    assert await regression.run_regression(db_factory, epoch_id) is False

    assert models.calls == []
    epoch = await _epoch_row(db_factory, epoch_id)
    assert epoch.status == "held"
    assert "no item of pair, similarity to check" in epoch.hold_reason
    async with db_factory() as db:
        run = await db.get(LandscapeRegressionRun, epoch.regression_run_id)
    assert run.status == "failed"
    assert run.results["stages"] == {}


async def _active_epoch_with_outputs(db_factory) -> uuid.UUID:
    """An active epoch with one assessed opportunity of one idea, an S6 record, one answered
    comparison and one similarity verdict."""
    epoch_id = await _epoch(db_factory, status="active")
    verdict = _verdict()
    async with db_factory() as db:
        first, second = (
            LandscapeIdea(epoch_id=epoch_id, idea_key=f"biology;INV{i};inhibit;invented",
                          idea_type="biology", version_hash=f"v{i}",
                          targets=[{"as_written": f"INV{i}", "hgnc_id": f"HGNC:9{i:04d}"}])
            for i in (1, 2)
        )
        db.add_all([first, second])
        await db.flush()
        db.add(LandscapeDeep(
            idea_id=first.id, idea_version="v1", epoch_id=epoch_id, status="done",
            summary="An invented S6 record.", gating=verdict["gating"],
            provisional_scores=verdict["scores"],
        ))
        opportunity = LandscapeOpportunity(version_counter=1)
        db.add(opportunity)
        await db.flush()
        db.add(LandscapeOpportunityVersion(
            opportunity_id=opportunity.id, version=1, epoch_id=epoch_id, status="done",
            member_idea_keys=[first.idea_key], label="Invented programme",
        ))
        db.add(LandscapeAssessment(
            opportunity_id=opportunity.id, opportunity_version=1, epoch_id=epoch_id,
            status="done", recommendation="conditional", gating=verdict["gating"],
            scores=verdict["scores"],
        ))
        db.add(LandscapeComparison(
            idea_a=first.id, version_a="v1", idea_b=second.id, version_b="v2",
            epoch_id=epoch_id, basis="deep", ask_order=2, status="done",
            winner_idea_id=first.id,
        ))
        db.add(LandscapeSimilarity(
            idea_a=first.id, version_a="v1", idea_b=second.id, version_b="v2",
            epoch_id=epoch_id, verdict="same",
        ))
        await db.commit()
    return epoch_id


async def test_refresh_after_activation_freezes_new_baseline(db_factory, models, offline):
    first_version = await _seed_set(db_factory, _screen_items(3))
    active_id = await _active_epoch_with_outputs(db_factory)

    version = await regression.refresh_after_activation(db_factory, epoch_id=active_id)

    assert version == first_version + 1
    async with db_factory() as db:
        items = (
            await db.scalars(
                select(LandscapeRegressionItem)
                .where(LandscapeRegressionItem.set_version == version)
            )
        ).all()
    by_kind = {}
    for item in items:
        by_kind.setdefault(item.item_kind, []).append(item)
    assert len(by_kind["screen"]) == 3  # the bake-off's items carry forward
    assert [i.expected["recommendation"] for i in by_kind["final"]] == ["conditional"]
    assert by_kind["deep"][0].expected["gating"] == _verdict()["gating"]
    # Asked with idea B shown first, so the stored winner (idea A's row) is answer B.
    assert by_kind["pair"][0].expected == {"winner": "B"}
    assert by_kind["similarity"][0].expected == {"verdict": "same"}
    assert {i.origin for i in by_kind["final"] + by_kind["deep"]} == {"frozen"}
    assert models.calls == []

    candidate = await _epoch(db_factory)
    with pytest.raises(ValueError):
        await regression.refresh_after_activation(db_factory, epoch_id=candidate)


async def test_s9_off_baseline_takes_s6_items_without_s9(db_factory, models, offline, monkeypatch):
    """S9 off (``s9_switch``): the baseline frozen at an activation holds no S9 item, and its
    S6 items come from the live opportunities' members whether or not S9 assessed them."""
    monkeypatch.setattr(get_settings(), "landscape_final_enabled", False)
    await _seed_set(db_factory, _screen_items(1))
    active_id = await _active_epoch_with_outputs(db_factory)
    async with db_factory() as db:
        await db.execute(delete(LandscapeAssessment).where(LandscapeAssessment.epoch_id == active_id))
        await db.commit()

    version = await regression.refresh_after_activation(db_factory, epoch_id=active_id)

    async with db_factory() as db:
        kinds = [
            item.item_kind for item in (await db.scalars(
                select(LandscapeRegressionItem).where(LandscapeRegressionItem.set_version == version)
            )).all()
        ]
    assert "final" not in kinds and kinds.count("deep") == 1
    assert models.calls == []


async def test_s9_expert_items_skip_s6_based_judgments(db_factory, monkeypatch):
    """The S9 ``expert`` kind takes only S9-based judgments: an S6-based one (drawn with S9
    off, ``landscape_deep_id`` set) was never compared with S9, so even with an S9 message to
    hand it is not an ``expert`` item (D99); only the S9-based judgment is."""
    active_id = await _epoch(db_factory, status="active")
    submitted = datetime(2026, 11, 10, tzinfo=UTC)
    async with db_factory() as db:
        idea = LandscapeIdea(epoch_id=active_id, idea_key="biology;INV9;inhibit;invented",
                             idea_type="biology", version_hash="v1")
        db.add(idea)
        await db.flush()
        record = LandscapeDeep(idea_id=idea.id, idea_version="v1", epoch_id=active_id,
                               status="done")
        s6_opp, s9_opp = LandscapeOpportunity(version_counter=1), LandscapeOpportunity(
            version_counter=1)
        db.add_all([record, s6_opp, s9_opp])
        await db.flush()
        db.add_all([
            LandscapeExpertJudgment(
                opportunity_id=opp.id, expert_name="Invented Expert", quarter="2026-Q4",
                landscape_deep_id=deep_id, recommendation="advance", submitted_at=submitted,
            )
            for opp, deep_id in ((s6_opp, record.id), (s9_opp, None))
        ])
        await db.commit()
    stand_in = SimpleNamespace(recommendation="pass")

    async def compared(db, judgment, active):
        return stand_in

    async def message(db, assessment):
        return "An invented S9 message."

    monkeypatch.setattr(regression, "_compared_assessment", compared)
    monkeypatch.setattr(regression.final, "_message_for", message)
    async with db_factory() as db:
        items = await regression._expert_items(db, active_id)
    assert [item["item_ref"]["opportunity_id"] for item in items] == [str(s9_opp.id)]


async def test_s9_off_freeze_takes_expert_deep_items(db_factory, models, offline, monkeypatch):
    """S9 off (design 2026-12-03 C3, C6): a submitted judgment compared with an S6 record of a
    retired epoch becomes one ``expert_deep`` item asking its idea's dossier in the active
    epoch, expecting the expert's calls and the active epoch's stored S6 calls; a judgment whose
    card gained an idea before submission gives none."""
    monkeypatch.setattr(get_settings(), "landscape_final_enabled", False)
    old_id = await _epoch(db_factory, status="retired")
    active_id = await _active_epoch_with_outputs(db_factory)
    key = "biology;INV1;inhibit;invented"
    verdict = _verdict()
    expert_gates = {k: "not_met" for k in GATING_KEYS}
    expert_scores = {k: 1 for k in DIMENSION_KEYS}
    drawn, submitted = datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 11, 10, tzinfo=UTC)
    async with db_factory() as db:
        old_idea = LandscapeIdea(epoch_id=old_id, idea_key=key, idea_type="biology",
                                 version_hash="v0")
        db.add(old_idea)
        await db.flush()
        compared = LandscapeDeep(
            idea_id=old_idea.id, idea_version="v0", epoch_id=old_id, status="done",
            summary="An invented older S6 record.", gating={k: "unclear" for k in GATING_KEYS},
            provisional_scores={k: 4 for k in DIMENSION_KEYS},
        )
        kept, changed = LandscapeOpportunity(version_counter=1), LandscapeOpportunity(
            version_counter=2
        )
        db.add_all([compared, kept, changed])
        await db.flush()
        db.add_all([
            LandscapeOpportunityVersion(
                opportunity_id=kept.id, version=1, epoch_id=old_id, status="done",
                member_idea_keys=[key], label="Invented single card", created_at=drawn,
            ),
            LandscapeOpportunityVersion(
                opportunity_id=changed.id, version=1, epoch_id=old_id, status="done",
                member_idea_keys=[key], label="Invented card", created_at=drawn,
            ),
            # Activation gave the drawn card a second idea before the expert submitted (C6).
            LandscapeOpportunityVersion(
                opportunity_id=changed.id, version=2, epoch_id=active_id, status="done",
                member_idea_keys=[key, "biology;INV2;inhibit;invented"],
                label="Invented merged card", created_at=drawn + timedelta(days=1),
            ),
        ])
        judgments = [
            LandscapeExpertJudgment(
                opportunity_id=opportunity.id, expert_name="Invented Expert", quarter="2026-Q4",
                landscape_deep_id=compared.id, gates=expert_gates, scores=expert_scores,
                deal_breakers={}, recommendation="advance", drawn_at=drawn,
                submitted_at=submitted,
            )
            for opportunity in (kept, changed)
        ]
        db.add_all(judgments)
        await db.commit()
        active_idea = await db.scalar(select(LandscapeIdea).where(
            LandscapeIdea.epoch_id == active_id, LandscapeIdea.idea_key == key
        ))

    version = await regression.freeze_regression_set(db_factory, reason="invented test")

    async with db_factory() as db:
        items = (await db.scalars(select(LandscapeRegressionItem).where(
            LandscapeRegressionItem.set_version == version,
            LandscapeRegressionItem.item_kind.in_(("expert", "expert_deep")),
        ))).all()
    [item] = items
    assert item.item_kind == "expert_deep" and item.origin == "expert"
    assert item.item_ref["judgment_id"] == str(judgments[0].id)
    assert item.item_ref["opportunity_id"] == str(kept.id)
    assert item.item_ref["idea_id"] == str(active_idea.id)
    assert item.item_ref["user"] == await regression._deep_dossier(
        db_factory, active_idea.id, active_id
    )
    assert item.expected == {
        "expert": {"gating": expert_gates, "scores": expert_scores},
        "active": {"gating": verdict["gating"], "scores": verdict["scores"]},
    }
    assert models.calls == []


def _s6_reply(agree: bool) -> dict:
    """An S6 final-round answer agreeing with ``_seeded_expert_deep``' expert calls, or not."""
    return {
        "summary": "An invented S6 analysis.",
        "gating": {k: "met" if agree else "not_met" for k in GATING_KEYS},
        "scores": {k: 3 if agree else 5 for k in DIMENSION_KEYS},
    }


def _seeded_expert_deep(n: int, active_agrees: int) -> list[dict]:
    """``n`` S6-based expert items (users ``Dossier INV{i}``) whose expert calls are all gates
    met and every score 3; the active epoch's stored calls agree on the first
    ``active_agrees`` of them."""
    expert = {"gating": {k: "met" for k in GATING_KEYS}, "scores": {k: 3 for k in DIMENSION_KEYS}}
    return [
        {"item_kind": "expert_deep", "origin": "expert",
         "item_ref": {"judgment_id": str(uuid.uuid4()), "user": f"Dossier INV{i}"},
         "expected": {"expert": expert, "active": {
             "gating": _s6_reply(i < active_agrees)["gating"],
             "scores": _s6_reply(i < active_agrees)["scores"],
         }}}
        for i in range(n)
    ]


def _deep_items(indices) -> list[dict]:
    """Frozen S6 items the agreeing ``_s6_reply`` matches."""
    reply = _s6_reply(True)
    return [
        {"item_kind": "deep", "origin": "frozen", "item_ref": {"user": f"Dossier INV{i}"},
         "expected": {"gating": reply["gating"], "scores": reply["scores"]}}
        for i in indices
    ]


async def _expert_deep_run(db_factory, models, *, candidate_agrees: int) -> tuple[bool, dict]:
    """A candidate changing S6, judged on 4 expert_deep items the active epoch gets 2 of and
    2 S6 items it matches; it agrees with the experts on the first ``candidate_agrees``."""
    await _epoch(db_factory, status="active")
    await _seed_set(db_factory, _seeded_expert_deep(4, 2) + _deep_items((10, 11)))
    epoch_id = await _epoch(db_factory, changed=["deep"])
    models.routes["deep"] = lambda model, user: _s6_reply(
        _index(user) < candidate_agrees or _index(user) >= 10
    )
    passed = await regression.run_regression(db_factory, epoch_id)
    async with db_factory() as db:
        run = await db.scalar(
            select(LandscapeRegressionRun).where(LandscapeRegressionRun.epoch_id == epoch_id)
        )
    return passed, run.results


async def test_expert_deep_check_passes_at_equal_agreement(db_factory, models, monkeypatch):
    monkeypatch.setattr(get_settings(), "landscape_final_enabled", False)

    passed, results = await _expert_deep_run(db_factory, models, candidate_agrees=2)

    assert passed is True
    found = results["stages"]["expert_deep"]
    assert found["items"] == 4
    assert (found["candidate_gates"], found["active_gates"]) == (2, 2)
    assert (found["candidate_scores"], found["active_scores"]) == (2, 2)
    assert found["checks"] == {"gates": True, "scores": True} and found["passed"] is True
    assert results["stages"]["deep"]["passed"] is True
    assert models.stages() == {"deep"} and len(models.calls) == 6


async def test_expert_deep_check_fails_below_active(db_factory, models, monkeypatch):
    monkeypatch.setattr(get_settings(), "landscape_final_enabled", False)

    passed, results = await _expert_deep_run(db_factory, models, candidate_agrees=1)

    assert passed is False
    found = results["stages"]["expert_deep"]
    assert (found["candidate_gates"], found["active_gates"]) == (1, 2)
    assert (found["candidate_scores"], found["active_scores"]) == (1, 2)
    assert found["checks"] == {"gates": False, "scores": False} and found["passed"] is False
    assert results["stages"]["deep"]["passed"] is True


async def test_expert_deep_empty_does_not_fail_the_gate(db_factory, models, monkeypatch):
    monkeypatch.setattr(get_settings(), "landscape_final_enabled", False)
    await _epoch(db_factory, status="active")
    await _seed_set(db_factory, _deep_items((10, 11)))
    epoch_id = await _epoch(db_factory, changed=["deep"])
    models.routes["deep"] = lambda model, user: _s6_reply(True)

    assert await regression.run_regression(db_factory, epoch_id) is True

    async with db_factory() as db:
        run = await db.scalar(
            select(LandscapeRegressionRun).where(LandscapeRegressionRun.epoch_id == epoch_id)
        )
    assert "expert_deep" in run.results["kinds"]
    assert set(run.results["stages"]) == {"deep"}


async def test_positive_controls_join_the_set(db_factory, models):
    async with db_factory() as db:
        db.add(LandscapeDocument(
            kind="work", canonical_external_id="doi:10.9999/invented-control",
            doi="10.9999/invented-control", title="INV7 in an invented carcinoma",
            summary_text=f"We show {_quote(7)}.", s1_status="eligible",
        ))
        db.add(AppSetting(key="landscape_positive_controls",
                          value=json.dumps(["10.9999/invented-control", "10.9999/never-stored"])))
        await db.commit()

    version = await regression.freeze_regression_set(db_factory, reason="invented test")

    async with db_factory() as db:
        items = (
            await db.scalars(
                select(LandscapeRegressionItem).where(
                    LandscapeRegressionItem.set_version == version,
                    LandscapeRegressionItem.origin == "positive_control",
                )
            )
        ).all()
    assert len(items) == 1
    assert items[0].item_kind == "screen"
    assert items[0].expected == {"kept": True}
    assert "INV7" in items[0].item_ref["user"]


async def test_set_versioned_additions_do_not_change_running_candidate(db_factory, models):
    first = await _seed_set(db_factory, _screen_items(10, "yes"))
    epoch_id = await _epoch(db_factory, after_now=True, changed=["screen"])
    # Later versions: one frozen from the database, one whose references the candidate fails.
    frozen = await regression.freeze_regression_set(db_factory, reason="invented later version")
    failing = await _seed_set(db_factory, _screen_items(10, "no"))
    assert first < frozen < failing
    models.routes["screen"] = _screen("yes")

    assert await regression.run_regression(db_factory, epoch_id) is True

    epoch = await _epoch_row(db_factory, epoch_id)
    assert epoch.regression_set_version == first
    async with db_factory() as db:
        run = await db.get(LandscapeRegressionRun, epoch.regression_run_id)
        first_items = await db.scalar(
            select(func.count()).select_from(LandscapeRegressionItem)
            .where(LandscapeRegressionItem.set_version == first)
        )
    assert run.set_version == first
    assert first_items == 10


# --- S3 against the reference asked again (D74) --------------------------------------------------


def _extraction_naming(i: int, gene: int) -> dict:
    """``_extraction(i)``, its quote and disease kept, naming gene ``INV{gene}`` instead."""
    reply = _extraction(i)
    reply["ideas"][0]["targets"] = [{"as_written": f"INV{gene}", "kind": "gene",
                                     "species": "human", "hgnc_id": f"HGNC:9{gene:04d}"}]
    return reply


async def _extract_items(db_factory) -> list[dict]:
    async with db_factory() as db:
        docs = (await db.scalars(select(LandscapeDocument))).all()
    return [
        {"item_kind": "extract",
         "item_ref": {"document_id": str(doc.id), "user": f"Title: {doc.title}"},
         "expected": {"keys": [[f"HGNC:9{i:04d}", "inhibit", "MONDO:9999999"]]}}
        for doc in docs
        if (i := _index(doc.title)) is not None
    ]


@pytest.mark.parametrize(("reference_misses", "passed"), [(False, False), (True, True)])
async def test_extract_bar_follows_the_reference_asked_again(
    db_factory, models, offline, reference_misses, passed
):
    """Keys stored before D74 are read back as identities. The candidate names the wrong gene
    on half the documents (agreement 0.75: each disease, half the genes): below 0.9 of a
    reference that repeats itself, at the bar of one that misses the same way."""
    await _documents(db_factory, 4)
    await _seed_set(db_factory, await _extract_items(db_factory))
    epoch_id = await _epoch(db_factory, changed=["extract"])

    def extract(model, user):
        i = _index(user)
        wrong = i % 2 == 0 and (model != REFERENCE or reference_misses)
        return _extraction_naming(i, i + 50 if wrong else i)

    models.routes["extract"] = extract

    assert await regression.run_regression(db_factory, epoch_id) is passed

    async with db_factory() as db:
        run = await db.scalar(
            select(LandscapeRegressionRun).where(LandscapeRegressionRun.epoch_id == epoch_id)
        )
    found = run.results["stages"]["extract"]
    assert found["agreement"] == 0.75
    assert found["reference_agreement"] == (0.75 if reference_misses else 1.0)
    assert found["reference_repeated"] == 4
    asked = sorted(model for stage, model, _ in models.calls if stage == "extract")
    assert asked.count(REFERENCE) == 4 and len(asked) == 8


async def test_bakeoff_asks_the_reference_again_and_stores_identities(db_factory, models, offline):
    await _epoch(db_factory)
    await _documents(db_factory, 10)
    _all_agree(models)

    payload = await _report(
        db_factory, await bakeoff.run_bakeoff(db_factory, sample_sizes=(10, 5, 5))
    )

    stage = payload["stages"]["extract"]
    assert stage["reference_agreement"] == 1.0
    assert stage["reference_repeated"] == 5
    assert all(c["agreement_bar"] == bakeoff.EXTRACT_MIN_RELATIVE
               for c in stage["candidates"].values())
    reference_extracts = [c for c in models.calls if c[0] == "extract" and c[1] == REFERENCE]
    # every kept document once (the S4 pool), the S3 sample once more
    assert len(reference_extracts) == stage["pool"] + 5
    async with db_factory() as db:
        item = await db.scalar(select(LandscapeRegressionItem).where(
            LandscapeRegressionItem.set_version == payload["regression_set_version"],
            LandscapeRegressionItem.item_kind == "extract",
        ).limit(1))
    [idea] = item.expected["ideas"]
    assert idea["disease"] == ["MONDO:9999999", "inventedcarcinoma"]
    assert item.expected["keys"]
