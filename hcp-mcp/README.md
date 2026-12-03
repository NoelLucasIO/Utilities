# hcp-mcp

> **Status: in progress.** Design and plan only so far; no code yet.

An MCP server that gives Claude safe access to Hitachi Content Platform (HCP). It runs as two
endpoints from one codebase, each with its own credentials:

- **hcp-data** (tenant account): browse namespaces and objects, read system and custom metadata,
  and run Metadata Query API (MQE) object and operation queries.
- **hcp-admin** (system account): cluster and node health, tenant and namespace inspection and
  creation, quota changes, and capacity reports (usage against quota, growth, days to full).

Every tool that changes something does a dry run first and acts only with `confirm=true`.
After an authentication failure it stops calling HCP rather than retrying, so it can't trip HCP's
five-failed-login lockout. Reports can redact hostnames, IPs and tenant names before publishing.

It builds on [hcp-mqe-search](../hcp-mqe-search/), whose MQE query handling was tested against
HCP 10.1.

## Docs

- [Design](docs/2026-12-02-hcp-mcp-design.md): goals, architecture, tools, safety rules
- [Implementation plan](docs/2026-12-02-hcp-mcp-plan.md): task-by-task build with tests

Setup, usage and a "Tested against" section will be added here when the server is built.
