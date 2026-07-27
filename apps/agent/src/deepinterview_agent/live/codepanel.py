"""Parsing for the live coding panel's wire format.

The web panel publishes editor SNAPSHOTS (whole buffers, debounced), not
keystrokes, over the existing ``lk.chat`` text topic that typed answers already
use. Reusing that transport is deliberate: it needs no new channel, no new
permissions, and it already arrives on the agent's text-input hook.

Wire format, so the interviewer can tell code from speech::

    [CODE python @ 04:12]
    def two_sum(nums, target):
        ...

A bare header is a SILENT snapshot: it updates the interviewer's picture of the
editor without prompting a reply. Debounced typing must not make the agent talk
every 2.5 seconds. The explicit "Share code" button adds a ``shared`` flag, which
does ask for a response::

    [CODE python @ 04:12 shared]

Execution output (WP-A3, opt-in) comes back on the same channel::

    [RUN output]
    Traceback (most recent call last):
    ...

And the explicit "I'm still thinking" control sends a bare marker::

    [THINKING]

This module has no ``livekit`` import so it stays unit testable offline, in the
same spirit as ``state.py``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

CODE_PREFIX = "[CODE "
RUN_PREFIX = "[RUN output]"
THINKING_MARKER = "[THINKING]"

# A paste bomb must not be able to blow the LLM context window. The web panel
# enforces this too; the agent re-applies it because the client is not trusted.
MAX_SNAPSHOT_BYTES = 8192
TRUNCATION_MARKER = "…truncated…"

# Languages the panel offers. Anything else is accepted but normalised to
# "plain" so a hostile client cannot inject an arbitrary string into a prompt.
KNOWN_LANGUAGES = ("python", "typescript", "javascript", "sql", "plain")

_HEADER = re.compile(
    r"^\[CODE\s+(?P<language>[A-Za-z0-9_+#-]{1,24})\s*"
    r"(?:@\s*(?P<at>[0-9:]{1,9}))?\s*"
    r"(?P<shared>shared)?\s*\]\s*\n?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class CodeSnapshotPayload:
    """A parsed ``[CODE ...]`` message."""

    language: str
    code: str
    at_sec: float
    # True only for the explicit "Share code" button, which asks the
    # interviewer to respond now. Debounced auto-snapshots are silent.
    shared: bool = False


def normalize_language(language: str | None) -> str:
    lang = (language or "").strip().lower()
    return lang if lang in KNOWN_LANGUAGES else "plain"


def _parse_clock(raw: str | None) -> float:
    """``04:12`` -> 252.0 seconds. Unparseable or absent -> 0.0."""
    if not raw:
        return 0.0
    parts = raw.split(":")
    try:
        values = [int(p) for p in parts if p != ""]
    except ValueError:
        return 0.0
    if not values or len(values) > 3:
        return 0.0
    seconds = 0.0
    for value in values:
        seconds = seconds * 60 + value
    return seconds


def truncate_snapshot(code: str, *, limit: int = MAX_SNAPSHOT_BYTES) -> str:
    """Cap a snapshot at `limit` BYTES, dropping from the top.

    Truncating from the top keeps the end of the buffer, which is where the
    candidate is actually working. Byte-based because the cap exists to protect
    a token budget, and a multi-byte paste would otherwise slip past a
    character-based check.
    """
    encoded = code.encode("utf-8")
    if len(encoded) <= limit:
        return code
    marker = TRUNCATION_MARKER + "\n"
    keep = max(0, limit - len(marker.encode("utf-8")))
    tail = encoded[-keep:].decode("utf-8", errors="ignore") if keep else ""
    return marker + tail


def is_thinking_signal(text: str) -> bool:
    return (text or "").strip().upper() == THINKING_MARKER


def parse_code_message(text: str) -> CodeSnapshotPayload | None:
    """Parse a ``[CODE ...]`` message, or return None if it is not one.

    Returns None for a header with an empty body too: an empty editor is not a
    snapshot worth showing the interviewer.
    """
    if not text or not text.startswith(CODE_PREFIX):
        return None
    match = _HEADER.match(text)
    if match is None:
        return None
    code = text[match.end() :]
    if not code.strip():
        return None
    return CodeSnapshotPayload(
        language=normalize_language(match.group("language")),
        code=truncate_snapshot(code),
        at_sec=_parse_clock(match.group("at")),
        shared=bool(match.group("shared")),
    )


def format_code_message(
    language: str, code: str, at_sec: float = 0.0, *, shared: bool = False
) -> str:
    """Build the wire form. Used by tests and by the run-output echo path."""
    minutes, seconds = divmod(int(max(0.0, at_sec)), 60)
    flag = " shared" if shared else ""
    return (
        f"[CODE {normalize_language(language)} @ {minutes:02d}:{seconds:02d}{flag}]\n"
        f"{truncate_snapshot(code)}"
    )
