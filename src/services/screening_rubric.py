"""Blackbird's weighted screening rubric (descended from Part C of
data/Blackbird_initial_priorities-criteria_v1.pdf).

The rubric CONTENT — weights, band thresholds, the 1-5 scale, scale anchors,
per-dimension evidence lists, gating criteria, red flags, the decision
heuristic — lives in one manually reviewable document,
``prompts/rubric/blackbird-rubric.toml`` (its header comment carries the
editing workflow; the consolidation design is
docs/plans/2026-08-27-rubric-v3-consolidation.md). This module loads that
document ONCE at import, fails fast with ``RubricError`` if it is invalid,
computes the weighted score and band from it, and renders the markdown section
the scouting hub's system prompt carries (the ``{rubric}`` placeholder in
prompts/roles/scout_hub/agent-system.md). Load-once is deliberate: one process
(and so one simulation run) scores against one rubric, and a half-saved edit
can never become a mid-run scoring incident — applying an edit is a restart,
verified by the version + content hash in the startup banner.

The ``<assessment_json>`` sidecar's JSON contract is NOT here: it lives in
prompts/roles/scout_hub/phase4-thread-reply.md, which is authoritative for the
sidecar's shape (this module and that file are kept in sync by
tests/unit/test_rubric_prompt_sync.py).

The score is computed here rather than taken from the model's own
``weighted_score`` field: six weights times six 1-5 scores is precisely the
arithmetic an LLM gets plausibly wrong, and the band it lands in decides whether
a proposal advances.

One scale, one set of band lines.

This module was renamed on 2026-12-10. The frozen rubric document's own comments still name
it by its earlier file name; that document is pinned by golden masters and is not edited.

Two failure modes matter enough to call out explicitly:

* NaN and +/-inf must never reach the same clamp as an ordinary out-of-range
  number. Python's min()/max() are order-dependent on NaN (every NaN
  comparison is False), so a naive numeric clamp scores NaN as a perfect 5.0 —
  and a malformed LLM verdict can produce NaN: ``json.loads`` accepts bare
  ``NaN``/``Infinity`` tokens by default. Non-finite values are therefore
  treated as unscorable (count as 0), the same as any other non-numeric value.
* The 2dp rounding of the return value is a display concern only. Rounding
  must never be what decides which side of a ``band()`` threshold a score
  lands on — see ``_round_for_band`` below.
"""

from __future__ import annotations

import hashlib
import logging
import math
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from src.config import get_settings
from src.services.bands import BANDS, band_for

logger = logging.getLogger(__name__)

# CWD-relative, the same convention src/agent/roles.py uses for PROMPTS_DIR:
# every process (uvicorn, the agent run, pytest) starts at the repo root, and
# prompts/ is bind-mounted into blackbird-app and agent. The worker now
# bind-mounts ./prompts too (read-only, for the review bot's
# review_feedback_analysis job, which reads prompt files as plain data through
# the dependency-free src/services/interview_transcript.py loader) but still
# never imports THIS module — verified by an import probe, not a grep, since
# a transitive import would be easy to miss. A pure document edit needs a
# restart of blackbird-app and agent, not an image rebuild; a document edit
# that changes the SHAPE this module parses needs both, together.
#
# The path is the `rubric_path` setting (RUBRIC_PATH), read once here. Its default is
# Blackbird's document; the Scripps landscaping stack names
# prompts/rubric/scripps-rubric.toml instead.
RUBRIC_PATH = Path(get_settings().rubric_path)

#: The heading of the rendered rubric section when the document's [meta] gives no `title`.
DEFAULT_RUBRIC_TITLE = "Blackbird's Screening Rubric"

# How many dimensions the document must define. Deliberate friction: adding or
# removing a dimension is a schema-level calibration change and must touch the
# validator and the characterization pin together, not slip in as a data edit.
_EXPECTED_DIMENSION_COUNT = 6

# The gating keys are structural, not editorial: they are the exact JSON keys
# of the `<assessment_json>` skeleton's `gating` object and of the
# `opportunity_assessments.gating` column, so the document may reword their
# titles/descriptions but must define exactly these three
# (tests/unit/test_rubric_prompt_sync.py holds the skeleton and this tuple
# together).
_REQUIRED_GATING_KEYS = (
    "life_sciences_domain", "credible_science", "translational_potential",
)


class RubricError(RuntimeError):
    """The rubric document is missing, unreadable, or fails validation.

    Raised at import time on purpose — a process that cannot read its rubric
    must not start, score, or render a prompt with a hole where the rubric
    belongs."""


@dataclass(frozen=True)
class RubricDimension:
    """One weighted scoring dimension.

    ``evidence`` is the dimension's evidence checklist (BBL's Target Rubric,
    folded into the dimension it scores). Items stay binary-phrased ("does
    evidence exist for X") on purpose. ``specialist`` names the consultable
    evaluation-panel domain that owns the dimension (None where no single
    domain does).
    """

    key: str
    weight: int
    title: str
    anchors: str
    evidence: tuple[str, ...] = ()
    specialist: str | None = None


@dataclass(frozen=True)
class StageBar:
    """One domain's "what is adequate at incubation stage", condensed from the
    clause named in ``source``. ``source`` is not decoration: it is what makes
    the condensation auditable and what
    tests/unit/test_stage_bars.py validates against the real keys."""

    domain: str
    source: str
    text: str


@dataclass(frozen=True)
class Rubric:
    """The parsed, validated rubric document."""

    version: str
    date: str
    source: str
    content_hash: str
    scale_min: int
    scale_max: int
    advance_min: float
    conditional_min: float
    banding_semantics: str
    banding_advisory_note: str
    pass_label: str
    banding_conditional_note: str
    intro: str
    gating: dict[str, dict[str, str]]
    dimensions: tuple[RubricDimension, ...]
    scoring_preamble: str
    red_flags_intro: str
    red_flags: tuple[str, ...]
    recommendation: str
    heuristic: str
    # Keyed by specialist domain (src/agent/specialists.py's SPECIALIST_DOMAINS).
    # The key set is deliberately NOT validated against that module here — this
    # one stays free of any src.agent import, the same way the panel roster
    # stays free of the rubric — so the two are held together by
    # tests/unit/test_stage_bars.py instead.
    stage_bars: dict[str, StageBar]
    # The single global sentence prepended to every domain bar. Its own
    # StageBar so it carries a `source` and stays as auditable as the rest.
    stage_bar_global: StageBar
    #: The heading of the rendered rubric section: the optional ``[meta].title``.
    #: ``repr=False`` keeps it out of the reprs tests/fixtures/rubric_views_frozen.txt
    #: pins, and ``compare=False`` out of ``__eq__``.
    title: str = field(default=DEFAULT_RUBRIC_TITLE, repr=False, compare=False)


def _require_str(value: object, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RubricError(f"rubric document: {where} must be a non-empty string")
    return value.strip()


def _require_number(value: object, where: str) -> float:
    # bool is an int subclass; `advance_min = true` must not parse as 1.0.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RubricError(f"rubric document: {where} must be a number")
    return float(value)


def _require_str_list(value: object, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise RubricError(f"rubric document: {where} must be a non-empty list of strings")
    return tuple(_require_str(item, f"{where}[{i}]") for i, item in enumerate(value))


def _parse_meta(data: dict) -> tuple[dict, str]:
    """The [meta] table and its validated version."""
    meta = data.get("meta")
    if not isinstance(meta, dict):
        raise RubricError("rubric document: missing [meta] table")
    version = _require_str(meta.get("version"), "[meta].version")
    if len(version) > 20:
        # opportunity_assessments.rubric_version is String(20) (alembic/versions/
        # 0030_specialist_consults_rubric_version.py). Never clip here or at the
        # write site to fit: silent truncation would let two distinct long
        # versions stamp identically, destroying pre/post-calibration
        # comparability. Fail fast instead.
        raise RubricError(
            "rubric document: [meta].version must be at most 20 characters "
            f"(opportunity_assessments.rubric_version is String(20)); got "
            f"{len(version)}: {version!r}"
        )
    return meta, version


def _parse_scale(data: dict) -> tuple[float, float]:
    """The [scale] table's integer min and max."""
    scale = data.get("scale")
    if not isinstance(scale, dict):
        raise RubricError("rubric document: missing [scale] table")
    scale_min = _require_number(scale.get("min"), "[scale].min")
    scale_max = _require_number(scale.get("max"), "[scale].max")
    if scale_min != int(scale_min) or scale_max != int(scale_max):
        raise RubricError("rubric document: [scale] min/max must be integers")
    if not scale_min < scale_max:
        raise RubricError("rubric document: [scale].min must be < [scale].max")
    return scale_min, scale_max


def _parse_banding(data: dict) -> tuple[dict, float, float]:
    """The [banding] table and its two grid-aligned thresholds."""
    banding = data.get("banding")
    if not isinstance(banding, dict):
        raise RubricError("rubric document: missing [banding] table")
    advance_min = _require_number(banding.get("advance_min"), "[banding].advance_min")
    conditional_min = _require_number(
        banding.get("conditional_min"), "[banding].conditional_min"
    )
    # band()'s decision lines. _round_for_band's up-only correction relies on
    # every threshold it is checked against sitting exactly on the 0.01 display
    # grid: round(raw, 2) moves a value by less than half a grid step, which can
    # never carry it past a grid-aligned point in the direction away from
    # ``raw`` — only toward it. An off-grid threshold breaks that guarantee
    # silently, so it is rejected here.
    for name, threshold in (
        ("[banding].advance_min", advance_min),
        ("[banding].conditional_min", conditional_min),
    ):
        if round(threshold, 2) != threshold:
            raise RubricError(
                f"rubric document: {name} = {threshold} is not on the "
                "0.01 grid — _round_for_band's correction only handles rounding "
                "crossing a threshold upward; see its docstring"
            )
    if not advance_min > conditional_min:
        raise RubricError(
            "rubric document: [banding].advance_min must be > conditional_min"
        )
    return banding, advance_min, conditional_min


def _parse_gating(data: dict) -> dict[str, dict[str, str]]:
    """The three structural [gating.*] tables."""
    gating_raw = data.get("gating")
    if not isinstance(gating_raw, dict):
        raise RubricError("rubric document: missing [gating] tables")
    gating: dict[str, dict[str, str]] = {}
    for key in _REQUIRED_GATING_KEYS:
        entry = gating_raw.get(key)
        if not isinstance(entry, dict):
            raise RubricError(f"rubric document: missing [gating.{key}] table")
        gating[key] = {
            "title": _require_str(entry.get("title"), f"[gating.{key}].title"),
            "description": _require_str(
                entry.get("description"), f"[gating.{key}].description"
            ),
        }
    unknown_gates = sorted(set(gating_raw) - set(_REQUIRED_GATING_KEYS))
    if unknown_gates:
        raise RubricError(
            "rubric document: unknown gating key(s) "
            f"{unknown_gates} — the three gating keys are structural (they are "
            "the sidecar's JSON keys) and cannot be added to by editing this file"
        )
    return gating


def _parse_dimensions(data: dict) -> list[RubricDimension]:
    """The [[dimension]] entries: count, per-entry shape, unique keys, weights summing to 100."""
    dims_raw = data.get("dimension")
    if not isinstance(dims_raw, list):
        raise RubricError("rubric document: missing [[dimension]] entries")
    if len(dims_raw) != _EXPECTED_DIMENSION_COUNT:
        raise RubricError(
            f"rubric document: expected exactly {_EXPECTED_DIMENSION_COUNT} "
            f"dimensions, found {len(dims_raw)}"
        )
    dimensions: list[RubricDimension] = []
    for i, entry in enumerate(dims_raw):
        if not isinstance(entry, dict):
            raise RubricError(f"rubric document: [[dimension]] #{i + 1} is not a table")
        key = _require_str(entry.get("key"), f"[[dimension]] #{i + 1}.key")
        # A positive int (bool is an int subclass, so `weight = true` must not
        # parse as 1).
        weight = entry.get("weight")
        if isinstance(weight, bool) or not isinstance(weight, int) or weight <= 0:
            raise RubricError(
                f"rubric document: [[dimension]] {key!r}.weight must be a "
                "positive integer"
            )
        specialist_raw = entry.get("specialist")
        specialist = (
            _require_str(specialist_raw, f"[[dimension]] {key!r}.specialist")
            if specialist_raw is not None
            else None
        )
        # `evidence` is optional (four of the six dimensions have none), but a
        # PRESENT list must be non-empty strings — an empty evidence list is a
        # deleted checklist wearing the key.
        evidence_raw = entry.get("evidence")
        evidence: tuple[str, ...] = ()
        if evidence_raw is not None:
            evidence = _require_str_list(
                evidence_raw, f"[[dimension]] {key!r}.evidence"
            )
        dimensions.append(RubricDimension(
            key=key,
            weight=weight,
            title=_require_str(entry.get("title"), f"[[dimension]] {key!r}.title"),
            anchors=_require_str(entry.get("anchors"), f"[[dimension]] {key!r}.anchors"),
            evidence=evidence,
            specialist=specialist,
        ))
    keys = [d.key for d in dimensions]
    if len(set(keys)) != len(keys):
        duplicates = sorted({k for k in keys if keys.count(k) > 1})
        raise RubricError(f"rubric document: duplicate dimension key(s): {duplicates}")
    # Weights sum to 100 — a weighted mean whose denominator is not 100 is
    # still computable, but it is no longer on the 1-5 dimension scale the band
    # lines are expressed in.
    total_weight = sum(d.weight for d in dimensions)
    if total_weight != 100:
        raise RubricError(
            "rubric document: dimension weight values must sum to 100, "
            f"found {total_weight}"
        )
    return dimensions


def _parse_stage_bars(
    data: dict, dimensions: list[RubricDimension], gating: dict[str, dict[str, str]]
) -> tuple[StageBar, dict[str, StageBar]]:
    """The global stage bar and the per-domain bars, each `source` checked against the document's own keys."""
    # Per-domain stage bars. `source` names the clause each bar condenses and is
    # validated against the document's OWN keys — the point of the field is that
    # a reviewer can check the condensation against the original, and a source
    # naming nothing means the bar has drifted from the text it claims to quote.
    # `red_flags` and `scoring_preamble` are the two non-keyed sections a bar may
    # legitimately quote (both carry incubation-stage policy that belongs to no
    # single dimension).
    valid_sources = (
        {d.key for d in dimensions} | set(gating) | {"red_flags", "scoring_preamble"}
    )
    global_raw = data.get("stage_bar_global")
    if not isinstance(global_raw, dict):
        raise RubricError("rubric document: missing [stage_bar_global] table")
    global_source = _require_str(global_raw.get("source"), "[stage_bar_global].source")
    for named in (part.strip() for part in global_source.split(",")):
        if named not in valid_sources:
            raise RubricError(
                f"rubric document: stage_bar_global names unknown source {named!r}"
            )
    stage_bar_global = StageBar(
        domain="*",
        source=global_source,
        text=_require_str(global_raw.get("text"), "[stage_bar_global].text"),
    )
    stage_bars_raw = data.get("stage_bar")
    if not isinstance(stage_bars_raw, dict):
        raise RubricError("rubric document: missing [stage_bar.*] tables")
    stage_bars: dict[str, StageBar] = {}
    for domain, entry in stage_bars_raw.items():
        if not isinstance(entry, dict):
            raise RubricError(f"rubric document: [stage_bar.{domain}] is not a table")
        source = _require_str(entry.get("source"), f"[stage_bar.{domain}].source")
        for named in (part.strip() for part in source.split(",")):
            if named not in valid_sources:
                raise RubricError(
                    f"rubric document: stage_bar.{domain} names unknown source "
                    f"{named!r} — a bar's `source` must name a dimension key, a "
                    "gating key, `red_flags` or `scoring_preamble`, so the "
                    f"condensation stays checkable ({sorted(valid_sources)})"
                )
        stage_bars[domain] = StageBar(
            domain=domain,
            source=source,
            text=_require_str(entry.get("text"), f"[stage_bar.{domain}].text"),
        )
    return stage_bar_global, stage_bars


def _read_rubric_bytes(path: Path) -> bytes:
    """The rubric file's bytes; ``RubricError`` when unreadable."""
    try:
        return path.read_bytes()
    except OSError as exc:
        raise RubricError(f"rubric document unreadable at {path}: {exc}") from exc


def parse_rubric(path: Path) -> Rubric:
    """Parse and validate a rubric document. Raises ``RubricError`` on any
    defect — the caller (module import, below) deliberately does not catch it.

    Public so the validator is testable against scratch files without
    monkeypatching the module-level singleton.
    """
    return parse_rubric_bytes(_read_rubric_bytes(path), str(path))


def parse_rubric_bytes(raw_bytes: bytes, source: str) -> Rubric:
    """Parse and validate rubric document bytes; ``source`` names them in errors.
    ``parse_rubric`` reads the file and delegates here."""
    path = source
    try:
        data = tomllib.loads(raw_bytes.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise RubricError(f"rubric document is not valid TOML ({path}): {exc}") from exc

    meta, version = _parse_meta(data)
    scale_min, scale_max = _parse_scale(data)
    banding, advance_min, conditional_min = _parse_banding(data)
    gating = _parse_gating(data)
    dimensions = _parse_dimensions(data)

    def _section_text(table_name: str, field: str = "text") -> str:
        table = data.get(table_name)
        if not isinstance(table, dict):
            raise RubricError(f"rubric document: missing [{table_name}] table")
        return _require_str(table.get(field), f"[{table_name}].{field}")

    red_flags_table = data.get("red_flags")
    if not isinstance(red_flags_table, dict):
        raise RubricError("rubric document: missing [red_flags] table")

    stage_bar_global, stage_bars = _parse_stage_bars(data, dimensions, gating)

    return Rubric(
        version=version,
        date=_require_str(meta.get("date"), "[meta].date"),
        source=_require_str(meta.get("source"), "[meta].source"),
        content_hash=hashlib.sha256(raw_bytes).hexdigest()[:12],
        scale_min=int(scale_min),
        scale_max=int(scale_max),
        advance_min=advance_min,
        conditional_min=conditional_min,
        banding_semantics=_require_str(
            banding.get("semantics"), "[banding].semantics"
        ),
        banding_advisory_note=_require_str(
            banding.get("advisory_note"), "[banding].advisory_note"
        ),
        pass_label=_require_str(banding.get("pass_label"), "[banding].pass_label"),
        banding_conditional_note=_require_str(
            banding.get("conditional_note"), "[banding].conditional_note"
        ),
        intro=_section_text("intro"),
        gating=gating,
        dimensions=tuple(dimensions),
        scoring_preamble=_section_text("scoring", "preamble"),
        red_flags_intro=_require_str(red_flags_table.get("intro"), "[red_flags].intro"),
        red_flags=_require_str_list(red_flags_table.get("items"), "[red_flags].items"),
        recommendation=_section_text("recommendation"),
        heuristic=_section_text("heuristic"),
        stage_bars=stage_bars,
        stage_bar_global=stage_bar_global,
        title=(
            _require_str(meta["title"], "[meta].title")
            if "title" in meta else DEFAULT_RUBRIC_TITLE
        ),
    )


# Loaded ONCE, at import, failing fast — see the module docstring for why
# load-once beats live reload here.
_RUBRIC_BYTES = _read_rubric_bytes(RUBRIC_PATH)
_RUBRIC = parse_rubric_bytes(_RUBRIC_BYTES, str(RUBRIC_PATH))


def loaded_rubric_bytes() -> bytes:
    """The exact bytes the import-time rubric was parsed from (AP-7 capture)."""
    return _RUBRIC_BYTES


def load_rubric() -> Rubric:
    """The parsed rubric document (the import-time singleton)."""
    return _RUBRIC


# Percentage weights, from the document. Sums to 100 (validated above) and
# iterates in the document's display order.
RUBRIC_WEIGHTS: dict[str, int] = {d.key: d.weight for d in _RUBRIC.dimensions}

# Display metadata for the pages that render scores: the thresholds and the
# decline-vocabulary label. band()'s RETURN VALUE stays the stable stored
# vocabulary ("advance"/"conditional"/"pass") — pass_label is presentation
# only and must never be written to the database.
BANDING: dict[str, object] = {
    "advance_min": _RUBRIC.advance_min,
    "conditional_min": _RUBRIC.conditional_min,
    "pass_label": _RUBRIC.pass_label,
}

RUBRIC_VERSION: str = _RUBRIC.version
RUBRIC_CONTENT_HASH: str = _RUBRIC.content_hash

_MIN_SCORE = _RUBRIC.scale_min
_MAX_SCORE = _RUBRIC.scale_max
_TOTAL_WEIGHT = sum(RUBRIC_WEIGHTS.values())

# band()'s decision lines, in ascending order, mirrored here so the display
# rounding in weighted_score() can be checked against them. Grid-alignment is
# validated by parse_rubric.
_BAND_THRESHOLDS = tuple(sorted(getattr(_RUBRIC, b.threshold_key) for b in BANDS if b.threshold_key))


def weighted_score(scores: dict[str, object] | None) -> float:
    """Weighted mean of the six dimensions, on the same 1-5 scale.

    A dimension that is missing, not a number, or not finite (NaN, +inf,
    -inf) counts as 0 — an unscored dimension must drag the total down, never
    be quietly excluded from the denominator, or a verdict that skipped its
    weakest dimensions would outscore one that answered honestly.

    Keys are matched case- and whitespace-insensitively: a verdict spelling a
    dimension ``"Team_Executability"`` instead of ``"team_executability"``
    must still hit its rubric weight rather than being silently treated as
    missing (and thus scored 0) purely because of casing (Finding A5).
    """
    if not scores:
        return 0.0
    # Normalize once. If two differently-cased keys collapse to the same
    # canonical name (e.g. both "team_executability" and "Team_Executability"
    # present), the later one in iteration order wins — an unlikely input, but
    # a deterministic pick beats an arbitrary dict-merge accident.
    normalized = {
        key.strip().lower(): value for key, value in scores.items() if isinstance(key, str)
    }
    total = 0.0
    clamped: dict[str, float] = {}
    for key, weight in RUBRIC_WEIGHTS.items():
        raw = normalized.get(key)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            continue
        value = float(raw)
        if not math.isfinite(value):
            # NaN and +/-inf are unscorable, not "off the scale" — without
            # this explicit check they would sail past the isinstance guard
            # above (isinstance(float("nan"), float) is True) and into the
            # min()/max() clamp below, where NaN comparisons are always False
            # and silently produce a perfect 5.0.
            continue
        if not _MIN_SCORE <= value <= _MAX_SCORE:
            clamped[key] = value
        total += max(_MIN_SCORE, min(_MAX_SCORE, value)) * weight

    if clamped:
        # Same policy as `unmatched` below: diagnosable, not fatal. The clamp
        # keeps an out-of-contract number from poisoning the mean, but it also
        # means the STORED score no longer equals the score that was counted —
        # run ee419dd3 stored three explicit 0s on the 1-5 scale that were
        # silently counted as 1s, and an audit averaging the stored JSONB got
        # per-dimension means that matched nothing the computation ever saw.
        # (NaN/inf take the unscorable branch above, which counts as 0, and
        # are deliberately not reported as clamped — they were not.)
        logger.warning(
            "weighted_score: score(s) outside the %s-%s scale were clamped "
            "into range: %s", _MIN_SCORE, _MAX_SCORE, clamped,
        )

    unmatched = sorted(set(normalized) - RUBRIC_WEIGHTS.keys())
    if unmatched:
        # Diagnosable, not fatal: each unmatched key already counts as 0 via
        # the .get(key) miss above (or was never a rubric key to begin with).
        # This just makes a malformed/misspelled verdict findable instead of
        # a silently low score.
        logger.warning(
            "weighted_score: verdict has key(s) not in the six rubric "
            "dimensions, scored as unset: %s", unmatched,
        )
    return _round_for_band(total / _TOTAL_WEIGHT, _BAND_THRESHOLDS)


def _round_for_band(
    raw: float, thresholds: tuple[float, ...] = _BAND_THRESHOLDS
) -> float:
    """Round ``raw`` to 2dp without letting the rounding cross a band()
    threshold.

    round(3.395, 2) == 3.4: a true mean of 3.395 is < 3.4 and must band as
    "conditional", but the naively-rounded display value of 3.4 would band as
    "advance". Rounding is for display; which band a score falls in must be
    decided from the true value. If naive rounding would move the value to
    the other side of a threshold from where the true value sits, round
    toward the true value's side instead — still to 2dp, just not to the
    nearest one.

    Only one direction is handled: naive rounding pushing ``raw`` UP across a
    threshold it was truly below (the floor correction). The opposite
    correction (``raw`` truly at/above a threshold, naive rounding pushing it
    below) can only happen if a threshold is off the 0.01 grid — rejected by
    parse_rubric at import — so it is not implemented here; adding an
    unreachable branch "just in case" would be dead code with no test able
    to prove it correct.
    """
    rounded = round(raw, 2)
    for threshold in thresholds:
        if raw < threshold <= rounded:
            return round(math.floor(raw * 100) / 100, 2)
    return rounded


def band(score: float) -> str:
    """Banding: >=advance_min advance, conditional_min-… conditional, below
    that pass.

    'pass' here means pass ON the deal (decline), matching the PDF's vocabulary —
    not 'passing' the screen. The returned value is the stable stored vocabulary;
    the display label for the decline band is ``BANDING["pass_label"]``.
    """
    return band_for(score, {"advance_min": _RUBRIC.advance_min, "conditional_min": _RUBRIC.conditional_min})


def _format_threshold(value: float) -> str:
    """A threshold for prose: 2dp with a bare trailing zero dropped —
    4.0 -> "4.0", 3.9 -> "3.9", 3.25 -> "3.25"."""
    text = f"{value:.2f}"
    return text[:-1] if text.endswith("0") else text


def render_stage_bar_markdown(domain: str, rubric: Rubric | None = None) -> str:
    """The stage-bar section a specialist persona carries, from ``rubric`` (the loaded
    document when None).

    Fills the ``{stage_bar}`` placeholder in prompts/specialists/<domain>.md,
    exactly as ``render_rubric_markdown`` fills ``{rubric}`` for the hub — so
    the bar a specialist judges against and the anchors the hub scores against
    cannot drift apart. Raises for an unknown domain rather than rendering
    nothing: a silently bar-less persona is the defect this function exists to
    end.
    """
    r = rubric if rubric is not None else _RUBRIC
    bar = r.stage_bars.get(domain)
    if bar is None:
        raise RubricError(f"rubric document: no stage_bar for domain {domain!r}")
    return "\n".join([
        "## The bar at this stage",
        "",
        r.stage_bar_global.text,
        "",
        bar.text,
        "",
        f"(Source: {bar.source}, rubric {r.version} / "
        f"{r.content_hash[:12]}.)",
    ])


def render_rubric_markdown(rubric: Rubric | None = None) -> str:
    """The markdown rubric section the scouting hub's system prompt carries, from
    ``rubric`` (the loaded document when None). Its heading is the document's
    ``[meta].title``, ``DEFAULT_RUBRIC_TITLE`` when it gives none.

    Fills the ``{rubric}`` placeholder in prompts/roles/scout_hub/
    agent-system.md (see Agent._compose_system_prompt). Every number in the
    output — weights, thresholds, the scale — comes from the document, so the
    prompt the hub reads and the score this module computes can never drift
    apart.

    Dimensions with an ``evidence`` list get their own bullet block after the
    table — the evidence checklist, rendered under the dimension it scores.
    """
    r = rubric if rubric is not None else _RUBRIC
    lines: list[str] = [
        f"## {r.title}",
        "",
        r.intro,
        "",
        '### 1. Gating criteria (pass/fail — a "no" blocks or heavily discounts)',
    ]
    for gate in r.gating.values():
        lines.append(f"- **{gate['title']}** — {gate['description']}")
    lines += [
        "",
        f"### 2. Weighted scoring dimensions (score each {r.scale_min}–{r.scale_max}; "
        f"{r.scale_max} = strongly meets the bar)",
        r.scoring_preamble,
        "",
        "| # | Dimension | What to look for | Weight |",
        "|---|---|---|---|",
    ]
    for i, dim in enumerate(r.dimensions, start=1):
        lines.append(f"| {i} | {dim.title} | {dim.anchors} | {dim.weight}% |")
    for dim in r.dimensions:
        if not dim.evidence:
            continue
        lines += [
            "",
            f"**Evidence to look for — {dim.title}** (ask whether evidence exists, "
            "internal and/or public, for each):",
        ]
        lines += [f"- {item}" for item in dim.evidence]
    conditional_upper = _format_threshold(r.advance_min - 0.1)
    lines += [
        "",
        f"**Banding:** ≥{_format_threshold(r.advance_min)} → advance/recommend; "
        f"{_format_threshold(r.conditional_min)}–{conditional_upper} → conditional "
        f"({r.banding_conditional_note}); <{_format_threshold(r.conditional_min)} → "
        f"pass. What each band commits someone to: {r.banding_semantics}.",
        "",
        "The score itself is computed for you from your dimension scores and the "
        "weights — do not compute it.",
        "",
        r.banding_advisory_note,
        "",
        "### 3. Red flags (disqualifier-grade only)",
        r.red_flags_intro,
    ]
    lines += [f"- {item}" for item in r.red_flags]
    lines += [
        "",
        "### 4. Structured recommendation",
        r.recommendation,
        "",
        "### One-line decision heuristic",
        r.heuristic,
    ]
    return "\n".join(lines)
