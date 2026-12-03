# Blind batches and the expert sample with S9 off: implementation plan

> **For agentic workers:** executed with `/lathe:plan-execution` (the owner's policy replaces
> subagent-driven-development and executing-plans): the six tasks below are disjoint-file
> packages implemented in parallel, with no build or test until all are merged; then one
> integrated test pass and an adversarial audit. Steps use checkbox (`- [ ]`) syntax.

**Goal:** with `LANDSCAPE_FINAL_ENABLED=false`, every fourth weekly batch is blind again and the
quarterly expert sample draws and is compared with S6, as designed in §10.6 for S9.

**Architecture:** an S9-off branch beside each S9 dependency (blind due, probe readiness,
expert pool, stored comparison target, report, regression check, probe member epoch); S9-on
paths unchanged. One additive column (`landscape_expert_judgments.landscape_deep_id`, migration
0079).

**Tech Stack:** Python 3.12, SQLAlchemy 2 async, Alembic, FastAPI/Jinja, pytest
(integration tests on testcontainers Postgres).

**Spec:** `docs/specs/2026-12-03-landscape-blind-and-expert-without-s9-design.md` (decisions
O1-O4, C1-C7). Parent: `docs/specs/2026-10-30-blackbird-landscaping-design.md` §10.6.

## Global Constraints

- S9 on (`final_enabled()` True): behaviour identical to `ccb73a76`; every change is an
  `if not final_enabled():` branch or a new key/kind that S9-on data never produces.
- "Passed S6" = status `done` or `rescued` (`opportunities._PASSED`); "at the current version"
  = `LandscapeDeep.idea_version == LandscapeIdea.version_hash`. The S6 record used everywhere is
  the one `opportunities._passed_deep(db, epoch_id, {idea_id: version_hash})` returns, and it
  counts only when its `idea_version` equals the idea's current `version_hash` (so it is the
  record the page shows, `landscape_view.member_deep`).
- Single-idea card = the opportunity's version has `len(member_idea_keys) == 1` (O1).
- Expert comparison with S6 (C1): gates on the keys both name, all equal; scores: every
  dimension both name within ±1 (`abs(a - b) <= 1`); deal-breakers: every key both name has the
  same status, the expert's `confirmed|cleared` against S6 `flags_reviewed[key]["status"]`.
- Recommendation (O2): counts per value, split `in_cut` / `probe`; probe = the judged
  opportunity's version current at submission has `is_probe` True.
- Card changed (C6): an S6-based judgment counts only when the opportunity version current at
  submission (newest `LandscapeOpportunityVersion` of that opportunity with
  `created_at <= submitted_at`) has `member_idea_keys == [idea_key of the compared record's
  idea]`.
- Migration `0079`, `down_revision = "0078"`; constraint name
  `fk_landscape_expert_judgments_landscape_deep_id`, index
  `ix_landscape_expert_judgments_landscape_deep_id`.
- Words: plain English, no internal jargon in help text; spec decisions as new D-rows after D97.
- Do not touch: `docker-compose.prod.yml`, prompts, the criteria file, S9 code, the worker loop.

## Review Focus

1. A blind batch while an activation lands: a probe card must show the active epoch's S6 like
   its in-cut neighbours (C5) — Task 5 test `test_s9_off_probe_members_resolve_in_active_epoch`.
2. An idea whose current version has no passed S6 but an older version does: it is neither a
   ready probe nor in the expert pool (the page would show an out-of-date record) — Task 2
   tests `test_s9_off_probe_not_ready_with_only_an_older_s6` and
   `test_s9_off_pool_skips_idea_with_only_an_older_s6`.
3. A drawn card that gains a second idea before the expert submits: left out, counted as
   `card_changed` (C6) — Task 3 test `test_expert_s6_card_changed_is_left_out`.
4. An expert who fills only some fields (blank gates, no recommendation): comparisons use the
   keys both name, nothing crashes, an item with no shared gate does not count as agreeing —
   Task 3 test `test_expert_s6_partial_judgment`.
5. A probe never issued must not enter the expert pool; an issued probe must — Task 2 test
   `test_s9_off_pool_takes_issued_probes_only`.

---

### Task 1: Migration 0079 and the model column

**Files:**
- Create: `alembic/versions/0079_landscape_expert_deep.py`
- Modify: `src/models/landscape.py` (`LandscapeExpertJudgment`)
- Modify: `scripts/migrate/preflight.py` (`DEFAULT_TARGET`, `SUPPORTED_START_REVISIONS`,
  `REVISION_ORDER`, `PLANNED_OBJECTS`, docstrings naming the covered revisions)
- Modify: `scripts/migrate/postflight.py` (`VERIFIED_REVISIONS`, `EXPECTED_COLUMNS`,
  `EXPECTED_INDEXES`, `EXPECTED_CONSTRAINTS`, the module docstring's revision list)
- Test: `tests/unit/test_migration_checks.py`

**Interfaces:**
- Produces: `LandscapeExpertJudgment.landscape_deep_id: Mapped[uuid.UUID | None]`
  (`ForeignKey("landscape_deep.id", ondelete="SET NULL", name=<constraint name>)`, nullable),
  plus `Index(<index name>, "landscape_deep_id")` in `__table_args__`; comment "The S6 record
  an S9-off judgment is compared with (design 2026-12-03 C2)".

- [ ] **Step 1: Tests.** In `test_migration_checks.py`: `test_supported_start_revisions_are_exactly_the_documented_set`
  gains `"0078"` and asserts `pf.DEFAULT_TARGET == "0079"`; new
  `test_0079_adds_one_column_and_sizes_expert_judgments`: `planned_objects_between("0078","0079")`
  is exactly the column, the FK constraint and the index on `landscape_expert_judgments`;
  `tables_sized_between("0078","0079") == ["landscape_expert_judgments"]`;
  `tables_created_between("0078","0079") == frozenset()`. New
  `test_postflight_pins_the_0079_objects`: `"0079" in po.VERIFIED_REVISIONS`;
  `("landscape_expert_judgments","landscape_deep_id","uuid",True,"") in po.EXPECTED_COLUMNS`;
  `po.EXPECTED_INDEXES[<index>] == "USING btree (landscape_deep_id)"`;
  `po.EXPECTED_CONSTRAINTS[<fk>] == ("landscape_expert_judgments", "FOREIGN KEY (landscape_deep_id) REFERENCES landscape_deep(id) ON DELETE SET NULL")`.
- [ ] **Step 2: Migration.** `upgrade()`: `op.add_column` (UUID, nullable), `op.create_foreign_key`
  (named, `ondelete="SET NULL"`), `op.create_index`. `downgrade()`: drop index, FK, column.
  Docstring in the 0078 style: what it adds; OLD CODE ON THE NEW SCHEMA is safe (never reads
  it); NEW CODE ON THE OLD SCHEMA fails (every Landscape page loads the expert table) — migrate
  first; lock note (brief ACCESS EXCLUSIVE on `landscape_expert_judgments`, FK takes a lock on
  `landscape_deep`, written only by the landscaping worker).
- [ ] **Step 3: Model column and index** as in Interfaces.
- [ ] **Step 4: Preflight/postflight registrations** so the Step 1 tests hold, following the 0078
  entries' shape.
- [ ] **Step 5: Commit** `feat(landscaping): 0079 expert judgments may name the S6 record they are compared with`.

### Task 2: Blind batches and the expert pool (`review_batches`)

**Files:**
- Modify: `src/landscaping/review_batches.py` (module docstring; `_blind_due`, `_ready_probes`,
  `draw_probes` docstring, `_sample_pool`, `expert_sample`)
- Modify: `src/landscaping/stages/opportunities.py` (new public `current_passed_deep` beside
  `_passed_deep`)
- Test: `tests/integration/landscaping/test_review_batches.py`

**Interfaces:**
- Consumes: Task 1's `landscape_deep_id`.
- Produces: `async def current_passed_deep(db: AsyncSession, epoch_id: uuid.UUID, versions: dict[uuid.UUID, str]) -> dict[uuid.UUID, LandscapeDeep]`
  in `src/landscaping/stages/opportunities.py` — per idea (id -> current `version_hash`),
  `_passed_deep`'s record only when its `idea_version` equals that version.
  `_sample_pool(db, epoch_id) -> dict[uuid.UUID, uuid.UUID]` keeps its signature: opportunity ->
  assessment id (S9 on) or S6 record id (S9 off).

- [ ] **Step 1: Tests** (S9 off via `monkeypatch.setattr(get_settings(), "landscape_final_enabled", False)`):
  - rename/rewrite `test_s9_off_issues_unassessed_cards_in_card_order_never_blind` to
    `test_s9_off_issues_unassessed_cards_in_card_order` (card order, unlabelled pair not issued)
    and `test_s9_off_fourth_batch_blind_with_s6_ready_probes`: after 3 normal batches,
    `draw_probes(for_issue_on=week(4))` makes 2 probes; give each probe idea a `done` S6 at its
    current version; `issue_weekly_batch(today=week(4))` -> `blind is True`, 10 cards, 2
    `is_probe`, `position` set 1..10.
  - `test_s9_off_probe_not_ready_makes_a_normal_batch_and_the_next_blind`: probes drawn, no S6 ->
    week 4 batch `blind is False`, no probe; S6 then done -> week 5 batch `blind is True`.
  - `test_s9_off_probe_not_ready_with_only_an_older_s6`: probe idea has a `done` S6 only at
    `idea_version="old"` while `version_hash="v1"` -> not ready (normal batch).
  - `test_s9_on_blind_still_waits_for_s9`: S9 on, probes with done S6 but no S9 -> normal batch.
  - `test_s9_off_pool_single_idea_cards_with_current_s6`: active epoch with a one-idea card
    (done S6 current), a two-idea card (both done), a one-idea card with no S6 -> `_sample_pool`
    == `{one_idea_opp: its_deep_id}`.
  - `test_s9_off_pool_skips_idea_with_only_an_older_s6`.
  - `test_s9_off_pool_takes_issued_probes_only`: an unissued probe with done S6 absent; the same
    probe after being in a batch present.
  - `test_s9_off_expert_sample_stores_the_s6_record`: one marked expert, `expert_sample(quarter="2026-Q4")`
    -> rows with `landscape_deep_id == pool value`, `landscape_assessment_id is None`,
    `issued_before_draw` as today; a second call draws nothing; decided/reviewed items skipped.
- [ ] **Step 2: `_blind_due`:** remove the `final_enabled()` return and its docstring sentence.
- [ ] **Step 3: `current_passed_deep`** as in Interfaces (one `_passed_deep` call, then filter).
- [ ] **Step 4: `_ready_probes`:** S9 on unchanged; S9 off: replace the `_done_assessments` test
  with "each pending probe's single idea (resolved by `member_idea_keys[0]` in the probe
  version's epoch, which must be the active epoch) has a `current_passed_deep` record".
- [ ] **Step 5: `_sample_pool`:** S9 off -> opportunity -> S6 id over non-probe latest versions
  with `epoch_id == active` and one member, plus issued probe latest versions (one member,
  idea resolved in the active epoch, C5), each only when `current_passed_deep` has the idea.
- [ ] **Step 6: `expert_sample`:** S9 off stores `landscape_deep_id=pool[o]`, S9 on
  `landscape_assessment_id=pool[o]` (unchanged). Docstrings (module, `draw_probes`,
  `expert_sample`, `_sample_pool`) say what each branch does.
- [ ] **Step 7: Commit** `feat(landscaping): blind batches and the expert sample run with S9 off`.

### Task 3: The S6 expert-agreement report (`reports`)

**Files:**
- Modify: `src/landscaping/reports.py` (`pipeline_metrics`, new functions, module docstring)
- Test: `tests/integration/landscaping/test_reports.py`

**Interfaces:**
- Consumes: Task 1's column.
- Produces:
  - `async def s6_judgment_counts(db: AsyncSession, judgment: LandscapeExpertJudgment, record: LandscapeDeep) -> bool` (C6).
  - `def s6_agreement(judgment: LandscapeExpertJudgment, record: LandscapeDeep) -> dict` ->
    `{"gates": bool, "scores": bool, "deal_breakers": bool, "gate_diffs": {key: [expert, s6]}, "deal_breaker_diffs": {key: [expert, s6]}}`
    (a test with no shared key counts as not agreeing).
  - `pipeline_metrics(...)["expert_agreement_s6"]`: `{group: {"items", "gates", "scores", "deal_breakers", "gates_rate", "scores_rate", "deal_breakers_rate", "card_changed", "recommendations": {"in_cut": {value: n}, "probe": {value: n}}, "disagreements": [{"opportunity_id", "quarter", "expert", "gates": {...}, "deal_breakers": {...}}]}}`
    for every group in `_EXPERT_GROUPS`; groups by `_expert_group`.

- [ ] **Step 1: Tests:** `test_expert_s6_agreement_counts_and_rates` (two judgments, one agreeing on
  all three, one with a gate and a deal-breaker disagreement listed with both calls);
  `test_expert_s6_recommendations_split_in_cut_and_probe`; `test_expert_s6_card_changed_is_left_out`
  (a version 2 with two ideas created before `submitted_at` -> `card_changed == 1`, not in
  `items`); `test_expert_s6_partial_judgment` (no gates given -> `gates` false, no crash);
  `test_expert_s6_groups` (manager-expert and issued-before-draw items land in their groups);
  `test_s9_expert_agreement_unchanged_by_s6_rows` (an S6-based judgment does not appear in
  `expert_agreement`).
- [ ] **Step 2: Implement** `s6_agreement`, `s6_judgment_counts`, `_expert_agreement_s6(db)`
  (submitted judgments with `landscape_deep_id` joined to `LandscapeDeep`), and add the key to
  `pipeline_metrics` and its docstring.
- [ ] **Step 3: Commit** `feat(landscaping): report expert agreement with S6`.

### Task 4: The `expert_deep` regression kind (`eval/regression`)

**Files:**
- Modify: `src/landscaping/eval/regression.py`
- Test: `tests/integration/landscaping/test_bakeoff_regression.py`,
  `tests/unit/landscaping/test_s9_switch.py`

**Interfaces:**
- Consumes: `reports.s6_judgment_counts`, `reports.s6_agreement` (Task 3);
  `opportunities.current_passed_deep` (Task 2); Task 1's column.
- Produces: `KIND_STAGES["expert_deep"] = ("deep",)`; `"expert_deep" in EMPTY_ALLOWED_KINDS`;
  `async def _expert_deep_items(db_factory, active_id: uuid.UUID | None) -> list[dict]`;
  `async def _check_expert_deep(items, *, inputs, db_factory, docs) -> dict` ->
  `{"items", "candidate_gates", "active_gates", "candidate_scores", "active_scores", "checks": {"gates": bool, "scores": bool}, "passed": bool, "cost_usd": str}`.

- [ ] **Step 1: Tests:** `test_s9_off_freeze_takes_expert_deep_items` (a submitted S6-based judgment
  whose idea is in the active epoch -> one `expert_deep` item with `item_ref.user` the idea's
  dossier and `expected` = expert gates/scores + active stored gates/scores; a C6-changed one ->
  none); `test_expert_deep_check_passes_at_equal_agreement` and
  `test_expert_deep_check_fails_below_active` (scripted model answers);
  `test_expert_deep_empty_does_not_fail_the_gate`. In `test_s9_switch.py`, keep the S9-on
  assertions, and assert with S9 off `kinds_to_check(["deep"], first_epoch=False) == ["deep", "expert_deep"]`
  and `kinds_to_check(None, ...)` contains `"expert_deep"`; the existing S9-off assertion
  `kinds_to_check(["deep", "final"], ...) == ["deep"]` becomes `["deep", "expert_deep"]`; a first
  epoch never includes it.
- [ ] **Step 2: Implement:** `_expert_deep_items` (each submitted judgment with a
  `landscape_deep_id` that `s6_judgment_counts`; resolve the record's `idea_key` in
  `active_id`; `user` from `_deep_dossier(db_factory, idea_id, active_id)`; `expected =
  {"expert": {"gating": judgment.gates or {}, "scores": judgment.scores or {}}, "active": {"gating": ..., "scores": ...}}`
  from the `current_passed_deep` record in the active epoch, else the compared record);
  call it from `freeze_regression_set` after `_expert_items`; `_check_expert_deep` asks the
  candidate's S6 final round exactly as `_check_deep`, counts per item gate agreement (keys both
  name, all equal) and score agreement (every shared dimension within ±1) for the candidate's
  answer and for `expected.active`; `passed = candidate >= active` on both; register in
  `_CHECKS`. Update the module docstring's kinds list.
- [ ] **Step 3: Commit** `feat(landscaping): expert judgments check S6-changing epochs with S9 off`.

### Task 5: Probe members in the active epoch; metric withholding (`landscape_view`)

**Files:**
- Modify: `src/services/landscape_view.py` (`_member_epoch`, its two callers,
  `_visible_metrics`, module docstring "S9 off" paragraph)
- Test: `tests/integration/landscaping/test_landscape_view.py`

**Interfaces:**
- Produces: `def _member_epoch(version, display, *, active_id: uuid.UUID | None = None, in_active: frozenset[str] = frozenset()) -> uuid.UUID`
  — `display.epoch_id` if display; else `active_id` when `version.is_probe`, `active_id` is not
  None, `final_enabled()` is False and every member key is in `in_active`; else
  `version.epoch_id`. `async def _active_idea_keys(db, active_id, keys: Iterable[str]) -> frozenset[str]`.

- [ ] **Step 1: Tests:** `test_s9_off_probe_members_resolve_in_active_epoch` (probe version in a
  retired epoch, its idea re-made in the active epoch with a done S6: card and detail page show
  the active epoch's S6 summary); `test_s9_off_probe_members_fall_back_to_version_epoch` (idea
  absent from the active epoch); `test_s9_on_probe_member_epoch_unchanged`;
  `test_expert_s6_disagreements_withheld_on_viewers_open_item`.
- [ ] **Step 2: Implement** `_active_idea_keys`, the new `_member_epoch`, pass `active_id` and
  `in_active` from `_load_cards` and `detail_view`; `_visible_metrics` filters
  `expert_agreement_s6` disagreements exactly as it filters `expert_agreement`'s.
- [ ] **Step 3: Commit** `fix(landscape): with S9 off a probe's ideas read in the active epoch`.

### Task 6: Words

**Files:**
- Modify: `src/landscaping/s9_switch.py` (docstring bullets on batches and the expert sample)
- Modify: `templates/help/_landscape_s9_off.html`
- Modify: `docs/specs/2026-10-30-blackbird-landscaping-design.md` (D98, D99 rows; §10.6 note)
- Modify: `docs/operations/landscaping.md` ("S9 off (D97)" paragraph)
- Test: `tests/integration/test_help_routes.py`

- [ ] **Step 1: Test:** in `test_help_routes.py`, with S9 off the Landscape help page contains
  "blind" and "in-depth analysis" in the S9-off note and no longer lists "blind batches,
  expert samples" as not applying.
- [ ] **Step 2: Help note:** drop "blind batches, expert samples" from the list; add: "Every fourth
  batch is still blind: its cards are shuffled and show no rank until you decide, and two of
  them come from just below the cut. An expert's calls are compared with the ideas' in-depth
  analyses instead of an assessment."
- [ ] **Step 3: Spec:** D98 (blind batches with S9 off: probes ready on a passed S6 at the current
  version; cadence and hiding unchanged; probe members read in the active epoch) and D99 (expert
  sample with S9 off: single-idea cards and issued probes; compared with the stored S6 record on
  gates, scores ±1 and deal-breakers; recommendation counted by in-cut/probe; card-changed items
  left out; `expert_deep` regression kind; migration 0079), each with rationale and sections;
  §10.6 gets one line pointing to them. Runbook: the S9-off paragraph says both run.
- [ ] **Step 4: `s9_switch` docstring:** replace "no batch is blind, so no probe is drawn" and "nor
  does the expert sample draw on them" with the new behaviour (D98, D99).
- [ ] **Step 5: Commit** `docs(landscaping): blind batches and expert sample with S9 off (D98, D99)`.

### After merge (plan-execution's integrated pass)

- [ ] Source-scanning sweep: `tests/unit/test_no_dead_src_symbols.py`,
  `test_migration_checks.py`, `test_run_migration_script.py`, `test_help_*`,
  `test_claude_md_references.py`, `test_supersession_wording.py`,
  `tests/integration/landscaping/test_landscape_projection.py`.
- [ ] Limited suites: `tests/unit/landscaping tests/integration/landscaping tests/unit/test_migration_checks.py tests/integration/test_help_routes.py`.
- [ ] One full `scripts/ci.sh` (migration round trip included); log to
  `/home/a/scripps-run/ci-prod-blind-expert.log`.
- [ ] Adversarial audit against the design; fix; re-run what the fixes touch.
- [ ] Deploy (separate script, migration first), then update the feedback graphic.
