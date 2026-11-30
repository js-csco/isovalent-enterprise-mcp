# isovalent-enterprise-mcp

This is joschwei trying to build an Isovalent Enterprise MCP - please use with caution.

An MCP server (Python, [FastMCP](https://gofastmcp.com)) that lets an AI assistant inspect,
and later control, an Isovalent Enterprise cluster: Cilium, Hubble, Tetragon and Timescape.

## Architecture

```
Cursor / Claude ──MCP (streamable HTTP)──► isovalent-mcp (pod in namespace "mcp")
                                              ├─► Kubernetes API   inventory, Cilium & Tetragon policies   [phase 1 ✅]
                                              ├─► Hubble Relay     live flows (gRPC Observer API)           [phase 2 ✅]
                                              └─► Timescape        historical flows (gRPC Observer API)     [phase 2 ✅]

Hubble flows + Tetragon events ──export──► Splunk Enterprise   correlation, thresholds, NDR detections
Cursor ──MCP──► Splunk MCP server          query findings & detections (separate server, composed in the client)
```

Design rules:

- **The server does deterministic work** (collecting, aggregating, classifying, generating YAML / SPL);
  **the model does the judgment** (naming tiers, explaining risk, proposing next steps).
- **Read tools by default.** Write tools are only registered with `ENABLE_WRITE_TOOLS=true`, are annotated
  `destructiveHint`, and always do a dry-run first. The default RBAC is read-only.
- **Splunk does the stateful detection** (thresholds over time windows, risk scores per pod).
  This server does not reimplement it.

## Tools

| Tool | Type | What it does |
|---|---|---|
| `get_platform_status` | read | Cilium / Hubble / Tetragon / Timescape components, readiness, versions, enterprise images |
| `get_inventory` | read | Workloads, pod labels, ports, Services and policy coverage per namespace |
| `list_policies` | read | CiliumNetworkPolicy, CiliumClusterwideNetworkPolicy, NetworkPolicy, TracingPolicy(Namespaced) |
| `get_communication_summary` | read | Who talks to whom: flows aggregated per workload pair, protocol, port and verdict; drops, external destinations, DNS names |
| `check_flow_sources` | read | Connectivity / TLS diagnosis for Timescape and Hubble Relay |
| `get_observability_config` | read | Hubble export settings, Relay and Timescape config (credentials redacted), policy enforcement / audit mode |
| `analyze_segmentation` | read | Microsegmentation simulation for a namespace: roles/tiers per workload with evidence, risks, best practices |
| `generate_cilium_policy` | read | Least-privilege CiliumNetworkPolicy YAML per workload from observed traffic (not applied) |
| `check_permissions` | read | Which RBAC permissions the service account has (like `kubectl auth can-i`) |

### How flows are counted

Reply flows are skipped, and a connection seen both as EGRESS (at the source pod) and INGRESS
(at the destination pod) is counted once. `flows` are Hubble flow events, a relative measure of how
chatty an edge is, not connections or bytes. Pods are named `namespace/workload`, external peers
`world:<dns name or ip>`.

## Run locally

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
pytest -q                                  # uses an in-memory fake cluster
isovalent-mcp                              # stdio, uses your ~/.kube/config
MCP_TRANSPORT=http isovalent-mcp           # http://localhost:8000/mcp
```

### Test with the MCP Inspector

```bash
npx @modelcontextprotocol/inspector
```

Choose transport **Streamable HTTP** and URL `http://<node-ip>:30810/mcp` (or `http://localhost:8000/mcp`).

## Deploy to the lab cluster

The GitHub Action tests the code and pushes an amd64 image to
`ghcr.io/js-csco/isovalent-enterprise-mcp:<branch>` (branch slashes become dashes,
e.g. `claude-gallant-planck-8z9its`). Set that tag in `deploy/k8s/deployment.yaml` until it's merged to `main`.

```bash
kubectl create namespace mcp   # skip if it already exists
kubectl apply -f deploy/k8s/rbac.yaml -f deploy/k8s/deployment.yaml
```

In Portainer you can paste both files into *Create from manifest*. If the GHCR package is private, either
make it public or create a `ghcr` docker-registry secret in `mcp` and uncomment `imagePullSecrets`.

> ⚠️ Until the token Secret exists (see [Authentication](#authentication)), the endpoint is open.
> Tokens travel over plain HTTP: keep the endpoint on a trusted network or a VPN.

### Cursor

`%USERPROFILE%\.cursor\mcp.json` (global) or `.cursor/mcp.json` (per project):

```json
{
  "mcpServers": {
    "isovalent": { "url": "http://<node-ip>:30810/mcp" }
  }
}
```

## Authentication

Bearer tokens with two scopes, following the OAuth scope model of the MCP authorization spec:

| Scope | Allows |
|---|---|
| `read` (`isovalent:read`) | all read-only tools (every request needs it) |
| `write` (`isovalent:write`, includes read) | tools that change the cluster (e.g. applying policies, later) |

The server stores only SHA-256 **hashes** of tokens, in the Secret `mcp/isovalent-mcp-tokens`
(key `tokens.yaml`). Changes are picked up without a restart. `/healthz` stays open for probes
and shows `"auth": "on"`.

1. Generate a token (prints the token once, plus the hash entry):
   ```bash
   uvx --from git+https://github.com/js-csco/isovalent-enterprise-mcp isovalent-mcp-token cursor-laptop read --expires 2027-06-30
   ```
2. Create the Secret `isovalent-mcp-tokens` in namespace `mcp`, key `tokens.yaml`:
   ```yaml
   tokens:
     - name: cursor-laptop
       sha256: <hash from step 1>
       scopes: [read]
       expires: '2027-06-30'
   ```
3. Use the token:
   ```json
   { "mcpServers": { "isovalent-core": {
       "url": "http://10.10.6.70:30810/mcp",
       "headers": { "Authorization": "Bearer imcp_..." } } } }
   ```
   ```bash
   uvx fastmcp call --auth imcp_... http://10.10.6.70:30810/mcp get_platform_status
   ```

Revoke a token by removing its entry. `MCP_AUTH=required` (instead of `auto`) rejects everything
if the Secret is missing, instead of running without auth.

## Releases

The two clusters have different jobs, but run the same MCP server software. On the public-facing
cluster it should never change by surprise (e.g. after a pod restart), so it runs pinned releases.

| Cluster | Runs | Updates |
|---|---|---|
| `core` (internal tools; where the MCP server is developed and tried) | `:main` | every push to `main`; restart the pod to pick it up |
| `hereisyourapp` (public-facing websites and tools) | a pinned release, e.g. `:v0.2.0` | only when you decide, after trying it on `core`: `./scripts/deploy.sh v0.3.0` |

A release is a Git tag `vX.Y.Z` on `main`; pushing it builds the image `:vX.Y.Z`. `/healthz` shows the
running version and commit. `scripts/deploy.sh <version|main> [--networkpolicy]` deploys with `kubectl`
(reads the manifests of that version straight from Git, so no `git pull` is needed).

What needs what:
- **Code changes** reach a cluster through the image: restart the pod (`:main`) or deploy a new release.
- **Manifest changes** (`deploy/k8s/*.yaml`) need `kubectl apply` (`deploy.sh` does it) or Portainer's
  "Pull and redeploy".

## Multiple clusters

Run one server per cluster (same image and manifests). Each server only needs its own
service account and reaches Hubble Relay / Timescape inside its cluster; no credentials
cross cluster boundaries. In Cursor, add one entry per cluster:

```json
{
  "mcpServers": {
    "isovalent-core": { "url": "http://<core-node-ip>:30810/mcp" },
    "isovalent-hereisyourapp": { "url": "http://<hereisyourapp-node-ip>:30810/mcp" }
  }
}
```

Per cluster, once: create the `mcp` namespace, the ConfigMap `isovalent-mcp-settings` (per-cluster
env vars such as `CLUSTER_NAME`, optional), the CA copy `mcp/hubble-ca-cert` and the token Secret, then
deploy the stack. `/healthz` and `get_platform_status` report the cluster name.
Step-by-step for the DMZ cluster, including Meraki MX rules: [docs/hereisyourapp.md](docs/hereisyourapp.md).

`deploy/k8s/networkpolicy.yaml` (optional) restricts the MCP pod to the work VLAN `10.10.2.0/24`
with a CiliumNetworkPolicy; the Service uses `externalTrafficPolicy: Local` so the client IP is kept.

## Configuration

| Env var | Default | Meaning |
|---|---|---|
| `MCP_TRANSPORT` | `stdio` (`http` in the image) | `stdio` or `http` |
| `MCP_HOST` / `MCP_PORT` | `0.0.0.0` / `8000` | HTTP bind address |
| `MCP_AUTH` / `MCP_TOKENS_FILE` | `auto` / `/etc/isovalent-mcp/tokens/tokens.yaml` | Token auth: `auto`, `required` or `disabled` |
| `ENABLE_WRITE_TOOLS` | `false` | Register write tools (none exist yet) |
| `SYSTEM_NAMESPACES` | kube-system,… | Hidden from `get_inventory` unless `include_system=true` |
| `CLUSTER_NAME` | Cilium's `cluster-name` | Shown in `/healthz` and `get_platform_status`, to tell clusters apart |
| `KUBE_CONTEXT` | current context | kubeconfig context when running outside the cluster |
| `TIMESCAPE_ADDR` / `TIMESCAPE_TLS` | `hubble-timescape.kube-system.svc.cluster.local:443` / `true` | Timescape gRPC |
| `TIMESCAPE_CA_CONFIGMAP` | `kube-system/hubble-ca-cert,mcp/hubble-ca-cert` | ConfigMap (`namespace/name[:key]`) with the CA, read via the API (RBAC: only this ConfigMap) |
| `HUBBLE_RELAY_ADDR` / `HUBBLE_RELAY_TLS` | `hubble-relay.kube-system.svc.cluster.local:80` / `false` | Hubble Relay gRPC |
| `*_CA_FILE` / `*_SERVER_NAME` | unset | CA file and TLS name override when TLS is on |
| `*_CLIENT_CERT_FILE` / `*_CLIENT_KEY_FILE` | unset | Client certificate for mTLS |
| `FLOW_QUERY_TIMEOUT` / `MAX_FLOWS` | `30` / `50000` | Limits per flow query |

## Timescape CA certificate

Timescape's TLS certificate is issued by the Cilium CA. The server reads the CA certificate
via the Kubernetes API from the first ConfigMap in `TIMESCAPE_CA_CONFIGMAP` that exists.
If your Cilium install does not publish `kube-system/hubble-ca-cert`, copy the **public**
certificate once into `mcp`:

```bash
kubectl -n kube-system get secret cilium-ca -o jsonpath='{.data.ca\.crt}' | base64 -d > ca.crt
kubectl -n mcp create configmap hubble-ca-cert --from-file=ca.crt
```

Copy only `ca.crt`, never `ca.key`. The ConfigMap must be named `hubble-ca-cert`: the RBAC rule
allows reading ConfigMaps of exactly that name and nothing else. Repeat the copy when the
Cilium CA is rotated.

## How policies are generated

- One `CiliumNetworkPolicy` per workload, selected by `app.kubernetes.io/name` (or `app`, `k8s-app`, ...).
- Only traffic that actually passed (verdict FORWARDED or AUDIT) becomes an allow rule. Flows that were
  only ever dropped are reported as warnings and never allowed.
- Peers in other namespaces are matched by namespace + label; internet destinations by DNS name
  (`toFQDNs`), with DNS to kube-dns allowed through Cilium's DNS proxy; raw IPs become `/32` CIDRs (warning).
- A direction with no observed traffic is denied entirely (`[{}]`).
- Generated YAML is validated in the tests against the official Cilium v1.19 CRD schema
  (`tests/schemas/ciliumnetworkpolicies.yaml`).

## Hubble API stubs

`proto/` holds the Observer API definitions from `cilium/cilium` (`api/v1`, v1.19.0).
The generated Python code in `src/isovalent_mcp/hubble/_proto` is committed; regenerate with
`./scripts/gen_protos.sh` (needs the `dev` extra).

## Roadmap

1. ✅ Skeleton, inventory, platform status, policy listing
2. ✅ Communication summary: Hubble Relay / Timescape flows, aggregated per workload pair
3. Microsegmentation: ✅ `analyze_segmentation`, ✅ `generate_cilium_policy`; next: gated `apply_policy` (needs auth first)
4. Tetragon: `generate_tracing_policy` from a watchlist of attacker commands (MITRE ATT&CK)
5. Splunk: export flows and Tetragon execs, `generate_splunk_detection` (SPL for the "N of M commands" threshold
   and network anomalies), investigation tools that pivot pod → flows → process tree

## Port convention (namespace `mcp`)

NodePorts are cluster-wide (range 30000–32767), so this convention is kept by hand:

| NodePort | MCP server |
|---|---|
| 30810 | isovalent-mcp |
| 30811 | (next server) |
