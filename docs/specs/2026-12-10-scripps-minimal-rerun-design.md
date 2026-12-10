# Scripps: a minimal re-run, generic names and one disease correction

*Branch `scripps-landscaping`, after `bd0e7fca`. Written 2026-12-10 from the owner's decisions of
that day. Facts about the deployed database were read on 2026-12-10 with read-only queries;
re-measure a count before relying on it.*

## 1. Why

`bd0e7fca` took the first funder's wording out of everything the Scripps pipeline sends a model.
The deployed pages still show text the models wrote under the old inputs ("a $250–300K Blackbird
incubation grant"), because only a re-run replaces stored text. The owner wants that text
replaced at the lowest possible cost, reusing every result that does not need redoing, and wants
the code and file names on this branch to stop naming the first funder. One kept idea carries a
wrong disease label and should be corrected before it is analysed again.

## 2. Decisions already made (owner, 2026-12-10)

- The rubric stays without grant sizes. The funding is mainly internal grants; the venture
  vocabulary in the rubric (VC, pharma, spin-out) stays.
- The cut stays at 5% (`LANDSCAPE_CUT_FRACTION=0.05`).
- Stage 9 stays off (`LANDSCAPE_FINAL_ENABLED=false`); the final assessment is not used.
- Re-run option A: re-judge from the cut onward, reusing screening, extraction and triage.
- Rename scope as in §5. Correct the one mpox record, with no change to the matching rules.

## 3. Goals, non-goals, anti-goals

**Goals**

1. A recorded admin action that lets a new epoch re-judge from a named stage and copy the
   earlier stages from the epoch it replaces.
2. The landscaping identifiers and the shared rubric module carry generic names.
3. A recorded admin action that returns one idea's wrong disease match to "unmatched".
4. A run order the owner can follow to re-run for about $43 (§7).

**Non-goals**

- Re-tuning weights, thresholds, criteria or the cut.
- Changing how diseases are matched. The rule that produced the wrong label stays.
- The S9-only template text and the Landscape help pages, which still say BlackbirdBot.
- Renaming the frozen rubric file, the hub's prompt folders or the hub bot.
- Running the deploy or the re-run. The builder delivers code, tests and the run order; the
  owner runs it.

**Anti-goals** — the work fails, whatever else it does, if:

- a frozen golden master changes (`tests/characterization/__snapshots__/`, 40 snapshots), or
  any file under `prompts/roles/`, `prompts/specialists/` or `prompts/rubric/blackbird-rubric.toml`;
- production behaviour changes: with default settings and without the new commands being run,
  every code path behaves as before;
- the re-run spends on screening, extraction or triage of documents already judged;
- a correction or a narrowed re-judge leaves no record of who did it and why.

## 4. Approaches to the re-run

Every judging input changed in `bd0e7fca`, so by default the next worker start marks every stage
changed (`epochs.changed_stages`) and re-judges all of it. The machinery already copies
unchanged stages forward (`epochs.copy_forward`); what is missing is a way to say that a stage
whose prompt changed only in wording need not be redone.

| Approach | Reuses | Cost at the first run's prices | Stored funder wording left |
|---|---|---|---|
| **A. re-judge from the cut** (picked) | S2, S3, S4 | about $43 | 9 of 508 triage notes, shown only on the staff pipeline page |
| B. re-judge from triage | S2, S3 | about $68 | none |
| C. re-judge everything (today's default) | fetched documents | about $140 | none |

Why A is sound, measured on the deployed database:

- Stored S2 and S3 output names the funder zero times (662 screen rows, 431 extraction rows,
  504 ideas).
- The three dimensions triage scores (`differentiation_unmet_need`, `scientific_credibility`,
  `translational_path`) have byte-identical anchors and evidence lists in both rubrics, so the
  triage scores that decide the cut were judged against the same text.
- All the funder wording a visitor can see is in S6: 23 of 24 in-depth records and 61 of 166
  panel opinions. A redoes S6, S7 and S8.

The first run's ledger by stage: deep $38.19, deep_extract $1.81, rerank $2.85, similarity
$0.20, label $0.10 (A's stages, $43.15); triage $24.70; extract $57.26; screen $13.64.

A's cost is that the new epoch's S2–S4 rows were judged under the old prompts while the epoch's
stored snapshot holds the new ones. The record of §6.1 is what makes that honest.

## 5. Part 1: generic names

A rename with no behaviour change.

| From | To |
|---|---|
| `src/services/blackbird_rubric.py` | `src/services/screening_rubric.py` |
| `BlackbirdExtracts` (`src/landscaping/prompt_set.py`) | `Extracts` |
| `load_blackbird_extracts` | `load_extracts` |

- Every importer follows: 42 files under `src/`, about 66 under `tests/` (the prompt-freeze
  driver's import paths included, which its freeze rules allow; its snapshots do not change),
  4 scripts and 2 template comments. `tests/unit/test_blackbird_rubric.py` becomes
  `tests/unit/test_screening_rubric.py`. No compatibility module is left behind under the old
  name.
- Comments, docstrings and the documents this branch maintains follow too: `CLAUDE.md`,
  `src/agent/CLAUDE.md`, `docs/operations/`, `docs/specs/2026-11-20-landscaping-prompts.md`,
  the two Scripps design documents and `prompts/rubric/scripps-rubric.toml` (whose version then
  bumps, since its bytes change).
- **Stays as it is:**
  - `prompts/rubric/blackbird-rubric.toml`: frozen. Its own comments name the old module path
    and go stale; say so once in the renamed module's docstring.
  - `prompts/roles/`, `prompts/specialists/`, the hub bot's name, `static/img/blackbird-laboratories.svg`.
  - Stored names: the epoch snapshot keys (`extracts`, `scout_hub_version`), database columns,
    the `route-to-incubation` value.
  - Dated documents under `docs/plans/`, `docs/specs/` and `docs/audits/` other than those
    listed above: they record the state at their date.
- The rename is mechanical and wide. Do it as its own commit, before the other parts, so its
  diff is only names.

## 6. Parts 2 and 3: two admin actions

Both are commands of `scripts/scripps_admin.py`, like the existing ones: run in a one-off
container, commit their own change, exit 2 with a message on a refusal. Neither gets a web
control. Neither needs a migration (`landscape_reports.kind` is constrained to its present
kinds, so neither may add a report kind).

### 6.1 Re-judge from a stage

`override-epoch` gains `--rejudge-from <stage>`.

- **What it does.** On a candidate or held epoch whose re-judge has not begun
  (`rejudge_started_at` is null) and which was built from another epoch, it keeps as changed
  those of the epoch's changed stages that are at or after `<stage>` in pipeline order, then
  records the override as today (`override_actor_id`, `override_at`). `_begin_rejudge` then copies the
  earlier stages from the source epoch and, because the epoch is overridden, runs no regression
  set.
- **The record.** `override_reason` holds the operator's reason, preceded by a sentence the
  command writes: which stages were copied, from which epoch, and that they were judged under
  that epoch's prompts. The pipeline page already prints the reason and the changed stages.
- **Refusals** (nothing written): an epoch that is active, retired or already re-judging; an
  epoch built from nothing; an unknown stage; a stage that is not already among the epoch's
  changed stages (the action only narrows); a result that copies nothing (a plain override
  does that); a result whose copied stages would not be closed upstream, which `copy_forward`
  cannot copy; an empty reason; an actor iD that is given but
  unknown or not an admin's.
- **The actor is optional with `--rejudge-from`.** The Scripps stack has no accounts (open
  view, owner 2026-11-23), and its first override was recorded with a reason and no actor. With
  no `--actor-orcid`, `override_actor_id` stays null and the record is the reason and the time;
  "who" is whoever holds the host. Without `--rejudge-from` the command requires the actor, as
  today.
- **Run it while the worker is disabled.** `_begin_rejudge` reads the epoch again before it
  copies, so an override that lands during a regression run still decides what is copied and
  is not held if that regression fails; but the regression is then paid for.
- Run again before the re-judge begins, it narrows further or repeats, and the record is
  rewritten. A worker restart keeps the narrowed candidate (`ensure_candidate` matches it by
  its inputs).
- **Not validated.** Whether the skipped stages' prompts "really" changed only in wording is
  the operator's judgement; the command cannot know. Its help text says so.
- For this run the stage is `cut`: S2, S3 and S4 are copied; the cut, S6, S7 and S8 run.
  The cut must run again in any case, because a candidate activates only on a cut taken after
  its drain (`final.candidate_ready`).

### 6.2 Unmatch a disease

A new command, `unmatch-disease --idea <uuid> --reason <text>`.

- **The case.** The idea "A combination of an anti-A35 and an anti-B6 antibody" has
  `disease = {as_written: "poxvirus infection", standard_name: "mpox", mondo_id:
  "MONDO:0005850", label: "milker's nodule", mesh_id: "MESH:D011213"}`. "mpox" matched no Mondo
  label, and the document's PubTator annotation of "poxvirus infection" was mapped through MeSH
  to an unrelated term (`normalize.normalize_disease`). Its two sibling ideas, written
  "monkeypox virus (MPXV)", stayed unmatched as `prov:disease:mpox`.
- **What it does.** For an idea of a non-retired epoch whose disease has a `mondo_id`: removes
  the fields taken from the Mondo term (`mondo_id`, `orpha_code`; the `mesh_id` stays, being the
  document's own annotation), sets `label` to the `standard_name` (else `as_written`), so the
  card and the trials lookup read "mpox" (`structured_lines._disease`, `ideas.py` `_Context`),
  gives the disease the
  provisional key of its `standard_name` (else `as_written`), re-keys the idea through the
  existing `ideas._move` (which keeps the old key as an alias, so opportunity versions still
  resolve), and clears its database evidence, which was assembled for the wrong disease, so
  that the worker assembles it again (`evidence_assembled_at`, `evidence_summary`, `data_flags`
  and `evidence_status`; no model call; the idea's version does not change, so its triage row
  stays valid).
- **The record.** The reason, the day and the removed match are added to a list on the idea,
  `normalization["disease_unmatched"]`, which the daily re-check keeps and any later merge
  carries to the surviving idea. It is deliberately not
  inside `disease`: the S6 and S9 dossiers print the whole disease record, and the removed
  term must not reach a model.
- **It stays corrected.** The daily re-check normalizes without PubTator input
  (`ideas.renormalized`), so the MeSH route cannot re-apply. The idea can match again only by
  name: "mpox", if Mondo comes to recognise it, or the paper's own phrase "poxvirus
  infection", if Mondo holds a term of that name (the broader, correct one).
- **What the card then shows.** The idea's line ends "mpox"; its siblings' still end "monkeypox
  virus (MPXV)", the document's wording, since they carry no label. Its key ends
  `prov:disease:mpox`.
- **It then folds with its siblings (accepted by the owner, §12).** The cut folds two ideas
  with the same direction and disease identity and nested target sets, whatever their agents
  (`stages/cut._keeper`). Today the three differ in disease identity, so all three are kept: the
  combination at position 15 (targets A35 and B6), anti-B6 at 20 and anti-A35 at 21, all
  `inhibit`. Once the combination is `prov:disease:mpox` too, the two single-antibody ideas fold
  under it at the next cut. The card then shows one idea, and the two ideas next in line
  (positions 25 and 26 today, in an eight-way triage tie at 3.642) enter the cut and get an S6
  each, about $1.67 apiece. This is what the pipeline would have done had "mpox" matched at
  extraction. It cannot be avoided by keying the idea differently: the daily re-check gives an
  unmatched disease the provisional key of its `standard_name` (`normalize.normalize_disease`).
- **Refusals:** an unknown idea; an idea of a retired epoch; a disease with no `mondo_id`, or
  with neither a `standard_name` nor an `as_written` to key it by; an empty reason; an idea
  whose triage at its current version is still owed or in flight (it would be sent with the
  evidence just cleared).
- If the new key is already held by another idea of the epoch, `_move` merges the two: the
  surviving idea then carries the record, and a merge that brings documents changes its
  version, so it is triaged again. Not expected here: the siblings have different agents.
- The daily re-check never takes the removed match back, by whichever route its lookup finds
  it (`ideas.apply_recheck`).
- **Run it while the worker is disabled**: an evidence assembly in flight would write its
  earlier read back.
- **It does not outlive a re-extraction.** The correction is on the idea. An epoch that
  re-judges `extract` builds its ideas from S3 again and can find the same wrong match.

## 7. Part 4: the run order

For the owner, with the stack's own compose wrapper. Each step is checked before the next. The
exact commands for the host go in the private run directory, not in this repository.

1. Push or otherwise get the commit to the host; build the image from it (untracked files do
   not reach an image).
2. Set `LANDSCAPE_REJECT_AUDIT_SIZE=0` for this run: the daily reject audit otherwise re-asks
   the screen and triage prompts on up to 100 sampled rejects a stage (about $1.25 a day), which
   is spending on stages this run reuses. Start the worker with `LANDSCAPE_ENABLED=false`. It validates its inputs and makes the
   candidate epoch, then only polls. Run `wording-check`: "on disk" and the candidate must be
   clean; the old active epoch is listed, as expected.
3. Disable every enabled source (`disable-source`, seven of them), so no new document is fetched
   and judged during the run.
4. `unmatch-disease` for the mpox idea, in the active epoch, so the copy carries the correction.
5. `override-epoch --epoch <candidate> --rejudge-from cut`, with the reason.
6. Set `LANDSCAPE_ENABLED=true` and recreate the worker. It copies S2–S4, takes a cut, runs S6
   on the kept ideas, then S7 and S8. It does not activate that day: activation needs a cut taken
   after the epoch's drain is marked (`final._post_drain_cut`), the first cut comes before it
   (`_cut_step` runs before `_epoch_step`), and one cut is due per UTC day (`cut.cut_due`). So
   the worker stays up past the next 00:00 UTC, as in the first run; the second cut keeps the
   same ideas and reuses their S6. The old epoch gets no new model work
   (`LANDSCAPE_WORDING_GUARD`), except a row already owed a fallback call; the first run left
   none in flight.
7. After activation, check, then stop the worker:
   - the ledger since step 6 holds only `deep`, `deep_extract`, `rerank`, `similarity` and
     `label` calls (the `rerank` calls include the cut's tie-break), and no `screen`, `extract`,
     `triage` or `audit`;
   - `wording-check` exits 0;
   - no in-depth record or panel opinion of the active epoch names the funder or an
     incubation grant (a query in the run order; `wording-check` reads prompts only);
   - the pages show the new epoch, and the mpox card reads "mpox", not "milker's nodule".

A daily cap well under the present $300 is a cheap second guard for this run; $75 is proposed.

**Rollback.** Until step 6 activates, the old epoch is still the one the pages show: stopping
the worker leaves the site as it is today.

## 8. Constraints

- `origin` is public. Nothing private goes into the repository: no host names beyond what the
  Scripps design already states, no keys, no dumps.
- The frozen files and golden masters of §3.
- `./scripts/ci.sh` is the gate. The rename touches most of the suite: run it in full after
  Part 1 and again at the end.
- Guides: `~/.claude/guides/TESTING.md` for the tests, per the owner's instructions.

## 9. Risks

| Risk | Mitigation |
|---|---|
| The rename misses a string reference (a `monkeypatch.setattr("src.services.blackbird_rubric…")`, a doc-sync path) | Full CI after Part 1; a repository-wide search for the old names with the allowed leftovers of §5 listed in a test |
| `copy_forward` of S2–S4 has not run on this database | It is the existing path for any change that leaves early stages alone; the integration tests cover it. Step 7's ledger check shows at once if a copied stage was re-judged |
| The wording guard has not run on a live worker | Step 2 starts disabled; the log line "gets no model work" and the ledger confirm it |
| The S6 that was truncated (the SagA idea) is truncated again | Then 23 of 24 ideas show, as today, and the page says so |
| The cut's tie-break is re-judged and picks differently | A few cents; the kept set could differ among the eight ideas tied at the boundary |
| The mpox correction folds two kept ideas and brings in two others | Stated in §6.2; about $3.30 more S6; accepted by the owner (§12) |
| Prices changed since November | The $43 is the first run's ledger, not a quote; the cap bounds it |

## 10. Acceptance

- Part 1: no `blackbird_rubric`, `BlackbirdExtracts` or `load_blackbird_extracts` outside the
  leftovers §5 allows; `ci.sh` passes; the 40 snapshots are unchanged.
- Part 2: tests show the narrowed epoch copies exactly the earlier stages and runs no
  regression set; each refusal writes nothing; the default path (no flag) is unchanged.
- Part 3: tests show the re-key with its alias, the evidence reset, the surviving record, each
  refusal, and that a daily re-check leaves the correction in place.
- The run order of §7 is in `docs/operations/landscaping.md`.

## 11. Calls made while writing this (the owner can overturn any)

- The actor is optional with `--rejudge-from` (§6.1).
- The corrected idea's `label` is set to its standard name, so the card reads "mpox" (§6.2).
- The reject audit is switched off for the run by its own setting (§7 step 2).
- `scripps-rubric.toml` becomes `scripps-1.0.1` for its comment edit.
- The disease correction's record is `normalization["disease_unmatched"]` (first drafted
  inside `disease`; moved after review, because the dossiers print the disease record).

## 12. Decided after the first draft (owner, 2026-12-10)

- §6.2: the fold is accepted. Correcting the mpox record makes its two sibling ideas fold under
  it; the card shows one idea and the two ideas next in line enter the cut.

## 13. Left to the builder

- Function names and where the shared logic lives (`epochs.py`, `ideas.py`).
- Test layout, and the wording of each refusal message.
