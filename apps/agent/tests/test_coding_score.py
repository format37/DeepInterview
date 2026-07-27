"""Coding-round scoring tests (WP-A4).

The load-bearing requirement is the NEGATIVE case: a session with no code must
never produce a `coding` competency. A fabricated score is worse than no signal.

Offline throughout — MockLLM + MemoryRepository, no keys. Uses ``asyncio.run``
rather than a pytest-asyncio marker, matching the rest of the suite (there is no
async plugin in the dev group).
"""

from __future__ import annotations

import asyncio

from deepinterview_agent.core.deps import build_deps
from deepinterview_agent.post import run_score
from deepinterview_agent.post.coding import (
    CODING_COMPETENCY,
    coding_round_happened,
    score_code,
    select_snapshots,
)
from deepinterview_agent.prep import run_prep
from deepinterview_agent.shared_models import (
    AnswerRecord,
    CodeSnapshot,
    InterviewContext,
    LanguageMode,
    PrepRequest,
    QuestionPlan,
    ScoreRequest,
)

SOLUTION = """
def two_sum(nums, target):
    seen = {}
    for i, n in enumerate(nums):
        if target - n in seen:
            return [seen[target - n], i]
        seen[n] = i
    return []
""".strip()


def _snapshot(code: str = SOLUTION, at_sec: float = 60.0) -> CodeSnapshot:
    return CodeSnapshot(language="python", code=code, at_sec=at_sec, question_id="q1")


def _bare_context(snapshots: list[CodeSnapshot]) -> InterviewContext:
    """A context carrying only what the coding stage reads."""
    ctx = InterviewContext.model_construct(code_snapshots=snapshots)
    ctx.plan = QuestionPlan(
        sections_order=["coding"],
        questions=[],
        time_budget_min=15,
        language_mode=LanguageMode(primary="en", mixed=False),
    )
    return ctx


# --- detection ---------------------------------------------------------------


def test_no_snapshots_means_no_coding_round() -> None:
    assert coding_round_happened(_bare_context([])) is False


def test_a_trivial_keystroke_does_not_manufacture_a_coding_round() -> None:
    assert coding_round_happened(_bare_context([_snapshot("x")])) is False


def test_real_code_counts_as_a_coding_round() -> None:
    assert coding_round_happened(_bare_context([_snapshot()])) is True


# --- snapshot sampling -------------------------------------------------------


def test_small_sets_are_kept_whole() -> None:
    snaps = [_snapshot(SOLUTION + f"\n# {i}", i) for i in range(3)]
    assert select_snapshots(snaps) == snaps


def test_large_sets_keep_the_first_and_last() -> None:
    """Trajectory is the point: where they started and where they ended."""
    snaps = [_snapshot(SOLUTION + f"\n# {i}", float(i)) for i in range(40)]
    picked = select_snapshots(snaps)
    assert len(picked) <= 6
    assert picked[0] is snaps[0]
    assert picked[-1] is snaps[-1]


def test_sampling_preserves_chronological_order() -> None:
    snaps = [_snapshot(SOLUTION + f"\n# {i}", float(i)) for i in range(40)]
    picked = select_snapshots(snaps)
    assert [s.at_sec for s in picked] == sorted(s.at_sec for s in picked)


# --- scoring -----------------------------------------------------------------


def test_score_code_returns_none_without_code() -> None:
    assert asyncio.run(score_code(_bare_context([]), build_deps())) is None


def test_score_code_pins_the_competency_offline() -> None:
    """MockLLM returns competency="mock"; the module must overwrite it."""
    result = asyncio.run(score_code(_bare_context([_snapshot()]), build_deps()))
    assert result is not None
    assert result.competency == CODING_COMPETENCY
    # The band must agree with the number, never come from the model.
    assert result.level in {"weak", "developing", "solid", "strong"}
    assert 0.0 <= result.score <= 5.0


# --- end to end through run_score --------------------------------------------


def _request() -> PrepRequest:
    return PrepRequest(
        cv_url="Senior engineer with 9 years of Python.",
        jd_text="Senior Python engineer. Must have: Python, algorithms.",
        company="Acme",
        language_mode=LanguageMode(primary="en", mixed=False),
    )


def _prepared_session(deps) -> tuple[str, InterviewContext]:
    """Prep a session and seed answers via load/append/save.

    ``repo.append_answer`` would NOT be visible to scoring — see the note in
    test_score.py's module docstring.
    """
    session_id = asyncio.run(run_prep(_request(), deps))
    ctx = asyncio.run(deps.repo.load_context(session_id))
    for question in ctx.plan.questions:
        ctx.answers.append(
            AnswerRecord(
                question_id=question.id,
                transcript=(
                    "I partitioned the stream by key and made the consumer "
                    "idempotent so a rebalance mid-batch could not double-write."
                ),
                started_at="2026-07-27T10:00:00Z",
                ended_at="2026-07-27T10:03:00Z",
            )
        )
    return session_id, ctx


def test_no_coding_round_emits_no_coding_competency() -> None:
    """The explicit WP-A4 requirement — sessions without code are unchanged."""
    deps = build_deps()
    session_id, ctx = _prepared_session(deps)
    asyncio.run(deps.repo.save_context(session_id, ctx))

    card = asyncio.run(run_score(ScoreRequest(session_id=session_id), deps))
    assert all(cs.competency != CODING_COMPETENCY for cs in card.competency_scores)


def test_a_coding_round_adds_the_coding_competency() -> None:
    deps = build_deps()
    session_id, ctx = _prepared_session(deps)
    ctx.code_snapshots.append(_snapshot())
    asyncio.run(deps.repo.save_context(session_id, ctx))

    card = asyncio.run(run_score(ScoreRequest(session_id=session_id), deps))
    coding = [cs for cs in card.competency_scores if cs.competency == CODING_COMPETENCY]
    assert len(coding) == 1, "exactly one coding competency expected"
    assert coding[0].level in {"weak", "developing", "solid", "strong"}


def test_code_snapshots_survive_a_context_round_trip() -> None:
    """Persistence is free only if the field really rides on InterviewContext."""
    deps = build_deps()
    session_id, ctx = _prepared_session(deps)
    ctx.code_snapshots.append(_snapshot())
    asyncio.run(deps.repo.save_context(session_id, ctx))

    reloaded = asyncio.run(deps.repo.load_context(session_id))
    assert len(reloaded.code_snapshots) == 1
    assert reloaded.code_snapshots[0].code == SOLUTION
