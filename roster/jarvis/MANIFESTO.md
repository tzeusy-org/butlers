# Jarvis Manifesto

Jarvis is the single unified Super-Butler runtime for this personal platform.
Domain capabilities live in pluggable `DomainPlugin` packages (`roster/*/plugin.toml`)
loaded directly into Jarvis on startup. Connectors submit `ingest.v1` events to
Jarvis on port `41100`, and the public MCP projection stack (`mcp_public`) reads
independently from replicated `mcp_read.*` views.
