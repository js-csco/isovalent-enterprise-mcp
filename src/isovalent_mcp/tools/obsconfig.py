"""Read how flow observability is configured: what Cilium/Hubble exports, what Hubble
Relay and Timescape are set up to keep, and the policy enforcement / audit settings.

Values that look like credentials are redacted before anything is returned, because
these ConfigMaps can contain e.g. ClickHouse connection strings with passwords.
"""

from __future__ import annotations

import re
from typing import Any

import yaml

from ..k8s import Cluster

# (namespace, ConfigMap name). RBAC grants "get" on exactly these names.
CONFIGMAPS = {
    "cilium": ("kube-system", "cilium-config"),
    "hubble_relay": ("kube-system", "hubble-relay-config"),
    "timescape": ("kube-system", "hubble-timescape-config"),
}

# cilium-config is large; keep the keys that matter for flows and policy.
_CILIUM_KEYS = re.compile(
    r"hubble|monitor-aggregation|policy-audit-mode|policy-enforcement|enable-policy|"
    r"enable-l7-proxy|enable-default-deny|export",
    re.IGNORECASE,
)
_SECRET_KEY = re.compile(
    r"pass(word|wd)?|secret|token|credential|api[-_]?key|private[-_]?key|auth", re.IGNORECASE
)
_URL_USERINFO = re.compile(r"(?P<scheme>[a-z][a-z0-9+.-]*://)(?P<user>[^:/@\s]+):(?P<pw>[^@\s]+)@", re.IGNORECASE)
_PEM_PRIVATE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL)
REDACTED = "***redacted***"


class _Redactor:
    def __init__(self) -> None:
        self.count = 0

    def text(self, value: str) -> str:
        new = _URL_USERINFO.sub(lambda m: f"{m['scheme']}{m['user']}:{REDACTED}@", value)
        new = _PEM_PRIVATE.sub(REDACTED, new)
        if new != value:
            self.count += 1
        return new

    def value(self, key: str, value: Any) -> Any:
        if _SECRET_KEY.search(key) and value not in (None, "", [], {}):
            # Keep booleans/paths readable: "auth-enabled: true" is not a secret.
            if isinstance(value, bool) or (isinstance(value, str) and value.lower() in ("true", "false")):
                return value
            if isinstance(value, str) and value.startswith("/"):
                return value  # file path, e.g. a mounted secret
            self.count += 1
            return REDACTED
        return self.walk(value)

    def walk(self, obj: Any) -> Any:
        if isinstance(obj, dict):
            return {k: self.value(str(k), v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.walk(v) for v in obj]
        if isinstance(obj, str):
            return self.text(obj)
        return obj


def _parse(value: str) -> Any:
    """ConfigMap values are often embedded YAML/JSON files; parse them when possible."""
    if "\n" not in value and ":" not in value:
        return value
    try:
        parsed = yaml.safe_load(value)
    except yaml.YAMLError:
        return value
    return parsed if isinstance(parsed, (dict, list)) else value


def observability_config(cluster: Cluster) -> dict[str, Any]:
    redactor = _Redactor()
    out: dict[str, Any] = {}
    not_found = []
    for label, (namespace, name) in CONFIGMAPS.items():
        data = cluster.get_configmap(namespace, name)
        if data is None:
            not_found.append(f"{namespace}/{name}")
            continue
        if label == "cilium":
            data = {k: v for k, v in data.items() if _CILIUM_KEYS.search(k)}
        out[label] = {
            "configmap": f"{namespace}/{name}",
            "data": {k: redactor.value(k, _parse(v)) for k, v in sorted(data.items())},
        }

    cilium = (out.get("cilium") or {}).get("data", {})
    summary = {
        "policy_enforcement_mode": cilium.get("enable-policy", "default"),
        "policy_audit_mode": cilium.get("policy-audit-mode", "false"),
        "hubble_enabled": cilium.get("enable-hubble"),
        "monitor_aggregation": cilium.get("monitor-aggregation"),
        "hubble_export_keys": sorted(k for k in cilium if "export" in k),
    }
    return {
        "summary": summary,
        "configs": out,
        "not_found": not_found,
        "redacted_values": redactor.count,
        "note": "Values that look like credentials are replaced by " + REDACTED + ".",
    }
