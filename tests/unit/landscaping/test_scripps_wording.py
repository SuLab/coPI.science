"""No Hopkins words where the model or a reviewer reads landscaping text (Scripps spec §6.2),
and no funder wording where the model reads (§7 item 10)."""
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.landscaping.stages import final, triage
from src.services.landscape_chat_record import DOC_VERDICT, LEGENDS
from src.web.help_pages import HELP_PAGES

ROOT = Path(__file__).resolve().parents[3]
HOPKINS = re.compile(r"hopkins|\bjhu\b|baltimore", re.IGNORECASE)


def _scanned() -> list[Path]:
    files = [p for p in (ROOT / "src/landscaping").rglob("*.py")
             if p != ROOT / "src/landscaping/sources/jhtv.py"]
    files += [ROOT / "src/services/landscape_chat_record.py",
              ROOT / "src/services/landscape_view.py",
              ROOT / "templates/help/pages/landscape.html",
              ROOT / "templates/help/tutorials/manager/11-landscape.html",
              ROOT / "templates/help/tutorials/reviewer/09-landscape.html",
              ROOT / "docs/specs/2026-11-20-landscaping-prompts.md"]
    files += sorted((ROOT / "templates/landscape").glob("*.html"))
    files += sorted((ROOT / "templates/workspace").glob("landscape*.html"))
    return files


def test_no_hopkins_words_in_landscaping_text():
    hits = [f"{p.relative_to(ROOT)}:{n}: {line.strip()}"
            for p in _scanned()
            for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
            if HOPKINS.search(line)]
    assert len(_scanned()) > 70   # 77 files on 2026-11-20
    assert not hits, "\n".join(hits)


def test_glossary_opportunity_entry_names_scripps():
    text = (ROOT / "templates/help/pages/glossary.html").read_text(encoding="utf-8")
    entry = text.split('id="term-opportunity"', 1)[1].split("</dd>", 1)[0]
    assert "Scripps Research" in entry and not HOPKINS.search(entry)


def test_help_registry_landscape_summary():
    summary = next(p.summary for p in HELP_PAGES if p.slug == "landscape")
    assert "Scripps Research" in summary and not HOPKINS.search(summary)


def test_model_visible_labels():
    dossier = triage.triage_dossier({"idea_type": "biology", "jhu_group_count": 2}, {}, [])
    assert "- Independent Scripps Research groups: 2" in dossier
    facts = final._idea_facts(SimpleNamespace(
        idea_type="biology", targets=None, direction=None, agent=None, disease=None,
        modality_variants=None, stage=None, evidence_grade=None, jhu_group_count=3,
        outside_group_count=None, evidence_summary=None, data_flags=None))
    assert facts["scripps_group_count"] == 3 and "jhu_group_count" not in facts
    assert "Scripps Research labs" in LEGENDS[DOC_VERDICT]


# --- no funder wording where the model reads (Scripps spec §7 item 10) -------------------------

SCRIPPS_RUBRIC = ROOT / "prompts/rubric/scripps-rubric.toml"
# Named literally, not through RUBRIC_PATH: these tests compare the two documents whatever
# rubric the test process loaded.
BLACKBIRD_RUBRIC = ROOT / "prompts/rubric/blackbird-rubric.toml"
_EXPECTED_TEXTS = 10 + 8 + 8 + 6   # stage prompts, personas, panel questions, chat legends


def _scripps_rubric():
    from src.services.blackbird_rubric import parse_rubric
    return parse_rubric(SCRIPPS_RUBRIC)


def test_no_text_a_model_reads_names_the_funder_or_a_dollar_amount():
    from src.landscaping import wording

    texts = wording.model_texts(_scripps_rubric())
    assert len(texts) == _EXPECTED_TEXTS, sorted(texts)
    assert wording.violations(_scripps_rubric()) == []
    hopkins = [name for name, text in texts.items() if HOPKINS.search(text)]
    assert not hopkins, hopkins


def test_the_wording_rule_fails_on_the_rubric_it_replaces():
    """The check must bite: with the default rubric (a stack started without RUBRIC_PATH) it
    reports the funder's name, its grant sizes and its deal history, in the prompts that
    carry the rubric and in the budget persona's stage bar."""
    from src.landscaping import wording
    from src.services.blackbird_rubric import parse_rubric

    found = wording.violations(parse_rubric(BLACKBIRD_RUBRIC))
    assert any(line.startswith("system prompt: triage:") and "$100K" in line for line in found)
    assert any(line.startswith("system prompt: deep:") and "Blackbird" in line for line in found)
    assert any(line.startswith("persona: budget:") and "$100K" in line for line in found)
    assert not any(line.startswith(("system prompt: screen:", "panel question:", "chat legend:"))
                   for line in found), found


@pytest.mark.parametrize("text", [
    "Fit to Blackbird's capital", "BBL's actual rejections", "a $250K grant", "costs $ 3 million",
    "Blackbird BioVentures", "an incubation grant", "via MSA/IPA", "a pre-seed round",
    "a SAFE note", "Screen at the incubation grain", "an incubated program",
    "a 100K–300K grant", "about 250K", "up to 1.5M", "a 5 M round",
])
def test_the_wording_rule_matches_each_kind_of_funder_term(text):
    from src.landscaping import wording
    assert wording.FUNDER_TERMS.search(text) or wording.DOLLAR_AMOUNT.search(text)


@pytest.mark.parametrize("text", [
    "a safe and tolerable dose", "route-to-incubation", "the early-stage grain",
    "grants, publications, patents", "{criteria_scope}", "at most 200 characters",
    "score each 1–5", "IC50 of 5 nM", "the M phase", "vitamin K antagonists",
    "`advance`/`conditional`/`pass`/`route-to-incubation`",
])
def test_the_wording_rule_leaves_ordinary_text_alone(text):
    from src.landscaping import wording
    assert not wording.FUNDER_TERMS.search(text) and not wording.DOLLAR_AMOUNT.search(text)


def test_no_landscaping_prompt_file_names_the_funder():
    from src.landscaping import wording

    files = sorted(p for p in (ROOT / "prompts/landscaping").rglob("*") if p.is_file())
    assert len(files) >= 22, len(files)   # 13 set files, set.toml and 8 personas on 2026-12-10
    hits = [f"{p.relative_to(ROOT)}:{n}: {line.strip()}"
            for p in files
            for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
            if wording.FUNDER_TERMS.search(line) or wording.DOLLAR_AMOUNT.search(line)
            or HOPKINS.search(line)]
    assert not hits, "\n".join(hits)


def test_scripps_rubric_is_the_other_rubric_with_only_the_wording_changed():
    """Same structure, so stored rows and the code that reads them are unaffected: keys,
    weights, scale, thresholds, gate keys and titles, evidence lists and stage-bar domains."""
    from src.services.blackbird_rubric import DEFAULT_RUBRIC_TITLE, parse_rubric

    ours, theirs = _scripps_rubric(), parse_rubric(BLACKBIRD_RUBRIC)
    assert ours.version == "scripps-1.0.0" != theirs.version
    assert ours.title == "Screening Rubric" and theirs.title == DEFAULT_RUBRIC_TITLE
    assert [(d.key, d.weight, d.title, d.evidence, d.specialist) for d in ours.dimensions] == \
        [(d.key, d.weight, d.title, d.evidence, d.specialist) for d in theirs.dimensions]
    assert (ours.scale_min, ours.scale_max, ours.advance_min, ours.conditional_min, ours.pass_label) == \
        (theirs.scale_min, theirs.scale_max, theirs.advance_min, theirs.conditional_min, theirs.pass_label)
    assert {k: v["title"] for k, v in ours.gating.items()} == \
        {k: v["title"] for k, v in theirs.gating.items()}
    assert set(ours.stage_bars) == set(theirs.stage_bars)
    assert {b.source for b in ours.stage_bars.values()} == {b.source for b in theirs.stage_bars.values()}
    # The global bar is still the scoring preamble's first sentence.
    assert ours.scoring_preamble.replace("\n", " ").startswith(ours.stage_bar_global.text)


def test_rendered_scripps_rubric_carries_its_own_heading():
    from src.services.blackbird_rubric import parse_rubric, render_rubric_markdown

    assert render_rubric_markdown(_scripps_rubric()).splitlines()[0] == "## Screening Rubric"
    assert render_rubric_markdown(parse_rubric(BLACKBIRD_RUBRIC)).splitlines()[0] == \
        "## Blackbird's Screening Rubric"


def test_scripps_stack_loads_the_scripps_rubric_in_both_services():
    """docker-compose.scripps.yml sets RUBRIC_PATH itself, so no env file can leave it out."""
    import yaml

    services = yaml.safe_load((ROOT / "docker-compose.scripps.yml").read_text(encoding="utf-8"))["services"]
    for name in ("scripps-app", "landscape-worker"):
        assert services[name]["environment"]["RUBRIC_PATH"] == "prompts/rubric/scripps-rubric.toml", name
    assert SCRIPPS_RUBRIC.is_file()
    # ... and its worker gives no model work to an epoch stored with the old wording.
    assert services["landscape-worker"]["environment"]["LANDSCAPE_WORDING_GUARD"] == "true"
    from src.config import Settings
    assert Settings(_env_file=None).landscape_wording_guard is False
    assert Settings(_env_file=None, landscape_wording_guard="true").landscape_wording_guard is True


def test_rubric_path_setting_selects_the_document():
    from src.config import Settings

    assert Settings(_env_file=None).rubric_path == "prompts/rubric/blackbird-rubric.toml"
    assert Settings(_env_file=None, rubric_path="x.toml").rubric_path == "x.toml"


# Hub lines that are not, verbatim, in the landscaping copy made from them. The copies are
# meant to differ from the frozen hub text only where the funder was named, so a change here
# is a rewording to review against the hub file, not a number to bump without reading.
_REWORDED_HUB_LINES = {
    "specialists/budget.md": 9, "specialists/scientific.md": 2, "specialists/legal.md": 2,
    "specialists/chemistry.md": 1, "specialists/clinical.md": 1, "specialists/commercial.md": 1,
    "specialists/talent.md": 1, "specialists/technologic.md": 1,
}


@pytest.mark.parametrize(("name", "reworded"), sorted(_REWORDED_HUB_LINES.items()))
def test_a_persona_differs_from_the_hub_persona_only_in_the_reworded_lines(name, reworded):
    hub = (ROOT / "prompts" / name).read_text(encoding="utf-8").splitlines()
    ours = set((ROOT / "prompts/landscaping" / name).read_text(encoding="utf-8").splitlines())
    missing = [line for line in hub if line not in ours]
    assert len(missing) == reworded, missing
    # Every hub line that names the funder is among the reworded ones.
    assert [line for line in hub if "Blackbird" in line and line in ours] == []


def test_the_extract_copies_keep_the_hub_text_but_for_the_reworded_lines():
    """standards.md, practice.md and contract.md against the hub files they were cut from:
    apart from a counted few reworded lines (read on 2026-12-10, each one a line that named
    the funder, a funding vehicle or a grant size), every line is still the hub's, in the
    hub's order."""
    import difflib

    agent = (ROOT / "prompts/roles/scout_hub/agent-system.md").read_text(encoding="utf-8")
    phase4 = (ROOT / "prompts/roles/scout_hub/phase4-thread-reply.md").read_text(encoding="utf-8")
    expected = {"standards.md": (agent, 13), "practice.md": (agent, 5), "contract.md": (phase4, 19)}
    for name, (hub, reworded) in expected.items():
        ours = [line for line in
                (ROOT / "prompts/landscaping" / name).read_text(encoding="utf-8").splitlines()
                if line.strip() and line != "{rubric}"]
        assert len(ours) > 2 * reworded or name == "practice.md", name
        new = [line for line in ours if line not in hub]
        assert len(new) == reworded, (name, new)
        kept = [line for line in ours if line in hub]
        matcher = difflib.SequenceMatcher(a=hub.splitlines(), b=kept, autojunk=False)
        in_order = sum(block.size for block in matcher.get_matching_blocks())
        assert in_order >= len(kept) - reworded, (name, in_order, len(kept))
