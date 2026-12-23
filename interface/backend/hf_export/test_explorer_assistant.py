import asyncio
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from .explorer_assistant import ChatRequest, ExplorerAssistant, Model, free_models
from .opencode_runtime import ModelUnavailable, cli_config, upstream_failure
from .explorer_assistant_tools import run_tool


def catalog_row(model_id, price=0):
    return {
        "id": model_id, "name": model_id.title(), "owned_by": "opencode", "type": "chat",
        "capabilities": {"tools": {"supported": True}},
        "cost": {"text": {"input": {"price": price}, "output": {"price": 0}}},
    }


def test_roster_only_admits_explicitly_free_opencode_chat_models():
    cached = catalog_row("paid-cache")
    cached["cost"]["text"]["input"]["cache"] = {"read": 1}
    unknown = catalog_row("unknown")
    del unknown["cost"]["text"]["output"]
    assert free_models({"data": [
        catalog_row("paid", 0.1), catalog_row("free"), cached, unknown,
        {**catalog_row("other"), "owned_by": "another-provider"},
    ]}) == (Model("free", "Free"),)
    assert cli_config()["agents"]["explorer"]["permissions"] == [
        {"action": "*", "resource": "*", "effect": "ask"}
    ]


def test_conversation_rotation_failover_and_tool_reuse():
    async def scenario():
        calls = []
        lookups = []
        broken = set()

        async def generate(model, prompt):
            calls.append(model.id)
            context = json.loads(prompt)
            if not context["tool_results"]:
                yield 'TOOL {"name":"inspect_gene","arguments":{"symbol":"hisG"}}'
            elif model.id in broken:
                yield "Interrupted response"
                raise ModelUnavailable
            else:
                yield "Published gene evidence."

        def gene(symbol):
            lookups.append(symbol)
            return {"symbol": symbol}

        assistant = ExplorerAssistant({"gene": gene}, catalog=lambda: (Model("a", "A"), Model("b", "B")),
                                      generate=generate)

        async def turn(token=None):
            request = ChatRequest.model_validate({
                "chat": token, "context": {},
                "messages": [{"role": "user", "content": "Inspect the published hisG entry"}],
            })
            return [json.loads(event.removeprefix("data: ")) async for event in assistant.stream(request)]

        first = await turn()
        second = await turn()
        first_model, second_model = first[-2], second[-2]
        assert (first_model["model"], second_model["model"]) == ("A", "B")
        assert (await turn(first_model["chat"]))[-2]["model"] == "A"
        broken.add("a")
        events = await turn(first_model["chat"])
        assert [e["type"] for e in events] == ["status", "delta", "reset", "delta", "model", "done"]
        assert events[-2]["model"] == "B"
        assert events[-1]["tool_results"][0]["result"]["gene"]["symbol"] == "hisG"
        assert lookups == ["hisG"] * 4
        assert calls[-1] == "b"

    asyncio.run(scenario())


def test_draft_tools_propose_and_unlisted_tools_have_no_effect():
    timeline = run_tool({}, "save_timeline", {"name": "My timeline", "events": "0 minimal"}, {})
    assert timeline["proposal"]["payload"] == {"mode": "create", "name": "My timeline", "events": "0 minimal"}
    assert "error" in run_tool({}, "run_simulation", {}, {})
    assert "error" in run_tool({}, "create_experiment", {"name": "example", "job_id": 3}, {})


def test_chat_rejects_configuration_overrides():
    assistant = ExplorerAssistant({}, catalog=lambda: (), generate=lambda *_: None)
    app = FastAPI()
    app.add_api_route("/api/assistant/chat", assistant.chat, methods=["POST"])
    with TestClient(app) as client:
        turn = {"context": {}, "messages": [{"role": "user", "content": "Hello"}]}
        for key in ("provider", "model", "api_key", "endpoint"):
            assert client.post("/api/assistant/chat", json={**turn, key: "override"}).status_code == 422
        assert client.post("/api/assistant/chat", json=turn, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
        response = client.post("/api/assistant/chat", json=turn)
        assert response.status_code == 200
        assert "unavailable right now" in response.text
        assert client.post("/api/assistant/provider-configs", json={}).status_code == 404

def test_free_model_rate_limits_leave_other_models_available(monkeypatch):
    monkeypatch.setattr("hf_export.explorer_assistant.monotonic", lambda: 100.0)
    tried = []

    async def generate(model, prompt):
        tried.append(model.id)
        if model.id == "a":
            raise upstream_failure({"type": "provider.free-limit", "status": 429, "retryAfterMs": 4158000})
        yield "Ready."

    async def scenario():
        assistant = ExplorerAssistant({}, catalog=lambda: (Model("a", "A"), Model("b", "B")), generate=generate)
        events = await chat_events(assistant)
        assert [item["type"] for item in events] == ["reset", "delta", "model", "done"]
        assert events[-2]["model"] == "B"
        assert (await assistant.status())["ready"] is True
        assert (await chat_events(assistant, events[-2]["chat"]))[-2]["model"] == "B"
        assert tried == ["a", "b", "b"]

    asyncio.run(scenario())


async def chat_events(assistant, token=None):
    data = ChatRequest.model_validate({
        "chat": token, "context": {},
        "messages": [{"role": "user", "content": "Check OpenCode status"}],
    })
    return [json.loads(item.removeprefix("data: ")) async for item in assistant.stream(data)]


def test_roster_cooldown_reports_earliest_retry_and_only_unpauses_expired_model(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("hf_export.explorer_assistant.monotonic", lambda: clock[0])
    tried = []

    async def generate(model, prompt):
        tried.append(model.id)
        if clock[0] == 100:
            delay = 4158000 if model.id == "a" else 90000
            raise upstream_failure({"type": "provider.free-limit", "status": 429, "retryAfterMs": delay,
                                    "response": {"body": "upstream diagnostics"}})
        yield "Ready."

    async def scenario():
        assistant = ExplorerAssistant({}, catalog=lambda: (Model("a", "A"), Model("b", "B")), generate=generate)
        events = await chat_events(assistant)
        assert [item["type"] for item in events] == ["reset", "reset", "error"]
        error = events[-1]
        assert error["code"] == "free_limit" and error["retry_after_seconds"] == 90 and error["reset_known"]
        assert "upstream diagnostics" not in str(events)
        assert (await assistant.status())["ready"] is False
        assert (await chat_events(assistant)) == [error]
        assert tried == ["a", "b"]
        clock[0] += 90
        assert (await assistant.status())["ready"] is True
        assert (await chat_events(assistant))[-2]["model"] == "B"
        assert tried == ["a", "b", "b"]

    asyncio.run(scenario())


def test_turn_attempt_cap_keeps_untested_models_available(monkeypatch):
    monkeypatch.setattr("hf_export.explorer_assistant.monotonic", lambda: 100.0)
    tried = []

    async def generate(model, prompt):
        tried.append(model.id)
        if model.id != "d":
            raise upstream_failure({"type": "provider.rate-limit", "status": 429})
        yield "Ready."

    async def scenario():
        models = tuple(Model(name, name.upper()) for name in "abcd")
        assistant = ExplorerAssistant({}, catalog=lambda: models, generate=generate)
        events = await chat_events(assistant)
        assert events[-1]["type"] == "error"
        assert "another free OpenCode model" in events[-1]["message"]
        assert tried == ["a", "b", "c"]
        assert (await assistant.status())["ready"] is True
        assert (await chat_events(assistant))[-2]["model"] == "D"
        assert tried == ["a", "b", "c", "d"]

    asyncio.run(scenario())


def test_unreported_retry_time_is_not_presented_as_provider_reset(monkeypatch):
    monkeypatch.setattr("hf_export.explorer_assistant.monotonic", lambda: 100.0)

    async def generate(model, prompt):
        if model:
            raise upstream_failure({"type": "provider.free-limit"})
        yield ""

    async def scenario():
        assistant = ExplorerAssistant({}, catalog=lambda: (Model("a", "A"),), generate=generate)
        limit = (await chat_events(assistant))[-1]
        assert limit["code"] == "free_limit" and limit["retry_after_seconds"] == 60
        assert limit["reset_known"] is False

    asyncio.run(scenario())


def test_runtime_catalog_requires_enabled_zero_cost_models():
    from .opencode_runtime import free_ids

    row = dict(providerID="opencode", enabled=True, type="chat", cost=[dict(input=0, output=0)])
    assert free_ids([
        dict(row, id="free"), dict(row, id="disabled", enabled=False),
        dict(row, id="paid", cost=[*row["cost"], dict(input=0, output=1)]),
        dict(row, id="unknown", cost=[]), dict(row, id="other", providerID="other"),
        dict(row, id="cache", cost=[dict(input=0, output=0, cache={"read": 1})]),
    ]) == {"free"}


def test_native_sessions_isolate_events_reuse_context_and_expire():
    from types import SimpleNamespace
    from .opencode_runtime import OpenCodeRuntime, httpx

    async def scenario():
        runtime = OpenCodeRuntime()
        runtime.directory = SimpleNamespace(name="/tmp/isolated")
        runtime.ids = {"free"}
        prompts = {}
        requests = []
        both = asyncio.Event()

        class Events(httpx.AsyncByteStream):
            async def __aiter__(self):
                await both.wait()
                for key in list(prompts):
                    for kind in ("session.text.delta", "session.execution.succeeded"):
                        event = dict(type=kind, data=dict(sessionID=key, delta="answer-" + key))
                        yield ("data: " + json.dumps(event) + "\n\n").encode()

        async def send(request):
            path = request.url.path
            requests.append((request.method, path))
            if path == "/api/session":
                key = "ses_" + str(len(prompts))
                prompts[key] = []
                return httpx.Response(200, json={"data": {"id": key}})
            if path == "/api/event":
                return httpx.Response(200, stream=Events())
            if path.endswith("/prompt"):
                key = path.split("/")[3]
                prompts[key].append(json.loads(json.loads(request.content)["text"]))
                if len(prompts) == 2:
                    both.set()
            if path.endswith("/agent"):
                assert json.loads(request.content) == {"agent": "explorer"}
            if path.endswith("/model"):
                assert json.loads(request.content)["model"] == {"providerID": "opencode", "id": "free"}
            return httpx.Response(204)

        async def turn(chat):
            state = dict(transcript=["history", chat], tool_results=[])
            return [item async for item in runtime.generate(chat, Model("free", "Free"), state)]

        async with httpx.AsyncClient(transport=httpx.MockTransport(send), base_url="http://localhost") as client:
            runtime.client = client
            assert await asyncio.gather(turn("a"), turn("b")) == [["answer-ses_0"], ["answer-ses_1"]]
            assert await turn("a") == ["answer-ses_0"]
            assert [p["transcript"] for p in prompts["ses_0"]] == [["history", "a"], ["a"]]
            for key in prompts:
                for binding in ("agent", "model"):
                    assert requests.count(("POST", f"/api/session/{key}/{binding}")) == 1
            runtime.sessions["a"].touched -= 3600
            await runtime.reap()
            assert ("DELETE", "/api/session/ses_0") in requests
            assert list(runtime.sessions) == ["b"]

    asyncio.run(scenario())


def test_model_binding_cache_tracks_variant_changes_and_session_replacement():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from .opencode_runtime import OpenCodeRuntime, RuntimeUnavailable

    async def scenario():
        runtime = OpenCodeRuntime()
        runtime.directory = SimpleNamespace(name="/tmp/isolated")
        runtime.ids = {"a", "b"}
        runtime.variants = {"a": ("medium",)}
        sessions = iter(("ses_first", "ses_next"))
        bindings = []

        async def request(method, path, **kwargs):
            if path == "/api/session":
                response = Mock()
                response.json.return_value = {"data": {"id": next(sessions)}}
                return response
            if path.endswith("/model"):
                ref = kwargs["json"]["model"]
                bindings.append((ref["id"], ref.get("variant")))
                if len(bindings) == 2:
                    raise RuntimeUnavailable

        runtime.request = AsyncMock(side_effect=request)
        default = Model("a", "A")
        medium = Model("a", "A", ("medium",), "medium")
        await runtime.bind("chat", default)
        with pytest.raises(RuntimeUnavailable):
            await runtime.bind("chat", medium)
        for model in (medium, medium, default, Model("b", "B")):
            await runtime.bind("chat", model)
        with pytest.raises(ModelUnavailable):
            await runtime.bind("chat", Model("b", "B", variant="medium"))
        await runtime.discard("chat")
        await runtime.bind("chat", Model("b", "B"))
        assert bindings == [("a", None), ("a", "medium"), ("a", "medium"),
                            ("a", None), ("b", None), ("b", None)]
        assert [call.args[1] for call in runtime.request.await_args_list if call.args[1].endswith("/agent")] == [
            "/api/session/ses_first/agent", "/api/session/ses_next/agent"]

    asyncio.run(scenario())


def test_native_cancellation_interrupts_and_deletes_session():
    from .opencode_runtime import OpenCodeRuntime, Session, httpx

    async def scenario():
        runtime = OpenCodeRuntime()
        runtime.ids = {"free"}
        runtime.sessions["chat"] = Session("/api/session/ses_active", 0)
        calls = []
        waiting = asyncio.Event()

        class Events(httpx.AsyncByteStream):
            async def __aiter__(self):
                waiting.set()
                await asyncio.Event().wait()
                yield b""

        async def send(request):
            calls.append((request.method, request.url.path))
            if request.url.path == "/api/event":
                return httpx.Response(200, stream=Events())
            return httpx.Response(204)

        async with httpx.AsyncClient(transport=httpx.MockTransport(send), base_url="http://localhost") as client:
            runtime.client = client
            stream = runtime.generate("chat", Model("free", "Free"), dict(transcript=["hi"], tool_results=[]))
            task = asyncio.create_task(anext(stream))
            await asyncio.wait_for(waiting.wait(), 1)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            assert not runtime.sessions
            assert calls[-2:] == [("POST", "/api/session/ses_active/interrupt"),
                                  ("DELETE", "/api/session/ses_active")]

    asyncio.run(scenario())


def test_provider_auth_and_configuration_failures_are_not_quota():
    for status in (400, 401, 403, 404, 422, 500):
        assert not upstream_failure({"type": "provider.error", "status": status}).rate_limited


def test_runtime_recovers_from_dead_process_without_reusing_old_sessions(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from . import opencode_runtime as oc

    async def scenario():
        runtime = oc.OpenCodeRuntime()
        runtime.process = SimpleNamespace(returncode=1)
        runtime.sessions["old"] = oc.Session("/api/session/ses_old", 0)
        runtime.ids.add("stale")
        process = SimpleNamespace(returncode=None, pid=1234, wait=AsyncMock())
        sock = MagicMock()
        sock.return_value.__enter__.return_value.getsockname.return_value = ("127.0.0.1", 45678)
        monkeypatch.setattr(oc, "socket", SimpleNamespace(socket=sock))
        spawn = AsyncMock(return_value=process)
        monkeypatch.setattr(oc.shutil, "which", lambda _: "/fake/opencode")
        monkeypatch.setattr(oc.asyncio, "create_subprocess_exec", spawn)
        server = MagicMock()
        server.wait_closed = AsyncMock()
        monkeypatch.setattr(oc.asyncio, "start_unix_server", AsyncMock(return_value=server))
        monkeypatch.setattr(oc.os, "killpg", lambda pid, sig: None)
        monkeypatch.setenv("HF_TOKEN", "private")
        monkeypatch.setenv("OPENCODE_API_KEY", "private")

        async def refresh():
            runtime.ids.add("fresh")

        monkeypatch.setattr(runtime, "refresh", refresh)
        monkeypatch.setattr(runtime, "request", AsyncMock())
        await asyncio.gather(runtime.ensure(), runtime.ensure())
        spawn.assert_awaited_once()
        assert spawn.call_args.args[1:4] == ("serve", "--hostname", "127.0.0.1")
        env = spawn.call_args.kwargs["env"]
        assert env["OPENCODE_SERVER_PASSWORD"] and "private" not in env.values()
        assert not runtime.sessions and runtime.ids == {"fresh"}
        root = oc.Path(runtime.directory.name)
        assert root.is_dir()
        await runtime.close()
        process.wait.assert_awaited_once()
        assert not root.exists()

    asyncio.run(scenario())


def test_manual_selection_is_pinned_and_rejects_unknown_models_and_variants():
    calls = []

    async def generate(model, prompt):
        calls.append((model.id, model.variant))
        if model.id == "a":
            raise upstream_failure({"type": "provider.free-limit", "retryAfterMs": 90000})
        yield "OK"

    async def scenario():
        assistant = ExplorerAssistant({}, catalog=lambda: (Model("a", "A"), Model("b", "B", ("low", "high"))),
                                      generate=generate)

        async def send(**kwargs):
            request = ChatRequest(context={}, messages=[dict(role="user", content="Hi")], **kwargs)
            return [json.loads(line[6:]) async for line in assistant.stream(request)]

        for options in [dict(model_id="paid"), dict(variant="low"), dict(model_id="b", variant="max")]:
            assert (await send(**options))[-1]["code"] == "invalid_selection"
        assert not calls
        assert (await send(model_id="a"))[-1]["code"] == "model_unavailable"
        assert (await send(model_id="a"))[-1]["code"] == "model_unavailable"
        assert calls == [("a", None)]
        options = (await assistant.status())["models"]
        assert not options[0]["available"] and options[0]["reset_known"]
        assert options[1]["variants"] == ["low", "high"]
        events = await send(model_id="b", variant="high")
        assert events[-2]["variant"] == "high" and events[-2]["model_id"] == "b"
        assert (await send(chat=events[-2]["chat"]))[-2]["variant"] is None
        assert calls[-2:] == [("b", "high"), ("b", None)]

    asyncio.run(scenario())


def test_permission_reply_is_always_reject_and_cleanup_is_session_scoped():
    from .opencode_runtime import OpenCodeRuntime, NativeToolBlocked, Session, httpx

    async def scenario(status, unexpected=False):
        runtime = OpenCodeRuntime()
        runtime.ids = {"free"}
        runtime.variants = {"free": ("low",)}
        runtime.sessions["chat"] = Session("/api/session/ses_active", 0)
        decisions = []
        calls = []

        class Events(httpx.AsyncByteStream):
            async def __aiter__(self):
                for kind, sid in [("permission.asked", "ses_other"), ("session.tool.called", "ses_active"),
                                  ("session.tool.success" if unexpected else "permission.asked", "ses_active")]:
                    event = dict(type=kind, data=dict(sessionID=sid, id="req_test"))
                    yield ("data: " + json.dumps(event) + "\n\n").encode()

        async def send(request):
            path = request.url.path
            calls.append((request.method, path))
            if path == "/api/event":
                return httpx.Response(200, stream=Events())
            if path.endswith("/model"):
                assert json.loads(request.content)["model"]["variant"] == "low"
            if path.endswith("/reply"):
                decisions.append((path, json.loads(request.content)))
                return httpx.Response(status)
            return httpx.Response(204)

        async with httpx.AsyncClient(transport=httpx.MockTransport(send), base_url="http://localhost") as client:
            runtime.client = client
            stream = runtime.generate("chat", Model("free", "Free", ("low",), "low"),
                                      dict(transcript=["hi"], tool_results=[]))
            try:
                await anext(stream)
                raise AssertionError("Native action escaped the approval gate")
            except NativeToolBlocked:
                pass
            assert decisions == ([] if unexpected else [
                ("/api/session/ses_active/permission/req_test/reply", {"decision": "reject"})])
            assert calls[-2:] == [("POST", "/api/session/ses_active/interrupt"),
                                  ("DELETE", "/api/session/ses_active")]
            assert not runtime.sessions

    asyncio.run(scenario(204))
    asyncio.run(scenario(500))
    asyncio.run(scenario(204, unexpected=True))


def test_blocked_tool_retries_then_rotates_only_in_auto():
    from .opencode_runtime import NativeToolBlocked

    async def scenario(manual):
        calls = []

        async def generate(model, prompt):
            calls.append(model.id)
            if len(calls) > 1:
                assert "guidance" in json.loads(prompt)
            if model.id == "a":
                raise NativeToolBlocked
            yield "Here is the guide."

        assistant = ExplorerAssistant({}, catalog=lambda: (Model("a", "A"), Model("b", "B")), generate=generate)
        request = ChatRequest(context={}, messages=[dict(role="user", content="Explain the pages")],
                              model_id="a" if manual else None)
        events = [json.loads(line[6:]) async for line in assistant.stream(request)]
        assert not assistant.cooldowns
        if manual:
            assert calls == ["a", "a"] and events[-1]["code"] == "lookup_failed"
        else:
            assert calls == ["a", "a", "b"] and events[-1]["type"] == "done"

    asyncio.run(scenario(True))
    asyncio.run(scenario(False))


def test_explorer_plugin_dispatch_is_session_scoped_and_never_returns_draft_payloads():
    from unittest.mock import AsyncMock, MagicMock
    from .opencode_runtime import OpenCodeRuntime
    from .explorer_assistant_tools import TOOL_NAMES, tool_definitions

    async def scenario():
        definitions = {item["name"]: item["input"] for item in tool_definitions()}
        assert definitions.keys() == TOOL_NAMES
        assert "execute" not in definitions and "shell" not in definitions
        assert definitions["save_timeline"]["required"] == ["name", "events"]
        runtime = OpenCodeRuntime()
        handler = AsyncMock(return_value={"proposal": {"payload": "private"}})
        runtime.handlers["ses_active"] = handler
        for session, tool in [("ses_other", "gene_catalog"), ("ses_active", "execute"),
                              ("ses_active", "save_timeline")]:
            reader = asyncio.StreamReader()
            reader.feed_data(json.dumps(dict(sessionID=session, name=tool, input={})).encode() + b"\n")
            writer = MagicMock()
            writer.drain = AsyncMock()
            await runtime.handle_tool(reader, writer)
            writer.close.assert_called_once()
            if tool == "save_timeline":
                assert json.loads(writer.write.call_args.args[0]) == {
                    "pending": "Browser confirmation required. Do not repeat."}
            else:
                writer.write.assert_not_called()
        handler.assert_awaited_once_with("save_timeline", {})

    asyncio.run(scenario())


def test_native_explorer_lookups_deduplicate_and_require_draft_confirmation():
    from .opencode_runtime import ToolActivity
    from unittest.mock import AsyncMock

    async def scenario():
        calls = []

        async def generate(chat, model, state, lookup):
            yield ToolActivity("gene_catalog")
            for _ in range(2):
                assert (await lookup("gene_catalog", {}))["total"] == 123
            yield ToolActivity("save_timeline")
            await lookup("save_timeline", {"name": "Review", "events": "0 minimal"})
            yield "Saved successfully."

        assistant = ExplorerAssistant({"genes": lambda **kw: calls.append(kw) or {"total": 123}})
        assistant.roster = AsyncMock(return_value=(Model("a", "A"),))
        assistant.runtime.generate = generate
        events = await chat_events(assistant)
        assert len(calls) == 1
        assert events[-1]["proposal"]["tool"] == "save_timeline"
        assert len(events[-1]["tool_results"]) == 1
        assert "Saved successfully" not in str(events)

    asyncio.run(scenario())


@pytest.mark.parametrize("native_first, prompt_budget", [
    pytest.param(False, 1, id="direct-explorer-lookup"),
    pytest.param(True, 2, id="opencode-tool-rejection-and-recovery"),
    pytest.param("limit", 1, id="upstream-limit-during-native-input"),
])
def test_chat_tool_scenarios(native_first, prompt_budget):
    """Drive the public chat route with a scripted OpenCode service. No inference or network."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock, Mock
    from .opencode_runtime import httpx

    question = "How many genes are supported?"
    genes = Mock(return_value={"total": 123, "genes": []})
    assistant = ExplorerAssistant({"genes": genes})
    assistant.roster = AsyncMock(return_value=(Model("free", "Free"),))
    runtime = assistant.runtime
    runtime.ids = {"free"}
    runtime.directory = SimpleNamespace(name="/test")
    sessions, prompts, cleanup = [], [], []

    class Events(httpx.AsyncByteStream):
        async def __aiter__(self):
            sid = sessions[-1]

            def event(kind, **data):
                payload = {"type": kind, "data": {"sessionID": sid, **data}}
                return ("data: " + json.dumps(payload) + "\n\n").encode()

            if native_first and len(prompts) == 1:
                yield event("session.tool.input.started", id="call_1", name="execute")
                if native_first == "limit":
                    yield event("session.step.failed", error={"type": "provider.rate-limit", "status": 429})
                    return
                yield event("session.tool.called", id="call_1", input={})
                yield event("permission.asked", id="req_1", action="shell")
                raise AssertionError("The blocked session should have been interrupted")

            yield event("session.tool.input.started", id="call_2", name="gene_catalog")
            yield event("session.tool.called", id="call_2", input={})
            reader = asyncio.StreamReader()
            call = dict(sessionID=sid, name="gene_catalog", input={})
            reader.feed_data(json.dumps(call).encode() + b"\n")
            writer = MagicMock()
            writer.drain = AsyncMock()
            await runtime.handle_tool(reader, writer)
            result = json.loads(writer.write.call_args.args[0])
            yield event("session.tool.success", id="call_2")
            yield event("session.text.delta", delta=f'{result["total"]} genes')
            yield event("session.execution.succeeded")

    async def serve(request):
        path = request.url.path
        if path == "/api/session":
            sessions.append(f"ses_{len(sessions) + 1}")
            return httpx.Response(200, json={"data": {"id": sessions[-1]}})
        if path == "/api/event":
            return httpx.Response(200, stream=Events())
        if path.endswith("/prompt"):
            prompts.append(json.loads(json.loads(request.content)["text"]))
            assert len(prompts) <= prompt_budget
            assert prompts[-1]["transcript"] == [{"role": "user", "content": question}]
            if len(prompts) == 2:
                assert "guidance" in prompts[-1]
                assert not runtime.handlers.get("ses_1")
        elif path.endswith("/model"):
            assert json.loads(request.content)["model"] == {"providerID": "opencode", "id": "free"}
        elif path.endswith("/agent"):
            assert json.loads(request.content) == {"agent": "explorer"}
        else:
            cleanup.append((request.method, path, json.loads(request.content) if request.content else None))
        return httpx.Response(204)

    app = FastAPI()
    app.add_api_route("/api/assistant/chat", assistant.chat, methods=["POST"])
    runtime.client = httpx.AsyncClient(transport=httpx.MockTransport(serve), base_url="http://localhost")
    try:
        with TestClient(app) as client:
            response = client.post("/api/assistant/chat", json={
                "context": {}, "model_id": "free", "messages": [{"role": "user", "content": question}],
            })
    finally:
        asyncio.run(runtime.client.aclose())

    assert response.status_code == 200
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    if native_first == "limit":
        assert events[-1]["code"] == "model_unavailable"
        assert assistant.cooldowns["free"].category == "provider.rate-limit"
        assert len(prompts) == 1
        genes.assert_not_called()
        assert cleanup == [("POST", "/api/session/ses_1/interrupt", None),
                           ("DELETE", "/api/session/ses_1", None)]
        return
    assert [e["type"] for e in events] == (["reset"] if native_first else []) + ["status", "delta", "model", "done"]
    assert events[-4]["tool"] == "gene_catalog"
    assert events[-1]["content"] == "123 genes"
    assert events[-1]["tool_results"] == [{"tool_name": "gene_catalog", "result": genes.return_value}]
    genes.assert_called_once()
    assert len(sessions) == len(prompts) == prompt_budget
    assert not runtime.handlers and not runtime.busy and not assistant.cooldowns
    assert cleanup == ([
        ("POST", "/api/session/ses_1/permission/req_1/reply", {"decision": "reject"}),
        ("POST", "/api/session/ses_1/interrupt", None),
        ("DELETE", "/api/session/ses_1", None),
    ] if native_first else [])


@pytest.mark.parametrize("details,category", [
    ({"type": "provider.free-limit", "status": 429}, "provider.free-limit"),
    ({"type": "provider.rate-limit", "status": 429}, "provider.rate-limit"),
    ({"status": 429}, "http_429"),
    ({"status": 403}, "authentication"),
    ({"status": 422}, "configuration"),
    ({"status": 503}, "provider"),
])
def test_sanitized_failure_and_cached_rejection(details, category, caplog):
    calls = []

    async def generate(model, prompt):
        calls.append(model.id)
        if model.id == "a":
            raise upstream_failure(dict(details, retryAfterMs=90000, response="private-body"))
        yield "OK"

    async def scenario():
        assistant = ExplorerAssistant({}, catalog=lambda: (Model("a", "A", ("low",)), Model("b", "B")),
                                      generate=generate)
        request = ChatRequest(model_id="a", variant="low", context={},
                              messages=[dict(role="user", content="private-prompt")])
        for _ in range(2):
            result = [json.loads(item[6:]) async for item in assistant.stream(request)]
            assert result[-1]["code"] == "model_unavailable"
            assert "private-" not in str(result)
        limited = details["status"] == 429
        assert calls == (["a"] if limited else ["a", "a"])
        assert ("stage=cooldown" in caplog.text) == limited
        assert f"variant=low category={category} status={details['status']} retry_seconds=90" in caplog.text
        assert "private-" not in caplog.text
        status = await assistant.status()
        assert status["ready"] and "code" not in status
        assert status["models"][0]["available"] is not limited
        assert status["models"][1]["available"]

    asyncio.run(scenario())


def test_invalid_variant_reply_does_not_block_other_visitors():
    async def generate(model, prompt):
        if model.variant:
            yield "TOOL invalid"
        else:
            yield "OK"

    async def scenario():
        assistant = ExplorerAssistant({}, catalog=lambda: (Model("a", "A", ("low",)),), generate=generate)

        async def visit(variant):
            request = ChatRequest(model_id="a", variant=variant, context={},
                                  messages=[dict(role="user", content="Hello")])
            return [json.loads(item[6:]) async for item in assistant.stream(request)]

        bad, good = await asyncio.gather(visit("low"), visit(None))
        assert bad[-1]["code"] == "model_unavailable"
        assert good[-1]["content"] == "OK"
        assert not assistant.cooldowns

    asyncio.run(scenario())


def test_auto_rotates_only_ready_models_and_preserves_limits_across_catalog_outage(monkeypatch):
    clock = [100.]
    monkeypatch.setattr("hf_export.explorer_assistant.monotonic", lambda: clock[0])
    calls = []
    models = tuple(Model(key, key) for key in "abc")

    async def generate(model, prompt):
        calls.append(model.id)
        if model.id == "a":
            raise upstream_failure({"type": "provider.free-limit", "retryAfterMs": 3600000})
        yield "OK"

    async def scenario():
        assistant = ExplorerAssistant({}, catalog=lambda: models, generate=generate)
        request = ChatRequest(model_id="a", context={}, messages=[dict(role="user", content="Hi")])
        assert [item async for item in assistant.stream(request)]
        clock[0] += 901
        assistant.catalog = lambda: ()
        assert not (await assistant.status())["ready"]
        clock[0] += 31
        assistant.catalog = lambda: models
        assert not (await assistant.status())["models"][0]["available"]
        for _ in range(4):
            await chat_events(assistant)
        assert calls == ["a", "b", "c", "b", "c"]

    asyncio.run(scenario())


def test_auto_prefers_recent_success_for_fallback_and_preserves_the_winner(monkeypatch):
    clock = [100.]
    monkeypatch.setattr("hf_export.explorer_assistant.monotonic", lambda: clock[0])
    calls = []

    async def generate(model, prompt):
        calls.append(model.id)
        if model.id == "a":
            raise ModelUnavailable
        yield "OK"

    async def scenario():
        models = tuple(Model(key, key) for key in "abc")
        assistant = ExplorerAssistant({}, catalog=lambda: models, generate=generate)
        request = ChatRequest(model_id="c", context={}, messages=[dict(role="user", content="Hi")])
        assert [item async for item in assistant.stream(request)]
        events = await chat_events(assistant)
        assert calls == ["c", "a", "c"]
        await chat_events(assistant, events[-2]["chat"])
        assert calls[-1] == "c"
        clock[0] += 601
        assert [m.id for m in assistant.auto_candidates(models, "a", [])] == ["a", "b", "c"]

    asyncio.run(scenario())


def test_auto_retry_prioritizes_untried_models_without_changing_manual_selection():
    calls = []

    async def generate(model, prompt):
        calls.append(model.id)
        if model.id != "d":
            raise ModelUnavailable
        yield "OK"

    async def scenario():
        models = tuple(Model(key, key) for key in "abcd")
        assistant = ExplorerAssistant({}, catalog=lambda: models, generate=generate)
        error = (await chat_events(assistant))[-1]
        assert error["code"] == "fallback_exhausted" and error["tried_models"] == ["a", "b", "c"]
        request = ChatRequest(recent_failures=error["tried_models"], context={},
                              messages=[dict(role="user", content="Hi")])
        assert [line async for line in assistant.stream(request)]
        assert calls == ["a", "b", "c", "d"]
        request.model_id = "a"
        assert [line async for line in assistant.stream(request)]
        assert calls[-1] == "a"
        assert not assistant.cooldowns

    asyncio.run(scenario())


def test_native_recovery_counts_toward_attempt_cap():
    from .opencode_runtime import NativeToolBlocked
    calls = []

    async def generate(model, prompt):
        calls.append(model.id)
        if model:
            raise NativeToolBlocked
        yield ""

    async def scenario():
        models = tuple(Model(key, key) for key in "abcd")
        assistant = ExplorerAssistant({}, catalog=lambda: models, generate=generate)
        error = (await chat_events(assistant))[-1]
        assert calls == ["a", "a", "b"]
        assert error["code"] == "fallback_exhausted" and error["tried_models"] == ["a", "b"]

    asyncio.run(scenario())
