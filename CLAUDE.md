# Notes for Claude

## Workflow
- The owner wants finished changes merged into `main` directly (no pull request needed):
  run `pytest -q`, commit on the working branch, then fast-forward `main` (`git push origin HEAD:main`).
- Every push to `main` builds `ghcr.io/js-csco/isovalent-enterprise-mcp:main` (GitHub Actions, amd64 only, ~2-3 min).
  Restart the pod only after that build is green; `/healthz` shows the running commit.

## Lab
- Cluster `core`, single node, k3s, managed with Portainer. MCP server in namespace `mcp`,
  NodePort 30810 (`http://10.10.6.70:30810/mcp`). Next MCP servers: 30811, 30812, ...
- Isovalent Enterprise 1.19 (Cilium, Hubble Relay, Timescape Lite, Tetragon), all in `kube-system`.
- Hubble Relay: plaintext on `hubble-relay.kube-system:80`. Timescape: TLS on
  `hubble-timescape.kube-system:443`, cert issued by "Cilium CA" (no mTLS). This install has no
  `kube-system/hubble-ca-cert` ConfigMap; the CA lives in Secret `kube-system/cilium-ca`. The server reads
  a copy of the public `ca.crt` from ConfigMap `mcp/hubble-ca-cert` (never grant access to the Secret).
  Both flow sources verified working (check_flow_sources ok) on 2026-11-30.
- Auth is ON in `core` (verified 2026-11-30): token hashes in Secret `mcp/isovalent-mcp-tokens`
  (key `tokens.yaml`, created by hand via Portainer, not in Git). Test calls need
  `uvx fastmcp call --auth <token> ...`; without a token the CLI tries OAuth and fails with a 404 (expected).
  Auth is decided at pod start; token changes later reload without restart.
- Portainer quirks: Secrets can be hidden in the UI; the most reliable way to create resources by hand
  is "Create from manifest" -> Web editor. Cilium `cluster-name` in `core` is still `default`.
- The owner sometimes uses a Windows laptop with Git Bash instead of the Mac.
- Manifests are deployed as a Portainer stack bound to namespace `mcp`: every namespaced resource
  must live in `mcp` (no Role/RoleBinding in kube-system); cluster-scoped resources are fine.
- Second cluster `hereisyourapp` (many services incl. the OTel astronomy shop): k3s VM `10.10.7.83` in the
  DMZ (VLAN 7, `10.10.7.0/24`), internet-facing on 80/443, managed via `kubectl` over SSH. Gets its own
  server instance (one MCP server per cluster). Firewall: Meraki MX; management only from the work VLAN
  `10.10.2.0/24` (and `core` 10.10.6.70 for the Portainer agent); no VPN. Guide: docs/hereisyourapp.md.
- Per-cluster settings (e.g. CLUSTER_NAME) go in the optional ConfigMap `mcp/isovalent-mcp-settings`,
  never in Git (both clusters deploy the same manifests).
- The astronomy shop demo was removed from `core` (too much memory); test namespaces vary.
- The owner tests from a Mac with `uvx fastmcp call http://10.10.6.70:30810/mcp <tool> key=value`.
