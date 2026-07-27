/**
 * Avatar persona catalog.
 *
 * WP-1 created the stub (`id`/`name`/`style`/`poster_url`). WP-9 extends each
 * entry with the pre-rendered Veo 3.1 loop URLs (`idle_url` + `speaking_url`)
 * consumed by `<AvatarStage>`.
 *
 * Asset URLs are ABSENT until an avatar pack is accepted and installed
 * (`deepinterview avatars pull`, see docs/AVATARS.md). With them absent,
 * `<AvatarStage>` renders its gradient stage and issues ZERO network requests.
 *
 * They used to hold placeholder paths, which meant every mount fetched three
 * files that do not exist; Next serves 404s as no-store HTML, so the requests
 * repeated on every remount and flooded the console. "No URL" is the correct
 * signal for "no pack" — the same signal a real pack flips by filling these in.
 *
 * Pure data — no `server-only`, no env reads — safe to import from any server
 * or client component.
 */

/** Stable persona ids used across the pipeline and the Veo render scripts. */
export type PersonaId = "anime" | "superhero" | "recruiter" | "professor";

export interface Persona {
  /** Stable id sent through the interview pipeline. */
  id: PersonaId;
  /** Display name shown on the picker card. */
  name: string;
  /** One-line interviewer style/tone, surfaced under the name. */
  style: string;
  /** Poster image — first frame of the idle loop. Absent until a pack is
   * accepted and installed (see docs/AVATARS.md); the stage then renders its
   * gradient fallback and issues no requests. */
  poster_url?: string;
  /** Idle / listening / thinking loop (subtle breathing, blink). Absent until
   * a pack is installed. */
  idle_url?: string;
  /** Speaking loop (talking mouth, nods, gestures). Absent until a pack is
   * installed. */
  speaking_url?: string;
  /** Optional contribution credit, e.g. "rendered by @user with Sora 2".
   * Shown in the avatar gallery / release notes (see docs/AVATARS.md). */
  credit?: string;
}

export const PERSONAS: Persona[] = [
  {
    id: "anime",
    name: "Mika",
    style: "Bright, encouraging anime mentor who keeps the energy up.",
  },
  {
    id: "superhero",
    name: "Vanguard",
    style: "Bold superhero coach who pushes you to your best answer.",
  },
  {
    id: "recruiter",
    name: "Dana",
    style: "Calm, professional recruiter — true-to-life screening tone.",
  },
  {
    id: "professor",
    name: "Dr. Chen",
    style: "Calm, thoughtful academic who probes deeply and values precision.",
  },
];

/** Default persona when the user hasn't picked one yet. */
export const DEFAULT_PERSONA_ID = "recruiter";

/** Look up a persona by id, falling back to the default. */
export function getPersona(id: string | undefined): Persona {
  const fallback =
    PERSONAS.find((p) => p.id === DEFAULT_PERSONA_ID) ?? PERSONAS[0];
  // The catalog is always non-empty, so a fallback exists.
  return PERSONAS.find((p) => p.id === id) ?? (fallback as Persona);
}
