"""Phase 5 asks for enough output that a funding reply is not cut off.

A response that hits ``max_tokens`` is re-sent whole at twice the cap, which
bills the full prompt a second time. Funding replies run to about 1,000 output
tokens, so a 1,000-token cap made that the common case on busy days.
"""

import pytest

from src.agent.agent import Agent
from src.agent.message_log import LogEntry
from src.agent.simulation import SimulationEngine
from src.agent.state import PostRef
from tests.fakes import FakeAnthropic, text_response

SKIP = '```json\n{"action": "skip"}\n```'


@pytest.mark.asyncio
async def test_phase5_requests_two_thousand_output_tokens_in_a_single_call(monkeypatch):
    agent = Agent("a", "ABot", "A PI")
    engine = SimulationEngine(agents=[agent], slack_clients={})
    engine.message_log.append(LogEntry(
        ts="1000.000000", channel="funding-opportunities", sender_agent_id="grantbot",
        sender_name="GrantBot", content=":moneybag: *Funding Opportunity* PAR-11-111",
        posted_at=1000.0, is_bot=True,
    ))
    agent.state.interesting_posts.append(PostRef(
        post_id="1000.000000", channel="funding-opportunities",
        sender_agent_id="grantbot", content_snippet=":moneybag: PAR-11-111",
        posted_at=1000.0,
    ))
    client = FakeAnthropic([text_response(SKIP)])
    monkeypatch.setattr("src.services.llm.get_anthropic_client", lambda: client)

    await engine._phase5_new_post(agent)

    assert [call["max_tokens"] for call in client.calls] == [2000]
