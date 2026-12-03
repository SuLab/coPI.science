#!/usr/bin/env python3
"""Pre-migration safety gate for the SUPPORTED_START_REVISIONS -> DEFAULT_TARGET upgrade.

Run this BEFORE `alembic upgrade`, against the database you are about to migrate.
It answers one question: *will this migration succeed, and what will it cost?*

    docker compose -f docker-compose.prod.yml run --rm --no-deps -T -v "$PWD/backups:/app/backups" blackbird-app python scripts/migrate/preflight.py --snapshot /app/backups/preflight_snapshot.json

``--print-default-target`` prints DEFAULT_TARGET and exits 0 without connecting to a
database; scripts/migrate/run_migration.sh reads the image's target that way.

Exit codes (contract; other tooling depends on these):

    0  safe to migrate           — every check PASSed
    1  BLOCKED, do not migrate   — at least one check BLOCKed
    2  warnings only             — operator judgement required

Every non-PASS item prints the exact remediation command or SQL. Nothing here
writes to the database: the connection runs in AUTOCOMMIT so that preflight can
never itself become the open transaction that stalls the migration.

Why each check exists is documented at the check itself. The three that are easy
to underestimate:

  * Check 4 (duplicate ``(simulation_run_id, message_ts)``) is the hard blocker.
    Migration 0019 adds ``uq_agent_messages_run_ts``; Postgres reports only ONE
    duplicated key per failed index build, so the migration must be re-run once
    per duplicate group unless you enumerate them all up front. Check 4 does that
    in a single pass.
  * Check 3 exists because revision id ``0019`` is ambiguous in this repo's
    history. ``alembic/versions/0019_add_cohorts.py`` on the ``cohort-agent-isolation``
    branch (commit b00b0e6) also claimed ``revision = "0019"``, revising 0018. A
    database migrated from that branch is stamped ``0019`` while the *content*
    columns 0019 adds were never applied — and the chain then dies at 0022 with
    ``relation "cohorts" already exists``.
  * Check 8 checks the migration *harness*, not the data. If ``alembic/env.py``
    emits any SQL on the connection before ``context.begin_transaction()``, the
    connection autobegins, ``MigrationContext.__init__`` sets
    ``_in_external_transaction = True``, ``begin_transaction()`` degrades to a
    ``nullcontext()`` and alembic never commits — so ``alembic upgrade`` logs a
    full successful chain, exits 0, and applies NOTHING.
"""

from __future__ import annotations

import argparse
import ast
import gzip
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    # `python scripts/migrate/preflight.py` puts scripts/migrate/ on sys.path, NOT the
    # repo root, so a bare `import src...` would resolve to the STALE copy of src/ that
    # the Dockerfile's `pip install .` baked into site-packages (verified: it predates
    # src/models/cohort.py entirely). Put the repo root first so /app/src wins.
    sys.path.insert(0, str(REPO_ROOT))

# ---------------------------------------------------------------------------
# Contract constants
# ---------------------------------------------------------------------------

PASS = "PASS"
WARN = "WARN"
BLOCK = "BLOCK"

EXIT_OK = 0
EXIT_BLOCKED = 1
EXIT_WARN = 2

DEFAULT_TARGET = "0079"
#: Revisions this migration path has been exercised from.
#:
#: 0020 and 0021 are here because origin/main's own alembic head is 0021 (PR19). A
#: deployment that tracks main is therefore stamped 0021, and the first version of this
#: list — ("0018", "0019") — hard-BLOCKED exactly that state. The framing that produced
#: it ("migrate from 0018 or 0019") described where production was at the time, not where
#: main is. 0022 is deliberately absent: no deployment reaches it (main stops at 0021,
#: this branch's first head was 0023), and the allowlist holds what was exercised.
#:
#: Every revision from 0023 up to the one immediately behind DEFAULT_TARGET is here, and
#: each move of DEFAULT_TARGET must add the revision it leaves behind. That revision is
#: production's stamp at the time — the most likely real starting point — and a database
#: stamped there is neither current == target nor a supported start, so revision_status()
#: would BLOCK the very migration the move adds. That happened for 0026/0027 on the 0028
#: move and for 0033 on the 0034 move;
#: tests/unit/test_migration_checks.py::test_every_post_branch_revision_is_a_supported_start
#: derives the check from REVISION_ORDER, so the next miss fails a test. Entries stay
#: supported afterward; nothing here narrows.
#:
#: Starting at 0020/0021 is strictly safer than starting at 0018: uq_agent_messages_run_ts
#: already exists, so duplicates cannot be present and there is no 0019 index build to
#: wait on. A 0020 start still runs 0021, which builds ix_agent_messages_run_created on
#: agent_messages (so check_sizing still quotes the row-scaled lock window there; see
#: agent_messages_ddl_pending). After 0021 all that remains is 0022 (three empty
#: tables), 0023 (three columns on the small researcher_profiles), 0024 (one column on
#: agents), 0025 (one new table, opportunity_assessments), 0026 (drop
#: grantbot_posted_foas), 0027 (one new table,
#: assessment_drops), 0028 (one column + one constraint on users), 0029 (two columns on
#: opportunity_assessments), 0030 (one new table, specialist_consults, plus two columns on
#: opportunity_assessments), 0031 (data-only, no DDL), 0032 (one nullable JSONB column
#: on llm_call_logs), 0033 (two composite indexes on thread_decisions plus 18
#: unindexed ondelete-FK columns — see issue #25 P1), 0034 (two nullable columns plus
#: one foreign-key constraint on agents), 0035 (three nullable columns across three
#: tables, no backfill), and the 0036-0062 objects enumerated in PLANNED_OBJECTS (and
#: PLANNED_RECREATES) below, plus 0063's two nullable columns, 0064's one, 0065's
#: index (its CHECK swap recreates an existing constraint, which the collision check must
#: not list), 0066's table, 0067's table, 0068's column and CHECK, 0069's column, foreign key and index, 0070's table, 0071's table, 0072's table, unique, CHECK and index, and 0073's four tables with their
#: uniques, CHECKs and indexes, 0075's table with its unique and indexes, 0076's five
#: columns, three foreign keys, three indexes and three CHECKs on the chat tables (its
#: DROP NOT NULL on assessment_chat_turns.assessment_id creates nothing), 0077's 42
#: landscape_* tables with their uniques, CHECKs and indexes, 0078's three columns, three
#: foreign keys and index on the chat tables (its three CHECKs are dropped and recreated under
#: the same names, so, like 0065's CHECK swap, they are not listed), and 0079's column,
#: foreign key and index on landscape_expert_judgments. 0063's and 0073's
#: ADD VALUE on
#: thread_outcome_enum, and 0074's two ADD VALUEs (thread_outcome_enum and
#: sim_command_enum), enumerate nothing: adding a value to an existing type creates
#: no object to collide with — the same reason 0058's job_type_enum ADD VALUE has no
#: entry either.
SUPPORTED_START_REVISIONS = (
    "0018", "0019", "0020", "0021", "0023", "0024", "0025", "0026", "0027", "0028", "0029",
    "0030", "0031", "0032", "0033", "0034", "0035", "0036", "0037", "0038", "0039", "0040",
    "0041", "0042", "0043", "0044", "0045", "0046", "0047", "0048", "0049", "0050",
    "0051", "0052", "0053", "0054", "0055", "0056", "0057", "0058", "0059", "0060",
    "0061", "0062", "0063", "0064", "0065", "0066", "0067", "0068", "0069", "0070", "0071",
    "0072", "0073", "0074", "0075", "0076", "0077", "0078",
)

#: Tables whose row counts are snapshotted for postflight. Empty = every user table.
SNAPSHOT_SCHEMA = "public"

# ---------------------------------------------------------------------------
# Sizing calibration — measured, not guessed.
# ---------------------------------------------------------------------------
# Method: build a fixture at 0018, bulk-load N synthetic agent_messages rows, then
# run the 15-statement 0019+0021 DDL block for agent_messages inside ONE transaction
# in psql with \timing on, and sum the statement times. postgres:15, the compose
# postgres container, on this developer's machine, 2026-08-04:
#
#     rows        DDL block total   post-migration total relation size
#     10,011          112.0 ms       3,608 kB   (from 2,016 kB, +79%)
#     100,011         747.2 ms      34 MB       (from 19 MB,    +79%)
#     1,000,011     7,901.8 ms     339 MB       (from 188 MB,   +80%)
#
# Cross-check via wall clock of `alembic upgrade head` on the same three fixtures:
# 1.77 s / 2.21 s / 8.37 s against a 1.43 s measured no-op baseline (docker exec +
# interpreter start + connect + version probe), i.e. 0.34 / 0.78 / 6.94 s of work.
# Both methods agree to ~10%.
#
# Least squares over the three DDL-block points gives ~0.0079 ms/row with a ~33 ms
# intercept; rounded to the constants below. These are for an idle server with a warm
# cache, which is the FLOOR. CONTENTION_FACTOR is the upper bound quoted to the
# operator: a production server is doing other work and the index build competes for
# I/O and maintenance_work_mem.
LOCK_WINDOW_FIXED_MS = 50.0
LOCK_WINDOW_PER_ROW_MS = 0.0080
LOCK_WINDOW_CONTENTION_FACTOR = 3.0
#: Beyond this, quote the estimate as an extrapolation rather than a measurement.
LOCK_WINDOW_CALIBRATED_MAX_ROWS = 1_000_000
#: Upper-bound lock window above which the operator should schedule a window.
LOCK_WINDOW_WARN_MS = 10_000.0
#: 0019+0021 add four indexes to agent_messages. Measured +79%/+79%/+80% of the
#: pre-migration total relation size at the three scales above.
INDEX_GROWTH_FRACTION = 0.80
#: Above this much *new* index data, tell the operator to check free space by hand;
#: preflight cannot see the filesystem from inside Postgres.
INDEX_GROWTH_WARN_BYTES = 1 << 30  # 1 GiB

# ---------------------------------------------------------------------------
# Backup thresholds
# ---------------------------------------------------------------------------
DEFAULT_BACKUP_MAX_AGE_HOURS = 24.0
#: A 0-byte or truncated file. Measured: the smallest *real* dump of this schema
#: (empty database, gzipped) is 6,914 bytes; a schema-only dump is ~38 kB and is
#: essentially CONSTANT regardless of data volume, which is why size alone can never
#: prove a dump carries data — hence the data-section scan below.
DEFAULT_BACKUP_MIN_BYTES = 1024
#: How much of a text/gzip dump to scan for data sections. Bounded so preflight
#: cannot be made slow by a huge dump.
BACKUP_SCAN_BYTES = 64 << 20  # 64 MiB of decompressed text
#: Default places to look when --backup-path is not given.
DEFAULT_BACKUP_DIRS = ("backups", "data/backups", "/backups", "/var/backups/copi")
BACKUP_GLOBS = ("*.sql", "*.sql.gz", "*.dump", "*.dmp", "*.pgdump", "*.custom", "*.bak")

# ---------------------------------------------------------------------------
# What the migration chain CREATES (PLANNED_OBJECTS), DROPS (PLANNED_DROPS) and drops and
# creates again under the same name (PLANNED_RECREATES), per revision. Derived by reading
# 0019-0062; tests/unit/test_migration_checks.py re-derives them from the migration
# files' upgrade() bodies and asserts they still match, so they cannot silently drift.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PlannedObject:
    """A database object one revision's ``upgrade()`` creates, drops, or rebuilds.

    Which one is decided by the tuple it sits in: an entry in ``PLANNED_OBJECTS`` is
    created (so it must not already exist, and is legitimately absent from a preflight
    row-count snapshot); an entry in ``PLANNED_DROPS`` is dropped (so it is legitimately
    absent afterwards); an entry in ``PLANNED_RECREATES`` is dropped and created again
    under the same name (so it exists before and after, and only its table is sized).
    """

    revision: str
    kind: str  # 'table' | 'column' | 'index' | 'constraint' | 'type'
    name: str
    table: str | None = None


PLANNED_OBJECTS: tuple[PlannedObject, ...] = (
    # 0019_agent_message_content
    PlannedObject("0019", "column", "content", "agent_messages"),
    PlannedObject("0019", "column", "sender_name", "agent_messages"),
    PlannedObject("0019", "column", "is_bot", "agent_messages"),
    PlannedObject("0019", "column", "posted_at", "agent_messages"),
    PlannedObject("0019", "column", "slack_ts", "agent_messages"),
    PlannedObject("0019", "column", "slack_channel_id", "agent_messages"),
    PlannedObject("0019", "column", "slack_thread_ts", "agent_messages"),
    PlannedObject("0019", "constraint", "uq_agent_messages_run_ts", "agent_messages"),
    PlannedObject("0019", "index", "ix_agent_messages_run_posted", "agent_messages"),
    PlannedObject("0019", "index", "ix_agent_messages_run_channel_posted", "agent_messages"),
    PlannedObject("0019", "index", "ix_agent_messages_run_slack_ts", "agent_messages"),
    # 0020_pi_dm_messages
    PlannedObject("0020", "table", "pi_dm_messages"),
    PlannedObject("0020", "type", "pi_dm_direction_enum"),
    PlannedObject("0020", "index", "ix_pi_dm_run_agent_posted", "pi_dm_messages"),
    PlannedObject("0020", "index", "ix_pi_dm_run_direction_posted", "pi_dm_messages"),
    # 0021_inbox_cursor_created_at_indexes
    PlannedObject("0021", "index", "ix_agent_messages_run_created", "agent_messages"),
    PlannedObject("0021", "index", "ix_pi_dm_run_direction_created", "pi_dm_messages"),
    # 0022_add_cohorts
    PlannedObject("0022", "table", "cohorts"),
    PlannedObject("0022", "table", "cohort_memberships"),
    PlannedObject("0022", "table", "cohort_audit_events"),
    PlannedObject("0022", "constraint", "uq_cohort_membership_cohort_agent", "cohort_memberships"),
    PlannedObject("0022", "index", "ix_cohort_memberships_cohort_id", "cohort_memberships"),
    PlannedObject("0022", "index", "ix_cohort_memberships_agent_id", "cohort_memberships"),
    PlannedObject("0022", "index", "ix_cohort_audit_events_cohort_id", "cohort_audit_events"),
    PlannedObject("0022", "index", "ix_cohort_audit_events_created_at", "cohort_audit_events"),
    # 0023_profile_synthesis_provenance
    PlannedObject("0023", "column", "synthesis_validated", "researcher_profiles"),
    PlannedObject("0023", "column", "evidence_pmid_count", "researcher_profiles"),
    PlannedObject("0023", "column", "evidence_pub_count", "researcher_profiles"),
    # 0024_add_agent_role
    PlannedObject("0024", "column", "role", "agents"),
    # 0025_add_opportunity_assessments
    PlannedObject("0025", "table", "opportunity_assessments"),
    PlannedObject(
        "0025", "index", "ix_opportunity_assessments_simulation_run_id",
        "opportunity_assessments",
    ),
    PlannedObject(
        "0025", "index", "ix_opportunity_assessments_agent_id", "opportunity_assessments",
    ),
    # 0027_add_assessment_drops. 0026 creates nothing (it is a pure DROP of
    # grantbot_posted_foas), so it has no entries here — only CREATEs can collide.
    PlannedObject("0027", "table", "assessment_drops"),
    PlannedObject(
        "0027", "index", "ix_assessment_drops_simulation_run_id", "assessment_drops",
    ),
    PlannedObject("0027", "index", "ix_assessment_drops_reason", "assessment_drops"),
    # 0028_add_user_role
    PlannedObject("0028", "column", "user_role", "users"),
    PlannedObject("0028", "constraint", "ck_users_user_role", "users"),
    # 0029_add_panel_incomplete
    PlannedObject("0029", "column", "panel_incomplete", "opportunity_assessments"),
    PlannedObject("0029", "column", "missing_domains", "opportunity_assessments"),
    # 0030_specialist_consults_rubric_version
    PlannedObject("0030", "table", "specialist_consults"),
    PlannedObject(
        "0030", "index", "ix_specialist_consults_simulation_run_id", "specialist_consults",
    ),
    PlannedObject(
        "0030", "index", "ix_specialist_consults_thread_id", "specialist_consults",
    ),
    PlannedObject(
        "0030", "index", "ix_specialist_consults_subject_agent_id", "specialist_consults",
    ),
    PlannedObject("0030", "column", "rubric_version", "opportunity_assessments"),
    PlannedObject("0030", "column", "rubric_content_hash", "opportunity_assessments"),
    # 0031 is data-only (a JSONB-null normalizing UPDATE) and creates nothing, so it
    # has no entry here — deliberately, not by omission.
    PlannedObject("0032", "column", "call_stats", "llm_call_logs"),
    PlannedObject("0033", "index", "ix_thread_decisions_agent_a_outcome", "thread_decisions"),
    PlannedObject("0033", "index", "ix_thread_decisions_agent_b_outcome", "thread_decisions"),
    PlannedObject("0033", "index", "ix_access_allowlist_added_by_user_id", "access_allowlist"),
    PlannedObject("0033", "index", "ix_agent_delegates_invitation_id", "agent_delegates"),
    PlannedObject("0033", "index", "ix_agent_delegates_user_id", "agent_delegates"),
    PlannedObject("0033", "index", "ix_agents_approved_by", "agents"),
    PlannedObject(
        "0033", "index", "ix_delegate_invitations_accepted_by_user_id", "delegate_invitations",
    ),
    PlannedObject(
        "0033", "index", "ix_delegate_invitations_invited_by_user_id", "delegate_invitations",
    ),
    PlannedObject(
        "0033", "index", "ix_email_notifications_agent_registry_id", "email_notifications",
    ),
    PlannedObject(
        "0033", "index", "ix_email_notifications_thread_decision_id", "email_notifications",
    ),
    PlannedObject(
        "0033", "index", "ix_private_channel_members_added_by_user_id", "private_channel_members",
    ),
    PlannedObject("0033", "index", "ix_private_channel_members_user_id", "private_channel_members"),
    PlannedObject("0033", "index", "ix_profile_revisions_changed_by_user_id", "profile_revisions"),
    PlannedObject("0033", "index", "ix_proposal_reviews_delegate_user_id", "proposal_reviews"),
    PlannedObject("0033", "index", "ix_proposal_reviews_reviewed_by_user_id", "proposal_reviews"),
    PlannedObject("0033", "index", "ix_proposal_reviews_user_id", "proposal_reviews"),
    PlannedObject(
        "0033", "index", "ix_slack_app_provisions_agent_registry_id", "slack_app_provisions",
    ),
    PlannedObject("0033", "index", "ix_cohorts_created_by", "cohorts"),
    PlannedObject("0033", "index", "ix_cohort_memberships_added_by", "cohort_memberships"),
    PlannedObject("0033", "index", "ix_cohort_audit_events_actor_id", "cohort_audit_events"),
    # 0034_agent_mute_tracking
    PlannedObject("0034", "column", "muted_at", "agents"),
    PlannedObject("0034", "column", "muted_by", "agents"),
    PlannedObject("0034", "constraint", "fk_agents_muted_by_users", "agents"),
    PlannedObject("0034", "index", "ix_agents_muted_by", "agents"),
    # 0035_drop_raw_verdict_and_wall_ms — three additive nullable columns
    # despite the file name (it is named for what the columns RESTORE, not for a
    # DROP; nothing is dropped by `upgrade`).
    PlannedObject("0035", "column", "raw_verdict", "assessment_drops"),
    PlannedObject("0035", "column", "wall_ms", "llm_call_logs"),
    PlannedObject("0035", "column", "closed_by_role", "thread_decisions"),
    # 0036_panel_owed_thread_id_truncated_and_repairs
    PlannedObject("0036", "column", "panel_owed", "opportunity_assessments"),
    PlannedObject("0036", "column", "thread_id", "opportunity_assessments"),
    PlannedObject(
        "0036", "index", "ix_opportunity_assessments_thread_id",
        "opportunity_assessments",
    ),
    PlannedObject("0036", "column", "truncated", "specialist_consults"),
    PlannedObject("0036", "column", "cache_read_input_tokens", "llm_call_logs"),
    PlannedObject("0036", "column", "cache_creation_input_tokens", "llm_call_logs"),
    # `private_channel_members_user_id_fkey` is deliberately NOT listed. 0036
    # DROPS it and recreates it ON DELETE CASCADE, so its pre-existence is the
    # migration's PRECONDITION, not a collision — an entry here would BLOCK
    # every correctly-migrated database. Only the creation of a NEW object can
    # collide; a drop-then-create of an existing one cannot.
    # 0037_recommended_next_experiment
    PlannedObject(
        "0037", "column", "recommended_next_experiment", "opportunity_assessments",
    ),
    # 0038_specialist_consult_read_state_and_stamp
    PlannedObject("0038", "column", "read_state", "specialist_consults"),
    PlannedObject("0038", "column", "established", "specialist_consults"),
    PlannedObject("0038", "column", "rubric_version", "specialist_consults"),
    PlannedObject("0038", "column", "rubric_content_hash", "specialist_consults"),
    # 0039_reviewer_role_and_review_tables. The four CHECK constraints (score,
    # feedback_mode, action, status) and the recreated ck_users_user_role are
    # deliberately NOT listed: the drift test's regex set does not extract
    # `create_check_constraint`/inline `sa.CheckConstraint` names (verified at
    # tests/unit/test_migration_checks.py's
    # test_planned_objects_matches_what_the_migration_files_actually_create),
    # and ck_users_user_role is dropped-then-recreated under the SAME name, so
    # listing it here would BLOCK every correctly-migrated database on its own
    # pre-existence — the same reasoning as the omitted
    # private_channel_members_user_id_fkey note under 0036.
    PlannedObject("0039", "table", "assessment_reviews"),
    PlannedObject("0039", "table", "assessment_review_events"),
    PlannedObject("0039", "table", "assessment_review_assignments"),
    PlannedObject("0039", "table", "prompt_change_suggestions"),
    PlannedObject(
        "0039", "constraint", "uq_review_assignment_once", "assessment_review_assignments",
    ),
    # 0040_assessment_prose_format
    PlannedObject("0040", "column", "prose_format", "opportunity_assessments"),
    # 0041_assessment_summary_posted_at
    PlannedObject("0041", "column", "summary_posted_at", "opportunity_assessments"),
    # 0042_simulation_control_plane
    PlannedObject("0042", "table", "simulation_commands"),
    PlannedObject("0042", "table", "simulation_process_status"),
    PlannedObject("0042", "table", "admin_audit_events"),
    PlannedObject("0042", "column", "thread_ts", "llm_call_logs"),
    PlannedObject("0042", "type", "sim_command_enum"),
    PlannedObject("0042", "type", "sim_command_status_enum"),
    PlannedObject("0042", "index", "ix_simulation_commands_pending", "simulation_commands"),
    PlannedObject(
        "0042", "index", "uq_simulation_commands_one_pending", "simulation_commands",
    ),
    # 0043_assessment_narrative_and_review_dimension_scores
    PlannedObject("0043", "column", "headline", "opportunity_assessments"),
    PlannedObject("0043", "column", "key_points", "opportunity_assessments"),
    PlannedObject("0043", "column", "elevator_pitch", "opportunity_assessments"),
    PlannedObject("0043", "column", "dimension_scores", "assessment_reviews"),
    PlannedObject("0043", "column", "rubric_version", "assessment_reviews"),
    PlannedObject("0043", "column", "rubric_content_hash", "assessment_reviews"),
    # 0044_review_recorded_by
    PlannedObject("0044", "column", "recorded_by_user_id", "assessment_reviews"),
    PlannedObject("0044", "column", "recorded_by_user_id", "assessment_review_events"),
    # 0045_llm_call_logs_thread_phase
    PlannedObject("0045", "column", "thread_phase", "llm_call_logs"),
    PlannedObject("0045", "column", "message_ordinal", "llm_call_logs"),
    # 0046_slack_provision_initiated_by
    PlannedObject("0046", "column", "initiated_by_user_id", "slack_app_provisions"),
    # 0047_pi_grants_and_industry_evidence
    PlannedObject("0047", "table", "pi_grants"),
    PlannedObject("0047", "constraint", "uq_pi_grants_user_core", "pi_grants"),
    PlannedObject("0047", "index", "ix_pi_grants_user_id", "pi_grants"),
    PlannedObject("0047", "table", "pi_industry_evidence"),
    PlannedObject("0047", "constraint", "uq_pi_industry_evidence_key", "pi_industry_evidence"),
    PlannedObject("0047", "index", "ix_pi_industry_evidence_user_id", "pi_industry_evidence"),
    PlannedObject("0047", "table", "pi_industry_scores"),
    PlannedObject("0047", "index", "ix_pi_industry_scores_user_id", "pi_industry_scores"),
    # 0048_assessment_score_rationale
    PlannedObject("0048", "column", "score_rationale", "opportunity_assessments"),
    # 0049_assessment_strengths_risks
    PlannedObject("0049", "column", "strengths", "opportunity_assessments"),
    PlannedObject("0049", "column", "risks", "opportunity_assessments"),
    # 0050_assessment_landscape_and_evidence_maturity
    PlannedObject("0050", "column", "competitive_landscape", "opportunity_assessments"),
    PlannedObject("0050", "column", "evidence_maturity", "opportunity_assessments"),
    # 0051_assessment_chat
    PlannedObject("0051", "table", "assessment_chat_turns"),
    PlannedObject("0051", "constraint", "ck_assessment_chat_turns_tier", "assessment_chat_turns"),
    PlannedObject("0051", "constraint", "ck_assessment_chat_turns_status", "assessment_chat_turns"),
    PlannedObject("0051", "index", "ix_assessment_chat_turns_conversation", "assessment_chat_turns"),
    PlannedObject("0051", "index", "ix_assessment_chat_turns_user_id", "assessment_chat_turns"),
    PlannedObject(
        "0051", "index", "uq_assessment_chat_turns_one_streaming_per_user", "assessment_chat_turns",
    ),
    PlannedObject("0051", "table", "assessment_chat_usage"),
    PlannedObject("0051", "constraint", "ck_assessment_chat_usage_tier", "assessment_chat_usage"),
    PlannedObject("0051", "index", "ix_assessment_chat_usage_user_created", "assessment_chat_usage"),
    PlannedObject("0051", "index", "ix_assessment_chat_usage_created", "assessment_chat_usage"),
    PlannedObject("0051", "index", "ix_assessment_chat_usage_turn_id", "assessment_chat_usage"),
    PlannedObject("0051", "index", "ix_assessment_chat_usage_assessment_id", "assessment_chat_usage"),
    # 0052_assessment_dimension_rationales
    PlannedObject("0052", "column", "dimension_rationales", "opportunity_assessments"),
    # 0053_remediation_phase0a_columns
    PlannedObject("0053", "column", "not_before", "jobs"),
    PlannedObject("0053", "column", "contact_email_unverified", "users"),
    PlannedObject("0053", "column", "summary_claimed_at", "opportunity_assessments"),
    PlannedObject("0053", "column", "finalized_at", "simulation_runs"),
    PlannedObject("0053", "column", "held_at", "simulation_runs"),
    # 0054_verdict_revision_columns
    PlannedObject("0054", "column", "verdict_revision", "opportunity_assessments"),
    PlannedObject("0054", "column", "verdict_write_id", "opportunity_assessments"),
    PlannedObject("0054", "column", "verdict_ordinal", "opportunity_assessments"),
    PlannedObject("0054", "column", "verdict_revision", "assessment_chat_turns"),
    # 0055_assessment_run_thread_unique
    PlannedObject(
        "0055", "constraint", "uq_opportunity_assessments_run_thread", "opportunity_assessments",
    ),
    # 0056_phase3_constraints_and_indexes
    PlannedObject("0056", "column", "priority", "jobs"),
    PlannedObject("0056", "index", "uq_jobs_one_active_per_user_type", "jobs"),
    PlannedObject("0056", "constraint", "uq_slack_app_provisions_agent", "slack_app_provisions"),
    PlannedObject("0056", "constraint", "uq_publications_user_pmid", "publications"),
    PlannedObject("0056", "index", "uq_users_email_lower", "users"),
    PlannedObject("0056", "index", "ix_agent_messages_agent_phase", "agent_messages"),
    PlannedObject("0056", "index", "ix_chat_usage_streaming", "assessment_chat_usage"),
    PlannedObject("0056", "table", "rubric_documents"),
    # 0057_email_verification_and_session_epoch
    PlannedObject("0057", "column", "email_verified_at", "users"),
    PlannedObject("0057", "column", "session_epoch", "users"),
    # 0058_hub_1_10_gate_reasons_and_pi_companies. uq_jobs_one_active_per_user_type, which
    # 0058 drops and creates again with company_discovery in its predicate, is in
    # PLANNED_RECREATES: listed here, its pre-existence would BLOCK every correctly
    # migrated database. The four CHECK names are listed as 0051's are.
    PlannedObject("0058", "column", "gating_rationales", "opportunity_assessments"),
    PlannedObject("0058", "table", "pi_companies"),
    PlannedObject("0058", "constraint", "uq_pi_companies_user_normalized_name", "pi_companies"),
    PlannedObject("0058", "constraint", "ck_pi_companies_pi_role", "pi_companies"),
    PlannedObject("0058", "constraint", "ck_pi_companies_funding_usd", "pi_companies"),
    PlannedObject("0058", "constraint", "ck_pi_companies_status", "pi_companies"),
    PlannedObject("0058", "constraint", "ck_pi_companies_origin", "pi_companies"),
    PlannedObject("0058", "index", "ix_pi_companies_user_id", "pi_companies"),
    # 0059_assessment_chat_suggestions
    PlannedObject("0059", "column", "question_origin", "assessment_chat_usage"),
    PlannedObject(
        "0059", "constraint", "ck_assessment_chat_usage_question_origin", "assessment_chat_usage",
    ),
    PlannedObject("0059", "table", "assessment_chat_suggestions"),
    PlannedObject(
        "0059", "constraint", "uq_assessment_chat_suggestions_key", "assessment_chat_suggestions",
    ),
    PlannedObject(
        "0059", "constraint", "ck_assessment_chat_suggestions_tier", "assessment_chat_suggestions",
    ),
    PlannedObject(
        "0059", "constraint", "ck_assessment_chat_suggestions_status", "assessment_chat_suggestions",
    ),
    PlannedObject(
        "0059", "index", "ix_assessment_chat_suggestions_updated", "assessment_chat_suggestions",
    ),
    PlannedObject("0059", "table", "assessment_chat_opens"),
    PlannedObject("0059", "constraint", "ck_assessment_chat_opens_tier", "assessment_chat_opens"),
    PlannedObject("0059", "constraint", "ck_assessment_chat_opens_via", "assessment_chat_opens"),
    PlannedObject("0059", "index", "ix_assessment_chat_opens_user_id", "assessment_chat_opens"),
    PlannedObject("0059", "index", "ix_assessment_chat_opens_assessment_id", "assessment_chat_opens"),
    PlannedObject("0059", "index", "ix_assessment_chat_opens_created", "assessment_chat_opens"),
    # 0060_grant_identity_orcid_fundings_job_reruns. The FK and index on pi_grants are
    # listed as 0034's are; the tables' inline FKs are unnamed, as 0059's are.
    PlannedObject("0060", "column", "name_sanitized_at", "users"),
    PlannedObject("0060", "column", "rerun_requested_at", "jobs"),
    PlannedObject("0060", "column", "rerun_not_before", "jobs"),
    PlannedObject("0060", "column", "rerun_priority", "jobs"),
    PlannedObject("0060", "column", "vetoed_by_user_id", "pi_grants"),
    PlannedObject("0060", "constraint", "fk_pi_grants_vetoed_by_user_id_users", "pi_grants"),
    PlannedObject("0060", "index", "ix_pi_grants_vetoed_by_user_id", "pi_grants"),
    PlannedObject("0060", "table", "pi_grant_identity"),
    PlannedObject("0060", "constraint", "ck_pi_grant_identity_status", "pi_grant_identity"),
    PlannedObject("0060", "index", "ix_pi_grant_identity_pinned_by_user_id", "pi_grant_identity"),
    PlannedObject("0060", "table", "pi_orcid_fundings"),
    PlannedObject("0060", "constraint", "uq_pi_orcid_fundings_user_group", "pi_orcid_fundings"),
    PlannedObject("0060", "index", "ix_pi_orcid_fundings_vetoed_by_user_id", "pi_orcid_fundings"),
    # 0061_industry_coverage_discovery_budget. The tables' inline FKs are unnamed, as
    # 0060's are.
    PlannedObject("0061", "column", "coverage", "pi_industry_scores"),
    PlannedObject("0061", "table", "company_discovery_usage"),
    PlannedObject(
        "0061", "constraint", "ck_company_discovery_usage_status", "company_discovery_usage",
    ),
    PlannedObject("0061", "index", "ix_company_discovery_usage_created", "company_discovery_usage"),
    PlannedObject("0061", "index", "ix_company_discovery_usage_user_id", "company_discovery_usage"),
    PlannedObject("0061", "table", "company_discovery_coi_ledger"),
    PlannedObject(
        "0061", "constraint", "uq_company_discovery_coi_ledger_key", "company_discovery_coi_ledger",
    ),
    PlannedObject(
        "0061", "constraint", "ck_company_discovery_coi_ledger_outcome",
        "company_discovery_coi_ledger",
    ),
    # 0062_corpus_provenance_profile_drafts. publication_candidates' inline FKs are
    # unnamed, as 0061's are; the publications FK and index are listed as 0060's are.
    PlannedObject("0062", "column", "provenance", "publications"),
    PlannedObject("0062", "column", "excluded_at", "publications"),
    PlannedObject("0062", "column", "excluded_by_user_id", "publications"),
    PlannedObject("0062", "column", "doi_verified", "publications"),
    PlannedObject(
        "0062", "constraint", "fk_publications_excluded_by_user_id_users", "publications",
    ),
    PlannedObject("0062", "index", "ix_publications_excluded_by_user_id", "publications"),
    PlannedObject("0062", "constraint", "ck_publications_provenance", "publications"),
    PlannedObject("0062", "table", "publication_candidates"),
    PlannedObject(
        "0062", "constraint", "uq_publication_candidates_user_pmid", "publication_candidates",
    ),
    PlannedObject(
        "0062", "constraint", "ck_publication_candidates_status", "publication_candidates",
    ),
    PlannedObject(
        "0062", "index", "ix_publication_candidates_decided_by_user_id",
        "publication_candidates",
    ),
    PlannedObject("0062", "column", "human_edited_at", "researcher_profiles"),
    PlannedObject("0062", "column", "evidence_flagged_count", "researcher_profiles"),
    PlannedObject("0062", "column", "persona_export_failed_at", "agents"),
    # 0063_thread_outcome_abandoned. The ADD VALUE on thread_outcome_enum creates no
    # object, so only these two columns are listed — same as 0058's job_type_enum.
    PlannedObject("0063", "column", "served_by_model", "opportunity_assessments"),
    PlannedObject("0063", "column", "refusal_category", "assessment_drops"),
    # 0064_profile_full_career_fallback (spec 2026-10-09 §4.3).
    PlannedObject("0064", "column", "full_career_fallback", "researcher_profiles"),
    # 0065_non_pubmed_publications (spec 2026-10-09 §5.4). The CHECK it drops and recreates
    # under the same name is not listed: it exists before 0065 runs.
    PlannedObject("0065", "index", "uq_publications_user_doi_nopmid", "publications"),
    # 0066_user_microsoft_identities (spec 2026-10-13 §5.1).
    PlannedObject("0066", "table", "user_microsoft_identities"),
    PlannedObject(
        "0066", "constraint", "uq_user_microsoft_identities_user_id", "user_microsoft_identities"
    ),
    PlannedObject(
        "0066", "constraint", "uq_user_microsoft_identities_tenant_object",
        "user_microsoft_identities",
    ),
    # 0067_help_intro_dismissals (spec 2026-10-14 §5.1).
    PlannedObject("0067", "table", "help_intro_dismissals"),
    PlannedObject(
        "0067", "constraint", "ck_help_intro_dismissals_via", "help_intro_dismissals"
    ),
    # 0068_publication_excluded_reason (publication handling, contract C3).
    PlannedObject("0068", "column", "excluded_reason", "publications"),
    PlannedObject("0068", "constraint", "ck_publications_excluded_reason", "publications"),
    # 0069_profile_revision_owner (the 2026-10-15 publication-handling design, C6).
    PlannedObject("0069", "column", "owner_user_id", "profile_revisions"),
    PlannedObject(
        "0069", "constraint", "fk_profile_revisions_owner_user_id_users", "profile_revisions",
    ),
    PlannedObject("0069", "index", "ix_profile_revisions_owner_user_id", "profile_revisions"),
    # 0070_authorship_claim_checks (the 2026-10-15 publication-handling design §11 R6.8).
    # Its foreign key to simulation_runs is inline and unnamed, as 0061's are.
    PlannedObject("0070", "table", "authorship_claim_checks"),
    PlannedObject(
        "0070", "index", "ix_authorship_claim_checks_run_agent", "authorship_claim_checks",
    ),
    PlannedObject(
        "0070", "index", "ix_authorship_claim_checks_created_at", "authorship_claim_checks",
    ),
    PlannedObject(
        "0070", "constraint", "ck_authorship_claim_checks_mode", "authorship_claim_checks",
    ),
    PlannedObject(
        "0070", "constraint", "ck_authorship_claim_checks_outcome", "authorship_claim_checks",
    ),
    PlannedObject(
        "0070", "constraint", "ck_authorship_claim_checks_excerpt_length",
        "authorship_claim_checks",
    ),
    # 0071_hub_declines (owner decision 2026-10-16: a hub decline without an assessment).
    # Its foreign key to simulation_runs is inline and unnamed, as 0070's is.
    PlannedObject("0071", "table", "hub_declines"),
    PlannedObject("0071", "constraint", "uq_hub_declines_run_thread", "hub_declines"),
    PlannedObject("0071", "constraint", "ck_hub_declines_reason_length", "hub_declines"),
    # 0072_interview_trajectories (model-written lines for the Interviews page). Its foreign
    # key to simulation_runs is inline and unnamed, as 0070's is.
    PlannedObject("0072", "table", "interview_trajectories"),
    PlannedObject(
        "0072", "constraint", "uq_interview_trajectories_run_thread", "interview_trajectories",
    ),
    PlannedObject(
        "0072", "constraint", "ck_interview_trajectories_status", "interview_trajectories",
    ),
    PlannedObject(
        "0072", "index", "ix_interview_trajectories_updated", "interview_trajectories",
    ),
    # 0073_hub_projects (the projects prototype). Its five foreign keys are inline and
    # unnamed, as 0072's is; its ADD VALUE on thread_outcome_enum creates no object.
    PlannedObject("0073", "table", "hub_projects"),
    PlannedObject("0073", "table", "hub_project_calls"),
    PlannedObject("0073", "table", "hub_project_clocks"),
    PlannedObject("0073", "table", "hub_project_reviews"),
    PlannedObject("0073", "constraint", "uq_hub_projects_run_agent_slot", "hub_projects"),
    PlannedObject("0073", "constraint", "ck_hub_projects_status", "hub_projects"),
    PlannedObject("0073", "constraint", "ck_hub_project_calls_status", "hub_project_calls"),
    PlannedObject("0073", "constraint", "uq_hub_project_clocks_run", "hub_project_clocks"),
    PlannedObject(
        "0073", "constraint", "uq_hub_project_reviews_project_reviewer", "hub_project_reviews",
    ),
    PlannedObject(
        "0073", "constraint", "ck_hub_project_reviews_rating", "hub_project_reviews",
    ),
    PlannedObject("0073", "index", "ix_hub_projects_run_reply", "hub_projects"),
    PlannedObject("0073", "index", "ix_hub_project_calls_updated", "hub_project_calls"),
    PlannedObject("0073", "index", "ix_hub_project_calls_project", "hub_project_calls"),
    # 0075_project_review_assignments. Its three foreign keys are inline and unnamed, as
    # 0073's are.
    PlannedObject("0075", "table", "hub_project_review_assignments"),
    PlannedObject(
        "0075", "constraint", "uq_hub_project_review_assignment_once",
        "hub_project_review_assignments",
    ),
    PlannedObject(
        "0075", "index", "ix_hub_project_review_assignments_project_id",
        "hub_project_review_assignments",
    ),
    PlannedObject(
        "0075", "index", "ix_hub_project_review_assignments_assignee",
        "hub_project_review_assignments",
    ),
    # 0076_project_chat. Its foreign keys are named, as 0069's is.
    PlannedObject("0076", "column", "project_id", "assessment_chat_turns"),
    PlannedObject("0076", "column", "project_id", "assessment_chat_usage"),
    PlannedObject("0076", "column", "subject", "assessment_chat_usage"),
    PlannedObject("0076", "column", "project_id", "assessment_chat_opens"),
    PlannedObject("0076", "column", "subject", "assessment_chat_opens"),
    PlannedObject(
        "0076", "constraint", "fk_assessment_chat_turns_project_id_hub_projects",
        "assessment_chat_turns",
    ),
    PlannedObject(
        "0076", "constraint", "fk_assessment_chat_usage_project_id_hub_projects",
        "assessment_chat_usage",
    ),
    PlannedObject(
        "0076", "constraint", "fk_assessment_chat_opens_project_id_hub_projects",
        "assessment_chat_opens",
    ),
    PlannedObject(
        "0076", "index", "ix_assessment_chat_turns_project_conversation", "assessment_chat_turns",
    ),
    PlannedObject("0076", "index", "ix_assessment_chat_usage_project_id", "assessment_chat_usage"),
    PlannedObject("0076", "index", "ix_assessment_chat_opens_project_id", "assessment_chat_opens"),
    PlannedObject(
        "0076", "constraint", "ck_assessment_chat_turns_one_subject", "assessment_chat_turns",
    ),
    PlannedObject(
        "0076", "constraint", "ck_assessment_chat_usage_subject", "assessment_chat_usage",
    ),
    PlannedObject(
        "0076", "constraint", "ck_assessment_chat_opens_subject", "assessment_chat_opens",
    ),
    # 0077_landscape (the landscaping pipeline, spec 2026-10-30 §11.1). Its foreign keys are
    # inline and unnamed, as 0073's are, so postflight pins them by Postgres's default names;
    # the columns of a table it creates need no entry of their own (they cannot collide
    # without the table).
    PlannedObject("0077", "table", "landscape_sources"),
    PlannedObject("0077", "table", "landscape_fetches"),
    PlannedObject("0077", "table", "landscape_labs"),
    PlannedObject("0077", "table", "landscape_evidence_cache"),
    PlannedObject("0077", "table", "landscape_documents"),
    PlannedObject("0077", "table", "landscape_document_links"),
    PlannedObject("0077", "table", "landscape_texts"),
    PlannedObject("0077", "table", "landscape_batches"),
    PlannedObject("0077", "table", "landscape_batch_items"),
    PlannedObject("0077", "table", "landscape_regression_sets"),
    PlannedObject("0077", "table", "landscape_epochs"),
    PlannedObject("0077", "table", "landscape_regression_items"),
    PlannedObject("0077", "table", "landscape_regression_runs"),
    PlannedObject("0077", "table", "landscape_screens"),
    PlannedObject("0077", "table", "landscape_extractions"),
    PlannedObject("0077", "table", "landscape_ideas"),
    PlannedObject("0077", "table", "landscape_idea_links"),
    PlannedObject("0077", "table", "landscape_extraction_links"),
    PlannedObject("0077", "table", "landscape_idea_evidence"),
    PlannedObject("0077", "table", "landscape_idea_aliases"),
    PlannedObject("0077", "table", "landscape_triage"),
    PlannedObject("0077", "table", "landscape_cuts"),
    PlannedObject("0077", "table", "landscape_candidate_groupings"),
    PlannedObject("0077", "table", "landscape_deep"),
    PlannedObject("0077", "table", "landscape_consults"),
    PlannedObject("0077", "table", "landscape_comparisons"),
    PlannedObject("0077", "table", "landscape_rankings"),
    PlannedObject("0077", "table", "landscape_similarity"),
    PlannedObject("0077", "table", "landscape_opportunities"),
    PlannedObject("0077", "table", "landscape_opportunity_versions"),
    PlannedObject("0077", "table", "landscape_assessments"),
    PlannedObject("0077", "table", "landscape_decisions"),
    PlannedObject("0077", "table", "landscape_reviews"),
    PlannedObject("0077", "table", "landscape_review_events"),
    PlannedObject("0077", "table", "landscape_review_assignments"),
    PlannedObject("0077", "table", "landscape_review_batches"),
    PlannedObject("0077", "table", "landscape_review_batch_items"),
    PlannedObject("0077", "table", "landscape_expert_judgments"),
    PlannedObject("0077", "table", "landscape_reject_audits"),
    PlannedObject("0077", "table", "landscape_rescues"),
    PlannedObject("0077", "table", "landscape_llm_calls"),
    PlannedObject("0077", "table", "landscape_reports"),
    PlannedObject("0077", "constraint", "uq_landscape_sources_source", "landscape_sources"),
    PlannedObject(
        "0077", "constraint", "uq_landscape_fetches_source_slice_started", "landscape_fetches",
    ),
    PlannedObject("0077", "constraint", "ck_landscape_fetches_status", "landscape_fetches"),
    PlannedObject("0077", "index", "ix_landscape_fetches_status", "landscape_fetches"),
    PlannedObject("0077", "constraint", "uq_landscape_labs_lab_key", "landscape_labs"),
    PlannedObject(
        "0077", "constraint", "uq_landscape_evidence_cache_source_release_query", "landscape_evidence_cache",
    ),
    PlannedObject(
        "0077", "constraint", "uq_landscape_documents_kind_external_id", "landscape_documents",
    ),
    PlannedObject("0077", "constraint", "ck_landscape_documents_kind", "landscape_documents"),
    PlannedObject("0077", "constraint", "ck_landscape_documents_s1_status", "landscape_documents"),
    PlannedObject("0077", "index", "ix_landscape_documents_doi", "landscape_documents"),
    PlannedObject("0077", "index", "ix_landscape_documents_pmid", "landscape_documents"),
    PlannedObject("0077", "index", "ix_landscape_documents_openalex_id", "landscape_documents"),
    PlannedObject("0077", "index", "ix_landscape_documents_lab_key", "landscape_documents"),
    PlannedObject("0077", "index", "ix_landscape_documents_s1_status", "landscape_documents"),
    PlannedObject("0077", "index", "ix_landscape_documents_merged_into", "landscape_documents"),
    PlannedObject(
        "0077", "constraint", "uq_landscape_document_links_pair_kind", "landscape_document_links",
    ),
    PlannedObject(
        "0077", "constraint", "ck_landscape_document_links_kind", "landscape_document_links",
    ),
    PlannedObject("0077", "index", "ix_landscape_document_links_doc_b", "landscape_document_links"),
    PlannedObject("0077", "constraint", "uq_landscape_texts_document_id", "landscape_texts"),
    PlannedObject("0077", "constraint", "ck_landscape_texts_basis", "landscape_texts"),
    PlannedObject("0077", "constraint", "uq_landscape_batches_seq", "landscape_batches"),
    PlannedObject("0077", "constraint", "uq_landscape_batches_api_batch_id", "landscape_batches"),
    PlannedObject("0077", "constraint", "ck_landscape_batches_status", "landscape_batches"),
    PlannedObject("0077", "index", "ix_landscape_batches_status", "landscape_batches"),
    PlannedObject(
        "0077", "constraint", "uq_landscape_batch_items_batch_seq", "landscape_batch_items",
    ),
    PlannedObject("0077", "index", "ix_landscape_batch_items_row_id", "landscape_batch_items"),
    PlannedObject(
        "0077", "constraint", "uq_landscape_regression_sets_version", "landscape_regression_sets",
    ),
    PlannedObject("0077", "constraint", "ck_landscape_epochs_status", "landscape_epochs"),
    PlannedObject("0077", "index", "uq_landscape_epochs_one_active", "landscape_epochs"),
    PlannedObject("0077", "index", "ix_landscape_epochs_built_from_epoch_id", "landscape_epochs"),
    PlannedObject("0077", "index", "ix_landscape_epochs_override_actor_id", "landscape_epochs"),
    PlannedObject(
        "0077", "constraint", "uq_landscape_regression_items_set_id", "landscape_regression_items",
    ),
    PlannedObject(
        "0077", "constraint", "uq_landscape_regression_runs_epoch_started", "landscape_regression_runs",
    ),
    PlannedObject(
        "0077", "constraint", "ck_landscape_regression_runs_status", "landscape_regression_runs",
    ),
    PlannedObject(
        "0077", "index", "ix_landscape_regression_runs_set_version", "landscape_regression_runs",
    ),
    PlannedObject("0077", "constraint", "uq_landscape_screens_document_epoch", "landscape_screens"),
    PlannedObject("0077", "constraint", "ck_landscape_screens_status", "landscape_screens"),
    PlannedObject("0077", "index", "ix_landscape_screens_status", "landscape_screens"),
    PlannedObject("0077", "index", "ix_landscape_screens_epoch_id", "landscape_screens"),
    PlannedObject("0077", "index", "ix_landscape_screens_batch_item_id", "landscape_screens"),
    PlannedObject(
        "0077", "constraint", "uq_landscape_extractions_document_epoch_basis", "landscape_extractions",
    ),
    PlannedObject("0077", "constraint", "ck_landscape_extractions_status", "landscape_extractions"),
    PlannedObject("0077", "constraint", "ck_landscape_extractions_basis", "landscape_extractions"),
    PlannedObject("0077", "index", "ix_landscape_extractions_status", "landscape_extractions"),
    PlannedObject("0077", "index", "ix_landscape_extractions_epoch_id", "landscape_extractions"),
    PlannedObject(
        "0077", "index", "ix_landscape_extractions_batch_item_id", "landscape_extractions",
    ),
    PlannedObject("0077", "constraint", "uq_landscape_ideas_epoch_key", "landscape_ideas"),
    PlannedObject("0077", "constraint", "ck_landscape_ideas_type", "landscape_ideas"),
    PlannedObject(
        "0077", "constraint", "uq_landscape_idea_links_epoch_pair", "landscape_idea_links",
    ),
    PlannedObject("0077", "index", "ix_landscape_idea_links_idea_a", "landscape_idea_links"),
    PlannedObject("0077", "index", "ix_landscape_idea_links_idea_b", "landscape_idea_links"),
    PlannedObject("0077", "index", "ix_landscape_idea_links_document_id", "landscape_idea_links"),
    PlannedObject(
        "0077", "constraint", "uq_landscape_extraction_links_epoch_pair", "landscape_extraction_links",
    ),
    PlannedObject(
        "0077", "index", "ix_landscape_extraction_links_doc_a", "landscape_extraction_links",
    ),
    PlannedObject(
        "0077", "index", "ix_landscape_extraction_links_doc_b", "landscape_extraction_links",
    ),
    PlannedObject(
        "0077", "index", "ix_landscape_extraction_links_extraction_id", "landscape_extraction_links",
    ),
    PlannedObject(
        "0077", "constraint", "uq_landscape_idea_evidence_idea_extraction_index", "landscape_idea_evidence",
    ),
    PlannedObject(
        "0077", "index", "ix_landscape_idea_evidence_extraction_id", "landscape_idea_evidence",
    ),
    PlannedObject(
        "0077", "constraint", "uq_landscape_idea_aliases_epoch_old_key", "landscape_idea_aliases",
    ),
    PlannedObject("0077", "index", "ix_landscape_idea_aliases_idea_id", "landscape_idea_aliases"),
    PlannedObject(
        "0077", "constraint", "uq_landscape_triage_idea_version_epoch", "landscape_triage",
    ),
    PlannedObject("0077", "constraint", "ck_landscape_triage_status", "landscape_triage"),
    PlannedObject("0077", "index", "ix_landscape_triage_status", "landscape_triage"),
    PlannedObject("0077", "index", "ix_landscape_triage_epoch_id", "landscape_triage"),
    PlannedObject("0077", "index", "ix_landscape_triage_batch_item_id", "landscape_triage"),
    PlannedObject("0077", "constraint", "ck_landscape_cuts_status", "landscape_cuts"),
    PlannedObject("0077", "index", "ix_landscape_cuts_epoch_id", "landscape_cuts"),
    PlannedObject("0077", "index", "ix_landscape_cuts_boundary_batch_id", "landscape_cuts"),
    PlannedObject(
        "0077", "constraint", "uq_landscape_candidate_groupings_epoch_key", "landscape_candidate_groupings",
    ),
    PlannedObject(
        "0077", "constraint", "ck_landscape_candidate_groupings_status", "landscape_candidate_groupings",
    ),
    PlannedObject(
        "0077", "index", "ix_landscape_candidate_groupings_status", "landscape_candidate_groupings",
    ),
    PlannedObject(
        "0077", "index", "ix_landscape_candidate_groupings_cut_id", "landscape_candidate_groupings",
    ),
    PlannedObject(
        "0077", "index", "ix_landscape_candidate_groupings_batch_item_id", "landscape_candidate_groupings",
    ),
    PlannedObject("0077", "constraint", "uq_landscape_deep_idea_version_epoch", "landscape_deep"),
    PlannedObject("0077", "constraint", "ck_landscape_deep_status", "landscape_deep"),
    PlannedObject("0077", "index", "ix_landscape_deep_status", "landscape_deep"),
    PlannedObject("0077", "index", "ix_landscape_deep_epoch_id", "landscape_deep"),
    PlannedObject("0077", "index", "ix_landscape_deep_cut_id", "landscape_deep"),
    PlannedObject("0077", "constraint", "uq_landscape_consults_deep_domain", "landscape_consults"),
    PlannedObject("0077", "constraint", "uq_landscape_comparisons_pair", "landscape_comparisons"),
    PlannedObject("0077", "constraint", "ck_landscape_comparisons_status", "landscape_comparisons"),
    PlannedObject("0077", "constraint", "ck_landscape_comparisons_basis", "landscape_comparisons"),
    PlannedObject(
        "0077", "constraint", "ck_landscape_comparisons_ask_order", "landscape_comparisons",
    ),
    PlannedObject("0077", "index", "ix_landscape_comparisons_status", "landscape_comparisons"),
    PlannedObject("0077", "index", "ix_landscape_comparisons_idea_b", "landscape_comparisons"),
    PlannedObject("0077", "index", "ix_landscape_comparisons_epoch_id", "landscape_comparisons"),
    PlannedObject(
        "0077", "index", "ix_landscape_comparisons_batch_item_id", "landscape_comparisons",
    ),
    PlannedObject(
        "0077", "index", "ix_landscape_comparisons_winner_idea_id", "landscape_comparisons",
    ),
    PlannedObject("0077", "constraint", "uq_landscape_rankings_epoch_idea", "landscape_rankings"),
    PlannedObject("0077", "index", "ix_landscape_rankings_idea_id", "landscape_rankings"),
    PlannedObject("0077", "constraint", "uq_landscape_similarity_pair", "landscape_similarity"),
    PlannedObject("0077", "index", "ix_landscape_similarity_idea_b", "landscape_similarity"),
    PlannedObject("0077", "index", "ix_landscape_similarity_epoch_id", "landscape_similarity"),
    PlannedObject(
        "0077", "constraint", "uq_landscape_opportunity_versions_opportunity_version", "landscape_opportunity_versions",
    ),
    PlannedObject(
        "0077", "constraint", "ck_landscape_opportunity_versions_status", "landscape_opportunity_versions",
    ),
    PlannedObject(
        "0077", "index", "ix_landscape_opportunity_versions_status", "landscape_opportunity_versions",
    ),
    PlannedObject(
        "0077", "index", "ix_landscape_opportunity_versions_epoch_id", "landscape_opportunity_versions",
    ),
    PlannedObject(
        "0077", "index", "ix_landscape_opportunity_versions_cut_id", "landscape_opportunity_versions",
    ),
    PlannedObject(
        "0077", "index", "ix_landscape_opportunity_versions_batch_item_id", "landscape_opportunity_versions",
    ),
    PlannedObject(
        "0077", "constraint", "uq_landscape_assessments_opportunity_version_epoch", "landscape_assessments",
    ),
    PlannedObject(
        "0077", "constraint", "uq_landscape_assessments_epoch_grouping", "landscape_assessments",
    ),
    PlannedObject("0077", "constraint", "ck_landscape_assessments_status", "landscape_assessments"),
    PlannedObject(
        "0077", "constraint", "ck_landscape_assessments_one_key", "landscape_assessments",
    ),
    PlannedObject("0077", "index", "ix_landscape_assessments_status", "landscape_assessments"),
    PlannedObject("0077", "index", "ix_landscape_assessments_grouping_id", "landscape_assessments"),
    PlannedObject(
        "0077", "index", "ix_landscape_assessments_batch_item_id", "landscape_assessments",
    ),
    PlannedObject(
        "0077", "constraint", "uq_landscape_decisions_opportunity_reviewer", "landscape_decisions",
    ),
    PlannedObject("0077", "constraint", "ck_landscape_decisions_decision", "landscape_decisions"),
    PlannedObject(
        "0077", "constraint", "ck_landscape_decisions_reason_length", "landscape_decisions",
    ),
    PlannedObject("0077", "index", "ix_landscape_decisions_reviewer_id", "landscape_decisions"),
    PlannedObject(
        "0077", "index", "ix_landscape_decisions_landscape_assessment_id", "landscape_decisions",
    ),
    PlannedObject(
        "0077", "index", "ix_landscape_decisions_recorded_by_user_id", "landscape_decisions",
    ),
    PlannedObject(
        "0077", "constraint", "uq_landscape_reviews_opportunity_reviewer", "landscape_reviews",
    ),
    PlannedObject("0077", "constraint", "ck_landscape_reviews_score", "landscape_reviews"),
    PlannedObject("0077", "constraint", "ck_landscape_reviews_comment_length", "landscape_reviews"),
    PlannedObject("0077", "index", "ix_landscape_reviews_reviewer_id", "landscape_reviews"),
    PlannedObject(
        "0077", "index", "ix_landscape_reviews_landscape_assessment_id", "landscape_reviews",
    ),
    PlannedObject("0077", "index", "ix_landscape_reviews_recorded_by_user_id", "landscape_reviews"),
    PlannedObject(
        "0077", "constraint", "ck_landscape_review_events_action", "landscape_review_events",
    ),
    PlannedObject(
        "0077", "index", "ix_landscape_review_events_opportunity_id", "landscape_review_events",
    ),
    PlannedObject(
        "0077", "index", "ix_landscape_review_events_landscape_assessment_id", "landscape_review_events",
    ),
    PlannedObject(
        "0077", "index", "ix_landscape_review_events_actor_id", "landscape_review_events",
    ),
    PlannedObject(
        "0077", "index", "ix_landscape_review_events_recorded_by_user_id", "landscape_review_events",
    ),
    PlannedObject(
        "0077", "constraint", "uq_landscape_review_assignments_opportunity_assignee", "landscape_review_assignments",
    ),
    PlannedObject(
        "0077", "index", "ix_landscape_review_assignments_assignee_id", "landscape_review_assignments",
    ),
    PlannedObject(
        "0077", "index", "ix_landscape_review_assignments_assigned_by_user_id", "landscape_review_assignments",
    ),
    PlannedObject(
        "0077", "constraint", "uq_landscape_review_batches_issued_on", "landscape_review_batches",
    ),
    PlannedObject(
        "0077", "constraint", "uq_landscape_review_batch_items_batch_opportunity", "landscape_review_batch_items",
    ),
    PlannedObject(
        "0077", "index", "ix_landscape_review_batch_items_opportunity_id", "landscape_review_batch_items",
    ),
    PlannedObject(
        "0077", "constraint", "uq_landscape_expert_judgments_opportunity_expert_quarter", "landscape_expert_judgments",
    ),
    PlannedObject(
        "0077", "index", "ix_landscape_expert_judgments_expert_id", "landscape_expert_judgments",
    ),
    PlannedObject(
        "0077", "index", "ix_landscape_expert_judgments_landscape_assessment_id", "landscape_expert_judgments",
    ),
    PlannedObject(
        "0077", "constraint", "uq_landscape_reject_audits_item_epoch", "landscape_reject_audits",
    ),
    PlannedObject(
        "0077", "constraint", "ck_landscape_reject_audits_status", "landscape_reject_audits",
    ),
    PlannedObject("0077", "index", "ix_landscape_reject_audits_status", "landscape_reject_audits"),
    PlannedObject(
        "0077", "index", "ix_landscape_reject_audits_epoch_id", "landscape_reject_audits",
    ),
    PlannedObject(
        "0077", "index", "ix_landscape_reject_audits_batch_item_id", "landscape_reject_audits",
    ),
    PlannedObject("0077", "index", "ix_landscape_rescues_item", "landscape_rescues"),
    PlannedObject("0077", "index", "ix_landscape_rescues_epoch_id", "landscape_rescues"),
    PlannedObject("0077", "index", "ix_landscape_rescues_actor_id", "landscape_rescues"),
    PlannedObject("0077", "constraint", "uq_landscape_llm_calls_batch_seq", "landscape_llm_calls"),
    PlannedObject("0077", "index", "ix_landscape_llm_calls_created_at", "landscape_llm_calls"),
    PlannedObject("0077", "constraint", "uq_landscape_reports_kind_created", "landscape_reports"),
    PlannedObject("0077", "constraint", "ck_landscape_reports_kind", "landscape_reports"),
    # 0078_landscape_chat (the landscaping chat, spec 2026-10-30 §13.5). Its foreign keys are
    # named. The three subject CHECKs it redefines recreate existing constraints, so they stay
    # out (as 0065's does), and out of PLANNED_DROPS too, which lists tables only.
    PlannedObject("0078", "column", "landscape_opportunity_id", "assessment_chat_turns"),
    PlannedObject("0078", "column", "landscape_opportunity_id", "assessment_chat_usage"),
    PlannedObject("0078", "column", "landscape_opportunity_id", "assessment_chat_opens"),
    PlannedObject(
        "0078", "constraint", "fk_assessment_chat_turns_landscape_opportunity",
        "assessment_chat_turns",
    ),
    PlannedObject(
        "0078", "constraint", "fk_assessment_chat_usage_landscape_opportunity",
        "assessment_chat_usage",
    ),
    PlannedObject(
        "0078", "constraint", "fk_assessment_chat_opens_landscape_opportunity",
        "assessment_chat_opens",
    ),
    PlannedObject(
        "0078", "index", "ix_assessment_chat_turns_landscape_conversation",
        "assessment_chat_turns",
    ),
    # 0079_landscape_expert_deep (the S6 record an S9-off expert judgment is compared with,
    # design 2026-12-03 C2). Its foreign key is named. It also locks landscape_deep, which no
    # entry names, so tables_sized_between sizes landscape_expert_judgments only.
    PlannedObject("0079", "column", "landscape_deep_id", "landscape_expert_judgments"),
    PlannedObject(
        "0079", "constraint", "fk_landscape_expert_judgments_landscape_deep_id",
        "landscape_expert_judgments",
    ),
    PlannedObject(
        "0079", "index", "ix_landscape_expert_judgments_landscape_deep_id",
        "landscape_expert_judgments",
    ),
)

#: What ``upgrade()`` DROPS. Kept apart from PLANNED_OBJECTS because the collision check
#: must never treat a drop's precondition (the object exists) as a collision. 0026 is
#: the only upgrade-time ``drop_table`` in 0019-0079.
PLANNED_DROPS: tuple[PlannedObject, ...] = (
    PlannedObject("0026", "table", "grantbot_posted_foas"),
)

#: What ``upgrade()`` drops and creates again under the SAME name. Kept out of
#: PLANNED_OBJECTS for the reason the 0036/0039 notes there give (the object's existence
#: is the revision's precondition, so a collision entry would BLOCK every correctly
#: migrated database), and listed here so ``tables_sized_between`` still sizes the table
#: the rebuild locks. 0058 widens the one-active-job predicate to company_discovery.
PLANNED_RECREATES: tuple[PlannedObject, ...] = (
    PlannedObject("0058", "index", "uq_jobs_one_active_per_user_type", "jobs"),
)

REVISION_ORDER = (
    "0018", "0019", "0020", "0021", "0022", "0023", "0024", "0025", "0026", "0027", "0028",
    "0029", "0030", "0031", "0032", "0033", "0034", "0035", "0036", "0037", "0038", "0039",
    "0040", "0041", "0042", "0043", "0044", "0045", "0046", "0047", "0048", "0049", "0050",
    "0051", "0052", "0053", "0054", "0055", "0056", "0057", "0058", "0059", "0060",
    "0061", "0062", "0063", "0064", "0065", "0066", "0067", "0068", "0069", "0070", "0071", "0072",
    "0073", "0074", "0075", "0076", "0077", "0078", "0079",
)


def _pending_revisions(current: str, target: str) -> frozenset[str]:
    """The revisions ``alembic upgrade target`` runs from a database stamped ``current``.

    An unknown ``current`` is read as REVISION_ORDER[0] and an unknown ``target`` as the
    last known revision, so the span errs towards MORE pending revisions, never fewer.
    """
    try:
        lo = REVISION_ORDER.index(current)
    except ValueError:
        lo = 0
    try:
        hi = REVISION_ORDER.index(target)
    except ValueError:
        hi = len(REVISION_ORDER) - 1
    return frozenset(REVISION_ORDER[lo + 1 : hi + 1])


def planned_objects_between(current: str, target: str) -> tuple[PlannedObject, ...]:
    """Objects created by the revisions that will actually run for current -> target.

    A revision already applied cannot collide with itself, so its objects are excluded:
    at 0019 the content columns and ``uq_agent_messages_run_ts`` already exist and that
    is correct, not a collision.
    """
    pending = _pending_revisions(current, target)
    return tuple(o for o in PLANNED_OBJECTS if o.revision in pending)


def tables_created_between(current: str, target: str) -> frozenset[str]:
    """Tables the pending revisions create: absent from a snapshot taken at ``current``."""
    return frozenset(o.name for o in planned_objects_between(current, target) if o.kind == "table")


def tables_dropped_between(current: str, target: str) -> frozenset[str]:
    """Tables the pending revisions drop: present at ``current``, gone at ``target``."""
    pending = _pending_revisions(current, target)
    return frozenset(
        o.name for o in PLANNED_DROPS if o.kind == "table" and o.revision in pending
    )


def tables_sized_between(current: str | None, target: str) -> list[str]:
    """Every existing table a pending revision locks (SC-17), sorted.

    Derived from each pending ``PlannedObject.table`` in PLANNED_OBJECTS and
    PLANNED_RECREATES (tables the chain itself creates have nothing to size), so a
    revision that alters ``jobs`` or ``users`` is sized without a hand-kept list.
    """
    lo = current or "0018"
    created = tables_created_between(lo, target)
    pending = _pending_revisions(lo, target)
    tables = {o.table for o in planned_objects_between(lo, target) if o.table}
    tables |= {o.table for o in PLANNED_RECREATES if o.revision in pending and o.table}
    return sorted(tables - created)


def agent_messages_ddl_pending(current: str | None, target: str) -> bool:
    """Does any pending revision take a lock on agent_messages?

    Derived from PLANNED_OBJECTS: true through 0020 (0021 still builds
    ``ix_agent_messages_run_created``), false from 0021 on.
    """
    return any(
        o.table == "agent_messages" for o in planned_objects_between(current or "0018", target)
    )


# ---------------------------------------------------------------------------
# SQL — kept as module constants so the unit tests can pin them.
# ---------------------------------------------------------------------------

#: Every duplicate group in ONE pass, with the row ids. NULL message_ts is excluded
#: because Postgres UNIQUE treats NULLs as distinct (no NULLS NOT DISTINCT here), so
#: many NULL-ts rows in one run are legal — verified: three such rows coexist with
#: uq_agent_messages_run_ts, and the remediation that NULLs the extras migrates clean.
DUPLICATE_GROUPS_SQL = """
SELECT simulation_run_id::text AS run_id,
       message_ts,
       count(*) AS n,
       array_agg(id::text ORDER BY created_at, id) AS ids
  FROM agent_messages
 WHERE message_ts IS NOT NULL
 GROUP BY simulation_run_id, message_ts
HAVING count(*) > 1
 ORDER BY count(*) DESC, message_ts
"""

#: Preferred remediation: the extra rows are duplicate ingestions of one message, and
#: (run, ts) is an idempotency key. Verified end to end: applying this to a fixture
#: with three duplicate groups (sizes 3, 2, 2) let `alembic upgrade head` reach 0023.
DEDUPE_DELETE_SQL = """\
-- Remediation A (preferred): keep the earliest row of each duplicate group.
BEGIN;
WITH ranked AS (
  SELECT id, row_number() OVER (
           PARTITION BY simulation_run_id, message_ts
           ORDER BY created_at, id) AS rn
    FROM agent_messages
   WHERE message_ts IS NOT NULL
)
DELETE FROM agent_messages WHERE id IN (SELECT id FROM ranked WHERE rn > 1);
COMMIT;"""

#: Alternative that deletes nothing. NULL is exempt from the unique constraint, so the
#: extra rows survive with their canonical id cleared. Verified end to end: 18 rows in,
#: 18 rows out, 11 keeping a message_ts, upgrade reached 0023.
DEDUPE_NULL_SQL = """\
-- Remediation B (loses no rows; the extras lose their canonical message_ts, so they
-- can no longer be matched to a Slack message or upserted idempotently).
BEGIN;
WITH ranked AS (
  SELECT id, row_number() OVER (
           PARTITION BY simulation_run_id, message_ts
           ORDER BY created_at, id) AS rn
    FROM agent_messages
   WHERE message_ts IS NOT NULL
)
UPDATE agent_messages SET message_ts = NULL WHERE id IN (SELECT id FROM ranked WHERE rn > 1);
COMMIT;"""

BLOCKING_SESSIONS_SQL = """
SELECT a.pid,
       a.state,
       a.usename,
       a.application_name,
       coalesce(extract(epoch FROM (now() - a.xact_start)), 0)::float AS xact_age_s,
       coalesce(extract(epoch FROM (now() - a.query_start)), 0)::float AS query_age_s,
       coalesce(a.query, '') AS query,
       EXISTS (
         SELECT 1 FROM pg_locks l
          WHERE l.pid = a.pid
            -- to_regclass, not 'agent_messages'::regclass: the cast raises
            -- UndefinedTable on a database where the table does not exist yet, which
            -- would make preflight crash instead of reporting. NULL compares false.
            AND l.relation = to_regclass('public.agent_messages')
       ) AS holds_agent_messages_lock
  FROM pg_stat_activity a
 WHERE a.datname = current_database()
   AND a.pid <> pg_backend_pid()
   AND a.backend_type = 'client backend'
   -- Exclude our own tooling by name as well as by pid, so a concurrently-running
   -- preflight/postflight is not reported as a blocker of the migration it is checking.
   AND coalesce(a.application_name, '') <> :app_name
   AND (a.xact_start IS NOT NULL OR a.state <> 'idle')
 ORDER BY a.xact_start NULLS LAST
"""

#: Set on our own connections and excluded from BLOCKING_SESSIONS_SQL.
APPLICATION_NAME = "copi_migration_check"

ROW_COUNT_SQL = """
SELECT c.relname AS table_name
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE n.nspname = :schema
   AND c.relkind = 'r'
 ORDER BY c.relname
"""

# ---------------------------------------------------------------------------
# Pure helpers (no database, no I/O) — unit tested in tests/unit/test_migration_checks.py
# ---------------------------------------------------------------------------


def exit_code_for(statuses: list[str]) -> int:
    """BLOCK dominates WARN dominates PASS."""
    if BLOCK in statuses:
        return EXIT_BLOCKED
    if WARN in statuses:
        return EXIT_WARN
    return EXIT_OK


def worst_status(statuses: list[str]) -> str:
    if BLOCK in statuses:
        return BLOCK
    if WARN in statuses:
        return WARN
    return PASS


def worst_status_exit(statuses: list[str]) -> int:
    """The exit code the statuses *mean*, ignoring any per-script remapping of WARN."""
    return exit_code_for(statuses)


def estimate_lock_window_ms(rows: int) -> tuple[float, float]:
    """(floor, ceiling) milliseconds of ACCESS EXCLUSIVE on agent_messages.

    The whole pending chain runs in ONE transaction (env.py does not pass
    ``transaction_per_migration``), so the first lock taken on agent_messages is held
    until the final commit: the lock window is the chain, not the index build.
    """
    floor_ms = LOCK_WINDOW_FIXED_MS + LOCK_WINDOW_PER_ROW_MS * max(rows, 0)
    return floor_ms, floor_ms * LOCK_WINDOW_CONTENTION_FACTOR


def sizing_status(rows: int, ceiling_ms: float) -> tuple[str, str]:
    """PASS for a sub-10s window; WARN once a maintenance window is warranted."""
    if rows > LOCK_WINDOW_CALIBRATED_MAX_ROWS:
        return (
            WARN,
            f"{rows:,} rows is beyond the calibrated range (<= "
            f"{LOCK_WINDOW_CALIBRATED_MAX_ROWS:,}); the estimate is an extrapolation.",
        )
    if ceiling_ms > LOCK_WINDOW_WARN_MS:
        return (
            WARN,
            f"worst-case lock window {ceiling_ms / 1000:.1f}s exceeds "
            f"{LOCK_WINDOW_WARN_MS / 1000:.0f}s — schedule a window, do not migrate hot.",
        )
    return PASS, f"worst-case lock window {ceiling_ms / 1000:.1f}s."


def revision_status(current: str | None, target: str) -> tuple[str, str]:
    """Classify the DB's stamped revision against the supported starting points."""
    if current is None:
        return (
            BLOCK,
            "no alembic_version row (or no alembic_version table): this database has "
            "never been stamped, so alembic would replay the chain from 0001 over "
            "whatever schema is already there.",
        )
    if current == target:
        return PASS, f"already at the target revision {target}; migration is a no-op."
    if target not in REVISION_ORDER:
        return (
            BLOCK,
            f"target {target} is not a revision this tool knows "
            f"({REVISION_ORDER[0]}..{REVISION_ORDER[-1]}).",
        )
    if current in REVISION_ORDER and REVISION_ORDER.index(target) < REVISION_ORDER.index(current):
        return (
            BLOCK,
            f"target {target} is BEHIND the stamp {current}. `alembic upgrade {target}` is "
            "a silent no-op (exit 0) and this tool never downgrades.",
        )
    if current in SUPPORTED_START_REVISIONS:
        return PASS, f"at {current}, a supported starting point."
    return (
        BLOCK,
        f"at {current}, which is not a supported starting point "
        f"({', '.join(SUPPORTED_START_REVISIONS)}) nor the target {target}.",
    )


def resolve_lock_timeout_ms(env: dict[str, str], env_py_source: str | None) -> tuple[str, str]:
    """What lock_timeout the migration will actually run with, and where it came from."""
    if "ALEMBIC_LOCK_TIMEOUT_MS" in env:
        return env["ALEMBIC_LOCK_TIMEOUT_MS"], "ALEMBIC_LOCK_TIMEOUT_MS in the environment"
    if env_py_source:
        m = re.search(
            r"""ALEMBIC_LOCK_TIMEOUT_MS["']?\s*,\s*["'](\d+)["']""", env_py_source
        )
        if m:
            return m.group(1), "alembic/env.py default"
        if "lock_timeout" not in env_py_source:
            return "0", "alembic/env.py sets no lock_timeout (Postgres default: wait forever)"
    return "unknown", "could not determine"


def harness_findings(env_py_source: str) -> list[str]:
    """Statements in ``do_run_migrations`` that autobegin a transaction too early.

    If the connection is already in a transaction when ``context.configure()`` builds
    the MigrationContext, ``_in_external_transaction`` is set and
    ``begin_transaction()`` returns a ``nullcontext()``. Alembic then assumes the caller
    owns the transaction; env.py's caller (``run_async_migrations``) exits its
    ``connect()`` block without committing, so the DDL is rolled back and
    ``alembic upgrade`` still exits 0 with a full "Running upgrade" log.

    Verified on this repo: with ``lock_timeout`` set this way, ``alembic upgrade 0018``
    reported nine successful revisions and left the database with zero tables; with
    ``ALEMBIC_LOCK_TIMEOUT_MS=0`` (which skips the statement) the same command left 25
    tables and version 0018.
    """
    autobegin_methods = {"execute", "exec_driver_sql", "scalar", "scalars", "begin"}
    try:
        tree = ast.parse(env_py_source)
    except SyntaxError as exc:  # pragma: no cover - defensive
        return [f"could not parse alembic/env.py: {exc}"]

    findings: list[str] = []
    for func in ast.walk(tree):
        if not isinstance(func, ast.FunctionDef) or func.name != "do_run_migrations":
            continue
        conn_names = {a.arg for a in func.args.args}
        for node in ast.walk(func):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            if not isinstance(fn, ast.Attribute):
                continue
            # Stop looking once we reach the demarcation call itself.
            if fn.attr in {"configure", "begin_transaction"}:
                continue
            if fn.attr in autobegin_methods and isinstance(fn.value, ast.Name):
                if fn.value.id in conn_names:
                    findings.append(
                        f"alembic/env.py:{node.lineno} calls "
                        f"{fn.value.id}.{fn.attr}(...) inside do_run_migrations before "
                        "context.begin_transaction(), which autobegins a transaction and "
                        "makes alembic skip its own commit"
                    )
    return findings


def legacy_inventory_status(recoverable: int, unrecoverable: int) -> tuple[str, str]:
    """Rows that end up with ``content = ''``: Slack-recoverable vs gone for good."""
    if recoverable == 0 and unrecoverable == 0:
        return PASS, "no rows will be left with an empty content column."
    parts = []
    if recoverable:
        parts.append(f"{recoverable:,} Slack-recoverable (channel_id NOT LIKE 'local:%')")
    if unrecoverable:
        parts.append(f"{unrecoverable:,} PERMANENTLY UNRECOVERABLE (channel_id LIKE 'local:%')")
    return WARN, "; ".join(parts) + "."


#: An `active` session holding a transaction younger than this will release its locks on
#: its own before it matters; older than this and it is indistinguishable from a stuck
#: one. Idle-in-transaction is BLOCKed at any age, because nothing will end it.
DEFAULT_MAX_TOLERABLE_XACT_AGE_S = 5.0


def blocking_sessions_status(
    sessions: list[dict], max_xact_age_s: float = DEFAULT_MAX_TOLERABLE_XACT_AGE_S
) -> tuple[str, str]:
    """BLOCK on idle-in-transaction (any age) or a long open transaction; WARN otherwise.

    An idle-in-transaction reader is enough to stall the whole table: verified — one
    ``BEGIN; SELECT count(*) FROM agent_messages;`` left idle made
    ``alembic upgrade head`` from 0018 fail on ``lock_timeout`` after 3s, and while the
    ACCESS EXCLUSIVE request sat ungranted in the queue a brand-new
    ``SELECT count(*)`` from a third session timed out too, because a pending
    ACCESS EXCLUSIVE queues AHEAD of new readers.
    """
    in_txn = [s for s in sessions if (s.get("xact_age_s") or 0) > 0]
    idle_in_txn = [s for s in in_txn if str(s.get("state", "")).startswith("idle in transaction")]
    if idle_in_txn:
        return (
            BLOCK,
            f"{len(idle_in_txn)} session(s) idle in transaction. A pending "
            "ACCESS EXCLUSIVE request queues ahead of new readers, so this migration "
            "would stall every query on agent_messages until the idle transaction ends.",
        )
    long_txn = [s for s in in_txn if (s.get("xact_age_s") or 0) > max_xact_age_s]
    if long_txn:
        return (
            BLOCK,
            f"{len(long_txn)} session(s) with a transaction open longer than "
            f"{max_xact_age_s:.0f}s. Any of them can hold a lock that conflicts with "
            "0019's ACCESS EXCLUSIVE on agent_messages.",
        )
    if in_txn:
        return (
            WARN,
            f"{len(in_txn)} session(s) with a transaction open for under "
            f"{max_xact_age_s:.0f}s. Short enough to release on its own, but it means the "
            "database is still being used; stop the writers before migrating.",
        )
    if sessions:
        return (
            WARN,
            f"{len(sessions)} active session(s) with no open transaction. They will be "
            "blocked (not blocking) for the duration of the lock window; a writer that "
            "retries is fine, one that raises is not.",
        )
    return PASS, "no other client sessions on this database."


@dataclass
class BackupFacts:
    """Everything the backup check needs to decide, gathered by ``inspect_backup``."""

    path: str | None = None
    exists: bool = False
    size_bytes: int = 0
    age_hours: float | None = None
    fmt: str = "unknown"  # 'plain' | 'gzip' | 'custom' | 'unknown'
    scanned: bool = False
    has_agent_messages_ddl: bool = False
    has_agent_messages_data: bool = False
    read_error: str | None = None
    override_reason: str | None = None
    live_agent_messages_rows: int = 0


def evaluate_backup(
    facts: BackupFacts,
    max_age_hours: float = DEFAULT_BACKUP_MAX_AGE_HOURS,
    min_bytes: int = DEFAULT_BACKUP_MIN_BYTES,
) -> tuple[str, list[str]]:
    """BLOCK unless a recent, data-bearing dump is demonstrably present.

    This matters more than it looks: 0019's downgrade DROPs the content columns, so a
    rollback past 0019 destroys every message body written after the cutover. The dump
    is the only way back.

    Size alone cannot establish that a dump carries data. Measured on this schema: a
    ``--schema-only`` dump is ~38 kB at 100k rows AND at 1M rows, while a full gzipped
    dump is 7-9% of ``pg_database_size``. So the check looks for an actual data section.
    """
    notes: list[str] = []
    if facts.override_reason:
        return WARN, [
            "backup NOT verified by preflight; overridden with "
            f"--backup-verified-elsewhere={facts.override_reason!r}. "
            "Rollback past 0019 destroys agent_messages.content — be certain."
        ]
    if not facts.exists:
        return BLOCK, [
            "no backup found. Rollback past 0019 DROPs agent_messages.content, "
            "sender_name, is_bot and posted_at, so there is no way back without one.",
            "Take one and re-run:",
            "  docker compose -f docker-compose.prod.yml exec -T postgres pg_dump -U copi -d copi | gzip "
            "> backups/copi_$(date +%Y%m%dT%H%M%S).sql.gz",
            "then pass --backup-path backups/<file>.",
        ]
    if facts.read_error:
        return BLOCK, [f"backup at {facts.path} could not be read: {facts.read_error}"]
    if facts.size_bytes < min_bytes:
        return BLOCK, [
            f"backup at {facts.path} is {facts.size_bytes:,} bytes, under the "
            f"{min_bytes:,}-byte floor — truncated or empty."
        ]
    if facts.age_hours is not None and facts.age_hours > max_age_hours:
        return BLOCK, [
            f"backup at {facts.path} is {facts.age_hours:.1f}h old, older than the "
            f"{max_age_hours:.0f}h threshold. Every message written since is not in it.",
            "  docker compose -f docker-compose.prod.yml exec -T postgres pg_dump -U copi -d copi | gzip "
            "> backups/copi_$(date +%Y%m%dT%H%M%S).sql.gz",
        ]
    if facts.fmt == "custom":
        return WARN, [
            f"backup at {facts.path} is a pg_dump custom-format archive. Neither "
            "pg_restore nor psql is installed in the app image, so preflight cannot "
            "confirm it carries data. Verify by hand on the postgres container:",
            "  docker compose -f docker-compose.prod.yml exec -T postgres pg_restore -l /path/to/dump "
            "| grep -c 'TABLE DATA'",
        ]
    if facts.fmt == "unknown":
        return BLOCK, [
            f"backup at {facts.path} is not a recognisable pg_dump output (not plain "
            "SQL, not gzip, no PGDMP magic). Point --backup-path at a real dump."
        ]
    if not facts.has_agent_messages_ddl:
        return BLOCK, [
            f"backup at {facts.path} contains no agent_messages definition at all — it "
            "is not a dump of this database."
        ]
    if facts.live_agent_messages_rows > 0 and not facts.has_agent_messages_data:
        return BLOCK, [
            f"backup at {facts.path} defines agent_messages but contains NO data section "
            f"for it, while the live table holds {facts.live_agent_messages_rows:,} rows. "
            "This is a --schema-only dump; restoring it would lose every message.",
            "  docker compose -f docker-compose.prod.yml exec -T postgres pg_dump -U copi -d copi | gzip "
            "> backups/copi_$(date +%Y%m%dT%H%M%S).sql.gz",
        ]
    notes.append(
        f"{facts.path} — {facts.size_bytes:,} bytes, "
        f"{'age unknown' if facts.age_hours is None else f'{facts.age_hours:.1f}h old'}, "
        f"format {facts.fmt}, agent_messages data section present."
    )
    return PASS, notes


def compare_row_counts(
    before: dict[str, int],
    after: dict[str, int],
    allow_growth: bool = False,
    expected_new: tuple[str, ...] | frozenset[str] = (),
    expected_dropped: tuple[str, ...] | frozenset[str] = (),
) -> tuple[bool, list[str]]:
    """Compare a preflight snapshot against a postflight count. Shared by both scripts.

    Shrinkage is always a failure. Growth is a failure unless ``allow_growth``, because
    the migration itself inserts no rows: if a count went up, a writer was live during
    the migration and the lock-window analysis was wrong.

    ``expected_new`` names the tables the pending revisions CREATE
    (``tables_created_between``). They are absent from the preflight snapshot by
    construction, so their absence there is not a finding, but they must come out of
    the migration empty: rows in one mean a writer was live, and fail unless
    ``allow_growth``. A table appearing that the chain does not create is always a
    finding, and so is a table in ``expected_new`` that is absent afterwards: the chain
    was supposed to create it. ``expected_new`` is consulted only for tables missing from
    ``before``, so it can never mask the loss or disappearance of a table that was
    snapshotted.

    ``expected_dropped`` names the tables the pending revisions DROP
    (``tables_dropped_between``, i.e. 0026's grantbot_posted_foas). Such a table being
    gone afterwards is correct; such a table still existing means that revision did not
    really run, and is a finding.
    """
    problems: list[str] = []
    expected_new = frozenset(expected_new)
    expected_dropped = frozenset(expected_dropped)
    # expected_new is in the loop so a table the chain should have created, but which is
    # absent from BOTH counts, is still visited: iterating before | after alone passed it.
    for table in sorted(set(before) | set(after) | expected_new):
        b = before.get(table)
        a = after.get(table)
        if table in expected_dropped:
            if a is not None:
                problems.append(
                    f"{table}: the migration drops this table, but it still exists "
                    f"({a:,} rows)"
                )
            continue
        if b is None:
            if table in expected_new:
                if a is None:
                    problems.append(
                        f"{table}: this migration creates the table, but it is MISSING "
                        "after the upgrade"
                    )
                elif a and not allow_growth:
                    problems.append(
                        f"{table}: created by this migration but holds {a:,} rows; the "
                        "migration inserts nothing into a table it creates, so a writer "
                        "was live"
                    )
                continue
            problems.append(f"{table}: table did not exist before the migration, now {a:,} rows")
            continue
        if a is None:
            problems.append(f"{table}: existed before with {b:,} rows, now MISSING")
            continue
        if a < b:
            problems.append(f"{table}: {b:,} rows before, {a:,} after — {b - a:,} rows LOST")
        elif a > b and not allow_growth:
            problems.append(
                f"{table}: {b:,} rows before, {a:,} after — grew by {a - b:,}; the "
                "migration inserts nothing, so a writer was live"
            )
    return (not problems), problems


def normalize_async_url(url: str) -> str:
    """Force the asyncpg driver, whatever dialect spelling the caller used."""
    if url.startswith("postgresql+asyncpg://"):
        return url
    for prefix in ("postgresql+psycopg2://", "postgresql+psycopg://", "postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+asyncpg://" + url[len(prefix) :]
    return url


def database_identity(url: str) -> dict[str, str | int | None]:
    """Host, port and database name of a DSN, for tying a snapshot to one database.

    The user and password are deliberately left out: a rotated password is the same
    database. A missing port reads as Postgres's default 5432, so ``host`` and
    ``host:5432`` compare equal. Works on a ``redact_url`` result too.
    """
    parts = urlsplit(url)
    try:
        port = parts.port
    except ValueError:
        port = None
    return {
        "host": parts.hostname,
        "port": port if port is not None else 5432,
        "database": parts.path.lstrip("/") or None,
    }


def redact_url(url: str) -> str:
    """Hide the password so the report is safe to paste into a ticket."""
    return re.sub(r"://([^:/@]+):[^@]*@", r"://\1:***@", url)


def scan_dump_text(text: str, table: str = "agent_messages") -> tuple[bool, bool]:
    """(defines the table, carries a data section for it) for a plain-SQL dump body."""
    has_ddl = bool(re.search(rf"CREATE TABLE (?:\w+\.)?{re.escape(table)}\b", text))
    has_data = bool(
        re.search(rf"^COPY (?:\w+\.)?{re.escape(table)}\b[^\n]*FROM stdin;", text, re.M)
        or re.search(rf"^INSERT INTO (?:\w+\.)?{re.escape(table)}\b", text, re.M)
    )
    return has_ddl, has_data


# ---------------------------------------------------------------------------
# Report model
# ---------------------------------------------------------------------------


@dataclass
class CheckResult:
    number: int
    title: str
    status: str
    detail: str = ""
    remediation: list[str] = field(default_factory=list)
    data: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "number": self.number,
            "title": self.title,
            "status": self.status,
            "detail": self.detail,
            "remediation": self.remediation,
            "data": self.data,
        }


class Report:
    #: Verdict wording per script. postflight has no "operator judgement" tier: its
    #: contract is 0 = verified / 1 = failed, so warnings there exit 0.
    VERDICTS = {
        "preflight": {
            EXIT_OK: "SAFE TO MIGRATE",
            EXIT_BLOCKED: "BLOCKED — DO NOT MIGRATE",
            EXIT_WARN: "WARNINGS ONLY — operator judgement required",
        },
        "postflight": {
            EXIT_OK: "VERIFIED",
            EXIT_BLOCKED: "VERIFICATION FAILED",
            EXIT_WARN: "VERIFIED WITH WARNINGS",
        },
    }

    def __init__(self, kind: str, warn_exit_code: int = EXIT_WARN) -> None:
        self.kind = kind
        self.warn_exit_code = warn_exit_code
        self.checks: list[CheckResult] = []
        self.extra: dict = {}

    def add(
        self,
        title: str,
        status: str,
        detail: str = "",
        remediation: list[str] | None = None,
        data: dict | None = None,
    ) -> CheckResult:
        res = CheckResult(
            number=len(self.checks) + 1,
            title=title,
            status=status,
            detail=detail,
            remediation=list(remediation or []),
            data=dict(data or {}),
        )
        self.checks.append(res)
        return res

    async def add_guarded(self, title: str, factory):
        """Run a check, turning any unexpected exception into a BLOCK item.

        A safety gate that dies with a traceback gives the operator no verdict at all,
        which is strictly worse than a loud failure: the temptation is then to migrate
        anyway because "the checker is broken". Every check is therefore fenced.
        """
        import inspect

        try:
            result = factory()
            if inspect.isawaitable(result):
                result = await result
            self.add(*result)
        except Exception as exc:  # noqa: BLE001 - the exception IS the finding
            self.add(
                title,
                BLOCK,
                f"this check could not be completed: {type(exc).__name__}: "
                f"{str(exc).strip().splitlines()[0] if str(exc).strip() else exc}",
                [
                    "Treat an incomplete check as a failed one. Re-run with the full "
                    "traceback to see why:",
                    "  python scripts/migrate/preflight.py --json  # then read the "
                    "stderr traceback",
                ],
                {"exception": type(exc).__name__},
            )

    @property
    def statuses(self) -> list[str]:
        return [c.status for c in self.checks]

    def exit_code(self) -> int:
        if BLOCK in self.statuses:
            return EXIT_BLOCKED
        if WARN in self.statuses:
            return self.warn_exit_code
        return EXIT_OK

    def render_text(self) -> str:
        lines: list[str] = []
        for c in self.checks:
            lines.append(f"{c.number:2d}. [{c.status:5s}] {c.title}")
            if c.detail:
                for para in c.detail.splitlines():
                    lines.append(f"          {para}")
            for r in c.remediation:
                for i, para in enumerate(r.splitlines()):
                    lines.append(("       --> " if i == 0 else "           ") + para)
        n_block = self.statuses.count(BLOCK)
        n_warn = self.statuses.count(WARN)
        lines.append("")
        table = self.VERDICTS.get(self.kind, self.VERDICTS["preflight"])
        # With warn_exit_code=0 a WARN run still exits 0, so pick the wording off the
        # statuses rather than the exit code or a warning would read as a clean pass.
        if BLOCK in self.statuses:
            verdict = table[EXIT_BLOCKED]
        elif WARN in self.statuses:
            verdict = table[EXIT_WARN]
        else:
            verdict = table[EXIT_OK]
        lines.append(
            f"{verdict}  ({len(self.checks)} checks, {n_block} "
            f"{'FAIL' if self.kind == 'postflight' else 'BLOCK'}, {n_warn} WARN, "
            f"exit {self.exit_code()})"
        )
        return "\n".join(lines)

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "exit_code": self.exit_code(),
            "verdict": {EXIT_OK: "ok", EXIT_BLOCKED: "blocked", EXIT_WARN: "warn"}[
                worst_status_exit(self.statuses)
            ],
            "checks": [c.to_dict() for c in self.checks],
            **self.extra,
        }


# ---------------------------------------------------------------------------
# Database access
# ---------------------------------------------------------------------------


def resolve_database_url(cli_value: str | None) -> str:
    """--database-url, else DATABASE_URL, else the app's configured URL."""
    if cli_value:
        return normalize_async_url(cli_value)
    env_value = os.environ.get("DATABASE_URL")
    if env_value:
        return normalize_async_url(env_value)
    from src.config import get_settings  # imported lazily: keeps the pure logic importable

    return normalize_async_url(get_settings().database_url)


async def open_connection(url: str, statement_timeout_ms: int):
    """An AUTOCOMMIT connection with bounded waits.

    AUTOCOMMIT matters: a checker that held an open transaction would itself become the
    thing that stalls the migration it just blessed. lock_timeout keeps our own catalog
    probes from queueing behind somebody else's DDL.
    """
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(
        url,
        isolation_level="AUTOCOMMIT",
        pool_pre_ping=False,
        connect_args={"server_settings": {"application_name": APPLICATION_NAME}},
    )
    conn = await engine.connect()
    await conn.execute(text(f"SET statement_timeout = {int(statement_timeout_ms)}"))
    await conn.execute(text("SET lock_timeout = 1000"))
    await conn.execute(text("SET idle_in_transaction_session_timeout = 5000"))
    return engine, conn


async def fetch_all(conn, sql: str, **params) -> list[dict]:
    from sqlalchemy import text

    result = await conn.execute(text(sql), params)
    return [dict(row) for row in result.mappings()]


async def fetch_one_value(conn, sql: str, **params):
    from sqlalchemy import text

    result = await conn.execute(text(sql), params)
    row = result.first()
    return None if row is None else row[0]


async def current_revision(conn) -> str | None:
    """The stamped revision, or None if the table is missing or empty."""
    exists = await fetch_one_value(
        conn, "SELECT to_regclass('public.alembic_version') IS NOT NULL"
    )
    if not exists:
        return None
    return await fetch_one_value(conn, "SELECT version_num FROM alembic_version LIMIT 1")


async def table_exists(conn, name: str) -> bool:
    return bool(await fetch_one_value(conn, f"SELECT to_regclass('public.{name}') IS NOT NULL"))


async def column_exists(conn, table: str, column: str) -> bool:
    return bool(
        await fetch_one_value(
            conn,
            "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
            "WHERE table_schema='public' AND table_name=:t AND column_name=:c)",
            t=table,
            c=column,
        )
    )


async def existing_object_names(conn) -> dict[str, set[str]]:
    """One catalog sweep for every kind of name the chain will try to create."""
    out: dict[str, set[str]] = {"table": set(), "index": set(), "constraint": set(), "type": set()}
    for row in await fetch_all(
        conn,
        # relkind::text, NOT relkind. pg_class.relkind is Postgres' internal "char" type
        # and asyncpg decodes it to BYTES (b'r', b'i'), so `row["k"] == "r"` is silently
        # always False and this check would fail OPEN — passing every table and index
        # collision. Verified: without the cast, a pre-existing
        # ix_agent_messages_run_posted (which really does abort migration 0019 with
        # DuplicateTableError) was reported as no collision at all.
        "SELECT c.relname AS n, c.relkind::text AS k FROM pg_class c "
        "JOIN pg_namespace ns ON ns.oid = c.relnamespace WHERE ns.nspname='public'",
    ):
        if row["k"] == "r":
            out["table"].add(row["n"])
        elif row["k"] == "i":
            out["index"].add(row["n"])
    for row in await fetch_all(
        conn,
        "SELECT conname AS n FROM pg_constraint con "
        "JOIN pg_namespace ns ON ns.oid = con.connamespace WHERE ns.nspname='public'",
    ):
        out["constraint"].add(row["n"])
    for row in await fetch_all(
        conn,
        "SELECT t.typname AS n FROM pg_type t JOIN pg_namespace ns ON ns.oid = t.typnamespace "
        "WHERE ns.nspname='public' AND t.typtype='e'",
    ):
        out["type"].add(row["n"])
    return out


async def snapshot_row_counts(conn) -> dict[str, int]:
    """Exact counts for every user table. Exact, not reltuples: reltuples is an estimate
    that a fresh table reports as -1, which would make the postflight comparison a
    coin toss."""
    tables = [r["table_name"] for r in await fetch_all(conn, ROW_COUNT_SQL, schema=SNAPSHOT_SCHEMA)]
    counts: dict[str, int] = {}
    for t in tables:
        counts[t] = int(await fetch_one_value(conn, f'SELECT count(*) FROM public."{t}"'))
    return counts


# ---------------------------------------------------------------------------
# Backup discovery
# ---------------------------------------------------------------------------


def find_backup(path_arg: str | None) -> Path | None:
    """A file, the newest matching file in a directory, or the newest in the defaults."""
    candidates: list[Path] = []
    if path_arg:
        p = Path(path_arg)
        if p.is_file():
            return p
        if p.is_dir():
            for pattern in BACKUP_GLOBS:
                candidates.extend(p.glob(pattern))
        else:
            return None
    else:
        for d in DEFAULT_BACKUP_DIRS:
            base = Path(d) if Path(d).is_absolute() else REPO_ROOT / d
            if base.is_dir():
                for pattern in BACKUP_GLOBS:
                    candidates.extend(base.glob(pattern))
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime)


def inspect_backup(path: Path | None, live_rows: int, override: str | None) -> BackupFacts:
    facts = BackupFacts(live_agent_messages_rows=live_rows, override_reason=override)
    if path is None:
        return facts
    facts.path = str(path)
    if not path.is_file():
        return facts
    facts.exists = True
    st = path.stat()
    facts.size_bytes = st.st_size
    facts.age_hours = max(0.0, (time.time() - st.st_mtime) / 3600.0)
    try:
        with path.open("rb") as fh:
            head = fh.read(8)
        if head[:2] == b"\x1f\x8b":
            facts.fmt = "gzip"
            with gzip.open(path, "rt", errors="replace") as gz:
                body = gz.read(BACKUP_SCAN_BYTES)
        elif head[:5] == b"PGDMP":
            facts.fmt = "custom"
            return facts
        else:
            with path.open("rt", errors="replace") as fh:
                body = fh.read(BACKUP_SCAN_BYTES)
            facts.fmt = "plain" if ("CREATE TABLE" in body or "PostgreSQL database dump" in body) else "unknown"
            if facts.fmt == "unknown":
                return facts
        facts.scanned = True
        facts.has_agent_messages_ddl, facts.has_agent_messages_data = scan_dump_text(body)
    except (OSError, EOFError, UnicodeError) as exc:
        # EOFError, not OSError, is what a TRUNCATED gzip raises ("Compressed file ended
        # before the end-of-stream marker was reached") — and a truncated dump is exactly
        # the case this check exists for, so crashing on it would be the worst outcome.
        # gzip.BadGzipFile is an OSError subclass and is covered by the first arm.
        facts.read_error = f"{type(exc).__name__}: {exc}"
    return facts


# ---------------------------------------------------------------------------
# The checks
# ---------------------------------------------------------------------------


async def run_preflight(args) -> Report:
    report = Report("preflight")
    url = resolve_database_url(args.database_url)
    report.extra["database_url"] = redact_url(url)
    report.extra["target"] = args.target
    report.extra["generated_at"] = time.time()

    engine, conn = await open_connection(url, args.statement_timeout_ms)
    try:
        # --- 1. current revision -------------------------------------------------
        try:
            rev = await current_revision(conn)
        except Exception as exc:  # noqa: BLE001
            report.add(
                "Stamped alembic revision is a supported starting point",
                BLOCK,
                f"could not read alembic_version: {type(exc).__name__}: {exc}",
                ["Check connectivity and permissions; nothing else here can be trusted "
                 "until this works."],
                {},
            )
            return report
        status, reason = revision_status(rev, args.target)
        remediation: list[str] = []
        if status == BLOCK:
            remediation = [
                "Confirm what is actually in the database before doing anything:",
                "  SELECT * FROM alembic_version;",
                "If the database is genuinely empty, create it from scratch instead of "
                "migrating: alembic upgrade head.",
                "If it is stamped at an unexpected revision, bring it to one of "
                f"SUPPORTED_START_REVISIONS ({', '.join(SUPPORTED_START_REVISIONS)}) "
                "first and re-run this preflight.",
                f"If --target is unknown or behind the stamp, pass a target at or after "
                f"the stamp (default {DEFAULT_TARGET}, the single alembic head).",
            ]
        report.add(
            "Stamped alembic revision is a supported starting point",
            status,
            f"alembic_version = {rev!r}; target {args.target}. {reason}",
            remediation,
            {"current_revision": rev, "target": args.target},
        )
        report.extra["current_revision"] = rev

        # --- 2. single head, no duplicate revision ids ---------------------------
        await report.add_guarded(
            "Exactly one alembic head, no duplicate revision ids",
            lambda: check_alembic_scripts(rev, args.target),
        )

        # --- 3. is this 0019 the RIGHT 0019? -------------------------------------
        await report.add_guarded(
            "The 0019 stamp is the content 0019, not the cohort-branch 0019",
            lambda: check_ambiguous_revision(conn, rev),
        )

        # --- 4. THE HARD BLOCKER: duplicate (run, message_ts) -------------------
        await report.add_guarded(
            "No duplicate (simulation_run_id, message_ts) in agent_messages",
            lambda: check_duplicate_run_ts(conn, rev, args.max_duplicate_groups),
        )

        # --- 5. objects the chain will create that already exist ----------------
        await report.add_guarded(
            "Objects the pending revisions create do not already exist",
            lambda: check_name_collisions(conn, rev, args.target),
        )

        # --- 6. rows that make a downgrade past 0019 impossible -----------------
        await report.add_guarded(
            "Rows that would block a downgrade past 0019 (agent_messages.agent_id IS NULL)",
            lambda: check_downgrade_blockers(conn, rev),
        )

        # --- 7. blocking sessions ------------------------------------------------
        await report.add_guarded(
            "No sessions that would block (or be blocked by) the ACCESS EXCLUSIVE lock",
            lambda: check_blocking_sessions(conn, args.max_xact_age_s),
        )

        # --- 8. migration harness commits what it applies -----------------------
        await report.add_guarded(
            "Migration harness commits what it applies (alembic/env.py)",
            check_migration_harness,
        )

        # --- 9. sizing / expected lock window ------------------------------------
        rows = 0
        try:
            sizing = await check_sizing(conn, rev, args.target)
            report.add(*sizing)
            rows = sizing[4].get("agent_messages_rows", 0)
        except Exception as exc:  # noqa: BLE001
            report.add(
                "Sizing and expected lock window",
                BLOCK,
                f"this check could not be completed: {type(exc).__name__}: {exc}",
                [],
                {},
            )

        # --- 10. index growth headroom -------------------------------------------
        await report.add_guarded(
            "Disk headroom for the indexes 0019/0021 add",
            lambda: check_index_growth(conn, rev, args.target),
        )

        # --- 11. legacy-row inventory --------------------------------------------
        await report.add_guarded(
            "Legacy-row inventory (rows that will have content = '')",
            lambda: check_legacy_inventory(conn, rev),
        )

        # --- 11b. every agent role is valid (spec §8.5) ------------
        await report.add_guarded(
            "Every agent role has a ROLE_CAPABILITIES entry and a valid manifest",
            lambda: check_agent_roles(conn),
        )

        # --- 12. backup ----------------------------------------------------------
        await report.add_guarded(
            "Recent, non-trivial backup exists", lambda: check_backup(args, rows)
        )

        # --- 13. row-count snapshot for postflight -------------------------------
        report.extra["lock_timeout_ms"], report.extra["lock_timeout_source"] = (
            resolve_lock_timeout_ms(dict(os.environ), read_env_py())
        )

        async def _snapshot_check():
            counts = await snapshot_row_counts(conn)
            report.extra["row_counts"] = counts
            status_, detail_, rem_ = write_snapshot(args, report, counts, rev)
            return (
                "Row-count snapshot written for postflight",
                status_,
                detail_,
                rem_,
                {"tables": len(counts), "total_rows": sum(counts.values())},
            )

        await report.add_guarded("Row-count snapshot written for postflight", _snapshot_check)
    finally:
        await conn.close()
        await engine.dispose()
    return report


async def check_alembic_scripts(rev: str | None, target: str):
    """Mirror scripts/ci.sh's alembic guard, but relate it to the live DB.

    Two migrations sharing a revision id is invisible to git and to pytest, and at
    deploy time a targeted ``upgrade <rev>`` applies whichever file sorts last while
    stamping the database as fully migrated.
    """
    versions = sorted((REPO_ROOT / "alembic" / "versions").glob("*.py"))
    ids: dict[str, list[str]] = {}
    downs: dict[str, str | None] = {}
    for f in versions:
        src = f.read_text()
        m = re.search(r'^revision(?::\s*str)?\s*=\s*["\']([^"\']+)["\']', src, re.M)
        d = re.search(r'^down_revision(?::[^=]*)?\s*=\s*(?:["\']([^"\']+)["\']|None)', src, re.M)
        if not m:
            continue
        ids.setdefault(m.group(1), []).append(f.name)
        downs[m.group(1)] = d.group(1) if (d and d.group(1)) else None
    dupes = {k: v for k, v in ids.items() if len(v) > 1}
    parents = {v for v in downs.values() if v}
    heads = sorted(set(ids) - parents)
    detail = f"{len(versions)} migration files, {len(ids)} revision ids, heads={heads}."
    if dupes:
        return (
            "Exactly one alembic head, no duplicate revision ids",
            BLOCK,
            detail + f" DUPLICATE revision ids: {dupes}",
            [
                "Renumber the newer migration onto the current head before deploying:",
                "  grep -h '^revision' alembic/versions/*.py | sort | uniq -d",
                "A targeted `alembic upgrade <rev>` on a duplicate-id tree stamps the "
                "database as migrated while silently skipping one of the two files.",
            ],
            {"duplicates": dupes, "heads": heads},
        )
    if len(heads) != 1:
        return (
            "Exactly one alembic head, no duplicate revision ids",
            BLOCK,
            detail + " Expected exactly one head.",
            ["  python -m alembic heads", "Renumber the newer migration onto the current head."],
            {"heads": heads},
        )
    if heads[0] != target:
        return (
            "Exactly one alembic head, no duplicate revision ids",
            WARN,
            detail + f" The single head is {heads[0]}, not the requested target {target}.",
            [f"Pass --target {heads[0]}, or migrate to {target} deliberately with "
             f"`alembic upgrade {target}`."],
            {"heads": heads},
        )
    if rev is not None and rev not in ids:
        return (
            "Exactly one alembic head, no duplicate revision ids",
            BLOCK,
            detail + f" The database is stamped {rev!r}, which no migration file defines.",
            ["The stamp does not exist in this tree — you are pointing at a database "
             "migrated by a different branch. Do not migrate it from here."],
            {"heads": heads, "current_revision": rev},
        )
    return (
        "Exactly one alembic head, no duplicate revision ids",
        PASS,
        detail,
        [],
        {"heads": heads},
    )


async def check_ambiguous_revision(conn, rev: str | None):
    """A DB stamped 0019 might have been migrated by one of the OTHER 0019s.

    THREE different files in this repository's history declared ``revision = "0019"``
    revising 0018. Enumerated from git, not memory — every blob under
    ``alembic/versions/`` in ``git rev-list --all`` was parsed for its declared id:

    * ``0019_agent_message_content.py`` (a7659b4) — the one this chain expects. Adds
      ``agent_messages.content`` and six other columns.
    * ``0019_add_cohorts.py`` (b00b0e6, branch cohort-agent-isolation) — creates
      ``cohorts``/``cohort_memberships``. Verified on a fixture in that exact state:
      ``alembic upgrade head`` runs 0020 and 0021 happily (0021's index only touches
      columns that exist at 0018) and then dies at 0022 with ``relation "cohorts"
      already exists`` — having never applied 0019's content columns, which the app at
      HEAD requires.
    * ``0019_add_hidden_to_proposals.py`` (4037b79, branch coPI-podcast) — adds
      ``hidden`` to ``thread_decisions`` and ``matchmaker_proposals``. Not an ancestor
      of main or of this branch, so it is the least likely, but it is on origin and
      therefore deployable.

    Naming the wrong culprit sends the operator to the wrong remediation, so probe for
    each signature separately rather than assuming the alternative is the cohort one.
    """
    title = "The 0019 stamp is the content 0019, not one of the other 0019s"
    if rev != "0019":
        return (title, PASS, f"not applicable (stamped {rev!r}).", [], {})
    has_content = await column_exists(conn, "agent_messages", "content")
    has_cohorts = await table_exists(conn, "cohorts")
    has_hidden = await column_exists(conn, "thread_decisions", "hidden")
    data = {
        "agent_messages.content": has_content,
        "cohorts": has_cohorts,
        "thread_decisions.hidden": has_hidden,
    }
    if has_content:
        return (
            title,
            PASS,
            "agent_messages.content is present, so 0019_agent_message_content was the "
            "0019 that ran.",
            [],
            data,
        )

    # Which one actually ran? Say so, and give the matching remediation.
    if has_cohorts:
        culprit = "0019_add_cohorts (the duplicate id from branch cohort-agent-isolation)"
        drops = ["  DROP TABLE IF EXISTS cohort_memberships, cohorts CASCADE;"]
        extra = [
            "Do not run `alembic upgrade head` as-is: it will apply 0020 and 0021, then "
            "abort at 0022 on the already-existing cohorts tables, and the content "
            "columns will still be missing.",
        ]
    elif has_hidden:
        culprit = "0019_add_hidden_to_proposals (the duplicate id from branch coPI-podcast)"
        drops = [
            "  -- Only if you are sure nothing reads them; leaving them is harmless:",
            "  ALTER TABLE thread_decisions DROP COLUMN IF EXISTS hidden;",
            "  ALTER TABLE matchmaker_proposals DROP COLUMN IF EXISTS hidden;",
        ]
        extra = [
            "Those two `hidden` columns are additive and orphaned — nothing in this "
            "branch references them. The chain will migrate correctly with them left in "
            "place, so prefer leaving them alone over dropping data.",
        ]
    else:
        culprit = "an unrecognised 0019"
        drops = ["  -- nothing known to drop; investigate before proceeding"]
        extra = [
            "Neither the cohorts tables nor thread_decisions.hidden is present, so this "
            "matches none of the three 0019s in this repository's history.",
            "STOP and inspect the schema by hand. A 0019 stamp with none of the known "
            "signatures means this database's history is not one this tooling has seen, "
            "and no remediation below is known to be correct for it.",
        ]

    return (
        title,
        BLOCK,
        "stamped 0019 but agent_messages.content does NOT exist: this database was "
        f"migrated by {culprit}, so 0019's content columns were never applied.",
        [
            *extra,
            "Re-stamp to 0018, undo what that other 0019 created, then migrate the "
            "whole chain:",
            "  UPDATE alembic_version SET version_num = '0018';",
            *drops,
            "  -- then: alembic upgrade 0023",
            "Take the backup FIRST if you run any of those DROPs; they are destructive.",
        ],
        data,
    )


async def check_duplicate_run_ts(conn, rev: str | None, max_groups: int):
    """THE hard blocker. 0019 adds ``uq_agent_messages_run_ts``."""
    title = "No duplicate (simulation_run_id, message_ts) in agent_messages"
    if not await table_exists(conn, "agent_messages"):
        return (title, WARN, "agent_messages does not exist; nothing to check.", [], {})
    already = await fetch_one_value(
        conn,
        "SELECT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='uq_agent_messages_run_ts' "
        "AND conrelid='agent_messages'::regclass)",
    )
    groups = await fetch_all(conn, DUPLICATE_GROUPS_SQL)
    n_rows_at_risk = sum(int(g["n"]) - 1 for g in groups)
    data = {
        "constraint_already_present": bool(already),
        "duplicate_group_count": len(groups),
        "rows_over_and_above_one_per_group": n_rows_at_risk,
        "groups": [
            {"run_id": g["run_id"], "message_ts": g["message_ts"], "n": int(g["n"]), "ids": g["ids"]}
            for g in groups[:max_groups]
        ],
        "groups_truncated": max(0, len(groups) - max_groups),
    }
    if already:
        return (
            title,
            PASS,
            "uq_agent_messages_run_ts already exists, so the database has been enforcing "
            "this since 0019 and no duplicate can be present "
            f"(scan confirms {len(groups)} groups).",
            [],
            data,
        )
    if not groups:
        return (
            title,
            PASS,
            "0 duplicate groups. NULL message_ts rows are excluded on purpose: Postgres "
            "UNIQUE treats NULLs as distinct, so they cannot violate the new constraint "
            "(verified — three NULL-ts rows in one run coexist with the constraint).",
            [],
            data,
        )
    listed = min(len(groups), max_groups)
    lines = [
        f"{len(groups)} duplicate group(s), {n_rows_at_risk} row(s) over the one row per "
        "group the constraint allows. Postgres names only ONE key per failed index build, "
        "so without this list the migration must be run once per group. "
        + (
            "All groups:"
            if listed == len(groups)
            else f"First {listed} of {len(groups)} (raise --max-duplicate-groups for the rest):"
        ),
    ]
    for g in groups[:max_groups]:
        lines.append(
            f"  run {g['run_id']} ts {g['message_ts']} x{int(g['n'])}: {', '.join(g['ids'])}"
        )
    if len(groups) > max_groups:
        lines.append(f"  ... and {len(groups) - max_groups} more (raise --max-duplicate-groups)")
    return (
        title,
        BLOCK,
        "\n".join(lines),
        [
            "Inspect before you change anything:",
            DUPLICATE_GROUPS_SQL.strip(),
            DEDUPE_DELETE_SQL,
            DEDUPE_NULL_SQL,
            "Then re-run this preflight; it must report 0 groups.",
        ],
        data,
    )


async def check_name_collisions(conn, rev: str | None, target: str):
    """Objects the pending revisions CREATE must not already exist.

    None of these creations is guarded. Verified failures on real fixtures:
    a hand-made ``ix_agent_messages_run_posted`` gives
    ``DuplicateTableError: relation ... already exists``, and an orphaned
    ``pi_dm_direction_enum`` type with no pi_dm_messages table gives
    ``DuplicateObjectError: type ... already exists`` — 0020 creates the type inline in
    ``create_table`` with no ``checkfirst``.
    """
    title = "Objects the pending revisions create do not already exist"
    planned = planned_objects_between(rev or "0018", target)
    if not planned:
        return (title, PASS, f"nothing to create for {rev} -> {target}.", [], {})
    existing = await existing_object_names(conn)
    collisions: list[PlannedObject] = []
    for obj in planned:
        if obj.kind == "column":
            if obj.table in existing["table"] and await column_exists(conn, obj.table, obj.name):
                collisions.append(obj)
        elif obj.name in existing.get(obj.kind, set()):
            collisions.append(obj)
    data = {
        "planned": len(planned),
        "collisions": [
            {"revision": o.revision, "kind": o.kind, "name": o.name, "table": o.table}
            for o in collisions
        ],
    }
    if not collisions:
        return (
            title,
            PASS,
            f"{len(planned)} object(s) will be created by revisions after {rev}; none exists yet.",
            [],
            data,
        )
    lines = [f"{len(collisions)} name collision(s) — each aborts the chain at its revision:"]
    rem = ["Drop the pre-existing objects (they were not created by alembic), or stamp "
           "past the revision that creates them if they are genuinely equivalent:"]
    for o in collisions:
        lines.append(f"  {o.revision} would create {o.kind} {o.name}"
                     + (f" on {o.table}" if o.table else "") + " — already present")
        if o.kind == "index":
            rem.append(f"  DROP INDEX IF EXISTS {o.name};")
        elif o.kind == "table":
            rem.append(f"  DROP TABLE IF EXISTS {o.name} CASCADE;  -- destructive, check first")
        elif o.kind == "constraint":
            rem.append(f"  ALTER TABLE {o.table} DROP CONSTRAINT IF EXISTS {o.name};")
        elif o.kind == "type":
            rem.append(f"  DROP TYPE IF EXISTS {o.name};")
        elif o.kind == "column":
            rem.append(f"  -- {o.table}.{o.name} already exists; verify its type matches "
                       "the migration before stamping past it")
    return (title, BLOCK, "\n".join(lines), rem, data)


async def check_downgrade_blockers(conn, rev: str | None):
    """``agent_messages.agent_id IS NULL`` rows: WARN, and rollback becomes impossible.

    0019's downgrade does ``ALTER COLUMN agent_id SET NOT NULL``. Any PI/human row
    (agent_id NULL by design from 0019 on) makes that statement fail, so once such a row
    exists a downgrade past 0019 cannot run at all. At 0018 the column is still NOT NULL,
    so the count is necessarily 0 and this check is informational.
    """
    title = "Rows that would block a downgrade past 0019 (agent_messages.agent_id IS NULL)"
    if not await table_exists(conn, "agent_messages"):
        return (title, PASS, "agent_messages does not exist.", [], {})
    nullable = await fetch_one_value(
        conn,
        "SELECT NOT attnotnull FROM pg_attribute WHERE attrelid='agent_messages'::regclass "
        "AND attname='agent_id'",
    )
    if not nullable:
        return (
            title,
            PASS,
            "agent_id is still NOT NULL at this revision, so no such row can exist. "
            "Note that once 0019 has run, every PI/human message will have agent_id NULL "
            "and this becomes a one-way door.",
            [],
            {"agent_id_nullable": False, "null_agent_id_rows": 0},
        )
    n = int(await fetch_one_value(conn, "SELECT count(*) FROM agent_messages WHERE agent_id IS NULL"))
    data = {"agent_id_nullable": True, "null_agent_id_rows": n}
    if n == 0:
        return (title, PASS, "0 rows with agent_id IS NULL.", [], data)
    return (
        title,
        WARN,
        f"{n:,} row(s) have agent_id IS NULL (PI/human messages). 0019's downgrade runs "
        "ALTER COLUMN agent_id SET NOT NULL, which these rows make fail: ROLLBACK PAST "
        "0019 IS IMPOSSIBLE while they exist. This is a WARN, not a BLOCK — it does not "
        "affect the upgrade.",
        [
            "Nothing to fix before the upgrade. Know that your only rollback is a restore "
            "from the backup, not `alembic downgrade`.",
            "To see them:",
            "  SELECT id, simulation_run_id, sender_name, channel_name, message_ts\n"
            "    FROM agent_messages WHERE agent_id IS NULL ORDER BY created_at;",
        ],
        data,
    )


async def check_blocking_sessions(conn, max_xact_age_s: float = DEFAULT_MAX_TOLERABLE_XACT_AGE_S):
    """Report every session that could hold a conflicting lock."""
    title = "No sessions that would block (or be blocked by) the ACCESS EXCLUSIVE lock"
    sessions = await fetch_all(conn, BLOCKING_SESSIONS_SQL, app_name=APPLICATION_NAME)
    status, detail = blocking_sessions_status(sessions, max_xact_age_s)
    lines = [detail]
    for s in sessions:
        lines.append(
            f"  pid {s['pid']} state={s['state']} app={s['application_name']!r} "
            f"xact_age={s['xact_age_s']:.1f}s query_age={s['query_age_s']:.1f}s "
            f"holds_lock_on_agent_messages={s['holds_agent_messages_lock']}"
        )
        lines.append(f"      query: {str(s['query'])[:200]}")
    rem: list[str] = []
    if status != PASS:
        rem = [
            "Stop the writers first — the agent simulation is the main one, and it must be "
            "stopped GRACEFULLY or the in-flight turn's messages are lost:",
            # Stop order: the supervisor first (/workspace/simulation Stop drains and flushes in-process), then the agent service with the 420 s grace period docs/operations/host-and-simulation.md sizes. An emergency CLI run's container is blackbird-agent-run, never the unprefixed agent-run, which is org1's.
            "Stop the run from /workspace/simulation (Stop drains and flushes in-process), then:",
            "  docker compose -f docker-compose.prod.yml --profile agent stop -t 420 agent",
            "  docker stop -t 420 blackbird-agent-run   # ONLY if an emergency CLI run is live",
            "  docker compose -f docker-compose.prod.yml stop blackbird-app worker",
            "Then re-check, and only terminate what is left if you know what it is:",
            "  SELECT pid, state, now()-xact_start AS age, query FROM pg_stat_activity\n"
            "   WHERE datname = current_database() AND xact_start IS NOT NULL;",
            "  SELECT pg_terminate_backend(<pid>);",
        ]
    return (
        title,
        status,
        "\n".join(lines),
        rem,
        {"sessions": sessions, "session_count": len(sessions)},
    )


def read_env_py() -> str | None:
    p = REPO_ROOT / "alembic" / "env.py"
    try:
        return p.read_text()
    except OSError:
        return None


def check_migration_harness():
    """Does ``alembic upgrade`` actually commit what it applies?

    See ``harness_findings``. This is the only check here that can fail while every row
    of data is perfect, and it is the most dangerous failure of the lot because the
    symptom is a *successful-looking* migration.
    """
    title = "Migration harness commits what it applies (alembic/env.py)"
    src = read_env_py()
    if src is None:
        return (
            title,
            WARN,
            "could not read alembic/env.py, so the harness could not be checked.",
            ["Run preflight from a checkout of the tree you are migrating with."],
            {},
        )
    findings = harness_findings(src)
    lock_ms, lock_src = resolve_lock_timeout_ms(dict(os.environ), src)
    data = {"findings": findings, "lock_timeout_ms": lock_ms, "lock_timeout_source": lock_src}
    if not findings:
        return (
            title,
            PASS,
            f"do_run_migrations issues no SQL before context.begin_transaction(). "
            f"Effective lock_timeout: {lock_ms} ms ({lock_src}).",
            [],
            data,
        )
    return (
        title,
        BLOCK,
        "\n".join(
            [
                "`alembic upgrade` on this tree will log a full successful chain, exit 0, "
                "and COMMIT NOTHING:",
                *(f"  {f}" for f in findings),
                "Mechanism: the early statement autobegins a transaction; "
                "MigrationContext.__init__ then sets _in_external_transaction=True, "
                "begin_transaction() degrades to nullcontext(), alembic leaves the commit "
                "to the caller, and run_async_migrations()'s connect() block rolls back on "
                "exit.",
                f"Effective lock_timeout: {lock_ms} ms ({lock_src}).",
            ]
        ),
        [
            "Set the timeout on the ENGINE instead of on the connection, so no statement "
            "runs before alembic demarcates its transaction — e.g. pass it in the DSN or "
            "via connect_args, or issue it inside do_run_migrations AFTER "
            "context.begin_transaction() has been entered.",
            "Verify the fix the only way that counts — on a throwaway database, confirm "
            "the version actually moved:",
            "  DATABASE_URL=<throwaway> python -m alembic upgrade head",
            "  psql -c 'SELECT version_num FROM alembic_version'",
            "Until it is fixed you can neutralise it with ALEMBIC_LOCK_TIMEOUT_MS=0, which "
            "skips the offending statement (but then the migration waits for locks forever "
            "— see check on blocking sessions).",
            "Run postflight after every migration regardless: it is what catches this.",
        ],
        data,
    )


async def check_sizing(conn, rev: str | None, target: str):
    """agent_messages lock-window estimate plus the size of every other altered table.

    The agent_messages estimate and its status are ``_check_agent_messages_sizing``'s,
    unchanged. On top, every existing table a pending revision alters
    (``tables_sized_between``: SC-17) is reported with its row count and heap/total
    relation bytes, in the detail text and under ``data["sized_tables"]``, so the
    operator sees what ``jobs``, ``users`` or ``publications`` cost before a migration
    locks them. The status is not affected by those tables.
    """
    title, status, detail, rem, data = await _check_agent_messages_sizing(conn, rev, target)
    sized: dict[str, dict[str, int]] = {}
    for table in tables_sized_between(rev, target):
        if not await table_exists(conn, table):
            continue
        sized[table] = {
            "rows": int(await fetch_one_value(conn, f"SELECT count(*) FROM {table}")),
            "heap_bytes": int(await fetch_one_value(conn, f"SELECT pg_relation_size('{table}')")),
            "total_bytes": int(
                await fetch_one_value(conn, f"SELECT pg_total_relation_size('{table}')")
            ),
        }
    if sized:
        lines = [
            f"  {t}: {v['rows']:,} rows, heap {v['heap_bytes'] / 1e6:.1f} MB, "
            f"total relation {v['total_bytes'] / 1e6:.1f} MB"
            for t, v in sized.items()
        ]
        detail += f"\nOther tables {rev}..{target} alters:\n" + "\n".join(lines)
    return (title, status, detail, rem, {**data, "sized_tables": sized})


async def _check_agent_messages_sizing(conn, rev: str | None, target: str):
    """agent_messages row count, size, and the estimated lock window.

    The estimate scales with agent_messages only while a pending revision locks that
    table (``agent_messages_ddl_pending``: through a 0020 start, since 0021 still builds
    an agent_messages index). From any later start that cost is already paid and nothing
    the remaining chain does scales with agent_messages — quoting the row-scaled number
    there would tell an operator to book an outage they do not need.
    """
    title = "Sizing and expected lock window"
    if not await table_exists(conn, "agent_messages"):
        return (title, WARN, "agent_messages does not exist.", [], {"agent_messages_rows": 0})
    rows = int(await fetch_one_value(conn, "SELECT count(*) FROM agent_messages"))
    if not agent_messages_ddl_pending(rev, target):
        heap = int(await fetch_one_value(conn, "SELECT pg_relation_size('agent_messages')"))
        return (
            title,
            PASS,
            f"agent_messages: {rows:,} rows, heap {heap / 1e6:.1f} MB — but no revision in "
            f"{rev}..{target} creates a column, index or constraint on agent_messages (derived "
            "from PLANNED_OBJECTS), so the lock window does not scale with its row count.",
            [],
            {
                "agent_messages_rows": rows,
                "agent_messages_heap_bytes": heap,
                "agent_messages_ddl_pending": False,
            },
        )
    heap = int(await fetch_one_value(conn, "SELECT pg_relation_size('agent_messages')"))
    total = int(await fetch_one_value(conn, "SELECT pg_total_relation_size('agent_messages')"))
    dbsize = int(await fetch_one_value(conn, "SELECT pg_database_size(current_database())"))
    lo, hi = estimate_lock_window_ms(rows)
    status, note = sizing_status(rows, hi)
    data = {
        "agent_messages_rows": rows,
        "agent_messages_heap_bytes": heap,
        "agent_messages_total_relation_bytes": total,
        "database_bytes": dbsize,
        "estimated_lock_window_ms_low": lo,
        "estimated_lock_window_ms_high": hi,
        "agent_messages_ddl_pending": True,
    }
    detail = (
        f"agent_messages: {rows:,} rows, heap {heap / 1e6:.1f} MB, total relation "
        f"{total / 1e6:.1f} MB; database {dbsize / 1e6:.1f} MB.\n"
        f"Estimated ACCESS EXCLUSIVE window {lo / 1000:.1f}s (idle server, warm cache) to "
        f"{hi / 1000:.1f}s (busy server). {note}\n"
        f"The whole {rev}..{target} chain runs in ONE transaction, so the lock is held for "
        f"the entire chain, not just the index build. Estimate calibrated on the 0019+0021 "
        f"block, an upper bound when only 0021 is pending: 10k/100k/1M rows took "
        f"112 ms / 747 ms / 7,902 ms."
    )
    rem = []
    if status != PASS:
        rem = [
            "Announce the window and stop the writers for its duration:",
            # Stop order: the supervisor first (/workspace/simulation Stop drains and flushes in-process), then the agent service with the 420 s grace period docs/operations/host-and-simulation.md sizes. An emergency CLI run's container is blackbird-agent-run, never the unprefixed agent-run, which is org1's.
            "Stop the run from /workspace/simulation (Stop drains and flushes in-process), then:",
            "  docker compose -f docker-compose.prod.yml --profile agent stop -t 420 agent",
            "  docker stop -t 420 blackbird-agent-run   # ONLY if an emergency CLI run is live",
            "  docker compose -f docker-compose.prod.yml stop blackbird-app worker",
            "There is no CONCURRENTLY option available here: alembic runs the whole chain "
            "in one transaction and CREATE INDEX CONCURRENTLY cannot run inside one.",
        ]
    return (title, status, detail, rem, data)


async def check_index_growth(conn, rev: str | None, target: str):
    """The four new indexes cost about +80% of the current relation size."""
    title = "Disk headroom for the indexes 0019/0021 add"
    planned = planned_objects_between(rev or "0018", target)
    new_idx = [o for o in planned if o.kind == "index" and o.table == "agent_messages"]
    if not new_idx or not await table_exists(conn, "agent_messages"):
        return (title, PASS, "no new agent_messages indexes for this transition.", [], {})
    total = int(await fetch_one_value(conn, "SELECT pg_total_relation_size('agent_messages')"))
    need = int(total * INDEX_GROWTH_FRACTION)
    data = {
        "new_indexes": [o.name for o in new_idx],
        "current_total_relation_bytes": total,
        "estimated_additional_bytes": need,
    }
    detail = (
        f"{len(new_idx)} new index(es) on agent_messages: {', '.join(o.name for o in new_idx)}. "
        f"Measured growth at three scales was +79%, +79%, +80% of the pre-migration total "
        f"relation size, so budget about {need / 1e6:.0f} MB of new index data plus sort "
        f"space for the build."
    )
    if need > INDEX_GROWTH_WARN_BYTES:
        return (
            title,
            WARN,
            detail + " That is over 1 GiB; preflight cannot see the filesystem from inside "
            "Postgres, so confirm free space by hand.",
            ["  docker compose -f docker-compose.prod.yml exec postgres df -h /var/lib/postgresql/data"],
            data,
        )
    return (title, PASS, detail, [], data)


async def check_legacy_inventory(conn, rev: str | None):
    """Rows that end up with ``content = ''``, split by whether Slack still has them."""
    title = "Legacy-row inventory (rows that will have content = '')"
    if not await table_exists(conn, "agent_messages"):
        return (title, PASS, "agent_messages does not exist.", [], {})
    has_content = await column_exists(conn, "agent_messages", "content")
    if has_content:
        where = "content = ''"
    else:
        # Pre-0019: the column does not exist yet, so EVERY row gets the server_default ''.
        where = "TRUE"
    recoverable = int(
        await fetch_one_value(
            conn,
            f"SELECT count(*) FROM agent_messages WHERE {where} AND channel_id NOT LIKE 'local:%'",
        )
    )
    unrecoverable = int(
        await fetch_one_value(
            conn,
            f"SELECT count(*) FROM agent_messages WHERE {where} AND channel_id LIKE 'local:%'",
        )
    )
    status, note = legacy_inventory_status(recoverable, unrecoverable)
    data = {
        "content_column_present": bool(has_content),
        "empty_content_slack_recoverable": recoverable,
        "empty_content_unrecoverable": unrecoverable,
    }
    detail = note + (
        ""
        if has_content
        else " (agent_messages.content does not exist yet, so every existing row will take "
        "the server_default '' — the message bodies were never in this database.)"
    )
    rem: list[str] = []
    if recoverable:
        rem.append(
            "These rows were mirrored to Slack, so their bodies may still exist there, "
            "but no shipped script restores them any more: the Slack-history backfill "
            "was retired with the engine's Slack reconcile (audit remediation P0-02). "
            "Recover them by hand from the Slack export only if an operator needs them."
        )
    if unrecoverable:
        rem.append(
            f"The {unrecoverable:,} 'local:' rows were never mirrored anywhere. Their bodies "
            "do not exist; they will read as empty messages forever. Do not let anyone "
            "'fix' this by inventing content."
        )
    return (title, status, detail, rem, data)


async def check_agent_roles(conn):
    """Phase 2 (spec §8.5, §12): every agent's ``role`` (the ``AgentRegistry``
    model, table ``agents``) must have a ``ROLE_CAPABILITIES`` entry and pass
    ``src.agent.roles.role_problem`` (its manifest validates strictly and agrees
    with the entry). Before Phase 2 an unknown role ran as pi_lab; from Phase 2
    the engine skips its agents, so this surfaces them first."""
    title = "Every agent role has a ROLE_CAPABILITIES entry and a valid manifest"
    if not await table_exists(conn, "agents"):
        return (title, WARN, "the agents table does not exist; nothing to check.", [], {})
    from src.agent.role_capabilities import ROLE_CAPABILITIES  # dependency-free module
    from src.agent.roles import role_problem

    roles = [r["role"] for r in await fetch_all(
        conn, "SELECT DISTINCT role FROM agents ORDER BY role"
    )]
    unknown = [r for r in roles if r not in ROLE_CAPABILITIES]
    problems = {
        r: problem for r in roles if r not in unknown
        for problem in [role_problem(r)] if problem is not None
    }
    data = {"roles": roles, "unknown": unknown, "problems": problems}
    if unknown:
        return (
            title, BLOCK,
            f"agents holds role(s) with no capability entry: {unknown}. "
            "From Phase 2 the engine skips these agents instead of running them as pi_lab.",
            [
                "SELECT agent_id, role, status FROM agents WHERE role NOT IN "
                f"({', '.join(repr(r) for r in sorted(ROLE_CAPABILITIES))});",
                "Fix each role on the admin agent page, then re-run this preflight.",
            ],
            data,
        )
    if problems:
        return (
            title, BLOCK,
            "agents holds role(s) the engine would skip: "
            + "; ".join(f"{r}: {problem}" for r, problem in problems.items()),
            [
                "Fix prompts/roles/<role>/role.toml (or the ROLE_CAPABILITIES entry) "
                "in the image being deployed, then re-run this preflight.",
            ],
            data,
        )
    return (title, PASS, f"roles present: {roles}", [], data)


def check_backup(args, live_rows: int):
    """A recent, data-bearing dump must exist: rollback past 0019 is destructive."""
    title = "Recent, non-trivial backup exists"
    path = find_backup(args.backup_path)
    facts = inspect_backup(path, live_rows, args.backup_verified_elsewhere)
    status, notes = evaluate_backup(facts, args.backup_max_age_hours, args.backup_min_bytes)
    detail = notes[0] if notes else ""
    rem = list(notes[1:])
    return (
        title,
        status,
        detail,
        rem,
        {
            "path": facts.path,
            "exists": facts.exists,
            "size_bytes": facts.size_bytes,
            "age_hours": facts.age_hours,
            "format": facts.fmt,
            "has_agent_messages_data": facts.has_agent_messages_data,
            "override_reason": facts.override_reason,
        },
    )


def write_snapshot(args, report: Report, counts: dict[str, int], rev: str | None):
    """Hand off to postflight. The snapshot is the only thing postflight cannot re-derive.

    ``database_identity`` and ``target`` let postflight refuse a snapshot taken against a
    different database (a rehearsal on a scratch DSN, say) or for a different upgrade.
    """
    database_url = report.extra.get("database_url", "")
    payload = {
        "kind": "preflight-snapshot",
        "generated_at": time.time(),
        "database_url": redact_url(database_url),
        "database_identity": database_identity(database_url),
        "current_revision": rev,
        "target": args.target,
        "row_counts": counts,
    }
    detail = (
        f"{len(counts)} tables, {sum(counts.values()):,} rows total (exact counts, not "
        "reltuples)."
    )
    if not args.snapshot:
        return (
            WARN,
            detail + " No --snapshot path given, so postflight cannot compare row counts.",
            [
                "Re-run with --snapshot to enable the postflight row-count comparison:",
                "  python scripts/migrate/preflight.py --snapshot "
                "/app/backups/preflight_snapshot.json",
                "(the counts are also in the --json output under row_counts)",
            ],
        )
    try:
        p = Path(args.snapshot)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(payload, indent=2, sort_keys=True))
    except OSError as exc:
        return (BLOCK, f"could not write snapshot to {args.snapshot}: {exc}", [
            "postflight cannot verify row counts without it; pick a writable path."
        ])
    return (PASS, detail + f" Written to {args.snapshot}.", [])


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def add_common_arguments(ap: argparse.ArgumentParser) -> None:
    ap.add_argument(
        "--database-url",
        default=None,
        help="Target database. Default: $DATABASE_URL, else the app's configured URL.",
    )
    ap.add_argument("--target", default=DEFAULT_TARGET, help=f"Target revision (default {DEFAULT_TARGET})")
    ap.add_argument("--json", action="store_true", help="Also print a machine-readable JSON report")
    ap.add_argument(
        "--json-out", default=None, help="Write the JSON report to this path as well as stdout"
    )
    ap.add_argument(
        "--statement-timeout-ms",
        type=int,
        default=60_000,
        help="Bound on each of this script's own queries (default 60000)",
    )


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="preflight",
        description="Pre-migration safety gate. Exit 0 = safe, 1 = BLOCKED, 2 = warnings only.",
    )
    add_common_arguments(ap)
    ap.add_argument("--snapshot", default=None, help="Write the row-count snapshot postflight reads")
    ap.add_argument(
        "--print-default-target",
        action="store_true",
        help="Print DEFAULT_TARGET and exit 0, without connecting to a database",
    )
    ap.add_argument(
        "--backup-path",
        default=None,
        help="Backup file, or a directory to take the newest dump from. "
        f"Default: newest match under {', '.join(DEFAULT_BACKUP_DIRS)}",
    )
    ap.add_argument(
        "--backup-max-age-hours",
        type=float,
        default=DEFAULT_BACKUP_MAX_AGE_HOURS,
        help=f"Reject a backup older than this (default {DEFAULT_BACKUP_MAX_AGE_HOURS:.0f})",
    )
    ap.add_argument(
        "--backup-min-bytes",
        type=int,
        default=DEFAULT_BACKUP_MIN_BYTES,
        help=f"Reject a backup smaller than this (default {DEFAULT_BACKUP_MIN_BYTES})",
    )
    ap.add_argument(
        "--backup-verified-elsewhere",
        default=None,
        metavar="REASON",
        help="Downgrade the backup check to WARN, recording REASON in the report. "
        "For managed snapshots preflight cannot see. Not a way to skip having a backup.",
    )
    ap.add_argument(
        "--max-duplicate-groups",
        type=int,
        default=200,
        help="Cap on duplicate groups listed individually (default 200)",
    )
    ap.add_argument(
        "--max-xact-age-s",
        type=float,
        default=DEFAULT_MAX_TOLERABLE_XACT_AGE_S,
        help="An `active` session with a transaction older than this BLOCKs "
        f"(default {DEFAULT_MAX_TOLERABLE_XACT_AGE_S:.0f}). Idle-in-transaction always BLOCKs.",
    )
    return ap


def emit(report: Report, args) -> int:
    print(f"=== {report.kind}: {report.extra.get('database_url')} "
          f"(target {report.extra.get('target')}) ===")
    print(report.render_text())
    payload = report.to_dict()
    if args.json:
        print("--- JSON ---")
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    if args.json_out:
        Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json_out).write_text(json.dumps(payload, indent=2, sort_keys=True, default=str))
    return report.exit_code()


def main(argv: list[str] | None = None) -> int:
    import asyncio

    args = build_parser().parse_args(argv)
    if args.print_default_target:
        # Before asyncio.run: run_migration.sh reads the image's target this way, and
        # there is no database to reach at that point.
        print(DEFAULT_TARGET)
        return EXIT_OK
    report = asyncio.run(run_preflight(args))
    return emit(report, args)


if __name__ == "__main__":
    raise SystemExit(main())
