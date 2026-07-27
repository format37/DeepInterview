import { z } from "zod";

export const LANGUAGES = [
  "en",
  "vi",
  "es",
  "zh",
  "hi",
  "id",
  "pt",
  "fr",
  "de",
  "ja",
] as const;
export const LanguageSchema = z.enum(LANGUAGES);
export type Language = z.infer<typeof LanguageSchema>;

export const LocalizedTextSchema = z
  .record(z.string(), z.string())
  .refine((v) => typeof v.en === "string" && v.en.length > 0, {
    message: "LocalizedText must include a non-empty 'en' entry",
  })
  .refine(
    (v) =>
      Object.keys(v).every((k) => (LANGUAGES as readonly string[]).includes(k)),
    {
      message: "LocalizedText contains an unsupported language key",
    },
  );
export type LocalizedText = z.infer<typeof LocalizedTextSchema>;

export const SECTIONS = [
  "intro",
  "behavioral",
  "technical",
  "coding",
  "wrap",
] as const;
export const SectionSchema = z.enum(SECTIONS);
export type Section = z.infer<typeof SectionSchema>;

export const SenioritySchema = z.enum([
  "intern",
  "junior",
  "mid",
  "senior",
  "staff",
  "principal",
]);
export type Seniority = z.infer<typeof SenioritySchema>;

export const MasteryLevelSchema = z.enum([
  "weak",
  "developing",
  "solid",
  "strong",
]);
export type MasteryLevel = z.infer<typeof MasteryLevelSchema>;

export const LanguageModeSchema = z.object({
  primary: LanguageSchema,
  mixed: z.boolean(),
});
export type LanguageMode = z.infer<typeof LanguageModeSchema>;

// How long the interviewer waits after the candidate *sounds* finished before
// it starts talking. A technical answer has 3-5s thinking pauses that read as
// end-of-turn to the semantic model, so a single "grace" knob decides whether
// the agent fills them or lets the candidate think.
export const PACING_PROFILES = ["snappy", "balanced", "deep"] as const;
export const PacingProfileSchema = z.enum(PACING_PROFILES);
export type PacingProfile = z.infer<typeof PacingProfileSchema>;

// What a transcript turn actually carries. `speech` is a spoken (or typed)
// utterance; `code` is a snapshot of the candidate's editor, published as a
// whole buffer rather than keystrokes; `run_output` is stdout/stderr from an
// opt-in sandboxed execution. Kept as a flat tag rather than a discriminated
// union because the TS<->Pydantic parity check collapses multi-branch unions to
// an opaque "union" and would stop guarding the member set.
export const TURN_KINDS = ["speech", "code", "run_output"] as const;
export const TurnKindSchema = z.enum(TURN_KINDS);
export type TurnKind = z.infer<typeof TurnKindSchema>;
