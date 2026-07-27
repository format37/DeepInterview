"use client";

/**
 * Receives interviewer-authored notes pushed into the candidate's editor.
 *
 * The reverse of the `lk.chat` snapshot channel: the agent calls its
 * `write_in_editor` tool, which sends a text stream on `di.code`. A separate
 * topic is deliberate — `lk.chat` is the candidate → agent direction consumed
 * by the agent's RoomIO, and sharing it would feed the agent its own notes back
 * as candidate input.
 *
 * This hook lives in the LIVE session, not in <CodePanel>: the panel is only
 * mounted while the code toggle is open, so a note arriving with the panel
 * closed would otherwise be dropped on the floor.
 */

import * as React from "react";
import { useRoomContext } from "@livekit/components-react";

export const CODE_PUSH_TOPIC = "di.code";

export interface AgentNote {
  /** Applied exactly once; re-renders carrying the same id are ignored. */
  id: string;
  text: string;
}

export function useAgentCodePush(): {
  note: AgentNote | null;
  clear: () => void;
} {
  const room = useRoomContext();
  const [note, setNote] = React.useState<AgentNote | null>(null);

  React.useEffect(() => {
    if (!room) return;

    let cancelled = false;

    // livekit-client throws DataStreamError(HandlerAlreadyRegistered) if the
    // same topic is registered twice, which React StrictMode's double-invoked
    // effects would otherwise trigger. Unregistering first makes it idempotent.
    try {
      room.unregisterTextStreamHandler(CODE_PUSH_TOPIC);
    } catch {
      // Nothing was registered — the normal first-mount path.
    }

    try {
      room.registerTextStreamHandler(CODE_PUSH_TOPIC, (reader) => {
        void reader
          .readAll()
          .then((text) => {
            if (cancelled || !text.trim()) return;
            setNote({ id: reader.info.id, text });
          })
          .catch(() => {
            // A dropped note is a lost hint, not a broken interview.
          });
      });
    } catch {
      // Another handler owns the topic; the interview continues without pushes.
    }

    return () => {
      cancelled = true;
      try {
        room.unregisterTextStreamHandler(CODE_PUSH_TOPIC);
      } catch {
        // Already gone.
      }
    };
  }, [room]);

  const clear = React.useCallback(() => setNote(null), []);
  return { note, clear };
}
