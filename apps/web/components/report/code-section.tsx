/**
 * <CodeSection> — the code the candidate wrote during the live coding round.
 *
 * Server-rendered and read-only. Shows the FINAL state prominently (that is
 * what was graded) with the earlier snapshots available underneath, so the
 * trajectory the scorer weighed is visible rather than asserted.
 *
 * Renders nothing at all when there was no coding round — a report for a
 * voice-only interview must look exactly as it did before this feature.
 */

import type { CodeSnapshot } from "@deepinterview/shared";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";

function clock(atSec: number): string {
  const total = Math.max(0, Math.floor(atSec));
  const mm = String(Math.floor(total / 60)).padStart(2, "0");
  const ss = String(total % 60).padStart(2, "0");
  return `${mm}:${ss}`;
}

function CodeBlock({ code }: { code: string }) {
  return (
    // Wide code scrolls inside its own container; the page never scrolls
    // horizontally.
    <pre className="overflow-x-auto rounded-[10px] border border-line bg-paper/60 p-3">
      <code className="font-mono text-[12.5px] leading-[1.55] text-ink">
        {code}
      </code>
    </pre>
  );
}

export function CodeSection({ snapshots }: { snapshots: CodeSnapshot[] }) {
  const final = snapshots.at(-1);
  if (!final) return null;
  const earlier = snapshots.slice(0, -1);

  return (
    <Card>
      <CardHeader>
        <CardTitle>Your code</CardTitle>
        <CardDescription>
          {earlier.length > 0
            ? `Final solution at ${clock(final.at_sec)}, with ${earlier.length} earlier ${
                earlier.length === 1 ? "snapshot" : "snapshots"
              } showing how you got there.`
            : `Final solution at ${clock(final.at_sec)}.`}
        </CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col gap-3 pb-6">
        <div className="flex items-center gap-2">
          <span className="font-mono text-[10px] tracking-[0.16em] text-faint">
            {final.language.toUpperCase()}
          </span>
        </div>
        <CodeBlock code={final.code} />

        {earlier.length > 0 ? (
          <details className="rounded-[10px] border border-line px-3 py-2">
            <summary className="cursor-pointer text-[13px] text-ink-soft">
              Earlier snapshots ({earlier.length})
            </summary>
            <div className="mt-3 flex flex-col gap-3">
              {earlier.map((snap, i) => (
                <div
                  key={`${snap.at_sec}-${i}`}
                  className="flex flex-col gap-1.5"
                >
                  <span className="font-mono text-[10px] tracking-[0.16em] text-faint">
                    {clock(snap.at_sec)} · {snap.language.toUpperCase()}
                  </span>
                  <CodeBlock code={snap.code} />
                </div>
              ))}
            </div>
          </details>
        ) : null}
      </CardContent>
    </Card>
  );
}
