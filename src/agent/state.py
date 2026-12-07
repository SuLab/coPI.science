"""Per-agent state dataclasses for the turn-based simulation."""

import uuid
from collections import deque
from dataclasses import dataclass, field


@dataclass
class PostRef:
    """Reference to a top-level post in the message log."""

    post_id: str  # message timestamp (Slack ts)
    channel: str
    sender_agent_id: str
    content_snippet: str  # first ~200 chars for LLM context
    posted_at: float
    pi_priority: bool = False  # PI tagged this for engagement
    pi_context: str | None = None  # PI's comment when tagging
    foa_number: str | None = None  # FOA number extracted from funding posts


@dataclass
class ThreadState:
    """Tracks an active thread between two agents."""

    thread_id: str  # timestamp of root message
    channel: str
    other_agent_id: str
    message_count: int = 0
    has_pending_reply: bool = False  # other agent posted since last turn
    status: str = "active"  # active | proposed | closed
    abstracts_other: int = 0  # tool-use counters
    full_text: int = 0
    pi_context: str | None = None  # PI posted in this thread — their message
    message_count_offset: int = 0  # subtract from message_count for PI-reopened threads
    foa_number: str | None = None  # FOA number for funding threads
    funding_reject_count: int = 0  # drafts rejected by funding-rules validators
    authorship_reject_count: int = 0  # drafts rejected by the authorship guard
    empty_response_count: int = 0  # consecutive empty/unparseable Phase 4 replies
    # Cohort gate: True when `other_agent_id` is no longer a permitted sender for
    # the owning agent (membership changed, or — on every resumed run — the DB
    # state rebuild reconstructed the thread before the first gate recompute).
    # A grandfathered thread still gets Phase 4 replies so the conversation can
    # conclude, but it is barred from the reactive-priority tier so it cannot
    # outrank gate-compliant work. Cleared if the partner becomes permitted again.
    grandfathered: bool = False
    # Consecutive Slack post refusals (client connected, result is None — a
    # deterministic error like is_archived/not_in_channel/invalid_auth/
    # recurring msg_too_long). Mirrors authorship_reject_count's two-strike
    # backoff: without it a permanently-failing post regenerates an LLM reply
    # every turn forever and the thread can never reach the 12-message
    # timeout close. Reconstructed on rebuild from the trailing DB-only
    # (slack_ts IS NULL) rows this agent authored in the thread, capped at 2 —
    # see SimulationEngine._derive_post_failure_count.
    post_failure_count: int = 0
    # Consecutive AGENT TURNS this thread has spent parked (_is_parked_thread),
    # i.e. post_failure_count >= 2 and has_pending_reply False. Reset to 0 the
    # moment the thread stops being parked (the counterpart posts, or a
    # successful reply zeroes post_failure_count). Not persisted/reconstructed
    # on rebuild — a restart gives a still-parked thread a fresh count, which
    # only delays eviction by at most one restart's worth of turns; it never
    # un-parks a thread outright the way post_failure_count resetting would.
    # Drives PARKED_THREAD_MAX_TURNS eviction: a thread parked for
    # that many of the agent's own turns is dropped from active_threads
    # entirely — it generates no LLM work while parked, so leaving it in
    # active_threads forever wastes a permanent slot on a conversation that
    # only a restart's Phase 3 re-hydration or the counterpart posting again
    # can ever revive.
    parked_turns: int = 0


@dataclass
class ProposalRef:
    """A collaboration proposal awaiting PI review."""

    thread_id: str
    channel: str
    other_agent_id: str
    summary_text: str  # the :memo: Summary content
    proposed_at: float
    reviewed: bool = False
    thread_decision_id: uuid.UUID | None = None  # unifies the rebuild/tick review key


@dataclass
class AgentState:
    """Full mutable state for one agent during a simulation."""

    interesting_posts: list[PostRef] = field(default_factory=list)
    active_threads: dict[str, ThreadState] = field(default_factory=dict)  # thread_id -> ThreadState
    subscribed_channels: set[str] = field(default_factory=set)
    pending_proposals: list[ProposalRef] = field(default_factory=list)
    last_selected: float = 0.0
    last_seen_cursor: float = 0.0  # for scanning new posts since last turn
    # The cursor value at which Phase 2 started skipping regular posts because
    # the unreviewed-proposal block was active; None while not skipping. The
    # first scan after the block lifts catches up from here (bounded by
    # settings.scan_catchup_*). In memory only; a state rebuild re-seeds it at
    # 0.0 for an agent already blocked (SimulationEngine._seed_scan_skip_marker).
    scan_regular_skipped_since: float | None = None

    # Sliding-window LLM call ledger, maintained by Agent.record_api_call.
    # Distinct from Agent.api_call_count on purpose: api_call_count is LIFETIME
    # accounting (it feeds the run summary and SimulationRun.total_api_calls),
    # while call_times is the LIVE throttle and its entries age out. Only the
    # latter gates eligibility, which is why throttling can no longer be
    # permanent.
    call_times: deque[float] = field(default_factory=deque)

    # True while the agent is rate-limited. Tracked only so the transition into
    # throttling can be logged once instead of once per scheduler tick — a silent
    # throttle is what turned the original incident into a 2.5-hour undetected
    # outage.
    throttled: bool = False

    # Phase 5 throttling (state-change gate + skip backoff)
    consecutive_phase5_skips: int = 0
    last_phase5_action_time: float = 0.0  # last time Phase 5 was evaluated (gates the spontaneous-post timer)
    has_pi_directive: bool = False  # set when PI sends a message, cleared after Phase 5

    # Phase 5 no-op memo: digest of a restricted-mode Phase 5 prompt -> the
    # model's answer, kept only when that answer ended in a no-op (a skip, or an
    # action the block or the daily cap rejects). An identical prompt reuses the
    # answer instead of calling the model again. In memory only: a restart
    # clears it. See SimulationEngine._phase5_noop_memo_key.
    phase5_noop_memo: dict[str, str] = field(default_factory=dict)
