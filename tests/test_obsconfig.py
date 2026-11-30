from isovalent_mcp.tools import obsconfig

from fake_cluster import FakeCluster

TIMESCAPE_YAML = """
ingestion:
  flows:
    include:
      - verdict: [DROPPED]
    exclude:
      - source_pod: ["kube-system/"]
retention:
  flows: 24h
clickhouse:
  dsn: clickhouse://timescape:Sup3rS3cret@localhost:9000/default
  password: hunter2
  tls-key-file: /etc/certs/tls.key
"""


def cluster():
    c = FakeCluster()
    c.configmaps[("kube-system", "cilium-config")] = {
        "enable-hubble": "true",
        "policy-audit-mode": "false",
        "enable-policy": "default",
        "hubble-export-file-path": "/var/run/cilium/hubble/events.log",
        "monitor-aggregation": "medium",
        "cluster-name": "core",  # unrelated, filtered out
    }
    c.configmaps[("kube-system", "hubble-timescape-config")] = {"config.yaml": TIMESCAPE_YAML}
    return c


def test_reads_and_filters_cilium_config():
    r = obsconfig.observability_config(cluster())
    data = r["configs"]["cilium"]["data"]
    assert "cluster-name" not in data and data["enable-hubble"] == "true"
    assert r["summary"]["policy_audit_mode"] == "false"
    assert r["summary"]["hubble_export_keys"] == ["hubble-export-file-path"]
    assert r["not_found"] == ["kube-system/hubble-relay-config"]


def test_parses_and_redacts_timescape_config():
    r = obsconfig.observability_config(cluster())
    cfg = r["configs"]["timescape"]["data"]["config.yaml"]
    assert cfg["retention"]["flows"] == "24h"
    assert cfg["ingestion"]["flows"]["exclude"][0]["source_pod"] == ["kube-system/"]
    ch = cfg["clickhouse"]
    assert ch["password"] == obsconfig.REDACTED
    assert "Sup3rS3cret" not in ch["dsn"] and "timescape:" in ch["dsn"]
    assert ch["tls-key-file"] == "/etc/certs/tls.key"  # a path, not a secret
    assert r["redacted_values"] == 2
    assert "Sup3rS3cret" not in str(r) and "hunter2" not in str(r)
