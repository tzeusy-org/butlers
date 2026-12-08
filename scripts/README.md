# Scripts

Entry points that CI, Make, Helm, Compose, git hooks and live runbooks call. The
[script index](#script-index) names every script and its caller.

## repair_attention_ledger_metadata.py

Bounded operator for explicitly selected historical attention-ledger JSONB
strings. Default mode produces a private read-only plan; exact-plan apply uses
the existing normal role, a serializable compare-and-swap transaction, private
beforeimages and independent committed readback. Live planning and owner-approved
data apply are separate operational allocations. See the
[metadata repair runbook](../docs/operations/attention-ledger-metadata-repair.md).

## init-db.sql

Privileged PostgreSQL bootstrap script to run **before** the first Alembic
migration on a fresh database. It must be executed by a privileged cluster
superuser. Supply the normal connecting/migration user separately through the
`butlers.connecting_user` GUC; it must not be the active bootstrap identity.
It is safe to re-run later if the managed schema/role surface expands. Online
entrypoints verify current prerequisite state before side effects, including dev;
they do not invoke bootstrap or demand a blind rerun before every migration. See
[reviewed bootstrap and existing core195 repair](../docs/data_and_storage/reviewed-bootstrap.md).

**Prerequisites:** The PostgreSQL server must have the `pgvector` binary
installed.  The standard `postgres` Docker image does not include it; use
`pgvector/pgvector:pg16` (or later) instead, or install the extension manually.

What it does:

1. Installs required extensions: `pgcrypto`, `uuid-ossp`, `vector` (pgvector),
   and `pg_trgm`.
2. Creates the managed schemas and runtime roles if they do not already exist.
3. Grants each runtime role (`butler_{schema}_rw`, `butler_qa_rw`,
   `connector_writer`) to the connecting user (`POSTGRES_USER`, typically
   `butlers`) so `SET ROLE` works at runtime.
4. Grants database/schema ACLs to runtime roles.
5. Grants schema `USAGE, CREATE` to the migration/runtime user so Alembic can
   create future objects without a second privileged follow-up step.
6. Configures `ALTER DEFAULT PRIVILEGES FOR ROLE <connecting user>` so objects
   created later by Alembic inherit the runtime ACLs immediately.

**Why this is privileged:** Database-level grants, schema ownership/ACLs, and
`ALTER DEFAULT PRIVILEGES FOR ROLE <connecting user>` require a privileged
cluster-superuser bootstrap role. After this script runs once, normal `docker compose` /
Alembic flows can continue using the lower-privilege `butlers` user.

### Usage

```bash
# Typical dev: run as a cluster superuser; grants to 'butlers' (default connecting user)
psql -h localhost -U postgres -d butlers -f scripts/init-db.sql

# Targeting a different connecting user
PGOPTIONS="-c butlers.connecting_user=myappuser" \
    psql -h localhost -U postgres -d butlers -f scripts/init-db.sql
```

The script is idempotent — safe to re-run on an already-provisioned database.

**Note on ordering:**
- Run `init-db.sql` **after** the database and connecting user exist.
- Before manually starting Chronicler on a fresh database, run
  `butlers db prepare-chronicler-memory --dir roster`; it prepares the explicitly configured
  `chronicler_mem` schema using the core and memory chains.
- Then run Alembic migrations: `butlers db migrate` (or `docker compose run migrations`, which runs
  the prerequisite before ordinary migrations).
- You should not need a post-migration privileged grant pass for new objects
  created by the connecting user; re-run the bootstrap only when the managed
  schema/role surface itself changes.

## provision_restore_drill_executor.sh

The managed one-shot provisioner enables the distinct
`restore_drill_executor` login after `init-db.sql` has reserved it and the
restore-drill migration has installed its constrained persistence functions.
It reads the executor password only from the private path named by
`RESTORE_DRILL_EXECUTOR_PASSWORD_FILE`; do not pass that value through shared
database environment variables or tracked configuration. See
[`docs/operations/backup-restore.md`](../docs/operations/backup-restore.md)
for the deployment boundary and rollback rules.

## restore-drill-firewall.sh

`restore-drill-firewall.sh` is the reviewed installation source for the
root-owned fixed runtime wrapper at
`/usr/local/libexec/butlers-restore-drill-firewall`. It accepts only validated
literal project, PostgreSQL IPv4, and port arguments. Its policy default-denies
the relay's external bridge at both Docker's `DOCKER-USER`/`FORWARD` hook and
the bridge-to-host `INPUT` path, allowing only TCP to the configured PostgreSQL
endpoint. The credentialed executor sits on a separate Docker `internal`
network; its configured database host MUST be an untrimmed DNS hostname and is
TLS/SNI identity only (including `verify-full`), resolving there to the
uncredentialed relay. It must not be `localhost` or any numeric IPv4 spelling.
The relay alone uses the separately resolved IPv4, with no shared database
credential. That relay/firewall IPv4 must be canonical dotted-decimal remote
unicast and the port must be canonical ASCII decimal matching `[1-9][0-9]{0,4}`
in `1..65535`: loopback,
unspecified, link-local, multicast, documentation,
and policy-reserved targets are rejected, while RFC1918, CGNAT/tailnet,
and valid public unicast remain supported. Legacy decimal, octal, hexadecimal,
and abbreviated `inet_aton` spellings are rejected before DNS resolution. The
pre-source endpoint-literal grammar supports simple `KEY=value` or
`export KEY=value` with optional leading spaces/tabs; raw RHS whitespace is
rejected before sourcing. Other Bash command forms are outside this pre-source
endpoint-literal grammar; their resulting endpoint values are validated without
trimming or reinterpretation.
The relay admits at most two clients without a queue and closes both relay sides on
its finite connect, idle, or session deadlines. A close has at most one second
to flush before the relay aborts the transport, so a non-reading peer cannot
pin the bounded admission slot.

Use `install_restore_drill_firewall_wrapper.sh` only in a root-controlled
deployment setup to install that immutable target. The checked-in
`restore-drill-firewall.sudoers` template grants a deployment group access only
to two fixed wrapper forms: `--prepare-executor-capability-v1 --project` and
the version-gated `--project --db-host --db-port
--require-executor-capability-v1` apply form. Never grant sudo for the checkout
script, a checkout wildcard, `env`, a shell, or the installer.
Ordinary `scripts/compose.sh` dev launches use only `docker-compose.yml` and do
not infer protected execution from the presence of a secret. The only supported
lifecycle paths that include `docker-compose.restore-drill.yml` to start a
protected service are `scripts/compose.sh --with-restore-drill`,
`scripts/compose.sh --prod`, and `butlers deploy`; the read-only inspection
helper is the sole non-lifecycle exception. Those paths stop, call the root-owned
prepare verb, create the relay and executor with its generation-bound nonce,
attest and fence that exact created topology, and only then start the merged
stack. An older installed wrapper rejects the prepare verb before `create`/`up`.
Returning an opted-in dev project to ordinary `scripts/compose.sh` runs the
base-only `down --remove-orphans` path first, which removes the former relay and
executor rather than leaving them as orphaned protected containers. Continue
passing `--with-restore-drill` on later dev launches to keep them enabled.
The post-fence root marker is boot-, project-, nonce-, executor-container/IP/
gateway-, and relay-alias/IP-bound. The wrapper separately discovers the
created relay/container/network topology while it fences both bridges, so a
same-boot manual down/recreate cannot replay it. A stop/start of that
unchanged, already-fenced container generation is not a new authorization; it
retains the same container, network, marker, and host
policy. It is still not a supported operational path. Any `down`, topology
recreation, or root Docker/firewall intervention requires the canonical
prepare/create/fence sequence again.
A bare `docker compose up` uses `docker-compose.yml` alone and therefore omits
the executor, its internal relay network, its external relay bridge, and its
private secret mount; a direct merged invocation lacks a valid prepared marker
and executor generation, so it fails before reading the secret. `restart:
"no"` also prevents an unfenced daemon/host auto-start. Do not compose the
protected fragment to start services directly.
The wrapper derives both created bridge interfaces and the relay's internal
peer address from the Compose project: its relay egress policy permits only the
configured PostgreSQL endpoint, and its executor bridge policy is
default-denied except for the created relay peer at that same configured port.
An `internal` Docker network limits membership but alone does not deny
bridge-gateway or host traffic; the wrapper's bridge `INPUT` and
`DOCKER-USER` rules provide that boundary.

For read-only status, logs, or rendered configuration that includes the
protected topology, use `scripts/restore-drill-compose-inspect.sh`. It accepts
only `config`, `ps`, and `logs`; it never accepts `up` or another lifecycle
verb, so it cannot replace the prepared-launch sequence. Rendered config is a
read-only inspection artifact, not endpoint validation.

## clear-processes.sh

Kills processes currently listening on the expected local dev ports.

Default ports:
- `POSTGRES_PORT` (default `54320`)
- `FRONTEND_PORT` (default `41173`)
- `DASHBOARD_PORT` (default `41200`)

You can override with `EXPECTED_PORTS` (comma/space separated), for example:

```bash
EXPECTED_PORTS="54320,41173,41200" ./scripts/clear-processes.sh
```

## cleanup_logs.sh

Removes old log files and prunes empty directories under `logs/`.

- Deletes files older than 3 days (default retention)
- Removes empty subdirectories after file cleanup

### Usage

```bash
# Use repository logs/ directory (default)
./scripts/cleanup_logs.sh

# Use a custom logs directory
./scripts/cleanup_logs.sh /path/to/logs
```

Optional environment variable:
- `RETENTION_DAYS` (default: `3`)

## setup_main_ruleset.sh and the merge queue

`setup_main_ruleset.sh` installs the `main-merge-queue` ruleset for
`tzeusy-org/butlers`. The live rule uses squash merges, ALLGREEN grouping, up
to 9 concurrent merge-group builds, and one non-strict required context:
`alls-green`, the fan-in over every CI job, reported by GitHub Actions.
`.github/workflows/merge-queue-sweep.yml` force-cancels runs left behind when
the queue rebuilds its groups.

After review and the PR-head gates are complete, add the PR to the queue:

```bash
gh pr merge "$PR" --repo tzeusy-org/butlers --squash --auto
```

The queue creates a `merge_group` and reruns the whole pipeline against the
exact combined tree it will land. Do not rebase a clean PR merely to refresh it;
rebase only to resolve a real conflict or when review requires it. A queued PR
remains `OPEN` until the queue succeeds, so verify the completed squash merge
before closing source or review Beads:

```bash
gh pr view "$PR" --repo tzeusy-org/butlers --json state,mergedAt
```

The former exact-base merge and between-merges target-health helpers were
deleted when the queue became the sole merge route. Their incident rationale is
preserved in the archived OpenSpec change
`2026-09-05-add-batch-merge-health-gate`.

## Script index

`scripts/` keeps only files that CI, Make, Helm, Compose, a Dockerfile, a git hook, or a
live runbook or spec calls. This table lists every script with the caller that keeps it
alive; `tests/scripts/test_scripts_readme_index.py` fails when a script is added without
a row here. A script whose only caller is a human is named as such, with the document
that tells the human to run it. Add a row in the same change that adds a script, and
delete the script (not just the row) when its last caller goes away.

Read the script's own usage text and the linked runbook before running a command that
changes infrastructure or historical data.

### Quality and review guards

| Script | Caller | Purpose |
| --- | --- | --- |
| [`fact_source_capture_before_control.py`](fact_source_capture_before_control.py) | `.github/workflows/fact-source-capture-before-control.yml` | Runs the fixed fact-source capture BEFORE/AFTER control and validates its closed receipts. |
| [`fact_source_capture_before_observer.py`](fact_source_capture_before_observer.py) | `fact_source_capture_before_control.py` (pytest plugin) | Records bounded lifecycle observations for the fixed control carrier. |
| [`fact_source_capture_before_supervisor.py`](fact_source_capture_before_supervisor.py) | `fact_source_capture_before_control.py::run_owned` | Supervises bounded control children and verifies owned-process cleanup. |
| [`scram_verifier.py`](scram_verifier.py) | `docs/runtime/capability-health.md` (writer login rollout step) | Reads a password on stdin and prints its SCRAM-SHA-256 verifier so the plaintext never reaches psql history or server logs. |
| [`check-no-em-dashes.py`](check-no-em-dashes.py) | `ci.yml`, `make check-em-dashes`, `pre_push.py`, frontend copy lint | Ratchets prohibited em dashes in doctrine and roster prose; frontend copy is enforced separately by ESLint. |
| [`check_duplicate_toplevel_names.py`](check_duplicate_toplevel_names.py) | `ci.yml`, `make check-duplicate-names`, `pre_push.py` | Finds module-level Python definitions that would silently shadow each other after a merge. |
| [`check_retired_surfaces.py`](check_retired_surfaces.py) | `ci.yml` guards, `make lint`, `make check-guards` | Checks retired paths/patterns and deprecated ceilings/expiry declared in [`retired_surfaces.toml`](retired_surfaces.toml). |
| [`check_host_policy_selectors.py`](check_host_policy_selectors.py) | `ci.yml`, `make check-host-policy-selectors`, `make check-guards` | Checks the reviewed static name-selector inventory for unclassified growth, unexplained loss and evidenced host-policy growth; does not certify runtime authority or configurability. |
| [`check_egress_profile_coverage.py`](check_egress_profile_coverage.py) | `ci.yml`, `make check-egress-profile-coverage`, `make check-guards` | Checks reviewed endpoint declarations, dynamic resolver identities and vendor input bindings against workload profiles; denied functionality gaps remain explicit. |
| [`verify_qa_isolation.py`](verify_qa_isolation.py) | operator (`render` offline; `run` against a `-dev` namespace) | Applies the QA investigator probe Job, a canary-publisher pod and one-hardening-removed inverse controls as the launcher service account, and emits a content-blind pass/RED/PASS receipt. |
| [`check_for_update_joins.py`](check_for_update_joins.py) | `make check-for-update-joins`, `pre_push.py` | Statically rejects `FOR UPDATE` on nullable outer-join sides. |
| [`check_owner_emails.py`](check_owner_emails.py) | `ci.yml`, Make, `pre_push.py` | Fails when a tracked file contains a blocked deployment-owner email address. |
| [`check_doc_phrase_pins.py`](check_doc_phrase_pins.py) | `make lint`, CI guards | Checks required and forbidden exact wording in the shared [Markdown pin table](doc_phrase_pins.toml). |
| [`check_requirement_trace_lines.py`](check_requirement_trace_lines.py) | `ci.yml`, `make check-requirement-trace` | Requires ID, Source and Scope lines on ADDED/MODIFIED requirement blocks; today's debt is frozen in `requirement-trace-baseline.json`. |
| `tests/contracts/test_requirement_citations.py` | CI unit/guards, `make check-requirement-citations`, `pre_push.py` | Resolves qualified test citations from canonical specs or complete retained ADDED/MODIFIED requirements. |
| [`check_pyright_baseline.py`](check_pyright_baseline.py) | `pyright_runtime.py`, `make typecheck` | Strict diagnostic JSON and shrinking error-Counter comparison. |
| [`check_test_db_fixtures.py`](check_test_db_fixtures.py) | `tests/scripts/test_check_test_db_fixtures.py` (unit lane) | Ratchet against per-file `pool`/`migrated_db_url` fixtures and hand-written `CREATE TABLE` in tests (`test-db-fixtures-baseline.json`). |
| [`check_test_kit_copies.py`](check_test_kit_copies.py) | `tests/scripts/test_check_test_kit_copies.py` (unit lane) | Ratchet against per-file copies of the `src/butlers/testing/` kit (`_make_row`, `_FakePool`, `_load_migration`, ...) frozen in `test-kit-copies-baseline.json`. |
| [`check_test_boot_patches.py`](check_test_boot_patches.py) | `tests/scripts/test_check_test_boot_patches.py` (unit lane) | Ratchet against patched daemon boots in tests (`patch("butlers.lifecycle.X")`, `patch.object(ButlerDaemon, "_x")`); per-file counts frozen in `test-boot-patches-baseline.json`. Boot with `booted_daemon` or call the phase on `tool_host`. |
| [`export_openapi.py`](export_openapi.py) | `npm --prefix frontend run generate:api`, `npm --prefix frontend run check:api` | Exports the declared dashboard OpenAPI schema without starting FastAPI. Run `uv sync --locked --dev` and `npm --prefix frontend ci` first. The generated TypeScript reference lives under `docs/api_and_protocols/generated/`. |
| [`extract-frontend-copy.py`](extract-frontend-copy.py) | Manual, on demand | Writes the bounded frontend copy report to stdout and diagnostics to stderr; redirect to ignored `.tmp/` for a local copy. |
| [`frontend_guards.py`](frontend_guards.py) | Make, `pre_push.py` | Runs the frontend guard steps locally in the order CI runs them. |
| [`lint_tools.py`](lint_tools.py) | `make install-lint-tools`, `make lint`, CI | Installs pinned gitleaks and actionlint, scans source and workflows, and self-tests the detectors and allowances. |
| [`lint_backlog_graph.py`](lint_backlog_graph.py) | Make | Reports dispatch-blocking Beads graph states without changing any bead. |
| [`lint_decision_beads.py`](lint_decision_beads.py) | Local Make/CLI | Validates the structured decision-bead convention. |
| [`pre_push.py`](pre_push.py) | `.githooks/*`, Make | Local gate that runs the guards before a commit or push. |
| [`pre_push_sandbox.py`](pre_push_sandbox.py) | `pre_push.py` | Denies network and database socket operations before a read-only guard starts (Linux). |
| [`pytest_gate.py`](pytest_gate.py) | Make quality-gate recipes, watchdog profile | Records a positive pytest completion receipt and classifies it as PASS, FAILED, or UNKNOWN. |
| [`reap_orphaned_testcontainers.py`](reap_orphaned_testcontainers.py) | root `conftest.py` | Reports Docker testcontainers left behind by dead pytest runs; `--reap` only after reviewing the candidates. |
| [`session_link_guard.py`](session_link_guard.py) | `ci.yml`, Make, `pre_push.py`, `combine_review_comment_sources.py` | Scans PR metadata, commit ranges and review comments for prohibited tool-session links. |

### CI plumbing

These are called by workflows, composite actions, or each other. They are not
maintainer entry points. Retiring the orchestration among them belongs to the CI
pipeline beads (`bu-29wkwj.2`, `bu-29wkwj.3`), not to this index.

| Script | Caller | Purpose |
| --- | --- | --- |
| [`check_ci_coverage.py`](check_ci_coverage.py) | `nightly.yml` | Binds and validates the complete same-run coverage population before reporting. |
| [`nightly_disk_watchdog.py`](nightly_disk_watchdog.py) | `nightly.yml` (`exact-image-sandbox`) | Samples root-disk headroom beside the image producer; below the floor it snapshots disk use to `/mnt` and stops the producer so the evidence steps still run. |
| [`ci_group_count.py`](ci_group_count.py) | `ci_lanes.py` (pytest plugin) | Records each backend group's actual collection count and test durations. |
| [`ci_hang_evidence.py`](ci_hang_evidence.py) | `ci_lanes.py` (pytest plugin) | Lets the lane runner dump every pytest process's stacks when a group hangs, and records each worker's last-started test. |
| [`ci_lanes.py`](ci_lanes.py) | `ci.yml`, `nightly.yml` | Runs pytest-split backend groups, reconciles their counts against fresh collection, and merges measured durations. |
| [`ci_latency.py`](ci_latency.py) | `ci-latency.yml` | Bounded, read-only Actions timestamp report; never a required merge gate. |
| [`ci_sweep_stale_merge_groups.py`](ci_sweep_stale_merge_groups.py) | `merge-queue-sweep.yml` | Force-cancels merge-group CI runs whose queue ref is gone, so rebuilt groups don't starve live ones. |
| [`ci_smoke.py`](ci_smoke.py) | `ci.yml` (`smoke` job) | Runs the dedicated smoke tier and writes its release evidence. |
| [`pyright_runtime.py`](pyright_runtime.py) | `make typecheck`, `make prepare-typecheck`, `make update-type-baseline` | Pinned offline checker supervision, immutable-public bootstrap and atomic baseline shrink. |
| [`ci_environment.py`](ci_environment.py) | `ci.yml`, `ci-python-environment` action, watchdog workflow | Advisory CI environment cache with mandatory frozen repair on every restore. |
| [`ci_test_images.py`](ci_test_images.py) | root `conftest.py`, `test_owner_auth_browser.py`, the PG17 client-container integration tests | Preloads the test container images by public immutable content, without credentials. |
| [`ci_vitest.py`](ci_vitest.py) | `ci.yml` | Executes the locked Vitest shards and retains actual-item evidence. |
| [`ci_vitest_reporter.mjs`](ci_vitest_reporter.mjs) | `ci_vitest.py` | Vitest reporter. |
| [`combine_review_comment_sources.py`](combine_review_comment_sources.py) | `ci.yml` | Flattens raw GitHub review-comment dumps into the session-link guard's input shape. |
| [`fetch_pr_metadata.py`](fetch_pr_metadata.py) | `ci.yml` | Producer of validated PR title/body guard inputs. |
| [`install_ci_uv.py`](install_ci_uv.py) | `ci.yml`, `nightly.yml`, `ci-python-environment` action, watchdog workflow | Installs the pinned `uv` in CI. |
| [`session_host_ci.py`](session_host_ci.py) | `ci.yml`, `session-host-causal.yml`, `session_host_causal_probe.py` | Owns the pinned native-session CI profile lifecycle and bounded readiness checks. |
| [`session_host_causal_probe.py`](session_host_causal_probe.py) | `session-host-causal.yml` | Runs the fixed-source disposable-VM A/B/A experiment and emits closed evidence; uncertain settlement quarantines the policy. |
| [`session_host_probe_adapter.py`](session_host_probe_adapter.py) | `session_host_causal_probe.py` (pytest plugin) | Records test-only native launch and post-finally settlement receipts for the single causal node. |
| [`summarize_junit_durations.py`](summarize_junit_durations.py) | `ci.yml`, `nightly.yml` | Summarizes JUnit durations for the weight pipeline. |
| [`ci_branch_hygiene.py`](ci_branch_hygiene.py) | the live runbook [stale branch hygiene](../docs/operations/stale-branch-hygiene.md) (human) | Inventories, plans and verifies recovery for stale remote branches. Kept: `AGENTS.md` points agents at the runbook. |
| [`test_owner_auth_browser.py`](test_owner_auth_browser.py) | `frontend/tests/owner-auth/README.md` (human), `ci_test_images.py` | Native HTTPS owner-auth evidence against a disposable PostgreSQL instance. |

### Development, release and runtime

| Script | Caller | Purpose |
| --- | --- | --- |
| [`runtime_clis/fetch_uv_toolchain.py`](runtime_clis/fetch_uv_toolchain.py) | `Dockerfile.python-artifacts` | Acquires and closes the exact official uv wheel as data; retains full payload and content-bound provenance without installing or executing it. |
| [`runtime_clis/produce_python_artifacts.py`](runtime_clis/produce_python_artifacts.py) | `Dockerfile.python-artifacts`; [Python artifact caller recipe](../deploy/runtime-clis/python-artifacts/README.md) | Snapshots tracked package inputs, prepares a public nonfinal seed, and atomically publishes contexts after four independent network-disabled profile checks. |
| [`runtime_clis/produce_codex_artifacts.py`](runtime_clis/produce_codex_artifacts.py) | `Dockerfile.codex-artifacts`; [Codex artifact recipe](../deploy/runtime-clis/codex/README.md) | Seeds complete locked public source and compiler inputs, then builds the original release under a network-disabled fixed-path builder and publishes content-bound artifacts. |
| [`runtime_clis/produce_npm_artifact.py`](runtime_clis/produce_npm_artifact.py) | `Dockerfile.npm-artifacts`; [SDK artifact recipe](../deploy/runtime-clis/npm-artifacts/README.md) | Retains complete original SDK install and pack hooks, then publishes only declared package bytes from a fixed-path network-disabled builder. |
| [`runtime_clis/produce_toolchain_components.py`](runtime_clis/produce_toolchain_components.py) | `Dockerfile.toolchain-artifacts`; [Node and uv artifact recipe](../deploy/runtime-clis/toolchain-artifacts/README.md) | Produces and verifies complete pinned Node/uv data components, original archives and normalized provenance without executing tool binaries. |
| [`runtime_clis/produce_native_packages.py`](runtime_clis/produce_native_packages.py) | `Dockerfile.native-package-artifacts`; [native package artifact recipe](../deploy/runtime-clis/native-package-artifacts/README.md) | Retains complete official Claude/Codex target packages, executes the original Claude install hook without a route, and assembles only the pinned replacement Codex main. |
| [`runtime_clis/produce_opencode_component.py`](runtime_clis/produce_opencode_component.py) | `Dockerfile.opencode-artifacts`; [complete OpenCode component recipe](../deploy/runtime-clis/opencode/component-producer.md) | Repeats the full stock workspace/UI/native build without a route and assembles the original installed package with its complete default-plugin graph. |
| [`runtime_clis/produce_image_contexts.py`](runtime_clis/produce_image_contexts.py) | Nightly exact-image sandbox; [complete image-context recipe](../deploy/runtime-clis/image-contexts.md) | Runs every public producer in dependency order and atomically closes all six runtime components plus Python/Go contexts against committed identities; requires Docker and performs no deployment. |
| [`runtime_clis/build_image_chain.py`](runtime_clis/build_image_chain.py) | Nightly exact-image sandbox; [immutable local image chain](../deploy/runtime-clis/image-contexts.md#immutable-local-base-and-application-chain) | Verifies matching closed contexts, builds a real digest-addressed base in an owned loopback registry, then loads all four Python-profile/application targets and removes only its registry; never deploys or publishes externally. |
| [`runtime_clis/produce_gemini_component.py`](runtime_clis/produce_gemini_component.py) | `Dockerfile.gemini-artifacts`; [complete Gemini component recipe](../deploy/runtime-clis/gemini/component-producer.md) | Repeats the complete patched workspace install/build offline with independently reproduced SDK inputs, retaining its full graph and generated assets. |
| [`runtime_clis/produce_default_plugin_artifact.py`](runtime_clis/produce_default_plugin_artifact.py) | `Dockerfile.default-plugin-artifacts`; [complete default-plugin seed recipe](../deploy/runtime-clis/default-plugin-artifacts/README.md) | Repeats ordinary offline npm lifecycle installation, retains all 141 locked packages and original platform data, and requires all nineteen plugin/SDK imports before publishing the existing eight-field seed. |
| [`compose.sh`](compose.sh) | developers, `butlers deploy`, Dockerfile, Helm values | Supported Compose launcher for the local stack and protected restore-drill variants. |
| [`base-image-input-fingerprint.sh`](base-image-input-fingerprint.sh) | `compose.sh`, `k8s/build-push.sh`, `nightly.yml` | Fingerprints the base image build inputs. |
| [`generate_runtime_cli_sandbox_manifest.py`](generate_runtime_cli_sandbox_manifest.py) | `Dockerfile.base`, `compose.sh`, `k8s/build-push.sh`, `nightly.yml` | Generates the runtime CLI sandbox input manifest. |
| [`export_runtime_image_closure.py`](export_runtime_image_closure.py) | `nightly.yml` exact-image builder | Exports bounded allowlisted installed files and original metadata without executing a runtime; verifies exact artifact bytes and provenance. |
| [`render_connector_catalog.py`](render_connector_catalog.py) | developers; `tests/contracts/test_connector_catalog.py::test_generated_recovery_projection_matches_catalog_and_refuses_stale_output` | Regenerates the public connector recovery projection with `python3 scripts/render_connector_catalog.py`; `--check` refuses stale generated TypeScript. |
| [`runtime_cli_sandbox_init.c`](runtime_cli_sandbox_init.c) | `Dockerfile.base` | Source of the sandbox init binary. |
| [`dev_entrypoint.sh`](dev_entrypoint.sh) | `docker-compose.yml`, Helm templates | Container entrypoint for dev services. |
| [`dashboard_proxy_peer.py`](dashboard_proxy_peer.py) | `compose.sh` | Measures the host-published API's TCP peer for the dashboard-proxy readiness check. |
| [`oauth_gate.py`](oauth_gate.py) | `docker-compose.yml`, Helm helpers | Polls the database for a Google refresh token and exits 0 when found. |
| [`wait_for_butler_routes.py`](wait_for_butler_routes.py) | Helm Google Health connector init container | Waits within finite deadlines for the expected daemon identity and literal route acceptance; never recovers old events. |
| [`connector_metrics_proxy.py`](connector_metrics_proxy.py) | Helm `metrics-proxy` sidecar of connectors with a `healthPort` | Republishes only `GET /metrics` from the connector's loopback health server on the pod network for cluster scraping. |
| [`site-env.sh`](site-env.sh) | `.envrc`, `k8s/*.sh` | Loads site-specific environment. |
| [`k8s/`](k8s/) | developers, `make` and Helm flows | Build, push and deploy helpers for the dev cluster. |
| [`setup_worktree.sh`](setup_worktree.sh) | developers (`AGENTS.md`) | Prepares a newly created worktree with its machine-local pointers and cache links. |
| [`setup_main_ruleset.sh`](setup_main_ruleset.sh) | maintainers (`AGENTS.md`) | Installs the `main-merge-queue` ruleset; see the merge queue section above. |
| [`bump_version.py`](bump_version.py) | Make | Updates the project version in `pyproject.toml` during release preparation. |
| [`release_tag.py`](release_tag.py) | Make | Creates the annotated tag for the current version locally; pushing stays a separate action. |
| [`egress-firewall.sh`](egress-firewall.sh) | `compose.sh`, `docker-compose.yml` | Applies or removes the host Docker egress policy; needs host-administrator authority. |
| [`staging.py`](staging.py) | developers (human only) | Holds an E2E ecosystem open for interactive load testing. |
| [`clear-processes.sh`](clear-processes.sh) | developers (human only) | Kills processes on the expected local dev ports. |
| [`cleanup_logs.sh`](cleanup_logs.sh) | developers (human only) | Removes old log files under `logs/`. |

### Database, backup and restore

| Script | Caller | Purpose |
| --- | --- | --- |
| [`init-db.sql`](init-db.sql) | `docker-compose.yml`, operators, migrations tests | Privileged bootstrap run before the first migration. |
| [`pg_restore.sh`](pg_restore.sh) | operators; `pg_verify_restore.sh` | Restores a PostgreSQL backup into the restore-drill target. |
| [`pg_verify_restore.sh`](pg_verify_restore.sh) | `pg_restore.sh` flow | Verifies schema and data integrity in a restored database. |
| [`provision_restore_drill_executor.sh`](provision_restore_drill_executor.sh) | operators, per [backup and restore](../docs/operations/backup-restore.md) | Enables the `restore_drill_executor` login. |
| [`restore-drill-firewall.sh`](restore-drill-firewall.sh) | `docker-compose.yml`, `install_restore_drill_firewall_wrapper.sh` | Reviewed source for the root-owned firewall wrapper. |
| [`restore-drill-firewall.sudoers`](restore-drill-firewall.sudoers) | root-controlled deployment setup | Sudoers template for the two fixed wrapper forms. |
| [`install_restore_drill_firewall_wrapper.sh`](install_restore_drill_firewall_wrapper.sh) | root-controlled deployment setup, `core/deploy.py` | Installs the immutable wrapper target. |
| [`restore-drill-compose-inspect.sh`](restore-drill-compose-inspect.sh) | operators | Read-only `config`, `ps` and `logs` for the protected topology. |
| [`restore_drill_tcp_proxy.py`](restore_drill_tcp_proxy.py) | `docker-compose.restore-drill.yml` | Uncredentialed TCP relay for the restore-drill executor's internal network. |

### Operator repairs kept on purpose

These change historical state. Each is named by a live runbook, spec, or active change,
which is why it survives the deletion of the other one-shot repairs. Review its selection
criteria and dry-run controls before applying it to a database.

| Script | Caller | Why it stays |
| --- | --- | --- |
| [`backfill_fleet_cases.py`](backfill_fleet_cases.py) | operators, per `REQ-fleet-case-file-011` in the [fleet-case-file spec](../openspec/specs/fleet-case-file/spec.md) | Previews or backfills resolved owner-condition episodes as closed historical cases using the Switchboard writer role; never scheduled. |
| [`location_retention_smoke.py`](location_retention_smoke.py) | operators, per [OwnTracks privacy note](../docs/connectors/owntracks.md#privacy-note) (DSN on stdin) | Read-only, count-only check of raw OwnTracks expiry: policy switch, hourly run, grants by state; exits non-zero on a problem. |
| [`owntracks_inbox_recovery.py`](owntracks_inbox_recovery.py) | operators, after the owner's retention and archive decisions (DSN on stdin) | Dry-run only, count-only report of OwnTracks fixes that survive only in `switchboard.message_inbox` and what a copy could recover; it has no apply mode and prints no keys or coordinates. |
| [`memory_authority_demotion.py`](memory_authority_demotion.py) | operators, per the [authority demotion runbook](../docs/operations/memory-authority-demotion.md), after separate operational authorization | Classifies one memory schema against an evidence manifest (default read-only dry run); an exact owner-approved apply demotes laundered owner-authority rows to `mixed` with receipts. |
| [`migrate_blobs_to_s3.py`](migrate_blobs_to_s3.py) | operators, per the `s3-blob-storage` spec and RFC 0016 | Moves scoped local attachment blobs to the S3-compatible backend. |
| [`qa_intake.py`](qa_intake.py) | coordinator cycle (`beads-orchestration`); [coordinator guardrails](../docs/operations/coordinator-guardrails.md) | Reads the structure-only QA handoff ConfigMap outbox, refuses stale/incomplete/invalid documents (exit 2), verifies call sites against the repo, dedupes open `qa-handoff` beads, and plans or applies (`--apply --actor`) dispatch-ready `bd create` commands. |
| [`qa_prerequisite_watchdog.py`](qa_prerequisite_watchdog.py) | coordinator lanes and `deploy/qa-watchdog/butlers-qa-prerequisite-watchdog.{service,timer}`; [runbook](../docs/operations/qa-remediation-liveness.md) | Reports QA prerequisite beads blocked or unowned past a window (`unknown` on unreadable export); dry-run by default, with explicit `--apply` filing idempotent `bd note --actor` stall notes. |
| [`qa_reconcile_publications.py`](qa_reconcile_publications.py) | operators, with `bws run -- ...` supplying the GitHub token | Runs one read-only sweep of held QA publication operations against a fixed repository and prints a content-free JSON report. |
| [`recover_chronicler_day_close_cache.py`](recover_chronicler_day_close_cache.py) | operators, per [`chronicler-day-close-recovery.md`](../docs/operations/chronicler-day-close-recovery.md), after separate operational authorization | Plans bounded day-close cache recovery; applying the reviewed plan requires separate authorization. |
| [`repair_attention_ledger_metadata.py`](repair_attention_ledger_metadata.py) | operators, per [metadata repair](../docs/operations/attention-ledger-metadata-repair.md), after separate live allocation | Plans exact bounded UUID selections; owner-approved apply repairs one encoded object layer with CAS and committed readback. |
| [`retention_drain.py`](retention_drain.py) | operators, per [controlled retention](../docs/operations/controlled-retention-drain.md) | One authorized fixed-cutoff Switchboard READ ONLY inventory; no live-delete CLI. |
| [`reconcile_whatsapp_entities.py`](reconcile_whatsapp_entities.py) | operators, per the active `repair-whatsapp-identity-reconciliation` change (tasks 6.3 and 6.4) | Content-blind WhatsApp entity reconciliation pass. Delete when that change archives. |
| [`scrub_filtered_event_previews.py`](scrub_filtered_event_previews.py) | operators, per [connectors overview](../docs/connectors/overview.md) | Scrubs preview text from filtered-event buffers; imported by two connector tests. |

## Retired and deprecated surfaces

Add a `[[surface]]` row to [`retired_surfaces.toml`](retired_surfaces.toml) when a
path or source pattern must stay gone. Every row needs `id`, `kind` (`path` or
`pattern`), `state` (`retired` or `deprecated`), `pattern`, `scope`, `bead` (the
owning retirement issue), and `survivor` (the live replacement or executing check).
Run `python3 scripts/check_retired_surfaces.py`; `make lint` and the CI guards job
run the same check. Each entry reports scanned, matched and allowed counts;
violations exit 1 with `file:line`, entry id, bead and survivor.

`scope` is a nonempty list of repository-relative Git pathspecs. Pattern entries
read the whole UTF-8 text of tracked files, so regex whitespace can span lines.
Optional `suffixes` restrict extensions and `exclude_parts` excludes directory
components. Read/decode errors and zero selected files fail rather than skip.
Path entries match a repository-relative filesystem glob, including untracked
files and directories; their tracked scope still must be nonempty.

`allow = [{path = "exact/path.py", line_contains = "specific exception"}]`
exempts a pattern hit only when both its path and starting line match. The
Contacts entry preserves the old case-sensitive uppercase SQL pattern, `.py`/`.sql`
scope under `src/butlers` and `roster`, migration/test/cache exclusions, and the
single briefing comment containing `no JOIN contacts`. Lowercase prose, live
`contacts_source_links`/`contacts_sync_state` names and `contact_id` columns remain
outside that pattern. The secrets-only resolution restriction stays in its
own retained Contacts tests; Messenger's live FastMCP/adapter tests also remain.

Retired entries require zero unallowed hits. Deprecated entries also require an
explicit nonnegative integer `ceiling` and `expires = YYYY-MM-DD` (a TOML date).
They fail above the ceiling or after the expiry date, using the host's current
date; the date itself remains valid. `--tighten` first checks every entry, then
lowers deprecated ceilings to observed counts without raising any ceiling or
changing expiry, comments or other fields. Use standalone `[[surface]]` headers
and decimal `ceiling` assignments for this mode. A failure leaves the registry
untouched. Independent reductions remain valid when their combined source fits
the smaller ceiling; resolve a ceiling conflict by retaining that smaller value.

The scanner migration in bu-ly3lv5.13 follows current REQ-testing-053: the October
manifest mechanism was retired by bu-lm2b4v, and test removal is reviewed using
the PR's measured `Tests:` delta and executing survivors. The registry guards
production surfaces and does not authorize or reject test deletion. Rollback
removes its lint/CI invocation and fan-in entry; registry data is otherwise inert.

## ci_branch_hygiene.py and fetch_pr_metadata.py

`uv run --no-sync python scripts/ci_branch_hygiene.py` inventories, plans,
independently bundles/verifies recovery, and observes complete CI push windows.
Live apply/remote restoration/setting reversal require explicit execution and
an exact separately approved manifest; default calls cannot mutate remote state.
See [the operational procedure](../docs/operations/stale-branch-hygiene.md).

`fetch_pr_metadata.py` is the mandatory guard producer for validated current
fixed-PR title/body. It writes runner-temp inputs and digests privately, removes
stale title/body/digest-receipt outputs before reading and on completed failure,
and emits only categorical diagnostics. Subprocess failures receive at most three
30-second attempts with 2/5-second backoffs under one 97-second monotonic budget;
a successful response is validated once, and invalid JSON/identity or local I/O
errors never retry or use cached metadata. The workflow independently uses GNU
`timeout` (TERM at 100 seconds, KILL after 3 more) and its surviving step shell
attempts cleanup of all three outputs on nonzero exit. This nominal 103-second envelope
is not measured CI latency or a cleanup guarantee under runner/kernel loss;
incomplete execution remains UNKNOWN/non-pass. The GNU-dependent group control
fails closed on unsupported timeout implementations. The scanner's
`--redact-findings` CLI mode retains detection and omits matched text; its private
formatter and JSON interfaces remain available for existing consumers.
