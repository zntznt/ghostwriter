"""The local service: HTTP for the UI and MCP at /mcp, one ASGI app on 127.0.0.1."""
import asyncio
import hmac
import json
import secrets
from typing import Any

import anyio.to_thread
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse

from tools import core
from tools.serve import config
from tools.serve.estimates import Estimator, Superseded
from tools.serve.jobs import Jobs


class Service:
    def __init__(self, warm: bool = True):
        self.token = secrets.token_urlsafe(32)
        self.estimator = Estimator()
        self.jobs = Jobs()
        if warm:  # low priority: a player's request never waits behind more than one item
            for params in core.WARM:
                self.estimator.submit(params, low=True)
        self.config = config  # the module: it keeps no state, so routes load() per request

    def close(self) -> None:
        self.estimator.close()
        self.jobs.close()


class Guard:
    """Refuses requests not addressed to this service by its own pages: any page in the
    player's browser can reach localhost, and a rebound DNS name carries a foreign Host."""

    def __init__(self, app, port: int):
        self.app = app
        self.hosts = {f"127.0.0.1:{port}".encode(), f"localhost:{port}".encode()}
        self.origins = {b"http://" + h for h in self.hosts}

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            hosts = [v for k, v in scope["headers"] if k == b"host"]
            origins = [v for k, v in scope["headers"] if k == b"origin"]
            if len(hosts) != 1 or hosts[0] not in self.hosts:
                return await JSONResponse({"error": "unknown host"}, 403)(scope, receive, send)
            if any(o not in self.origins for o in origins):
                return await JSONResponse({"error": "foreign origin"}, 403)(scope, receive, send)
        await self.app(scope, receive, send)


def require_token(request: Request, service: Service) -> None:
    given = request.headers.get("x-ghostwriter-token", "").encode()
    if not hmac.compare_digest(given, service.token.encode()):
        raise HTTPException(403, "the UI token is missing or wrong")


async def _http_error(request, exc):
    return JSONResponse({"error": exc.detail}, exc.status_code)


async def _body(request: Request) -> dict:
    try:
        body = json.loads(await request.body())
    except ValueError:
        raise HTTPException(400, "the body is not JSON") from None
    if not isinstance(body, dict):
        raise HTTPException(400, "the body is a JSON object")
    return body


async def _job_call(fn, *args):
    """fn's job answer, a KeyError a 404 and a ValueError a 400; off the event loop."""
    try:
        return JSONResponse(await anyio.to_thread.run_sync(fn, *args))
    except KeyError:
        return JSONResponse({"error": "no such job"}, 404)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, 400)


NO_PASSWORD = "no RCON password set: set GHOSTWRITER_RCON_PASSWORD or the service's password"
OBSERVE_KEYS = {"seconds", "area", "suggest", "target", "belt", "research"}


def make_app(service: Service, port: int):
    mcp = MCPServer("ghostwriter")

    def observe_configured(kwargs: dict) -> dict:
        """An observe job on the configured target: callers never name a host, port or password."""
        cfg = service.config.load()
        password = service.config.password(cfg)
        if not password:
            raise ValueError(NO_PASSWORD)
        return {"job": service.jobs.observe(cfg["host"], cfg["port"], password, **kwargs)}

    @mcp.custom_route("/", methods=["GET"])
    async def page(request):
        # shortcut: a stub page until the UI project replaces it.
        return HTMLResponse(f'<!DOCTYPE html><html><head><meta name="ghostwriter-token" content="{service.token}">'
                            '<title>ghostwriter</title></head><body>ghostwriter service</body></html>')

    @mcp.custom_route("/api/items", methods=["GET"])
    async def items(request):
        return JSONResponse(list(await anyio.to_thread.run_sync(core.items)))

    @mcp.custom_route("/api/estimate", methods=["POST"])
    async def estimate(request):
        body = await _body(request)
        if not isinstance(body.get("params"), dict):
            return JSONResponse({"error": 'the body is {"params": {...}, "client": str?}'}, 400)
        client = body.get("client")
        if client is not None and not isinstance(client, str):
            return JSONResponse({"error": "client is a string"}, 400)
        try:
            return JSONResponse(await asyncio.wrap_future(service.estimator.submit(body["params"], client)))
        except ValueError as e:
            return JSONResponse({"error": str(e)}, 400)
        except Superseded:
            return JSONResponse({"error": "superseded"}, 409)

    @mcp.custom_route("/api/build", methods=["POST"])
    async def build(request):
        require_token(request, service)
        body = await _body(request)
        name, params, validate = body.get("generator"), body.get("params", {}), body.get("validate", False)
        if not isinstance(name, str) or not isinstance(params, dict) or not isinstance(validate, bool):
            return JSONResponse({"error": 'the body is {"generator": str, "params": {...}, "validate": bool?}'}, 400)
        return await _job_call(lambda: {"job": service.jobs.build(name, params, validate)})

    @mcp.custom_route("/api/jobs/{id}", methods=["GET"])
    async def job(request):
        return await _job_call(service.jobs.get, request.path_params["id"])

    @mcp.custom_route("/api/jobs/{id}/cancel", methods=["POST"])
    async def cancel(request):
        require_token(request, service)
        return await _job_call(service.jobs.cancel, request.path_params["id"])

    @mcp.custom_route("/api/validate", methods=["POST"])
    async def validate(request):
        require_token(request, service)
        body = await _body(request)
        job, entry = body.get("job"), body.get("entry")
        if not all(v is None or isinstance(v, str) for v in (job, entry)):
            return JSONResponse({"error": 'the body is {"job": str} or {"entry": str}'}, 400)
        return await _job_call(lambda: {"job": service.jobs.validate(job, entry)})

    @mcp.custom_route("/api/observe", methods=["POST"])
    async def observe(request):
        require_token(request, service)
        body = await _body(request)
        if unknown := sorted(set(body) - OBSERVE_KEYS):
            return JSONResponse({"error": f"observe takes none of {', '.join(unknown)}: it watches the configured target"
                                          f" with {', '.join(sorted(OBSERVE_KEYS))}"}, 400)
        return await _job_call(observe_configured, body)

    @mcp.custom_route("/api/target", methods=["GET"])
    async def target(request):
        return JSONResponse(service.config.public(service.config.load()))

    @mcp.custom_route("/api/target", methods=["PUT"])
    async def set_target(request):
        require_token(request, service)
        body = await _body(request)
        try:
            cfg = await anyio.to_thread.run_sync(service.config.set_target, body.get("host"), body.get("port"))
        except ValueError as e:  # the message is fixed text, never the body
            return JSONResponse({"error": str(e)}, 400)
        return JSONResponse(service.config.public(cfg))

    @mcp.custom_route("/api/target/password", methods=["PUT"])
    async def set_password(request):
        require_token(request, service)
        body = await _body(request)
        try:
            cfg = await anyio.to_thread.run_sync(service.config.set_password, body.get("password"))
        except ValueError as e:
            return JSONResponse({"error": str(e)}, 400)
        return JSONResponse(service.config.public(cfg))

    async def tool_call(fn, *args):
        """fn's answer off the event loop; a core ValueError or a missing job becomes a tool error with its text."""
        try:
            return await anyio.to_thread.run_sync(fn, *args)
        except KeyError:
            raise ToolError("no such job") from None
        except ValueError as e:
            raise ToolError(str(e)) from None

    @mcp.tool()
    async def items() -> list[str]:
        """The item names to plan for. A few (e.g. rocket-silo) fit no row; `estimate` says so."""
        return list(await anyio.to_thread.run_sync(core.items))

    @mcp.tool()
    async def estimate(params: dict) -> dict[str, Any]:
        """Size a plan for params, e.g. {"item": "electronic-circuit", "rate": 5}. An estimate is "before layout":
        a `factory` build can differ in machines, power and footprint. Never superseded by another call."""
        try:
            return await asyncio.wrap_future(service.estimator.submit(params, None))
        except ValueError as e:
            raise ToolError(str(e)) from None

    @mcp.tool()
    async def build(generator: str, params: dict, validate: bool = False) -> dict[str, Any]:
        """Start a build of a generator with params. Builds are jobs: returns {"job": id}; poll it with `job`.
        With validate=True the result is also run in a game server."""
        return await tool_call(lambda: {"job": service.jobs.build(generator, params, validate)})

    @mcp.tool()
    async def job(id: str) -> dict[str, Any]:
        """The state of a build, validation or observe job, with its result once done."""
        return await tool_call(service.jobs.get, id)

    @mcp.tool()
    async def cancel(id: str) -> dict[str, Any]:
        """Cancel a running job."""
        return await tool_call(service.jobs.cancel, id)

    @mcp.tool()
    async def validate(job: str | None = None, entry: str | None = None) -> dict[str, Any]:
        """Validate a finished build job (job) or a library entry (entry) in a game server. Returns {"job": id}; poll it with `job`."""
        return await tool_call(lambda: {"job": service.jobs.validate(job, entry)})

    @mcp.tool()
    async def observe(seconds: float = 30, suggest: int = 10, target: str = "actual",
                      belt: str = "turbo-transport-belt", research: str = "auto") -> dict[str, Any]:
        """Watch the player's configured game for `seconds` of game time and report each group of machines,
        with a build suggestion for the top `suggest` problems: what makes the group's `target` output ("actual" or
        "rated"), on `belt`, for inserter `research` ("auto": the game's, "none", or "inserter-capacity-bonus=7").
        Returns {"job": id}; poll it with `job`.
        Observing sends Lua console commands, which turns this save's achievements off for good (a Factorio rule)."""
        return await tool_call(observe_configured, dict(seconds=seconds, suggest=suggest, target=target,
                                                        belt=belt, research=research))

    app = mcp.streamable_http_app(stateless_http=True, json_response=True)
    app.add_exception_handler(HTTPException, _http_error)
    return Guard(app, port)
