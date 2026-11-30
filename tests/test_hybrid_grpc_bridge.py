"""Tests for the ported hybrid gRPC bridge.

``grpcio`` is in no requirements file, so the unavailable path is the one that
runs in CI and on both release profiles: every constructor must fail fast with
the snapshot's message. The server and client wiring is exercised against a
fake ``grpc`` module injected into the module globals, which pins the service
names, the JSON (de)serializers and the bind-failure behaviour without adding a
dependency.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Self

import pytest

from src import hybrid_grpc_bridge as bridge
from src.hybrid_grpc_bridge import (
    EDGE_FILTER_SERVICE,
    PROCESS_ANOMALY_ALERT,
    STRATEGIST_SERVICE,
    SUBMIT_MARKET_SNAPSHOT,
    EdgeFilterRpcClient,
    EdgeFilterRpcServer,
    StrategistRpcClient,
    StrategistRpcServer,
    deserialize_message,
    ensure_grpc_available,
    grpc_available,
    serialize_message,
)
from src.hybrid_transport import (
    EdgeAlertPayload,
    MarketSnapshotPayload,
    StrategistDecisionPayload,
    TransportAck,
)

SNAPSHOT = MarketSnapshotPayload.from_tick_dicts(pair="BTC/USD", ticks=[])
ALERT = EdgeAlertPayload.from_dict({"coin": "BTC/USD", "hailo_score": 91.0})


class FakeMethodHandler:
    def __init__(self, behavior: Any, request_deserializer: Any, response_serializer: Any) -> None:
        self.behavior = behavior
        self.request_deserializer = request_deserializer
        self.response_serializer = response_serializer


class FakeGenericHandler:
    def __init__(self, service: str, methods: dict[str, FakeMethodHandler]) -> None:
        self.service = service
        self.methods = methods


class FakeServer:
    def __init__(self, bound_port: int = 50051) -> None:
        self.bound_port = bound_port
        self.handlers: tuple[FakeGenericHandler, ...] = ()
        self.bound_address: str | None = None
        self.started = False
        self.waited = False
        self.grace: float | None = None

    def add_generic_rpc_handlers(self, handlers: tuple[FakeGenericHandler, ...]) -> None:
        self.handlers = handlers

    def add_insecure_port(self, address: str) -> int:
        self.bound_address = address
        return self.bound_port

    async def start(self) -> None:
        self.started = True

    async def wait_for_termination(self) -> None:
        self.waited = True

    async def stop(self, grace: float) -> None:
        self.grace = grace


class FakeChannel:
    def __init__(self, response: Any) -> None:
        self.response = response
        self.registered: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[Any, float]] = []

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    def unary_unary(self, name: str, **kwargs: Any) -> Any:
        self.registered[name] = kwargs

        async def call(request: Any, timeout: float) -> Any:
            self.calls.append((request, timeout))
            return self.response

        return call


class FakeAio:
    def __init__(self, bound_port: int = 50051, response: Any = None) -> None:
        self.server_instance = FakeServer(bound_port)
        self.channel = FakeChannel(response)
        self.channel_targets: list[str] = []

    def server(self) -> FakeServer:
        return self.server_instance

    def insecure_channel(self, target: str) -> FakeChannel:
        self.channel_targets.append(target)
        return self.channel


class FakeGrpc:
    def __init__(self, bound_port: int = 50051, response: Any = None) -> None:
        self.aio = FakeAio(bound_port, response)

    def method_handlers_generic_handler(
        self, service: str, methods: dict[str, FakeMethodHandler]
    ) -> FakeGenericHandler:
        return FakeGenericHandler(service, methods)

    def unary_unary_rpc_method_handler(
        self, behavior: Any, request_deserializer: Any, response_serializer: Any
    ) -> FakeMethodHandler:
        return FakeMethodHandler(behavior, request_deserializer, response_serializer)


@pytest.fixture
def fake_grpc(monkeypatch: pytest.MonkeyPatch) -> FakeGrpc:
    fake = FakeGrpc()
    monkeypatch.setattr(bridge, "grpc", fake)
    return fake


def test_grpc_is_optional_and_fails_fast_without_it() -> None:
    assert bridge.grpc is None
    assert grpc_available() is False
    with pytest.raises(RuntimeError) as excinfo:
        ensure_grpc_available()
    assert "grpcio is required for hybrid cluster transport" in str(excinfo.value)
    assert "k3s or hybrid extras" in str(excinfo.value)


@pytest.mark.parametrize(
    "factory",
    [
        lambda: EdgeFilterRpcServer(processor=None),  # type: ignore[arg-type]
        lambda: StrategistRpcServer(processor=None),  # type: ignore[arg-type]
        lambda: EdgeFilterRpcClient("localhost:50051"),
        lambda: StrategistRpcClient("localhost:50052"),
    ],
)
def test_constructors_require_grpc(factory: Any) -> None:
    with pytest.raises(RuntimeError, match="grpcio is required"):
        factory()


def test_json_codec_is_compact_and_tolerates_empty_payloads() -> None:
    assert bridge._json_dumps({"a": 1}) == b'{"a":1}'
    assert bridge._json_loads(b"") == {}
    assert bridge._json_loads(b'{"a": 1.5}') == {"a": 1.5}


def test_serialize_and_deserialize_roundtrip() -> None:
    payload = serialize_message(SNAPSHOT)
    assert json.loads(payload)["pair"] == "BTC/USD"
    restored = deserialize_message(payload, MarketSnapshotPayload.from_dict)
    assert restored.pair == "BTC/USD"
    assert deserialize_message(b"", TransportAck.from_dict).accepted is False


def test_edge_filter_server_registers_snapshot_method(fake_grpc: FakeGrpc) -> None:
    async def processor(snapshot: MarketSnapshotPayload) -> TransportAck:
        return TransportAck(accepted=True, message=f"stored {snapshot.pair}")

    server = EdgeFilterRpcServer(processor, host="127.0.0.1", port=50051)
    (handler,) = fake_grpc.aio.server_instance.handlers
    assert handler.service == EDGE_FILTER_SERVICE
    method = handler.methods["SubmitMarketSnapshot"]
    assert fake_grpc.aio.server_instance.bound_address == "127.0.0.1:50051"
    assert server.port == 50051

    decoded = method.request_deserializer(serialize_message(SNAPSHOT))
    assert isinstance(decoded, MarketSnapshotPayload)
    ack = asyncio.run(method.behavior(decoded, None))
    assert (ack.accepted, ack.message) == (True, "stored BTC/USD")
    assert serialize_message(ack) == method.response_serializer(ack)

    asyncio.run(server.start())
    asyncio.run(server.wait_for_termination())
    asyncio.run(server.stop(grace=0.1))
    assert fake_grpc.aio.server_instance.started is True
    assert fake_grpc.aio.server_instance.waited is True
    assert fake_grpc.aio.server_instance.grace == 0.1


def test_edge_filter_server_rejects_unbindable_port(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeGrpc(bound_port=0)
    monkeypatch.setattr(bridge, "grpc", fake)
    with pytest.raises(RuntimeError, match="Could not bind edge gRPC server to 0.0.0.0:50051"):
        EdgeFilterRpcServer(processor=None)  # type: ignore[arg-type]


def test_strategist_server_registers_anomaly_method(fake_grpc: FakeGrpc) -> None:
    async def processor(alert: EdgeAlertPayload) -> StrategistDecisionPayload:
        return StrategistDecisionPayload(
            decision="GO", reason="macro stable", risk_level=0.1, confidence=0.9
        )

    StrategistRpcServer(processor, host="127.0.0.1", port=50052)
    (handler,) = fake_grpc.aio.server_instance.handlers
    assert handler.service == STRATEGIST_SERVICE
    method = handler.methods["ProcessAnomalyAlert"]
    assert fake_grpc.aio.server_instance.bound_address == "127.0.0.1:50052"
    decoded = method.request_deserializer(serialize_message(ALERT))
    assert decoded.coin == "BTC/USD"
    decision = asyncio.run(method.behavior(decoded, None))
    assert decision.decision == "GO"


def test_strategist_server_rejects_unbindable_port(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeGrpc(bound_port=0)
    monkeypatch.setattr(bridge, "grpc", fake)
    with pytest.raises(RuntimeError, match="Could not bind strategist gRPC server"):
        StrategistRpcServer(processor=None)  # type: ignore[arg-type]


def test_edge_filter_client_submits_snapshot(fake_grpc: FakeGrpc) -> None:
    ack = TransportAck(accepted=True, message="ok", metadata={"inference_enabled": True})
    fake_grpc.aio.channel.response = ack
    client = EdgeFilterRpcClient("worker:50051")
    result = asyncio.run(client.submit_market_snapshot(SNAPSHOT, timeout=1.5))

    assert result is ack
    assert fake_grpc.aio.channel_targets == ["worker:50051"]
    assert fake_grpc.aio.channel.calls == [(SNAPSHOT, 1.5)]
    registered = fake_grpc.aio.channel.registered[SUBMIT_MARKET_SNAPSHOT]
    assert registered["request_serializer"] is serialize_message
    decoded = registered["response_deserializer"](serialize_message(ack))
    assert isinstance(decoded, TransportAck)


def test_strategist_client_processes_alert(fake_grpc: FakeGrpc) -> None:
    decision = StrategistDecisionPayload(
        decision="VETO", reason="news risk", risk_level=0.8, confidence=0.4
    )
    fake_grpc.aio.channel.response = decision
    client = StrategistRpcClient("strategist:50052")
    result = asyncio.run(client.process_anomaly_alert(ALERT))

    assert result is decision
    assert fake_grpc.aio.channel_targets == ["strategist:50052"]
    registered = fake_grpc.aio.channel.registered[PROCESS_ANOMALY_ALERT]
    decoded = registered["response_deserializer"](serialize_message(decision))
    assert isinstance(decoded, StrategistDecisionPayload)
    assert decoded.reason == "news risk"


def test_service_names_match_snapshot_contract() -> None:
    assert SUBMIT_MARKET_SNAPSHOT == f"/{EDGE_FILTER_SERVICE}/SubmitMarketSnapshot"
    assert PROCESS_ANOMALY_ALERT == f"/{STRATEGIST_SERVICE}/ProcessAnomalyAlert"
