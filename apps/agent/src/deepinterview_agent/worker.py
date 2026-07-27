"""LiveKit Agents worker entrypoint for the DeepInterview live voice loop (WP-5).

REQUIRES the optional ``livekit`` extra and live keys to RUN:

    uv sync --extra livekit
    # plus LIVEKIT_URL / LIVEKIT_API_KEY / LIVEKIT_API_SECRET and an STT/TTS/LLM
    # provider + key (Deepgram / Cartesia / OpenAI / Gemini); falls back to the
    # most basic available component when a provider/key is missing.

    python -m deepinterview_agent.worker dev      # or: start / connect

This module imports ``livekit.agents`` at load time, so it is never imported by
the offline test path. It wires a precomputed ``InterviewContext`` (built by the
WP-6 prep pipeline) into a lean live :class:`Interviewer` session: heavy
reasoning already happened in prep; the turn path stays cheap. Persistence +
scoring are deferred to a shutdown callback so they never block a turn.
"""

from __future__ import annotations

import asyncio

from livekit.agents import (
    AgentSession,
    JobContext,
    JobProcess,
    WorkerOptions,
    cli,
    metrics,
)

from .core.config import get_settings
from .core.deps import build_deps
from .core.logging import get_logger
from .live import codepanel, state
from .live import pacing as pacing_mod
from .live.director import Director
from .live.flusher import TranscriptFlusher
from .live.guard import SessionGuard
from .live.guard import wrap_up_line as guard_wrap_up_line
from .live.interviewer import Interviewer
from .live.state import InterviewUserdata
from .shared_models import CodeSnapshot, InterviewContext, RoomMetadata, ScoreRequest

log = get_logger(__name__)


def wire_audio_path_logging(ctx: JobContext, session) -> None:
    """INFO-level tracing of the candidate→agent audio path.

    The default SDK logs are silent about track publish/subscribe and user
    speech state, which made a "the agent never hears the candidate" failure
    undiagnosable from logs. One line per lifecycle event, low volume.
    """

    def _kind(pub) -> str:
        return str(getattr(pub, "kind", "?"))

    @ctx.room.on("participant_connected")
    def _on_participant(p) -> None:
        log.info("audio-path: participant connected identity=%s", p.identity)

    @ctx.room.on("track_published")
    def _on_published(pub, p) -> None:
        log.info("audio-path: track PUBLISHED kind=%s muted=%s by %s",
                 _kind(pub), getattr(pub, "muted", "?"), p.identity)

    @ctx.room.on("track_subscribed")
    def _on_subscribed(track, pub, p) -> None:
        log.info("audio-path: track SUBSCRIBED kind=%s from %s", _kind(pub), p.identity)

    @ctx.room.on("track_muted")
    def _on_muted(pub, p) -> None:
        log.info("audio-path: track MUTED kind=%s by %s", _kind(pub), p.identity)

    for p in ctx.room.remote_participants.values():
        pubs = {sid: _kind(pub) for sid, pub in p.track_publications.items()}
        log.info("audio-path: already present identity=%s tracks=%s", p.identity, pubs)

    @session.on("user_state_changed")
    def _on_user_state(ev) -> None:
        log.info("audio-path: user state -> %s", getattr(ev, "new_state", ev))

    @session.on("user_input_transcribed")
    def _on_user_transcribed(ev) -> None:
        log.info("audio-path: user transcript final=%s len=%d",
                 getattr(ev, "is_final", "?"), len(getattr(ev, "transcript", "") or ""))


def wire_transcript_capture(
    session, userdata: InterviewUserdata, *, tag_questions: bool = True
) -> None:
    """Capture every committed conversation turn into the flat transcript log.

    ``conversation_item_added`` fires for both the candidate's real STT
    transcript and the agent's actually-spoken replies, so the persisted
    transcript reflects what was said — it no longer depends on the LLM
    remembering to call ``save_answer``, and an abrupt disconnect keeps every
    turn committed so far. Answers for scoring come from ``save_answer`` ->
    ``ctx.answers``, with ``state.reconstruct_answers`` recovering any unsaved
    ones from this log at shutdown.

    ``tag_questions=False`` skips the per-turn question-id tag for sessions
    that reuse an interview context but are not answering its plan (the study
    coach) — otherwise coach chat would carry stale interview question ids.
    """

    @session.on("conversation_item_added")
    def _on_item(ev) -> None:
        item = ev.item
        role = getattr(item, "role", None)
        text = getattr(item, "text_content", None)
        if role in ("user", "assistant") and text:
            if role == "assistant":
                # Regression signal for spoken-output discipline. The persona is
                # instructed to speak ONE point per turn with no markdown; a
                # chat model's default is the opposite, and the failure is one a
                # candidate has to notice and complain about mid-interview. So
                # measure it rather than trusting the prompt.
                problems = pacing_mod.spoken_turn_problems(text)
                if problems:
                    log.warning(
                        "spoken_turn: session=%s problems=%s chars=%d turn=%r",
                        userdata.session_id,
                        ",".join(problems),
                        len(text),
                        text[:200],
                    )
            if tag_questions:
                state.add_turn(userdata, role, text)
            else:
                userdata.transcript.append({"role": role, "text": text})


def wire_pacing(session, pacing, userdata: InterviewUserdata) -> None:
    """Let the candidate hedge out loud without losing the floor.

    A short trailing "let me think" / "hmm" is thinking, not yielding, so it
    extends the grace instead of ending the turn. The hold lapses on its own so
    a mis-detection costs one pause, never the session.
    """
    release_task: dict[str, object] = {}

    def _schedule_release(seconds: float) -> None:
        previous = release_task.get("task")
        if previous is not None:
            previous.cancel()  # type: ignore[attr-defined]

        # Cancellation is the normal path when a newer hold supersedes this one:
        # the newer task then owns the release, so letting CancelledError
        # propagate is exactly right.
        async def _release_later() -> None:
            await asyncio.sleep(seconds)
            pacing.release()

        release_task["task"] = asyncio.create_task(_release_later())

    @session.on("user_input_transcribed")
    def _on_transcript(ev) -> None:
        text = getattr(ev, "transcript", "") or ""
        if pacing.note_transcript(text, is_final=bool(getattr(ev, "is_final", False))):
            log.info(
                "pacing: hedge held the floor %.0fs (%r)",
                pacing_mod.HEDGE_HOLD_SEC,
                text[-40:],
            )
            _schedule_release(pacing_mod.HEDGE_HOLD_SEC)

    userdata.pacing = pacing


def _section_change_handler(ctx: JobContext, pacing):
    """Deepen pacing for the coding round and tell the browser it started.

    The web app has no other way to learn the section — the worker publishes
    only audio and transcriptions — so a participant attribute is the cheapest
    sub-second signal. Both halves are best-effort: neither is worth failing a
    turn over.
    """

    async def _publish(section: str | None) -> None:
        try:
            await ctx.room.local_participant.set_attributes(
                {"di.section": section or ""}
            )
        except Exception:  # noqa: BLE001 - the panel toggle still works manually
            log.debug("section: could not publish di.section=%s", section)

    def _on_change(section: str | None) -> None:
        if pacing.sync_section(section):
            log.info("section: -> %s (pacing profile=%s)", section, pacing.profile)
        asyncio.create_task(_publish(section))

    return _on_change


def build_code_text_input_cb(userdata: InterviewUserdata):
    """Handle ``[CODE ...]`` / ``[THINKING]`` on the existing lk.chat topic.

    Everything else falls through to the SDK's default behaviour for typed
    answers, so the accessibility text box keeps working exactly as before.

    Snapshots are ingested SILENTLY (chat context + transcript, no reply) unless
    the candidate pressed "Share code". A debounced editor would otherwise make
    the interviewer talk every few seconds while the candidate is mid-thought,
    which is the very problem WP-B exists to fix.
    """

    async def _text_input_cb(session, ev) -> None:
        text = getattr(ev, "text", "") or ""

        if codepanel.is_thinking_signal(text):
            pacing = getattr(userdata, "pacing", None)
            if pacing is not None:
                pacing.hold(pacing_mod.THINKING_HOLD_SEC)
                log.info("pacing: explicit thinking hold (%.0fs)", pacing_mod.THINKING_HOLD_SEC)

                async def _release_later() -> None:
                    await asyncio.sleep(pacing_mod.THINKING_HOLD_SEC)
                    pacing.release()

                asyncio.create_task(_release_later())
            return

        payload = codepanel.parse_code_message(text)
        if payload is None:
            # Ordinary typed answer — reproduce the SDK default exactly.
            async with session._claim_user_turn():
                await session.interrupt()
                session.generate_reply(user_input=text)
            return

        record_code_snapshot(userdata, payload)

        if payload.shared:
            async with session._claim_user_turn():
                await session.interrupt()
                session.generate_reply(user_input=text)
            return

        # Silent ingest: the interviewer sees the editor on its next natural
        # turn. update_chat_ctx does not fire conversation_item_added, so the
        # transcript entry is written by record_code_snapshot above.
        try:
            agent = session.current_agent
            chat_ctx = agent.chat_ctx.copy()
            chat_ctx.add_message(role="user", content=text)
            await agent.update_chat_ctx(chat_ctx)
        except Exception:  # noqa: BLE001 - the snapshot is still persisted
            log.warning("code panel: could not inject snapshot into chat context")

    return _text_input_cb


def record_code_snapshot(userdata: InterviewUserdata, payload) -> bool:
    """Persist a snapshot on the context and log it as a `code` turn.

    Returns False when the buffer is byte-identical to the last one recorded —
    the web debounce already skips those, but the client is not trusted and a
    reconnect can replay one.

    Snapshots go on ``ctx.code_snapshots`` (not just the transcript) because the
    scorer only ever loads the context; the transcript column is written but
    never read back.
    """
    snapshots = userdata.ctx.code_snapshots
    if snapshots and snapshots[-1].code == payload.code:
        return False
    question = state.current_question(userdata)
    snapshots.append(
        CodeSnapshot(
            language=payload.language,
            code=payload.code,
            at_sec=payload.at_sec,
            question_id=question.id if question is not None else "",
        )
    )
    state.add_turn(
        userdata,
        "user",
        payload.code,
        kind="code",
        language=payload.language,
    )
    return True


# --- component factories -----------------------------------------------------
# Each returns the configured provider plugin, or the most basic available
# fallback when the selected provider's key is missing (English-first defaults).


# Map our primary-language code onto the speech providers so STT transcribes —
# and TTS speaks — in the candidate's language, not just English. Deepgram
# nova-3 and Cartesia sonic-3 are multilingual; codes default to English when a
# language isn't mapped. `mixed` (code-switching) uses Deepgram's "multi" model.
_STT_LANG = {"en": "en", "vi": "vi", "es": "es", "zh": "zh", "fr": "fr", "de": "de", "ja": "ja"}
_TTS_LANG = {"en": "en", "vi": "vi", "es": "es", "zh": "zh", "fr": "fr", "de": "de", "ja": "ja"}


def _stt_lang(language: str, mixed: bool) -> str:
    return "multi" if mixed else _STT_LANG.get(language, "en")


def _deepgram_stt(lang: str, model: str, api_key=None):
    """Return a configured deepgram.STT instance with tuned params for each language tier.

    nova-3 (en/multi):
      - endpointing_ms=25: aggressive VAD is fine; semantic EOU model handles turns.
      - numerals=True: gated to this tier to keep the nova-2 flag set minimal —
        bad flag combos on non-English streams fail SILENTLY with zero
        transcripts (see the nova-3+vi note in build_stt), and smart_format
        already covers number formatting where supported.
      - keyterm: not set here (per-session domain terms could be injected later).

    nova-2 (all other languages incl. vi):
      - endpointing_ms=300: Deepgram's own server-side silence window; 25ms fires
        too eagerly for languages with more within-utterance pauses (e.g. Vietnamese),
        flooding us with fragmented partials before our LiveKit 1.2s window acts.

    smart_format=True applies to BOTH tiers (broadly language-supported:
    number/date formatting).
    """
    from livekit.plugins import deepgram

    is_nova3 = model == "nova-3"
    kwargs = dict(  # noqa: C408 - kwargs dict is mutated/expanded below; dict() reads better here
        language=lang,
        model=model,
        punctuate=True,
        filler_words=True,
        vad_events=True,
        numerals=is_nova3,
        smart_format=True,
        endpointing_ms=25 if is_nova3 else 300,
    )
    if api_key is not None:
        kwargs["api_key"] = api_key
    return deepgram.STT(**kwargs)


def build_stt(settings, language="en", mixed=False):
    lang = _stt_lang(language, mixed)
    # CONFIRMED in live testing (2026-06-10): nova-3 + language=vi returns NO
    # transcripts on Deepgram's streaming API (English worked end-to-end in the
    # same build) — the exact failure this comment predicted. Non-English
    # languages therefore route to nova-2, which supports them in streaming;
    # nova-3 stays for en/multi where it has the lower WER.
    model = "nova-3" if lang in ("en", "multi") else "nova-2"
    provider = settings.stt_provider
    if provider == "deepgram" and settings.deepgram_api_key:
        return _deepgram_stt(lang, model, api_key=settings.deepgram_api_key)
    if provider == "soniox" and settings.soniox_api_key:
        from livekit.plugins import soniox

        return soniox.STT(api_key=settings.soniox_api_key)
    log.warning("build_stt: no configured STT provider/key; using Deepgram default")
    return _deepgram_stt(lang, model)


def _require_live_providers(settings) -> None:
    """Fail fast when a selected real live provider is missing its credential.

    The live loop cannot recover from a missing/typo'd key mid-call — the
    candidate joins, then the first turn errors (or the whole session runs on a
    keyless default). Catch it before the session starts. Mock/unset providers
    are left alone (the offline path); only *selected real* providers are
    checked, so this raises solely on genuine misconfiguration.
    """
    missing: list[str] = []
    llm = (settings.llm_provider or "").lower()
    if llm == "gemini" and not settings.gemini_api_key:
        missing.append("GEMINI_API_KEY (LLM_PROVIDER=gemini)")
    elif llm == "openai" and not settings.openai_api_key:
        missing.append("OPENAI_API_KEY (LLM_PROVIDER=openai)")
    stt = (settings.stt_provider or "").lower()
    if stt == "deepgram" and not settings.deepgram_api_key:
        missing.append("DEEPGRAM_API_KEY (STT_PROVIDER=deepgram)")
    elif stt == "soniox" and not settings.soniox_api_key:
        missing.append("SONIOX_API_KEY (STT_PROVIDER=soniox)")
    tts = (settings.tts_provider or "").lower()
    if tts == "cartesia" and not settings.cartesia_api_key:
        missing.append("CARTESIA_API_KEY (TTS_PROVIDER=cartesia)")
    elif tts == "elevenlabs" and not settings.elevenlabs_api_key:
        missing.append("ELEVENLABS_API_KEY (TTS_PROVIDER=elevenlabs)")
    elif tts == "openai" and not settings.openai_api_key:
        missing.append("OPENAI_API_KEY (TTS_PROVIDER=openai)")
    elif tts == "deepgram" and not settings.deepgram_api_key:
        missing.append("DEEPGRAM_API_KEY (TTS_PROVIDER=deepgram)")
    if missing:
        raise RuntimeError(
            "Live interview cannot start — missing provider credentials: "
            + "; ".join(missing)
        )


def build_llm(settings):
    provider = settings.llm_provider
    if provider == "openai" and settings.openai_api_key:
        from livekit.plugins import openai

        return openai.LLM(model=settings.openai_model, api_key=settings.openai_api_key)
    if provider == "gemini" and settings.gemini_api_key:
        from livekit.plugins import google

        # Live tier: lowest-latency flash on the real-time turn path.
        return google.LLM(model=settings.gemini_model_live, api_key=settings.gemini_api_key)
    log.warning("build_llm: no configured LLM provider/key; using OpenAI default")
    from livekit.plugins import openai

    return openai.LLM()


# Languages Cartesia sonic speaks. Notably EXCLUDES Vietnamese — anything not in
# this set is routed to ElevenLabs Flash v2.5 (low-latency, speaks vi) when an
# ElevenLabs key is set, else to Gemini native TTS as a slower last resort.
_CARTESIA_LANGS = {"en", "es", "fr", "de", "ja", "zh", "pt", "hi", "it", "ko", "nl", "pl", "ru", "sv", "tr"}


def build_tts(settings, language="en"):
    lang = _TTS_LANG.get(language, "en")
    provider = settings.tts_provider
    needs_non_cartesia = language not in _CARTESIA_LANGS

    # OpenAI and Deepgram Aura are here because a self-hoster who already holds
    # one of those keys should not need a THIRD vendor just to be heard. Checked
    # before the others so an explicit choice always wins — including over the
    # ElevenLabs branch below, whose free tier is 10k characters TOTAL and, when
    # it runs out, fails mid-sentence and then silently synthesises nothing.
    if provider == "openai" and settings.openai_api_key:
        from livekit.plugins import openai as openai_plugin

        return openai_plugin.TTS(
            api_key=settings.openai_api_key,
            model=settings.openai_tts_model,
            voice=settings.openai_tts_voice,
        )

    if provider == "deepgram" and settings.deepgram_api_key:
        from livekit.plugins import deepgram

        # Aura speaks English only; anything else must not silently become
        # English, so fall through to a multilingual provider instead.
        if lang == "en":
            return deepgram.TTS(
                api_key=settings.deepgram_api_key,
                model=settings.deepgram_tts_model,
            )
        log.warning(
            "build_tts: deepgram TTS is English-only; %r falls through", language
        )

    # ElevenLabs Flash v2.5 (~75ms, 32 languages incl. vi) is the low-latency
    # multilingual voice: it wins when explicitly selected, and it's the preferred
    # voice for any language Cartesia can't speak (e.g. Vietnamese) — replacing the
    # much slower Gemini native TTS, which now only serves as the vi fallback when
    # no ElevenLabs key is configured.
    if (provider == "elevenlabs" or needs_non_cartesia) and settings.elevenlabs_api_key:
        from livekit.plugins import elevenlabs

        # "Sarah" is a free-tier-allowed default voice; the shared voice library
        # 402s on free plans. Flash v2.5 supports per-request language enforcement
        # — pass the ISO code so Vietnamese is pronounced as vi, not guessed.
        return elevenlabs.TTS(
            api_key=settings.elevenlabs_api_key,
            model=settings.elevenlabs_model,
            voice_id="EXAVITQu4vr4xnSDxMaL",
            language=lang,
        )

    # No ElevenLabs key but the language is outside Cartesia's set (e.g. vi): fall
    # back to Gemini native TTS so it is spoken correctly, just slower.
    if needs_non_cartesia and provider != "elevenlabs" and settings.gemini_api_key:
        from livekit.plugins.google.beta import GeminiTTS

        log.info("build_tts: %r unsupported by Cartesia; using Gemini TTS fallback", language)
        return GeminiTTS(model=settings.gemini_tts_model, api_key=settings.gemini_api_key)

    if provider == "cartesia" and settings.cartesia_api_key:
        from livekit.plugins import cartesia

        return cartesia.TTS(api_key=settings.cartesia_api_key, language=lang)
    log.warning("build_tts: no configured TTS provider/key; using Cartesia default")
    from livekit.plugins import cartesia

    return cartesia.TTS(language=lang)


# Languages the LiveKit multilingual end-of-turn model can judge semantically.
# Vietnamese is NOT among them — for unsupported languages the session falls
# back to silence-based endpointing, where the default 0.5s cutoff chops
# natural mid-sentence pauses into separate turns (confirmed in vi testing:
# fragmented one-clause "answers" with the agent jumping in between).
_EOU_MODEL_LANGS = frozenset(
    {"en", "es", "fr", "de", "it", "pt", "nl", "zh", "ja", "ko", "id", "tr", "ru"}
)


def build_turn_handling(language: str = "en", pacing: str = "balanced") -> dict:
    """Turn-handling config shared by the interview and coach sessions.

    Defenses on top of the SDK defaults:

    * ``min_words: 3`` — an interruption only registers once the candidate has
      actually SAID a few transcribed words. The default (0) lets raw VAD
      energy interrupt, so a door slam or background chatter cuts the
      interviewer off mid-sentence.
    * Semantic end-of-turn (``MultilingualModel``) for languages it supports —
      "is the candidate done?" is judged from the transcript instead of
      waiting for clean silence.
    * For languages the model can't judge (e.g. Vietnamese): stretch the
      silence endpointing window instead (1.2s min / 4s max) so natural
      pauses don't end the candidate's turn mid-sentence.
    * ``pacing`` adds the candidate's chosen thinking grace on top of whichever
      path is in force — see ``live/pacing.py`` for why that is expressed as
      ``min_delay`` rather than a separate timer.

    ``pacing="snappy"`` is byte-identical to the behaviour before pacing
    existed: no endpointing key on the semantic path, and the original
    1.2s/4.0s window on the fallback path.
    """
    handling: dict = {"interruption": {"min_words": 3}}
    if language in _EOU_MODEL_LANGS:
        try:
            from livekit.plugins.turn_detector.multilingual import (
                MultilingualModel,
            )

            handling["turn_detection"] = MultilingualModel()
            endpointing = pacing_mod.endpointing_for(pacing, semantic=True)
            if endpointing is not None:
                handling["endpointing"] = endpointing
            return handling
        except Exception:  # noqa: BLE001 - optional model; fall through to endpointing
            log.warning("build_turn_handling: turn-detector unavailable; using endpointing")
    handling["endpointing"] = pacing_mod.endpointing_for(pacing, semantic=False)
    return handling


def build_room_options(settings, *, text_input_cb=None):
    """Room I/O options: BVC noise cancellation + the code-panel text hook.

    BVC strips background noise BEFORE VAD/STT see it, but its native filter
    failed to initialize in the slim arm64 container and the input audio
    stream it was attached to delivered NO frames — the agent heard nothing
    for the whole session. So it is off unless ENABLE_BVC=true AND the
    deployment is LiveKit Cloud (BVC is a Cloud feature). Noise robustness
    otherwise comes from the semantic turn detector + min_words gate.

    ``text_input_cb`` intercepts the ``lk.chat`` topic so ``[CODE ...]`` and
    ``[THINKING]`` messages get special handling; anything else falls through to
    the SDK default. Passing None (the study coach) keeps stock behaviour.

    Returns None (SDK defaults) only when neither feature is in play.
    """
    kwargs: dict = {}

    url = settings.livekit_url or ""
    if settings.enable_bvc and "livekit.cloud" in url:
        try:
            from livekit.agents.voice.room_io import AudioInputOptions
            from livekit.plugins import noise_cancellation

            kwargs["audio_input"] = AudioInputOptions(
                noise_cancellation=noise_cancellation.BVC()
            )
        except Exception:  # noqa: BLE001 - optional plugin; raw audio still works
            log.warning(
                "build_room_options: noise-cancellation unavailable; using raw mic audio"
            )

    if text_input_cb is not None:
        try:
            from livekit.agents.voice.room_io import TextInputOptions

            kwargs["text_input"] = TextInputOptions(text_input_cb=text_input_cb)
        except Exception:  # noqa: BLE001 - typed answers still work via the default
            log.warning("build_room_options: text-input hook unavailable; code panel disabled")

    if not kwargs:
        return None
    from livekit.agents.voice.room_io import RoomOptions

    return RoomOptions(**kwargs)


def build_vad(proc: JobProcess | None = None):
    """Return the Silero VAD, preferring the prewarmed per-process instance."""
    if proc is not None and "vad" in proc.userdata:
        return proc.userdata["vad"]
    from livekit.plugins import silero

    return silero.VAD.load()


def prewarm(proc: JobProcess) -> None:
    """Load the VAD model once per job process (LiveKit prewarm best practice).

    Loading Silero inside the entrypoint adds model-load latency to every job
    and blocks the event loop; ``prewarm_fnc`` runs before jobs are assigned.
    """
    from livekit.plugins import silero

    proc.userdata["vad"] = silero.VAD.load()


# --- session id --------------------------------------------------------------


def _api_base(settings) -> str:
    """Base URL for the prep/score API: AGENT_API_URL, else same-host default."""
    return (settings.agent_api_url or f"http://localhost:{settings.agent_api_port}").rstrip("/")


def _internal_headers(settings) -> dict[str, str]:
    """Auth header for the agent API's guarded write endpoints when configured."""
    secret = getattr(settings, "internal_api_secret", None)
    return {"X-Internal-Secret": secret} if secret else {}


def _session_id_from_room(ctx: JobContext) -> str:
    """Derive the session id from room metadata JSON, falling back to room name."""
    metadata = getattr(ctx.room, "metadata", None)
    if metadata:
        try:
            return RoomMetadata.model_validate_json(metadata).session_id
        except Exception as exc:  # noqa: BLE001 - tolerate malformed metadata
            log.warning("worker: bad room metadata, using room name (%s)", exc)
    return ctx.room.name


async def _load_context_via_api(session_id: str, settings) -> InterviewContext | None:
    """Fetch the prepped InterviewContext from the prep API over HTTP.

    The worker runs in a SEPARATE process from the API (``cli.run_app`` spawns its
    own job process), so the in-memory repo is not shared. Read the context from
    the API's ``GET /api/session/{id}`` SessionView instead. (With Supabase
    configured both processes share the store and either path works.)
    """
    import httpx

    url = f"{_api_base(settings)}/api/session/{session_id}"
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url)  # GET read path is unguarded
    except Exception:
        log.exception("worker: failed to reach %s", url)
        return None
    if resp.status_code != 200:
        log.error("worker: GET %s -> %s", url, resp.status_code)
        return None
    ctx_data = resp.json().get("context")
    if not ctx_data:
        log.error("worker: session %s has no ready context", session_id)
        return None
    return InterviewContext.model_validate(ctx_data)


# --- entrypoint --------------------------------------------------------------


async def entrypoint(ctx: JobContext) -> None:
    settings = get_settings()
    deps = build_deps(settings)

    # Fail fast on a misconfigured live provider before the candidate connects,
    # rather than mid-interview on the first turn.
    _require_live_providers(settings)

    await ctx.connect()
    session_id = _session_id_from_room(ctx)

    interview_ctx = await _load_context_via_api(session_id, settings)
    if interview_ctx is None:
        log.error("worker: no InterviewContext for session %s; aborting", session_id)
        return

    userdata = InterviewUserdata(ctx=interview_ctx, session_id=session_id)

    # Route STT/TTS by the interview's primary language so a non-English session
    # (e.g. Vietnamese) is both understood and spoken — not just prompted for.
    lang_mode = interview_ctx.plan.language_mode
    pacing_profile = interview_ctx.plan.pacing_profile
    # Whether the semantic end-of-turn model is in play decides which baseline
    # the thinking grace is added to (see live/pacing.py).
    semantic_eou = lang_mode.primary in _EOU_MODEL_LANGS
    session: AgentSession[InterviewUserdata] = AgentSession(
        userdata=userdata,
        stt=build_stt(settings, lang_mode.primary, lang_mode.mixed),
        llm=build_llm(settings),
        tts=build_tts(settings, lang_mode.primary),
        vad=build_vad(ctx.proc),
        # Lean live loop: preemptive generation is on by default in 1.5.x;
        # turn_handling adds the noisy-environment defenses (semantic
        # end-of-turn + word-gated interruptions — see build_turn_handling)
        # plus the candidate's chosen thinking grace.
        turn_handling=build_turn_handling(lang_mode.primary, pacing_profile),
    )

    pacing = pacing_mod.PacingController(
        session,
        profile=pacing_profile,
        semantic=semantic_eou,
        language=lang_mode.primary,
    )
    wire_pacing(session, pacing, userdata)
    log.info(
        "pacing: profile=%s grace=%.1fs semantic_eou=%s",
        pacing_profile,
        pacing_mod.pacing_grace_sec(pacing_profile),
        semantic_eou,
    )

    # Persisted transcript = real committed turns (STT + agent speech), not
    # whatever the LLM chose to pass to save_answer.
    wire_transcript_capture(session, userdata)
    wire_audio_path_logging(ctx, session)

    director = Director(
        userdata,
        enable_adaptive=settings.enable_adaptive_difficulty,
        # Off the turn path: the Director already ticks every 5s reading the
        # section, so it is the natural place to deepen pacing for the coding
        # round and to tell the browser the round started.
        on_section_change=_section_change_handler(ctx, pacing),
    )
    director.start()

    # Hard in-room cost/duration backstop (Golden Rule #5): ends the session if
    # it runs past the configured ceilings, independent of the web-layer cap on
    # interview creation. Started after the session is live (see below).
    guard = SessionGuard(
        session,
        userdata,
        max_duration_sec=settings.max_interview_duration_sec,
        max_turns=settings.max_interview_turns,
        wrap_up_line=guard_wrap_up_line(lang_mode.primary),
    )

    # Cost discipline (Golden Rule #5): collect per-session STT/LLM/TTS usage so
    # voice cost is observable, and log the summary at shutdown.
    usage_collector = metrics.UsageCollector()
    # Running TTS character tally. The shutdown summary is too late to be
    # useful: paid voice quota is consumed per synthesised character, and the
    # failure mode when it runs out is SILENT — the agent simply stops
    # producing audio mid-sentence. Logging as it accrues makes an overlong
    # persona visible while the session is still running, and survives a worker
    # that dies before shutdown.
    tts_chars = {"total": 0}

    @session.on("metrics_collected")
    def _on_metrics(ev) -> None:
        usage_collector.collect(ev.metrics)
        spoken = getattr(ev.metrics, "characters_count", None)
        if spoken:
            tts_chars["total"] += spoken
            log.info(
                "tts_usage: session=%s turn_chars=%d session_total=%d",
                session_id,
                spoken,
                tts_chars["total"],
            )

    api_base = _api_base(settings)

    async def _persist_via_api(has_answers: bool) -> bool:
        """Persist the live result through the API process.

        The worker runs in a SEPARATE process: with no Supabase configured the
        API's in-memory repo is the canonical store, so writing through our own
        ``deps.repo`` would land in a repo nobody reads (answers lost, never
        scored). POST the result to the API instead; direct repo writes below
        are the fallback for shared-store (Supabase) deployments.
        """
        import httpx

        payload = {
            "context": userdata.ctx.model_dump(),
            "transcript": userdata.transcript,
            "status": None if has_answers else "no_answers",
        }
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                resp = await client.post(
                    f"{api_base}/api/session/{session_id}/live-result",
                    json=payload,
                    headers=_internal_headers(settings),
                )
            return resp.status_code == 200
        except Exception:
            log.exception("worker: live-result POST failed for %s", session_id)
            return False

    async def _flush_checkpoint(context, transcript: list[dict]) -> None:
        """Off-path partial persist for the TranscriptFlusher (non-terminal).

        Best-effort: any failure is swallowed by the flusher. Never marks the
        session terminal — a checkpoint is a mid-interview snapshot, and the
        live-result endpoint refuses writes once a session is terminal anyway.
        """
        import httpx

        payload = {
            "context": context.model_dump(),
            "transcript": transcript,
            "status": None,
        }
        async with httpx.AsyncClient(timeout=10.0) as client:
            await client.post(
                f"{api_base}/api/session/{session_id}/live-result",
                json=payload,
                headers=_internal_headers(settings),
            )

    flusher = TranscriptFlusher(
        userdata,
        _flush_checkpoint,
        interval_sec=settings.transcript_flush_interval_sec,
    )

    async def _persist_via_repo(has_answers: bool) -> bool:
        """Direct-store fallback (correct when both processes share Supabase)."""
        try:
            await deps.repo.save_transcript(session_id, userdata.transcript)
        except Exception:
            log.exception("worker: save_transcript failed for %s", session_id)
        try:
            await deps.repo.save_context(session_id, userdata.ctx)
        except Exception:
            log.exception(
                "worker: save_context FAILED for %s — answers not persisted; "
                "skipping scoring to avoid a blank scorecard",
                session_id,
            )
            # Mark errored so the report shows an honest message, not zeros.
            try:
                await deps.repo.update_status(session_id, "error")
            except Exception:
                log.exception("worker: update_status(error) failed for %s", session_id)
            return False
        if not has_answers:
            try:
                await deps.repo.update_status(session_id, "no_answers")
            except Exception:
                log.exception("worker: update_status(no_answers) failed for %s", session_id)
        return True

    async def _on_shutdown() -> None:
        # Stop the checkpointer first so it can't race the final, authoritative
        # persist below.
        await flusher.aclose()
        await guard.aclose()
        await director.aclose()

        try:
            summary = usage_collector.get_summary()
            log.info("worker: session %s usage: %s", session_id, summary)
        except Exception:
            log.exception("worker: usage summary failed for %s", session_id)

        # Recover answers the save_answer tool never committed (model forgot to
        # call it, or the candidate hung up mid-question) from the verbatim
        # transcript — otherwise real answers are dropped and the session lands
        # on "no_answers" with no report.
        recovered = state.reconstruct_answers(userdata)
        if recovered:
            log.info(
                "worker: session %s recovered %d answer(s) from transcript",
                session_id,
                recovered,
            )

        # An answer only counts if it has a non-empty transcript — a bare
        # save_answer("") must not flip the session into the scoring path.
        has_answers = any((a.transcript or "").strip() for a in userdata.ctx.answers)

        # Persist BEFORE scoring; if nothing persisted, do NOT score (run_score
        # would read the prep-time answer-less context -> blank card).
        persisted = await _persist_via_api(has_answers)
        if not persisted:
            persisted = await _persist_via_repo(has_answers)
        if not persisted or not has_answers:
            if not has_answers:
                log.info("worker: session %s has no answers; skipping scoring", session_id)
            return

        # Fire scoring (WP-7) best-effort; never block shutdown on it. The score
        # endpoint runs the full LLM pipeline inline, so allow it minutes (a 10s
        # ceiling would abandon nearly every real scoring run).
        try:
            import httpx

            req = ScoreRequest(session_id=session_id)
            score_timeout = httpx.Timeout(10.0, read=600.0)
            async with httpx.AsyncClient(timeout=score_timeout) as client:
                await client.post(
                    f"{api_base}/api/score",
                    json=req.model_dump(),
                    headers=_internal_headers(settings),
                )
        except Exception:
            log.exception("worker: scoring trigger failed for %s", session_id)

    ctx.add_shutdown_callback(_on_shutdown)

    room_options = build_room_options(
        settings, text_input_cb=build_code_text_input_cb(userdata)
    )
    start_kwargs = {"room_options": room_options} if room_options is not None else {}
    await session.start(
        agent=Interviewer(userdata),
        room=ctx.room,
        **start_kwargs,
    )

    # Start the guard only once the session is live (it calls session.say /
    # session.shutdown); it runs detached until a ceiling trips or shutdown.
    guard.start()
    # Checkpoint the transcript off the turn path so a hard crash (before the
    # shutdown callback) loses at most one interval, not the whole interview.
    flusher.start()


def main() -> None:
    # livekit-agents reads LIVEKIT_URL/API_KEY/API_SECRET from os.environ; we keep
    # them in Settings (.env), so pass them through explicitly to WorkerOptions.
    settings = get_settings()
    cli.run_app(
        WorkerOptions(
            entrypoint_fnc=entrypoint,
            prewarm_fnc=prewarm,
            ws_url=settings.livekit_url,
            api_key=settings.livekit_api_key,
            api_secret=settings.livekit_api_secret,
            # All persistence (transcript + context + scoring trigger) happens in
            # the shutdown callback; the SDK default 10s can kill the job process
            # mid-write (the live-result POST alone allows 20s). Give shutdown
            # real headroom so a graceful drain finishes persisting.
            shutdown_process_timeout=settings.shutdown_process_timeout_sec,
        )
    )


if __name__ == "__main__":
    main()
