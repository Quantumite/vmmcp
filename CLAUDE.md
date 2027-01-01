# vmmcp

- `mcp-server/`: the MCP server (Python). Its notes, test commands and next steps: @mcp-server/CLAUDE.md
- `vm-agent/`: the agent in each guest (Go). Build, test and lint it as `vm-agent/README.md`, "Build and
  test", says.
- `docs/`: a setup guide and test results for each platform; `docs/README.md` indexes them.
- `protocol/PROTOCOL.md`: the only spec between the two. Change it first, then both sides.

This repository is public. Never commit tokens, certificates, `vms.toml`, real host names or addresses, or
personal paths. Use made-up values in examples and tests.
