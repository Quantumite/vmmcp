# Security

vmmcp gives an LLM a shell on virtual machines, so its security matters more than most projects'.

## Reporting a vulnerability

Report it privately through GitHub:
[Security → Report a vulnerability](https://github.com/Quantumite/vmmcp/security/advisories/new).
Please do not open a public issue, pull request or discussion about it.

Include what you can of: the component (MCP server or VM agent), the version, the platform and channel,
the steps that show the problem, and what an attacker gains. A proof of concept is welcome; real tokens,
certificates and host names are not, so replace them with made-up values.

This is a project kept by one person in their spare time. You should hear back within a week. A fix,
and an advisory that credits you unless you prefer otherwise, follow as soon as there is one.

## Supported versions

Only the latest release gets security fixes. The server and the agent are released together under one
version number; run the same version on both sides.

## What counts

The design is that whoever holds a VM's token may run anything in that VM, as the agent's account. So
these are **not** vulnerabilities:

- An LLM, or anyone else with the token, running commands, reading or changing files, or installing
  software in the VM.
- What a guest does with an account that was given `--full-control`.
- Anything that needs control of the host that runs the MCP server.

These **are**, and are what reports should be about:

- Running anything in a VM, or reaching the agent's operations, without the right token.
- A token, password or certificate key showing up in a tool result, an error, a log or a process list
  visible to other users, beyond the known `vmrun` weakness that `mcp-server/README.md` documents.
- A guest that is hostile to the host: an agent answer, a shared-folder file or a guest-tools reply
  that makes the MCP server read or write host files outside what it was asked for, run a host
  command, or crash in a way that the guest controls.
- A command running twice when the server retries.
- Weak TLS on the network channel, or a way around the check of the agent's certificate.
- Problems in how releases are built: binaries that differ from the source, or attestations that can
  be forged.

## Releases

Every file on a release is built by `.github/workflows/release.yml`. The agent binaries and the Python
packages have a build provenance attestation; the installers are covered by `SHA256SUMS`. To check a
download:

```sh
gh attestation verify vm-agent-linux-amd64 --repo Quantumite/vmmcp
sha256sum -c --ignore-missing SHA256SUMS
```

The package on PyPI is uploaded from the same files through trusted publishing; no PyPI token exists.
