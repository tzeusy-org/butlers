# API and Protocols

> **Scope:** Communication interfaces and protocol contracts.
> **Belongs here:** MCP tool patterns, ingestion envelope format, dashboard REST API, inter-butler communication.
> **Does NOT belong here:** Full OpenAPI schemas (those belong in code), module internals.

- [MCP Tools](mcp-tools.md) — tool registration patterns, naming conventions
- [Ingestion Envelope](ingestion-envelope.md) — ingest.v1 protocol specification
- [Dashboard API](dashboard-api.md) — REST API overview, router discovery, SSE events
- [Response Conventions](response-conventions.md) — mount boundary, cursor pagination, degraded-mode envelopes
- [Inter-Butler Communication](inter-butler-communication.md) — Switchboard-mediated MCP communication
- [Owner Delivery](owner-delivery.md) — canonical owner subjects, single-use card tokens, retraction (dark)
- [Owner Data Export](data-export.md) — Settings export scopes (all supported, memory, audit log, config); finite export, not a backup
- [Implementation Notes](implementation-notes.md) — actor attribution, route enumeration, token validation, secret-file reads
