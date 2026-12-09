# Deployment Hardening

## Purpose

Defines runtime role enforcement and truthful infrastructure diagnostics. Runtime role isolation is unconditional; infrastructure configuration does not select a different database authority boundary.

## Requirements

### Requirement: Environment-Independent Runtime Isolation

Every butler runtime pool SHALL establish its designated runtime role before serving queries, regardless of deployment environment. No profile or opt-out flag SHALL permit shared-user runtime continuation. Infrastructure credential and anonymous-metrics diagnostics SHALL remain independent observations of configured services; they SHALL NOT attest fleet-wide runtime security or alter dashboard DatabaseManager authority. Existing network isolation, explicit service selection, runtime-probe controls and deployment approvals SHALL remain unchanged.

ID: REQ-deployment-hardening-011
Source: about/legends-and-lore/rfcs/0006-database-schema-and-isolation.md; about/heart-and-soul/security.md
Scope: v1-mandatory

#### Scenario: Environment does not waive runtime role enforcement
- **WHEN** the designated runtime role is missing, unconfigured for a butler schema, unverifiable or cannot be assumed
- **THEN** startup or acquisition refuses in every environment
- **AND** no deployment profile disables the boundary

### Requirement: Infrastructure Credentials Via Secret Indirection

Infrastructure service credentials SHALL be sourced
from environment or secret indirection (e.g. `env_file`, host-provided
environment variables, or the credential store), and SHALL NOT be hardcoded as
well-known default values in committed service configuration. This SHALL cover at
minimum the MinIO root user/password and the Grafana admin user/password, and
SHALL apply equally to service definitions and to any bootstrap/setup step that
re-uses the same credentials (e.g. the MinIO `mc alias` setup step).

This requirement reinforces `security.md` "Deployment Security" principle 4
("No secrets in compose files. Infrastructure bootstrap vars only.").

#### Scenario: MinIO credentials are not hardcoded defaults
- **WHEN** the deployment configures the MinIO service and its setup step
- **THEN** the root user and password are resolved from secret indirection and are
  not the literal well-known values `minioadmin`/`minioadmin` in any committed
  compose file

#### Scenario: Grafana admin credentials are not hardcoded defaults
- **WHEN** the deployment configures the Grafana service
- **THEN** the admin user and password are resolved from secret indirection and are
  not the literal well-known values `admin`/`admin` in committed service configuration

### Requirement: Known-Default Credential Detection

The deployment SHALL detect when an infrastructure service is configured
with a known-default credential value (specifically the values `minioadmin` or
`admin`) and SHALL fail startup or emit a loud, persistent warning identifying the
offending service and credential. Detection SHALL NOT depend on a runtime role-enforcement opt-out.

#### Scenario: Startup refuses known-default credentials in configured services
- **WHEN** the deployment is started and a MinIO or Grafana credential
  resolves to a known-default value (`minioadmin` or `admin`)
- **THEN** the deployment fails to start, or emits a loud warning that names the
  affected service and credential key, without disclosing credential values

#### Scenario: Non-default credentials pass detection
- **WHEN** the deployment is started and all infrastructure credentials
  resolve to values other than the known defaults
- **THEN** the default-credential detection passes without warning and startup
  proceeds

### Requirement: Anonymous Metrics Access Requires Explicit Configuration

Anonymous Grafana access SHALL default to disabled. A retained local Compose operator MAY explicitly configure anonymous viewing through `GF_AUTH_ANONYMOUS_ENABLED`; enabled access SHALL be reported by the configuration diagnostic without a profile exemption. This SHALL NOT change the live Kubernetes LGTM access policy.

ID: REQ-deployment-hardening-012
Source: docs/operations/grafana-monitoring.md; docs/operations/deployment-posture.md
Scope: v1-mandatory

#### Scenario: Anonymous viewer disabled in configured services
- **WHEN** anonymous viewing is not explicitly enabled
- **THEN** Grafana anonymous authentication is disabled and the metrics surface
  requires authentication

#### Scenario: Anonymous viewer explicitly configured locally
- **WHEN** the local operator explicitly enables anonymous Grafana viewing
- **THEN** anonymous Grafana viewer access MAY be enabled for that session

### Requirement: Degraded-Safety Indicator For Insecure Defaults

The deployment SHALL surface, via its metrics/dashboard surface, when it is
running with known-insecure infrastructure defaults (e.g. a detected
known-default credential or anonymous metrics access enabled in this process configuration). The
indicator SHALL be observable without inspecting raw configuration, so the owner
can tell at a glance that the running stack is in a degraded-safety state.

The dashboard authentication indicator and dev-secret export fallback are owned
by the separate `harden-secrets-and-dashboard-honesty` change and are not
re-specified here; this indicator is limited to the infrastructure-default
posture signal.

#### Scenario: Indicator reflects insecure defaults
- **WHEN** the deployment is running with a known-default credential still in
  effect or anonymous metrics access enabled in this process configuration
- **THEN** the metrics/dashboard surface exposes a degraded-safety indicator
  identifying that an insecure default is active

#### Scenario: Infrastructure observations clear independently
- **WHEN** the configured credentials are non-default and anonymous metrics access is disabled
- **THEN** the infrastructure-default indicators clear
- **AND** this does not attest fleet security or alter runtime role enforcement

### Requirement: Unconditional DB-Role Enforcement

Butler runtime role verification and assumption failures SHALL fail closed in every environment. Missing or unreadable roles and missing role configuration for a butler schema SHALL refuse startup or acquisition before queries can use the connecting identity. Every acquire SHALL re-establish the designated role; revoked membership SHALL refuse. Owned partial resources SHALL be closed and errors SHALL retain causal identity without disclosing private connection values. No development or deployment setting SHALL waive this boundary. Dashboard pools, connector pools and role/login/grant provisioning remain separate authority boundaries. Supported online migration/startup requests SHALL independently satisfy REQ-database-security-011 and SHALL NOT self-bootstrap or acquire recovery authority.

ID: REQ-deployment-hardening-010
Source: about/heart-and-soul/security.md (Schema Isolation); bu-wws1eq recorded owner decision (2026-10-21); REQ-database-security-011
Scope: v1-mandatory

#### Scenario: Missing role fails closed in every environment
- **WHEN** a butler runtime role is missing, unconfigured for its schema, unverifiable or cannot be assumed
- **THEN** startup or the affected acquisition refuses before a usable runtime connection is returned
- **AND** no infrastructure configuration permits shared-user continuation

#### Scenario: Infrastructure diagnostic does not attest database isolation
- **WHEN** configured infrastructure defaults or anonymous metrics access are reported
- **THEN** the diagnostic reports those facts independently of runtime role establishment
- **AND** no secure fleet claim or dashboard pool authority is inferred

### Requirement: Backup And Restore Verification Path

An always-on personal-data deployment SHALL have a documented, executable
backup-and-restore path for the PostgreSQL data plane, and that path SHALL be
verifiable (a restore drill that proves a backup can be restored to a working
state). This is shipped: `deploy/backup/pg_dump.sh` produces timestamped dumps,
`scripts/pg_restore.sh` restores to a scratch database, and
`scripts/pg_verify_restore.sh` runs the verification drill (schema, table, and
row-count checks), all documented in `docs/operations/backup-restore.md`. Restore
verification protects the owner's irreplaceable personal data against corruption
or accidental loss.

A produced backup SHALL be a stated coverage claim, not merely a zero exit
status. The backup SHALL cover the application data plane. Objects it omits
SHALL be limited to the trusted-bootstrap control plane — objects that the
cluster-superuser bootstrap reconstructs and that a dump could not correctly
restore, because the restoring login is not a member of their fenced owner role.
Every omission SHALL be documented with its cost in
`docs/operations/backup-restore.md`.

The omission set SHALL be verified in both directions against a real
bootstrapped database: an object the dump identity cannot read but the backup
does not omit SHALL fail verification (it would abort the run and publish no
file), and an object the dump identity can read but the backup omits SHALL fail
verification (it would silently narrow the backup). The dump SHALL NOT be made
to succeed by widening the dump identity's privileges or by enabling row-level
security during the dump, either of which trades a loud failure for a silent
one.

A backup run that publishes no artifact SHALL say so on its error stream, and an
artifact that is undersized or does not decompress SHALL NOT be published.

#### Scenario: Documented restore drill exists and is verifiable
- **WHEN** an operator follows the documented backup-and-restore procedure
- **THEN** a backup of the PostgreSQL data plane can be produced and restored to a
  working instance, and the procedure includes a verification step proving the
  restored data is intact

#### Scenario: A fenced object is added without a backup decision
- **WHEN** a new object is fenced away from the dump identity and the backup's
  omission set is not updated
- **THEN** verification fails and names the object, rather than the nightly
  backup silently ceasing to produce a file

#### Scenario: The omission set is widened past what is fenced
- **WHEN** the omission set covers an object the dump identity can read
- **THEN** verification fails and names the object, rather than the backup
  silently ceasing to contain it

#### Scenario: A backup run produces no file
- **WHEN** a backup run fails before publishing an artifact
- **THEN** the run exits non-zero and reports the failure on its error stream,
  and the backup directory retains only previously published artifacts

### Requirement: Opt-In Kubernetes Private-Network Egress Allowlist

The Kubernetes chart SHALL provide an opt-in `egressPolicy` that mirrors the compose
egress firewall: private and link-local ranges (10/8, 172.16/12, 192.168/16,
100.64/10, 169.254/16) are denied to pods, explicitly allowlisted CIDRs, DNS and
in-cluster traffic are admitted, and the public internet remains reachable. The
policy SHALL be one NetworkPolicy per release, because NetworkPolicies are additive.
It SHALL be disabled by default, leaving rendered manifests unchanged, and enabling it
SHALL NOT admit any host beyond the compose firewall's allowlist.

#### Scenario: Default render is unchanged
- **WHEN** the chart renders with `egressPolicy.enabled` unset
- **THEN** the rendered manifests are identical to a chart without the option

#### Scenario: Enabled policy excludes private ranges
- **WHEN** the chart renders with `egressPolicy.enabled=true` and an allowlist
- **THEN** exactly one egress policy selects every pod, excludes the five private
  ranges from the public rule, and admits each allowlisted CIDR and DNS

#### Scenario: Missing allowlist refuses
- **WHEN** `egressPolicy.enabled=true` with no allowlist and no explicit opt-out
- **THEN** rendering fails with a message naming `egressPolicy.allowedCidrs`

### Requirement: Declared Per-Workload Egress Profiles

The repository SHALL declare each chart workload's egress in one reviewed file,
`deploy/egress-profiles.toml` (RFC 0038 S7): exact chart peers and ports, site-located
peers whose port the profile owns, and exact public `hostname:port` entries reachable
only through the shared egress gateway on the workload's own gateway port. Egress SHALL
widen only by a reviewed change to that file; no runtime widening path exists. The
parser SHALL refuse IP literals, wildcards, private, cluster and tailnet names, unknown
keys, a gateway port shared by two workloads, and an internal peer that is the gateway
or not a declared workload. The chart's opt-in
`egressProfiles.enabled` SHALL replace the tracker-egress policy with default-deny
egress for every pod plus exactly one allow policy per workload, and SHALL be disabled
by default.

#### Scenario: Every pod has exactly one egress owner
- **WHEN** the chart renders with `egressProfiles.enabled=true`
- **THEN** every pod is selected by the default-deny egress policy and by exactly one
  allow policy, its own workload's, and no tracker-egress policy renders

#### Scenario: A rendered workload without a usable profile refuses
- **WHEN** an enabled workload has no profile, has a held profile, or names a required
  site peer the deployment does not locate
- **THEN** rendering fails naming that workload or site

#### Scenario: Profiles cannot coexist with the open egress rule
- **WHEN** `egressProfiles.enabled=true` and `egressPolicy.enabled=true`
- **THEN** rendering fails, because the additive public rule would stay open

#### Scenario: Direct private and public destinations are denied
- **WHEN** the chart renders with profiles enabled
- **THEN** no pod's egress union admits the tracker, link-local metadata, or any
  private or public address other than its declared site `/32`s, and a workload reaches
  the gateway only on its own port

#### Scenario: Profiles need the tracker addresses
- **WHEN** `egressProfiles.enabled=true` with no `trackerEgress.deniedCidrs`
- **THEN** rendering fails, so no site `/32` can name an unknown tracker address

#### Scenario: Stale rendering fails
- **WHEN** `deploy/egress-profiles.toml` changes without re-rendering
  `deploy/helm/butlers/files/egress-profiles.json`
- **THEN** the profile tests fail and name `make egress-profiles`

### Requirement: Gateway request-aware secure transport

The selected shared gateway SHALL execute explicit HTTPS requests and WSS
handshakes on the profiled workload listener. Both routes SHALL bind the approved
origin hostname/port to outbound Host and verified TLS SNI, validate the entire
public IPv4 resolution set before dialing numeric addresses, and refuse every
300..399 before exposing origin response metadata or content. No CONNECT,
arbitrary upgraded byte stream, direct fallback or model-supplied identity is
permitted. Existing HTTP/SSE behavior SHALL remain unchanged.

#### Scenario: A valid profiled WebSocket retains its logical origin and protocol
- **WHEN** a profiled workload uses the explicit WSS route with a valid GET
  handshake, original key and offered subprotocols
- **THEN** the gateway validates the origin101 Upgrade, Connection, Accept and
  selected subprotocol before exposing101, and relays valid RFC6455 frame bytes
  with masking, fragmentation, UTF-8, control and finite message/byte validation
- **AND** no compression extension is negotiated and no generic TCP route opens

#### Scenario: WebSocket refusals do not expose redirect or invalid handshake content
- **WHEN** the origin returns any300..399, an invalid101, or an unoffered
  subprotocol or extension
- **THEN** the gateway refuses before exposing101, Location or origin content
  and never dials a redirect destination

#### Scenario: WebSocket lifetime retains bounded cleanup and admission
- **WHEN** either side closes, cancels, sends an invalid frame, or exceeds an
  inactivity, total-time, message or byte limit
- **THEN** both directions and owned writers settle before admission releases,
  with finite close time and content-free audit causes
- **AND** activity in either direction keeps a healthy quiet reader alive,
  payload reads stay bounded, and no HTTP error is injected after101

#### Scenario: Ordinary provider responses retain authentication and retry semantics
- **WHEN** an origin returns a valid non101, nonredirect response to a WebSocket
  handshake, including an authentication error or rate limit
- **THEN** the gateway preserves its status, application headers and bounded
  streaming body through the HTTP response path without exposing101

### Requirement: Private History Enters The Backup Only Through Fixed Export Identities

The full application-data backup SHALL include the complete DND history (every
mutation receipt including expired and superseded rows, the generation guard, and the
`signal_type = 'dnd'` rows of `user_context`) and all
ten perception relations of the perception registry. Their rows SHALL be captured in
the same exported snapshot as the ordinary dump, through fixed `SECURITY DEFINER`
functions owned by the relations' fenced owner and executable only by dedicated
`NOLOGIN` backup roles. The dump identity SHALL gain no grant, role membership or
EXECUTE for this path, the owner roles' no-membership fences SHALL remain, and
runtime grants and forced owner-only row security SHALL be unchanged.

This implementation ships an inactive prerequisite, not completed full-backup
coverage. An artifact omitting these populations SHALL NOT be certified as satisfying
this requirement. The current dark path reports its omission on the error stream;
once an export identity is configured, any export or proof failure SHALL refuse
publication. Provisioning a login, delivering a credential, deployment and
restore execution are owner activation steps, not effects of this requirement.

Restore SHALL reproduce the exact captured rows into a fresh target, SHALL refuse a
target that already holds the history, and SHALL NOT reseed counters or replay
mutations. The backup artifact SHALL be understood to hold this private history, including
rows already expired or superseded in the live database, for up to the configured
backup retention (default 14 days) beyond their live expiry.

Any relation registered as a perception relation SHALL be covered by the export
manifest; a registered relation that exists without an exporter SHALL fail the
manifest guard test rather than be silently omitted.

ID: REQ-deployment-hardening-014
Source: owner decision perception-backup-boundary = A (2026-11-08); bu-cew60z; REQ-deployment-hardening-010
Scope: v1-mandatory

#### Scenario: The history is exported without widening the dump identity
- **WHEN** a backup runs with an activated export identity against a migrated database
- **THEN** the artifact stages every DND receipt, the guard and only the DND context rows, and the dump identity still has no privilege on, membership in or EXECUTE for any of them

#### Scenario: The export is not yet activated
- **WHEN** the interface is installed but no export identity is configured
- **THEN** the current dark artifact states that DND and perception history are absent and does not satisfy the required full-inclusion or restore acceptance; activation remains outstanding

#### Scenario: A perception relation exists without an exporter
- **WHEN** a relation registered as perception is created while its manifest status is not exported
- **THEN** the manifest guard test fails and names the relation

#### Scenario: Restore targets a populated database
- **WHEN** the staged history is restored into a target that already holds DND history
- **THEN** restore refuses and leaves the target unchanged

### Requirement: Default-Deny Ingress For The Butlers Namespace
The Butlers Helm chart SHALL render a NetworkPolicy that selects every pod in `butlers-<env>` and denies all ingress, plus explicit allow policies for exactly the reviewed flows: the existing host-ingress node and namespace rules and the `butlers-control` policies, unchanged; in-namespace traffic to pods that have no narrower reviewed policy, including butler-to-butler and dashboard-to-daemon MCP; and scraping of declared metrics ports from the configured monitoring source, named as one namespace matched on `kubernetes.io/metadata.name`, with the host-ingress metrics rule narrowed to that source and the chart refusing an empty, all-source or forbidden value. Because allowed ingress is the union of every policy that selects a pod, no new allow policy SHALL select a pod that already has a narrower reviewed policy. No policy SHALL admit ingress to any `butlers-<env>` pod from namespaces `mcp`, `mcp-gateway` or `butlers-public-<env>`. A rendered-chart contract test SHALL enforce this, including the additive union of every policy that selects each pod. This precondition SHALL land before any gateway-side allow rule points into Butlers.

ID: REQ-deployment-hardening-013
Source: RFC 0039 D8 (precondition) and D1 ([Observed] daemons serve MCP with no caller authentication); heart-and-soul/security.md deployment principles as amended by RFC 0039
Scope: v1-mandatory

#### Scenario: A gateway pod cannot reach a daemon
- **WHEN** a pod in namespace `mcp` connects to a butler daemon's MCP port in `butlers-<env>`
- **THEN** the connection SHALL be refused at the network layer

#### Scenario: Reviewed flows keep working
- **WHEN** the default-deny policy is applied
- **THEN** the dashboard SHALL still be reachable through the existing host ingress, and the dashboard API and butlers SHALL still reach each other's MCP endpoints inside the namespace
- **AND** the existing `butlers-control` session-reachability limits SHALL be unchanged

#### Scenario: A widening policy fails the chart test
- **WHEN** a chart change adds a policy whose union with existing policies admits ingress to a daemon pod from outside the namespace
- **THEN** the rendered-chart contract test SHALL fail and name the pod selector and the source

#### Scenario: The public namespace is not an allowed source
- **WHEN** the public MCP server's pod connects to any `butlers-<env>` pod
- **THEN** the connection SHALL be refused

## Source References
- Non-Negotiable Rule 1 (User-federated: one user, one instance, full
  sovereignty) — protecting the owner's always-on personal-data deployment from
  trivial credential-stuffing access to object storage and the metrics surface.
- `about/heart-and-soul/security.md` "Deployment Security" (principle 4: "No
  secrets in compose files. Infrastructure bootstrap vars only."); these requirements
  reinforce that principle for MinIO/Grafana defaults without contradicting the
  established network-isolation, localhost-binding, egress-firewall, and
  no-privileged/cap_add/docker-socket posture, and without touching the
  documented root-by-design runtime containers or the spawner's required
  `apparmor:unconfined`.
- Non-Negotiable Rule 3 (cross-domain access only through the control plane), `about/heart-and-soul/vision.md`.
- `about/heart-and-soul/security.md`, deployment principles (Kubernetes default-deny ingress, added by the RFC 0039 doctrine sweep).
- RFC 0008 (deployment binding), with the RFC 0039 Kubernetes-ingress addendum.
- RFC 0039 (`about/legends-and-lore/rfcs/0039-public-mcp-read-surface.md`), D8.
