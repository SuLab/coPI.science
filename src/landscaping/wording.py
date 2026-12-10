"""The wording rule of the Scripps landscaping deployment (Scripps spec §7 item 10): no text
the pipeline sends a model as instructions names the funder the pipeline was first built for,
its funding vehicles or its grant sizes.

Two sets of texts are checked, because a model call never reads the files on disk: a stage
runner takes its system prompt and personas from the snapshot stored on its epoch
(``epochs.epoch_inputs``).

* ``model_texts`` / ``violations``: what a NEW epoch would be built from, i.e. the prompt set
  on disk and the rubric the process loaded: each stage's system prompt (prompt file, criteria,
  rubric and extracts), each specialist persona with its stage bar, each panel question and
  each chat legend.
* ``epoch_texts`` / ``epoch_violations``: what an EXISTING epoch sends, from its stored inputs.
  An epoch written before the rule keeps its old texts for as long as it lives.

``tests/unit/landscaping/test_scripps_wording.py`` runs the first against the Scripps rubric;
``scripts/scripps_admin.py wording-check`` runs both in a deployed container; and with
``LANDSCAPE_WORDING_GUARD`` on, the worker gives no model work to an epoch that breaks the rule
(``worker._working_epochs``).

Not covered: text a model wrote earlier and the pipeline feeds back as data (an S6 summary in
a consult or a comparison, the regression set's stored items). Such text written under old
inputs can still name the funder until its epoch is retired.
"""
from __future__ import annotations

import re

from src.landscaping import panel
from src.landscaping.criteria import load_criteria
from src.landscaping.prompt_set import (
    _STAGE_FILES,
    JUDGING_FILES,
    load_blackbird_extracts,
    load_prompt_set,
    system_prompt,
)
from src.services.blackbird_rubric import load_rubric

#: The funder, its two arms and its funding vehicles. (The first institution's names are held
#: out of the same texts by tests/unit/landscaping/test_scripps_wording.py.)
FUNDER_TERMS = re.compile(
    # SAFE (the investment note) only in capitals: "safe" is an ordinary word. "incubation"
    # is the funder's word for its stage and its grant; the stored recommendation value
    # ``route-to-incubation`` is the one use that stays.
    r"blackbird|\bBBL\b|bioventures|MSA/IPA|pre-seed|(?-i:\bSAFE\b)"
    r"|(?<!route-to-)incubat",
    re.IGNORECASE,
)
#: A money amount, with or without the dollar sign ("$250", "100K–300K", "$1M"): the prompts
#: state no grant size and no cost.
DOLLAR_AMOUNT = re.compile(r"\$\s?\d|\b\d+(?:\.\d+)?\s?[KM]\b")


def model_texts(rubric=None) -> dict[str, str]:
    """Every instruction text, by name, as built from the prompt set on disk and ``rubric`` (a
    parsed rubric; the process's loaded one when None). Raises what the loaders raise."""
    # Imported here: the chat record imports the read model, which imports the worker, which
    # imports this module.
    from src.services.landscape_chat_record import LEGENDS

    rubric = rubric if rubric is not None else load_rubric()
    prompt_set = load_prompt_set()
    extracts = load_blackbird_extracts(rubric)
    criteria = load_criteria()
    texts = {
        f"system prompt: {stage}": system_prompt(
            stage, ps=prompt_set, ex=extracts, criteria=criteria, rubric=rubric
        )
        for stage in _STAGE_FILES
    }
    for domain in panel.PANEL_CHEMISTRY:
        texts[f"persona: {domain}"] = panel.compose_persona(domain, rubric)
        texts[f"panel question: {domain}"] = panel.consult_question(domain)
    for document, legend in LEGENDS.items():
        texts[f"chat legend: {document}"] = legend
    return texts


def epoch_texts(inputs) -> dict[str, str]:
    """The instruction texts one epoch's stage runners send, by name: each judging stage's
    system prompt and each persona, from the epoch's stored inputs (an
    ``epochs.EpochInputs``). The chat prompt is no epoch input and is not included."""
    texts = {
        f"system prompt: {stage}": inputs.system(stage)
        for stage in _STAGE_FILES if _STAGE_FILES[stage] in JUDGING_FILES
    }
    for domain in panel.PANEL_CHEMISTRY:
        texts[f"persona: {domain}"] = inputs.persona(domain)
    return texts


def _violations(texts: dict[str, str]) -> list[str]:
    found = []
    for name, text in texts.items():
        for n, line in enumerate(text.splitlines(), start=1):
            if FUNDER_TERMS.search(line) or DOLLAR_AMOUNT.search(line):
                found.append(f"{name}: line {n}: {line.strip()}")
    return found


def violations(rubric=None) -> list[str]:
    """``"<text name>: line <n>: <line>"`` for every line of ``model_texts`` that names the
    funder or states a money amount; [] when the rule holds."""
    return _violations(model_texts(rubric))


def epoch_violations(inputs) -> list[str]:
    """``violations`` for ``epoch_texts(inputs)``: what an existing epoch would send."""
    return _violations(epoch_texts(inputs))
