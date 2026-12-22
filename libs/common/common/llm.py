"""Chat completions from an OpenAI-compatible endpoint: Ollama, vLLM, OpenAI, or Anthropic's OpenAI-compatible API.

A model is an external dependency, not a service of this system: plain HTTP(S) with an API key, never signed.

  model = ChatModel(os.environ["CHAT_LLM_URL"], model="qwen3:8b")
  for text in model.stream([{"role": "user", "content": "hi"}]):
      ...

`stream` raises ModelUnavailable when the endpoint cannot be reached or refuses the request; callers decide how
to degrade. ThinkFilter removes the <think>…</think> reasoning that some models (qwen3, deepseek-r1) put in the text.

On a CPU most of the time goes into tokens, so two switches cut them:
  think=False      asks a Qwen3-style model to skip its reasoning (the documented `/no_think` soft switch, added to
                   the last user message; other models are sent nothing extra);
  json_mode=True   asks for a JSON object (`response_format`), so the answer is short and machine-readable.
`available()` is a cheap reachability probe (GET /models), for status pages.

One service talks to the model: the agent service. It holds the ChatModel and serves it to the other services at
/model (same wire format, signed), so every generation waits in one queue and the model's settings live in one
place. Services use AgentModel for that:

  model = AgentModel(SignedClient(os.environ["AGENT_URL"] + "/model", timeout=600), role="chat")
  for text in model.stream(messages, heartbeats=True):     # "" = still waiting: pass a keep-alive on

A model that is busy or starting answers 429 or 5xx: ChatModel retries those twice before it gives up.
"""
from __future__ import annotations

import json
import time
import uuid
from collections.abc import Iterator

import httpx


class ModelUnavailable(Exception):
    """The model endpoint is unreachable, timed out, or answered with an error status."""


RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
BACKOFF = (1.0, 3.0)             # seconds before the second and the third attempt


def read_stream(http, req: dict, where: str, retries: tuple[float, ...] = (), heartbeats: bool = False,
                **extra) -> Iterator[str]:
    """POST /chat/completions on `http` (an httpx.Client or a SignedClient) and yield the text as it arrives.
    With heartbeats, a comment line of the stream (a server saying "still working") is yielded as ""."""
    for wait in (*retries, None):
        try:
            with http.stream("POST", "/chat/completions", json=req, **extra) as r:
                if r.status_code != 200:
                    r.read()
                    if r.status_code in RETRY_STATUS and wait is not None:
                        time.sleep(wait)                     # the model is busy or starting: try again shortly
                        continue
                    raise ModelUnavailable(f"HTTP {r.status_code}: {r.text[:200]}")
                for line in r.iter_lines():
                    if heartbeats and line.startswith(":"):
                        yield ""
                        continue
                    text = delta_text(line)
                    if text is None:
                        break
                    if text:
                        yield text
                return
        except httpx.HTTPError as e:
            raise ModelUnavailable(f"{type(e).__name__} calling {where}") from e


class ChatModel:
    def __init__(self, base_url: str, model: str, api_key: str = "not-needed", timeout: float = 180.0,
                 transport: httpx.BaseTransport | None = None, think: bool = True):
        self.base_url, self.model, self.think = base_url.rstrip("/"), model, think
        self._http = httpx.Client(base_url=self.base_url or "http://unset.invalid", transport=transport,
                                  timeout=httpx.Timeout(timeout, connect=5.0),
                                  headers={"Authorization": f"Bearer {api_key}"})

    @property
    def configured(self) -> bool:
        return bool(self.base_url)

    def stream(self, messages: list[dict], temperature: float = 0.2, max_tokens: int = 2048,
               json_mode: bool = False) -> Iterator[str]:
        """Yield the answer's text as the model produces it."""
        req = {"model": self.model, "messages": self.prepare(messages), "temperature": temperature,
               "max_tokens": max_tokens, "stream": True}
        if json_mode:
            req["response_format"] = {"type": "json_object"}
        yield from read_stream(self._http, req, self.base_url, retries=BACKOFF)

    def prepare(self, messages: list[dict]) -> list[dict]:
        """The messages as sent: with think=False a Qwen3-style model gets `/no_think` on the last user message."""
        if self.think or "qwen3" not in self.model.lower():
            return messages
        last = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=None)
        if last is None:
            return messages
        out = list(messages)
        out[last] = {**messages[last], "content": f"{messages[last]['content']}\n\n/no_think"}
        return out

    def available(self, timeout: float = 3.0) -> bool:
        """True when the endpoint answers GET /models (OpenAI-compatible servers, Ollama included)."""
        if not self.configured:
            return False
        try:
            return self._http.get("/models", timeout=timeout).status_code == 200
        except httpx.HTTPError:
            return False

    def close(self) -> None:
        self._http.close()


class AgentModel:
    """The model as the agent service serves it (AGENT_URL/model): same use as ChatModel, but every generation of
    the system waits in the agent's one queue, and the model's name and settings are the agent's.

    `client` is a SignedClient on AGENT_URL + "/model". `role` names a pipeline role (agents/roles/<role>.yaml):
    its prompt is put in front of the system message by the agent, so the wording is a file, not code."""

    def __init__(self, client=None, role: str | None = None, status_ttl: float = 15.0):
        self._http, self.role, self._ttl = client, role, status_ttl
        self._status: dict = {"at": float("-inf")}

    def connect(self, client) -> None:
        """Give it its client (a service creates the SignedClient at start, when its key is there)."""
        self._http = client

    def status(self) -> dict:
        """The agent's GET /model/status, asked at most every status_ttl seconds; all false when it does not answer."""
        if time.monotonic() - self._status["at"] > self._ttl:
            seen: dict = {}
            if self._http is not None:
                try:
                    r = self._http.get("/status")
                    seen = r.json() if r.status_code == 200 else {}
                except (httpx.HTTPError, ValueError):
                    seen = {}
            self._status = {"name": None, "configured": False, "think": False, "reachable": False} | seen | {
                "at": time.monotonic()}
        return self._status

    @property
    def configured(self) -> bool:
        return bool(self.status()["configured"])

    @property
    def model(self) -> str | None:
        return self.status()["name"]

    @property
    def think(self) -> bool:
        return bool(self.status()["think"])

    def available(self) -> bool:
        return bool(self.status()["reachable"])

    def stream(self, messages: list[dict], temperature: float = 0.2, max_tokens: int = 2048,
               json_mode: bool = False, heartbeats: bool = False) -> Iterator[str]:
        """Yield the answer's text; with heartbeats, "" while the agent says it is still waiting or working.
        Stopping early (closing this generator, or an error) tells the agent to give the generation up, so an
        answer nobody reads does not keep the one model busy."""
        req = {"messages": messages, "temperature": temperature, "max_tokens": max_tokens, "stream": True,
               "id": uuid.uuid4().hex}
        if json_mode:
            req["response_format"] = {"type": "json_object"}
        if self.role:
            req["role"] = self.role
        finished = False
        try:
            yield from read_stream(self._http, req, "the agent service", heartbeats=heartbeats)
            finished = True
        finally:
            if not finished:
                self.cancel(req["id"])

    def cancel(self, generation_id: str) -> None:
        """Best effort: the agent may be gone, and then there is nothing to cancel."""
        try:
            self._http.post("/cancel", json={"id": generation_id}, timeout=5)
        except httpx.HTTPError:
            return

    def close(self) -> None:
        if self._http is not None:
            self._http.close()


def delta_text(line: str) -> str | None:
    """Text of one server-sent line of a streamed completion; '' for anything else, None at [DONE].
    A line carrying {"error": ...} (a server that failed after it started answering) raises ModelUnavailable."""
    if not line.startswith("data:"):
        return ""
    data = line[5:].strip()
    if data == "[DONE]":
        return None
    try:
        chunk = json.loads(data)
    except ValueError:
        return ""
    if isinstance(chunk, dict) and chunk.get("error"):
        err = chunk["error"]
        raise ModelUnavailable(str(err.get("message", err) if isinstance(err, dict) else err)[:200])
    choices = chunk.get("choices") or [{}]
    return (choices[0].get("delta") or {}).get("content") or ""


class ThinkFilter:
    """Drops <think>…</think> from a stream of text pieces, also when a tag is split across pieces."""

    OPEN, CLOSE = "<think>", "</think>"

    def __init__(self) -> None:
        self._buf, self._inside = "", False

    def feed(self, piece: str) -> str:
        self._buf += piece
        out = []
        while True:
            tag = self.CLOSE if self._inside else self.OPEN
            i = self._buf.find(tag)
            if i < 0:
                break
            if not self._inside:
                out.append(self._buf[:i])
            self._buf, self._inside = self._buf[i + len(tag):], not self._inside
        keep = next((k for k in range(min(len(tag) - 1, len(self._buf)), 0, -1) if tag.startswith(self._buf[-k:])), 0)
        ready, self._buf = self._buf[:len(self._buf) - keep], self._buf[len(self._buf) - keep:]
        if not self._inside:
            out.append(ready)
        return "".join(out)

    def flush(self) -> str:
        rest, self._buf = ("" if self._inside else self._buf), ""
        return rest
