// Checks hydrateSessions against the real store module, with the API stubbed.
//
// The store is bundled by vite (scripts/check-hydrate.vite.config.mjs) with
// ../api/client swapped for an in-memory stub, then driven here in Node.
//
// Covers:
//   - an unchanged list keeps the whole state object (no re-render)
//   - one changed session: only its entry is new, the others keep identity
//   - a change in a computed field (pending_joins) without updated_at counts
//   - a nested change (model_params) counts
//   - a new session, and a removed one, produce a new map
//   - a background session turning WAITING_USER still raises its toast and
//     unread flag, as before; staying WAITING_USER does not raise it again
//   - live entries keep their events, tasks and socket
//
// Run from frontend/:  node scripts/check-hydrate.mjs
import { build } from "vite";
import { fileURLToPath, pathToFileURL } from "node:url";
import { dirname, join } from "node:path";
import { rmSync } from "node:fs";

const here = dirname(fileURLToPath(import.meta.url));
// Inside node_modules so the bundle's bare imports (zustand) resolve.
const out = join(here, "..", "node_modules", ".cache", "check-hydrate");

await build({
  configFile: join(here, "check-hydrate.vite.config.mjs"),
  logLevel: "error",
  build: { outDir: out },
});

globalThis.window = { location: { pathname: "/sessions" } };
const mod = await import(pathToFileURL(join(out, "store.mjs")).href);
const { useStore, useToastStore, stub } = mod;

let failures = 0;
function check(cond, label) {
  console.log(`${cond ? "[PASS]" : "[FAIL]"} ${label}`);
  if (!cond) failures += 1;
}

function session(id, extra = {}) {
  return {
    id, agent_id: "a", title: `t-${id}`, working_dir: null,
    parent_session_id: null, branched_from_session_id: null,
    branched_from_message_id: null, branched_cutoff_at: null,
    join_into_session_id: null, joined_message_id: null, join_outcome: null,
    dispatch_mode: false, pending_joins: 0, failed_joins: 0,
    additional_prompt: null, additional_prompt_path: null, system_prompt_id: "p1",
    model: null, model_params: { temperature: 0.2 }, api_format: null,
    status: "RUNNING", created_at: "2026-11-26T00:00:00Z",
    updated_at: "2026-11-26T00:00:00Z", last_message_at: null, deleted_at: null,
    ...extra,
  };
}

// Each poll returns freshly parsed objects, as fetch().json() does.
const fresh = (list) => JSON.parse(JSON.stringify(list));
const toasts = () => useToastStore.getState().toasts.length;

const base = [session("s1"), session("s2"), session("s3")];
stub.list = fresh(base);
await useStore.getState().hydrateSessions();

// Give s1 a live-looking entry, so we can check it survives a merge untouched.
useStore.setState((s) => ({
  sessions: {
    ...s.sessions,
    s1: { ...s.sessions.s1, events: [{ type: "text", data: "hi" }], tasks: [{ id: "t" }] },
  },
}));

console.log("\n=== unchanged list ===");
{
  const before = useStore.getState();
  stub.list = fresh(base);
  await useStore.getState().hydrateSessions();
  const after = useStore.getState();
  check(after === before, "the store state object is kept");
  check(after.sessions === before.sessions, "the sessions map is kept");
}

console.log("\n=== one session changes ===");
{
  const before = useStore.getState().sessions;
  stub.list = fresh([session("s1"), session("s2", { title: "renamed" }), session("s3")]);
  await useStore.getState().hydrateSessions();
  const after = useStore.getState().sessions;
  check(after !== before, "the map is new");
  check(after.s2 !== before.s2 && after.s2.session.title === "renamed", "the changed entry is new");
  check(after.s1 === before.s1 && after.s3 === before.s3, "the unchanged entries keep identity");
  check(after.s1.events.length === 1 && after.s1.tasks.length === 1,
    "a live entry keeps its events and tasks");
}

console.log("\n=== changes that leave updated_at alone ===");
{
  const before = useStore.getState().sessions;
  stub.list = fresh([session("s1", { pending_joins: 2 }), session("s2", { title: "renamed" }), session("s3")]);
  await useStore.getState().hydrateSessions();
  const after = useStore.getState().sessions;
  check(after.s1 !== before.s1 && after.s1.session.pending_joins === 2,
    "pending_joins alone is picked up");
  check(after.s1.events.length === 1, "and the entry keeps its events");

  const mid = useStore.getState().sessions;
  stub.list = fresh([session("s1", { pending_joins: 2, model_params: { temperature: 0.9 } }),
    session("s2", { title: "renamed" }), session("s3")]);
  await useStore.getState().hydrateSessions();
  check(useStore.getState().sessions.s1 !== mid.s1, "a nested model_params change is picked up");
}

const current = () => [session("s1", { pending_joins: 2, model_params: { temperature: 0.9 } }),
  session("s2", { title: "renamed" })];

console.log("\n=== sessions added and removed ===");
{
  const before = useStore.getState().sessions;
  stub.list = fresh([...current(), session("s3"), session("s4")]);
  await useStore.getState().hydrateSessions();
  check("s4" in useStore.getState().sessions && useStore.getState().sessions !== before,
    "a new session gives a new map");
  const mid = useStore.getState().sessions;
  stub.list = fresh([...current(), session("s4")]);
  await useStore.getState().hydrateSessions();
  const after = useStore.getState().sessions;
  check(!("s3" in after) && after !== mid, "a removed session gives a new map");
  check(after.s1 === mid.s1, "survivors keep identity");
}

console.log("\n=== notifications, as before ===");
{
  const n0 = toasts();
  stub.list = fresh([...current(), session("s4", { status: "WAITING_USER" })]);
  await useStore.getState().hydrateSessions();
  const entry = useStore.getState().sessions.s4;
  check(toasts() === n0 + 1, "a background session turning WAITING_USER raises a toast");
  check(entry.attentionUnread === true, "and marks it unread");

  const before = useStore.getState();
  stub.list = fresh([...current(), session("s4", { status: "WAITING_USER" })]);
  await useStore.getState().hydrateSessions();
  check(toasts() === n0 + 1, "staying WAITING_USER raises nothing new");
  check(useStore.getState() === before, "and changes nothing");
}

rmSync(out, { recursive: true, force: true });
if (failures) {
  console.log(`\n${failures} CHECK(S) FAILED`);
  process.exit(1);
}
console.log("\nALL HYDRATE CHECKS PASSED");
