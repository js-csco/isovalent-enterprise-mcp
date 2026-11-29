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

    monkeypatch.setattr(server, "settings", replace(server.settings, timescape_addr=tls_server, relay_addr="127.0.0.1:1"))
    entry = server.check_flow_sources()["timescape"]
    assert entry["ok"] is False
    steps = " ".join(entry["next_steps"])
    assert "TIMESCAPE_TLS=true" in steps and "Cilium CA" in steps and "TIMESCAPE_SERVER_NAME" in steps
