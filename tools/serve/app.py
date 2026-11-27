"""The local service: HTTP for the UI and MCP at /mcp, one ASGI app on 127.0.0.1."""
import asyncio
import hmac
import json
import secrets

import anyio.to_thread
from mcp.server.mcpserver import MCPServer
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse

from tools import core
from tools.serve.estimates import Estimator, Superseded
from tools.serve.jobs import Jobs


class Service:
    def __init__(self):
        self.token = secrets.token_urlsafe(32)
        self.estimator = Estimator()
        self.jobs = Jobs()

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


def make_app(service: Service, port: int):
    mcp = MCPServer("ghostwriter")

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

    app = mcp.streamable_http_app(stateless_http=True, json_response=True)
    app.add_exception_handler(HTTPException, _http_error)
    return Guard(app, port)
