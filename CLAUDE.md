# Notes for Claude

## Workflow
- The owner wants finished changes merged into `main` directly (no pull request needed):
  run `pytest -q`, commit on the working branch, then fast-forward `main` (`git push origin HEAD:main`).
- Every push to `main` builds `ghcr.io/js-csco/isovalent-enterprise-mcp:main` (GitHub Actions, ~7 min).
  Restart the pod only after that build is green; `/healthz` shows the running commit.

## Lab
- Cluster `core`, single node, k3s, managed with Portainer. MCP server in namespace `mcp`,
  NodePort 30810 (`http://10.10.6.70:30810/mcp`). Next MCP servers: 30811, 30812, ...
- Isovalent Enterprise 1.19 (Cilium, Hubble Relay, Timescape Lite, Tetragon), all in `kube-system`.
- Hubble Relay: plaintext on `hubble-relay.kube-system:80`. Timescape: TLS with a private CA on
  `hubble-timescape.kube-system:443`.
- The owner tests from a Mac with `uvx fastmcp call http://10.10.6.70:30810/mcp <tool> key=value`.
