"""The rubric module and the landscaping extracts carry generic names (design
docs/specs/2026-12-10-scripps-minimal-rerun-design.md §5): the old names remain only in the
frozen rubric, its frozen snapshot and dated records."""
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OLD_NAMES = re.compile(r"blackbird_rubric|BlackbirdExtracts|load_blackbird_extracts")
# Where the old names may remain: the frozen rubric and its frozen snapshot, and dated records.
ALLOWED = (
    "prompts/rubric/blackbird-rubric.toml", "tests/characterization/__snapshots__/",
    "docs/plans/", "docs/audits/", "docs/rubric-review/", "docs/specs/",
    "tests/unit/test_generic_names.py",
)
# Documents under an allowed directory that this branch keeps current.
MAINTAINED = (
    "docs/specs/2026-11-20-landscaping-prompts.md",
    "docs/specs/2026-11-20-scripps-landscaping-design.md",
)


def _text_has(path: Path, pattern: re.Pattern) -> bool:
    """Whether the file's text matches; False for a file that is not UTF-8 text (an export)."""
    try:
        return pattern.search(path.read_text(encoding="utf-8")) is not None
    except (UnicodeDecodeError, FileNotFoundError):
        return False


def test_the_old_names_are_gone_outside_the_frozen_and_dated_files():
    # NUL-separated: a path with a space or a quoted character is still one path.
    files = [f for f in subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.split("\0") if f]
    assert len(files) > 1000 and all((ROOT / f).exists() for f in files[:50])
    hits = [
        f for f in files
        if (f in MAINTAINED or not f.startswith(ALLOWED))
        and (OLD_NAMES.search(f) or _text_has(ROOT / f, OLD_NAMES))
    ]
    assert hits == []


def test_the_renamed_module_exports_what_the_old_one_did():
    from src.services import screening_rubric

    for name in ("load_rubric", "parse_rubric", "render_rubric_markdown",
                 "render_stage_bar_markdown", "weighted_score", "band", "BANDING",
                 "RUBRIC_PATH", "RUBRIC_VERSION", "RUBRIC_CONTENT_HASH", "RubricError"):
        assert hasattr(screening_rubric, name), name
