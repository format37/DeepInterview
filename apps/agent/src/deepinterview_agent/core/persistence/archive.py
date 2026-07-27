"""Durable, diffable session archive.

Why this exists
---------------
Sessions live only in the agent process's memory (``MemoryRepository`` is a
dict, and there are no volumes). Restarting ``agent-api`` — which every rebuild
does — silently destroys every practice session and its report. That is fine for
a demo and useless for someone actually preparing for an interview, who wants to
see whether they are getting better.

This writes one YAML file per session, so a run survives the container and a
whole practice history can be analysed, graphed and diffed offline.

Determinism
-----------
The output is byte-stable for the same input: keys sorted, fixed indent, block
style, no anchors/aliases, and **no serialization timestamp** — nothing is
written that changes just because the file was written again. Two runs of the
same interview therefore produce a meaningful ``diff`` instead of noise.

Layout
------
``metrics`` is deliberately flat and numeric, so plotting a trend across
sessions needs no walk of the nested contract. ``context`` and ``transcript``
carry the complete record underneath it.

Disabled unless ``SESSION_ARCHIVE_DIR`` is set, so the default build and CI
never write to disk.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any

import yaml

from ...shared_models import InterviewContext, ScoreCard
from ..logging import get_logger

log = get_logger(__name__)

SCHEMA_VERSION = 1

# Session ids are `sess_<uuid4hex>`; anything else is refused rather than
# trusted to be a safe path component.
_ID_ALLOWED = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")


def _safe_stem(session_id: str) -> str | None:
    """The filename for a session, or None if the id could escape the directory."""
    if not session_id or len(session_id) > 128:
        return None
    if not set(session_id) <= _ID_ALLOWED:
        return None
    return session_id


def _round(value: Any) -> Any:
    """Stabilise floats so re-running does not churn the diff on 1e-16 noise."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return value
    return round(float(value), 4)


def build_metrics(
    ctx: InterviewContext,
    transcript: list[dict],
    scorecard: ScoreCard | None = None,
) -> dict[str, Any]:
    """Flat numeric summary — the part a trend graph reads.

    Every value is a plain number or a string, never a nested contract object,
    so a chart over N sessions is a dict lookup rather than a schema walk.

    ``scorecard`` is passed explicitly because it is persisted on the session
    ROW (``save_scorecard``), not inside the context — ``ctx.scorecard`` is only
    populated on some paths, so relying on it would silently archive an
    unscored-looking session.
    """
    card = scorecard or ctx.scorecard
    planned = len(ctx.plan.questions)
    answered = len({a.question_id for a in ctx.answers if (a.transcript or "").strip()})

    metrics: dict[str, Any] = {
        "answered_questions": answered,
        "planned_questions": planned,
        "code_snapshots": len(ctx.code_snapshots),
        "sections": sorted({q.section for q in ctx.plan.questions}),
        "pacing_profile": ctx.plan.pacing_profile,
        "language": ctx.plan.language_mode.primary,
        "spoken_turns": sum(
            1 for t in transcript if t.get("kind", "speech") == "speech"
        ),
        "code_turns": sum(1 for t in transcript if t.get("kind") == "code"),
        "scored": card is not None,
    }

    if card is not None:
        metrics["overall_score"] = _round(card.overall_score)
        metrics["coverage_pct"] = _round(card.coverage_pct)
        # competency -> score, sorted by name so the mapping is diff-stable.
        metrics["competency_scores"] = {
            cs.competency: _round(cs.score)
            for cs in sorted(card.competency_scores, key=lambda c: c.competency)
        }
        metrics["competency_levels"] = {
            cs.competency: cs.level
            for cs in sorted(card.competency_scores, key=lambda c: c.competency)
        }
        metrics["weak_competencies"] = sorted(card.weak_competencies)
        report = card.language_report
        if report is not None:
            metrics["language_report"] = {
                "clarity_score": _round(report.clarity_score),
                "filler_word_count": report.filler_word_count,
                "fluency_score": _round(report.fluency_score),
            }
    return metrics


def build_archive(
    ctx: InterviewContext,
    transcript: list[dict],
    status: str | None,
    scorecard: ScoreCard | None = None,
) -> dict[str, Any]:
    """The full archive document. Pure — no clock, no filesystem."""
    card = scorecard or ctx.scorecard
    return {
        "schema_version": SCHEMA_VERSION,
        "session_id": ctx.session_id,
        "status": status or "",
        "metrics": build_metrics(ctx, transcript, card),
        "context": ctx.model_dump(mode="json"),
        "scorecard": card.model_dump(mode="json") if card is not None else None,
        "transcript": list(transcript),
    }


def dump_yaml(document: dict[str, Any]) -> str:
    """Deterministic YAML. Same input -> byte-identical output, always."""
    return yaml.safe_dump(
        document,
        sort_keys=True,
        default_flow_style=False,
        allow_unicode=True,
        width=100,
        indent=2,
    )


def archive_dir(settings) -> Path | None:
    """Configured archive directory, or None when the feature is off."""
    raw = (getattr(settings, "session_archive_dir", "") or "").strip()
    return Path(raw) if raw else None


def write_session_archive(
    settings,
    ctx: InterviewContext,
    transcript: list[dict],
    status: str | None = None,
    scorecard: ScoreCard | None = None,
) -> Path | None:
    """Write one session to ``<SESSION_ARCHIVE_DIR>/<session_id>.yaml``.

    Returns the path written, or None when archiving is disabled or failed.
    Never raises: losing an archive write must not fail an interview or a score.

    The write is atomic (temp file + ``os.replace``) so a crash mid-write cannot
    leave a half-parsed file behind, and re-running simply overwrites — which is
    safe precisely because the output is deterministic.
    """
    directory = archive_dir(settings)
    if directory is None:
        return None

    stem = _safe_stem(ctx.session_id)
    if stem is None:
        log.warning("archive: refusing unsafe session id %r", ctx.session_id)
        return None

    target = directory / f"{stem}.yaml"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        payload = dump_yaml(build_archive(ctx, transcript, status, scorecard))
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=directory,
            prefix=f".{stem}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            handle.write(payload)
            temp_name = handle.name
        # NamedTemporaryFile creates 0600, and the agent container runs as root
        # — which would leave the archive unreadable by the human whose practice
        # history it is. The mount is a directory on their own machine, so widen
        # it to the same reach the directory already has.
        os.chmod(temp_name, 0o644)
        os.replace(temp_name, target)
    except Exception:
        log.exception("archive: could not write %s", target)
        return None

    log.info("archive: wrote %s (%d bytes)", target, len(payload))
    return target
