"""Code-panel wire-format tests (WP-A2).

``live/codepanel.py`` imports no livekit, so this runs in the offline suite.
"""

from __future__ import annotations

from deepinterview_agent.live import codepanel

# --- parsing -----------------------------------------------------------------


def test_parses_a_snapshot() -> None:
    payload = codepanel.parse_code_message(
        "[CODE python @ 04:12]\ndef two_sum(nums, target):\n    return None\n"
    )
    assert payload is not None
    assert payload.language == "python"
    assert payload.at_sec == 252.0
    assert payload.code.startswith("def two_sum")
    assert payload.shared is False


def test_shared_flag_marks_an_explicit_share() -> None:
    payload = codepanel.parse_code_message("[CODE python @ 00:30 shared]\nx = 1\n")
    assert payload is not None
    assert payload.shared is True


def test_header_without_a_clock_is_accepted() -> None:
    payload = codepanel.parse_code_message("[CODE sql]\nSELECT 1;")
    assert payload is not None
    assert payload.at_sec == 0.0
    assert payload.language == "sql"


def test_speech_is_not_a_snapshot() -> None:
    assert codepanel.parse_code_message("I'd use a hash map here.") is None
    assert codepanel.parse_code_message("") is None


def test_header_with_an_empty_body_is_not_a_snapshot() -> None:
    """An empty editor is not worth showing the interviewer."""
    assert codepanel.parse_code_message("[CODE python @ 00:10]\n   \n") is None


def test_unknown_language_is_normalised() -> None:
    """A hostile client must not be able to inject a string into the prompt."""
    payload = codepanel.parse_code_message("[CODE brainfuck]\n++++.")
    assert payload is not None
    assert payload.language == "plain"


def test_malformed_clock_degrades_to_zero() -> None:
    payload = codepanel.parse_code_message("[CODE python @ ::::]\nx = 1")
    assert payload is None or payload.at_sec == 0.0


def test_clock_parsing() -> None:
    assert codepanel.parse_code_message("[CODE python @ 00:00]\nx").at_sec == 0.0
    assert codepanel.parse_code_message("[CODE python @ 1:00]\nx").at_sec == 60.0
    assert codepanel.parse_code_message("[CODE python @ 1:01:01]\nx").at_sec == 3661.0


# --- truncation --------------------------------------------------------------


def test_small_snapshots_are_untouched() -> None:
    code = "print('hi')\n"
    assert codepanel.truncate_snapshot(code) == code


def test_oversized_snapshots_are_capped_from_the_top() -> None:
    """The END of the buffer is where the candidate is actually working."""
    code = "\n".join(f"line{i}" for i in range(5000))
    out = codepanel.truncate_snapshot(code)
    assert len(out.encode("utf-8")) <= codepanel.MAX_SNAPSHOT_BYTES
    assert out.startswith(codepanel.TRUNCATION_MARKER)
    assert out.rstrip().endswith("line4999")


def test_a_paste_bomb_cannot_blow_the_context_window() -> None:
    payload = codepanel.parse_code_message("[CODE python]\n" + ("x" * 100_000))
    assert payload is not None
    assert len(payload.code.encode("utf-8")) <= codepanel.MAX_SNAPSHOT_BYTES


def test_truncation_is_byte_based_not_character_based() -> None:
    """A multi-byte paste must not slip past a character-length check."""
    code = "日" * 8000  # 24000 bytes
    out = codepanel.truncate_snapshot(code)
    assert len(out.encode("utf-8")) <= codepanel.MAX_SNAPSHOT_BYTES


# --- thinking signal ---------------------------------------------------------


def test_thinking_signal() -> None:
    assert codepanel.is_thinking_signal("[THINKING]")
    assert codepanel.is_thinking_signal("  [thinking]  ")
    assert not codepanel.is_thinking_signal("I'm thinking about it")
    assert not codepanel.is_thinking_signal("")


# --- round trip --------------------------------------------------------------


def test_format_then_parse_round_trips() -> None:
    wire = codepanel.format_code_message("python", "x = 1\n", 252.0)
    payload = codepanel.parse_code_message(wire)
    assert payload is not None
    assert payload.language == "python"
    assert payload.at_sec == 252.0
    assert payload.code == "x = 1\n"


def test_format_then_parse_round_trips_the_shared_flag() -> None:
    wire = codepanel.format_code_message("sql", "SELECT 1;", 5.0, shared=True)
    payload = codepanel.parse_code_message(wire)
    assert payload is not None
    assert payload.shared is True
