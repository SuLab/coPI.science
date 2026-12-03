"""Whether S9, the final assessment, runs on this deployment (``LANDSCAPE_FINAL_ENABLED``).

On (the default) nothing changes. Off (owner decisions: the Scripps test stack 2026-11-24,
because Scripps does not evaluate opportunities the way the S9 rubric does; production
2026-11-25, D97, in the same way):

- the worker never submits S9 and runs no S9 fallback (``worker``);
- a candidate activates once its post-drain cut's S6 and S8 have ended, labels included,
  without waiting for S9 or probes (``stages.final.candidate_ready``);
- a weekly batch takes never-issued opportunities in card order, the best member's S7
  position, without waiting for S9; every fourth batch is still blind (D98): two probe cards
  from cut ranks K+1 to 5K are mixed in and the batch is shuffled, a probe being ready once
  its idea has a passed (``done`` or ``rescued``) S6 at its current version, and a week whose
  probes are not ready is a normal batch with the next one blind (``review_batches``);
- the quarterly expert sample (D99) draws from cards with exactly one idea and from probes
  whose blind batch a later batch has superseded, each with a passed S6 at its current
  version, never an item the expert was drawn before, and stores that S6 record
  (``landscape_expert_judgments.landscape_deep_id``); the expert's gates, dimension scores
  (within 1) and deal-breakers are compared with it and the recommendation is counted per
  value, in-cut apart from probes; a judgment whose card changed ideas before submission is
  left out and counted as ``card_changed`` (metric ``expert_agreement_s6``, ``reports``).
  Submitted S6-based judgments join the regression set as kind ``expert_deep``, checked for
  any candidate that changes S6 or anything upstream: it passes when it agrees with the
  experts at least as often as the live epoch, on gates and on scores. Both measurements
  never feed the funnel;
- the regression gate checks no kind that only S9 reads, and the baseline frozen at an
  activation takes its S6 items from the opportunities' members without S9 rows
  (``eval.regression``);
- the pages read no S9 row: a card is its S8 label, its S7 rank and its members' S6
  records and sources, and nothing says an assessment is missing (``landscape_view``); a
  blind card hides its S6 provisional scores and rationales until the viewer decides, every
  card of a blind batch shows no rank until a later batch supersedes it and the viewer has
  decided (F2, D56), and a
  probe's ideas are read in the active epoch once its idea has a passed S6 at its current
  version there, so a probe shows the same epoch's S6 as its in-cut neighbours.

S9 rows already stored are kept, unread. A local (sync-mode) S9 batch still in flight when
the worker restarts with S9 off is released by the restart, as any local batch is, and its
rows wait, unsent, until S9 is on again.

Left as they are: ``final.md`` and ``landscape_final_model`` still belong to an epoch's
identity (``epochs.current_components``), so changing either still makes a candidate, whose
regression gate then checks nothing for that change; "changed since your decision" compares
assessment ids, so with S9 off a new version of an opportunity already decided raises no such
note; and decisions recorded while S9 is off carry no assessment id, so turning S9 back on
shows every one of them as "changed since your decision".
"""
from src.config import get_settings


def final_enabled() -> bool:
    """True unless ``LANDSCAPE_FINAL_ENABLED`` is false."""
    return get_settings().landscape_final_enabled is not False
