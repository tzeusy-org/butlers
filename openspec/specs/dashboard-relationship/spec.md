# Dashboard Relationship

## Purpose

Defines the dashboard surfaces for the Relationship butler: the entity-keyed contact API and detail composition, contact compatibility aliases, secured credential reveal, owner identity setup, pending identity disambiguation queue, roles management, and the bidirectional bridge between memory entity pages and relationship-scoped entity activity. Together these form the complete operator-facing contract for viewing, managing, and navigating relationship data through the Butlers dashboard.

Interim current-behavior note (non-normative): the Circles page (`/entities/circles`) fetches groups in a single page capped at 200 (`FETCH_LIMIT` in `frontend/src/components/relationship/CirclesPage.tsx`), which equals the backend `GET /relationship/groups` `limit` maximum (`le=200`, `roster/relationship/api/router.py`). When the total exceeds 200 the page shows a truncation footnote. The cap is an admitted stopgap, not contract; the intended fix is a backend page-size change.

## Requirements

### Requirement: Contact detail API

The retired `public.contacts` / `public.contact_info` tables were dropped (core_134 / core_115) and there is no `GET /api/relationship/contacts/:id` endpoint. The canonical single-record read MUST be `GET /api/relationship/entities/:id` (roster/relationship/api/router.py), which joins `public.entities` with contact-fact triples from `relationship.entity_facts` and generic Relationship-managed rows from `public.entity_info`. Connector-managed types excluded by a canonical provider authority contract MUST be omitted at the SQL boundary; see Requirement: Connector-managed Spotify Tier 2 exclusion from generic entity-info authority.

The response MUST include:
- The core entity record from `public.entities` (`id`, `canonical_name`, `entity_type`, `aliases`, `roles`, `metadata`, `state`, `created_at`, `updated_at`)
- `entity_info` (array) -- contact-channel entries projected from `relationship.entity_facts` contact-fact triples and eligible generic `public.entity_info` rows, each containing `id`, `type`, `value` (masked as `"********"` when the backing row has `secured = true`), `label`, `secured`, `created_at`
- Activity, gifts, loans, life events, and related-entity data are NOT inlined on this read. They are served by the entity-level tab and aggregator endpoints (see Requirement: Entity-level tab APIs and Requirement: Entity activity aggregator).

#### Scenario: Fetch an existing entity with full detail

- **WHEN** `GET /api/relationship/entities/ent-456-uuid` is called and the entity exists
- **THEN** the API MUST return the complete entity record including `roles` and `aliases` fields
- **AND** the `entity_info` array MUST contain the entity's generic contact-channel entries with secured values masked
- **AND** it MUST omit connector-managed types excluded by a canonical provider authority contract
- **AND** the response status MUST be 200

#### Scenario: Generic secured entity_info values are masked

- **WHEN** an entity has an eligible generic `entity_info` entry with
  `secured = true` and `value = 'secret-token-123'`
- **THEN** the `entity_info` array entry MUST have `value = "********"` and `secured = true`

#### Scenario: Entity does not exist

- **WHEN** `GET /api/relationship/entities/nonexistent-uuid` is called and no entity with that ID exists
- **THEN** the API MUST return a 404 response with an error message indicating the entity was not found

#### Scenario: Entity with no contact data

- **WHEN** `GET /api/relationship/entities/ent-456-uuid` is called for an entity that has no contact-channel entries
- **THEN** the API MUST return the entity record with `entity_info` as an empty array (`[]`)
- **AND** the response status MUST be 200

---

### Requirement: Contact channel preference is entity-keyed

The contact-detail channel control (`ContactChannelCard`) SHALL set and clear the
preferred channel through the entity `prefers-channel` fact (`PUT`/`DELETE
/entities/{entityId}/preferred-channel`), not through a CRM column on
`public.contacts`. The control offers the channels the contact actually
has a contact fact for.

#### Scenario: Owner sets a preferred channel
- **WHEN** the owner selects a preferred channel for a contact in the dashboard
- **THEN** an active `prefers-channel` fact is asserted for that contact's entity
- **AND** re-opening the contact shows that channel as preferred

#### Scenario: Owner clears the preferred channel
- **WHEN** the owner clears the preferred channel for a contact
- **THEN** the contact's active `prefers-channel` fact is retracted
- **AND** the control shows no channel preferred

#### Scenario: Only reachable channels are offered
- **WHEN** the channel-preference control renders for a contact
- **THEN** only channels for which the contact has a corresponding contact fact
  are selectable

---

### Requirement: Contact detail page

The standalone contact detail page SHALL be decommissioned. Contact-channel data
that remains useful to the user SHALL be rendered on the canonical entity detail
page at `/entities/:entityId` as a post-redesign contact-channel card.

The entity detail contact-channel card MUST contain, for each linked contact:

1. Generic Relationship-managed contact methods grouped by type, including
   secured reveal/hide affordances for eligible secured entries.
2. Preferred channel and primary contact summaries.
3. Important dates and quick facts until their triple-backed replacements are
   fully cut over.
4. Contact-to-contact relationships while relationship edge-facts remain out of
   scope.
5. Labels and supported lifecycle actions where those actions still exist in the
   backend.

The page MUST NOT reintroduce the legacy tabbed contact layout. Activity history
continues to live in the entity detail activity stream.

#### Scenario: Entity detail renders contact-channel card

- **WHEN** a user navigates to `/entities/ent-456-uuid` for an entity with one or
  more linked contacts
- **THEN** the entity detail page MUST render a contact-channel card
- **AND** the card MUST list each linked contact with its contact methods
- **AND** eligible generic secured entries MUST be masked until explicitly
  revealed
- **AND** connector-managed types excluded by a canonical provider authority
  contract MUST NOT appear

#### Scenario: Entity detail renders sparse contact data

- **WHEN** an entity has a linked contact with no contact methods, dates, quick
  facts, labels, or relationships
- **THEN** the contact-channel card MUST render without errors
- **AND** empty subsections MUST use compact empty states, not blank dead space

#### Scenario: Activity stays entity-scoped

- **WHEN** the contact-channel card renders
- **THEN** notes, interactions, gifts, loans, and life events MUST remain in the
  entity ActivityTimeline and structured entity panels
- **AND** the card MUST NOT render separate activity tabs

---

### Requirement: Secured contact info reveal API

The dashboard API SHALL expose `GET /api/relationship/entities/{entity_id}/secrets/{info_id}` which returns the unmasked value of an eligible generic secured `public.entity_info` entry (rejecting non-secured rows with HTTP 400). Connector-managed types excluded by a canonical provider authority contract MUST return the same non-disclosing 404 as a missing row before their value is selected; see Requirement: Connector-managed Spotify Tier 2 exclusion from generic entity-info authority.

#### Scenario: Reveal a secured value

- **WHEN** `GET /api/relationship/entities/ent-456/secrets/info-456` is called for an `entity_info` entry with `secured = true`
- **THEN** the API MUST return the actual `value` of the entry
- **AND** the response status MUST be 200

#### Scenario: Non-secured entry is rejected

- **WHEN** `GET /api/relationship/entities/ent-456/secrets/info-456` is called for an `entity_info` entry with `secured = false`
- **THEN** the API MUST return a 400 response
- **AND** the response MUST NOT include the unmasked `value`

#### Scenario: Entry does not exist

- **WHEN** `GET /api/relationship/entities/ent-456/secrets/nonexistent-id` is called
- **THEN** the API MUST return a 404 response

#### Scenario: Entry belongs to different entity

- **WHEN** `GET /api/relationship/entities/ent-456/secrets/info-456` is called but `info-456` belongs to entity `ent-789`
- **THEN** the API MUST return a 404 response

---

### Requirement: Connector-managed Spotify Tier 2 exclusion from generic entity-info authority

The connector-owned Spotify OAuth lifecycle SHALL be the sole authority for
`spotify_oauth_access`, `spotify_oauth_refresh`, and
`spotify_oauth_expires_at` rows in owner `public.entity_info`. Within that
lifecycle, the callback is the sole initial token-creation writer, connector
refresh is the only permitted subsequent update, and connector disconnect is
the only permitted delete. Generic Relationship routes SHALL neither disclose
nor mutate those rows.

The exclusion applies to these method-qualified seams in
`roster/relationship/api/router.py`:

- `GET /api/relationship/owner/entity-info`
- `GET /api/relationship/entities/{entity_id}`
- `POST /api/relationship/entities/{entity_id}/info`
- `PATCH /api/relationship/entities/{entity_id}/info/{info_id}`
- `DELETE /api/relationship/entities/{entity_id}/info/{info_id}`
- `GET /api/relationship/entities/{entity_id}/secrets/{info_id}`
- `GET /api/relationship/entities/{entity_id}/linked-contacts`

Owner inventory, entity detail, and linked-contact queries SHALL omit the
three Spotify types at the SQL boundary, including masked type metadata. A
generic create SHALL reject a Spotify type before any database access. For an
ID-addressed patch, delete, or reveal, the route MAY perform only a
metadata-only type discriminator lookup. A patch SHALL apply the same check to
both the stored type and an attempted retag to a Spotify type. Each rejected
operation SHALL return the stable non-disclosing HTTP 404 detail
`Entity info entry not found` before selecting or revealing `value`, writing
audit evidence, or mutating state. An unknown row SHALL return the same
response so the generic surface does not disclose whether connector-owned
material exists.

#### Scenario: Entity detail and linked contacts omit Spotify token metadata

- **WHEN** an entity owns one or more connector-managed Spotify Tier 2 rows
- **AND** a caller uses `GET /api/relationship/owner/entity-info`,
  `GET /api/relationship/entities/{entity_id}`, or
  `GET /api/relationship/entities/{entity_id}/linked-contacts`
- **THEN** the SQL projection SHALL omit those rows and their type metadata
- **AND** no token value or connector-managed row identifier SHALL enter the
  generic response

#### Scenario: Generic create rejects Spotify before database access

- **WHEN** a caller submits
  `POST /api/relationship/entities/{entity_id}/info` with one of the Spotify
  connector-managed types
- **THEN** the route SHALL return the stable non-disclosing HTTP 404
- **AND** it SHALL perform no database lookup, insert, audit write, or other
  mutation

#### Scenario: Generic patch cannot edit or retag Spotify rows

- **WHEN** a caller submits
  `PATCH /api/relationship/entities/{entity_id}/info/{info_id}` for a stored
  Spotify row or attempts to retag another row to a Spotify type
- **THEN** the route SHALL return the stable non-disclosing HTTP 404 after at
  most the metadata-only type discriminator
- **AND** it SHALL not select or reveal `value`, write audit evidence, or
  mutate state

#### Scenario: Generic delete and reveal cannot address Spotify rows

- **WHEN** a caller submits
  `DELETE /api/relationship/entities/{entity_id}/info/{info_id}` or
  `GET /api/relationship/entities/{entity_id}/secrets/{info_id}` for a Spotify
  row
- **THEN** the route SHALL return the stable non-disclosing HTTP 404 after at
  most the metadata-only type discriminator
- **AND** it SHALL not select or reveal `value`, write audit evidence, or
  mutate state

---

### Requirement: Owner identity and credential management

The Secrets page (`/secrets`) SHALL be the primary mechanism for configuring
owner identity credentials. The entity detail page (`/entities/:entityId`) SHALL
surface identity-bound credentials by displaying a prominent link to the Secrets
page (`/secrets` → User tab) where the owner entity's credentials can be viewed,
entered, and managed.

The entity detail contact-channel card MUST NOT include secured credential types
(`email_password`, `telegram_api_id`, `telegram_api_hash`,
`home_assistant_token`) in its "Add contact info" type dropdown. The
`AddChannelInfoForm` MUST support the following non-secured contact types only:
`email`, `phone`, `telegram`, `website`, `other`. The form MUST display
human-friendly labels for all supported types.

The User tab on the Secrets page MUST support all secured credential types for
the owner entity (`email_password`, `telegram_api_id`, `telegram_api_hash`,
`home_assistant_token`). Telegram API hash entry MUST remain exclusive to the
guided Telegram session setup; the generic raw-credential mutation MUST NOT
receive it.

#### Scenario: Add a non-secured channel entry from the entity detail contact-channel card

- **WHEN** a user opens the owner entity's detail page at `/entities/:entityId`
  and clicks "Add contact info" in the contact-channel card
- **AND** selects "Email" or "Telegram" from the type dropdown and enters a
  value
- **THEN** the input field MUST be a text field (not masked)
- **AND** the created entry MUST have `secured = false`

#### Scenario: Secured credentials are managed via the Secrets page

- **WHEN** a user needs to enter or update a secured credential (e.g., email
  password, Telegram API ID/hash)
- **THEN** the user MUST navigate to the Secrets page at `/secrets` (linked
  from the entity detail page)
- **AND** the User tab MUST display and allow management of the owner entity's
  secured credentials
- **AND** the entity detail contact-channel card MUST NOT offer secured
  credential types in its add form

### Requirement: Owner identity setup banner

The dashboard SHALL display a persistent banner on the entity detail page
(`/entities/:entityId`) when the owner entity is missing key identity
fields (name, telegram handle, or telegram chat ID). The banner appears
inside the practical drawer, which is forced open when the owner has not
completed identity setup. The entity detail contact-channel card at
`/entities/:entityId` is the canonical location for ongoing identity and
credential management.

#### Scenario: Banner shown when owner has missing identity fields

- **WHEN** a user navigates to `/entities/:entityId` for the owner entity and
  the owner is missing any of: name, telegram handle, or telegram chat ID
- **THEN** a banner MUST be displayed inside the practical drawer indicating
  which fields are missing
- **AND** the practical drawer MUST be forced open when the banner is active
- **AND** a "Set Up Identity" button MUST open a dialog for filling in missing
  fields

#### Scenario: Banner hidden when all identity fields are configured

- **WHEN** the owner entity has name, telegram handle, and telegram chat ID
  configured
- **THEN** the setup banner MUST NOT be displayed

#### Scenario: Banner dialog includes credentials section

- **WHEN** the owner setup dialog is opened
- **THEN** a collapsible "Credentials" section MUST be available for
  optionally setting Telegram API ID, Home Assistant URL, and Home Assistant
  token
- **AND** the Telegram API hash MUST NOT be accepted by this generic dialog;
  it is entered only through the guided Telegram session setup
- **AND** credential fields (API ID and Home Assistant token) MUST
  create secured `entity_info` entries

### Requirement: Dashboard roles management API

Roles MUST live on the `public.entities.roles` column and be managed through the entity surface, not a contacts endpoint. The retired `public.contacts` table was dropped in core_134, so there is no `PATCH /api/contacts/{id}` endpoint.

#### Scenario: Update entity roles

- **WHEN** `POST /api/relationship/entities` is called with `{"id": "ent-456", "roles": ["owner"]}` for an existing entity
- **THEN** the entity's `roles` column MUST be updated to `['owner']`
- **AND** the response MUST include the updated entity with the new roles
- **AND** the response status MUST be 200

#### Scenario: Roles update is owner-gated

- **WHEN** the caller does not resolve to an owner-role entity and `POST /api/relationship/entities` is called with a `roles` change
- **THEN** the API MUST return a 403 response with `{ code: 'owner_required' }`
- **AND** the `roles` column MUST NOT be modified

---

### Requirement: Memory entity page links to relationship activity

The entity surfaces (`/entities` and `/entities/:entityId`) SHALL use
`/entities/:entityId` as the canonical entity detail route. They MUST NOT link to
`/butlers/relationship/entities/:entityId` as a product route.

The legacy route `/butlers/relationship/entities/:entityId` MAY remain registered
only as a compatibility redirect to `/entities/:entityId`.

#### Scenario: Internal entity links target canonical entity route

- **WHEN** a user activates an entity row, entity finder result, contact-channel
  card entity link, or relationship activity affordance
- **THEN** the navigation target MUST be `/entities/:entityId`
- **AND** no new internal link MUST target `/butlers/relationship/entities/:entityId`

#### Scenario: Legacy relationship entity URL redirects

- **WHEN** a user navigates to `/butlers/relationship/entities/ent-456-uuid`
- **THEN** the client MUST redirect to `/entities/ent-456-uuid`

---

### Requirement: Entity detail page

The frontend SHALL render the canonical entity detail page at `/entities/:entityId`
displaying the entity's identity header, contact-channel card, unified activity
stream, and supporting entity panels. This is the canonical surface for browsing
notes, interactions, gifts, loans, life events, contact methods, and practical
relationship context for any entity in `public.entities`.

The page MUST contain:

1. **Header** — displaying `canonical_name`, `entity_type`, aliases, roles, entity
   state, and mode controls.
2. **Contact-channel card** — displaying linked-contact channel data as specified
   in Requirement: Contact detail page.
3. **Unified ActivityTimeline** — a single vertically-scrolling event stream
   sourced from the entity timeline endpoint.
4. **Gifts and Loans panels** — structured displays for those fact families when
   non-empty.
5. **Workbench/Provenance mode** — the dense provenance view already specified for
   entity detail.

#### Scenario: Entity detail is canonical at /entities

- **WHEN** a user navigates to `/entities/ent-456-uuid`
- **THEN** the entity detail page MUST render for entity `ent-456-uuid`
- **AND** the page MUST include activity and contact-channel context in the same
  detail surface

#### Scenario: Entity not found

- **WHEN** a user navigates to `/entities/nonexistent-uuid`
- **THEN** the page MUST display an entity not-found state

---

### Requirement: Tombstoned entity detail navigation is safe and explicit

When the canonical entity detail page receives a loaded entity whose `metadata.merged_into` is a nonempty string that differs from the loaded entity ID, the dashboard SHALL treat it as a frontend navigation fact. It SHALL replace-navigate to `/entities/<survivor>` using the existing client route and SHALL provide an accessible transient announcement. The merged-away record's source content and mutation actions SHALL NOT render while that replacement is pending.

If `merged_into` is absent, the entity detail page SHALL continue its normal behavior, including for archived records. If a present `merged_into` value is non-string, empty after trimming, or self-referential, the page SHALL not navigate and SHALL expose a named merge-metadata inconsistency with alert semantics.

This frontend-only behavior SHALL NOT change the memory or relationship API, backend router, persistence, migrations, ACLs, endpoints, or merge request payload.

#### Scenario: Valid tombstone redirects to the survivor

- **WHEN** `/entities/source-id` loads an entity whose `metadata.merged_into` is the nonempty string `survivor-id`
- **AND** `survivor-id` differs from the loaded entity ID
- **THEN** the client SHALL replace-navigate to `/entities/survivor-id`
- **AND** assistive technology SHALL receive a transient announcement that the merged record is opening
- **AND** source-record content and actions SHALL not remain available before the replacement completes

#### Scenario: Normal and archived entities do not redirect

- **WHEN** an entity detail page loads an entity with no `metadata.merged_into` value
- **THEN** the page SHALL render the entity detail normally without redirecting
- **AND** this SHALL remain true when the entity is archived

#### Scenario: Invalid tombstone metadata does not loop

- **WHEN** an entity detail page loads a present `metadata.merged_into` value that is non-string, empty after trimming, or equal to the loaded entity ID
- **THEN** the page SHALL not navigate away from the loaded record
- **AND** the page SHALL render a named merge-metadata inconsistency with `role="alert"`

---

### Requirement: Merge review requires final accessible confirmation

After the existing structural comparison has rendered and the operator selects a survivor, the Merge action in the merge-review dialog SHALL open a final alert-style confirmation before calling the existing merge mutation. The confirmation SHALL name the survivor and absorbed entity and shall be keyboard and screen-reader accessible through the shared dialog semantics.

Cancel, Escape, or closing the final confirmation SHALL make no merge request. Confirm SHALL invoke the existing merge mutation exactly once with the same entity IDs and `keepAs` selection that the direct action previously used. Existing successful-resolution and toast-based mutation error handling SHALL remain unchanged.

This frontend-only behavior SHALL NOT change the memory or relationship API, backend router, persistence, migrations, ACLs, endpoints, or merge request payload.

#### Scenario: Review opens a named final confirmation

- **WHEN** the merge comparison has rendered and the operator presses Merge after choosing a survivor
- **THEN** an alert-style confirmation SHALL open naming both the survivor and the absorbed entity
- **AND** the comparison SHALL remain the required prerequisite for reaching that confirmation

#### Scenario: Cancel or Escape does not commit a merge

- **WHEN** the final merge confirmation is open
- **AND** the operator presses Cancel or Escape
- **THEN** the confirmation SHALL close
- **AND** the merge mutation SHALL not be requested

#### Scenario: Confirm preserves the existing merge request and errors

- **WHEN** the final merge confirmation is open and the operator confirms
- **THEN** the merge mutation SHALL be requested once with the pre-existing `{ entityA, entityB, keepAs }` payload
- **AND** success SHALL retain the existing resolution and close behavior
- **AND** an error SHALL retain the existing merge error handling

---

### Requirement: Entity-level tab APIs

The dashboard API SHALL expose five entity-keyed endpoints for tab data, each reading from `facts` filtered by predicate. All five endpoints MUST scope queries to `validity = 'active' AND scope = 'relationship'`. All five endpoints MUST support pagination via query parameters `?limit=` (default 50, max 200) and `?offset=` (default 0). All five endpoints MUST return 404 if the requested entity UUID does not exist in `public.entities`.

The endpoints are:

| Endpoint | Predicate filter | Sort order |
|---|---|---|
| `GET /api/relationship/entities/{id}/notes` | `predicate = 'contact_note'` | `valid_at DESC` |
| `GET /api/relationship/entities/{id}/interactions` | `predicate LIKE 'interaction_%'` | `valid_at DESC` |
| `GET /api/relationship/entities/{id}/gifts` | `predicate = 'gift'` | `created_at DESC` |
| `GET /api/relationship/entities/{id}/loans` | `predicate = 'loan'` | `created_at DESC` |
| `GET /api/relationship/entities/{id}/timeline` | `predicate IN ('contact_note','life_event','gift','loan','dunbar_tier_override') OR predicate LIKE 'interaction_%'` | `valid_at DESC NULLS LAST, created_at DESC` |

The Timeline endpoint excludes the legacy `activity` predicate. The relationship butler no longer writes `activity` facts; historical `activity` facts (if any survive) are not surfaced on Timeline (they are duplicates of primary facts already included via their own predicates) but remain queryable via the `feed_get` MCP tool.

Response field shapes MUST be the following per-tab shapes:

- **notes** entries: `{ id: fact.id, content: fact.content, emotion: fact.metadata->>'emotion', created_at: fact.valid_at }`
- **interactions** entries: `{ id: fact.id, type: <predicate suffix>, summary: fact.content, occurred_at: fact.valid_at, direction: fact.metadata->>'direction', group_size: fact.metadata->>'group_size' }`. The `type` field is extracted from the predicate suffix: `predicate='interaction_meeting'` yields `type='meeting'`. The `direction` and `group_size` fields are populated by the passive interaction sync job (`passive-interaction-sync` spec) and may be null for facts written via direct `interaction_log()` calls without those metadata keys.
- **gifts** entries: `{ id: fact.id, description: fact.content, occasion: fact.metadata->>'occasion', status: fact.metadata->>'status', created_at: fact.created_at }`
- **loans** entries: `{ id: fact.id, description: fact.content, amount_cents: fact.metadata->>'amount_cents', currency: fact.metadata->>'currency', direction: fact.metadata->>'direction', settled: fact.metadata->>'settled', settled_at: fact.metadata->>'settled_at', created_at: fact.created_at }`
- **timeline** entries: `{ kind: <predicate-family>, id: fact.id, content: fact.content, valid_at: fact.valid_at, predicate: fact.predicate, metadata: fact.metadata }` where `kind` is one of `note`, `interaction`, `gift`, `loan`, `life_event`, `dunbar_tier_override`.

When a metadata field referenced above is absent from a fact's JSONB, the response value MUST be `null` (not omitted; not a default). Clients MUST be able to render rows with missing metadata fields without errors.

These five endpoints read the shared `facts` table under `scope='relationship'`. The entity-redesign endpoints read `relationship.entity_facts` (see `relationship-facts`) directly.

#### Scenario: Notes endpoint returns facts for entity

- **WHEN** `GET /api/relationship/entities/ent-456/notes` is called and three `contact_note` facts exist with `entity_id = ent-456`, `validity = 'active'`, `scope = 'relationship'`
- **THEN** the response status MUST be 200
- **AND** the response body MUST be a list of three entries shaped per the notes mapping
- **AND** entries MUST be ordered by `valid_at DESC`

#### Scenario: Interactions endpoint merges interaction subtypes

- **WHEN** `GET /api/relationship/entities/ent-456/interactions` is called and the entity has interaction facts with predicates `interaction_meeting`, `interaction_message`, and `interaction_call`
- **THEN** the response MUST include all three with `type` field set to `"meeting"`, `"message"`, and `"call"` respectively (the predicate suffix)
- **AND** entries MUST be ordered by `valid_at DESC` regardless of subtype

#### Scenario: Mixed-channel interactions are merged across linked contacts

- **WHEN** an entity has two contacts (one Telegram, one email) and interaction facts exist via both channels
- **THEN** `GET /api/relationship/entities/{id}/interactions` MUST return all facts where `entity_id = $1` regardless of which contact's tools created them
- **AND** the response MUST NOT deduplicate by `(predicate, valid_at)` — facts from different channels are surfaced separately

#### Scenario: Timeline orders by valid_at across all six predicate families

- **WHEN** `GET /api/relationship/entities/{id}/timeline` is called and the entity has facts of every supported predicate family
- **THEN** the response MUST include facts from `interaction_*`, `contact_note`, `life_event`, `gift`, `loan`, and `dunbar_tier_override`
- **AND** entries MUST be ordered by `valid_at DESC` with `NULLS LAST` semantics, falling back to `created_at DESC` for property facts (gift, loan, dunbar_tier_override)
- **AND** each entry MUST include a `kind` field identifying the predicate family

#### Scenario: Timeline excludes legacy activity facts

- **WHEN** `GET /api/relationship/entities/{id}/timeline` is called and the entity has facts with `predicate = 'activity'`
- **THEN** those facts MUST NOT appear in the response

#### Scenario: Empty entity returns empty arrays

- **WHEN** any of the five endpoints is called for an entity that has zero matching facts
- **THEN** the response status MUST be 200
- **AND** the response body MUST be `[]`

#### Scenario: Entity does not exist

- **WHEN** any of the five endpoints is called with an entity UUID that does not exist in `public.entities`
- **THEN** the response status MUST be 404
- **AND** the response body MUST contain an error message indicating the entity was not found

#### Scenario: Retracted facts are excluded

- **WHEN** an entity has facts with `validity = 'retracted'` or `validity = 'superseded'`
- **THEN** none of the five endpoints MUST include those facts in their responses
- **AND** only `validity = 'active'` facts MUST be returned

#### Scenario: Pagination defaults and limits

- **WHEN** any of the five endpoints is called without `limit` or `offset` query parameters
- **THEN** the response MUST return at most 50 entries
- **AND** the offset MUST be 0

#### Scenario: Pagination max enforced

- **WHEN** any of the five endpoints is called with `?limit=500`
- **THEN** the response MUST be limited to 200 entries (the maximum)

#### Scenario: Cross-scope facts excluded

- **WHEN** an entity has facts with `scope = 'health'` or `scope = 'finance'`
- **THEN** the relationship-domain endpoints MUST NOT include those facts in any response
- **AND** only facts with `scope = 'relationship'` MUST be returned

#### Scenario: Sparse metadata fields render as null

- **WHEN** a fact has `metadata = '{}'` or is missing one of the documented metadata fields
- **THEN** the response entry MUST include the field with value `null`
- **AND** the endpoint MUST NOT raise an error

### Requirement: Owner-only authorization for entity endpoints

The entity endpoints under `/api/relationship/entities/*` MUST enforce owner-only authorization.
They expose both mutation surfaces that mint, merge, archive, or forget entities AND read
surfaces that return raw contact-fact `object` values (emails, phone numbers, social handles,
addresses) — which are PII. The owner-only authorization gate from
`about/heart-and-soul/security.md:18-22` and `rfcs/0007:309` (`'owner' = ANY(e.roles)`) MUST
apply to both write and PII-bearing read surfaces; one without the other leaves a leak hole.

**Clause 12a — Writes (mutations).** Every `POST/PATCH/DELETE` under
`/api/relationship/entities/*` MUST resolve the caller to an owner-role entity
per the `'owner' = ANY(e.roles)` pattern and return HTTP 403 with the envelope
`{ code: 'owner_required' }` otherwise. The gate applies to the exact endpoint set:

- `POST /api/relationship/entities`
- `POST /api/relationship/entities/{id}/merge`
- `POST /api/relationship/entities/{id}/archive`
- `POST /api/relationship/entities/{id}/promote-tier`
- `DELETE /api/relationship/entities/{id}`
- `POST /api/relationship/entities/queue/dismiss`
- `POST /api/relationship/entities/{id}/contacts`
- `DELETE /api/relationship/entities/{id}/contacts/{pred}/{valueHash}`
- `POST /api/relationship/entities/{id}/notes`
- `POST /api/relationship/entities/{id}/interactions`
- `POST /api/relationship/entities/{id}/gifts`
- `POST /api/relationship/entities/{id}/reach-out-drafts`

**Clause 12b — Reads (PII-bearing).** The same owner-only gate MUST apply to the following
GET endpoints because they return raw contact-fact `object` values (emails / phones /
handles / addresses) or aliased identity links whose exposure through the shared
`DASHBOARD_API_KEY` would leak PII to any caller reaching the API surface:

- `GET /api/relationship/entities/queue`
- `GET /api/relationship/entities/search`
- `GET /api/relationship/entities/{id}/contacts`
- `GET /api/relationship/entities/{id}/neighbours`
- `GET /api/relationship/entities/{id}/activity`
- `GET /api/relationship/plex/halo`

The list-only `GET /api/relationship/entities` and per-entity timeline / notes /
interactions / gifts / loans endpoints (which do NOT surface raw contact-fact `object`
values) inherit the existing dashboard session boundary and are not within scope of this
gate. Any future change that adds raw contact-fact values to those responses MUST extend
the gate to the affected endpoint.

**Clause 12c — Deploy gate.** In any non-`dev` environment, daemon startup MUST fail with
a fatal error if `DASHBOARD_API_KEY` is unset. The dev-time "no API key → auth disabled"
shortcut at `src/butlers/api/app.py:246` is incompatible with shipping the entity endpoints.
A guardrail test (tasks.md §12.8) MUST exercise this invariant.

#### Scenario: Owner request to mutate entity succeeds
- **WHEN** an authenticated request resolves to an entity with `'owner' = ANY(e.roles)` and
  calls `POST /api/relationship/entities/{id}/promote-tier`
- **THEN** the response status MUST be 2xx (per the endpoint's own contract)
- **AND** the gate MUST NOT reject the request

#### Scenario: Non-owner request is rejected with `owner_required`
- **WHEN** an authenticated request resolves to an entity whose `roles` does NOT contain
  `'owner'` and calls any endpoint in clause 12a or 12b
- **THEN** the response status MUST be 403
- **AND** the response body MUST contain `{ code: 'owner_required' }` (envelope form per
  `rfcs/0007:75-87` or unwrapped per relationship-domain convention; the `code` string is
  binding)
- **AND** no mutation MUST be applied
- **AND** no PII MUST be returned

#### Scenario: Missing `DASHBOARD_API_KEY` in production refuses startup
- **WHEN** the daemon starts with `BUTLERS_ENV != 'dev'` and `DASHBOARD_API_KEY` unset
- **THEN** startup MUST fail with a fatal error referencing the missing key
- **AND** no entity endpoint MUST become reachable

### Requirement: Entity index page (`/entities/index`)

The frontend SHALL render an entity index at `/entities/index` (NOT
`/butlers/relationship/entities`). The `/entities` landing itself is the Plex (see
Requirement: Entity Plex view); the Index is the tabular curation surface one tab away,
home for list-filter-and-curate workflows over the same population. The Index MUST
consist of:

1. **Tabular list (left/main column)** — one row per entity, neutral hairline-on-neutral.
   Columns: entity-mark glyph (type indicator: `P / O / L / X / @ / E / G`), canonical_name +
   nicknames, tier badge (Dunbar), `last_seen`, contact-fact count pill, aliases. Rows MUST NOT
   carry state colour; the EntityMark glyph carries type, not hue.
   Rows use the index-row padding from `dashboard-design-language` "Density and Spacing", never card padding.
2. **Filter chips** — type pills (`person/organization/location/product/...`), `has=contact`
   chip (replaces legacy `/contacts` page), state chips (`unidentified`, `duplicate-candidate`,
   `stale`), tier chips. The `has=contact` chip MUST surface all entities with at least one
   `has-email | has-phone | has-handle | has-address` triple.
3. **Curation queue (right rail)** — see Requirement: Entity curation queue.
4. **SubpageTabs** — horizontal nav strip linking Plex / Index / Concentration.
   Active tab is `/entities/index`.
5. **Cmd-K affordance** — visible mono kbd capsule (`⌘K`) in the header.

The Index page MUST render inside `<Page archetype="overview">` with breadcrumb `Entities`.

#### Scenario: Index renders with neutral rows and queue rail
- **WHEN** a user navigates to `/entities/index` with at least one entity in `public.entities`
- **THEN** the rows MUST render neutral hairline-on-neutral (no amber/red fills)
- **AND** the curation queue rail MUST be present (collapsed to single serif italic line if empty)
- **AND** the SubpageTabs strip MUST mark Index as active

#### Scenario: has=contact filter chip lists every entity with a contact triple
- **WHEN** `?has=contact` query is applied
- **THEN** the result set MUST be exactly the entities with at least one triple in
  `relationship.entity_facts` whose predicate matches `has-email | has-phone | has-handle |
  has-address | has-birthday | has-website`

#### Scenario: `/contacts` index redirects to `/entities/index?has=contact`
- **WHEN** a request reaches the contacts INDEX path `/contacts` (no `:contactId` param)
- **THEN** the client MUST replace-navigate to `/entities/index?has=contact`
- **AND** no functional regression MUST occur for any prior `/contacts` index workflow
- **AND** the contact-detail compatibility path `/contacts/:contactId` MUST also
  replace-navigate to `/entities/index?has=contact`, as defined by Requirement: Contact
  routes are compatibility aliases
- **AND** canonical single-record navigation MUST start from the entity index and target
  `/entities/:entityId`

### Requirement: Entity Plex view (`/entities`)

The frontend SHALL render the owner ego-graph ("Plex") at `/entities` as the canonical
landing surface for the entity graph. The Plex supersedes the former Hop, Columns, and
Social-map views; their traversal and Dunbar-visualisation jobs are absorbed here. The
page MUST render inside `<Page archetype="overview">` with breadcrumb `Entities` and the
SubpageTabs strip marking Plex active.

**Owner mode (default, no `?center=`):**

1. Non-owner contacts from `GET /api/relationship/dunbar/ranking` render on concentric
   Dunbar tier rings (5/15/50/150/500); tier 1500 MUST NOT render as nodes — it renders
   as a dashed periphery ring carrying only its count. The ranking endpoint MUST rank
   only living person entities: a ranked row whose entity is not a currently-active
   `person` in `public.entities` (a merged, reclassified, or archived ghost carried by
   the memory-module dunbar facts) MUST be dropped, never rendered as "Unknown".
2. Each ring carries an honest capacity label (`<count>/<tier>`); over-capacity renders
   amber. A right-flank overlay repeats the per-tier capacity meters; a left-flank
   "Worth attention" overlay lists at most 5 contacts past their per-tier reach-out
   cadence, ordered by tier-weighted urgency (attention flows inward), each carrying the
   reason (`tier N · Xd since contact`).
3. Staleness renders as node desaturation (the read-time freshness axis); a manually
   pinned tier renders as a dashed border on the mark.
4. **Dimension halo.** Non-person entities render as a segmented band just past the
   periphery ring, one arc per entity type in a fixed clockwise order
   (organization / place / other), fed by `GET /api/relationship/plex/halo`. Each arc
   holds that type's top-N satellites ranked by most-recent fact `last_seen` across
   BOTH triple directions; a truncated arc's label MUST own up to its cap
   (`<shown>/<total>`), and the 12 o'clock notch stays clear. Satellite marks use the
   canonical EntityMark type language (type glyph + category hue); Dunbar-axis encodings
   (tier hue ramp, drag-to-retier) MUST NOT apply to them. Hovering a person spotlights
   threads to their satellites; hovering a satellite spotlights its linked people (edges
   ship with the halo payload — no per-hover fetch); clicking a satellite re-centres the
   Plex on it; clicking an arc label opens `/entities/index?type=<entity_type>`.

**Neighbour mode (`?center=<entity_id>`):**

5. The centred entity's neighbours (from `GET /api/relationship/entities/{id}/neighbours`
   with `rank=weight`) fan into angular sectors, one per relational predicate; heavier
   neighbours sit closer, and per-predicate ranked-truncation remainders render as a
   `+N` affordance. Edge opacity carries assertion confidence; node desaturation carries
   staleness — the two manifesto axes MUST use separate visual channels. A peer appearing
   in both directions of one predicate MUST render once (the heaviest row wins). Each
   neighbour entry carries its `entity_type` (from the `public.entities` join; null on a
   registry miss) and non-person neighbours MUST render with their EntityMark type glyph,
   not person initials.
6. A right-flank dossier renders the centred entity: identity header (type, tier, pin
   state, last seen), 90-day activity sparkline, upcoming core dates, literal facts, and
   latest interactions per channel.

**Navigation and interaction (both modes):**

7. Clicking a mark re-centres the Plex; the previous centre pushes onto a `?trail=`
   parameter (oldest first) rendered as a clickable hop-trail breadcrumb. Re-centring on
   the owner resets centre and trail. Esc pops one hop; Enter opens the centred record;
   keyboard bindings MUST be scoped to the canvas container, never window-global.
8. Wheel zooms toward the cursor (clamped); dragging empty canvas pans; `0` and a
   visible affordance reset the camera; wheel over a flank overlay scrolls the overlay,
   not the camera. Outer-tier name labels fade in past the zoom threshold.
9. Dragging a person to another ring pins their Dunbar tier (the manifesto's manual
   override) via the dunbar-tier update endpoint; the drop-target ring highlights during
   the drag; the hover card and dossier expose an unpin affordance.
10. Hovering a mark opens a micro-dossier card (type, tier, days since contact, 90-day
   sparkline, open/unpin actions); in owner mode hover also spotlights the hovered
   person's edges to other visible contacts while unconnected marks recede.
11. **Find-as-you-type.** Typing printable characters on the focused canvas builds a
   client-side query over every mark on the current canvas (owner rings + halo, or
   neighbour fan); matching marks stay lit with labels while non-matches recede, and a
   status line reports the match count. Backspace edits the query, Esc clears it (and
   only once cleared does Esc fall through to popping a hop), and Enter re-centres on the
   best match (earliest substring, then shortest name). The query MUST reset on any hop.
   The find dimming overrides the hover spotlight so the two never fight.

**Retired-route redirects:** `/entities/hop?center=<id>&trail=<csv>` MUST redirect to
`/entities` preserving both params; `/entities/columns?path=a,...,z` MUST redirect to
`/entities?center=z&trail=a,...,y`; `/entities/social-map` MUST redirect to `/entities`.

#### Scenario: Owner plex renders rings, periphery count, and attention rail
- **WHEN** a user navigates to `/entities` with a populated Dunbar ranking
- **THEN** contacts in tiers 5-500 MUST render as marks on their tier rings
- **AND** tier-1500 contacts MUST appear only as a periphery count
- **AND** the attention rail MUST list at most 5 tier-weighted overdue contacts with reasons

#### Scenario: Re-centring builds a trail and the owner resets it
- **WHEN** the user clicks contact A, then A's neighbour B, then the owner mark
- **THEN** after the first click the URL MUST carry `?center=A`
- **AND** after the second `?center=B&trail=A`
- **AND** after the owner click the URL MUST carry neither `center` nor `trail`

#### Scenario: Hop and Columns deep links carry over
- **WHEN** a request reaches `/entities/hop?center=X&trail=Y` or `/entities/columns?path=a,b,c`
- **THEN** the former MUST land on `/entities?center=X&trail=Y`
- **AND** the latter MUST land on `/entities?center=c&trail=a,b`

#### Scenario: Confidence and staleness use separate channels
- **WHEN** the plex is centred on an entity whose neighbours vary in `conf` and `last_seen`
- **THEN** edge opacity MUST vary with `conf`
- **AND** node desaturation MUST vary with the staleness band
- **AND** neither axis MUST reuse the other's visual channel

#### Scenario: Find-as-you-type lights matches and jumps on Enter
- **WHEN** the canvas is focused and the user types a substring of a visible mark's name
- **THEN** marks whose name contains the query MUST stay lit with labels while the rest recede
- **AND** a status line MUST report the match count
- **AND** Enter MUST re-centre on the best match (earliest substring, then shortest name)
- **AND** Esc MUST clear the query before it pops a hop, and a hop MUST reset the query

#### Scenario: Dunbar ranking drops non-person ghosts
- **WHEN** the dunbar ranking carries a ranked row for an entity that has been merged,
  reclassified to a non-`person` type, or archived out of `public.entities`
- **THEN** that row MUST NOT render as a plex node
- **AND** it MUST NOT appear as an "Unknown" mark on any ring

### Requirement: Entity Concentration view (`/entities/concentration`)

The frontend SHALL render a balance-sheet view of weight aggregation per predicate at
`/entities/concentration`. The page MUST:

1. Accept `?pred=<predicate>` (default: `knows`). Tabs flip the active predicate.
2. Render a sorted list: rows are entities, columns are `weight` (sum of edge weights for
   that predicate), `share` (weight / total), `last_seen`. Tabular nums; no count-up animation.
3. Render a header rollup: `total`, `top3Share`.
4. Tabs are NOT hardcoded to four predicates — the predicate set is enumerated from the
   `predicate_registry` filtered to relational predicates (resolves Phase 1 Open Question 8).
   Zero-count predicates MUST be hidden behind a quiet `N empty hidden` note; a zero-count
   predicate stays visible while it is the active deep link.
5. Render inside `<Page archetype="overview">` with SubpageTabs Concentration active, as
   hairline sections without card chrome.

Data source: `GET /api/relationship/entities/concentration?pred=<predicate>`.

#### Scenario: Predicate tabs are enumerated from registry
- **WHEN** the page loads with `relationship.entity_predicate_registry` containing five relational
  predicates (`knows`, `family-of`, `partner-of`, `colleague-of`, `co-attended`)
- **THEN** the Concentration page MUST render one tab per non-zero-count predicate
  (NOT a hardcoded four), hiding zero-count predicates behind the `empty hidden` note
- **AND** the active tab MUST be `knows` if no `?pred=` is supplied

#### Scenario: top3Share and total render in tabular nums
- **WHEN** the page renders with at least three entities holding non-zero `weight` for
  `predicate='knows'`
- **THEN** the header rollup MUST show `total` (sum of all weights) and `top3Share`
  (top-3-sum / total) using `font-variant-numeric: tabular-nums`
- **AND** no count-up animation MUST be applied to the values

### Requirement: Entity detail Editorial / Workbench mode toggle

The entity detail page at `/entities/:entityId` SHALL render in one of two modes: **Editorial** (default) or **Workbench**.
The unified ActivityTimeline is present in Editorial mode. In Workbench mode
it is replaced by the ProvenanceGrid, which surfaces every provenance column in
a dense, sortable grid. The toggle also changes how the header and contact
facts are rendered.

**Editorial mode** is the default and MUST:
- Use `<Page archetype="editorial">`, rendering the entity canonical_name in
  the Display tier of the `dashboard-design-language` Type System.
- Hide provenance metadata (`conf`, `src`, `weight`, `verified`, `primary`)
  from row chrome. Provenance is still loaded into the response; only the
  visual rendering hides it.
- Render contacts grouped by predicate (`has-email`, `has-phone`, ...). A
  person with three emails MUST render three rows, primary first; never
  collapsed to "the email."
- Render the voice gloss in `Source Serif 4` italic, one line under the
  canonical name. **The gloss text MUST be a canned string** selected by
  `(tier, state, category)` — see Requirement: Detail-page voice gloss source.

**Workbench mode** MUST:
- Use `<Page archetype="overview">` with the standard page heading; the
  Display tier is forbidden in this mode.
- Surface every provenance column (`conf`, `src`, `lastSeen`, `weight`,
  `verified`, `primary`) on every row. The same data record drives both
  modes.
- Render contacts as a dense predicate+value+provenance grid; sortable by
  any column.

**Mode persistence and toggle UI:**
- The mode toggle is an icon button in the Page shell's actions slot.
- The mode persists in `localStorage` under the key `entities.detail.mode`.
- Missing, invalid, or unsupported values in `localStorage` MUST default to
  `editorial`.
- `?mode=workbench` URL parameter overrides `localStorage` for the current
  page load only; toggling via the UI updates both URL and `localStorage`.

**Forget affordance (binding):**
- Both modes MUST surface a "Forget" action (accessible name "Forget this
  entity") in the Page header actions (NOT a kebab menu). Clicking opens a
  "Forget this entity?" confirm dialog stating that forgetting retracts all
  associated facts, permanently removes the entity, and cannot be undone,
  before the destructive request.

#### Scenario: Editorial is default, mode persists

- **WHEN** a user lands on `/entities/<uuid>` with no `localStorage` value
- **THEN** Editorial MUST render with the Display-tier headline
- **WHEN** the user toggles to Workbench
- **THEN** `localStorage["entities.detail.mode"]` MUST be set to `workbench`
- **AND** subsequent loads MUST render Workbench until toggled back

#### Scenario: Three emails render three rows in both modes

- **WHEN** an entity has three `has-email` triples (primary + two secondary)
- **THEN** Editorial MUST render three rows under the "Email" predicate group,
  primary first
- **AND** Workbench MUST render three rows in the contacts grid, sorted by
  `primary DESC`
- **AND** neither mode MUST collapse to a single "Email" row

### Requirement: Entity curation queue (Index right rail)

The Index page (`/entities`) right rail SHALL render the curation queue — a single
union view of entities needing operator attention. The queue MUST source from
`GET /api/relationship/entities/queue` and render three sections:

1. **Unidentified** — entities with `metadata->>'unidentified' = 'true'`. Actions
   per row: promote (give canonical_name), dismiss, merge.
2. **Duplicate candidate** — entity pairs detected via shared triples (e.g. same
   `has-email` value across two entities). Each row shows both entities, the reason
   ("shared email: alice@x" — deterministic string, no LLM), a similarity score.
   Action: merge (`POST /api/relationship/entities/{id}/merge`).
3. **Stale** — entities whose most-recent triple `last_seen` is older than 365 days.
   Action: refresh (re-add a triple) or archive.

The rail MUST:
- Be the ONLY surface where state colour (amber for unidentified/duplicate, dim for
  stale) appears on the Index page. State colour MUST NOT leak into Index rows
  (per Brief §0 success criterion).
- Collapse to a single serif-italic line ("Nothing waiting.") when all three sections
  are empty (per Brief §0 "right rail never shows a count of zero").
- Update optimistically on action (no full page reload).

Section ordering: Unidentified → Duplicate-candidate → Stale.

#### Scenario: Queue rail is the only source of state colour on Index
- **WHEN** the Index page renders with both unidentified entities AND populated rows
- **THEN** the queue rail MUST render amber accents on the unidentified entries
- **AND** every row in the main tabular list MUST render neutral hairline-on-neutral
- **AND** no amber/red fill MUST appear in the main list rows

#### Scenario: Empty queue collapses to serif gloss
- **WHEN** all three queue sections are empty
- **THEN** the rail MUST render exactly one serif italic line "Nothing waiting."
- **AND** no zero-count badges MUST be rendered

### Requirement: App-wide Cmd-K Finder

The dashboard SHALL expose an app-wide command palette opened via `⌘K` (macOS) /
`Ctrl-K` (other platforms) on any page. The Finder MUST:

1. Hit exactly one endpoint per keystroke: `GET /api/relationship/entities/search?q=<query>`.
   No other surface MUST call this endpoint; conversely the Finder MUST NOT call any other
   relationship endpoint to assemble results.
2. Resolve entities first, then other record kinds (per Phase 1 Open Question 14).
3. Show results in <300ms for local datasets (Brief §0 success criterion).
4. Search across: entity canonical_name, aliases, contact-fact values
   (`has-email | has-phone | has-handle | has-address`), and predicate labels.
5. Render keyboard-driven (arrow keys navigate; Enter opens detail; Esc closes).
6. Render kbd capsules in mono (KbMono primitive).

**Ranking is rule-based per `prompts/07-finder.md §7.5`:**
- Exact prefix match on canonical_name → score 100
- Substring match on canonical_name → score 80
- Exact match on alias → score 70
- Match on contact-fact value (email/phone/handle/address) → score 70
- Substring match on predicate label → score 30
- Tie-break by `lastSeen DESC`, then `tier ASC`.

**No embedding service, no reranker LLM, no model call at any stage of Finder
ranking in v1** — see Requirement: Finder is deterministic.

**Reconciliation against existing `/api/search`:** the top-level `/api/search` (RFC 0007:122)
returns a grouped `SearchResults` shape covering sessions/state/contacts. The entity Finder
endpoint is intentionally separate — scoping ranking logic to the relationship butler
preserves schema isolation. The top-level `/api/search` MAY later add an `entities` group
that fans out to this endpoint, but that is out of scope here.

#### Scenario: Finder returns ranked entities within 300ms
- **WHEN** a user presses ⌘K from any page and types "alice"
- **THEN** the Finder MUST call `GET /api/relationship/entities/search?q=alice` exactly once per keystroke
- **AND** results MUST render in <300ms for a local dataset of <10000 entities
- **AND** entities MUST appear before other result kinds

#### Scenario: Finder matches contact-fact values
- **WHEN** the query is "alice@example.com" and a triple
  `(entity=X, has-email, "alice@example.com")` exists
- **THEN** entity X MUST appear in the results with `matchedOn: "has-email"` populated

### Requirement: Dispatch design language token discipline

All six entity routes (`/entities`, `/entities/hop`, `/entities/columns`, `/entities/concentration`, `/entities/social-map`, `/entities/:entityId`) SHALL follow the token, colour and font rules of `dashboard-design-language`. In particular they MUST NOT define CSS custom properties outside `frontend/src/index.css`, and MUST NOT use hex colour literals in relationship or entity-page components, except in `frontend/src/lib/entity-model.ts` and the predicate-catalog UI.

#### Scenario: Token discipline applies to canonical entity detail route

- **WHEN** code review compares any component rendered at `/entities/:entityId`
- **THEN** the component MUST NOT introduce new CSS custom properties outside `frontend/src/index.css`
- **AND** the component MUST NOT use hex color literals in `frontend/src/components/relationship/*` or `frontend/src/pages/entities/*`

### Requirement: Provenance contract — every fact carries its origin

Every entity-scoped endpoint MUST include provenance fields on every triple it returns.
The affected endpoints are: `/api/relationship/entities/{id}/contacts`,
`/api/relationship/entities/{id}/neighbours`,
`/api/relationship/entities/concentration`,
`/api/relationship/entities/queue`,
`/api/relationship/entities/{id}/{notes,interactions,gifts,loans,timeline}`,
and `/api/relationship/entities/search`. Provenance fields are defined in the
`relationship-facts` capability spec:
- `src` (TEXT, NOT NULL): butler that wrote the fact.
- `conf` (FLOAT 0..1, NOT NULL): confidence score, default 1.0 for owner-authored.
- `last_seen` (TIMESTAMP, NULLABLE): most recent observation of the triple.
- `weight` (INT, NULLABLE): aggregation weight for relational predicates.
- `verified` (BOOL, NOT NULL, default false): owner-confirmed flag.
- `primary` (BOOL, NULLABLE): primary-of-kind flag (for multi-valued contact predicates).
- UI rendering MAY hide these fields (Editorial mode); the API MUST NOT silently drop
  or omit them. Omission is a contract violation (per Brief §0 binding intent).
- **Envelope reconciliation (R1 D2):** success responses from all new entity endpoints are
  unwrapped per the relationship-domain convention (`rfcs/0007:88-91` exemption from the
  default envelope). Error responses MUST be wrapped per `rfcs/0007:75-87` so the `code`
  discriminator (`owner_required`, `entity_not_found`, etc.) is uniformly available to
  clients regardless of which endpoint raised the error.
- Owned identity-fact projections SHALL also carry explicit content authority, original author availability and confirmation_status, retaining raw verified and all old provenance keys. Identity rendering SHALL say Reported by <actual canonical sender>, Reported by an unknown sender, Recorded by the system, or Author unknown (legacy). Subject/src/body actor SHALL not be substituted for reporter. Owner confirmation SHALL be distinct from confidence, staleness and original authorship. Optional shared rendering extensions SHALL preserve narrative-memory consumers. Candidate reports SHALL appear only in protected review with no tel/mailto/send/preferred-channel affordance.
- Owned identity responses SHALL distinguish `owner_asserted`, `owner_confirmed`, `legacy_verified` and `unconfirmed` confirmation status; raw legacy verification SHALL display "Legacy verification: author unknown" without an owner badge. Core-date identity projections SHALL retain the same attribution fields.
- A deleted reporter SHALL be rendered as Reported by an unknown sender (author deleted), with explicit deleted author availability and no identity/navigation/send link. The immutable original ID SHALL remain an inert provenance token; projections SHALL not join it to a recreated entity or substitute subject, owner, src, caller actor or a copied old name. Forgotten/merged unavailability and unresolved/system/legacy states SHALL remain distinguishable.

ID: REQ-dashboard-relationship-003
Source: bu-s11n0s.2 original Outcome/S1–S4; heart-and-soul/security.md; Relationship MANIFESTO.md; adopted dashboard-owner-auth and existing capability contract
Scope: v1-mandatory

#### Scenario: Provenance fields are present on every triple response
- **WHEN** any of the listed entity-scoped endpoints returns at least one triple-derived
  row to the client
- **THEN** every row MUST include the keys `src`, `conf`, `last_seen`, `weight`,
  `verified`, and `primary` (nullable values are explicit, never omitted)
- **AND** the API response MUST NOT silently drop any provenance field
- **AND** UI code MAY choose not to render the fields in Editorial mode, but the API
  contract is unaffected by render choice

#### Scenario: Error envelope carries `code` discriminator
- **WHEN** an entity-scoped endpoint returns a non-2xx response (for example 403
  `owner_required` or 404 `entity_not_found`)
- **THEN** the error payload MUST be wrapped per `rfcs/0007:75-87` with a `code` field
- **AND** clients MUST be able to dispatch on `code` uniformly across all entity endpoints

#### Scenario: Reporter and confirmation are separate

- **WHEN** a third-party report about another person is owner-confirmed
- **THEN** every owned identity response/rendering SHALL retain its actual reporter and distinct owner confirmation
- **AND** legacy/system/unknown states SHALL be explicit without guessed owner authorship

#### Scenario: Deleted reporter is unknown without relabelling the fact

- **WHEN** authorized reporter-only hard deletion leaves a surviving owner-confirmed or unconfirmed fact
- **THEN** the protected API and actual identity UI SHALL show deleted-author unknown and retain stored authority, original token and separate confirmation
- **AND** no reporter identity link or guessed/recreated author SHALL appear
- **AND** an independent live-reporter positive SHALL still display its permitted canonical name and link

### Requirement: Entity activity aggregator (cross-butler read surface)

The dashboard API SHALL expose `GET /api/relationship/entities/{id}/activity` as a relationship-owned aggregator over three existing sources: narrative relationship memory, identity and relational triples, and Chronicler episodes. For omitted `source` or `source=all`, it MUST preserve the records already returned by the endpoint while making records written through the existing relationship activity actions visible with their stored text. The optional source selector and its validation/execution/failure matrix are defined by `Entity Shared Chronicles is a bounded view of unified activity`. The following inclusion, fetch, merge, and failure obligations apply only to selected contributions; an unselected contribution MUST NOT execute or affect degradation. Projection, privacy, identity, and sorting rules apply in every mode.
- **Historical source clause, superseded by the effective contract below:** 1. Relationship-domain rows from `relationship.entity_facts` (notes, interactions, life events, gifts, loans, dunbar_tier_override) — tagged `src: 'relationship'`. 2. Chronicler-domain rows tagged with `src: 'chronicler'` (kind: `episode`). This exact prior authority is retained for review and archive safety; it is not an operative instruction to move or dual-write narrative records into the identity store.
- **Narrative Relationship rows:** When Relationship is selected, the response MUST include active rows from the relationship schema's memory-module `facts` store where `entity_id` is the requested entity, `scope = 'relationship'`, and the predicate is `contact_note`, `life_event`, `gift`, `loan`, `dunbar_tier_override`, or matches `interaction_%`. Each row MUST carry `src: 'relationship'`, `store: 'narrative'`, its source UUID as `id`, its exact stored `content` as `summary`, and `ts = COALESCE(valid_at, created_at)`. The `dunbar_tier_override` row is read from this store because the existing tier-override writers persist it there; this amendment does not change that writer or move existing rows.
- **Identity Relationship rows:** When Relationship is selected, the response MUST retain every active row it already exposes from `relationship.entity_facts` where the requested entity is the subject or is the entity-typed object. Each row MUST carry `src: 'relationship'`, `store: 'identity'`, its source UUID as `id`, its exact stored `object` as `summary`, and `ts = COALESCE(observed_at, last_seen, created_at)`. Adding narrative rows MUST NOT drop an existing identity or relational row.
- **Separate local reads:** When Relationship is selected, the two Relationship stores MUST be queried independently and merged after the reads. They MUST NOT be joined or cross-joined to each other. Rows MUST NOT be copied, rewritten, restored, or heuristically deduplicated across stores. The source UUID remains the `id`; consumers MUST treat `(src, store, id)` as the stable source-qualified row identity and MUST NOT assume that `id` alone is globally unique.
- The chronicler rows MUST be fetched **via chronicler's MCP tools** — `chronicler_list_episodes` per RFC 0014:255-258 (the brief named `chronicler_list_events` but RFC 0014 lists only `list_episodes` / `get_episode` / `submit_correction`; Phase 2 chooses to use only currently-listed MCP tools rather than propose a new tool).
- **Chronicler row mapping:** When Chronicler is selected, the MCP call MUST use the requested entity as the participant filter. Each episode MUST carry `src: 'chronicler'`, `store: null`, its episode UUID as both `id` and `episode_id`, `kind: 'episode'`, `summary = COALESCE(canonical_title, title)`, and `ts = COALESCE(canonical_start_at, start_at)`. The Relationship butler MUST NOT substitute a catalog read for the Chronicler MCP call.
- **Hard invariant (mirror `rfcs/0014:178` "Tests MUST exercise the no-LLM invariant for every adapter"):** the relationship butler MUST NOT issue direct SQL into `chronicler.*` schemas. A guardrail test in `roster/relationship/tests/test_chronicler_boundary.py` MUST assert that the `activity` aggregator implementation does not import any `chronicler.*` ORM model and does not contain the substring `FROM chronicler.` or `JOIN chronicler.` in any SQL string.
- **Success projection and authority:** Every returned row MUST carry `id`, `ts`, `kind`, `src`, `store`, `predicate`, `episode_id`, and `summary`, using explicit nulls for fields that do not apply. `summary` is the only new display projection: the response MUST NOT include raw memory metadata, assertion evidence notes, stored sensitivity labels, upstream payloads, or failure text. Existing owner-only authorization for this PII-bearing read MUST remain in force. This read MUST NOT add a database grant, a caller-selected sensitivity ceiling, or wider memory-catalog authority.
- **Merge and pagination:** The merged candidate set MUST include only selected active Relationship rows plus selected successfully read Chronicler episodes. Malformed selected Chronicler rows follow the exclusion and partial-degradation matrix in `Entity Shared Chronicles is a bounded view of unified activity`. It MUST sort by `ts` descending, place null timestamps after timestamped rows, and use `(src, COALESCE(store, ''), id)` ascending as the deterministic tie-break. Offset and limit MUST be applied only after that merge and sort. `total` MUST equal the number of entries in the candidate set before offset and limit; it MUST NOT claim entries an upstream bounded read did not return.
- **Daily bins:** When `bins=daily` is requested with a valid existing `window=<N>d`, the response MUST derive exactly `N` ascending UTC date bins from the same selected merged candidate set before stream pagination. Each entry with a timestamp inside the inclusive UTC window contributes exactly once to its date; out-of-window and null-timestamp entries contribute zero. Quiet dates MUST remain present with `count=0`. With `bins_only=true`, the response MUST omit stream items and totals but MUST retain the same bins and degradation fields. Binning MUST NOT perform another source read or use a different source set from the stream.
- **Chronicler truncation:** The Chronicler read is bounded at 500 episodes with no cursor. Every activity response shape, including `bins_only=true`, MUST carry `chronicler_truncated`, true only when a successful read returned 500 or more episodes, so `total` and bins are lower bounds. It MUST be false (never null) when the contribution is unselected or `degraded=true`; degradation, not this flag, carries "unknown". The Entity detail page MUST state the cap above the stream and label sparkline counts "at least" only when the flag is true.
- **Row doors:** In the Entity detail activity stream, a Chronicler row with a timestamp MUST link to the Chronicles page on its owner-local day with that episode selected; a row without a timestamp MUST NOT link. A `store: 'narrative'` row MUST link to its fact detail page. A `store: 'identity'` row MUST NOT link, because `relationship.entity_facts` ids are not resolvable by the memory fact detail endpoint.
- The Timeline tab (defined above) and the activity aggregator coexist; the Timeline tab renders the aggregator output as the merged stream.

ID: REQ-dashboard-relationship-002
Source: Relationship Butler Role "CRUD-to-SPO migration"; Relationship Facts "Relationship entity facts triple store"; RFC 0006 schema isolation
Scope: v1-mandatory

#### Scenario: Direct activity writes become visible with their stored text

- **WHEN** an owner creates a note, interaction, or gift through the existing entity endpoint and then reads that entity's activity
- **THEN** the activity response MUST contain the persisted row with the same source UUID, the correct predicate family and timestamp, `store: 'narrative'`, and the exact stored content in `summary`
- **AND** the row MUST appear without a dual write or a copied identity-store row

#### Scenario: Narrative update lifecycle returns only the active successor

- **WHEN** an existing gift or loan row is superseded by its current update operation
- **THEN** activity MUST contain the active successor exactly once with its current stored content
- **AND** the superseded row MUST NOT be returned or restored

#### Scenario: Existing identity rows remain visible with their values

- **WHEN** an active `relationship.entity_facts` row names the requested entity as subject or entity-typed object
- **THEN** activity MUST retain that row with `store: 'identity'` and the exact stored object in `summary`
- **AND** adding narrative rows MUST NOT remove, rewrite, or heuristically merge the identity row

#### Scenario: Retracted and superseded rows stay absent

- **WHEN** a relationship row in either local store has validity `retracted` or `superseded`
- **THEN** activity and daily bins MUST exclude that row
- **AND** entity merge and forget operations MUST retain their existing repoint and retraction behavior

#### Scenario: Source-qualified identities prevent cross-store collisions

- **WHEN** two returned rows from different stores have the same UUID value
- **THEN** both rows MUST remain in the response
- **AND** consumers MUST distinguish them by `(src, store, id)` rather than dropping either row

#### Scenario: Activity aggregator merges via MCP only

- **WHEN** `GET /api/relationship/entities/<id>/activity` selects Chronicler (including omitted `source`) and chronicler episodes mention the entity
- **THEN** the aggregator MUST call `chronicler_list_episodes` via MCP with an entity filter
- **AND** chronicler rows MUST appear in the response with `src: 'chronicler'`
- **AND** the response MUST NOT include any row sourced via direct SQL from `chronicler.*`
- **AND** the entity filter MUST be the participant entity filter and each Chronicler row MUST carry `store: null` and its canonical title in `summary`

#### Scenario: Boundary guardrail test passes

- **WHEN** the test suite runs `tests/test_chronicler_boundary.py::test_no_direct_chronicler_sql`
- **THEN** the test MUST scan the relationship router for `FROM chronicler.` / `JOIN chronicler.`
- **AND** the test MUST fail if any such string is found
- **AND** the effective repository path MUST be `roster/relationship/tests/test_chronicler_boundary.py`; the historical path above is retained only as prior-contract provenance
- **AND** it MUST also fail if the two Relationship stores are joined or cross-joined instead of read independently

#### Scenario: Chronicler activity failure is not rendered as inactivity

- **WHEN** the selected Chronicler MCP activity contribution is unavailable, times out, errors, or returns an unreadable response envelope
- **THEN** every response shape selecting that Chronicler contribution MUST set `degraded=true` with the fixed content-blind reason `chronicler_activity_unavailable`
- **AND** the response MAY retain available Relationship activity but clients MUST NOT render its zero counts as a complete inactivity claim
- **AND** a successful selected Chronicler read with zero episodes MUST set `degraded=false` and `degraded_reason=null`
- **AND** every available selected Relationship row MUST remain in the response
- **AND** no upstream exception, response payload, failure tail, or source record content beyond the normal success projection MUST appear in the failure fields

#### Scenario: Successful empty sources remain healthy

- **WHEN** all selected source reads succeed and contain zero readable matching rows
- **THEN** activity MUST return a successful empty candidate set with `degraded=false` and `degraded_reason=null`
- **AND** daily-bin responses MUST contain the requested quiet bins rather than report source failure

#### Scenario: Pagination and daily bins use one merged set

- **WHEN** a merged candidate set contains rows from all three sources and the request applies offset, limit, and daily bins
- **THEN** `total` MUST equal the candidate-set size before stream pagination and the page MUST follow the required deterministic order
- **AND** each in-window candidate row MUST contribute exactly once to the bins regardless of whether it appears on the requested stream page
- **AND** `bins_only=true` MUST return those same bins and degradation fields without stream items or totals

#### Scenario: Non-owner activity read returns no content

- **WHEN** a caller who does not resolve to an owner-role entity requests activity
- **THEN** the response MUST be 403 with `owner_required`
- **AND** it MUST return no narrative summary, identity object, Chronicler title, metadata, or failure detail

### Requirement: Detail-page voice gloss source — canned strings only

Detail-page voice glosses SHALL be canned strings selected by `(tier, state, category)`,
with no LLM call per page load. The gloss types are: the serif italic one-liner under the
canonical name in Editorial mode, and the forget-confirm gloss in both modes. The source of
truth lives at `frontend/src/lib/entity-glosses.ts` as a strict enum keyed on
`(tier, state, category)`.

The enum MUST be exhaustive — every `(tier ∈ {0..5}, state ∈ {active, unidentified,
duplicate-candidate, stale, archived}, category ∈ {person, organization, location, product,
group, email, other})` combination MUST resolve to a non-empty string. Build-time validation
MUST fail if any combination is missing.

#### Scenario: No LLM call during Editorial render
- **WHEN** Editorial detail renders for any entity
- **THEN** zero requests MUST be issued to any LLM provider during the render
- **AND** the gloss text MUST be looked up from `entity-glosses.ts` via a pure function

### Requirement: Finder is deterministic — no LLM ranking

`GET /api/relationship/entities/search` MUST use rule-based ranking only (no embedding service,
no reranker LLM in v1). The rule set is defined in
Requirement: App-wide Cmd-K Finder above. No model call MAY appear in the request handler path
of `/api/relationship/entities/search`.

#### Scenario: Finder handler issues zero LLM calls
- **WHEN** a Finder query is processed
- **THEN** the handler MUST NOT call any LLM provider
- **AND** the handler MUST NOT call any embedding service
- **AND** ranking MUST be computed purely from string-matching and `last_seen / tier` tie-breaks

### Requirement: Contact routes are compatibility aliases

The routes `/contacts` and `/contacts/:contactId` SHALL remain compatibility aliases, not
canonical pages. Both MUST replace-navigate to `/entities/index?has=contact`. Because the retired
`public.contacts` identity and its per-contact resolver no longer exist, the detail alias MUST NOT
invent an entity ID, render a not-found claim about the legacy ID, or revive the retired contact
detail page. Owners reach canonical `/entities/:entityId` details from the entity index.

#### Scenario: Contact index URL redirects to the filtered entity index

- **WHEN** a user navigates to `/contacts`
- **THEN** the client MUST replace-navigate to `/entities/index?has=contact`

#### Scenario: Legacy contact detail URL falls back to the filtered entity index

- **WHEN** a user navigates to `/contacts/abc-123-uuid`
- **THEN** the client MUST replace-navigate to `/entities/index?has=contact`
- **AND** it MUST NOT claim that `abc-123-uuid` resolved to an entity

### Requirement: Pending identities queue on the entity index

The entity index page (`/entities/index?has=contact`) SHALL display a "Pending
Identities" section listing all contacts with
`metadata.needs_disambiguation = true`. This section MUST appear above the
main entity table when pending contacts exist.

#### Scenario: Pending identities displayed

- **WHEN** a user navigates to `/entities/index?has=contact` and 2 temporary
  contacts exist with `metadata.needs_disambiguation = true`
- **THEN** a "Pending Identities" section MUST appear above the entity table
- **AND** each pending contact MUST display the contact's name, source
  channel, source value, and creation date

#### Scenario: Merge action on pending identity

- **WHEN** the user clicks "Merge" on a pending identity
- **THEN** a dialog MUST open with a contact search/select input
- **AND** the user MUST be able to search existing contacts by name
- **AND** selecting a contact and confirming MUST call the merge API
- **AND** the pending identity MUST disappear from the queue after successful
  merge

#### Scenario: Confirm as new action on pending identity

- **WHEN** the user clicks "Confirm as new" on a pending identity
- **THEN** the `needs_disambiguation` flag MUST be removed from the contact's
  metadata
- **AND** the contact MUST move to the main entity table

#### Scenario: Archive action on pending identity

- **WHEN** the user clicks "Archive" on a pending identity
- **THEN** the contact's `listed` MUST be set to `false`
- **AND** the pending identity MUST disappear from the queue

#### Scenario: No pending identities

- **WHEN** no contacts have `metadata.needs_disambiguation = true`
- **THEN** the "Pending Identities" section MUST NOT be displayed

### Requirement: Entity-level tab write endpoints

The dashboard API SHALL expose entity-keyed `POST` endpoints for notes,
interactions, and gifts, writing to the same `facts` rows the matching tab GET
endpoints read. Each write MUST set `scope = 'relationship'` and the target
`entity_id`, and MUST NOT create a parallel store, a shadow table, or a
contact-keyed row the entity tab GETs cannot see.

The endpoints are:

| Endpoint | Predicate written | Success |
|---|---|---|
| `POST /api/relationship/entities/{id}/notes` | `contact_note` | 201 with the note shape from the notes tab mapping |
| `POST /api/relationship/entities/{id}/interactions` | `interaction_<type>` | 201 with the interaction shape from the interactions tab mapping |
| `POST /api/relationship/entities/{id}/gifts` | `gift` | 201 with the gift shape from the gifts tab mapping |

All three MUST enforce the Clause 12a owner gate, MUST return 404 when the
entity UUID does not exist in `public.entities`, MUST return 422 when the
required text field is absent or blank after trimming, and MUST return 409 with
`existing_id` when an identical record already exists for that entity inside the
writer's duplicate window. A rejected write MUST NOT create a fact.

Because the readers already tolerate contact-keyed subjects, `note_list` and
`gift_list` MUST match both the `contact:` and `entity:` subject forms so a
record written through the dashboard remains visible to the MCP tools.

#### Scenario: Note write is readable from the notes tab

- **WHEN** an owner calls `POST /api/relationship/entities/{id}/notes` with a non-blank `content`
- **THEN** the response status MUST be 201 with the note shape
- **AND** a `contact_note` fact MUST exist with that entity's `entity_id` and `scope = 'relationship'`
- **AND** `GET /api/relationship/entities/{id}/notes` MUST return it

#### Scenario: Interaction write records the requested type

- **WHEN** an owner calls `POST /api/relationship/entities/{id}/interactions` with `type = "call"`
- **THEN** the stored predicate MUST be `interaction_call`
- **AND** the response `type` MUST be `"call"`

#### Scenario: Non-owner write is refused before any fact is created

- **WHEN** a caller who does not resolve to an owner-role entity calls any of the three endpoints
- **THEN** the response status MUST be 403 with `{ code: 'owner_required' }`
- **AND** no fact MUST be written

#### Scenario: Blank input is rejected, duplicates are reported

- **WHEN** the required text field is blank or whitespace only
- **THEN** the response status MUST be 422 and no fact MUST be written
- **WHEN** the identical record already exists for that entity inside the duplicate window
- **THEN** the response status MUST be 409 and the body MUST carry `existing_id`

### Requirement: Entity operator verb rail

Entity detail and the Plex dossier SHALL each render one operator verb rail
offering `log-interaction`, `gift-idea`, and `note`, writing through the
endpoints above.

The rail MUST report the real state of a write and nothing more: a pending write
MUST read as pending rather than as success, a completed write MUST appear only
after the server confirms it, and a refusal MUST surface one plain sentence
naming the actual cause -- duplicate, owner-only, missing entity, or invalid
input -- rather than a raw error payload or a silent no-op.

The rail MUST offer no send affordance for any verb.

#### Scenario: Verb writes appear only once confirmed

- **WHEN** the owner submits any verb form
- **THEN** the rail MUST show a pending state while the request is in flight
- **AND** MUST NOT show the record as saved until the server confirms it

#### Scenario: Refusals are legible

- **WHEN** a write is refused as a duplicate, for owner-only authorization, for a missing entity, or as invalid input
- **THEN** the rail MUST show one sentence naming that cause
- **AND** MUST NOT render a raw error object or leave the form silently unchanged

### Requirement: Owner-admitted candidate Adopt door

The entity contact card SHALL expose an accessible exact Adopt and Reject door for candidate reports through the mounted protected API. Central actual auth/unsafe CSRF/Origin admission precedes body/domain access; the operation SHALL validate live owner/subject/candidate version/collision and commit one reporter-preserving receipt with its domain effects. Pending,401,409,network loss and unknown acknowledgement SHALL remain honest; no automatic replay after login or guessed success. Reporter/confirmation/legacy labels SHALL not create sending authority.

ID: REQ-dashboard-relationship-004
Source: bu-s11n0s.2 original Outcome/S1–S4; heart-and-soul/security.md; adopted owner-auth request admission; existing relationship/entity contracts
Scope: v1-mandatory

#### Scenario: Adopt door reflects actual receipt

- **WHEN** the owner activates the candidate Adopt control
- **THEN** only that row SHALL show pending until a committed receipt/readback is known
- **AND** success SHALL refresh relevant facts/contact/routing queries while preserving reporter

#### Scenario: Denied or interrupted action remains honest

- **WHEN** auth refuses, a collision/stale version returns409 or commit acknowledgement is lost
- **THEN** the card SHALL retain the report and actual refusal/unknown state
- **AND** it SHALL not claim saved, silently retry or expose candidate send affordances

### Requirement: Meeting Prep attendee door preserves Calendar query context

Meeting Prep SHALL render an attendee with a nonempty `entity_id` as a link to
the canonical `/entities/{entity_id}` route. The entity ID MUST be URI encoded,
and the link MUST append the complete current Calendar `location.search`
unchanged, including repeated and currently unknown query pairs. An empty query
MUST produce no trailing `?`.

If retained or test-supplied data has a missing or blank `entity_id`, Meeting
Prep MUST render the attendee name as plain text and MUST NOT create a broken
entity link. Activating the link MUST perform no fetch, mutation, LLM call, or
other effect beyond ordinary client navigation.

#### Scenario: Resolved attendee opens the canonical entity with query preserved

- **WHEN** Meeting Prep renders entity `65e9b763-5e57-4e48-90a8-1e49f451789b` from `/calendar?view=user&range=week&anchor=2026-09-06&overlays=1`
- **THEN** the attendee name MUST link to `/entities/65e9b763-5e57-4e48-90a8-1e49f451789b?view=user&range=week&anchor=2026-09-06&overlays=1`
- **AND** no new internal link MUST target the retired `/butlers/relationship/entities/...` route

#### Scenario: Repeated and unknown Calendar query pairs survive the door

- **WHEN** the current Calendar query contains repeated or currently unknown pairs
- **THEN** the attendee link MUST preserve all pairs in their current order
- **AND** the link MUST NOT reduce the query to a hardcoded allowlist

#### Scenario: Unresolved attendee remains noninteractive

- **WHEN** legacy or test-supplied Meeting Prep data has no nonblank `entity_id`
- **THEN** the attendee name MUST remain plain text
- **AND** activation MUST NOT navigate to an empty or fabricated entity route

### Requirement: Entity Shared Chronicles is a bounded view of unified activity

`GET /api/relationship/entities/{id}/activity` SHALL accept an optional
`source` query parameter with values `all`, `relationship`, or `chronicler` and
default `all`. Query validation MUST reject any other value with HTTP 422
before either source fetch begins. After the existing owner and entity gates,
the selected source MUST control execution as follows. This selector extends
`Entity activity aggregator (cross-butler read surface)` as rebuilt in this
same artifact from the separately proposed source-union contract. Relationship
means both active local stores (narrative and identity), read independently;
it never means only the identity store. That source-union contract at PR #4058
`652257065e7fda464979f6ce2bd76075052e4d78` must be adopted first and integrated before this derivative is integrated.
Its row projection, source-qualified identity, ordering, and default `all`
behavior remain binding; this requirement adds no second activity authority:

| `source` | Source work | Successful response | Selected-source failure |
|---|---|---|---|
| omitted or `all` | Fetch Relationship facts and Chronicler episodes. | Merge both selected contributions. | A Relationship fetch failure retains the existing non-2xx request failure. A total or partial Chronicler failure returns the readable selected rows with `degraded=true` and `degraded_reason="chronicler_activity_unavailable"`. |
| `relationship` | Fetch Relationship facts only. The endpoint MUST NOT acquire a Chronicler client or call a Chronicler tool. | Return only Relationship rows with `degraded=false` and `degraded_reason=null`, regardless of Chronicler availability. | A Relationship fetch failure returns a non-2xx request failure and MUST NOT return an empty success. |
| `chronicler` | Fetch Chronicler episodes only. The endpoint MUST NOT query Relationship activity facts. | Return only readable Chronicler rows. | A total or partial Chronicler failure returns any readable Chronicler rows with `degraded=true` and `degraded_reason="chronicler_activity_unavailable"`; no readable rows returns the same degraded response with `items=[]`. |

For a selected Chronicler contribution, a non-object row, a missing or invalid
episode UUID, or a missing or unparseable selected timestamp is a malformed
row. The selected timestamp is `canonical_start_at` when that field is
nonempty, otherwise `start_at`. One or more malformed rows MUST make the
contribution partially failed: the endpoint MUST exclude those rows, retain
every readable row, and set the fixed Chronicler degraded state. A null title
is valid and uses the documented display fallback; it is not malformed. A
successful selected source with zero rows is the only source-empty result.

Source filtering MUST occur before total calculation, daily binning, ordering,
and the existing `limit`/`offset` slice. `total` MUST count the full selected
readable candidate set actually returned by the selected bounded source reads,
not unseen upstream history, before pagination. With `bins=daily`, bins MUST be computed from
that same full selected readable set before pagination; `limit` and `offset`
govern only returned stream items and MUST NOT truncate bin input. With
`bins_only=true`, the selected-source execution and degraded matrix still
applies, while stream items and totals are omitted as required by the aggregator. Omitting `source`, or
passing `source=all`, MUST otherwise preserve the existing unified response and
its Relationship plus Chronicler contributions. For every source mode,
selected readable entries MUST be ordered by
`ts DESC NULLS LAST, (src, COALESCE(store, ''), id) ASC` before pagination.

For `source=chronicler`, the endpoint MUST return the existing unwrapped
`ActivityResponse` shape and only entries with `src="chronicler"`,
`kind="episode"`, `store=null`, nullable `summary`, and the episode timestamp in `ts`.
`episode_id` MUST equal the `id` field on that same activity row, which is the
Chronicler episode UUID; it MUST NOT equal the route's entity UUID merely
because that entity selected the episode. Existing validation remains: `limit`
defaults to 50 and is constrained to `1..200`; `offset` defaults to 0 and MUST
be nonnegative. Every mode MUST retain the aggregator's full row projection
and use `(src, store, id)` as stable row identity; UUID alone is not globally
unique across the selected stores. Chronicler episode navigation still uses
`episode_id`, which equals that Chronicler row's `id`; adding `store` does not
change the episode door. Equal timestamps MUST use the same ascending source
tuple in mixed-source pages and the Chronicler-only preview, never `id DESC`.
A stable candidate set produces stable offset pages; concurrent source writes
or a changed upstream bounded set do not imply a snapshot across requests.

Entity detail SHALL request `source=chronicler&limit=5&offset=0` and render at
most five rows in a section named `Shared Chronicles`. This section is a
preview of Chronicler entries that remain part of the unified activity
contract. It MUST NOT replace, filter, or remove the existing unified
ActivityTimeline requirement, and it MUST NOT be credited as satisfying any
pre-existing gap between that requirement and the current entity-page wiring.
Duplicate presentation of a previewed episode in the required unified history
is intentional.

Relationship MUST obtain Chronicler activity only by calling
`chronicler_list_episodes(participant_entity_id=<entity-id>)` through MCP. The
entity page MUST NOT call the full `/api/chronicler/episodes` response for this
summary, and Relationship MUST NOT read `chronicler.*` through SQL or another
direct schema path. The summary MUST render only corrected title, date, and the
episode door; it MUST NOT render episode payload, source reference,
participant IDs, correction notes, privacy metadata, or another unlisted
field. The new source filter MUST narrow the returned contribution and MUST
NOT replace `participant_entity_id` with the legacy owner-only `entity_id`
filter; organizer and participant links remain eligible.

#### Scenario: Five most recent shared episodes render as a preview

- **WHEN** a known entity has more than five readable Chronicler episodes and the entity detail page loads
- **THEN** the page MUST request `source=chronicler&limit=5&offset=0`
- **AND** exactly the first five rows in `ts DESC NULLS LAST, (src, COALESCE(store, ''), id) ASC` order MUST render with date, corrected title, and episode door
- **AND** a null title MUST render as `Untitled episode`

#### Scenario: Successful zero is the only Shared Chronicles empty state

- **WHEN** the filtered activity response is valid, has `degraded=false`, and has `items=[]`
- **THEN** Shared Chronicles MUST render `No shared episodes yet.`
- **AND** it MUST NOT render a degraded note

#### Scenario: Unavailable or incomplete Chronicler evidence is not empty history

- **WHEN** the filtered activity request fails, times out, is unreadable, or returns `degraded=true`
- **THEN** Shared Chronicles MUST render a `SourceDegradedNote` naming `Shared Chronicles`
- **AND** it MUST suppress `No shared episodes yet.`
- **AND** any valid returned rows MAY remain visible but MUST NOT be presented as complete history
- **AND** the ActivityTimeline and all other entity sections MUST remain usable

#### Scenario: Mixed readable and malformed Chronicler rows degrade honestly

- **WHEN** a selected Chronicler result contains at least one readable episode and at least one malformed row
- **THEN** the readable episode MUST remain in the response and the malformed row MUST be excluded
- **AND** the response MUST set `degraded=true` with `degraded_reason="chronicler_activity_unavailable"`
- **AND** neither the item list, total, nor bins MUST be presented as complete evidence

#### Scenario: Relationship-only selection does not execute Chronicler

- **WHEN** `source=relationship` is requested while Chronicler is unavailable
- **THEN** no Chronicler client acquisition or tool call MUST occur
- **AND** a successful Relationship read MUST return only Relationship rows with `degraded=false`
- **AND** daily bins, total, ordering, and pagination MUST use only the Relationship rows

#### Scenario: Chronicler-only selection does not execute Relationship activity

- **WHEN** `source=chronicler` is requested
- **THEN** no Relationship activity-fact query MUST occur after the owner and entity gates
- **AND** daily bins, total, ordering, and pagination MUST use only readable Chronicler rows
- **AND** a Relationship activity-source failure MUST NOT affect this response

#### Scenario: All-source selection retains source-specific failure behavior

- **WHEN** `source=all` or no `source` is requested
- **THEN** both Relationship and Chronicler contributions MUST be selected
- **AND** a Relationship fetch failure MUST retain the existing non-2xx request failure
- **AND** a total or mixed-row Chronicler failure MUST retain readable selected rows in the fixed Chronicler degraded response

#### Scenario: Invalid source is rejected before execution

- **WHEN** a client requests `source=unknown`
- **THEN** the API MUST return HTTP 422
- **AND** neither the Relationship activity fetch nor Chronicler client/tool path MUST execute

#### Scenario: Source selection precedes bins and pagination

- **WHEN** `source=chronicler&bins=daily&limit=2&offset=1` is requested against more than three readable Chronicler rows plus Relationship rows
- **THEN** `total` MUST count every readable Chronicler row and exclude every Relationship row
- **AND** daily bins MUST be computed from every readable Chronicler row before the page slice
- **AND** returned stream items MUST be the second and third rows after `ts DESC NULLS LAST, (src, COALESCE(store, ''), id) ASC` ordering
- **AND** no Relationship row MUST contribute to items, total, or bins

#### Scenario: Equal timestamps and cross-store UUID collisions remain deterministic

- **WHEN** the selected candidate set contains equal timestamps and the same UUID in narrative, identity, and Chronicler stores
- **THEN** every selected row MUST survive with its `(src, store, id)` identity
- **AND** stream pages MUST sort by `ts DESC NULLS LAST` followed by `(src, COALESCE(store, ''), id) ASC`, including when the set is narrowed to one source
- **AND** a stable candidate set MUST produce the same pages without dropping or merging a colliding row
- **AND** the first-five preview MUST use that same ordering while its door still targets the Chronicler episode UUID

#### Scenario: Unified activity defaults remain compatible

- **WHEN** an existing client calls `/api/relationship/entities/{id}/activity` without `source`
- **THEN** the endpoint MUST retain the existing response fields, default pagination, Relationship rows, Chronicler rows, and degraded semantics
- **AND** the Shared Chronicles feature MUST NOT create a second activity authority

#### Scenario: Chronicler boundary remains MCP only

- **WHEN** source-filtered or unfiltered activity is read
- **THEN** every Chronicler row MUST still arrive through `chronicler_list_episodes` over MCP
- **AND** the existing no-direct-`chronicler.*` SQL guard MUST continue to pass
- **AND** no request-time LLM call or write MUST occur

#### Scenario: Organizer and participant filter coverage executes through the aggregator

- **WHEN** one Chronicler episode links the requested entity through `episode_entities` as `organizer` and another links it as `participant`, with neither link using the owner role
- **THEN** `chronicler_list_episodes` MUST receive that entity as `participant_entity_id`
- **AND** both episodes MUST appear in the `source=chronicler` Relationship response and Shared Chronicles preview
- **AND** implementation verification MUST exercise both roles through the real participant-filtered Chronicler tool plus the Relationship route, rather than only inject a pre-shaped Relationship mock result

### Requirement: Entity commitments read is minimal, paginated, and honest

The Relationship API SHALL expose
`GET /api/relationship/entities/{id}/commitments` as a read-only entity view of
`public.owner_conditions`. The endpoint MUST select only rows with commitment
class, matching `counterparty_entity_id`, active state (`open` or `aging`), and
direction `owner_to_other` or `other_to_owner`. It MUST span every originating
source and MUST exclude resolved, self-directed, wrong-entity, and
non-commitment conditions.

The endpoint SHALL return this unwrapped response:

```text
{
  items: [{ kind, direction, summary, deadline, escalation_level, fingerprint }],
  total: integer,
  limit: integer,
  offset: integer,
  degraded: boolean,
  degraded_reason: "commitment_source_unavailable" | null
}
```

`kind` MUST be one of `promise`, `waiting_for`, `follow_up`, `obligation`, or
`decision`; `direction` MUST be `owner_to_other` or `other_to_owner`;
`deadline` MUST be the stored nullable ISO-8601 value; and
`escalation_level` MUST be serialized as `L0`, `L1`, `L2`, or `L3`. The
response MUST NOT expose source, condition ID, episode number, state,
confidence, timestamps, opening or closing evidence, resolution reason,
identity payload, or arbitrary metadata.

`limit` MUST default to 50 and be constrained to `1..200`; `offset` MUST
default to 0 and be nonnegative. Matching rows MUST be ordered by
`first_detected_at DESC, fingerprint ASC` before pagination. A stable data set
MUST therefore return the same page for repeated identical reads. The endpoint
does not promise a snapshot across offset pages while concurrent writes occur.

#### Scenario: Active commitments in both directions span domains

- **WHEN** a known entity has active commitment-class rows from multiple sources in both `owner_to_other` and `other_to_owner` directions
- **THEN** the endpoint MUST return every matching row in the exact safe projection
- **AND** entity detail MUST render both direction labels distinctly outside any calendar event
- **AND** deadline and escalation MUST render when present without adding a mutation affordance

#### Scenario: Nonmatching commitment rows stay private

- **WHEN** the ledger also contains resolved rows, self-directed rows, rows for another entity, or non-commitment conditions
- **THEN** none of those rows MUST appear in the response
- **AND** no omitted metadata or evidence field MUST appear in serialized items

#### Scenario: Pagination and ordering are deterministic for stable data

- **WHEN** a client requests `?limit=2&offset=2` against an unchanged matching set
- **THEN** the endpoint MUST apply the slice after `first_detected_at DESC, fingerprint ASC` ordering
- **AND** it MUST echo `limit=2` and `offset=2` with `total` equal to the full matching count
- **AND** invalid limits, negative offsets, or invalid entity UUIDs MUST return HTTP 422 before a source read

#### Scenario: Known entity with no commitments is honestly empty

- **WHEN** the owner gate and entity existence check succeed and the commitment query returns zero matching rows
- **THEN** the endpoint MUST return HTTP 200 with `items=[]`, `total=0`, `degraded=false`, and `degraded_reason=null`
- **AND** entity detail MUST render `No open commitments.`

#### Scenario: Commitment source failure cannot impersonate zero

- **WHEN** the commitment table is missing or its read fails through permission, timeout, connection, or another source error
- **THEN** the endpoint MUST return HTTP 200 with `items=[]`, `total=0`, `degraded=true`, and `degraded_reason="commitment_source_unavailable"`
- **AND** no upstream exception text or row content MUST enter the response
- **AND** entity detail MUST render a `SourceDegradedNote` naming `Commitments` and suppress `No open commitments.`

#### Scenario: Entity commitment reads have no effects

- **WHEN** the endpoint or its frontend retry is invoked repeatedly or concurrently
- **THEN** no commitment or entity row MUST be created, resolved, updated, or deleted
- **AND** no LLM, MCP tool, provider, notification, connector, or outbound queue MUST be invoked

### Requirement: Entity life-graph reads retain existing owner authorization

The Shared Chronicles activity request and entity commitments endpoint MUST
remain behind the dashboard API-key middleware and MUST run the existing
Relationship owner-role assertion before returning entity or source data.
Failure to confirm an owner MUST return HTTP 403 with
`{"code":"owner_required","message":"Owner entity not found"}`. After that
gate, a confirmed unknown entity MUST return HTTP 404 with
`{"detail":"Entity not found"}` through the existing Relationship
entity-existence behavior.

This additive read authority MUST NOT grant Relationship access to any private
Chronicler schema. The commitments read is limited to the existing shared
`public.owner_conditions` surface.

#### Scenario: Missing owner is refused before entity data

- **WHEN** no owner-role entity can be confirmed and either new entity read is requested
- **THEN** the response MUST be HTTP 403 with code `owner_required`
- **AND** no entity, episode, or commitment item MUST be returned

#### Scenario: Unknown entity is distinct from an empty known entity

- **WHEN** owner status is confirmed but the path UUID has no row in `public.entities`
- **THEN** the response MUST be HTTP 404 with detail `Entity not found`
- **AND** it MUST NOT return an empty or degraded HTTP 200 response

#### Scenario: Rollback preserves existing data and surfaces

- **WHEN** the attendee link treatment, activity filter, Shared Chronicles section, commitments endpoint and section, and episode query door are rolled back
- **THEN** no migration, backfill, stored episode, entity fact, commitment, or Meeting Prep envelope MUST require reversal
- **AND** the default activity response, unified ActivityTimeline, Meeting Prep commitment rows, and existing Chronicles date navigation MUST remain available
