"""``scripts/scripps_admin.py``: accounts, the backfill start, epoch override, source disable
and the batch probe (spec 2026-11-20 §6.6, §7, C7, C9). Names and iDs are invented; the
script's commits are savepoint releases under ``db_session``."""
import contextlib
import re
import uuid

import anthropic
import httpx
import pytest
from sqlalchemy import select

from scripts import scripps_admin
from src.models import AppSetting, User
from src.models.landscape import LandscapeEpoch, LandscapeIdea, LandscapeReport, LandscapeSource
from src.routers.landscape import BackfillRefused

pytestmark = pytest.mark.integration

OWNER_ORCID = "0000-0002-1825-0097"
#: Second and third checksum-valid iDs (ISO 7064 11,2).
OTHER_ORCIDS = ("0000-0001-5109-3700", "0000-0003-1415-9269")


async def _users(db, orcid: str) -> list[User]:
    return list((await db.execute(
        select(User).where(User.orcid == orcid).execution_options(populate_existing=True)
    )).scalars())


async def _phase(db) -> str | None:
    return await db.scalar(select(AppSetting.value).where(AppSetting.key == "landscape_phase"))


async def test_grant_creates_an_allowed_admin(db_session):
    await scripps_admin.grant(db_session, orcid=OWNER_ORCID, role="admin", name="Invented Owner")
    [user] = await _users(db_session, OWNER_ORCID)
    assert user.user_role == "admin"
    assert user.access_status == "allowed"
    assert user.onboarding_complete is True


async def test_grant_creates_a_manager_or_reviewer_without_onboarding(db_session):
    for orcid, role in zip(OTHER_ORCIDS, ("manager", "reviewer"), strict=True):
        await scripps_admin.grant(db_session, orcid=orcid, role=role, name="Invented Colleague")
        [user] = await _users(db_session, orcid)
        assert user.user_role == role
        assert user.access_status == "allowed"
        assert user.onboarding_complete is False


async def test_grant_updates_an_existing_account(db_session):
    db_session.add(User(
        orcid=OWNER_ORCID, name="Invented Pending", user_role="pi",
        access_status="pending", onboarding_complete=False, session_epoch=None,
    ))
    await db_session.flush()
    await scripps_admin.grant(db_session, orcid=OWNER_ORCID, role="admin", name="Invented Owner")
    [user] = await _users(db_session, OWNER_ORCID)
    assert user.user_role == "admin"
    assert user.access_status == "allowed"
    assert user.onboarding_complete is True
    assert user.session_epoch == 1


async def test_grant_refuses_a_bad_orcid_or_role(db_session):
    with pytest.raises(ValueError):
        await scripps_admin.grant(
            db_session, orcid="0000-0002-1825-0098", role="admin", name="Invented Owner"
        )
    with pytest.raises(ValueError):
        await scripps_admin.grant(db_session, orcid=OWNER_ORCID, role="pi", name="Invented Owner")
    with pytest.raises(ValueError):
        await scripps_admin.grant(db_session, orcid=OWNER_ORCID, role="admin", name="  ")
    assert await _users(db_session, OWNER_ORCID) == []


async def test_start_backfill_refused_without_pilot_report(db_session):
    with pytest.raises(BackfillRefused, match="Backfill needs a stored pilot report"):
        await scripps_admin.start_backfill(db_session)
    assert await _phase(db_session) is None


async def test_start_backfill_refused_outside_pilot(db_session):
    db_session.add(LandscapeReport(kind="pilot", payload={}))
    db_session.add(AppSetting(key="landscape_phase", value="continuous"))
    await db_session.flush()
    with pytest.raises(
        BackfillRefused, match=r"Backfill starts only from pilot \(now continuous\)"
    ):
        await scripps_admin.start_backfill(db_session)
    assert await _phase(db_session) == "continuous"


async def test_start_backfill_moves_pilot_to_backfill(db_session):
    db_session.add(LandscapeReport(kind="pilot", payload={}))
    await db_session.flush()
    await scripps_admin.start_backfill(db_session)
    assert await _phase(db_session) == "backfill"


async def test_override_epoch(db_session):
    admin = await scripps_admin.grant(
        db_session, orcid=OWNER_ORCID, role="admin", name="Invented Owner"
    )
    epoch = LandscapeEpoch(status="held")
    db_session.add(epoch)
    await db_session.flush()

    with pytest.raises(ValueError):
        await scripps_admin.override_epoch(
            db_session, epoch_id=epoch.id, actor_orcid=OTHER_ORCIDS[0], reason="invented reason"
        )
    with pytest.raises(ValueError):
        await scripps_admin.override_epoch(
            db_session, epoch_id=epoch.id, actor_orcid=OWNER_ORCID, reason="   "
        )
    await scripps_admin.grant(
        db_session, orcid=OTHER_ORCIDS[1], role="manager", name="Invented Colleague"
    )
    with pytest.raises(ValueError, match="only an admin"):
        await scripps_admin.override_epoch(
            db_session, epoch_id=epoch.id, actor_orcid=OTHER_ORCIDS[1], reason="invented reason"
        )
    await db_session.refresh(epoch)
    assert epoch.status == "held"

    await scripps_admin.override_epoch(
        db_session, epoch_id=epoch.id, actor_orcid=OWNER_ORCID, reason="invented reason"
    )
    await db_session.refresh(epoch)
    assert epoch.status == "candidate"
    assert epoch.override_actor_id == admin.id
    assert epoch.override_reason == "invented reason"


async def test_disable_source(db_session):
    await scripps_admin.disable_source(db_session, source="geo", reason="invented")
    row = await db_session.scalar(
        select(LandscapeSource).where(LandscapeSource.source == "geo")
        .execution_options(populate_existing=True)
    )
    assert row.enabled is False
    with pytest.raises(ValueError):
        await scripps_admin.disable_source(db_session, source="nope", reason="invented")


class _Batches:
    def __init__(self, error: Exception | None = None):
        self.error = error
        self.cancelled: list[str] = []
        self.created: list[dict] = []

    async def create(self, **kwargs):
        if self.error is not None:
            raise self.error
        self.created.append(kwargs)
        return type("Batch", (), {"id": "b1"})()

    async def cancel(self, batch_id):
        self.cancelled.append(batch_id)


class _Client:
    def __init__(self, batches: _Batches):
        self.messages = type("Messages", (), {"batches": batches})()


async def test_batch_probe():
    batches = _Batches()
    assert await scripps_admin.batch_probe(_Client(batches), "invented-model") == ("api", "b1")
    assert batches.cancelled == ["b1"]
    [request] = batches.created[0]["requests"]
    assert request["custom_id"] == "scripps-batch-probe"
    assert request["params"]["max_tokens"] == 1

    denied = anthropic.PermissionDeniedError(
        "no batches",
        response=httpx.Response(
            403, request=httpx.Request("POST", "https://api.anthropic.com/v1/messages/batches")
        ),
        body=None,
    )
    mode, detail = await scripps_admin.batch_probe(_Client(_Batches(denied)), "invented-model")
    assert mode == "sync" and detail


def test_main_exits_2_on_a_refusal(monkeypatch, capsys):
    @contextlib.asynccontextmanager
    async def no_session():
        yield None

    # The reason is refused before the session is used, so no database is reached.
    monkeypatch.setattr(scripps_admin, "_session_factory", lambda: no_session)
    assert scripps_admin.main(
        ["override-epoch", "--epoch", str(uuid.uuid4()), "--actor-orcid", OWNER_ORCID,
         "--reason", "  "]
    ) == 2
    assert "reason" in capsys.readouterr().err


# --- wording-check (Scripps spec §7 item 10) ---------------------------------------------------


async def test_wording_check_passes_on_the_scripps_rubric_with_no_live_epoch(
    db_session, monkeypatch, capsys,
):
    from pathlib import Path

    from src.landscaping import wording
    from src.services.screening_rubric import parse_rubric

    scripps = parse_rubric(Path("prompts/rubric/scripps-rubric.toml"))
    monkeypatch.setattr(wording, "load_rubric", lambda: scripps)
    assert await scripps_admin.wording_check(db_session) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[-2:] == ["on disk: 32 texts checked, 0 line(s) break the rule",
                        "no epoch that is not retired"]


async def test_wording_check_fails_and_lists_the_lines_on_the_default_rubric(db_session, capsys):
    """A container started without RUBRIC_PATH loads the default rubric: the command says which
    rubric it found, prints each offending line and exits 1."""
    assert await scripps_admin.wording_check(db_session) == 1
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("rubric prompts/rubric/blackbird-rubric.toml: version ")
    listed = out[1:-2]
    assert listed and all(": line " in line for line in listed)
    assert any("Blackbird" in line for line in listed) and any("$100K" in line for line in listed)
    assert out[-2] == f"on disk: 32 texts checked, {len(listed)} line(s) break the rule"


async def test_wording_check_reads_each_live_epochs_stored_inputs(db_session, monkeypatch, capsys):
    """The files can be clean while an epoch made before the change still sends the old
    texts: the stored inputs of every epoch that is not retired are checked too, and a
    retired one is not."""
    from pathlib import Path

    from src.landscaping import epochs, wording
    from src.services.screening_rubric import parse_rubric

    scripps = parse_rubric(Path("prompts/rubric/scripps-rubric.toml"))
    monkeypatch.setattr(wording, "load_rubric", lambda: scripps)
    snapshot = epochs.build_snapshot()   # the test process loaded the default rubric
    active = LandscapeEpoch(status="active", components={}, snapshot=snapshot)
    retired = LandscapeEpoch(status="retired", components={}, snapshot=snapshot)
    broken = LandscapeEpoch(status="candidate", components={}, snapshot={"models": {}})
    db_session.add_all([active, retired, broken])
    await db_session.flush()

    assert await scripps_admin.wording_check(db_session) == 1
    out = capsys.readouterr().out.splitlines()
    assert "on disk: 32 texts checked, 0 line(s) break the rule" in out
    mine = [line for line in out if line.startswith(f"epoch {active.id} (active): ")]
    assert any("system prompt: triage: line " in line and "Blackbird" in line for line in mine)
    assert mine[-1] == f"epoch {active.id} (active): {len(mine) - 1} line(s) break the rule"
    assert len(mine) > 10
    assert any(line.startswith(f"epoch {broken.id} (candidate): stored inputs unreadable") for line in out)
    assert not any(str(retired.id) in line for line in out)


# --- re-judge from a stage, and unmatch a disease (design 2026-12-10 §6) -----------------------

ALL_STAGES = ["screen", "extract", "triage", "cut", "deep", "rerank", "similarity", "label", "final"]


async def _candidate_built_from_an_active_epoch(db) -> tuple[LandscapeEpoch, LandscapeEpoch]:
    source = LandscapeEpoch(status="active", components={})
    db.add(source)
    await db.flush()
    candidate = LandscapeEpoch(status="candidate", components={}, changed_stages=list(ALL_STAGES),
                               built_from_epoch_id=source.id)
    db.add(candidate)
    await db.flush()
    return source, candidate


async def test_override_epoch_with_rejudge_from_narrows_and_reports(db_session, capsys):
    admin = await scripps_admin.grant(
        db_session, orcid=OWNER_ORCID, role="admin", name="Invented Owner"
    )
    source, candidate = await _candidate_built_from_an_active_epoch(db_session)

    await scripps_admin.override_epoch(
        db_session, epoch_id=candidate.id, actor_orcid=OWNER_ORCID,
        reason="  Wording only.  ", rejudge_from="cut",
    )
    assert capsys.readouterr().out == (
        f"epoch {candidate.id} re-judges from cut; copied: screen, extract, triage\n"
    )
    await db_session.refresh(candidate)
    assert candidate.changed_stages == ["cut", "deep", "rerank", "similarity", "label", "final"]
    assert candidate.override_actor_id == admin.id and candidate.override_at is not None
    assert candidate.override_reason == (
        f"Re-judged from cut: screen, extract, triage copied from epoch {source.id}, "
        "as judged under that epoch's prompts. Wording only."
    )


async def test_override_epoch_with_rejudge_from_needs_no_actor(db_session, capsys):
    """This stack has no accounts: the record is then the reason and the time."""
    _, candidate = await _candidate_built_from_an_active_epoch(db_session)
    await scripps_admin.override_epoch(
        db_session, epoch_id=candidate.id, actor_orcid=None, reason="Wording only.",
        rejudge_from="deep",
    )
    await db_session.refresh(candidate)
    assert candidate.changed_stages == ["deep", "rerank", "similarity", "label", "final"]
    assert candidate.override_actor_id is None and candidate.override_at is not None
    assert candidate.override_reason.endswith("Wording only.")


async def test_override_epoch_without_the_flag_is_unchanged(db_session, capsys):
    await scripps_admin.grant(db_session, orcid=OWNER_ORCID, role="admin", name="Invented Owner")
    _, candidate = await _candidate_built_from_an_active_epoch(db_session)

    with pytest.raises(ValueError, match="actor"):
        await scripps_admin.override_epoch(
            db_session, epoch_id=candidate.id, actor_orcid=None, reason="invented reason"
        )
    await db_session.refresh(candidate)
    assert candidate.override_at is None and candidate.changed_stages == ALL_STAGES

    await scripps_admin.override_epoch(
        db_session, epoch_id=candidate.id, actor_orcid=OWNER_ORCID, reason="invented reason"
    )
    await db_session.refresh(candidate)
    assert candidate.changed_stages == ALL_STAGES
    assert candidate.override_reason == "invented reason"
    assert capsys.readouterr().out == ""


async def test_override_epoch_refuses_a_stage_the_epoch_cannot_rejudge_from(db_session):
    _, candidate = await _candidate_built_from_an_active_epoch(db_session)
    candidate.changed_stages = ["deep", "rerank", "similarity", "label", "final"]
    await db_session.flush()
    with pytest.raises(ValueError):
        await scripps_admin.override_epoch(
            db_session, epoch_id=candidate.id, actor_orcid=None, reason="invented reason",
            rejudge_from="cut",
        )
    await db_session.refresh(candidate)
    assert candidate.override_at is None
    assert candidate.changed_stages == ["deep", "rerank", "similarity", "label", "final"]


def test_the_parser_offers_only_pipeline_stages(capsys):
    parser = scripps_admin._parser()
    args = parser.parse_args(
        ["override-epoch", "--epoch", str(uuid.uuid4()), "--reason", "r", "--rejudge-from", "cut"]
    )
    assert args.rejudge_from == "cut" and args.actor_orcid is None
    with pytest.raises(SystemExit) as refused:
        parser.parse_args(["override-epoch", "--epoch", str(uuid.uuid4()), "--reason", "r",
                           "--rejudge-from", "nonsense"])
    assert refused.value.code == 2
    assert "nonsense" in capsys.readouterr().err


def test_main_exits_2_when_the_actor_is_missing_without_rejudge_from(monkeypatch, capsys):
    @contextlib.asynccontextmanager
    async def no_session():
        yield None

    # Refused before the session is used, so no database is reached.
    monkeypatch.setattr(scripps_admin, "_session_factory", lambda: no_session)
    assert scripps_admin.main(
        ["override-epoch", "--epoch", str(uuid.uuid4()), "--reason", "an invented reason"]
    ) == 2
    assert "actor" in capsys.readouterr().err.lower()


@pytest.mark.parametrize("argv", [
    ["override-epoch", "--epoch", str(uuid.UUID(int=1)), "--reason", "r", "--rejudge-from", "cut"],
    ["unmatch-disease", "--idea", str(uuid.UUID(int=2)), "--reason", "r"],
])
def test_main_exits_2_when_either_new_command_is_refused(monkeypatch, capsys, argv):
    """The command line reaches the functions with what was typed, and their refusal is the
    message on stderr with exit 2."""
    @contextlib.asynccontextmanager
    async def no_session():
        yield None

    seen = {}

    async def refuse(db, **kwargs):
        seen.update(kwargs)
        raise ValueError("an invented refusal")

    monkeypatch.setattr(scripps_admin, "_session_factory", lambda: no_session)
    monkeypatch.setattr(scripps_admin, "override_epoch", refuse)
    monkeypatch.setattr(scripps_admin, "unmatch_disease", refuse)
    assert scripps_admin.main(argv) == 2
    assert capsys.readouterr().err.strip() == "an invented refusal"
    if argv[0] == "override-epoch":
        assert seen == {"epoch_id": uuid.UUID(int=1), "actor_orcid": None, "reason": "r",
                        "rejudge_from": "cut"}
    else:
        assert seen == {"idea_id": uuid.UUID(int=2), "reason": "r"}


def test_the_help_says_what_rejudge_from_does_not_check(capsys):
    with pytest.raises(SystemExit):
        scripps_admin._parser().parse_args(["override-epoch", "--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "Not checked" in out and "worker is disabled" in out


async def test_unmatch_disease_command_commits_and_reports(db_session, capsys):
    epoch = LandscapeEpoch(status="active", components={})
    db_session.add(epoch)
    await db_session.flush()
    idea = LandscapeIdea(
        epoch_id=epoch.id, idea_type="biology", direction="inhibit", version_hash="v1",
        idea_key="biology;prov:target:invk1;inhibit;MONDO:9999001",
        targets=[{"as_written": "INVK1", "provisional_key": "prov:target:invk1"}],
        disease={"as_written": "invented pox", "standard_name": "invented fever",
                 "mondo_id": "MONDO:9999001", "label": "an unrelated invented term"},
    )
    db_session.add(idea)
    await db_session.flush()

    with pytest.raises(ValueError):
        await scripps_admin.unmatch_disease(db_session, idea_id=idea.id, reason="   ")
    await scripps_admin.unmatch_disease(db_session, idea_id=idea.id, reason="Wrong term.")

    out = capsys.readouterr().out
    await db_session.refresh(idea)
    assert out == (
        f"idea {idea.id}: disease match MONDO:9999001 (an unrelated invented term) removed; "
        f"key is now {idea.idea_key}\n"
    )
    assert idea.idea_key.endswith("prov:disease:invented fever")
    assert "mondo_id" not in idea.disease and idea.disease["label"] == "invented fever"
    assert "unrelated" not in str(idea.disease)
    [record] = idea.normalization["disease_unmatched"]
    assert record["reason"] == "Wrong term." and record["mondo_id"] == "MONDO:9999001"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", record["on"])


async def test_unmatch_disease_command_refuses_an_unknown_idea(db_session, capsys):
    with pytest.raises(ValueError):
        await scripps_admin.unmatch_disease(db_session, idea_id=uuid.uuid4(), reason="Wrong term.")
    assert capsys.readouterr().out == ""
