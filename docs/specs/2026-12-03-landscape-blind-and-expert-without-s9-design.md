# Blind batches and the expert sample with S9 off: design

Status: approved by the owner 2026-12-03 ("proceed with the implementation plan and
implementation and deployment once the design is finished"); C5-C7 settled after the builder
check. Base: `blackbird` at `ccb73a76` (production head,
D97 S9 off). Parent spec: `docs/specs/2026-10-30-blackbird-landscaping-design.md` (§10.6, L52-L55,
D56, D62, D63, D97).

## 1. Intent

Since D97 (`LANDSCAPE_FINAL_ENABLED=false`) two §10.6 measurements cannot run, because both were
built on S9:

- **Blind comparison** (L52-L54, D56, D62): every fourth weekly batch is blind, carrying two
  probe cards from cut ranks K+1 to 5K among its ten; ranks and scores are hidden until each
  reviewer decides. Metric: the Pursue rate of in-cut cards against probes. "The ranking works
  only if in-cut cards are pursued clearly more often."
- **Expert agreement** (L55, D63): marked experts judge 10 cards a quarter, with the pipeline's
  calls hidden from them; their gate calls, dimension scores and recommendation are compared
  card by card with S9's, disagreements listed, and cards issued before the draw and
  manager-experts reported apart. Submitted judgments join the regression set and can hold a
  candidate epoch that changes S9.

Neither has ever produced a result on either site (Hopkins issued one batch with S9 on; no
expert was ever marked). The owner wants both back while S9 stays off, aligned with that
original purpose. Both remain measurement only: they never feed the funnel (L9, L33).

## 2. Goals, non-goals, anti-goals

Goals:
- G1. With S9 off, every fourth batch is blind again, its probes ready once their S6 is done;
  the blind metric and every blind hiding are unchanged.
- G2. With S9 off, the expert sample draws again and is compared with S6, the stage that now
  makes the calls a card shows; the same form, hiding and report groups as before.
- G3. With S9 off, expert judgments join the regression set and can hold a candidate epoch
  that changes S6, as they could hold one that changed S9.
- G4. With S9 on, behaviour is exactly as at `ccb73a76` for S9-based work. (Amended after
  the audit: S6-based judgments made while S9 was off stay compared with S6 if S9 is turned
  back on, and the pipeline metrics always carry `expert_agreement_s6`; see §9.)
- G5. The help pages, the parent spec, the runbook and the "Landscaping Feedback Loops"
  graphic (artifact 2rS9A267ueCFkq18kmvSrL) say what the code does.

Non-goals:
- Turning S9 back on; any change to S9-on behaviour.
- The Scripps branch (`scripps-landscaping`): it has no sign-in (open view), so it can record
  neither decisions nor expert judgments. It stays as it is.
- Pushing. The work is committed on the local `blackbird-s9off` branch, not pushed. The owner
  then asked for it to be deployed to production (Hopkins) once audited; landscaping there
  stays paused.
- New settings or switches. Blind batches follow the existing cadence; the expert sample
  runs only once staff mark an expert (pipeline page), exactly as today.
- Anything that feeds the funnel from these measurements.

Anti-goals (failure even if it "works"):
- A side channel: anything on a card, list, count, page or chat that tells a probe from an
  in-cut card, or shows an expert the pipeline's calls on their open item.
- Comparing an expert with calls they could not have been compared with (an S6 record other
  than the one hidden from them), or counting one expert call several times.
- New code reading `landscape_expert_judgments` on a schema without the new column (the
  landscape pages read that table on every load).

## 3. Constraints

- S9-on code paths stay byte-for-byte equivalent in behaviour; each change is an S9-off branch
  beside the existing one, the pattern `review_batches._available` already uses.
- Schema change is additive: migration `0079` adds one nullable column. CI round-trips
  migrations (upgrade, downgrade, upgrade), so `downgrade()` must drop it cleanly.
- Deploy order (for whenever the owner deploys): migration first, then rebuild/recreate app,
  worker and landscape-worker; code before migration breaks the landscape pages.
- New template-context keys must be added to `src/web/presentation.py`'s allowlist, or they
  render blank with no error.
- The ~110 source-scanning tests (docs/spec consistency, dead symbols, allowlists) must be swept
  for this change, not only the behaviour tests.
- Tests run in the workstation `.venv-test`; landscaping tests need the stage-model env
  overrides the earlier work used. Limited tests per change, then one full `scripts/ci.sh`
  when everything is ready.

## 4. Approaches

1. **An S6 branch beside each S9 dependency (chosen).** Probe readiness, the expert pool, the
   stored comparison target, the report and the regression check each get an S9-off branch;
   S9-on code is untouched. Matches how D97 already handled S9 off.
2. A general "compare against S9 or S6" layer. Rejected: restructures stable, audited code for
   no gain over the branches.
3. Separate S6 expert tables. Rejected: duplicates the form, the hiding and the reports, which
   already work.

## 5. Decisions (owner, 2026-12-03)

- **O1. Single-idea cards only.** With S9 off the expert pool holds only cards with exactly one
  idea, plus issued probes (always one idea), so each expert call lines up with exactly one S6
  record. (At Hopkins on 3 Dec, 34 of 41 live cards have one idea.)
- **O2. The recommendation is compared with the card's place.** S6 makes no recommendation;
  the expert's recommendation is reported as counts per value (advance, conditional, pass,
  route-to-incubation), separately for in-cut cards and for probes. No mapping to
  agree/disagree.
- **O3. Scope and delivery:** Hopkins code only; implemented, tested, audited, committed
  locally (not pushed), then deployed to production with the migration first.
- **O4. The feedback graphic is updated to match** (G5).

Calls proposed by the designer and not objected to:
- **C1. Compared with S6:** gates on the rubric's three gates (S6 calls the same keys), dimension
  scores within ±1 (as before), and, new, deal-breakers (`confirmed`/`cleared`, which S6
  records per criteria-file deal-breaker and the expert form already asks for).
- **C2. Fixed comparison target:** each S9-off judgment stores the S6 record it is compared
  with, chosen at the draw, so a later S6 re-run does not change the comparison.
- **C3. Regression check:** with S9 off, each submitted S6-based judgment re-asks the
  candidate epoch's S6 on that card's dossier; the candidate passes the expert check when it
  agrees with the experts at least as often as the live epoch's stored S6 calls, on gates and
  on scores (±1). It runs only for candidates that change S6 (or anything upstream of it).
- **C4. No activation wait for probes:** as today with S9 off, a candidate goes live without
  waiting for probes' S6.

Calls settled by the designer after the builder check (each follows from §1-§2):
- **C5. A probe's ideas are read in the active epoch.** A probe is never re-made at
  activation, so its version can belong to a retired epoch while the new epoch re-ran its S6
  (`worker._probe_ideas`). With S9 on, the page read its members in the new epoch through the
  re-made assessment (`landscape_view._member_epoch`); with S9 off it reads them in the
  version's own epoch. With S9 off, a probe's members resolve in the active epoch when the
  active epoch holds the probe's idea, else in the version's epoch, restoring the S9-on
  behaviour. This keeps a probe card's S6 the same epoch as its batch's in-cut cards (no side
  channel), and makes the record the expert pool stores (§6.2) the one the page hides.
- **C6. A judgment whose card changed is left out.** Activation can give a drawn single-idea
  opportunity a new version with other ideas. A submitted S6-based judgment counts in the
  report and the regression set only when the opportunity version current at submission (the
  newest created at or before `submitted_at`) has exactly one idea, the compared S6 record's;
  otherwise it is counted as `card_changed` and left out. Worked out from versions and
  timestamps; no further column.
- **C7. No schema guard.** As for 0078, the deploy runs the migration before the new images
  serve (the deploy script checks the order); `schema_check.schema_ready` stays as it is.

## 6. Design

### 6.1 Blind batches (`src/landscaping/review_batches.py`)

- `_blind_due`: drop the `final_enabled()` early return; the cadence (three batches since the
  last blind one) applies with S9 on or off.
- `_ready_probes`: S9 on, unchanged (both probes have a `done` S9 of their version in the active
  epoch). S9 off: ready when the two oldest pending probes were drawn in the active epoch, are
  not due for replacement (`_probe_failure` is None), and each probe's idea has a passed S6
  (`done` or `rescued`) at its current version in the active epoch.
- `draw_probes`, `_probe_failure`, `make_probe`: unchanged (the S9-status check in
  `_probe_failure` finds no S9 row and stays inert). Docstrings that say probes wait for S9 are
  updated.
- Already S9-independent, verify only: probes' S6 runs (`worker._probe_ideas`); blind cards hide
  rank and S6 provisional scores and rationales (`landscape_view._shown_rank`, `hide_deep`);
  a probe's label is its structured line, as for any single-idea card; `reports._blind_results`
  reads only decisions.

### 6.2 Expert sample

- **Schema.** Migration `0079`: `landscape_expert_judgments.landscape_deep_id UUID NULL REFERENCES
  landscape_deep(id) ON DELETE SET NULL`, indexed; model column on `LandscapeExpertJudgment`.
  S9-on judgments keep using `landscape_assessment_id`; S9-off ones use `landscape_deep_id`.
- **Pool** (`review_batches._sample_pool`). S9 on: unchanged. S9 off: opportunity -> S6 record
  id for (a) live non-probe opportunities whose latest version belongs to the active epoch and
  has exactly one member idea, and (b) issued probes, in each case only when the member idea has
  a passed S6 at its current version in the active epoch (the record stored is that one).
- **Draw** (`expert_sample`). Unchanged rules (10 per expert per quarter, skip engaged items,
  skip experts already drawn this quarter); with S9 off it stores `landscape_deep_id` and leaves
  `landscape_assessment_id` NULL; `issued_before_draw` as today.
- **Probe members** (`landscape_view._member_epoch` and its callers): C5.
- **Form, routes, hiding.** No change expected: the form validates against the live rubric and
  criteria, and the expert hiding already covers S6's calls on every surface (D63). Verify with
  S9 off: the expert's list (`expert_view`), the detail page form, `can_view`, and the chat
  record.
- **Report** (`src/landscaping/reports.py`). `_expert_agreement` (S9) unchanged. New metric key
  `expert_agreement_s6`, same groups (`_expert_group`), over submitted judgments with a
  `landscape_deep_id`, compared with that S6 record:
  - `gates`: agreement on the gates both name (all equal); `scores`: every dimension both name
    within ±1; `deal_breakers`: every deal-breaker both name has the same status; each with
    a rate;
  - `recommendations`: `{"in_cut": {value: n}, "probe": {value: n}}`, a card being a probe when
    its judged opportunity is a probe opportunity (O2);
  - `disagreements`: every item with a gate or deal-breaker disagreement, naming the keys and
    both calls, with opportunity id, quarter and expert name (as the S9 list names them);
  - `card_changed`: judgments left out under C6, per group.
- **Pipeline page.** `landscape_view._visible_metrics` withholds `expert_agreement_s6`
  disagreements on the viewer's own open expert items, as it does for `expert_agreement`.

### 6.3 Regression (`src/landscaping/eval/regression.py`)

- New item kind `expert_deep`, `KIND_STAGES["expert_deep"] = ("deep",)`, in
  `EMPTY_ALLOWED_KINDS`; not in `FIRST_EPOCH_KINDS`. S9's `expert` kind unchanged.
- Freeze (`freeze_regression_set`): one `expert_deep` item per submitted judgment with a
  `landscape_deep_id`, not left out under C6, whose idea resolves in the active epoch: `item_ref.user` is that idea's
  S6 dossier in the active epoch (`_deep_dossier`), `expected` holds the expert's gates and
  scores and the active epoch's stored S6 gates and scores for the idea (its passed S6 at the
  current version, else the compared record).
- Check: ask the candidate's S6 final round exactly as `_check_deep` does; count items where
  the candidate's gates agree with the expert's and where its scores are within ±1, and the
  same counts for the active epoch's stored calls; pass when the candidate's count is at least
  the active epoch's on both. `kinds_to_check` includes `expert_deep` whenever `deep` is among
  the changed stages, whether S9 is on or off.

### 6.4 Words

- `src/landscaping/s9_switch.py` docstring: blind batches and the expert sample now run with S9
  off, as described here.
- `templates/help/_landscape_s9_off.html`: blind batches and expert samples leave the
  "does not apply" list; one sentence each on how they work with S9 off (a blind card hides
  its rank; an expert's calls are compared with the in-depth analysis).
- Parent spec: new D-rows (next free numbers after D97) for 6.1 and 6.2-6.3, and a note in
  §10.6 that with S9 off the comparison is with S6. Runbook `docs/operations/landscaping.md`
  "S9 off" paragraph updated.

### 6.5 The graphic

After the code is done, the "Landscaping Feedback Loops" canvas is updated: the "Dormant while
S9 is off" box becomes the two measurements with their real Hopkins state after the deploy;
the expert sample gets its link to the
regression gate (it can hold an epoch that changes S6). The re-judge grid is unaffected.

## 7. Verification

Behaviour tests (new or updated) for: blind due with S9 off and S6-ready probes; probe not
ready -> normal batch and the next blind; S9-on blind unchanged; the S9-off pool (single-idea
only, probes only once issued, passed S6 at the current version) and the stored deep id; the
S9-off draw rules; `expert_agreement_s6` counts, placement split and disagreements; metric
withholding on open items; `expert_deep` freeze and check, including pass/fail at equal and
lower agreement; `kinds_to_check` with S9 on and off; migration round trip; help page text.
Updated: tests that pin "never blind" or "empty pool" with S9 off. Then the source-scanning
sweep, limited suites, one full `scripts/ci.sh`, and an independent adversarial audit of
completeness and correctness against this document.

## 8. Left to the builder

Function and test names, exact report field names beyond those above, migration file name and
index name, test layout, and the D-row wording.

## 9. Amendments after the implementation audit (2026-12-03)

The plan audit and the semantic review of the implementation found these; each is fixed in
code and tested:

- **A1. No card of an open blind batch joins the expert pool; probes join once their blind
  batch is superseded.** The S6
  report splits recommendations by in-cut against probe; a probe drawn from an open blind
  batch would let a viewer of the metrics tell a card of that batch is a probe (F2).
- **A2. A probe switches to the active epoch only once its idea has a passed S6 at its
  current version there** (C5 tightened). An activation does not wait for probes' S6 (C4), so
  while that S6 is pending, gated out or failed the probe keeps its version epoch's passed S6
  instead of showing none beside in-cut cards that all have one.
- **A3. An expert is never drawn an item they were drawn before, any quarter** (with S9 off):
  after submitting they have seen the pipeline's calls on it, and a second judgment would
  count one expert's call twice. With S9 on the earlier rule (D63) is unchanged.
- **A4. The S9 `expert` regression kind never takes an S6-based judgment** (it is an
  `expert_deep` item instead).
- **A5. The S6 report reads older bare-string `flags_reviewed` entries**, counts judgments
  whose compared record is gone (`record_gone`), and runs a fixed number of queries.
- **A6. Words:** every card of an open blind batch shows no rank until a later batch
  supersedes it (not "until you decide"); D99 states the S9-on effects.

- **A7.** The Landscape page's blind-batch line, the blind card's note (full and compact) and
  the detail page's blind note say what a blind card hides with S9 off
  (no rank until the viewer has decided and the next batch is issued; S6 provisional scores
  until the viewer decides), and a test pins the S6 report's fixed query count.

Residuals, accepted (re-audit, 2026-12-03):
- Version times are the database's transaction time and `submitted_at` the app's clock, so a
  judgment submitted while an activation transaction was open can be left out as
  `card_changed` (the safe direction).
- A superseded probe whose idea has no passed S6 at its current version in the active epoch
  reads its version epoch's ideas and so shows no rank (before, with S9 off, no probe existed).
- If an S6 record is deleted by hand, the foreign key sets the judgment's `landscape_deep_id`
  NULL, and the row then looks like an S9-based judgment with a deleted assessment (counted
  as `record_gone` in the S6 report). Nothing in the code deletes S6 records.

