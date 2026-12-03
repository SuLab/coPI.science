import pytest
from sqlalchemy import text

pytestmark = pytest.mark.integration


async def test_container_is_migrated(engine):
    async with engine.connect() as conn:
        v = (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()
        # Head-revision pin: bump it deliberately with each new migration. This is
        # the guard that catches a branch whose migration was renumbered late — see
        # specs/cohort-system-v2.md §14 for what a duplicate revision id costs.
        # 0019-0021 db-primary-conversations, 0022 cohorts,
        # 0023 researcher_profiles synthesis provenance, 0024 agents.role column,
        # 0025 opportunity_assessments (BlackbirdBot screening verdicts),
        # 0027 add_assessment_drops, 0028 users.user_role account types,
        # 0029 opportunity_assessments.panel_incomplete / .missing_domains,
        # 0030 specialist_consults + opportunity_assessments rubric stamps,
        # 0031 normalize missing_domains JSONB 'null' -> SQL NULL (data-only),
        # 0032 llm_call_logs.call_stats (per-API-call breakdown of a logged turn),
        # 0033 thread_decisions badge composites + 18 unindexed ondelete-FK columns
        # 0034 agents.muted_at/muted_by mute tracking
        # 0035 assessment_drops.raw_verdict + llm_call_logs.wall_ms
        #      + thread_decisions.closed_by_role
        # 0036 opportunity_assessments.panel_owed/.thread_id,
        #      specialist_consults.truncated,
        #      llm_call_logs.cache_read_input_tokens/.cache_creation_input_tokens,
        #      private_channel_members.user_id FK SET NULL -> CASCADE,
        #      plus two data repairs (milestones, JSON null -> SQL NULL)
        # 0037 opportunity_assessments.recommended_next_experiment (sidecar
        #      item 10 of rubric v2.1.0, additive nullable Text)
        # 0038 specialist_consults.read_state/.established/.rubric_version/
        #      .rubric_content_hash (read-state split from verdict_signal, the
        #      positive-evidence field, and the first rubric stamp on consults)
        # 0039 users.user_role gains 'reviewer', job_type_enum gains
        #      'review_feedback_analysis', plus four new tables:
        #      assessment_reviews, assessment_review_events,
        #      assessment_review_assignments, prompt_change_suggestions
        # 0040 opportunity_assessments.prose_format (write-time stamp gating
        #      markdown rendering of rationale/recommended_next_experiment)
        # 0041 opportunity_assessments.summary_posted_at (durable at-most-once
        #      record that a #assessments-summary headline posted for this row)
        # 0042 simulation_commands, simulation_process_status, admin_audit_events
        #      tables; llm_call_logs.thread_ts column
        # 0043 opportunity_assessments.headline/.key_points/.elevator_pitch,
        #      assessment_reviews.dimension_scores/.rubric_version/
        #      .rubric_content_hash (assessment narrative fields + per-dimension
        #      human review scores)
        # 0044 assessment_reviews.recorded_by_user_id +
        #      assessment_review_events.recorded_by_user_id (the second
        #      signature on a review entered while impersonating)
        # 0045 llm_call_logs.thread_phase/.message_ordinal (the phase-4
        #      interview stage and reply ordinal of a thread_reply turn)
        # 0046 slack_app_provisions.initiated_by_user_id (which staff account
        #      started an install, so the OAuth callback can refuse to land a
        #      token for an install someone else began)
        # 0047 pi_grants / pi_industry_evidence / pi_industry_scores +
        #      enrich_grants/industry_evidence job types
        # 0048 opportunity_assessments.score_rationale (the hub's brief account
        #      of why the dimension scores came out where they did; app-only,
        #      never published to #assessments-summary)
        # 0049 opportunity_assessments.strengths/.risks (the hub's own
        #      strengths/risks bullets, sidecar items 11/12; app-only,
        #      never published to #assessments-summary)
        # 0050 opportunity_assessments.competitive_landscape/.evidence_maturity
        #      (the hub's named competitor set with development stages, and its
        #      per-axis statement of what is settled; sidecar items 13/14,
        #      app-only, never published to #assessments-summary)
        # 0051 assessment_chat_turns / assessment_chat_usage (the assessment-detail
        #      chat's private turns and its content-free usage ledger)
        # 0052 opportunity_assessments.dimension_rationales (the hub's
        #      one-sentence reason per dimension score, scout_hub 1.9.0;
        #      app-only, never published to #assessments-summary)
        # 0053 jobs.not_before / users.contact_email_unverified /
        #      opportunity_assessments.summary_claimed_at /
        #      simulation_runs.finalized_at + held_at (audit remediation Phase 0a)
        # 0054 opportunity_assessments.verdict_revision/.verdict_write_id/
        #      .verdict_ordinal and assessment_chat_turns.verdict_revision
        #      (the one-row-per-interview verdict store, spec §8.1)
        # 0055 uq_opportunity_assessments_run_thread (one assessment row per
        #      interview; prechecks refuse a live run and duplicate groups)
        # 0056 jobs.priority, the one-active-job index, four uniques, two indexes, rubric_documents
        # 0057 users.email_verified_at / users.session_epoch (web UI remediation §6.6-§6.7)
        # 0058 opportunity_assessments.gating_rationales, pi_companies, job type
        #      company_discovery in a rebuilt one-active-job index (hub 1.10.0)
        # 0059 assessment_chat_suggestions / assessment_chat_opens and
        #      assessment_chat_usage.question_origin (the chat's opening questions)
        # 0060 pi_grant_identity / pi_orcid_fundings, pi_grants.vetoed_by_user_id, jobs rerun
        #      columns, users.name_sanitized_at (grants remediation)
        # 0061 pi_industry_scores.coverage, company_discovery_usage /
        #      company_discovery_coi_ledger (industry remediation)
        # 0062 publications provenance/exclusion/doi_verified, publication_candidates,
        #      researcher_profiles human_edited_at / evidence_flagged_count,
        #      agents.persona_export_failed_at (corpus remediation)
        # 0063 thread_outcome_enum 'abandoned', opportunity_assessments.served_by_model,
        #      assessment_drops.refusal_category (drain-hang + refusal provenance)
        # 0064 researcher_profiles.full_career_fallback (thin-record fallback)
        # 0065 'openalex' provenance, uq_publications_user_doi_nopmid (non-PubMed corpus)
        # 0066 user_microsoft_identities (Microsoft sign-in for staff)
        # 0067 help_intro_dismissals (the Help tab's first-sign-in prompt)
        # 0068 publications.excluded_reason (publication handling Phase 4)
        # 0069 profile_revisions.owner_user_id (publication handling Phase 5)
        # 0070 authorship_claim_checks (the authorship claim check)
        # 0071 hub_declines (a hub decline without an assessment)
        # 0072 interview_trajectories (one model-written line per interview post)
        # 0073 hub_projects, hub_project_calls, hub_project_clocks, hub_project_reviews (projects prototype)
        # 0074 thread_outcome_enum 'stopped', sim_command_enum 'system' (independent controls)
        # 0075 hub_project_review_assignments (project review assignments)
        # 0076 assessment_chat_* project_id and subject (project chat)
        # 0077 the 42 landscape_* tables (landscaping pipeline)
        # 0078 assessment_chat_* landscape_opportunity_id (landscaping chat)
        # 0079 landscape_expert_judgments.landscape_deep_id (expert sample with S9 off, D99)
        assert v == "0079"


async def test_writes_are_rolled_back_part1(db_session):
    await db_session.execute(text(
        "INSERT INTO simulation_runs(id,started_at,status,total_messages,total_api_calls,config)"
        " VALUES (gen_random_uuid(), now(), 'running', 0, 0, '{}')"
    ))
    n = (await db_session.execute(text("SELECT count(*) FROM simulation_runs"))).scalar_one()
    assert n == 1


async def test_writes_are_rolled_back_part2(db_session):
    n = (await db_session.execute(text("SELECT count(*) FROM simulation_runs"))).scalar_one()
    assert n == 0  # part1's insert was rolled back
