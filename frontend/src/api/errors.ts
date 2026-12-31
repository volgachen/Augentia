// Turn an api/client request error ("<status> <body>") into a readable message.
// Bodies are FastAPI errors: {"detail": "..."} or {"detail": {"message", "errors": [...]}}.
// A broken file-backed agent template adds a third shape, {"detail": {"message",
// "agent_file", "error"}}: the message only says which template is invalid, so
// the reason has to be appended or the user never learns what is wrong in the file.
export function errorText(e: unknown): string {
  const message = e instanceof Error ? e.message : String(e);
  const body = message.replace(/^\d+\s/, "");
  try {
    const parsed = JSON.parse(body) as { detail?: unknown };
    if (typeof parsed.detail === "string") return parsed.detail;
    const detail = parsed.detail as
      | { errors?: string[]; message?: string; error?: string }
      | undefined;
    if (detail?.errors) return detail.errors.join("; ");
    if (detail?.message) {
      // "error" carries the reason (a YAML parse error, a missing prompt
      // file…); without it the message alone leaves the user no way to act.
      return detail.error ? `${detail.message}: ${detail.error}` : detail.message;
    }
    if (detail?.error) return detail.error;
  } catch {
    // not JSON
  }
  return message;
}
