"""Public assistant transport. Only the private OpenCode server talks to inference."""

import asyncio
from collections import OrderedDict
from contextlib import aclosing
from dataclasses import dataclass, replace
import json
import logging
import math
import re
import secrets
import subprocess
from time import monotonic
from typing import Literal

from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .explorer_assistant_tools import TOOL_NAMES, run_tool
from .opencode_runtime import ModelUnavailable, NativeToolBlocked, OpenCodeRuntime, RuntimeUnavailable, ToolActivity

CATALOG_URL = "https://opencode.ai/zen/v1/models"
UNAVAILABLE = "OpenCode is unavailable right now."
FREE_LIMIT = "All available OpenCode models are rate-limited."
MAX_ATTEMPTS_PER_TURN = 3
RECENT_SUCCESS_SECONDS = 600
LOG = logging.getLogger(__name__)
ROSTER_TTL = 900
TURN_LIMIT = 90
MAX_BODY = 96 * 1024


@dataclass(frozen=True)
class Model:
    id: str
    name: str
    variants: tuple[str, ...] = ()
    variant: str | None = None


def free_models(catalog):
    """Require explicit zero text rates and the capabilities used by the showcase."""
    models = {}
    for row in catalog["data"]:
        model_id = row.get("id", "")
        if row.get("type") != "chat" or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,99}", model_id):
            continue
        if row.get("owned_by") != "opencode" or not row.get("capabilities", {}).get("tools", {}).get("supported"):
            continue
        cost = row.get("cost", {})
        rates = cost.get("text", {})
        prices = [rates.get(direction, {}).get("price") for direction in ("input", "output")]
        for direction in ("input", "output"):
            prices.extend(rates.get(direction, {}).get("cache", {}).values())
        if set(cost) != {"text"} or any(type(price) not in (int, float) or price != 0 for price in prices):
            continue
        models[model_id] = Model(model_id, str(row.get("name") or model_id)[:120])
    return tuple(models[key] for key in sorted(models))


def read_catalog():
    result = subprocess.run(
        ["curl", "--fail", "--silent", "--max-time", "6", "--max-filesize", "4194304",
         "--proto", "=https", CATALOG_URL],
        capture_output=True, check=True, timeout=8,
    )
    return free_models(json.loads(result.stdout))


@dataclass(frozen=True)
class ModelCooldown:
    until: float
    rate_limited: bool
    retry_known: bool
    category: str


def failure_message(category):
    return {
        "provider.free-limit": "OpenCode reported a free usage limit for this model.",
        "provider.rate-limit": "OpenCode is rate-limiting this model.",
        "http_429": "OpenCode received too many requests. Try again later.",
        "configuration": "OpenCode rejected the model configuration. Try another model or thinking level.",
        "authentication": "OpenCode authentication failed.",
        "connection": "Couldn’t connect to OpenCode.",
        "invalid_response": "The model returned an incomplete or invalid answer.",
    }.get(category, "The model couldn’t complete this request.")


def log_failure(model, stage, failure, lookup):
    LOG.warning("OpenCode stage=%s model=%s variant=%s category=%s status=%s retry_seconds=%s lookup=%s",
                stage, model.id, model.variant or "default", failure.category,
                failure.status, failure.retry_seconds, lookup)


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=12000)


class PageContext(BaseModel):
    model_config = ConfigDict(extra="forbid")
    route: str = Field(default="/assistant", max_length=250)
    selected_gene: str | None = Field(default=None, max_length=100)
    selected_job: int | None = None
    selected_experiment: int | None = None
    selected_condition: str | None = Field(default=None, max_length=100)
    selected_variant_type: str | None = Field(default=None, max_length=100)
    selected_builder_section: str | None = Field(default=None, max_length=100)


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model_id: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9._-]{0,99}$")
    variant: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9._-]{1,64}$")
    chat: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{32}$")
    # An ordering hint only. Candidates always come from the verified roster.
    recent_failures: list[str] = Field(default_factory=list, max_length=MAX_ATTEMPTS_PER_TURN)
    context: PageContext
    messages: list[Message] = Field(min_length=1, max_length=24)


def event(kind, **data):
    return "data: " + json.dumps({"type": kind, **data}, ensure_ascii=False) + "\n\n"


class ExplorerAssistant:
    """Rotate free models and keep browser history available for session recovery."""

    def __init__(self, read_tools, *, catalog=read_catalog, generate=None):
        self.read_tools = read_tools
        self.catalog = catalog
        self.generate = generate
        self.runtime = OpenCodeRuntime() if generate is None else None
        self.models = ()
        self.refresh_at = 0
        self.refresh_lock = asyncio.Lock()
        self.next_model = 0
        self.chats = OrderedDict()
        self.active = 0
        self.cooldowns: dict[str, ModelCooldown] = {}
        self.recent_requests = []
        self.last_success: dict[str, float] = {}

    async def roster(self):
        async with self.refresh_lock:
            if self.runtime:
                try:
                    await self.runtime.ensure()
                except (RuntimeUnavailable, OSError):
                    return ()
            if monotonic() >= self.refresh_at:
                try:
                    self.models = await asyncio.to_thread(self.catalog)
                    if self.runtime:
                        await self.runtime.refresh()
                except (RuntimeUnavailable, OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
                    self.models = ()
                    LOG.warning("OpenCode model catalog unavailable")
                self.refresh_at = monotonic() + (ROSTER_TTL if self.models else 30)
                # A transient catalog outage must not erase provider retry delays.
                now = monotonic()
                self.cooldowns = {key: value for key, value in self.cooldowns.items() if value.until > now}
                self.last_success = {key: at for key, at in self.last_success.items()
                                     if now - at < RECENT_SUCCESS_SECONDS}
        if self.runtime:
            return tuple(replace(m, variants=self.runtime.variants.get(m.id, ()))
                         for m in self.models if m.id in self.runtime.ids)
        return self.models

    def active_cooldowns(self, models, now):
        return {model.id: cooldown for model in models
                if (cooldown := self.cooldowns.get(model.id)) is not None and cooldown.until > now}

    def limit_status(self, models, now):
        cooldowns = self.active_cooldowns(models, now)
        # OpenCode uses the same error for shared and model-specific free limits.
        # Treat the roster as rate-limited only when every current model is on a quota cooldown.
        if not cooldowns or len(cooldowns) != len(models) or not all(c.rate_limited for c in cooldowns.values()):
            return {}
        first = min(cooldowns.values(), key=lambda cooldown: (cooldown.until, cooldown.retry_known))
        return {
            "code": "free_limit",
            "retry_after_seconds": math.ceil(first.until - now),
            "reset_known": first.retry_known,
        }

    async def status(self):
        models = await self.roster()
        now = monotonic()
        paused = self.active_cooldowns(models, now)
        options = []
        for model in models:
            cooldown = paused.get(model.id)
            option = dict(id=model.id, name=model.name, variants=list(model.variants), available=not cooldown)
            if cooldown:
                option.update(retry_after_seconds=math.ceil(cooldown.until - now),
                              reset_known=cooldown.retry_known, rate_limited=cooldown.rate_limited,
                              reason=failure_message(cooldown.category))
            options.append(option)
        return {"ready": len(models) > len(paused), "provider": "OpenCode",
                "models": options, **self.limit_status(models, now)}

    async def chat(self, request: Request):
        if request.headers.get("sec-fetch-site") == "cross-site":
            raise HTTPException(403, "Cross-site chat requests are unavailable")
        if request.headers.get("content-type", "").split(";")[0] != "application/json":
            raise HTTPException(415, "Expected an application/json chat request")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_BODY:
                raise HTTPException(413, "Assistant request is too large")
            body.extend(chunk)
        try:
            data = ChatRequest.model_validate_json(body)
        except ValidationError:
            raise HTTPException(422, "Invalid assistant request") from None
        if data.messages[-1].role != "user":
            raise HTTPException(422, "A chat turn must end with a user message")
        return StreamingResponse(self.stream(data), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    async def stream(self, data):
        now = monotonic()
        self.recent_requests = [at for at in self.recent_requests if now - at < 60]
        if self.active >= 2 or len(self.recent_requests) >= 12:
            yield event("error", message="The assistant is busy. Please try again shortly.")
            return
        self.recent_requests.append(now)
        self.active += 1
        try:
            async with asyncio.timeout(TURN_LIMIT):
                async with aclosing(self.turn(data)) as turn:
                    async for item in turn:
                        yield item
        except (TimeoutError, RuntimeUnavailable):
            yield event("reset")
            yield event("error", message=UNAVAILABLE)
        finally:
            self.active -= 1

    async def turn(self, data):
        models = await self.roster()
        if not models:
            yield event("error", message=UNAVAILABLE)
            return
        chat = data.chat if data.chat in self.chats else secrets.token_urlsafe(24)
        if self.runtime:
            if chat in self.runtime.busy:
                yield event("error", message="This conversation already has a reply in progress.")
                return
            self.runtime.busy.add(chat)
        try:
            async with aclosing(self.respond(data, models, chat)) as response:
                async for item in response:
                    yield item
        finally:
            if self.runtime:
                self.runtime.busy.discard(chat)

    def auto_candidates(self, models, previous, recent_failures):
        now = monotonic()
        paused = self.active_cooldowns(models, now)
        ready = [m for m in models if m.id not in paused]
        if not ready:
            return []
        # Rotate over eligible choices only. Prefer an untried model after a
        # failed turn, even when the previous successful model is still pinned.
        start = self.next_model % len(ready)
        ordered = ready[start:] + ready[:start]
        ordered.sort(key=lambda m: (m.id in recent_failures, m.id != previous))
        first = ordered.pop(0)
        if first.id != previous:
            self.next_model = ready.index(first) + 1

        # Only rank fallbacks by observed completions. No background probes.
        def priority(model):
            at = self.last_success.get(model.id)
            return (model.id in recent_failures, at is None or now - at >= RECENT_SUCCESS_SECONDS)

        return [first, *sorted(ordered, key=priority)]

    async def respond(self, data, models, chat):
        if data.model_id:
            chosen = next((m for m in models if m.id == data.model_id), None)
            if not chosen or (data.variant and data.variant not in chosen.variants):
                yield event("error", code="invalid_selection", message="Choose an available free model and thinking level.")
                return
            eligible = [replace(chosen, variant=data.variant)]
        elif data.variant:
            yield event("error", code="invalid_selection", message="Select a model before choosing a thinking level.")
            return
        else:
            eligible = self.auto_candidates(models, self.chats.get(chat), data.recent_failures)
        context = data.context.model_dump(exclude_none=True)
        transcript = [message.model_dump() for message in data.messages]
        state = {"context": context, "transcript": transcript, "tool_results": []}
        cache = {}
        attempts = 0
        tried = []
        blocked = False
        failure = None
        for candidate in eligible:
            cooldown = self.cooldowns.get(candidate.id)
            now = monotonic()
            if cooldown and cooldown.until > now:
                if data.model_id:
                    remaining = math.ceil(cooldown.until - now) if cooldown.retry_known else None
                    failure = ModelUnavailable(cooldown.category, retry_seconds=remaining)
                    log_failure(candidate, "cooldown", failure, False)
                continue
            if attempts >= MAX_ATTEMPTS_PER_TURN:
                yield event("error", code="fallback_exhausted", tried_models=tried,
                            message="Try again to check another free OpenCode model.")
                return
            tried.append(candidate.id)
            try:
                for _ in range(min(2, MAX_ATTEMPTS_PER_TURN - attempts)):
                    attempts += 1
                    try:
                        async with aclosing(self.answer(chat, candidate, state, cache)) as answer:
                            async for item in answer:
                                yield item
                        return
                    except NativeToolBlocked:
                        log_failure(candidate, "permission", ModelUnavailable("native_blocked"), bool(cache))
                        yield event("reset")
                        blocked = True
                        state["guidance"] = (
                            "The previous tool is unavailable. Answer directly or use only the named "
                            "Explorer functions. Use gene_catalog for counts and platform_guide for navigation. "
                            "If the requested action cannot be performed here, explain that briefly."
                        )

            except (OSError, ModelUnavailable) as exc:
                if self.runtime:
                    await self.runtime.discard(chat)
                failure = exc if isinstance(exc, ModelUnavailable) else ModelUnavailable("connection")
                log_failure(candidate, "generation", failure, bool(cache))
                # A bad answer, tool call or variant must not pause other visitors.
                if failure.rate_limited:
                    self.last_success.pop(candidate.id, None)
                    until = monotonic() + (failure.retry_seconds or 60)
                    existing = self.cooldowns.get(candidate.id)
                    if not existing or existing.until < until:
                        self.cooldowns[candidate.id] = ModelCooldown(
                            until=until, rate_limited=True, category=failure.category,
                            retry_known=failure.retry_seconds is not None,
                        )
                yield event("reset")
        if data.model_id and failure:
            yield event("error", code="model_unavailable", tried_models=tried, message=failure_message(failure.category))
        elif blocked:
            yield event("error", code="lookup_failed", tried_models=tried,
                        message="The model couldn’t complete this lookup. Try another free model or rephrase your question.")
        elif limit := self.limit_status(models, monotonic()):
            yield event("error", message=FREE_LIMIT, **limit)
        elif failure and not failure.rate_limited:
            yield event("error", tried_models=tried, message=failure_message(failure.category))
        else:
            yield event("error", message=UNAVAILABLE)

    def completed_model(self, chat, model):
        # Failed attempts must not become the preferred model for follow-ups.
        self.chats[chat] = model.id
        self.chats.move_to_end(chat)
        if len(self.chats) > 4096:
            self.chats.popitem(last=False)
        self.last_success[model.id] = monotonic()
        return event("model", model=model.name, model_id=model.id, variant=model.variant, chat=chat)

    async def answer(self, chat, model, state, cache):
        lock = asyncio.Lock()

        async def lookup(name, args):
            async with lock:
                key = json.dumps([name, args], sort_keys=True)
                if key in cache:
                    return cache[key]
                if name not in TOOL_NAMES or len(cache) >= 5 or any(r.get("proposal") for r in cache.values()):
                    return {"error": "No further lookups available. Answer with existing results."}
                result = await asyncio.to_thread(run_tool, self.read_tools, name, args, state["context"])
                cache[key] = result
                state["tool_results"].append({"tool_name": name, "result": result})
                return result

        for _ in range(5):
            answer = ""
            sent = False
            source = (self.runtime.generate(chat, model, state, lookup) if self.runtime else
                      self.generate(model, json.dumps(state, ensure_ascii=False)))
            async with aclosing(source) as generation:
                async for chunk in generation:
                    if isinstance(chunk, ToolActivity):
                        if sent:
                            yield event("reset")
                        answer, sent = "", False
                        yield event("status", tool=chunk.name)
                        continue
                    if any(result.get("proposal") for result in cache.values()):
                        break
                    answer += chunk
                    if len(answer) > 12000:
                        raise ModelUnavailable
                    if sent:
                        yield event("delta", text=chunk)
                    elif answer.strip() and not "TOOL ".startswith(answer.lstrip()) and not answer.lstrip().startswith("TOOL "):
                        sent = True
                        yield event("delta", text=answer.lstrip())
            answer = answer.strip()
            proposal = next((r["proposal"] for r in cache.values() if r.get("proposal")), None)
            if not proposal and sent:
                yield self.completed_model(chat, model)
                yield event("done", content=answer, tool_results=state["tool_results"])
                return
            if not proposal:
                # Older models may still use the original text-call format.
                try:
                    if not answer.startswith("TOOL "):
                        raise ValueError
                    call = json.loads(answer.removeprefix("TOOL "))
                    name, args = call["name"], call["arguments"]
                    if name not in TOOL_NAMES or not isinstance(args, dict):
                        raise ValueError
                except (KeyError, TypeError, ValueError):
                    raise ModelUnavailable from None
                yield event("status", tool=name)
                proposal = (await lookup(name, args)).get("proposal")
            if proposal:
                yield self.completed_model(chat, model)
                yield event("done", content="I prepared a browser draft for your review.",
                            tool_results=[item for item in state["tool_results"] if not item["result"].get("proposal")],
                            proposal=proposal)
                return
        yield event("model", model=model.name, model_id=model.id, variant=model.variant, chat=chat)
        yield event("done", content="I reached the limit for published data lookups in this reply.",
                    tool_results=state["tool_results"])


def install(app, reads):
    assistant = ExplorerAssistant(reads)
    app.state.opencode = assistant.runtime
    app.add_api_route("/api/assistant/status", assistant.status, methods=["GET"])
    app.add_api_route("/api/assistant/chat", assistant.chat, methods=["POST"])
