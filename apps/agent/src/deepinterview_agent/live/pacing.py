"""Thinking pace: let a candidate pause without losing the floor.

Why this module exists
----------------------
For supported languages the live loop judges end-of-turn semantically: if the
transcript *looks* like a finished sentence, the agent starts talking. That is
right for conversation and wrong for a technical answer, where a 3-5s silence is
the candidate thinking, not yielding. Observed in a real session: the
interviewer filled every pause, which trains the candidate to answer on
autopilot -- the opposite of what interview practice is for.

How the grace is actually implemented
-------------------------------------
Not with a bolted-on asyncio timer. Verified against livekit-agents 1.6.7
(``voice/audio_recognition.py::_bounce_eou_task``)::

    endpointing_delay = self._endpointing.min_delay
    ...
    if end_of_turn_probability < unlikely_threshold:
        endpointing_delay = self._endpointing.max_delay

So ``min_delay`` is the wait after speech stops when the semantic model thinks
the turn IS finished, and ``max_delay`` is the wait when it thinks it is not.
Raising ``min_delay`` is therefore precisely the "thinking grace" -- and it
composes with the semantic model rather than replacing it. It also gets the
doc's requirement for free: if new speech arrives inside the window the turn
simply continues, because nothing was ever committed.

``max_delay`` must stay >= ``min_delay``. If it did not, a turn the model judged
UNFINISHED would be cut off sooner than one it judged finished, which is exactly
backwards.

This module is deliberately free of any ``livekit`` import so it stays unit
testable offline, in the same spirit as ``state.py``.
"""

from __future__ import annotations

import re
from typing import Protocol

from ..core.logging import get_logger
from ..shared_models import PacingProfile

log = get_logger(__name__)

# Seconds of extra silence tolerated after the candidate sounds finished.
_PACING_GRACE_SEC: dict[str, float] = {
    "snappy": 0.0,
    "balanced": 3.0,
    "deep": 6.0,
}

# SDK defaults for the semantic-turn-detector path (_ENDPOINTING_DEFAULTS in
# livekit-agents 1.6.7). Restated here so the grace is added to the same
# baseline the SDK would otherwise use.
EOU_BASE_MIN_DELAY = 0.5
EOU_BASE_MAX_DELAY = 3.0

# Stretched silence-endpointing window used for languages the semantic model
# cannot judge (e.g. Vietnamese) -- the repo's pre-existing values.
SILENCE_BASE_MIN_DELAY = 1.2
SILENCE_BASE_MAX_DELAY = 4.0

# Head-room kept between min_delay and max_delay so "model says unfinished"
# always waits at least this much longer than "model says finished".
_MAX_DELAY_HEADROOM = 1.5

# Writing code has longer natural pauses than talking, so the coding round never
# runs faster than `deep` no matter what the candidate picked.
CODING_MIN_PROFILE: PacingProfile = "deep"

# How long the explicit "I'm still thinking" BUTTON holds the floor. Long on
# purpose: the candidate deliberately asked for the room.
THINKING_HOLD_SEC = 20.0

# How long an AUTOMATICALLY detected hedge holds it. Deliberately short — this
# fires without the candidate asking, so it must feel like the interviewer
# waiting a beat, never like the app freezing.
#
# Regression it fixes: this used to reuse THINKING_HOLD_SEC, so a mid-sentence
# "in the, uh," bought 20.5 SECONDS of silence. Deepgram runs with
# filler_words=True (worker.py), so "uh"/"um" arrive constantly and the
# interview looked hung while the candidate was mid-thought.
HEDGE_HOLD_SEC = 4.0

# Hedges that mean "still thinking", not "your turn". Matched against the tail
# of a final transcript. Kept short and high-precision on purpose: a false
# positive here makes the interviewer feel unresponsive, which is its own
# failure mode.
# Deliberate REQUESTS for time. These may end a short utterance, because
# "okay, let me think" is unambiguous.
_THINKING_PHRASES: dict[str, tuple[str, ...]] = {
    "en": (
        "let me think",
        "let me see",
        "one second",
        "one sec",
        "give me a second",
        "give me a moment",
        "hold on",
    ),
    "vi": ("để tôi nghĩ", "chờ chút", "đợi chút"),
    "es": ("déjame pensar", "un segundo", "un momento"),
    "fr": ("laisse-moi réfléchir", "une seconde", "un instant"),
    "de": ("lass mich überlegen", "eine sekunde", "einen moment"),
    "pt": ("deixa eu pensar", "um segundo", "um momento"),
    "ja": ("ちょっと待って",),
    "zh": ("让我想想", "等一下"),
}

# Bare fillers. These must be the ENTIRE utterance — never merely its tail.
# Deepgram is configured with filler_words=True, so "uh" and "um" show up
# inside ordinary mid-sentence speech ("in the, uh,"); treating those as a
# request for silence is what made the interview look frozen. A standalone
# "hmm" with nothing else is a different thing, and does mean "still thinking".
_THINKING_FILLERS: dict[str, tuple[str, ...]] = {
    "en": ("hmm", "hm", "um", "uh", "erm", "well", "so"),
    "vi": ("ừm", "à"),
    "es": ("mmm",),
    "fr": ("euh",),
    "de": ("ähm",),
    "pt": ("hmm",),
    "ja": ("えーと", "そうですね"),
    "zh": ("嗯",),
}

# Trailing punctuation/whitespace to ignore when looking at the tail.
_TAIL_STRIP = " \t\r\n.,;:!?…-–—\"'"


def pacing_grace_sec(profile: str | None) -> float:
    """Thinking grace in seconds for a profile, defaulting to `balanced`."""
    if not profile:
        return _PACING_GRACE_SEC["balanced"]
    return _PACING_GRACE_SEC.get(profile.lower(), _PACING_GRACE_SEC["balanced"])


def effective_profile(profile: str | None, *, section: str | None = None) -> str:
    """Profile actually in force, deepened while the coding round is running.

    The candidate's choice is a floor, not a ceiling: a `snappy` session still
    gets `deep` pacing inside the coding section, because typing produces pauses
    that talking does not.
    """
    chosen = (profile or "balanced").lower()
    if chosen not in _PACING_GRACE_SEC:
        chosen = "balanced"
    if section == "coding" and pacing_grace_sec(chosen) < pacing_grace_sec(CODING_MIN_PROFILE):
        return CODING_MIN_PROFILE
    return chosen


def endpointing_with_grace(
    *, base_min: float, base_max: float, grace_sec: float
) -> dict[str, float]:
    """Endpointing window with `grace_sec` added to the minimum wait.

    ``max_delay`` is lifted whenever the grace would otherwise push ``min_delay``
    past it -- see the module docstring for why the ordering matters.
    """
    min_delay = base_min + grace_sec
    max_delay = max(base_max, min_delay + _MAX_DELAY_HEADROOM)
    return {"min_delay": min_delay, "max_delay": max_delay}


def endpointing_for(
    profile: str | None,
    *,
    semantic: bool,
    section: str | None = None,
) -> dict[str, float] | None:
    """Endpointing options for a profile, or None to leave SDK defaults alone.

    Returns None only for `snappy` on the semantic path, so that profile
    reproduces the previous behaviour exactly -- no endpointing key was set
    there before this feature existed.
    """
    grace = pacing_grace_sec(effective_profile(profile, section=section))
    if semantic:
        if grace <= 0:
            return None
        return endpointing_with_grace(
            base_min=EOU_BASE_MIN_DELAY, base_max=EOU_BASE_MAX_DELAY, grace_sec=grace
        )
    return endpointing_with_grace(
        base_min=SILENCE_BASE_MIN_DELAY, base_max=SILENCE_BASE_MAX_DELAY, grace_sec=grace
    )


def is_thinking_marker(text: str, language: str = "en") -> bool:
    """True when an utterance is a request for time, not a finished turn.

    Two different bars, because the two kinds of hedge are not equally certain:

    * A PHRASE ("let me think") may end a short utterance — it is an explicit
      ask and cannot be mistaken for ordinary speech.
    * A bare FILLER ("uh", "so") must be the WHOLE utterance. Deepgram emits
      filler words inside normal sentences, so matching them as a tail turned
      every "in the, uh," into a multi-second silence.

    Mid-sentence trailing filler is already handled better by the semantic
    end-of-turn model, which sees an unfinished sentence and waits ``max_delay``
    on its own — no help needed from here.
    """
    tail = (text or "").strip().strip(_TAIL_STRIP).lower()
    if not tail:
        return False

    fillers = _THINKING_FILLERS.get(language, ()) + _THINKING_FILLERS["en"]
    # Whole-utterance only. A one-word "hmm" is thinking; "in the, uh" is not.
    if tail in fillers:
        return True

    phrases = _THINKING_PHRASES.get(language, ()) + _THINKING_PHRASES["en"]
    for phrase in phrases:
        # Still bounded: "let me think" ends a short utterance, but a paragraph
        # that happens to close on those words is a real, finished answer.
        if (
            tail == phrase or tail.endswith(" " + phrase)
        ) and len(tail) <= len(phrase) + 12:
            return True
    return False


# Markup that is meaningless — and actively confusing — when spoken aloud.
# A fenced block or a "###" heading in an agent turn means the model forgot the
# channel is speech and the candidate just heard backticks read out.
_MARKUP = re.compile(
    r"```"  # fenced code block
    r"|^\s{0,3}#{1,6}\s"  # ATX heading (a mid-sentence '#' is a Python comment)
    r"|^\s*[-*]\s+"  # bullet list
    r"|^\s*\d+\.\s+",  # numbered list (a bare decimal like 1.5 has no space)
    re.MULTILINE,
)

# A spoken turn much longer than this is unholdable in the head. Measured
# against a real session where the interviewer replied with multi-part
# numbered walkthroughs and the candidate asked it to repeat.
MAX_SPOKEN_CHARS = 450


def looks_like_markup(text: str) -> bool:
    """True when an agent turn contains markdown the TTS will read literally."""
    return bool(_MARKUP.search(text or ""))


def spoken_turn_problems(text: str) -> list[str]:
    """Named defects in an agent turn, for a measurable regression signal.

    Returns [] for a clean turn. Detection only — nothing here rewrites the
    model's words; the fix belongs in the prompt, and this is how we tell
    whether the prompt is working.
    """
    problems: list[str] = []
    if looks_like_markup(text):
        problems.append("markup")
    if len(text or "") > MAX_SPOKEN_CHARS:
        problems.append("too_long")
    if count_questions(text) > 1:
        problems.append("multi_question")
    return problems


_QUESTION_MARKS = re.compile(r"[?？]")


def count_questions(text: str) -> int:
    """Number of question marks in an agent turn (ASCII and full-width)."""
    return len(_QUESTION_MARKS.findall(text or ""))


class _SupportsEndpointing(Protocol):
    def update_options(self, **kwargs) -> None: ...


class PacingController:
    """Applies the thinking grace to a live session as conditions change.

    Duck-typed on ``session.update_options(endpointing_opts=...)`` so it is
    testable with a fake, matching ``SessionGuard``'s style. Every call is
    best-effort: pacing must never be able to break a turn.
    """

    def __init__(
        self,
        session: _SupportsEndpointing,
        *,
        profile: str | None,
        semantic: bool,
        language: str = "en",
    ) -> None:
        self._session = session
        self._profile = (profile or "balanced").lower()
        self._semantic = semantic
        self._language = language
        self._section: str | None = None
        self._held = False

    @property
    def profile(self) -> str:
        return self._profile

    def _apply(self, opts: dict[str, float] | None) -> None:
        if opts is None:
            return
        try:
            self._session.update_options(endpointing_opts=opts)
        except Exception:
            # Pacing is a comfort feature; it is never worth failing a turn.
            log.debug("pacing: update_options failed for %s", opts, exc_info=True)

    def sync_section(self, section: str | None) -> bool:
        """Re-apply pacing when the interview moves into (or out of) coding.

        Returns True when the section actually changed.
        """
        if section == self._section:
            return False
        self._section = section
        if self._held:
            # A hold is stricter than any section default; don't undo it.
            return True
        self._apply(
            endpointing_for(self._profile, semantic=self._semantic, section=section)
        )
        return True

    def hold(self, seconds: float = THINKING_HOLD_SEC) -> None:
        """Hold the floor for `seconds` -- the explicit 'I'm still thinking'.

        Works even when STT mishears, because it does not depend on the
        transcript at all.
        """
        self._held = True
        self._apply(
            endpointing_with_grace(
                base_min=EOU_BASE_MIN_DELAY if self._semantic else SILENCE_BASE_MIN_DELAY,
                base_max=EOU_BASE_MAX_DELAY if self._semantic else SILENCE_BASE_MAX_DELAY,
                grace_sec=seconds,
            )
        )

    def release(self) -> None:
        """Return to the profile's normal pacing after a hold lapses."""
        if not self._held:
            return
        self._held = False
        opts = endpointing_for(
            self._profile, semantic=self._semantic, section=self._section
        )
        if opts is None:
            # `snappy` outside coding: restore the SDK baseline explicitly,
            # since update_options cannot "unset" a value.
            opts = {
                "min_delay": EOU_BASE_MIN_DELAY,
                "max_delay": EOU_BASE_MAX_DELAY,
            }
        self._apply(opts)

    def note_transcript(self, text: str, *, is_final: bool) -> bool:
        """Extend the grace when the candidate audibly hedges.

        Returns True when a hedge was recognised and the floor was held.
        """
        if not is_final or self._held:
            return False
        if not is_thinking_marker(text, self._language):
            return False
        # HEDGE_HOLD_SEC, not THINKING_HOLD_SEC: nobody asked for this one.
        self.hold(HEDGE_HOLD_SEC)
        return True
