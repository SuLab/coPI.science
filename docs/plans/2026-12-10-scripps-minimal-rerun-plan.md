# Scripps minimal re-run, generic names and one disease correction: implementation plan

> **For agentic workers:** this repository's operating policy runs a written plan through
> `/lathe:plan-execution`. Task 1 runs alone, first. Tasks 2 and 3 touch disjoint files and may
> run in parallel after it. Task 4 follows both. Steps use checkbox (`- [ ]`) syntax.

**Goal:** let a new judgment epoch re-judge from a named stage, give the rubric module and the
landscaping extracts generic names, and add a recorded way to remove one idea's wrong disease
match, so the owner can re-run the Scripps pipeline for about $43.

**Architecture:** a names-only rename first, as its own commit. Then two small functions in the
modules that already own the data (`epochs.py`, `ideas.py`), each reusing an existing mechanism
(`copy_forward` through `changed_stages`; `_move` with its alias row), and two commands of
`scripts/scripps_admin.py` that call them. No migration, no web control, no worker change.

**Tech stack:** Python 3.12, SQLAlchemy async, Postgres 15, pytest (`.venv-test`), ruff.

**Spec:** `docs/specs/2026-12-10-scripps-minimal-rerun-design.md`. Read it with this plan.

## Global constraints

- No file under `prompts/roles/`, `prompts/specialists/` or `prompts/rubric/blackbird-rubric.toml`
  changes, and no file under `tests/characterization/__snapshots__/` (40 snapshots).
- With default settings and without the new commands being run, every code path behaves as
  before.
- No migration: `landscape_reports.kind` is constrained to its present kinds, so no new report
  kind.
- `origin` is public: no host names, keys or dumps in the repository.
- `./scripts/ci.sh` is the gate, run as `ENGINE_REFUSAL_FALLBACK_ENABLED=false ./scripts/ci.sh`.
  Run pytest on the host with `.venv-test/bin/python -m pytest`.
- Tests follow `~/.claude/guides/TESTING.md`, checklist "Writing a test".
- `CLAUDE.md` must stay under 200 lines (`tests/unit/test_claude_md_references.py`).
- Commit after each task; do not push.

## Review focus

1. `--rejudge-from` leaving a copied set that is not closed upstream (changed stages `screen`
   and `deep`, re-judging from `screen`, would copy `extract` while re-judging what feeds it):
   refused with a message, never a set `copy_forward` rejects later inside the worker loop. An
   epoch with only `similarity` changed is a legitimate candidate and is not refused. (Task 2)
2. A worker restart between the override and the re-judge: the narrowed candidate is kept, not
   replaced by a fresh one with every stage changed. (Task 2)
3. `unmatch-disease` when the new key is already another idea's: the two merge, the alias points
   at the survivor and a cut that listed the old idea lists the survivor. (Task 3)
4. The daily alias re-check after a correction: the record of the correction is still on the
   idea, and the removed match has not come back. (Task 3)
5. The rename leaving a string reference behind (`monkeypatch.setattr("src.services.blackbird_rubric…")`,
   a path in a document the suite checks): caught by a test that lists the allowed leftovers,
   not by luck. (Task 1)

---

### Task 1: Generic names

**Files:**
- Rename: `src/services/blackbird_rubric.py` → `src/services/screening_rubric.py`
- Rename: `tests/unit/test_blackbird_rubric.py` → `tests/unit/test_screening_rubric.py`
- Modify: every tracked file under `src/`, `tests/`, `scripts/` and `templates/` that names
  `blackbird_rubric`, `BlackbirdExtracts` or `load_blackbird_extracts` (42, about 66, 4 and 2
  files on 2026-12-10), except `tests/characterization/__snapshots__/`
- Modify: `CLAUDE.md`, `src/agent/CLAUDE.md`, `docs/operations/*.md`,
  `docs/specs/2026-11-20-landscaping-prompts.md`, `docs/specs/2026-11-20-scripps-landscaping-design.md`,
  `docs/specs/2026-12-10-scripps-minimal-rerun-design.md`, `prompts/rubric/scripps-rubric.toml`
- Create: `tests/unit/test_generic_names.py`

**Interfaces:**
- Produces: module `src.services.screening_rubric` with every name the old module exported,
  unchanged; `src.landscaping.prompt_set.Extracts` (was `BlackbirdExtracts`, same fields);
  `src.landscaping.prompt_set.load_extracts(rubric=None, dir=PROMPT_DIR) -> Extracts`.

- [ ] **Step 1: Write the failing test** in `tests/unit/test_generic_names.py`

```python
OLD_NAMES = re.compile(r"blackbird_rubric|BlackbirdExtracts|load_blackbird_extracts")
# Where the old names may remain: the frozen rubric and its frozen snapshot, and dated records.
ALLOWED = ("prompts/rubric/blackbird-rubric.toml", "tests/characterization/__snapshots__/",
           "docs/plans/", "docs/audits/", "docs/rubric-review/", "docs/specs/",
           "tests/unit/test_generic_names.py")
MAINTAINED = ("docs/specs/2026-11-20-landscaping-prompts.md",
              "docs/specs/2026-11-20-scripps-landscaping-design.md")

def test_the_old_names_are_gone_outside_the_frozen_and_dated_files():
    files = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True,
                           check=True).stdout.split()
    assert len(files) > 1000
    hits = [f for f in files
            if (f in MAINTAINED or not f.startswith(ALLOWED))
            and (OLD_NAMES.search(f) or _text_has(ROOT / f, OLD_NAMES))]
    assert hits == []

def test_the_renamed_module_exports_what_the_old_one_did():
    from src.services import screening_rubric
    for name in ("load_rubric", "parse_rubric", "render_rubric_markdown",
                 "render_stage_bar_markdown", "weighted_score", "band", "BANDING",
                 "RUBRIC_PATH", "RUBRIC_VERSION", "RUBRIC_CONTENT_HASH", "RubricError"):
        assert hasattr(screening_rubric, name), name
```

`_text_has` reads a file as UTF-8 and returns False for one that does not decode (the `.docx`
exports).

- [ ] **Step 2: Run it and see it fail**

Run: `.venv-test/bin/python -m pytest tests/unit/test_generic_names.py -q`
Expected: 2 failed (about 110 files listed; `ModuleNotFoundError`).

- [ ] **Step 3: Rename**

`git mv` the two files, then replace the three names in every file Step 1 lists
(`blackbird_rubric` → `screening_rubric`, `BlackbirdExtracts` → `Extracts`,
`load_blackbird_extracts` → `load_extracts`). In the renamed module's docstring add one
sentence: the frozen rubric file's own comments still name the old module path. In
`prompts/rubric/scripps-rubric.toml` the two comment lines naming the module follow, and
`[meta].version` becomes `scripps-1.0.1` with a changelog line ("comments name the renamed
module; no rendered text changed"); update the `scripps-1.0.0` literal in
`tests/unit/landscaping/test_scripps_wording.py`.

- [ ] **Step 4: Regenerate what is derived**

Run: `.venv-test/bin/python scripts/sync_prompt_set_docs.py` then `scripts/build_css.sh`
(the class scanner reads `src/` strings). Expected: the landscaping prompts document rewritten
for the rubric block; `app.css` unchanged or rewritten.

- [ ] **Step 5: Verify**

Run: `.venv-test/bin/python -m pytest tests/unit/test_generic_names.py tests/characterization -q`
Expected: pass, "40 snapshots passed".
Run: `ENGINE_REFUSAL_FALLBACK_ENABLED=false ./scripts/ci.sh`
Expected: exit 0.

- [ ] **Step 6: Commit** — `refactor(scripps): generic names for the rubric module and the landscaping extracts`

---

### Task 2: Re-judge from a stage

**Files:**
- Modify: `src/landscaping/epochs.py` (next to `override`)
- Test: `tests/integration/landscaping/test_epochs.py`, `tests/integration/landscaping/test_worker.py`

**Interfaces:**
- Consumes: `epochs._STAGES`, `epochs._upstream_closed`, `epochs._UNACTIVATED`.
- Produces:
  `async def override_from(db, epoch_id: uuid.UUID, *, actor_id: uuid.UUID | None, reason: str, from_stage: str) -> tuple[str, ...]`
  in `src/landscaping/epochs.py`. Returns the stages that will be copied, in pipeline order.
  Raises `ValueError` with a message for each refusal. Commits, as `override` does.

Behaviour (spec §6.1):
- The epoch must be `candidate` or `held`, with `rejudge_started_at` null and
  `built_from_epoch_id` set.
- New changed stages = the epoch's present changed stages (every stage when the column is
  null) that are at or after `from_stage` in `_STAGES` order. `from_stage` must be among the
  present ones. The copied set (`_STAGES` minus the new changed stages) must satisfy
  `_upstream_closed`.
- One UPDATE sets `changed_stages`, `status="candidate"`, `override_actor_id` (null when no
  actor is given: the Scripps stack has no accounts), `override_at` and `override_reason`, where
  the reason is
  `f"Re-judged from {from_stage}: {', '.join(copied)} copied from epoch {source_id}, as judged under that epoch's prompts. {reason}"`.
- Calling it again before the re-judge begins narrows further or repeats; the record is
  rewritten.

- [ ] **Step 1: Write the failing tests** in `tests/integration/landscaping/test_epochs.py`

```python
async def test_override_from_narrows_the_changed_stages_and_records_what_was_copied(db_session):
    # source: an active epoch; candidate: built from it, every stage changed
    copied = await epochs.override_from(db_session, candidate.id, actor_id=admin.id,
                                        reason="An invented reason.", from_stage="cut")
    assert copied == ("screen", "extract", "triage")
    row = await db_session.get(LandscapeEpoch, candidate.id, populate_existing=True)
    assert row.changed_stages == ["cut", "deep", "rerank", "similarity", "label", "final"]
    assert row.status == "candidate" and row.override_actor_id == admin.id and row.override_at
    assert row.override_reason == (
        f"Re-judged from cut: screen, extract, triage copied from epoch {source.id}, "
        "as judged under that epoch's prompts. An invented reason.")

@pytest.mark.parametrize("case", ["active", "retired", "already re-judging", "built from nothing",
                                  "unknown stage", "stage not changed", "not a pipeline tail"])
async def test_override_from_refuses_and_writes_nothing(db_session, case): ...
    # "stage not changed": changed_stages=["deep", ...], from_stage="cut"
    # "not a pipeline tail": changed_stages=["screen", "deep"], from_stage="screen"
    # each: pytest.raises(ValueError), then the row equals what it was

async def test_override_from_a_held_epoch_returns_it_to_candidate(db_session): ...
async def test_override_from_without_an_actor_records_the_reason_and_the_time(db_session): ...
    # actor_id=None: override_actor_id is None, override_at and override_reason are set
async def test_override_from_again_narrows_further_and_rewrites_the_record(db_session): ...
    # "cut" then "deep": changed_stages == ["deep", "rerank", "similarity", "label", "final"]

async def test_a_restart_keeps_the_narrowed_candidate(db_session, monkeypatch): ...
    # ensure_candidate with the candidate's own components returns the same epoch, its
    # changed_stages still the narrowed list (Review focus 2)
```

and in `tests/integration/landscaping/test_worker.py`

```python
async def test_a_narrowed_candidate_copies_the_earlier_stages_and_runs_no_regression(
    db_factory, settings, calls, monkeypatch): ...
    # continuous phase, a bake-off report, an active epoch, a candidate built from it and
    # narrowed with override_from(from_stage="cut"); record epochs.copy_forward's arguments
    # assert "run_regression" not in calls.names()
    # assert the recorded stages == ("screen", "extract", "triage") and from_epoch == active
```

- [ ] **Step 2: Run them and see them fail** — `AttributeError: … has no attribute 'override_from'`
- [ ] **Step 3: Implement `override_from`** as specified above.
- [ ] **Step 4: Run** `.venv-test/bin/python -m pytest tests/integration/landscaping/test_epochs.py tests/integration/landscaping/test_worker.py -q` — pass.
- [ ] **Step 5: Commit** — `feat(landscaping): an override can re-judge from a named stage`

---

### Task 3: Unmatch a disease

**Files:**
- Modify: `src/landscaping/ideas.py` (after `apply_recheck`)
- Test: `tests/integration/landscaping/test_ideas.py`

**Interfaces:**
- Consumes: `ideas._move`, `ideas._facets`, `ideas._is_provisional`, `ideas._normalization`,
  `ideas._pending_status`, `ideas.idea_key`, `normalize.provisional_key`.
- Produces:
  `async def unmatch_disease(db, idea_id: uuid.UUID, *, reason: str, today: str) -> LandscapeIdea`
  in `src/landscaping/ideas.py`. Returns the idea that now holds the new key (the survivor
  after a merge). Raises `ValueError` for each refusal. Flushes only; the caller commits.

Behaviour (spec §6.2):
- Refuses: no such idea; its epoch is `retired`; `disease` has no `mondo_id`; neither
  `standard_name` nor `as_written` is non-blank; blank reason.
- New disease = the old one without `mondo_id` and `orpha_code` (`mesh_id` stays), with
  `label = standard_name or as_written`,
  `provisional_key = normalize.provisional_key("disease", standard_name or as_written)` and
  `unmatched = {"mondo_id": …, "label": <the removed label>, "reason": reason, "on": today}`.
- Fields passed to `_move`: `disease`, `provisional` (`_is_provisional` of the new facets),
  `normalization` (`_normalization` of the new facets, keeping the stored `checked_on`),
  `evidence_status=_pending_status()`. New key from `idea_key(facets, senior_lab=(agent or {}).get("lab_key"))`.
- `version_hash` is not touched.

- [ ] **Step 1: Write the failing tests** in `tests/integration/landscaping/test_ideas.py`

```python
async def test_unmatch_disease_rekeys_the_idea_and_keeps_the_old_key_as_an_alias(db_session):
    # a chemistry idea, disease {"as_written": "poxvirus infection", "standard_name": "mpox",
    #   "mondo_id": "MONDO:0005850", "label": "milker's nodule", "mesh_id": "MESH:D011213"}
    idea = await ideas.unmatch_disease(db_session, seeded.id, reason="Wrong term.", today="2026-12-10")
    assert idea.id == seeded.id and idea.idea_key.endswith("prov:disease:mpox")
    assert idea.disease == {"as_written": "poxvirus infection", "standard_name": "mpox",
                            "label": "mpox",
                            "mesh_id": "MESH:D011213", "provisional_key": "prov:disease:mpox",
                            "unmatched": {"mondo_id": "MONDO:0005850", "label": "milker's nodule",
                                          "reason": "Wrong term.", "on": "2026-12-10"}}
    assert idea.provisional is True and idea.normalization["disease"] is False
    assert idea.version_hash == version_before
    assert all(s["status"] == "pending" for s in idea.evidence_status.values())
    assert (await ideas._by_key(db_session, idea.epoch_id, old_key)).id == idea.id
    assert structured_line(idea).endswith("· mpox")

@pytest.mark.parametrize("case", ["no such idea", "retired epoch", "no mondo_id",
                                  "no name to key by", "blank reason"])
async def test_unmatch_disease_refuses_and_writes_nothing(db_session, case): ...

async def test_unmatch_disease_merges_into_the_idea_already_holding_the_new_key(db_session): ...
    # a second idea with the same agent and targets and disease prov:disease:mpox; a cut whose
    # ordered_idea_ids lists the first. After: the first is gone, the alias points at the
    # second, the cut lists the second (Review focus 3)

async def test_the_daily_recheck_keeps_the_correction(db_session, monkeypatch): ...
    # mondo_label_match patched to match nothing; recheck_reads -> renormalized -> apply_recheck
    # for the next day: disease["unmatched"] and disease["label"] unchanged, no mondo_id, key
    # unchanged (Review focus 4)

async def test_a_corrected_idea_folds_with_a_sibling_of_the_same_disease_at_the_cut(db_session): ...
    # spec §6.2: two more ideas, same direction, disease prov:disease:mpox, each with one of the
    # corrected idea's two targets and a lower triage score. cut_stage's ranking then lists them
    # as folded under the corrected idea. Pins the consequence the owner accepted.
```

- [ ] **Step 2: Run them and see them fail** — `AttributeError: … 'unmatch_disease'`
- [ ] **Step 3: Implement `unmatch_disease`** as specified above.
- [ ] **Step 4: Run** `.venv-test/bin/python -m pytest tests/integration/landscaping/test_ideas.py -q` — pass.
- [ ] **Step 5: Commit** — `feat(landscaping): a recorded way to remove an idea's wrong disease match`

---

### Task 4: The two commands and the run order

**Files:**
- Modify: `scripts/scripps_admin.py`
- Modify: `docs/operations/landscaping.md`, `docs/specs/2026-11-20-scripps-landscaping-design.md` (§7, a pointer to the new design)
- Test: `tests/integration/landscaping/test_scripps_admin.py`

**Interfaces:**
- Consumes: `epochs.override_from` (Task 2), `ideas.unmatch_disease` (Task 3).
- Produces:
  - `override_epoch(db, *, epoch_id, actor_orcid: str | None, reason, rejudge_from: str | None = None) -> None`:
    `actor_orcid` may be None only with `rejudge_from` (else `ValueError`, as an invalid iD is
    today); with `rejudge_from` it calls `epochs.override_from` and prints
    `epoch <id> re-judges from <stage>; copied: <stages>`; without it, exactly today's behaviour.
    CLI: `override-epoch … [--rejudge-from STAGE]`, choices `epochs._STAGES`.
  - `unmatch_disease(db, *, idea_id: uuid.UUID, reason: str) -> None`: calls
    `ideas.unmatch_disease` with today's UTC date, commits, prints
    `idea <id>: disease match <mondo_id> (<label>) removed; key is now <key>`.
    CLI: `unmatch-disease --idea UUID --reason TEXT`.
  - Both exit 2 with the message on a `ValueError`, like the other commands. The module
    docstring's usage and command lists gain both, and say that `--rejudge-from` does not check
    whether the copied stages' prompts changed only in wording: that is the operator's call.

- [ ] **Step 1: Write the failing tests**

```python
async def test_override_epoch_with_rejudge_from_narrows_and_reports(db_session, capsys): ...
    # out == f"epoch {candidate.id} re-judges from cut; copied: screen, extract, triage\n"
async def test_override_epoch_without_the_flag_is_unchanged(db_session): ...
    # changed_stages untouched; override_reason == the reason alone; no actor -> ValueError
async def test_override_epoch_with_rejudge_from_needs_no_actor(db_session): ...
async def test_a_reject_audit_of_size_zero_submits_nothing(db_factory, settings, monkeypatch): ...
    # landscape_reject_audit_size=0: submit_reject_audit creates no audit row and builds no
    # request (the run order relies on it)
async def test_unmatch_disease_command_commits_and_reports(db_session, capsys): ...
def test_main_exits_2_when_rejudge_from_is_refused(monkeypatch, capsys): ...
def test_the_parser_offers_only_pipeline_stages(): ...
    # SystemExit(2) for --rejudge-from nonsense
```

- [ ] **Step 2: Run them and see them fail.**
- [ ] **Step 3: Implement** the two functions, the parser entries and the docstring.
- [ ] **Step 4: Write the run order** into `docs/operations/landscaping.md` as a section
  "A minimal re-run after a wording change": the seven steps of spec §7, with each step's check
  (the audit setting, the worker staying up past the next 00:00 UTC for the second cut), the
  ledger query of step 7 (calls and cost by stage since a time), and the rollback line.
  Generic commands only (`$DC`, `scripts/scripps_admin.py …`); no host names.
- [ ] **Step 5: Verify**

Run: `.venv-test/bin/python -m pytest tests/integration/landscaping/test_scripps_admin.py tests/unit/test_claude_md_references.py -q` — pass.
Run: `ENGINE_REFUSAL_FALLBACK_ENABLED=false ./scripts/ci.sh` — exit 0, "40 snapshots passed".

- [ ] **Step 6: Commit** — `feat(scripps): rejudge-from and unmatch-disease commands; the minimal re-run order`

---

## Changed after the audit (2026-12-10)

The plan above is as approved. The audit of the merged work changed these points; the spec
carries them:

- `unmatch_disease` records the removed match under `normalization["disease_unmatched"]`, not
  inside `disease` (the S6 and S9 dossiers print the disease record), also clears
  `evidence_assembled_at`, `evidence_summary` and `data_flags` (the worker assembles only ideas
  with a null `evidence_assembled_at`), and puts the record on the survivor after a merge.
- `apply_recheck` keeps that record and never takes the removed match back. The record is a
  list, and `_merge_into` carries it to the surviving idea of any later merge.
- `unmatch_disease` refuses while the idea's triage is owed or in flight.
- `_begin_rejudge` locks the epoch row from its re-read to `copy_forward`'s commit.
- `override_from` refuses a call that would copy nothing; its tests pin each refusal's message
  and the similarity-only epoch that is accepted.
- `worker._begin_rejudge` reads the epoch again before copying, and `_hold_failed` leaves an
  overridden epoch alone, for an override that lands while a regression runs.
- `test_main_exits_2_when_rejudge_from_is_refused` became
  `test_main_exits_2_when_either_new_command_is_refused`; the size-zero audit test is in
  `test_reject_audit_rescue.py`.
- The run order names the Scripps stack's own compose command, and its last step checks the
  new epoch's text as well as the ledger.

## After the plan

The deploy and the re-run are the owner's (spec §7). Nothing in this plan starts the worker,
touches the deployed database or pushes.
