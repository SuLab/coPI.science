"""Application configuration from environment variables using Pydantic Settings."""

import logging
import math
import re
from functools import lru_cache
from typing import Literal

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

# Stock development secret. It signs session cookies (src/main.py), so shipping
# it to a real deployment yields forgeable admin sessions. The validator below
# refuses to start with it (or an empty value) outside dev.
INSECURE_SECRET_KEY = "insecure-dev-key-change-me"

# ENVIRONMENT values treated as non-production (the insecure default secret is
# tolerated with a warning). Anything else fails fast.
_DEV_ENVIRONMENTS = {"development", "dev", "local", "test"}

#: The `effort` levels claude-opus-5-5 accepts (Models API capabilities, measured
#: 2026-09-24). `assessment_chat_effort` outside this set falls back to "medium".
ASSESSMENT_CHAT_EFFORTS = ("low", "medium", "high", "xhigh", "max")

_MASK = "***REDACTED***"

# Field-name substrings that mark a setting whose ENTIRE value is a credential. Any
# such field with a non-empty value is masked in repr()/str() of the Settings object
# so an accidental log line or `repr(settings)` can't dump the ~130 secrets (SEC-19).
#
# Deliberately NOT hinted: "url"/"uri". Those fields carry a credential only inside
# their userinfo or query string, and blanking base_url or database_url wholesale
# would cost an operator the host they are actually pointed at — the first thing you
# read in a deploy postmortem. _redact_url_credentials masks them positionally
# instead. "passwd"/"credential" match no field today; they are here so a future
# `db_passwd` is covered on arrival rather than after the next audit.
_SECRET_NAME_HINTS = ("secret", "token", "key", "password", "passwd", "credential")

# A URL/DSN split into scheme, authority and everything after it.
_URL_RE = re.compile(
    r"(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*://)(?P<authority>[^/?#]*)(?P<rest>.*)",
    re.DOTALL,
)

# Query-parameter names whose value is a credential — libpq/asyncpg DSNs accept
# "?password=...". Narrower than _SECRET_NAME_HINTS on purpose: a Postgres URL also
# carries "?sslkey=/etc/ssl/client.key", a filename an operator needs to be able to
# read, so bare "key" is not enough of a signal on this side.
_URL_QUERY_SECRET_HINTS = (
    "password", "passwd", "secret", "token", "api_key", "apikey", "access_key",
    "credential",
)
_URL_QUERY_SECRET_RE = re.compile(
    r"(?P<sep>[?&])(?P<name>[^=&#\s]*(?:"
    + "|".join(_URL_QUERY_SECRET_HINTS)
    + r")[^=&#\s]*)=(?P<value>[^&#\s]+)",
    re.IGNORECASE,
)


def _redact_url_credentials(value: str) -> str:
    """Mask credentials embedded in a URL/DSN without hiding the rest of it.

    `database_url` is a credential-carrying field whose name matches none of
    `_SECRET_NAME_HINTS`, so `repr(settings)` printed the deployed DSN — password
    included — verbatim. Masking only the password component (the same choice
    SQLAlchemy makes in ``URL.render_as_string(hide_password=True)``) keeps the
    scheme/host/port/database legible, which is the diagnostic value of the field.

    Left deliberately untouched, so that the mask always means "a real credential is
    hidden here" rather than "this field might have one":

    * A URL with no userinfo (``postgresql://host/db``). There is no secret in it;
      masking would destroy the only useful diagnostic and would make the mask
      ambiguous about whether a password is configured at all.
    * A bare userinfo with no ``":"`` (``postgresql://copi@host/db``) — that is a
      username, not a credential. A URL whose userinfo *is* the credential
      (``https://<token>@host``) would live in a ``*_token`` field and be masked
      whole by name.
    * A present-but-empty password (``postgresql://copi:@host/db``), mirroring the
      empty-value rule on the name-based path.

    Non-URL strings are returned unchanged, so this is safe to run over every field.
    """
    m = _URL_RE.match(value)
    if not m:
        return value
    authority = m.group("authority")
    if "@" in authority:
        userinfo, _, host = authority.rpartition("@")
        user, sep, password = userinfo.partition(":")
        if sep and password:
            authority = f"{user}:{_MASK}@{host}"
    rest = _URL_QUERY_SECRET_RE.sub(
        lambda q: f"{q['sep']}{q['name']}={_MASK}", m.group("rest")
    )
    return f"{m['scheme']}{authority}{rest}"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Deployment environment. "development" (default) tolerates the insecure
    # default SECRET_KEY; any other value (e.g. "production") fails fast.
    environment: str = "development"

    # ORCID OAuth
    orcid_client_id: str = ""
    orcid_client_secret: str = ""
    orcid_redirect_uri: str = "http://localhost:8000/auth/callback"

    # Microsoft sign-in for staff (docs/specs/2026-10-13-microsoft-staff-sign-in-design.md
    # §5.2). Plain strings: src/services/microsoft_identity.py::load_config validates them in
    # create_app() only, so a bad value stops the web app but never the worker or the agent,
    # which load the same .env. An empty MICROSOFT_CLIENT_ID keeps the feature off.
    microsoft_client_id: str = ""
    microsoft_redirect_uri: str = ""
    # Comma-separated tenant GUIDs. A str, not a list: pydantic-settings JSON-decodes list
    # fields from the environment, and "a,b" would stop every process.
    microsoft_allowed_tenant_ids: str = ""
    # Base64 of the PEM certificate uploaded to the app registration (public).
    microsoft_certificate_b64: str = ""
    # Base64 of the PEM RSA private key. Masked in repr by its name ("key").
    microsoft_private_key_b64: str = ""

    # Database
    database_url: str = "postgresql+asyncpg://copi:copi@localhost:5432/copi"

    # Anthropic
    anthropic_api_key: str = ""

    # NCBI
    ncbi_api_key: str = ""
    # Sent as `email=` on every E-utilities request. NCBI requires it (with `tool=`)
    # and throttles or blocks unidentified clients. Falls back to ses_sender_email.
    ncbi_contact_email: str = ""
    # OpenAlex: this deployment's own free key (openalex.org/settings/api). Without one,
    # OpenAlex serves only the first page of a list (200 works), so a PI with more works
    # fails the corpus's OpenAlex stage. Sent as a Bearer header (src/services/openalex_auth.py).
    openalex_api_key: str = ""
    # SEC EDGAR, for company discovery (spec §7.6). Sent verbatim as the User-Agent of
    # every SEC request; SEC's fair-access rules require "<Company Name> <admin email>".
    # Its contact address is also the contact in the Wikidata User-Agent. Empty = no SEC
    # and no Wikidata lookups: suggestions carry "funding lookup unavailable". The
    # operator supplies the address; nothing defaults to a personal one. Read by the
    # worker: a change needs `$DC up -d --force-recreate worker`.
    sec_user_agent: str = ""

    # USPTO prior-art search — hub-only tool. Name contains "key" so it is
    # auto-redacted in repr(settings). US filings only.
    #
    # The endpoint is the USPTO Open Data Portal (api.uspto.gov): PatentsView
    # decommissioned search.patentsview.org in its 2026-03-20 migration to ODP.
    # `uspto_api_key` is the correct name; `patentsview_api_key` is kept as a
    # fallback so an existing .env value keeps working (the same key is accepted
    # by api.uspto.gov). See src/services/patents.py.
    uspto_api_key: str = ""
    patentsview_api_key: str = ""

    # App
    secret_key: str = INSECURE_SECRET_KEY
    base_url: str = "http://localhost:8000"
    # Secure by default: session cookies carry the Secure flag (https_only), so
    # they are never sent over plain HTTP. Local HTTP development must opt in
    # explicitly with ALLOW_HTTP_SESSIONS=true.
    allow_http_sessions: bool = False

    # Slack app-configuration token (xoxe-...) used to create bot apps via the
    # Manifest API during provisioning. These seed the first rotation; the
    # rotated pair is persisted in the AppSetting KV table (Slack rotates the
    # config token on every use). See src/services/slack_provisioning.py.
    slack_config_token: str = ""
    slack_config_refresh_token: str = ""

    # Master switch for all Slack integration. None = auto-detect (Slack is on
    # iff at least one agent has a usable bot token); set SLACK_ENABLED=false to
    # force the DB-only mode where the local database is the sole conversation
    # store and no Slack API calls are made. See specs/local-db-conversations.md.
    slack_enabled: bool | None = None

    # AWS SES
    aws_region: str = "us-east-2"
    ses_sender_email: str = "noreply@copi.science"
    # Comma-separated recipient allowlist. Empty = send to everyone.
    outbound_email_allowlist: str = ""

    # Slack bot tokens — one per agent
    slack_bot_token_su: str = ""
    slack_bot_token_wiseman: str = ""
    slack_bot_token_lotz: str = ""
    slack_bot_token_cravatt: str = ""
    slack_bot_token_grotjahn: str = ""
    slack_bot_token_petrascheck: str = ""
    slack_bot_token_ken: str = ""
    slack_bot_token_racki: str = ""
    slack_bot_token_saez: str = ""
    slack_bot_token_wu: str = ""
    slack_bot_token_ward: str = ""
    slack_bot_token_briney: str = ""
    slack_bot_token_forli: str = ""
    slack_bot_token_deniz: str = ""
    slack_bot_token_lairson: str = ""
    slack_bot_token_badran: str = ""
    slack_bot_token_kern: str = ""
    slack_bot_token_lasker: str = ""
    slack_bot_token_lippi: str = ""
    slack_bot_token_macrae: str = ""
    slack_bot_token_maillie: str = ""
    slack_bot_token_miller: str = ""
    slack_bot_token_mravic: str = ""
    slack_bot_token_paulson: str = ""
    slack_bot_token_pwu: str = ""
    slack_bot_token_seiple: str = ""
    slack_bot_token_williamson: str = ""
    slack_bot_token_wilson: str = ""
    slack_bot_token_millar: str = ""
    # UCSF (Cabo retreat)
    slack_bot_token_sali: str = ""
    slack_bot_token_larabell: str = ""
    slack_bot_token_zaro: str = ""
    slack_bot_token_roe: str = ""
    slack_bot_token_santi: str = ""
    slack_bot_token_wells: str = ""
    slack_bot_token_echeverria: str = ""
    slack_bot_token_fraser: str = ""
    slack_bot_token_craik: str = ""
    slack_bot_token_stroud: str = ""
    slack_bot_token_minor: str = ""
    slack_bot_token_manglik: str = ""
    slack_bot_token_susa: str = ""
    slack_bot_token_capra: str = ""
    # Additional PIs (post-Cabo)
    slack_bot_token_kim: str = ""
    slack_bot_token_azumaya: str = ""
    slack_bot_token_nomura: str = ""
    slack_bot_token_yeager: str = ""
    slack_bot_token_moore: str = ""
    slack_bot_token_young: str = ""
    # Onboarding batch 2026-06 (newuserlist01/02)
    slack_bot_token_achatterjee: str = ""
    slack_bot_token_bollong: str = ""
    slack_bot_token_chatterjee: str = ""
    slack_bot_token_chen: str = ""
    slack_bot_token_chin: str = ""
    slack_bot_token_ckim: str = ""
    slack_bot_token_cliu: str = ""
    slack_bot_token_cochran: str = ""
    slack_bot_token_corey: str = ""
    slack_bot_token_cornish: str = ""
    slack_bot_token_diercks: str = ""
    slack_bot_token_ding: str = ""
    slack_bot_token_ellman: str = ""
    slack_bot_token_good: str = ""
    slack_bot_token_gray: str = ""
    slack_bot_token_hsiehwilson: str = ""
    slack_bot_token_johnsson: str = ""
    slack_bot_token_lemke: str = ""
    slack_bot_token_liu: str = ""
    slack_bot_token_lyssiotis: str = ""
    slack_bot_token_mehta: str = ""
    slack_bot_token_pei: str = ""
    slack_bot_token_pezacki: str = ""
    slack_bot_token_schen: str = ""
    slack_bot_token_schultz: str = ""
    slack_bot_token_shao: str = ""
    slack_bot_token_shokat: str = ""
    slack_bot_token_ting: str = ""
    slack_bot_token_wang: str = ""
    slack_bot_token_williams: str = ""
    slack_bot_token_winssinger: str = ""
    slack_bot_token_wliu: str = ""
    slack_bot_token_xiao: str = ""
    slack_bot_token_yang: str = ""
    # Onboarding batch 3 — Schultz reunion attendees (2026-06-06)
    slack_bot_token_mcnamara: str = ""
    slack_bot_token_watanabe: str = ""
    slack_bot_token_summerer: str = ""
    slack_bot_token_vranken: str = ""
    slack_bot_token_wemmer: str = ""
    slack_bot_token_zhou: str = ""
    slack_bot_token_dyoung: str = ""
    slack_bot_token_brustad: str = ""
    slack_bot_token_gan: str = ""
    slack_bot_token_larman: str = ""
    slack_bot_token_wurdak: str = ""
    slack_bot_token_ulrich: str = ""
    slack_bot_token_luesch: str = ""
    slack_bot_token_ai: str = ""
    slack_bot_token_gildersleeve: str = ""
    slack_bot_token_mills: str = ""
    slack_bot_token_xie: str = ""
    slack_bot_token_guo: str = ""
    slack_bot_token_liao: str = ""
    slack_bot_token_jwang: str = ""
    slack_bot_token_hogenesch: str = ""
    slack_bot_token_lee: str = ""
    slack_bot_token_alfonta: str = ""
    slack_bot_token_meijler: str = ""
    slack_bot_token_koh: str = ""
    slack_bot_token_goto: str = ""
    slack_bot_token_lin: str = ""
    slack_bot_token_zuckermann: str = ""
    slack_bot_token_rwang: str = ""
    slack_bot_token_mehl: str = ""
    slack_bot_token_cherry: str = ""
    slack_bot_token_schiller: str = ""
    slack_bot_token_santoro: str = ""
    slack_bot_token_cropp: str = ""
    slack_bot_token_scanlan: str = ""
    slack_bot_token_xchen: str = ""
    slack_bot_token_xwu: str = ""
    slack_bot_token_zhang: str = ""
    slack_bot_token_chang: str = ""
    slack_bot_token_yliu: str = ""
    slack_bot_token_magliery: str = ""

    # LLM models
    #
    # Opus 4.6 -> Opus 5 and Sonnet 4.6 -> Sonnet 5 (2026-08-19). Two silent
    # default changes came with that swap and are handled in src/services/llm.py
    # rather than here, because they are request-shape concerns, not model names:
    #
    #  1. Adaptive thinking is ON when `thinking` is omitted on both Opus 5 and
    #     Sonnet 5; on the 4.6 pair, omitting it meant thinking-off. `max_tokens`
    #     is a hard cap on thinking + text TOGETHER, and this codebase already
    #     truncated 11 times in a 19-minute run at the old budgets, so an
    #     implicit switch to thinking-on would have made truncation routine.
    #     `llm.py` therefore sets `thinking` explicitly at every call site.
    #  2. The 4.7-generation tokenizer produces ~30% more tokens for the same
    #     text, so max_tokens tuned against 4.6 truncates sooner. The tight
    #     budgets were raised to compensate (see the call sites).
    #
    # Do NOT append date suffixes to these IDs — the bare strings are complete.
    llm_profile_model: str = "claude-opus-5"
    llm_agent_model: str = "claude-sonnet-5"
    llm_agent_model_opus: str = "claude-opus-5"
    llm_review_model: str = "claude-opus-5"  # review bot, worker-side

    # Assessment chat (docs/specs/2026-09-24-assessment-chat-design.md §10.1). The
    # chat model must support adaptive thinking, `effort` and citations, and must be
    # priced in src/services/llm_pricing.py: an unpriced model would make the daily
    # dollar ceilings blind, so the ask route refuses it (503 model_unpriced).
    llm_assessment_chat_model: str = "claude-opus-5-5"

    # Company discovery's COI founder extraction (spec
    # docs/specs/2026-10-02-hub-1-10-summary-risks-gates-design.md, O14): one
    # call per gated competing-interest statement, through `llm.abeta_create`
    # with the server-side refusal fallback. Must be priced in
    # src/services/llm_pricing.py (claude-opus-5-5 is). Opus 5.5 cannot disable
    # thinking, so the caller passes `thinking` explicitly.
    llm_coi_model: str = "claude-opus-5-5"

    # The simulation engine's model calls go through the server-side refusal
    # fallback (`llm.abeta_create`, betas=["server-side-fallback-2026-07-01"],
    # fallbacks="default"), so a request the configured model declines is
    # re-run on a fallback model inside the SAME call instead of coming back
    # empty.
    #
    # Enabled in PRODUCTION from 2026-10-09 by operator decision, through
    # `.env`, NOT here. A refusal used to cost an entire interview: run
    # 652a6102's hub declined one DECIDE turn twice, the 2-strike back-off
    # abandoned the interview, and the verdict was lost — reproducibly, on the
    # same content, on a later resume too. Which model actually answered is
    # recorded per verdict in `opportunity_assessments.served_by_model` (0063),
    # because a fallback changes a verdict's provenance and that must not have
    # to be inferred from the run config.
    #
    # The CODE default stays False because turning it on adds `betas` and
    # `fallbacks` to every request, and `tests/characterization/
    # test_prompt_freeze_gm.ambr` pins the request kwargs of the frozen prompt
    # suite byte for byte. That suite's own rules forbid regenerating it for
    # anything but a named, owner-approved prompt change, and an opt-in
    # transport switch is not one. Defaulting False keeps the frozen path the
    # default path; `.env` is where a deployment opts in, which also makes the
    # choice visible and revertible with a container recreate.
    #
    # The engine never chooses the fallback model itself — `fallbacks="default"`
    # lets the server route by refusal category.
    engine_refusal_fallback_enabled: bool = False
    # Company discovery's COI extraction ceiling (spec docs/specs/2026-10-05-pi-profile-
    # remediation-design.md §6.2, D36): dollars per rolling 24 h, counted from
    # company_discovery_usage (a call in flight at its reservation, a settled one at its
    # priced usage). At the ceiling the job defers itself until the budget frees.
    company_discovery_daily_usd_limit: float = 20.0
    # Kill switch. `.env` is read when a container is CREATED, so changing it needs
    # `$DC up -d --force-recreate blackbird-app`, not a restart.
    assessment_chat_enabled: bool = True
    # A Literal, not a str: an unknown value is replaced (with a WARNING) by
    # `_known_chat_effort` below rather than refusing to start. Keep the Literal and
    # ASSESSMENT_CHAT_EFFORTS identical (tests/unit/test_assessment_chat_settings.py).
    assessment_chat_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    # Per rolling 24 h, counted from the content-free usage ledger — so neither
    # Clear nor a restart resets them.
    assessment_chat_daily_question_limit: int = 100  # per user
    assessment_chat_daily_user_usd_limit: float = 20.0
    assessment_chat_daily_total_usd_limit: float = 100.0
    assessment_chat_max_question_chars: int = 4000
    assessment_chat_max_turns: int = 50  # per (assessment, user, tier) conversation
    # The project chat's kill switch, default off; recreate blackbird-app to change it
    # (the worker does not read it). The project chat also needs ASSESSMENT_CHAT_ENABLED,
    # and shares every other assessment_chat_* setting: model, effort and the daily limits,
    # which one ledger counts across both chats. max_turns is per (project, user, tier).
    project_chat_enabled: bool = False

    # The drawer's per-assessment opening questions (docs/operations/assessment-chat.md,
    # "Opening questions"), generated by the worker while it is idle. Claude Opus 5, not
    # the chat's 5.5: 5.5's biology classifier declined every chat question asked in
    # production (served by the claude-opus-5 fallback) and 36 of 37 hub requests in the
    # 2026-09-28 replay, and each declined attempt can still bill. Must be priced in
    # src/services/llm_pricing.py, or nothing is generated. Off with
    # ASSESSMENT_CHAT_SUGGESTIONS_ENABLED=false (or the chat's own kill switch); the page
    # then shows the template questions.
    llm_assessment_chat_suggestions_model: str = "claude-opus-5"
    assessment_chat_suggestions_enabled: bool = True
    # Rolling 24 h, counted from the suggestion rows' own usage; separate from the chat's
    # ceilings, which only questions count. One assessment costs about $0.50.
    assessment_chat_suggestions_daily_usd_limit: float = 30.0

    # The Interviews page's one line per post, generated by the worker for each finished
    # interview (src/services/trajectory_generation.py). Claude Opus 5 for the same
    # reason as the opening questions above; must be priced in
    # src/services/llm_pricing.py, or nothing is generated. Off with
    # INTERVIEW_TRAJECTORIES_ENABLED=false (the page then shows each post's first
    # sentence). The ceiling is rolling 24 h over the trajectory rows' own usage.
    llm_interview_trajectories_model: str = "claude-opus-5"
    interview_trajectories_enabled: bool = True
    interview_trajectories_daily_usd_limit: float = 10.0

    # BlackbirdBot projects (the projects prototype). Projects start and stop from
    # /workspace/simulation, not from a setting. The worker researches each requested project
    # with LLM_PROJECT_RESEARCH_MODEL, which must be priced in src/services/llm_pricing.py,
    # or nothing is researched; PROJECT_RESEARCH_ENABLED=false stops the research step
    # alone. There is no dollar ceiling; every call is still recorded in hub_project_calls.
    # A research session runs at most PROJECT_RESEARCH_MAX_TOOL_ROUNDS tool rounds, and the
    # worker researches up to PROJECT_RESEARCH_CONCURRENCY projects at once. The
    # removed HUB_PROJECTS_ENABLED, PROJECT_INTERVAL_HOURS and
    # PROJECT_RESEARCH_DAILY_USD_LIMIT are ignored if still set (extra="ignore").
    project_research_enabled: bool = True
    llm_project_research_model: str = "claude-opus-5"
    project_research_max_tool_rounds: int = 8
    # Owner decision D66 (2026-10-28): the worker researches up to this many projects at once
    # (clamped to 1..8, RESEARCH_MAX_LANES in src/services/project_research.py).
    project_research_concurrency: int = 3

    # Landscaping pipeline (spec §9.1, §12.3, §13.5). Models are priced in
    # src/services/llm_pricing.py; never claude-opus-5-5 or the dated Haiku 4.5 id (L17).
    landscape_enabled: bool = False
    landscape_screen_model: str = "claude-sonnet-5"
    landscape_extract_model: str = "claude-sonnet-5"
    landscape_triage_model: str = "claude-sonnet-5"
    landscape_deep_model: str = "claude-opus-5"
    landscape_rerank_model: str = "claude-opus-5"
    landscape_label_model: str = "claude-opus-5"
    landscape_final_model: str = "claude-opus-5"
    landscape_similarity_model: str = "claude-opus-5"
    landscape_audit_model: str = "claude-opus-5"
    # Ordered fallback chain; a request skips the model that refused (D42).
    landscape_fallback_models: list[str] = ["claude-opus-5", "claude-opus-4-8"]
    llm_landscape_chat_model: str = "claude-opus-5"
    # None means no daily dollar cap; a set value must be finite and positive (spec §12.3).
    landscape_daily_usd_cap: float | None = None
    landscape_batch_min_items: int = 500
    landscape_batch_max_wait_minutes: int = 60
    landscape_batch_poll_seconds: int = 300
    # "api" sends the batched stages as Message Batches; "sync" runs each batch item as its own
    # Messages call at the full rate (src/landscaping/batches.py), for an organization whose
    # Batches endpoint is unavailable (HIPAA-configured, measured 2026-11-16).
    landscape_batch_mode: Literal["api", "sync"] = "api"
    # No sign-in at all: ORCID and Microsoft sign-in are off, and the Landscape list and
    # opportunity pages open read-only to anyone who reaches the site (src/web/open_view.py).
    # For a closed network only (the Scripps test stack); never production.
    landscape_open_view: bool = False
    # S9, the final assessment. Off on the Scripps test stack (owner decision 2026-11-24): no
    # S9 call is made and the pages rank opportunities by S7 alone (src/landscaping/s9_switch.py).
    landscape_final_enabled: bool = True
    # The rubric document this process loads at import (src/services/blackbird_rubric.py).
    # The Scripps test stack names prompts/rubric/scripps-rubric.toml, the same rubric with
    # no funder-specific wording (docker-compose.scripps.yml sets it).
    rubric_path: str = "prompts/rubric/blackbird-rubric.toml"
    # The Scripps test stack: the landscaping worker gives no model work to an epoch whose
    # stored judging inputs name the funder or a grant size (src/landscaping/wording.py), so
    # an epoch written before the wording change makes no further call while its
    # replacement is built. Off by default: production is unchanged.
    landscape_wording_guard: bool = False
    landscape_sync_concurrency: int = 4
    landscape_running_stale_minutes: int = 30
    landscape_reject_audit_size: int = 100
    # Requests per second, applied through each client's set_min_interval (D58).
    landscape_ncbi_max_rps: float = 3.0
    landscape_europepmc_max_rps: float = 1.0
    landscape_bioc_max_rps: float = 3.0
    landscape_pubtator_max_rps: float = 3.0
    landscape_openfda_daily_requests: int = 1000
    landscape_window_days: int = 1096
    landscape_cut_fraction: float = 0.01
    landscape_chat_enabled: bool = False
    landscape_chat_daily_usd_limit: float = 50.0

    # Worker
    worker_poll_interval: int = 5  # seconds

    # Simulation parameters
    active_thread_threshold: int = 3        # per-agent max active threads
    max_thread_messages: int = 12           # system-enforced thread close
    # Channels (by NAME, comma-separated) that receive the engine-authored
    # run-start announcement when a --fresh run begins. Default: the six
    # seeded channels plus assessments-summary — the simulation's own
    # channels, deliberately not the whole workspace
    # (tests/unit/test_run_marker.py pins the equivalence to SEEDED_CHANNELS,
    # which config.py must not import). Empty string disables the
    # announcement. The message body is prompts/run_start_announcement.md;
    # the :checkered_flag: sentinel line is prepended by code and both
    # Slack-ingest paths drop messages carrying it. See
    # src/agent/run_marker.py.
    run_start_announce_channels: str = (
        "general,drug-repurposing,structural-biology,aging-and-longevity,"
        "single-cell-omics,chemical-biology,assessments-summary"
    )
    turn_delay_seconds: float = 0.0         # pause between turns
    phase5_skip_probability: float = 0.0    # chance agent skips new post
    lab_daily_post_cap: int = 1  # pi_lab: one pitch per day (design §9)
    # Two-lane concurrent scheduler: max reply-lane tasks in flight at once.
    # 1 means concurrency is off — the reply lane processes one thread reply
    # at a time, same as today's sequential behaviour. Task 13 of
    # docs/plans/2026-08-14-two-lane-concurrent-scheduler.md consumed this;
    # its Task 14 raised it to 4 once the adversarial concurrency tests
    # (tests/integration/test_concurrent_thread_safety.py) were green — see
    # that file for the evidence. The .env on the
    # deployed host does not set REPLY_LANE_MAX_IN_FLIGHT, so this default is
    # what production actually gets. Rollback: set REPLY_LANE_MAX_IN_FLIGHT=1
    # and recreate the agent container — no code change, no migration.
    reply_lane_max_in_flight: int = 4
    # DB pool for the AGENT process. The default (5 + 10) predates concurrency;
    # each in-flight reply task can hold a session, and the loop's own pollers
    # and flushers need headroom on top, so the pool must exceed
    # reply_lane_max_in_flight by a margin. Past the ceiling, checkout blocks
    # for pool_timeout and then raises — and the assessment/decision/log writers
    # catch and log, so exhaustion looks like silently missing rows.
    db_pool_size: int = 25
    db_max_overflow: int = 10
    phase5_spontaneous_interval: float = 20.0  # minutes before allowing a spontaneous Phase 5
    phase5_spontaneous_interval_max_multiplier: int = 5  # cap for skip-backoff stretch
    max_abstracts_other_per_thread: int = 10
    max_full_text_per_thread: int = 2

    # The authorship-claim check (the 2026-10-15 publication-handling design §11, C7).
    # "log" records every check in authorship_claim_checks and changes nothing a model
    # or Slack sees; "enforce" also blocks a rejected pi_lab post, feeds the reason into
    # that lab's next draft, and strips ungrounded working-memory lines. Scout-hub
    # agents are always "log" (src/agent/claim_check.py::effective_mode). A Literal:
    # an unknown value is replaced, with a WARNING, by `_known_claim_check_mode`.
    # `.env` is read when a container is CREATED: a change needs
    # `$DC up -d --force-recreate agent`, with no live run.
    authorship_claim_check_mode: Literal["log", "enforce"] = "log"

    # Panel notes — a THIN one-line note the hub posts into the interview thread
    # each time it successfully consults a specialist, so a human watching Slack
    # can see the panel being engaged instead of only its silent effect on a
    # verdict written hours later. Signal-level ONLY (domain, verdict signal, the
    # question asked); the opinion body, concerns, questions_to_ask and
    # confidence are never posted — an interview thread is visible to every lab
    # in the workspace, and an opinion paraphrases the PI's confidential
    # statements and the internal rubric. See
    # `src/agent/specialists.py::format_panel_note`, which takes only the three
    # publishable fields so the rest cannot leak through it by accident.
    #
    # Read at POST time, not at startup, so flipping it in `.env` + recreating
    # the agent container turns notes off with no rebuild and no code change.
    # Agents never read these rows regardless of this flag — every agent-facing
    # MessageLog read excludes `phase='panel_note'` (see src/agent/message_log.py).
    panel_notes_in_thread: bool = True

    # Cohort isolation — when True, an agent only acts on posts/threads/tags from
    # agents that share at least one cohort with it. When False (default), the
    # roster is all-vs-all as before. Humans, PI-created private channels and
    # already-open threads always pass the gate.
    # See specs/cohort-system-v2.md §5.
    cohort_isolation_enabled: bool = False
    # What happens to an agent that belongs to no cohort while isolation is on:
    #   "open"     — unrestricted (default). Enabling isolation is then safe even
    #                with zero cohorts defined: nothing changes until an admin
    #                actually builds a topology.
    #   "isolated" — the agent sees only humans. Cohort membership becomes
    #                mandatory to participate. Guarded by the startup preflight
    #                (src.services.cohorts.preflight_reason): with zero cohorts
    #                defined this policy would silence the entire roster, so it
    #                is refused and isolation is forced off with an ERROR.
    # See specs/cohort-system-v2.md §5.2 / §5.3.
    cohort_default_policy: Literal["open", "isolated"] = "open"

    # Load-proportional rate limiter. Replaces the cumulative --budget cap as the
    # LIVE throttle: allowance = llm_calls_per_load_per_window * _agent_load(agent),
    # measured over a sliding llm_rate_window_seconds.
    #
    # A rate self-heals — a throttled agent is eligible again as the window slides
    # — where a cumulative cap benches permanently, and, because _rebuild_agent_state
    # restores api_call_count from llm_call_logs, benches permanently ACROSS
    # RESTARTS. That is what took the blackbird hub off the air for 161 turns.
    #
    # Calibrated against run 4f1e8395: a spoke ran ~0.27 calls/10min and the hub
    # ~2.6, so 8 leaves a spoke ~30x headroom while tripping a runaway (back-to-back
    # calls) in ~25s. Lower this to tighten it.
    #
    # The hub's ceiling depends on active_thread_threshold, which _agent_load
    # clamps to. At the IN-CODE default of 3 a hub gets at most 3 * 8 = 24 calls
    # per window (and 3x the selection weight of an idle spoke). The deployed
    # blackbird .env raises active_thread_threshold to 12, which is where the
    # often-quoted 96/window and 12x weight come from — a fresh checkout gets
    # neither. Raise active_thread_threshold, not this number, to widen a hub.
    # See docs/specs/2026-08-06-hub-budget-scheduler-design.md §4.2 / §5.
    llm_rate_window_seconds: int = 600
    llm_calls_per_load_per_window: int = 8

    # The hub's own ceiling. It is on an unpaced lane, so the per-load allowance
    # no longer applies to it; this is a BRAKE, not a budget. Measured hub rate
    # was ~2.6 calls/10min, so 600 is unreachable in normal operation and only
    # trips a runaway.
    hub_llm_calls_per_window: int = 600

    def __repr_args__(self):
        """Redact credential-valued fields in repr()/str().

        Pydantic v2 routes both ``repr(settings)`` and ``str(settings)`` through
        ``__repr_args__`` (``BaseModel.__str__`` -> ``__repr_str__`` ->
        ``__repr_args__``; verified against pydantic 2.13 and asserted in
        tests/unit/test_config_secret_redaction.py), so masking here closes the
        only described leak path for SEC-19 (an accidental log/repr of the
        settings object) with no change to how any field is *read*. Fields keep
        their plain ``str`` type, avoiding a ``.get_secret_value()`` churn across
        ~130 call sites; a deliberate reader of a specific attribute still gets
        the real value.

        Two rules, because credentials arrive in two shapes:

        1. Whole-value secrets, recognised by field name (``_SECRET_NAME_HINTS``)
           — the ~130 bot tokens, API keys, the signing key.
        2. Credentials embedded in an otherwise-public URL/DSN, recognised by
           value shape (``_redact_url_credentials``) — ``database_url``, whose
           name matches no hint. Masked positionally so the host and database
           stay readable.

        Still out of scope, by design: ``model_dump()`` returns everything in the
        clear. The invariant that keeps that safe is tested in
        tests/unit/test_slack_tokens.py (nothing in src/ dumps a settings object).
        """
        for name, value in super().__repr_args__():
            if value and any(h in str(name).lower() for h in _SECRET_NAME_HINTS):
                yield name, _MASK
            elif value and isinstance(value, str):
                yield name, _redact_url_credentials(value)
            else:
                yield name, value

    @model_validator(mode="after")
    def _guard_secret_key(self) -> "Settings":
        """Fail fast when the insecure default secret would be used in prod.

        The default (or an empty) SECRET_KEY signs forgeable session cookies.
        Outside a development environment this raises at
        startup so a misconfigured deploy never comes up; in development it is
        tolerated with a warning so local runs stay friction-free.
        """
        if not self.secret_key or self.secret_key == INSECURE_SECRET_KEY:
            if self.environment.strip().lower() not in _DEV_ENVIRONMENTS:
                raise ValueError(
                    "SECRET_KEY is missing or set to the insecure development "
                    f"default while ENVIRONMENT={self.environment!r}. Generate a "
                    "strong random value (e.g. `python -c \"import secrets; "
                    "print(secrets.token_urlsafe(48))\"`) and set SECRET_KEY "
                    "before deploying — see .env.example."
                )
            logger.warning(
                "Using the insecure default SECRET_KEY (ENVIRONMENT=%s). "
                "Acceptable for local development only.",
                self.environment,
            )
        return self

    @model_validator(mode="after")
    def _guard_rate_limiter_settings(self) -> "Settings":
        """Clamp non-positive rate-limiter settings back to their defaults.

        Both fields are divisors of behaviour, not knobs with a meaningful zero:

        - ``llm_calls_per_load_per_window`` <= 0 makes ``len(times) < allowance``
          false for every agent forever, so nobody is ever eligible. The engine no
          longer exits on that (it backs off and retries), which means a typo'd
          ``0`` buys a silent, permanently idle run;
        - ``llm_rate_window_seconds`` <= 0 collapses the window to a point, so
          every recorded call is expired and the limiter never fires at all.

        Clamping rather than raising matches ``roles.py``'s treatment of the
        per-role override (warn, fall back) and keeps a bad value from taking the
        whole deployment down. The WARNING names the setting so the cause is
        greppable — the failure mode this guards against is otherwise invisible.
        """
        for name in ("llm_calls_per_load_per_window", "llm_rate_window_seconds"):
            value = getattr(self, name)
            if value <= 0:
                fallback = type(self).model_fields[name].default
                logger.warning(
                    "%s must be a positive int, got %r — falling back to %r. "
                    "The LLM rate limiter would otherwise never let any agent "
                    "take a turn.",
                    name.upper(), value, fallback,
                )
                setattr(self, name, fallback)
        return self

    @field_validator("assessment_chat_effort", mode="before")
    @classmethod
    def _known_chat_effort(cls, value: object) -> object:
        """An effort level the model does not accept would 400 every request, so an
        unknown value costs a WARNING and falls back to "medium" instead of refusing
        to start — the warn-and-fall-back treatment of ``_guard_rate_limiter_settings``.
        """
        if value in ASSESSMENT_CHAT_EFFORTS:
            return value
        logger.warning(
            "ASSESSMENT_CHAT_EFFORT must be one of %s, got %r — falling back to 'medium'.",
            ", ".join(ASSESSMENT_CHAT_EFFORTS), value,
        )
        return "medium"

    @field_validator("authorship_claim_check_mode", mode="before")
    @classmethod
    def _known_claim_check_mode(cls, value: object) -> object:
        """Strip and lower-case the mode; anything but "log" or "enforce" costs a
        WARNING and falls back to "log", never to enforcement."""
        if isinstance(value, str) and value.strip().lower() in ("log", "enforce"):
            return value.strip().lower()
        logger.warning(
            "AUTHORSHIP_CLAIM_CHECK_MODE must be 'log' or 'enforce', got %r — "
            "falling back to 'log'.",
            value,
        )
        return "log"

    @field_validator("landscape_daily_usd_cap")
    @classmethod
    def _landscape_cap_finite_positive(cls, value: float | None) -> float | None:
        """None disables the cap; any set value must be finite and positive (spec §12.3).
        Unlike the warn-and-fall-back limits, a bad cap fails startup: falling back to
        "no cap" would silently remove the guard."""
        if value is not None and (not math.isfinite(value) or value <= 0):
            raise ValueError(
                f"LANDSCAPE_DAILY_USD_CAP must be a finite positive number, got {value!r}."
            )
        return value

    @model_validator(mode="after")
    def _guard_assessment_chat_settings(self) -> "Settings":
        """Fall back to the default for an assessment-chat or company-discovery limit that cannot work.

        Same warn-and-fall-back treatment as ``_guard_rate_limiter_settings``: a typo'd
        ``.env`` value should cost a WARNING, not the feature. A non-positive cap,
        ceiling or size limit would refuse every question.

        A non-finite value (``nan``/``inf``, which pydantic accepts for a float
        field) is not warned-and-clamped like a non-positive one: ``nan`` makes
        every comparison against it false, so it would slip past the ``<= 0``
        check below and reach `decimal.Decimal` in the cost accounting, 500ing
        every ask; ``inf`` would silently disable the ceiling it exists to
        enforce. Both fail the whole startup instead.
        """
        for name in (
            "assessment_chat_daily_question_limit",
            "assessment_chat_daily_user_usd_limit",
            "assessment_chat_daily_total_usd_limit",
            "assessment_chat_max_question_chars",
            "assessment_chat_max_turns",
            "assessment_chat_suggestions_daily_usd_limit",
            "interview_trajectories_daily_usd_limit",
            "company_discovery_daily_usd_limit",
            "landscape_chat_daily_usd_limit",
        ):
            value = getattr(self, name)
            if not math.isfinite(value):
                raise ValueError(f"{name.upper()} must be a finite number, got {value!r}.")
            if value <= 0:
                fallback = type(self).model_fields[name].default
                logger.warning(
                    "%s must be positive, got %r — falling back to %r.",
                    name.upper(), value, fallback,
                )
                setattr(self, name, fallback)
        return self

    def get_slack_tokens(self) -> dict[str, str]:
        """Slack bot tokens keyed by agent_id, derived from the
        `slack_bot_token_<agent_id>` fields in declaration order (RA-17)."""
        prefix = "slack_bot_token_"
        return {
            name[len(prefix):]: getattr(self, name)
            for name in type(self).model_fields
            if name.startswith(prefix)
        }


@lru_cache
def get_settings() -> Settings:
    return Settings()
