# Backend test scripts

Standalone scripts for verifying backend behavior. Run from `backend/`:

```bash
python scripts/<name>.py
```

Each exits 0 on success, nonzero on failure — so they compose in CI or a shell loop.

## Needs `uvicorn app.main:app` running

| Script | What it checks | External deps |
|---|---|---|
| `test_rest_api.py` | REST round-trip: health, list agents, create/get/delete session, messages | backend only |
| `test_ws_tool_use.py` | Full WS round-trip with tool-use adapter; asserts `TOOL_CALL` + `TEXT` events | backend + `OPENAI_*` in `.env` |

## No backend needed

| Script | What it checks | External deps |
|---|---|---|
| `reset_db.py` | Not a test. Empties the runtime tables (sessions, messages, tasks, prompt versions of sessions) and `AUGENTIA_HOME/sessions/`, `attachments/`; keeps `agents` and everything under `plugins/`, `plugin_settings.json`, `plugin_data/`. `--reseed` also rewrites the agent templates from the seed. Prints the plan and asks for `yes` first; `--yes` skips the prompt. SQLite and MySQL. `test_reset_db.py` covers it on a temp database. | the database named in `.env` |
| `test_tools_direct.py` | Each registered tool's `.execute()` returns non-empty output | network (arxiv, duckduckgo) |
| `test_tool_bash.py` | `bash` tool branches: normal, timeout, truncation, background | none |
| `test_tool_read.py` | `read` tool branches: full, offset, limit, truncation, missing file | none |
| `test_tool_edit.py` | `write` + `edit` branches: create/overwrite, unique/replace_all/rejections | none |
| `test_tool_session_send.py` | `session_send` replies: queued, dispatched (names the branch), 409 relays the gateway's reason, 404 | none (stub gateway) |
| `test_tool_session_read.py` | `session_get` / `session_last_messages`: fields + status hint, default n=1, n>1, truncation, 404; `work-assistant` seed row | none (stub gateway) |
| `test_spawn_parent.py` | `parent_session_id`: persistence, source working dir, unknown parent → 404 | none (TestClient + mock DB) |
| `test_tool_subagent.py` | `subagent` tool: git worktree creation + non-git fallback, child spawn through the router | `git` in PATH (TestClient + temp SQLite) |
| `test_multimodal.py` | Image input: attachment store, per-turn validation, CAgent turns with images, HTTP upload/messages/retry/diverge | none (TestClient + temp SQLite, scripted model) |
| `test_tool_images.py` | Images in tool results via `read`: tool output, model input, events, storage, vision off, `tool_image_limit`, `tool_image_mode`, interleaved text/images | none (temp SQLite, scripted model) |
| `test_tool_limit_exempt.py` | `config.tool_limit_exempt_tools` (CAgent `TOOL_LIMIT_EXEMPT_TOOLS`, cagent >= 0.6.3): validation (list of names or null; bare string / non-list / bad items -> 400 on `PUT /agents/{id}` and `PUT /sessions/{id}/config`), agent vs session precedence, and the real loop with `tool_limit_at=2`: at the limit a plain tool gets `tool_limit_message`, the exempt tool runs, the model wraps up (`WAITING_USER`); without the list nothing is exempt and the turn ends `step_limit`; a reloaded list applies on the next turn | none (TestClient + temp SQLite, scripted model, a throwaway plugin tool) |
| `test_cagent_adapter.py` | CAgent engine: confirm approve/deny, runner status, cancel pairing, repair of old (legacy-engine) history, error path | none (mock DB, scripted model) |
| `test_turn_overrides.py` | `turn_overrides` on POST /messages and /retry: validation, one-turn scope, null switches off, recorded on the user row; per-turn turn-compression threshold / instruction / marker | none (TestClient + temp SQLite, scripted model) |
| `test_responses_api.py` | Responses API format: message / image / tool-call / tool-result translation (images inside `function_call_output`), output parsing (finish_reason, refusal, failed status), usage mapping, `user_message` relocation, summarizer on `compression_api_format`, agent default / session override / diverge and fork-dispatch inheritance / validation | none (fake AsyncOpenAI, mock DB + TestClient) |
| `test_session_model.py` | Per-session `model` / `model_params`: next turn uses them, null falls back to the agent, validation, 409 while busy, kept on rehydrate and diverge | none (TestClient + temp SQLite, recorded model calls) |
| `test_branch_borrow.py` | Branches borrow history (no copies): same ids, unaffected by later changes in the source, read-only (delete / retry 400), compression only of the branch's own turns, branch of a branch, deleted source | none (mock DB, scripted model) |
| `test_branch_join.py` | fork-dispatch: one branch per message run concurrently, results joined back (turn summary / last reply / failure note) between the source's turns, expand, idempotent, pending joins redone | none (mock DB, scripted model) |
| `test_dispatch_mode.py` | Dispatch mode: on needs an idle session, each message runs in its own branch (concurrently) and is joined back, later messages see joined results, retry / compress 409, survives a rebuilt runner, off restores ordinary turns, deleted branch stays expandable | none (mock DB, scripted model) |
| `test_compressing_status.py` | COMPRESSING while the summarizer runs (turn and manual compression), status events, busy (409), the framework reads it as RUNNING, reset after a restart | none (mock DB, scripted model) |
| `test_inject_context.py` | POST /messages reply=false: added without a turn, seen by the next turn, kept by its turn compression, lands after a running turn, from_session_id, dispatch mode | none (mock DB, scripted model) |
| `test_compress_until.py` | `POST /compress` with since + until: only turns ended before until are summarized, the summary is placed right after them (later turns follow it), validation | none (mock DB, scripted model) |
| `test_multi_select.py` | Multi-select: `POST /messages/delete` (several entries, all or nothing, tool results go along, 409 while running) and `POST /compress` with from/through_message_id (exact whole turns in place, cancelled or failed turns inside, last turn must have completed, never widened, works when the newest turn was cancelled) | none (mock DB, scripted model) |
| `test_edit_message.py` | `PATCH /messages/{id}` manual edits: user input, replies (tool_calls kept), range and whole-history summaries (still expand, boundary metadata kept); old row soft-deleted with edited_to, copy in place with edit_from / edited_at; the next turn sees the new text; a branch made earlier keeps the old version; locate follows edits; 409 / 400 / 422 / 404 refusals | none (mock DB, scripted model) |
| `test_unlink_parent.py` | `DELETE /sessions/{id}/parent`: unlink, no-op without a parent, 404 | none (TestClient + temp SQLite) |
| `test_shared_openai_client.py` | One `AsyncOpenAI` per `(base_url, api_key)` for the process: sessions share it, `stop()` drops the reference without closing it, `web_fetch` uses it, shutdown closes it, a client is never reused across event loops; scans `app/` for any other `AsyncOpenAI(` | none (no network; nothing listens on the test endpoint) |
| `test_branch_reclaim.py` | A joined fork-dispatch branch's runner is stopped and unregistered (adapter no longer alive), the source's is kept; rows and join marker intact; a later message rehydrates it; a branch with a subscriber or a queued turn is kept | none (mock DB, scripted model) |
| `test_session_list_payload.py` | `GET /sessions` has no `system_prompt_snapshot` key (skipped at the query), every other field matches `GET /sessions/{id}`, which still has the prompt; computed fields filled in; `list_session_summaries` vs `list_sessions` on SQLite and the mock | none (TestClient + temp SQLite) |
| `test_close_sessions.py` | Closing marks the session only (its messages keep their `deleted_at`; branches still borrow and expand; sessions deleted the old way still read); `POST /sessions/close-before`: dry run by default with the same counts as the real call, cut on `last_message_at` else `created_at`, strictly before, one `deleted_at` per batch, runners stopped, plugins told; `busy` / `watched` / `dispatching` skipped and counted; an unjoined branch joined as it closes; 400 without a timezone or in the future; `join_into_session_id` limits it to one source's fork branches (not the source, another source's branches, a diverge branch or unrelated sessions), 404 for an unknown or deleted id | none (TestClient + temp SQLite, scripted model) |
| `test_plugins_hooks.py` | Plugin hooks (P3): all six hook points on the CAgent engine (rewrite, reject, chaining by priority, what is saved vs. sent), argument rewriting with confirm/metadata, return-value checks, timeouts, `on_error` skip/fail, background `turn.end`, compression and disabled plugins bypass hooks | none (mock DB, scripted model) |
| `test_plugin_wechat.py` | WeChat bridge plugin (`backend/plugins/wechat`) with a fake `wechatbot`: two accounts at once (QR login named via the card input, compact per-account rows, Bind / Unbind / not bindable, remove), migration of the 0.3 single account, one inbound session per account and per session, replies only via `wechat__send` through the session's account, `wechat__send_file` (image, absolute path inside the working dir, refused paths outside it / missing / directory / empty), `\cmd bind` / `unbind` per account (inbound + mirror), duplicate-account guard, no-inbound notice, auto-reconnect after a restart | none (TestClient + temp SQLite, scripted model) |
| `test_plugins_services.py` | Plugin services (P4): global/session services, autostart and session switches, restart policies and backoff limit, stop grace, runs and logs in the DB, UI state, actions, `ctx.sessions.send` (incl. rehydrating a dormant session), events, `WS /plugins/stream`, unload cleanup, crash recovery at startup | none (TestClient + temp SQLite, scripted model) |
| `test_plugins_session_config.py` | Session plugin settings (P2): which plugins are listed, defaults and `default_enabled`, per-plugin PUT, validation (incl. stale entries), secret masking round-trips through `/config` and agents, disabled/uninstalled plugin entries, agent defaults copied into new sessions | none (TestClient + temp SQLite) |
| `test_plugins_tools.py` | Plugin tools (P1): registry entries, `GET /tools` shape, agent validation, sessions calling plugin tools (ToolContext, session config, state, schema check, exceptions, approval, images), unavailable/disabled tools, name clashes | none (TestClient + mock DB, scripted model) |
| `test_plugins_host.py` | Plugin host (P0): discovery incl. `AUGENTIA_PLUGIN_PATH` and shadowing, manifest/import/on_load errors, capability collection, enable/disable, global config defaults/validation/secret masking, reload, `/plugins` API | none (TestClient + temp SQLite, throwaway plugins) |

In-process scripts (TestClient / ASGITransport) call `_common.use_isolated_state()`
before importing the app, so they never write into the database named in `backend/.env`.

## Live checks against a running backend + real model

| Script | What it checks |
|---|---|
| `test_ws_confirm_flow_live.py` | The WS tool-confirm flow with a real model |
| `test_vision_live.py` | Upload a generated PNG, send it over WS, the model must name its colour; refs persisted |
| `test_tool_images_live.py` | A `read` agent opens a PNG; the model must name its colour (both `tool_image_mode`s); vision-off drops the image |

Point them at a throwaway instance with `AUGENTIA_BASE_URL=http://127.0.0.1:<port>/api/v1`.

## Env overrides

- `AUGENTIA_BASE_URL` — override `http://localhost:12598` for the WS/REST scripts.
- `AUGENTIA_AGENT_ID` — override the seed agent used by `test_rest_api.py`.
