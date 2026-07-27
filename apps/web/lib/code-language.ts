import type { JobSpec } from "@deepinterview/shared";

/**
 * Languages the code panel offers. Mirrors KNOWN_LANGUAGES in the agent's
 * live/codepanel.py — the agent normalises anything else to "plain", so the two
 * lists must agree or a selection silently loses its label.
 */
export const CODE_LANGUAGES = ["python", "typescript", "sql", "plain"] as const;
export type CodeLanguage = (typeof CODE_LANGUAGES)[number];

export const DEFAULT_CODE_LANGUAGE: CodeLanguage = "python";

// Ordered so the first match in the JD wins on a tie. Aliases matter: a JD
// almost never says "typescript" on its own — it says React, Node or JS.
const HINTS: ReadonlyArray<readonly [CodeLanguage, readonly string[]]> = [
  [
    "python",
    ["python", "django", "flask", "fastapi", "pytorch", "pandas", "numpy"],
  ],
  [
    "typescript",
    [
      "typescript",
      "javascript",
      "react",
      "node",
      "next.js",
      "nextjs",
      "vue",
      "angular",
    ],
  ],
  [
    "sql",
    ["sql", "postgres", "postgresql", "mysql", "snowflake", "bigquery", "dbt"],
  ],
];

function matches(haystack: string, needle: string): boolean {
  // Word-ish boundary so "node" doesn't match "nodemon" and, more importantly,
  // "go" (were it ever added) wouldn't match "google".
  return new RegExp(
    `(^|[^a-z0-9+#.])${escapeRegExp(needle)}([^a-z0-9+#]|$)`,
    "i",
  ).test(haystack);
}

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/**
 * Best guess at the language this interview will be coded in, from the JD.
 *
 * `tech_stack` and `must_have` are the parsed, high-signal fields; `raw_text` is
 * the fallback for a JD the extractor summarised thinly. Defaults to python,
 * which the doc specifies.
 */
export function codeLanguageFromJob(
  job: JobSpec | null | undefined,
): CodeLanguage {
  if (!job) return DEFAULT_CODE_LANGUAGE;
  const structured = [...job.tech_stack, ...job.must_have, job.title]
    .join(" ")
    .toLowerCase();
  for (const [language, hints] of HINTS) {
    if (hints.some((h) => matches(structured, h))) return language;
  }
  const raw = (job.raw_text ?? "").toLowerCase();
  for (const [language, hints] of HINTS) {
    if (hints.some((h) => matches(raw, h))) return language;
  }
  return DEFAULT_CODE_LANGUAGE;
}
