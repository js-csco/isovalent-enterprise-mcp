"""End-to-end over the MCP protocol with FastMCP's in-memory client."""

import asyncio

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from isovalent_mcp import server
from isovalent_mcp.hubble.client import Endpoint, HubbleClient

from fake_cluster import FakeCluster
from flow_fixtures import NS, astronomy_flows, start_fake_server


@pytest.fixture(autouse=True)
def fake_cluster(monkeypatch):
    monkeypatch.setattr(server, "_cluster", FakeCluster())


def run(coro):
    return asyncio.run(coro)


def test_tools_are_listed_read_only():
    async def go():
        async with Client(server.mcp) as c:
            return await c.list_tools()

    tools = {t.name: t for t in run(go())}
    assert set(tools) == {
        "get_platform_status",
        "get_inventory",
        "list_policies",
        "get_communication_summary",
        "check_flow_sources",
        "check_permissions",
        "get_observability_config",
        "analyze_segmentation",
        "generate_cilium_policy",
    }
    for t in tools.values():
        assert t.annotations.read_only_hint is True


def test_call_get_inventory():
    async def go():
        async with Client(server.mcp) as c:
            return await c.call_tool("get_inventory", {"namespace": "astronomy-shop"})

    data = run(go()).structured_content
    assert data["namespaces"][0]["namespace"] == "astronomy-shop"


def test_validation_error_becomes_tool_error():
    async def go():
        async with Client(server.mcp) as c:
            await c.call_tool("list_policies", {"kinds": ["Bogus"]})

    with pytest.raises(ToolError, match="Unknown policy kinds"):
        run(go())


@pytest.fixture
def fake_hubble(monkeypatch):
    srv, _, addr = start_fake_server(astronomy_flows())
    monkeypatch.setattr(server, "_flow_sources", {"timescape": HubbleClient(Endpoint("timescape", addr))})
    yield addr
    srv.stop(None)


def test_call_get_communication_summary(fake_hubble):
    async def go():
        async with Client(server.mcp) as c:
            return await c.call_tool("get_communication_summary", {"namespace": NS, "since_minutes": 30})

    data = run(go()).structured_content
    assert data["query"]["source"] == "timescape"
    assert data["edges"][0]["src"] == f"{NS}/frontend"
    assert data["notes"] == []


def test_check_flow_sources(fake_hubble, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(
        server, "settings", replace(server.settings, timescape_addr=fake_hubble, timescape_tls=False, relay_addr="127.0.0.1:1")
    )

    async def go():
        async with Client(server.mcp) as c:
            return await c.call_tool("check_flow_sources", {})

    data = run(go()).structured_content
    assert data["timescape"]["ok"] is True
    assert data["relay"]["ok"] is False and "alternate_tls_error" in data["relay"]


def test_empty_summary_names_missing_namespace(fake_hubble, monkeypatch):
    from isovalent_mcp.hubble.client import HubbleClient, Endpoint
    from flow_fixtures import start_fake_server

    srv, _, addr = start_fake_server([])
    monkeypatch.setattr(server, "_flow_sources", {"relay": HubbleClient(Endpoint("relay", addr))})
    try:
        async def go():
            async with Client(server.mcp) as c:
                return await c.call_tool(
                    "get_communication_summary", {"namespace": "otel-demo", "source": "relay"}
                )

        notes = " ".join(run(go()).structured_content["notes"])
        assert "'otel-demo' does not exist" in notes and "astronomy-shop" in notes
    finally:
        srv.stop(None)


def test_check_permissions_reports_missing(monkeypatch):
    cluster = FakeCluster()
    cluster.denied = {"configmaps"}
    monkeypatch.setattr(server, "_cluster", cluster)

    async def go():
        async with Client(server.mcp) as c:
            return await c.call_tool("check_permissions", {})

    data = run(go()).structured_content
    assert data["all_granted"] is False
    assert all(m.startswith("get configmap") for m in data["missing"])
    assert "get configmap mcp/hubble-ca-cert (CA for timescape)" in data["missing"]
    assert "get configmap kube-system/hubble-timescape-config" in data["missing"]
    assert data["permissions"]["list pods"] is True


def test_platform_status_reports_cluster_name(monkeypatch):
    cluster = FakeCluster()
    cluster.configmaps[("kube-system", "cilium-config")] = {"cluster-name": "hereisyourapp"}
    monkeypatch.setattr(server, "_cluster", cluster)
    monkeypatch.setattr(server, "_cluster_name", None)
    monkeypatch.delenv("CLUSTER_NAME", raising=False)
    assert server.get_platform_status()["cluster_name"] == "hereisyourapp"
    monkeypatch.setenv("CLUSTER_NAME", "core")
    assert server.cluster_name() == "core"
