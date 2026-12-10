"""The S6 specialist panel (spec §7.7 step 8, D12)."""
import re
from pathlib import Path

from src.landscaping import panel
from src.services.blackbird_rubric import RUBRIC_PATH, parse_rubric, render_stage_bar_markdown

_ANSWER_BLOCK = re.compile(r"^```\n(.*?)^```$", re.M | re.S)


def test_compose_persona_fills_the_stage_bar_from_the_landscaping_file():
    for domain in panel.PANEL_CHEMISTRY:
        source = (Path("prompts/landscaping/specialists") / f"{domain}.md").read_text(encoding="utf-8")
        assert source.count("{stage_bar}") == 1, domain
        composed = panel.compose_persona(domain)
        assert composed == source.replace("{stage_bar}", render_stage_bar_markdown(domain)), domain
        assert "{stage_bar}" not in composed, domain


def test_compose_persona_takes_the_stage_bar_of_the_rubric_it_is_given(tmp_path):
    other = tmp_path / "rubric.toml"
    text = RUBRIC_PATH.read_text(encoding="utf-8")
    marker = "Adequate here is PI credibility"
    assert text.count(marker) == 1
    other.write_text(text.replace(marker, "An invented talent bar; PI credibility"), encoding="utf-8")
    assert "An invented talent bar" in panel.compose_persona("talent", parse_rubric(other))
    assert "An invented talent bar" not in panel.compose_persona("talent")


def test_personas_keep_the_answer_format_the_hub_personas_define():
    """The consult parser reads one answer shape (src/agent/specialists.py). The landscaping
    personas are reworded copies of the hub's, and their JSON answer block must stay the
    hub's, or a consult would be asked for a shape the parser does not read."""
    from src.agent.specialists import SPECIALIST_DOMAINS, persona_path

    assert set(panel.PANEL_CHEMISTRY) == set(SPECIALIST_DOMAINS)
    for domain in panel.PANEL_CHEMISTRY:
        hub = _ANSWER_BLOCK.findall(persona_path(domain).read_text(encoding="utf-8"))
        ours = _ANSWER_BLOCK.findall(panel.persona_path(domain).read_text(encoding="utf-8"))
        assert len(hub) == 1 and '"verdict_signal"' in hub[0], domain
        assert ours == hub, domain


def test_panel_domains_by_idea_type():
    assert panel.panel_domains("biology") == panel.PANEL_BIOLOGY
    assert panel.panel_domains("chemistry") == panel.PANEL_CHEMISTRY
    assert "technologic" not in panel.PANEL_BIOLOGY
    assert set(panel.DOMAIN_QUESTIONS) == set(panel.PANEL_CHEMISTRY)


def test_consult_record_and_question():
    record = panel.consult_record(dossier="DOSSIER-TEXT", summary="SUMMARY-TEXT")
    assert "SUMMARY-TEXT" in record and "DOSSIER-TEXT" in record
    assert record.index("SUMMARY-TEXT") < record.index("DOSSIER-TEXT")
    assert not any(question in record for question in panel.DOMAIN_QUESTIONS.values())
    assert panel.consult_question("legal").endswith(panel.DOMAIN_QUESTIONS["legal"])
