"""Thinking-pace tests (WP-B).

Offline: ``live/pacing.py`` imports no livekit, and PacingController is
duck-typed on ``update_options``, so a fake session is enough.
"""

from __future__ import annotations

from deepinterview_agent.live import pacing


class FakeSession:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def update_options(self, **kwargs) -> None:
        self.calls.append(kwargs)

    @property
    def last_endpointing(self) -> dict | None:
        for call in reversed(self.calls):
            if "endpointing_opts" in call:
                return call["endpointing_opts"]
        return None


# --- grace mapping -----------------------------------------------------------


def test_grace_per_profile() -> None:
    assert pacing.pacing_grace_sec("snappy") == 0.0
    assert pacing.pacing_grace_sec("balanced") == 3.0
    assert pacing.pacing_grace_sec("deep") == 6.0


def test_unknown_and_missing_profiles_fall_back_to_balanced() -> None:
    assert pacing.pacing_grace_sec(None) == 3.0
    assert pacing.pacing_grace_sec("") == 3.0
    assert pacing.pacing_grace_sec("turbo") == 3.0
    # Case-insensitive: the live worker compares provider strings without
    # lowercasing elsewhere, so this one must not.
    assert pacing.pacing_grace_sec("DEEP") == 6.0


# --- acceptance #2: snappy is a byte-for-byte no-op ---------------------------


def test_snappy_leaves_semantic_path_untouched() -> None:
    """No endpointing key at all — exactly the behaviour before pacing existed."""
    assert pacing.endpointing_for("snappy", semantic=True) is None


def test_snappy_reproduces_original_silence_window() -> None:
    assert pacing.endpointing_for("snappy", semantic=False) == {
        "min_delay": 1.2,
        "max_delay": 4.0,
    }


# --- acceptance #1: a 5s mid-answer silence survives `deep` -------------------


def test_deep_tolerates_a_five_second_pause() -> None:
    opts = pacing.endpointing_for("deep", semantic=True)
    assert opts is not None
    assert opts["min_delay"] > 5.0, "a 5s thinking pause must not end the turn"


def test_balanced_adds_grace_to_the_sdk_baseline() -> None:
    opts = pacing.endpointing_for("balanced", semantic=True)
    assert opts == {"min_delay": 0.5 + 3.0, "max_delay": 5.0}


def test_max_delay_never_drops_below_min_delay() -> None:
    """Otherwise an UNFINISHED turn would be cut off sooner than a finished one."""
    for profile in ("snappy", "balanced", "deep"):
        for semantic in (True, False):
            opts = pacing.endpointing_for(profile, semantic=semantic)
            if opts is None:
                continue
            assert opts["max_delay"] >= opts["min_delay"], (profile, semantic)


# --- coding round deepens automatically --------------------------------------


def test_coding_section_forces_at_least_deep() -> None:
    assert pacing.effective_profile("snappy", section="coding") == "deep"
    assert pacing.effective_profile("balanced", section="coding") == "deep"


def test_coding_section_does_not_downgrade_a_deeper_choice() -> None:
    assert pacing.effective_profile("deep", section="coding") == "deep"


def test_non_coding_sections_keep_the_chosen_profile() -> None:
    assert pacing.effective_profile("snappy", section="behavioral") == "snappy"
    assert pacing.effective_profile("snappy", section=None) == "snappy"


def test_snappy_gets_a_real_window_inside_coding() -> None:
    """The one case where snappy is NOT a no-op — typing needs the room."""
    opts = pacing.endpointing_for("snappy", semantic=True, section="coding")
    assert opts is not None
    assert opts["min_delay"] > 5.0


# --- thinking markers --------------------------------------------------------


def test_bare_hedges_are_thinking() -> None:
    for hedge in ("let me think", "hmm", "one second", "So...", "  Well  "):
        assert pacing.is_thinking_marker(hedge), hedge


# --- REGRESSION: mid-sentence filler must not freeze the interview -----------
# A real session logged 'in the, uh,' three times; each bought 20.5 SECONDS of
# silence, so the app looked hung while the candidate was mid-thought. Deepgram
# runs with filler_words=True, so these arrive constantly.


def test_mid_sentence_filler_is_not_a_hedge() -> None:
    for utterance in ("in the, uh,", "and then, um,", "we had, uh", "I think so"):
        assert not pacing.is_thinking_marker(utterance), utterance


def test_a_bare_filler_alone_is_still_a_hedge() -> None:
    """A standalone 'uh' with nothing else really does mean 'still thinking'."""
    for utterance in ("uh", "um", "hmm", "  Uh...  "):
        assert pacing.is_thinking_marker(utterance), utterance


def test_automatic_hedge_hold_is_short() -> None:
    """Nobody asked for it, so it must feel like a beat, not a freeze."""
    assert pacing.HEDGE_HOLD_SEC <= 6.0
    assert pacing.HEDGE_HOLD_SEC < pacing.THINKING_HOLD_SEC


def test_the_explicit_button_still_holds_long() -> None:
    assert pacing.THINKING_HOLD_SEC == 20.0


def test_note_transcript_uses_the_short_hold_not_the_button_hold() -> None:
    session = FakeSession()
    ctrl = pacing.PacingController(session, profile="balanced", semantic=True)
    assert ctrl.note_transcript("hmm", is_final=True) is True
    applied = session.last_endpointing["min_delay"]
    assert applied < 10.0, f"a hedge must not buy {applied}s of silence"


def test_a_real_answer_ending_in_a_hedge_word_is_not_thinking() -> None:
    """The length guard: a sentence that merely ends with "so" is a real turn."""
    assert not pacing.is_thinking_marker(
        "We sharded the write path and moved the hot keys onto their own cluster, so"
    )


def test_a_long_answer_containing_a_hedge_is_not_thinking() -> None:
    assert not pacing.is_thinking_marker(
        "Hmm, the tricky part was that the consumer rebalanced mid-batch and we "
        "lost the offset, which meant replaying the whole window."
    )


def test_empty_transcript_is_not_thinking() -> None:
    assert not pacing.is_thinking_marker("")
    assert not pacing.is_thinking_marker("   ...  ")


def test_non_english_hedges_are_recognised() -> None:
    assert pacing.is_thinking_marker("để tôi nghĩ", "vi")
    assert pacing.is_thinking_marker("un momento", "es")
    # English hedges stay available even in a non-English session, because STT
    # code-switches and candidates say "hmm" in every language.
    assert pacing.is_thinking_marker("hmm", "vi")


# --- one question per turn (WP-B2) -------------------------------------------


def test_count_questions() -> None:
    assert pacing.count_questions("How did you scale it?") == 1
    assert pacing.count_questions("What broke? And how did you fix it?") == 2
    assert pacing.count_questions("Walk me through the design.") == 0
    assert pacing.count_questions("それは何ですか？そしてなぜ？") == 2


# --- controller --------------------------------------------------------------


def test_controller_applies_pacing_on_section_change() -> None:
    session = FakeSession()
    ctrl = pacing.PacingController(session, profile="balanced", semantic=True)

    assert ctrl.sync_section("technical") is True
    assert session.last_endpointing == {"min_delay": 3.5, "max_delay": 5.0}

    assert ctrl.sync_section("coding") is True
    assert session.last_endpointing["min_delay"] > 5.0


def test_controller_ignores_a_repeated_section() -> None:
    session = FakeSession()
    ctrl = pacing.PacingController(session, profile="deep", semantic=True)
    assert ctrl.sync_section("coding") is True
    assert ctrl.sync_section("coding") is False


def test_hold_then_release_restores_the_profile() -> None:
    session = FakeSession()
    ctrl = pacing.PacingController(session, profile="balanced", semantic=True)
    ctrl.sync_section("technical")

    ctrl.hold(20.0)
    assert session.last_endpointing["min_delay"] >= 20.0

    ctrl.release()
    assert session.last_endpointing == {"min_delay": 3.5, "max_delay": 5.0}


def test_release_restores_sdk_baseline_for_snappy() -> None:
    """update_options cannot unset a value, so snappy restores it explicitly."""
    session = FakeSession()
    ctrl = pacing.PacingController(session, profile="snappy", semantic=True)
    ctrl.hold(20.0)
    ctrl.release()
    assert session.last_endpointing == {
        "min_delay": pacing.EOU_BASE_MIN_DELAY,
        "max_delay": pacing.EOU_BASE_MAX_DELAY,
    }


def test_a_section_change_does_not_undo_an_active_hold() -> None:
    session = FakeSession()
    ctrl = pacing.PacingController(session, profile="balanced", semantic=True)
    ctrl.hold(20.0)
    held = session.last_endpointing

    ctrl.sync_section("wrap")
    assert session.last_endpointing == held


def test_note_transcript_holds_only_on_a_final_hedge() -> None:
    session = FakeSession()
    ctrl = pacing.PacingController(session, profile="balanced", semantic=True)

    assert ctrl.note_transcript("let me think", is_final=False) is False
    assert session.calls == []

    assert ctrl.note_transcript("let me think", is_final=True) is True
    # The SHORT automatic hold — the 20s one belongs to the explicit button.
    assert session.last_endpointing["min_delay"] >= pacing.HEDGE_HOLD_SEC


def test_note_transcript_ignores_a_real_answer() -> None:
    session = FakeSession()
    ctrl = pacing.PacingController(session, profile="balanced", semantic=True)
    assert (
        ctrl.note_transcript(
            "I'd use a min-heap keyed on the deadline.", is_final=True
        )
        is False
    )
    assert session.calls == []


def test_controller_survives_a_failing_session() -> None:
    """Pacing is a comfort feature; it must never be able to break a turn."""

    class Exploding:
        def update_options(self, **kwargs):
            raise RuntimeError("boom")

    ctrl = pacing.PacingController(Exploding(), profile="deep", semantic=True)
    ctrl.sync_section("coding")
    ctrl.hold()
    ctrl.release()


# --- spoken-output discipline -------------------------------------------------
# Regression: a real coding session produced multi-part numbered walkthroughs
# with fenced code blocks, which TTS read aloud verbatim -- backticks, headings
# and the candidate's own code. The candidate asked it to slow down and it did
# not. Nothing in the prompt had ever said the channel was speech.


def test_clean_spoken_turn_has_no_problems() -> None:
    assert pacing.spoken_turn_problems(
        "Nice, that handles the empty case. What happens if two delimiters land "
        "next to each other?"
    ) == []


def test_code_fence_is_flagged() -> None:
    assert "markup" in pacing.spoken_turn_problems("Try this:\n```python\nx = 1\n```")


def test_heading_is_flagged() -> None:
    assert "markup" in pacing.spoken_turn_problems("### Step 1.1 — fix the header")


def test_numbered_list_is_flagged() -> None:
    assert "markup" in pacing.spoken_turn_problems(
        "Two things:\n1. rename the variable\n2. fix the loop"
    )


def test_bullet_list_is_flagged() -> None:
    assert "markup" in pacing.spoken_turn_problems("- strip the ends\n- collapse runs")


def test_an_overlong_turn_is_flagged() -> None:
    assert "too_long" in pacing.spoken_turn_problems("word " * 200)


def test_problems_compose() -> None:
    """The real failure was all three at once."""
    turn = "### Step 1\n```python\nx = 1\n```\n" + ("padding " * 80) + " ok? right?"
    problems = pacing.spoken_turn_problems(turn)
    assert {"markup", "too_long", "multi_question"} <= set(problems)


def test_prose_mentioning_a_hash_is_not_markup() -> None:
    """A '#' mid-sentence is a Python comment, not a heading — don't cry wolf."""
    assert not pacing.looks_like_markup(
        "Put a comment above it, something like # normalize whitespace, then fill it in."
    )


def test_a_decimal_number_is_not_a_list() -> None:
    assert not pacing.looks_like_markup("That runs in about 1.5 seconds on my box.")
