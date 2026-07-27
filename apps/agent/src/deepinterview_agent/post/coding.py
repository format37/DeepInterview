"""Scores the live coding round into a `coding` competency (WP-A4).

Kept out of ``evaluator.py`` because that module is strictly 1:1 with planned
questions — it derives every competency from ``plan.questions[*].target_competency``
and pins it. A coding round can happen without a planned coding question (the
interviewer can hand off at any time), so this is its own stage.

The rule that matters: **no code, no competency.** A session where the candidate
never opened the editor must not get a fabricated coding score — "no signal" is
better than a made-up number, so ``score_code`` returns None and the caller adds
nothing.
"""

from __future__ import annotations

from ..core.deps import Deps
from ..core.logging import get_logger
from ..shared_models import CodeSnapshot, CompetencyScore, InterviewContext
from .evaluator import _clamp_score, level_for_score
from .prompts import code_review_prompts

log = get_logger(__name__)

CODING_COMPETENCY = "coding"

# Enough snapshots to read the trajectory without flooding the prompt. The
# first shows where they started; the last is what they finished with.
_MAX_SNAPSHOTS = 6

# Ignore trivially-short buffers so an accidental keystroke does not
# manufacture a coding round.
_MIN_CODE_CHARS = 20


def coding_round_happened(ctx: InterviewContext) -> bool:
    """True when there is enough real code to justify scoring it."""
    return bool(select_snapshots(ctx.code_snapshots))


def select_snapshots(snapshots: list[CodeSnapshot]) -> list[CodeSnapshot]:
    """Trajectory-preserving sample: the first, the last, and an even spread.

    Debounced typing produces many near-identical buffers; sending all of them
    would blow the prompt and tell the model nothing extra.
    """
    real = [s for s in snapshots if len(s.code.strip()) >= _MIN_CODE_CHARS]
    if len(real) <= _MAX_SNAPSHOTS:
        return real
    # Always keep the first and last; sample evenly in between.
    step = (len(real) - 1) / (_MAX_SNAPSHOTS - 1)
    picked = [real[round(i * step)] for i in range(_MAX_SNAPSHOTS)]
    # round() can collide on adjacent indices; de-duplicate while keeping order.
    seen: set[int] = set()
    out: list[CodeSnapshot] = []
    for snap in picked:
        key = id(snap)
        if key not in seen:
            seen.add(key)
            out.append(snap)
    return out


def _question_text(ctx: InterviewContext, snapshots: list[CodeSnapshot]) -> str:
    """The problem the snapshots were written against, if it can be identified."""
    question_ids = {s.question_id for s in snapshots if s.question_id}
    for question in ctx.plan.questions:
        if question.id in question_ids:
            return question.text.get("en", "")
    return ""


async def score_code(ctx: InterviewContext, deps: Deps) -> CompetencyScore | None:
    """Score the coding round, or None when there was no coding round.

    Mirrors ``_score_question``: the model's numeric judgement is used, but
    ``competency`` is pinned and ``level`` re-derived here, so the offline mock
    path stays structurally correct even though MockLLM ignores the prompt.
    """
    snapshots = select_snapshots(ctx.code_snapshots)
    if not snapshots:
        return None

    system, user = code_review_prompts(snapshots, _question_text(ctx, snapshots))
    raw = await deps.llm.complete_json(
        system=system, user=user, schema=CompetencyScore
    )

    score = _clamp_score(raw.score)
    evidence = raw.evidence or "Scored against the code written during the round."
    log.info(
        "coding: scored %.1f from %d snapshot(s)", score, len(snapshots)
    )
    return CompetencyScore(
        competency=CODING_COMPETENCY,
        score=score,
        evidence=evidence,
        level=level_for_score(score),
    )
