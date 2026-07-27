"use client";

/**
 * <LiveRoom> — the WP-2 live interview screen orchestrator.
 *
 * Two strictly-separated paths share the SAME calm, centered layout:
 *
 *  • LIVE  (token && url): renders `<LiveKitRoom connect audio video={false}>`
 *    with `<RoomAudioRenderer/>` + `<StartAudio/>` and the hook-driven
 *    `<LiveSession/>`. Every LiveKit hook (useVoiceAssistant, useTranscriptions,
 *    useLocalParticipant, useConnectionState) lives ONLY inside
 *    that provider — `<LiveSession/>` is never rendered outside it.
 *
 *  • PREVIEW (no token): renders the identical layout from static sample data
 *    via `<PreviewSession/>`, which calls ZERO LiveKit hooks. This is the
 *    offline path the build runs with no env keys — the page renders fully.
 *
 * The room subtree is additionally gated behind a mounted flag so the
 * browser-only LiveKit client never runs during SSR/hydration.
 *
 * Failure UX (nothing fails silently):
 *  • Mic failure (permission denied / no device / device busy) → an assertive
 *    banner explains how to fix it; the room stays connected so the candidate
 *    can still hear the interviewer and type answers via the text fallback.
 *  • Connection lost (room error, server-side disconnect) → an honest
 *    "Connection lost" state with a Rejoin button that remounts the room.
 *  • Reconnecting (transient network blips) → a polite live-region notice.
 *  • A server-closed room (interview ended) routes to the report instead.
 */

import * as React from "react";
import { useRouter } from "next/navigation";
import {
  LiveKitRoom,
  RoomAudioRenderer,
  StartAudio,
  useConnectionState,
  useLocalParticipant,
  useRoomContext,
  useTranscriptions,
} from "@livekit/components-react";
import {
  ConnectionState,
  DisconnectReason,
  MediaDeviceFailure,
  RoomEvent,
} from "livekit-client";
import "@livekit/components-styles";

import type { Persona } from "@/lib/personas";
import { cn } from "@/lib/cn";
import { VoiceStage, StagePreview } from "@/components/interview/voice-stage";
import {
  TranscriptPanel,
  type Turn,
} from "@/components/interview/transcript-panel";
import { ControlBar } from "@/components/interview/control-bar";
import { SessionTimer } from "@/components/interview/session-timer";
import { TextFallback } from "@/components/interview/text-fallback";
import { CodePanel } from "@/components/interview/code-panel";
import { useAgentCodePush } from "@/components/interview/use-agent-code-push";
import { DEFAULT_CODE_LANGUAGE, type CodeLanguage } from "@/lib/code-language";

// The text-stream topic livekit-agents' RoomIO registers its chat handler on
// (TOPIC_CHAT in the Python SDK). Typed answers MUST go here to reach the agent.
const AGENT_CHAT_TOPIC = "lk.chat";

// The worker publishes the current interview section as a participant attribute
// (see _section_change_handler in the agent's worker.py). It is the only signal
// the browser gets about the round; the manual toggle in <ControlBar> covers the
// case where the Director never hands off.
const SECTION_ATTRIBUTE = "di.section";

// Bare marker the agent's text-input hook recognises as "hold the floor".
const THINKING_SIGNAL = "[THINKING]";

// Matches THINKING_HOLD_SEC in the agent's live/pacing.py.
const THINKING_HOLD_MS = 20_000;

/** Wire form the agent parses in live/codepanel.py. */
function formatCodeMessage(
  code: string,
  language: CodeLanguage,
  elapsedSec: number,
  shared: boolean,
): string {
  const mm = String(Math.floor(elapsedSec / 60)).padStart(2, "0");
  const ss = String(Math.floor(elapsedSec % 60)).padStart(2, "0");
  return `[CODE ${language} @ ${mm}:${ss}${shared ? " shared" : ""}]\n${code}`;
}

const SAMPLE_TURNS: Turn[] = [
  {
    id: "s1",
    role: "interviewer",
    text: "Thanks for joining. To start, walk me through a project you're proud of and the part you personally owned.",
  },
  {
    id: "s2",
    role: "candidate",
    text: "Sure. I led the migration of our checkout service off a monolith — I owned the rollout plan and the fallback path.",
  },
  {
    id: "s3",
    role: "interviewer",
    text: "What was the riskiest part of that rollout, and how did you de-risk it?",
  },
];

export interface LiveRoomProps {
  sessionId: string;
  persona: Persona;
  /** Null when LiveKit is unconfigured → preview (not-connected) mode. */
  token: string | null;
  url: string | null;
  /** Editor language guessed from the JD; falls back to python. */
  codeLanguage?: CodeLanguage;
  /** True only when RUN_CODE_PROVIDER is set — otherwise no Run button exists. */
  runEnabled?: boolean;
}

/**
 * Human, fixable guidance for a microphone failure. Permission denial is the
 * common case — the browser blocked getUserMedia — so we say exactly where to
 * flip the switch instead of a generic "something went wrong".
 */
function describeMicFailure(failure?: MediaDeviceFailure): string {
  switch (failure) {
    case MediaDeviceFailure.PermissionDenied:
      return "Microphone access is blocked. Click the lock or mic icon in your browser's address bar, allow the microphone, then unmute.";
    case MediaDeviceFailure.NotFound:
      return "No microphone was found. Connect one (or pick a different input in your system settings), then unmute.";
    case MediaDeviceFailure.DeviceInUse:
      return "Your microphone is in use by another app. Close that app, then unmute.";
    default:
      return "We couldn't access your microphone. Check your browser's microphone permission, then unmute.";
  }
}

/**
 * Accessible failure banner for the scaffold's notice slot. `role="alert"` +
 * assertive aria-live so screen readers announce it the moment it appears.
 */
function ErrorNotice({
  title,
  message,
  action,
}: {
  title: string;
  message: string;
  action?: React.ReactNode;
}) {
  return (
    <div
      role="alert"
      aria-live="assertive"
      className={cn(
        "mx-auto mt-6 w-full max-w-xl rounded-card border border-accent/40",
        "bg-paper/80 px-4 py-3 text-center backdrop-blur-sm",
      )}
    >
      <p className="text-[13px] font-medium text-ink">{title}</p>
      <p className="mt-1 text-[13px] leading-relaxed text-ink-soft">
        {message}
      </p>
      {action ? <div className="mt-3 flex justify-center">{action}</div> : null}
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* Shared scaffold — both paths render this exact frame.               */
/* ------------------------------------------------------------------ */

function Scaffold({
  persona,
  stage,
  transcript,
  timer,
  controls,
  textFallback,
  notice,
  codePanel,
}: {
  persona: Persona;
  stage: React.ReactNode;
  transcript: React.ReactNode;
  timer: React.ReactNode;
  controls: React.ReactNode;
  textFallback: React.ReactNode;
  notice?: React.ReactNode;
  /** The live coding surface. Absent (or closed) keeps the original layout. */
  codePanel?: React.ReactNode;
}) {
  return (
    <main className="relative min-h-screen overflow-hidden bg-paper">
      {/* Calm backdrop wash behind the frosted panels. */}
      <div
        aria-hidden
        className="pointer-events-none absolute inset-0"
        style={{
          background:
            "radial-gradient(110% 80% at 50% -10%, rgba(67,56,202,0.06), transparent 60%)",
        }}
      />

      <div
        className={cn(
          "relative mx-auto flex min-h-screen w-full flex-col px-6 py-8",
          // The code panel needs a third column; widen only then so a
          // voice-only interview keeps its calm, centered proportions.
          codePanel ? "max-w-7xl" : "max-w-5xl",
        )}
      >
        {/* Top row: who + the clock. */}
        <div className="flex items-center justify-between">
          <div className="flex flex-col">
            <span className="font-mono text-[10px] tracking-[0.16em] text-faint">
              DEEPINTERVIEW · LIVE
            </span>
            <span className="font-serif text-[17px] text-ink">
              {persona.name}
            </span>
          </div>
          {timer}
        </div>

        {/* Centerpiece: avatar + transcript, plus the code panel when open. */}
        <div
          className={cn(
            "mt-6 grid flex-1 items-center gap-6",
            codePanel
              ? "lg:grid-cols-[minmax(0,0.8fr)_minmax(0,1.1fr)_minmax(0,360px)]"
              : "lg:grid-cols-[minmax(0,1fr)_minmax(0,420px)]",
          )}
        >
          <div className="mx-auto w-full max-w-sm lg:max-w-md">{stage}</div>
          {codePanel ? (
            <div className="flex h-full max-h-[60vh] min-h-[280px] flex-col lg:max-h-[68vh]">
              {codePanel}
            </div>
          ) : null}
          <div className="flex h-full max-h-[60vh] min-h-[280px] flex-col lg:max-h-[68vh]">
            {transcript}
          </div>
        </div>

        {notice}

        {/* Controls + accessible text fallback. */}
        <div className="mt-6 flex flex-col items-center gap-4">
          {controls}
          <div className="w-full max-w-xl">{textFallback}</div>
        </div>
      </div>
    </main>
  );
}

/* ------------------------------------------------------------------ */
/* LIVE session — descendant of <LiveKitRoom>; owns all LiveKit hooks. */
/* ------------------------------------------------------------------ */

function LiveSession({
  persona,
  sessionId,
  micError,
  onMicError,
  codeLanguage,
  runEnabled,
}: {
  persona: Persona;
  sessionId: string;
  /** Mic-failure banner text — owned by <LiveRoom>, which also catches room-level capture failures. */
  micError: string | null;
  onMicError: (message: string | null) => void;
  codeLanguage: CodeLanguage;
  runEnabled: boolean;
}) {
  const router = useRouter();
  const room = useRoomContext();
  const connectionState = useConnectionState();
  const connected = connectionState === ConnectionState.Connected;
  const reconnecting =
    connectionState === ConnectionState.Reconnecting ||
    connectionState === ConnectionState.SignalReconnecting;

  const { localParticipant, isMicrophoneEnabled } = useLocalParticipant();
  const transcriptions = useTranscriptions();

  const [ending, setEnding] = React.useState(false);
  const [codeOpen, setCodeOpen] = React.useState(false);
  // Lives HERE, not in <CodePanel>: the panel is only mounted while the toggle
  // is open, so a note pushed with the panel closed would otherwise be lost.
  const { note: agentNote } = useAgentCodePush();
  const [thinking, setThinking] = React.useState(false);
  // Set once the candidate toggles the panel by hand, so an automatic open on
  // the coding round never fights a deliberate close.
  const codeTouchedRef = React.useRef(false);
  const startedAtRef = React.useRef<number>(Date.now());

  // The worker publishes `di.section` as a participant attribute when the plan
  // moves into a new round. Auto-open the editor for the coding round so the
  // candidate does not have to discover the toggle mid-problem.
  // A note is useless if the candidate cannot see it — open the panel for it.
  React.useEffect(() => {
    if (agentNote) setCodeOpen(true);
  }, [agentNote]);

  React.useEffect(() => {
    if (!room) return;
    function onAttributes(changed: Record<string, string>) {
      if (changed[SECTION_ATTRIBUTE] === "coding" && !codeTouchedRef.current) {
        setCodeOpen(true);
      }
    }
    room.on(RoomEvent.ParticipantAttributesChanged, onAttributes);
    return () => {
      room.off(RoomEvent.ParticipantAttributesChanged, onAttributes);
    };
  }, [room]);

  // A publishing mic proves capture works again — clear any stale failure banner.
  React.useEffect(() => {
    if (isMicrophoneEnabled) onMicError(null);
  }, [isMicrophoneEnabled, onMicError]);

  // Typed answers bypass STT, so nothing in `transcriptions` ever carries
  // them — without a local echo the typed answer is invisible and the
  // interviewer appears to reply to nothing.
  const [typedTurns, setTypedTurns] = React.useState<
    { id: string; text: string; at: number }[]
  >([]);

  // Map streaming transcriptions + typed answers → turns, in send/receive
  // order. "You" when the segment belongs to the local participant, otherwise
  // the interviewer (agent / avatar worker). STT finalizes speech in short
  // segments, so consecutive segments from the same speaker are merged into
  // one turn — one paragraph per speaking turn, not a new "You" label per
  // sentence fragment.
  const turns: Turn[] = React.useMemo(() => {
    const localIdentity = localParticipant.identity;
    const entries: (Turn & { at: number })[] = [];
    for (const t of transcriptions) {
      const text = t.text.trim();
      if (!text) continue;
      entries.push({
        at: t.streamInfo.timestamp ?? 0,
        id: t.streamInfo.id,
        role:
          t.participantInfo.identity === localIdentity
            ? ("candidate" as const)
            : ("interviewer" as const),
        text,
      });
    }
    for (const t of typedTurns) {
      entries.push({ at: t.at, id: t.id, role: "candidate", text: t.text });
    }
    entries.sort((a, b) => a.at - b.at);
    const merged: Turn[] = [];
    for (const entry of entries) {
      const last = merged[merged.length - 1];
      if (last?.role === entry.role) {
        last.text = `${last.text} ${entry.text}`;
      } else {
        merged.push({ id: entry.id, role: entry.role, text: entry.text });
      }
    }
    return merged;
  }, [transcriptions, typedTurns, localParticipant.identity]);

  async function toggleMute() {
    try {
      await localParticipant.setMicrophoneEnabled(!isMicrophoneEnabled);
      onMicError(null);
    } catch (error) {
      // getUserMedia rejection: permission denied / no device / device busy.
      onMicError(describeMicFailure(MediaDeviceFailure.getFailure(error)));
    }
  }

  async function endInterview() {
    setEnding(true);
    try {
      await localParticipant.setMicrophoneEnabled(false);
    } catch {
      // best-effort; proceed to leave regardless
    }
    // The room disconnect happens as <LiveKitRoom> unmounts on navigation.
    router.push(`/report/${encodeURIComponent(sessionId)}`);
  }

  function sendText(text: string) {
    // Optimistic local echo — the agent does not stream typed input back.
    setTypedTurns((prev) => [
      ...prev,
      { id: `typed-${Date.now()}-${prev.length}`, text, at: Date.now() },
    ]);
    // Text streams on "lk.chat" are what the LiveKit agent's RoomIO consumes
    // (register_text_stream_handler(TOPIC_CHAT)). A raw data-channel publish on
    // a custom topic is never delivered to the agent — the typed answer would
    // silently vanish.
    void localParticipant
      .sendText(text, { topic: AGENT_CHAT_TOPIC })
      .catch(() => {
        // no-op if the room isn't ready
      });
  }

  function sendCodeSnapshot(
    code: string,
    language: CodeLanguage,
    shared: boolean,
  ) {
    const elapsedSec = (Date.now() - startedAtRef.current) / 1000;
    const message = formatCodeMessage(code, language, elapsedSec, shared);
    if (shared) {
      // Only an explicit share belongs in the transcript as a candidate turn;
      // debounced auto-snapshots would flood it while the candidate types.
      setTypedTurns((prev) => [
        ...prev,
        {
          id: `code-${Date.now()}-${prev.length}`,
          text: `Shared code (${language})`,
          at: Date.now(),
        },
      ]);
    }
    void localParticipant
      .sendText(message, { topic: AGENT_CHAT_TOPIC })
      .catch(() => {
        // no-op if the room isn't ready
      });
  }

  /**
   * Run the buffer in the sandbox and publish the result so the interviewer
   * reacts to the SAME failure the candidate is looking at. Only reachable when
   * RUN_CODE_PROVIDER is enabled (otherwise no Run button is rendered).
   */
  async function runCode(code: string, language: CodeLanguage) {
    let output: string;
    try {
      const res = await fetch("/api/run", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ session_id: sessionId, language, code }),
      });
      const data = (await res.json().catch(() => ({}))) as {
        output?: string;
        error?: string;
      };
      output = res.ok
        ? (data.output ?? "(no output)")
        : (data.error ?? `Run failed (${res.status}).`);
    } catch {
      output = "Could not reach the execution sandbox.";
    }

    const message = `[RUN output]\n${output}`;
    setTypedTurns((prev) => [
      ...prev,
      { id: `run-${Date.now()}-${prev.length}`, text: message, at: Date.now() },
    ]);
    void localParticipant
      .sendText(message, { topic: AGENT_CHAT_TOPIC })
      .catch(() => {
        // no-op if the room isn't ready
      });
  }

  function holdTheFloor() {
    if (thinking) return;
    setThinking(true);
    window.setTimeout(() => setThinking(false), THINKING_HOLD_MS);
    void localParticipant
      .sendText(THINKING_SIGNAL, { topic: AGENT_CHAT_TOPIC })
      .catch(() => {
        // no-op if the room isn't ready
      });
  }

  return (
    <Scaffold
      persona={persona}
      stage={<VoiceStage persona={persona} />}
      transcript={<TranscriptPanel turns={turns} live className="h-full" />}
      timer={<SessionTimer running={connected} />}
      codePanel={
        codeOpen ? (
          <CodePanel
            sessionId={sessionId}
            defaultLanguage={codeLanguage}
            agentNote={agentNote}
            disabled={!connected}
            onSnapshot={sendCodeSnapshot}
            onRun={runEnabled ? runCode : undefined}
          />
        ) : undefined
      }
      controls={
        <div className="flex flex-col items-center gap-3">
          {/* Visible only when the browser blocks autoplay — StartAudio toggles
              its own `display`, so a sighted user can click to enable audio. */}
          <StartAudio
            label="Enable interview audio"
            className="rounded-full border border-accent bg-accent-soft px-4 py-2 text-[13px] font-medium text-accent transition-colors hover:bg-accent hover:text-white focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2 focus-visible:ring-offset-paper"
          />
          <ControlBar
            micEnabled={isMicrophoneEnabled}
            onToggleMute={() => void toggleMute()}
            onEnd={() => void endInterview()}
            ending={ending}
            codeOpen={codeOpen}
            onToggleCode={() => {
              codeTouchedRef.current = true;
              setCodeOpen((open) => !open);
            }}
            thinking={thinking}
            onThinking={holdTheFloor}
          />
        </div>
      }
      textFallback={<TextFallback onSend={sendText} />}
      notice={
        micError ? (
          <ErrorNotice
            title="Microphone unavailable"
            message={`${micError} Until then, you can type your answers below.`}
          />
        ) : reconnecting ? (
          <div
            role="status"
            aria-live="polite"
            className="mx-auto mt-6 max-w-xl rounded-card border border-line bg-paper/70 px-4 py-3 text-center text-[13px] text-muted backdrop-blur-sm"
          >
            Connection unstable — reconnecting…
          </div>
        ) : null
      }
    />
  );
}

/* ------------------------------------------------------------------ */
/* PREVIEW session — zero LiveKit hooks; static sample data offline.    */
/* ------------------------------------------------------------------ */

function PreviewSession({
  persona,
  sessionId,
  codeLanguage,
}: {
  persona: Persona;
  sessionId: string;
  codeLanguage: CodeLanguage;
}) {
  // The panel is fully usable offline — typing and the language selector work,
  // and snapshots are no-ops because `disabled` short-circuits publishing.
  // That is exactly WP-A acceptance #1 (zero keys, nothing crashes).
  const [codeOpen, setCodeOpen] = React.useState(false);

  return (
    <Scaffold
      persona={persona}
      stage={<StagePreview persona={persona} />}
      transcript={<TranscriptPanel turns={SAMPLE_TURNS} className="h-full" />}
      timer={<SessionTimer running={false} />}
      codePanel={
        codeOpen ? (
          <CodePanel
            sessionId={sessionId}
            defaultLanguage={codeLanguage}
            disabled
            onSnapshot={() => {}}
          />
        ) : undefined
      }
      controls={
        <ControlBar
          micEnabled
          onToggleMute={() => {}}
          onEnd={() => {}}
          disabled
          codeOpen={codeOpen}
          // Deliberately NOT disabled: the toggle is the one control that must
          // work without a connection, or the panel is unreachable offline.
          onToggleCode={() => setCodeOpen((open) => !open)}
        />
      }
      textFallback={<TextFallback onSend={() => {}} disabled />}
      notice={
        <div
          className={cn(
            "mx-auto mt-6 max-w-xl rounded-card border border-line",
            "bg-paper/70 px-4 py-3 text-center text-[13px] text-muted backdrop-blur-sm",
          )}
          role="status"
        >
          Preview mode — connect LiveKit (set{" "}
          <code className="font-mono text-[12px] text-ink-soft">LIVEKIT_*</code>{" "}
          in <code className="font-mono text-[12px] text-ink-soft">.env</code>)
          to go live.
        </div>
      }
    />
  );
}

/* ------------------------------------------------------------------ */
/* Connecting shell — pre-mount of the genuine live path (no env notice).*/
/* ------------------------------------------------------------------ */

function ConnectingShell({ persona }: { persona: Persona }) {
  return (
    <Scaffold
      persona={persona}
      stage={<StagePreview persona={persona} />}
      transcript={<TranscriptPanel turns={[]} className="h-full" />}
      timer={<SessionTimer running={false} />}
      controls={
        <ControlBar
          micEnabled
          onToggleMute={() => {}}
          onEnd={() => {}}
          disabled
        />
      }
      textFallback={<TextFallback onSend={() => {}} disabled />}
      notice={
        <div
          className="mx-auto mt-6 max-w-xl rounded-card border border-line bg-paper/70 px-4 py-3 text-center text-[13px] text-muted backdrop-blur-sm"
          role="status"
        >
          Connecting…
        </div>
      }
    />
  );
}

/* ------------------------------------------------------------------ */
/* Connection-lost shell — honest failure state with a rejoin action.   */
/* ------------------------------------------------------------------ */

function ConnectionLostShell({
  persona,
  message,
  onRejoin,
}: {
  persona: Persona;
  message: string;
  onRejoin: () => void;
}) {
  return (
    <Scaffold
      persona={persona}
      stage={<StagePreview persona={persona} />}
      transcript={<TranscriptPanel turns={[]} className="h-full" />}
      timer={<SessionTimer running={false} />}
      controls={
        <ControlBar
          micEnabled
          onToggleMute={() => {}}
          onEnd={() => {}}
          disabled
        />
      }
      textFallback={<TextFallback onSend={() => {}} disabled />}
      notice={
        <ErrorNotice
          title="Connection lost"
          message={message}
          action={
            <button
              type="button"
              onClick={onRejoin}
              className="rounded-full border border-accent bg-accent-soft px-4 py-2 text-[13px] font-medium text-accent transition-colors hover:bg-accent hover:text-white focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2 focus-visible:ring-offset-paper"
            >
              Rejoin interview
            </button>
          }
        />
      }
    />
  );
}

/* ------------------------------------------------------------------ */
/* Orchestrator.                                                        */
/* ------------------------------------------------------------------ */

export function LiveRoom({
  sessionId,
  persona,
  token,
  url,
  codeLanguage = DEFAULT_CODE_LANGUAGE,
  runEnabled = false,
}: LiveRoomProps) {
  const router = useRouter();

  // Guard the browser-only LiveKit client from SSR / first hydration.
  const [mounted, setMounted] = React.useState(false);
  React.useEffect(() => setMounted(true), []);

  // Failure UX state. `micError` keeps the room mounted (the candidate can
  // still hear the interviewer and type answers); `connectionLost` unmounts
  // the room and offers a rejoin. `joinAttempt` keys <LiveKitRoom> so each
  // rejoin is a clean reconnect.
  const [micError, setMicError] = React.useState<string | null>(null);
  const [connectionLost, setConnectionLost] = React.useState<string | null>(
    null,
  );
  const [joinAttempt, setJoinAttempt] = React.useState(0);

  const handleError = React.useCallback((error: Error) => {
    // Device-capture failures surface here too (the room enables the mic via
    // the `audio` prop); classify them as mic problems, not connection loss.
    const failure = MediaDeviceFailure.getFailure(error);
    if (failure) {
      setMicError(describeMicFailure(failure));
      return;
    }
    setConnectionLost(
      "We couldn't reach the interview room. Check your network, then rejoin.",
    );
  }, []);

  const handleMediaDeviceFailure = React.useCallback(
    (failure?: MediaDeviceFailure) => {
      setMicError(describeMicFailure(failure));
    },
    [],
  );

  const handleDisconnected = React.useCallback(
    (reason?: DisconnectReason) => {
      // Intentional leave (End interview → navigation): not an error.
      if (reason === DisconnectReason.CLIENT_INITIATED) return;
      // The server closed the room — the interview is over; show the report.
      if (reason === DisconnectReason.ROOM_DELETED) {
        router.push(`/report/${encodeURIComponent(sessionId)}`);
        return;
      }
      setConnectionLost(
        "The connection to the interview dropped. Rejoin to pick up where you left off.",
      );
    },
    [router, sessionId],
  );

  function rejoin() {
    setMicError(null);
    setConnectionLost(null);
    setJoinAttempt((n) => n + 1);
  }

  const canConnect = Boolean(token && url);

  // Offline / not-connected: the build + no-keys path. Renders fully.
  if (!canConnect) {
    return (
      <PreviewSession
        persona={persona}
        sessionId={sessionId}
        codeLanguage={codeLanguage}
      />
    );
  }

  // Before mount (genuine live path), show a neutral connecting shell so SSR
  // markup matches and the browser-only LiveKit client spins up client-side —
  // without flashing the offline "set LIVEKIT_*" notice.
  if (!mounted) {
    return <ConnectingShell persona={persona} />;
  }

  // Honest failure state: never leave the candidate staring at an idle avatar.
  if (connectionLost) {
    return (
      <ConnectionLostShell
        persona={persona}
        message={connectionLost}
        onRejoin={rejoin}
      />
    );
  }

  return (
    <LiveKitRoom
      key={joinAttempt}
      serverUrl={url ?? undefined}
      token={token ?? undefined}
      connect
      audio
      video={false}
      data-session={sessionId}
      onError={handleError}
      onMediaDeviceFailure={handleMediaDeviceFailure}
      onDisconnected={handleDisconnected}
    >
      <RoomAudioRenderer />
      <LiveSession
        persona={persona}
        sessionId={sessionId}
        micError={micError}
        onMicError={setMicError}
        codeLanguage={codeLanguage}
        runEnabled={runEnabled}
      />
    </LiveKitRoom>
  );
}
