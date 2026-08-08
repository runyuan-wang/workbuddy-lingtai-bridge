# Architecture

WorkBuddy connects to the WorkBuddy-role stdio MCP server. That role exposes exactly four proposal tools: submit, status, cancel and result.

Both roles share an owner-only fixed spool under the target LingTai agent. Task state is JSON, atomically written, process-locked, versioned by compare-and-set, whole-state digest-bound and history chained. Cancellation is one-way: a cancellation request cannot be overwritten by success or failure.

The LingTai-role stdio MCP server exposes one `workbuddy_bridge` tool with closed action-specific branches: check, read, claim, progress, complete, fail, ack_cancel and manual. Proposal text never enters LICC alerts; only task ID, digest, state and version are sent for attention.

The installer writes one LingTai registry record using `transport`, one `init.json` MCP entry using `type`, and one WorkBuddy project `mcpServers` entry. It never adds a curated addon entry.
