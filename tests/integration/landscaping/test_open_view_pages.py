"""The open view end to end (src/web/open_view.py): with ``LANDSCAPE_OPEN_VIEW`` on, a visitor
with no session reads the Landscape list and an opportunity's page with no form that writes,
nothing else opens, nothing can be written, and there is no sign-in; with it off, nothing
changes."""
import re
import uuid

import pytest
from sqlalchemy import func, select

from src.config import get_settings
from src.models import USER_ROLE_MANAGER
from src.models.landscape import (
    LandscapeDecision,
    LandscapeDeep,
    LandscapeEpoch,
    LandscapeIdea,
    LandscapeIdeaAlias,
    LandscapeOpportunity,
    LandscapeOpportunityVersion,
    LandscapeRanking,
)
from src.web.open_view import OPEN_LANDING
from tests import factories
from tests.integration.test_manager_access import auth_headers
from tests.integration.test_rendered_page_gate import seed_landscape_opportunity

pytestmark = pytest.mark.integration

_LIST = "/workspace/landscape"
_POST_FORM = re.compile(r'<form[^>]*method="post"', re.IGNORECASE)


@pytest.fixture
def open_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "landscape_open_view", True)


async def _anon(client, path):
    return await client.get(path, follow_redirects=False)


async def test_visitor_reads_the_list_read_only(client, db_session, open_on):
    await seed_landscape_opportunity(db_session)
    response = await _anon(client, OPEN_LANDING)
    assert response.status_code == 200
    page = response.text
    assert "A gate headline" in page
    assert not _POST_FORM.search(page)
    assert "Read-only view" in page and "Sign out" not in page
    assert "workspace/landscape/pipeline" not in page
    assert 'href="/workspace/pis"' not in page and 'href="/settings"' not in page


async def test_visitor_reads_an_opportunity_read_only(client, db_session, open_on):
    opportunity_id = await seed_landscape_opportunity(db_session)
    response = await _anon(client, f"{_LIST}/{opportunity_id}")
    assert response.status_code == 200
    page = response.text
    assert "A gate headline" in page
    assert not _POST_FORM.search(page)
    assert "Your decision and review" not in page and "landscape-human-review" not in page


async def test_head_is_served_too(client, db_session, open_on):
    await seed_landscape_opportunity(db_session)
    assert (await client.head(_LIST, follow_redirects=False)).status_code == 200


@pytest.mark.parametrize("path", [
    f"{_LIST}/pipeline", "/workspace", "/workspace/pis", "/workspace/assessments",
    "/settings", "/admin/users", "/profile",
])
async def test_nothing_else_opens(client, db_session, open_on, path):
    response = await _anon(client, path)
    assert response.status_code == 302
    assert response.headers["location"].startswith("/login")


async def test_sign_in_is_off(client, open_on):
    for path in ("/", "/login", "/login?next=/workspace/pis"):
        response = await _anon(client, path)
        assert response.status_code == 302 and response.headers["location"] == OPEN_LANDING, path
    for path in ("/login/start", "/auth/callback?code=x&state=y", "/auth/microsoft/start",
                 "/auth/microsoft/callback?code=x&state=y"):
        assert (await _anon(client, path)).status_code == 404, path


async def test_visitor_cannot_write(client, db_session, open_on):
    opportunity_id = await seed_landscape_opportunity(db_session)
    before = await db_session.scalar(select(func.count()).select_from(LandscapeDecision))
    for path in (f"/reviews/landscape/{opportunity_id}/decision",
                 f"/reviews/landscape/{opportunity_id}/review",
                 f"/reviews/landscape/{opportunity_id}/assign",
                 "/landscape/pause"):
        response = await client.post(path, data={"decision": "pursue", "score": "5"},
                                     follow_redirects=False)
        assert response.status_code in (302, 401, 403), (path, response.status_code)
        assert not response.headers.get("location", "").startswith(_LIST), path
    after = await db_session.scalar(select(func.count()).select_from(LandscapeDecision))
    assert after == before


async def test_signed_in_user_keeps_their_own_page(client, db_session, open_on):
    opportunity_id = await seed_landscape_opportunity(db_session)
    manager = await factories.make_user(db_session, user_role=USER_ROLE_MANAGER)
    response = await client.get(f"{_LIST}/{opportunity_id}", headers=auth_headers(manager.id),
                                follow_redirects=False)
    assert response.status_code == 200
    assert "Read-only view" not in response.text
    assert _POST_FORM.search(response.text)


async def test_off_means_sign_in_as_before(client, db_session):
    assert get_settings().landscape_open_view is False
    opportunity_id = await seed_landscape_opportunity(db_session)
    for path in (_LIST, f"{_LIST}/{opportunity_id}", "/"):
        response = await _anon(client, path)
        assert response.status_code == 302 and response.headers["location"].startswith("/login")
    assert (await _anon(client, "/login")).status_code == 200


async def test_s9_off_pages_rank_by_s7_and_show_s6(client, db_session, open_on, monkeypatch):
    """The Scripps pages with S9 off (src/landscaping/s9_switch.py): the list and the detail
    page give the pairwise rank and the members' S6 records and sources, and nothing of the
    stored S9 assessment, not even a note that one is missing."""
    monkeypatch.setattr(get_settings(), "landscape_final_enabled", False)
    opportunity_id = await seed_landscape_opportunity(db_session)
    keys = await db_session.scalar(
        select(LandscapeOpportunityVersion.member_idea_keys)
        .where(LandscapeOpportunityVersion.opportunity_id == opportunity_id)
    )
    ideas = (await db_session.scalars(
        select(LandscapeIdea).where(LandscapeIdea.idea_key.in_(keys)).order_by(LandscapeIdea.idea_key)
    )).all()
    for position, idea in enumerate(ideas, start=3):
        db_session.add(LandscapeRanking(epoch_id=idea.epoch_id, idea_id=idea.id, position=position))
    await db_session.flush()
    s9_texts = ("A gate headline", "First gate sentence", "Gate score rationale",
                "Why this score", "Gate red flag", "Gate rationale", "a gate experiment",
                "Gate strength", "No completed assessment", "No assessment to show",
                'id="verdict"', 'id="scores"', 'id="gating"', 'id="evidence"', "landscape-tiles")

    for path in (OPEN_LANDING, _LIST):
        page = (await _anon(client, path)).text
        assert "Gate programme" in page and "Rank 3" in page, path
        assert "Gate second S6 summary." in page and "Gate fibrosis kinase study" in page, path
        assert "In-depth analysis" in page and "pairwise-ranking order" in page, path
        assert not [t for t in s9_texts if t in page], path

    page = (await _anon(client, f"{_LIST}/{opportunity_id}")).text
    assert "Rank 3" in page and "in the pairwise ranking" in page
    assert "Gate second S6 summary." in page and "Gate liability reason." in page
    assert not [t for t in s9_texts if t in page]
    assert not _POST_FORM.search(page)

    # A signed-in manager's review form refers to no assessment or bot score.
    manager = await factories.make_user(db_session, user_role=USER_ROLE_MANAGER)
    page = (await client.get(f"{_LIST}/{opportunity_id}", headers=auth_headers(manager.id),
                             follow_redirects=False)).text
    assert "landscape-review-form" in page and "Rank 3" in page
    for text in ("BlackbirdBot did not score this", "BlackbirdBot scored",
                 "BlackbirdBot's own summary", "the assessment got wrong", *s9_texts):
        assert text not in page, text


# --- no Blackbird wording, the whole list, and the compact card (Scripps spec §7 item 10) ------

_BLACKBIRD = re.compile("blackbird", re.IGNORECASE)
_TITLE = re.compile(r"<title>(.*?)</title>", re.S)
_CARD = re.compile(r'<div id="o-[a-z0-9]+-[0-9a-f-]{36}" class="landscape-card ')


@pytest.fixture
def s9_off(monkeypatch):
    monkeypatch.setattr(get_settings(), "landscape_final_enabled", False)


async def test_open_view_pages_name_no_blackbird(client, db_session, open_on, s9_off):
    """Every page an open-view visitor can get: both card styles of the list, an
    opportunity's page and an error page. None carries the Blackbird name, logo or title."""
    opportunity_id = await seed_landscape_opportunity(db_session)
    pages = {
        OPEN_LANDING: (200, "Landscape"),
        f"{OPEN_LANDING}&cards=compact": (200, "Landscape"),
        f"{_LIST}/{opportunity_id}": (200, "Opportunity — Landscape"),
        f"{_LIST}/00000000-0000-4000-8000-000000000000": (404, "Page not found — Landscape"),
        "/no-such-page": (404, "Page not found — Landscape"),
    }
    for path, (status, title) in pages.items():
        response = await _anon(client, path)
        assert response.status_code == status, path
        page = response.text
        assert not _BLACKBIRD.findall(page), (path, _BLACKBIRD.findall(page))
        assert _TITLE.search(page).group(1).strip() == title, path
        assert 'class="site-brand' in page and "read-only view" in page, path
        # The help pages need a sign-in, so a read-only page offers no link to them.
        assert "Help with this page" not in page, path


@pytest.mark.parametrize("path", ["/access-pending", "/invite/an-invented-token"])
async def test_pages_outside_the_landscape_send_the_visitor_to_the_list(client, open_on, path):
    """The two pages a visitor with no session could otherwise read: both name Blackbird."""
    response = await _anon(client, path)
    assert response.status_code == 302 and response.headers["location"] == OPEN_LANDING


@pytest.mark.parametrize("path", ["/access-pending", "/invite/an-invented-token"])
async def test_those_pages_are_served_as_before_when_the_open_view_is_off(client, path):
    assert get_settings().landscape_open_view is False
    response = await _anon(client, path)
    assert response.status_code == 200 and _BLACKBIRD.search(response.text)


async def test_blackbird_brand_stays_when_the_open_view_is_off(client, db_session):
    assert get_settings().landscape_open_view is False
    opportunity_id = await seed_landscape_opportunity(db_session)
    manager = await factories.make_user(db_session, user_role=USER_ROLE_MANAGER)
    page = (await client.get(f"{_LIST}/{opportunity_id}", headers=auth_headers(manager.id),
                             follow_redirects=False)).text
    assert 'alt="Blackbird Laboratories"' in page and "site-brand" not in page
    assert _TITLE.search(page).group(1).strip() == "Workspace — Landscape opportunity — Blackbird"
    assert "Blackbird Laboratories &mdash; Review Platform" in page


async def test_open_viewer_gets_the_whole_list_where_staff_get_the_batch(client, db_session, open_on):
    """A weekly batch holds a fixed number of cards, so it can hide part of the results. With no
    ``view`` the open viewer gets the Current list, and is offered no batch tab; a signed-in
    manager still gets the batch."""
    await seed_landscape_opportunity(db_session)
    # A second opportunity of the active epoch that is in no batch: the batch then holds one
    # card and the list two, as a batch of ten holds part of a longer list.
    epoch = await db_session.scalar(select(LandscapeEpoch).where(LandscapeEpoch.status == "active"))
    idea = LandscapeIdea(id=uuid.uuid4(), epoch_id=epoch.id, idea_type="biology",
                         idea_key="biology;unbatched-target;unbatched-disease", version_hash="v1")
    unbatched = LandscapeOpportunity(id=uuid.uuid4(), version_counter=1)
    db_session.add_all([idea, unbatched])
    await db_session.flush()
    db_session.add_all([
        LandscapeOpportunityVersion(opportunity_id=unbatched.id, version=1, epoch_id=epoch.id,
                                    member_idea_keys=[idea.idea_key], label="Unbatched programme",
                                    status="done"),
        LandscapeDeep(id=uuid.uuid4(), idea_id=idea.id, idea_version="v1", epoch_id=epoch.id,
                      status="done", summary="Unbatched S6 summary."),
    ])
    await db_session.flush()

    for path in (_LIST, f"{_LIST}?cards=compact", f"{_LIST}?view=nonsense"):
        page = (await _anon(client, path)).text
        assert 'class="landscape-list"' in page and "landscape-this-week" not in page, path
        assert "This week's batch" not in page, path
        assert len(_CARD.findall(page)) == 2 and "Unbatched programme" in page, path
        # The card-style switch keeps the visitor on the full list.
        assert 'href="/workspace/landscape?view=current&amp;tab=all&amp;cards=compact"' in page, path

    manager = await factories.make_user(db_session, user_role=USER_ROLE_MANAGER)
    page = (await client.get(_LIST, headers=auth_headers(manager.id), follow_redirects=False)).text
    assert "landscape-this-week" in page and 'class="landscape-list"' not in page
    assert ">This week's batch</a>" in page
    assert len(_CARD.findall(page)) == 1 and "Unbatched programme" not in page


async def test_compact_card_lists_the_same_ideas_as_the_full_card(client, db_session, open_on, s9_off):
    """With S9 off both card styles show every member idea, in the same order and with the
    same numbers: one block each on the full card, one row each on the compact card."""
    await seed_landscape_opportunity(db_session)
    line = re.compile(r'landscape-card-member-line[^>]*>(?:<span[^>]*>(Idea \d+)</span> )?([^<]+)<')

    full = (await _anon(client, OPEN_LANDING)).text
    compact = (await _anon(client, f"{OPEN_LANDING}&cards=compact")).text
    full_lines = [text.strip() for _, text in line.findall(full)]
    compact_rows = [(label, text.strip()) for label, text in line.findall(compact)]

    assert len(full_lines) == 2 and full_lines[0] != full_lines[1]
    assert full.count('class="landscape-card-member ') == 2
    assert [text for _, text in compact_rows] == full_lines
    assert [label for label, _ in compact_rows] == ["Idea 1", "Idea 2"]
    assert re.findall(r">(Idea \d+)</div>", full) == ["Idea 1", "Idea 2"]
    # The two ideas are never run together into one " · "-joined line.
    assert f"{full_lines[0]} · {full_lines[1]}" not in compact


async def test_a_card_lists_a_merged_idea_once_as_its_page_does(client, db_session, open_on, s9_off):
    """After a merge two member keys resolve to one idea. Both card styles and the detail page
    then show that idea once, so "Idea 2" is the same idea everywhere."""
    opportunity_id = await seed_landscape_opportunity(db_session)
    version = await db_session.scalar(
        select(LandscapeOpportunityVersion)
        .where(LandscapeOpportunityVersion.opportunity_id == opportunity_id)
    )
    first, second = version.member_idea_keys
    kept = await db_session.scalar(select(LandscapeIdea).where(LandscapeIdea.idea_key == first))
    db_session.add(LandscapeIdeaAlias(epoch_id=kept.epoch_id, old_key="biology;merged-away;gone",
                                      idea_id=kept.id))
    version.member_idea_keys = [first, "biology;merged-away;gone", second]
    await db_session.flush()

    full = (await _anon(client, OPEN_LANDING)).text
    compact = (await _anon(client, f"{OPEN_LANDING}&cards=compact")).text
    detail = (await _anon(client, f"{_LIST}/{opportunity_id}")).text
    assert full.count('class="landscape-card-member ') == 2
    assert compact.count("landscape-card-member-line") == 2
    assert detail.count('class="landscape-member ') == 2
    assert "Idea 3" not in full and "Idea 3" not in compact and "Idea 3" not in detail
