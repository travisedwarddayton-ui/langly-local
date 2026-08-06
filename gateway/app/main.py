"""Langly-local gateway.

Serves two audiences from one process:

1. **Us.** ``POST /v1/tutor`` and ``POST /v1/chat/completions`` are the clean
   API for calling the local model, the first through the tutor graph and the
   second as a plain OpenAI-compatible passthrough.

2. **The recovered client.** ``POST /v2/proxy/chatai/completions`` reproduces
   the exact contract com.langly.edmd calls, so the app's tutor window works
   unmodified against our model and our graph.

Hard boundary: this service has no route, client, or configuration that can
reach langly.ai. Any other ``/v2`` path the client tries answers 501 with an
explicit message rather than being proxied onward.
"""

from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Body, FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app import auth, llm
from app.config import settings
from app.tutor_graph import run_tutor

logging.basicConfig(
    level=settings.log_level,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("gateway")


@asynccontextmanager
async def lifespan(_: FastAPI):
    auth._keypair()  # generate once at boot so the first request is not slow
    up = await llm.health()
    log.info("upstream model: %s", up)
    if not up.get("model_available"):
        log.warning(
            "configured model %r is not being served; /v1/tutor will fail until it is",
            settings.llm_model,
        )
    yield
    await llm.aclose()


app = FastAPI(
    title="Langly-local gateway",
    version="1.0.0",
    description="Local model API and a local backend for the recovered Langly client.",
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in settings.cors_origins.split(",")],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def access_log(request: Request, call_next):
    t0 = time.perf_counter()
    response = await call_next(request)
    log.info(
        "%s %s -> %s in %.0f ms",
        request.method,
        request.url.path,
        response.status_code,
        (time.perf_counter() - t0) * 1000,
    )
    return response


# ---------------------------------------------------------------------------
# ops
# ---------------------------------------------------------------------------

@app.get("/health")
async def health() -> dict[str, Any]:
    up = await llm.health()
    return {
        "status": "ok" if up.get("model_available") else "degraded",
        "service": "langly-local-gateway",
        "upstream": up,
        "reaches_vendor_servers": False,
    }


# ---------------------------------------------------------------------------
# our API
# ---------------------------------------------------------------------------

class TutorRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=4000)
    history: list[dict[str, str]] = Field(default_factory=list)
    name: str = ""
    level: str | None = None
    trace: bool = False


@app.post("/v1/tutor", tags=["ours"])
async def tutor(req: TutorRequest) -> dict[str, Any]:
    """One tutor turn through the graph: assess, generate, gate, refine."""
    result = await run_tutor(
        req.message,
        history=req.history,
        learner_name=req.name,
        declared_level=req.level,
    )
    if not req.trace:
        result.pop("trace", None)
    return result


@app.post("/v1/chat/completions", tags=["ours"])
async def chat_completions(body: dict = Body(...)) -> Any:
    """Plain OpenAI-compatible passthrough to the local model.

    Use this when you want the raw model. The requested model name is ignored
    and the locally served one is always used.
    """
    return await llm.raw_completion(body)


@app.get("/v1/public-key", tags=["ours"])
async def public_key() -> dict[str, str]:
    """The local RS256 public key, in the bare base64 form the client config wants."""
    return {"algorithm": "RS256", "public_key": auth.public_key_b64()}


@app.get("/config.js", include_in_schema=False)
async def client_runtime_config() -> Response:
    """The recovered client's runtime config, rendered locally.

    Served from here rather than baked into the web image so it always carries
    the live public key, and so there is exactly one place in the project where
    the client's configuration is decided. Every vendor host and every
    credential that shipped in the original file is gone: the app talks to this
    gateway on the same origin and to nothing else.
    """
    body = (
        "window.__APP_CONFIG__ = {\n"
        '  VITE_NODE_ENV: "local",\n'
        '  VITE_URL_FRONTEND: "",\n'
        '  VITE_API_ACCOUNTS: "/v2",\n'
        '  VITE_API_CONTENT: "/v2/content",\n'
        '  VITE_SPEECH_KEY: "",\n'
        '  VITE_SPEECH_REGION: "",\n'
        '  VITE_SENTRY_DSN: "",\n'
        "  VITE_SENTRY_TRACES_SAMPLE_RATE: 0,\n"
        '  VITE_GA_MEASUREMENT_ID: "",\n'
        '  VITE_KEYCLOAK_BASE_URL: "/v2",\n'
        '  VITE_KEYCLOAK_REALM: "langly-local",\n'
        '  VITE_KEYCLOAK_CLIENT_ID: "langly-local",\n'
        f'  VITE_KEYCLOAK_PUBLIC_KEY: "{auth.public_key_b64()}",\n'
        '  VITE_FREE_CHAPTER_IDS: "",\n'
        "};\n"
    )
    return Response(
        content=body,
        media_type="application/javascript",
        headers={"Cache-Control": "no-store"},
    )


# ---------------------------------------------------------------------------
# the recovered client's contract
# ---------------------------------------------------------------------------

@app.post("/v2/proxy/chatai/completions", tags=["client"])
async def client_chatai(body: dict = Body(...)) -> Any:
    """What com.langly.edmd calls for its tutor window.

    The client posts an OpenAI-shaped body whose first message is the vendor's
    hard-coded system prompt. We drop that prompt on the floor and route the
    learner's turn through our graph instead, then answer in the shape the
    client's ``transformResponse`` expects.
    """
    messages = [m for m in (body.get("messages") or []) if isinstance(m, dict)]
    convo = [m for m in messages if m.get("role") in ("user", "assistant")]
    if not convo:
        return JSONResponse(
            status_code=400, content={"error": "no user message in request"}
        )

    latest = convo[-1].get("content", "")
    history = [
        {"role": m["role"], "content": m.get("content", "")} for m in convo[:-1]
    ][-settings.tutor_history_turns :]

    # The vendor's prompt carries the learner's name as "User name is X".
    name = ""
    for m in messages:
        if m.get("role") == "system" and "User name is" in (m.get("content") or ""):
            name = m["content"].split("User name is", 1)[1].strip(" .")[:60]
            break

    result = await run_tutor(latest, history=history, learner_name=name)
    now = int(time.time())
    return {
        "id": f"chatcmpl-local-{now}",
        "object": "chat.completion",
        "created": now,
        "model": settings.llm_model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": result["reply"]},
                "finish_reason": "stop",
            }
        ],
        "x_langly_local": {
            "assessed_level": result["assessment"].get("level"),
            "correction_required": result["assessment"].get("has_error"),
            "gate_passed": result["verdict"].get("ok"),
            "refinements": result["refinements"],
        },
    }


class LoginRequest(BaseModel):
    email: str
    name: str = ""
    roles: list[str] = Field(default_factory=list)


@app.post("/v2/token", tags=["client"])
async def token(req: LoginRequest) -> dict[str, Any]:
    """Mint a local RS256 token. Local only; no upstream honours it."""
    issued = auth.issue(req.email, req.name, req.roles)
    issued.pop("claims", None)
    return issued


@app.get("/v2/userinfo", tags=["client"])
async def userinfo(request: Request) -> Any:
    presented = request.headers.get("authorization", "")
    claims = auth.verify(presented[7:]) if presented.startswith("Bearer ") else None
    if not claims:
        return JSONResponse(status_code=401, content={"error": "invalid token"})
    return {
        "sub": claims["sub"],
        "email": claims["email"],
        "email_verified": True,
        "name": claims.get("name", ""),
    }


@app.api_route(
    "/v2/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    include_in_schema=False,
)
async def not_implemented(path: str) -> JSONResponse:
    """Everything else the client asks for.

    Deliberately 501 and not a proxy. The curriculum, class rosters and billing
    live on the vendor's servers; this project does not call them, so the
    honest answer is that the endpoint is not implemented here.
    """
    return JSONResponse(
        status_code=501,
        content={
            "error": "not_implemented_locally",
            "path": f"/v2/{path}",
            "detail": (
                "This gateway implements only the local model API and the "
                "client's chat contract. Vendor endpoints are never proxied."
            ),
        },
    )
