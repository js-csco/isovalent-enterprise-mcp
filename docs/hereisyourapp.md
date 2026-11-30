# Deploying to `hereisyourapp` (DMZ)

`hereisyourapp` is a k3s VM in the DMZ (VLAN 7, `10.10.7.0/24`), at `10.10.7.83`, reachable from the
internet on 80/443. Management (SSH, Portainer agent, MCP server) must only be reachable from inside:

| Layer | Protects |
|---|---|
| Meraki MX L3 rules | only the work VLAN (`10.10.2.0/24`) and Portainer on `core` (`10.10.6.70`) reach management ports; the DMZ cannot reach internal networks |
| Cilium policy (`deploy/k8s/networkpolicy.yaml`) | the MCP pod accepts only `10.10.2.0/24`, even if a firewall rule is wrong |
| Bearer token (own token per cluster) | nothing works without a valid token, even from the work VLAN |

Connections always go **LAN → DMZ**, never DMZ → LAN (the normal Portainer agent, not the Edge agent).

> Host firewalls (`ufw`/`iptables`) on the VM are not a reliable layer for NodePorts: Cilium handles
> NodePort traffic in eBPF before those rules apply. Use the MX and the Cilium policy instead.

## 1. Meraki MX rules

**Security & SD-WAN → Configure → Firewall → Layer 3 / Outbound rules.** Rules are evaluated top to
bottom, first match wins; the MX is stateful, so replies to allowed connections are let through.

| # | Policy | Protocol | Source | Destination | Dst port | Comment |
|---|---|---|---|---|---|---|
| 1 | Allow | TCP | `10.10.2.0/24` | `10.10.7.83/32` | `22,6443,30810` | Mgmt: work VLAN → hereisyourapp |
| 2 | Allow | TCP | `10.10.6.70/32` | `10.10.7.83/32` | `30778` | Portainer on core → agent |
| 3 | Allow | TCP | Any | `10.10.7.83/32` | `80,443` | Apps for internal users (optional) |
| 4 | Deny | Any | Any | `10.10.7.0/24` | Any | Nothing else into the DMZ |
| 5 | Deny | Any | `10.10.7.0/24` | `10.0.0.0/8,172.16.0.0/12,192.168.0.0/16` | Any | DMZ must not reach internal networks |

Internet egress from the DMZ (image pulls, GitHub) stays allowed by the default rule.
If the DMZ uses an internal DNS server, add an *Allow UDP+TCP 53* to it **above** rule 5.

**Port forwarding** (same page): only `80` and `443` → `10.10.7.83`. Nothing for 22, 6443, 30778 or 30810.

Check from a device **outside** the work VLAN (e.g. phone on guest Wi-Fi): `http://10.10.7.83:30810/healthz`
must not answer. From the work VLAN it must.

## 2. Portainer agent

1. Portainer (on `core`) → **Environments → Add environment → Kubernetes → Agent**. Pick the
   **NodePort** variant; Portainer shows a `kubectl apply -f ...` command for your Portainer version.
2. Run that command on the VM over SSH. The agent listens on NodePort `30778`.
3. Back in Portainer, enter `10.10.7.83:30778` as the environment address, name it `hereisyourapp`.

## 3. Per-cluster objects (before deploying the stack)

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

## 4. Deploy the stack

Portainer → environment `hereisyourapp` → **Create from manifest → Repository**:
- Repository `https://github.com/js-csco/isovalent-enterprise-mcp`, reference `refs/heads/main`
- Manifest path `deploy/k8s/rbac.yaml`, additional path `deploy/k8s/deployment.yaml`
- Namespace `mcp`

## 5. Verify

```bash
curl http://10.10.7.83:30810/healthz
```
Expect `"cluster":"hereisyourapp"` and `"auth":"on"`.

```bash
uvx fastmcp call --auth <token> http://10.10.7.83:30810/mcp check_flow_sources
```

## 6. Add the Cilium policy

Once 5 works, add `deploy/k8s/networkpolicy.yaml` as another additional path in the stack and
redeploy. Repeat the check from 5 (must still work from the work VLAN).

## 7. Clients

Claude Code:
```bash
claude mcp add --transport http isovalent-hereisyourapp http://10.10.7.83:30810/mcp --header "Authorization: Bearer <token>"
```
