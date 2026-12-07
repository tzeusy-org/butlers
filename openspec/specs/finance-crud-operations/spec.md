# Finance CRUD Operations

## Purpose

Defines the finance butler's CRUD tool surface for transactions, including single-entry creation with auto-categorization.

## Requirements

### Requirement: Single transaction creation with auto-categorization
Creating a single transaction SHALL check for duplicates, apply merchant mapping, and record the transaction with post-insert hooks.

#### Scenario: Deduplication check on create
- **WHEN** `record_transaction` is called
- **THEN** it SHALL check for an existing duplicate using the tiered dedup key hierarchy: (1) `(account_id, external_id)`, (2) `(source_message_id, merchant, amount, posted_at)`, (3) `(account_id, posted_at, amount, merchant)` as fallback
- **AND** if a duplicate is found, the existing transaction ID SHALL be returned without creating a new row

#### Scenario: Auto-categorization via merchant mapping
- **WHEN** a transaction is created without an explicit category (or with category `'uncategorized'`)
- **THEN** the system SHALL look up the merchant in `finance.merchant_mappings` using `ILIKE` pattern matching
- **AND** if a mapping is found, the category SHALL be set from the mapping with `category_source = 'auto'`
- **AND** if no mapping is found, the category SHALL remain `'uncategorized'`

#### Scenario: Safe account-label resolution
- **WHEN** a transaction tool receives a non-UUID account label
- **THEN** normalized direct or documented composite labels SHALL resolve only when exactly one account candidate matches
- **AND** fuzzy containment SHALL be considered only for normalized labels of at least four characters and SHALL resolve only when exactly one account candidate matches
- **AND** ambiguous candidates or labels that do not meet these rules SHALL not select an account and SHALL yield actionable guidance to pass an account UUID or omit `account_id` when the account is unknown

#### Scenario: Unknown category fallback under the category foreign-key schema
- **WHEN** `record_transaction` is called with a category and the migrated `categories` taxonomy table exists (enforcing `transactions.category -> categories.name`)
- **THEN** the tool SHALL resolve the supplied category against `categories` case-insensitively and store the canonical `name` when a match is found
- **AND** if no match is found, the category SHALL be stored as the seeded `'uncategorized'` bucket instead of leaking a raw `ForeignKeyViolationError` from the tool layer, with `category_source = 'manual'`
- **AND** the original supplied value SHALL be preserved in `metadata.original_category`, and a structured warning `{code: 'unknown_category', field: 'category', stored_as: 'uncategorized'}` SHALL be appended to `metadata.warnings`
- **AND** on legacy schemas without the `categories` table, the free-form category value SHALL be preserved unchanged

#### Scenario: Post-insert SPO mirror write
- **WHEN** a transaction is successfully inserted into `finance.transactions`
- **THEN** a background task SHALL mirror the transaction to `public.facts` with the appropriate predicate (`'transaction_debit'` or `'transaction_credit'`)
- **AND** the mirror write SHALL be fire-and-forget (failure does not roll back the primary insert)

#### Scenario: Inline bill reconciliation hook on debit insert
- **WHEN** a fresh debit transaction is inserted, the system SHALL call `match_transaction_to_bills()` against open bills
- **THEN** if the match tier is `'auto_settle'` (single in-window candidate with an exact payee match), the system SHALL settle that bill and include `bill_reconciliation.auto_settled` (with `bill_id`, `payee`, `amount`, `paid_at`, `txn_id`) in the `record_transaction` response
- **AND** if the match tier is `'confirm'` (multiple candidates), the response SHALL include `bill_reconciliation.candidates` (a list of `{bill_id, payee, due_date, amount}`) for user confirmation
- **AND** the hook SHALL be best-effort: any reconciliation failure is logged but never rolls back or fails the primary insert
- **AND** the batch counterpart is the `reconcile_bills()` MCP sweep tool, used as a backstop by the weekly `bill-reconciliation-sweep` job (see `butler-finance/spec.md` for its schedule)

### Requirement: Bulk transaction import with batch correlation
Bulk imports SHALL generate an ephemeral `import_batch_id` correlator, process rows in batches, stamp the correlator onto each inserted transaction, and trigger post-import analytics. There is no persisted import-batch record; the correlator and result counts exist only in memory and in the returned result.

#### Scenario: Correlator generation and processing
- **WHEN** `import_transactions` is called with a `storage_ref` and account ID
- **THEN** it SHALL generate a single in-memory `import_batch_id` (a UUIDv4 string) for the run
- **AND** it SHALL detect the CSV format, parse rows, normalize dates/amounts/merchant names
- **AND** it SHALL process rows in batches of 500
- **AND** for each row, it SHALL run dedup check, apply merchant mapping, and INSERT
- **AND** each inserted transaction's `metadata` JSONB SHALL carry the run's `import_batch_id`

#### Scenario: Post-import analytics triggers
- **WHEN** a bulk import completes with 50 or more imported transactions
- **THEN** it SHALL trigger `compute_baselines()` to update statistical baselines
- **AND** it SHALL trigger `REFRESH MATERIALIZED VIEW CONCURRENTLY finance.spending_summaries`

#### Scenario: Import result reporting
- **WHEN** a bulk import finishes
- **THEN** it SHALL return a result reporting `total`, `imported`, `skipped`, `errors`, `import_batch_id`, and `detected_format`
- **AND** the result SHALL include `import_batch_id` even when the import fails or encounters per-row errors
- **AND** these counts SHALL NOT be persisted to a dedicated batch table

### Requirement: Transaction read with filters and aggregation
Reading transactions SHALL support filtering by date range, category, merchant, account, amount bounds, and direction, with soft-delete exclusion.

#### Scenario: Filtered transaction listing
- **WHEN** `list_transactions` is called with optional filters
- **THEN** it SHALL query `finance.transactions WHERE deleted_at IS NULL`
- **AND** it SHALL support filters: `posted_at` date range, `category`, `merchant` (ILIKE), `account_id`, `direction`, `amount` min/max, `tags` (array containment)
- **AND** results SHALL be ordered by `posted_at DESC` with pagination via `LIMIT`/`OFFSET`

#### Scenario: Spending aggregation
- **WHEN** `spending_summary` is called for a date range
- **THEN** it SHALL aggregate from `finance.transactions WHERE direction = 'debit' AND deleted_at IS NULL`
- **AND** it SHALL support grouping by `category`, `merchant`, `week` (`DATE_TRUNC('week', posted_at)`), or `month` (`DATE_TRUNC('month', posted_at)`)
- **AND** the response shape SHALL be identical to the current SPO-based implementation

### Requirement: Transaction update with audit trail
Updating a transaction SHALL record all field changes in the corrections table and enforce optimistic locking.

#### Scenario: Field modification with correction logging
- **WHEN** a transaction field is updated
- **THEN** the system SHALL fetch the current row
- **AND** for each changed field, it SHALL INSERT a row into `finance.transaction_corrections` with the old value, new value, reason, and source
- **AND** the UPDATE query SHALL include `WHERE id = $1 AND version = $expected_version`
- **AND** the `version` column SHALL be incremented
- **AND** `updated_at` SHALL be set to `now()`

#### Scenario: Optimistic lock conflict
- **WHEN** an update is attempted with a stale version number
- **THEN** the system SHALL raise a conflict error indicating the row was modified concurrently
- **AND** it SHALL NOT apply the update

#### Scenario: Category override locks categorization
- **WHEN** a user manually changes a transaction's category
- **THEN** `category_source` SHALL be set to `'manual'`
- **AND** `is_category_locked` SHALL be set to `true`
- **AND** future automatic re-categorization SHALL skip this transaction

### Requirement: Soft delete only for financial data
Financial transactions SHALL only be soft-deleted, never hard-deleted.

#### Scenario: Soft delete execution
- **WHEN** a transaction is deleted
- **THEN** the system SHALL execute `UPDATE SET deleted_at = now(), updated_at = now(), version = version + 1 WHERE id = $1 AND deleted_at IS NULL`
- **AND** it SHALL return the soft-deleted row
- **AND** it SHALL NOT execute `DELETE FROM` on the transactions table

### Requirement: Duplicate merge operation
Merging duplicate transactions SHALL preserve the canonical transaction and soft-delete duplicates with an audit trail.

#### Scenario: Merge execution
- **WHEN** `merge_duplicates` is called with a `keep_id` and a list of `duplicate_ids`
- **THEN** each duplicate SHALL be marked with `is_duplicate = true` and `duplicate_of = keep_id`
- **AND** each duplicate SHALL be soft-deleted (`deleted_at = now()`)
- **AND** corrections SHALL be recorded for the audit trail
- **AND** the canonical transaction SHALL be returned

### Requirement: Transaction split operation
Splitting a transaction SHALL create child transactions and soft-delete the original.

#### Scenario: Split execution
- **WHEN** `split_transaction` is called with a transaction ID and a list of parts (each with `amount` and `category`)
- **THEN** the sum of parts' amounts SHALL equal the original transaction's amount (validation)
- **AND** the original transaction SHALL be soft-deleted
- **AND** new transactions SHALL be created for each part, inheriting the original's non-split fields (merchant, posted_at, account_id, etc.)
- **AND** each child transaction SHALL have `metadata.split_from` set to the original transaction's ID
- **AND** corrections SHALL be recorded for the audit trail

### Requirement: Bulk recategorization
Bulk recategorization SHALL update all matching transactions that are not category-locked.

#### Scenario: Bulk recategorize execution
- **WHEN** `bulk_recategorize` is called with a `merchant_pattern` and `new_category`
- **THEN** it SHALL execute `UPDATE SET category = $1 WHERE merchant ILIKE $2 AND is_category_locked = false AND deleted_at IS NULL`
- **AND** corrections SHALL be recorded for each updated row
- **AND** the count of updated transactions SHALL be returned

#### Scenario: Merchant mapping creation on recategorize
- **WHEN** `bulk_recategorize` is called with `create_rule = true`
- **THEN** it SHALL upsert a `finance.merchant_mappings` row with the merchant pattern and new category

### Requirement: Bill tracking accepts a payment destination

`track_bill` SHALL accept an optional `payment_destination` (an account number, IBAN or payment handle exactly as the bill shows it) and SHALL stamp the bill with the destination verdict defined by the `finance-payment-destination-integrity` capability. Finance SHALL keep the raw value out of its own tables, the SPO mirror, its logs and the tool result (the surfaces listed by REQ-finance-payment-destination-integrity-001); session tool-call records persist only the capture-allowlist view of a call's input (bu-4mfhdq), so `payment_destination` does not reach them (rows written before that capture view may still hold raw arguments, bu-ts1qoj). Omitting the parameter SHALL leave existing callers and the return shape unchanged. The `tool-reference` skill and the MCP tool description SHALL document the parameter and tell the owner to confirm a `new_for_counterparty` bill by phone before paying.

ID: REQ-finance-crud-operations-001
Source: bu-s11n0s.21 payment-redirect guard S1
Scope: v1-mandatory

#### Scenario: Destination supplied

- **WHEN** `track_bill` is called with `payment_destination`
- **THEN** the returned bill carries `destination_verdict` and `destination_fingerprint`, and no field of the result contains the raw destination

#### Scenario: Destination omitted

- **WHEN** `track_bill` is called without `payment_destination`
- **THEN** `destination_fingerprint` and `destination_verdict` are NULL and every other field behaves as before
