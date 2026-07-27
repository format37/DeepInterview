"""``POST /api/score`` — score a completed interview session."""

from __future__ import annotations

from fastapi import APIRouter

from ..core.deps import build_deps
from ..core.persistence.archive import write_session_archive
from ..post import run_score
from ..shared_models import ScoreRequest, ScoreResponse

router = APIRouter()


@router.post("/api/score", response_model=ScoreResponse)
async def score(req: ScoreRequest) -> ScoreResponse:
    deps = build_deps()
    scorecard = await run_score(req, deps)

    # Final archive write: this is the first moment the scorecard exists, so it
    # is the only one that captures the whole session. Best-effort by design —
    # `write_session_archive` swallows its own failures, and a lost archive must
    # never turn a completed interview into a failed request.
    ctx = await deps.repo.load_context(req.session_id)
    if ctx is not None:
        transcript = await deps.repo.load_transcript(req.session_id)
        view = await deps.repo.get_session_view(req.session_id)
        write_session_archive(
            deps.settings,
            ctx,
            transcript,
            view.status if view else None,
            scorecard,
        )

    return ScoreResponse(session_id=req.session_id, scorecard=scorecard)
