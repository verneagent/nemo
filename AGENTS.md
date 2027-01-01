# Nemo

Nemo is a Lark-connected coding agent daemon. Keep this entrypoint comfortably below Codex's 32 KiB project instruction budget. Put subsystem details in the engineering reference.

## Development and architecture

- Install for development with `pip install -e .` and run `nemo --chat-id ID --project-dir DIR`. Use `pipx install captain-nemo` for end-user installs. Profile config lives in `~/.nemo/<profile>.json`. Relay config can also come from `NEMO_RELAY_URL` and `NEMO_RELAY_API_KEY`.
- Keep `nemo/agent.py` as orchestration over `Channel` and `CodingAgent`. Put Lark-specific I/O, enrichment and API calls in `LarkChannel` and `nemo/lark/`. Put runtime behavior in the corresponding agent adapter. `run_turn()` emits typed events from `nemo/turn.py` and the main loop reacts to them.
- `nemo/agent_factory.py` maps `--agent claude|codex|opencode|claude-cli|antigravity|doubao` to adapters and checks model compatibility. The default agent is `claude`. Provider means a model provider in `nemo/models.json`.
- Prefer relay-backed events via `nemo/relay_events.py`. Use direct Lark 长连接 only without a relay, since each app has a single consumer.
- Log caught exceptions. For Python types, use `object` for opaque handles, narrow protocols for SDK/channel boundaries, and the JSON aliases in `nemo/types.py`. Avoid introducing `Any`.

## Invariants

- Keep SDK calls on the client’s own loop and settle outstanding Claude Results before sending a query across a turn boundary. Stop and `/esc` preserve the client and session. A turn cancelling itself must not shut down the daemon.
- A writable fork works in its own Git snapshot. An authorized `/fork merge` lands reviewed work into `main` and keeps the fork open. `/fork close` requires confirmation to discard unpublished work. Preserve the live checkout and enforce the isolation and approval rules for each fork mode. An isolated or read-only fork cannot start a daemon-owned watch.
- Use CardKit entities for turn cards. Share rendering and transport between the main chat and forks, coalesce progress updates, and preserve the thread anchor on replacement. Post a replacement before retiring a dead card. Keep the final answer deliverable if the card write fails.
- Route Lark interactive actions through the actual webhook, relay and daemon contracts. Keep the prompt, renderer and client-visible limits aligned.

## Validation

- Bug fixes require a discriminating regression test and a permanent `test_control_*` that patches out the fix to prove the old behavior. Avoid source-edit A/B controls, which can pick up stale bytecode.
- After core changes run `pytest tests/test_main.py tests/test_interfaces.py tests/test_permissions.py tests/test_turn.py -q`.

## Look up subsystem details

Read the linked section before changing its behavior. Paths are relative to the repository root.

| Working on | Reference |
| --- | --- |
| Pickers, model defaults, effort, steering or compaction | [Model, effort and turn lifecycle](docs/engineering-reference.md#model-effort-and-turn-lifecycle) |
| Claude stream, idle drainer or client setup | [Claude SDK and runtime](docs/engineering-reference.md#claude-sdk-and-runtime) |
| Codex App Server transport, sessions or steering | [Codex App Server](docs/engineering-reference.md#codex-app-server) |
| Doubao ACP transport or sessions | [Doubao CLI](docs/engineering-reference.md#doubao-cli) |
| Forks, consults, routing or Git decisions | [Forks and consults](docs/engineering-reference.md#forks-and-consults) |
| Turn cards, clock, streaming, retries or rollover | [CardKit transport and turn cards](docs/engineering-reference.md#cardkit-transport-and-turn-cards) |
| Rich blocks, quotes, forwards or button callbacks | [Lark rendering and message contracts](docs/engineering-reference.md#lark-rendering-and-message-contracts) |
| Search, browser service or Monitor | [Search and watches](docs/engineering-reference.md#search-and-watches) |
| Logs, relay or live tests | [Debugging and validation](docs/engineering-reference.md#debugging-and-validation) |
| Older incidents and test names | [Earlier incidents](docs/engineering-reference.md#earlier-incidents) |
