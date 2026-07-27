import { z } from "zod";
import { TurnKindSchema } from "./primitives";

// One utterance in the live session log, as the worker appends it. Named
// SessionTurn rather than TranscriptTurn because the report already has a
// component-local `TranscriptTurn` that is a per-QUESTION rollup
// (question + answer), not a per-utterance turn.
//
// `kind` and `language` are defaulted so every transcript persisted before
// live coding existed still validates.
export const SessionTurnSchema = z.object({
  role: z.string(),
  text: z.string(),
  question_id: z.string().default(""),
  kind: TurnKindSchema.default("speech"),
  // Editor language for `code` turns; null for speech.
  language: z.string().nullable().default(null),
});
export type SessionTurn = z.infer<typeof SessionTurnSchema>;

// A point-in-time capture of the candidate's editor during the coding round.
//
// These ride on InterviewContext rather than on the transcript because the
// scorer only ever loads the context — the transcript column is written but
// never read back — so anything the scorer must weigh has to live here.
export const CodeSnapshotSchema = z.object({
  language: z.string(),
  code: z.string(),
  // Seconds since the interview started, so the scorer can judge trajectory
  // (did they test it, did they fix the edge case after the hint) and not just
  // the final state.
  at_sec: z.number().default(0),
  question_id: z.string().default(""),
});
export type CodeSnapshot = z.infer<typeof CodeSnapshotSchema>;
