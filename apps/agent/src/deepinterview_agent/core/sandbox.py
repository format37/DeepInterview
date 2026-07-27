"""Throwaway-container execution for candidate code (WP-A3).

READ THIS BEFORE ENABLING
=========================
This is the one place in the repo where a mistake is a security incident rather
than a bug (see SECURITY.md). It runs code a stranger typed into a web page.

It is OFF by default (``RUN_CODE_PROVIDER=none``) and there is no path to reach
it from the UI when off — the web app never renders a Run button, and the route
returns 503.

Turning it on requires giving the agent container access to a Docker socket,
which is **root-equivalent on the host**: anything that can talk to the daemon
can start a privileged container and escape. Do not enable this on a machine
where that matters, and never expose the agent API beyond localhost with it on.
A per-run VM or a dedicated hardened runner (gVisor, Firecracker, a remote
execution service) is the right answer for a real deployment; this provider is
sized for a local self-host practising alone.

Hardening applied to every run, all verified in the argv below:
  --network none            no egress, no lateral movement
  --read-only               immutable root filesystem
  --user 65534:65534        nobody; never root inside the container
  --memory / --memory-swap  128MB hard cap, swap pinned equal so it cannot spill
  --pids-limit 64           fork bombs die
  --cpus 1                  one core
  --cap-drop ALL            no capabilities at all
  --security-opt no-new-privileges
  tmpfs /tmp (64MB, noexec)  somewhere writable that cannot host a payload
  5s wall clock             enforced OUTSIDE the container too, then killed
  4KB stdout/stderr         truncated, so output cannot blow the LLM context
"""

from __future__ import annotations

import asyncio
import shutil
from dataclasses import dataclass

from .logging import get_logger

log = get_logger(__name__)

# Wall clock. Also enforced by the caller, because a hung `docker run` that
# never starts a container would otherwise wait forever.
RUN_TIMEOUT_SEC = 5.0
# Grace given to `docker kill` after the wall clock expires.
_KILL_GRACE_SEC = 5.0

# stdout/stderr ceiling. The result is published into the interviewer's context.
MAX_OUTPUT_BYTES = 4096
_TRUNCATION_NOTE = "\n…output truncated…"

# Minimal, widely-mirrored images. Pinned to a digest-free tag deliberately:
# the operator opts in, and pulling is their decision (see _ensure_image).
_IMAGES: dict[str, str] = {
    "python": "python:3.12-alpine",
}

# Interpreter argv inside the container. The program arrives on stdin so no
# candidate-controlled string is ever interpolated into a shell command.
_COMMANDS: dict[str, list[str]] = {
    "python": ["python3", "-"],
}

SUPPORTED_LANGUAGES = tuple(_IMAGES)


@dataclass(frozen=True)
class RunResult:
    stdout: str
    stderr: str
    exit_code: int
    timed_out: bool

    @property
    def output(self) -> str:
        """Combined output as the interviewer should see it."""
        parts = []
        if self.stdout.strip():
            parts.append(self.stdout.rstrip())
        if self.stderr.strip():
            parts.append(self.stderr.rstrip())
        if self.timed_out:
            parts.append(f"(killed after {RUN_TIMEOUT_SEC:.0f}s)")
        if not parts:
            parts.append("(no output)")
        return "\n".join(parts)


def truncate_output(text: str, *, limit: int = MAX_OUTPUT_BYTES) -> str:
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= limit:
        return text
    keep = max(0, limit - len(_TRUNCATION_NOTE.encode("utf-8")))
    return encoded[:keep].decode("utf-8", errors="ignore") + _TRUNCATION_NOTE


def is_supported(language: str) -> bool:
    return language in _IMAGES


def _docker_argv(language: str) -> list[str]:
    """The full hardened argv. Kept in one place so it can be asserted in tests."""
    return [
        "docker",
        "run",
        "--rm",
        "--interactive",
        # --- isolation -------------------------------------------------------
        "--network",
        "none",
        "--read-only",
        "--user",
        "65534:65534",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        # --- resources -------------------------------------------------------
        "--memory",
        "128m",
        # Equal to --memory so the cap cannot be sidestepped via swap.
        "--memory-swap",
        "128m",
        "--pids-limit",
        "64",
        "--cpus",
        "1",
        # Somewhere writable (some interpreters need it) that cannot execute.
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,size=64m",
        # Belt-and-braces: the daemon kills it even if we lose the process.
        "--stop-timeout",
        "1",
        _IMAGES[language],
        *_COMMANDS[language],
    ]


class DockerSandbox:
    """Runs a snippet in a throwaway container. Never raises to the caller."""

    def __init__(self, *, timeout_sec: float = RUN_TIMEOUT_SEC) -> None:
        self._timeout = timeout_sec

    @staticmethod
    def available() -> bool:
        return shutil.which("docker") is not None

    async def run(self, code: str, language: str) -> RunResult:
        if not is_supported(language):
            return RunResult(
                stdout="",
                stderr=f"Running {language} is not supported yet.",
                exit_code=2,
                timed_out=False,
            )
        if not self.available():
            return RunResult(
                stdout="",
                stderr="Code execution is unavailable (no docker CLI in the agent container).",
                exit_code=2,
                timed_out=False,
            )

        argv = _docker_argv(language)
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except Exception:
            log.exception("sandbox: could not start docker")
            return RunResult(
                stdout="",
                stderr="Code execution failed to start.",
                exit_code=2,
                timed_out=False,
            )

        timed_out = False
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(code.encode("utf-8")), timeout=self._timeout
            )
        except TimeoutError:
            timed_out = True
            stdout, stderr = b"", b""
            # Kill the docker CLI; --rm plus --stop-timeout reaps the container.
            try:
                proc.kill()
                await asyncio.wait_for(proc.wait(), timeout=_KILL_GRACE_SEC)
            except (ProcessLookupError, TimeoutError, OSError):
                # Already gone, or wedged. `--rm` plus `--stop-timeout` means
                # the daemon still reaps the container either way.
                log.warning("sandbox: docker process did not die cleanly")
        except Exception:
            log.exception("sandbox: execution error")
            return RunResult(
                stdout="",
                stderr="Code execution failed.",
                exit_code=2,
                timed_out=False,
            )

        return RunResult(
            stdout=truncate_output(stdout.decode("utf-8", errors="replace")),
            stderr=truncate_output(stderr.decode("utf-8", errors="replace")),
            exit_code=proc.returncode if proc.returncode is not None else -1,
            timed_out=timed_out,
        )


def get_sandbox(settings) -> DockerSandbox | None:
    """The configured sandbox, or None when execution is disabled.

    ``none`` (the default, and the CI default) must always return None so no
    execution path is reachable.
    """
    provider = (getattr(settings, "run_code_provider", "none") or "none").lower()
    if provider == "none":
        return None
    if provider == "docker":
        return DockerSandbox()
    log.warning("Unknown run_code_provider=%r; code execution stays disabled.", provider)
    return None
