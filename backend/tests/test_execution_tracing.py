
import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from backend import observability


@pytest.fixture
def spans(monkeypatch):
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(observability, "_provider", provider)
    yield exporter
    provider.shutdown()




def test_context_does_not_export_baggage_or_exception_secrets(spans):
    with pytest.raises(ValueError), observability.span("failure", parent={"traceparent": "invalid", "baggage": "password=secret"}):
        carrier = observability.trace_carrier()
        assert set(carrier) == {"traceparent"}
        raise ValueError("credential-bearing-secret")
    emitted = spans.get_finished_spans()[0]
    assert emitted.status.description == "ValueError"
    assert not emitted.events
    assert "secret" not in str(emitted.attributes)
