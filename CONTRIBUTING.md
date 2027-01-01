# Contributing

Thanks for helping. Bug reports, platform reports ("it works on Proxmox 9", "VirtualBox 8 fails like
this") and pull requests are all welcome. For anything larger than a fix, open an issue first so we can
agree on the approach before you spend time on it.

Security problems go through [SECURITY.md](SECURITY.md), not public issues.

## The parts

| Folder | Language | Notes |
|---|---|---|
| `mcp-server/` | Python 3.11+ | The MCP server. Its developer notes are in `mcp-server/CLAUDE.md` |
| `vm-agent/` | Go | The agent in each guest. See its README, "Build and test" |
| `protocol/` | | `PROTOCOL.md`, the only contract between the two |

A change to what the server and agent say to each other starts in `protocol/PROTOCOL.md`, then both
sides follow in the same pull request.

## Set up

You need [uv](https://docs.astral.sh/uv/) for the server and [Go](https://go.dev/dl/) (the version in
`vm-agent/go.mod`) for the agent.

```sh
cd mcp-server && uv sync      # the server and its development tools, from uv.lock
uvx prek install              # from the repository root: run the checks before each commit
```

`pre-commit install` works too; both read `.pre-commit-config.yaml`.

## Checks

CI runs all of these on every push and pull request; the server's and agent's tests run on Linux and
Windows. Run the ones for what you changed:

```sh
uvx prek run --all-files                      # file hygiene, ruff, zizmor, gitleaks, gofmt

cd mcp-server
uv run ty check
uv run pytest tests/test_vmmcp.py             # unit tests, no VM needed

cd ../vm-agent
go vet ./... && go test ./...
golangci-lint run                             # also with GOOS=windows
go run golang.org/x/vuln/cmd/govulncheck@latest ./...
```

`mcp-server/CLAUDE.md`, "Tests", lists the slower tiers: the server against the real agent, the
Hyper-V scripts, and real guests under libvirt. The agent's own extras (other architectures, a
throwaway VM) are in `vm-agent/README.md`, "Build and test". For Hyper-V, VirtualBox, VMware and
Proxmox, the [platform guides](docs/README.md) show how they were tested by hand. If your change
touches a platform, say in the pull request which of those you ran and on what.

A `# noqa`, `# ty: ignore` or `//nolint` needs a reason after it.

## Rules the code keeps

They are in [`mcp-server/CLAUDE.md`](mcp-server/CLAUDE.md#rules), "Rules", and hold for the agent too:
a command never runs twice, secrets stay out of results, logs and process lists, the guest is not
trusted, and temporary files are always deleted.

## Pull requests

- Keep each one to one change, with tests for it.
- Add a line under "Unreleased" in [CHANGELOG.md](CHANGELOG.md) if users would notice the change.
- Never commit tokens, certificates, `vms.toml`, real host names or addresses, or personal paths. Use
  made-up values in examples and tests. The gitleaks hook catches the obvious ones.

By contributing you agree that your work is released under the [MIT licence](LICENSE).
