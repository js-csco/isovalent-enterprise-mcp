import pathlib

import jsonschema
import pytest
import yaml
from fastmcp import Client

from isovalent_mcp import server
from isovalent_mcp.hubble.client import Endpoint, HubbleClient
from isovalent_mcp.tools import flows as fl
from isovalent_mcp.tools import segmentation as seg

from fake_cluster import FakeCluster, deployment, service
from flow_fixtures import NS, astronomy_flows, start_fake_server

SCHEMA_FILE = pathlib.Path(__file__).parent / "schemas" / "ciliumnetworkpolicies.yaml"


def cnp_schema():
    crd = yaml.safe_load(SCHEMA_FILE.read_text())
    (version,) = [v for v in crd["spec"]["versions"] if v["name"] == "v2"]
    return version["schema"]["openAPIV3Schema"]


def validate(doc, schema):
    # No upfront check_schema(): the CRD uses Go regex syntax (\PC) in a field we never
    # generate, which Python's re cannot compile. Patterns are only compiled when used.
    jsonschema.Draft7Validator(schema).validate(doc)


def cluster():
    c = FakeCluster()
    c.workloads.append(deployment("checkout", NS, {"app.kubernetes.io/name": "checkout"}, "otel/demo:checkout", [8080]))
    return c


def inputs():
    c = cluster()
    edges = fl.summarize(astronomy_flows(), top=1000)["edges"]
    return edges, seg.workloads_from_k8s(c.list_workloads(), c.list_services())


def test_roles_and_evidence():
    edges, wls = inputs()
    result = seg.analyze(NS, edges, wls, existing_policies=[])
    roles = {w["workload"]: w["role"] for w in result["workloads"]}
    assert roles[f"{NS}/valkey-cart"] == "database"
    assert roles[f"{NS}/cart"] == "backend"
    assert roles[f"{NS}/checkout"] == "client"  # only calls out (to the internet)
    db = next(w for w in result["workloads"] if w["workload"] == f"{NS}/valkey-cart")
    assert any("6379 (Redis/Valkey)" in e for e in db["evidence"])
    assert result["tiers"]["database"] == [f"{NS}/valkey-cart"]


def test_findings():
    edges, wls = inputs()
    titles = [f["title"] for f in seg.analyze(NS, edges, wls, existing_policies=[])["findings"]]
    assert titles[0] == "No network policy in this namespace"
    assert "Traffic already being dropped" in titles  # frontend -> valkey was dropped
    assert seg.analyze(NS, edges, wls, existing_policies=["x"])["findings"][0]["title"] != titles[0]


def test_frontend_by_nodeport_service():
    c = cluster()
    c.services.append({"metadata": {"name": "fe-np", "namespace": NS},
                       "spec": {"type": "NodePort", "selector": {"app.kubernetes.io/name": "frontend"}, "ports": []}})
    edges = fl.summarize(astronomy_flows())["edges"]
    wls = seg.workloads_from_k8s(c.list_workloads(), c.list_services())
    roles = {w["workload"]: w["role"] for w in seg.analyze(NS, edges, wls, [])["workloads"]}
    assert roles[f"{NS}/frontend"] == "frontend"


def test_generated_policies_are_least_privilege():
    edges, wls = inputs()
    out = seg.generate(NS, edges, wls, window="(test)")
    docs = {d["metadata"]["name"]: d for d in yaml.safe_load_all(out["yaml"])}
    cart = docs["cart-least-privilege"]["spec"]
    assert cart["endpointSelector"] == {"matchLabels": {"app.kubernetes.io/name": "cart"}}
    # ingress only from frontend on 8080
    assert cart["ingress"] == [{
        "fromEndpoints": [{"matchLabels": {"app.kubernetes.io/name": "frontend"}}],
        "toPorts": [{"ports": [{"port": "8080", "protocol": "TCP"}]}],
    }]
    # egress: DNS first, then valkey on 6379
    assert cart["egress"][0]["toPorts"][0]["rules"] == {"dns": [{"matchPattern": "*"}]}
    assert {"toEndpoints": [{"matchLabels": {"app.kubernetes.io/name": "valkey-cart"}}],
            "toPorts": [{"ports": [{"port": "6379", "protocol": "TCP"}]}]} in cart["egress"]
    # internet egress by name
    checkout = docs["checkout-least-privilege"]["spec"]
    assert {"toFQDNs": [{"matchName": "api.stripe.com"}],
            "toPorts": [{"ports": [{"port": "443", "protocol": "TCP"}]}]} in checkout["egress"]
    assert checkout["ingress"] == [{}]  # nothing observed inbound -> deny all ingress
    # the dropped frontend -> valkey attempt must NOT become an allow rule
    valkey = docs["valkey-cart-least-privilege"]["spec"]
    sources = [r["fromEndpoints"][0]["matchLabels"] for r in valkey["ingress"]]
    assert sources == [{"app.kubernetes.io/name": "cart"}]


def test_generated_policies_validate_against_cilium_crd():
    edges, wls = inputs()
    # add cross-namespace, entity and raw-IP peers to exercise every rule shape
    edges = edges + [
        {"src": "monitoring/prometheus", "dst": f"{NS}/cart", "protocol": "TCP", "port": 9464, "flows": 1, "verdicts": {}},
        {"src": "host", "dst": f"{NS}/cart", "protocol": "TCP", "port": 8080, "flows": 1, "verdicts": {}},
        {"src": f"{NS}/cart", "dst": "kube-apiserver", "protocol": "TCP", "port": 6443, "flows": 1, "verdicts": {}},
        {"src": f"{NS}/cart", "dst": "world:1.2.3.4", "protocol": "TCP", "port": 443, "flows": 1, "verdicts": {}},
    ]
    out = seg.generate(NS, edges, wls)
    schema = cnp_schema()
    docs = list(yaml.safe_load_all(out["yaml"]))
    assert len(docs) == 4
    for doc in docs:
        validate(doc, schema)
    cart = next(d for d in docs if d["metadata"]["name"] == "cart-least-privilege")["spec"]
    assert {"fromEndpoints": [{"matchLabels": {"k8s:io.kubernetes.pod.namespace": "monitoring"}}],
            "toPorts": [{"ports": [{"port": "9464", "protocol": "TCP"}]}]} in cart["ingress"]
    assert any("raw IP 1.2.3.4" in w for w in out["warnings"])
    assert any("monitoring/prometheus" in w for w in out["warnings"])


def test_validation_actually_rejects_bad_policies():
    """Guard against a schema that accepts anything."""
    with pytest.raises(jsonschema.ValidationError):
        validate(
            {"apiVersion": "cilium.io/v2", "kind": "CiliumNetworkPolicy", "metadata": {"name": "x"},
             "spec": {"endpointSelector": {}, "ingress": [{"toPorts": [{"ports": [{"port": 80}]}]}]}},
            cnp_schema(),
        )


# --- end to end over MCP ---------------------------------------------------------

@pytest.fixture
def mcp_env(monkeypatch):
    srv, _, addr = start_fake_server(astronomy_flows())
    monkeypatch.setattr(server, "_cluster", cluster())
    monkeypatch.setattr(server, "_flow_sources", {
        "timescape": HubbleClient(Endpoint("timescape", addr)),
        "relay": HubbleClient(Endpoint("relay", addr)),
    })
    yield
    srv.stop(None)


def call(tool, args):
    import asyncio

    async def go():
        async with Client(server.mcp) as c:
            return await c.call_tool(tool, args)

    return asyncio.run(go()).structured_content


def test_mcp_analyze_and_generate(mcp_env):
    a = call("analyze_segmentation", {"namespace": NS})
    assert a["data_quality"]["sources"]["timescape"]["flows"] > 0
    assert a["data_quality"]["sources"]["relay"]["flows"] > 0
    g = call("generate_cilium_policy", {"namespace": NS, "source": "relay"})
    assert "kind: CiliumNetworkPolicy" in g["yaml"]


def test_mcp_unknown_namespace(mcp_env):
    from fastmcp.exceptions import ToolError

    with pytest.raises(ToolError, match="does not exist"):
        call("analyze_segmentation", {"namespace": "nope"})


def test_otel_demo_images_are_not_all_telemetry():
    """Regression: 'otel/...' or 'open-telemetry/...' orgs must not make every service telemetry."""
    wl = seg.Workload(NS, "cart", "Deployment", {}, ["ghcr.io/open-telemetry/demo:2.0.2-cart"], {8080})
    caller = [{"src": f"{NS}/frontend", "dst": f"{NS}/cart", "port": 8080, "protocol": "TCP", "verdicts": {"FORWARDED": 1}}]
    assert seg.classify(wl, caller, [])[0] == "backend"
    collector = seg.Workload(NS, "otel-collector", "Deployment", {}, ["otel/opentelemetry-collector-contrib:0.120"], set())
    assert seg.classify(collector, caller, [])[0] == "telemetry"


def test_dropped_only_edges_never_become_allow_rules():
    edges, wls = inputs()
    out = seg.generate(NS, edges, wls)
    assert any("only ever dropped" in w and "frontend" in w and "valkey-cart" in w for w in out["warnings"])
    frontend = next(d for d in yaml.safe_load_all(out["yaml"]) if d["metadata"]["name"] == "frontend-least-privilege")
    assert "valkey-cart" not in yaml.safe_dump(frontend["spec"]["egress"])


def test_shipped_networkpolicy_is_valid():
    path = pathlib.Path(__file__).parent.parent / "deploy" / "k8s" / "networkpolicy.yaml"
    (doc,) = list(yaml.safe_load_all(path.read_text()))
    validate(doc, cnp_schema())
    assert doc["spec"]["ingress"][0]["fromCIDR"] == ["10.10.2.0/24"]


def test_deployment_manifest_settings():
    path = pathlib.Path(__file__).parent.parent / "deploy" / "k8s" / "deployment.yaml"
    deploy, svc = list(yaml.safe_load_all(path.read_text()))
    container = deploy["spec"]["template"]["spec"]["containers"][0]
    assert container["envFrom"][0]["configMapRef"] == {"name": "isovalent-mcp-settings", "optional": True}
    assert svc["spec"]["externalTrafficPolicy"] == "Local"
    # the policy selects the pods the deployment creates
    assert deploy["spec"]["template"]["metadata"]["labels"]["app.kubernetes.io/name"] == "isovalent-mcp"
