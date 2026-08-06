"""Gateway settings.

One rule shapes this file: **there is no configuration path that points at
langly.ai.** The recovered client is served locally and every call it makes
terminates in this gateway. Nothing here can be pointed at the vendor's
production servers, and the credentials that shipped inside their APK are not
used, stored, or referenced anywhere in this project.
"""

from __future__ import annotations

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # ---- local model (the only upstream this service has) ----------------
    # vLLM on the host's 4090, OpenAI-compatible. Containers reach the host
    # over the default docker bridge.
    llm_base_url: str = "http://172.17.0.1:8000/v1"
    llm_model: str = "qwen3-30b"
    llm_timeout_s: float = 120.0
    llm_connect_timeout_s: float = 5.0
    # Bounded pool: the gateway is sized for many concurrent learners, not one
    # happy-path user, and an unbounded pool would just move the queue into the
    # model server where we cannot see it.
    llm_max_connections: int = 64
    llm_max_keepalive: int = 32

    # ---- tutor graph budgets ---------------------------------------------
    # generate -> evaluate -> refine, with a hard ceiling on refinement so a
    # pathological turn cannot spend the GPU indefinitely.
    tutor_max_refinements: int = 1
    tutor_reply_token_budget: int = 220
    tutor_history_turns: int = 12

    # ---- local auth stub --------------------------------------------------
    # The client gates its routes on an RS256 JWT. We mint our own with a
    # keypair generated at first boot; the vendor's shipped public key is not
    # used. Tokens are local-only and grant access to nothing but this gateway.
    # There is no sign-in step: the client is seeded with a session for this
    # identity before it boots, so a first hit lands on the dashboard. Local
    # only, and the account exists nowhere but this gateway's profile store.
    # The two services a school connects through. Each is a separate docker
    # service on this box; the gateway only ever talks to them by URL.
    populi_service_url: str = "http://172.17.0.1:8160"   # gamify-populi
    nyu_service_url: str = "http://172.17.0.1:8091"      # pac student-life platform

    demo_email: str = "demo@langly.local"
    demo_name: str = "Demo"

    jwt_issuer: str = "langly-local"
    jwt_ttl_seconds: int = 60 * 60 * 12
    keys_dir: str = "/data/keys"

    # ---- ops ---------------------------------------------------------------
    log_level: str = "INFO"
    cors_origins: str = "*"

    class Config:
        env_prefix = "GATEWAY_"
        env_file = ".env"


settings = Settings()
