"""Sandbox + /v1/run tests (WP-A3).

The point of these is the DEFAULT: with RUN_CODE_PROVIDER unset there must be no
reachable execution path. The hardening argv is asserted literally, because a
silently-dropped flag is the difference between a sandbox and a root shell.

Nothing here executes anything — no container is ever started.
"""

from __future__ import annotations

from itertools import pairwise

from fastapi.testclient import TestClient

from deepinterview_agent.app import create_app
from deepinterview_agent.core.config import Settings
from deepinterview_agent.core.sandbox import (
    MAX_OUTPUT_BYTES,
    DockerSandbox,
    RunResult,
    _docker_argv,
    get_sandbox,
    is_supported,
    truncate_output,
)

# --- the default is OFF ------------------------------------------------------


def test_execution_is_disabled_by_default() -> None:
    assert Settings().run_code_provider == "none"
    assert get_sandbox(Settings()) is None


def test_unknown_provider_stays_disabled() -> None:
    """Fail closed: a typo must not silently enable code execution."""
    assert get_sandbox(Settings(run_code_provider="dokcer")) is None
    assert get_sandbox(Settings(run_code_provider="")) is None


def test_docker_provider_returns_a_sandbox() -> None:
    assert isinstance(get_sandbox(Settings(run_code_provider="docker")), DockerSandbox)


def test_run_endpoint_returns_503_when_disabled() -> None:
    """Acceptance #4: RUN_CODE_PROVIDER=none leaves no reachable path."""
    client = TestClient(create_app())
    res = client.post(
        "/v1/run",
        json={"session_id": "sess_x", "language": "python", "code": "print(1)"},
    )
    assert res.status_code == 503
    assert "disabled" in res.json()["detail"].lower()


# --- hardening ---------------------------------------------------------------


def test_argv_isolates_the_container() -> None:
    argv = _docker_argv("python")
    pairs = list(pairwise(argv))

    assert ("--network", "none") in pairs, "no network isolation"
    assert "--read-only" in argv, "root filesystem is writable"
    assert ("--user", "65534:65534") in pairs, "runs as root inside the container"
    assert ("--cap-drop", "ALL") in pairs, "capabilities not dropped"
    assert ("--security-opt", "no-new-privileges") in pairs
    assert "--rm" in argv, "container is not thrown away"


def test_argv_caps_resources() -> None:
    argv = _docker_argv("python")
    pairs = list(pairwise(argv))

    assert ("--memory", "128m") in pairs
    # Equal to --memory, or the cap is sidesteppable via swap.
    assert ("--memory-swap", "128m") in pairs
    assert ("--pids-limit", "64") in pairs, "fork bombs survive"
    assert ("--cpus", "1") in pairs


def test_tmpfs_is_not_executable() -> None:
    argv = _docker_argv("python")
    tmpfs = argv[argv.index("--tmpfs") + 1]
    assert "noexec" in tmpfs
    assert "nosuid" in tmpfs


def test_code_is_never_interpolated_into_a_shell() -> None:
    """The program arrives on stdin; argv carries no candidate-controlled text."""
    argv = _docker_argv("python")
    assert "--interactive" in argv
    assert argv[-2:] == ["python3", "-"]
    assert not any("sh" == part or part.endswith("/sh") for part in argv)


def test_unsupported_language_is_rejected() -> None:
    assert is_supported("python")
    assert not is_supported("ruby")
    assert not is_supported("plain")


# --- output handling ---------------------------------------------------------


def test_output_is_truncated() -> None:
    out = truncate_output("x" * 100_000)
    assert len(out.encode("utf-8")) <= MAX_OUTPUT_BYTES
    assert out.endswith("…output truncated…")


def test_small_output_is_untouched() -> None:
    assert truncate_output("hello\n") == "hello\n"


def test_timeout_is_reported_to_the_candidate() -> None:
    result = RunResult(stdout="", stderr="", exit_code=-1, timed_out=True)
    assert "killed after" in result.output


def test_empty_output_is_explicit() -> None:
    result = RunResult(stdout="", stderr="", exit_code=0, timed_out=False)
    assert result.output == "(no output)"


def test_stderr_reaches_the_interviewer() -> None:
    """The interviewer must see the failure the candidate sees."""
    result = RunResult(
        stdout="", stderr="Traceback...\nNameError: x", exit_code=1, timed_out=False
    )
    assert "NameError" in result.output
