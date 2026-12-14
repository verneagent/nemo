# Nemo

Lark-connected coding agent daemon. Repo focus:
- Lark/relay-facing orchestration in Python
- coding-agent runtime behind `CodingAgent` (Claude or Codex)
- channel I/O behind `Channel`

## Working Model

- Keep `nemo/agent.py` as orchestration only. Push agent-specific logic into concrete adapters such as `LarkChannel`, `ClaudeCodingAgent`, and `CodexCodingAgent`.
- `agent.py` is channel-agnostic and agent-agnostic. It only sees `Channel` and `CodingAgent` abstractions. Lark-specific logic (file download, message enrichment, API calls) belongs in `LarkChannel`. SDK-specific logic belongs in the concrete `CodingAgent` adapters.
- The coding agent is selected by `--agent claude|codex|opencode|claude-cli|antigravity` (default `claude`). `nemo/agent_factory.py` maps the agent kind to its adapter and enforces agent/model compatibility. ("Provider" in this repo means a *model* provider — DeepSeek / Kimi / Anthropic — and only appears in `nemo/models.json`'s top-level `providers` grouping.)
- **`/model <text>` filters the picker; it never selects.** A user-typed trailing string narrows the dropdown by case-insensitive substring (label or canonical slug) and the switch only happens when the user clicks Submit. An exact slug therefore still costs one click — deliberate, so partial names like `/model deepseek` show their family instead of erroring. The only direct selection is the picker's own Submit path: it synthesises an internal `/model <name>` (`try_dispatch(..., internal=True)`) that reuses the preset/endpoint/restart pipeline. Matching legacy (`hidden`) slugs are included in a FILTERED list so the filter is the way to reach them. Pinned by `test_model_text_is_a_filter_not_a_selection`, `test_an_internal_model_message_is_a_selection`, `test_model_filter_narrows_the_picker_options`.
- Reasoning effort is a shared `low/medium/high/max` knob (`--effort` at startup, `/effort` at runtime) exposed on `CodingAgent.set_effort`. Each adapter translates: `ClaudeCodingAgent` passes the value through the SDK's native `ClaudeAgentOptions.effort` parameter (claude-agent-sdk ≥ 0.1.50); `CodexCodingAgent` passes `--effort` to the sidecar, which sets `ThreadOptions.modelReasoningEffort` (clamps `max` → `high`, since the Codex SDK has no `max` tier); `OpenCodeCodingAgent` injects a prompt prefix (also clamps `max` → `high`). Because Claude's effort lives on SDK options rather than per-turn input, the host reconnects with `resume=<sdk_session_id>` after `/effort` so the new value takes effect on the next turn — session context is preserved across the reconnect.
- Prefer relay-backed event delivery. Direct Lark 长连接 is only a fallback when relay is not configured.
- Preserve the one-card-per-turn model: turn cards evolve through PATCH instead of emitting a new card for each phase. Two rules keep it from silently splitting a turn:
  - **Progress refreshes are coalesced and disposable.** `_update_working(force=False)` (the progress-event path) is skipped when it ran less than `turn_cards.CARDKIT_PROGRESS_MIN_INTERVAL` (0.25s, `NEMO_CARDKIT_MIN_INTERVAL`) ago; answer / notice / Done updates pass `force=True` and are never throttled. The card is re-rendered from turn state, so a skipped refresh loses nothing — but an unthrottled burst is many PATCHes per second, which is what triggered the edge block below (`test_control_without_throttle_every_progress_event_patches` pins the discrimination).
  - **An edge 403 must never become a replacement card.** Lark stamps every application-layer reply with `X-Request-Id`; a 403 without one (e.g. `server=volc-dcdn`, non-JSON body) is an edge/WAF block that is transient and says NOTHING about the message, so `update_card`'s "message uneditable → send as new card" fallback turns one turn into five "Working…" cards (2026-11-15, oc_9d7ad8e2…). Working-card refreshes go through `Channel.update_progress_card`: it rides `EDGE_403_BACKOFF`, then parks the message for `EDGE_403_COOLDOWN` (15s) and DROPS refreshes instead of posting a duplicate; only a genuine Lark 403 (with a request id) replaces the card. Final cards (Done, frozen rollover) keep `update_card` so nothing final is ever dropped.
- **A steered turn answers two questions — both answers belong in the Done body.** The CLI runs a steered follow-up as its OWN query, so the turn emits a complete answer, then another one. The Done card's body used to be only the LAST answer step, so the reply to the first question was demoted into the collapsible Thinking panel and looked "buried" (2026-10-29, oc_956058b1…). `_note_steer_answer` snapshots the trailing answer step when a steer is accepted (only when it IS an answer — a tool/thinking step means the model had not finished, and promoting narration would be noise) and `_done_body_segments` turns those into `body_segments`, rendered as separate markdown blocks divided by an `hr`. Do NOT use formatting heuristics (e.g. "bold text looks important") to promote content out of the timeline: thinking routinely bold-sections itself, and the structural signal — a steer started a new query — is exact.
- Keep turn execution event-driven. `run_turn()` should emit typed events and the main loop should react to them.
- Stop/esc only interrupts the current turn — do not reset or restart the SDK client. Session and conversation context must be preserved (match CLI Escape behavior).
- **A turn's own cancellation is not a daemon shutdown.** An interrupt makes `SDKThread`'s retry loop raise a synthetic `asyncio.CancelledError`; that is a `BaseException`, so `except Exception` does not catch it and the loop-level handler reads it as "the daemon was cancelled" and exits. Every place that awaits a turn task must discriminate with `_cancellation_is_ours()` (`Task.cancelling()` on the CURRENT task) and swallow the turn's cancellation — `/dissolve` sent mid-turn used to stop the daemon before `_dissolve_on_exit` was assigned, leaving the group alive (2026-12-12, oc_2c35c63a…). The same rule covers an empty model response (`EmptyResponseError`): it is a turn error, surfaced as a card, never a reason to exit. Pinned by `test_dissolve_during_a_running_turn_still_dissolves_the_group`, `test_a_turn_that_cancels_itself_does_not_tear_down_the_daemon`, `test_an_empty_model_response_does_not_kill_the_daemon` + the permanent controls `test_control_without_the_swallow_a_mid_turn_dissolve_kills_the_daemon`, `test_control_a_self_cancelled_turn_is_treated_as_a_shutdown`.
- **Never query over an unsettled stream.** `claude_agent_sdk`'s `receive_messages()` is ONE single-consumer stream that outlives any turn, so a turn that stops reading while the CLI still owes it a `ResultMessage` strands that Result in the buffer — the next reader claims it as its own answer and every card answers the PREVIOUS message, permanently (+1 turn lag; three incidents: 2026-07-16 steer continuation, 2026-08-20 resumed empty first Result, 2026-09-20 same-client retry). `claude_turn.ResultLedger` (one per `SDKThread` client, NOT per turn) is the single accounting point: `owe()` after every accepted `query()` (including `SDKThread.steer`), `consume()` for every Result read off the stream, and the stream is settled when the two are equal. It replaces the per-incident flags (`steered`/`resumed`/`retry_same_client`) — a same-client retry needs no flag because the previous attempt's obligation is still on the books, so the retry owes two. Three rules protect it: (a) `SDKThread.run_turn_with_reconnect` drains at the turn boundary (`drain_outstanding`, surfacing stragglers as late output) and RECONNECTS if the drain comes up empty — the obligation then dies with the old subprocess instead of leaking forward; (b) the expectation comes from `ledger.begin_attempt()`'s `AttemptBooks` snapshot, never from the counters — they are private (`_owed`/`_consumed`) and cumulative for the client's lifetime, so turn N reading them directly computes an expectation of N and hangs waiting for Results consumed turns ago (a real bug, caught only by re-reading the code); (c) the idle drainer shares the same stream and must count what it takes (`consume_if_owed()`), while `steer()` obligations the transcript probe calls folded are written off (`reconcile_to`) — a folded steer emits ONE Result for TWO queries, and a phantom obligation would make every later boundary reconnect for a straggler that does not exist.
- **The SDK client belongs to the SDK loop.** `receive_messages()` and the rest of the client's async surface are bound to the loop the client was created on; awaiting one from the host loop does NOT raise — it never completes, which looks exactly like a hung CLI (the turn-boundary drain was written that way once). Read the client only through `SDKThread._client_on_sdk_loop()` (raises on the wrong loop) and only from a coroutine scheduled with `run_on_sdk_loop(...)` (or the idle drainer task). `tests/test_sdk_thread.py:test_client_stream_is_only_touched_on_its_own_loop` (AST guard) + `test_client_access_off_the_sdk_loop_raises` (runtime guard) pin both halves.
- The between-turn idle drainer (`SDKThread._idle_drain_loop`) surfaces background-task completions via `set_idle_notifier` (this path is for ordinary background Bash tasks; a `Monitor` call is denied by the adapter and runs as a daemon-owned watch — see Runtime Notes). A `BackgroundTaskDoneEvent` must start a REAL turn — `agent.py:_idle_notifier_for` re-injects it with `channel.push_back(..., is_internal=True)` so `main_loop` runs a follow-up the model can actually act on. A notification card alone is a dead end: the model never sees it, so the card is never followed by anything. Guard against runaway loops with the daemon-scoped `IdleTurnBudget` (`MAX_IDLE_AUTO_TURNS`, reset by any real user message) — an instant-firing `Monitor` notifies the moment its turn ends, and its own follow-up turn can spawn another. `BackgroundTurnDoneEvent` is the exception: the CLI already ran that turn, so it only needs its card. **That path only works if the task is still ALIVE at turn end.** `claude_turn._promote_pending_to_stale` and `_stop_tasks` are deliberately two different things: promotion is the SDK #788 guard (a late notification must not contaminate a later turn) and applies to *every* turn, while stopping is orphan cleanup and applies only to ABANDONED turns (transient/non-retryable API error). **A Monitor id must never be promoted.** A watch is armed precisely to outlive its turn and report back many times, so "a notification for an id from an earlier turn" is its normal operation, not a #788 leak. Promoting it made the watch's own report raise `StaleLeakError` → reconnect → the CLI's children (every live watch) died, so a `while [ ! -f *.exit ]` watch that finished mid-turn silently killed itself and took the user's in-flight answer with it (2026-11-06, oc_9540cd47…). `_single_turn` collects Monitor ids into `watch_tasks` (recovered from the tool_use block, since `task_type` cannot tell a Monitor from a plain `local_bash`) and `_promote_pending_to_stale(..., watches)` excludes them from `stale_tasks` while still RETURNING them — an abandoned turn must still stop a watch it orphaned. Ordinary background commands keep the #788 protection. Pinned by `test_a_monitor_is_never_promoted_to_stale` + `test_control_promoting_a_monitor_makes_its_own_report_fatal`. A completed turn's tasks must never be stopped — the CLI reports the reaping itself as `status=stopped` ~1s after the turn and that becomes the only notification the drainer can ever surface, silently killing the feature (2026-09-28). `test_stop_task_has_exactly_one_call_site` (AST) pins `stop_task` to that single call site. **The drainer must be restartable, not merely armable.** Every client replacement cancels and replaces the task — `SDKThread.reconnect()` calls `_rearm_idle_drain()` (which is `start_idle_drain(..., restart=True)`) because a task parked on a receive future from the closed client is `not done()` and the lazy path will never replace it. The re-arm lives THERE, not in `ClaudeCodingAgent.reset`: `reset()` only covers user reconnects (`/clear`, `/model`, `/effort`, `/agent`), while the watchdog stall recovery and the stale-leak recovery reconnect from inside `run_turn_with_reconnect` and never reach `reset()` — after the first such reconnect the daemon read nothing between turns until it was restarted (2026-11-03, oc_956058b1…: a Monitor fired every minute for three turns, the CLI answered all three, and its card never updated; the rotated log's last `SDK client connected` predated the watch and no idle event followed it). `start_idle_drain._arm` ALSO treats "the client changed under the task" (`_drain_client_is_stale`) as an implicit restart, so an arm call that forgets `restart=True` still heals it; and `_idle_drain_loop` wraps its whole body so an escaping exception logs and reopens the stream instead of killing the task. A dead drain task is invisible — we hold a strong reference, so CPython never prints "Task exception was never retrieved", and the daemon looks healthy while every between-turn event queues unread (2026-10-28: a group's Monitor fired every 15 minutes for hours, not one card reached Lark, and the piled-up stale notifications then forced reconnects that killed the Monitor subprocess).
- `/fork` (writable, **git only**) and `/consult` (read-only) are two multi-turn sub-thread commands sharing one `ForkManager` (`nemo/fork.py`; one sub-agent + SDK subprocess per branch, routed by Lark `thread_id`). A `/fork` gets its own snapshot of the project from `nemo/fork_workspace.py`: a `git worktree` on branch `nemo/fork-<id>` (the base includes uncommitted edits via `git stash create`, which does not touch the real index/worktree, plus untracked files copied in). cwd is ALWAYS the snapshot, never the project, and the project is never an added writable dir — so the fork may edit, test and build while the live workspace stays untouched. By default the branch also INHERITS the main session's permission/sandbox settings (`--isolated` opts back into the OS sandbox; see the bullet below), so it can do what the main chat can. **There is no plain-copy backend**: a non-git (or unborn) project is REFUSED with a pointer to `/consult`, because a branch is the only thing the user can review and merge from and duplicating an arbitrary directory is unbounded. `ForkManager.open(writable=...)` picks the mode; `/consult` passes `workspace=None`, which the adapters already turn into the old read-only sandbox. Three rules keep `/fork` safe:
  - **`/fork` INHERITS the parent session; `/fork --isolated` is the opt-in sandbox (2026-12-13).** A branch used to be forced into the OS sandbox regardless of the main session, which runs `bypassPermissions` with none — so a fork could not write caches, `~/.nemo`, system sockets, install packages, or run anything the main chat could, and the user reported "Fork 出来的 session 里无法突破沙箱。很多事情干不了". `ForkManager.open` now sets `ForkWorkspaceSpec.full_access = not isolated` (the ONLY place that decides), and both adapters translate it: Claude drops the sandbox and the edit guard (`sandbox={"enabled": False}`, `bypassPermissions`, `setting_sources=["user","project"]`, Write/Edit allowed) and gets a directive that the project is read-only by INSTRUCTION; Codex passes `--sandbox danger-full-access`. `/fork --isolated` (alias `--safe`) is the old behaviour below — the OS enforces the project's read-only-ness. `--unsafe`/`--yolo` are accepted as explicit spellings of the default. The dispatch token carries the mode (`__fork_safe__` / `__fork_fresh_safe__`), decoded by `commands.parse_fork_kind`; both main-loop dispatch sites share `commands.FORK_DISPATCH_PREFIXES` so a new kind cannot be handled in one and dropped in the other. Pinned by `test_a_default_branch_inherits_the_parent_sessions_settings`, `test_a_branch_inherits_parent_settings_unless_isolated`, `test_a_default_codex_branch_inherits_full_access`, `test_fork_kind_round_trips_through_the_dispatch_token` + the permanent `test_control_without_full_access_the_writable_fork_stays_isolated`.
  - **In `--isolated` mode, Bash is confined by the OS sandbox; Write/Edit are not.** File tools are permission-gated, so an isolated fork runs `permission_mode="default"` with `can_use_tool=_build_fork_write_guard(workspace, project)`, and Write/Edit are deliberately NOT in `allowed_tools` (a pre-approved tool never reaches the callback). `bypassPermissions` would auto-approve a Write straight into the main project. The callback must fail CLOSED: it allows only `_FORK_PASSTHROUGH_TOOLS` and refuses everything else, including a `Bash` call asking for `dangerouslyDisableSandbox` (which would bypass the sandbox that confines Bash in the first place) — with ONE exception, the sandbox's own network question (`tool_name="SandboxNetworkAccess"`, input only `{"host": …}`). That ask is not a tool, and because a fork loads no settings its sandbox allowlist is empty, so EVERY outbound connection asks; failing closed on it left every fork with no network (the command sees `curl: (56) CONNECT tunnel failed, response 403` + `deny network-outbound <host>:<port> (user denied)`, and the user is told "this branch has no network"). Egress is not what this guard confines (the main turn runs `bypassPermissions` and reaches the same hosts), so it must be allowed. Pinned by `test_a_fork_sandbox_network_question_is_allowed` + the permanent `test_control_without_the_network_case_a_fork_is_offline`. It also loads NO settings sources (`setting_sources=[]`): a user-level `permissions.allow: ["Write"]` pre-approves a tool, and a pre-approved tool never reaches `can_use_tool` — the user's config, written for the main session, must not be able to disarm the fork's only edit guard. The ONLY extra writable root is this worktree's own git dir (its index/locks live there); the repo's shared `objects`/`refs`/`logs` are deliberately read-only to the fork (granting them lets `git update-ref refs/heads/main` rewrite the user's history) and `.git/hooks` + `.git/config` are excluded too, since a write into either is planted code (or its redirection) the user's repo would execute later. The consequence — a fork cannot stage or commit — is by design: the daemon commits. A RELATIVE Write/Edit path is resolved against the fork's cwd (the workspace) before the containment check; `realpath` on the raw value resolved it against the DAEMON's cwd and denied legitimate in-workspace edits. Pinned by `test_the_write_guard_confines_edits_to_the_workspace`, `test_a_relative_write_target_is_resolved_inside_the_workspace`, `test_fork_options_load_no_settings_sources`, `test_a_fork_guard_fails_closed_and_refuses_unsandboxed_bash`, `test_a_fork_may_not_write_the_repos_hooks_or_config`, `test_a_fork_cannot_rewrite_the_repos_shared_refs` + the permanent `test_control_without_a_workspace_the_fork_stays_read_only`.
  - **A fork gets the same tool denials as the main turn.** `_build_fork_options` wires PreToolUse for `Monitor` (a fork has no `set_watch_armer`, so the CLI would spawn the watch itself — the architecture `nemo/watches.py` replaced) and for `WebSearch` (Anthropic's server tool; a gateway returns FABRICATED results). `_on_fork_tool_use` refuses both.
  - **A branch renders through the MAIN turn's card transport — never its own.** `_ForkRenderer` builds through `cards.build_working_card`, the same single selection point the main turn's `_build_working_card` uses, then does all card I/O through the turn-card API (`send_turn_card_in_thread` / `update_turn_card` / `live_turn_answer` / `stream_turn_answer` / `tick_entity_clock`), which owns the per-message write lock and the degradation policy. The entity card is created and sent as a THREADED reply (`lark_api.cardkit_send_entity_in_thread`; verified live 2026-12-13: entity create → in-thread send → element PATCH → whole PUT all work). Before this, the renderer called `build_turn_card` + `update_card` directly, so both branches in a chat showed the legacy grey header while the main turn showed a header-less entity card (2026-12-13, oc_9d7ad8e2…). The progress throttle and the ⏱ clock live in `nemo/turn_cards.py` for the same reason: `fork` must not import `agent` (agent imports fork), and one cadence must serve both. Pinned by `test_a_fork_working_card_uses_the_entity_transport`, `test_a_fork_clock_ticks_the_entity_answer_element`, `test_send_turn_card_in_thread_returns_an_entity_ref_and_thread_id` + the permanent control `test_control_without_the_transport_choice_a_fork_card_has_a_header`.
  - **There is ONE turn-card transport: the CardKit entity. Startup requires it.** `preflight.announce_cardkit_capability` probes `cardkit:card:write` once (a PATCH against a card_id that cannot exist) and RAISES `CardKitUnavailableError` when it is missing — Nemo refuses to run rather than fall back to a second, legacy card kind (2026-12-13). `"missing"` (Lark 99991672) is definitive and fails immediately with the grant hint; `"unknown"` (network/edge blip) is retried 3× over 1s/2s, because one flaky round-trip must not crash-loop the daemon. The config kill switches `NEMO_CARDKIT` / `NEMO_CARDKIT_CHATS` are GONE; only `NEMO_CARDKIT_STREAM=0` (the optional live-answer reveal) remains. `build_turn_card` is still the canonical FINAL card builder for done/error/stopped, on every transport; only the WORKING-phase card is entity-only (`build_entity_working_card`, aliased by `build_working_card`). A transient create/send/PATCH failure (edge/WAF 403 without `X-Request-Id`, 5xx, 429, OSError, and the typed rate limits Lark returns as HTTP 200 + a JSON code — `CardKitRateLimitError` 230020 / IM 99991400) is retried over `(0.0,) + EDGE_403_BACKOFF[:2]`; a business rejection raises immediately, a degraded entity is replaced with a fresh entity (never CardKit-written again) carrying the original `CardRef.anchor` so a branch/topic card never leaves its thread, and an unwritable turn card degrades to a cardless turn (Done still arrives as text, `/esc` still stops; a /fork's failed Done card posts the answer as a threaded text reply). Pinned by `test_send_turn_card_raises_instead_of_posting_a_legacy_card`, `test_send_turn_card_retries_a_transient_failure_before_giving_up` + the permanent controls `test_control_without_the_retry_a_single_edge_blip_loses_the_card`. Two rules keep a replaced card from becoming an orphan:
  - **300308 "Server Internal Error" is RETRIED, not a degradation.** It says the server failed, nothing about the entity, and the retry keeps the op's uuid so a server that DID apply the op answers 200770 (idempotent no-op). Degrading on the first one is what froze a live rollover card: the entity stayed unwritable, the turn moved to a replacement card, and the chat above it kept rendering "Working… ⏱ 20m 41s" for the rest of a 20-minute turn (2026-12-13, oc_9db72…). `api.CardKitServerError` is the typed signal; only a PERSISTENT one (past `_MAX_TRANSIENT_ATTEMPTS`) degrades. Pinned by `test_a_server_internal_error_is_retried_with_the_same_uuid` + `test_a_persistent_server_internal_error_still_degrades`.
  - **An abandoned card is retired to a one-line pointer note.** When this process KNOWS the old entity is dead (degraded, genuine Lark rejection, edge 403 persisted through the backoff), `_cardkit_recover(..., retire_stale=True)` legacy-PATCHes the old message into `cards.build_stale_card` ("这张卡片已失效，最终结果见下方新卡片") through `lark_api.update_card` directly — never `update_card`, whose failure path posts ANOTHER card. Losing the dead entity's element structure is the point there (G1 only forbids PATCHing an entity you still intend to write). It is NOT done for "entity unknown to this process" (a restart or duplicate daemon may still own that live entity) nor for a ref without a card entity. Pinned by `test_update_turn_card_degraded_entity_replaces_the_card`, `test_an_entity_unknown_to_this_process_is_replaced_without_retiring` + the permanent control `test_control_without_retirement_the_chat_keeps_a_frozen_working_card`.
  - **The daemon's commits bypass repo hooks.** The baseline snapshot, the close commit and the merge run with `--no-verify`: a failing/slow `pre-commit` would otherwise leave the fork unable to save or release its work — and these are bookkeeping commits, not the user's. The worktree is registered at its TOP, so `cleanup()` removes `worktree_top`, not `path` (`path` is `<worktree>/sub` when the project is a subdirectory; removing it is rejected by git, which used to leak the whole worktree while reporting a clean release). Pinned by `test_a_failing_pre_commit_hook_cannot_break_the_fork`, `test_cleanup_reclaims_the_whole_worktree_for_a_subdirectory_project` + their permanent controls. **The fork's git calls must not inherit a caller-imposed repo.** `git commit` exports `GIT_INDEX_FILE` (and `GIT_DIR` & co) to its hooks, so a hook running the test suite made every nested `git -C <tmp>` use the OUTER repo's index (`fatal: .git/index: index file open failed: Not a directory`) — 15 fork tests failed and the commit was blocked (2026-12-10). `fork_workspace._run` therefore passes `env=_git_env()`, which drops `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, `GIT_COMMON_DIR`, `GIT_PREFIX`, `GIT_OBJECT_DIRECTORY` and `GIT_ALTERNATE_OBJECT_DIRECTORIES`; the tests' own `_clean_env()` does the same, and `test_fork.py` scrubs once per test via an autouse fixture — the per-call `env=` is exactly what let it be missed: a WORKTREE commit additionally exports `GIT_DIR`, and the first commit from a worktree had 25 of its tests fail inside the hook (2026-12-11). Pinned by `test_a_leaked_git_index_variable_cannot_redirect_the_fork_s_git` + `test_control_a_leaked_git_index_breaks_a_nested_git_command`.
  - **The daemon commits, not the fork.** The fork's own `git commit` is blocked by its sandbox (the repo's shared git dir is deliberately not writable), which is exactly why the daemon makes the commit: `ForkManager.close` stops the agent, then commits the snapshot daemon-side, reports the changed files and branch, and removes the worktree — the branch survives, the work is never lost. `close` interrupts a running turn first, then waits for `sess.lock` (10s bound): `agent.stop()` kills the CLI, but an in-flight turn can still be mid-write, and committing/removing underneath it would save a truncated file as the fork's output. The bound is short because an interrupted turn whose client was just closed can hang waiting for a Result that never comes — and /fork close must not hang with it; the CLI is already gone. `cleanup` REFUSES to delete a worktree that still has uncommitted changes — and **a dirty check that FAILED reads as dirty**: `_git_out` returns `""` for a timeout/OSError/non-zero exit alike, so using it here once force-removed a worktree whose commit had just failed. A timed-out `git merge` is likewise aborted before the error is reported. The close note distinguishes "made no changes" from "committed, but `git diff` could not list the files" (`_close_card_text(..., committed)`): an empty file list with a commit behind it must never claim the fork did nothing.
  - **Merging is never automatic — the close card asks.** The card names the branch and the diff command, and (when a branch survived and nothing was left on disk) carries a **合并到 &lt;branch&gt;** / **丢弃分支** button pair (`fork_merge:` / `fork_drop:`). The merge label NAMES the destination resolved at close time (never "当前分支", which reads as the fork's own branch — the opposite direction), the token carries it, and `merge_branch(..., expected_target=…)` REFUSES if the project's checkout has moved by click time instead of silently merging into whatever is checked out. The token is always project+branch+target, and a two-line token from an older build is REJECTED (the click answers with an "expired button" card) — there is deliberately no compatibility path that merges unverified. A detached checkout carries `@detached:<commit>` (`:` is illegal in ref names, so no branch can collide) and is verified against that COMMIT; when the checkout could not be read the target is empty, `merge_branch` refuses an empty target, and the card offers no Merge button. Pinned by `test_the_merge_button_names_the_branch_it_merges_into`, `test_a_merge_refuses_when_the_checkout_moved_since_the_card`, `test_a_close_card_on_a_detached_checkout_names_the_detached_head`, `test_a_merge_refuses_a_named_target_that_moved`, `test_a_merge_refuses_a_card_that_names_no_destination`, `test_a_detached_card_is_verified_against_the_commit`, `test_branch_action_token_round_trips` + the permanent `test_control_without_the_promised_target_it_merges_wherever_you_are`. A click arrives after the session is gone — possibly after a restart — and the relay forwards ONLY `value["action"]` as the text, so the button encodes project+branch into the token (`fork.encode_branch_action`, base64url) and the handler is stateless (`ForkManager.branch_action`). The click's own card id (`context.open_message_id` → `reply.message_id`) keys the frozen close note (`_close_notes`, memory-only) so the card is PATCHed into the result instead of leaving a live button; without a note it posts the result under the card. Merge is a `--no-ff` merge that is ABORTED on conflict (tree restored, branch untouched); Discard is `git branch -D`, which git refuses while a kept dirty worktree still checks it out. **The token is attacker-supplied input, so `merge_branch`/`drop_branch` only accept a branch under `FORK_BRANCH_PREFIX` (`nemo/fork-`)** — otherwise anyone able to post an interactive card could craft a click that merges or deletes a real branch (`main`, `release`) in any repo the daemon can reach. Because the merge/drop freeze removes BOTH buttons, the frozen merge card names the commands that still work (`git reset --hard HEAD^`, `git branch -D <branch>`); deleting a merged branch would not undo the merge, so keeping a live Discard button would be a lie. A FAILED action is the opposite case: the card is re-rendered WITH its buttons (and the note re-keyed) so the user can fix the conflict and retry instead of being dead-ended. `/esc <text>` in a branch thread routes the follow-up immediately and pins its interrupt to the turn that was running (`interrupt(..., expect_seq=active_turn(...))`); an interrupt that would land after that turn ended is dropped, because otherwise it aborts the follow-up the user just sent. The relay lists both prefixes in `BOT_OWNED_CARD_PREFIXES`: without it the generic "Confirmed" card replaces the bot's frozen card and the toast echoes the base64 token (which encodes the project path). Both are authorization-gated (`is_authorized_sender`) because they mutate the repo. `e2e --fork` clicks both against a throwaway git project and proves the file lands in it (the Discard click is injected: the merge card is frozen by design, so that phase proves the handler, not the affordance). `fork_workspace.sweep` (once per process, at `ForkManager.__init__`) commits + reclaims worktrees a previous daemon left behind; anything else under the root is not a fork workspace and is removed. Each meta records its owner pid, and a workspace whose pid is still ALIVE is left alone — duplicate daemons for one chat exist, and the second must not commit/delete a fork the first is still running (older metas carry no pid and are reclaimed as before). **Sweep must never fail startup**: it is called from `__init__`, so a git timeout / permission change on one leftover logs a warning and moves on (both per-entry and around the call site) — an escaping exception used to kill the whole bot before it answered a message. `shutdown` commits but does not clean up. **A snapshot is bounded and must not overlap the root.** `fork_workspace._refuse_unsafe_snapshot` refuses a fork root inside the project (the default root is `~/.nemo/forks/<chat>`, so forking from the home directory would put the destination inside the source — with the copy backend `cp -R` recursed into itself until the path was too long and littered the project, verified 2026-12-10), refuses a project inside the root (`sweep` could delete project files), and refuses a tree over `MAX_SNAPSHOT_FILES` / `MAX_SNAPSHOT_BYTES` (200k files / 20 GiB) since a home dir is >1M files. The size check counts **git's own view** (`ls-files --cached --others --exclude-standard`), because a directory walk counted ignored trees (`node_modules`) the snapshot never contains and refused perfectly normal repos. Each refusal is a refusal — `/fork` declines and names `/consult`; it never silently degrades. `git stash create` runs with an explicit `-c user.name/-c user.email`: a host with no global identity makes it exit non-zero, and a silent fallback to HEAD would snapshot the repo WITHOUT the user's uncommitted edits (pinned structurally by `test_the_snapshot_stash_is_created_with_an_explicit_identity`).
  Supported on **Claude** (resume + `fork_session=True`, branching the transcript) and **Codex** (copy the parent rollout jsonl to a new thread id then resume the copy — Codex resume *appends*, so the fork needs a private copy; `sandboxMode=workspace-write` with cwd = snapshot and `--add-dir` for git metadata). OpenCode and Antigravity are unsupported. Both keep full parent context by default; `/fork --fresh` (alias `--clean`) opens the branch with NO parent transcript — `ForkManager.open(fresh=True)` passes an empty parent session id, so Claude starts a new transcript (`fork_session` stays off) and Codex a new thread, while the git-worktree snapshot is still created. The fork's isolation directive (`_FORK_CONTEXT_*` in both adapters) then says "NO prior conversation" instead of claiming it branched from the main session, and the thread's opening card says "Clean context". A branch `/clear` also blanks the transcript, so the Claude directive keys on `_fork_parent_id AND resume`, not on `_fork_parent_id` alone. `/fork close` and `/consult close` both close the thread (`commands.is_fork_close`).
  - **Inside a branch thread only `/fork close`, `/clear`, `/esc` and `/help` are commands** (`commands.fork_thread_command`). `/clear` is NOT main-only there: the main chat's clear drops the MAIN `_sdk_session_id` and restarts the MAIN client, so a branch handles it as "forget THIS branch" — `ForkManager.clear` calls the branch agent's own `reset(project_dir, model, resume="")`, which reconnects that branch's client with no session (blank transcript; the worktree, the branch and the main chat are untouched). It waits on `sess.lock` instead of interrupting (the main chat also defers `/clear` to the end of the turn), and re-checks the session after acquiring it because `close()` pops the session BEFORE waiting for that lock. The mechanism is adapter-generic (`CodingAgent.reset`), but the fork isolation prompt is not: Claude rebuilds its fork note in `_build_fork_options` on every connect, while Codex injects its directive once, on a thread's FIRST turn — so `CodexCodingAgent.reset` re-arms `_fork_note_pending` when `_read_only and not resume`, or the new thread never learns it runs in an isolated workspace. Every other MAIN-chat command (`/model`, `/agent`, `/restart`, `/session`, `/compact`, `/undo`/`/undoclear`, …) is REFUSED in the thread (`ForkManager.notice`) with a pointer to the main chat. The `/help` table's "In branch" column DERIVES its ✅/❌ from `_MAIN_ONLY_COMMANDS` (`commands.branch_usage`), so the table and the router cannot drift (`test_help_branch_cells_agree_with_the_branch_router`). `/compact` and the undo aliases were missing from `_MAIN_ONLY_COMMANDS` and reached the branch model as prose. `close_outside_branch_text` must not infer "the branch already ended" from a non-empty `thread_id`: topic-mode chats stamp EVERY message with one. Before this, `_route_fork_message` sent the raw text to the branch model, so `/model claude-x` became a prose prompt the model tried to answer, and nothing told the user it had no effect. Plain text and unknown slash text are still prompts (a prompt may legitimately start with `/`).
  - **A daemon-ending command is REFUSED while a branch is open.** `/restart`, `/upgrade`, `/exit` and `/dissolve` replace or stop THIS process, and every branch is an SDK subprocess plus an in-memory `ForkSession` of it: a restart commits the work to the branch (graceful shutdown, or the startup sweep after a hard kill) but the session cannot survive, so the thread goes dead and its later messages fall through `_route_fork_message` into the main conversation — read by the user as "the fork stopped answering" (2026-12-13, `nemo/fork-20261213-081318-dfdd1b`: two forks were swept by a `/restart`, and a follow-up question in one thread was steered into the main review turn while a `/fork close` in the other got `close_outside_branch_text` posted to the chat root). `ForkManager.branch_labels()` names the live branches, `commands.fork_guard_text()` builds the refusal (list + "close them first"), and the four handlers refuse — including the mid-turn watcher path, where `/exit`/`/dissolve` are read before dispatch. `/model`, `/effort`, `/agent`, `/clear` and `/cd` only reset/rebuild the MAIN client, so they are deliberately NOT guarded. Pinned by `test_a_live_branch_blocks_a_daemon_ending_command` (restart/exit/dissolve) and the permanent control `test_control_without_the_guard_a_live_branch_does_not_block_exit`. NB the guard is an interface: any duck-typed `ForkManager` stand-in in tests needs `branch_labels()` — four stubs without it made the real handlers raise and the loop wait forever.

## Runtime Notes

- Dev install:
  ```bash
  pip install -e .
  nemo --chat-id <ID> --project-dir <DIR>
  ```
- Do not use `pipx install captain-nemo` on the dev machine. `pipx` is only for end-user installs.
- Profile config lives in `~/.nemo/<profile>.json`.
- Relay config can come from config or `NEMO_RELAY_URL` / `NEMO_RELAY_API_KEY`.
- Claude CLI selection: claude-agent-sdk's `_find_cli` returns its own bundled binary before it ever looks at PATH, so a stale bundle can shadow a newer installed `claude`. `nemo/claude_agent.py:_resolve_cli_path` version-compares bundled vs PATH vs `~/.local/bin` and pins the newest via `ClaudeAgentOptions(cli_path=…)` — a CLI older than the running model mis-names it (self-reports the wrong Opus generation, and fills the git `Co-Authored-By` trailer from its stale model table). Every options builder must pass `cli_path`.
- **A daemon launched from inside another Claude session must not inherit that session's model routing.** An agent's Bash tool runs with the parent CLI child's env, so `nemo --chat-id … --model <local-model>` started from there inherits the parent's `ANTHROPIC_BASE_URL` / `ANTHROPIC_*_MODEL` / `CLAUDE_CODE_*`. This is not merely a user mistake: the cardkit e2e canary and the `nemo-restart` skill both launch daemons with `nohup` from an agent session, so the pollution is a reproducible dev path (`tests/conftest.py` already strips the same vars for the test suite). `ClaudeCodingAgent._build_env` passes the ANTHROPIC keys through and fans the chosen model out with `setdefault`, so an inherited small-model slug wins over the chat's own model: the main turn still answers on the explicitly-passed model, but WebFetch's summarizer and session-title generation ask the endpoint for the stale one. On a local omlx chat that surfaced as `There's an issue with the selected model (deepseek-v4.1-flash)` — the chat's preset was `Qwen4-35B-A3B-oQ8e-mtp` on `127.0.0.1:8000`, which does not serve the leaked slug (2026-12-11, oc_623b670a…). `nemo/env_sanitize.scrub_inherited_session_env` therefore drops every `ANTHROPIC_*` / `CLAUDE_CODE_*` key at CLI startup **only when `CLAUDE_CODE_ENTRYPOINT` is set** — i.e. the process demonstrably sits inside a Claude session; a daemon launched from an ordinary shell keeps its exported vars (a supported config path, pinned by `test_claude_shell_env_passthrough_overlay`). `NEMO_*` is deliberately NOT scrubbed: `NEMO_RELAY_URL`/`NEMO_RELAY_API_KEY` are legitimate launch inputs, and the e2e never relies on inherited `ANTHROPIC_*` because it always passes `--model` (presets carry the endpoint). Pinned by `test_a_daemon_started_inside_a_claude_session_drops_the_sessions_model_env`, `test_the_local_preset_model_reaches_web_fetches_small_model`, `test_control_without_the_scrub_the_leaked_small_model_still_wins` and the structural `test_the_cli_entry_point_runs_the_scrub_at_startup`.
- **Web search is client-side (`nemo-search`).** `WebSearch` is Anthropic's *server* tool (`web_search_20250305` / `web_search_20260209`) — the search runs on the API backend, and a gateway that speaks the Anthropic wire protocol without implementing it does not error: it returns FABRICATED results (2026-11-08, opencode.ai/zen/go: one query came back as the tool call echoed verbatim, another as a submodel's prose "I don't have a web search tool available here"). Both are shaped exactly like real results, so nothing downstream can tell. `ClaudeCodingAgent._on_websearch_call` denies `WebSearch` whenever the effective `ANTHROPIC_BASE_URL` is not Anthropic's and names the replacement; `nemo/search.py` + the `nemo-search` console script talk to a search API from the daemon itself (Brave default, `ddg` / `searxng` / `browser` alternatives), so search works on every model. Config lives in `~/.nemo/search.json` (`{env:VAR}` supported); `NEMO_SEARCH_BACKEND` overrides the backend. Not yet wired for the `claude-cli` adapter, which has no PreToolUse hook. **A loopback backend must ride the local proxy.** The Bash sandbox exports `no_proxy=localhost,127.0.0.1,…` and its OS profile permits egress ONLY to that proxy, so `urllib` bypassed it and dialled a self-hosted SearXNG at `127.0.0.1:8080` directly → EPERM on every turn. `http_retry._urlopen` drops the `no_proxy` bypass for a loopback target when the configured proxy is itself loopback (a local proxy reaches our loopback; a remote one would resolve `127.0.0.1` to itself, so it is never used). Pinned by `test_a_loopback_url_is_routed_through_a_local_proxy`, `test_a_remote_proxy_never_captures_loopback_traffic` + the permanent `test_control_without_the_fix_urllib_still_bypasses_the_proxy`.

- **An engine that only answers a real browser sits behind `nemo-browserq`.**
  SearXNG's scrapeable engines are not enough: through this box's exit IP
  `www.bing.com` redirects to `cn.bing.com` (censored), and Google / DDG /
  Brave / Ecosia answer with a CAPTCHA or 403. A real Chromium fixes that —
  Startpage serves Google's index uncensored — but the Bash tool's OS sandbox
  refuses to launch Chromium at all (mach port rendezvous denied), so the
  browser cannot live in the turn. `nemo/browserq.py` puts it behind a tiny
  loopback HTTP API that any sandboxed process can call:
  `GET /search?q=&engine=&count=` → `{results:[{title,url,snippet}]}`,
  `GET /fetch?url=&max_chars=` → rendered page text, `GET /health`. A
  blocked/rate-limited engine is a **502 with `{"error": …}`**, never empty
  results (an engine that refuses us must not read as "nothing found"), and
  the engine is parked for `engine_cooldown_s` so every later query does not
  pay the same timeout again. Engines are a config table (`ENGINES`), not
  code: `startpage` (default, Google index, uncensored), `bing`
  (`cn.bing.com`, censored but fast), `google`/`duckduckgo`/`brave` kept
  best-effort for a machine with a cleaner exit. **The Playwright sync API is
  bound to the thread that started it** — calling it from an HTTP handler
  thread raises `cannot switch to a different thread` — so one
  `_BrowserWorker` thread owns Playwright and every request is queued to it
  (which also serializes the browser). Do not wait for `networkidle`: a search
  page keeps loading ads long after the results are in the DOM (8.3 s → 2.8 s
  per query after removing it). It runs as the launchd agent
  `com.nemo.browserq` (KeepAlive), config `~/.nemo/browserq/config.json`
  (proxy to Surge — the box has no direct internet — plus the optional
  `X-Surge-Policy` hint). Clients: `nemo-search --backend browser
  [--engine NAME]` (config keys `browser_url` / `browser_engine`), and
  `nemo-browse <url>` for a page a plain HTTP fetch cannot read.
  `nemo-search`'s default stays the local SearXNG (fast); the browser backend
  is the uncensored/JS path. Pinned by `tests/test_browserq.py` (challenge
  markers, engine table, URL shaping, config/env overrides) and the
  browser-backend cases in `tests/test_search.py` (parsing, per-call engine,
  service error surfacing, "how to start it" on a dead service).
- **A response the network cut short is retried — the rule lives in `nemo/http_retry.py`, shared by `nemo-search` and `nemo-vision`.** The sandbox egress proxy ends long HTTPS bodies early (headers arrive complete, then the tunnel dies), so `resp.read()` raises `http.client.IncompleteRead`: an `HTTPException`, **not** a `URLError`, which `_http_get`'s old handler did not catch. It shipped as 72 bare tracebacks in one day (2026-12-10), each at a random byte offset — 801 B of a 15,741 B body in one, 110 KB read in another — and every one from a `sandboxed: true` Bash call. A/B on one query, same key, same minute: 1/10 truncated through the proxy, 12/12 clean with the proxy bypassed, so the network path is the cause and the next attempt succeeds. `_http_get` therefore classifies (`_is_transient`: truncated / reset / timed-out / SSL-EOF, plus HTTP 429 and 5xx — a 401 is never retried, it only burns quota) and retries twice with 0.5s/1s backoff, logging to **stderr** so stdout stays pure results. Every failure still ends in `SearchError`: a truncated body must never read as "the backend returned no results", which is the same lie the module exists to prevent. **The rule lives in `nemo/http_retry.py`, not in either CLI** — `nemo-vision` uploads a base64 image/video, so its POST stays open long enough to be cut too, and it now shares the same classifier (`is_transient`), budget and `TransportError`; each caller keeps its own error *wording*. `http_retry.is_transient` is the part that must not be blanket-replaced by `except OSError: retry`: a 401 is permanent and retrying it only burns quota (`test_control_retreating_everything_would_burn_quota`).
- **No self-scheduled turns.** Claude Code's `CronCreate` / `CronList` / `CronDelete` / `ScheduleWakeup` are REPL-only: their scheduler fires only while the interactive REPL is idle, and Nemo drives the CLI headless through the Agent SDK. They register a job, return success, and never tick — a real incident promised a group 15-minute progress reports that never came (2026-10-27). They are denied in every Claude session via `_CRON_DISALLOWED_TOOLS` in `nemo/claude_agent.py`, and the agent prompt says so. Never re-allow them or remove the deny. Recurring work is a watch (next bullet), whose ending the daemon turns into one real follow-up turn.
- **A watch (the `Monitor` tool) is a DAEMON-OWNED process — `nemo/watches.py`.** The model still calls `Monitor` with `command` / `description` / `timeout_ms`; `ClaudeCodingAgent._on_pre_tool_use` DENIES that call and hands its input to `WatchManager.arm()` on the host loop (wired by `set_watch_armer` in `main_loop`). Nemo spawns the command itself (`asyncio.create_subprocess_shell`, `start_new_session=True`, cwd = project dir), appends every stdout line to its one 👀 card, and treats process exit as the end. **Identity is the spawn and lifecycle is process exit: nothing is reconstructed from CLI internals.** That is the whole point — every previous Monitor bug (report attribution via a transcript byte cursor, stale-leak promotion killing the CLI's children, a between-turn fire the drainer missed, reconnects killing watches) was a disagreement between the daemon's guess and the CLI's behaviour. Do not reintroduce any of that machinery; the module docstring has the post-mortem.
  - **The deny reason is the model's receipt.** It names the watch id, says the process is independent of the CLI and survives `/clear`/reconnects, says output lands on the card so the model must NOT relay poll output, and gives the stop command. A silent success would leave the model believing it still owns a CLI task.
  - **One watch owns ONE card, for its whole life.** `_start_watch_card` posts the marker (`_post_monitor_marker`, label `watch`, and `db.record_monitor`); every output line is one report appended via `_deliver_idle_card` → `MonitorCards` keyed by watch id; `_close_monitor_card` freezes it with a grey header and an end label (`completed` / `failed` / `stopped` / `timeout`); rollover past `TURN_CARD_ROLLOVER_BYTE_LIMIT` continues on a new part instead of dropping what the user was shown. There is deliberately no generic fallback card — an unattributable report is a bug and must post a red error card.
  - **Arming IS the announcement — a narrated watch is a lie.** Nothing in the daemon can see the *intent* behind a sentence, so the contract lives in the prompt (`test_build_agent_prompt_forbids_promising_a_watch_it_did_not_arm`): never write `我盯着` / `有消息告诉你` unless this same turn called `Monitor` (or started a detached command with a sentinel), and since `Monitor` is a deferred tool the prompt names `ToolSearch "select:Monitor"` so the extra call is not the reason to skip it. 2026-11-17, oc_283ee413…: asked to add a merge label, the model closed with 「我盯着，有结果告诉你」 having called no watch — nothing was watching, and the user's next message (「你给我盯一下」) armed the conversation's first and only watch. The lie is invisible to every guard we have, which is why it must be a prompt rule rather than a runtime check.
  - **Cadence is honest by construction.** `Monitor` has no interval field; the rhythm is the `sleep` inside the command, so the prompt states `ONE POLL = ONE REPORT` (emit a line every iteration, set that `sleep` to the promised interval, never gate the echo behind a counter) and the card footer reports the LAST `sleep` plus `timeout_ms` (`cards.monitor_cadence`). Since every stdout line becomes a report, the footer cannot drift from reality.
  - **Bounded and stoppable.** `MAX_LIVE_WATCHES = 3` is enforced in `WatchManager.arm` (the refusal names the escape hatch: `.stop`, or fold several watches into one command). Stop = `touch ~/.nemo/watches/<watch_id>.stop`, polled once a second by `_guard`, which also enforces `timeout_ms`. Termination is `SIGTERM` to the process group, then `SIGKILL` after `KILL_GRACE_SECONDS`. A non-`stopped` ending pushes ONE wake-up turn (`_watch_done_message`, tail of output) so the model can answer; a `stopped` watch stays silent because the user asked for it.
  - **Reconnects do not kill watches.** `/clear`, `/model`, `/effort` and stale-leak recovery replace the SDK client, not the daemon's processes; `_restart_client` only clears the monitor registry when `_watch_manager.live_ids()` is empty. A daemon restart does kill them (they are our children), so `armed_monitors` rows are surfaced once as a restart notice on the next turn and the default is explicitly **do not re-arm** — only the user asking again should re-arm.

## Architecture

- `nemo/channel.py`: abstract user/channel boundary
- `nemo/coding_agent.py`: abstract coding-agent boundary
- `nemo/agent_factory.py`: agent kind → `CodingAgent` adapter, agent/model compatibility
- `nemo/lark_channel.py`: Lark-backed channel implementation
- `nemo/claude_agent.py`: Claude Agent SDK adapter (in-process Python SDK via `SDKThread`)
- `nemo/codex_agent.py`: Codex adapter that spawns the node sidecar per turn
- `nemo/antigravity_agent.py`: Antigravity CLI (`agy`) adapter — spawns
  `agy -p … --output-format stream-json` per turn and parses its
  `init` / `step_update` / `result` NDJSON events. It has no SDK and no
  sidecar; `--conversation <id>` resumes. Two auth paths: the default
  provider uses the credentials cached by an interactive `agy` login (a
  daemon cannot do that browser flow, so the adapter detects the stderr
  login prompt and fails fast with instructions instead of waiting the
  CLI's 60s auth timeout); the headless alternative is
  `--settings '{"modelProvider":"gemini"}'` + `GEMINI_API_KEY`, which talks
  to the Gemini API with no OAuth. A present `GEMINI_API_KEY` selects the
  gemini provider automatically; `NEMO_ANTIGRAVITY_PROVIDER=oauth` forces
  the cached login. `set_endpoint` is a no-op (there is no base URL / API
  key in nemo's preset shape), and `/fork` is unsupported.
  The model catalog comes from `agy models` (cached 60s); when the CLI is
  signed out the list is unverifiable, so unknown slugs are accepted and
  left for the CLI to validate.
- `codex_sidecar/run_turn.mjs`: node sidecar around `@openai/codex-sdk` — streams JSON events on stdout, reads prompt from stdin. Requires `node` and the `codex` CLI on `PATH`. Its `_ensure_runtime` runs a REAL `npm install` on first use when `node_modules` is absent — which a fresh git worktree always is — so unit tests must never reach it unstubbed: `tests/test_codex_agent.py` carries an autouse fixture patching `_install_sidecar_deps` (the first worktree commit surfaced 8 such failures, 2026-12-11).
- `nemo/turn.py`: typed turn events and streaming turn runner
- `nemo/relay_events.py`: relay WebSocket / poll event source
- `nemo/lark/`: Lark API/auth/direct-event plumbing

## Lark Constraints

- **The live card's Thinking section is the native collapsible_panel — and
  nothing may rebuild the card under it.** A panel's open state is
  CLIENT-local: taps send no callback, and the server re-declares the card
  on every whole PUT. Measured live 2026-12-12 on two diagnostic cards
  (answer element PATCHed 30× per phrase + `add_elements` appends into an
  open panel, several cycles): element PATCHes and appends do NOT disturb a
  tapped-open panel; only a whole PUT does. So the live entity card renders
  the native panel `expanded: False` (the user taps it open), streams the
  answer into its own element and appends steps — and every mid-turn
  whole-PUT trigger is removed: `build_entity_working_card` carries NO
  header at all (the old grey "Working..." band repeated what the body
  already shows, and a header can only change via a whole PUT), and the
  elapsed timer lives on the answer element
  (`entity_answer_content`), which is patched in place.
  Structural changes (an answered/pending question appearing) still PUT
  and do reset the panel — accepted. A DONE card carries no header either — the answer
  IS the content, so the green "Done ✓" band only echoed it (user,
  2026-12-13); only failed / aborted states keep a band, where the state is
  the point. Because that title was what the e2e harness keyed on, a
  finished card is now recognised structurally by `cards.is_done_card`:
  NO header and the LAST element is the grey footer note whose content
  opens with the elapsed time (`_DONE_FOOTER_RE`). The marker MUST live in
  the content — a probe that sent a real done card and read it back through
  the message-list API (2026-12-13) showed Lark **strips markdown
  `text_size` and re-assigns `element_id`** (`_2`/`_3`), so a first cut
  keyed on `text_size` passed every unit test and matched nothing live
  (the harness would have timed out on every turn). The harness
  (`scripts/e2e_test._is_finished_turn_card`, which cannot import nemo)
  keeps its own copy AND lists `card_msg_content_type=user_card_content` on
  the list call, because without it Lark answers with a title-plus-
  placeholders rendering — no title at all on a header-less card.
  `test_the_harness_recognises_a_real_done_card` and
  `test_the_harness_recognises_the_card_lark_actually_returns` pin the copy
  against real builder output and the byte-for-byte live round trip; the
  live negatives (entity working, legacy working, error, stopped) were
  verified too. A per-message `asyncio.Lock`
  serialises every entity write so CardKit's strictly-increasing
  `sequence` follows arrival order. An earlier design put a daemon-owned
  `think_toggle` BUTTON on the live card; it was reverted because Lark
  spins a loading indicator on every card-button click for the callback
  RTT (no property disables it) — the user rejected the spinner and the
  delay. Pinned by `test_the_entity_working_card_has_no_header`,
  `test_the_elapsed_timer_never_costs_a_whole_put`,
  `test_the_entity_card_renders_the_native_thinking_panel_collapsed` and
  the permanent control `test_control_a_header_change_would_rebuild_the_card`.
- **The ⏱ line previews the NEWEST activity, not just the answer.** A
  reasoning block emits no answer deltas, so a thinking-heavy turn used to
  leave the preview frozen on an old narration (or blank) while the
  Thinking panel grew — reported as "时间后面那个预览…Thinking 里边更新了很多，
  但是预览好像不怎么变" (2026-12-12). A `ProgressEvent` of kind
  thinking/reasoning now writes `cards.thinking_preview(event.summary)` to
  the same answer element: the TAIL of the newest thinking, flattened to
  one line, escaped, truncated (`THINKING_PREVIEW_CHARS`) and greyed so it
  cannot read as the answer. Answer deltas / the completed answer replace
  it, and the elapsed clock repaints `_turn_preview` (the single value all
  three writers share) through silent stretches. The preview is the model's
  newest WORDS only: tool activity already owns the status line beneath, so
  repeating it here would print the same command twice. Pinned by
  `test_the_preview_follows_the_newest_thinking_while_reasoning`,
  `test_thinking_preview_is_a_grey_one_line_tail`.
- **Every tool call in one assistant message gets its own timeline line.**
  `claude_turn` used to keep a single `tool_summary` overwritten per block,
  so a batched Read+Grep+Bash rendered as one "Bash: …" line, and a message
  that also carried text emitted no tool line at all — the panel then read
  as if the model only ever ran Bash (2026-12-12, "工具调用总是 Bash").
  `_message_tool_summaries` returns one summary per `ToolUseBlock`, in the
  model's order, emitted AFTER any answer text while the text keeps
  `last_emitted = "answer"` (the tools belong to the same message, so a
  Result right after is still a completed answer, not an incomplete tail).
  Pinned by `test_every_tool_call_in_one_message_gets_its_own_timeline_line`,
  `test_a_message_with_text_and_a_tool_still_records_the_tool` + the
  permanent control `test_control_last_tool_only_hides_the_rest_of_a_batch`.
- **The elapsed clock ticks on a fixed cadence, and only the answer
  element.** The ⏱ line used to be repainted only when the turn emitted an
  event, so a silent stretch (a long tool call, a slow first token) froze
  the number and the next event LEAPT it 2–3 s forward — read by the user
  as "the timer runs fast" although every value was a true second count
  (2026-12-12, oc_623b670a…: six Done cards matched real turn durations
  within ~1 s). `_run_elapsed_clock` (agent, `CARDKIT_CLOCK_INTERVAL` =
  1.0 s, `NEMO_CARDKIT_CLOCK_INTERVAL`) calls
  `Channel.tick_entity_clock`, whose only write is a `patch_element` of
  the answer element (the line it shares with the streaming text) — never a plan, a whole PUT or a replacement, so it
  cannot reset the tapped-open panel or resurrect a finished card. It is
  armed on every entity turn (the channel's default `tick_entity_clock`
  returns False for a card without an answer element), and the time can
  never move INTO a header
  for the reason above: CardKit has no header-only update endpoint (its
  read endpoints for cards/elements are 404, and a header change is a
  whole PUT). Disarming is structural, not remembered: the channel marks
  a card finished when it serves a `force=True` write (the final-card
  marker) or replaces it after a degradation, and later ticks SKIP it —
  skip, not stop: a rollover freezes the old part with `force=True` in
  the MIDDLE of a turn, so "final card" must never end the clock (the
  agent's cancel at the turn's end does). A live card with no answer
  element (an interrupt card) has nothing to paint and ends it —
  patching a missing element is a business error, and an unclassified one
  degrades a healthy entity — pinned by
  `test_the_elapsed_clock_patches_only_the_answer_element`,
  `test_the_clock_skips_a_card_without_an_answer_element`,
  `test_the_clock_skips_an_answer_it_already_painted`,
  `test_the_clock_never_repaints_a_final_card`,
  `test_the_clock_ignores_a_legacy_card`, the agent-side
  `test_the_elapsed_clock_ticks_through_a_silent_turn` and the permanent
  controls `test_control_without_the_finished_marker_a_late_tick_repaints_the_card`
  + `test_control_without_the_clock_a_silent_turn_produces_no_repaint`.
- Card V2 rich blocks come from the model's reply: `cards.rich_elements()`
  turns a ```` ```chart ```` fence (VChart spec) into a native `chart`
  component, ```` ```panel <colour> ```` into an `interactive_container`
  (tinted background) and ```` ```fold <title> ```` into a
  `collapsible_panel`. Anything invalid falls back to a `json` code block —
  never dropped silently. The syntax the model is told about lives next to
  the parser as `CARD_RENDERING_HINT`, so the two cannot drift apart. Every
  adapter injects it: claude/opencode build it into their agent prompt,
  codex prepends it as `<system_instructions>` on a thread's first turn,
  claude-cli passes it via `--append-system-prompt`, antigravity prepends it
  as `<system_instructions>` on the first turn. Inline `<font color=…>`
  is balanced at paragraph breaks; a tag spanning a blank line leaks a bare
  `</font>`.
- **The prompt and the parser must not drift.** `CARD_RENDERING_HINT` teaches
  fenced `chart` / `panel` / `fold` blocks AND inline HTML (`<font>`,
  `<text_tag>`), so a model naturally generalises to a tag-formed block —
  `<panel blue>…</panel>` — which the parser did not know and shipped as
  literal text (2026-12-09, oc_9d7ad8e2…: a 132.45 mm callout the user
  expected in a Panel). `_normalize_html_containers` now accepts the tag form
  (multi-line, one-line, attribute forms, and a pair sharing its line with
  prose on either side — `<panel green>…</panel>：后面还有话`, which leaked
  the raw tag on 2026-12-11) outside code fences via a small line-stack — so
  nested tags nest, and a malformed block is handed back as the
  author's literal text plus a warning rather than swallowing prose; an
  UNCLOSED frame keeps all of its body **and** its fold title but drops the
  tag markup, because a raw `<fold …>` on the card is a leak, not a feature
  (2026-12-11, oc_9db72…: `<fold 其余核对细节` with no closer). This is INPUT tolerance at our parser boundary, not Lark
  syntax: what reaches Lark is still the same Card V2 `interactive_container`
  with its tint declared. The prompt says the fence is canonical, every
  accepted tag rewrite is logged at INFO (repeated use = prompt drift worth
  seeing), and `test_every_block_syntax_the_prompt_teaches_actually_parses`
  fails CI if the hint promises a block kind the parser cannot render. A
  second, narrower guard covers ordinary formatting HTML (`<b>`, `<a href>`,
  `<ul>`): `_foreign_html_tags` NAMES any tag Lark would render verbatim in
  the log — it deliberately does not rewrite them, because a whitelist
  rewrite must guess at Lark's own inline vocabulary and mangling `<at>` /
  `<person>` is worse than showing a stray `<b>`. ONE exception is repaired:
  `<span text_tag='c'>…</span>`, a substitution for `<text_tag>` that cannot
  be anything else, is rewritten by `_normalize_mangled_text_tag` (a bare
  `<span>` stays verbatim and is still logged; `test_control_a_plain_span_is_
  still_left_alone` pins the boundary). Inline code spans are exempt, as in
  the scanner: a message documenting the mangled form inside backticks keeps
  its example verbatim (`test_a_mangled_span_inside_inline_code_is_left_
  verbatim`). Measured leak rate was 0 over 477
  sessions / 60 days, so detection is right until data justifies a general
  converter.
- **A bar chart's fields depend on its direction, and the wrong order
  renders axes with no bars.** VChart/Lark: a vertical bar takes
  `xField`=category and `yField`=value; `direction: "horizontal"` transposes
  it, so it needs `xField`=value and `yField`=category. The reversed spec is
  accepted with `code=0` and draws both axes with an empty plot — the user
  reported it as "图表没有渲染出来" (2026-12-09, oc_623b670a…). The renderer,
  not the model, owns this: `cards._normalize_bar_axes` detects which field
  is numeric in `data.values` and swaps the pair when the orientation calls
  for it, and `CARD_RENDERING_HINT` states the rule.
- **A bare-string chart `title` fails nowhere and empties the whole card.**
  VChart's `title` is an object (`{"text": "…"}`); the string form makes the
  chart component fail to load and Lark renders the ENTIRE card body empty —
  the PATCH still returns code=0 (2026-12-10, oc_623b670a…: two consecutive
  market-share answers arrived as blank cards). Proven by a live A/B on a
  temp chat: string title → `get_message` shows `elements:null` (no body
  preview at all), object title / no title → the generic placeholder. So
  `elements:null` is the forensic tell for a broken card body — but note the
  placeholder is generated at CREATION time and never regenerated by an
  edit, so a repaired card keeps `elements:null` in the API even though the
  client renders it fine. `cards._normalize_chart_title` rewrites the string
  (drops a blank one) and `CARD_RENDERING_HINT` states the object form.
- **A lone pie `innerRadius` is degenerate and the prompt itself taught it.**
  VChart's default outer radius behaves like ~0.6 of an explicit `outerRadius: 1.0`
  (measured: 197px vs 329px rendered radius), so `"innerRadius": 0.6` ALONE puts
  the hole exactly where the edge is — a zero-thickness ring that fails to render
  (and percentage strings like `"60%"` produce NaN geometry — also silent).
  Reproduced locally across every VChart version Lark bundles (1.6.9 / 1.8.3 /
  1.10.1 / 1.12.3, pixel-measured, 2026-12-10, oc_623b670a…: the model obeyed
  the hint's own "0.6 wide ring" example and the user got a tiny/no hole).
  `cards._normalize_pie_radii` therefore pairs the radii: a lone numeric or
  percentage-string `innerRadius` gets `outerRadius: 0.9` injected (Lark's
  documented donut value), and `inner >= outer` is clamped to 0.7×outer.
  `CARD_RENDERING_HINT` now states the pairing rule (BOTH radii as 0-1 decimals).
  Pinned by `test_control_lone_inner_radius_without_normalization_stays_degenerate`.
- **Panel tints are theme-aware custom colours, never Lark's enum colours.**
  Lark's `background_style` enum values are saturated (a `green` panel put
  black body text on a mid-tone green, unreadable — 2026-12-06). `cards.py`
  therefore emits `background_style: "nemo_bg_<name>"` and declares that
  token in `config.style.color` as a `light_mode` / `dark_mode` RGBA pair —
  a light tint in light mode (black text) and a dark one in dark mode (white
  text). `_card_config(elements)` walks the built elements and declares
  exactly the tints the card uses; both card builders that can contain rich
  blocks (`build_turn_card`, `_markdown_card`) must pass `_card_config(elements)`
  rather than a fixed config, or the token renders with no background at all.
  `PANEL_TINTS` is the single source of truth for the values. **The wash has
  a floor as well as a ceiling, in BOTH themes.** A live A/B (diagnostic
  cards, 2026-12-10) proved the mechanism is fine — custom `config.style.color`
  tokens render on create, on PATCH, and in dark mode — but the values were
  invisible: the light palette was so pale (green = `rgb(232,246,232)`,
  distance 34 from a white card) that a panel read as a white block
  (「白色背景…或是没有背景」), and the dark palette sat 13 from the `#1f1f1f`
  card body, so switching the app to dark mode turned every panel black
  (「所有的颜色都没有了」). The palette is now bounded both ways:
  `test_every_panel_tint_is_visible_against_the_card_body` requires every
  tint ≥ 45 from its own theme's body colour, and
  `test_every_panel_tint_keeps_its_theme_s_own_text_readable` requires
  black-text contrast ≥ 7 on light tints and white-text contrast ≥ 4.5 on
  dark ones, so "make it softer" cannot silently erase the panel again.
  (Lark never re-renders an old card against a new theme choice in a way we
  can control — the values have to work at render time, not be tuned per
  screenshot.)
- **Lark's silent limits are enforced by the renderer, not just the prompt.**
  A card that breaks one of them is accepted with `code=0` and renders
  empty/wrong, so `cards.py` guards each at build time: >4 tables in one
  markdown chunk splits into another `markdown` element
  (`_split_overflow_tables`); >200 components (`is_card_oversized`,
  `card_exceeds_rollover`) trips the .md-file fallback / card rollover;
  >28 KB is already handled the same way. A model cannot "forget" these —
  the prompt only explains the syntax, the builders enforce the caps. A GFM
  table is silent in the same way: if the `| --- |` row has a different cell
  count than its header, the whole table renders as a literal paragraph, so
  `_normalize_table_delimiters` pads/truncates it to the header width (a
  model wrote `| 文件 | 内容 |` over `| --- | --- | |`, 2026-12-11,
  oc_9db72…: "The table in this card is not rendered correctly").

- **A card read back is NOT the card you sent.** Even with `user_card_content`, Lark normalises it: markdown properties are dropped (`text_size` vanishes) and `element_id`s are re-assigned by the server (`_2`, `_3`, …), so only `tag` + `content` (and the structural nesting) round-trip. Anything that must be recognised from a READ-BACK card — the e2e harness's done detection is the live example — has to key on content or structure, never on a property we set. Verified live 2026-12-13 by sending a card and reading it from the message list: `{"tag":"markdown","content":"<font color='grey'>4s | session: deadbeef</font>","element_id":"_3"}` came back from an element we sent with `text_size: "notation"` and no id.
- Lark 长连接 is single-consumer per app. Prefer the relay server for real usage.
- Card V2 constraints matter here:
  - no `action` wrapper
  - no `note` tag
  - `collapsible_panel` headers must use `plain_text`
- `get_message` is LOSSY for interactive cards by default — it returns the received-message rendering (a title plus image placeholders), not the body the bot sent. Pass `card_msg_content_type=user_card_content` (`lark_api.CARD_MSG_USER_CONTENT`, supported on the message get and list endpoints) to get the card JSON that was actually sent; 1.0 vs 2.0 is told apart by `schema`. `LarkChannel` uses it when quoting a bot card (after the DB lookup misses) and for EVERY inbound interactive message: a forwarded card's own event body is the rendered snapshot (title + `[image]` placeholder), not the card, so trusting relay-extracted text gave the model a title and no body (2026-12-11, oc_9db72…). Template-based cards still expose no rendered text, and the parameter's spelling is API-version-sensitive (Lark tells you to handle a format change), so persistent config/state must not depend on reading interactive card bodies back.
- **A quoted card is materialised as a file, not pasted into the prompt.** `nemo/lark/card_doc.py` treats a card like a large attachment: text ≤ `CARD_INLINE_CHARS` (800) is inlined verbatim (a small card still needs no tool call); a bigger card is rendered to `<tmp>/nemo-cards/<chat>/<message_id>.md` (+ `.json` with the original card JSON) and the prompt gets only a compact reference — title, block outline, first `CARD_PREVIEW_CHARS` (400) chars, both paths — so the model reads on demand (Read offset/limit, grep a section) instead of paying ~10k tokens per quoted Done card. The policy is **purely size-based**: a `collapsible_panel` is a box, not "thinking", and nothing is filtered by tag (the user rejected "collapsible ⇒ thinking"). Both renderings use the same `interactive.extract_card_blocks` walker so they cannot drift (`test_blocks_join_to_the_flat_extraction`); a changed card overwrites its file (cards are PATCH-editable, so a cache would go stale); a write failure logs and inlines up to `CARD_FALLBACK_INLINE_CHARS` (4000) or truncates with an explicit "could not be written to disk" marker — never silently drops content; ids are sanitised into path components (`.`/`..` included) so a hostile id cannot escape the root; mtimes older than the newest `CARD_MAX_CARDS_PER_CHAT` are pruned (an artifact is regenerated byte-for-byte on the next quote, so the cap is only about disk). Apply the size policy EXACTLY ONCE. `_message_reference` already runs `card_reference` (which applies it — a large card comes back as a reference); the inbound interactive branch must NOT then feed that output to `text_reference`, or the second pass materialises the *reference itself* and `Full card text:` points at a file holding the same sentence and no card body (2026-12-11, oc_9db72…). Only the fetch-failed / relay-only text gets `text_reference` (pinned by `test_a_recovered_large_card_materialises_the_body_not_a_nested_reference` + its control). There are three entry points, one per source of card text, and each must keep the policy: `nemo/lark_channel._message_reference` (module-level, for a message fetched from Lark), `card_doc.text_reference` (card body already extracted by the relay/direct path), and the DB quote path — `db.record_sent` stores only `RECORDED_TEXT_LIMIT` (500) chars plus `TRUNCATION_MARKER`, and `_db_parent_lookup` returns None for a marked quote so the channel re-fetches the original card instead of feeding the model a silently cut answer. The pre-feature behaviour is pinned by `test_control_without_the_size_policy_a_large_card_is_inlined`.
- `<font color=…>…</font>` (and any inline HTML) cannot span a markdown paragraph break (`\n\n`): the open lands in one block, the close in the next, and Lark leaks a bare `</font>` into the rendered card. Keep a grey `_note_element` to a single line; render multi-line content as plain markdown. A literal `<name>`-style token in card text also opens a stray tag — write `NAME`, not `<name>`.
- **`<text_tag>` is newer than `<font>`, and not every client knows it** — where unsupported it renders as literal tag text, which a reader cannot tell apart from prose. Measured 2026-12-13 (oc_623b…): a Done card showed `<text_tag color='red'>流传的 IPO 信息均不属实</text_tag>` verbatim on the card while the grey `<font>` byline on the same card rendered. `cards._normalize_inline_html` therefore downgrades every `<text_tag color='c'>…</text_tag>` to `<font color='c'>` before the card is built (unknown colours → grey, missing colour → grey, unpaired markup dropped, colour names clamped to the card enum), and the prompt teaches `<font>` only. Inline code spans are exempt so a message documenting the syntax keeps its example. The chip loses its background but keeps its colour and can no longer leak. A `collapsible_panel` title is `plain_text`, so inline markup there is stripped to its text.
- Form submit (`form_action_type: "submit"`): Lark puts every *named* form child into `action.form_value` and may DROP the button's `action.value`. So (a) leave the submit button nameless or the single-field `form_value` becomes multi-field and the relay JSON-encodes it (breaking a `startswith(prefix)` route), and (b) the relay must fall back to `event.context.open_chat_id` / `open_message_id` for routing since `value.chat_id` can be missing. Encode the routing discriminator in the *select option value* (e.g. `model_switch:<name>`), not in the button.
- **A button caption is one clipped line — never put an option's text there.** Lark silently truncates a button's `plain_text`, and AskUserQuestion labels are whole clauses ("柱身蓝太亮，想要更深"), so the card showed cut-off buttons while each option's `description` was rendered NOWHERE — the user had to ask what the options meant, and the model's lead-in prose that did explain them lands in the collapsed Thinking panel (2026-11-15). `cards._pending_question_elements` therefore lists every option as body markdown (`**A.** label — description`) and keeps buttons to `A · <label clipped to _ASKQ_BUTTON_LABEL_COLUMNS display columns>`; the A/B/C marker is what ties a clipped button back to its full text. Any new option-bearing card follows the same split: full text in the body, short marker on the button.

## Debugging

- Pulling a chat's messages when analysing a bug — three sources, most-useful first:
  - **Daemon log (primary / forensic).** Map the chat to its daemon, then read the log:
    ```bash
    pid=$(cat ~/.nemo/pids/<chat_id>.pid)
    less ~/.nemo/logs/nemo-$pid.log
    ```
    Every inbound event is logged as `Event: type=… chat=… sender=… text=…` and every reply as `Response sent …`. This is the source of truth for what the daemon actually saw and did (including synthesised internal messages and card actions).
  - **Lark itself (the real conversation).** Use `lark-cli` (lark-im skill) to read what users actually sent, including interactive card bodies that `get_message` strips: `lark-cli im +chat-search` (find chat_id by group name), `+chat-messages-list --chat-id <cid>` (history, time range / pagination), `+messages-search` (keyword / sender / time), `+messages-mget` (batch by `om_` ids). Why lark-cli and not nemo's own code: `nemo/lark/api.py` only wraps the runtime primitives the daemon needs — single-message `get_message` (which also drops card bodies), plus send / update / download / members. It has **no** history-list (`GET /im/v1/messages?container_id=…`) or message-search wrapper, and Lark message *search* is user-identity-only (the daemon's bot token can't do it). lark-cli already wraps list + search across both identities, so it's the pragmatic forensic tool rather than adding a runtime-unused wrapper to nemo.
  - **Relay queue (live only).** `GET <relay_url>/replies/chat:<chat_id>?since=` (header `Authorization: Bearer <relay_api_key>`) returns only UN-consumed messages — an active daemon has already drained them, so this reflects the live queue / injected test events, not history.

## Error Handling

- Never `except Exception: pass` — always log the exception. Silent swallowing hides bugs (e.g. the zombie CLI subprocess bug was invisible because `__aexit__` failures were silently passed).

## Typing Rule

- Do not introduce `Any` in repo Python code.
- For opaque runtime handles, use `object` or a narrow `Protocol`.
- For SDK/channel boundaries, define the minimal protocol the caller actually needs.
- For JSON-like payloads, use shared aliases from `nemo/types.py` instead of `dict[str, Any]`.

## Validation

- Bug fixes must include a test case that covers the fix — and that test must be shown to FAIL without the fix. A regression test that passes with the bug present is worse than no test: it reports "covered". Make the control PERMANENT (`test_control_*`, patching the fix out with `mock.patch.object`) rather than an in-place source A/B that you revert — a pyc can hide a same-size same-second edit, and a reverted control protects nothing afterwards. See `test_control_cumulative_expectation_hangs_the_turn`.
- Two e2e-harness rules, both learned from a run that wasted an afternoon chasing a phantom daemon crash:
  - **Never `stdout/stderr=subprocess.PIPE` a long-lived child you don't drain.** Spawn through `scripts/e2e_test.py:spawn_logged`, which puts stderr on a file. A PIPE plus a single `readline()` (what `start_nemo` used to do) deadlocks any child that writes more than the 64KB kernel buffer — it looks EXACTLY like a daemon deadlock (silent log, no heartbeat) and also eats the traceback when the daemon really does die. `test_e2e_never_pipes_an_undrained_stream` (AST guard) and `test_spawn_logged_survives_a_stderr_flood` (behavioural) pin it.
  - **Identify an artifact structurally, never by wall-clock timestamp.** Lark stamps cards with second-resolution `create_time`, and back-to-back turns routinely land in the SAME second. Use `done_cards(chat_id, after=...)` and count (card #1 = first turn, #2 = follow-up) instead of `wait_for_response(after=<timestamp>)` whenever a phase must tell two turns' cards apart. And remember a turn's Done card is not necessarily the NEWEST bot message — marker / idle-notification cards land on top of it — so `wait_for_response(require_done=True)` scans the recent window (`newest_completed_msg`) rather than reading only the latest one (2026-10-29: the 👀 marker card made ID01 report "no Done card" for turns that had completed).
- Minimum regression pass after core changes:
  ```bash
  pytest tests/test_main.py tests/test_interfaces.py tests/test_permissions.py tests/test_turn.py -q
  ```
- Run relay-injection e2e when touching channel/event/permission flow:
  ```bash
  python3 -u scripts/e2e_test.py --skip-sdk
  python3 -u scripts/e2e_test.py --perm
  ```
  The e2e injects events via the relay and uses the bot/tenant token (app_id +
  app_secret) to send/read cards — it does NOT need a Lark **user** token. An
  "User token expired / refresh failed" line is expected and auto-falls back to
  relay; never stop to refresh it. Run with `-u` (stdout is block-buffered when
  piped — without it the run looks frozen until exit; don't kill it, SDK phases
  take minutes). See the `scripts/e2e_test.py` header for full details.
- **The e2e picks its own model.** The daemon's compiled-in default
  (`claude-opus-5`) is only routable against Anthropic; on a host whose
  `ANTHROPIC_BASE_URL` points at a gateway (this machine: opencode zen/go) every
  SDK turn dies with `400 Model is unavailable` before any nemo code runs.
  `scripts/e2e_test.py` therefore defaults to `oc-deepseek-v4.1-flash` for
  claude/codex/opencode (skipped for claude-cli, whose preset allowlist does not
  include it). Override per run with `--model`, or globally with
  `NEMO_E2E_MODEL`. Do not "fix" a failing case by dropping `--model`.
- **Card bodies are readable only with `card_msg_content_type=user_card_content`.** `get_message` / the message-list API is lossy by default (a title plus a placeholder image for Card V2), so an e2e that omits the parameter can only assert a card's title and message id. The parameter returns the original card JSON and makes content assertions possible; `get_bot_msgs` now passes it on the LIST call (it did not before) because a done card has no header to identify it by — see the `is_done_card` bullet above. Without it a harness cannot tell a live entity card from a finished one at all. The `--monitor` phase still proves card merging structurally (same message id, monotonic report counts from the daemon's `Monitor card appended … (N reports)` lines) and leaves per-section content to the unit tests. Set `NEMO_E2E_KEEP_CHAT=1` to keep the phase's temp group so the cards can be inspected by eye.
- Interactive card features (forms / dropdowns / buttons) must be tested at all three layers, not just the daemon. A daemon test that hand-builds `action_value={"action": …}` stubs away the wire format and will miss bugs in how Lark/the relay actually deliver the action (this is exactly how a `/model` picker form submit shipped broken — the relay dropped it because `value.chat_id` was empty). Cover:
  - `relay/test_relay.py` — POST a realistic webhook (try with AND without `action.value`, since Lark V2 form submits are flaky about preserving it).
  - `tests/test_relay_events.py` — round-trip the relay reply dict through `_relay_msg_to_event`.
  - `tests/test_agent.py` — the daemon main-loop handler.
  - `python3 scripts/e2e_test.py --picker` for the live `/model` picker chain.
  - `python3 scripts/e2e_test.py --recall-picker` for the `/session recall` picker. NB: the relay's `BOT_OWNED_CARD_PREFIXES` "Selected:"-flash suppression only takes effect once the **remote** relay (`/opt/nemo-relay/relay.py` on the configured `relay_url` host) is redeployed — repo `relay.py` is verified by `relay/test_relay.py`, but the live host can lag (same caveat as `--fork`). A stale remote relay shows as a SKIP, not a failure.
- `/fork` (read-only sub-thread) is thread-routed, so it has the same wire-format risk as the picker — the relay must forward `thread_id` or follow-ups never reach the fork. `python3 scripts/e2e_test.py --fork` covers the live round-trip; because the configured remote relay predates the `thread_id` forwarding fix, this phase spins up a LOCAL relay (repo `relay/relay.py`) for inbound events while outbound card sends still hit real Lark. The `/fork` message must anchor on a REAL Lark message id (Lark rejects reply-in-thread to a fabricated id); the phase reuses the daemon's start-card id. No user token needed — relay injection + the tenant token suffice.
