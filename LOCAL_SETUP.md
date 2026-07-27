# Local setup notes (this machine)

Untracked working notes for the local install. Not upstream documentation —
several points below contradict the README, which is noted where it happens.

## Run it

```bash
cd /home/alex/projects/DeepInterview
docker compose --profile live up -d      # web + agent-api + lightrag + livekit + worker
docker compose --profile live down       # stop
```

Then open <http://localhost:3000> → **Start free** → pick a Quick demo card
(or paste a CV + JD) → **Start interview**.

- web <http://localhost:3000> (bound 0.0.0.0 — reachable from your LAN with no auth)
- agent API <http://localhost:8000> (localhost only)
- lightrag <http://localhost:9621> (localhost only)
- livekit ws://localhost:7880 (host network)

Without `--profile live` you get web + agent-api + lightrag only: prep works,
the interview screen dead-ends on a canned preview.

## Node 20 will not work

`.nvmrc` says 22 and `package.json` pins `pnpm@11.5.2`. Under the default
Node 20.19.4 on this box, pnpm 11 dies with
`ERR_VM_DYNAMIC_IMPORT_CALLBACK_MISSING`. Corepack is not at fault — pnpm 10.x
runs fine on Node 20; pnpm 11.5.2 specifically does not. Always:

```bash
nvm use 22        # 22.20.0 installed
```

## Docker networking: subnet is pinned deliberately

This host's daemon has exhausted **both** default address pools (all fifteen
`172.17`–`172.31` /16s and all sixteen `192.168.x` /20s across 34 networks), so
a normal `docker compose up` fails with:

```
all predefined address pools have been fully subnetted
```

`docker-compose.override.yml` pins `10.89.7.0/24` to bypass the allocator.
This was chosen over `docker network prune` (which would delete 24 other
projects' networks and break any declared `external: true`) and over editing
`/etc/docker/daemon.json` (needs a daemon restart). Any *other* project that
hits this error needs the same treatment.

## LiveKit is self-hosted here

Upstream assumes LiveKit Cloud — there is no livekit-server anywhere in the
repo. `docker-compose.override.yml` adds one in `--dev` mode
(`devkey`/`secret`) on the compose bridge network, with ports published on
loopback only.

It ran on `network_mode: host` at first, which backfired: host networking exposes
all 34 IPv4 interfaces on this box (one gateway per docker network from every
other project), so livekit offered the browser **1006 ICE candidates** and
Firefox failed with "could not establish pc connection". On the bridge the
container has ONE interface and offers 2 candidates.

`LIVEKIT_URL` is read independently by two processes and the values differ:

| Consumer | Value | Why |
|---|---|---|
| web (→ browser) | `ws://localhost:7880` | root `.env`; handed to the browser in the minted token |
| worker container | `ws://host.docker.internal:7880` | override file; `localhost` inside the container is the container |

Verified working: worker log shows `registered worker … url: ws://host.docker.internal:7880`.

The `InsecureKeyLengthWarning` in the worker log is expected — the dev secret
is 6 bytes. Harmless locally; would need real generated keys if ever exposed.

## OPENAI_MODEL must be set explicitly

The repo defaults to `gpt-5.1-mini`, and its own source comment flags that id
as unverified. **It does not exist on this account.** Measured with the
adapter's exact call shape (chat.completions + `response_format: json_object`):

| Model | Latency |
|---|---|
| `gpt-4.1-mini` | 800 ms |
| `gpt-5.1` | 1225 ms ← currently set |
| `gpt-5-mini` | 4547 ms |

One model id serves **both** the live turn path and prep/scoring, so latency is
a real UX trade-off. Switch to `gpt-4.1-mini` in `.env` if the interviewer
feels laggy.

## Silent mock fallback — the main trap

Nothing validates config at startup. Every missing or misspelled value degrades
to a mock adapter with only a log line; the UI shows plausible fake output
instead of an error. Provider values are matched **case-sensitively** in the
live worker — lowercase only (`openai`, `elevenlabs`, `deepgram`).

Tells that you are on mocks:

- prep summary reads **"1 questions · 1 min"** with a single "Intro" chip
- interview question text is the literal string `mock`
- `docker compose logs agent-api | grep -i mockllm` returns hits

A healthy run has zero MockLLM warnings (verified).

## Known-degraded things (not misconfiguration)

- **Persona avatars 404.** The picker points at `/avatars/*.jpg` but
  `apps/web/public/` does not exist and `avatars.manifest.json` ships
  `"packs": []`, so `deepinterview avatars pull` fetches nothing. Cosmetic —
  empty bordered boxes on the first screen.
- **Company research is fabricated.** No Tavily/Exa key → `SEARCH_PROVIDER=mock`,
  so the "Company intel" card invents snippets and cites
  `https://example.com/mock/N`. The surrounding LLM call is still real.
- **ElevenLabs free tier: 10,000 characters total** (~10 min of interviewer
  speech). Runs out silently mid-interview.
- **Nothing persists.** No Supabase, no volumes, no bind mounts. Sessions live
  in the agent-api process's memory — `docker compose restart agent-api` wipes
  every session and report. A `/report/<id>` opened after a restart renders a
  fully fabricated `SAMPLE_SCORECARD`, marked only by a small
  "Preview (sample data)" badge.
- **Scanned/photo CVs fail.** The OCR fallback is Gemini-only and gated on
  `llm_provider == "gemini"`; there is no OpenAI equivalent. Text-layer
  PDF/DOCX parse fine via markitdown. Paste the text if a CV is a scan.
- **No R2**, so an uploaded CV file is inlined as a base64 data URL and is
  capped by Next's 1 MB server-action limit (~750 KB of file). Pasting text has
  no such limit.
- **Agent containers need PyPI at every start** — the compose command is
  `uv run …`, which re-syncs before launching. Not air-gap capable.

## Local (non-Docker) path

Only if you want `pnpm dev`. Two gotchas the README gets wrong:

1. `pnpm dev` starts **only** Next.js on :3000 — it does *not* start the agent.
   Run it yourself, from inside `apps/agent` (the agent reads `.env` relative to
   the working directory):
   ```bash
   cd apps/agent && uv run uvicorn deepinterview_agent.app:app --port 8000
   ```
2. Plain `uv sync` does **not** install the OpenAI SDK — it is an optional
   extra, and the failure is deferred to the first call, then swallowed into a
   mock. You need:
   ```bash
   uv --directory apps/agent sync --extra openai
   ```

Also note `deepinterview init` run interactively **overwrites**
`apps/agent/.env` and `apps/web/.env.local` with no confirmation. Do all
editing in the root `.env`.

---

## Live coding + thinking pace (WP-A / WP-B)

Implemented from `docs/LIVE_CODING_AND_PACING.md`. WP-C (report export) was not
part of this scope.

### Using it

- **Setup screen** now has a **Thinking pace** card: `snappy` / `balanced`
  (default) / `deep`. It rides on the question plan, so the live worker reads it
  back with the rest of the context.
- **In the interview**, the control bar gained a **code toggle** and a
  **Thinking** button. The code panel also opens automatically when the
  interviewer hands off to the coding round (the worker publishes the section as
  a `di.section` participant attribute).
- **The report** grows a "Your code" card with the final solution and the
  earlier snapshots, plus a `coding` competency — but only when a coding round
  actually happened.

### How the thinking grace works

Not a bolted-on timer. Verified against livekit-agents 1.6.7
(`voice/audio_recognition.py::_bounce_eou_task`): `min_delay` is the wait after
speech stops when the semantic model thinks the turn IS finished, `max_delay`
when it thinks it is not. The grace is added to `min_delay`, so it composes with
the semantic model, and speech arriving inside the window simply continues the
turn.

`snappy` is a deliberate no-op: it sets no endpointing key on the semantic path
and keeps the original 1.2s/4.0s window on the fallback path, so existing
sessions are unchanged. The coding round always runs at least `deep`, because
typing produces longer pauses than talking.

### Code execution is OFF and should stay off

`RUN_CODE_PROVIDER=none` (the default) means there is **no reachable execution
path**: the agent's `POST /v1/run` returns 503, the web proxy returns 503 without
even contacting the agent, and no Run button is rendered. Verified on the running
stack.

Setting it to `docker` runs candidate code in a throwaway container — no network,
read-only root, non-root user, 128MB with swap pinned equal, 64 pids, 1 CPU,
noexec tmpfs, 5s wall clock, 4KB output cap (all asserted in
`tests/test_sandbox.py`). **But it needs a Docker socket inside the agent
container, which is root-equivalent on this host.** The agent-api container also
runs as root. Do not enable it here without deciding that is acceptable; a
per-run VM or a hardened runner is the right answer for anything shared.

### Deliberately deferred

- **Syntax highlighting.** The panel is a plain monospace textarea. The doc lists
  CodeMirror behind a lazy import as optional; it needs a new runtime dependency
  (and this repo runs a lockfile supply-chain check), and no WP-A acceptance
  criterion depends on it. Everything else in A1 — language selector, per-session
  persistence, Tab-indents-with-Esc-escape — is implemented.
- **WP-C report export** (Markdown / YAML / JSON) — out of the agreed scope.
