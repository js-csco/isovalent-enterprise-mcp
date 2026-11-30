"""Microsegmentation: classify workloads from observed traffic and generate
least-privilege CiliumNetworkPolicies.

Pure logic over the communication summary (tools/flows.summarize) and raw
Kubernetes objects, so it is testable without a cluster. Nothing here applies
anything: the output is analysis and YAML for a human to review.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable

import yaml

from ..k8s import Obj

# --------------------------------------------------------------------------- #
# Knowledge used for role inference
# --------------------------------------------------------------------------- #

DB_PORTS = {
    5432: "PostgreSQL", 3306: "MySQL/MariaDB", 27017: "MongoDB", 6379: "Redis/Valkey",
    9042: "Cassandra", 9200: "Elasticsearch/OpenSearch", 8123: "ClickHouse HTTP",
    11211: "Memcached", 1433: "SQL Server", 1521: "Oracle", 26257: "CockroachDB",
}
MQ_PORTS = {9092: "Kafka", 5672: "RabbitMQ", 4222: "NATS", 6650: "Pulsar", 1883: "MQTT"}
TELEMETRY_PORTS = {
    4317: "OTLP gRPC", 4318: "OTLP HTTP", 9411: "Zipkin", 14268: "Jaeger",
    9090: "Prometheus", 3100: "Loki", 3200: "Tempo",
}
_DB_IMAGE = re.compile(
    r"postgres|mysql|mariadb|mongo|redis|valkey|elasticsearch|opensearch|clickhouse|"
    r"cassandra|memcached|cockroach|timescaledb", re.IGNORECASE)
_MQ_IMAGE = re.compile(r"kafka|rabbitmq|nats|pulsar|mosquitto|redpanda", re.IGNORECASE)
_TELEMETRY_IMAGE = re.compile(
    r"otel|opentelemetry|jaeger|zipkin|prometheus|grafana|loki|tempo", re.IGNORECASE)
_FRONTEND_IMAGE = re.compile(r"frontend|nginx|httpd|\bweb\b|ui\b", re.IGNORECASE)
_INGRESS_PEER = re.compile(r"ingress|traefik|gateway|envoy|haproxy", re.IGNORECASE)

TIER = {"frontend": 1, "backend": 2, "messaging": 3, "database": 3}

# Label keys preferred as a policy selector, most specific first.
_SELECTOR_KEYS = ("app.kubernetes.io/name", "app", "k8s-app", "name", "component")
_NS_LABEL = "k8s:io.kubernetes.pod.namespace"

# Peers that are Cilium reserved entities, and what to write in a policy for them.
_ENTITIES = {"host": "host", "remote-node": "remote-node", "kube-apiserver": "kube-apiserver",
             "cilium-ingress": "ingress"}
_SKIP_PEERS = ("cilium-health", "init", "unmanaged", "unknown")

BEST_PRACTICES = [
    "Default-deny per namespace: every workload gets a policy; anything not explicitly allowed is dropped.",
    "Select workloads by labels (app.kubernetes.io/name), never by pod IP; IPs change, identities don't.",
    "Allow DNS to kube-dns explicitly and route it through Cilium's DNS proxy, so toFQDNs rules work and DNS stays visible in Hubble.",
    "Internet egress by name (toFQDNs) instead of CIDRs; avoid toEntities: world / all.",
    "Only the frontend tier accepts traffic from outside (ingress controller / world); backends accept only from the tier above; databases only from their own backend.",
    "No direct frontend-to-database paths; no internet egress from databases.",
    "Roll out with policy audit mode first: Cilium logs what it would drop (verdict AUDIT in Hubble) without dropping it. Enforce once no unexpected AUDIT verdicts appear.",
    "Base policies on a long enough window (ideally days) to catch batch jobs, backups and failover paths; a short window misses rare traffic.",
]


# --------------------------------------------------------------------------- #
# Model
# --------------------------------------------------------------------------- #

@dataclass
class Workload:
    namespace: str
    name: str
    kind: str
    labels: dict[str, str]
    images: list[str]
    container_ports: set[int]
    service_types: set[str] = field(default_factory=set)

    @property
    def peer(self) -> str:
        return f"{self.namespace}/{self.name}"


def _meta(o: Obj) -> Obj:
    return o.get("metadata") or {}


_NOISY = {"pod-template-hash", "controller-revision-hash", "pod-template-generation"}


def workloads_from_k8s(workloads: Iterable[Obj], services: Iterable[Obj]) -> dict[str, Workload]:
    out: dict[str, Workload] = {}
    for w in workloads:
        tmpl = (w.get("spec") or {}).get("template") or {}
        labels = {k: v for k, v in (_meta(tmpl).get("labels") or {}).items() if k not in _NOISY}
        containers = (tmpl.get("spec") or {}).get("containers") or []
        wl = Workload(
            namespace=_meta(w).get("namespace", ""),
            name=_meta(w).get("name", ""),
            kind=w.get("kind", "Deployment"),
            labels=labels,
            images=[c.get("image", "") for c in containers],
            container_ports={p.get("containerPort") for c in containers for p in c.get("ports") or [] if p.get("containerPort")},
        )
        out[wl.peer] = wl
    for s in services:
        spec = s.get("spec") or {}
        sel = spec.get("selector") or {}
        if not sel:
            continue
        ns = _meta(s).get("namespace")
        for wl in out.values():
            if wl.namespace == ns and all(wl.labels.get(k) == v for k, v in sel.items()):
                wl.service_types.add(spec.get("type", "ClusterIP"))
    return out


def selector(wl: Workload) -> dict[str, str]:
    for key in _SELECTOR_KEYS:
        if key in wl.labels:
            return {key: wl.labels[key]}
    return dict(wl.labels)


# --------------------------------------------------------------------------- #
# Role inference
# --------------------------------------------------------------------------- #

# Verdicts meaning the traffic really flowed (AUDIT: would be dropped, but audit mode let it pass).
_PASSED = {"FORWARDED", "AUDIT", "REDIRECTED", "TRANSLATED", "TRACED"}


def passed(edge: Obj) -> bool:
    """True if at least some of this edge's traffic got through. Edges that were only ever
    dropped (e.g. an attacker probing a database) must never become allow rules."""
    verdicts = edge.get("verdicts") or {}
    return not verdicts or any(v in _PASSED for v in verdicts)


def _image_names(images: Iterable[str]) -> str:
    """'ghcr.io/open-telemetry/demo:2.0-cart' -> 'demo:2.0-cart'. Registry and organization are
    dropped: an 'otel/...' org must not make every image of the OpenTelemetry demo 'telemetry'."""
    return " ".join(i.split("@")[0].rsplit("/", 1)[-1] for i in images)


def _is_ingress_peer(peer: str) -> bool:
    return peer == "cilium-ingress" or peer.startswith("world:") or bool(_INGRESS_PEER.search(peer))


def classify(wl: Workload, inbound: list[Obj], outbound: list[Obj]) -> tuple[str, list[str]]:
    inbound = [e for e in inbound if passed(e)]
    outbound = [e for e in outbound if passed(e)]
    ports = wl.container_ports | {e["port"] for e in inbound if e.get("port")}
    images = _image_names(wl.images)
    evidence: list[str] = []

    def by_ports(table: dict[int, str]) -> list[str]:
        return [f"listens on {p} ({table[p]})" for p in sorted(ports) if p in table]

    db = by_ports(DB_PORTS) + ([f"image looks like a datastore ({images})"] if _DB_IMAGE.search(images) else [])
    if db:
        if wl.kind == "StatefulSet":
            db.append("runs as a StatefulSet")
        return "database", db
    mq = by_ports(MQ_PORTS) + (["image looks like a message broker"] if _MQ_IMAGE.search(images) else [])
    if mq:
        return "messaging", mq
    tel = by_ports(TELEMETRY_PORTS) + (["image looks like a telemetry component"] if _TELEMETRY_IMAGE.search(images) else [])
    if tel:
        return "telemetry", tel

    external = sorted({e["src"] for e in inbound if _is_ingress_peer(e["src"])})
    if external:
        evidence.append(f"receives traffic from outside / ingress: {external}")
    exposed = wl.service_types & {"NodePort", "LoadBalancer"}
    if exposed:
        evidence.append(f"exposed via {sorted(exposed)} Service")
    if evidence or (_FRONTEND_IMAGE.search(images) and inbound):
        if not evidence:
            evidence.append("image looks like a web frontend")
        return "frontend", evidence

    callers = sorted({e["src"] for e in inbound})
    if callers:
        return "backend", [f"called by {callers}"]
    if outbound:
        return "client", ["only initiates connections (job, worker or load generator?)"]
    return "idle", ["no traffic observed in this window"]


# --------------------------------------------------------------------------- #
# analyze_segmentation
# --------------------------------------------------------------------------- #

def analyze(
    namespace: str,
    edges: list[Obj],
    workloads: dict[str, Workload],
    existing_policies: list[str],
) -> Obj:
    mine = {k: w for k, w in workloads.items() if w.namespace == namespace}
    inbound: dict[str, list[Obj]] = defaultdict(list)
    outbound: dict[str, list[Obj]] = defaultdict(list)
    for e in edges:
        if e["dst"] in mine:
            inbound[e["dst"]].append(e)
        if e["src"] in mine:
            outbound[e["src"]].append(e)

    roles: dict[str, str] = {}
    result_workloads = []
    for peer, wl in sorted(mine.items()):
        role, evidence = classify(wl, inbound[peer], outbound[peer])
        roles[peer] = role
        result_workloads.append({
            "workload": peer,
            "kind": wl.kind,
            "role": role,
            "evidence": evidence,
            "selector": selector(wl),
            "inbound_from": sorted({f"{e['src']} :{e['port']}/{e['protocol']}" for e in inbound[peer]}),
            "outbound_to": sorted({f"{e['dst']} :{e['port']}/{e['protocol']}" for e in outbound[peer]}),
        })

    findings: list[Obj] = []

    def finding(severity: str, title: str, detail: str, fix: str) -> None:
        findings.append({"severity": severity, "title": title, "detail": detail, "recommendation": fix})

    if not existing_policies:
        finding("high", "No network policy in this namespace",
                f"All {len(mine)} workloads accept traffic from anywhere in the cluster (default allow).",
                "Apply the generated policies (audit mode first) to move to default deny.")
    for e in edges:
        src_role, dst_role = roles.get(e["src"]), roles.get(e["dst"])
        port = f"{e['port']}/{e['protocol']}"
        if dst_role == "database":
            if e["src"].startswith("world:") or e["src"] == "cilium-ingress":
                finding("high", "Database reachable from outside the cluster",
                        f"{e['src']} -> {e['dst']} :{port}", "Remove the exposure; only the owning backend should reach it.")
            elif e["src"] not in mine and e["src"] not in _ENTITIES:
                finding("medium", "Database used from another namespace",
                        f"{e['src']} -> {e['dst']} :{port}",
                        "Confirm this is intended; allow it explicitly by namespace + label, or route via an API.")
            elif src_role == "frontend":
                finding("medium", "Frontend talks directly to a database",
                        f"{e['src']} -> {e['dst']} :{port}", "Put a backend/API tier in between, or accept and document it.")
        if src_role == "database" and e["dst"].startswith("world:"):
            finding("high", "Database connects to the internet",
                    f"{e['src']} -> {e['dst']} :{port}", "Databases should have no internet egress; investigate (exfiltration?).")
        if e["src"].startswith("world:") and dst_role not in (None, "frontend"):
            finding("medium", "Non-frontend workload reachable from outside",
                    f"{e['src']} -> {e['dst']} :{port} (role {dst_role})", "Only the frontend tier should accept external traffic.")
        if e.get("verdicts", {}).get("DROPPED") and (e["src"] in mine or e["dst"] in mine):
            finding("info", "Traffic already being dropped",
                    f"{e['src']} -> {e['dst']} :{port}: {e.get('drop_reasons', {})}",
                    "Check whether this is an attack, a misconfiguration, or a policy that is too strict.")
    for peer, role in roles.items():
        if role == "idle":
            finding("low", "No traffic observed",
                    f"{peer} had no flows in this window; a generated policy would deny all of its traffic.",
                    "Use a longer window before enforcing, or exclude it.")
    order = {"high": 0, "medium": 1, "low": 2, "info": 3}
    findings.sort(key=lambda f: order[f["severity"]])

    tiers: dict[str, list[str]] = defaultdict(list)
    for peer, role in roles.items():
        tiers[role].append(peer)
    return {
        "namespace": namespace,
        "tiers": dict(sorted(tiers.items())),
        "workloads": result_workloads,
        "findings": findings,
        "existing_policies": existing_policies,
        "best_practices": BEST_PRACTICES,
    }


# --------------------------------------------------------------------------- #
# generate_cilium_policy
# --------------------------------------------------------------------------- #

def _ports(entries: Iterable[tuple[int | None, str]]) -> list[Obj]:
    ports = sorted({(p, proto) for p, proto in entries if p and proto in ("TCP", "UDP", "SCTP")})
    return [{"ports": [{"port": str(p), "protocol": proto} for p, proto in ports]}] if ports else []


def _peer_selector(peer: str, own_ns: str, workloads: dict[str, Workload]) -> tuple[Obj | None, str | None]:
    """matchLabels for an in-cluster peer, plus a warning when it is imprecise."""
    if peer in workloads:
        wl = workloads[peer]
        sel = selector(wl)
        if wl.namespace != own_ns:
            sel = {**sel, _NS_LABEL: wl.namespace}
        return {"matchLabels": sel}, None
    ns, _, _ = peer.partition("/")
    if ns and "/" in peer:
        return {"matchLabels": {_NS_LABEL: ns}}, (
            f"{peer} is not a known Deployment/StatefulSet/DaemonSet; allowed the whole namespace {ns}.")
    return None, None


def generate(
    namespace: str,
    edges: list[Obj],
    workloads: dict[str, Workload],
    *,
    window: str = "",
) -> Obj:
    mine = {k: w for k, w in workloads.items() if w.namespace == namespace}
    warnings: list[str] = []
    policies: list[Obj] = []
    summary: list[Obj] = []

    blocked = [e for e in edges if not passed(e) and (e["src"] in mine or e["dst"] in mine)]
    for e in blocked:
        warnings.append(
            f"Not allowed (only ever dropped): {e['src']} -> {e['dst']} :{e['port']}/{e['protocol']}."
        )
    edges = [e for e in edges if passed(e)]
    for peer, wl in sorted(mine.items()):
        ingress_by_peer: dict[str, set] = defaultdict(set)
        egress_by_peer: dict[str, set] = defaultdict(set)
        for e in edges:
            if e["dst"] == peer and e["src"] != peer:
                ingress_by_peer[e["src"]].add((e["port"], e["protocol"]))
            if e["src"] == peer and e["dst"] != peer:
                egress_by_peer[e["dst"]].add((e["port"], e["protocol"]))

        ingress: list[Obj] = []
        for src, ports in sorted(ingress_by_peer.items()):
            rule: Obj
            if src in _ENTITIES:
                rule = {"fromEntities": [_ENTITIES[src]]}
            elif src.startswith("world:"):
                rule = {"fromEntities": ["world"]}
                warnings.append(f"{peer}: accepts traffic from the internet ({src}); fine for a frontend, review otherwise.")
            elif src in _SKIP_PEERS or src.startswith(("identity:", "ip:")):
                warnings.append(f"{peer}: inbound from {src} not translated (unknown identity).")
                continue
            else:
                sel, warn = _peer_selector(src, namespace, workloads)
                if sel is None:
                    warnings.append(f"{peer}: inbound from {src} not translated.")
                    continue
                if warn:
                    warnings.append(warn)
                rule = {"fromEndpoints": [sel]}
            rule.update({"toPorts": _ports(ports)} if _ports(ports) else {})
            ingress.append(rule)

        egress: list[Obj] = []
        fqdns: dict[str, set] = defaultdict(set)
        needs_dns = False
        for dst, ports in sorted(egress_by_peer.items()):
            if dst.startswith("kube-system/") and {p for p, _ in ports} <= {53}:
                needs_dns = True
                continue
            if dst in _ENTITIES:
                egress.append({"toEntities": [_ENTITIES[dst]], **({"toPorts": _ports(ports)} if _ports(ports) else {})})
            elif dst.startswith("world:"):
                target = dst.partition(":")[2]
                if re.fullmatch(r"[0-9.]+|[0-9a-fA-F:]+", target):
                    egress.append({"toCIDR": [f"{target}/32" if "." in target else f"{target}/128"],
                                   **({"toPorts": _ports(ports)} if _ports(ports) else {})})
                    warnings.append(f"{peer}: egress to raw IP {target}; no DNS name was seen. Prefer toFQDNs if possible.")
                else:
                    fqdns[target] |= ports
                    needs_dns = True
            elif dst in _SKIP_PEERS or dst.startswith(("identity:", "ip:")):
                warnings.append(f"{peer}: egress to {dst} not translated (unknown identity).")
            else:
                sel, warn = _peer_selector(dst, namespace, workloads)
                if sel is None:
                    warnings.append(f"{peer}: egress to {dst} not translated.")
                    continue
                if warn:
                    warnings.append(warn)
                egress.append({"toEndpoints": [sel], **({"toPorts": _ports(ports)} if _ports(ports) else {})})
        for name, ports in sorted(fqdns.items()):
            egress.append({"toFQDNs": [{"matchName": name}], **({"toPorts": _ports(ports)} if _ports(ports) else {})})
        if needs_dns or egress:
            # DNS through Cilium's DNS proxy: required for toFQDNs, keeps DNS visible in Hubble.
            egress.insert(0, {
                "toEndpoints": [{"matchLabels": {_NS_LABEL: "kube-system", "k8s-app": "kube-dns"}}],
                "toPorts": [{"ports": [{"port": "53", "protocol": "UDP"}, {"port": "53", "protocol": "TCP"}],
                             "rules": {"dns": [{"matchPattern": "*"}]}}],
            })

        spec: Obj = {
            "description": f"Least-privilege policy for {peer}, generated from observed flows {window}".strip(),
            "endpointSelector": {"matchLabels": selector(wl)},
            # An empty rule list still selects the section: [{}] = deny everything in that direction.
            "ingress": ingress or [{}],
            "egress": egress or [{}],
        }
        policies.append({
            "apiVersion": "cilium.io/v2",
            "kind": "CiliumNetworkPolicy",
            "metadata": {
                "name": f"{wl.name}-least-privilege",
                "namespace": namespace,
                "labels": {"app.kubernetes.io/managed-by": "isovalent-mcp"},
            },
            "spec": spec,
        })
        summary.append({
            "policy": f"{wl.name}-least-privilege",
            "selects": selector(wl),
            "ingress_rules": len(ingress),
            "egress_rules": len(egress),
            "ingress_denied_entirely": not ingress,
            "egress_denied_entirely": not egress,
        })

    return {
        "namespace": namespace,
        "policies": summary,
        "warnings": sorted(set(warnings)),
        "yaml": yaml.safe_dump_all(policies, sort_keys=False, width=120),
        "how_to_roll_out": [
            "Review the YAML: every allowed path should be expected; anything surprising is worth investigating first.",
            "Enable policy audit mode (get_observability_config shows the current setting), apply, and watch for "
            "AUDIT verdicts with get_communication_summary: those are flows the policy would drop.",
            "When no unexpected AUDIT verdicts appear for a while, disable audit mode to enforce.",
        ],
    }
