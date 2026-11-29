"""gRPC client for the Hubble Observer API.

Hubble Relay and Hubble Timescape both serve `observer.Observer`, so one client
covers live flows (Relay, short in-memory buffer) and history (Timescape).
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Iterator, Protocol

import grpc
from google.protobuf.timestamp_pb2 import Timestamp

from ._proto.flow import flow_pb2
from ._proto.observer import observer_pb2, observer_pb2_grpc


class FlowSourceError(RuntimeError):
    """A flow source is unreachable or failed; the message is shown to the model."""


@dataclass(frozen=True)
class Endpoint:
    """Where a flow source listens, and how to connect."""

    name: str
    address: str  # host:port
    tls: bool = False
    ca_file: str | None = None  # PEM CA bundle; system roots when unset
    server_name: str | None = None  # TLS name override (e.g. *.hubble-relay.cilium.io)
    cert_file: str | None = None  # client certificate for mTLS
    key_file: str | None = None  # client key for mTLS
    ca_configmap: str | None = None  # "namespace/name[:key]" holding the CA (resolved by the server)
    ca_pem: bytes | None = None  # CA certificate content, takes precedence over ca_file


class FlowSource(Protocol):
    name: str

    def get_flows(
        self,
        since: dt.datetime,
        until: dt.datetime | None,
        whitelist: list[flow_pb2.FlowFilter],
        blacklist: list[flow_pb2.FlowFilter],
        max_flows: int,
        timeout: float,
        stats: dict | None = None,
    ) -> Iterator[flow_pb2.Flow]: ...

    def server_status(self, timeout: float = 5.0) -> dict: ...


def _ts(value: dt.datetime) -> Timestamp:
    ts = Timestamp()
    ts.FromDatetime(value.astimezone(dt.timezone.utc))
    return ts


class HubbleClient:
    def __init__(self, endpoint: Endpoint) -> None:
        self.endpoint = endpoint
        self.name = endpoint.name
        self._channel: grpc.Channel | None = None

    def _stub(self) -> observer_pb2_grpc.ObserverStub:
        if self._channel is None:
            ep = self.endpoint
            if ep.tls:
                def read(path: str | None) -> bytes | None:
                    if not path:
                        return None
                    try:
                        with open(path, "rb") as fh:
                            return fh.read()
                    except OSError as exc:
                        raise FlowSourceError(f"{self.name}: cannot read {path}: {exc}") from exc

                creds = grpc.ssl_channel_credentials(
                    root_certificates=ep.ca_pem or read(ep.ca_file),
                    private_key=read(ep.key_file),
                    certificate_chain=read(ep.cert_file),
                )
                options = [("grpc.ssl_target_name_override", ep.server_name)] if ep.server_name else []
                self._channel = grpc.secure_channel(ep.address, creds, options=options)
            else:
                self._channel = grpc.insecure_channel(ep.address)
        return observer_pb2_grpc.ObserverStub(self._channel)

    def _error(self, exc: grpc.RpcError) -> FlowSourceError:
        code = exc.code() if hasattr(exc, "code") else None
        detail = exc.details() if hasattr(exc, "details") else str(exc)
        hint = ""
        if code == grpc.StatusCode.UNAVAILABLE:
            hint = (
                " Check the address, and whether the server expects TLS "
                f"(currently tls={self.endpoint.tls})."
            )
        elif code == grpc.StatusCode.UNIMPLEMENTED:
            hint = " The server does not implement this Observer API call."
        return FlowSourceError(f"{self.name} at {self.endpoint.address}: {code} {detail}.{hint}")

    def server_status(self, timeout: float = 5.0) -> dict:
        try:
            resp = self._stub().ServerStatus(observer_pb2.ServerStatusRequest(), timeout=timeout)
        except grpc.RpcError as exc:
            raise self._error(exc) from exc
        return {
            "num_flows_buffered": resp.num_flows,
            "max_flows_buffered": resp.max_flows,
            "seen_flows": resp.seen_flows,
            "uptime_seconds": resp.uptime_ns // 1_000_000_000,
            "connected_nodes": resp.num_connected_nodes.value
            if resp.HasField("num_connected_nodes")
            else None,
            "unavailable_nodes": list(resp.unavailable_nodes),
            "version": resp.version,
        }

    def get_flows(
        self,
        since: dt.datetime,
        until: dt.datetime | None,
        whitelist: list[flow_pb2.FlowFilter],
        blacklist: list[flow_pb2.FlowFilter],
        max_flows: int,
        timeout: float,
        stats: dict | None = None,
    ) -> Iterator[flow_pb2.Flow]:
        """Stream flows in [since, until]. Stops after max_flows (the API does not allow
        `number` together with since/until, so the limit is enforced client-side).
        A deadline hit after some flows were received ends the stream quietly.
        If `stats` is given, stats["stopped_by"] is set to "max_flows" or "timeout"."""
        stats = stats if stats is not None else {}
        req = observer_pb2.GetFlowsRequest(whitelist=whitelist, blacklist=blacklist, since=_ts(since))
        if until:
            req.until.CopyFrom(_ts(until))
        stream = self._stub().GetFlows(req, timeout=timeout)
        count = 0
        try:
            for resp in stream:
                if not resp.HasField("flow"):
                    continue
                yield resp.flow
                count += 1
                if count >= max_flows:
                    stats["stopped_by"] = "max_flows"
                    stream.cancel()
                    return
        except grpc.RpcError as exc:
            if exc.code() == grpc.StatusCode.DEADLINE_EXCEEDED and count:
                stats["stopped_by"] = "timeout"
                return
            if exc.code() == grpc.StatusCode.CANCELLED and count >= max_flows:
                return
            raise self._error(exc) from exc
