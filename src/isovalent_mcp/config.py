"""Runtime configuration, read from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

DEFAULT_SYSTEM_NAMESPACES = (
    "kube-system",
    "kube-public",
    "kube-node-lease",
    "local-path-storage",
    "portainer",
)


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    # "stdio" for local clients, "http" (streamable HTTP) when running as a container.
    transport: str = "stdio"
    host: str = "0.0.0.0"
    port: int = 8000
    # Write tools (apply policies, ...) are registered only when this is true.
    enable_write_tools: bool = False
    # Bearer-token auth: "auto" (on when the token file exists), "required", "disabled".
    auth_mode: str = "auto"
    tokens_file: str = "/etc/isovalent-mcp/tokens/tokens.yaml"
    # Namespaces hidden from the inventory unless include_system=True.
    system_namespaces: tuple[str, ...] = field(default=DEFAULT_SYSTEM_NAMESPACES)
    # Hubble Relay: live flows (short in-memory buffer per node).
    relay_addr: str = "hubble-relay.kube-system.svc.cluster.local:80"
    relay_tls: bool = False
    relay_ca_file: str | None = None
    relay_server_name: str | None = None
    relay_cert_file: str | None = None
    relay_ca_configmap: str | None = None
    relay_key_file: str | None = None
    # Hubble Timescape: flow history.
    timescape_addr: str = "hubble-timescape.kube-system.svc.cluster.local:443"
    timescape_tls: bool = True
    timescape_ca_file: str | None = None
    timescape_server_name: str | None = None
    timescape_cert_file: str | None = None
    timescape_ca_configmap: str | None = "kube-system/hubble-ca-cert,mcp/hubble-ca-cert"
    timescape_key_file: str | None = None
    # Limits for flow queries.
    flow_query_timeout: float = 30.0
    max_flows: int = 50_000

    @classmethod
    def from_env(cls) -> "Settings":
        ns = os.getenv("SYSTEM_NAMESPACES")
        return cls(
            transport=os.getenv("MCP_TRANSPORT", "stdio"),
            host=os.getenv("MCP_HOST", "0.0.0.0"),
            port=int(os.getenv("MCP_PORT", "8000")),
            enable_write_tools=_bool(os.getenv("ENABLE_WRITE_TOOLS")),
            auth_mode=os.getenv("MCP_AUTH", cls.auth_mode),
            tokens_file=os.getenv("MCP_TOKENS_FILE", cls.tokens_file),
            system_namespaces=(
                tuple(s.strip() for s in ns.split(",") if s.strip())
                if ns
                else DEFAULT_SYSTEM_NAMESPACES
            ),
            relay_addr=os.getenv("HUBBLE_RELAY_ADDR", cls.relay_addr),
            relay_tls=_bool(os.getenv("HUBBLE_RELAY_TLS")),
            relay_ca_file=os.getenv("HUBBLE_RELAY_CA_FILE") or None,
            relay_server_name=os.getenv("HUBBLE_RELAY_SERVER_NAME") or None,
            relay_cert_file=os.getenv("HUBBLE_RELAY_CLIENT_CERT_FILE") or None,
            relay_key_file=os.getenv("HUBBLE_RELAY_CLIENT_KEY_FILE") or None,
            relay_ca_configmap=os.getenv("HUBBLE_RELAY_CA_CONFIGMAP") or None,
            timescape_addr=os.getenv("TIMESCAPE_ADDR", cls.timescape_addr),
            timescape_tls=_bool(os.getenv("TIMESCAPE_TLS"), default=True),
            timescape_ca_file=os.getenv("TIMESCAPE_CA_FILE") or None,
            timescape_server_name=os.getenv("TIMESCAPE_SERVER_NAME") or None,
            timescape_cert_file=os.getenv("TIMESCAPE_CLIENT_CERT_FILE") or None,
            timescape_key_file=os.getenv("TIMESCAPE_CLIENT_KEY_FILE") or None,
            timescape_ca_configmap=os.getenv("TIMESCAPE_CA_CONFIGMAP", cls.timescape_ca_configmap) or None,
            flow_query_timeout=float(os.getenv("FLOW_QUERY_TIMEOUT", cls.flow_query_timeout)),
            max_flows=int(os.getenv("MAX_FLOWS", cls.max_flows)),
        )
