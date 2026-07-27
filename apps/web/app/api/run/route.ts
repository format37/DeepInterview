import { NextResponse } from "next/server";
import { isRunCodeEnabled, serverEnv } from "@/lib/env";

/**
 * Proxy for the agent's `POST /v1/run` (WP-A3, opt-in code execution).
 *
 * Exists so the browser never needs the internal API secret and never talks to
 * the agent directly. Fails CLOSED: when RUN_CODE_PROVIDER is unset (the
 * default) this returns 503 without contacting the agent at all, so there is no
 * reachable execution path even if someone hand-crafts the request.
 */
export const dynamic = "force-dynamic";

const MAX_CODE_CHARS = 8192;

export async function POST(request: Request) {
  if (!isRunCodeEnabled()) {
    return NextResponse.json(
      { error: "Code execution is disabled." },
      { status: 503 },
    );
  }

  let body: { session_id?: string; language?: string; code?: string };
  try {
    body = await request.json();
  } catch {
    return NextResponse.json({ error: "Invalid JSON body." }, { status: 400 });
  }

  const { session_id, language, code } = body;
  if (!session_id || !language || !code) {
    return NextResponse.json(
      { error: "session_id, language and code are required." },
      { status: 400 },
    );
  }
  if (code.length > MAX_CODE_CHARS) {
    return NextResponse.json({ error: "Snippet too large." }, { status: 413 });
  }

  const secret = serverEnv.internalApiSecret;
  try {
    const res = await fetch(`${serverEnv.agentApiUrl}/v1/run`, {
      method: "POST",
      headers: {
        "content-type": "application/json",
        ...(secret ? { "x-internal-secret": secret } : {}),
      },
      body: JSON.stringify({ session_id, language, code }),
      cache: "no-store",
      // Comfortably past the sandbox's own 5s wall clock.
      signal: AbortSignal.timeout(20_000),
    });
    const data = await res.json().catch(() => ({}));
    return NextResponse.json(data, { status: res.status });
  } catch {
    return NextResponse.json(
      { error: "Could not reach the execution sandbox." },
      { status: 502 },
    );
  }
}
