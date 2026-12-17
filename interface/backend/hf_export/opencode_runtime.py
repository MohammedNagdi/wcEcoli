"""Private OpenCode server and session-scoped event transport for Explorer."""

import asyncio
from contextlib import suppress
from dataclasses import dataclass
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
from tempfile import TemporaryDirectory
from time import monotonic

from anyio import CancelScope

try:
    import httpx2 as httpx  # Space lockfile
except ImportError:
    import httpx  # development environment

from .explorer_assistant_tools import TOOL_GUIDE, TOOL_NAMES, tool_definitions

LOG = logging.getLogger(__name__)
IDLE_SECONDS = 1800
MAX_SESSIONS = 64


class RuntimeUnavailable(Exception):
    """Local server or protocol failure. Never charge this to a model."""


@dataclass(frozen=True)
class ToolActivity:
    name: str


class NativeToolBlocked(RuntimeUnavailable):
    """A native action was requested instead of an Explorer lookup."""


class ModelUnavailable(Exception):
    def __init__(self, *, rate_limited=False, retry_seconds=None):
        super().__init__()
        self.rate_limited = rate_limited
        self.retry_seconds = retry_seconds


def upstream_failure(details):
    """Use the CLI's structured error and discard the provider's response body."""
    if not isinstance(details, dict):
        return ModelUnavailable()
    delay = details.get("retryAfterMs")
    retry_seconds = math.ceil(min(delay, 86_400_000) / 1000) if type(delay) in (int, float) and delay > 0 else None
    rate_limited = (
        details.get("type") in {"provider.free-limit", "provider.rate-limit"}
        or details.get("status") == 429
    )
    if not rate_limited:
        status = details.get("status")
        category = ("authentication" if status in (401, 403) else
                    "configuration" if status in (400, 404, 422) else "provider")
        LOG.warning("OpenCode %s failure", category)
    return ModelUnavailable(rate_limited=rate_limited, retry_seconds=retry_seconds)


def cli_config():
    # Defense in depth if the allowlist plugin fails to load.
    ask = [{"action": "*", "resource": "*", "effect": "ask"}]
    return {
        "permissions": ask,
        "agents": {"explorer": {"description": "wcEcoli published data assistant", "mode": "primary",
                                "permissions": ask, "system": TOOL_GUIDE}},
    }


@dataclass
class Session:
    path: str
    touched: float


def free_ids(rows):
    def zero(value):
        return type(value) in (int, float) and value == 0

    def free(tier):
        return (zero(tier.get("input")) and zero(tier.get("output"))
                and all(zero(price) for price in tier.get("cache", {}).values()))

    return {row["id"] for row in rows
            if row.get("providerID") == "opencode" and row.get("type") == "chat"
            and row.get("enabled") is True and row.get("cost") and all(map(free, row["cost"]))}


class OpenCodeRuntime:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.sessions: dict[str, Session] = {}
        self.busy = set()
        self.process = self.client = self.directory = self.monitor = None
        self.ids = set()
        self.variants = {}
        self.bridge = None
        self.handlers = {}

    async def handle_tool(self, reader, writer):
        """Private per-process socket. Only a currently streaming session can call a tool."""
        try:
            async with asyncio.timeout(11):
                call = json.loads(await reader.readline())
                handler = self.handlers.get(call["sessionID"])
                name, args = call["name"], call["input"]
                if handler is None or name not in TOOL_NAMES or not isinstance(args, dict):
                    raise ValueError
                result = await handler(name, args)
                if result.get("proposal"):
                    result = {"pending": "Browser confirmation required. Do not repeat."}
                payload = json.dumps(result, allow_nan=False).encode()
                if len(payload) > 64000:
                    payload = b'{"error":"Narrow the lookup to a smaller result."}'
                writer.write(payload)
                await writer.drain()
        except (ValueError, KeyError, TypeError, TimeoutError, OSError):
            LOG.warning("Rejected or failed Explorer tool request")
        finally:
            writer.close()


    async def start(self):
        self.monitor = asyncio.create_task(self.maintain())

    async def maintain(self):
        while True:
            try:
                await self.ensure()
                await self.reap()
            except (RuntimeUnavailable, OSError):
                LOG.warning("Explorer OpenCode server unavailable")
            await asyncio.sleep(15)

    async def close(self):
        if self.monitor:
            self.monitor.cancel()
            with suppress(asyncio.CancelledError):
                await self.monitor
        await self.stop()

    async def stop(self):
        self.handlers.clear()
        if self.bridge:
            self.bridge.close()
            await self.bridge.wait_closed()
            self.bridge = None
        self.sessions.clear()
        self.ids.clear()
        self.variants.clear()
        if self.client:
            await self.client.aclose()
            self.client = None
        if self.process and self.process.returncode is None:
            with suppress(ProcessLookupError):
                os.killpg(self.process.pid, signal.SIGTERM)
            try:
                await asyncio.wait_for(self.process.wait(), 3)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    os.killpg(self.process.pid, signal.SIGKILL)
                await self.process.wait()
        self.process = None
        if self.directory:
            self.directory.cleanup()
            self.directory = None

    async def ensure(self):
        async with self.lock:
            if self.process and self.process.returncode is None and self.ids:
                try:
                    await self.request("GET", "/api/model/default")
                    return
                except RuntimeUnavailable:
                    LOG.warning("Restarting unhealthy OpenCode server")
            await self.stop()
            executable = shutil.which("opencode")
            if not executable:
                raise RuntimeUnavailable
            self.directory = TemporaryDirectory(prefix="explorer-opencode-")
            root = self.directory.name
            plugin = Path(root, "explorer-plugin")
            plugin.mkdir()
            shutil.copyfile(Path(__file__).with_name("explorer_plugin.ts"), plugin / "index.ts")
            (plugin / "tools.json").write_text(json.dumps(list(tool_definitions())))
            Path(root, "opencode.json").write_text(json.dumps({**cli_config(), "plugin": [str(plugin)]}))
            endpoint = str(Path(root, "tools.sock"))
            self.bridge = await asyncio.start_unix_server(self.handle_tool, endpoint, limit=16384)
            password = secrets.token_urlsafe(32)
            env = {"HOME": root, "PATH": os.defpath, "CI": "1", "LANG": "C.UTF-8",
                   "OPENCODE_SERVER_PASSWORD": password, "EXPLORER_TOOL_SOCKET": endpoint}
            env.update({f"XDG_{key.upper()}_HOME": f"{root}/{key}"
                        for key in ("config", "cache", "data", "state")})
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            self.process = await asyncio.create_subprocess_exec(
                executable, "serve", "--hostname", "127.0.0.1", "--port", str(port),
                cwd=root, env=env, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
            self.client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}",
                                            auth=("opencode", password), trust_env=False, timeout=5)
            deadline = monotonic() + 18
            while self.process.returncode is None and monotonic() < deadline:
                try:
                    await self.refresh()
                    if self.ids:
                        return
                except RuntimeUnavailable:
                    pass
                await asyncio.sleep(.25)
            await self.stop()
            raise RuntimeUnavailable

    async def request(self, method, path, **kwargs):
        if not self.client:
            raise RuntimeUnavailable
        try:
            response = await self.client.request(method, path, **kwargs)
            response.raise_for_status()
            return response
        except httpx.HTTPError as exc:
            if isinstance(exc, httpx.HTTPStatusError):
                LOG.warning("OpenCode local API rejected %s (%d)", method, exc.response.status_code)
            elif not isinstance(exc, httpx.ConnectError):
                LOG.warning("OpenCode local transport failure (%s)", type(exc).__name__)
            raise RuntimeUnavailable from exc

    async def refresh(self):
        response = await self.request("GET", "/api/model")
        try:
            rows = response.json()["data"]
            self.ids = free_ids(rows)
            self.variants = {
                row["id"]: tuple(dict.fromkeys(
                    v["id"] for v in row.get("variants") or []
                    if isinstance(v.get("id"), str) and v["id"] != "default"
                    and re.fullmatch(r"[a-zA-Z0-9._-]{1,64}", v["id"])
                )) for row in rows
                if row.get("providerID") == "opencode" and row.get("id") in self.ids
            }
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            raise RuntimeUnavailable from exc

    async def discard(self, chat, interrupt=False):
        session = self.sessions.pop(chat, None)
        if session:
            if interrupt:
                with suppress(RuntimeUnavailable):
                    await self.request("POST", session.path + "/interrupt", timeout=2)
            with suppress(RuntimeUnavailable):
                await self.request("DELETE", session.path, timeout=2)

    async def reap(self):
        for chat, session in list(self.sessions.items()):
            if chat not in self.busy and monotonic() - session.touched >= IDLE_SECONDS:
                await self.discard(chat)

    async def bind(self, chat, model):
        if model.id not in self.ids:
            raise ModelUnavailable
        ref = {"providerID": "opencode", "id": model.id}
        if model.variant:
            if model.variant not in self.variants.get(model.id, ()):
                raise ModelUnavailable
            ref["variant"] = model.variant
        session = self.sessions.get(chat)
        if not session:
            if len(self.sessions) >= MAX_SESSIONS:
                idle = [key for key in self.sessions if key not in self.busy]
                if not idle:
                    raise RuntimeUnavailable
                await self.discard(min(idle, key=lambda key: self.sessions[key].touched))
            result = await self.request("POST", "/api/session", json={
                "title": "Explorer", "location": {"directory": self.directory.name}})
            try:
                key = result.json()["data"]["id"]
                if not re.fullmatch(r"ses_[a-zA-Z0-9_-]+", key):
                    raise RuntimeUnavailable
            except (ValueError, TypeError, KeyError) as exc:
                raise RuntimeUnavailable from exc
            session = self.sessions[chat] = Session("/api/session/" + key, monotonic())
            await self.request("POST", session.path + "/agent", json={"agent": "explorer"})
        await self.request("POST", session.path + "/model",
                           json={"model": ref})
        session.touched = monotonic()
        return session.path

    async def generate(self, chat, model, state, handler=None):
        # Restore browser history only when there is no surviving native session.
        prompt = dict(state)
        if chat in self.sessions:
            prompt["transcript"] = state["transcript"][-1:] if not state["tool_results"] else []
        complete = False
        native_pending = False
        approved = set()
        session_id = None
        try:
            async with asyncio.timeout(55):
                path = await self.bind(chat, model)
                session_id = path.rsplit("/", 1)[-1]
                if handler:
                    self.handlers[session_id] = handler
                async with self.client.stream("GET", "/api/event", timeout=55,
                                              headers={"Accept": "text/event-stream"}) as stream:
                    stream.raise_for_status()
                    await self.request("POST", path + "/prompt",
                                       json={"text": json.dumps(prompt, ensure_ascii=False)})
                    async for line in stream.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        event = json.loads(line[5:])
                        data = event.get("data") or {}
                        if data.get("sessionID") != session_id:
                            continue
                        kind = event["type"]
                        if kind.startswith("session.tool.") and handler and data.get("id"):
                            call_id = data["id"]
                            if kind == "session.tool.input.started" and data.get("name") in TOOL_NAMES:
                                approved.add(call_id)
                                yield ToolActivity(data["name"])
                            if call_id in approved:
                                if kind in ("session.tool.success", "session.tool.failed"):
                                    approved.discard(call_id)
                                continue
                        if kind == "permission.asked":
                            request_id = data.get("id")
                            if isinstance(request_id, str) and re.fullmatch(r"[A-Za-z0-9_-]+", request_id):
                                try:
                                    await self.request("POST", f"{path}/permission/{request_id}/reply",
                                                       json={"decision": "reject"}, timeout=2)
                                except RuntimeUnavailable:
                                    LOG.warning("Native permission rejection failed, terminating session")
                            raise NativeToolBlocked
                        # OpenCode announces tool input before it asks for permission.
                        if kind in ("session.tool.input.started", "session.tool.input.delta",
                                    "session.tool.input.ended", "session.tool.called"):
                            native_pending = True
                            continue
                        if kind.startswith("session.tool.") or (native_pending and kind in (
                                "session.text.delta", "session.execution.succeeded",
                                "session.step.failed", "session.execution.failed")):
                            raise NativeToolBlocked
                        if kind == "session.text.delta":
                            if not isinstance(data.get("delta"), str):
                                raise RuntimeUnavailable
                            yield data["delta"]
                        elif kind in ("session.step.failed", "session.execution.failed"):
                            failure = upstream_failure(data.get("error"))
                            LOG.info("OpenCode %s failed (rate limited: %s)", model.id, failure.rate_limited)
                            raise failure
                        elif kind == "session.execution.succeeded":
                            complete = True
                            return
                        elif kind == "session.execution.interrupted":
                            raise RuntimeUnavailable
                    raise RuntimeUnavailable
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, TimeoutError) as exc:
            raise RuntimeUnavailable from exc
        finally:
            if session_id and self.handlers.get(session_id) is handler:
                self.handlers.pop(session_id, None)
            if not complete:
                with CancelScope(shield=True):
                    await self.discard(chat, interrupt=True)
