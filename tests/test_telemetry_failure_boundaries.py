"""Optional telemetry contains opaque failures without reporting their contents."""

from collections.abc import Callable, Iterator
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent_history import telemetry
from agent_history.metrics import Family, Sample, otlp
from agent_history.metrics.catalogue import RunCollector
from agent_history.metrics.collection import Collection, State


class _OpaqueFailure(Exception):
    """Not an SDK, import, transport or application-specific exception type."""


_MARKER = "synthetic opaque payload"


def _fail(*_args, **_kwargs):
    raise _OpaqueFailure(_MARKER)


@pytest.fixture(autouse=True)
def _isolated_and_silent(monkeypatch, capsys, caplog):
    monkeypatch.setattr(telemetry, "_active", None)
    caplog.set_level("DEBUG")
    yield
    assert not caplog.get_records("call")
    assert capsys.readouterr() == ("", "")


@pytest.fixture
def shutdown_worker(monkeypatch) -> list[object]:
    calls: list[object] = []

    class InlineThread:
        def __init__(self, *, target: Callable[[], None], name: str, daemon: bool):
            self.target = target
            calls.append((name, daemon))

        def start(self):
            calls.append("start")
            self.target()

        def join(self, timeout):
            calls.append(("join", timeout))

    monkeypatch.setattr(telemetry, "threading", SimpleNamespace(Thread=InlineThread))
    return calls


def test_force_flush_keeps_shared_budget_and_failure(monkeypatch):
    clock = iter((0.0, 0.25, 1.25))
    monkeypatch.setattr(telemetry, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    failing = Mock(side_effect=_fail)
    healthy = Mock(return_value=True)
    instance = telemetry.Telemetry(
        "agent-history-index",
        [SimpleNamespace(force_flush=failing), SimpleNamespace(force_flush=healthy)],
    )
    monkeypatch.setattr(telemetry, "_active", instance)

    assert telemetry.force_flush(timeout_millis=1000) is False
    failing.assert_called_once_with(timeout_millis=750)
    healthy.assert_called_once_with(timeout_millis=0)


def test_shutdown_continues_after_provider_failure_and_is_idempotent(monkeypatch, shutdown_worker):
    failing = Mock(side_effect=_fail)
    healthy = Mock()
    instance = telemetry.Telemetry(
        "agent-history-index",
        [SimpleNamespace(shutdown=failing), SimpleNamespace(shutdown=healthy)],
    )
    monkeypatch.setattr(telemetry, "_active", instance)

    telemetry.shutdown()
    instance.shutdown()

    assert instance.closed
    assert telemetry._active is None
    failing.assert_called_once_with()
    healthy.assert_called_once_with()
    assert shutdown_worker == [("agent-history-telemetry-shutdown", True), "start", ("join", 10)]


def test_setup_cleans_up_partial_provider_and_keeps_noop(monkeypatch, shutdown_worker):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "http://localhost:1/v1/traces")
    shutdown = Mock()
    provider = SimpleNamespace(shutdown=shutdown, add_span_processor=Mock())
    exporter = Mock(side_effect=_fail)
    diagnostic = SimpleNamespace(addHandler=Mock(), propagate=True)
    modules = {
        "opentelemetry.sdk.resources": SimpleNamespace(Resource=Mock()),
        "opentelemetry.sdk.trace": SimpleNamespace(TracerProvider=Mock(return_value=provider)),
        "opentelemetry.sdk.trace.export": SimpleNamespace(BatchSpanProcessor=Mock()),
        "opentelemetry.exporter.otlp.proto.http.trace_exporter": SimpleNamespace(
            OTLPSpanExporter=exporter
        ),
    }
    monkeypatch.setattr(telemetry, "importlib", SimpleNamespace(import_module=modules.__getitem__))
    monkeypatch.setattr(
        telemetry,
        "logging",
        SimpleNamespace(getLogger=Mock(return_value=diagnostic), NullHandler=Mock()),
    )
    monkeypatch.setattr(telemetry, "version", Mock(return_value="0"))

    instance = telemetry.setup("agent-history-index")

    exporter.assert_called_once_with(timeout=10.0)
    shutdown.assert_called_once_with()
    assert shutdown_worker == [("agent-history-telemetry-shutdown", True), "start", ("join", 10)]
    assert telemetry.setup("agent-history-index") is instance
    assert not instance.closed
    assert not telemetry.enabled()
    assert not telemetry.metrics_enabled()
    assert telemetry.force_flush() is True


def test_emit_drops_logger_failure_after_sending_only_safe_fields(monkeypatch):
    emit = Mock(side_effect=_fail)
    instance = telemetry.Telemetry("agent-history-index", logger=SimpleNamespace(emit=emit))
    monkeypatch.setattr(telemetry, "_active", instance)
    severity = object()
    logs = SimpleNamespace(SeverityNumber=SimpleNamespace(ERROR=severity))
    monkeypatch.setattr(
        telemetry, "importlib", SimpleNamespace(import_module=Mock(return_value=logs))
    )

    telemetry.emit("worker.pass.failed", {"error.type": "io", "untrusted": _MARKER})

    emit.assert_called_once_with(
        body="worker.pass.failed",
        event_name="worker.pass.failed",
        attributes={"error.type": "io"},
        severity_number=severity,
        severity_text="ERROR",
    )


def test_bridge_create_is_absent_after_optional_sdk_failure(monkeypatch):
    instance = telemetry.Telemetry("agent-history-index", metric=object())
    monkeypatch.setattr(telemetry, "_active", instance)
    sdk_import = Mock(side_effect=_fail)
    monkeypatch.setattr(otlp, "importlib", SimpleNamespace(import_module=sdk_import))

    assert otlp.Bridge.create() is None
    sdk_import.assert_called_once_with("opentelemetry.metrics")


@pytest.mark.parametrize("boundary", ["index", "registration"])
def test_bridge_publish_keeps_last_snapshot_and_emits_fixed_event(monkeypatch, boundary):
    register = Mock(side_effect=[object(), _OpaqueFailure(_MARKER)])
    bridge = otlp.Bridge(
        SimpleNamespace(create_observable_gauge=register), lambda value, labels: (value, labels)
    )
    emit = Mock()
    monkeypatch.setattr(telemetry, "emit", emit)

    def lag(value: float) -> Family:
        return Family("agent_history_lag_bytes", "gauge", "Lag.", (Sample((), value),))

    def broken_snapshot() -> Iterator[Family]:
        yield lag(2)
        _fail()

    bridge.publish([lag(1)])
    callback = register.call_args.kwargs["callbacks"][0]
    assert list(callback(None)) == [(1.0, {})]
    if boundary == "index":
        bridge.publish(broken_snapshot())
        register.assert_called_once()
    else:
        sources = Family(
            "agent_history_sources", "gauge", "Sources.", (Sample((("status", "indexed"),), 2),)
        )
        bridge.publish([lag(2), sources])
        assert register.call_count == 2
        assert register.call_args.args == ("agent_history_sources",)

    assert list(callback(None)) == [(1.0, {})]
    assert bridge.rejected == ()
    assert bridge.unmapped == frozenset()
    emit.assert_called_once_with("telemetry.export.failed", {"error.type": "error"})


def test_collection_recovers_after_first_otlp_registration_fails(monkeypatch, tmp_path):
    registered = {}
    first = True

    def register(name, *, callbacks, **_kwargs):
        nonlocal first
        if first:
            first = False
            _fail()
        registered[name] = callbacks[0]
        return object()

    emit = Mock()
    monkeypatch.setattr(telemetry, "emit", emit)
    meter = SimpleNamespace(create_observable_gauge=register)
    bridge = otlp.Bridge(meter, lambda value, labels: (value, labels))
    collection = Collection([RunCollector(tmp_path)], State(tmp_path), refresh=0, bridge=bridge)
    run = tmp_path / "agent-history.prom"
    lines, rows = "agent_history_run_lines", "agent_history_run_rows"

    for line_count, row_count in ((12, 4), (15, 6), (20, 8)):
        snapshot = f"{lines} {line_count}\n{rows} {row_count}\n"
        run.write_text(snapshot)
        assert set(snapshot.splitlines()) <= set(collection.metrics().splitlines())

        # The SDK reads callbacks in registration order, without recollecting.
        observed = {name: list(callback(None)) for name, callback in registered.items()}
        if line_count == 12:
            assert observed == {}
        else:
            expected = {lines: [(float(line_count), {})], rows: [(float(row_count), {})]}
            assert observed == expected, "OTLP callbacks did not publish the current collection"

    emit.assert_called_once_with("telemetry.export.failed", {"error.type": "error"})


@pytest.mark.parametrize("boundary", ["metrics", "cadence"])
def test_refresher_uses_fallback_wait_then_recovers(monkeypatch, boundary):
    metrics = Mock(side_effect=[_OpaqueFailure(_MARKER), None] if boundary == "metrics" else None)
    cadence = Mock(
        side_effect=[_OpaqueFailure(_MARKER), 0.5] if boundary == "cadence" else None,
        return_value=0.5,
    )
    refresher = otlp.Refresher(
        SimpleNamespace(metrics=metrics, seconds_until_refresh=cadence, refresh=2)
    )
    wait = Mock()
    monkeypatch.setattr(
        refresher,
        "_halt",
        SimpleNamespace(is_set=Mock(side_effect=[False, False, True]), wait=wait),
    )

    refresher.run()

    assert [call.args for call in wait.call_args_list] == [(2,), (0.5,)]
    assert metrics.call_count == 2
    assert cadence.call_count == (1 if boundary == "metrics" else 2)
