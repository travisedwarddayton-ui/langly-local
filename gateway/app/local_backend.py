"""A local backend for the recovered client, sized to reach the tutor.

The client will not render anything until it has walked a chain of gates:
a valid RS256 token, then a profile whose email is verified, whose interface
language is set, and whose course list is non-empty. Miss any one and the app
bounces to a sign-in, language picker or paywall.

This module implements exactly that chain and no more. It is not a
reimplementation of the vendor's backend and does not pretend to be one: the
curriculum, rosters and billing stay unimplemented and answer 501, because
fetching those from the vendor is precisely what this project does not do.

State lives in one JSON file on the gateway volume, so signing in twice
converges on the same account rather than creating a second one.
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any

from app import auth
from app.config import settings

log = logging.getLogger(__name__)

_lock = threading.Lock()
_STORE = Path(settings.keys_dir).parent / "profiles.json"

# The client blocks on a non-empty course list before it will show the app.
# One honest placeholder entry unblocks the gate without inventing curriculum:
# there is no lesson content behind it, and the courses UI stays empty.
_LOCAL_COURSE = {
    "id": 1,
    "name": "Local session",
    "description": "No curriculum is served locally. The tutor is live.",
    "is_active": True,
}


def _read() -> dict[str, Any]:
    if not _STORE.exists():
        return {}
    try:
        return json.loads(_STORE.read_text())
    except (json.JSONDecodeError, OSError):
        log.warning("profile store unreadable; starting empty")
        return {}


def _write(data: dict[str, Any]) -> None:
    _STORE.parent.mkdir(parents=True, exist_ok=True)
    tmp = _STORE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(_STORE)


def upsert(email: str, **fields: Any) -> dict[str, Any]:
    """Create or update a local profile. Idempotent by email."""
    email = email.strip().lower()
    with _lock:
        data = _read()
        profile = data.get(email) or {
            "email": email,
            "email_verified": True,
            "name": email.split("@")[0],
            "language": "en",
            "role": "student",
            "courses": [_LOCAL_COURSE],
        }
        profile.update({k: v for k, v in fields.items() if v is not None})
        # These are what the client's gates read; never let them go missing.
        profile["email_verified"] = True
        profile.setdefault("language", "en")
        profile["courses"] = profile.get("courses") or [_LOCAL_COURSE]
        data[email] = profile
        _write(data)
        return profile


def get(email: str) -> dict[str, Any] | None:
    return _read().get(email.strip().lower())


def profile_for_token(token: str) -> dict[str, Any] | None:
    claims = auth.verify(token)
    if not claims:
        return None
    return get(claims["email"]) or upsert(claims["email"], name=claims.get("name"))


def issue_for(email: str, name: str = "") -> dict[str, Any]:
    """Sign in. Any password is accepted: this is a local lab with no accounts
    to protect, and pretending otherwise would only add a fake credential to
    remember. The token it mints authorises nothing beyond this gateway."""
    profile = upsert(email, name=name or None)
    issued = auth.issue(
        profile["email"], profile.get("name", ""), roles=[profile.get("role", "student")]
    )
    issued.pop("claims", None)
    return issued
