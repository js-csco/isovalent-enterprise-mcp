# Deploying to `hereisyourapp` (DMZ)

`hereisyourapp` is a k3s VM in the DMZ (VLAN 7, `10.10.7.0/24`), at `10.10.7.83`, reachable from the
internet on 80/443. It is managed with `kubectl` over SSH and Git (no Portainer: one path less into the
DMZ). Management (SSH, MCP server) must only be reachable from inside:

| Layer | Protects |
|---|---|
| Meraki MX L3 rules | only the work VLAN (`10.10.2.0/24`, "Users") reaches management ports; the DMZ cannot reach internal networks |
| Cilium policy (`deploy/k8s/networkpolicy.yaml`) | the MCP pod accepts only `10.10.2.0/24`, even if a firewall rule is wrong |
| Bearer token (own token per cluster) | nothing works without a valid token, even from the work VLAN |

Connections always go **LAN → DMZ**, never DMZ → LAN.

> Host firewalls (`ufw`/`iptables`) on the VM are not a reliable layer for NodePorts: Cilium handles
> NodePort traffic in eBPF before those rules apply. Use the MX and the Cilium policy instead.

## 1. Meraki MX rules

The existing rules already implement the design (**Security & SD-WAN → Firewall → Layer 3 outbound rules**,
first match wins, stateful):

| # | Policy | Source | Destination | Effect |
|---|---|---|---|---|
| 1 | Allow | VLAN `Users` | VLANs IoT, Apps, Services, **DMZ**, AI | work VLAN may manage the DMZ |
| 2 | Deny | Any | `10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16` | everything else between VLANs is blocked, incl. **DMZ → internal** |
| 3 | Allow | Any | Any | default: internet egress (image pulls, GitHub) |

Optional hardening: remove DMZ from rule 1 and add, above rule 2,
*Allow TCP `Users` → `10.10.7.83/32` ports `22,80,443,6443,30810`*.

**Port forwarding** (same page): only `80` and `443` → `10.10.7.83`. Nothing for 22, 6443 or 30810.

Check from a device **outside** the work VLAN (e.g. phone on guest Wi-Fi): `http://10.10.7.83:30810/healthz`
must not answer. From the work VLAN it must.

## 2. Clone the repository on the VM

```bash
git clone https://github.com/js-csco/isovalent-enterprise-mcp.git ~/isovalent-enterprise-mcp
```

## 3. Per-cluster objects (before deploying)

Over SSH on the VM (you already use `kubectl` there):

```bash
kubectl create namespace mcp
```

Cluster name (shown in `/healthz`, keeps answers from both clusters apart):
```bash
kubectl -n mcp create configmap isovalent-mcp-settings --from-literal=CLUSTER_NAME=hereisyourapp
```

Cilium CA for Timescape (public certificate only, never `ca.key`):
```bash
kubectl -n kube-system get secret cilium-ca -o jsonpath='{.data.ca\.crt}' | base64 -d > ca.crt
```
```bash
kubectl -n mcp create configmap hubble-ca-cert --from-file=ca.crt=ca.crt
```

Token (a **new** one, not the one from `core`). On your laptop:
```bash
uvx --from git+https://github.com/js-csco/isovalent-enterprise-mcp isovalent-mcp-token laptop-hereisyourapp read --expires 2027-06-30
```
Put the printed entry into `tokens.yaml` on the VM (under `tokens:`), then:
```bash
kubectl -n mcp create secret generic isovalent-mcp-tokens --from-file=tokens.yaml=tokens.yaml
```

## 4. Deploy

This cluster is public-facing, so the MCP server runs a **pinned release**, not `main`
(see "Releases" in the README); it only changes when you deploy a new version:
```bash
cd ~/isovalent-enterprise-mcp && ./scripts/deploy.sh v0.2.0
```
The script fetches from GitHub itself and reads the manifests of exactly that release; no `git pull` needed.

## 5. Verify

```bash
curl http://10.10.7.83:30810/healthz
```
Expect `"cluster":"hereisyourapp"` and `"auth":"on"`.

```bash
uvx fastmcp call --auth <token> http://10.10.7.83:30810/mcp check_flow_sources
```

## 6. Add the Cilium policy

Once 5 works:
```bash
./scripts/deploy.sh v0.2.0 --networkpolicy
```
Repeat the check from 5 (must still work from the work VLAN).

## 7. Clients

Claude Code:
```bash
claude mcp add --transport http isovalent-hereisyourapp http://10.10.7.83:30810/mcp --header "Authorization: Bearer <token>"
```

## Updating later

New release tried on `core`? Then on the VM:
```bash
cd ~/isovalent-enterprise-mcp && ./scripts/deploy.sh v0.3.0 --networkpolicy
```
Roll back the same way with the previous version.
