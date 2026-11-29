import datetime as dt

import pytest

from isovalent_mcp.hubble._proto.flow import flow_pb2 as fp
from isovalent_mcp.hubble.client import Endpoint, FlowSourceError, HubbleClient
from isovalent_mcp.tools import flows as fl

from flow_fixtures import NS, T0, astronomy_flows, start_fake_server


def edge(summary, src, dst, port):
    return next(e for e in summary["edges"] if (e["src"], e["dst"], e["port"]) == (src, dst, port))


def test_summarize_counts_each_connection_once():
    s = fl.summarize(astronomy_flows())
    e = edge(s, f"{NS}/frontend", f"{NS}/cart", 8080)
    assert e["flows"] == 5  # egress + ingress observations not double counted
    assert e["verdicts"] == {"FORWARDED": 5}
    assert s["reply_flows_skipped"] == 5
    assert not any(e["src"] == f"{NS}/cart" and e["dst"] == f"{NS}/frontend" for e in s["edges"])


def test_summarize_world_dns_and_drops():
    s = fl.summarize(astronomy_flows())
    assert s["external_destinations"] == ["world:api.stripe.com"]
    assert s["dns_queries"] == {f"{NS}/checkout": ["api.stripe.com"]}
    (drop,) = s["dropped_edges"]
    assert (drop["src"], drop["dst"], drop["port"]) == (f"{NS}/frontend", f"{NS}/valkey-cart", 6379)
    assert drop["drop_reasons"] == {"POLICY_DENIED": 1}
    assert edge(s, f"{NS}/cart", f"{NS}/valkey-cart", 6379)["allowed_by"] == [f"{NS}/cart-egress"]


def test_summarize_edges_sorted_and_limited():
    s = fl.summarize(astronomy_flows(), top=2)
    assert s["edges_shown"] == 2 and s["edges_total"] == 4
    assert [e["flows"] for e in s["edges"]] == sorted((e["flows"] for e in s["edges"]), reverse=True)
    assert s["time_range"]["first_flow"] == T0.isoformat()


def test_peer_name_fallbacks():
    assert fl.peer_name(fp.Endpoint(labels=["reserved:host"]), [], "") == "host"
    assert fl.peer_name(fp.Endpoint(labels=["reserved:world"]), [], "8.8.8.8") == "world:8.8.8.8"
    assert fl.peer_name(fp.Endpoint(namespace="x", pod_name="p"), [], "") == "x/p"
    assert fl.peer_name(fp.Endpoint(identity=42), [], "") == "identity:42"


def test_namespace_filters():
    flt = fl.namespace_filters(NS)
    assert [list(f.source_pod) for f in flt] == [[f"{NS}/"], []]
    assert [list(f.destination_pod) for f in flt] == [[], [f"{NS}/"]]
    assert fl.namespace_filters(None) == []


# --- real gRPC against a fake Observer server -------------------------------

@pytest.fixture
def fake_server():
    server, servicer, addr = start_fake_server(astronomy_flows())
    yield servicer, addr
    server.stop(None)


def test_client_streams_flows_and_sends_window(fake_server):
    servicer, addr = fake_server
    client = HubbleClient(Endpoint("timescape", addr))
    since = T0 - dt.timedelta(hours=1)
    got = list(client.get_flows(since, T0, fl.namespace_filters(NS), [], max_flows=1000, timeout=5))
    assert len(got) == len(astronomy_flows())
    req = servicer.requests[0]
    assert req.since.ToDatetime(tzinfo=dt.timezone.utc) == since
    assert req.until.ToDatetime(tzinfo=dt.timezone.utc) == T0
    assert len(req.whitelist) == 2


def test_client_stops_at_max_flows(fake_server):
    _, addr = fake_server
    stats = {}
    got = list(HubbleClient(Endpoint("relay", addr)).get_flows(T0, None, [], [], 3, 5, stats))
    assert len(got) == 3 and stats["stopped_by"] == "max_flows"


def test_client_server_status(fake_server):
    _, addr = fake_server
    status = HubbleClient(Endpoint("relay", addr)).server_status()
    assert status["version"] == "fake-1.19" and status["max_flows_buffered"] == 4095


def test_client_unreachable_gives_hint():
    client = HubbleClient(Endpoint("timescape", "127.0.0.1:1"))
    with pytest.raises(FlowSourceError, match="TLS"):
        client.server_status(timeout=2)
