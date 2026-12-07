"""Phase 5 no-op memo.

An agent that cannot make a regular post this turn (blocked to funding actions,
or at its daily cap) keeps a declined post banked, so without the memo it is
sent the same prompt on every turn and declines it every time. The memo reuses
the earlier answer when the prompt is byte-identical. These tests pin when it
applies, when it must not, and that a reused answer leaves the same state as a
live one.
"""

import time
from unittest.mock import AsyncMock

import pytest

from src.agent.agent import Agent
from src.agent.message_log import LogEntry
from src.agent.simulation import PHASE5_NOOP_MEMO_MAX, SimulationEngine
from src.agent.state import PostRef, ProposalRef
from src.config import get_settings
from src.models.agent_activity import VISIBILITY_COLLAB_PRIVATE
from src.services import llm
from tests.fakes import FakeAnthropic, text_response

SKIP = '```json\n{"action": "skip"}\n```'
REGULAR_NEW_POST = (
    '```json\n{"action": "new_post", "channel": "general", "post_type": "idea"}\n```\n'
    "<slack_message>\n:bulb: Idea — combine our assays.\n</slack_message>\n"
)
ALPHA = "1000.000000"
BETA = "2000.000000"
# Distinct FOA numbers: two posts sharing one would list each other as spin-offs,
# and so change each other's prompt.
FOA_NUMBER = {ALPHA: "PAR-11-111", BETA: "PAR-22-222"}
PRIVATE = "collab-a-b"


def _engine():
    agent = Agent("a", "ABot", "A PI")
    engine = SimulationEngine(agents=[agent], slack_clients={})
    return engine, agent


def _block(agent):
    agent.state.pending_proposals = [
        ProposalRef(thread_id=f"proposal-{i}", channel="general",
                    other_agent_id="wu", summary_text="s", proposed_at=0.0)
        for i in range(get_settings().unreviewed_proposal_block_count)
    ]


def _bank_funding_post(engine, agent, ts, label, *, pi_priority=False):
    content = f":moneybag: *Funding Opportunity* {label} {FOA_NUMBER[ts]}"
    engine.message_log.append(LogEntry(
        ts=ts, channel="funding-opportunities", sender_agent_id="grantbot",
        sender_name="GrantBot", content=content, posted_at=float(ts), is_bot=True,
    ))
    agent.state.interesting_posts.append(PostRef(
        post_id=ts, channel="funding-opportunities", sender_agent_id="grantbot",
        content_snippet=content, posted_at=float(ts), pi_priority=pi_priority,
    ))


def _reply_from_another_lab(engine, thread_ts, ts):
    engine.message_log.append(LogEntry(
        ts=ts, channel="funding-opportunities", sender_agent_id="b", sender_name="BBot",
        content=f":moneybag: {FOA_NUMBER[thread_ts]} — our lab could contribute a screening assay.",
        thread_ts=thread_ts, posted_at=float(ts), is_bot=True,
    ))


def _reach_daily_cap(engine, agent):
    now = time.time()
    for i in range(get_settings().daily_post_cap):
        engine.message_log.append(LogEntry(
            ts=f"{now + i:.6f}", channel="general", sender_agent_id="a",
            sender_name="ABot", content=f"post {i}", posted_at=now + i, is_bot=True,
        ))


def _blocked_agent_with_one_funding_post():
    engine, agent = _engine()
    _block(agent)
    _bank_funding_post(engine, agent, ALPHA, "ALPHA")
    return engine, agent


def _model(monkeypatch, response=SKIP):
    fake = AsyncMock(return_value=response)
    monkeypatch.setattr("src.agent.simulation.generate_agent_response", fake)
    return fake


def _posts_by(engine, agent_id):
    return [
        (e.channel, e.thread_ts, e.content)
        for e in engine.message_log._entries if e.sender_agent_id == agent_id
    ]


class TestAnUnchangedPromptIsNotSentAgain:
    @pytest.mark.asyncio
    async def test_a_blocked_agent_that_skipped_is_not_asked_the_same_question_again(
        self, monkeypatch,
    ):
        engine, agent = _blocked_agent_with_one_funding_post()
        model = _model(monkeypatch)

        await engine._phase5_new_post(agent)
        await engine._phase5_new_post(agent)
        await engine._phase5_new_post(agent)

        assert model.await_count == 1
        # The reused answer is still a skip: the streak advances as it does live.
        assert agent.state.consecutive_phase5_skips == 3
        # The declined post stays banked, so a later change to its thread is seen.
        assert [p.post_id for p in agent.state.interesting_posts] == [ALPHA]

    @pytest.mark.asyncio
    async def test_with_the_setting_off_every_turn_calls_the_model(self, monkeypatch):
        monkeypatch.setattr(get_settings(), "phase5_noop_memo_enabled", False)
        engine, agent = _blocked_agent_with_one_funding_post()
        model = _model(monkeypatch)

        await engine._phase5_new_post(agent)
        await engine._phase5_new_post(agent)

        assert model.await_count == 2
        assert agent.state.consecutive_phase5_skips == 2

    @pytest.mark.asyncio
    async def test_a_reused_answer_books_no_api_call(self, monkeypatch):
        engine, agent = _blocked_agent_with_one_funding_post()
        _model(monkeypatch)
        await engine._phase5_new_post(agent)
        calls_after_live = agent.api_call_count
        window_after_live = len(agent.state.call_times)

        await engine._phase5_new_post(agent)

        assert calls_after_live == 1
        assert agent.api_call_count == 1
        assert len(agent.state.call_times) == window_after_live

    @pytest.mark.asyncio
    async def test_a_reused_answer_calls_no_client_and_writes_no_llm_log_row(
        self, monkeypatch,
    ):
        # The real generate_agent_response, so the log callback is the real path.
        engine, agent = _blocked_agent_with_one_funding_post()
        client = FakeAnthropic([text_response(SKIP)])
        monkeypatch.setattr("src.services.llm.get_anthropic_client", lambda: client)
        monkeypatch.setattr(llm, "_call_log_callback", engine._on_llm_call)

        await engine._phase5_new_post(agent)
        await engine._phase5_new_post(agent)

        assert len(client.calls) == 1
        assert len(engine._llm_log_buffer) == 1
        assert agent.state.consecutive_phase5_skips == 2

    @pytest.mark.asyncio
    async def test_a_turn_served_from_the_memo_reports_no_work_done(self, monkeypatch):
        engine, agent = _blocked_agent_with_one_funding_post()
        _model(monkeypatch)

        async def _no_phase(*_args, **_kwargs):
            return None

        engine._phase1_channel_discovery = _no_phase
        engine._phase2_scan_filter = _no_phase
        engine._phase3_activate_threads = lambda _agent: None
        engine._phase4_reply_threads = AsyncMock(return_value=set())

        first = await engine._run_turn(agent)
        second = await engine._run_turn(agent)

        assert first is True
        assert second is False


class TestAChangedPromptIsSentAgain:
    @pytest.mark.asyncio
    async def test_a_new_reply_in_the_offered_thread_asks_again(self, monkeypatch):
        engine, agent = _blocked_agent_with_one_funding_post()
        model = _model(monkeypatch)
        await engine._phase5_new_post(agent)

        _reply_from_another_lab(engine, ALPHA, "1001.000000")
        await engine._phase5_new_post(agent)

        assert model.await_count == 2

    @pytest.mark.asyncio
    async def test_a_newly_banked_funding_post_asks_again(self, monkeypatch):
        engine, agent = _blocked_agent_with_one_funding_post()
        model = _model(monkeypatch)
        await engine._phase5_new_post(agent)

        _bank_funding_post(engine, agent, BETA, "BETA")
        await engine._phase5_new_post(agent)

        assert model.await_count == 2

    def test_the_digest_separates_block_and_cap_state_the_prompt_does_not_show(self):
        engine, agent = _engine()
        messages = [{"role": "user", "content": "m"}]

        def key(**flags):
            return engine._phase5_noop_memo_key(agent, "s", messages, [], **flags)

        base = key(funding_only=False, blocked_for_regular=False, capped=True)
        assert base == key(funding_only=False, blocked_for_regular=False, capped=True)
        assert base != key(funding_only=False, blocked_for_regular=True, capped=True)
        assert (
            key(funding_only=True, blocked_for_regular=True, capped=False)
            != key(funding_only=True, blocked_for_regular=True, capped=True)
        )


class TestTurnsThatAlwaysReachTheModel:
    @pytest.mark.asyncio
    async def test_an_unblocked_uncapped_agent_is_asked_every_turn(self, monkeypatch):
        # Its spontaneous posts depend on being asked again.
        engine, agent = _engine()
        _bank_funding_post(engine, agent, ALPHA, "ALPHA")
        model = _model(monkeypatch)

        await engine._phase5_new_post(agent)
        await engine._phase5_new_post(agent)

        assert model.await_count == 2

    @pytest.mark.asyncio
    async def test_a_pending_pi_directive_is_never_served_from_the_memo(self, monkeypatch):
        engine, agent = _blocked_agent_with_one_funding_post()
        model = _model(monkeypatch)
        await engine._phase5_new_post(agent)

        agent.state.has_pi_directive = True
        await engine._phase5_new_post(agent)

        assert model.await_count == 2

    @pytest.mark.asyncio
    async def test_a_pi_priority_post_on_offer_is_never_memoised(self, monkeypatch):
        engine, agent = _engine()
        _block(agent)
        _bank_funding_post(engine, agent, ALPHA, "ALPHA", pi_priority=True)
        model = _model(monkeypatch)

        await engine._phase5_new_post(agent)
        await engine._phase5_new_post(agent)

        assert model.await_count == 2
        assert agent.state.phase5_noop_memo == {}

    @pytest.mark.asyncio
    async def test_a_private_channel_post_on_offer_is_never_memoised(self, monkeypatch):
        # Capped (so the turn is restricted) with a collab_private post available.
        engine, agent = _engine()
        _reach_daily_cap(engine, agent)
        engine._channel_visibility[PRIVATE] = VISIBILITY_COLLAB_PRIVATE
        engine.message_log.append(LogEntry(
            ts="3000.000000", channel=PRIVATE, sender_agent_id="b", sender_name="BBot",
            content="handover", posted_at=3000.0, is_bot=True,
            visibility=VISIBILITY_COLLAB_PRIVATE,
        ))
        agent.state.interesting_posts.append(PostRef(
            post_id="3000.000000", channel=PRIVATE, sender_agent_id="b",
            content_snippet="handover", posted_at=3000.0,
        ))
        model = _model(monkeypatch)

        await engine._phase5_new_post(agent)
        await engine._phase5_new_post(agent)

        assert model.await_count == 2
        assert agent.state.phase5_noop_memo == {}

    @pytest.mark.asyncio
    async def test_a_draft_rejected_by_a_funding_validator_is_retried(self, monkeypatch):
        engine, agent = _blocked_agent_with_one_funding_post()
        announcement_only = (
            f'```json\n{{"action": "reply", "target_post_id": "{ALPHA}", '
            '"channel": "funding-opportunities", "post_type": "reply"}\n```\n'
            "<slack_message>\n:moneybag: PAR-11-111 — I'll start a new thread shortly.\n"
            "</slack_message>\n"
        )
        model = _model(monkeypatch, announcement_only)

        await engine._phase5_new_post(agent)
        await engine._phase5_new_post(agent)

        assert model.await_count == 2
        assert _posts_by(engine, "a") == []
        assert agent.state.phase5_noop_memo == {}

    @pytest.mark.asyncio
    async def test_a_rate_limited_turn_neither_calls_the_model_nor_replays_a_skip(
        self, monkeypatch,
    ):
        engine, agent = _blocked_agent_with_one_funding_post()
        model = _model(monkeypatch)
        await engine._phase5_new_post(agent)
        assert agent.state.consecutive_phase5_skips == 1

        monkeypatch.setattr(engine, "_within_rate_limit", lambda _agent, _now: False)
        await engine._phase5_new_post(agent)

        assert model.await_count == 1
        assert agent.state.consecutive_phase5_skips == 1


class TestABlockedAgentWhoseChoiceTheBlockRejects:
    @pytest.mark.asyncio
    async def test_the_rejected_regular_post_is_not_asked_for_again(self, monkeypatch):
        engine, agent = _blocked_agent_with_one_funding_post()
        model = _model(monkeypatch, REGULAR_NEW_POST)

        await engine._phase5_new_post(agent)
        await engine._phase5_new_post(agent)

        assert model.await_count == 1
        assert _posts_by(engine, "a") == []


class TestACappedAgentWhoseChoiceTheCapRejects:
    def _capped_agent_with_a_funding_candidate(self):
        engine, agent = _engine()
        _reach_daily_cap(engine, agent)
        _bank_funding_post(engine, agent, ALPHA, "ALPHA")
        return engine, agent

    @pytest.mark.asyncio
    async def test_the_rejected_choice_is_not_asked_for_again(self, monkeypatch):
        engine, agent = self._capped_agent_with_a_funding_candidate()
        model = _model(monkeypatch, REGULAR_NEW_POST)
        posts_before = _posts_by(engine, "a")

        await engine._phase5_new_post(agent)
        await engine._phase5_new_post(agent)

        assert model.await_count == 1
        assert _posts_by(engine, "a") == posts_before

    @pytest.mark.asyncio
    @pytest.mark.parametrize("memo_enabled", [True, False])
    async def test_a_reused_rejection_resets_the_skip_streak_exactly_as_a_live_one_does(
        self, monkeypatch, memo_enabled,
    ):
        # Pins the current order: the "real action" reset runs before the cap
        # check, so a cap rejection leaves the streak at 0, live or reused.
        monkeypatch.setattr(get_settings(), "phase5_noop_memo_enabled", memo_enabled)
        engine, agent = self._capped_agent_with_a_funding_candidate()
        model = _model(monkeypatch, REGULAR_NEW_POST)
        await engine._phase5_new_post(agent)

        agent.state.consecutive_phase5_skips = 3
        await engine._phase5_new_post(agent)

        assert model.await_count == (1 if memo_enabled else 2)
        assert agent.state.consecutive_phase5_skips == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("memo_enabled", [True, False])
    async def test_a_reused_answer_is_refused_if_its_channel_is_no_longer_known(
        self, monkeypatch, memo_enabled,
    ):
        # The reused answer goes through the live checks: one that was
        # cap-rejected while its channel existed is refused by the
        # known-channel check (streak +1, no reset) once the channel is gone.
        monkeypatch.setattr(get_settings(), "phase5_noop_memo_enabled", memo_enabled)
        engine, agent = self._capped_agent_with_a_funding_candidate()
        engine._channel_visibility["side-room"] = "public"
        to_side_room = REGULAR_NEW_POST.replace('"general"', '"side-room"')
        model = _model(monkeypatch, to_side_room)
        await engine._phase5_new_post(agent)
        assert agent.state.consecutive_phase5_skips == 0

        del engine._channel_visibility["side-room"]
        agent.state.consecutive_phase5_skips = 3
        await engine._phase5_new_post(agent)

        assert model.await_count == (1 if memo_enabled else 2)
        assert agent.state.consecutive_phase5_skips == 4
        assert [c for c, _t, _x in _posts_by(engine, "a") if c == "side-room"] == []

    @pytest.mark.asyncio
    async def test_once_the_cap_no_longer_applies_the_agent_is_asked_again(
        self, monkeypatch,
    ):
        engine, agent = self._capped_agent_with_a_funding_candidate()
        model = _model(monkeypatch, REGULAR_NEW_POST)
        await engine._phase5_new_post(agent)
        posts_while_capped = _posts_by(engine, "a")

        monkeypatch.setattr(engine, "_count_today_posts", lambda _agent: 0)
        await engine._phase5_new_post(agent)

        assert model.await_count == 2
        assert len(_posts_by(engine, "a")) == len(posts_while_capped) + 1


class TestTheMemoIsBounded:
    def test_the_oldest_answer_is_evicted_past_the_cap(self):
        _engine_unused, agent = _engine()
        total = PHASE5_NOOP_MEMO_MAX + 5

        for i in range(total):
            SimulationEngine._phase5_remember_noop(agent, f"key-{i}", SKIP, False)

        memo = agent.state.phase5_noop_memo
        assert len(memo) == PHASE5_NOOP_MEMO_MAX
        assert "key-0" not in memo
        assert f"key-{total - 1}" in memo

    def test_an_answer_that_was_itself_reused_is_not_stored_again(self):
        _engine_unused, agent = _engine()

        SimulationEngine._phase5_remember_noop(agent, "key", SKIP, True)
        SimulationEngine._phase5_remember_noop(agent, None, SKIP, False)

        assert agent.state.phase5_noop_memo == {}


class TestMemoOnAndOffEndInTheSameState:
    """Same turns, a model that is a pure function of its prompt: the memo may
    only change how often the model is called, never where the agent ends up."""

    async def _run(self, monkeypatch, memo_enabled):
        monkeypatch.setattr(get_settings(), "phase5_noop_memo_enabled", memo_enabled)
        engine, agent = _blocked_agent_with_one_funding_post()
        reply_to_beta = (
            f'```json\n{{"action": "reply", "target_post_id": "{BETA}", '
            '"channel": "funding-opportunities", "post_type": "reply"}\n```\n'
            "<slack_message>\n:moneybag: PAR-22-222 — our screening platform fits this "
            "FOA's first aim; we would need a medicinal chemistry partner.\n"
            "</slack_message>\n"
        )
        calls = []

        async def model(system_prompt, messages, **_kwargs):
            calls.append(messages[0]["content"])
            return reply_to_beta if "BETA" in messages[0]["content"] else SKIP

        monkeypatch.setattr("src.agent.simulation.generate_agent_response", model)

        await engine._phase5_new_post(agent)          # ALPHA offered: skip
        await engine._phase5_new_post(agent)          # unchanged: skip
        _bank_funding_post(engine, agent, BETA, "BETA")
        await engine._phase5_new_post(agent)          # BETA offered: reply
        await engine._phase5_new_post(agent)          # ALPHA alone again: skip
        await engine._phase5_new_post(agent)          # unchanged: skip
        _reply_from_another_lab(engine, ALPHA, "1001.000000")
        await engine._phase5_new_post(agent)          # ALPHA thread grew: asked, skip
        await engine._phase5_new_post(agent)          # unchanged: skip
        return engine, agent, len(calls)

    @pytest.mark.asyncio
    async def test_the_agent_ends_in_the_same_state_with_fewer_model_calls(
        self, monkeypatch,
    ):
        on_engine, on_agent, on_calls = await self._run(monkeypatch, True)
        off_engine, off_agent, off_calls = await self._run(monkeypatch, False)

        assert off_calls == 7
        assert on_calls == 3
        assert _posts_by(on_engine, "a") == _posts_by(off_engine, "a")
        assert len(_posts_by(on_engine, "a")) == 1
        assert on_agent.state.interesting_posts == off_agent.state.interesting_posts
        assert on_agent.state.active_threads == off_agent.state.active_threads
        assert list(on_agent.state.active_threads) == [BETA]
        assert (
            on_agent.state.consecutive_phase5_skips
            == off_agent.state.consecutive_phase5_skips
            == 4
        )

    async def _run_capped(self, monkeypatch, memo_enabled):
        monkeypatch.setattr(get_settings(), "phase5_noop_memo_enabled", memo_enabled)
        engine, agent = _engine()
        _reach_daily_cap(engine, agent)
        _bank_funding_post(engine, agent, ALPHA, "ALPHA")
        reply_to_alpha = (
            f'```json\n{{"action": "reply", "target_post_id": "{ALPHA}", '
            '"channel": "funding-opportunities", "post_type": "reply"}\n```\n'
            "<slack_message>\n:moneybag: PAR-11-111 — our screening platform fits this "
            "FOA's first aim; we would need a medicinal chemistry partner.\n"
            "</slack_message>\n"
        )
        calls = []

        async def model(system_prompt, messages, **_kwargs):
            calls.append(messages[0]["content"])
            # Picks a regular post (which the cap rejects) until another lab
            # has replied in the funding thread, then replies there.
            return reply_to_alpha if "BBot" in messages[0]["content"] else REGULAR_NEW_POST

        monkeypatch.setattr("src.agent.simulation.generate_agent_response", model)

        await engine._phase5_new_post(agent)          # regular post: cap-rejected
        await engine._phase5_new_post(agent)          # unchanged: cap-rejected
        _reply_from_another_lab(engine, ALPHA, "1001.000000")
        await engine._phase5_new_post(agent)          # thread grew: funding reply
        return engine, agent, len(calls)

    @pytest.mark.asyncio
    async def test_a_capped_agent_ends_in_the_same_state_with_fewer_model_calls(
        self, monkeypatch,
    ):
        on_engine, on_agent, on_calls = await self._run_capped(monkeypatch, True)
        off_engine, off_agent, off_calls = await self._run_capped(monkeypatch, False)

        assert off_calls == 3
        assert on_calls == 2
        assert _posts_by(on_engine, "a") == _posts_by(off_engine, "a")
        funding_replies = [x for _c, t, x in _posts_by(on_engine, "a") if t == ALPHA]
        assert len(funding_replies) == 1
        assert on_agent.state.interesting_posts == off_agent.state.interesting_posts == []
        assert on_agent.state.active_threads == off_agent.state.active_threads
        assert list(on_agent.state.active_threads) == [ALPHA]
        assert (
            on_agent.state.consecutive_phase5_skips
            == off_agent.state.consecutive_phase5_skips
            == 0
        )
