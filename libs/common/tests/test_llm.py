import json

import httpx
import pytest

from common import llm
from common.llm import AgentModel, ChatModel, ModelUnavailable, ThinkFilter, delta_text


def sse(*pieces: str) -> bytes:
    lines = [f"data: {json.dumps({'choices': [{'delta': {'content': p}}]})}" for p in pieces]
    return ("\n\n".join(lines + ["data: [DONE]"]) + "\n\n").encode()


def model(handler) -> ChatModel:
    return ChatModel("http://llm.test/v1", "m", api_key="k", transport=httpx.MockTransport(handler))


def test_stream_yields_the_text_pieces_and_sends_the_request():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"], seen["auth"], seen["body"] = str(request.url), request.headers["authorization"], json.loads(
            request.content)
        return httpx.Response(200, content=sse("Hel", "lo", "!"), headers={"content-type": "text/event-stream"})

    assert "".join(model(handler).stream([{"role": "user", "content": "hi"}])) == "Hello!"
    assert seen["url"] == "http://llm.test/v1/chat/completions" and seen["auth"] == "Bearer k"
    assert seen["body"]["stream"] is True and seen["body"]["model"] == "m"


def test_stream_stops_at_done_and_skips_noise():
    body = b": keep-alive\n\ndata: {not json}\n\n" + sse("a") + sse("never")
    assert list(model(lambda r: httpx.Response(200, content=body)).stream([])) == ["a"]


def test_error_status_and_unreachable_endpoint_raise_model_unavailable():
    with pytest.raises(ModelUnavailable, match="HTTP 401"):
        list(model(lambda r: httpx.Response(401, text="bad key")).stream([]))

    def refuse(request):
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(ModelUnavailable, match="ConnectError"):
        list(model(refuse).stream([]))


def test_no_think_and_json_mode_shape_the_request():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, content=sse("{}"))

    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "q"}]
    qwen = ChatModel("http://llm.test/v1", "qwen3:8b", transport=httpx.MockTransport(handler), think=False)
    list(qwen.stream(msgs, json_mode=True))
    assert seen["body"]["messages"][1]["content"] == "q\n\n/no_think" and msgs[1]["content"] == "q"
    assert seen["body"]["response_format"] == {"type": "json_object"}
    other = ChatModel("http://llm.test/v1", "llama3.1", transport=httpx.MockTransport(handler), think=False)
    list(other.stream(msgs))
    assert seen["body"]["messages"] == msgs and "response_format" not in seen["body"]


def test_available_probes_models():
    assert model(lambda r: httpx.Response(200, json={"data": []})).available()
    assert not model(lambda r: httpx.Response(404)).available()

    def refuse(request):
        raise httpx.ConnectError("refused", request=request)

    assert not model(refuse).available() and not ChatModel("", "m").available()


def test_unconfigured_model():
    assert not ChatModel("", "m").configured and ChatModel("http://x/v1", "m").configured


def test_delta_text():
    assert delta_text("data: [DONE]") is None
    assert delta_text("event: x") == "" and delta_text('data: {"choices": []}') == ""


@pytest.mark.parametrize("pieces", [
    ["<think>plan</think>Answer"],
    ["<thi", "nk>pl", "an</th", "ink>Ans", "wer"],
    ["<think>", "a", "</think>", "Answer"],
])
def test_think_filter_drops_reasoning_even_when_tags_are_split(pieces):
    f = ThinkFilter()
    assert "".join(f.feed(p) for p in pieces) + f.flush() == "Answer"


def test_think_filter_keeps_text_and_lone_angle_brackets():
    f = ThinkFilter()
    assert "".join(f.feed(p) for p in ["a < b", " and <t", "ag>"]) + f.flush() == "a < b and <tag>"


def test_a_busy_model_is_retried_then_given_up(monkeypatch):
    monkeypatch.setattr(llm.time, "sleep", lambda s: waits.append(s))
    waits, calls = [], []

    def busy_twice(request):
        calls.append(1)
        return httpx.Response(503, text="loading") if len(calls) < 3 else httpx.Response(200, content=sse("ok"))

    assert list(model(busy_twice).stream([])) == ["ok"] and waits == [1.0, 3.0]
    calls.clear()
    waits.clear()
    with pytest.raises(ModelUnavailable, match="HTTP 429"):
        list(model(lambda r: calls.append(1) or httpx.Response(429, text="slow down")).stream([]))
    assert len(calls) == 3
    calls.clear()
    with pytest.raises(ModelUnavailable, match="HTTP 401"):                 # not a "busy" answer: no retry
        list(model(lambda r: calls.append(1) or httpx.Response(401, text="bad key")).stream([]))
    assert len(calls) == 1


def test_an_error_line_in_the_stream_is_a_failure():
    assert delta_text('data: {"choices": [{"delta": {"content": "x"}}]}') == "x"
    with pytest.raises(ModelUnavailable, match="the model is unavailable"):
        delta_text('data: {"error": {"message": "the model is unavailable"}}')


class FakeAgent:
    """What AgentModel needs of a SignedClient: get() and stream()."""

    def __init__(self, handler):
        self.http, self.requests, self.cancelled = httpx.Client(
            base_url="http://agent.test/model", transport=httpx.MockTransport(handler)), [], []

    def get(self, url, **kw):
        return self.http.get(url, **kw)

    def stream(self, method, url, **kw):
        self.requests.append(kw.get("json"))
        return self.http.stream(method, url, **kw)

    def post(self, url, **kw):
        self.cancelled.append(kw["json"]["id"])
        return self.http.post(url, **kw)

    def close(self):
        self.http.close()


def agent(status=None, body=None):
    def handler(request):
        if request.url.path == "/model/status":
            return httpx.Response(200, json=status) if status is not None else httpx.Response(503)
        return httpx.Response(200, content=body or sse("hi"))
    return FakeAgent(handler)


def test_agent_model_takes_name_and_settings_from_the_agent():
    m = AgentModel(agent({"name": "qwen3:8b", "configured": True, "think": False, "reachable": True, "waiting": 0}),
                   role="chat")
    assert m.configured and m.model == "qwen3:8b" and m.think is False and m.available()
    down = AgentModel(agent(None))
    assert not down.configured and down.model is None and not down.available()
    assert not AgentModel().configured                                   # not connected yet


def test_agent_model_sends_the_role_and_passes_heartbeats_on():
    body = b": waiting\n\n" + sse("Hel", "lo")
    client = agent({"configured": True}, body)
    m = AgentModel(client, role="chat")
    assert list(m.stream([{"role": "user", "content": "q"}], json_mode=True, heartbeats=True)) == ["", "Hel", "lo"]
    sent = client.requests[0]
    assert sent["role"] == "chat" and sent["response_format"] == {"type": "json_object"} and "model" not in sent
    assert len(sent["id"]) == 32 and client.cancelled == []              # read to the end: nothing to cancel
    assert list(m.stream([{"role": "user", "content": "q"}])) == ["Hel", "lo"]            # no heartbeats asked for
    failing = AgentModel(agent({"configured": True}, sse("par") [:-len(b"data: [DONE]\n\n")] +
                               b'data: {"error": {"message": "the model is unavailable"}}\n\n'))
    got = []
    with pytest.raises(ModelUnavailable):
        for piece in failing.stream([]):
            got.append(piece)
    assert got == ["par"]


def test_agent_model_cancels_a_generation_it_stops_reading():
    client = agent({"configured": True}, sse("one", "two", "three"))
    m = AgentModel(client, role="chat")
    stream = m.stream([{"role": "user", "content": "q"}])
    assert next(stream) == "one"
    stream.close()                                                       # the reader went away
    assert client.cancelled == [client.requests[0]["id"]]
    failing = agent({"configured": True}, b'data: {"error": {"message": "the model is unavailable"}}\n\n')
    with pytest.raises(ModelUnavailable):
        list(AgentModel(failing).stream([]))
    assert failing.cancelled == [failing.requests[0]["id"]]             # a failed one is cancelled too: harmless
