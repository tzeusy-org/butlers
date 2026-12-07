# LLM CLI Spawner

## Purpose
Manages ephemeral AI runtime invocations for a butler, including locked-down MCP config generation, multi-runtime adapter support, semaphore-based concurrency control, session lifecycle logging, credential isolation, memory context injection, and trace-correlated telemetry.

## Requirements

### Requirement: Multi-Runtime Adapter Support
The spawner SHALL delegate to a `RuntimeAdapter` abstract base class. Four concrete adapters are registered: `claude` (ClaudeCodeAdapter via subprocess), `codex` (CodexAdapter via subprocess), `gemini` (GeminiAdapter via subprocess), and `opencode` (OpenCodeAdapter via subprocess). Each adapter SHALL implement `invoke()`, `build_config_file()`, `parse_system_prompt_file()`, `binary_name`, `create_worker()`, and `reset()`.

The spawner SHALL maintain a lazy adapter pool (`dict[str, RuntimeAdapter]`) keyed by runtime type. When model resolution selects a runtime type different from the TOML-configured adapter, the spawner instantiates the required adapter on demand via `get_adapter(type).create_worker()` and caches it for reuse.

#### Scenario: Claude Code adapter invocation via subprocess
- **WHEN** the butler's runtime type is `claude`
- **THEN** the ClaudeCodeAdapter locates the `claude` binary on PATH via `shutil.which("claude")`
- **AND** invokes it as an async subprocess with flags: `-p`, `--output-format stream-json`, `--bare`, `--no-session-persistence`, `--permission-mode bypassPermissions`, `--strict-mcp-config`
- **AND** passes the system prompt via `--system-prompt <prompt>`
- **AND** passes the MCP config file via `--mcp-config <path>` (the file written by `build_config_file()`)
- **AND** passes the model via `--model <model>` when specified
- **AND** passes additional CLI arguments from `runtime_args` after the fixed flags
- **AND** passes the user prompt as the final positional argument
- **AND** parses `stream-json` JSON-line events from stdout for result text, tool calls, and token usage
- **AND** captures stderr to a per-butler log file at `{log_root}/butlers/{butler_name}_cc_stderr.log`
- **AND** populates `last_process_info` with subprocess metadata (pid, exit_code, command, stderr)

#### Scenario: Claude Code binary not found
- **WHEN** the butler's runtime type is `claude`
- **AND** the `claude` binary is not found on PATH
- **THEN** `invoke()` SHALL raise `FileNotFoundError` with an actionable message including install instructions

#### Scenario: Claude Code process timeout
- **WHEN** the `claude` subprocess exceeds the configured timeout
- **THEN** the adapter SHALL kill the subprocess and raise `TimeoutError`
- **AND** `last_process_info` SHALL contain pid, exit_code of -1, and stderr noting the timeout

#### Scenario: Claude Code process non-zero exit
- **WHEN** the `claude` subprocess exits with a non-zero exit code
- **THEN** the adapter SHALL raise `RuntimeError` with the exit code and stderr content
- **AND** `last_process_info` SHALL contain the full subprocess metadata
- **AND** when stdout carries a failed terminal `result` (for example `error_max_turns`, which CLI 2.1.316 exits 1 on), the error SHALL be a `TerminalResultError` that keeps that result's usage and tool calls, and `is_pre_tool_call` SHALL be false when the stream shows a tool ran (a `tool_use` block or more than one turn)

#### Scenario: Claude Code MCP config isolation
- **WHEN** the adapter builds the invocation command
- **THEN** the `--strict-mcp-config` flag SHALL be included
- **AND** only MCP servers declared in the butler's config SHALL be available to the Claude session
- **AND** host machine Claude Code MCP settings SHALL NOT leak into the session

#### Scenario: Claude Code token usage extraction
- **WHEN** the `stream-json` output contains a `result` event with a `usage` object
- **THEN** the adapter SHALL extract `input_tokens`, `output_tokens`, `cache_read_input_tokens`, and `cache_creation_input_tokens` from the usage object
- **AND** return them in the usage dict of the `invoke()` return tuple

#### Scenario: Claude Code tool call extraction
- **WHEN** the `stream-json` output contains assistant message events with `tool_use` content blocks
- **THEN** the adapter SHALL extract each tool call's `id`, `name`, and `input` fields
- **AND** return them as normalized dicts in the tool_calls list of the `invoke()` return tuple
- **AND** read the CLI's native shape, where content blocks nest under the event's `message`
- **AND** use native assistant text as result text only when no `result` event carries text, so the final answer is not repeated
- **AND** mark each call whose name is not `mcp__<server>__<tool>` as `builtin: true` (a CLI built-in such as `Bash`, `Read`, `ToolSearch` or `Agent`)
- **AND** report `tool_use` made inside a subagent (an event with a non-null `parent_tool_use_id`) as session work, carrying that `parent_tool_use_id` on the record

#### Scenario: Claude Code environment isolation
- **WHEN** the adapter spawns the `claude` subprocess
- **THEN** only the explicitly provided `env` dict SHALL be passed as the subprocess environment
- **AND** no host environment variables SHALL leak through

#### Scenario: Claude Code credential injection via CLI Runtime Authentication
- **WHEN** the butler's runtime type is `claude`
- **AND** the user has configured an Anthropic API key via the dashboard Settings → CLI Runtime Authentication card
- **THEN** the credential store SHALL contain the key under `cli-auth/claude` with `env_var=ANTHROPIC_API_KEY`
- **AND** the spawner's credential isolation logic SHALL resolve `ANTHROPIC_API_KEY` from the credential store
- **AND** inject it into the subprocess environment dict
- **AND** the `claude` CLI binary SHALL use the injected key for API authentication

#### Scenario: Claude CLI auth provider registered in registry
- **WHEN** the CLI auth registry is loaded
- **THEN** a provider with `name="claude"`, `auth_mode="api_key"`, `env_var="ANTHROPIC_API_KEY"`, and `runtime="claude"` SHALL be registered
- **AND** the dashboard Settings page SHALL render a Claude row in the CLI Runtime Authentication card
- **AND** the row SHALL support API key entry, storage, and health probing

#### Scenario: Claude Code max_turns parameter
- **WHEN** `invoke()` is called with a `max_turns` parameter
- **THEN** the parameter SHALL be accepted without error
- **AND** the parameter SHALL NOT be enforced by the CLI (no equivalent flag exists)
- **AND** timeout remains the primary safety mechanism

#### Scenario: Claude Code worker creation
- **WHEN** `create_worker()` is called on a ClaudeCodeAdapter instance
- **THEN** a new independent ClaudeCodeAdapter instance SHALL be returned
- **AND** the new instance SHALL share the same `butler_name` and `log_root` configuration

#### Scenario: Claude Code config file generation
- **WHEN** `build_config_file()` is called with MCP server configurations
- **THEN** the adapter SHALL write a JSON file at `{tmp_dir}/mcp.json` with the structure `{"mcpServers": {...}}`
- **AND** the file path SHALL be compatible with the `--mcp-config` CLI flag

#### Scenario: Claude Code system prompt file reading
- **WHEN** `parse_system_prompt_file()` is called with a butler config directory
- **THEN** the adapter SHALL read `CLAUDE.md` from that directory
- **AND** return the file contents as a string, or empty string if the file is missing

#### Scenario: Process log written after Claude Code invocation
- **WHEN** the spawner completes a Claude Code adapter invocation (success or failure)
- **AND** `runtime.last_process_info` returns a non-null dict
- **THEN** the spawner SHALL write the process info to `session_process_logs`

#### Scenario: Codex adapter invocation
- **WHEN** the butler's runtime type is `codex`
- **THEN** the CodexAdapter runs `codex exec --json --dangerously-bypass-approvals-and-sandbox --skip-git-repo-check` as an async subprocess
- **AND** writes a per-invocation TOML config file at `<tmp>/.codex/config.toml` with MCP server entries (url, transport)
- **AND** sets `HOME` to the temp directory so the CLI discovers `~/.codex/config.toml` during its earliest init phase
- **AND** embeds the system prompt into the initial prompt payload (Codex has no system prompt flag)
- **AND** parses JSON-lines output for result text, tool calls, and usage metrics
- **AND** cleans up the temp directory in a `finally` block
- **AND** warns when MCP servers were configured but only `command_execution` events (shell commands) were recorded — indicating MCP connection failure

#### Scenario: Gemini adapter invocation
- **WHEN** the butler's runtime type is `gemini`
- **THEN** the GeminiAdapter runs the `gemini` binary with the `--prompt` flag, `-o stream-json`, `--skip-trust` (headless runs in an untrusted folder exit 55), and `-m <model>` when a model is resolved
- **AND** passes the system prompt as a per-invocation utf-8 file named by the `GEMINI_SYSTEM_MD` env var (the CLI has no system-prompt flag and rejects unknown flags), breaking the CLI's `${AgentSkills}`, `${SubAgents}`, `${AvailableTools}` and `${<tool>_ToolName}` substitution tokens with a zero-width space so literal prompt text is not replaced
- **AND** stages a per-invocation system settings file (`GEMINI_CLI_SYSTEM_SETTINGS_PATH`) carrying the MCP servers and `max_turns` as `model.maxSessionTurns` (the CLI has no turn flag), created and removed inside the invocation's `try`/`finally` under a root-owned directory whose ancestors are not group/other-writable (the CLI silently skips a system settings file anywhere else), failing before spawn when that directory chain does not qualify
- **AND** passes `--allowed-mcp-server-names` naming the butler's MCP servers, or a name no server uses when there are none (the CLI rejects an empty name), so user- or project-level MCP servers never start even though `--skip-trust` trusts the working directory
- **AND** stages `skills.enabled: false` and `experimental.enableAgents: false` in those settings and prefixes a prompt that starts with `/` with a zero-width space, so the trusted working directory's `.gemini/skills`, `.agents/skills`, `.gemini/agents` and `.gemini/commands` never load into the session; the CLI has no setting that stops it loading `GEMINI.md` from the working directory and its ancestors, so no roster directory ships one
- **AND** prefixes every `@` in the prompt not already preceded by a backslash with one, so the CLI's at-command processing (which it has no setting to disable) never inlines a workspace file, a `**/*<path>*` glob match, or an MCP resource named by `@path` or `@server:uri` in prompt text, and never aborts the run on a failed read; when that escaping changed the prompt it appends a fixed line to the `GEMINI_SYSTEM_MD` file (staging one even with no butler system prompt) telling the model that `\@` is an escaped `@` to write as a plain `@` in quotes and tool arguments, since the CLI passes the escaped text to the model verbatim
- **AND** parses stream-json events for result text (assistant `message` chunks, with `delta` chunks joined and the `user` prompt echo skipped), `tool_use` calls, and the `result` event's usage
- **AND** marks each `tool_use` call whose name does not start with `mcp_` (the CLI names MCP tools `mcp_<server>_<tool>`) as `builtin: true`, a CLI built-in such as `run_shell_command`, `read_file` or `list_directory`
- **AND** passes declared butler env vars to the subprocess
- **AND** when a non-zero exit's stdout carries a stream-json `result` with `status: "error"` (CLI 0.66.0 emits it, then exits with the error's code, 53 for the turn limit), the error SHALL be a `TerminalResultError` that keeps that result's usage and tool calls under the plain exit message, and `is_pre_tool_call` SHALL be false when a `tool_use` event was parsed

#### Scenario: OpenCode adapter invocation
- **WHEN** the butler's runtime type is `opencode`
- **THEN** the OpenCodeAdapter runs `opencode run --format json` as an async subprocess
- **AND** writes a temporary JSONC config with MCP servers, instructions, and permissions
- **AND** parses JSON output for result text, tool calls, and usage metrics

#### Scenario: Unknown runtime type fails at config load
- **WHEN** `get_adapter(type_str)` is called with an unregistered runtime type
- **THEN** a `ValueError` is raised listing available adapters

#### Scenario: Lazy adapter pool instantiation
- **WHEN** model resolution returns a `runtime_type` not yet in the adapter pool
- **THEN** the spawner calls `get_adapter(runtime_type)` to get the adapter class, instantiates it, calls `create_worker()`, and caches the result
- **AND** subsequent invocations with the same `runtime_type` reuse the cached adapter

#### Scenario: Adapter pool does not pre-instantiate
- **WHEN** the spawner starts
- **THEN** only the TOML-configured adapter is instantiated eagerly
- **AND** other adapters are instantiated lazily on first use

### Requirement: Ephemeral MCP Config Generation
Each invocation SHALL generate a locked-down MCP configuration pointing exclusively at this butler's MCP server URL. The runtime session ID SHALL be appended as a query parameter to the MCP URL for tool-call-to-session correlation.

#### Scenario: MCP config includes only butler's server
- **WHEN** the spawner prepares an invocation
- **THEN** the `mcp_servers` dict contains exactly one entry keyed by the butler's name
- **AND** the entry's URL points to `http://localhost:<port>/sse` (or `/mcp`) with the runtime session ID as a query parameter

### Requirement: Concurrency Control
The spawner SHALL use an `asyncio.Semaphore` with a configurable concurrency limit (`max_concurrent_sessions`, default 1). When all slots are occupied, new triggers SHALL queue up to `max_queued_sessions` (default 100) before being rejected.

#### Scenario: Serial dispatch (default)
- **WHEN** `max_concurrent_sessions=1` and a trigger arrives while another session is in-flight
- **THEN** the new trigger waits for the semaphore slot

#### Scenario: Self-trigger deadlock prevention
- **WHEN** `trigger_source="trigger"` and all concurrency slots are occupied (`_value == 0`)
- **THEN** the invocation is rejected immediately with `success=False` to prevent deadlock

#### Scenario: Queue full backpressure
- **WHEN** all concurrency slots are occupied and the waiter queue reaches `max_queued_sessions`
- **THEN** the invocation is rejected immediately with a queue-full error

### Requirement: Spawner Session Lifecycle
Each invocation creates a session record before the runtime call and completes it after, regardless of success or failure. Sessions are trace-correlated via OpenTelemetry span context. After completing a runtime invocation, the spawner SHALL check `runtime.last_process_info` and, if non-null and a session_id and database pool are available, write the process metadata to the `session_process_logs` table via `session_process_log_write()`. This applies to both the success path (after `session_complete` with `success=True`) and the error path (after `session_complete` with `success=False`). The write is best-effort: exceptions are caught and logged at DEBUG level without affecting the session result or propagating to the caller. The error path SHALL preserve ordinary failure evidence and cleanup without dispatching a per-butler investigation; QA owns independent session/log discovery under RFC 0015.
On the normal-completion (non-raising) path the spawner SHALL additionally run delivery accounting (see the **Interactive Reply Delivery Accounting** requirement) before persisting the session. Delivery accounting MAY downgrade the persisted session record to `success=False` even though the runtime invocation itself completed cleanly. Because this runs on the success path and does not raise, it SHALL NOT trigger same-tier failover or a per-butler investigation dispatcher.

ID: REQ-core-spawner-005
Source: RFC 0015 centralized QA discovery/dispatch; bu-1fe7xv rounds 3-4; core-spawner existing session evidence contract
Scope: v1-mandatory

#### Scenario: Successful session
- **WHEN** a runtime invocation completes successfully
- **AND** delivery accounting does not flag the session as an undelivered interactive reply
- **THEN** `session_create()` is called before invocation and `session_complete()` is called after with `success=True`, output text, tool calls, duration, and token counts

#### Scenario: Failed session — spawner fallback dispatch
- **WHEN** a runtime invocation raises an exception
- **THEN** `session_complete()` is called with `success=False`, the original error message, and duration
- **AND** the runtime adapter's `reset()` method is called for cleanup
- **AND** no per-butler investigation task is created by the Spawner

#### Scenario: Process log written after successful runtime invocation
- **WHEN** the spawner completes a runtime invocation successfully
- **AND** `runtime.last_process_info` returns a non-null dict
- **THEN** the spawner writes the process info to `session_process_logs` after calling `session_complete`

#### Scenario: Process log written after failed runtime invocation
- **WHEN** the spawner catches an exception from `runtime.invoke()`
- **AND** `runtime.last_process_info` returns a non-null dict
- **THEN** the spawner writes the process info to `session_process_logs` after calling `session_complete`

#### Scenario: Process log write failure is non-fatal
- **WHEN** the `session_process_log_write()` call raises any exception
- **THEN** the exception is logged at DEBUG level and the spawner continues normally

#### Scenario: Fallback is secondary to module path
- **WHEN** a registered relay reports an agent-observed error and a runtime invocation independently fails
- **THEN** the report is received through the centralized QA boundary and ordinary Spawner failure evidence remains available
- **AND** no additional per-butler fallback investigation is dispatched

#### Scenario: Dispatcher receives exception and traceback
- **WHEN** a runtime raises an exception with traceback evidence
- **THEN** the Spawner preserves its ordinary failure, process and captured-tool evidence without passing an exception/traceback to a local investigation dispatcher
- **AND** agent-reported structured exceptions retain fingerprint/traceback handling at the centralized report_error relay boundary

#### Scenario: Healing dispatcher failure is non-fatal
- **WHEN** QA reception is unavailable while a runtime invocation fails
- **THEN** the original session error, reset and finally cleanup remain authoritative
- **AND** no per-butler fallback dispatcher is invoked or allowed to mask that error

#### Scenario: Finally block exceptions do not trigger healing
- **WHEN** an exception occurs in the spawner's `finally` block (metrics, span cleanup, context clearing)
- **THEN** no healing dispatch occurs for that exception

### Requirement: Trigger Source Tracking
Valid trigger sources include `tick`, `external`, `trigger`, `route`, `qa`, and `schedule:<task-name>`. Historical `healing` provenance SHALL remain readable and its existing isolation/recursion safeguards SHALL remain intact; it SHALL NOT enable the retired local dispatcher. The trigger source SHALL be passed through to session creation for audit.

ID: REQ-core-spawner-006
Source: core-spawner trigger audit; RFC 0015 centralized QA; bu-lsxqb0.6 and bu-1fe7xv rounds 3-4
Scope: v1-mandatory

#### Scenario: Schedule trigger source
- **WHEN** a task named `daily_digest` fires via the scheduler
- **THEN** the session's `trigger_source` is `"schedule:daily_digest"`

#### Scenario: Healing trigger source
- **WHEN** an existing session carries historical `trigger_source="healing"` provenance
- **THEN** its original trigger source remains unchanged
- **AND** neither the core QA relay nor the Spawner crash handler starts a local investigation
- **AND** new centralized QA investigations retain `trigger_source="qa"`

#### Scenario: Healing sessions skip fallback dispatcher
- **WHEN** a session with `trigger_source = "healing"` fails
- **THEN** its failure remains recorded without invoking a per-butler fallback dispatcher
- **AND** the centralized QA self-recursion barrier remains authoritative for QA-origin findings

### Requirement: Credential Isolation
The spawner SHALL build an explicit environment dict containing only `PATH` (for shebang resolution), declared `[butler.env]` required/optional variables, distributed-tracing variables, the selected runtime's authentication material, and the validated deployment transport controls described below. Runtime authentication uses CLI-level OAuth tokens (device-code flow) or the selected provider's configured API key, depending on its `auth_mode`. Declared credential variables SHALL be resolved through `CredentialStore.resolve()` when a store is present, without implicit environment fallback; the no-store path MAY resolve them from the process environment. Owner-auth and administrative database variables SHALL always be withheld, even if declared.

The non-secret `BUTLERS_EGRESS_MODE` and `BUTLERS_EGRESS_GATEWAY` pair SHALL come only from validated daemon deployment configuration. These two transport controls SHALL be exempt from credential-store and declared-variable resolution. A selected `request-v1` route SHALL use the canonical `http://egress-gateway:<workload-port>` address, preserving the listener-derived workload identity. The spawner SHALL replace any child-supplied transport controls after normal environment construction, QA `env_override` selection, or healing environment selection. Missing deployment controls SHALL leave both keys absent; incomplete or invalid deployment controls SHALL refuse invocation. This exception SHALL NOT admit other ambient variables or change the QA credential/PATH boundary, owner-auth exclusions, runtime authentication, or tool authority.

Module channel credentials SHALL NOT be added merely because a module declares or resolves them. Module credential validation and daemon-side resolution SHALL remain available to the modules. An operator MAY explicitly declare a channel variable in `[butler.env]`; that declaration remains subject to the owner-auth and administrative-variable exclusions. Undeclared host variables SHALL NOT leak through, and an explicit empty environment SHALL NOT become ambient environment inheritance at the runtime adapter.

Source: RFC 0038 D3 and D18; bu-13itjw legacy credential isolation
Scope: v1-mandatory

ID: REQ-core-spawner-010

#### Scenario: Only declared credentials are passed
- **WHEN** the spawner builds a normal runtime environment
- **THEN** only `PATH`, declared `[butler.env]` variables, tracing, selected runtime authentication, and the validated deployment transport pair are included
- **AND** undeclared module channel credentials and other host environment variables are excluded
- **AND** daemon-side module validation and credential resolution remain unchanged

#### Scenario: Deployment transport applies to every environment selection
- **GIVEN** a valid deployment `request-v1` mode and workload gateway listener
- **WHEN** the spawner selects a normal, QA override, or healing environment
- **THEN** the selected child receives that canonical deployment transport pair
- **AND** child environment values and credential-store records cannot replace either transport control
- **AND** existing credential, PATH, owner-auth and tool authority boundaries are preserved

#### Scenario: Missing or invalid deployment transport
- **WHEN** the deployment transport pair is absent
- **THEN** neither transport key is inherited from declared credentials or child overrides
- **WHEN** either deployment transport setting is incomplete or invalid
- **THEN** invocation is refused before a runtime child starts

#### Scenario: Explicitly declared channel variable
- **WHEN** an operator declares a module channel variable in `[butler.env]`
- **THEN** the variable is resolved by the normal declared-variable path
- **AND** owner-auth and administrative database variables remain withheld

#### Scenario: Empty runtime environment
- **WHEN** the spawner supplies an empty environment mapping
- **THEN** the runtime adapter preserves that explicit mapping rather than inheriting the daemon environment
- **AND** invocation-local MCP configuration variables MAY be added without inheriting unrelated host variables

### Requirement: Pre-Launch and Prewarm Codex Auth Synchronization
The Codex adapter SHALL perform live Codex device-auth reconciliation before
evaluating token freshness, creating its isolated HOME directory, launching
the Codex subprocess, or running speculative prewarm when it is supplied a
credential authority. It SHALL retain the existing environment-isolation,
session recording, and same-tier failover behavior. It SHALL revalidate the
authority immediately before each subprocess attempt, and post-operation local
rotation persistence SHALL be fenced by that attempt's captured snapshot.

#### Scenario: Reconciliation precedes a Codex subprocess
- **WHEN** a Codex adapter with a credential store invokes a new runtime
  session and a canonical home directory is available
- **THEN** it SHALL await live device-auth reconciliation before starting the
  Codex CLI subprocess
- **AND** the isolated invocation HOME SHALL link to the reconciled canonical
  auth file

#### Scenario: Unavailable auth synchronization does not consume session time
- **WHEN** credential-authority synchronization is blocked on a pool checkout,
  row lock, or another local reconciliation task
- **THEN** the adapter SHALL bound that best-effort work and treat expiry as an
  unavailable authority result
- **AND** it SHALL continue the existing local-auth subprocess path without
  consuming the session runtime timeout for synchronization

#### Scenario: Bounded auth setup is outside provider execution time
- **WHEN** a credential-wired runtime declares a finite setup/finalizer
  allowance for an invocation
- **THEN** the Spawner and direct `DiscretionDispatcher` guard SHALL add that
  allowance outside the catalog-resolved provider execution timeout
- **AND** the unmodified catalog timeout SHALL still be passed to the runtime
  adapter and bound its provider subprocess
- **AND** all preflight, on-path prewarm, refresh-lock acquisition, immediate
  pre-spawn, and post-operation authority synchronization for one Codex
  invocation SHALL share that single allowance

#### Scenario: Existing local CLI rotation persistence remains intact
- **WHEN** a Codex subprocess changes its canonical `auth.json` during an
  invocation
- **THEN** the adapter SHALL retain its existing post-invocation rotation
  detection and persistence behavior
- **AND** a database-originated reconciliation baseline SHALL not be treated as
  a new CLI-originated rotation

#### Scenario: Internal retries persist the final local rotation
- **WHEN** a Codex invocation retries internally and successive attempts rotate
  the canonical auth file
- **THEN** each later attempt SHALL revalidate the authority before it starts
- **AND** the invocation finalizer SHALL conditionally persist the final file
  state against the last attempt's captured authority snapshot

#### Scenario: Speculative prewarm receives reconciled auth
- **WHEN** the spawner invokes `CodexAdapter.speculative_prewarm()` before the
  normal runtime invocation
- **THEN** the adapter SHALL reconcile canonical auth before `codex login
  status` can run
- **AND** it SHALL finalize afterward using the prewarm's captured authority
  snapshot so a prewarm-caused rotation is durable before the next spawn

#### Scenario: Dashboard login captures its prewarm rotation
- **WHEN** dashboard device authentication succeeds for Codex and its
  post-login prewarm modifies `auth.json`
- **THEN** the dashboard callback SHALL finalize the final file through the
  same authority-safe path using the snapshot captured before that prewarm
- **AND** a concurrent newer dashboard refresh SHALL remain authoritative

#### Scenario: Auth reconciliation does not alter failover safety
- **WHEN** a Codex invocation still fails before side effects after
  reconciliation
- **THEN** the spawner SHALL classify and handle that failure using the
  unchanged model-failover contract

### Requirement: Memory Context Injection
When the memory module is enabled, the Spawner SHALL fetch memory context via `fetch_memory_context()` before invocation and append it to the system prompt. On successful completion, it SHALL store non-empty session output as an episode via `store_session_episode()` unless the trigger source is exactly `schedule:consolidation`. This automatic episode-write exclusion SHALL NOT suppress the normal session record or change memory-context retrieval. Separately, the Spawner SHALL NOT fetch or inject memory context for a session whose trigger source is exactly `schedule:consolidation`: that session's only stored-memory context is the partition-filtered dedup context in its prompt (module-memory authority partitions), and recall-based injection would show an owner-partition session facts of every authority. Both memory operations SHALL be fail-open (log and continue).

#### Scenario: Memory context injected into system prompt
- **WHEN** the memory module is enabled and context is available
- **THEN** the memory context is appended to the base system prompt separated by a blank line

#### Scenario: Memory failure does not block invocation
- **WHEN** memory context retrieval fails
- **THEN** the failure is logged and the invocation proceeds with the base system prompt only

#### Scenario: Consolidation session skips memory-context injection
- **WHEN** memory is enabled and a runtime invocation has
  `trigger_source="schedule:consolidation"`
- **THEN** the spawner SHALL NOT call `fetch_memory_context()`
- **AND** the system prompt SHALL carry no memory context block

#### Scenario: Consolidation session skips automatic episode persistence
- **WHEN** memory is enabled and a runtime invocation with
  `trigger_source="schedule:consolidation"` succeeds with non-empty output
- **THEN** the Spawner completes the ordinary session record
- **AND** the Spawner SHALL NOT call `store_session_episode()` for that output

#### Scenario: Ordinary scheduled session still persists an episode
- **WHEN** memory is enabled and a runtime invocation with
  `trigger_source="schedule:daily_digest"` succeeds with non-empty output
- **THEN** the Spawner SHALL call `store_session_episode()` once for that
  output after normal session completion

#### Scenario: Episode storage carries trigger and routing context
- **WHEN** the Spawner stores a session episode
- **THEN** it SHALL pass the invocation's routing context (not the session
  output's text) to `store_session_episode()` so the memory module can stamp the episode's
  server-derived content authority (see module-memory "Content authority and
  steering-class admission")

#### Scenario: Failed session remains ineligible for automatic episode persistence
- **WHEN** memory is enabled and a runtime invocation fails
- **THEN** the Spawner SHALL NOT call `store_session_episode()` regardless of
  its trigger source

### Requirement: System Prompt Composition
The system prompt is read from `CLAUDE.md` in the butler's config directory. Include directives (`<!-- @include path/to/file.md -->`) are resolved relative to the roster directory. Shared prompt snippets (`BUTLER_SKILLS.md`, `MCP_LOGGING.md`) are appended if present. When active situational context signals exist, the spawner SHALL call `get_active_context()` and `format_context_preamble()` to prepend a context summary to the system prompt. The context preamble SHALL appear after the identity preamble and before the memory context block. Context preamble injection is fail-open: if the context query fails, the spawner logs the error and proceeds without context.

#### Scenario: System prompt with includes
- **WHEN** `CLAUDE.md` contains `<!-- @include shared/NOTIFY.md -->`
- **THEN** the directive is replaced with the contents of `roster/shared/NOTIFY.md`

#### Scenario: Context preamble injected when signals active
- **WHEN** the spawner prepares an invocation and `get_active_context()` returns active signals
- **THEN** the context preamble is prepended to the system prompt after the identity preamble
- **AND** the preamble format follows `format_context_preamble()` output

#### Scenario: No context preamble when no signals
- **WHEN** the spawner prepares an invocation and `get_active_context()` returns an empty list
- **THEN** no context preamble is added to the system prompt

#### Scenario: Context query failure does not block invocation
- **WHEN** the `get_active_context()` call raises an exception
- **THEN** the failure is logged at WARNING level
- **AND** the invocation proceeds with the system prompt without context preamble

### Requirement: Blind-Spot Preamble Injection
The spawner SHALL inject a composed-prompt layer summarizing the health of each module-declared "expected signal" — a signal a module has registered in `public.expected_signals` as a name it expects to arrive on a cadence. The layer is added after the context preamble and before routing instructions. Declared signal-key patterns are resolved per butler from a static per-module registry (`MODULE_BLIND_SPOT_SIGNAL_PATTERNS` in `blind_spot_declarations.py`), keyed by enabled module name.

Evaluation SHALL be fail-closed by construction: `evaluate_declared_signals()` re-evaluates each declared signal fresh and catches any exception, setting `query_failed=True` rather than raising or silently omitting results.

Behavior:
- silent (no preamble layer) when there are no declared signal patterns for the butler's enabled modules, or when every declared signal currently evaluates PRESENT and the query itself succeeded.
- byte-identical composed prompt to a butler with no declared blind-spot signals when every declared signal is PRESENT.
- typed block naming each non-PRESENT signal's `signal_key`, `producer`, `last_observed_at`, and the evaluator's `now` clock, when at least one declared signal is not PRESENT.
- explicit "source health could not be evaluated" text (`BLIND_SPOT_QUERY_FAILED_TEXT`) instead of any signal detail, when the query itself raised.

The layer SHALL be gated by a per-butler kill switch: `runtime_config.blind_spot_preamble_enabled` (added by migration `core_228`, default `true`). Reading the flag SHALL be fail-open — if the runtime_config accessor raises, or the column does not yet exist on an unmigrated schema, the layer defaults to enabled.

`GET /api/butlers/{name}` SHALL project the identical evaluation (`declared_signal_patterns()` + `evaluate_declared_signals()`) so the dashboard's `blind_spots` field never disagrees with what the next spawned session's prompt will say.

#### Scenario: No declared signals means byte-identical prompt
- **WHEN** a butler's enabled modules declare no blind-spot signal patterns
- **THEN** `_compose_system_prompt()` receives `blind_spot_preamble=None`
- **AND** the composed prompt is unchanged from a butler with the blind-spot feature absent

#### Scenario: All declared signals present means byte-identical prompt
- **WHEN** every signal_key_like_pattern-matched row in `public.expected_signals` evaluates to `measurability="present"`
- **THEN** `fetch_blind_spot_preamble()` returns `None`
- **AND** the composed system prompt is unchanged from today's

#### Scenario: Non-present signal renders a typed block
- **WHEN** at least one declared signal evaluates to `absent` or `unmeasurable`
- **THEN** the composed prompt includes a block naming that signal's key, producer, last_observed_at (or "never observed"), and the evaluator's clock

#### Scenario: Query failure renders the fail-closed disclosure
- **WHEN** `evaluate_declared_signals()` catches an exception while querying or re-evaluating expected signals
- **THEN** the composed prompt's blind-spot layer reads "source health could not be evaluated" instead of omitting the layer or fabricating signal state

#### Scenario: Kill switch disables the layer
- **WHEN** `runtime_config.blind_spot_preamble_enabled` is `false` for a butler
- **THEN** the spawner SHALL NOT call `fetch_blind_spot_preamble()` and no blind-spot layer is added, regardless of declared signal state

#### Scenario: Dashboard and prompt agree
- **WHEN** `GET /api/butlers/{name}` is called for a butler with a non-present declared signal
- **THEN** the response's `blind_spots` list contains that signal
- **AND** the next spawned session for that butler carries the same signal in its composed prompt's blind-spot layer

### Requirement: Dynamic Model Resolution at Spawn Time
The spawner SHALL resolve the model dynamically at spawn time using the model catalog instead of reading a static model from `butler.toml`. The `trigger()` method gains a `complexity` parameter that drives model selection. The spawner MAY use same-tier failover only after the initial catalog candidate has been selected.

#### Scenario: Trigger with complexity parameter
- **WHEN** `trigger(prompt, trigger_source, complexity="reasoning")` is called
- **THEN** the spawner calls `resolve_model(butler_name, "reasoning")` to determine the runtime type, model ID, and extra args

#### Scenario: Trigger without complexity parameter
- **WHEN** `trigger(prompt, trigger_source)` is called without a complexity parameter
- **THEN** the complexity defaults to `workhorse`

#### Scenario: Catalog resolution selects the invocation model
- **WHEN** `resolve_model()` returns a result
- **THEN** the returned `runtime_type`, `model_id`, and `extra_args` are used for the invocation

#### Scenario: Catalog empty fails closed
- **WHEN** `resolve_model()` returns `None` (no matching entries) or fails
- **THEN** a live Spawner with a database pool returns `ModelResolutionError: catalog_unavailable` or `ModelResolutionError: no_eligible_catalog_entries` before invocation because catalog-keyed permission, quota, ceiling, breaker, and provenance gates cannot run
- **AND** an explicit pool-free direct-adapter harness may invoke `DEFAULT_RUNTIME_TYPE` with no explicit model only after its adapter baseline satisfies the dispatch intent
- **AND** it never pairs a hard-coded provider model with a different provider's runtime

#### Scenario: Populated catalog with no fitting candidate fails closed
- **WHEN** intent-aware resolution returns no selection and its receipt contains excluded catalog candidates
- **THEN** the spawner returns a pre-invocation `ModelResolutionError` naming the bounded failure class and required capability findings
- **AND** the failed `SpawnerResult` retains the prompt-free resolution receipt
- **AND** no runtime adapter, speculative failover candidate, or fake model dispatch attempt is invoked

#### Scenario: Unregistered catalog runtime fails closed
- **WHEN** a selected initial or failover catalog entry names an unregistered runtime type
- **THEN** an initial selection returns `ModelResolutionError: unregistered_runtime_type` before invocation
- **AND** an unregistered failover candidate records a non-invoked `runtime_failure` attempt, excludes that catalog entry, and continues the bounded same-tier search
- **AND** if no registered same-tier candidate remains, the logical session ends with ordinary failover exhaustion
- **AND** it does not substitute the default runtime while retaining the incompatible catalog model

#### Scenario: Post-resolution overrides preserve original intent fit
- **WHEN** a spend rule or private-content policy replaces the initially selected catalog entry
- **THEN** the spawner verifies that the replacement was fit-eligible for the original dispatch intent and effective tier before receipt projection, prewarm, session creation, or runtime invocation
- **AND** a replacement recorded as `excluded_hard_fit` returns `ModelResolutionError: post_resolution_selection_unfit`
- **AND** its original capability exclusions remain present in the failed result's resolution receipt

#### Scenario: Runtime args sourced only from the catalog
- **WHEN** catalog resolution returns `extra_args`
- **THEN** the catalog `extra_args` are forwarded verbatim to the adapter as `runtime_args`
- **AND** there is no butler-scoped args fallback; when the catalog returns no args, the kwarg is omitted

#### Scenario: Session record includes model resolution metadata
- **WHEN** a session is created via `session_create()`
- **THEN** the session record includes: the resolved `model` (catalog model ID, or NULL in explicit pool-free direct-adapter mode), `runtime_type`, `complexity` tier, and resolution source (`catalog` or `direct_runtime`)

#### Scenario: Initial catalog candidate establishes failover tier
- **WHEN** `resolve_model()` returns a catalog result for a trigger
- **THEN** the spawner SHALL treat that result's effective complexity tier as the
  failover tier for the logical session
- **AND** subsequent automatic failover attempts SHALL use only that exact tier

#### Scenario: Catalog resolution failure fails closed
- **WHEN** initial catalog resolution returns `None` for every eligible tier or raises
  before a catalog candidate is selected
- **THEN** a live pooled spawner SHALL refuse invocation with a `ModelResolutionError`
- **AND** same-tier model failover SHALL NOT run because no catalog tier was established
- **AND** explicit pool-free direct-adapter mode remains a test-harness path, not a live fallback

### Requirement: Runtime Failure Classification
- The spawner SHALL classify runtime failures before deciding whether automatic model failover is safe.
- A strict typed terminal is_error=true or provider equivalent is failure even at process exit0 and even with result text. Its dispatch outcome is runtime_failure as required by bu-s11n0s.6; eligibility remains separately default closed for max-turns/budget/permission/unknown and merges existing daemon tool-call evidence. This narrow correction is the explicit exception to evidence-only no-routing-change: false success no longer resets route health. Unknown ordinary exceptions and all previous side-effect/guardrail/allowance/cancellation gates retain their existing outcomes and retry rules.

ID: REQ-core-spawner-017
Source: bu-s11n0s.6 original outcome; protected 6cfc4eeac9003c0321a892d02b9865113cdccb72; serving protocol P1-P9
Scope: v1-mandatory

#### Scenario: Systemic runtime failure is eligible
- **WHEN** a runtime adapter fails before any side-effect-capable work is observed
- **AND** the failure is classified as systemic infrastructure or provider failure
- **THEN** the spawner MAY attempt same-tier model failover if another eligible
  candidate exists

#### Scenario: Empty normal return is classified after merging tool-call evidence
- **WHEN** a runtime adapter returns normally without result text
- **THEN** the spawner SHALL merge adapter-reported tool calls with daemon-captured
  runtime-session tool calls before classifying the attempt
- **AND** when the merged records contain no non-command MCP tool call, the spawner
  SHALL treat the attempt as an empty-response failure even if token usage was reported
- **AND** when the merged records contain a confirmed non-command MCP tool call, the
  tool-only attempt SHALL remain successful and SHALL NOT trigger model failover
- **AND** runtime-native tool records (`command_execution` shell work, or Claude or
  Gemini CLI built-ins marked `builtin: true`) SHALL NOT count as confirmed MCP tool calls; they
  remain side-effect evidence, so the empty-response failure is not failover-eligible

#### Scenario: Captured tool calls make failure ineligible
- **WHEN** captured tool calls for the failed attempt are non-empty
- **THEN** the spawner SHALL classify the failure as not failover-eligible
- **AND** it SHALL NOT start a second model attempt for the same logical session

#### Scenario: Classifier defaults closed
- **WHEN** the classifier receives an unknown exception type, ambiguous adapter error,
  or incomplete process metadata
- **THEN** it SHALL classify the failure as not failover-eligible

### Requirement: Logical Session Attempt Orchestration
- The spawner SHALL keep automatic model failover attempts bounded and auditable.
- Each provider invocation SHALL produce attempt-grained spend evidence: the spawner writes the dispatch-attempt row first, then writes exactly one token-usage row referencing that attempt. Parseable provider usage is `measured`; absence of parseable usage is `unmeasurable` with NULL token buckets.
- Exactly one aggregate ledger row remains the quota/operational-ceiling route total. An invoked attempt additionally commits its bounded served record and zero or more separately keyed model_served_usage rows atomically, tagged provider_breakdown. No total plus breakdown is charged twice. Stable owned attempt_key replay returns the same attempt id only after exact receipt comparison; conflicting replay is zero-effect/degraded. Each internal execution has separate evidence before first-info overwrite. Missing/partial/cumulative-without-baseline usage or reported cost remains explicitly unknown. Persistence failure does not alter the runtime verdict or failover safety. Every mutable evidence producer SHALL use an invocation-owned worker/collector and SHALL copy its immutable evidence before persistence awaits or worker reuse. Discretion SHALL instantiate a fresh existing create_worker() for each invocation instead of consuming the cached parent's mutable last-call metadata; the spawner SHALL preserve its exclusive pooled worker lifecycle. Competing, cancelled, early-failed and late-final invocations SHALL NOT exchange metadata or refill an unknown record from another call.

ID: REQ-core-spawner-018
Source: bu-s11n0s.6 original outcome; protected 6cfc4eeac9003c0321a892d02b9865113cdccb72; serving protocol P1-P9
Scope: v1-mandatory

#### Scenario: Successful fallback completes logical session once
- **WHEN** the primary model fails with a failover-eligible error
- **AND** a fallback model succeeds
- **THEN** exactly one logical session completion SHALL be recorded
- **AND** the session's final model SHALL be the successful fallback model
- **AND** provenance SHALL record the failed primary attempt

#### Scenario: Non-eligible failure completes without retry
- **WHEN** a runtime invocation fails with a non-failover-eligible error
- **THEN** the spawner SHALL preserve existing failure behavior
- **AND** it SHALL record no fallback invocation

#### Scenario: Attempt cap prevents infinite retry
- **WHEN** same-tier failover is active
- **THEN** the number of attempts SHALL be bounded by the number of eligible same-tier
  catalog candidates
- **AND** no catalog entry SHALL be invoked more than once for the same logical session

#### Scenario: Timeout without usage remains visible
- **WHEN** a provider invocation times out and no token usage can be parsed
- **THEN** the spawner SHALL write the invocation's dispatch-attempt provenance
- **AND** SHALL write one linked `usage_source='unmeasurable'` ledger row
- **AND** monthly spend surfaces SHALL identify that attempt as unpriced rather than presenting the measured subtotal as complete

### Requirement: Drain for Shutdown
The spawner SHALL support `stop_accepting()` to reject new triggers and `drain(timeout)` to wait for in-flight sessions to complete, cancelling remaining sessions after timeout.

#### Scenario: Drain completes within timeout
- **WHEN** `drain(timeout=30.0)` is called and all sessions finish within 30 seconds
- **THEN** the method returns successfully

#### Scenario: Drain timeout cancels sessions
- **WHEN** `drain(timeout=30.0)` is called and sessions are still running after 30 seconds
- **THEN** remaining in-flight tasks are cancelled

### Requirement: Healing Session Semaphore Bypass
When the spawner's `trigger()` is called with `trigger_source = "healing"`, the per-butler session semaphore SHALL be bypassed. The global semaphore SHALL still be acquired. This retained isolation behavior does not register or enable the retired local dispatcher.

#### Scenario: Healing bypasses per-butler semaphore
- **WHEN** `trigger(prompt, trigger_source="healing")` is called and the per-butler semaphore has 0 available slots
- **THEN** the healing session proceeds without acquiring the per-butler semaphore

#### Scenario: Healing acquires global semaphore
- **WHEN** `trigger(prompt, trigger_source="healing")` is called
- **THEN** the global semaphore is still acquired

### Requirement: Healing Session MCP Restriction
When spawning a healing agent session (`trigger_source = "healing"`), the spawner SHALL generate an empty MCP config. The healing agent has access to the codebase via the worktree and shell tools only.

#### Scenario: Healing session has no MCP servers
- **WHEN** the spawner builds the MCP config for a `trigger_source = "healing"` session
- **THEN** the `mcp_servers` dict is empty

#### Scenario: Healing session receives no GitHub credential
- **WHEN** the spawner builds the environment for a session carrying historical `trigger_source = "healing"` provenance
- **THEN** the env includes only `PATH` for tool discovery and trace-context propagation
- **AND** it includes no `GH_TOKEN` or other GitHub credential, even when one is resolvable from the credential store or host environment
- **AND** no other butler-specific credentials or env vars are passed
- **AND** QA publication remains only through the restricted QA publisher (REQ-qa-investigation-dispatch-001)

### Requirement: Core QA Relay Availability
The daemon SHALL register `report_error` and `get_healing_status` as logged core tools on every roster, independently of module declarations and `core_groups`. The retired `self_healing` module, its configuration and its skill SHALL NOT be required or registered. The Spawner SHALL have no local healing fallback.

ID: REQ-core-spawner-007
Source: RFC 0015 centralized QA; approved-A QA retirement bu-dss7he.1; REQ-core-spawner-006
Scope: v1-mandatory

#### Scenario: Core relay without module configuration
- **WHEN** a daemon starts without `[modules.self_healing]`, including a staffer or a daemon with no enabled core groups
- **THEN** both core QA tools are registered with trusted daemon identity and read-only history pool
- **AND** `error_message`, `traceback`, and `context` retain sensitive argument metadata and normal tool-call logging/session/trace binding
- **AND** no local investigation, startup recovery, reaper or publisher is installed

#### Scenario: Late transport and cache ownership
- **WHEN** a report is submitted after Switchboard client creation or replacement
- **THEN** the relay resolves the daemon's current client and binds its sixty-second QA availability cache to that exact client
- **AND** Switchboard may use its own registered local MCP transport
- **AND** no reporting argument selects source identity or publication authority

#### Scenario: Confirmed reception and bounded refusal
- **WHEN** a core report is submitted
- **THEN** fingerprinting, severity, summary truncation and relay response shapes remain compatible
- **AND** QA availability and routing share one two-second absolute deadline
- **AND** only confirmed QA reception returns `accepted=true`; missing QA, malformed/error envelopes or unconfirmed transport return an honest refusal without local fallback
- **AND** a timeout does not promise cancellation of already-buffered reception or license a blind replay
- **AND** QA alone retains triage, concurrency, cooldown, breaker, timeout and publication policy

### Requirement: Spawner resolves hot config fields per-spawn from the model catalog
The Spawner SHALL resolve the hot fields (model, runtime_type, args, session_timeout_s) on every `trigger()` call rather than reading them from the static `ButlerConfig`. These fields live on `public.model_catalog` (resolved per complexity tier), not on the `runtime_config` table. The Spawner calls `resolve_model_with_effective_tier()` (`src/butlers/core/model_routing.py`) to obtain the catalog entry id, runtime_type, args, and session_timeout_s for the chosen tier. The `RuntimeConfigAccessor` is still consulted, but only for cold fields (core_groups, max_concurrent, max_queued).

Source: RFC 0001 §Trigger Pipeline, RFC 0002 §Core Tools, migration core_073

#### Scenario: Model resolved from the catalog
- **WHEN** `trigger()` is called
- **THEN** the Spawner SHALL resolve the model from `public.model_catalog` via `resolve_model_with_effective_tier()`
- **AND** if catalog resolution fails or returns no result, a live Spawner with a database pool SHALL return a pre-invocation `ModelResolutionError`
- **AND** only explicit pool-free direct-adapter mode may invoke the registered runtime with no explicit model after capability fit
- **AND** a populated no-winner receipt SHALL return a pre-invocation `ModelResolutionError`

#### Scenario: Runtime type from the catalog
- **WHEN** `trigger()` is called
- **THEN** the Spawner SHALL use the catalog entry's `runtime_type` to select the runtime adapter

#### Scenario: Args from the catalog
- **WHEN** `trigger()` is called
- **THEN** the Spawner SHALL merge the catalog entry's `args` with any per-trigger args

#### Scenario: Session timeout from the catalog
- **WHEN** `trigger()` is called
- **THEN** the Spawner SHALL use the catalog entry's `session_timeout_s` for the `asyncio.wait_for` timeout
- **AND** the Spawner SHALL forward that same timeout value into `runtime.invoke(...)`

#### Scenario: Session timeout is per invocation only
- **WHEN** `trigger()` is called by a higher-level workflow orchestrator
- **THEN** `session_timeout_s` limits only that spawned runtime session
- **AND** any broader workflow deadline is enforced by the caller, not by the Spawner

#### Scenario: Dashboard model change takes effect on the next spawn
- **WHEN** a user changes the model for a complexity tier via the Models tab (`PATCH /api/model-settings`, backed by `public.model_catalog`)
- **THEN** new sessions spawned afterward SHALL use the updated catalog entry, since the model is resolved from the catalog per `trigger()`

#### Scenario: Accessor DB failure during trigger — use stale cache
- **WHEN** `accessor.get()` is called during `trigger()` but the DB query fails
- **AND** the accessor has a previously cached value
- **THEN** the Spawner SHALL proceed with the stale cached config
- **AND** log a warning about the stale config

### Requirement: Cold fields read at construction only
The Spawner SHALL read `max_concurrent` and `max_queued` from the accessor once at construction time. These values are used to size the asyncio.Semaphore and queue limit.

Source: RFC 0001 §Concurrency Control

#### Scenario: Concurrency limit from DB
- **WHEN** the Spawner is constructed
- **THEN** the asyncio.Semaphore capacity SHALL be set from `accessor.get().max_concurrent`

#### Scenario: Queue limit from DB
- **WHEN** the Spawner is constructed
- **THEN** the max queued sessions limit SHALL be set from `accessor.get().max_queued`

#### Scenario: Concurrency change requires restart
- **WHEN** a user changes `max_concurrent` via the dashboard
- **THEN** the change SHALL NOT take effect until the daemon is restarted

### Requirement: Ingestion Event Propagation Through Trigger Pipeline
`Spawner.trigger()` SHALL accept an optional `ingestion_event_id` parameter and pass it unchanged through `_run()` to `session_create()`. Callers that originate from a switchboard ingest (routing handlers in particular) SHALL provide this parameter so the resulting session row joins back to the `public.ingestion_events.id` that produced it. Internally-triggered sessions (tick, scheduler, manual trigger) MAY omit it.

#### Scenario: Route handler propagates the ingestion event UUID
- **WHEN** `route_inbox_processing` invokes `_spawner.trigger(...)` for a routed message
- **THEN** the call SHALL pass `ingestion_event_id=<route_request_id>` (which is the same UUID7 the switchboard ingest writes into `public.ingestion_events.id`)
- **AND** the resulting `{schema}.sessions` row SHALL have `ingestion_event_id = <route_request_id>`

#### Scenario: Tick / schedule sessions omit ingestion event id
- **WHEN** a scheduler-fired or tick-fired session calls `Spawner.trigger(...)`
- **THEN** the call SHALL leave `ingestion_event_id` at its default (`None`)
- **AND** the resulting session row SHALL have `ingestion_event_id = NULL`

#### Scenario: Spawner trigger signature stable across runtimes
- **WHEN** any runtime adapter (`opencode`, `codex`, `claude_code`) is invoked through the spawner
- **THEN** the `ingestion_event_id` value SHALL remain a property of the session row only and SHALL NOT be exposed to the runtime process via env, prompt prefix, or MCP context
- **AND** runtime adapters SHALL NOT accept this parameter — the propagation chain ends at `session_create`

### Requirement: Degenerate Session Guardrails
The spawner SHALL evaluate a session for degenerate behavior after the runtime invocation returns and the tool-call records have been merged, and SHALL terminate the session (by raising `RuntimeError`) when any guardrail is exceeded. Detection is runtime-agnostic: the checks consume the same merged tool-call list and token usage the spawner already reads for session logging, so every registered adapter (`claude`, `codex`, `gemini`, `opencode`) is covered uniformly.

Guardrails are evaluated as **post-session checks**, not in-flight cancellation. The runtime subprocess has already exited by the time the checks run; the guardrail decides whether the completed session counts as a success or a typed failure. The checks run in a fixed order and the first to trip wins: degenerate loop → tool-call budget → token budget.

Three independent budgets SHALL be enforced, each OR-combined with the others:

1. **Consecutive-identical-call count** (`_DEGENERATE_TOOL_LOOP_CONSECUTIVE_THRESHOLD`, default `6`): The maximum run of back-to-back tool calls sharing one `(name, input_fingerprint)` signature. Only *adjacent* duplicates count; any non-identical call resets the streak. The signature uses the call's `input_fingerprint` when present, otherwise a canonical fingerprint of the call's `input`/`args`/`arguments`/`parameters` payload. Adjacency is judged per thread: calls sharing a `parent_tool_use_id` (one subagent) form one thread and the session's own calls form another, because the runtime stream interleaves them.
2. **Cumulative tool-call count** (`max_tool_calls`, default `_DEFAULT_MAX_TOOL_CALLS = 0`): Total tool calls observed in the merged session list, including subagent-internal calls and runtime built-ins: delegating to a subagent SHALL NOT shrink the session's count. A value of `0` disables the check (the shipped default leaves it off).
3. **Cumulative input tokens** (`max_token_budget`, default `None`): Sum of `input_tokens` reported by the adapter for the session. `None` disables the check.

These thresholds are spawner-level parameters / module constants, not `RuntimeConfigAccessor` HOT fields and not `RuntimeSeedConfig` columns. The defaults above are the shipped values; callers MAY pass overrides through `trigger()` / the internal invoke path.

#### Scenario: Consecutive identical tool calls trip the loop detector
- **WHEN** a completed session's merged tool-call list contains `_DEGENERATE_TOOL_LOOP_CONSECUTIVE_THRESHOLD` or more consecutive calls sharing one `(name, input_fingerprint)` signature
- **THEN** the spawner SHALL raise `RuntimeError` whose message begins with `degenerate_tool_loop:` and names the looping tool
- **AND** the session SHALL be recorded with `success=False` and the guardrail message in the session `error` column
- **AND** the tool calls that ran SHALL be preserved on the failed session record

#### Scenario: Non-identical intervening call resets the streak
- **WHEN** a session issues identical calls `A, A, A`, then a different call `B`, then `A` again
- **THEN** the consecutive-identical streak SHALL reset at `B`
- **AND** the session SHALL NOT be flagged as a degenerate loop unless a single uninterrupted run of identical calls reaches the threshold

#### Scenario: Subagent calls are judged within their own thread
- **WHEN** a Claude session's merged tool-call list interleaves calls carrying different `parent_tool_use_id` values (or none)
- **THEN** the consecutive-identical streak SHALL count only calls of the same thread
- **AND** a subagent repeating one call to the threshold SHALL trip the loop detector even when its parent's calls interleave
- **AND** parallel subagents that each stay under the threshold SHALL NOT trip it, however their calls interleave
- **AND** merging daemon-captured MCP records into the adapter-reported list SHALL keep the adapter's stream order, so a thread alternating a runtime built-in with one MCP call SHALL NOT read as consecutive identical calls

#### Scenario: Tool-call budget exceeded
- **WHEN** the cumulative tool-call count for a session exceeds a configured non-zero `max_tool_calls`
- **THEN** the spawner SHALL raise `RuntimeError` whose message begins with `tool_call_budget_exceeded:`
- **AND** the session SHALL be recorded with `success=False`

#### Scenario: Tool-call budget disabled by default
- **WHEN** `max_tool_calls` is `0` (the shipped default `_DEFAULT_MAX_TOOL_CALLS`)
- **THEN** the tool-call budget check SHALL be skipped regardless of how many tool calls the session made

#### Scenario: Input-token budget exceeded
- **WHEN** the session's reported cumulative `input_tokens` exceeds a configured `max_token_budget`
- **THEN** the spawner SHALL raise `RuntimeError` whose message begins with `token_budget_exceeded:`
- **AND** the session SHALL be recorded with `success=False`

#### Scenario: Token budget disabled when unset or usage unknown
- **WHEN** `max_token_budget` is `None`, or the adapter reported no `input_tokens` for the session
- **THEN** the token-budget check SHALL be skipped

#### Scenario: Guardrail termination suppresses same-tier failover
- **WHEN** a guardrail raises `RuntimeError` from the post-invocation success path
- **THEN** the failover classifier SHALL recognise the guardrail marker substring in the exception message (`degenerate_tool_loop`, `tool_call_budget_exceeded`, `token_budget_exceeded`)
- **AND** SHALL classify the failure as not failover-eligible so no automatic retry is attempted
- **AND** the suppressed-failover metric SHALL be recorded for observability

#### Scenario: Persisted tool-call input is limited to the capture allowlist
- **WHEN** the spawner merges adapter-reported tool calls with daemon-captured tool calls
- **THEN** every persisted adapter-reported record other than a runtime shell command or a Claude built-in carries only the capture-allowlisted view of its input, whether or not it pairs with a daemon-captured record
- **AND** a call that omits an optional parameter pairs with its daemon-captured record and writes one record
- **AND** the persisted input fingerprint is keyed whenever the allowlisted view drops any input, so a low-entropy argument the record does not hold cannot be recovered from it
- **AND** a fingerprint is a plain sha256 only when the allowlisted view plus the handler's defaults reproduce the full input, so a later process can recompute it
- **AND** the `notify` allowlist is `message`, `channel`, `intent`, `recipient`, `entity_id` and `request_context`

### Requirement: Interactive Reply Delivery Accounting
On the normal-completion (non-raising) path, the spawner SHALL evaluate whether a route-triggered interactive session attempted a reply via `notify()` but delivered nothing, and SHALL persist that session record with `success=False` and a human-readable reason in the session `error` column.
This is a **third session outcome**: the runtime invocation returned normally but the user received no reply. It is detected on the success path and SHALL NOT trigger same-tier model failover or a per-butler investigation dispatcher. Ordinary crash evidence and centralized QA discovery remain separate.
The in-memory `SpawnerResult.success` SHALL remain `True` for this outcome so that downstream memory extraction and the route reply flow are unaffected; only the persisted session record reflects the undelivered delivery.
**Delivered-status set.** A `notify()` tool-call counts as delivered only when its captured result is a dict whose `status` is in the delivered set `{ok, deferred}`. Every other outcome is undelivered, including legacy suppression results, `pending_approval`, `pending_missing_identifier`, `error`, a record whose `outcome` is `error`, and a record with no result dict at all (the schema-rejection / null-result incident shape). `deferred` is delivered because the notification is persisted to the deferred queue with a concrete `deliver_at` and will be attempted later.
**Scope guards** (deliberately conservative, to avoid false positives):
- only sessions whose `trigger_source` is `route` are considered;
- only sessions whose captured routing-context source channel is in the interactive set (`telegram_bot`, `whatsapp`) are considered;
- a session that made zero `notify()` attempts is left alone (the runtime may have legitimately decided no reply was warranted);
- if any single `notify()` attempt delivered, the session is not flagged.

ID: REQ-core-spawner-008
Source: core-spawner delivery accounting; RFC 0015 central dispatch; bu-1fe7xv rounds 3-4
Scope: v1-mandatory

#### Scenario: Undelivered interactive reply recorded as failed without healing
- **WHEN** a `route`-triggered session whose source channel is `telegram_bot` completes successfully without raising
- **AND** it made one or more `notify()` attempts and none of them delivered (every notify result status is outside `{ok, deferred}`, or carries no result dict)
- **THEN** `session_complete()` is called with `success=False` and a reason describing the undelivered interactive reply
- **AND** the spawner SHALL NOT raise, SHALL NOT attempt same-tier model failover, and SHALL NOT invoke the self-healing fallback dispatcher
- **AND** the in-memory `SpawnerResult.success` SHALL remain `True`

#### Scenario: Delivered reply leaves the session successful
- **WHEN** a `route`-triggered interactive session made at least one `notify()` attempt whose result `status` is `ok` or `deferred`
- **THEN** delivery accounting does not flag the session
- **AND** `session_complete()` is called with `success=True`

#### Scenario: Deferred owner-default reply remains delivered
- **WHEN** a `route`-triggered interactive session's eligible owner-default
  notify call returns `status="deferred"` with a queued notification id and
  `deliver_at`
- **THEN** delivery accounting leaves the session successful

#### Scenario: Null-result notify attempt counts as undelivered
- **WHEN** a `route`-triggered interactive session's `notify()` tool-call record has no result dict (a schema rejection left an unexecuted parser-side record) or an `outcome` of `error`
- **THEN** the attempt is treated as undelivered
- **AND** the session is recorded with `success=False`

#### Scenario: Zero notify attempts leaves the session untouched
- **WHEN** a `route`-triggered interactive session made no `notify()` attempt at all
- **THEN** delivery accounting does not flag the session
- **AND** `session_complete()` is called with `success=True`

#### Scenario: Non-route or non-interactive sessions are exempt
- **WHEN** a session's `trigger_source` is not `route`, or its source channel is not in the interactive set (`telegram_bot`, `whatsapp`)
- **THEN** delivery accounting does not run and the session outcome is unchanged from the ordinary success path
