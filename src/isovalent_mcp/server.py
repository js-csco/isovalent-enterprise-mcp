"""FastMCP server exposing Isovalent Enterprise (Cilium, Tetragon, Timescape) tools."""

from __future__ import annotations

import datetime as dt
import functools
import logging
import os
from dataclasses import replace
from typing import Annotated, Any, Callable, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from . import __version__
from .auth import auth_diagnosis, build_auth
from .config import Settings
from .hubble.client import Endpoint, FlowSource, FlowSourceError, HubbleClient
from .hubble.tlsprobe import probe_tls
from .k8s import Cluster, ClusterError, KubeCluster
from .tools import flows as fl
from .tools import inventory as inv
from .tools import obsconfig
from .tools import segmentation as seg

log = logging.getLogger("isovalent_mcp")

INSTRUCTIONS = """\
Tools for an Isovalent Enterprise Kubernetes cluster (Cilium, Hubble, Tetragon, Timescape).
Start with get_platform_status to see which components are installed and healthy,
(check_permissions explains Forbidden errors), then get_inventory for workloads/services per namespace, and list_policies for existing
Cilium network policies and Tetragon tracing policies.
get_communication_summary shows who talks to whom (from Hubble Timescape history or live
Hubble Relay flows), aggregated per workload pair, port and verdict. If it fails, run
check_flow_sources. analyze_segmentation classifies workloads into tiers and lists risks;
generate_cilium_policy drafts least-privilege policies as YAML. All current tools are
read-only: nothing is ever applied to the cluster.
"""

READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}

settings = Settings.from_env()
COMMIT = os.getenv("ISOVALENT_MCP_COMMIT", "dev")[:12]
# What was built: a release tag (v0.2.0) or a branch name (main). Falls back to the package version.
RELEASE = os.getenv("ISOVALENT_MCP_VERSION") or __version__
auth_provider = build_auth(settings.auth_mode, settings.tokens_file)
mcp = FastMCP("isovalent-enterprise", instructions=INSTRUCTIONS, version=RELEASE, auth=auth_provider)

_cluster: Cluster | None = None
_flow_sources: dict[str, FlowSource] = {}


def flow_endpoints() -> dict[str, Endpoint]:
    return {
        "timescape": Endpoint(
            "timescape",
            settings.timescape_addr,
            settings.timescape_tls,
            settings.timescape_ca_file,
            settings.timescape_server_name,
            settings.timescape_cert_file,
            settings.timescape_key_file,
            settings.timescape_ca_configmap,
        ),
        "relay": Endpoint(
            "relay",
            settings.relay_addr,
            settings.relay_tls,
            settings.relay_ca_file,
            settings.relay_server_name,
            settings.relay_cert_file,
            settings.relay_key_file,
            settings.relay_ca_configmap,
        ),
    }


def own_namespace() -> str:
    """Namespace this pod runs in (from the service account mount), default 'mcp'."""
    try:
        with open("/var/run/secrets/kubernetes.io/serviceaccount/namespace") as fh:
            return fh.read().strip() or "mcp"
    except OSError:
        return "mcp"


def with_ca(ep: Endpoint) -> Endpoint:
    """Load the CA certificate from a ConfigMap via the Kubernetes API.

    ca_configmap is a comma-separated list of "namespace/name[:key]"; the first one that
    exists wins. Default: kube-system/hubble-ca-cert (published by some Cilium installs),
    then mcp/hubble-ca-cert (a copy of the public CA certificate next to this server).
    RBAC only allows ConfigMaps named hubble-ca-cert, so copies must use that name."""
    if not ep.tls or ep.ca_file or ep.ca_pem:
        return ep
    items = [x.strip() for x in (ep.ca_configmap or "").split(",") if x.strip()]
    # Always fall back to a copy in the server's own namespace, so the CA works even
    # when the deployment's env var is older than this code.
    own = f"{own_namespace()}/hubble-ca-cert"
    if not any(i.partition(":")[0] == own for i in items):
        items.append(own)
    tried = []
    for item in items:
        ref, _, key = item.partition(":")
        namespace, _, name = ref.partition("/")
        if not namespace or not name:
            raise FlowSourceError(
                f"{ep.name}: CA ConfigMap must look like 'namespace/name[:key]', got '{item}'."
            )
        key = key or "ca.crt"
        try:
            pem = get_cluster().get_configmap_value(namespace, name, key)
        except ClusterError as exc:
            raise FlowSourceError(f"{ep.name}: cannot read CA ConfigMap {ref}: {exc}") from exc
        if pem:
            return replace(ep, ca_pem=pem.encode())
        tried.append(f"{ref} (key {key})")
    raise FlowSourceError(
        f"{ep.name}: CA ConfigMap not found, tried: {', '.join(tried)}. Copy the public CA "
        "certificate (key ca.crt of the Secret kube-system/cilium-ca, never ca.key) into a "
        "ConfigMap named hubble-ca-cert with key ca.crt in namespace mcp."
    )


def get_flow_source(name: str) -> FlowSource:
    if name not in _flow_sources:
        _flow_sources[name] = HubbleClient(with_ca(flow_endpoints()[name]))
    return _flow_sources[name]


_cluster_name: str | None = None


def cluster_name() -> str | None:
    """Cilium's cluster-name (from cilium-config), so answers from several clusters are not mixed up.
    CLUSTER_NAME overrides it, e.g. when both clusters still use Cilium's default name."""
    global _cluster_name
    if os.getenv("CLUSTER_NAME"):
        return os.getenv("CLUSTER_NAME")
    if _cluster_name is None:
        try:
            _cluster_name = get_cluster().get_configmap_value("kube-system", "cilium-config", "cluster-name") or ""
        except Exception:  # informational only
            return None
    return _cluster_name or None


def get_cluster() -> Cluster:
    """Connect lazily, so the server starts (and can be inspected) without a cluster."""
    global _cluster
    if _cluster is None:
        try:
            _cluster = KubeCluster()
        except Exception as exc:  # config errors, missing kubeconfig, ...
            raise ToolError(f"Cannot connect to Kubernetes: {exc}") from exc
    return _cluster


def cluster_tool(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Turn cluster/validation errors into clean ToolErrors for the model."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except (ClusterError, FlowSourceError, ValueError) as exc:
            raise ToolError(str(exc)) from exc

    return wrapper


@mcp.tool(annotations=READ_ONLY)
@cluster_tool
def get_platform_status() -> dict:
    """Show which Isovalent components (Cilium agent/operator, Hubble Relay/UI, Tetragon,
    Timescape) run in the cluster, their readiness, node coverage and image versions."""
    return {
        "cluster_name": cluster_name(),
        "mcp_server": {"version": RELEASE, "commit": COMMIT},
        **inv.platform_status(get_cluster()),
    }


@mcp.tool(annotations=READ_ONLY)
@cluster_tool
def get_inventory(
    namespace: Annotated[
        str | None, Field(description="Limit to one namespace. Omit for all application namespaces.")
    ] = None,
    include_system: Annotated[
        bool, Field(description="Also include system namespaces such as kube-system.")
    ] = False,
) -> dict:
    """Inventory of workloads (Deployments, StatefulSets, DaemonSets), their pod labels and
    ports, Services, and which namespaces have network policies, grouped by namespace."""
    return inv.inventory(
        get_cluster(),
        settings.system_namespaces,
        namespace=namespace,
        include_system=include_system,
    )


@mcp.tool(annotations=READ_ONLY)
@cluster_tool
def list_policies(
    namespace: Annotated[
        str | None,
        Field(description="Limit namespaced policies to this namespace. Cluster-wide policies are always shown."),
    ] = None,
    kinds: Annotated[
        list[str] | None,
        Field(description=f"Policy kinds to list. Default: all of {list(inv.POLICY_KINDS)}."),
    ] = None,
    include_spec: Annotated[
        bool, Field(description="Include the full policy spec, not just a summary.")
    ] = False,
) -> dict:
    """List Cilium network policies (namespaced and cluster-wide), Kubernetes NetworkPolicies
    and Tetragon TracingPolicies with a short summary of what each one selects and does."""
    return inv.policies(get_cluster(), namespace=namespace, kinds=kinds, include_spec=include_spec)


def _no_flows_hint(namespace: str | None) -> str:
    """Explain an empty result; the most common cause is a wrong namespace name."""
    if namespace:
        try:
            existing = sorted(n["metadata"]["name"] for n in get_cluster().list_namespaces())
        except Exception:  # hint only; never fail the tool because of it
            existing = []
        if existing and namespace not in existing:
            return f"Namespace '{namespace}' does not exist. Existing namespaces: {existing}."
    return (
        "No flows found in this window. Try a longer since_minutes, another source, "
        "or run check_flow_sources."
    )


@mcp.tool(annotations=READ_ONLY)
@cluster_tool
def get_communication_summary(
    namespace: Annotated[
        str | None,
        Field(description="Only flows where the source or destination is in this namespace. Omit for all."),
    ] = None,
    since_minutes: Annotated[
        int, Field(ge=1, le=7 * 24 * 60, description="How far back to look, in minutes (default 60).")
    ] = 60,
    source: Annotated[
        Literal["timescape", "relay"],
        Field(
            description="timescape = stored flow history (default); relay = live flows from "
            "Hubble Relay's short in-memory buffer (only the last few minutes)."
        ),
    ] = "timescape",
    top: Annotated[int, Field(ge=1, le=500, description="Maximum number of edges to return.")] = 100,
) -> dict:
    """Who talks to whom: aggregates Hubble flows into edges
    (source workload -> destination workload, protocol, port) with flow counts and verdicts
    (FORWARDED / DROPPED / AUDIT), drop reasons, policies that allowed the traffic,
    external destinations (world:<dns name or ip>) and DNS names each workload resolves.
    Workloads are named namespace/workload. Use this as the basis for network
    segmentation and policy design."""
    until = dt.datetime.now(dt.timezone.utc)
    since = until - dt.timedelta(minutes=since_minutes)
    stats: dict = {}
    flows = get_flow_source(source).get_flows(
        since=since,
        until=until,
        whitelist=fl.namespace_filters(namespace),
        blacklist=[],
        max_flows=settings.max_flows,
        timeout=settings.flow_query_timeout,
        stats=stats,
    )
    result = fl.summarize(flows, top=top)
    notes = []
    if stats.get("stopped_by") == "max_flows":
        notes.append(
            f"Stopped after {settings.max_flows} flows; the summary covers only part of the "
            "window. Use a shorter since_minutes or a namespace filter."
        )
    elif stats.get("stopped_by") == "timeout":
        notes.append(
            f"Query hit the {settings.flow_query_timeout:.0f}s timeout; the summary covers only "
            "part of the window."
        )
    if source == "relay":
        notes.append("Relay only holds a short buffer of recent flows; use timescape for history.")
    if result["flows_read"] == 0:
        notes.append(_no_flows_hint(namespace))
    return {
        "query": {
            "source": source,
            "namespace": namespace,
            "since": since.isoformat(),
            "until": until.isoformat(),
        },
        **result,
        "notes": notes,
    }


_ENV_PREFIX = {"timescape": "TIMESCAPE", "relay": "HUBBLE_RELAY"}

# What the server needs, as (description, verb, resource, group, namespace, name).
REQUIRED_PERMISSIONS = [
    ("list namespaces", "list", "namespaces", "", None, None),
    ("list pods", "list", "pods", "", None, None),
    ("list services", "list", "services", "", None, None),
    ("list deployments", "list", "deployments", "apps", None, None),
    ("list statefulsets", "list", "statefulsets", "apps", None, None),
    ("list daemonsets", "list", "daemonsets", "apps", None, None),
    ("list networkpolicies", "list", "networkpolicies", "networking.k8s.io", None, None),
    ("list ciliumnetworkpolicies", "list", "ciliumnetworkpolicies", "cilium.io", None, None),
    ("list ciliumclusterwidenetworkpolicies", "list", "ciliumclusterwidenetworkpolicies", "cilium.io", None, None),
    ("list tracingpolicies", "list", "tracingpolicies", "cilium.io", None, None),
    ("list tracingpoliciesnamespaced", "list", "tracingpoliciesnamespaced", "cilium.io", None, None),
    ("list nodes", "list", "nodes", "", None, None),
] + [
    (f"get configmap {ns}/{name}", "get", "configmaps", "", ns, name)
    for ns, name in obsconfig.CONFIGMAPS.values()
]


@mcp.tool(annotations=READ_ONLY)
@cluster_tool
def check_permissions() -> dict:
    """Check which Kubernetes permissions the MCP server's service account has, the same
    check as `kubectl auth can-i`. Use it when a tool reports Forbidden, or after
    changing deploy/k8s/rbac.yaml, to confirm the new RBAC rules are active."""
    cluster = get_cluster()
    checks = list(REQUIRED_PERMISSIONS)
    for ep in flow_endpoints().values():
        if ep.tls and not ep.ca_file:
            items = [x.strip() for x in (ep.ca_configmap or "").split(",") if x.strip()]
            own = f"{own_namespace()}/hubble-ca-cert"
            if not any(i.partition(":")[0] == own for i in items):
                items.append(own)
            for item in items:
                ns, _, name = item.partition(":")[0].partition("/")
                checks.append((f"get configmap {ns}/{name} (CA for {ep.name})", "get", "configmaps", "", ns, name))
    results = {desc: cluster.can_i(verb, res, group, ns, name) for desc, verb, res, group, ns, name in checks}
    missing = [d for d, ok in results.items() if not ok]
    return {
        "all_granted": not missing,
        "missing": missing,
        "permissions": results,
        "hint": "Re-apply deploy/k8s/rbac.yaml (Portainer: Pull and redeploy) and run this again; "
        "RBAC changes apply immediately, no pod restart needed."
        if missing
        else None,
    }


def _tls_advice(name: str, ep: Endpoint, cert: dict, error: str = "") -> list[str]:
    """Turn a TLS probe of the server into the configuration steps that are still missing."""
    env = _ENV_PREFIX[name]
    if not cert.get("tls"):
        return []
    steps = []
    if not ep.tls:
        steps.append(f"The server uses TLS: set {env}_TLS=true.")
    if "CA ConfigMap" in error and "Forbidden" in error:
        steps.append(
            "A CA ConfigMap is configured, but the service account may not read it. Re-apply "
            "deploy/k8s/rbac.yaml (the ClusterRole isovalent-mcp-read allows 'get' on ConfigMaps "
            "named hubble-ca-cert) and confirm with the check_permissions tool."
        )
    elif "CA ConfigMap" in error:
        steps.append(error.partition(": ")[2] or error)
    elif cert.get("issuer") and not (ep.ca_configmap or ep.ca_file):
        where = (
            f" Cilium publishes it as the ConfigMap kube-system/hubble-ca-cert: set "
            f"{env}_CA_CONFIGMAP=kube-system/hubble-ca-cert."
            if cert["issuer"] == "Cilium CA"
            else f" Put it in a ConfigMap and set {env}_CA_CONFIGMAP=<namespace>/<name>."
        )
        steps.append(f"Its certificate is issued by '{cert['issuer']}', so the server needs that CA.{where}")
    elif cert.get("issuer"):
        steps.append(
            f"A CA is configured, but the certificate (issuer '{cert['issuer']}') still fails "
            "verification: check that the configured CA is that issuer."
        )
    if cert.get("dns_names") and not cert.get("address_matches_cert") and not ep.server_name:
        steps.append(
            f"The certificate is not valid for '{ep.address.rpartition(':')[0]}': set "
            f"{env}_SERVER_NAME to one of {cert['dns_names']}."
        )
    if cert.get("client_cert_required") and not ep.cert_file:
        steps.append(
            f"The server requires a client certificate (mTLS): set {env}_CLIENT_CERT_FILE and "
            f"{env}_CLIENT_KEY_FILE."
        )
    return steps


@mcp.tool(annotations=READ_ONLY)
def check_flow_sources() -> dict:
    """Diagnose connectivity to Hubble Timescape and Hubble Relay: reachability, server
    status and version. If the configured mode fails, the other TLS mode is tried too,
    and the server's TLS certificate is inspected (issuer, valid names, mTLS) to explain
    exactly which settings are missing."""
    report = {}
    for name, ep in flow_endpoints().items():
        entry: dict[str, Any] = {"address": ep.address, "tls": ep.tls}
        if ep.ca_configmap:
            entry["ca_configmap"] = ep.ca_configmap
        try:
            ep = with_ca(ep)
            entry["status"] = HubbleClient(ep).server_status()
            entry["ok"] = True
        except FlowSourceError as exc:
            entry["ok"] = False
            entry["error"] = str(exc)
            alt = replace(ep, tls=not ep.tls)
            try:
                HubbleClient(alt).server_status()
                env = _ENV_PREFIX[name] + "_TLS"
                entry["hint"] = f"Works with tls={alt.tls}: set {env}={str(alt.tls).lower()}."
            except FlowSourceError as alt_exc:
                entry["alternate_tls_error"] = str(alt_exc)
                cert = probe_tls(ep.address)
                entry["server_certificate"] = cert
                if advice := _tls_advice(name, ep, cert, entry["error"]):
                    entry["next_steps"] = advice
        report[name] = entry
    return report


@mcp.tool(annotations=READ_ONLY)
@cluster_tool
def get_observability_config() -> dict:
    """How flow observability and policy enforcement are configured: Hubble settings and
    flow export filters from cilium-config, Hubble Relay settings, and Timescape's config
    (what it ingests, keeps and for how long). Also shows the policy enforcement mode and
    whether policy audit mode is on. Use it to explain why Timescape holds fewer flows than
    Relay, or before proposing policies. Credentials are redacted."""
    return obsconfig.observability_config(get_cluster())


def _segmentation_inputs(namespace: str, since_minutes: int, source: str) -> tuple[list, dict, list, dict]:
    """Edges (from one or both flow sources), all workloads, existing policies, data quality."""
    cluster = get_cluster()
    existing = sorted(n["metadata"]["name"] for n in cluster.list_namespaces())
    if namespace not in existing:
        raise ValueError(f"Namespace '{namespace}' does not exist. Existing namespaces: {existing}.")
    until = dt.datetime.now(dt.timezone.utc)
    since = until - dt.timedelta(minutes=since_minutes)
    sources = ["timescape", "relay"] if source == "both" else [source]
    flows: list = []
    quality: dict[str, Any] = {"window": f"{since.isoformat()} .. {until.isoformat()}", "sources": {}}
    for name in sources:
        stats: dict = {}
        try:
            got = list(get_flow_source(name).get_flows(
                since=since, until=until, whitelist=fl.namespace_filters(namespace), blacklist=[],
                max_flows=settings.max_flows, timeout=settings.flow_query_timeout, stats=stats,
            ))
        except FlowSourceError as exc:
            if source != "both":
                raise
            quality["sources"][name] = {"error": str(exc)}
            continue
        flows.extend(got)
        quality["sources"][name] = {"flows": len(got), "truncated_by": stats.get("stopped_by")}
    edges = fl.summarize(flows, top=100_000)["edges"]
    quality["edges"] = len(edges)
    workloads = seg.workloads_from_k8s(cluster.list_workloads(), cluster.list_services())
    policies = [p["metadata"]["name"] for p in (cluster.list_crd("CiliumNetworkPolicy", namespace) or [])]
    policies += [p["metadata"]["name"] for p in cluster.list_network_policies(namespace)]
    return edges, workloads, policies, quality


_SEG_SOURCE = Annotated[
    Literal["both", "timescape", "relay"],
    Field(description="Flow source. 'both' (default) merges Timescape history and Relay's recent "
          "buffer, because each may miss edges the other has."),
]
_SEG_WINDOW = Annotated[
    int, Field(ge=5, le=30 * 24 * 60, description="Observation window in minutes (default 1440 = 24h). "
               "Longer windows catch rare traffic such as nightly jobs.")
]


@mcp.tool(annotations=READ_ONLY)
@cluster_tool
def analyze_segmentation(
    namespace: Annotated[str, Field(description="Namespace to analyze.")],
    since_minutes: _SEG_WINDOW = 1440,
    source: _SEG_SOURCE = "both",
) -> dict:
    """Microsegmentation analysis (a simulation; nothing is changed) for one namespace:
    classifies each workload as frontend / backend / database / messaging / telemetry /
    client / idle from observed flows, ports, images and Services (with evidence), groups
    them into tiers, lists risks (no policy, database reachable from other namespaces or the
    internet, frontend talking directly to a database, databases with internet egress,
    existing drops, idle workloads) and best practices. Follow up with generate_cilium_policy."""
    edges, workloads, policies, quality = _segmentation_inputs(namespace, since_minutes, source)
    return {**seg.analyze(namespace, edges, workloads, policies), "data_quality": quality}


@mcp.tool(annotations=READ_ONLY)
@cluster_tool
def generate_cilium_policy(
    namespace: Annotated[str, Field(description="Namespace to generate policies for.")],
    since_minutes: _SEG_WINDOW = 1440,
    source: _SEG_SOURCE = "both",
) -> dict:
    """Generate least-privilege CiliumNetworkPolicies (one per workload) from observed traffic:
    label-based fromEndpoints/toEndpoints, toFQDNs for internet destinations, DNS via
    Cilium's DNS proxy, everything else denied. Returns YAML for review plus warnings and a
    rollout plan; it does NOT apply anything."""
    edges, workloads, _, quality = _segmentation_inputs(namespace, since_minutes, source)
    until = dt.datetime.now(dt.timezone.utc)
    window = f"(last {since_minutes} min until {until:%Y-%m-%d %H:%M} UTC, source {source})"
    return {**seg.generate(namespace, edges, workloads, window=window), "data_quality": quality}


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_: Request) -> JSONResponse:
    return JSONResponse(
        {
            "status": "ok",
            "version": RELEASE,
            "commit": COMMIT,
            "cluster": cluster_name(),
            "auth": "on" if auth_provider else "off",
            "auth_detail": auth_diagnosis(settings.tokens_file, auth_provider is not None),
        }
    )


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    if settings.transport == "stdio":
        mcp.run()
    else:
        mcp.run(transport="http", host=settings.host, port=settings.port)


if __name__ == "__main__":
    main()
