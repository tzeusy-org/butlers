# Gmail Ingestion Policy

> **Purpose:** Define the three-tier email ingestion policy that processes inbox events in proportion to their value, reducing LLM and storage cost while preserving high-value workflows.
> **Audience:** Developers and operators configuring email ingestion behavior.
> **Prerequisites:** [Gmail Connector](gmail.md), [Connector Interface Contract](../api_and_protocols/ingestion-envelope.md).

## Overview

Personal inboxes include a large share of low-value traffic (newsletters, promotions, social digests, automated notifications). Running full classification and butler fanout on all email creates avoidable token spend and noisy long-term memory. The tiered ingestion policy shifts low-value traffic to metadata-only or skip behavior before expensive routing and classification.

## Tier Definitions

| Tier | Name | Processing | Storage | Examples |
|---|---|---|---|---|
| 1 | Full | Submit full `ingest.v1` envelope, run classification/routing/butler processing | Full payload + downstream persistence | Direct correspondence, finance, health, travel, calendar invites |
| 2 | Metadata-only | Submit slim envelope, bypass LLM classification | Sender/subject/date/labels/summary reference only | Newsletters, marketing from known senders, social notifications |
| 3 | Skip | Connector does not submit to Switchboard | No message-level persistence (metrics only) | Spam, configurable promotions/social categories, low-value automated notifications |

### Normative Rules

- Tier assignment MUST happen before classification.
- Tier 2 MUST NOT invoke LLM classification.
- Tier 3 MUST NOT enqueue Switchboard ingress work.
- Default MUST be Tier 1 for safety (avoid dropping potentially important mail).

## Cost Model

The tiered approach reduces classification cost significantly:

| Scenario | Emails/day | Tier 1 fraction | Daily tokens | Daily cost | Savings vs. naive |
|---|---|---|---|---|---|
| Naive (all Tier 1) | 120 | 100% | 216,000 | $0.648 | -- |
| Tiered (35/40/25) | 120 | 35% | 75,600 | $0.227 | 65% |

Assumptions: 1,800 tokens/email average, $3.00/1M tokens blended rate. Downstream savings from fewer route fanouts and less storage churn are additional.

## Tier Assignment

Tier assignment happens in the connector (`src/butlers/connectors/gmail.py`, per-message ingest
path), in this order; the first stage that drops a message wins:

1. **Label filter** (`GMAIL_LABEL_INCLUDE` / `GMAIL_LABEL_EXCLUDE`, below). Excluded messages are
   Tier 3.
2. **Connector-scope ingestion rules** (`block` / `pass_through`). A `block` match is Tier 3.
3. **Global-scope ingestion rules**, evaluated by `IngestionPolicyEvaluator`
   (`src/butlers/ingestion_policy.py`) against `switchboard.ingestion_rules` in priority order,
   first match wins, fail-open on DB error. The resolved action sets the tier:

| Global rule action | Tier |
|---|---|
| `route_to:<butler>` | Tier 1 |
| `metadata_only` | Tier 2 |
| `skip` | Tier 3 |
| `low_priority_queue` | Tier 1 (deferred dispatch, not metadata-only) |
| No rule matches (`pass_through`) | Tier 1 (default for safety) |

Tier 3 messages are recorded in the connector's filtered-event buffer with a bounded preview
only; the raw payload is not retained.

## Envelope Contract by Tier

### Tier 1

Standard `ingest.v1` envelope with full normalized text and provider payload.

### Tier 2

Slim envelope that preserves identity and threading while minimizing payload size:

- `payload.raw` MUST be `null` (enforced by the Switchboard envelope contract in
  `roster/switchboard/tools/contracts.py`).
- `payload.normalized_text` MUST contain subject-only text (no full body).
- `control.ingestion_tier` MUST be `"metadata"`.
- Switchboard MUST bypass LLM classification. It persists the event in `switchboard.message_inbox`
  like any other ingress, with `lifecycle_state = 'metadata_ref'` instead of `accepted`.

Automated replies and bounces are assigned Tier 2 from headers alone, before any global rule
(`detect_automated_reply` in `src/butlers/connectors/gmail_policy.py`):

- Bounce: `Content-Type: multipart/report` with `report-type=delivery-status`, or a
  `mailer-daemon`/`postmaster` sender with a `message/delivery-status` part.
- Auto-reply: `Auto-Submitted: auto-replied`, `X-Autoreply`, `X-Autorespond`, or
  `Precedence: auto_reply`. `Auto-Submitted: auto-generated` (alerts, receipts), `Precedence: bulk`
  and `list`, and list mail are not automated replies; the owner's ingestion rules route them.
- The slim envelope carries `control.automated_kind` (`auto_reply` or `bounce`), and the tier
  counter reason is the same value. A global `skip` still wins; `route_to`,
  `low_priority_queue` and `pass_through` do not raise the message to Tier 1. Missing or
  malformed headers are ordinary mail.
- `automated_kind` is asserted by the sender's headers: a hint for admission, not evidence.
  Anything that acts on it must authenticate and bind the message first.
- The connector does that binding (`src/butlers/connectors/automated_evidence.py`, bu-s11n0s.14)
  and adds `control.automated_evidence`. It holds typed values only:
  - `original_sent`: a live `rfc822msgid:` lookup found the message the bounce or auto-reply
    names (attached original, `In-Reply-To`, `References`) in the owner's SENT mailbox.
  - `sender_was_recipient`: the auto-reply's sender was a To/Cc/Bcc recipient of that original.
  - `sender_authenticated`: Gmail's own topmost `Authentication-Results`
    (`mx.google.com`) shows `dmarc=pass`, or `dkim=pass` for the From domain.
  - `away_until`: an auto-reply's single stated return date, read deterministically after a
    return cue, at most 180 days out, and only when the three checks above hold.
  - `failed_recipients`: a bounce's permanently failed (`Action: failed`, `5.x.x`) recipients that
    the original was addressed to, and only when the DSN sender is authenticated and speaks for the
    address: Gmail's own bouncer (`mailer-daemon@googlemail.com`) or a sender whose domain is equal
    to, or a subdomain of, the failed address's domain. A co-recipient's own signed DSN naming
    someone else, backscatter and delays name nobody.

  Relationship's hourly `automated_evidence_sync` job turns the evidence into `away-until` and
  `undeliverable-email` facts (see [Relationship](../butlers/relationship.md#automated-email-evidence)).
  Two consumers read them: the weekly reconnect suggestion skips a contact who is away, and
  `notify()` skips a dead email address (see the Relationship page for the exact rules). The
  owner's door to replace a dead address is not built.

### Tier 3

Never submitted to Switchboard ingest.

## On-Demand Body Retrieval

Tier 2 stores references only. Full body is fetched on demand from the Gmail API by message ID. Fetching MUST NOT auto-promote Tier 2 to Tier 1; promotion requires explicit ingestion action.

## Gmail Label Filtering

`GMAIL_LABEL_INCLUDE` and `GMAIL_LABEL_EXCLUDE` are normative production controls applied before
ingestion-rule evaluation:

- `GMAIL_LABEL_EXCLUDE` takes precedence over include matches.
- Empty include list means "all labels allowed except excluded."
- Deployments SHOULD exclude `SPAM` and `TRASH`.
- Excluding `CATEGORY_PROMOTIONS` and `CATEGORY_SOCIAL` is configurable and expected for many users.

## Account-Security Carve-Out

First-party identity-provider alerts (new sign-in, password changed, 2-step or recovery info changed,
deletion scheduled) are classified from sender and subject metadata by `butlers.account_security`.
A global `skip` on a classified alert is demoted to `metadata_only` so the connector still submits
it, rule promotion refuses to propose `skip`/`metadata_only` for the allowlisted senders, and the
Switchboard ingest tool publishes one `switchboard.security_event` regardless of the policy
decision. The sensor never reads a body, code or link. See the proposed change `openspec/changes/account-security-perception/`
(not yet an adopted spec; the spec path appears once the change is archived).

## Owner Break-Through Sensor

After an inbound message is accepted, the Switchboard ingest tool starts a background observation
(ingest never waits for it) that asks the private clause evaluator whether the message matches an
owner-declared break-through clause (a person, an authenticated sender domain, a channel or an
account-security kind). The check reads only the resolved sender, channel and account
classification, so an ingestion rule, including a promoted `skip`, cannot hide a hit, and the
owner's own messages are never hits. A match is recorded once in `switchboard.break_through_hits`
(keyed by clause and source request, so a replay is silent) and announced: a metadata-only
`switchboard.break_through_hit` event, then one urgent insight candidate (priority 95, category
`break_through`) that the broker delivers at once through the normal Telegram path. The hit carries
an announcement lease (`claimed_at`, `published_at`): a crash after the insert leaves it unpublished
and the hourly urgent cycle announces it, so a lost announcement is retried and a published one is
never repeated.

Per clause, the first 3 hits in a rolling hour each get a line; any more fold into one pending "and N more" line that the next hourly urgent cycle delivers. The line names the sender and channel only. It is withdrawn unsent when the owner has replied in the
thread (`switchboard`/`inbound_still_unanswered` probe) or the clause was revoked. The total
disengagement ratchet writes `verbosity = 'auto_off'` instead of `'off'`: that mutes routine speech
but not this line, while an explicit `off` stops everything. An unavailable evaluator counts as "no
match" and never fails ingest. See `openspec/specs/proactive-insight-engine`
(Owner-Declared Break-Through Hits Are Observed At Ingest).

## Retention by Tier

| Tier | Retention |
|---|---|
| Tier 1 | Butler/domain retention policy (e.g., finance multi-year, health indefinite) |
| Tier 2 | `connectors.evidence_journal` (headers and ids only, the envelope's tier, kept until a per-source retention contract exists, bu-uhbhzq.7). `switchboard.message_inbox` is a routing buffer, not the evidence copy |
| Tier 3 | No message-level storage beyond the bounded filtered-event preview; metrics only |

## Dashboard Management

Ingestion rules are user-managed at `/ingestion/filters` (backed by the Switchboard
`/ingestion-rules` API in `roster/switchboard/api/router.py`): rule priority, enable/disable,
dry-run testing (`/ingestion-rules/test`), and include/exclude label configuration.

A `block` or `skip` rule can carry the per-rule option "except people I know"
(`except_known_contacts: true` in the rule's condition, off by default). The Gmail connector then
passes a sender found in its loaded known-contact snapshot through that rule; later rules still
apply. If the snapshot is not loaded the rule stays in force and the drop keeps its unknown
classification. WhatsApp and Drive apply the rule as written until they carry a known-contact
signal (bu-q7vx1q.42).

The connector also sends the classification to the Switchboard as `control.known_contact` (only
when the snapshot is loaded) so a flagged global `skip` rule is passed over there as well; an absent
value leaves the rule in force. The classification comes from the raw `From` header with no SPF,
DKIM or DMARC check (Gmail filters upstream), so a forged known-contact `From` on a domain without
DMARC enforcement can bypass an "except people I know" rule, whether it matches on content, header
or label. The impact is ingestion only: it grants no action authority.

## Metrics

`src/butlers/connectors/gmail_policy.py` emits `butlers_connector_gmail_tier_assigned_total`
(labels `endpoint_identity`, `ingestion_tier`, `reason`; `reason` is the triage action, or
`auto_reply`/`bounce` for automated messages) alongside the priority-tier and
label-filter counters. Rule evaluation itself emits the `butlers.ingestion.rule_*` counters from
`src/butlers/ingestion_policy_metrics.py`.

## Verification

To confirm the tiered ingestion policy is enforced as described:

```bash
# 1. Tier counters are emitted for each processed email
curl -s "http://localhost:9090/api/v1/query?query=sum+by+(ingestion_tier)(butlers_connector_gmail_tier_assigned_total)" \
  | python3 -m json.tool | grep -A2 ingestion_tier
# Expected: non-zero counts once emails have been processed

# 2. Tier 2 events land as metadata references, not accepted events
psql -h localhost -U butlers -d butlers -c \
  "SELECT lifecycle_state, ingestion_tier, COUNT(*) FROM switchboard.message_inbox
   GROUP BY 1, 2;"
# Expected: metadata-tier rows carry lifecycle_state = 'metadata_ref'

# 3. Default tier is Tier 1: an email from a new sender with no matching rule
#    appears with ingestion_tier = 'full' and goes through routing

# 4. The global rule set is visible through the dashboard API
curl -s "http://localhost:41200/api/switchboard/ingestion-rules" | python3 -m json.tool | grep action
# Expected: metadata_only and skip actions appear for configured low-value senders/domains
```

## Related Pages

- [Gmail Connector](gmail.md) -- Connector runtime and configuration
- [Connector Interface Contract](../api_and_protocols/ingestion-envelope.md) -- Full `ingest.v1` envelope spec
- [Attachment Handling](attachment-handling.md) -- Attachment fetch policy
- [Metrics](metrics.md) -- Connector statistics and dashboard API


## Implementation Notes

The compatibility contact-set getter retains cached positives on failed refresh. The immutable query snapshot additionally reports loaded/unloaded/stale/failed, a closed reason, generation, and the last successful refresh. A refresh lock prevents older completion from overwriting newer evidence. Cancellation of an unfinished query is failed/refresh_cancelled; cancellation of publication after actual query success leaves that success intact. Publication and provider health are separate truths.

Gmail freezes classification on known and stranger drops at label exclusion, connector block and global skip. A retained known marker is a lower bound, not a completeness claim. The new metadata contains no contact identities, contact list, provider payload, error tails or credentials; existing authorized sender/preview metadata is unchanged. Historical loaded evidence must satisfy `last_success_at <= classification.observed_at <= last_success_at + 900s`. Classification observation is actual UTC at the decision, not provider event time or flush time. Legacy/malformed/unknown context remains uncertain after recovery; neither queueing replay nor a new successful snapshot retroactively certifies it. Replay strips all context.
