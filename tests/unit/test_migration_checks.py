"""Pure-logic tests for scripts/migrate/preflight.py and scripts/migrate/postflight.py.

No database and no Docker: everything here exercises the decision logic — exit-code
mapping, threshold decisions, query builders, the backup verdict table, the row-count
comparison and the alembic/env.py harness analyser. The DB-facing half of both scripts is
covered against throwaway ``pf_t*`` Postgres databases (see the report for that change).

Both scripts are scripts, not an importable package (there is no ``__init__.py`` anywhere
under ``scripts/``), so they are loaded by path. Registering the module in ``sys.modules``
BEFORE ``exec_module`` is load-bearing rather than tidiness: ``@dataclass`` resolves its
annotations through ``sys.modules[cls.__module__]``, and preflight.py defines three
dataclasses.

Three tests here are regression guards for bugs that were real, were found by testing
against live fixtures, and would each have made a check fail OPEN — the worst possible
failure mode for a safety gate:

* ``test_existing_object_names_casts_relkind_to_text`` — ``pg_class.relkind`` is
  Postgres' internal ``"char"`` type and asyncpg decodes it to BYTES, so ``== "r"`` is
  always False and every table/index name collision was reported as "no collision".
* ``test_blocking_sessions_sql_uses_to_regclass`` — ``'agent_messages'::regclass`` raises
  UndefinedTable on a database that does not have the table yet, which crashed preflight
  instead of reporting.
* ``test_harness_findings_flags_sql_before_begin_transaction`` — the env.py form that made
  ``alembic upgrade`` log a full successful chain, exit 0 and commit nothing.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

_MIGRATE_DIR = Path(__file__).resolve().parents[2] / "scripts" / "migrate"


def _load(module_name: str, filename: str):
    spec = importlib.util.spec_from_file_location(module_name, _MIGRATE_DIR / filename)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# postflight imports preflight itself, under the name "copi_migrate_preflight"; load it
# first so both this file and postflight share one instance.
pf = _load("copi_migrate_preflight", "preflight.py")
po = _load("copi_migrate_postflight", "postflight.py")


# --------------------------------------------------------------------------- #
# Exit-code contract
# --------------------------------------------------------------------------- #


def test_exit_code_constants_match_the_documented_contract():
    assert (pf.EXIT_OK, pf.EXIT_BLOCKED, pf.EXIT_WARN) == (0, 1, 2)


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        ([], pf.EXIT_OK),
        ([pf.PASS], pf.EXIT_OK),
        ([pf.PASS, pf.PASS], pf.EXIT_OK),
        ([pf.WARN], pf.EXIT_WARN),
        ([pf.PASS, pf.WARN], pf.EXIT_WARN),
        ([pf.BLOCK], pf.EXIT_BLOCKED),
        ([pf.PASS, pf.WARN, pf.BLOCK], pf.EXIT_BLOCKED),
        # BLOCK dominates however many WARNs precede it.
        ([pf.WARN] * 5 + [pf.BLOCK], pf.EXIT_BLOCKED),
    ],
)
def test_exit_code_for(statuses, expected):
    assert pf.exit_code_for(statuses) == expected


def test_worst_status():
    assert pf.worst_status([]) == pf.PASS
    assert pf.worst_status([pf.PASS, pf.WARN]) == pf.WARN
    assert pf.worst_status([pf.WARN, pf.BLOCK]) == pf.BLOCK


def test_preflight_report_maps_warn_to_exit_2():
    r = pf.Report("preflight")
    r.add("a", pf.PASS)
    assert r.exit_code() == 0
    r.add("b", pf.WARN)
    assert r.exit_code() == 2
    r.add("c", pf.BLOCK)
    assert r.exit_code() == 1


def test_postflight_report_maps_warn_to_exit_0():
    """postflight's contract is only 0 = verified / 1 = failed, so a WARN cannot exit 2."""
    r = pf.Report("postflight", warn_exit_code=0)
    r.add("a", pf.WARN)
    assert r.exit_code() == 0
    assert "VERIFIED WITH WARNINGS" in r.render_text()
    r.add("b", pf.BLOCK)
    assert r.exit_code() == 1
    assert "VERIFICATION FAILED" in r.render_text()


def test_report_renders_numbered_checklist_with_status_and_remediation():
    r = pf.Report("preflight")
    r.add("first thing", pf.PASS, "all good")
    r.add("second thing", pf.BLOCK, "broken", ["DROP INDEX foo;"])
    text = r.render_text()
    assert " 1. [PASS ] first thing" in text
    assert " 2. [BLOCK] second thing" in text
    assert "DROP INDEX foo;" in text
    assert "BLOCKED" in text
    assert "exit 1" in text


def test_report_to_dict_verdict_reflects_statuses_not_the_remapped_exit_code():
    r = pf.Report("postflight", warn_exit_code=0)
    r.add("a", pf.WARN)
    d = r.to_dict()
    assert d["exit_code"] == 0
    assert d["verdict"] == "warn"
    assert [c["number"] for c in d["checks"]] == [1]


async def test_add_guarded_turns_an_exception_into_a_block_rather_than_a_traceback():
    r = pf.Report("preflight")

    def explode():
        raise RuntimeError("catalog on fire")

    await r.add_guarded("some check", explode)
    assert r.statuses == [pf.BLOCK]
    assert "catalog on fire" in r.checks[0].detail
    assert r.exit_code() == 1


# --------------------------------------------------------------------------- #
# Sizing: calibration and thresholds
# --------------------------------------------------------------------------- #


def test_lock_window_constants_reproduce_the_measurements_they_were_fitted_to():
    """Measured DDL-block totals: 112 ms @10k, 747 ms @100k, 7,902 ms @1M rows.

    The model is a floor for an idle server with a warm cache, so it is allowed to be
    optimistic — but not by more than 25% at any calibration point, or the number quoted
    to the operator stops meaning anything.
    """
    for rows, measured_ms in ((10_011, 112.0), (100_011, 747.2), (1_000_011, 7901.8)):
        floor_ms, _ = pf.estimate_lock_window_ms(rows)
        assert abs(floor_ms - measured_ms) / measured_ms < 0.25, (rows, floor_ms, measured_ms)


def test_lock_window_ceiling_is_the_contention_factor_times_the_floor():
    floor_ms, ceiling_ms = pf.estimate_lock_window_ms(500_000)
    assert ceiling_ms == pytest.approx(floor_ms * pf.LOCK_WINDOW_CONTENTION_FACTOR)


def test_lock_window_is_monotone_and_defined_at_zero_and_for_nonsense_input():
    assert pf.estimate_lock_window_ms(0)[0] == pf.LOCK_WINDOW_FIXED_MS
    # A negative count can only come from a broken caller; it must not produce a
    # smaller-than-fixed (or negative) estimate that would read as "instant".
    assert pf.estimate_lock_window_ms(-5)[0] == pf.LOCK_WINDOW_FIXED_MS
    prev = -1.0
    for rows in (0, 1_000, 100_000, 1_000_000, 10_000_000):
        floor_ms = pf.estimate_lock_window_ms(rows)[0]
        assert floor_ms > prev
        prev = floor_ms


def test_sizing_status_passes_for_a_short_window():
    rows = 100_000
    _, ceiling = pf.estimate_lock_window_ms(rows)
    status, note = pf.sizing_status(rows, ceiling)
    assert status == pf.PASS
    assert "lock window" in note


def test_sizing_status_warns_once_the_window_needs_scheduling():
    status, note = pf.sizing_status(900_000, pf.LOCK_WINDOW_WARN_MS + 1)
    assert status == pf.WARN
    assert "schedule a window" in note


def test_sizing_status_warns_that_it_is_extrapolating_beyond_the_calibrated_range():
    rows = pf.LOCK_WINDOW_CALIBRATED_MAX_ROWS + 1
    status, note = pf.sizing_status(rows, 1.0)
    assert status == pf.WARN
    assert "extrapolation" in note


def test_index_growth_fraction_matches_the_measured_growth():
    """Measured post/pre total relation size: 3608/2016, 34/19 MB, 339/188 MB -> ~+80%."""
    for pre, post in ((2016.0, 3608.0), (19.0, 34.0), (188.0, 339.0)):
        measured = (post - pre) / pre
        assert abs(pf.INDEX_GROWTH_FRACTION - measured) < 0.05, (pre, post, measured)


# --------------------------------------------------------------------------- #
# Revision classification
# --------------------------------------------------------------------------- #


def test_revision_status_blocks_when_the_database_has_never_been_stamped():
    status, reason = pf.revision_status(None, "0023")
    assert status == pf.BLOCK
    assert "never been stamped" in reason


def test_revision_status_passes_at_the_target():
    status, reason = pf.revision_status("0023", "0023")
    assert status == pf.PASS
    assert "no-op" in reason


@pytest.mark.parametrize("rev", ["0018", "0019", "0020", "0021"])
def test_revision_status_passes_at_a_supported_starting_point(rev):
    assert pf.revision_status(rev, "0023")[0] == pf.PASS


@pytest.mark.parametrize("rev", ["0001", "0017", "0022", "abcdef"])
def test_revision_status_blocks_anywhere_else(rev):
    status, reason = pf.revision_status(rev, "0023")
    assert status == pf.BLOCK
    assert rev in reason


def test_revision_status_blocks_a_target_behind_the_stamp():
    """`alembic upgrade 0027` from 0050 exits 0 and applies nothing (repro E11 in
    docs/audits/2026-09-24-comment-cleanup-rca/repro.sh), so a target behind the stamp
    must BLOCK at check 1 rather than pass as a start."""
    status, reason = pf.revision_status("0050", "0027")
    assert status == pf.BLOCK
    assert "BEHIND" in reason
    assert "0050" in reason and "0027" in reason


def test_revision_status_blocks_an_unknown_target():
    status, reason = pf.revision_status("0050", "9999")
    assert status == pf.BLOCK
    assert "not a revision this tool knows" in reason
    assert "9999" in reason


def test_print_default_target_needs_no_database(monkeypatch, capsys):
    """The interface run_migration.sh consumes: print DEFAULT_TARGET, exit 0, and never
    reach for a database — in-process with every connection path booby-trapped, and as
    a real subprocess with no DATABASE_URL at all."""
    import os
    import subprocess

    def _no_database(*_a, **_k):
        raise AssertionError("--print-default-target must not touch a database")

    monkeypatch.setattr(pf, "resolve_database_url", _no_database)
    monkeypatch.setattr(pf, "open_connection", _no_database)
    assert pf.main(["--print-default-target"]) == pf.EXIT_OK
    assert capsys.readouterr().out == pf.DEFAULT_TARGET + "\n"

    env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
    proc = subprocess.run(
        [sys.executable, str(_MIGRATE_DIR / "preflight.py"), "--print-default-target"],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == pf.DEFAULT_TARGET + "\n"


def test_supported_start_revisions_are_exactly_the_documented_set():
    assert pf.SUPPORTED_START_REVISIONS == (
        "0018", "0019", "0020", "0021", "0023", "0024", "0025", "0026", "0027", "0028",
        "0029", "0030", "0031", "0032", "0033", "0034", "0035", "0036", "0037", "0038",
        "0039", "0040", "0041", "0042", "0043", "0044", "0045", "0046", "0047", "0048",
        "0049", "0050", "0051", "0052", "0053", "0054", "0055", "0056", "0057", "0058",
        "0059", "0060", "0061", "0062", "0063", "0064", "0065", "0066", "0067", "0068",
        "0069", "0070", "0071", "0072", "0073", "0074", "0075", "0076", "0077", "0078",
    )
    assert pf.DEFAULT_TARGET == "0079"


def test_every_post_branch_revision_is_a_supported_start():
    """Regression: DEFAULT_TARGET moved to 0028, then 0029, 0030, 0031 and 0032, each time
    without the revision immediately behind the new target joining
    SUPPORTED_START_REVISIONS -- 0026/0027 went stale for the 0028 move, and left
    unguarded the same mistake would recur for every later move too. A database
    stamped one migration behind DEFAULT_TARGET (the most likely real-world starting
    point for whatever migration is newest) was neither `current == target` nor a
    supported start, and revision_status() BLOCKED the very migration each move added.

    Rather than re-pin the specific revisions that bit us historically, derive the
    check from REVISION_ORDER/DEFAULT_TARGET: every revision this branch has actually
    produced a deployment against (i.e. at or after its own original head, 0023) must
    be a supported start and must PASS up to DEFAULT_TARGET. This way a fourth
    occurrence of the same mistake fails this test instead of slipping through.

    0022 is the one documented, deliberate exception (see
    test_0021_is_supported_because_that_is_origin_mains_own_alembic_head): no
    deployment ever reaches it, so it is intentionally absent from
    SUPPORTED_START_REVISIONS and excluded here too.
    """
    branch_floor = "0023"
    documented_exceptions = {"0022"}
    checked = []
    for rev in pf.REVISION_ORDER[:-1]:
        if rev < branch_floor or rev in documented_exceptions:
            continue
        checked.append(rev)
        assert rev in pf.SUPPORTED_START_REVISIONS, rev
        status, _reason = pf.revision_status(rev, pf.DEFAULT_TARGET)
        assert status == pf.PASS, (rev, status)
    # Sanity check that this loop actually exercised something, so a future
    # REVISION_ORDER/DEFAULT_TARGET refactor can't silently turn it into a no-op.
    assert checked


def test_0021_is_supported_because_that_is_origin_mains_own_alembic_head():
    """Regression guard: do not narrow this list back to ("0018", "0019").

    origin/main's head is 0021 (PR19 merged 0019, 0020 and 0021), so any deployment
    tracking main is stamped 0021. The first version of this allowlist blocked exactly
    that state -- preflight refused the one starting point main itself produces, which
    was found by auditing the branch for a PR into main rather than by any test.

    0022 is deliberately NOT here: no deployment reaches it (main stops at 0021, this
    branch's head is 0023) and the path has not been exercised from there. An allowlist
    for a safety gate should contain what was tested, not what seems plausible.
    """
    assert "0021" in pf.SUPPORTED_START_REVISIONS
    assert "0020" in pf.SUPPORTED_START_REVISIONS
    assert "0022" not in pf.SUPPORTED_START_REVISIONS


def test_agent_messages_ddl_pending_is_derived_from_planned_objects():
    """The row-scaled lock estimate applies while any pending revision touches
    agent_messages: 0021 (ix_agent_messages_run_created) and 0056
    (ix_agent_messages_agent_phase)."""
    for rev in ("0018", "0019", "0020", "0021", "0050", "0055"):
        assert pf.agent_messages_ddl_pending(rev, pf.DEFAULT_TARGET) is True, rev
    assert pf.agent_messages_ddl_pending("0021", "0055") is False
    assert not hasattr(pf, "POST_0019_STARTS")


def _stub_agent_messages(monkeypatch, rows: int) -> None:
    async def _table_exists(_conn, _name):
        return True

    async def _fetch_one_value(_conn, sql, **_params):
        return rows if "count(*)" in sql else 50_000_000

    monkeypatch.setattr(pf, "table_exists", _table_exists)
    monkeypatch.setattr(pf, "fetch_one_value", _fetch_one_value)


async def test_sizing_for_a_late_start_is_not_row_scaled(monkeypatch):
    _stub_agent_messages(monkeypatch, 500_000)
    _title, status, detail, rem, data = await pf.check_sizing(None, "0050", "0051")
    assert status == pf.PASS
    assert rem == []
    assert "0019..0023" not in detail
    assert "0022" not in detail
    assert "0050..0051" in detail
    assert data["agent_messages_ddl_pending"] is False
    assert "estimated_lock_window_ms_high" not in data


async def test_sizing_from_0020_is_row_scaled(monkeypatch):
    _stub_agent_messages(monkeypatch, 500_000)
    _title, status, detail, rem, data = await pf.check_sizing(None, "0020", "0051")
    assert data["agent_messages_ddl_pending"] is True
    assert data["estimated_lock_window_ms_high"] == pf.estimate_lock_window_ms(500_000)[1]
    # 500k rows puts the ceiling past LOCK_WINDOW_WARN_MS.
    assert status == pf.WARN
    assert "0020..0051" in detail
    assert "upper bound when only 0021 is pending" in detail
    assert not any("&&" in r for r in rem)


# --------------------------------------------------------------------------- #
# lock_timeout resolution
# --------------------------------------------------------------------------- #


def test_lock_timeout_prefers_the_environment_variable():
    value, source = pf.resolve_lock_timeout_ms({"ALEMBIC_LOCK_TIMEOUT_MS": "250"}, "irrelevant")
    assert value == "250"
    assert "environment" in source


def test_lock_timeout_falls_back_to_the_env_py_default():
    src = 'LOCK_TIMEOUT_MS = os.environ.get("ALEMBIC_LOCK_TIMEOUT_MS", "10000")\n'
    value, source = pf.resolve_lock_timeout_ms({}, src)
    assert value == "10000"
    assert "env.py" in source


def test_lock_timeout_reports_zero_when_env_py_sets_none():
    value, source = pf.resolve_lock_timeout_ms({}, "def do_run_migrations(c): pass\n")
    assert value == "0"
    assert "wait forever" in source


def test_lock_timeout_is_unknown_when_env_py_cannot_be_read():
    assert pf.resolve_lock_timeout_ms({}, None) == ("unknown", "could not determine")


# --------------------------------------------------------------------------- #
# The migration-harness analyser
# --------------------------------------------------------------------------- #

_BROKEN_ENV_PY = '''
LOCK_TIMEOUT_MS = os.environ.get("ALEMBIC_LOCK_TIMEOUT_MS", "10000")


def do_run_migrations(connection: Connection) -> None:
    if LOCK_TIMEOUT_MS and LOCK_TIMEOUT_MS != "0":
        connection.exec_driver_sql(f"SET lock_timeout = {int(LOCK_TIMEOUT_MS)}")
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()
'''

_FIXED_ENV_PY = '''
LOCK_TIMEOUT_MS = os.environ.get("ALEMBIC_LOCK_TIMEOUT_MS", "10000")


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()
'''


def test_harness_findings_flags_sql_before_begin_transaction():
    """The bug: `alembic upgrade` logs the whole chain, exits 0, and commits nothing.

    Reproduced against a throwaway database: with this form, `alembic upgrade 0018`
    reported every revision applied and left the database with ZERO tables and no
    alembic_version; with ALEMBIC_LOCK_TIMEOUT_MS=0 (which skips the statement) the same
    command left 25 tables and version 0018.
    """
    findings = pf.harness_findings(_BROKEN_ENV_PY)
    assert len(findings) == 1
    assert "connection.exec_driver_sql" in findings[0]
    assert "before context.begin_transaction()" in findings[0]


def test_harness_findings_clean_when_the_timeout_is_set_on_the_engine_instead():
    assert pf.harness_findings(_FIXED_ENV_PY) == []


@pytest.mark.parametrize("method", ["execute", "exec_driver_sql", "scalar", "scalars", "begin"])
def test_harness_findings_covers_every_autobegin_method(method):
    src = f"def do_run_migrations(connection):\n    connection.{method}('x')\n"
    assert len(pf.harness_findings(src)) == 1


def test_harness_findings_ignores_calls_on_something_other_than_the_connection():
    src = "def do_run_migrations(connection):\n    other.execute('x')\n    context.configure(1)\n"
    assert pf.harness_findings(src) == []


def test_harness_findings_ignores_other_functions():
    src = "def run_migrations_offline():\n    connection.execute('x')\n"
    assert pf.harness_findings(src) == []


def test_harness_findings_survives_a_syntax_error():
    findings = pf.harness_findings("def broken(:\n")
    assert len(findings) == 1
    assert "could not parse" in findings[0]


def test_the_real_env_py_in_this_tree_is_clean():
    """Regression guard. This file has carried the bug once; it must not again."""
    src = pf.read_env_py()
    assert src is not None, "alembic/env.py should be readable from the repo root"
    assert pf.harness_findings(src) == []


# --------------------------------------------------------------------------- #
# Blocking-session classification
# --------------------------------------------------------------------------- #


def _session(state="active", xact_age_s=0.0, pid=1):
    return {
        "pid": pid,
        "state": state,
        "usename": "copi",
        "application_name": "",
        "xact_age_s": xact_age_s,
        "query_age_s": xact_age_s,
        "query": "SELECT 1",
        "holds_agent_messages_lock": False,
    }


def test_no_sessions_passes():
    assert pf.blocking_sessions_status([])[0] == pf.PASS


@pytest.mark.parametrize("age", [0.01, 1.0, 3600.0])
def test_idle_in_transaction_blocks_at_any_age(age):
    status, detail = pf.blocking_sessions_status([_session("idle in transaction", age)])
    assert status == pf.BLOCK
    assert "queues ahead of new readers" in detail


def test_idle_in_transaction_aborted_also_blocks():
    status, _ = pf.blocking_sessions_status([_session("idle in transaction (aborted)", 2.0)])
    assert status == pf.BLOCK


def test_a_long_open_transaction_blocks():
    status, detail = pf.blocking_sessions_status(
        [_session("active", pf.DEFAULT_MAX_TOLERABLE_XACT_AGE_S + 1)]
    )
    assert status == pf.BLOCK
    assert "open longer than" in detail


def test_a_short_open_transaction_only_warns():
    """A sub-threshold query releases its lock on its own; blocking on it is crying wolf."""
    status, _ = pf.blocking_sessions_status(
        [_session("active", pf.DEFAULT_MAX_TOLERABLE_XACT_AGE_S - 1)]
    )
    assert status == pf.WARN


def test_an_active_session_with_no_transaction_only_warns():
    status, detail = pf.blocking_sessions_status([_session("active", 0.0)])
    assert status == pf.WARN
    assert "blocked (not blocking)" in detail


def test_the_threshold_is_configurable():
    session = [_session("active", 4.0)]
    assert pf.blocking_sessions_status(session, max_xact_age_s=10.0)[0] == pf.WARN
    assert pf.blocking_sessions_status(session, max_xact_age_s=1.0)[0] == pf.BLOCK


# --------------------------------------------------------------------------- #
# Backup verdict table
# --------------------------------------------------------------------------- #


def _good_backup(**over):
    facts = pf.BackupFacts(
        path="/tmp/copi.sql.gz",
        exists=True,
        size_bytes=8_000,
        age_hours=1.0,
        fmt="gzip",
        scanned=True,
        has_agent_messages_ddl=True,
        has_agent_messages_data=True,
        live_agent_messages_rows=1_000,
    )
    for k, v in over.items():
        setattr(facts, k, v)
    return facts


def test_a_recent_data_bearing_dump_passes():
    status, notes = pf.evaluate_backup(_good_backup())
    assert status == pf.PASS
    assert "data section present" in notes[0]


def test_no_backup_blocks_and_says_why_rollback_needs_one():
    status, notes = pf.evaluate_backup(pf.BackupFacts())
    assert status == pf.BLOCK
    assert "no backup found" in notes[0]
    assert any("pg_dump" in n for n in notes)


def test_a_stale_backup_blocks():
    status, notes = pf.evaluate_backup(_good_backup(age_hours=48.0), max_age_hours=24.0)
    assert status == pf.BLOCK
    assert "48.0h old" in notes[0]


def test_a_backup_exactly_at_the_age_threshold_is_accepted():
    assert pf.evaluate_backup(_good_backup(age_hours=24.0), max_age_hours=24.0)[0] == pf.PASS


def test_a_truncated_backup_blocks_on_size():
    status, notes = pf.evaluate_backup(_good_backup(size_bytes=200), min_bytes=1024)
    assert status == pf.BLOCK
    assert "under the" in notes[0]


def test_an_unreadable_backup_blocks():
    """A truncated gzip raises EOFError, not OSError; inspect_backup records it here."""
    status, notes = pf.evaluate_backup(
        _good_backup(read_error="EOFError: Compressed file ended before the end-of-stream marker")
    )
    assert status == pf.BLOCK
    assert "EOFError" in notes[0]


def test_an_unrecognisable_file_blocks():
    status, notes = pf.evaluate_backup(_good_backup(fmt="unknown"))
    assert status == pf.BLOCK
    assert "not a recognisable pg_dump output" in notes[0]


def test_a_dump_of_some_other_database_blocks():
    status, notes = pf.evaluate_backup(_good_backup(has_agent_messages_ddl=False))
    assert status == pf.BLOCK
    assert "not a dump of this database" in notes[0]


def test_a_schema_only_dump_blocks_when_the_live_table_has_rows():
    status, notes = pf.evaluate_backup(
        _good_backup(has_agent_messages_data=False, live_agent_messages_rows=42)
    )
    assert status == pf.BLOCK
    assert "--schema-only" in notes[0]


def test_a_dump_with_no_data_section_is_fine_when_the_table_is_genuinely_empty():
    """Not crying wolf: an empty agent_messages produces no COPY section, correctly."""
    status, _ = pf.evaluate_backup(
        _good_backup(has_agent_messages_data=False, live_agent_messages_rows=0)
    )
    assert status == pf.PASS


def test_a_custom_format_archive_warns_because_pg_restore_is_not_installed():
    status, notes = pf.evaluate_backup(_good_backup(fmt="custom"))
    assert status == pf.WARN
    assert "pg_restore" in notes[0]


def test_the_override_warns_loudly_and_never_passes():
    status, notes = pf.evaluate_backup(pf.BackupFacts(override_reason="EBS snapshot 20:00Z"))
    assert status == pf.WARN
    assert "EBS snapshot 20:00Z" in notes[0]
    assert "destroys agent_messages.content" in notes[0]


def test_backup_thresholds_are_the_documented_defaults():
    assert pf.DEFAULT_BACKUP_MAX_AGE_HOURS == 24.0
    assert pf.DEFAULT_BACKUP_MIN_BYTES == 1024


# --------------------------------------------------------------------------- #
# Dump scanning and discovery (filesystem only, no database)
# --------------------------------------------------------------------------- #

_PLAIN_DUMP_WITH_DATA = """\
--
-- PostgreSQL database dump
--
CREATE TABLE public.agent_messages (id uuid NOT NULL);
COPY public.agent_messages (id, content) FROM stdin;
1\thello
\\.
"""

_PLAIN_DUMP_SCHEMA_ONLY = """\
--
-- PostgreSQL database dump
--
CREATE TABLE public.agent_messages (id uuid NOT NULL);
CREATE INDEX ix_agent_messages_run_posted ON public.agent_messages USING btree (id);
"""


def test_scan_dump_text_finds_a_copy_data_section():
    assert pf.scan_dump_text(_PLAIN_DUMP_WITH_DATA) == (True, True)


def test_scan_dump_text_distinguishes_a_schema_only_dump():
    assert pf.scan_dump_text(_PLAIN_DUMP_SCHEMA_ONLY) == (True, False)


def test_scan_dump_text_finds_an_insert_style_data_section():
    body = "CREATE TABLE public.agent_messages (id uuid);\nINSERT INTO public.agent_messages VALUES (1);\n"
    assert pf.scan_dump_text(body) == (True, True)


def test_scan_dump_text_reports_nothing_for_an_unrelated_dump():
    assert pf.scan_dump_text("CREATE TABLE public.users (id uuid);\n") == (False, False)


def test_inspect_backup_records_a_truncated_gzip_instead_of_raising(tmp_path):
    """This crashed the whole script before the fix; a bad backup must be a finding."""
    import gzip

    good = tmp_path / "d.sql.gz"
    good.write_bytes(gzip.compress(_PLAIN_DUMP_WITH_DATA.encode()))
    truncated = tmp_path / "t.sql.gz"
    truncated.write_bytes(good.read_bytes()[:20])

    facts = pf.inspect_backup(truncated, live_rows=5, override=None)
    assert facts.exists
    assert facts.fmt == "gzip"
    assert facts.read_error is not None
    assert pf.evaluate_backup(facts)[0] == pf.BLOCK


def test_inspect_backup_reads_a_real_gzipped_plain_dump(tmp_path):
    import gzip

    p = tmp_path / "d.sql.gz"
    p.write_bytes(gzip.compress(_PLAIN_DUMP_WITH_DATA.encode()))
    facts = pf.inspect_backup(p, live_rows=5, override=None)
    assert (facts.fmt, facts.has_agent_messages_ddl, facts.has_agent_messages_data) == (
        "gzip",
        True,
        True,
    )
    # min_bytes=1: this hand-written dump gzips to a couple of hundred bytes, well under
    # the production floor, and the floor is not what is under test here.
    assert pf.evaluate_backup(facts, min_bytes=1)[0] == pf.PASS


def test_inspect_backup_sniffs_the_custom_format_magic(tmp_path):
    p = tmp_path / "d.dump"
    p.write_bytes(b"PGDMP" + b"\x00" * 4096)
    assert pf.inspect_backup(p, live_rows=5, override=None).fmt == "custom"


def test_inspect_backup_marks_a_non_dump_as_unknown(tmp_path):
    p = tmp_path / "notes.txt"
    p.write_text("just some notes\n" * 100)
    assert pf.inspect_backup(p, live_rows=5, override=None).fmt == "unknown"


def test_inspect_backup_on_a_missing_path_reports_not_exists(tmp_path):
    facts = pf.inspect_backup(tmp_path / "nope.sql.gz", live_rows=5, override=None)
    assert not facts.exists


def test_find_backup_takes_the_newest_file_in_a_directory(tmp_path):
    import os
    import time

    old = tmp_path / "old.sql.gz"
    new = tmp_path / "new.sql.gz"
    old.write_bytes(b"x" * 10)
    new.write_bytes(b"y" * 10)
    now = time.time()
    os.utime(old, (now - 7200, now - 7200))
    os.utime(new, (now - 60, now - 60))
    assert pf.find_backup(str(tmp_path)) == new


def test_find_backup_ignores_files_that_are_not_dumps(tmp_path):
    (tmp_path / "readme.md").write_text("hi")
    assert pf.find_backup(str(tmp_path)) is None


def test_find_backup_accepts_a_file_path_directly(tmp_path):
    p = tmp_path / "explicit.sql"
    p.write_text("x")
    assert pf.find_backup(str(p)) == p


def test_find_backup_returns_none_for_a_path_that_does_not_exist(tmp_path):
    assert pf.find_backup(str(tmp_path / "missing.sql.gz")) is None


# --------------------------------------------------------------------------- #
# Legacy-row inventory
# --------------------------------------------------------------------------- #


def test_legacy_inventory_passes_when_nothing_will_be_empty():
    assert pf.legacy_inventory_status(0, 0)[0] == pf.PASS


def test_legacy_inventory_names_slack_recoverable_rows():
    status, note = pf.legacy_inventory_status(12, 0)
    assert status == pf.WARN
    assert "12 Slack-recoverable" in note
    assert "UNRECOVERABLE" not in note


def test_legacy_inventory_shouts_about_permanently_unrecoverable_rows():
    status, note = pf.legacy_inventory_status(0, 7)
    assert status == pf.WARN
    assert "7 PERMANENTLY UNRECOVERABLE" in note


def test_legacy_inventory_reports_both_buckets_separately():
    _, note = pf.legacy_inventory_status(3, 4)
    assert "3 Slack-recoverable" in note
    assert "4 PERMANENTLY UNRECOVERABLE" in note


# --------------------------------------------------------------------------- #
# Row-count comparison (the preflight -> postflight handoff)
# --------------------------------------------------------------------------- #


def test_identical_counts_compare_clean():
    counts = {"users": 3, "agent_messages": 18}
    ok, problems = pf.compare_row_counts(counts, dict(counts))
    assert ok and problems == []


def test_row_loss_always_fails():
    ok, problems = pf.compare_row_counts({"agent_messages": 18}, {"agent_messages": 17})
    assert not ok
    assert "1 rows LOST" in problems[0]


def test_row_loss_fails_even_with_allow_row_growth():
    ok, _ = pf.compare_row_counts(
        {"agent_messages": 18}, {"agent_messages": 17}, allow_growth=True
    )
    assert not ok


def test_row_growth_fails_by_default_because_the_migration_inserts_nothing():
    ok, problems = pf.compare_row_counts({"agent_messages": 18}, {"agent_messages": 19})
    assert not ok
    assert "a writer was live" in problems[0]


def test_row_growth_can_be_allowed_explicitly():
    ok, problems = pf.compare_row_counts(
        {"agent_messages": 18}, {"agent_messages": 19}, allow_growth=True
    )
    assert ok and problems == []


def test_a_table_that_disappeared_fails():
    ok, problems = pf.compare_row_counts({"users": 3}, {})
    assert not ok
    assert "now MISSING" in problems[0]


_COHORT_TABLES = {"cohorts": 0, "cohort_memberships": 0, "cohort_audit_events": 0}


def test_tables_the_chain_creates_are_not_flagged_as_unexpected():
    """0020 creates pi_dm_messages and 0022 creates three cohort tables, so they are
    absent from a 0019 snapshot by construction. Flagging them would be a false failure
    on every single successful migration."""
    ok, problems = pf.compare_row_counts(
        {"users": 3},
        {"users": 3, "pi_dm_messages": 0, **_COHORT_TABLES},
        expected_new=pf.tables_created_between("0019", "0023"),
    )
    assert ok and problems == []


def test_a_table_the_chain_does_not_create_is_still_flagged():
    ok, problems = pf.compare_row_counts(
        {"users": 3},
        {"users": 3, "mystery": 9, "pi_dm_messages": 0, **_COHORT_TABLES},
        expected_new=pf.tables_created_between("0019", "0023"),
    )
    assert not ok
    assert len(problems) == 1
    assert "did not exist before" in problems[0]


def test_tables_created_between_is_every_planned_table_in_the_span():
    assert pf.tables_created_between("0050", "0051") == {
        "assessment_chat_turns",
        "assessment_chat_usage",
    }
    assert pf.tables_created_between("0051", "0051") == frozenset()
    assert not hasattr(po, "CHAIN_CREATED_TABLES")


def test_a_correct_0050_to_0051_upgrade_compares_clean():
    """Repro E10's inputs (docs/audits/2026-09-24-comment-cleanup-rca/repro.sh): before
    this was derived per span, a correct 0050 -> 0051 upgrade FAILED here and postflight
    told the operator to restore."""
    result = pf.compare_row_counts(
        {"users": 3},
        {"users": 3, "assessment_chat_turns": 0, "assessment_chat_usage": 0},
        expected_new=pf.tables_created_between("0050", "0051"),
    )
    assert result == (True, [])


def test_a_created_table_missing_after_the_upgrade_fails():
    """A table the span creates, absent from BOTH counts, used to never be visited."""
    ok, problems = pf.compare_row_counts(
        {"users": 3},
        {"users": 3, "assessment_chat_turns": 0},
        expected_new=pf.tables_created_between("0050", "0051"),
    )
    assert not ok
    assert problems == [
        "assessment_chat_usage: this migration creates the table, but it is MISSING "
        "after the upgrade"
    ]


def test_a_created_table_missing_fails_even_with_allow_row_growth():
    ok, _ = pf.compare_row_counts(
        {"users": 3},
        {"users": 3},
        allow_growth=True,
        expected_new=pf.tables_created_between("0050", "0051"),
    )
    assert not ok


def test_a_new_table_with_rows_is_flagged():
    before = {"users": 3}
    after = {"users": 3, "assessment_chat_turns": 2, "assessment_chat_usage": 0}
    new = pf.tables_created_between("0050", "0051")
    ok, problems = pf.compare_row_counts(before, after, expected_new=new)
    assert not ok
    assert len(problems) == 1
    assert "assessment_chat_turns" in problems[0]
    assert "created by this migration but holds 2 rows" in problems[0]
    assert "a writer was live" in problems[0]
    # --allow-row-growth tolerates it, exactly as it tolerates growth elsewhere.
    assert pf.compare_row_counts(before, after, allow_growth=True, expected_new=new) == (
        True,
        [],
    )


def test_0026_drop_is_expected_from_a_pre_0026_start():
    created = pf.tables_created_between("0025", "0027")
    dropped = pf.tables_dropped_between("0025", "0027")
    assert created == {"assessment_drops"}
    assert dropped == {"grantbot_posted_foas"}
    before = {"users": 3, "grantbot_posted_foas": 5}
    ok, problems = pf.compare_row_counts(
        before, {"users": 3, "assessment_drops": 0},
        expected_new=created, expected_dropped=dropped,
    )
    assert ok and problems == []
    # The drop not having happened is a finding.
    ok, problems = pf.compare_row_counts(
        before, {"users": 3, "grantbot_posted_foas": 5, "assessment_drops": 0},
        expected_new=created, expected_dropped=dropped,
    )
    assert not ok
    assert "still exists" in problems[0]
    # From 0026 on the drop is behind us, so a missing table is loss again.
    assert pf.tables_dropped_between("0026", "0027") == frozenset()


def test_planned_drops_match_the_migration_files():
    """Drift guard for PLANNED_DROPS, the drop-side twin of the PLANNED_OBJECTS guard:
    every table an upgrade() body drops, and nothing else."""
    import re

    versions_dir = Path(__file__).resolve().parents[2] / "alembic" / "versions"
    drop_re = re.compile(r'drop_table\(\s*\n?\s*"([^"]+)"')
    raw_drop_re = re.compile(r'DROP TABLE (?:IF EXISTS )?"?(\w+)', re.I)
    found = set()
    for revision in pf.REVISION_ORDER[1:]:
        matches = list(versions_dir.glob(f"{revision}_*.py"))
        assert len(matches) == 1, (revision, matches)
        source = matches[0].read_text()
        upgrade = source.split("def upgrade()", 1)[1].split("def downgrade()", 1)[0]
        for name in drop_re.findall(upgrade) + raw_drop_re.findall(upgrade):
            found.add((revision, name))
    assert found == {(o.revision, o.name) for o in pf.PLANNED_DROPS}
    assert {o.kind for o in pf.PLANNED_DROPS} == {"table"}


# --------------------------------------------------------------------------- #
# URL handling
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "raw",
    [
        "postgresql://copi:copi@postgres:5432/copi",
        "postgres://copi:copi@postgres:5432/copi",
        "postgresql+psycopg2://copi:copi@postgres:5432/copi",
        "postgresql+psycopg://copi:copi@postgres:5432/copi",
        "postgresql+asyncpg://copi:copi@postgres:5432/copi",
    ],
)
def test_normalize_async_url_forces_the_asyncpg_driver(raw):
    out = pf.normalize_async_url(raw)
    assert out == "postgresql+asyncpg://copi:copi@postgres:5432/copi"


def test_normalize_async_url_leaves_an_unrecognised_scheme_alone():
    assert pf.normalize_async_url("sqlite+aiosqlite:///x.db") == "sqlite+aiosqlite:///x.db"


def test_redact_url_hides_the_password_but_keeps_the_rest():
    out = pf.redact_url("postgresql+asyncpg://copi:s3cret@postgres:5432/copi")
    assert out == "postgresql+asyncpg://copi:***@postgres:5432/copi"
    assert "s3cret" not in out


def test_redact_url_is_a_no_op_when_there_is_no_password():
    assert pf.redact_url("postgresql+asyncpg://postgres:5432/copi").count("***") == 0


# --------------------------------------------------------------------------- #
# Planned objects: the collision check's input
# --------------------------------------------------------------------------- #


def test_planned_objects_between_0018_and_the_target_is_everything():
    assert set(pf.planned_objects_between("0018", pf.DEFAULT_TARGET)) == set(pf.PLANNED_OBJECTS)


def test_planned_objects_between_0019_and_0023_excludes_what_0019_already_made():
    planned = pf.planned_objects_between("0019", "0023")
    names = {o.name for o in planned}
    # Already present at 0019, so their existence is correct rather than a collision.
    assert "content" not in names
    assert "uq_agent_messages_run_ts" not in names
    assert "ix_agent_messages_run_posted" not in names
    # Still to come.
    assert "pi_dm_messages" in names
    assert "cohorts" in names
    assert "ix_agent_messages_run_created" in names


def test_planned_objects_between_a_revision_and_itself_is_empty():
    assert pf.planned_objects_between("0023", "0023") == ()


def test_planned_objects_kinds_are_all_understood_by_the_collision_check():
    assert {o.kind for o in pf.PLANNED_OBJECTS} <= {
        "table",
        "column",
        "index",
        "constraint",
        "type",
    }


def test_every_planned_column_names_its_table():
    for obj in pf.PLANNED_OBJECTS:
        if obj.kind in {"column", "index", "constraint"}:
            assert obj.table, obj


def test_planned_objects_matches_what_the_migration_files_actually_create():
    """Drift guard: re-derive the object names from every revision in
    `REVISION_ORDER` and compare. Hardcoding the list keeps the check readable;
    this keeps it honest.

    It used to stop at 0025 — and `PLANNED_OBJECTS` itself then stopped at
    0034 while the head moved to 0038, silently: four revisions' worth of new
    columns and one index had no collision entry, and nothing failed. The
    range is derived from `REVISION_ORDER` now, so a new revision cannot be
    added to the chain without either listing its creations or failing here.

    `REVISION_ORDER[0]` (0018) is skipped, and that is not an exemption: it is
    the EARLIEST supported start (`SUPPORTED_START_REVISIONS`), so it has
    already been applied in every database preflight can run against and can
    never be among the pending revisions `planned_objects_between` returns.
    `PLANNED_OBJECTS` starts at 0019 by design.
    """
    import re

    versions_dir = Path(__file__).resolve().parents[2] / "alembic" / "versions"
    patterns = {
        "index": re.compile(r'create_index\(\s*\n?\s*"([^"]+)"'),
        "table": re.compile(r'create_table\(\s*\n?\s*"([^"]+)"'),
        "column": re.compile(r'add_column\(\s*\n?\s*"[^"]+",\s*\n?\s*sa\.Column\("([^"]+)"'),
        "constraint": re.compile(r'create_unique_constraint\(\s*\n?\s*"([^"]+)"'),
    }
    for revision in pf.REVISION_ORDER[1:]:
        matches = list(versions_dir.glob(f"{revision}_*.py"))
        assert len(matches) == 1, (revision, matches)
        source = matches[0].read_text()
        upgrade = source.split("def upgrade()", 1)[1].split("def downgrade()", 1)[0]
        # A drop-then-create under the same name sits in PLANNED_RECREATES instead
        # (test_planned_recreates_are_rebuilds_of_earlier_objects below).
        declared = {
            o.name for o in (*pf.PLANNED_OBJECTS, *pf.PLANNED_RECREATES)
            if o.revision == revision
        }
        for kind, pattern in patterns.items():
            found = set(pattern.findall(upgrade))
            missing = found - declared
            assert not missing, (
                f"{revision} creates {kind}(s) {sorted(missing)} that PLANNED_OBJECTS "
                "does not list — the collision check would miss them"
            )
        # Inline UniqueConstraint(...) inside create_table, plus inline sa.Enum types.
        for name in re.findall(r'sa\.UniqueConstraint\([^)]*name="([^"]+)"', upgrade):
            assert name in declared, (revision, name)
        for name in re.findall(r'name="([a-z_]+_enum)"', upgrade):
            assert name in declared, (revision, name)


# --------------------------------------------------------------------------- #
# The alembic script-directory guard (mirrors scripts/ci.sh, but relates it to the
# stamped revision). No database: check_alembic_scripts only reads files.
# --------------------------------------------------------------------------- #


def _fake_versions(tmp_path, revisions):
    """revisions: list of (revision_id, down_revision or None, filename)."""
    versions = tmp_path / "alembic" / "versions"
    versions.mkdir(parents=True)
    for rev, down, filename in revisions:
        down_literal = f'"{down}"' if down else "None"
        (versions / filename).write_text(
            f'revision: str = "{rev}"\ndown_revision: Union[str, None] = {down_literal}\n'
        )
    return tmp_path


LINEAR_TREE = [
    ("0018", "0017", "0018_a.py"),
    ("0019", "0018", "0019_b.py"),
    ("0020", "0019", "0020_c.py"),
    ("0017", None, "0017_root.py"),
]


async def test_alembic_scripts_passes_on_a_single_head_matching_the_target(monkeypatch, tmp_path):
    monkeypatch.setattr(pf, "REPO_ROOT", _fake_versions(tmp_path, LINEAR_TREE))
    title, status, detail, _rem, data = await pf.check_alembic_scripts("0018", "0020")
    assert status == pf.PASS
    assert data["heads"] == ["0020"]
    assert "4 migration files" in detail


async def test_alembic_scripts_blocks_on_duplicate_revision_ids(monkeypatch, tmp_path):
    """The historical case: 0019_agent_message_content.py and 0019_add_cohorts.py both
    declared revision = "0019". A targeted upgrade applies whichever sorts last and
    stamps the database as fully migrated."""
    tree = [*LINEAR_TREE, ("0019", "0018", "0019_add_cohorts.py")]
    monkeypatch.setattr(pf, "REPO_ROOT", _fake_versions(tmp_path, tree))
    _title, status, detail, rem, data = await pf.check_alembic_scripts("0018", "0020")
    assert status == pf.BLOCK
    assert "DUPLICATE revision ids" in detail
    assert "0019" in data["duplicates"]
    assert sorted(data["duplicates"]["0019"]) == ["0019_add_cohorts.py", "0019_b.py"]
    assert any("uniq -d" in r for r in rem)


async def test_alembic_scripts_blocks_on_two_heads(monkeypatch, tmp_path):
    tree = [*LINEAR_TREE, ("0021", "0019", "0021_branch.py")]
    monkeypatch.setattr(pf, "REPO_ROOT", _fake_versions(tmp_path, tree))
    _title, status, detail, _rem, data = await pf.check_alembic_scripts("0018", "0020")
    assert status == pf.BLOCK
    assert "Expected exactly one head" in detail
    assert sorted(data["heads"]) == ["0020", "0021"]


async def test_alembic_scripts_warns_when_the_head_is_not_the_requested_target(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(pf, "REPO_ROOT", _fake_versions(tmp_path, LINEAR_TREE))
    _title, status, detail, rem, _data = await pf.check_alembic_scripts("0018", "0019")
    assert status == pf.WARN
    assert "not the requested target" in detail
    assert any("--target 0020" in r for r in rem)


async def test_alembic_scripts_blocks_when_the_stamp_exists_in_no_migration_file(
    monkeypatch, tmp_path
):
    """A database migrated by a different branch: nothing here can be trusted about it."""
    monkeypatch.setattr(pf, "REPO_ROOT", _fake_versions(tmp_path, LINEAR_TREE))
    _title, status, detail, _rem, _data = await pf.check_alembic_scripts("0099", "0020")
    assert status == pf.BLOCK
    assert "which no migration file defines" in detail


async def test_alembic_scripts_tolerates_an_unstamped_database(monkeypatch, tmp_path):
    monkeypatch.setattr(pf, "REPO_ROOT", _fake_versions(tmp_path, LINEAR_TREE))
    _title, status, _detail, _rem, _data = await pf.check_alembic_scripts(None, "0020")
    assert status == pf.PASS


async def test_alembic_scripts_agrees_with_the_real_tree():
    """The live repo must have exactly one head and no duplicate ids — the same property
    scripts/ci.sh gates on, asserted here against the same files."""
    _title, status, _detail, _rem, data = await pf.check_alembic_scripts(None, pf.DEFAULT_TARGET)
    assert status == pf.PASS
    assert data["heads"] == [pf.DEFAULT_TARGET]


def test_revision_order_covers_the_supported_range():
    assert pf.REVISION_ORDER[0] == "0018"
    assert pf.REVISION_ORDER[-1] == pf.DEFAULT_TARGET
    assert list(pf.REVISION_ORDER) == sorted(pf.REVISION_ORDER)


# --------------------------------------------------------------------------- #
# Query builders
# --------------------------------------------------------------------------- #


def test_duplicate_groups_sql_finds_every_group_in_one_pass():
    sql = " ".join(pf.DUPLICATE_GROUPS_SQL.split())
    # All groups, not the first one: GROUP BY + HAVING, with no LIMIT anywhere.
    assert "GROUP BY simulation_run_id, message_ts" in sql
    assert "HAVING count(*) > 1" in sql
    assert "LIMIT" not in sql.upper()
    # The row ids, so the operator can act without a second query.
    assert "array_agg(id::text ORDER BY created_at, id)" in sql
    # NULL message_ts is exempt from a Postgres UNIQUE constraint, so including those
    # rows would report duplicates that cannot fail the migration.
    assert "WHERE message_ts IS NOT NULL" in sql


def test_the_remediation_sql_partitions_on_the_constraint_columns():
    for sql in (pf.DEDUPE_DELETE_SQL, pf.DEDUPE_NULL_SQL):
        assert "PARTITION BY simulation_run_id, message_ts" in sql
        assert "ORDER BY created_at, id" in sql
        assert "rn > 1" in sql
        # Wrapped in a transaction so a partial remediation cannot be left behind.
        assert sql.strip().startswith("--")
        assert "BEGIN;" in sql and "COMMIT;" in sql


def test_the_two_remediations_differ_in_exactly_the_destructive_step():
    assert "DELETE FROM agent_messages" in pf.DEDUPE_DELETE_SQL
    assert "DELETE FROM agent_messages" not in pf.DEDUPE_NULL_SQL
    assert "SET message_ts = NULL" in pf.DEDUPE_NULL_SQL


def test_blocking_sessions_sql_uses_to_regclass():
    """Regression guard. `'agent_messages'::regclass` raises UndefinedTable on a database
    that does not have the table yet, which crashed preflight instead of reporting."""
    sql = pf.BLOCKING_SESSIONS_SQL
    assert "to_regclass('public.agent_messages')" in sql
    # Comment lines mention the broken form on purpose; strip them before asserting.
    executable = "\n".join(
        line for line in sql.splitlines() if not line.strip().startswith("--")
    )
    assert "::regclass" not in executable


def test_blocking_sessions_sql_excludes_our_own_sessions():
    sql = pf.BLOCKING_SESSIONS_SQL
    assert "a.pid <> pg_backend_pid()" in sql
    assert ":app_name" in sql
    assert pf.APPLICATION_NAME


def test_existing_object_names_casts_relkind_to_text():
    """Regression guard for a check that failed OPEN.

    pg_class.relkind is Postgres' internal "char" type and asyncpg decodes it to BYTES,
    so `row["k"] == "r"` was always False and the table/index sets were always empty —
    every collision was reported as "none exists yet". Verified against a fixture with a
    pre-existing ix_agent_messages_run_posted, which really does abort migration 0019.
    """
    import inspect

    source = inspect.getsource(pf.existing_object_names)
    assert "c.relkind::text" in source
    assert "c.relkind AS k" not in source


def test_snapshot_row_counts_uses_exact_counts_not_reltuples():
    import inspect

    source = inspect.getsource(pf.snapshot_row_counts)
    assert "count(*)" in source
    assert "reltuples" not in source.split('"""')[2]


# --------------------------------------------------------------------------- #
# postflight's expectations
# --------------------------------------------------------------------------- #


def test_postflight_expects_agent_id_to_have_become_nullable():
    """0019 RELAXES agent_messages.agent_id. If postflight expected NOT NULL it would
    pass on a database where 0019 never ran."""
    spec = [c for c in po.EXPECTED_COLUMNS if c[:2] == ("agent_messages", "agent_id")]
    assert len(spec) == 1
    assert spec[0][3] is True


def test_postflight_expects_the_0023_columns_to_stay_nullable_and_unbackfilled():
    for column in ("synthesis_validated", "evidence_pmid_count", "evidence_pub_count"):
        spec = [c for c in po.EXPECTED_COLUMNS if c[:2] == ("researcher_profiles", column)]
        assert len(spec) == 1, column
        assert spec[0][3] is True, column


def test_postflight_pins_the_content_columns_as_not_null_with_their_server_defaults():
    expected = {
        "content": "''::text",
        "sender_name": "''::character varying",
        "is_bot": "true",
        "posted_at": "'0'::double precision",
    }
    for column, default in expected.items():
        spec = [c for c in po.EXPECTED_COLUMNS if c[:2] == ("agent_messages", column)]
        assert len(spec) == 1, column
        assert spec[0][3] is False, column
        assert spec[0][4] == default, column


def test_postflight_keeps_the_partial_predicate_in_the_expected_index_definition():
    """Without the predicate the index is a different, much larger object."""
    assert "WHERE (slack_ts IS NOT NULL)" in po.EXPECTED_INDEXES["ix_agent_messages_run_slack_ts"]


def test_postflight_expects_an_index_for_every_index_the_chain_creates():
    """The pin rule for every phase (I7 of the 2026-10-15 publication-handling design).
    For the revisions postflight verifies (po.VERIFIED_REVISIONS), every planned index is
    in EXPECTED_INDEXES and every planned constraint is in EXPECTED_INDEXES or
    EXPECTED_CONSTRAINTS: a CHECK or FK has no index. A later phase adds EXPECTED_*
    entries and VERIFIED_REVISIONS members for its migration; it does not split or
    replace this rule."""
    planned = [o for o in pf.PLANNED_OBJECTS if o.revision in po.VERIFIED_REVISIONS]
    indexes = {o.name for o in planned if o.kind == "index"}
    constraints = {o.name for o in planned if o.kind == "constraint"}
    assert indexes <= set(po.EXPECTED_INDEXES)
    assert constraints <= set(po.EXPECTED_INDEXES) | set(po.EXPECTED_CONSTRAINTS)


def test_postflight_pins_the_0062_and_0065_objects():
    assert {"0062", "0065"} <= set(po.VERIFIED_REVISIONS)
    assert {"ix_publications_excluded_by_user_id", "uq_publication_candidates_user_pmid",
            "ix_publication_candidates_decided_by_user_id",
            "uq_publications_user_doi_nopmid"} <= set(po.EXPECTED_INDEXES)
    assert {"fk_publications_excluded_by_user_id_users", "ck_publications_provenance",
            "uq_publication_candidates_user_pmid",
            "ck_publication_candidates_status"} <= set(po.EXPECTED_CONSTRAINTS)
    assert "publication_candidates" in po.EXPECTED_TABLES
    assert "WHERE (pmid IS NULL)" in po.EXPECTED_INDEXES["uq_publications_user_doi_nopmid"]


def test_postflight_expects_a_table_for_every_table_the_chain_creates():
    planned = {
        o.name for o in pf.PLANNED_OBJECTS
        if o.kind == "table" and o.revision in po.VERIFIED_REVISIONS
    }
    assert planned == set(po.EXPECTED_TABLES)


def test_postflight_expects_a_column_for_every_column_the_chain_creates():
    planned = {
        (o.table, o.name) for o in pf.PLANNED_OBJECTS
        if o.kind == "column" and o.revision in po.VERIFIED_REVISIONS
    }
    expected = {(t, c) for (t, c, _dt, _n, _d) in po.EXPECTED_COLUMNS}
    assert planned <= expected


def test_postflight_expects_the_enum_the_chain_creates():
    planned = {o.name for o in pf.PLANNED_OBJECTS if o.kind == "type"}
    assert planned == set(po.EXPECTED_ENUMS)
    assert po.EXPECTED_ENUMS["pi_dm_direction_enum"] == ("inbound", "outbound")


def test_enum_expectations_are_scoped_to_the_target():
    assert set(po.expected_enums_for("0041")) == {"pi_dm_direction_enum"}
    assert set(po.expected_enums_for("0042")) == set(po.EXPECTED_ENUMS)
    assert po.expected_enums_for("0019") == {}
    # An unknown target errs towards expecting every type.
    assert po.expected_enums_for("9999") == po.EXPECTED_ENUMS


def test_an_added_enum_label_is_expected_from_its_revision():
    """0074 adds ``system`` to the type 0042 created: postflight at 0074 expects it, and a
    run at 0073 does not (it would BLOCK a correctly migrated database either way)."""
    assert po.expected_enums_for("0074")["sim_command_enum"] == ("start", "stop", "system")
    assert po.expected_enums_for("0073")["sim_command_enum"] == ("start", "stop")
    assert po.expected_enums_for(pf.DEFAULT_TARGET) == po.EXPECTED_ENUMS


async def test_check_enums_passes_below_0042(monkeypatch):
    async def _fetch_all(_conn, _sql, **_params):
        return [{"name": "pi_dm_direction_enum", "labels": ["inbound", "outbound"]}]

    monkeypatch.setattr(po, "fetch_all", _fetch_all)
    _title, status, _detail, _rem, _data = await po.check_enums(None, "0041")
    assert status == po.PASS
    # Control: the same catalog at 0042 is missing both simulation-command types.
    _title, status, detail, _rem, _data = await po.check_enums(None, "0042")
    assert status == po.FAIL
    assert "sim_command_enum" in detail


_LIVE_URL = "postgresql+asyncpg://copi:s3cret@postgres:5432/copi"


def _write_snapshot(
    path,
    row_counts,
    current_revision="0050",
    target="0051",
    database_url="postgresql+asyncpg://copi:***@postgres:5432/copi",
):
    import json

    payload = {
        "kind": "preflight-snapshot",
        "row_counts": row_counts,
        "target": target,
        "database_url": database_url,
        "database_identity": pf.database_identity(database_url),
    }
    if current_revision is not None:
        payload["current_revision"] = current_revision
    path.write_text(json.dumps(payload))
    return str(path)


def _stub_live_counts(monkeypatch, counts):
    async def _snapshot_row_counts(_conn):
        return dict(counts)

    monkeypatch.setattr(pf, "snapshot_row_counts", _snapshot_row_counts)


async def test_row_count_check_passes_a_correct_0050_to_0051_upgrade(monkeypatch, tmp_path):
    _stub_live_counts(
        monkeypatch, {"users": 3, "assessment_chat_turns": 0, "assessment_chat_usage": 0}
    )
    snap = _write_snapshot(tmp_path / "snap.json", {"users": 3})
    _title, status, _detail, _rem, data = await po.check_row_counts(
        None, snap, False, "0051", _LIVE_URL
    )
    assert status == po.PASS, data["problems"]
    assert data["expected_new"] == ["assessment_chat_turns", "assessment_chat_usage"]


async def test_row_count_check_fails_when_a_created_table_is_missing(monkeypatch, tmp_path):
    _stub_live_counts(monkeypatch, {"users": 3, "assessment_chat_turns": 0})
    snap = _write_snapshot(tmp_path / "snap.json", {"users": 3})
    _title, status, detail, _rem, data = await po.check_row_counts(
        None, snap, False, "0051", _LIVE_URL
    )
    assert status == po.FAIL
    assert data["problems"] == [
        "assessment_chat_usage: this migration creates the table, but it is MISSING "
        "after the upgrade"
    ]
    assert "assessment_chat_usage" in detail


async def test_row_count_check_fails_on_a_snapshot_of_a_different_database(
    monkeypatch, tmp_path
):
    """A rehearsal snapshot against a scratch DSN must not be compared with production."""
    _stub_live_counts(
        monkeypatch, {"users": 3, "assessment_chat_turns": 0, "assessment_chat_usage": 0}
    )
    for other in (
        "postgresql+asyncpg://copi:***@postgres:5432/copi_x1",  # other database name
        "postgresql+asyncpg://copi:***@scratch-host:5432/copi",  # other host
    ):
        snap = _write_snapshot(tmp_path / "snap.json", {"users": 3}, database_url=other)
        _title, status, detail, _rem, data = await po.check_row_counts(
            None, snap, False, "0051", _LIVE_URL
        )
        assert status == po.FAIL, other
        assert "different databases" in detail
        assert "s3cret" not in detail
        assert data["snapshot_identity"] != data["live_identity"]


async def test_row_count_check_ignores_the_password_and_a_default_port(monkeypatch, tmp_path):
    _stub_live_counts(
        monkeypatch, {"users": 3, "assessment_chat_turns": 0, "assessment_chat_usage": 0}
    )
    snap = _write_snapshot(
        tmp_path / "snap.json",
        {"users": 3},
        database_url="postgresql+asyncpg://copi:***@postgres/copi",
    )
    _title, status, _detail, _rem, data = await po.check_row_counts(
        None, snap, False, "0051", "postgresql+asyncpg://copi:rotated@postgres:5432/copi"
    )
    assert status == po.PASS, data


async def test_row_count_check_falls_back_to_the_recorded_url_for_identity(
    monkeypatch, tmp_path
):
    import json

    _stub_live_counts(monkeypatch, {"users": 3})
    path = tmp_path / "snap.json"
    snap = _write_snapshot(
        path, {"users": 3}, database_url="postgresql+asyncpg://copi:***@elsewhere:5432/copi"
    )
    payload = json.loads(path.read_text())
    del payload["database_identity"]
    path.write_text(json.dumps(payload))
    _title, status, detail, _rem, _data = await po.check_row_counts(
        None, snap, False, "0050", _LIVE_URL
    )
    assert status == po.FAIL
    assert "elsewhere" in detail


async def test_row_count_check_fails_when_the_snapshot_names_no_database(
    monkeypatch, tmp_path
):
    import json

    _stub_live_counts(monkeypatch, {"users": 3})
    path = tmp_path / "snap.json"
    snap = _write_snapshot(path, {"users": 3})
    payload = json.loads(path.read_text())
    del payload["database_identity"]
    del payload["database_url"]
    path.write_text(json.dumps(payload))
    _title, status, detail, _rem, _data = await po.check_row_counts(
        None, snap, False, "0051", _LIVE_URL
    )
    assert status == po.FAIL
    assert "no database identity" in detail


async def test_row_count_check_warns_when_the_snapshot_target_differs(monkeypatch, tmp_path):
    _stub_live_counts(
        monkeypatch, {"users": 3, "assessment_chat_turns": 0, "assessment_chat_usage": 0}
    )
    snap = _write_snapshot(tmp_path / "snap.json", {"users": 3}, target="0050")
    _title, status, detail, rem, data = await po.check_row_counts(
        None, snap, False, "0051", _LIVE_URL
    )
    assert status == po.WARN
    assert "snapshot target is '0050' but --target is '0051'" in detail
    assert any("--target 0051" in r for r in rem)
    assert data["snapshot_target"] == "0050"


async def test_a_target_mismatch_does_not_soften_a_row_count_failure(monkeypatch, tmp_path):
    _stub_live_counts(monkeypatch, {"users": 2, "assessment_chat_turns": 0})
    snap = _write_snapshot(tmp_path / "snap.json", {"users": 3}, target="0050")
    _title, status, detail, _rem, _data = await po.check_row_counts(
        None, snap, False, "0051", _LIVE_URL
    )
    assert status == po.FAIL
    assert "LOST" in detail and "snapshot target" in detail


def test_database_identity_keeps_host_port_and_name_but_not_credentials():
    assert pf.database_identity("postgresql+asyncpg://copi:s3cret@Postgres:6543/copi_a3") == {
        "host": "postgres",
        "port": 6543,
        "database": "copi_a3",
    }
    assert pf.database_identity("postgresql+asyncpg://copi:***@postgres/copi")["port"] == 5432


async def test_row_count_check_fails_without_a_snapshot_revision(monkeypatch, tmp_path):
    _stub_live_counts(monkeypatch, {"users": 3})
    snap = _write_snapshot(tmp_path / "snap.json", {"users": 3}, current_revision=None)
    _title, status, detail, _rem, _data = await po.check_row_counts(
        None, snap, False, "0051", _LIVE_URL
    )
    assert status == po.FAIL
    assert "current_revision" in detail


def test_must_be_non_null_is_derived_from_expected_columns():
    assert set(po.MUST_BE_NON_NULL) == {
        (t, c) for (t, c, _dt, nullable, _d) in po.EXPECTED_COLUMNS if not nullable
    }
    assert ("agent_messages", "content") in po.MUST_BE_NON_NULL
    assert ("agent_messages", "agent_id") not in po.MUST_BE_NON_NULL


def test_drift_classification_fails_on_what_a_dropped_object_produces():
    """Sabotage-verified: dropping a column yields add_column, dropping an index yields
    add_index, relaxing a NOT NULL yields modify_nullable."""
    for op in ("add_column", "add_index", "add_table", "modify_nullable"):
        assert op in po.DRIFT_FAIL_OPS


def test_drift_classification_ignores_only_the_pre_existing_noise():
    """25 differences are reported on a correctly migrated database; all are the DB
    having something the ORM never declared, which is harmless."""
    for op in ("remove_index", "remove_constraint", "add_table_comment"):
        assert op in po.DRIFT_IGNORED_OPS
    assert not (po.DRIFT_FAIL_OPS & po.DRIFT_IGNORED_OPS)


def test_postflight_status_aliases_are_the_same_tokens_preflight_uses():
    assert (po.PASS, po.WARN, po.FAIL) == (pf.PASS, pf.WARN, pf.BLOCK)


# --------------------------------------------------------------------------- #
# CLI surface
# --------------------------------------------------------------------------- #


def test_preflight_parser_defaults():
    args = pf.build_parser().parse_args([])
    assert args.database_url is None
    # Derived, not re-pinned: the literal tripwire lives in
    # test_supported_start_revisions_are_exactly_the_documented_set, and a second
    # copy here only ever produced a third place to forget on a target bump.
    assert args.target == pf.DEFAULT_TARGET
    assert args.json is False
    assert args.snapshot is None
    assert args.backup_path is None
    assert args.backup_max_age_hours == pf.DEFAULT_BACKUP_MAX_AGE_HOURS
    assert args.backup_min_bytes == pf.DEFAULT_BACKUP_MIN_BYTES
    assert args.backup_verified_elsewhere is None
    assert args.max_xact_age_s == pf.DEFAULT_MAX_TOLERABLE_XACT_AGE_S
    assert args.statement_timeout_ms == 60_000


def test_preflight_parser_accepts_the_documented_interface():
    args = pf.build_parser().parse_args(
        [
            "--database-url",
            "postgresql://u:p@h:5432/d",
            "--target",
            "0022",
            "--json",
            "--snapshot",
            "/tmp/s.json",
            "--backup-path",
            "/tmp/b.sql.gz",
            "--backup-max-age-hours",
            "6",
            "--max-duplicate-groups",
            "5",
        ]
    )
    assert args.database_url == "postgresql://u:p@h:5432/d"
    assert args.target == "0022"
    assert args.json is True
    assert args.snapshot == "/tmp/s.json"
    assert args.backup_path == "/tmp/b.sql.gz"
    assert args.backup_max_age_hours == 6.0
    assert args.max_duplicate_groups == 5


def test_postflight_parser_defaults_and_shape():
    args = po.build_parser().parse_args([])
    assert args.database_url is None
    assert args.target == po.DEFAULT_TARGET
    assert args.json is False
    assert args.snapshot is None
    assert args.allow_row_growth is False


def test_postflight_parser_accepts_the_documented_interface():
    args = po.build_parser().parse_args(
        ["--database-url", "postgresql://u:p@h/d", "--target", "0023",
         "--json", "--snapshot", "/tmp/s.json", "--allow-row-growth"]
    )
    assert args.snapshot == "/tmp/s.json"
    assert args.allow_row_growth is True


def test_both_scripts_share_one_preflight_module_instance():
    """postflight loads preflight by path; two live copies would give two sets of
    dataclasses and two sets of constants that could silently disagree."""
    assert po._pf is pf


def test_resolve_database_url_prefers_the_cli_then_the_environment(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://e:e@h:5432/env_db")
    assert pf.resolve_database_url("postgresql://c:c@h:5432/cli_db").endswith("/cli_db")
    assert pf.resolve_database_url(None).endswith("/env_db")
    assert pf.resolve_database_url(None).startswith("postgresql+asyncpg://")


def test_write_snapshot_warns_when_no_path_is_given():
    class _Args:
        snapshot = None
        target = "0023"

    status, detail, remediation = pf.write_snapshot(
        _Args(), pf.Report("preflight"), {"users": 1}, "0018"
    )
    assert status == pf.WARN
    assert "postflight cannot compare" in detail
    assert any("--snapshot" in r for r in remediation)


def test_write_snapshot_round_trips_through_compare_row_counts(tmp_path):
    import json

    class _Args:
        target = "0023"

        def __init__(self, path):
            self.snapshot = str(path)

    counts = {"users": 3, "agent_messages": 18}
    report = pf.Report("preflight")
    # run_preflight stores the REDACTED url here; the identity must survive that.
    report.extra["database_url"] = pf.redact_url("postgresql+asyncpg://u:pw@h/copi")
    status, detail, _ = pf.write_snapshot(_Args(tmp_path / "snap.json"), report, counts, "0018")
    assert status == pf.PASS
    assert "18" in detail or "21" in detail
    payload = json.loads((tmp_path / "snap.json").read_text())
    assert payload["kind"] == "preflight-snapshot"
    assert payload["current_revision"] == "0018"
    assert payload["row_counts"] == counts
    assert payload["target"] == "0023"
    assert payload["database_identity"] == {"host": "h", "port": 5432, "database": "copi"}
    assert "pw" not in payload["database_url"]
    ok, problems = pf.compare_row_counts(payload["row_counts"], counts)
    assert ok and problems == []


def test_write_snapshot_blocks_when_the_path_is_not_writable(tmp_path):
    class _Args:
        target = "0023"
        snapshot = "/proc/definitely/not/writable/snap.json"

    status, detail, _ = pf.write_snapshot(_Args(), pf.Report("preflight"), {"users": 1}, "0018")
    assert status == pf.BLOCK
    assert "could not write snapshot" in detail


# --------------------------------------------------------------------------- #
# check_ambiguous_revision: THREE files in this repo's history declared 0019
#
# Enumerated from git rather than memory — every historical blob under
# alembic/versions/ was parsed for its declared revision id:
#
#   0019_agent_message_content.py     (a7659b4, this chain)   -> agent_messages.content
#   0019_add_cohorts.py               (b00b0e6, cohort-agent-isolation) -> cohorts
#   0019_add_hidden_to_proposals.py   (4037b79, coPI-podcast) -> thread_decisions.hidden
#
# Why naming the right one matters, measured on fixtures in each state:
#   * cohort 0019  -> `alembic upgrade 0023` dies at 0022 with DuplicateTableError,
#     revision stays 0019, nothing applied. Loud and safe.
#   * podcast 0019 -> `alembic upgrade 0023` EXITS 0 AND STAMPS 0023 while
#     agent_messages.content and uq_agent_messages_run_ts do not exist. Alembic
#     reports total success on a database the app cannot run against.
# The remediations are opposites (drop the cohort tables vs. leave the two `hidden`
# columns alone), so a check that guessed would send the operator the wrong way.
# --------------------------------------------------------------------------- #


def _stub_schema(monkeypatch, *, content: bool, cohorts: bool, hidden: bool) -> None:
    async def _column_exists(_conn, table: str, column: str) -> bool:
        if (table, column) == ("agent_messages", "content"):
            return content
        if (table, column) == ("thread_decisions", "hidden"):
            return hidden
        return False

    async def _table_exists(_conn, name: str) -> bool:
        return cohorts if name == "cohorts" else False

    monkeypatch.setattr(pf, "column_exists", _column_exists)
    monkeypatch.setattr(pf, "table_exists", _table_exists)


async def test_ambiguous_revision_is_not_applicable_away_from_0019(monkeypatch):
    _stub_schema(monkeypatch, content=False, cohorts=False, hidden=False)
    _title, status, detail, _rem, _data = await pf.check_ambiguous_revision(None, "0018")
    assert status == pf.PASS
    assert "not applicable" in detail


async def test_ambiguous_revision_passes_when_the_content_columns_are_present(monkeypatch):
    # The only state that may proceed. Note it passes even alongside the other
    # signatures: content present means the right 0019 ran, whatever else is there.
    _stub_schema(monkeypatch, content=True, cohorts=True, hidden=True)
    _title, status, detail, rem, data = await pf.check_ambiguous_revision(None, "0019")
    assert status == pf.PASS
    assert "0019_agent_message_content" in detail
    assert rem == []
    assert data["agent_messages.content"] is True


async def test_ambiguous_revision_names_the_cohort_0019_and_says_to_drop_its_tables(monkeypatch):
    _stub_schema(monkeypatch, content=False, cohorts=True, hidden=False)
    _title, status, detail, rem, _data = await pf.check_ambiguous_revision(None, "0019")
    joined = "\n".join(rem)
    assert status == pf.BLOCK
    assert "0019_add_cohorts" in detail
    assert "0019_add_hidden_to_proposals" not in detail
    assert "DROP TABLE IF EXISTS cohort_memberships, cohorts CASCADE;" in joined
    # It must warn about the specific way the upgrade fails, so the operator
    # recognises the DuplicateTableError when they see it.
    assert "0022" in joined


async def test_ambiguous_revision_names_the_podcast_0019_and_leaves_its_columns_alone(monkeypatch):
    _stub_schema(monkeypatch, content=False, cohorts=False, hidden=True)
    _title, status, detail, rem, _data = await pf.check_ambiguous_revision(None, "0019")
    joined = "\n".join(rem)
    assert status == pf.BLOCK
    assert "0019_add_hidden_to_proposals" in detail
    assert "0019_add_cohorts" not in detail
    # The opposite advice from the cohort case: these columns are orphaned but
    # harmless, so the remediation must NOT tell anyone to drop the cohort tables,
    # and must prefer leaving data in place.
    assert "cohort_memberships" not in joined
    assert "left in place" in joined


async def test_ambiguous_revision_refuses_to_guess_on_an_unknown_0019(monkeypatch):
    _stub_schema(monkeypatch, content=False, cohorts=False, hidden=False)
    _title, status, detail, rem, _data = await pf.check_ambiguous_revision(None, "0019")
    joined = "\n".join(rem)
    assert status == pf.BLOCK
    assert "unrecognised 0019" in detail
    # Failing closed is not enough: it must not hand over a remediation that was
    # written for a different database's history.
    assert "inspect the schema by hand" in joined
    assert "DROP TABLE" not in joined


async def test_ambiguous_revision_distinguishes_all_three_signatures(monkeypatch):
    """One assertion that the check actually probes three things, not two.

    Guards the regression where a third 0019 existed but the check only knew about
    two, so a podcast-0019 database was correctly blocked and then handed the
    cohort remediation.
    """
    seen = []
    for cohorts, hidden in ((True, False), (False, True), (False, False)):
        _stub_schema(monkeypatch, content=False, cohorts=cohorts, hidden=hidden)
        _t, status, detail, _rem, _d = await pf.check_ambiguous_revision(None, "0019")
        assert status == pf.BLOCK
        seen.append(detail)
    assert len(set(seen)) == 3, "each of the three states must be diagnosed differently"


# --------------------------------------------------------------------------- #
# 0056: sizing per altered table, postflight pins through head, drift enforcement
# --------------------------------------------------------------------------- #


def test_sizing_covers_every_altered_table():
    assert pf.tables_sized_between("0055", "0056") == [
        "agent_messages", "assessment_chat_usage", "jobs", "publications", "slack_app_provisions", "users"]
    assert "rubric_documents" not in pf.tables_sized_between("0055", "0056")  # created, nothing to size


def test_postflight_pins_reach_head():
    for name in ("uq_jobs_one_active_per_user_type", "uq_users_email_lower",
                 "ix_agent_messages_agent_phase", "ix_chat_usage_streaming"):
        assert name in po.EXPECTED_INDEXES
    for name in ("uq_slack_app_provisions_agent", "uq_publications_user_pmid"):
        assert name in po.EXPECTED_CONSTRAINTS
    assert "rubric_documents" in po.EXPECTED_TABLES


def test_drift_check_enforces_0056_objects():
    assert po.DRIFT_ENFORCED_NAMES == frozenset({
        "uq_jobs_one_active_per_user_type", "uq_slack_app_provisions_agent", "uq_publications_user_pmid",
        "uq_users_email_lower", "ix_agent_messages_agent_phase", "ix_chat_usage_streaming"})


async def test_sizing_reports_every_altered_table(monkeypatch):
    _stub_agent_messages(monkeypatch, 10)
    _title, _status, detail, _rem, data = await pf.check_sizing(None, "0055", "0056")
    assert sorted(data["sized_tables"]) == pf.tables_sized_between("0055", "0056")
    assert data["sized_tables"]["jobs"] == {"rows": 10, "heap_bytes": 50_000_000, "total_bytes": 50_000_000}
    assert "jobs: 10 rows" in detail


# --------------------------------------------------------------------------- #
# 0057: two nullable users columns
# --------------------------------------------------------------------------- #


def test_0057_sizes_only_users_and_takes_no_agent_messages_lock():
    assert pf.tables_sized_between("0056", "0057") == ["users"]
    assert pf.agent_messages_ddl_pending("0056", "0057") is False


# --------------------------------------------------------------------------- #
# 0058: gate reasons, pi_companies, and the rebuilt one-active-job index
# --------------------------------------------------------------------------- #


def test_0058_sizes_both_altered_tables_and_takes_no_agent_messages_lock():
    """The rebuilt index locks jobs and the new column locks opportunity_assessments;
    pi_companies is created, so there is nothing to size there."""
    assert pf.tables_sized_between("0057", "0058") == ["jobs", "opportunity_assessments"]
    assert pf.agent_messages_ddl_pending("0057", "0058") is False


def test_0058_plans_its_new_objects_and_not_the_rebuilt_index():
    planned = {(o.kind, o.name) for o in pf.planned_objects_between("0057", "0058")}
    assert planned == {
        ("column", "gating_rationales"),
        ("table", "pi_companies"),
        ("constraint", "uq_pi_companies_user_normalized_name"),
        ("constraint", "ck_pi_companies_pi_role"),
        ("constraint", "ck_pi_companies_funding_usd"),
        ("constraint", "ck_pi_companies_status"),
        ("constraint", "ck_pi_companies_origin"),
        ("index", "ix_pi_companies_user_id"),
    }


# --------------------------------------------------------------------------- #
# 0059: the chat's opening questions, drawer openings and question origins
# --------------------------------------------------------------------------- #


def test_0059_sizes_only_the_usage_ledger_and_takes_no_agent_messages_lock():
    """The new column locks assessment_chat_usage; both new tables are created."""
    assert pf.tables_sized_between("0058", "0059") == ["assessment_chat_usage"]
    assert pf.agent_messages_ddl_pending("0058", "0059") is False


def test_0059_plans_its_new_objects():
    planned = {(o.kind, o.name) for o in pf.planned_objects_between("0058", "0059")}
    assert planned == {
        ("column", "question_origin"),
        ("constraint", "ck_assessment_chat_usage_question_origin"),
        ("table", "assessment_chat_suggestions"),
        ("constraint", "uq_assessment_chat_suggestions_key"),
        ("constraint", "ck_assessment_chat_suggestions_tier"),
        ("constraint", "ck_assessment_chat_suggestions_status"),
        ("index", "ix_assessment_chat_suggestions_updated"),
        ("table", "assessment_chat_opens"),
        ("constraint", "ck_assessment_chat_opens_tier"),
        ("constraint", "ck_assessment_chat_opens_via"),
        ("index", "ix_assessment_chat_opens_user_id"),
        ("index", "ix_assessment_chat_opens_assessment_id"),
        ("index", "ix_assessment_chat_opens_created"),
    }


# --------------------------------------------------------------------------- #
# 0060: grant identity, ORCID fundings, job rerun requests
# --------------------------------------------------------------------------- #


def test_0060_sizes_jobs_pi_grants_and_users_and_takes_no_agent_messages_lock():
    assert pf.tables_sized_between("0059", "0060") == ["jobs", "pi_grants", "users"]
    assert pf.agent_messages_ddl_pending("0059", "0060") is False


def test_0060_plans_its_new_objects():
    planned = {(o.kind, o.name) for o in pf.planned_objects_between("0059", "0060")}
    assert planned == {
        ("column", "name_sanitized_at"),
        ("column", "rerun_requested_at"),
        ("column", "rerun_not_before"),
        ("column", "rerun_priority"),
        ("column", "vetoed_by_user_id"),
        ("constraint", "fk_pi_grants_vetoed_by_user_id_users"),
        ("index", "ix_pi_grants_vetoed_by_user_id"),
        ("table", "pi_grant_identity"),
        ("constraint", "ck_pi_grant_identity_status"),
        ("index", "ix_pi_grant_identity_pinned_by_user_id"),
        ("table", "pi_orcid_fundings"),
        ("constraint", "uq_pi_orcid_fundings_user_group"),
        ("index", "ix_pi_orcid_fundings_vetoed_by_user_id"),
    }


# --------------------------------------------------------------------------- #
# 0061: industry score coverage, company discovery COI usage and ledger
# --------------------------------------------------------------------------- #


def test_0061_sizes_pi_industry_scores_and_takes_no_agent_messages_lock():
    assert pf.tables_sized_between("0060", "0061") == ["pi_industry_scores"]
    assert pf.agent_messages_ddl_pending("0060", "0061") is False


def test_0061_plans_its_new_objects():
    planned = {(o.kind, o.name) for o in pf.planned_objects_between("0060", "0061")}
    assert planned == {
        ("column", "coverage"),
        ("table", "company_discovery_usage"),
        ("constraint", "ck_company_discovery_usage_status"),
        ("index", "ix_company_discovery_usage_created"),
        ("index", "ix_company_discovery_usage_user_id"),
        ("table", "company_discovery_coi_ledger"),
        ("constraint", "uq_company_discovery_coi_ledger_key"),
        ("constraint", "ck_company_discovery_coi_ledger_outcome"),
    }


def test_planned_recreates_are_rebuilds_of_earlier_objects():
    """A PLANNED_RECREATES entry is dropped and then created again in its revision's
    upgrade(), was created by an earlier revision's PLANNED_OBJECTS entry, and is not a
    PLANNED_OBJECTS entry of its own revision: there its pre-existence would read as a
    collision and BLOCK every correctly migrated database (the 0036/0039 notes)."""
    import re

    versions_dir = Path(__file__).resolve().parents[2] / "alembic" / "versions"
    assert pf.PLANNED_RECREATES, "control: 0058 rebuilds an index"
    for obj in pf.PLANNED_RECREATES:
        assert obj.kind == "index" and obj.table, obj
        (path,) = versions_dir.glob(f"{obj.revision}_*.py")
        upgrade = path.read_text().split("def upgrade()", 1)[1].split("def downgrade()", 1)[0]
        name = re.escape(obj.name)
        dropped = re.search(rf'drop_index\(\s*\n?\s*"{name}"', upgrade)
        created = re.search(rf'create_index\(\s*\n?\s*"{name}"', upgrade)
        assert dropped and created and dropped.start() < created.start(), obj
        earlier = [o for o in pf.PLANNED_OBJECTS if o.name == obj.name]
        assert earlier, obj
        assert all(
            pf.REVISION_ORDER.index(o.revision) < pf.REVISION_ORDER.index(obj.revision)
            for o in earlier
        ), obj


# --------------------------------------------------------------------------- #
# 0062: corpus provenance and review, profile drafts, persona export flag
# --------------------------------------------------------------------------- #


def test_0062_sizes_the_three_altered_tables_and_takes_no_agent_messages_lock():
    assert pf.tables_sized_between("0061", "0062") == [
        "agents", "publications", "researcher_profiles",
    ]
    assert pf.agent_messages_ddl_pending("0061", "0062") is False


def test_0062_plans_its_new_objects():
    planned = {(o.kind, o.name) for o in pf.planned_objects_between("0061", "0062")}
    assert planned == {
        ("column", "provenance"), ("column", "excluded_at"),
        ("column", "excluded_by_user_id"), ("column", "doi_verified"),
        ("constraint", "fk_publications_excluded_by_user_id_users"),
        ("index", "ix_publications_excluded_by_user_id"),
        ("constraint", "ck_publications_provenance"),
        ("table", "publication_candidates"),
        ("constraint", "uq_publication_candidates_user_pmid"),
        ("constraint", "ck_publication_candidates_status"),
        ("index", "ix_publication_candidates_decided_by_user_id"),
        ("column", "human_edited_at"), ("column", "evidence_flagged_count"),
        ("column", "persona_export_failed_at"),
    }


def test_postflight_pins_the_0069_objects():
    assert "0069" in po.VERIFIED_REVISIONS
    assert ("profile_revisions", "owner_user_id", "uuid", True, "") in po.EXPECTED_COLUMNS
    assert po.EXPECTED_INDEXES["ix_profile_revisions_owner_user_id"] == "USING btree (owner_user_id)"
    assert po.EXPECTED_CONSTRAINTS["fk_profile_revisions_owner_user_id_users"] == (
        "profile_revisions", "FOREIGN KEY (owner_user_id) REFERENCES users(id) ON DELETE CASCADE")


def test_0071_plans_its_new_objects():
    planned = {(o.kind, o.name) for o in pf.planned_objects_between("0070", "0071")}
    assert planned == {
        ("table", "hub_declines"),
        ("constraint", "uq_hub_declines_run_thread"),
        ("constraint", "ck_hub_declines_reason_length"),
    }


def test_0072_plans_its_new_objects():
    planned = {(o.kind, o.name) for o in pf.planned_objects_between("0071", "0072")}
    assert planned == {
        ("table", "interview_trajectories"),
        ("constraint", "uq_interview_trajectories_run_thread"),
        ("constraint", "ck_interview_trajectories_status"),
        ("index", "ix_interview_trajectories_updated"),
    }


def test_0073_plans_its_new_objects():
    planned = {(o.kind, o.name) for o in pf.planned_objects_between("0072", "0073")}
    assert planned == {
        ("table", "hub_projects"),
        ("table", "hub_project_calls"),
        ("table", "hub_project_clocks"),
        ("table", "hub_project_reviews"),
        ("constraint", "uq_hub_projects_run_agent_slot"),
        ("constraint", "ck_hub_projects_status"),
        ("constraint", "ck_hub_project_calls_status"),
        ("constraint", "uq_hub_project_clocks_run"),
        ("constraint", "uq_hub_project_reviews_project_reviewer"),
        ("constraint", "ck_hub_project_reviews_rating"),
        ("index", "ix_hub_projects_run_reply"),
        ("index", "ix_hub_project_calls_updated"),
        ("index", "ix_hub_project_calls_project"),
    }


def test_0074_plans_no_objects():
    """0074 only adds enum values, which create no object to collide with."""
    assert pf.planned_objects_between("0073", "0074") == ()


def test_0075_plans_the_assignment_table():
    """The table, its unique and its two indexes; its three foreign keys are inline and
    unnamed, as 0073's are, and postflight pins them by Postgres's default names."""
    planned = {(o.kind, o.name) for o in pf.planned_objects_between("0074", "0075")}
    assert planned == {
        ("table", "hub_project_review_assignments"),
        ("constraint", "uq_hub_project_review_assignment_once"),
        ("index", "ix_hub_project_review_assignments_project_id"),
        ("index", "ix_hub_project_review_assignments_assignee"),
    }


def test_0076_plans_project_chat_objects():
    planned = {
        (o.kind, o.table, o.name) for o in pf.planned_objects_between("0075", "0076")
    }
    assert planned == {
        ("column", "assessment_chat_turns", "project_id"),
        ("column", "assessment_chat_usage", "project_id"),
        ("column", "assessment_chat_usage", "subject"),
        ("column", "assessment_chat_opens", "project_id"),
        ("column", "assessment_chat_opens", "subject"),
        ("constraint", "assessment_chat_turns", "fk_assessment_chat_turns_project_id_hub_projects"),
        ("constraint", "assessment_chat_usage", "fk_assessment_chat_usage_project_id_hub_projects"),
        ("constraint", "assessment_chat_opens", "fk_assessment_chat_opens_project_id_hub_projects"),
        ("index", "assessment_chat_turns", "ix_assessment_chat_turns_project_conversation"),
        ("index", "assessment_chat_usage", "ix_assessment_chat_usage_project_id"),
        ("index", "assessment_chat_opens", "ix_assessment_chat_opens_project_id"),
        ("constraint", "assessment_chat_turns", "ck_assessment_chat_turns_one_subject"),
        ("constraint", "assessment_chat_usage", "ck_assessment_chat_usage_subject"),
        ("constraint", "assessment_chat_opens", "ck_assessment_chat_opens_subject"),
    }
    # 0076 creates no table: it alters the three chat tables.
    assert pf.tables_created_between("0075", "0076") == frozenset()


def test_postflight_pins_the_0071_objects():
    assert "0071" in po.VERIFIED_REVISIONS
    assert "hub_declines" in po.EXPECTED_TABLES
    assert ("hub_declines", "simulation_run_id", "uuid", False, "") in po.EXPECTED_COLUMNS
    assert ("hub_declines", "reason_text", "text", False, "") in po.EXPECTED_COLUMNS
    assert ("hub_declines", "summary_posted_at", "timestamp with time zone", True, "") in (
        po.EXPECTED_COLUMNS)
    assert po.EXPECTED_INDEXES["uq_hub_declines_run_thread"] == (
        "USING btree (simulation_run_id, thread_id)")
    assert po.EXPECTED_CONSTRAINTS["uq_hub_declines_run_thread"] == (
        "hub_declines", "UNIQUE (simulation_run_id, thread_id)")
    assert po.EXPECTED_CONSTRAINTS["ck_hub_declines_reason_length"] == (
        "hub_declines", "char_length(reason_text) <= 4000")
    assert po.EXPECTED_CONSTRAINTS["hub_declines_simulation_run_id_fkey"] == (
        "hub_declines", "REFERENCES simulation_runs(id) ON DELETE CASCADE")


def test_postflight_pins_the_0072_objects():
    assert "0072" in po.VERIFIED_REVISIONS
    assert "interview_trajectories" in po.EXPECTED_TABLES
    assert ("interview_trajectories", "simulation_run_id", "uuid", False, "") in (
        po.EXPECTED_COLUMNS)
    assert ("interview_trajectories", "attempts", "integer", False, "1") in po.EXPECTED_COLUMNS
    assert ("interview_trajectories", "lines", "jsonb", True, "") in po.EXPECTED_COLUMNS
    assert po.EXPECTED_INDEXES["uq_interview_trajectories_run_thread"] == (
        "USING btree (simulation_run_id, thread_id)")
    assert po.EXPECTED_INDEXES["ix_interview_trajectories_updated"] == "USING btree (updated_at)"
    assert po.EXPECTED_CONSTRAINTS["uq_interview_trajectories_run_thread"] == (
        "interview_trajectories", "UNIQUE (simulation_run_id, thread_id)")
    assert po.EXPECTED_CONSTRAINTS["ck_interview_trajectories_status"] == (
        "interview_trajectories", "'refused'")
    assert po.EXPECTED_CONSTRAINTS["interview_trajectories_simulation_run_id_fkey"] == (
        "interview_trajectories", "REFERENCES simulation_runs(id) ON DELETE CASCADE")


def test_postflight_pins_the_0073_objects():
    assert "0073" in po.VERIFIED_REVISIONS
    for table in ("hub_projects", "hub_project_calls", "hub_project_clocks", "hub_project_reviews"):
        assert table in po.EXPECTED_TABLES
    assert ("hub_projects", "reply_failures", "integer", False, "0") in po.EXPECTED_COLUMNS
    assert ("hub_project_reviews", "reviewer_user_id", "uuid", True, "") in po.EXPECTED_COLUMNS
    assert po.EXPECTED_CONSTRAINTS["hub_projects_simulation_run_id_fkey"] == (
        "hub_projects", "REFERENCES simulation_runs(id) ON DELETE CASCADE")
    assert po.EXPECTED_CONSTRAINTS["hub_project_calls_project_id_fkey"] == (
        "hub_project_calls", "REFERENCES hub_projects(id) ON DELETE CASCADE")
    assert po.EXPECTED_CONSTRAINTS["hub_project_clocks_simulation_run_id_fkey"] == (
        "hub_project_clocks", "REFERENCES simulation_runs(id) ON DELETE CASCADE")
    assert po.EXPECTED_CONSTRAINTS["hub_project_reviews_project_id_fkey"] == (
        "hub_project_reviews", "REFERENCES hub_projects(id) ON DELETE CASCADE")
    assert po.EXPECTED_CONSTRAINTS["hub_project_reviews_reviewer_user_id_fkey"] == (
        "hub_project_reviews", "REFERENCES users(id) ON DELETE SET NULL")


def test_postflight_pins_the_0075_objects():
    assert "0075" in po.VERIFIED_REVISIONS
    assert "hub_project_review_assignments" in po.EXPECTED_TABLES
    assert ("hub_project_review_assignments", "assignee_user_id", "uuid", False, "") in (
        po.EXPECTED_COLUMNS)
    assert ("hub_project_review_assignments", "assigned_by_user_id", "uuid", True, "") in (
        po.EXPECTED_COLUMNS)
    assert po.EXPECTED_INDEXES["uq_hub_project_review_assignment_once"] == (
        "USING btree (project_id, assignee_user_id)")
    assert po.EXPECTED_CONSTRAINTS["uq_hub_project_review_assignment_once"] == (
        "hub_project_review_assignments", "UNIQUE (project_id, assignee_user_id)")
    assert po.EXPECTED_CONSTRAINTS["hub_project_review_assignments_project_id_fkey"] == (
        "hub_project_review_assignments", "REFERENCES hub_projects(id) ON DELETE CASCADE")
    assert po.EXPECTED_CONSTRAINTS["hub_project_review_assignments_assignee_user_id_fkey"] == (
        "hub_project_review_assignments", "REFERENCES users(id) ON DELETE CASCADE")
    assert po.EXPECTED_CONSTRAINTS[
        "hub_project_review_assignments_assigned_by_user_id_fkey"
    ] == ("hub_project_review_assignments", "REFERENCES users(id) ON DELETE SET NULL")


def test_postflight_pins_the_0076_objects():
    assert "0076" in po.VERIFIED_REVISIONS
    # 0076 relaxes assessment_id: still NOT NULL means it did not really run.
    assert ("assessment_chat_turns", "assessment_id", "uuid", True, "") in po.EXPECTED_COLUMNS
    assert ("assessment_chat_usage", "subject", "character varying", True, "") in (
        po.EXPECTED_COLUMNS)
    assert po.EXPECTED_INDEXES["ix_assessment_chat_turns_project_conversation"] == (
        "USING btree (project_id, user_id, context_tier, created_at)")
    # 0078 widened this CHECK to its third subject column.
    assert po.EXPECTED_CONSTRAINTS["ck_assessment_chat_turns_one_subject"] == (
        "assessment_chat_turns",
        "num_nonnulls(assessment_id, project_id, landscape_opportunity_id) = 1")
    assert po.EXPECTED_CONSTRAINTS["fk_assessment_chat_turns_project_id_hub_projects"] == (
        "assessment_chat_turns",
        "FOREIGN KEY (project_id) REFERENCES hub_projects(id) ON DELETE CASCADE")
    for table in ("assessment_chat_usage", "assessment_chat_opens"):
        fk = f"fk_{table}_project_id_hub_projects"
        assert po.EXPECTED_CONSTRAINTS[fk] == (
            table, "FOREIGN KEY (project_id) REFERENCES hub_projects(id) ON DELETE SET NULL")
        check = "ck_" + table + "_subject"
        # Pinned by the last allowed value, which 0078 moved to 'landscape'.
        assert po.EXPECTED_CONSTRAINTS[check] == (table, "'landscape'")


def test_0077_plans_the_landscape_tables_and_alters_nothing():
    """0077 creates 42 landscape_* tables and touches no existing table, so it sizes none."""
    planned = pf.planned_objects_between("0076", "0077")
    tables = {o.name for o in planned if o.kind == "table"}
    assert len(tables) == 42
    assert all(t.startswith("landscape_") for t in tables)
    assert pf.tables_created_between("0076", "0077") == frozenset(tables)
    assert pf.tables_sized_between("0076", "0077") == []
    assert {o.table for o in planned if o.kind != "table"} <= tables
    assert ("index", "uq_landscape_epochs_one_active") in {(o.kind, o.name) for o in planned}


def test_postflight_pins_the_0077_objects():
    assert "0077" in po.VERIFIED_REVISIONS
    for name in ("landscape_documents", "landscape_epochs", "landscape_llm_calls"):
        assert name in po.EXPECTED_TABLES
    assert ("landscape_batches", "seq", "bigint", False, "") in po.EXPECTED_COLUMNS
    assert ("landscape_ideas", "evidence_status", "jsonb", True, "") in po.EXPECTED_COLUMNS
    assert po.EXPECTED_INDEXES["uq_landscape_epochs_one_active"] == "USING btree (status) WHERE ("
    assert po.EXPECTED_CONSTRAINTS["uq_landscape_ideas_epoch_key"] == (
        "landscape_ideas", "UNIQUE (epoch_id, idea_key)")
    assert po.EXPECTED_CONSTRAINTS["uq_landscape_llm_calls_batch_seq"] == (
        "landscape_llm_calls", "UNIQUE (batch_id, item_seq)")
    assert po.EXPECTED_CONSTRAINTS["landscape_documents_merged_into_fkey"] == (
        "landscape_documents", "REFERENCES landscape_documents(id) ON DELETE SET NULL")
    # Every column of every 0077 table is pinned, none with a simulation_run_id.
    pinned = {(t, c) for (t, c, _dt, _n, _d) in po.EXPECTED_COLUMNS if t.startswith("landscape_")}
    assert {t for t, _c in pinned} == {
        o.name for o in pf.planned_objects_between("0076", "0077") if o.kind == "table"}
    assert not any(c == "simulation_run_id" for _t, c in pinned)


def test_0079_adds_one_column_and_sizes_expert_judgments():
    """0079 adds landscape_deep_id with its named FK and index, and creates no table."""
    planned = pf.planned_objects_between("0078", "0079")
    assert {(o.kind, o.name, o.table) for o in planned} == {
        ("column", "landscape_deep_id", "landscape_expert_judgments"),
        ("constraint", "fk_landscape_expert_judgments_landscape_deep_id",
         "landscape_expert_judgments"),
        ("index", "ix_landscape_expert_judgments_landscape_deep_id",
         "landscape_expert_judgments"),
    }
    assert len(planned) == 3
    assert pf.tables_sized_between("0078", "0079") == ["landscape_expert_judgments"]
    assert pf.tables_created_between("0078", "0079") == frozenset()


def test_postflight_pins_the_0079_objects():
    assert "0079" in po.VERIFIED_REVISIONS
    assert ("landscape_expert_judgments", "landscape_deep_id", "uuid", True, "") in (
        po.EXPECTED_COLUMNS)
    assert po.EXPECTED_INDEXES["ix_landscape_expert_judgments_landscape_deep_id"] == (
        "USING btree (landscape_deep_id)")
    assert po.EXPECTED_CONSTRAINTS["fk_landscape_expert_judgments_landscape_deep_id"] == (
        "landscape_expert_judgments",
        "FOREIGN KEY (landscape_deep_id) REFERENCES landscape_deep(id) ON DELETE SET NULL")
