"""``POST /v1/run`` — execute a candidate's code snippet (WP-A3, opt-in).

Disabled unless ``RUN_CODE_PROVIDER=docker``. When disabled the route returns
503 and nothing in the UI offers a Run button, so there is no reachable
execution path at all — which is the acceptance criterion.

The hardening lives in ``core/sandbox.py``; read its module docstring (and the
Docker-socket warning) before enabling this.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from ..core.config import get_settings
from ..core.sandbox import (
    MAX_OUTPUT_BYTES,
    SUPPORTED_LANGUAGES,
    get_sandbox,
    is_supported,
)

router = APIRouter()

# Matches MAX_SNAPSHOT_BYTES on the panel side. Enforced here too because the
# client is not trusted.
_MAX_CODE_CHARS = 8192


class RunRequest(BaseModel):
    """API-internal, so it stays out of the TS<->Pydantic parity registry.

    (Same rule as ``LiveResultRequest``: if both ends of a contract are not
    web-facing shared types, keep the model local.)
    """

    model_config = ConfigDict(extra="forbid")
    session_id: str
    language: str
    code: str = Field(min_length=1)


class RunResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    output: str
    exit_code: int
    timed_out: bool


@router.post("/v1/run", response_model=RunResponse)
async def run_code(req: RunRequest) -> RunResponse:
    settings = get_settings()
    sandbox = get_sandbox(settings)
    if sandbox is None:
        raise HTTPException(
            status_code=503,
            detail="Code execution is disabled (set RUN_CODE_PROVIDER=docker to enable).",
        )
    if len(req.code) > _MAX_CODE_CHARS:
        raise HTTPException(status_code=413, detail="Snippet too large to run.")
    if not is_supported(req.language):
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported language. Supported: {', '.join(SUPPORTED_LANGUAGES)}.",
        )

    result = await sandbox.run(req.code, req.language)
    return RunResponse(
        # Already capped at MAX_OUTPUT_BYTES per stream by the sandbox.
        output=result.output[: MAX_OUTPUT_BYTES * 2],
        exit_code=result.exit_code,
        timed_out=result.timed_out,
    )
