# Security

WorkBuddy input is an external proposal, not authorization. LingTai remains responsible for deciding whether to act and which agent, tool, model, path or channel to use.

The bridge is local and same-user only. It uses stdio MCP servers, owner-only package/spool directories and no public or loopback listening port. It is not a cryptographic boundary against a malicious process running as the same user.

Do not put secrets, tokens, key material or credential values in proposals, results, logs or issue reports. Report vulnerabilities with minimal reproduction details and redacted paths or values.
