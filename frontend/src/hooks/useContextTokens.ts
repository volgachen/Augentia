import { useEffect, useState } from "react";
import { api } from "../api/client";
import type { SessionContextTokens } from "../api/types";

/**
 * Current context-token count for one session, for the console's Overview tab.
 *
 * Refetched when:
 *  - `sessionId` changes (entering / switching sessions);
 *  - `enabled` turns true (the user switched back to Overview, so a threshold
 *    changed in Config, a prompt changed in SystemPrompt or tools changed in
 *    Permissions show up immediately);
 *  - `refreshKey` changes (the transcript or run status moved: a new message,
 *    a turn starting or ending, a compression finishing).
 *
 * Only the latest request is honoured. A response is stored together with the
 * request key it answers, and a stored value is only reported while that key
 * is still current — so switching sessions or firing several refreshes in a
 * row never shows a stale count, without having to clear state in the effect.
 *
 * `null` means "no value to show": still loading, or the request failed
 * (including 409, a history that cannot be projected right now). A failure
 * records `null` for the key it answers, so a refetch that fails no longer
 * leaves an earlier value on screen. Callers render a placeholder; nothing is
 * surfaced as an error.
 */
export function useContextTokens(
  sessionId: string | undefined,
  enabled: boolean,
  refreshKey: string | number,
): SessionContextTokens | null {
  // The key a fetch is tied to; `null` when there is nothing to fetch.
  const requestKey = sessionId && enabled ? `${sessionId}\u0000${refreshKey}` : null;
  const [state, setState] = useState<{ key: string; value: SessionContextTokens | null } | null>(
    null,
  );

  useEffect(() => {
    if (!requestKey || !sessionId) return;
    let cancelled = false;
    api.sessions
      .contextTokens(sessionId)
      .then((result) => {
        if (!cancelled) setState({ key: requestKey, value: result });
      })
      .catch(() => {
        // Silent: 409 (history not projectable) and transport errors both
        // show the placeholder. Writing null for this key means a refetch
        // that fails hides the previous value instead of keeping it.
        if (!cancelled) setState({ key: requestKey, value: null });
      });
    return () => {
      cancelled = true;
    };
  }, [sessionId, requestKey]);

  return state && state.key === requestKey ? state.value : null;
}
