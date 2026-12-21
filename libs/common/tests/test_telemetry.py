"""The observing middleware: request id, metrics, and no interference with a streamed response."""
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

from common.telemetry import REQUEST_ID_HEADER, create_app, request_id

app = create_app("telemetry-test")


@app.get("/echo")
def echo() -> dict:
    return {"request_id": request_id.get()}


@app.get("/missing")
def missing() -> dict:
    raise HTTPException(status_code=404, detail="nope")


@app.get("/stream")
def stream() -> StreamingResponse:
    return StreamingResponse(iter(["a", "b", "c"]), media_type="text/plain")


client = TestClient(app)


def count(route: str, status: str) -> float:
    return REGISTRY.get_sample_value("http_requests_total", {
        "service": "telemetry-test", "method": "GET", "route": route, "status": status}) or 0.0


def test_a_request_id_is_made_or_kept_and_returned():
    r = client.get("/echo")
    made = r.headers[REQUEST_ID_HEADER]
    assert len(made) == 32 and r.json()["request_id"] == made                 # the handler sees the same id
    r = client.get("/echo", headers={REQUEST_ID_HEADER: "abc123"})
    assert r.headers[REQUEST_ID_HEADER] == "abc123" and r.json()["request_id"] == "abc123"
    assert request_id.get() is None                                           # not leaked to the next request


def test_requests_are_counted_by_route_and_status_but_not_health_or_metrics():
    before_ok, before_404 = count("/echo", "200"), count("/missing", "404")
    client.get("/echo")
    assert client.get("/missing").status_code == 404
    assert count("/echo", "200") == before_ok + 1 and count("/missing", "404") == before_404 + 1
    assert client.get("/healthz").json() == {"status": "ok", "service": "telemetry-test"}
    assert "http_requests_total" in client.get("/metrics").text
    assert count("/healthz", "200") == 0 and count("/metrics", "200") == 0


def test_a_streamed_response_passes_through_whole_with_its_request_id():
    r = client.get("/stream")
    assert r.text == "abc" and len(r.headers[REQUEST_ID_HEADER]) == 32
    assert REGISTRY.get_sample_value("http_request_duration_seconds_count", {
        "service": "telemetry-test", "method": "GET", "route": "/stream"}) >= 1
