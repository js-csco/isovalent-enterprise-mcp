"""Communication summary: aggregate Hubble flows into workload-to-workload edges.

Pure logic over an iterable of `flow.Flow` messages, so it can be tested with
synthetic flows and no cluster.

Counting rules
--------------
* Reply flows (is_reply=true) are skipped: they would show every connection a
  second time with source and destination swapped.
* One connection between two pods is usually observed twice: as EGRESS at the
  source endpoint and as INGRESS at the destination endpoint. Per edge we keep
  separate counters per direction and report the larger one, so a connection
  is not double counted.
* "flows" are Hubble flow events, not connections or bytes. They are a good
  relative measure of how chatty an edge is.
"""

from __future__ import annotations

import datetime as dt
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable

from ..hubble._proto.flow import flow_pb2

Obj = dict[str, Any]

_VERDICT = {v.number: v.name for v in flow_pb2.Verdict.DESCRIPTOR.values}
_DIRECTION = {v.number: v.name for v in flow_pb2.TrafficDirection.DESCRIPTOR.values}
_DROP_REASON = {v.number: v.name for v in flow_pb2.DropReason.DESCRIPTOR.values}

# Cilium reserved identities -> readable peer names.
_RESERVED = {
    "reserved:world": "world",
    "reserved:world-ipv4": "world",
    "reserved:world-ipv6": "world",
    "reserved:host": "host",
    "reserved:remote-node": "remote-node",
    "reserved:kube-apiserver": "kube-apiserver",
    "reserved:health": "cilium-health",
    "reserved:ingress": "cilium-ingress",
    "reserved:init": "init",
    "reserved:unmanaged": "unmanaged",
}


def peer_name(ep: flow_pb2.Endpoint, names: Iterable[str], ip: str) -> str:
    """A stable, human-readable name for one side of a flow.

    Pods are named namespace/workload (e.g. astronomy-shop/frontend), so all
    replicas of a Deployment collapse into one peer. Traffic leaving the cluster
    is named world:<dns name or ip>.
    """
    if ep.namespace and ep.workloads:
        return f"{ep.namespace}/{ep.workloads[0].name}"
    if ep.namespace and ep.pod_name:
        return f"{ep.namespace}/{ep.pod_name}"
    for label in ep.labels:
        if label in _RESERVED:
            base = _RESERVED[label]
            if base == "world":
                names = list(names)
                return f"world:{names[0] if names else ip}"
            return base
    if ep.identity:
        return f"identity:{ep.identity}"
    return f"ip:{ip}" if ip else "unknown"


def _l4(flow: flow_pb2.Flow) -> tuple[str, int | None]:
    l4 = flow.l4
    which = l4.WhichOneof("protocol")
    if which in ("TCP", "UDP", "SCTP"):
        return which, getattr(l4, which).destination_port
    return (which or "other"), None


@dataclass
class _Edge:
    by_direction: Counter = field(default_factory=Counter)  # direction -> flows
    verdicts: Counter = field(default_factory=Counter)  # (direction, verdict) -> flows
    drop_reasons: Counter = field(default_factory=Counter)
    policies: set[str] = field(default_factory=set)

    def flows(self) -> int:
        return max(self.by_direction.values(), default=0)

    def verdict_counts(self) -> dict[str, int]:
        """Per verdict, the larger of the per-direction counts (same dedup as flows())."""
        out: dict[str, int] = {}
        for (_, verdict), n in self.verdicts.items():
            out[verdict] = max(out.get(verdict, 0), n)
        return out


def summarize(
    flows: Iterable[flow_pb2.Flow],
    *,
    top: int = 100,
) -> Obj:
    """Aggregate flows into edges (src, dst, protocol, port) with verdict counts."""
    edges: dict[tuple[str, str, str, int | None], _Edge] = defaultdict(_Edge)
    dns: dict[str, Counter] = defaultdict(Counter)
    total = skipped_replies = 0
    first: dt.datetime | None = None
    last: dt.datetime | None = None

    for f in flows:
        total += 1
        if f.time.seconds:
            t = f.time.ToDatetime(tzinfo=dt.timezone.utc)
            first = t if first is None or t < first else first
            last = t if last is None or t > last else last

        src = peer_name(f.source, f.source_names, f.IP.source)
        dst = peer_name(f.destination, f.destination_names, f.IP.destination)

        # DNS (L7) flows: remember which names each workload resolves. That is
        # exactly what an egress toFQDNs policy needs later.
        if f.Type == flow_pb2.L7 and f.l7.WhichOneof("record") == "dns":
            query = f.l7.dns.query.rstrip(".")
            if query and not (f.HasField("is_reply") and f.is_reply.value):
                dns[src][query] += 1
            continue
        if f.Type == flow_pb2.L7:
            continue  # HTTP/Kafka L7 records: not aggregated yet

        if f.HasField("is_reply") and f.is_reply.value:
            skipped_replies += 1
            continue

        proto, port = _l4(f)
        edge = edges[(src, dst, proto, port)]
        direction = _DIRECTION.get(f.traffic_direction, "UNKNOWN")
        edge.by_direction[direction] += 1
        edge.verdicts[(direction, _VERDICT.get(f.verdict, str(f.verdict)))] += 1
        if f.verdict == flow_pb2.DROPPED:
            edge.drop_reasons[_DROP_REASON.get(f.drop_reason_desc, str(f.drop_reason_desc))] += 1
        for pol in list(f.egress_allowed_by) + list(f.ingress_allowed_by):
            edge.policies.add(f"{pol.namespace}/{pol.name}" if pol.namespace else pol.name)

    ranked = sorted(edges.items(), key=lambda kv: kv[1].flows(), reverse=True)
    edge_list = []
    for (src, dst, proto, port), e in ranked[:top]:
        entry: Obj = {
            "src": src,
            "dst": dst,
            "protocol": proto,
            "port": port,
            "flows": e.flows(),
            "verdicts": e.verdict_counts(),
        }
        if e.drop_reasons:
            entry["drop_reasons"] = dict(e.drop_reasons)
        if e.policies:
            entry["allowed_by"] = sorted(e.policies)
        edge_list.append(entry)

    dropped = [x for x in edge_list if x["verdicts"].get("DROPPED")]
    external = sorted(
        {x["dst"] for x in edge_list if x["dst"].startswith("world:")}
    )
    return {
        "time_range": {
            "first_flow": first.isoformat() if first else None,
            "last_flow": last.isoformat() if last else None,
        },
        "flows_read": total,
        "reply_flows_skipped": skipped_replies,
        "edges_total": len(edges),
        "edges_shown": len(edge_list),
        "edges": edge_list,
        "dropped_edges": [
            {k: x[k] for k in ("src", "dst", "protocol", "port", "verdicts", "drop_reasons") if k in x}
            for x in dropped
        ],
        "external_destinations": external,
        "dns_queries": {
            src: [q for q, _ in counts.most_common(15)] for src, counts in sorted(dns.items())
        },
    }


def namespace_filters(namespace: str | None) -> list[flow_pb2.FlowFilter]:
    """Whitelist: flows where either side is in `namespace` (filters are OR-ed)."""
    if not namespace:
        return []
    prefix = f"{namespace}/"
    return [
        flow_pb2.FlowFilter(source_pod=[prefix]),
        flow_pb2.FlowFilter(destination_pod=[prefix]),
    ]
