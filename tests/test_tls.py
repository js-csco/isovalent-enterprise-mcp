"""TLS against a fake Observer server signed by a private CA (like Timescape in the lab)."""

import datetime as dt
from concurrent import futures

import grpc
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from isovalent_mcp import server
from isovalent_mcp.hubble._proto.observer import observer_pb2_grpc as og
from isovalent_mcp.hubble.client import Endpoint, FlowSourceError, HubbleClient
from isovalent_mcp.hubble.tlsprobe import probe_tls

from flow_fixtures import FakeObserver, astronomy_flows

SERVER_NAME = "*.hubble-timescape.cilium.io"


def _cert(subject, issuer_name, key, signer, *, ca=False, dns=None):
    now = dt.datetime.now(dt.timezone.utc)
    b = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)]))
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer_name)]))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=1))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
    )
    if dns:
        b = b.add_extension(x509.SubjectAlternativeName([x509.DNSName(d) for d in dns]), critical=False)
    return b.sign(signer, hashes.SHA256())


def _pem(obj):
    if isinstance(obj, x509.Certificate):
        return obj.public_bytes(serialization.Encoding.PEM)
    return obj.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )


@pytest.fixture(scope="module")
def pki(tmp_path_factory):
    d = tmp_path_factory.mktemp("pki")
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca = _cert("Cilium CA", "Cilium CA", ca_key, ca_key, ca=True)
    srv_key = ec.generate_private_key(ec.SECP256R1())
    srv = _cert(SERVER_NAME, "Cilium CA", srv_key, ca_key, dns=[SERVER_NAME])
    cli_key = ec.generate_private_key(ec.SECP256R1())
    cli = _cert("isovalent-mcp", "Cilium CA", cli_key, ca_key)
    files = {}
    for name, obj in {"ca.crt": ca, "tls.crt": srv, "tls.key": srv_key, "client.crt": cli, "client.key": cli_key}.items():
        (d / name).write_bytes(_pem(obj))
        files[name] = str(d / name)
    return files


def _serve(pki, mtls):
    srv = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
    og.add_ObserverServicer_to_server(FakeObserver(astronomy_flows()), srv)
    read = lambda n: open(pki[n], "rb").read()  # noqa: E731
    creds = grpc.ssl_server_credentials(
        [(read("tls.key"), read("tls.crt"))],
        root_certificates=read("ca.crt") if mtls else None,
        require_client_auth=mtls,
    )
    port = srv.add_secure_port("127.0.0.1:0", creds)
    srv.start()
    return srv, f"127.0.0.1:{port}"


@pytest.fixture
def tls_server(pki):
    srv, addr = _serve(pki, mtls=False)
    yield addr
    srv.stop(None)


@pytest.fixture
def mtls_server(pki):
    srv, addr = _serve(pki, mtls=True)
    yield addr
    srv.stop(None)


def test_probe_explains_private_ca(tls_server):
    cert = probe_tls(tls_server)
    assert cert["tls"] is True
    assert cert["issuer"] == "Cilium CA"
    assert cert["dns_names"] == [SERVER_NAME]
    assert cert["address_matches_cert"] is False
    assert cert["client_cert_required"] is False


def test_probe_detects_mtls(mtls_server):
    assert probe_tls(mtls_server)["client_cert_required"] is True


def test_probe_plaintext_server():
    from flow_fixtures import start_fake_server

    srv, _, addr = start_fake_server([])
    try:
        assert probe_tls(addr)["tls"] is False
    finally:
        srv.stop(None)


def test_untrusted_ca_fails_then_ca_and_server_name_fix_it(tls_server, pki):
    with pytest.raises(FlowSourceError):
        HubbleClient(Endpoint("timescape", tls_server, tls=True)).server_status(timeout=3)
    ok = HubbleClient(
        Endpoint("timescape", tls_server, tls=True, ca_file=pki["ca.crt"], server_name="x.hubble-timescape.cilium.io")
    )
    assert ok.server_status()["version"] == "fake-1.19"


def test_mtls_with_client_cert(mtls_server, pki):
    ep = Endpoint(
        "timescape", mtls_server, tls=True, ca_file=pki["ca.crt"], server_name="x.hubble-timescape.cilium.io",
        cert_file=pki["client.crt"], key_file=pki["client.key"],
    )
    assert len(list(HubbleClient(ep).get_flows(dt.datetime.now(dt.timezone.utc), None, [], [], 1000, 5))) > 0


def test_check_flow_sources_gives_next_steps(tls_server, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(
        server,
        "settings",
        replace(
            server.settings, timescape_addr=tls_server, timescape_tls=False,
            timescape_ca_configmap=None, relay_addr="127.0.0.1:1",
        ),
    )
    entry = server.check_flow_sources()["timescape"]
    assert entry["ok"] is False
    steps = " ".join(entry["next_steps"])
    assert "TIMESCAPE_TLS=true" in steps and "TIMESCAPE_SERVER_NAME" in steps
    assert "TIMESCAPE_CA_CONFIGMAP=kube-system/hubble-ca-cert" in steps


def test_ca_from_configmap(tls_server, pki, monkeypatch):
    """Like the lab: Timescape cert signed by the Cilium CA, CA read from kube-system/hubble-ca-cert."""
    from dataclasses import replace

    from fake_cluster import FakeCluster

    cluster = FakeCluster()
    cluster.configmaps[("kube-system", "hubble-ca-cert")] = {"ca.crt": open(pki["ca.crt"]).read()}
    monkeypatch.setattr(server, "_cluster", cluster)
    monkeypatch.setattr(server, "_flow_sources", {})
    monkeypatch.setattr(
        server,
        "settings",
        replace(
            server.settings,
            timescape_addr=tls_server,
            timescape_tls=True,
            timescape_ca_configmap="kube-system/hubble-ca-cert",
            timescape_server_name="x.hubble-timescape.cilium.io",  # fake cert is not for 127.0.0.1
            relay_addr="127.0.0.1:1",
        ),
    )
    entry = server.check_flow_sources()["timescape"]
    assert entry["ok"] is True, entry
    assert entry["status"]["version"] == "fake-1.19"
    flows = list(server.get_flow_source("timescape").get_flows(dt.datetime.now(dt.timezone.utc), None, [], [], 100, 5))
    assert flows


def test_missing_ca_configmap_explains_fix(monkeypatch):
    from isovalent_mcp.hubble.client import Endpoint

    from fake_cluster import FakeCluster

    monkeypatch.setattr(server, "_cluster", FakeCluster())
    ep = Endpoint("timescape", "x:443", tls=True, ca_configmap="kube-system/hubble-ca-cert")
    with pytest.raises(FlowSourceError, match="kube-system/cilium-ca"):
        server.with_ca(ep)


def test_ca_falls_back_to_copy_in_mcp(monkeypatch):
    from isovalent_mcp.hubble.client import Endpoint

    from fake_cluster import FakeCluster

    cluster = FakeCluster()
    cluster.configmaps[("mcp", "hubble-ca-cert")] = {"ca.crt": "PEM"}
    monkeypatch.setattr(server, "_cluster", cluster)
    ep = Endpoint("timescape", "x:443", tls=True,
                  ca_configmap="kube-system/hubble-ca-cert, mcp/hubble-ca-cert")
    assert server.with_ca(ep).ca_pem == b"PEM"


def test_forbidden_ca_configmap_points_at_rbac(tls_server, monkeypatch):
    from dataclasses import replace

    from fake_cluster import FakeCluster
    from isovalent_mcp.k8s import ClusterError

    class ForbiddenCluster(FakeCluster):
        def get_configmap_value(self, namespace, name, key):
            raise ClusterError(f"Forbidden while reading configmap {namespace}/{name}.")

    monkeypatch.setattr(server, "_cluster", ForbiddenCluster())
    monkeypatch.setattr(
        server, "settings",
        replace(server.settings, timescape_addr=tls_server, timescape_tls=True,
                timescape_ca_configmap="kube-system/hubble-ca-cert", relay_addr="127.0.0.1:1"),
    )
    steps = " ".join(server.check_flow_sources()["timescape"]["next_steps"])
    assert "rbac.yaml" in steps and "check_permissions" in steps
    assert "TIMESCAPE_TLS=true" not in steps  # already set, so not repeated


def test_ca_found_in_own_namespace_even_if_env_is_old(monkeypatch):
    """Deployment env still says only kube-system/hubble-ca-cert (old manifest)."""
    from isovalent_mcp.hubble.client import Endpoint

    from fake_cluster import FakeCluster

    cluster = FakeCluster()
    cluster.configmaps[("mcp", "hubble-ca-cert")] = {"ca.crt": "PEM"}
    monkeypatch.setattr(server, "_cluster", cluster)
    ep = Endpoint("timescape", "x:443", tls=True, ca_configmap="kube-system/hubble-ca-cert")
    assert server.with_ca(ep).ca_pem == b"PEM"
