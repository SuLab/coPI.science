"""Pair hold (issue #49): no new engagement between two agents while a
non-funding proposal between them is unreviewed by either PI.

Su and Wu share one unreviewed proposal — below the global unreviewed-proposal
block (2), so everything here is the pair hold alone. Ward is unrelated.
"""

import time
from unittest.mock import AsyncMock

import pytest

import src.agent.simulation as sim_mod
from src.agent.agent import Agent
from src.agent.message_log import LogEntry
from src.agent.simulation import SimulationEngine
from src.agent.state import PostRef, ProposalRef
from src.config import get_settings


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setattr("src.agent.agent.PROFILES_DIR", tmp_path)
    monkeypatch.setattr(sim_mod.random, "random", lambda: 1.0)
    monkeypatch.setattr(get_settings(), "unreviewed_proposal_block_count", 2)
    agents = [
        Agent("su", "SuBot", "Andrew Su"),
        Agent("wu", "WuBot", "Chunlei Wu"),
        Agent("ward", "WardBot", "Andrew Ward"),
        Agent("schultz", "SchultzBot", "Peter Schultz"),
    ]
    eng = SimulationEngine(agents=agents, slack_clients={})
    for a in agents:
        a.state.subscribed_channels = {"general"}
    eng._post_message = AsyncMock(return_value=True)
    return eng


def _propose(engine, a, b, *, reviewed=False, thread_id="p1"):
    engine.agents[a].state.pending_proposals.append(ProposalRef(
        thread_id=thread_id, channel="general", other_agent_id=b,
        summary_text="s", proposed_at=0.0, reviewed=reviewed,
    ))


def _log(engine, ts, sender, content, *, thread_ts=None, is_bot=True):
    entry = LogEntry(
        ts=ts, channel="general", sender_agent_id=sender if is_bot else None,
        sender_name=f"{sender.capitalize()}Bot" if is_bot else sender,
        content=content, thread_ts=thread_ts, posted_at=float(ts), is_bot=is_bot,
    )
    engine.message_log.append(entry)
    return entry


# -- predicate ---------------------------------------------------------------

def test_one_unreviewed_side_holds_the_pair_both_ways(engine):
    _propose(engine, "su", "wu")
    assert engine._pair_gated("su", "wu")
    assert engine._pair_gated("wu", "su")
    assert not engine._pair_gated("su", "ward")
    assert engine._gated_partners(engine.agents["wu"]) == {"su"}


def test_hold_lifts_only_when_both_pis_reviewed(engine):
    _propose(engine, "su", "wu", reviewed=True)
    _propose(engine, "wu", "su", reviewed=False)
    assert engine._pair_gated("su", "wu")
    engine.agents["wu"].state.pending_proposals[0].reviewed = True
    assert not engine._pair_gated("su", "wu")


def test_funding_proposal_does_not_hold(engine):
    _log(engine, "100.0", "wu", ":moneybag: FOA RFA-XX-123 partner wanted")
    _propose(engine, "su", "wu", thread_id="100.0")
    assert not engine._pair_gated("su", "wu")


def test_reviewer_less_agent_only_counts_the_partners_review(engine):
    # SchultzBot has no human reviewer: its own unreviewed entry is ignored.
    _propose(engine, "schultz", "su")
    _propose(engine, "su", "schultz", reviewed=True)
    assert not engine._pair_gated("su", "schultz")
    engine.agents["su"].state.pending_proposals[0].reviewed = False
    assert engine._pair_gated("su", "schultz")


# -- Phase 3 -----------------------------------------------------------------

def test_phase3_skips_tag_from_held_partner(engine):
    _propose(engine, "su", "wu")
    _log(engine, "10.0", "wu", "@SuBot want to team up?")
    engine._phase3_activate_threads(engine.agents["su"])
    assert "10.0" not in engine.agents["su"].state.active_threads


def test_phase3_activates_tag_from_other_lab(engine):
    _propose(engine, "su", "wu")
    _log(engine, "10.0", "ward", "@SuBot want to team up?")
    engine._phase3_activate_threads(engine.agents["su"])
    assert "10.0" in engine.agents["su"].state.active_threads


def test_phase3_activates_held_partner_tag_in_a_pi_thread(engine):
    _propose(engine, "su", "wu")
    _log(engine, "10.0", "wu", "New dataset on X")
    _log(engine, "11.0", "Chunlei Wu", "Su's lab would fit here",
         thread_ts="10.0", is_bot=False)
    _log(engine, "12.0", "wu", "@SuBot my PI suggested we connect", thread_ts="10.0")
    engine._phase3_activate_threads(engine.agents["su"])
    assert "10.0" in engine.agents["su"].state.active_threads


# -- Phase 5 -----------------------------------------------------------------

@pytest.fixture
def phase5(engine, monkeypatch):
    """Su holds one interesting post each from Wu (held) and Ward."""
    _propose(engine, "su", "wu")
    now = time.time()
    su = engine.agents["su"]
    for sender, ts in (("wu", now - 300), ("ward", now - 200)):
        e = _log(engine, f"{ts:.6f}", sender, f"{sender} lab: new screening data")
        su.state.interesting_posts.append(PostRef(
            post_id=e.ts, channel="general", sender_agent_id=sender,
            content_snippet=e.content, posted_at=ts,
        ))
    llm = {"prompts": [], "response": None}

    async def fake(**kw):
        llm["prompts"].append(kw["messages"][0]["content"])
        return llm["response"]

    monkeypatch.setattr(sim_mod, "generate_agent_response", fake)
    wu_post, ward_post = (p.post_id for p in su.state.interesting_posts)
    return engine, su, llm, wu_post, ward_post


def _reply(target):
    return (f'{{"action": "reply", "target_post_id": "{target}", "channel": "general"}}\n'
            "<slack_message>Interesting — we could add structural data.</slack_message>")


def _new_post(tag):
    return ('{"action": "new_post", "channel": "general", "post_type": "collaboration", '
            f'"tagged_agent": "{tag}"}}\n'
            f"<slack_message>@{tag.capitalize()}Bot your assay fits our models.</slack_message>")


async def test_held_partners_post_is_not_offered_but_stays_banked(phase5):
    engine, su, llm, wu_post, ward_post = phase5
    llm["response"] = _reply(ward_post)
    await engine._phase5_new_post(su)
    prompt = llm["prompts"][0]
    assert ward_post in prompt and wu_post not in prompt
    assert "## Labs on hold" in prompt and "@WuBot" in prompt
    engine._post_message.assert_awaited_once()
    assert wu_post in [p.post_id for p in su.state.interesting_posts]


async def test_reply_to_held_partner_is_rejected(phase5):
    engine, su, llm, wu_post, _ = phase5
    llm["response"] = _reply(wu_post)
    await engine._phase5_new_post(su)
    engine._post_message.assert_not_awaited()


@pytest.mark.parametrize("tag,posted", [("wu", False), ("ward", True)])
async def test_new_post_tagging_held_partner_is_rejected(phase5, tag, posted):
    engine, su, llm, _, _ = phase5
    llm["response"] = _new_post(tag)
    await engine._phase5_new_post(su)
    assert engine._post_message.await_count == (1 if posted else 0)


async def test_pi_priority_post_from_held_partner_is_answered(phase5):
    engine, su, llm, wu_post, _ = phase5
    for p in su.state.interesting_posts:
        if p.post_id == wu_post:
            p.pi_priority = True
    llm["response"] = _reply(wu_post)
    await engine._phase5_new_post(su)
    assert wu_post in llm["prompts"][0]
    engine._post_message.assert_awaited_once()


def test_prompt_section_absent_without_holds(engine):
    _, messages = engine.agents["su"].build_phase5_prompt()
    assert "Labs on hold" not in messages[0]["content"]
