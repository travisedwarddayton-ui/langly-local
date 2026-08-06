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

import json
import logging
import time
from contextlib import asynccontextmanager

import httpx
from typing import Any

from fastapi import Body, FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app import auth, llm, local_backend, school_select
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


@app.get("/autologin.js", include_in_schema=False)
async def autologin_script() -> Response:
    """Seed the client with a session before it boots, so there is no sign-in.

    The client keeps its auth slice in redux-persist under ``persist:root`` and
    decides on first render whether to show the app or bounce to /login. Rather
    than patching the vendor's bundle, we write a valid local session into that
    store before the bundle executes. The app then rehydrates already signed in
    and routes straight to the dashboard.

    The identity is minted here, not baked into the web image, so the whole
    decision lives in one place and changing it is an env var, not a rebuild.
    Existing sessions are left alone, so this is idempotent across reloads.
    """
    issued = local_backend.issue_for(settings.demo_email, settings.demo_name)
    body = """(function () {
  try {
    var raw = localStorage.getItem('persist:root');
    var root = raw ? JSON.parse(raw) : {};
    var auth = {};
    try { auth = root.auth ? JSON.parse(root.auth) : {}; } catch (e) {}
    if (auth && auth.access_token) return;           // already has a session
    root.auth = JSON.stringify({
      access_token: %(access)s,
      refresh_token: %(refresh)s,
      tempOtp: null, tempEmail: null, isVerifyToken: true
    });
    // The client parks a paywall in front of anyone it thinks has not seen it.
    root.subsStorage = JSON.stringify({ isSawPopupSubs: true, targetPlan: null });
    root._persist = JSON.stringify({ version: -1, rehydrated: true });
    localStorage.setItem('persist:root', JSON.stringify(root));
  } catch (e) {
    console.warn('langly-local: could not seed session', e);
  }
})();
""" % {
        "access": json.dumps(issued["access_token"]),
        "refresh": json.dumps(issued["refresh_token"]),
    }
    return Response(
        content=body,
        media_type="application/javascript",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/config.js", include_in_schema=False)
async def client_runtime_config(request: Request) -> Response:
    """The recovered client's runtime config, rendered locally.

    Served from here rather than baked into the web image so it always carries
    the live public key, and so there is exactly one place in the project where
    the client's configuration is decided. Every vendor host and every
    credential that shipped in the original file is gone: the app talks to this
    gateway on the same origin and to nothing else.
    """
    # The picker's options: the connected school's courses, if any.
    courses: list[dict[str, str]] = []
    names: dict[str, str] = {}
    try:
        seasons = await _map_upstream("/api/game/seasons")
        for s in seasons or []:
            code = str(s.get("id"))
            label = s.get("description") or s.get("name") or code
            courses.append({"code": code, "name": label})
            names[code] = label
    except Exception as e:
        # A picker that falls back to languages beats a config.js that 500s.
        log.warning("could not load courses for the picker: %s", type(e).__name__)

    # These MUST be absolute. app/reducers/socket/socket.js does
    #   new URL(ACCOUNTS_API_URL)
    # to build the websocket URL, and new URL("/v2") throws "Invalid URL" --
    # which is the TypeError the client's error boundary was catching. Computing
    # them from window.location.origin at runtime keeps them absolute AND
    # correct behind any port or proxy, which a baked-in host cannot be.
    body = (
        "window.__APP_CONFIG__ = {\n"
        '  VITE_NODE_ENV: "local",\n'
        "  VITE_URL_FRONTEND: window.location.origin,\n"
        '  VITE_API_ACCOUNTS: window.location.origin + "/v2",\n'
        '  VITE_API_CONTENT: window.location.origin + "/v2/content",\n'
        '  VITE_SPEECH_KEY: "",\n'
        '  VITE_SPEECH_REGION: "",\n'
        '  VITE_SENTRY_DSN: "",\n'
        "  VITE_SENTRY_TRACES_SAMPLE_RATE: 0,\n"
        '  VITE_GA_MEASUREMENT_ID: "",\n'
        '  VITE_KEYCLOAK_BASE_URL: window.location.origin + "/v2",\n'
        '  VITE_KEYCLOAK_REALM: "langly-local",\n'
        '  VITE_KEYCLOAK_CLIENT_ID: "langly-local",\n'
        f'  VITE_KEYCLOAK_PUBLIC_KEY: "{auth.public_key_b64()}",\n'
        '  VITE_FREE_CHAPTER_IDS: "",\n'
        "};\n"
        # The setup picker is hard-coded to six languages in their bundle. It is
        # patched (web/patch_bundle.py) to read these instead, so the list is
        # the student's real courses. Empty means not connected yet, and the
        # patch falls back to the original languages so the screen still works.
        + f"window.__LANGLY_COURSES__ = {json.dumps(courses)};\n"
        + f"window.__LANGLY_COURSE_NAMES__ = {json.dumps(names)};\n"
    )
    return Response(
        content=body,
        media_type="application/javascript",
        headers={"Cache-Control": "no-store"},
    )


# ---------------------------------------------------------------------------
# /select-school — replaces the vendor's /select-language step
# ---------------------------------------------------------------------------

@app.get("/select-school", include_in_schema=False)
async def select_school_page() -> Response:
    return Response(content=school_select.PAGE, media_type="text/html",
                    headers={"Cache-Control": "no-store"})


@app.get("/v1/lms/providers", tags=["ours"])
async def lms_providers() -> dict[str, Any]:
    """School systems we support, each probed so the picker tells the truth."""
    return {"providers": await school_select.provider_status()}


@app.post("/v1/lms/{provider_id}/connect", tags=["ours"])
async def lms_connect(provider_id: str, body: dict = Body(...)) -> Any:
    """Hand a connect to the provider's own service.

    The gateway forwards and does not persist: credentials pass through this
    process in one request body and are never written down here either.
    """
    p = school_select.find(provider_id)
    if not p:
        return JSONResponse(status_code=404, content={"detail": f"unknown school system {provider_id!r}"})
    if not p["connect_path"]:
        return JSONResponse(status_code=501,
                            content={"detail": f"{p['label']} is not wired for connect yet"})
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=5.0)) as c:
            r = await c.post(p["service"] + p["connect_path"], json=body)
        return JSONResponse(status_code=r.status_code, content=r.json())
    except Exception as e:
        log.warning("connect to %s failed: %s", provider_id, type(e).__name__)
        return JSONResponse(status_code=502,
                            content={"detail": f"could not reach {p['label']}"})


@app.get("/v1/lms/{provider_id}/connect/{job_id}", tags=["ours"])
async def lms_connect_status(provider_id: str, job_id: str) -> Any:
    p = school_select.find(provider_id)
    if not p or not p["connect_path"]:
        return JSONResponse(status_code=404, content={"detail": "unknown school system"})
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0)) as c:
            r = await c.get(f"{p['service']}{p['connect_path']}/{job_id}")
        return JSONResponse(status_code=r.status_code, content=r.json())
    except Exception:
        return JSONResponse(status_code=502, content={"detail": f"could not reach {p['label']}"})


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


# --- the client's OIDC chain -----------------------------------------------
# The client builds its auth base as
#   {KEYCLOAK_BASE_URL}/auth/realms/{realm}/protocol/openid-connect
# so these paths are matched on any realm rather than one hard-coded name.

_OIDC = "/v2/auth/realms/{realm}/protocol/openid-connect"


def _bearer(request: Request) -> str:
    presented = request.headers.get("authorization", "")
    return presented[7:] if presented.startswith("Bearer ") else ""


@app.post(_OIDC + "/token", tags=["client"])
async def oidc_token(realm: str, request: Request) -> Any:
    """Password and refresh grants, in the OAuth2 form the client posts."""
    form = await request.form()
    grant = form.get("grant_type")

    if grant == "refresh_token":
        claims = auth.verify(str(form.get("refresh_token", "")))
        if not claims:
            return JSONResponse(
                status_code=401, content={"error": "invalid_grant"}
            )
        return local_backend.issue_for(claims["email"], claims.get("name", ""))

    if grant == "password":
        email = str(form.get("username", "")).strip()
        if "@" not in email:
            return JSONResponse(
                status_code=400,
                content={
                    "error": "invalid_request",
                    "error_description": "sign in with an email address",
                },
            )
        return local_backend.issue_for(email)

    return JSONResponse(
        status_code=400,
        content={"error": "unsupported_grant_type", "grant_type": grant},
    )


@app.get(_OIDC + "/userinfo", tags=["client"])
async def oidc_userinfo(realm: str, request: Request) -> Any:
    profile = local_backend.profile_for_token(_bearer(request))
    if not profile:
        return JSONResponse(status_code=401, content={"error": "invalid token"})
    return profile


@app.post(_OIDC + "/logout", tags=["client"])
async def oidc_logout(realm: str) -> Response:
    # Tokens are stateless and short lived; the client drops them on its side.
    return Response(status_code=204)


class LoginRequest(BaseModel):
    email: str
    name: str = ""


@app.post("/v2/token", tags=["client"])
async def token(req: LoginRequest) -> dict[str, Any]:
    """Mint a local token from JSON, for our own use outside the client."""
    return local_backend.issue_for(req.email, req.name)


@app.get("/v2/userinfo", tags=["client"])
async def userinfo(request: Request) -> Any:
    profile = local_backend.profile_for_token(_bearer(request))
    if not profile:
        return JSONResponse(status_code=401, content={"error": "invalid token"})
    return profile


@app.patch("/v2/user/attributes", tags=["client"])
async def set_attributes(request: Request, body: dict = Body(default={})) -> Any:
    """The client writes interface language and settings here."""
    profile = local_backend.profile_for_token(_bearer(request))
    if not profile:
        return JSONResponse(status_code=401, content={"error": "invalid token"})
    return local_backend.upsert(
        profile["email"],
        language=body.get("language") or body.get("lcid"),
        name=body.get("name"),
    )


class LmsSession(BaseModel):
    provider: str
    student_email: str


@app.post("/v1/lms/session", tags=["ours"])
async def lms_session(req: LmsSession) -> dict[str, Any]:
    """Record which school the demo student connected to.

    The client's content calls carry no LMS identity, so the gateway has to
    hold the binding: which provider, and which student on it. Stored on the
    local profile, so it survives a reload like any other session fact.
    """
    profile = local_backend.upsert(
        settings.demo_email, lms_provider=req.provider, lms_student_email=req.student_email
    )
    return {"provider": profile.get("lms_provider"), "student_email": profile.get("lms_student_email")}


async def _map_upstream(path: str) -> Any:
    """Serve the client's content calls from the connected school's service."""
    profile = local_backend.get(settings.demo_email) or {}
    provider_id, email = profile.get("lms_provider"), profile.get("lms_student_email")
    if not provider_id or not email:
        # Not connected yet. Empty is the honest answer; the client should send
        # the student to /select-school rather than render a phantom course.
        return None
    p = school_select.find(provider_id)
    if not p:
        return None
    async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=5.0)) as c:
        r = await c.get(f"{p['service']}{path}", params={"student_email": email})
    r.raise_for_status()
    return r.json()


# --- content: valid empty shapes, never the vendor's data -------------------
# The client cannot paint without these three. We answer with structurally
# valid EMPTY responses so the UI boots honestly: no curriculum is served
# locally, and none is fetched from the vendor. The tutor is the live part.

@app.get("/v2/content/api/v1/translations", tags=["client"])
async def content_translations(lcid: str = "en") -> dict[str, Any]:
    return {}


@app.get("/v2/content/api/v4/seasons", tags=["client"])
async def content_seasons(lcid: str = "en") -> Any:
    """The season list, built from the connected school's real courses."""
    data = await _map_upstream("/api/game/seasons")
    return data if data is not None else []


@app.get("/v2/content/api/v4/seasons/{season_id}", tags=["client"])
async def content_season_detail(season_id: str, lcid: str = "en") -> Any:
    """One course as episodes -> chapters -> scenes."""
    if not season_id.isdigit():
        # The client asks for seasons/undefined when the list came back empty.
        # Answering 404 with a reason beats a 500 from a downstream lookup.
        return JSONResponse(status_code=404, content={"detail": "no season selected"})
    data = await _map_upstream(f"/api/game/seasons/{season_id}")
    if data is None:
        return JSONResponse(status_code=409, content={"detail": "no school connected"})
    return data


@app.get("/v2/user/progress/last", tags=["client"])
async def progress_last() -> dict[str, Any]:
    return {}


@app.get("/v2/user/progress", tags=["client"])
async def progress() -> list[Any]:
    return []


@app.get("/v2/user/statistic", tags=["client"])
async def user_statistic(request: Request) -> Any:
    profile = local_backend.profile_for_token(_bearer(request))
    if not profile:
        return JSONResponse(status_code=401, content={"error": "invalid token"})
    return {**profile, "streak": 0, "words": 0, "minutes": 0}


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
