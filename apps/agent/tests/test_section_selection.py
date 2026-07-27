"""Round selection: `sections` on PrepRequest must actually restrict the plan.

The motivating case is a candidate who wants to drill ONE round today (coding)
rather than sit through intro -> behavioral -> technical -> coding -> wrap.

Offline: MockLLM ignores prompts entirely, so these tests exercise the hard
post-filter rather than the prompt wording — which is exactly the guarantee that
matters ("coding only" must mean coding only even when the model ignores us).
"""

from __future__ import annotations

import asyncio

from deepinterview_agent.core.deps import build_deps
from deepinterview_agent.prep import run_prep
from deepinterview_agent.prep.nodes import _restrict_sections
from deepinterview_agent.shared_models import (
    SECTIONS,
    LanguageMode,
    PrepRequest,
    QuestionPlan,
)


def _request(sections: list[str] | None = None) -> PrepRequest:
    kwargs = {}
    if sections is not None:
        kwargs["sections"] = sections
    return PrepRequest(
        cv_url="Senior ML engineer, 9 years of Python, PyTorch and CUDA.",
        jd_text="Senior AI Engineer. Must have: Python, LLM agents, RAG, algorithms.",
        company="Acme",
        language_mode=LanguageMode(primary="en", mixed=False),
        **kwargs,
    )


def _plan_for(sections: list[str] | None) -> QuestionPlan:
    deps = build_deps()
    session_id = asyncio.run(run_prep(_request(sections), deps))
    ctx = asyncio.run(deps.repo.load_context(session_id))
    return ctx.plan


# --- the contract default is unchanged ---------------------------------------


def test_default_is_the_full_interview() -> None:
    assert _request().sections == list(SECTIONS)


def test_omitting_sections_does_not_restrict_the_plan() -> None:
    """Existing callers that never send `sections` must be unaffected."""
    plan = _plan_for(None)
    assert len(plan.questions) >= 1


# --- the filter itself --------------------------------------------------------


def _fake_plan(sections: list[str]) -> QuestionPlan:
    base = _plan_for(None)
    template = base.questions[0]
    return base.model_copy(
        update={
            "questions": [
                template.model_copy(update={"id": f"q{i}", "section": s})
                for i, s in enumerate(sections)
            ],
            "sections_order": list(dict.fromkeys(sections)),
        }
    )


def test_coding_only_keeps_only_coding_questions() -> None:
    plan = _fake_plan(["intro", "behavioral", "coding", "coding", "wrap"])
    out = _restrict_sections(plan, ["coding"], {}, build_deps())

    assert [q.section for q in out.questions] == ["coding", "coding"]
    assert out.sections_order == ["coding"]


def test_selection_order_is_canonical_not_click_order() -> None:
    plan = _fake_plan(["intro", "behavioral", "technical", "coding", "wrap"])
    out = _restrict_sections(plan, ["intro", "coding"], {}, build_deps())

    assert [q.section for q in out.questions] == ["intro", "coding"]
    assert out.sections_order == ["intro", "coding"]


def test_requesting_everything_is_a_no_op() -> None:
    plan = _fake_plan(["intro", "coding", "wrap"])
    out = _restrict_sections(plan, list(SECTIONS), {}, build_deps())
    assert out.questions == plan.questions


def test_filtering_fails_open_when_nothing_matches() -> None:
    """An empty plan ends the interview before it starts — worse than an extra round."""
    plan = _fake_plan(["intro", "behavioral"])
    out = _restrict_sections(plan, ["coding"], {}, build_deps())

    assert out.questions == plan.questions, "must keep the full plan, not empty it"


def test_empty_selection_is_a_no_op() -> None:
    plan = _fake_plan(["intro", "coding"])
    out = _restrict_sections(plan, [], {}, build_deps())
    assert out.questions == plan.questions


# --- end to end ---------------------------------------------------------------


def test_coding_only_request_survives_the_offline_path() -> None:
    """Offline, MockLLM emits ONE generic `intro` question regardless of prompt.

    So the honest assertion here is the fail-open guarantee, not "coding only":
    the candidate still gets a runnable interview instead of an empty plan. The
    real restriction is proven against a realistic plan in the filter tests
    above, which is where it can actually be exercised without a live model.
    """
    deps = build_deps()
    session_id = asyncio.run(run_prep(_request(["coding"]), deps))
    ctx = asyncio.run(deps.repo.load_context(session_id))

    assert len(ctx.plan.questions) >= 1, "must never produce an empty interview"
    assert ctx.plan.pacing_profile == "balanced"
