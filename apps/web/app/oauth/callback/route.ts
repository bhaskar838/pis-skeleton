// Where an app's sign-in page sends the owner back (P4-T5b2, ADR-0122): `/oauth/callback?state=&code=` (or `error=`).
// The vendor's redirect is a cross-site navigation by nature; the state, signed by control-api and bound to this
// person, organisation, source and provider, is what makes it safe, so this route only passes the state, the code and
// OAuth's error to control-api with the session's own token and the selected organisation, then sends the browser to
// the source with fixed words saying what happened. The code is never logged, never put in another address, and the
// answer is never cached or sent on as a referrer.
import { problemSlug, type Source } from "@dcs/api-client";

import { call } from "@/lib/api";
import { callbackQuery, signinTarget } from "@/lib/connectors";

function go(location: string): Response {
  return new Response(null, {
    status: 303,
    headers: { location, "cache-control": "no-store", "referrer-policy": "no-referrer" },
  });
}

export async function GET(request: Request) {
  const query = callbackQuery(new URL(request.url).searchParams);
  if (!query) return go(signinTarget({ ok: false, slug: "oauth-state-invalid" }));
  const result = await call<Source>(`/v1/oauth/callback?${query}`);
  if (result.ok) return go(signinTarget({ ok: true, sourceId: result.data.id }));
  const problem = result.problem as { source_id?: unknown; reason?: unknown };
  return go(signinTarget({ ok: false, slug: problemSlug(result.problem), sourceId: problem.source_id, reason: problem.reason }));
}
