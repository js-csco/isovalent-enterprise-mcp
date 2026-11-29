"""Synthetic Hubble flows resembling the astronomy shop, plus a fake Observer gRPC server."""

from __future__ import annotations

import datetime as dt
from concurrent import futures

import grpc
from google.protobuf.wrappers_pb2 import BoolValue

from isovalent_mcp.hubble._proto.flow import flow_pb2 as fp
from isovalent_mcp.hubble._proto.observer import observer_pb2 as op
from isovalent_mcp.hubble._proto.observer import observer_pb2_grpc as og

NS = "astronomy-shop"
T0 = dt.datetime(2026, 11, 29, 10, 0, tzinfo=dt.timezone.utc)


def pod(workload, ns=NS):
    return fp.Endpoint(
        namespace=ns,
        pod_name=f"{workload}-abc-123",
        workloads=[fp.Workload(name=workload, kind="Deployment")],
        identity=1000 + len(workload),
    )


WORLD = fp.Endpoint(identity=2, labels=["reserved:world"])


def flow(src, dst, port, *, direction=fp.EGRESS, verdict=fp.FORWARDED, reply=None,
         proto="TCP", names=(), drop=None, seconds=0, dst_ip="10.42.0.20", allowed_by=()):
    f = fp.Flow(
        source=src,
        destination=dst,
        verdict=verdict,
        traffic_direction=direction,
        Type=fp.L3_L4,
        IP=fp.IP(source="10.42.0.10", destination=dst_ip),
        destination_names=list(names),
        egress_allowed_by=[fp.Policy(name=n, namespace=NS) for n in allowed_by],
    )
    f.time.FromDatetime(T0 + dt.timedelta(seconds=seconds))
    if proto == "TCP":
        f.l4.TCP.destination_port = port
    else:
        f.l4.UDP.destination_port = port
    if reply is not None:
        f.is_reply.CopyFrom(BoolValue(value=reply))
    if drop is not None:
        f.drop_reason_desc = drop
    return f


def dns_flow(src, query):
    f = fp.Flow(source=src, destination=pod("kube-dns", "kube-system"), Type=fp.L7)
    f.l7.dns.query = query
    f.is_reply.CopyFrom(BoolValue(value=False))
    return f


def astronomy_flows():
    fe, cart, valkey, checkout = pod("frontend"), pod("cart"), pod("valkey-cart"), pod("checkout")
    flows = []
    # frontend -> cart :8080, each seen at egress (frontend) and ingress (cart) -> 5 not 10
    for i in range(5):
        flows.append(flow(fe, cart, 8080, direction=fp.EGRESS, reply=False, seconds=i))
        flows.append(flow(fe, cart, 8080, direction=fp.INGRESS, reply=False, seconds=i))
        flows.append(flow(cart, fe, 43210, direction=fp.EGRESS, reply=True, seconds=i))  # reply
    # cart -> valkey :6379
    for i in range(3):
        flows.append(flow(cart, valkey, 6379, reply=False, seconds=10 + i, allowed_by=["cart-egress"]))
    # checkout -> internet (payment API), resolved via DNS
    flows.append(flow(checkout, WORLD, 443, names=["api.stripe.com"], dst_ip="1.2.3.4", seconds=20))
    flows.append(dns_flow(checkout, "api.stripe.com."))
    # something probing valkey directly and getting dropped
    flows.append(flow(fe, valkey, 6379, verdict=fp.DROPPED, drop=fp.POLICY_DENIED, seconds=30))
    return flows


class FakeObserver(og.ObserverServicer):
    def __init__(self, flows):
        self.flows = flows
        self.requests = []

    def GetFlows(self, request, context):
        self.requests.append(request)
        for f in self.flows:
            yield op.GetFlowsResponse(flow=f, node_name="core")

    def ServerStatus(self, request, context):
        return op.ServerStatusResponse(num_flows=len(self.flows), max_flows=4095, version="fake-1.19")


def start_fake_server(flows):
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
    servicer = FakeObserver(flows)
    og.add_ObserverServicer_to_server(servicer, server)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    return server, servicer, f"127.0.0.1:{port}"
