# WorkBuddy LingTai Bridge

This is a local, proposal-only, two-role MCP bridge between WorkBuddy and one co-resident LingTai agent on macOS.

WorkBuddy receives four tools: submit, status, cancel and result. It cannot select a LingTai agent, model, provider, tool, channel, path, URL, command, credential or result path. The LingTai side receives one closed `workbuddy_bridge` tool family and remains the only side that can read, claim, progress, complete, fail or acknowledge cancellation.

The bridge uses local stdio servers and an owner-only fixed spool. It opens no public or loopback port and uses no remote relay.

## Prerequisites

- macOS.
- WorkBuddy installed.
- A newly created independent LingTai agent on the same Mac.
- The target LingTai agent already has `init.json`, `mcp_registry.jsonl` and a runtime Python.
- The WorkBuddy project directory already exists. Its project MCP config is `<workbuddy-project>/.workbuddy/mcp.json`.

## Install

Dry-run is the default and mutates nothing:

```sh
./install-macos.sh --agent-dir /path/to/lingtai-agent --workbuddy-project /path/to/workbuddy-project
```

Apply is explicit:

```sh
./install-macos.sh apply --agent-dir /path/to/lingtai-agent --workbuddy-project /path/to/workbuddy-project
```

The installer derives the target runtime Python from the target agent, copies this package into an agent-local `workbuddy_bridge` directory, creates an agent-local spool, merges one WorkBuddy project entry into `.workbuddy/mcp.json`, backs up modified configs byte-for-byte, and writes an install receipt.

After apply:

1. Run `/refresh` in the target LingTai agent.
2. In WorkBuddy, verify the project MCP server named `workbuddy-lingtai-bridge` is healthy.
3. Run a harmless smoke proposal and verify submit, LingTai read/claim/complete, status and result.

A real WorkBuddy product smoke on the target Mac is still required after download and install. This repository has only synthetic local validation.

## Rollback

Rollback is explicit and refuses if any installed config bytes differ from the receipt's installed hashes:

```sh
python3 scripts/install_macos.py rollback --receipt /path/to/lingtai-agent/workbuddy_bridge/install-receipt.json
```

Rollback restores prior config bytes and modes, removes only installer-owned entries/files, and quarantines the installer-owned bridge directory.

## 中文快速开始

先做 dry-run，不会改任何文件：

```sh
./install-macos.sh --agent-dir /path/to/lingtai-agent --workbuddy-project /path/to/workbuddy-project
```

确认计划后再显式安装：

```sh
./install-macos.sh apply --agent-dir /path/to/lingtai-agent --workbuddy-project /path/to/workbuddy-project
```

安装后，在目标 LingTai 里运行 `/refresh`，再到 WorkBuddy 的项目 MCP 设置里确认 `workbuddy-lingtai-bridge` 是健康状态，然后做一次无敏感信息的烟测。

## Limits

WorkBuddy proposals are not authorization. This bridge is a local same-user convenience boundary, not production-grade isolation against a malicious same-user process. It does not provide remote access, medical or security efficacy, automatic external actions, or support guarantees for every WorkBuddy edition.

## License

Original content that the author has rights to license is available under **MIT + NO CLAUDE (MITNC-1.0)** ([LICENSE](LICENSE), `LicenseRef-MITNC-1.0`). This is a source-available license, not OSI-approved open source. Third-party materials, separately licensed components, and rights already granted under earlier versions retain their existing terms.
