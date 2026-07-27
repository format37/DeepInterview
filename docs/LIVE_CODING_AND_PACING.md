# Live coding, thinking pace, and report export

Three gaps found in a real self-hosted session (EN, ~19 min, mid-level AI-engineer JD,
Deepgram + ElevenLabs + OpenAI keys, July 2026). Each is scoped as an independent work
package with its own contract, so they can land in any order.

| WP | Gap | One-line fix |
|---|---|---|
| **WP-A** | The coding round is voice-only — the candidate has nowhere to write code and the agent never sees any | A code panel in the live room that streams snapshots to the agent |
| **WP-B** | The agent talks over thinking pauses; the candidate is pushed into answering on autopilot | A per-session pacing profile: thinking grace, one question per turn |
| **WP-C** | The report only exists as a web page | Export the ScoreCard as Markdown / YAML / JSON |

Guiding constraints from the repo (all three must hold):

- **Mock-first** — everything works with zero keys; new surfaces degrade to a hint, never a crash.
- **Contracts live in `packages/shared`** (TS source of truth, mirrored as Pydantic in
  `apps/agent/src/deepinterview_agent/shared_models.py`); parity tests must stay green.
- **No new provider dependency** for the base stack; code execution (WP-A3) is strictly opt-in.

---

## WP-A — Live coding panel

### Problem

`CodingRoundAgent` (`apps/agent/src/deepinterview_agent/live/handoffs.py`) already exists and
poses a hands-on problem, but the live room (`apps/web/components/interview/live-room.tsx`)
renders only `VoiceStage`, `TranscriptPanel`, `SessionTimer`, `ControlBar` and `TextFallback`.
There is no editor, no code in the session state, and no code in the transcript that the
scorer later reads. A candidate practising for a real live-coding round can talk about code
but cannot write it, and the interviewer cannot react to what is on the screen — which is the
single feature commercial mock-interview products charge for.

### A1 — Editor surface (web)

New component `apps/web/components/interview/code-panel.tsx`, mounted in the `Scaffold`
next to the transcript, shown when the session enters the `coding` section (and via a manual
toggle in `ControlBar` so it works even if the Director never hands off).

- Monospace textarea by default — **zero new dependencies**, always available.
- Optional syntax highlighting behind a lazy dynamic import (CodeMirror 6 is the smaller
  choice; load it only when the panel first opens so the base bundle is untouched).
- Language selector (python / typescript / sql / plain) — defaults to the first language
  named in the JD, falling back to `python`.
- Local persistence per `session_id` so a refresh does not lose the candidate's work.
- Fully keyboard-accessible; Tab must insert indentation without trapping focus
  (Esc then Tab escapes the editor — a11y requirement, see `CONTRIBUTING.md`).

### A2 — Getting the code to the agent

Reuse the existing path rather than inventing a transport: `live-room.tsx` already publishes
typed turns with `sendText(text, { topic: "lk.chat" })`, which the agent's `RoomIO` consumes.

Publish a **snapshot**, not keystrokes:

- Debounced at **2.5 s of inactivity**, plus an explicit **"Share code"** button and an
  automatic snapshot when the candidate stops speaking mid-round.
- Skip the publish if the buffer is byte-identical to the last one sent.
- Wrap the payload so the interviewer can tell code from speech:

```
[CODE python @ 04:12]
def two_sum(nums, target):
    ...
```

- Hard cap 8 KB per snapshot (truncate from the top with a `…truncated…` marker) so a paste
  bomb cannot blow the LLM context.

Agent side, in `_CODING_INSTRUCTIONS` (`live/handoffs.py`), append: *the candidate may send
code snapshots prefixed `[CODE …]`; treat them as the current state of their editor, not as
speech. Comment on what changed, ask about complexity, edge cases and naming, and point at a
line rather than reciting the whole file. Never paste a full corrected solution unless the
candidate asks — one hint at a time.*

### A3 — Optional execution (strictly opt-in, ships last)

`RUN_CODE_PROVIDER=none|docker` (default `none`, and `none` must remain the CI default).
When `docker`, a "Run" button posts the buffer to a new agent endpoint `POST /v1/run`, which
executes it in a throwaway container: no network, read-only root filesystem, non-root user,
128 MB memory, 5 s wall clock, stdout/stderr truncated to 4 KB. The result is published as a
`[RUN output]` turn so the interviewer sees the failure the candidate sees.

**Do not ship A3 before A1/A2 are stable.** Arbitrary code execution is the one place in this
repo where a mistake is a security incident rather than a bug; see `SECURITY.md`.

### A4 — Contracts and scoring

- `packages/shared`: extend the transcript turn with an optional discriminated
  `kind: "speech" | "code" | "run_output"` plus `language?: string`; mirror in
  `shared_models.py`; parity test must cover the new field.
- Persist code snapshots with the transcript checkpointing that already exists, so a killed
  worker loses seconds, not the candidate's solution.
- Post-phase: the scorer prompt should weigh the final code state and the *trajectory*
  (did it compile in their head, did they test it, did they fix the edge case after the hint).
  Add a `coding` competency to the rubric when a coding round actually happened, and never
  emit that competency otherwise — `no signal` is better than a fabricated score.

### Acceptance

1. With zero keys, opening the panel, typing and toggling the language works; snapshots are
   no-ops (mock adapter) and nothing crashes.
2. With live keys, a snapshot reaches the interviewer and the next agent turn references
   something specific from the code (a name, a line, a complexity claim).
3. The report shows the final code and the coding competency; sessions without a coding round
   are unchanged.
4. `RUN_CODE_PROVIDER=none` leaves no execution path reachable from the UI.

---

## WP-B — Thinking pace ("let me think" must be allowed)

### Problem

For English the worker uses the semantic end-of-turn model
(`build_turn_handling` in `apps/agent/src/deepinterview_agent/worker.py`): if the transcript
*looks* like a finished sentence, the agent starts talking. That is right for conversation and
wrong for a technical answer, where a 3–5 s silence is the candidate thinking, not yielding
the turn. Observed effect in the session: the interviewer filled every pause, training the
candidate to answer on autopilot — the opposite of what interview practice is for. Separately,
the interviewer sometimes stacked **two or three questions into one turn**, and the candidate
had to ask it to slow down.

### B1 — Pacing profile

New setup control (`apps/web/components/setup/setup-form.tsx`) — three presets, default
`balanced`, persisted on the session and passed to the worker:

| Profile | Thinking grace | Intended use |
|---|---|---|
| `snappy` | 0 s (current behaviour) | conversational / behavioural practice |
| `balanced` | 3 s | default |
| `deep` | 6 s | technical and coding rounds |

Implementation: keep the semantic EOU model, but gate the agent's reply on an additional
"thinking grace" timer after end-of-turn is detected — if new speech arrives during the grace
window, the turn continues and nothing was interrupted. For languages that fall back to
silence endpointing, add the grace to `min_delay` instead (`{"min_delay": 1.2 + grace}`).

Two refinements worth the small extra work:

- **Automatic deepening inside the coding round** — while `section == "coding"`, use at least
  the `deep` grace regardless of the profile; writing code has longer natural pauses than talking.
- **Thinking-marker suppression** — if the tail of the transcript matches a short list of
  hedges (`"let me think"`, `"one second"`, `"hmm"`, `"so…"`, and their equivalents in the
  supported languages), do not treat that as end of turn at all.

Also expose an explicit **"I'm still thinking"** button in `ControlBar`: pressing it holds the
floor for 20 s. Discoverable, zero ambiguity, and it works even when STT mishears.

### B2 — One question per turn

Strengthen the persona instructions in `live/handoffs.py` and `live/interviewer.py`:
*ask exactly ONE question per turn; never chain two questions with "and also"; if the answer
is incomplete, ask a single follow-up rather than a list.*

Add a cheap guard in the same place the transcript is assembled: if an agent turn contains
more than one `?`, log a `multi_question` warning with the session id. That gives a measurable
regression signal instead of relying on a candidate to notice and complain.

### Acceptance

1. `deep` profile: a 5 s mid-answer silence does not trigger the interviewer.
2. `snappy` reproduces today's timing exactly (no regression for existing users).
3. "I'm still thinking" holds the floor; the agent resumes cleanly after it lapses.
4. Over a 10-turn scripted session, zero agent turns contain two questions.

---

## WP-C — Report export

### Problem

The report (`apps/web/app/report/[id]/page.tsx`) is a web page only. Candidates want the
scorecard in their own prep loop — a git repo, notes, a spreadsheet, or another LLM that
builds a study plan from the gaps. Copy-pasting rendered HTML loses the structure that makes
the ScoreCard useful.

### Scope

An **Export** control on the report header with three formats, all generated client-side from
the ScoreCard the page already has (no new endpoint, no server round-trip):

- **Markdown** — human-readable: summary, overall, per-competency table, strengths, gaps,
  next steps, language report, and the full transcript with the code snapshots from WP-A.
- **YAML** and **JSON** — the raw `ScoreCard` contract, so downstream tooling can parse it.
  JSON is the same shape the agent API already returns; YAML is a serialisation of it.

Filename: `deepinterview-<session_id>-<yyyy-mm-dd>.<ext>`. Add a "Copy to clipboard" next to
"Download" — for pasting straight into a chat with a study coach.

Non-goals for this WP: PDF rendering, emailing reports, any server-side storage of exports.

### Acceptance

1. Markdown export opens cleanly in any editor and contains every section shown on screen.
2. JSON export validates against the `ScoreCard` schema in `packages/shared`.
3. Export works with zero keys on a mock-scored session.

---

## Suggested order

**WP-B** first — it is the smallest change with the largest effect on practice quality, and it
is a prerequisite for a usable coding round (long pauses are the norm while writing code).
Then **WP-A1/A2** (the panel and snapshot transport, no execution), then **WP-C**, and only
then **WP-A3** if there is appetite for sandboxing.
