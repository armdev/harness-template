"""The step loop every role runs on: the model picks a tool or answers, the tool is called, its result goes back
to the model, until it answers or the role's steps are used up. Pure: the model and the tools are passed in.

The protocol with the model is plain JSON in text, so it works with any chat endpoint (no function-calling API
needed): {"tool": "<name>", "arguments": {...}} to call a tool, {"answer": "..."} to finish.

run() yields events for the caller to stream:
  step    {"n": 1, "of": 5}                              a model call starts
  tool    {"n": 1, "name": "...", "arguments": {...}}    the model chose a tool
  result  {"n": 1, "name": "...", "ok": true, "text": "..."}   what the tool returned (cut for display)
  answer  {"text": "..."}                                the final answer
  done    {"steps": 2, "tools": ["..."], "source": "model" | "tools", "note": "..."}
`source: tools` means no model answered: the role's `without_model` calls were made and their results listed.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Iterator

from common.llm import ModelUnavailable
from roles import Role

MODEL_CHARS = 3000        # of one tool result shown to the model: on a CPU every prompt token costs time
DISPLAY_CHARS = 1500      # of one tool result in a `result` event

PROTOCOL = """
You work in steps. In each step reply with ONE JSON object and nothing else:
- to use a tool: {"tool": "<tool name>", "arguments": {<its arguments>}}
- to finish: {"answer": "<your answer to the user, plain text, may use line breaks and - bullets>"}
Use only the tools listed below, only when you need their result, and never repeat a call you already made.
You have at most %d steps; answer as soon as you know enough. Base the answer only on tool results.

Tools:
%s"""


def describe(schema: dict) -> str:
    """One tool on one line: name(arg: type, ...) - description."""
    props, required = schema["inputSchema"]["properties"], set(schema["inputSchema"]["required"])
    args = []
    for name, p in props.items():
        kind = "|".join(map(str, p["enum"])) if "enum" in p else (
            "list of " + "|".join(p["items"]["enum"]) if p["type"] == "array" else p["type"])
        args.append(f"{name}{'' if name in required else '?'}: {kind}")
    return f"- {schema['name']}({', '.join(args)}) - {schema['description']}"


def system_prompt(role: Role, schemas: list[dict]) -> str:
    mine = [s for s in schemas if s["name"] in role.tools]
    return role.prompt + "\n" + PROTOCOL % (role.max_steps, "\n".join(describe(s) for s in mine))


def parse_reply(text: str) -> tuple[str, str, dict]:
    """("tool", name, arguments) or ("answer", text, {}). Text without usable JSON is taken as the answer."""
    start = text.find("{")
    if start >= 0:
        try:
            data, _ = json.JSONDecoder().raw_decode(text[start:])
        except ValueError:
            data = None
        if isinstance(data, dict):
            name = data.get("tool") or data.get("name")
            if isinstance(name, str) and name:
                args = data.get("arguments", data.get("args", data.get("parameters")))
                return "tool", name.strip(), args if isinstance(args, dict) else {}
            if isinstance(data.get("answer"), str) and data["answer"].strip():
                return "answer", data["answer"].strip(), {}
    return "answer", text.strip() or "(the model gave no answer)", {}


def fill(value: object, user_input: str) -> object:
    """A without_model argument with {input} and {last_word} replaced."""
    if isinstance(value, str):
        words = user_input.split()
        return value.replace("{input}", user_input[:200]).replace("{last_word}", words[-1] if words else "")
    return value


def run(role: Role, schemas: list[dict], user_input: str, ask: Callable[[list[dict]], str],
        call_tool: Callable[[str, dict], tuple[bool, str]]) -> Iterator[dict]:
    def event(kind: str, /, **data) -> dict:
        return {"event": kind, "data": data}

    messages = [{"role": "system", "content": system_prompt(role, schemas)}, {"role": "user", "content": user_input}]
    used: list[str] = []
    seen: dict[str, str] = {}
    results: list[tuple[str, str]] = []
    for n in range(1, role.max_steps + 1):
        yield event("step", n=n, of=role.max_steps)
        try:
            kind, name, args = parse_reply(ask(messages))
        except ModelUnavailable:
            if n == 1:
                yield from without_model(role, user_input, call_tool)
            else:
                yield event("answer", text=listing("The language model stopped answering; so far the tools "
                                                   "returned:", results))
                yield event("done", steps=n - 1, tools=used, source="tools", note="the model became unavailable")
            return
        if kind == "answer":
            yield event("answer", text=name)
            yield event("done", steps=n, tools=used, source="model")
            return
        yield event("tool", n=n, name=name, arguments=args)
        key = json.dumps([name, args], sort_keys=True)
        if name not in role.tools:
            ok, text = False, f"{name} is not one of your tools; yours are: {', '.join(role.tools)}"
        elif key in seen:
            ok, text = False, "you already made this call; use its result above, or answer"
        else:
            ok, text = call_tool(name, args)
            seen[key] = text
            used.append(name)
            results.append((name, text))
        yield event("result", n=n, name=name, ok=ok, text=cut(text, DISPLAY_CHARS))
        messages += [{"role": "assistant", "content": json.dumps({"tool": name, "arguments": args})},
                     {"role": "user", "content": f"Result of {name}{'' if ok else ' (error)'}:\n"
                                                 f"{cut(text, MODEL_CHARS)}\n\nUse another tool or answer."}]
    messages.append({"role": "user", "content": 'You have no steps left. Reply now with {"answer": "..."} from '
                                                "what you have."})
    try:
        kind, text, _ = parse_reply(ask(messages))
    except ModelUnavailable:
        kind, text = "tool", ""
    if kind != "answer":
        text = listing(f"I could not finish within {role.max_steps} steps. The tools returned:", results)
    yield event("answer", text=text)
    yield event("done", steps=role.max_steps, tools=used, source="model", note="step limit reached")


def without_model(role: Role, user_input: str, call_tool: Callable[[str, dict], tuple[bool, str]]) -> Iterator[dict]:
    """No model: make the role's fixed calls and list what they returned."""
    used, results = [], []
    for n, step in enumerate(role.without_model, 1):
        args = {k: fill(v, user_input) for k, v in (step.get("arguments") or {}).items()}
        yield {"event": "tool", "data": {"n": n, "name": step["tool"], "arguments": args}}
        ok, text = call_tool(step["tool"], args)
        yield {"event": "result", "data": {"n": n, "name": step["tool"], "ok": ok, "text": cut(text, DISPLAY_CHARS)}}
        used.append(step["tool"])
        results.append((step["tool"], text))
    yield {"event": "answer", "data": {"text": listing(
        "No language model answered, so this is what the role's tools returned:", results)}}
    yield {"event": "done", "data": {"steps": 0, "tools": used, "source": "tools",
                                     "note": "no language model is configured or reachable"}}


def listing(head: str, results: list[tuple[str, str]]) -> str:
    if not results:
        return head + " nothing."
    return head + "\n\n" + "\n\n".join(f"{name}:\n{cut(text, 1200)}" for name, text in results)


def cut(text: str, chars: int) -> str:
    return text if len(text) <= chars else text[:chars] + "…"
