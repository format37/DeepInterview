"use client";

/**
 * <CodePanel> — the live coding surface (WP-A1).
 *
 * A candidate practising for a real live-coding round could previously talk
 * about code but never write any, and the interviewer could not react to what
 * was on screen. This panel is that missing surface.
 *
 * Deliberately a plain monospace textarea: zero new dependencies, so it is
 * always available and adds nothing to the base bundle. (Syntax highlighting is
 * a documented follow-up; it needs a new runtime dep and none of WP-A's
 * acceptance criteria depend on it.)
 *
 * Pure presentational, in the same spirit as <TextFallback>: it owns only the
 * buffer and the language, and calls `onSnapshot`. The LIVE container publishes
 * to the room; PREVIEW passes `disabled` and the panel still types locally so
 * the zero-keys path works end to end.
 *
 * Snapshot policy (WP-A2) lives here because it is a UI concern:
 *  • debounced 2.5s after typing stops — NOT keystrokes
 *  • an explicit "Share code" button that asks the interviewer to respond now
 *  • byte-identical buffers are skipped
 *  • 8KB cap, truncated from the top, so a paste bomb cannot blow the context
 *
 * Interviewer notes are APPENDED to the buffer as language-commented blocks —
 * never inserted at the caret, never replacing a selection — so no existing
 * character index can be invalidated while the candidate is typing. They carry
 * the comment prefix of the language selected AT INSERT TIME; a later language
 * switch leaves an old note's prefix alone, which is cosmetic only. The
 * insertion primes `lastSentRef` so the agent never reads its own note back as
 * candidate progress.
 */

import * as React from "react";
import { Play, Send, Loader2 } from "lucide-react";
import { cn } from "@/lib/cn";
import {
  CODE_LANGUAGES,
  DEFAULT_CODE_LANGUAGE,
  type CodeLanguage,
} from "@/lib/code-language";

/** Idle time before an automatic snapshot is published. */
export const SNAPSHOT_DEBOUNCE_MS = 2500;

/** Must match MAX_SNAPSHOT_BYTES in the agent's live/codepanel.py. */
export const MAX_SNAPSHOT_BYTES = 8192;
const TRUNCATION_MARKER = "…truncated…";

const LANGUAGE_LABELS: Record<CodeLanguage, string> = {
  python: "Python",
  typescript: "TypeScript",
  sql: "SQL",
  plain: "Plain",
};

/** Two spaces: the repo's own .editorconfig indent for TS/JS and YAML. */
const INDENT = "  ";

/**
 * Line-comment prefix per language, so an interviewer note is INERT: the buffer
 * still runs, and Run never fails because of something the agent wrote.
 */
const COMMENT_PREFIX: Record<CodeLanguage, string> = {
  python: "#",
  typescript: "//",
  sql: "--",
  plain: "#",
};

/** ASCII band around a note — the only "highlighting" a plain textarea offers. */
const NOTE_RULE = "-".repeat(46);

/** Render agent text as a commented, labelled block. */
export function formatAgentNote(text: string, language: CodeLanguage): string {
  const c = COMMENT_PREFIX[language] ?? "#";
  const body = text
    .replace(/\r\n?/g, "\n")
    .replace(/\s+$/, "")
    .split("\n")
    .map((line) => (line.trim() ? `${c} ${line}` : c))
    .join("\n");
  return `${c} ${NOTE_RULE}\n${c} INTERVIEWER\n${body}\n${c} ${NOTE_RULE}\n`;
}

function storageKey(sessionId: string): string {
  return `di:code:${sessionId}`;
}

/**
 * Cap at `limit` BYTES, dropping from the top so the end of the buffer — where
 * the candidate is actually working — survives. Byte-based because the cap
 * protects a token budget, and a multi-byte paste would slip past a
 * character-length check. Mirrors truncate_snapshot() in live/codepanel.py.
 */
export function truncateSnapshot(
  code: string,
  limit = MAX_SNAPSHOT_BYTES,
): string {
  const encoder = new TextEncoder();
  const bytes = encoder.encode(code);
  if (bytes.length <= limit) return code;
  const marker = `${TRUNCATION_MARKER}\n`;
  const keep = Math.max(0, limit - encoder.encode(marker).length);
  const tail = keep
    ? new TextDecoder().decode(bytes.slice(bytes.length - keep))
    : "";
  return marker + tail;
}

export interface CodePanelProps {
  sessionId: string;
  /** Publish a snapshot. `shared` marks the explicit "Share code" press. */
  onSnapshot: (code: string, language: CodeLanguage, shared: boolean) => void;
  /** Run the buffer in the sandbox. Absent when RUN_CODE_PROVIDER=none. */
  onRun?: (code: string, language: CodeLanguage) => Promise<void> | void;
  /** Guessed from the JD; falls back to python. */
  defaultLanguage?: CodeLanguage;
  /**
   * A note the interviewer pushed into the editor. A NEW `id` is applied
   * exactly once, so the parent can hold this in ordinary state and React
   * StrictMode's double-invoked effects cannot double-insert.
   */
  agentNote?: { id: string; text: string } | null;
  /** Not connected (preview) — typing still works, publishing does not. */
  disabled?: boolean;
  className?: string;
}

export function CodePanel({
  sessionId,
  onSnapshot,
  onRun,
  defaultLanguage = DEFAULT_CODE_LANGUAGE,
  agentNote = null,
  disabled = false,
  className,
}: CodePanelProps) {
  const [code, setCode] = React.useState("");
  const [language, setLanguage] = React.useState<CodeLanguage>(defaultLanguage);
  const [running, setRunning] = React.useState(false);
  const [restored, setRestored] = React.useState(false);
  // Esc arms "the next Tab leaves the editor", so Tab can insert indentation
  // without trapping keyboard users. Reset on any other key.
  const [tabEscapes, setTabEscapes] = React.useState(false);

  const lastSentRef = React.useRef<string | null>(null);
  const textareaRef = React.useRef<HTMLTextAreaElement | null>(null);
  // Mirror of the buffer, so callbacks that must not re-subscribe on every
  // keystroke can still read the current text.
  const codeRef = React.useRef("");
  React.useEffect(() => {
    codeRef.current = code;
  }, [code]);
  /** Note ids already applied — guards StrictMode and plain re-renders. */
  const appliedNoteRef = React.useRef<string | null>(null);
  // The exact appended suffix, for the attribution banner and for undo.
  const [note, setNote] = React.useState<{
    suffix: string;
    label: string;
  } | null>(null);
  const [flash, setFlash] = React.useState(false);

  // Restore per-session work so a refresh mid-problem does not lose it.
  // localStorage is read in an effect (never during render) so SSR and the
  // first client render agree.
  React.useEffect(() => {
    try {
      const saved = window.localStorage.getItem(storageKey(sessionId));
      if (saved) {
        const parsed = JSON.parse(saved) as {
          code?: string;
          language?: CodeLanguage;
        };
        if (typeof parsed.code === "string") setCode(parsed.code);
        if (parsed.language && CODE_LANGUAGES.includes(parsed.language)) {
          setLanguage(parsed.language);
        }
      }
    } catch {
      // A corrupt or blocked store must never break the interview.
    }
    setRestored(true);
  }, [sessionId]);

  React.useEffect(() => {
    if (!restored) return;
    try {
      window.localStorage.setItem(
        storageKey(sessionId),
        JSON.stringify({ code, language }),
      );
    } catch {
      // Private mode / quota exceeded — persistence is a nicety, not a feature.
    }
  }, [code, language, sessionId, restored]);

  const publish = React.useCallback(
    (shared: boolean, source?: string) => {
      if (disabled) return;
      // `source` lets the note path flush a candidate edit still sitting in the
      // debounce window BEFORE the note appends to it.
      const payload = truncateSnapshot(source ?? code);
      if (!payload.trim()) return;
      // An unchanged buffer tells the interviewer nothing. The agent dedupes
      // too, because the client is not trusted.
      if (!shared && payload === lastSentRef.current) return;
      lastSentRef.current = payload;
      onSnapshot(payload, language, shared);
    },
    [code, language, disabled, onSnapshot],
  );

  // Debounced auto-snapshot: the interviewer's picture of the editor stays
  // current without the agent talking over every keystroke.
  React.useEffect(() => {
    if (disabled || !restored || !code.trim()) return;
    const timer = window.setTimeout(() => publish(false), SNAPSHOT_DEBOUNCE_MS);
    return () => window.clearTimeout(timer);
  }, [code, language, disabled, restored, publish]);

  /**
   * Apply an interviewer note. Three invariants, in priority order:
   *
   *  1. APPEND ONLY — concatenated at the end, so every existing character
   *     index (and therefore the candidate's caret and selection) stays valid.
   *     Nothing they typed is ever touched.
   *  2. NO ECHO — the state change would schedule a debounced snapshot, so we
   *     prime `lastSentRef` with the post-insert buffer and that snapshot is
   *     deduped away. The agent must never read its own note back as candidate
   *     progress. The next thing the candidate types publishes normally, with
   *     the note as context — which is exactly what the interviewer wants.
   *  3. NO STOLEN FOCUS — the textarea is never focused or scrolled by this.
   */
  React.useEffect(() => {
    // `restored` gates it: applying before the localStorage restore lands would
    // let the restore clobber the note.
    if (!agentNote || !restored) return;
    if (appliedNoteRef.current === agentNote.id) return;
    appliedNoteRef.current = agentNote.id;

    const current = textareaRef.current?.value ?? codeRef.current;
    // Flush whatever the candidate has typed but not yet published, so their
    // work reaches the interviewer un-mixed with the note.
    if (current.trim() && current !== lastSentRef.current) {
      publish(false, current);
    }

    const suffix =
      (current && !current.endsWith("\n") ? "\n" : "") +
      formatAgentNote(agentNote.text, language);
    const next = current + suffix;

    codeRef.current = next;
    lastSentRef.current = truncateSnapshot(next);
    setCode(next);
    setNote({ suffix, label: agentNote.text.split("\n")[0]?.trim() ?? "" });
    setFlash(true);
    const timer = window.setTimeout(() => setFlash(false), 1200);
    return () => window.clearTimeout(timer);
  }, [agentNote, restored, language, publish]);

  /**
   * Remove the last interviewer note — but only while it is still the exact
   * tail of the buffer. If the candidate has typed after it the suffix no
   * longer matches and we refuse rather than guess at boundaries. That guard is
   * why one level of undo is enough: an append can never destroy anything, so
   * the only failure mode is clutter, and clutter is a slice() away.
   */
  function undoNote() {
    if (!note) return;
    const current = textareaRef.current?.value ?? codeRef.current;
    if (!current.endsWith(note.suffix)) {
      setNote(null);
      return;
    }
    const next = current.slice(0, current.length - note.suffix.length);
    codeRef.current = next;
    // The agent never saw the note as a snapshot and already has this exact
    // buffer from the pre-insert flush — so don't report the removal either.
    lastSentRef.current = truncateSnapshot(next);
    setCode(next);
    setNote(null);
  }

  function onKeyDown(e: React.KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key === "Escape") {
      setTabEscapes(true);
      return;
    }
    if (e.key !== "Tab") {
      if (tabEscapes) setTabEscapes(false);
      return;
    }
    // Armed by Esc: let the browser move focus normally (a11y escape hatch).
    if (tabEscapes) {
      setTabEscapes(false);
      return;
    }
    e.preventDefault();
    const el = e.currentTarget;
    const { selectionStart, selectionEnd, value } = el;
    const next =
      value.slice(0, selectionStart) + INDENT + value.slice(selectionEnd);
    setCode(next);
    // Restore the caret after React re-renders with the new value.
    window.requestAnimationFrame(() => {
      el.selectionStart = el.selectionEnd = selectionStart + INDENT.length;
    });
  }

  async function handleRun() {
    if (!onRun || disabled || running || !code.trim()) return;
    setRunning(true);
    try {
      await onRun(truncateSnapshot(code), language);
    } finally {
      setRunning(false);
    }
  }

  const empty = code.trim().length === 0;

  return (
    <section
      className={cn(
        "flex h-full min-h-0 flex-col rounded-[14px] border border-line",
        "bg-paper/80 backdrop-blur-md",
        "transition-shadow duration-300",
        // The one moment the panel raises its voice: something appeared in the
        // buffer that the candidate did not type.
        flash && "ring-2 ring-accent/60",
        className,
      )}
      aria-label="Code editor"
    >
      <header className="flex items-center justify-between gap-2 border-b border-line px-3 py-2">
        <div className="flex items-center gap-2">
          <span className="font-mono text-[10px] tracking-[0.16em] text-faint">
            CODE
          </span>
          <label htmlFor="di-code-language" className="sr-only">
            Editor language
          </label>
          <select
            id="di-code-language"
            value={language}
            onChange={(e) => setLanguage(e.target.value as CodeLanguage)}
            className={cn(
              "rounded-[8px] border border-line bg-paper px-2 py-1",
              "text-[12px] text-ink-soft",
              "focus-visible:outline-none focus-visible:border-ink",
            )}
          >
            {CODE_LANGUAGES.map((l) => (
              <option key={l} value={l}>
                {LANGUAGE_LABELS[l]}
              </option>
            ))}
          </select>
        </div>

        <div className="flex items-center gap-1.5">
          {onRun ? (
            <button
              type="button"
              onClick={handleRun}
              disabled={disabled || empty || running}
              aria-label="Run code"
              className={cn(
                "inline-flex h-8 items-center gap-1.5 rounded-full px-3",
                "border border-line text-[12px] text-ink-soft",
                "transition-colors duration-150 hover:border-ink hover:text-ink",
                "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent",
                "disabled:opacity-40 disabled:pointer-events-none",
              )}
            >
              {running ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden />
              ) : (
                <Play className="h-3.5 w-3.5" aria-hidden />
              )}
              {running ? "Running…" : "Run"}
            </button>
          ) : null}

          <button
            type="button"
            onClick={() => publish(true)}
            disabled={disabled || empty}
            aria-label="Share code with the interviewer"
            className={cn(
              "inline-flex h-8 items-center gap-1.5 rounded-full px-3",
              "bg-ink text-[12px] font-medium text-white",
              "transition-colors duration-150 hover:bg-ink-soft",
              "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent",
              "disabled:opacity-40 disabled:pointer-events-none",
            )}
          >
            <Send className="h-3.5 w-3.5" aria-hidden />
            Share code
          </button>
        </div>
      </header>

      {/* Attribution + undo. role="status" because a plain textarea announces
          nothing when its value changes underneath a screen-reader user. */}
      {note ? (
        <div
          role="status"
          aria-live="polite"
          className={cn(
            "flex items-center justify-between gap-2",
            "border-b border-accent/40 bg-accent-soft px-3 py-1.5",
            "text-[11px] text-accent",
          )}
        >
          <span className="truncate">
            Interviewer added a note{note.label ? `: ${note.label}` : ""}
          </span>
          <button
            type="button"
            onClick={undoNote}
            className="shrink-0 underline underline-offset-2 hover:no-underline"
          >
            Undo
          </button>
        </div>
      ) : null}

      <label htmlFor="di-code-editor" className="sr-only">
        Write your solution
      </label>
      <textarea
        id="di-code-editor"
        ref={textareaRef}
        value={code}
        onChange={(e) => setCode(e.target.value)}
        onKeyDown={onKeyDown}
        spellCheck={false}
        autoCapitalize="off"
        autoCorrect="off"
        autoComplete="off"
        placeholder={
          "# Write your solution here.\n# The interviewer sees it as you type."
        }
        aria-describedby="di-code-hint"
        className={cn(
          "min-h-0 flex-1 resize-none bg-transparent px-3 py-3",
          "font-mono text-[13px] leading-[1.55] text-ink placeholder:text-faint",
          "focus-visible:outline-none",
        )}
      />

      <p
        id="di-code-hint"
        className="border-t border-line px-3 py-1.5 text-[11px] text-faint"
      >
        {disabled
          ? "The interviewer sees your code once the interview is live."
          : "Shared automatically as you pause. Tab indents; press Esc then Tab to leave the editor."}
      </p>
    </section>
  );
}
