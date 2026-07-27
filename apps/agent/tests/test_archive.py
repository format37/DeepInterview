"""Session archive tests.

The point of the archive is that a practice history survives a container
restart AND stays diffable across runs, so the two things worth guarding are
determinism and the flat metrics block a trend graph reads.
"""

from __future__ import annotations

import asyncio

import yaml

from deepinterview_agent.core.config import Settings
from deepinterview_agent.core.deps import build_deps
from deepinterview_agent.core.persistence.archive import (
    SCHEMA_VERSION,
    build_archive,
    build_metrics,
    dump_yaml,
    write_session_archive,
)
from deepinterview_agent.post import run_score
from deepinterview_agent.prep import run_prep
from deepinterview_agent.shared_models import (
    AnswerRecord,
    CodeSnapshot,
    LanguageMode,
    PrepRequest,
    ScoreRequest,
)

TRANSCRIPT = [
    {"role": "assistant", "text": "Write two_sum.", "question_id": "q1"},
    {"role": "user", "text": "I'd use a hash map.", "question_id": "q1"},
    {
        "role": "user",
        "text": "def two_sum(nums, target):\n    return []",
        "question_id": "q1",
        "kind": "code",
        "language": "python",
    },
]


def _scored_session(deps):
    session_id = asyncio.run(
        run_prep(
            PrepRequest(
                cv_url="Senior engineer, 9 years of Python and distributed systems.",
                jd_text="Senior Python engineer. Must have: Python, algorithms, Postgres.",
                company="Acme",
                language_mode=LanguageMode(primary="en", mixed=False),
                pacing_profile="deep",
            ),
            deps,
        )
    )
    ctx = asyncio.run(deps.repo.load_context(session_id))
    for question in ctx.plan.questions:
        ctx.answers.append(
            AnswerRecord(
                question_id=question.id,
                transcript="I partitioned by key and made the consumer idempotent.",
                started_at="2026-07-27T10:00:00Z",
                ended_at="2026-07-27T10:03:00Z",
            )
        )
    ctx.code_snapshots.append(
        CodeSnapshot(
            language="python",
            code="def two_sum(nums, target):\n    return []",
            at_sec=120.0,
            question_id=ctx.plan.questions[0].id,
        )
    )
    asyncio.run(deps.repo.save_context(session_id, ctx))
    asyncio.run(deps.repo.save_transcript(session_id, TRANSCRIPT))
    card = asyncio.run(run_score(ScoreRequest(session_id=session_id), deps))
    # The scorecard lives on the session ROW, not inside the context.
    return session_id, asyncio.run(deps.repo.load_context(session_id)), card


# --- determinism --------------------------------------------------------------


def test_same_input_yields_byte_identical_yaml() -> None:
    """The whole reason a diff between two runs is meaningful."""
    _, ctx, card = _scored_session(build_deps())
    first = dump_yaml(build_archive(ctx, TRANSCRIPT, "complete", card))
    second = dump_yaml(build_archive(ctx, TRANSCRIPT, "complete", card))
    assert first == second


def test_no_serialization_timestamp_leaks_in() -> None:
    """Nothing may change just because the file was written again."""
    _, ctx, card = _scored_session(build_deps())
    doc = build_archive(ctx, TRANSCRIPT, "complete", card)
    for key in ("generated_at", "written_at", "archived_at", "now"):
        assert key not in doc


def test_keys_are_sorted() -> None:
    _, ctx, card = _scored_session(build_deps())
    text = dump_yaml(build_archive(ctx, TRANSCRIPT, "complete", card))
    top_level = [
        line.split(":", 1)[0] for line in text.splitlines() if line and line[0].isalpha()
    ]
    assert top_level == sorted(top_level)


def test_output_parses_back() -> None:
    _, ctx, card = _scored_session(build_deps())
    loaded = yaml.safe_load(dump_yaml(build_archive(ctx, TRANSCRIPT, "complete", card)))
    assert loaded["schema_version"] == SCHEMA_VERSION
    assert loaded["session_id"] == ctx.session_id
    assert loaded["context"]["plan"]["pacing_profile"] == "deep"


# --- metrics: the part a trend graph reads ------------------------------------


def test_metrics_are_flat_and_numeric() -> None:
    _, ctx, card = _scored_session(build_deps())
    m = build_metrics(ctx, TRANSCRIPT, card)

    assert isinstance(m["overall_score"], (int, float))
    assert isinstance(m["coverage_pct"], (int, float))
    assert m["scored"] is True
    assert m["planned_questions"] >= 1
    assert m["answered_questions"] >= 1
    assert m["code_snapshots"] == 1
    assert m["pacing_profile"] == "deep"
    # competency -> number, so a chart is a dict lookup not a schema walk.
    assert all(
        isinstance(v, (int, float)) for v in m["competency_scores"].values()
    )


def test_metrics_separate_speech_from_code_turns() -> None:
    _, ctx, card = _scored_session(build_deps())
    m = build_metrics(ctx, TRANSCRIPT, card)
    assert m["spoken_turns"] == 2
    assert m["code_turns"] == 1


def test_metrics_survive_an_unscored_session() -> None:
    """An abandoned interview must still archive, just without scores."""
    deps = build_deps()
    session_id = asyncio.run(
        run_prep(
            PrepRequest(
                cv_url="Engineer.",
                jd_text="Python engineer. Must have: Python.",
                company="Acme",
                language_mode=LanguageMode(primary="en", mixed=False),
            ),
            deps,
        )
    )
    ctx = asyncio.run(deps.repo.load_context(session_id))
    m = build_metrics(ctx, [])
    assert m["scored"] is False
    assert "overall_score" not in m


# --- writing ------------------------------------------------------------------


def test_disabled_by_default_writes_nothing(tmp_path) -> None:
    """CI and the default build must never touch the disk."""
    _, ctx, card = _scored_session(build_deps())
    assert write_session_archive(Settings(), ctx, TRANSCRIPT, "complete", card) is None
    assert list(tmp_path.iterdir()) == []


def test_writes_one_file_per_session(tmp_path) -> None:
    _, ctx, card = _scored_session(build_deps())
    settings = Settings(session_archive_dir=str(tmp_path))

    path = write_session_archive(settings, ctx, TRANSCRIPT, "complete", card)

    assert path is not None
    assert path.name == f"{ctx.session_id}.yaml"
    assert yaml.safe_load(path.read_text())["session_id"] == ctx.session_id


def test_rewriting_is_idempotent_and_leaves_no_temp_files(tmp_path) -> None:
    _, ctx, card = _scored_session(build_deps())
    settings = Settings(session_archive_dir=str(tmp_path))

    first = write_session_archive(settings, ctx, TRANSCRIPT, "complete", card)
    before = first.read_text()
    write_session_archive(settings, ctx, TRANSCRIPT, "complete", card)

    assert first.read_text() == before
    assert [p.name for p in tmp_path.iterdir()] == [f"{ctx.session_id}.yaml"]


def test_a_hostile_session_id_cannot_escape_the_directory(tmp_path) -> None:
    _, ctx, card = _scored_session(build_deps())
    settings = Settings(session_archive_dir=str(tmp_path))
    ctx.session_id = "../../etc/passwd"

    assert write_session_archive(settings, ctx, TRANSCRIPT, "complete", card) is None
    assert list(tmp_path.iterdir()) == []


def test_an_unwritable_directory_does_not_raise(tmp_path) -> None:
    """Losing an archive must never fail an interview."""
    _, ctx, card = _scored_session(build_deps())
    blocker = tmp_path / "blocked"
    blocker.write_text("i am a file, not a directory")
    settings = Settings(session_archive_dir=str(blocker))

    assert write_session_archive(settings, ctx, TRANSCRIPT, "complete", card) is None


def test_archive_is_readable_by_a_non_owner(tmp_path) -> None:
    """The container runs as root; the human whose history this is must be
    able to read it. NamedTemporaryFile's default 0600 would prevent that."""
    _, ctx, card = _scored_session(build_deps())
    settings = Settings(session_archive_dir=str(tmp_path))

    path = write_session_archive(settings, ctx, TRANSCRIPT, "complete", card)

    assert path is not None
    assert path.stat().st_mode & 0o044, "archive must be world-readable"
